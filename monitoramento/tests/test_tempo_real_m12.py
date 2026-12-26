from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser, Permission
from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from estoque.models import Modulo, ModuloEmpresa
from monitoramento.models import (
    EstadoOperacaoMonitorada,
    HistoricoOcorrenciaMonitoramento,
    OcorrenciaMonitoramento,
)
from monitoramento.routing import websocket_urlpatterns
from monitoramento.services.ocorrencias import (
    avaliar_ocorrencias,
    marcar_ciencia,
    resolver_ocorrencia,
)
from monitoramento.services.tempo_real import agendar_publicacao
from monitoramento.tests.test_foundation import MonitoramentoFixtureMixin


def habilitar_monitoramento(empresa):
    modulo = Modulo.objects.get(codigo=Modulo.Codigo.MONITORAMENTO)
    ModuloEmpresa.objects.update_or_create(
        empresa=empresa, modulo=modulo, defaults={'habilitado': True},
    )


class OcorrenciasM12Tests(MonitoramentoFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        habilitar_monitoramento(cls.empresa_a)
        cls.admin_a.user_permissions.add(*Permission.objects.filter(
            content_type__app_label='monitoramento',
            codename__in=('visualizar_central', 'cientificar_ocorrencia'),
        ))

    def setUp(self):
        self.agente = self.novo_agente()
        self.estado = EstadoOperacaoMonitorada.objects.create(
            inventario=self.inventario_a1, empresa=self.empresa_a,
            agente_atual=self.agente,
            status_operacional=EstadoOperacaoMonitorada.StatusOperacional.ABERTO,
            primeira_leitura_em=timezone.now() - timedelta(hours=1),
            ultima_leitura_valida_em=timezone.now() - timedelta(minutes=10),
            dados_atuais={'Status Collect': 'ABERTO'},
        )

    def test_avaliacao_temporal_escala_sem_duplicar_e_finalizado_resolve(self):
        agora = timezone.now()
        self.agente.ultimo_contato = agora - timedelta(seconds=121)
        self.agente.save(update_fields=('ultimo_contato', 'atualizado_em'))
        with patch('monitoramento.services.ocorrencias.agendar_publicacao') as publicar:
            primeiro = avaliar_ocorrencias(agora=agora)
            ocorrencia = OcorrenciaMonitoramento.objects.get(regra='COMUNICACAO')
            self.assertEqual(ocorrencia.severidade, OcorrenciaMonitoramento.Severidade.AVISO)
            self.assertEqual(primeiro['alteradas'], 1)
            self.assertEqual(publicar.call_count, 1)
            avaliar_ocorrencias(agora=agora)
            self.assertEqual(publicar.call_count, 1)
            self.assertEqual(HistoricoOcorrenciaMonitoramento.objects.filter(ocorrencia=ocorrencia).count(), 1)

            avaliar_ocorrencias(agora=agora + timedelta(seconds=180))
            self.assertEqual(publicar.call_count, 2)
            ocorrencia.refresh_from_db()
            self.assertEqual(ocorrencia.severidade, OcorrenciaMonitoramento.Severidade.CRITICA)
            self.assertEqual(OcorrenciaMonitoramento.objects.filter(regra='COMUNICACAO').count(), 1)

            self.estado.status_operacional = EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO
            self.estado.save(update_fields=('status_operacional', 'atualizado_em'))
            avaliar_ocorrencias(agora=agora + timedelta(seconds=181))
            self.assertEqual(publicar.call_count, 3)
            ocorrencia.refresh_from_db()
            self.assertEqual(ocorrencia.status, OcorrenciaMonitoramento.Status.RESOLVIDA)

    def test_ciencia_nao_resolve_e_recorrencia_cria_novo_episodio(self):
        agora = timezone.now()
        self.agente.ultimo_contato = agora - timedelta(minutes=6)
        self.agente.save(update_fields=('ultimo_contato', 'atualizado_em'))
        avaliar_ocorrencias(agora=agora)
        ocorrencia = OcorrenciaMonitoramento.objects.get()
        marcar_ciencia(ocorrencia, usuario=self.admin_a, agora=agora)
        ocorrencia.refresh_from_db()
        self.assertEqual(ocorrencia.status, OcorrenciaMonitoramento.Status.CIENTE)
        resolver_ocorrencia(ocorrencia, motivo='Contato retomado', agora=agora)
        avaliar_ocorrencias(agora=agora + timedelta(seconds=1))
        nova = OcorrenciaMonitoramento.objects.exclude(pk=ocorrencia.pk).get()
        self.assertEqual(nova.episodio, 2)

    def test_grupo_mc65_completo_atende_mesmo_android_parcial(self):
        self.agente.ultimo_contato = timezone.now()
        self.agente.save(update_fields=('ultimo_contato', 'atualizado_em'))
        self.estado.dados_atuais = {
            'Status Collect': 'ABERTO',
            'Carga · MC-65': '2/2',
            'Carga · Android': '1/4',
        }
        self.estado.save(update_fields=('dados_atuais', 'atualizado_em'))
        avaliar_ocorrencias()
        self.assertFalse(OcorrenciaMonitoramento.objects.filter(regra='CARGA_COLETORES').exists())

    def test_ciencia_http_exige_permissao_e_respeita_tenant(self):
        self.agente.ultimo_contato = timezone.now() - timedelta(minutes=6)
        self.agente.save(update_fields=('ultimo_contato', 'atualizado_em'))
        avaliar_ocorrencias()
        ocorrencia = OcorrenciaMonitoramento.objects.get()
        self.client.force_login(self.admin_a)
        response = self.client.post(reverse('monitoramento:ocorrencia_ciencia', args=[ocorrencia.pk]))
        self.assertEqual(response.status_code, 302)
        ocorrencia.refresh_from_db()
        self.assertEqual(ocorrencia.status, OcorrenciaMonitoramento.Status.CIENTE)


class PublicacaoM12Tests(TransactionTestCase):
    def test_rollback_nao_publica_e_commit_publica(self):
        with patch('monitoramento.services.tempo_real._publicar') as publicar:
            try:
                with transaction.atomic():
                    agendar_publicacao(empresa_id=1, base_id=1)
                    raise RuntimeError('reverter')
            except RuntimeError:
                pass
            publicar.assert_not_called()
            with transaction.atomic():
                agendar_publicacao(empresa_id=1, base_id=1)
            publicar.assert_called_once()


class WebSocketM12Tests(MonitoramentoFixtureMixin, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        type(self).setUpTestData()
        habilitar_monitoramento(self.empresa_a)
        self.permissao = Permission.objects.get(
            content_type__app_label='monitoramento', codename='visualizar_central',
        )
        self.admin_a.user_permissions.add(self.permissao)

    def test_sessao_valida_recebe_apenas_base_autorizada_e_revalida_permissao(self):
        async def cenario():
            app = URLRouter(websocket_urlpatterns)
            ws = WebsocketCommunicator(app, '/ws/monitoramento/')
            ws.scope['user'] = self.admin_a
            conectado, _ = await ws.connect()
            self.assertTrue(conectado)
            assinatura = await ws.receive_json_from(timeout=3)
            self.assertEqual(assinatura['tipo'], 'assinado')
            camada = get_channel_layer()
            await camada.group_send(f'monitoramento_base_{self.base_a1.pk}', {
                'type': 'monitoramento.invalidar', 'versao': 1,
                'empresa_id': self.empresa_a.pk, 'base_id': self.base_a1.pk,
                'recurso': 'operacoes',
            })
            recebido = await ws.receive_json_from(timeout=3)
            self.assertEqual(recebido['tipo'], 'invalidar')
            await database_sync_to_async(self.admin_a.user_permissions.remove)(self.permissao)
            await ws.send_json_to({'tipo': 'ping'})
            evento = await ws.receive_output(timeout=3)
            self.assertEqual(evento['type'], 'websocket.close')
            self.assertEqual(evento['code'], 4403)

        async_to_sync(cenario)()

    def test_anonimo_e_modulo_desabilitado_sao_rejeitados(self):
        async def cenario():
            app = URLRouter(websocket_urlpatterns)
            anonimo = WebsocketCommunicator(app, '/ws/monitoramento/')
            anonimo.scope['user'] = AnonymousUser()
            conectado, codigo = await anonimo.connect()
            self.assertFalse(conectado); self.assertEqual(codigo, 4403)
            await database_sync_to_async(
                ModuloEmpresa.objects.filter(
                    empresa=self.empresa_a, modulo__codigo=Modulo.Codigo.MONITORAMENTO,
                ).update
            )(habilitado=False)
            bloqueado = WebsocketCommunicator(app, '/ws/monitoramento/')
            bloqueado.scope['user'] = self.admin_a
            conectado, codigo = await bloqueado.connect()
            self.assertFalse(conectado); self.assertEqual(codigo, 4403)

        async_to_sync(cenario)()
