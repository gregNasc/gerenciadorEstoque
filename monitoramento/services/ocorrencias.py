from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from monitoramento.models import (
    AuditoriaDocumentalCiclo,
    EstadoOperacaoMonitorada,
    HistoricoOcorrenciaMonitoramento,
    OcorrenciaMonitoramento,
)
from monitoramento.services.comunicacao import StatusComunicacao
from monitoramento.services.tempo_real import agendar_publicacao


REGRAS_AUTOMATICAS = {
    'COMUNICACAO', 'BASE_DIVERGENTE', 'DOCUMENTOS', 'CARGA_COLETORES',
}


def _historico(ocorrencia, acao, *, autor=None):
    HistoricoOcorrenciaMonitoramento.objects.create(
        ocorrencia=ocorrencia,
        acao=acao,
        severidade=ocorrencia.severidade,
        evidencia=ocorrencia.evidencia,
        autor=autor,
    )


@transaction.atomic
def observar_ocorrencia(
    *, empresa_id, regra, entidade_tipo, entidade_chave, severidade, titulo,
    evidencia, inventario=None, agente=None, ciclo=None, agora=None,
):
    agora = agora or timezone.now()
    ciclo_ref = getattr(ciclo, 'numero', 0) or 0
    filtro = dict(
        empresa_id=empresa_id,
        regra=regra,
        entidade_tipo=entidade_tipo,
        entidade_chave=str(entidade_chave),
        ciclo_referencia=ciclo_ref,
        status__in=(
            OcorrenciaMonitoramento.Status.ABERTA,
            OcorrenciaMonitoramento.Status.CIENTE,
        ),
    )
    ocorrencia = OcorrenciaMonitoramento.objects.select_for_update().filter(**filtro).first()
    if ocorrencia is None:
        episodio = (
            OcorrenciaMonitoramento.objects.filter(
                empresa_id=empresa_id, regra=regra,
                entidade_tipo=entidade_tipo, entidade_chave=str(entidade_chave),
                ciclo_referencia=ciclo_ref,
            ).aggregate(valor=Max('episodio'))['valor'] or 0
        ) + 1
        try:
            with transaction.atomic():
                ocorrencia = OcorrenciaMonitoramento.objects.create(
                    empresa_id=empresa_id, regra=regra,
                    entidade_tipo=entidade_tipo, entidade_chave=str(entidade_chave),
                    ciclo_referencia=ciclo_ref, episodio=episodio,
                    severidade=severidade, titulo=titulo, evidencia=evidencia,
                    inventario=inventario, agente=agente, ciclo=ciclo,
                    primeira_observacao_em=agora, ultima_observacao_em=agora,
                )
        except IntegrityError:
            ocorrencia = OcorrenciaMonitoramento.objects.select_for_update().get(**filtro)
        else:
            _historico(ocorrencia, 'ABERTA')
            return ocorrencia, True
    alterada = ocorrencia.severidade != severidade or ocorrencia.evidencia != evidencia
    ocorrencia.ultima_observacao_em = agora
    campos = ['ultima_observacao_em', 'atualizada_em']
    if alterada:
        ocorrencia.severidade = severidade
        ocorrencia.evidencia = evidencia
        ocorrencia.titulo = titulo
        campos.extend(('severidade', 'evidencia', 'titulo'))
    ocorrencia.save(update_fields=campos)
    if alterada:
        _historico(ocorrencia, 'ATUALIZADA')
    return ocorrencia, alterada


@transaction.atomic
def resolver_ocorrencia(ocorrencia, *, motivo, agora=None, autor=None):
    ocorrencia = OcorrenciaMonitoramento.objects.select_for_update().get(pk=ocorrencia.pk)
    if ocorrencia.status == OcorrenciaMonitoramento.Status.RESOLVIDA:
        return ocorrencia, False
    ocorrencia.status = OcorrenciaMonitoramento.Status.RESOLVIDA
    ocorrencia.resolvida_em = agora or timezone.now()
    ocorrencia.motivo_resolucao = motivo
    ocorrencia.save(update_fields=(
        'status', 'resolvida_em', 'motivo_resolucao', 'atualizada_em',
    ))
    _historico(ocorrencia, 'RESOLVIDA', autor=autor)
    return ocorrencia, True


@transaction.atomic
def marcar_ciencia(ocorrencia, *, usuario, agora=None):
    ocorrencia = OcorrenciaMonitoramento.objects.select_for_update().get(pk=ocorrencia.pk)
    if ocorrencia.status == OcorrenciaMonitoramento.Status.RESOLVIDA:
        return ocorrencia, False
    if ocorrencia.status == OcorrenciaMonitoramento.Status.CIENTE:
        return ocorrencia, False
    ocorrencia.status = OcorrenciaMonitoramento.Status.CIENTE
    ocorrencia.ciente_em = agora or timezone.now()
    ocorrencia.ciente_por = usuario
    ocorrencia.save(update_fields=('status', 'ciente_em', 'ciente_por', 'atualizada_em'))
    _historico(ocorrencia, 'CIENTE', autor=usuario)
    return ocorrencia, True


def _grupo_completo(valor, esperado):
    texto = str(valor or '').strip().lower()
    return texto.startswith(f'{esperado}/{esperado}') or texto in {
        'completo', 'completa', 'presença atendida', 'presenca atendida',
    }


def avaliar_ocorrencias(*, agora=None):
    agora = agora or timezone.now()
    if not cache.add('monitoramento:avaliador:lock', '1', timeout=55):
        return {'avaliadas': 0, 'alteradas': 0, 'concorrente': True}
    alteradas = 0
    avaliadas = 0
    ativas = set()
    bases_alteradas = set()
    try:
        estados = EstadoOperacaoMonitorada.objects.select_related(
            'inventario__base', 'agente_atual__equipamento__regional', 'ultimo_evento_aplicado',
        ).iterator(chunk_size=100)
        for estado in estados:
            avaliadas += 1
            inventario = estado.inventario
            agente = estado.agente_atual
            finalizado = estado.status_operacional == estado.StatusOperacional.FINALIZADO
            ciclo_obj = inventario.ciclos_monitoramento.filter(numero=estado.ciclo_atual).first()
            comunicacao = estado.status_comunicacao(agora=agora)
            if (agente or estado.emprestado) and not finalizado and comunicacao in {
                StatusComunicacao.ATRASADA, StatusComunicacao.OFFLINE,
            }:
                severidade = (
                    OcorrenciaMonitoramento.Severidade.CRITICA
                    if comunicacao == StatusComunicacao.OFFLINE
                    else OcorrenciaMonitoramento.Severidade.AVISO
                )
                ocorrencia, mudou = observar_ocorrencia(
                    empresa_id=estado.empresa_id, regra='COMUNICACAO',
                    entidade_tipo='AGENTE' if agente else 'INVENTARIO',
                    entidade_chave=agente.pk if agente else inventario.pk,
                    severidade=severidade,
                    titulo='Notebook offline' if comunicacao == StatusComunicacao.OFFLINE else 'Comunicação atrasada',
                    evidencia={'status': comunicacao, 'ultimo_contato': estado._contato_operacao().isoformat() if estado._contato_operacao() else None},
                    inventario=inventario, agente=agente, ciclo=ciclo_obj, agora=agora,
                )
                ativas.add(ocorrencia.pk); alteradas += int(mudou)
                if mudou:
                    bases_alteradas.add((estado.empresa_id, inventario.base_id))
            if estado.emprestado or (agente and agente.equipamento_id and agente.equipamento.regional_id != inventario.base_id):
                ocorrencia, mudou = observar_ocorrencia(
                    empresa_id=estado.empresa_id, regra='BASE_DIVERGENTE',
                    entidade_tipo='INVENTARIO', entidade_chave=inventario.pk,
                    severidade=OcorrenciaMonitoramento.Severidade.INFORMATIVA,
                    titulo='Equipamento emprestado' if estado.emprestado else 'Notebook de outra base',
                    evidencia={'base_operacao_id': inventario.base_id, 'base_notebook_id': agente.equipamento.regional_id if agente and agente.equipamento_id else None},
                    inventario=inventario, agente=agente, ciclo=ciclo_obj, agora=agora,
                )
                ativas.add(ocorrencia.pk); alteradas += int(mudou)
                if mudou:
                    bases_alteradas.add((estado.empresa_id, inventario.base_id))
            auditoria = AuditoriaDocumentalCiclo.objects.filter(ciclo=ciclo_obj).first() if ciclo_obj else None
            if auditoria and (
                auditoria.relatorios_presentes < 5 or auditoria.pastas_presentes < 6
                or auditoria.arquivos_finais_presentes < 3
            ):
                ocorrencia, mudou = observar_ocorrencia(
                    empresa_id=estado.empresa_id, regra='DOCUMENTOS',
                    entidade_tipo='INVENTARIO', entidade_chave=inventario.pk,
                    severidade=OcorrenciaMonitoramento.Severidade.AVISO,
                    titulo='Pendência documental do ciclo',
                    evidencia={'relatorios': auditoria.relatorios_presentes, 'pastas': auditoria.pastas_presentes, 'arquivos_finais': auditoria.arquivos_finais_presentes},
                    inventario=inventario, agente=agente, ciclo=ciclo_obj, agora=agora,
                )
                ativas.add(ocorrencia.pk); alteradas += int(mudou)
                if mudou:
                    bases_alteradas.add((estado.empresa_id, inventario.base_id))
            dados = estado.dados_atuais or {}
            carga_reportada = any(chave.startswith('Carga ·') or chave == 'Carga dos coletores' for chave in dados)
            carga_completa = _grupo_completo(dados.get('Carga · MC-65'), 2) or _grupo_completo(dados.get('Carga · Android'), 4)
            if carga_reportada and not carga_completa and not finalizado:
                ocorrencia, mudou = observar_ocorrencia(
                    empresa_id=estado.empresa_id, regra='CARGA_COLETORES',
                    entidade_tipo='INVENTARIO', entidade_chave=inventario.pk,
                    severidade=OcorrenciaMonitoramento.Severidade.AVISO,
                    titulo='Carga dos coletores incompleta',
                    evidencia={'mc65': dados.get('Carga · MC-65'), 'android': dados.get('Carga · Android')},
                    inventario=inventario, agente=agente, ciclo=ciclo_obj, agora=agora,
                )
                ativas.add(ocorrencia.pk); alteradas += int(mudou)
                if mudou:
                    bases_alteradas.add((estado.empresa_id, inventario.base_id))

        pendentes = OcorrenciaMonitoramento.objects.filter(
            regra__in=REGRAS_AUTOMATICAS,
            status__in=(OcorrenciaMonitoramento.Status.ABERTA, OcorrenciaMonitoramento.Status.CIENTE),
        ).exclude(pk__in=ativas)
        for ocorrencia in pendentes:
            _, mudou = resolver_ocorrencia(ocorrencia, motivo='Condição não observada na avaliação atual', agora=agora)
            alteradas += int(mudou)
            if mudou and ocorrencia.inventario_id:
                bases_alteradas.add((
                    ocorrencia.empresa_id,
                    ocorrencia.inventario.base_id,
                ))
        for empresa_id, base_id in bases_alteradas:
            agendar_publicacao(
                empresa_id=empresa_id,
                base_id=base_id,
                recurso='ocorrencias',
            )
        return {'avaliadas': avaliadas, 'alteradas': alteradas, 'concorrente': False}
    finally:
        cache.delete('monitoramento:avaliador:lock')
