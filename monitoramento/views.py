from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from monitoramento.services.autenticacao import ErroAutenticacao, autenticar_agente
from monitoramento.services.contrato import (
    ErroContrato,
    carregar_json,
    validar_evento,
    validar_identificacao,
)
from monitoramento.services.ingestao import ConflitoEvento, ingerir_evento
from monitoramento.models import DecisaoVinculoEvento, EstadoOperacaoMonitorada
from monitoramento.services.tempo_real import agendar_publicacao


def _erro(codigo, status, *, retry_after=None):
    response = JsonResponse({'erro': codigo}, status=status)
    if retry_after is not None:
        response['Retry-After'] = str(retry_after)
    return response


def _exigir_https(request):
    if not request.is_secure():
        raise ErroAutenticacao('https_obrigatorio', status=403)


def _limitar(agente, operacao, limite):
    janela = int(timezone.now().timestamp() // 60)
    chave = f'monitoramento:rate:{operacao}:{agente.pk}:{janela}'
    if cache.add(chave, 1, timeout=65):
        return
    try:
        quantidade = cache.incr(chave)
    except ValueError:
        cache.set(chave, 1, timeout=65)
        quantidade = 1
    if quantidade > limite:
        raise ErroContrato(
            'limite_excedido',
            'Limite de requisições excedido.',
            status=429,
        )


def _resposta_identificacao(agente, confirmado_em):
    equipamento = agente.equipamento
    resposta = {
        'numero_serie': agente.numero_serie_snapshot,
        'patrimonio': getattr(equipamento,'patrimonio','') or '',
        'base': equipamento.regional.nome if equipamento else 'Não cadastrado',
        'base_id': getattr(equipamento,'regional_id',None),
        'modelo': equipamento.produto.modelo if equipamento and getattr(equipamento,"produto_id",None) else '',
        'confirmado_em': confirmado_em.isoformat(),
    }
    estado = (
        EstadoOperacaoMonitorada.objects
        .select_related('inventario__base')
        .filter(agente_atual=agente)
        .order_by('-ultima_leitura_valida_em', '-pk')
        .first()
    )
    if estado is not None:
        resposta.update({
            'base_inventario_id': estado.inventario.base_id,
            'base_inventario': estado.inventario.base.nome,
            'loja': estado.inventario.loja,
            'data_operacional': estado.inventario.data_inicio.isoformat(),
        })
    return resposta


def _acrescentar_agenda(resposta, evento):
    decisao = (
        DecisaoVinculoEvento.objects
        .select_related('inventario__base', 'evento')
        .filter(evento__evento=evento)
        .first()
    )
    if (decisao is None or decisao.inventario_id is None or
            decisao.inventario.base.empresa_id != decisao.evento.empresa_id):
        resposta.update(base_inventario_id=None, base_inventario='')
    else:
        resposta.update(
            base_inventario_id=decisao.inventario.base_id,
            base_inventario=decisao.inventario.base.nome,
        )
    return resposta


def _autenticar_payload(request, payload, *, operacao, limite):
    serie, versao_agente = validar_identificacao(payload)
    agente = autenticar_agente(request, numero_serie=serie)
    _limitar(agente, operacao, limite)
    agora = timezone.now()
    agente.ultimo_contato = agora
    agente.versao_agente = versao_agente
    agente.save(update_fields=('ultimo_contato', 'versao_agente', 'atualizado_em'))
    agendar_publicacao(
        empresa_id=agente.empresa_id,
        base_id=getattr(agente.equipamento,'regional_id',None),
        recurso='comunicacao',
    )
    from .models import InstalacaoPendente
    if operacao == "identificacao":
        InstalacaoPendente.objects.filter(agente=agente).delete()
    return agente, agora


@csrf_exempt
@never_cache
@require_POST
def identificacao(request):
    try:
        _exigir_https(request)
        payload = carregar_json(request)
        if "chave_instalacao" in payload:
            from .instalacoes import solicitar
            return solicitar(request, payload)
        agente, agora = _autenticar_payload(
            request,
            payload,
            operacao='identificacao',
            limite=settings.MONITORAMENTO_IDENTIFICACAO_POR_MINUTO,
        )
        return JsonResponse(_resposta_identificacao(agente, agora))
    except ErroContrato as exc:
        return _erro(exc.codigo, exc.status, retry_after=60 if exc.status == 429 else None)
    except ErroAutenticacao as exc:
        return _erro(exc.codigo, exc.status)


@csrf_exempt
@never_cache
@require_POST
def heartbeat(request):
    try:
        _exigir_https(request)
        payload = carregar_json(request)
        agente, agora = _autenticar_payload(
            request,
            payload,
            operacao='heartbeat',
            limite=settings.MONITORAMENTO_HEARTBEATS_POR_MINUTO,
        )
        resposta = _resposta_identificacao(agente, agora)
        resposta['heartbeat'] = True
        return JsonResponse(resposta)
    except ErroContrato as exc:
        return _erro(exc.codigo, exc.status, retry_after=60 if exc.status == 429 else None)
    except ErroAutenticacao as exc:
        return _erro(exc.codigo, exc.status)


@csrf_exempt
@never_cache
@require_POST
def leituras(request):
    try:
        _exigir_https(request)
        payload = carregar_json(request)
        validado = validar_evento(payload)
        agente = autenticar_agente(request, numero_serie=validado.numero_serie)
        _limitar(
            agente,
            'leituras',
            settings.MONITORAMENTO_LEITURAS_POR_MINUTO,
        )
        confirmacao = ingerir_evento(agente=agente, validado=validado)
        equipamento = agente.equipamento
        confirmacao.update({
            'numero_serie': agente.numero_serie_snapshot,
            'patrimonio': getattr(equipamento,'patrimonio','') or '',
            'base': equipamento.regional.nome if equipamento else 'Não cadastrado',
            'base_id': getattr(equipamento,'regional_id',None),
            'modelo': equipamento.produto.modelo if equipamento and getattr(equipamento,"produto_id",None) else '',
        })
        _acrescentar_agenda(confirmacao, validado.evento)
        confirmacao.update({
            'loja': validado.loja,
            'data_operacional': validado.data_operacional.isoformat(),
        })
        status = 202 if confirmacao['situacao'] in {
            'PENDENTE_AGENDA', 'AMBIGUO'
        } else 200
        return JsonResponse(confirmacao, status=status)
    except ErroContrato as exc:
        return _erro(exc.codigo, exc.status, retry_after=60 if exc.status == 429 else None)
    except ErroAutenticacao as exc:
        return _erro(exc.codigo, exc.status)
    except ConflitoEvento as exc:
        return _erro(exc.codigo, 409)
