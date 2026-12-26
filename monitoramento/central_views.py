from urllib.parse import urlsplit

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.dateparse import parse_date
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from monitoramento.models import (
    AgenteNotebook,
    DecisaoVinculoEvento,
    EventoMonitoramento,
    OcorrenciaMonitoramento,
)
from monitoramento.policies import MonitoramentoPolicy
from monitoramento.services.central import CentralMonitoramentoService, secoes_detalhe
from monitoramento.services.ocorrencias import marcar_ciencia
from monitoramento.services.tempo_real import agendar_publicacao


PERMISSAO_CENTRAL = 'monitoramento.visualizar_central'
PERMISSAO_HISTORICO = 'monitoramento.visualizar_historico'


def _exigir(permissao):
    def decorator(view):
        @login_required
        def wrapped(request, *args, **kwargs):
            if not MonitoramentoPolicy.permite(request.user, permissao):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


def _parametros(request):
    permitidos = {
        'empresa', 'base', 'loja', 'data_inicio', 'data_fim', 'supervisor',
        'status', 'comunicacao', 'patrimonio', 'ocorrencia', 'pagina',
    }
    params = {chave: request.GET.get(chave, '').strip() for chave in permitidos}
    for chave in ('data_inicio', 'data_fim'):
        if params[chave] and parse_date(params[chave]) is None:
            params[chave] = ''
    if not request.GET:
        hoje = timezone.localdate().isoformat()
        params['data_inicio'] = hoje
        params['data_fim'] = hoje
    return params


def _contexto_central(request):
    resultado = CentralMonitoramentoService.consultar(request.user, _parametros(request))
    caminho = reverse('monitoramento:central')
    consulta = request.GET.urlencode()
    retorno_central = f'{caminho}?{consulta}' if consulta else caminho
    return {'central': resultado, 'retorno_central': retorno_central}


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def central(request):
    return render(request, 'monitoramento/central.html', _contexto_central(request))


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def central_dados(request):
    contexto = _contexto_central(request)
    html = render_to_string(
        'monitoramento/_central_conteudo.html', contexto, request=request,
    )
    return JsonResponse({
        'html': html,
        'atualizado_em': contexto['central'].atualizado_em.isoformat(),
        'versao': contexto['central'].versao,
    })


def _inventario_visivel(request, inventario_id):
    return get_object_or_404(
        CentralMonitoramentoService.queryset_visivel(request.user),
        pk=inventario_id,
    )


def _retorno_seguro(request):
    retorno = request.GET.get('retorno', '')
    partes = urlsplit(retorno)
    caminho_central = reverse('monitoramento:central')
    if not partes.scheme and not partes.netloc and retorno.startswith(caminho_central):
        return retorno
    return caminho_central


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def operacao_detalhe(request, inventario_id):
    inventario = _inventario_visivel(request, inventario_id)
    linha = CentralMonitoramentoService._linha(
        inventario,
        timezone.now(),
    )
    eventos = []
    pode_historico = MonitoramentoPolicy.permite(request.user, PERMISSAO_HISTORICO)
    if pode_historico:
        eventos = list(
            MonitoramentoPolicy.eventos(
                request.user,
                EventoMonitoramento.objects.filter(
                    Q(inventario=inventario)
                    | Q(decisao_vinculo__inventario=inventario),
                ).select_related('agente', 'ciclo', 'decisao_vinculo'),
            ).order_by('-observado_em', '-pk')[:20]
        )
    return render(request, 'monitoramento/detalhe.html', {
        'linha': linha,
        'inventario': inventario,
        'secoes': secoes_detalhe(linha),
        'eventos': eventos,
        'pode_historico': pode_historico,
        'retorno': _retorno_seguro(request),
    })


@require_GET
@_exigir(PERMISSAO_HISTORICO)
def operacao_historico(request, inventario_id):
    inventario = _inventario_visivel(request, inventario_id)
    qs = MonitoramentoPolicy.eventos(
        request.user,
        EventoMonitoramento.objects.filter(
            Q(inventario=inventario) | Q(decisao_vinculo__inventario=inventario)
        ).select_related('agente', 'ciclo'),
    ).order_by('-observado_em', '-pk')
    pagina = Paginator(qs, 50).get_page(request.GET.get('pagina') or 1)
    return JsonResponse({
        'resultados': [{
            'id': str(evento.evento),
            'tipo': evento.get_tipo_display(),
            'situacao': evento.get_situacao_display(),
            'observado_em': evento.observado_em.isoformat(),
            'ciclo': evento.ciclo_declarado,
            'mudancas': evento.mudancas if evento.empresa_id == inventario.base.empresa_id else [],
        } for evento in pagina],
        'pagina': pagina.number,
        'paginas': pagina.paginator.num_pages,
        'total': pagina.paginator.count,
    })


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def notebooks(request):
    central_resultado = CentralMonitoramentoService.consultar(request.user, _parametros(request))
    return render(request, 'monitoramento/notebooks.html', {'central': central_resultado})


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def pendencias(request):
    decisoes = MonitoramentoPolicy.decisoes(
        request.user,
        DecisaoVinculoEvento.objects.exclude(
            status=DecisaoVinculoEvento.Status.VINCULADO,
        ).select_related('evento__agente', 'inventario'),
    ).order_by('-processada_em', '-pk')
    pagina = Paginator(decisoes, 50).get_page(request.GET.get('pagina') or 1)
    return render(request, 'monitoramento/pendencias.html', {'pagina': pagina})


@require_GET
@_exigir(PERMISSAO_CENTRAL)
def ocorrencias(request):
    qs = MonitoramentoPolicy.ocorrencias(
        request.user,
        OcorrenciaMonitoramento.objects.select_related(
            'inventario__base', 'agente__equipamento', 'ciente_por',
        ),
    )
    if request.GET.get('situacao') == 'encerradas':
        qs = qs.filter(status=OcorrenciaMonitoramento.Status.RESOLVIDA)
    else:
        qs = qs.exclude(status=OcorrenciaMonitoramento.Status.RESOLVIDA)
    pagina = Paginator(qs.order_by('-ultima_observacao_em', '-pk'), 50).get_page(
        request.GET.get('pagina') or 1
    )
    return render(request, 'monitoramento/ocorrencias.html', {
        'pagina': pagina,
        'situacao': request.GET.get('situacao', 'ativas'),
        'pode_cientificar': MonitoramentoPolicy.permite(
            request.user, 'monitoramento.cientificar_ocorrencia',
        ),
    })


@require_POST
@_exigir('monitoramento.cientificar_ocorrencia')
def ocorrencia_ciencia(request, ocorrencia_id):
    ocorrencia = get_object_or_404(
        MonitoramentoPolicy.ocorrencias(
            request.user,
            OcorrenciaMonitoramento.objects.select_related('inventario__base'),
        ),
        pk=ocorrencia_id,
    )
    ocorrencia, mudou = marcar_ciencia(ocorrencia, usuario=request.user)
    if mudou and ocorrencia.inventario_id:
        agendar_publicacao(
            empresa_id=ocorrencia.empresa_id,
            base_id=ocorrencia.inventario.base_id,
            recurso='ocorrencias',
        )
    retorno = request.POST.get('retorno') or reverse('monitoramento:ocorrencias')
    partes = urlsplit(retorno)
    if partes.scheme or partes.netloc or not retorno.startswith('/monitoramento/'):
        retorno = reverse('monitoramento:ocorrencias')
    from django.shortcuts import redirect
    return redirect(retorno)
