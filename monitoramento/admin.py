from django.contrib import admin

from monitoramento.models import (
    AgenteNotebook,
    AuditoriaCredencialAgente,
    AuditoriaDocumentalCiclo,
    CicloMonitoramento,
    EstadoOperacaoMonitorada,
    EventoMonitoramento,
    DecisaoVinculoEvento,
    IdentidadeOperacaoMonitorada,
)
from monitoramento.policies import MonitoramentoPolicy


class MonitoramentoAdminSeguro(admin.ModelAdmin):
    """Mantém o admin técnico somente leitura e dentro do escopo oficial."""

    policy_method = None

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.user.is_superuser:
            return queryset
        return getattr(MonitoramentoPolicy, self.policy_method)(
            request.user,
            queryset,
        )

    def has_add_permission(self, request):
        return bool(request.user.is_superuser)

    def has_change_permission(self, request, obj=None):
        return bool(request.user.is_superuser)

    def has_delete_permission(self, request, obj=None):
        return bool(request.user.is_superuser)


@admin.register(AgenteNotebook)
class AgenteNotebookAdmin(MonitoramentoAdminSeguro):
    policy_method = 'agentes'
    list_display = (
        'numero_serie_snapshot', 'empresa', 'equipamento', 'ativo',
        'ultimo_contato', 'versao_agente',
    )
    list_filter = ('ativo', 'empresa')
    search_fields = (
        'numero_serie_snapshot', 'equipamento__patrimonio',
        'equipamento__codigo',
    )
    readonly_fields = ('chave_hash', 'credencial_emitida_em', 'criado_em', 'atualizado_em')


@admin.register(IdentidadeOperacaoMonitorada)
class IdentidadeOperacaoMonitoradaAdmin(MonitoramentoAdminSeguro):
    policy_method = 'identidades'
    list_display = (
        'inventario', 'empresa', 'loja', 'data_operacional', 'tipo',
        'sequencia_oxxo', 'fonte', 'confirmada',
    )
    list_filter = ('fonte', 'confirmada', 'empresa')
    search_fields = ('loja', 'sequencia_oxxo', 'cliente__sigla')


@admin.register(CicloMonitoramento)
class CicloMonitoramentoAdmin(MonitoramentoAdminSeguro):
    policy_method = 'ciclos'
    list_display = (
        'inventario', 'numero', 'empresa', 'aberto_em', 'reaberto_em',
        'finalizado_em', 'envio_original_confirmado',
    )
    list_filter = ('empresa', 'envio_original_confirmado')


@admin.register(EventoMonitoramento)
class EventoMonitoramentoAdmin(MonitoramentoAdminSeguro):
    policy_method = 'eventos'
    list_display = (
        'evento', 'empresa', 'agente', 'inventario', 'tipo', 'situacao',
        'observado_em', 'recebido_em',
    )
    list_filter = ('tipo', 'situacao', 'empresa')
    search_fields = (
        'evento', 'numero_serie_snapshot', 'patrimonio_snapshot',
        'loja_snapshot', 'sequencia_oxxo',
    )
    readonly_fields = ('evento', 'recebido_em')


@admin.register(EstadoOperacaoMonitorada)
class EstadoOperacaoMonitoradaAdmin(MonitoramentoAdminSeguro):
    policy_method = 'estados'
    list_display = (
        'inventario', 'empresa', 'status_operacional', 'ciclo_atual',
        'agente_atual', 'ultima_leitura_valida_em',
    )
    list_filter = ('status_operacional', 'empresa')


@admin.register(AuditoriaDocumentalCiclo)
class AuditoriaDocumentalCicloAdmin(MonitoramentoAdminSeguro):
    policy_method = 'auditorias'
    list_display = (
        'ciclo', 'relatorios_presentes', 'pastas_presentes',
        'arquivos_finais_presentes', 'observado_em',
    )


@admin.register(DecisaoVinculoEvento)
class DecisaoVinculoEventoAdmin(MonitoramentoAdminSeguro):
    policy_method = 'decisoes'
    list_display = (
        'evento', 'status', 'inventario', 'ciclo', 'estado_aplicado',
        'tentativas', 'processada_em',
    )
    list_filter = ('status', 'estado_aplicado', 'referencia_independente')


@admin.register(AuditoriaCredencialAgente)
class AuditoriaCredencialAgenteAdmin(MonitoramentoAdminSeguro):
    policy_method = 'auditorias_credencial'
    list_display = ('agente', 'acao', 'realizado_por', 'criado_em')
    list_filter = ('acao',)
