from django.db.models import Count, Exists, OuterRef, Q, Window
from django.utils import timezone
from estoque.permissions import pode_gerenciar_sick, pode_realizar_manutencao_sick
from estoque.policies.compras import ComprasAccessPolicy
from estoque.services.tenant_terminology_service import TenantTerminologyService
from estoque.tenant_features import TenantFeatureService
from .models import (
    Comunicado,
    ComunicadoLeitura,
    Modulo,
    Transferencia,
    Emprestimo,
)


def notificacoes_context(request):

    if not request.user.is_authenticated:
        return {}

    perfil = request.user.perfil
    tenant = getattr(request, 'tenant', None)
    transferencias_habilitadas = TenantFeatureService.user_has_feature(
        request.user,
        Modulo.Codigo.TRANSFERENCIAS,
        tenant=tenant,
    )
    emprestimos_habilitados = TenantFeatureService.user_has_feature(
        request.user,
        Modulo.Codigo.EMPRESTIMOS,
        tenant=tenant,
    )
    chamados_habilitados = TenantFeatureService.user_has_feature(
        request.user,
        Modulo.Codigo.CHAMADOS,
        tenant=tenant,
    )
    insumos_habilitados = TenantFeatureService.user_has_feature(
        request.user,
        Modulo.Codigo.INSUMOS,
        tenant=tenant,
    )

    # ---------------- COMUNICADOS ----------------

    lidos = ComunicadoLeitura.objects.filter(
        usuario=request.user,
        comunicado=OuterRef('pk')
    )

    comunicados_nao_lidos_qs = (

        Comunicado.objects

        .filter(
            ativo=True
        )

        .exclude(
            comunicadooculto__usuario=request.user
        )

        .filter(
            Q(expira_em__isnull=True) |
            Q(expira_em__gt=timezone.now())
        )

        .filter(
            Q(enviar_para_todos=True) |
            Q(usuarios=request.user)
        )

        .annotate(
            lido=Exists(lidos)
        )

        .filter(
            lido=False
        )

        .distinct()
    )

    ultimo_comunicado_nao_lido = (
        comunicados_nao_lidos_qs
        .annotate(total_nao_lidos=Window(expression=Count('pk')))
        .order_by('-criado_em')
        .first()
    )
    comunicados_nao_lidos = (
        ultimo_comunicado_nao_lido.total_nao_lidos
        if ultimo_comunicado_nao_lido else 0
    )

    # ---------------- SOLICITAÇÕES ----------------

    solicitacoes_pendentes = 0

    from insumos.services.solicitacao_service import SolicitacaoConsultaService

    if insumos_habilitados:
        solicitacoes_pendentes = (
            SolicitacaoConsultaService.contar_pendencias_acionaveis(request.user)
        )

    # ---------------- SEPARAÇÃO ----------------

    separacoes_pendentes = 0
    transferencias_pendentes = 0
    if transferencias_habilitadas:
        transferencias = Transferencia.objects.aggregate(
            separacoes=Count(
                'pk',
                filter=Q(
                    regional_origem__in=perfil.regionais.all(),
                    status='PENDENTE',
                ),
            ),
            recebimentos=Count(
                'pk',
                filter=Q(
                    regional_destino__in=perfil.regionais.all(),
                    status='EM_TRANSITO',
                ),
            ),
        )
        separacoes_pendentes = transferencias['separacoes']
        transferencias_pendentes = transferencias['recebimentos']

    # ---------------- EMPRÉSTIMOS ----------------

    emprestimos_recebimento = 0
    emprestimos_devolucao = 0
    emprestimos_confirmacao = 0
    if emprestimos_habilitados:
        emprestimos = Emprestimo.objects.aggregate(
            recebimento=Count(
                'pk',
                filter=Q(
                    regional_destino__in=perfil.regionais.all(),
                    status='AGUARDANDO_RECEBIMENTO',
                ),
            ),
            devolucao=Count(
                'pk',
                filter=Q(
                    regional_destino__in=perfil.regionais.all(),
                    status='EMPRESTADO',
                ),
            ),
            confirmacao=Count(
                'pk',
                filter=Q(
                    regional_origem__in=perfil.regionais.all(),
                    status='AGUARDANDO_CONFIRMACAO_DEVOLUCAO',
                ),
            ),
        )
        emprestimos_recebimento = emprestimos['recebimento']
        emprestimos_devolucao = emprestimos['devolucao']
        emprestimos_confirmacao = emprestimos['confirmacao']
    # ---------------- TOTAL EMPRÉSTIMOS ----------------

    emprestimos_pendentes = (
            emprestimos_recebimento +
            emprestimos_devolucao +
            emprestimos_confirmacao
    )

    # ---------------- CHAMADOS ----------------

    chamados_pendentes = 0
    if chamados_habilitados:
        from chamados.models import Chamado
        from chamados.policies import ChamadoAccessPolicy

        chamados_pendentes = (
            ChamadoAccessPolicy.queryset(request.user)
            .exclude(status__in=[
                Chamado.Status.RESOLVIDO,
                Chamado.Status.ENCERRADO,
                Chamado.Status.CANCELADO,
            ])
            .count()
        )

    # ---------------- TOTAL MENU ----------------

    notificacoes_pendentes = (
            separacoes_pendentes +
            transferencias_pendentes +
            emprestimos_pendentes +
            chamados_pendentes
    )

    return {

        'comunicados_nao_lidos': comunicados_nao_lidos,
        'ultimo_comunicado_nao_lido': ultimo_comunicado_nao_lido,
        'notificacoes_pendentes': notificacoes_pendentes,
        'solicitacoes_pendentes': solicitacoes_pendentes,
        'separacoes_pendentes': separacoes_pendentes,
        'transferencias_pendentes': transferencias_pendentes,
        'emprestimos_recebimento': emprestimos_recebimento,
        'emprestimos_devolucao': emprestimos_devolucao,
        'emprestimos_confirmacao': emprestimos_confirmacao,
        'emprestimos_pendentes': emprestimos_pendentes,
        'chamados_pendentes': chamados_pendentes,
    }

def permissoes_especiais(request):
    if request.user.is_authenticated:
        from chamados.policies import ChamadoAccessPolicy
        from estoque.policies.custodias import CustodiaAccessPolicy
        from estoque.policies.linhas_moveis import LinhasMoveisAccessPolicy
        from insumos.services.indicadores_planejamento_service import (
            IndicadoresPlanejamentoService,
        )
        compras_restrito = ComprasAccessPolicy.restrito(request.user)
        perfil = request.user.perfil
        username = request.user.get_username().strip().lower()
        pode_preencher_checklist = bool(
            perfil.is_admin
            or perfil.is_gestor
            or request.user.has_perm('insumos.preencher_checklists')
        )
        pode_visualizar_checklists = bool(
            perfil.is_admin
            or perfil.is_gestor
            or request.user.has_perm('insumos.visualizar_checklists')
        )
        pode_acessar_checklist = bool(
            pode_preencher_checklist
            or pode_visualizar_checklists
            or any(request.user.has_perm(permissao) for permissao in [
                'insumos.finalizar_checklists', 'insumos.reabrir_checklists',
                'insumos.imprimir_checklists',
                'insumos.visualizar_historico_checklists',
            ])
        )
        return {
            'pode_realizar_manutencao_sick':
                pode_realizar_manutencao_sick(request.user),
            'pode_gerenciar_sick': pode_gerenciar_sick(request.user),
            'pode_visualizar_valores':
                ComprasAccessPolicy.pode_visualizar_valores(request.user),
            'pode_editar_precos':
                ComprasAccessPolicy.pode_editar_precos(request.user),
            'pode_gerenciar_fornecedores':
                ComprasAccessPolicy.pode_gerenciar_fornecedores(request.user),
            'pode_gerenciar_catalogo':
                ComprasAccessPolicy.pode_gerenciar_catalogo(request.user),
            'pode_gerenciar_catalogo_compras':
                ComprasAccessPolicy.pode_gerenciar_catalogo_compras(request.user),
            'pode_gerenciar_aquisicoes':
                ComprasAccessPolicy.pode_gerenciar_aquisicoes(request.user),
            'pode_identificar_recebimentos':
                ComprasAccessPolicy.pode_identificar_recebimentos(request.user),
            'pode_visualizar_planejamento':
                IndicadoresPlanejamentoService.pode_visualizar(request.user),
            'pode_criar_remessa_compra':
                ComprasAccessPolicy.pode_criar_remessa(request.user),
            'compras_restrito': compras_restrito,
            'pode_visualizar_saude_estoque': bool(
                not compras_restrito
                and (
                    request.user.is_superuser
                    or perfil.is_admin
                    or perfil.is_compras_insumos
                    or perfil.is_executivo_insumos
                )
            ),
            'pode_atender_chamados': ChamadoAccessPolicy.pode_atender(request.user),
            'pode_criar_chamado': bool(
                ChamadoAccessPolicy.bases(request.user).exists()
                and not ChamadoAccessPolicy.e_admin(request.user)
            ),
            'pode_dashboard_chamados': ChamadoAccessPolicy.pode_dashboard(request.user),
            'pode_ver_os_operacionais': bool(
                perfil.is_admin or perfil.is_gestor or
                username in {'rafael.ribeiro', 'jose.barboza'}
            ),
            'pode_preencher_checklist': pode_preencher_checklist,
            'pode_visualizar_checklists': pode_visualizar_checklists,
            'pode_acessar_checklist': pode_acessar_checklist,
            'operador_restrito': bool(
                perfil.is_operador
                and not perfil.is_funcional_global
                and username not in {'rafael.ribeiro', 'jose.barboza'}
            ),
            'pode_acessar_linhas_moveis': bool(
                LinhasMoveisAccessPolicy.permite(
                    request.user,
                    LinhasMoveisAccessPolicy.VIEW,
                )
                and LinhasMoveisAccessPolicy.empresas(
                    request.user,
                    scope=getattr(request, 'tenant_scope', None),
                ).exists()
            ),
            'pode_visualizar_custodias': CustodiaAccessPolicy.permite(
                request.user,
                CustodiaAccessPolicy.VIEW,
            ),
            'pode_visualizar_monitoramento': bool(
                request.user.is_superuser
                or request.user.has_perm('monitoramento.visualizar_central')
            ),
            'pode_gerenciar_custodias': CustodiaAccessPolicy.permite(
                request.user,
                CustodiaAccessPolicy.MANAGE,
            ),
        }

    return {
        'pode_realizar_manutencao_sick': False,
        'pode_gerenciar_sick': False,
        'pode_visualizar_valores': False,
        'pode_editar_precos': False,
        'pode_gerenciar_fornecedores': False,
        'pode_gerenciar_catalogo': False,
        'pode_gerenciar_catalogo_compras': False,
        'pode_gerenciar_aquisicoes': False,
        'pode_identificar_recebimentos': False,
        'pode_visualizar_planejamento': False,
        'pode_criar_remessa_compra': False,
        'compras_restrito': False,
        'pode_visualizar_saude_estoque': False,
        'pode_atender_chamados': False,
        'pode_criar_chamado': False,
        'pode_dashboard_chamados': False,
        'pode_ver_os_operacionais': False,
        'pode_preencher_checklist': False,
        'pode_visualizar_checklists': False,
        'pode_acessar_checklist': False,
        'operador_restrito': False,
        'pode_acessar_linhas_moveis': False,
        'pode_visualizar_custodias': False,
        'pode_visualizar_monitoramento': False,
        'pode_gerenciar_custodias': False,
    }


def tenant_features_context(request):
    from estoque.services.documentation_section_service import (
        DocumentationSectionService,
    )
    user = getattr(request, 'user', None)
    tenant = getattr(request, 'tenant', None)
    context = {
        'tenant_features': TenantFeatureService.enabled_features_for_user(
            user,
            tenant=tenant,
        ),
        'tenant_home_url': TenantFeatureService.home_url(user, tenant=tenant),
    }
    context.update(TenantTerminologyService.context_for_request(request))
    context.update(DocumentationSectionService.context_for_request(request))
    return context
