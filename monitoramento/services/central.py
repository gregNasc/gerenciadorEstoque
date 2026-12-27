from dataclasses import dataclass
from datetime import date

from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.utils import timezone

from insumos.models import Inventario
from monitoramento.models import (
    AgenteNotebook,
    AuditoriaDocumentalCiclo,
    CicloMonitoramento,
    EstadoOperacaoMonitorada,
    OcorrenciaMonitoramento,
)
from monitoramento.policies import MonitoramentoPolicy
from monitoramento.services.comunicacao import StatusComunicacao
from monitoramento.services.comunicacao import classificar_comunicacao
from monitoramento.services.tempo_real import versao_para_empresas


STATUS_LABELS = {
    EstadoOperacaoMonitorada.StatusOperacional.AGUARDANDO: 'Aguardando início',
    EstadoOperacaoMonitorada.StatusOperacional.ABERTO: 'Em andamento',
    EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO: 'Finalizado',
    EstadoOperacaoMonitorada.StatusOperacional.REABERTO: 'Reaberto',
    EstadoOperacaoMonitorada.StatusOperacional.INDISPONIVEL: 'Leitura indisponível',
}
COMUNICACAO_LABELS = {
    StatusComunicacao.ONLINE: 'Online',
    StatusComunicacao.ATRASADA: 'Comunicação atrasada',
    StatusComunicacao.OFFLINE: 'Offline',
    StatusComunicacao.SEM_CONTATO: 'Sem contato',
}


def _valor(dados, *chaves, padrao=None):
    for chave in chaves:
        if chave in dados and dados[chave] not in (None, ''):
            return dados[chave]
    return padrao


def _tem_divergencia(dados):
    valor = _valor(
        dados,
        'Divergências e Não Contados',
        'Divergencias e Nao Contados',
        'divergencias_nao_contados',
        'divergencias',
        padrao=0,
    )
    if isinstance(valor, dict):
        return any(bool(item) for item in valor.values())
    if isinstance(valor, (list, tuple, set)):
        return bool(valor)
    if isinstance(valor, str):
        return valor.strip().lower() not in {'', '0', 'não', 'nao', 'false', 'ok'}
    return bool(valor)


def _resumo_carga(dados):
    return {
        'status': _valor(dados, 'Carga dos coletores', 'carga_coletores', padrao='Não informado'),
        'arquivos': _valor(dados, 'Carga · arquivos', 'carga_arquivos', padrao='—'),
        'mc65': _valor(dados, 'Carga · MC-65', 'carga_mc65', padrao='—'),
        'android': _valor(dados, 'Carga · Android', 'carga_android', padrao='—'),
        'atualidade': _valor(dados, 'Carga · atualidade', 'carga_atualidade', padrao='—'),
        'consistencia': _valor(dados, 'Carga · consistência', 'carga_consistencia', padrao='—'),
    }


def mapear_dados_apresentacao(dados, *, total_planejado=None):
    """Normaliza somente a exibição sem alterar o contrato ou o histórico."""
    total_fallback = total_planejado if total_planejado not in (None, '') else '—'
    return {
        'progresso': _valor(
            dados,
            'Progresso estimado',
            'Progresso',
            'progresso',
            'Percentual',
            padrao='—',
        ),
        'total': next((dados[k] for k in ('Total de Peças', 'Total de peças', 'Total', 'total')
                       if str(dados.get(k, '')).strip().isdecimal()), total_fallback),
        'carga': _resumo_carga(dados),
    }


def secoes_detalhe(linha):
    estado = linha['estado']
    dados = estado.dados_atuais if estado else {}
    auditoria = linha['auditoria']
    relatorios = auditoria.detalhes if auditoria else dados
    total_pdf = _valor(relatorios, 'Total de Peças', padrao='—')
    if str(total_pdf).strip().isdecimal():
        total_pdf = '—'
    carga = linha['carga']

    def campos(fonte, *chaves):
        return [(chave, _valor(fonte, chave, padrao='—')) for chave in chaves]

    return (
        ('Etapas do inventário', campos(
            dados, 'Status Collect', 'Cadastro', 'Início', 'Divergências e Não Contados',
            'Finalização', 'Arquivo Final local', 'Arquivo do ciclo',
            'Indicador do Collect', 'Regra OXXO',
        )),
        ('Contagem e equipe', campos(
            dados, 'TAGs fechadas / mapeadas', 'Eliminadas', 'Transmissões',
            'Coletores', 'Conferentes', 'Última transmissão',
        )),
        ('Relatórios da loja', [
            *campos(relatorios, 'Ruptura Geral'),
            ('Total de Peças (PDF)', total_pdf),
            *campos(
                relatorios, 'Resumo Divergências', 'Resumo Final',
                'Top Ganhos e Perdas', 'Arquivos de outra loja', 'Outros arquivos',
            ),
        ]),
        ('Validação do cadastro', campos(
            dados, 'Verificação do cadastro', 'Cadastro × TXT', 'Sequência OXXO',
            'Sequência importada', 'Loja importada',
        )),
        ('Carga dos coletores', [
            ('Carga dos coletores', carga['status']),
            ('Arquivos', carga['arquivos']),
            ('MC-65', carga['mc65']),
            ('Android', carga['android']),
            ('Última alteração', _valor(dados, 'Carga · última alteração', padrao='—')),
            ('Registros', _valor(dados, 'Carga · registros', padrao='—')),
            ('Consistência', carga['consistencia']),
            ('Atualidade', carga['atualidade']),
            ('Geração observada', _valor(dados, 'Carga · geração observada', padrao='—')),
            ('Vínculo operacional', _valor(dados, 'Carga · vínculo operacional', padrao='—')),
            ('Transferência física', _valor(dados, 'Carga · transferência física', padrao='—')),
            ('Motivo', _valor(dados, 'Carga · motivo', padrao='—')),
        ]),
    )


@dataclass
class CentralResultado:
    pagina: object
    indicadores: dict
    filtros: dict
    opcoes: dict
    notebooks: list
    atualizado_em: object
    query_base: str = ''
    ocorrencias: tuple = ()
    versao: int = 0
    pode_cientificar: bool = False
    data_operacional: object = None


class CentralMonitoramentoService:
    POR_PAGINA = 25

    @classmethod
    def queryset_visivel(cls, user):
        qs = Inventario.objects.filter(cliente__sigla__iexact='OXX', tipo__iexact='T')
        qs = MonitoramentoPolicy.inventarios(user, qs)
        ciclos = CicloMonitoramento.objects.select_related('auditoria_documental').order_by('numero')
        return (
            qs.select_related(
                'cliente', 'base__empresa', 'lider_usuario',
                'estado_monitoramento__agente_atual__equipamento__regional',
                'estado_monitoramento__ultimo_evento_aplicado',
            )
            .prefetch_related(Prefetch('ciclos_monitoramento', queryset=ciclos))
            .distinct()
        )

    @classmethod
    def _aplicar_filtros_banco(cls, qs, params):
        if params.get('empresa'):
            qs = qs.filter(base__empresa_id=params['empresa'])
        if params.get('base'):
            qs = qs.filter(base_id=params['base'])
        if params.get('loja'):
            qs = qs.filter(loja__icontains=params['loja'].strip())
        if params.get('data_inicio'):
            qs = qs.filter(data_inicio__gte=params['data_inicio'])
        if params.get('data_fim'):
            qs = qs.filter(data_inicio__lte=params['data_fim'])
        if params.get('supervisor'):
            termo = params['supervisor'].strip()
            qs = qs.filter(
                Q(lider__icontains=termo)
                | Q(lider_usuario__first_name__icontains=termo)
                | Q(lider_usuario__last_name__icontains=termo)
                | Q(lider_usuario__username__icontains=termo)
            )
        if params.get('patrimonio'):
            qs = qs.filter(
                estado_monitoramento__agente_atual__equipamento__patrimonio__icontains=(
                    params['patrimonio'].strip()
                )
            )
        return qs

    @classmethod
    def _linha(cls, inventario, agora):
        try:
            estado = inventario.estado_monitoramento
        except EstadoOperacaoMonitorada.DoesNotExist:
            estado = None
        ciclos = list(inventario.ciclos_monitoramento.all())
        ciclo_atual = None
        if estado:
            ciclo_atual = next((c for c in ciclos if c.numero == estado.ciclo_atual), None)
        if ciclo_atual is None and ciclos:
            ciclo_atual = ciclos[-1]
        auditoria = None
        if ciclo_atual:
            try:
                auditoria = ciclo_atual.auditoria_documental
            except AuditoriaDocumentalCiclo.DoesNotExist:
                pass
        dados = estado.dados_atuais if estado else {}
        apresentacao = mapear_dados_apresentacao(
            dados,
            total_planejado=inventario.total_pecas,
        )
        status = estado.status_operacional if estado else EstadoOperacaoMonitorada.StatusOperacional.AGUARDANDO
        comunicacao = estado.status_comunicacao(agora=agora) if estado else StatusComunicacao.SEM_CONTATO
        finalizado = status == EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO
        docs_pendentes = bool(
            auditoria and (
                auditoria.relatorios_presentes < 5
                or auditoria.pastas_presentes < 6
                or auditoria.arquivos_finais_presentes < 3
            )
        )
        reabertura = bool((estado and estado.ciclo_atual > 1) or len(ciclos) > 1)
        divergencia = _tem_divergencia(dados)
        agente = estado.agente_atual if estado else None
        equipamento = agente.equipamento if agente else None
        lider = (inventario.lider or '').strip()
        if not lider and inventario.lider_usuario_id:
            lider = inventario.lider_usuario.get_full_name() or inventario.lider_usuario.get_username()
        critico = bool((estado and estado.alerta_comunicacao_critico(agora=agora)) or docs_pendentes)
        return {
            'inventario': inventario,
            'estado': estado,
            'status': status,
            'status_label': STATUS_LABELS.get(status, status),
            'comunicacao': comunicacao,
            'comunicacao_label': COMUNICACAO_LABELS[comunicacao],
            'finalizado': finalizado,
            'sem_leitura': not bool(estado and estado.primeira_leitura_em),
            'em_andamento': status in {
                EstadoOperacaoMonitorada.StatusOperacional.ABERTO,
                EstadoOperacaoMonitorada.StatusOperacional.REABERTO,
            },
            'divergencia': divergencia,
            'reabertura': reabertura,
            'envio_original': bool(estado and estado.envio_original_confirmado),
            'docs_pendentes': docs_pendentes,
            'auditoria': auditoria,
            'ciclo': ciclo_atual,
            'ciclos': ciclos,
            'agente': agente,
            'equipamento': equipamento,
            'lider': lider or '—',
            'progresso': apresentacao['progresso'],
            'total': apresentacao['total'],
            'carga': apresentacao['carga'],
            'critico': critico,
            'ultima_leitura': estado.ultima_leitura_valida_em if estado else None,
        }

    @classmethod
    def _filtrar_linhas(cls, linhas, params):
        status = params.get('status', '').upper()
        comunicacao = params.get('comunicacao', '').upper()
        ocorrencia = params.get('ocorrencia', '').lower()
        if status:
            linhas = [linha for linha in linhas if linha['status'] == status]
        if comunicacao:
            linhas = [linha for linha in linhas if linha['comunicacao'] == comunicacao]
        predicados = {
            'sem_leitura': lambda x: x['sem_leitura'],
            'em_andamento': lambda x: x['em_andamento'],
            'divergencias': lambda x: x['divergencia'],
            'finalizados': lambda x: x['finalizado'],
            'reabertura': lambda x: x['reabertura'],
            'envio_original': lambda x: x['envio_original'],
            'pendencia_documental': lambda x: x['docs_pendentes'],
            'sem_comunicacao': lambda x: x['comunicacao'] == StatusComunicacao.OFFLINE,
            'criticos': lambda x: x['critico'],
        }
        if ocorrencia in predicados:
            linhas = [linha for linha in linhas if predicados[ocorrencia](linha)]
        return linhas

    @classmethod
    def consultar(cls, user, params):
        from urllib.parse import urlencode

        agora = timezone.now()
        visivel = cls.queryset_visivel(user)
        opcoes = {
            'empresas': list(visivel.values('base__empresa_id', 'base__empresa__nome').distinct().order_by('base__empresa__nome')),
            'bases': list(visivel.values('base_id', 'base__nome').distinct().order_by('base__nome')),
        }
        qs = cls._aplicar_filtros_banco(visivel, params)
        linhas_todas = [cls._linha(inventario, agora) for inventario in qs]
        agentes_offline = {
            linha['agente'].pk for linha in linhas_todas
            if linha['agente'] and linha['comunicacao'] == StatusComunicacao.OFFLINE
        }
        indicadores = {
            'programados': len(linhas_todas),
            'sem_leitura': sum(x['sem_leitura'] for x in linhas_todas),
            'em_andamento': sum(x['em_andamento'] for x in linhas_todas),
            'divergencias': sum(x['divergencia'] for x in linhas_todas),
            'finalizados': sum(x['finalizado'] for x in linhas_todas),
            'reabertura': sum(x['reabertura'] for x in linhas_todas),
            'envio_original': sum(x['envio_original'] for x in linhas_todas),
            'pendencia_documental': sum(x['docs_pendentes'] for x in linhas_todas),
            'sem_comunicacao': len(agentes_offline),
            'alertas_criticos': 0,
        }
        inventarios_ids = [linha['inventario'].pk for linha in linhas_todas]
        ocorrencias_qs = MonitoramentoPolicy.ocorrencias(
            user,
            OcorrenciaMonitoramento.objects.filter(
                inventario_id__in=inventarios_ids,
                status__in=(
                    OcorrenciaMonitoramento.Status.ABERTA,
                    OcorrenciaMonitoramento.Status.CIENTE,
                ),
            ).select_related('inventario__base', 'agente__equipamento'),
        )
        indicadores['alertas_criticos'] = ocorrencias_qs.filter(
            severidade=OcorrenciaMonitoramento.Severidade.CRITICA,
        ).count()
        ocorrencias = tuple(ocorrencias_qs.order_by('-severidade', '-ultima_observacao_em')[:20])
        linhas = cls._filtrar_linhas(linhas_todas, params)
        linhas.sort(key=lambda x: (
            not x['critico'], not x['em_andamento'],
            -x['inventario'].data_inicio.toordinal(), x['inventario'].loja, x['inventario'].pk,
        ))
        pagina = Paginator(linhas, cls.POR_PAGINA).get_page(params.get('pagina') or 1)
        agentes = MonitoramentoPolicy.agentes(
            user,
            AgenteNotebook.objects.select_related('equipamento__regional__empresa').order_by('numero_serie_snapshot'),
        )
        notebooks = []
        for agente in agentes:
            status_com = classificar_comunicacao(
                ultimo_contato=agente.ultimo_contato,
                agora=agora,
            )
            notebooks.append({'agente': agente, 'status': status_com, 'status_label': COMUNICACAO_LABELS[status_com]})
        return CentralResultado(
            pagina=pagina,
            indicadores=indicadores,
            filtros=dict(params),
            opcoes=opcoes,
            notebooks=notebooks,
            atualizado_em=agora,
            query_base=urlencode({
                chave: valor for chave, valor in params.items()
                if valor and chave not in {'pagina', 'ocorrencia'}
            }),
            ocorrencias=ocorrencias,
            versao=versao_para_empresas(
                {linha['inventario'].base.empresa_id for linha in linhas_todas}
            ),
            pode_cientificar=MonitoramentoPolicy.permite(
                user, 'monitoramento.cientificar_ocorrencia',
            ),
            data_operacional=(
                date.fromisoformat(params['data_inicio'])
                if params.get('data_inicio') == params.get('data_fim')
                and params.get('data_inicio') else None
            ),
        )
