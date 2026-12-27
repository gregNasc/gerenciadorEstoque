import hashlib
import re
import secrets

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from estoque.models import Equipamento
from monitoramento.models import AgenteNotebook, AuditoriaCredencialAgente


SERIAIS_INVALIDOS = frozenset({
    '', 'UNKNOWN', 'NONE', 'DEFAULT STRING', 'INDISPONÍVEL', 'INDISPONIVEL',
    'TO BE FILLED BY O.E.M.', 'SYSTEM SERIAL NUMBER', '0',
})


def normalizar_serie(valor):
    return str(valor or '').strip().upper()


def serie_valida(valor):
    serie = normalizar_serie(valor)
    return bool(
        serie not in SERIAIS_INVALIDOS
        and len(serie) <= 100
        and re.search(r'[A-Z1-9]', serie)
    )


def _autorizar(usuario):
    if not usuario or not usuario.is_authenticated:
        raise PermissionDenied('Usuário não autenticado.')
    if not (
        usuario.is_superuser
        or usuario.has_perm('monitoramento.gerenciar_credenciais')
    ):
        raise PermissionDenied('Usuário sem permissão para gerenciar credenciais.')


@transaction.atomic
def emitir_credencial(*, numero_serie, empresa_id, usuario, rotacionar=False):
    _autorizar(usuario)
    serie = normalizar_serie(numero_serie)
    if not serie_valida(serie):
        raise ValidationError('S/N inválido.')
    equipamento = (
        Equipamento.objects.select_for_update()
        .select_related('regional__empresa')
        .filter(numero_serie=serie, regional__empresa_id=empresa_id)
        .first()
    )
    if equipamento is None or equipamento.status in {'BAIXA', 'INATIVO'}:
        raise ValidationError('Equipamento indisponível para vínculo.')
    agente = AgenteNotebook.objects.select_for_update().filter(
        equipamento=equipamento
    ).first()
    if agente is not None and not rotacionar:
        raise ValidationError('Já existe uma instalação. Use rotação explícita.')
    token = secrets.token_urlsafe(32)
    hash_token = hashlib.sha256(token.encode('ascii')).hexdigest()
    prefixo = token[:8]
    if agente is None:
        agente = AgenteNotebook.objects.create(
            empresa_id=empresa_id,
            equipamento=equipamento,
            numero_serie_snapshot=serie,
            chave_hash=hash_token,
            credencial_prefixo=prefixo,
            ativo=True,
        )
        acao = AuditoriaCredencialAgente.Acao.EMITIDA
    else:
        agente.empresa_id = empresa_id
        agente.numero_serie_snapshot = serie
        agente.chave_hash = hash_token
        agente.credencial_prefixo = prefixo
        agente.ativo = True
        agente.revogado_em = None
        agente.ultimo_contato = None
        agente.save(update_fields=(
            'empresa', 'numero_serie_snapshot', 'chave_hash',
            'credencial_prefixo', 'ativo', 'revogado_em', 'ultimo_contato',
            'atualizado_em',
        ))
        acao = AuditoriaCredencialAgente.Acao.ROTACIONADA
    AuditoriaCredencialAgente.objects.create(
        agente=agente,
        acao=acao,
        realizado_por=usuario,
        metadados={'equipamento_id': equipamento.pk, 'empresa_id': empresa_id},
    )
    return agente, token


@transaction.atomic
def revogar_credencial(*, agente, usuario, motivo=''):
    _autorizar(usuario)
    agente = AgenteNotebook.objects.select_for_update().get(pk=agente.pk)
    if agente.ativo or agente.revogado_em is None:
        agente.ativo = False
        agente.revogado_em = timezone.now()
        agente.save(update_fields=('ativo', 'revogado_em', 'atualizado_em'))
        AuditoriaCredencialAgente.objects.create(
            agente=agente,
            acao=AuditoriaCredencialAgente.Acao.REVOGADA,
            realizado_por=usuario,
            motivo=str(motivo or '')[:200],
        )
    return agente


def localizar(agente):
    candidatos = list(Equipamento.objects.filter(numero_serie__iexact=agente.numero_serie_snapshot,
        regional__empresa_id=agente.empresa_id).exclude(status__in=['BAIXA','INATIVO'])[:2])
    if len(candidatos)==1 and not AgenteNotebook.objects.filter(equipamento=candidatos[0]).exists():
        agente.equipamento=candidatos[0]
