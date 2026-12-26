from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.contrib.auth import get_user_model

from estoque.models import Modulo
from estoque.tenant_features import TenantFeatureService
from monitoramento.policies import MonitoramentoPolicy
from monitoramento.services.tempo_real import versao_para_empresas


class CentralMonitoramentoConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        assinatura = await self._assinatura()
        if assinatura is None:
            await self.close(code=4403)
            return
        self.grupos_monitoramento, self.bases_ids, versao = assinatura
        for grupo in self.grupos_monitoramento:
            await self.channel_layer.group_add(grupo, self.channel_name)
        await self.accept()
        await self.send_json({'tipo': 'assinado', 'versao': versao})

    async def disconnect(self, close_code):
        for grupo in getattr(self, 'grupos_monitoramento', []):
            await self.channel_layer.group_discard(grupo, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if content.get('tipo') != 'ping':
            return
        assinatura = await self._assinatura()
        if assinatura is None or assinatura[1] != self.bases_ids:
            await self.close(code=4403)
            return
        await self.send_json({'tipo': 'pong', 'versao': assinatura[2]})

    async def monitoramento_invalidar(self, event):
        if event.get('base_id') not in self.bases_ids or not await self._continua_autorizado():
            if not await self._continua_autorizado():
                await self.close(code=4403)
            return
        await self.send_json({
            'tipo': 'invalidar',
            'versao': event['versao'],
            'recurso': event.get('recurso', 'operacoes'),
        })

    @database_sync_to_async
    def _assinatura(self):
        scope_user = self.scope.get('user')
        if not scope_user or not scope_user.is_authenticated or not scope_user.pk:
            return None
        user = get_user_model().objects.select_related('perfil__empresa').get(pk=scope_user.pk)
        if not TenantFeatureService.user_has_feature(user, Modulo.Codigo.MONITORAMENTO):
            return None
        if not MonitoramentoPolicy.permite(user, 'monitoramento.visualizar_central'):
            return None
        bases = list(MonitoramentoPolicy.bases(user).values_list('pk', 'empresa_id'))
        bases_ids = frozenset(item[0] for item in bases)
        grupos = tuple(f'monitoramento_base_{base_id}' for base_id in sorted(bases_ids))
        versao = versao_para_empresas(item[1] for item in bases)
        return grupos, bases_ids, versao

    @database_sync_to_async
    def _continua_autorizado(self):
        scope_user = self.scope.get('user')
        if not scope_user or not scope_user.is_authenticated or not scope_user.pk:
            return False
        user = get_user_model().objects.select_related('perfil__empresa').get(pk=scope_user.pk)
        return bool(
            TenantFeatureService.user_has_feature(
                user, Modulo.Codigo.MONITORAMENTO,
            )
            and MonitoramentoPolicy.permite(
                user, 'monitoramento.visualizar_central',
            )
        )
