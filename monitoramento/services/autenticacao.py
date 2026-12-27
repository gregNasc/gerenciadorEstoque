import hashlib
import re

from django.db import transaction
from django.utils import timezone

from monitoramento.models import AgenteNotebook, AuditoriaCredencialAgente
from monitoramento.services.credenciais import normalizar_serie, serie_valida


AUTH_PATTERN = re.compile(r'^Bearer ([A-Za-z0-9_-]{43})$')


class ErroAutenticacao(PermissionError):
    def __init__(self, codigo='acesso_recusado', *, status=401):
        super().__init__(codigo)
        self.codigo = codigo
        self.status = status


def autenticar_agente(request, *, numero_serie):
    match = AUTH_PATTERN.fullmatch(request.headers.get('Authorization', ''))
    if not match:
        raise ErroAutenticacao()
    token_hash = hashlib.sha256(match[1].encode('ascii')).hexdigest()
    revogado_por_troca = False
    with transaction.atomic():
        agente = (
            AgenteNotebook.objects.select_for_update(of=('self',))
            .select_related('equipamento__regional__empresa')
            .filter(chave_hash=token_hash)
            .first()
        )
        if agente is None or not agente.ativo or agente.revogado_em is not None:
            raise ErroAutenticacao()
        serie = normalizar_serie(numero_serie)
        if (
            not serie_valida(serie)
            or serie != agente.numero_serie_snapshot
        ):
            raise ErroAutenticacao(status=403)
        if not agente.equipamento_id:
            from monitoramento.services.credenciais import localizar
            localizar(agente)
            if not agente.equipamento_id:
                return agente
            agente.save(update_fields=["equipamento"])
        equipamento = agente.equipamento
        if (serie != normalizar_serie(equipamento.numero_serie)
            or equipamento.status in {'BAIXA', 'INATIVO'}
        ):
            raise ErroAutenticacao(status=403)
        if equipamento.regional.empresa_id != agente.empresa_id:
            agente.ativo = False
            agente.revogado_em = timezone.now()
            agente.save(update_fields=('ativo', 'revogado_em', 'atualizado_em'))
            AuditoriaCredencialAgente.objects.create(
                agente=agente,
                acao=AuditoriaCredencialAgente.Acao.REVOGADA_TROCA_EMPRESA,
                motivo='Empresa atual do equipamento diverge da instalação.',
                metadados={'empresa_anterior_id': agente.empresa_id},
            )
            revogado_por_troca = True
    if revogado_por_troca:
        raise ErroAutenticacao(status=403)
    return agente
