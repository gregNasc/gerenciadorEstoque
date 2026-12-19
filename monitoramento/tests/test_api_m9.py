from copy import deepcopy
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from estoque.models import Base, Empresa, Equipamento
from insumos.models import Cliente, Inventario
from monitoramento.models import (
    AgenteNotebook,
    AuditoriaCredencialAgente,
    CicloMonitoramento,
    DecisaoVinculoEvento,
    EstadoOperacaoMonitorada,
    EventoMonitoramento,
    IdentidadeOperacaoMonitorada,
)
from monitoramento.services.credenciais import emitir_credencial, revogar_credencial
from monitoramento.services.ingestao import reprocessar_decisao


@override_settings(
    MONITORAMENTO_IDENTIFICACAO_POR_MINUTO=1000,
    MONITORAMENTO_HEARTBEATS_POR_MINUTO=1000,
    MONITORAMENTO_LEITURAS_POR_MINUTO=1000,
)
class MonitoramentoApiM9Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(nome='Empresa M9', slug='empresa-m9')
        cls.base = Base.objects.create(empresa=cls.empresa, nome='Base M9')
        cls.base_2 = Base.objects.create(empresa=cls.empresa, nome='Base M9 B')
        cls.cliente = Cliente.objects.create(sigla='OXX', nome='OXXO')
        cls.admin = User.objects.create_superuser('admin-m9', password='teste')
        cls.inventario = Inventario.objects.create(
            cliente=cls.cliente,
            loja='0001234',
            base=cls.base,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=cls.admin,
        )
        cls.equipamento = Equipamento.objects.create(
            regional=cls.base,
            numero_serie='SN-M9-001',
            patrimonio='0000099',
            codigo='EQ-M9-001',
        )

    def setUp(self):
        cache.clear()
        self.agente, self.token = emitir_credencial(
            numero_serie=self.equipamento.numero_serie,
            empresa_id=self.empresa.pk,
            usuario=self.admin,
        )

    @property
    def auth(self):
        return {'HTTP_AUTHORIZATION': f'Bearer {self.token}'}

    def identificacao(self, *, token=None, serie='SN-M9-001', versao=1):
        headers = {
            'HTTP_AUTHORIZATION': f'Bearer {token or self.token}',
        }
        return self.client.post(
            reverse('monitoramento:identificacao'),
            {
                'versao_esquema': versao,
                'numero_serie': serie,
                'versao_agente': 'M.9-test',
            },
            content_type='application/json',
            secure=True,
            **headers,
        )

    def payload(
        self, *, evento=None, ordem=1, observado=None, loja='0001234',
        data_operacional='2026-12-18', ciclo=1, status='ABERTO',
        sequencia='', dados=None,
    ):
        campos = {'Status Collect': status, 'Progresso estimado': '10%'}
        campos.update(dados or {})
        return {
            'evento': str(evento or uuid4()),
            'versao_esquema': 1,
            'numero_serie': 'SN-M9-001',
            'tipo': 'EVENTO',
            'observado_em': (
                observado
                or datetime(2026, 12, 18, 10, 0, tzinfo=dt_timezone.utc)
            ).isoformat(),
            'ordem_origem': ordem,
            'loja': loja,
            'data_operacional': data_operacional,
            'ciclo': ciclo,
            'sequencia_oxxo': sequencia,
            'dados': campos,
            'mudancas': [f'Status Collect → {status}'],
        }

    def enviar(self, payload, *, token=None):
        return self.client.post(
            reverse('monitoramento:leituras'),
            payload,
            content_type='application/json',
            secure=True,
            HTTP_AUTHORIZATION=f'Bearer {token or self.token}',
        )

    def test_identificacao_e_heartbeat_nao_criam_leitura(self):
        response = self.identificacao()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['patrimonio'], '0000099')
        self.assertEqual(response.json()['base'], 'BASE M9')
        heartbeat = self.client.post(
            reverse('monitoramento:heartbeat'),
            {
                'versao_esquema': 1,
                'numero_serie': 'SN-M9-001',
                'versao_agente': 'M.9-test',
            },
            content_type='application/json',
            secure=True,
            **self.auth,
        )
        self.assertEqual(heartbeat.status_code, 200)
        self.assertTrue(heartbeat.json()['heartbeat'])
        self.assertEqual(EventoMonitoramento.objects.count(), 0)
        self.agente.refresh_from_db()
        self.assertIsNotNone(self.agente.ultimo_contato)

    def test_https_versao_serial_inatividade_rotacao_e_revogacao(self):
        insecure = self.client.post(
            reverse('monitoramento:identificacao'),
            {'versao_esquema': 1, 'numero_serie': 'SN-M9-001', 'versao_agente': 'M.9'},
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(insecure.status_code, 403)
        self.assertEqual(self.identificacao(versao=2).status_code, 422)
        self.assertEqual(self.identificacao(serie='SYSTEM SERIAL NUMBER').status_code, 403)

        token_antigo = self.token
        self.agente, self.token = emitir_credencial(
            numero_serie='SN-M9-001',
            empresa_id=self.empresa.pk,
            usuario=self.admin,
            rotacionar=True,
        )
        self.assertEqual(self.identificacao(token=token_antigo).status_code, 401)
        self.assertEqual(self.identificacao().status_code, 200)
        revogar_credencial(agente=self.agente, usuario=self.admin, motivo='teste')
        self.assertEqual(self.identificacao().status_code, 401)
        self.assertEqual(
            list(
                AuditoriaCredencialAgente.objects.values_list('acao', flat=True)
            ),
            ['REVOGADA', 'ROTACIONADA', 'EMITIDA'],
        )
        self.assertNotIn(
            self.token,
            str(list(AuditoriaCredencialAgente.objects.values('metadados', 'motivo'))),
        )

    def test_equipamento_inativo_e_patrimonio_ausente(self):
        self.equipamento.patrimonio = None
        self.equipamento.save(update_fields=('patrimonio',))
        self.assertEqual(self.identificacao().json()['patrimonio'], '')
        self.equipamento.status = 'INATIVO'
        self.equipamento.save(update_fields=('status',))
        self.assertEqual(self.identificacao().status_code, 403)

    def test_evento_idempotente_colisao_uuid_e_colisao_de_ordem(self):
        uid = uuid4()
        payload = self.payload(evento=uid, ordem=1)
        first = self.enviar(payload)
        self.assertEqual(first.status_code, 200)
        replay = self.enviar(payload)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(first.json()['recebido_em'], replay.json()['recebido_em'])
        self.assertEqual(EventoMonitoramento.objects.count(), 1)

        alterado = deepcopy(payload)
        alterado['dados']['Progresso estimado'] = '99%'
        self.assertEqual(self.enviar(alterado).status_code, 409)
        outra_ordem = self.payload(ordem=1)
        self.assertEqual(self.enviar(outra_ordem).status_code, 409)
        self.assertEqual(EventoMonitoramento.objects.count(), 1)

    def test_agenda_ausente_persiste_e_reprocessa_sem_reenvio(self):
        payload = self.payload(ordem=1, loja='0007777')
        response = self.enviar(payload)
        self.assertEqual(response.status_code, 202)
        decisao = DecisaoVinculoEvento.objects.get()
        self.assertEqual(decisao.status, DecisaoVinculoEvento.Status.PENDENTE_AGENDA)
        self.assertEqual(EventoMonitoramento.objects.count(), 1)

        inventario = Inventario.objects.create(
            cliente=self.cliente,
            loja='0007777',
            base=self.base_2,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=self.admin,
        )
        resultado = reprocessar_decisao(decisao)
        self.assertTrue(resultado.estado_aplicado)
        self.assertEqual(resultado.inventario, inventario)
        estado = EstadoOperacaoMonitorada.objects.get()
        estado.full_clean()
        estado_pk = estado.pk
        reprocessar_decisao(resultado)
        self.assertEqual(EstadoOperacaoMonitorada.objects.get().pk, estado_pk)
        self.assertEqual(EventoMonitoramento.objects.count(), 1)

    def test_agenda_duplicada_nunca_e_desempatada_por_sequencia(self):
        segundo = Inventario.objects.create(
            cliente=self.cliente,
            loja='0001234',
            base=self.base_2,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=self.admin,
        )
        for inventario, sequencia in (
            (self.inventario, '0001001'),
            (segundo, '0001002'),
        ):
            IdentidadeOperacaoMonitorada.objects.create(
                inventario=inventario,
                empresa=self.empresa,
                cliente=self.cliente,
                loja='0001234',
                data_operacional=date(2026, 12, 18),
                tipo='T',
                sequencia_oxxo=sequencia,
                fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
                confirmada=True,
            )
        response = self.enviar(self.payload(ordem=1, sequencia='0001002'))
        self.assertEqual(response.status_code, 202)
        decisao = DecisaoVinculoEvento.objects.get()
        self.assertEqual(decisao.status, DecisaoVinculoEvento.Status.AMBIGUO)
        self.assertEqual(set(decisao.candidatos), {self.inventario.pk, segundo.pk})
        self.assertFalse(EstadoOperacaoMonitorada.objects.exists())

    def test_sequencia_divergente_gera_alerta_sem_impedir_historico(self):
        IdentidadeOperacaoMonitorada.objects.create(
            inventario=self.inventario,
            empresa=self.empresa,
            cliente=self.cliente,
            loja='0001234',
            data_operacional=date(2026, 12, 18),
            tipo='T',
            sequencia_oxxo='0001001',
            fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
            confirmada=True,
        )
        response = self.enviar(self.payload(ordem=1, sequencia='0009999'))
        self.assertEqual(response.status_code, 200)
        decisao = DecisaoVinculoEvento.objects.get()
        self.assertFalse(decisao.sequencia_consistente)
        self.assertIn('sequencia_oxxo_divergente', decisao.alertas)
        self.assertTrue(decisao.estado_aplicado)

    def test_reabertura_preserva_envio_e_evento_atrasado_nao_regride(self):
        base_time = datetime(2026, 12, 18, 10, 0, tzinfo=dt_timezone.utc)
        final_1 = self.payload(
            ordem=1,
            observado=base_time,
            ciclo=1,
            status='FINALIZADO',
            dados={'Envio original': 'Confirmado'},
        )
        self.assertEqual(self.enviar(final_1).status_code, 200)
        aberto_2 = self.payload(
            ordem=2,
            observado=base_time + timedelta(hours=1),
            ciclo=2,
            status='ABERTO',
            dados={'Indicador do Collect': '1'},
        )
        self.assertEqual(self.enviar(aberto_2).status_code, 200)
        final_2 = self.payload(
            ordem=3,
            observado=base_time + timedelta(hours=2),
            ciclo=2,
            status='FINALIZADO',
        )
        self.assertEqual(self.enviar(final_2).status_code, 200)
        atrasado = self.payload(
            ordem=4,
            observado=base_time + timedelta(minutes=30),
            ciclo=1,
            status='ABERTO',
        )
        self.assertEqual(self.enviar(atrasado).status_code, 200)

        estado = EstadoOperacaoMonitorada.objects.get()
        self.assertEqual(estado.ciclo_atual, 2)
        self.assertEqual(
            estado.status_operacional,
            EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO,
        )
        self.assertTrue(estado.envio_original_confirmado)
        self.assertEqual(CicloMonitoramento.objects.count(), 2)
        self.assertEqual(
            DecisaoVinculoEvento.objects.get(
                evento__evento=atrasado['evento']
            ).status,
            DecisaoVinculoEvento.Status.FORA_DE_ORDEM,
        )

    def test_data_operacional_e_preservada_apos_meia_noite(self):
        observado = datetime(2026, 12, 19, 2, 30, tzinfo=dt_timezone.utc)
        response = self.enviar(self.payload(ordem=1, observado=observado))
        self.assertEqual(response.status_code, 200)
        evento = EventoMonitoramento.objects.get()
        self.assertEqual(evento.data_operacional_snapshot, date(2026, 12, 18))
        self.assertEqual(
            DecisaoVinculoEvento.objects.get().inventario,
            self.inventario,
        )

    def test_transferencia_na_empresa_atualiza_base_e_troca_empresa_revoga(self):
        self.assertEqual(self.enviar(self.payload(ordem=1)).status_code, 200)
        evento = EventoMonitoramento.objects.get()
        self.assertEqual(evento.base_notebook_snapshot, 'BASE M9')
        self.equipamento.regional = self.base_2
        self.equipamento.save(update_fields=('regional',))
        self.assertEqual(self.identificacao().json()['base'], 'BASE M9 B')
        evento.refresh_from_db()
        self.assertEqual(evento.base_notebook_snapshot, 'BASE M9')

        outra_empresa = Empresa.objects.create(nome='Outra', slug='outra-m9')
        outra_base = Base.objects.create(empresa=outra_empresa, nome='Outra Base')
        self.equipamento.regional = outra_base
        self.equipamento.save(update_fields=('regional',))
        self.assertEqual(self.identificacao().status_code, 403)
        self.agente.refresh_from_db()
        self.assertFalse(self.agente.ativo)
        self.assertTrue(
            AuditoriaCredencialAgente.objects.filter(
                acao=AuditoriaCredencialAgente.Acao.REVOGADA_TROCA_EMPRESA
            ).exists()
        )

    def test_m10_compara_ids_oficiais_sem_bloquear_base_distinta(self):
        self.inventario.base = self.base_2
        self.inventario.save(update_fields=('base',))
        response = self.enviar(self.payload(ordem=1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['base_id'], self.base.pk)
        self.assertEqual(response.json()['base_inventario_id'], self.base_2.pk)
        self.assertEqual(response.json()['base_inventario'], 'BASE M9 B')
        decisao = DecisaoVinculoEvento.objects.get()
        self.assertIn('base_notebook_divergente', decisao.alertas)
        self.assertTrue(decisao.estado_aplicado)
        self.inventario.base = self.base
        self.inventario.save(update_fields=('base',))
        identificacao = self.identificacao().json()
        self.assertEqual(identificacao['base_inventario_id'], self.base.pk)
        self.assertEqual(identificacao['loja'], '0001234')

    def test_m10_1_aceita_metadados_sem_exigir_campos_de_agente_novo(self):
        response = self.enviar(self.payload(ordem=1, dados={
            'Carga dos coletores': 'Presença atendida',
            'Carga · arquivos': 'MC-65 2/2 · Android 4/4',
            'Carga · consistência': 'Consistente',
            'Carga · geração observada': 'Arquivos já presentes na primeira leitura',
            'Carga · transferência física': 'Não verificada',
        }))
        self.assertEqual(response.status_code, 200)
        estado = EstadoOperacaoMonitorada.objects.get()
        self.assertEqual(estado.dados_atuais['Carga · consistência'], 'Consistente')
        self.assertNotIn('sha256', str(estado.dados_atuais).lower())

        # O contrato anterior continua válido sem nenhum campo de carga.
        antigo = self.enviar(self.payload(ordem=2, observado=datetime(
            2026, 12, 18, 11, 0, tzinfo=dt_timezone.utc
        )))
        self.assertEqual(antigo.status_code, 200)

    @override_settings(MONITORAMENTO_HEARTBEATS_POR_MINUTO=1)
    def test_limite_de_frequencia_retorna_retry_after(self):
        first = self.identificacao()
        self.assertEqual(first.status_code, 200)
        body = {
            'versao_esquema': 1,
            'numero_serie': 'SN-M9-001',
            'versao_agente': 'M.9-test',
        }
        one = self.client.post(
            reverse('monitoramento:heartbeat'), body,
            content_type='application/json', secure=True, **self.auth,
        )
        two = self.client.post(
            reverse('monitoramento:heartbeat'), body,
            content_type='application/json', secure=True, **self.auth,
        )
        self.assertEqual(one.status_code, 200)
        self.assertEqual(two.status_code, 429)
        self.assertEqual(two['Retry-After'], '60')

    def test_evento_e_imutavel(self):
        self.assertEqual(self.enviar(self.payload(ordem=1)).status_code, 200)
        evento = EventoMonitoramento.objects.get()
        evento.motivo = 'alteração indevida'
        with self.assertRaises(ValidationError):
            evento.save()

    def test_comando_emite_arquivo_privado_sem_expor_token_na_saida(self):
        with TemporaryDirectory() as pasta:
            destino = Path(pasta) / 'gerenciador.json'
            saida = StringIO()
            call_command(
                'vincular_monitor', 'SN-M9-001', self.empresa.pk,
                usuario=self.admin.username,
                url='https://gerenciador.example',
                saida=destino,
                rotacionar=True,
                stdout=saida,
            )
            configuracao = json.loads(destino.read_text(encoding='utf-8'))
            self.assertEqual(configuracao['numero_serie'], 'SN-M9-001')
            self.assertEqual(configuracao['versao_esquema'], 1)
            self.assertNotIn(configuracao['token'], saida.getvalue())
            self.token = configuracao['token']
            self.assertEqual(self.identificacao().status_code, 200)
