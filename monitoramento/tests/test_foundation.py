from datetime import date, timedelta
from io import BytesIO

import openpyxl
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from estoque.models import Base, Empresa, Equipamento, Perfil
from insumos.models import Cliente, Inventario
from monitoramento.models import (
    AgenteNotebook,
    DecisaoVinculoEvento,
    EstadoOperacaoMonitorada,
    EventoMonitoramento,
    IdentidadeOperacaoMonitorada,
)
from monitoramento.admin import AgenteNotebookAdmin
from monitoramento.policies import MonitoramentoPolicy
from monitoramento.services.comunicacao import (
    StatusComunicacao,
    StatusExibicao,
    alerta_comunicacao_critico,
    classificar_comunicacao,
    classificar_estado_exibicao,
)
from monitoramento.services.vinculos import ResultadoVinculo, resolver_operacao


class MonitoramentoFixtureMixin:
    @classmethod
    def setUpTestData(cls):
        cls.empresa_a = Empresa.objects.create(nome='Empresa A', slug='empresa-a')
        cls.empresa_b = Empresa.objects.create(nome='Empresa B', slug='empresa-b')
        cls.base_a1 = Base.objects.create(empresa=cls.empresa_a, nome='Base A1')
        cls.base_a2 = Base.objects.create(empresa=cls.empresa_a, nome='Base A2')
        cls.base_b = Base.objects.create(empresa=cls.empresa_b, nome='Base B')
        cls.admin_a = User.objects.create_user('admin-a')
        Perfil.objects.update_or_create(
            user=cls.admin_a,
            defaults={
                'empresa': cls.empresa_a,
                'role': Perfil.Role.ADMIN,
            },
        )
        cls.admin_a = User.objects.get(pk=cls.admin_a.pk)
        cls.gestor_a = User.objects.create_user('gestor-a')
        perfil_gestor, _ = Perfil.objects.update_or_create(
            user=cls.gestor_a,
            defaults={
                'empresa': cls.empresa_a,
                'role': Perfil.Role.GESTOR,
            },
        )
        perfil_gestor.regionais.add(cls.base_a1)
        cls.gestor_a = User.objects.get(pk=cls.gestor_a.pk)
        cls.admin_b = User.objects.create_user('admin-b')
        Perfil.objects.update_or_create(
            user=cls.admin_b,
            defaults={
                'empresa': cls.empresa_b,
                'role': Perfil.Role.ADMIN,
            },
        )
        cls.admin_b = User.objects.get(pk=cls.admin_b.pk)
        cls.cliente = Cliente.objects.create(sigla='OXX', nome='OXXO')
        cls.inventario_a1 = Inventario.objects.create(
            cliente=cls.cliente,
            loja='0001234',
            base=cls.base_a1,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=cls.admin_a,
        )
        cls.inventario_a2 = Inventario.objects.create(
            cliente=cls.cliente,
            loja='0005678',
            base=cls.base_a2,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=cls.admin_a,
        )
        cls.inventario_b = Inventario.objects.create(
            cliente=cls.cliente,
            loja='0009999',
            base=cls.base_b,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=cls.admin_b,
        )
        cls.equipamento_a = Equipamento.objects.create(
            regional=cls.base_a1,
            numero_serie='SN-A',
            patrimonio='0001',
            codigo='EQ-A',
        )
        cls.equipamento_b = Equipamento.objects.create(
            regional=cls.base_b,
            numero_serie='SN-B',
            patrimonio='0002',
            codigo='EQ-B',
        )

    @classmethod
    def novo_agente(cls, *, equipamento=None, empresa=None, chave='a'):
        equipamento = equipamento or cls.equipamento_a
        empresa = empresa or equipamento.regional.empresa
        return AgenteNotebook.objects.create(
            empresa=empresa,
            equipamento=equipamento,
            numero_serie_snapshot=equipamento.numero_serie,
            chave_hash=chave * 64,
        )


class ModeloFundacaoTests(MonitoramentoFixtureMixin, TestCase):
    def test_agente_rejeita_empresa_diferente_do_equipamento(self):
        agente = AgenteNotebook(
            empresa=self.empresa_b,
            equipamento=self.equipamento_a,
            numero_serie_snapshot='SN-A',
            chave_hash='a' * 64,
        )
        with self.assertRaises(ValidationError):
            agente.full_clean()

    def test_evento_rejeita_acesso_cruzado_entre_empresas(self):
        agente = self.novo_agente()
        evento = EventoMonitoramento(
            agente=agente,
            empresa=self.empresa_a,
            inventario=self.inventario_b,
            tipo=EventoMonitoramento.Tipo.LEITURA,
            ordem_origem=1,
            ciclo_declarado=1,
            observado_em=timezone.now(),
            payload_hash='b' * 64,
            numero_serie_snapshot='SN-A',
            loja_snapshot='0009999',
        )
        with self.assertRaises(ValidationError):
            evento.full_clean()

    def test_identidade_preserva_zeros_e_impede_sequencia_duplicada(self):
        IdentidadeOperacaoMonitorada.objects.create(
            inventario=self.inventario_a1,
            empresa=self.empresa_a,
            cliente=self.cliente,
            loja='0001234',
            data_operacional=date(2026, 12, 18),
            tipo='T',
            sequencia_oxxo='0000456',
            fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
            confirmada=True,
        )
        duplicado = Inventario.objects.create(
            cliente=self.cliente,
            loja='0001234',
            base=self.base_a1,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=self.admin_a,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            IdentidadeOperacaoMonitorada.objects.create(
                inventario=duplicado,
                empresa=self.empresa_a,
                cliente=self.cliente,
                loja='0001234',
                data_operacional=date(2026, 12, 18),
                tipo='T',
                sequencia_oxxo='0000456',
                fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
                confirmada=True,
            )

    def test_historico_protege_inventario_contra_exclusao(self):
        IdentidadeOperacaoMonitorada.objects.create(
            inventario=self.inventario_a1,
            empresa=self.empresa_a,
            cliente=self.cliente,
            loja='0001234',
            data_operacional=date(2026, 12, 18),
            tipo='T',
            fonte=IdentidadeOperacaoMonitorada.Fonte.PLANEJAMENTO,
        )
        with self.assertRaises(ProtectedError):
            self.inventario_a1.delete()


class ComunicacaoTests(TestCase):
    def test_faixas_de_comunicacao_e_finalizacao(self):
        agora = timezone.now()
        casos = (
            (timedelta(minutes=2), StatusComunicacao.ONLINE),
            (timedelta(minutes=2, seconds=1), StatusComunicacao.ATRASADA),
            (timedelta(minutes=5), StatusComunicacao.ATRASADA),
            (timedelta(minutes=5, seconds=1), StatusComunicacao.OFFLINE),
        )
        for atraso, esperado in casos:
            with self.subTest(atraso=atraso):
                self.assertEqual(
                    classificar_comunicacao(
                        ultimo_contato=agora - atraso,
                        agora=agora,
                    ),
                    esperado,
                )
        self.assertEqual(
            classificar_comunicacao(
                ultimo_contato=None,
                agora=agora,
            ),
            StatusComunicacao.SEM_CONTATO,
        )
        self.assertEqual(
            classificar_estado_exibicao(
                ultimo_contato=None,
                possui_leitura=False,
                finalizado=False,
                agora=agora,
            ),
            StatusExibicao.AGUARDANDO_INICIO,
        )
        self.assertEqual(
            classificar_estado_exibicao(
                ultimo_contato=agora - timedelta(days=1),
                possui_leitura=True,
                finalizado=True,
                agora=agora,
            ),
            StatusExibicao.FINALIZADO,
        )
        self.assertFalse(
            alerta_comunicacao_critico(StatusComunicacao.OFFLINE, finalizado=True)
        )


class VinculoOperacaoTests(MonitoramentoFixtureMixin, TestCase):
    def test_sequencia_nao_desempata_planejamento_duplicado(self):
        segundo = Inventario.objects.create(
            cliente=self.cliente,
            loja='0001234',
            base=self.base_a1,
            data_inicio=date(2026, 12, 18),
            tipo='T',
            criado_por=self.admin_a,
        )
        for inventario, sequencia in (
            (self.inventario_a1, '0001001'),
            (segundo, '0001002'),
        ):
            IdentidadeOperacaoMonitorada.objects.create(
                inventario=inventario,
                empresa=self.empresa_a,
                cliente=self.cliente,
                loja='0001234',
                data_operacional=date(2026, 12, 18),
                tipo='T',
                sequencia_oxxo=sequencia,
                fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
                confirmada=True,
            )

        ambiguo = resolver_operacao(
            empresa_id=self.empresa_a.pk,
            cliente_sigla='OXX',
            loja='0001234',
            data_operacional=date(2026, 12, 18),
            tipo='T',
        )
        self.assertEqual(ambiguo.status, ResultadoVinculo.Status.AMBIGUO)
        resolvido = resolver_operacao(
            empresa_id=self.empresa_a.pk,
            cliente_sigla='OXX',
            loja='0001234',
            data_operacional=date(2026, 12, 18),
            tipo='T',
            sequencia_oxxo='0001002',
        )
        self.assertEqual(resolvido.status, ResultadoVinculo.Status.AMBIGUO)
        self.assertIsNone(resolvido.inventario)


class ReimportacaoTests(MonitoramentoFixtureMixin, TestCase):
    def test_revisao_preserva_operacao_com_historico_monitorado(self):
        base_importacao = Base.objects.create(
            empresa=self.empresa_a,
            nome='PORTO ALEGRE',
        )
        monitorado = Inventario.objects.create(
            cliente=self.cliente,
            loja='0007001',
            base=base_importacao,
            data_inicio=date(2026, 12, 10),
            tipo='T',
            criado_por=self.admin_a,
        )
        IdentidadeOperacaoMonitorada.objects.create(
            inventario=monitorado,
            empresa=self.empresa_a,
            cliente=self.cliente,
            loja='0007001',
            data_operacional=date(2026, 12, 10),
            tipo='T',
            sequencia_oxxo='0009001',
            fonte=IdentidadeOperacaoMonitorada.Fonte.REFERENCIA_OXXO,
            confirmada=True,
        )
        superuser = User.objects.create_superuser('m8-superuser', password='teste')
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Dezembro'
        sheet.append(['SIGLA', 'Nº DA LOJA', 'DATA', 'REGIONAL', 'TIPO'])
        sheet.append(['OXX', '0007002', date(2026, 12, 11), 'PORTO ALEGRE', 'T'])
        buffer = BytesIO()
        workbook.save(buffer)
        arquivo = SimpleUploadedFile(
            'calendario.xlsx',
            buffer.getvalue(),
            content_type=(
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            ),
        )
        self.client.force_login(superuser)
        response = self.client.post(
            reverse('insumos:importar_excel'),
            {
                'empresa_padrao': str(self.empresa_a.pk),
                'arquivo': arquivo,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Inventario.objects.filter(pk=monitorado.pk).exists())
        self.assertTrue(
            Inventario.objects.filter(
                base=base_importacao,
                loja='0007002',
                data_inicio=date(2026, 12, 11),
                tipo='T',
            ).exists()
        )
        resumo = self.client.session['resumo_importacao_excel']
        self.assertEqual(resumo['preservados_monitoramento'], 1)
        self.assertEqual(resumo['removidos'], 0)

    def test_m10_importacao_reprocessa_pendencia_afetada_sem_reenvio(self):
        base_importacao = Base.objects.create(
            empresa=self.empresa_a,
            nome='PORTO ALEGRE',
        )
        agente = self.novo_agente()
        evento = EventoMonitoramento.objects.create(
            agente=agente,
            empresa=self.empresa_a,
            tipo=EventoMonitoramento.Tipo.EVENTO,
            situacao=EventoMonitoramento.Situacao.PENDENTE,
            ordem_origem=1,
            ciclo_declarado=1,
            observado_em=timezone.now(),
            payload_hash='e' * 64,
            payload={'Status Collect': 'ABERTO'},
            mudancas=['Leitura inicial'],
            numero_serie_snapshot=agente.numero_serie_snapshot,
            loja_snapshot='0007003',
            data_operacional_snapshot=date(2026, 12, 12),
        )
        decisao = DecisaoVinculoEvento.objects.create(
            evento=evento,
            status=DecisaoVinculoEvento.Status.PENDENTE_AGENDA,
            motivo='agenda_ausente',
        )
        superuser = User.objects.create_superuser('m10-superuser', password='teste')
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Dezembro'
        sheet.append(['SIGLA', 'Nº DA LOJA', 'DATA', 'REGIONAL', 'TIPO'])
        sheet.append(['OXX', '0007003', date(2026, 12, 12), 'PORTO ALEGRE', 'T'])
        buffer = BytesIO()
        workbook.save(buffer)
        self.client.force_login(superuser)
        response = self.client.post(reverse('insumos:importar_excel'), {
            'empresa_padrao': str(self.empresa_a.pk),
            'arquivo': SimpleUploadedFile(
                'calendario-m10.xlsx', buffer.getvalue(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            ),
        })
        self.assertEqual(response.status_code, 302)
        decisao.refresh_from_db()
        resumo = self.client.session['resumo_importacao_excel']
        self.assertTrue(decisao.estado_aplicado, resumo)
        self.assertEqual(EventoMonitoramento.objects.filter(pk=evento.pk).count(), 1)
        self.assertEqual(resumo['pendencias_monitoramento_reprocessadas'], 1)
        self.assertEqual(resumo['pendencias_monitoramento_aplicadas'], 1)


class PolicyTests(MonitoramentoFixtureMixin, TestCase):
    def test_policy_reutiliza_escopo_de_bases_dos_inventarios(self):
        gestor_ids = set(
            MonitoramentoPolicy.inventarios(
                self.gestor_a, Inventario.objects.all()
            ).values_list('pk', flat=True)
        )
        self.assertEqual(gestor_ids, {self.inventario_a1.pk})
        admin_ids = set(
            MonitoramentoPolicy.inventarios(
                self.admin_a, Inventario.objects.all()
            ).values_list('pk', flat=True)
        )
        self.assertEqual(
            admin_ids,
            {self.inventario_a1.pk, self.inventario_a2.pk},
        )
        self.assertNotIn(self.inventario_b.pk, admin_ids)

    def test_pendencia_sem_inventario_so_aparece_na_base_autorizada(self):
        agente_a = self.novo_agente()
        agente_b = self.novo_agente(
            equipamento=self.equipamento_b,
            chave='b',
        )
        agora = timezone.now()
        for agente, loja, hash_char in (
            (agente_a, '0001234', 'c'),
            (agente_b, '0009999', 'd'),
        ):
            EventoMonitoramento.objects.create(
                agente=agente,
                empresa=agente.empresa,
                tipo=EventoMonitoramento.Tipo.LEITURA,
                ordem_origem=1,
                ciclo_declarado=1,
                observado_em=agora,
                payload_hash=hash_char * 64,
                numero_serie_snapshot=agente.numero_serie_snapshot,
                loja_snapshot=loja,
            )
        visiveis = MonitoramentoPolicy.eventos(
            self.gestor_a, EventoMonitoramento.objects.all()
        )
        self.assertEqual(list(visiveis.values_list('agente_id', flat=True)), [agente_a.pk])

    def test_admin_tecnico_e_somente_leitura_e_respeita_escopo(self):
        agente_a = self.novo_agente()
        self.novo_agente(equipamento=self.equipamento_b, chave='b')
        request = RequestFactory().get('/admin/monitoramento/agentenotebook/')
        request.user = self.gestor_a
        model_admin = AgenteNotebookAdmin(AgenteNotebook, admin.site)
        self.assertEqual(
            list(model_admin.get_queryset(request).values_list('pk', flat=True)),
            [agente_a.pk],
        )
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request, agente_a))
