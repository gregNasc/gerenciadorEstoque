import hashlib
import json
import re

from django.conf import settings
from monitoramento.services.politica_emprestimo import par, resolver_autorizado
from django.db import IntegrityError, transaction
from django.utils import timezone

from monitoramento.models import (
    AgenteNotebook,
    AuditoriaDocumentalCiclo,
    CicloMonitoramento,
    DecisaoVinculoEvento,
    EstadoOperacaoMonitorada,
    EventoMonitoramento,
)
from monitoramento.services.vinculos import ResultadoVinculo, resolver_operacao
from monitoramento.services.tempo_real import agendar_publicacao


class ConflitoEvento(RuntimeError):
    def __init__(self, codigo):
        super().__init__(codigo)
        self.codigo = codigo


def hash_canonico(canonico):
    corpo = json.dumps(
        canonico,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    return hashlib.sha256(corpo).hexdigest()


def _confirmacao(evento):
    decisao = getattr(evento, 'decisao_vinculo', None)
    return {
        'confirmado': True,
        'evento': str(evento.evento),
        'recebido_em': evento.recebido_em.isoformat(),
        'situacao': decisao.status if decisao else 'PERSISTIDO',
        'motivo': decisao.motivo if decisao else '',
        'estado_aplicado': bool(decisao and decisao.estado_aplicado),
    }


def _idempotencia(evento, *, agente, payload_hash):
    if evento.agente_id != agente.pk:
        raise ConflitoEvento('uuid_em_outra_instalacao')
    if evento.payload_hash != payload_hash:
        raise ConflitoEvento('uuid_colisao')
    return _confirmacao(evento)


def _contagem(valor, maximo):
    if type(valor) is int:
        return max(0, min(valor, maximo))
    match = re.match(r'^\s*(\d+)\s*(?:/\s*\d+)?', str(valor or ''))
    return max(0, min(int(match[1]), maximo)) if match else 0


def _envio_original_confirmado(dados):
    valores = {
        str(dados.get('Envio original') or '').strip().upper(),
        str(dados.get('Indicador do Collect') or '').strip().upper(),
        str(dados.get('Envio à OXXO') or '').strip().upper(),
    }
    return bool(valores & {'CONFIRMADO', 'ENVIADO', '1'})


def _evento_e_mais_novo(estado, evento):
    if estado.ultima_leitura_valida_em is None:
        return True
    if evento.observado_em > estado.ultima_leitura_valida_em:
        return True
    if evento.observado_em < estado.ultima_leitura_valida_em:
        return False
    anterior = estado.ultimo_evento_aplicado
    if anterior is None:
        return True
    if anterior.agente_id == evento.agente_id:
        return evento.ordem_origem > (estado.ultima_ordem_origem or 0)
    return (evento.recebido_em, evento.pk) > (anterior.recebido_em, anterior.pk)


def _registrar_auditoria_documental(ciclo, evento):
    dados = evento.payload
    chaves = {
        'relatorios_presentes': ('Relatórios presentes', 'Presença por nome', 5),
        'pastas_presentes': ('Pastas presentes', 'Pastas obrigatórias', 6),
        'arquivos_finais_presentes': (
            'Arquivos finais presentes', 'Arquivos finais por nome', 3,
        ),
    }
    if not any(
        chave in dados
        for nomes in chaves.values()
        for chave in nomes[:2]
    ):
        return
    valores = {}
    for campo, (preferida, legada, maximo) in chaves.items():
        valores[campo] = _contagem(
            dados.get(preferida, dados.get(legada)),
            maximo,
        )
    detalhes = {
        chave: dados[chave]
        for chave in (
            'Resumo Divergências', 'Resumo Final', 'Ruptura Geral',
            'Top Ganhos e Perdas', 'Total de Peças',
            'Arquivos de outra loja', 'Outros arquivos',
        )
        if chave in dados
    }
    AuditoriaDocumentalCiclo.objects.update_or_create(
        ciclo=ciclo,
        defaults={
            **valores,
            'detalhes': detalhes,
            'observado_em': evento.observado_em,
        },
    )


def _aplicar_estado(evento, decisao):
    inventario = decisao.inventario
    # Serializa duas primeiras leituras simultâneas de notebooks diferentes.
    type(inventario).objects.select_for_update().only('pk').get(pk=inventario.pk)
    estado = (
        EstadoOperacaoMonitorada.objects.select_for_update(of=('self',))
        .select_related('ultimo_evento_aplicado')
        .filter(inventario=inventario)
        .first()
    )
    status_novo = evento.payload['Status Collect']
    if estado is not None and not _evento_e_mais_novo(estado, evento):
        decisao.status = DecisaoVinculoEvento.Status.FORA_DE_ORDEM
        decisao.motivo = 'evento_atrasado'
        decisao.estado_aplicado = False
        decisao.save(update_fields=('status', 'motivo', 'estado_aplicado'))
        return decisao

    if estado is None:
        numero_ciclo = evento.ciclo_declarado
        estado = EstadoOperacaoMonitorada(
            inventario=inventario,
            empresa_id=inventario.base.empresa_id,
            ciclo_atual=numero_ciclo,
        )
    else:
        numero_ciclo = estado.ciclo_atual
        reabertura = (
            estado.status_operacional
            == EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO
            and status_novo == 'ABERTO'
        )
        if reabertura:
            numero_ciclo += 1
        elif evento.ciclo_declarado != numero_ciclo:
            decisao.status = DecisaoVinculoEvento.Status.FORA_DE_ORDEM
            decisao.motivo = 'ciclo_fora_de_ordem'
            decisao.estado_aplicado = False
            decisao.save(update_fields=('status', 'motivo', 'estado_aplicado'))
            return decisao

    ciclo, _ = CicloMonitoramento.objects.get_or_create(
        inventario=inventario,
        numero=numero_ciclo,
        defaults={'empresa_id': inventario.base.empresa_id},
    )
    agora_evento = evento.observado_em
    update_ciclo = []
    if status_novo == 'ABERTO':
        if ciclo.aberto_em is None:
            ciclo.aberto_em = agora_evento
            update_ciclo.append('aberto_em')
        if estado.pk and numero_ciclo > estado.ciclo_atual and ciclo.reaberto_em is None:
            ciclo.reaberto_em = agora_evento
            update_ciclo.append('reaberto_em')
    elif ciclo.finalizado_em is None:
        ciclo.finalizado_em = agora_evento
        update_ciclo.append('finalizado_em')

    envio_confirmado = (
        (estado.envio_original_confirmado if estado.pk else False)
        or _envio_original_confirmado(evento.payload)
    )
    if envio_confirmado and not ciclo.envio_original_confirmado:
        ciclo.envio_original_confirmado = True
        ciclo.envio_original_confirmado_em = evento.recebido_em
        update_ciclo.extend(('envio_original_confirmado', 'envio_original_confirmado_em'))
    if update_ciclo:
        ciclo.save(update_fields=tuple(dict.fromkeys(update_ciclo)) + ('atualizado_em',))

    primeira_leitura = estado.primeira_leitura_em or evento.observado_em
    estado.empresa_id = inventario.base.empresa_id
    estado.agente_atual = evento.agente if estado.empresa_id == evento.empresa_id else None
    estado.ultimo_evento_aplicado = evento
    estado.status_operacional = (
        EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO
        if status_novo == 'FINALIZADO'
        else (
            EstadoOperacaoMonitorada.StatusOperacional.REABERTO
            if ciclo.reaberto_em is not None
            else EstadoOperacaoMonitorada.StatusOperacional.ABERTO
        )
    )
    estado.ciclo_atual = numero_ciclo
    estado.primeira_leitura_em = primeira_leitura
    estado.ultima_leitura_valida_em = evento.observado_em
    if evento.mudancas or estado.ultima_alteracao_em is None:
        estado.ultima_alteracao_em = evento.observado_em
    estado.ultima_ordem_origem = evento.ordem_origem
    estado.envio_original_confirmado = envio_confirmado
    estado.dados_atuais = evento.payload
    estado.save()

    _registrar_auditoria_documental(ciclo, evento)
    decisao.ciclo = ciclo
    decisao.estado_aplicado = True
    decisao.save(update_fields=('ciclo', 'estado_aplicado'))
    return decisao


def _criar_decisao(evento, resultado):
    alertas = []
    if resultado.status == ResultadoVinculo.Status.SEM_AGENDA:
        return DecisaoVinculoEvento.objects.create(
            evento=evento,
            status=DecisaoVinculoEvento.Status.PENDENTE_AGENDA,
            motivo='agenda_ausente',
        )
    if resultado.status == ResultadoVinculo.Status.AMBIGUO:
        return DecisaoVinculoEvento.objects.create(
            evento=evento,
            status=DecisaoVinculoEvento.Status.AMBIGUO,
            motivo='planejamento_duplicado',
            candidatos=list(resultado.candidatos),
        )
    if resultado.sequencia_consistente is False:
        alertas.append('sequencia_oxxo_divergente')
    if not resultado.referencia_independente and evento.sequencia_oxxo:
        alertas.append('sem_referencia_independente')
    if resultado.inventario.base.empresa_id != evento.empresa_id:
        alertas.append('emprestimo_interempresa')
    if evento.agente.equipamento_id and resultado.inventario.base_id != evento.agente.equipamento.regional_id:
        alertas.append('base_notebook_divergente')
    return DecisaoVinculoEvento.objects.create(
        evento=evento,
        status=DecisaoVinculoEvento.Status.VINCULADO,
        inventario=resultado.inventario,
        candidatos=list(resultado.candidatos),
        sequencia_consistente=resultado.sequencia_consistente,
        referencia_independente=resultado.referencia_independente,
        alertas=alertas,
    )


def _politica():
    return getattr(settings, 'MONITORAMENTO_EMPRESTIMO_OXX', None)


def _resultado_vinculo(validado, agente):
    return resolver_autorizado(
        resolver_operacao, _politica(),
        empresa_id=agente.empresa_id,
        cliente_sigla='OXX',
        loja=validado.loja,
        data_operacional=validado.data_operacional,
        tipo='T',
        sequencia_oxxo=validado.sequencia_oxxo,
    )


def ingerir_evento(*, agente, validado):
    payload_hash = hash_canonico(validado.canonico)
    try:
        with transaction.atomic():
            agente = (
                AgenteNotebook.objects.select_for_update(of=('self',))
                .select_related('equipamento__regional')
                .get(pk=agente.pk)
            )
            if (not agente.ativo or agente.revogado_em or
                    (agente.equipamento_id and agente.empresa_id != agente.equipamento.regional.empresa_id) or
                    (agente.equipamento_id and str(agente.equipamento.numero_serie).strip().upper() != validado.numero_serie) or
                    agente.numero_serie_snapshot != validado.numero_serie or
                    agente.equipamento_id and agente.equipamento.status in {'BAIXA', 'INATIVO'}):
                raise ConflitoEvento('agente_indisponivel')
            existente = (
                EventoMonitoramento.objects.select_related('decisao_vinculo')
                .filter(evento=validado.evento)
                .first()
            )
            if existente:
                return _idempotencia(
                    existente,
                    agente=agente,
                    payload_hash=payload_hash,
                )
            ordem_existente = EventoMonitoramento.objects.filter(
                agente=agente,
                ordem_origem=validado.ordem_origem,
            ).first()
            if ordem_existente:
                raise ConflitoEvento('ordem_origem_colisao')

            resultado = _resultado_vinculo(validado, agente)
            situacao = {
                ResultadoVinculo.Status.SEM_AGENDA: EventoMonitoramento.Situacao.PENDENTE,
                ResultadoVinculo.Status.AMBIGUO: EventoMonitoramento.Situacao.AMBIGUO,
                ResultadoVinculo.Status.VINCULO_UNICO: EventoMonitoramento.Situacao.APLICADO,
            }[resultado.status]
            evento = EventoMonitoramento.objects.create(
                evento=validado.evento,
                agente=agente,
                empresa=agente.empresa,
                # A decisão aponta para a operação externa. O evento conserva a origem.
                inventario=(resultado.inventario if resultado.inventario and
                            resultado.inventario.base.empresa_id == agente.empresa_id else None),
                tipo=validado.tipo,
                situacao=situacao,
                versao_esquema=validado.versao_esquema,
                ordem_origem=validado.ordem_origem,
                ciclo_declarado=validado.ciclo,
                observado_em=validado.observado_em,
                payload_hash=payload_hash,
                payload=validado.dados,
                mudancas=validado.mudancas,
                numero_serie_snapshot=validado.numero_serie,
                patrimonio_snapshot=getattr(agente.equipamento,'patrimonio','') or '',
                base_notebook_snapshot=agente.equipamento.regional.nome if agente.equipamento_id else 'Não cadastrado',
                loja_snapshot=validado.loja,
                data_operacional_snapshot=validado.data_operacional,
                sequencia_oxxo=validado.sequencia_oxxo,
            )
            decisao = _criar_decisao(evento, resultado)
            if decisao.status == DecisaoVinculoEvento.Status.VINCULADO:
                _aplicar_estado(evento, decisao)
            agente.ultimo_contato = timezone.now()
            agente.save(update_fields=('ultimo_contato', 'atualizado_em'))
            base_id = (
                decisao.inventario.base_id
                if decisao.inventario_id
                else getattr(agente.equipamento,'regional_id',None)
            )
            agendar_publicacao(
                empresa_id=decisao.inventario.base.empresa_id if decisao.inventario_id else agente.empresa_id,
                base_id=base_id,
                recurso='operacoes',
            )
            evento = EventoMonitoramento.objects.select_related(
                'decisao_vinculo'
            ).get(pk=evento.pk)
            return _confirmacao(evento)
    except IntegrityError:
        existente = EventoMonitoramento.objects.select_related(
            'decisao_vinculo'
        ).filter(evento=validado.evento).first()
        if existente:
            return _idempotencia(
                existente,
                agente=agente,
                payload_hash=payload_hash,
            )
        if EventoMonitoramento.objects.filter(
            agente=agente,
            ordem_origem=validado.ordem_origem,
        ).exists():
            raise ConflitoEvento('ordem_origem_colisao')
        raise


@transaction.atomic
def reprocessar_decisao(decisao):
    decisao = (
        DecisaoVinculoEvento.objects.select_for_update()
        .select_related('evento__agente')
        .get(pk=decisao.pk)
    )
    if decisao.estado_aplicado or decisao.status not in (
            DecisaoVinculoEvento.Status.PENDENTE_AGENDA, DecisaoVinculoEvento.Status.AMBIGUO):
        return decisao
    evento = decisao.evento
    if (not evento.agente.ativo or evento.agente.revogado_em
            or evento.agente.equipamento_id and evento.agente.equipamento.status in {'BAIXA', 'INATIVO'}
            or evento.agente.equipamento_id and str(evento.agente.equipamento.numero_serie).strip().upper() != evento.numero_serie_snapshot
            or evento.agente.numero_serie_snapshot != evento.numero_serie_snapshot
            or evento.agente.empresa_id != evento.empresa_id
            or evento.agente.equipamento_id and evento.agente.equipamento.regional.empresa_id != evento.empresa_id):
        return decisao
    resultado = resolver_autorizado(
        resolver_operacao, _politica(),
        empresa_id=evento.empresa_id,
        cliente_sigla='OXX',
        loja=evento.loja_snapshot,
        data_operacional=evento.data_operacional_snapshot,
        tipo='T',
        sequencia_oxxo=evento.sequencia_oxxo,
    )
    decisao.tentativas += 1
    decisao.reprocessada_em = timezone.now()
    if resultado.status == ResultadoVinculo.Status.SEM_AGENDA:
        decisao.status = DecisaoVinculoEvento.Status.PENDENTE_AGENDA
        decisao.motivo = 'agenda_ausente'
        decisao.candidatos = []
    elif resultado.status == ResultadoVinculo.Status.AMBIGUO:
        decisao.status = DecisaoVinculoEvento.Status.AMBIGUO
        decisao.motivo = 'planejamento_duplicado'
        decisao.candidatos = list(resultado.candidatos)
    else:
        decisao.status = DecisaoVinculoEvento.Status.VINCULADO
        decisao.motivo = ''
        decisao.inventario = resultado.inventario
        decisao.candidatos = list(resultado.candidatos)
        decisao.sequencia_consistente = resultado.sequencia_consistente
        decisao.referencia_independente = resultado.referencia_independente
        decisao.alertas = []
        if resultado.inventario.base.empresa_id != evento.empresa_id:
            decisao.alertas.append('emprestimo_interempresa')
        if resultado.sequencia_consistente is False:
            decisao.alertas.append('sequencia_oxxo_divergente')
        if not resultado.referencia_independente and evento.sequencia_oxxo:
            decisao.alertas.append('sem_referencia_independente')
        if evento.agente.equipamento_id and resultado.inventario.base_id != evento.agente.equipamento.regional_id:
            decisao.alertas.append('base_notebook_divergente')
    decisao.save(update_fields=(
        'status', 'motivo', 'inventario', 'candidatos',
        'sequencia_consistente', 'referencia_independente', 'alertas',
        'tentativas', 'reprocessada_em',
    ))
    if decisao.status == DecisaoVinculoEvento.Status.VINCULADO:
        _aplicar_estado(evento, decisao)
    agendar_publicacao(
        empresa_id=decisao.inventario.base.empresa_id if decisao.inventario_id else evento.empresa_id,
        base_id=(
            decisao.inventario.base_id
            if decisao.inventario_id
            else getattr(evento.agente.equipamento,'regional_id',None)
        ),
        recurso='operacoes',
    )
    return decisao


def reprocessar_pendencias_afetadas(chaves):
    """Reavalia somente loja/data/empresa afetadas pela agenda confirmada."""
    chaves = {
        (int(empresa_id), str(loja).strip(), data_operacional)
        for empresa_id, loja, data_operacional in chaves
    }
    if not chaves:
        return {'reprocessadas': 0, 'aplicadas': 0}
    chaves.update({
        (par(e, _politica()), loja, data) for e, loja, data in chaves
        if par(e, _politica()) is not None
    })
    empresa_ids = {chave[0] for chave in chaves}
    queryset = DecisaoVinculoEvento.objects.filter(
        estado_aplicado=False,
        status__in=(
            DecisaoVinculoEvento.Status.PENDENTE_AGENDA,
            DecisaoVinculoEvento.Status.AMBIGUO,
        ),
        evento__empresa_id__in=empresa_ids,
    ).select_related('evento').order_by('processada_em', 'pk')
    reprocessadas = 0
    aplicadas = 0
    for decisao in queryset.iterator(chunk_size=100):
        evento = decisao.evento
        chave = (
            evento.empresa_id,
            evento.loja_snapshot,
            evento.data_operacional_snapshot,
        )
        if chave not in chaves:
            continue
        reprocessadas += 1
        resultado = reprocessar_decisao(decisao)
        aplicadas += int(resultado.estado_aplicado)
    return {'reprocessadas': reprocessadas, 'aplicadas': aplicadas}
