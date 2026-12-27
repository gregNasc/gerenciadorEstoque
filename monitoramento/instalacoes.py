"""Inscrição assíncrona. O S/N é informativo e não autoriza acesso."""
import hashlib
import json
import re
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction, IntegrityError
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from estoque.models import Empresa, Equipamento
from .models import AgenteNotebook, InstalacaoPendente, AuditoriaCredencialAgente
from .services.credenciais import serie_valida
from .services.contrato import validar_identificacao


def erro(msg, status=400):
    return JsonResponse({'erro':msg},status=status)


@transaction.atomic
def solicitar(request,payload):
    publica=payload.pop('chave_instalacao')
    revisar=payload.pop('revisar','')
    serie,versao=validar_identificacao(payload)
    bearer=request.headers.get('Authorization','')
    if (not isinstance(publica,str) or not re.fullmatch('[A-Za-z0-9+/]{563}=',publica)
        or not re.fullmatch('Bearer [A-Za-z0-9_-]{43}',bearer)
        or not re.fullmatch('[A-Z0-9_-]{1,100}',serie) or not serie_valida(serie)):
        return erro('instalacao_invalida')
    chave=hashlib.sha256(bearer[7:].encode()).hexdigest()
    agora=timezone.now()
    pedidos=InstalacaoPendente.objects
    item=pedidos.select_for_update().filter(pk=chave).first()
    if item is None:
        janela='monitor:cadastro:'+str(int(agora.timestamp())//60)
        cache.add(janela,0,90)
        if cache.incr(janela)>120:
            return erro('limite_excedido',429)
        pedidos.filter(agente=None,criada__lt=agora-timedelta(days=1)).delete()
        pedidos.filter(agente__isnull=False,contato__lt=agora-timedelta(days=2)).delete()
        if pedidos.filter(agente=None).count()>=500:
            return erro('capacidade',429)
        if AgenteNotebook.objects.filter(chave_hash=chave).exists():
            return erro('ja_vinculado',409)
        item,_=pedidos.get_or_create(pk=chave,defaults=dict(serie=serie,publica=publica,
            prefixo=bearer[7:15],versao=versao,contato=agora))
    if item.publica!=publica or item.serie!=serie:
        return erro('identidade_divergente',403)
    if item.agente_id:
        a=item.agente
        if not a.ativo or a.revogado_em or a.chave_hash!=chave or a.numero_serie_snapshot!=serie:
            return erro('revogado',403)
        if item.envelope and revisar!=hashlib.sha256(item.envelope.encode()).hexdigest():
            return JsonResponse(dict(empresa=a.empresa_id,envelope=item.envelope))
        if item.envelope:
            item.envelope=''
            item.save(update_fields=['envelope'])
    if (agora-item.contato).total_seconds()>30:
        item.contato=agora
        item.save(update_fields=['contato'])
    return JsonResponse({'situacao':'AGUARDANDO_TI'},status=202)


@login_required
@never_cache
@csrf_protect
@require_http_methods(['GET','POST'])
def painel(request):
    if not request.user.is_active or not request.user.is_superuser or not request.is_secure():
        raise PermissionDenied
    if request.method=='GET':
        fila=InstalacaoPendente.objects.filter(envelope="",contato__gte=timezone.now()-timedelta(minutes=10))
        return render(request,'monitoramento/instalacoes.html',dict(pedidos=fila.order_by('-contato')[:500],
            empresas=Empresa.objects.order_by('pk')))
    try:
        dados=json.loads(request.body)
        if set(dados)!={'empresa','itens'} or type(dados['empresa'])!=int:
            return erro('empresa_invalida')
        itens=dados['itens']
        if not isinstance(itens,dict) or not 1<=len(itens)<=100:
            return erro('selecao_invalida')
        with transaction.atomic():
            empresa=Empresa.objects.select_for_update().get(pk=dados['empresa'])
            for chave,envelope in sorted(itens.items()):
                if not re.fullmatch('[0-9a-f]{64}',chave) or not re.fullmatch('[A-Za-z0-9+/]{512}',envelope):
                    raise ValueError()
                item=InstalacaoPendente.objects.select_for_update().get(pk=chave,envelope="",
                    contato__gte=timezone.now()-timedelta(minutes=10))
                serie=item.serie
                if item.agente_id:
                    a=AgenteNotebook.objects.select_for_update().get(pk=item.agente_id)
                    if a.empresa_id!=empresa.pk or a.chave_hash!=chave or not a.ativo or a.revogado_em:
                        raise ValueError()
                    item.envelope=envelope
                    item.contato=timezone.now()
                    item.save(update_fields=['envelope','contato'])
                    AuditoriaCredencialAgente.objects.create(agente=a,acao='EMITIDA',realizado_por=request.user,
                        metadados={'revisao_banco':True,'assinatura':item.assinatura})
                    continue
                equipamentos=list(Equipamento.objects.select_for_update().filter(numero_serie__iexact=serie)[:2])
                eq=equipamentos[0] if equipamentos else None
                if (len(equipamentos)>1 or (eq and (eq.status in ('BAIXA','INATIVO') or
                        eq.regional.empresa_id!=empresa.pk)) or
                        AgenteNotebook.objects.filter(numero_serie_snapshot=serie).exists()):
                    raise ValueError()
                agente=AgenteNotebook.objects.create(empresa=empresa,equipamento=eq,
                    numero_serie_snapshot=serie,chave_hash=chave,credencial_prefixo=item.prefixo,
                    versao_agente=item.versao)
                AuditoriaCredencialAgente.objects.create(agente=agente,acao='EMITIDA',realizado_por=request.user,
                    metadados={'empresa_id':empresa.pk,'assinatura':item.assinatura})
                item.agente=agente
                item.envelope=envelope
                item.contato=timezone.now()
                item.save(update_fields=['agente','envelope','contato'])
        return JsonResponse({'autorizados':len(itens)})
    except (ValueError,TypeError,KeyError,IntegrityError,Empresa.DoesNotExist,InstalacaoPendente.DoesNotExist):
        return erro('Confira empresa, série, vínculo existente e validade da solicitação. Nenhuma alteração aplicada.',409)
