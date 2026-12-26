import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.db.models import F

from monitoramento.models import VersaoCentralMonitoramento


logger = logging.getLogger(__name__)


def versao_para_empresas(empresa_ids):
    return max(
        VersaoCentralMonitoramento.objects.filter(
            empresa_id__in=set(empresa_ids),
        ).values_list('versao', flat=True),
        default=0,
    )


def _publicar(*, empresa_id, base_id, recurso):
    try:
        with transaction.atomic():
            versao, _ = VersaoCentralMonitoramento.objects.select_for_update().get_or_create(
                empresa_id=empresa_id,
            )
            VersaoCentralMonitoramento.objects.filter(pk=versao.pk).update(
                versao=F('versao') + 1,
            )
            versao.refresh_from_db(fields=('versao',))
        camada = get_channel_layer()
        if camada and base_id:
            async_to_sync(camada.group_send)(
                f'monitoramento_base_{base_id}',
                {
                    'type': 'monitoramento.invalidar',
                    'versao': versao.versao,
                    'empresa_id': empresa_id,
                    'base_id': base_id,
                    'recurso': recurso,
                },
            )
    except Exception:
        logger.exception('Falha ao publicar invalidação do monitoramento.')


def agendar_publicacao(*, empresa_id, base_id, recurso='operacoes'):
    """Publica após commit; uma falha no canal nunca desfaz a gravação oficial."""
    transaction.on_commit(lambda: _publicar(
        empresa_id=empresa_id,
        base_id=base_id,
        recurso=recurso,
    ))
