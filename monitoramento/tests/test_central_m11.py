from datetime import date, timedelta
from uuid import uuid4

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from estoque.models import Modulo, ModuloEmpresa
from insumos.models import Inventario
from monitoramento.models import (
    AuditoriaDocumentalCiclo,
    CicloMonitoramento,
    EstadoOperacaoMonitorada,
)
from monitoramento.services.central import (
    CentralMonitoramentoService,
    mapear_dados_apresentacao,
)
from monitoramento.services.credenciais import emitir_credencial
from monitoramento.tests.test_foundation import MonitoramentoFixtureMixin


class CentralM11Tests(MonitoramentoFixtureMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        permissao = Permission.objects.get(
            content_type__app_label='monitoramento',
            codename='visualizar_central',
        )
        historico = Permission.objects.get(
            content_type__app_label='monitoramento',
            codename='visualizar_historico',
        )
        credenciais = Permission.objects.get(
            content_type__app_label='monitoramento',
            codename='gerenciar_credenciais',
        )
        cls.admin_a.user_permissions.add(permissao, historico, credenciais)
        cls.admin_b.user_permissions.add(permissao, historico)
        modulo = Modulo.objects.get(codigo='monitoramento')
        ModuloEmpresa.objects.update_or_create(
            empresa=cls.empresa_a, modulo=modulo,
            defaults={'habilitado': True},
        )
        ModuloEmpresa.objects.update_or_create(
            empresa=cls.empresa_b, modulo=modulo,
            defaults={'habilitado': True},
        )

    def setUp(self):
        self.client.force_login(self.admin_a)

    def _estado(self, inventario=None, **overrides):
        inventario = inventario or self.inventario_a1
        defaults = {
            'empresa': inventario.base.empresa,
            'status_operacional': EstadoOperacaoMonitorada.StatusOperacional.ABERTO,
            'primeira_leitura_em': timezone.now() - timedelta(hours=1),
            'ultima_leitura_valida_em': timezone.now(),
            'dados_atuais': {'Progresso': '80%', 'Divergências e Não Contados': 2},
        }
        defaults.update(overrides)
        return EstadoOperacaoMonitorada.objects.create(inventario=inventario, **defaults)

    def test_central_exige_permissao_funcional(self):
        sem_permissao = User.objects.create_user('sem-monitor')
        self.client.force_login(sem_permissao)
        response = self.client.get(reverse('monitoramento:central'))
        self.assertIn(response.status_code, {403, 404})

    def test_central_aplica_tenant_antes_de_exibir_ids(self):
        response = self.client.get(reverse('monitoramento:central'), {
            'data_inicio': '2026-12-18', 'data_fim': '2026-12-18',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '0001234')
        self.assertContains(response, '0005678')
        self.assertNotContains(response, '0009999')
        detalhe_estranho = self.client.get(
            reverse('monitoramento:operacao_detalhe', args=[self.inventario_b.pk])
        )
        self.assertEqual(detalhe_estranho.status_code, 404)

    def test_filtros_loja_base_status_e_json_reutilizam_consulta(self):
        self._estado()
        response = self.client.get(reverse('monitoramento:central'), {
            'loja': '1234', 'base': self.base_a1.pk, 'status': 'ABERTO',
        })
        self.assertContains(response, '0001234')
        self.assertNotContains(response, '0005678')
        json_response = self.client.get(reverse('monitoramento:central_dados'), {
            'loja': '1234', 'status': 'ABERTO',
        })
        self.assertEqual(json_response.status_code, 200)
        self.assertIn('0001234', json_response.json()['html'])

    def test_atualizacao_parcial_preserva_retorno_para_central(self):
        self._estado()
        response = self.client.get(reverse('monitoramento:central_dados'), {
            'loja': '1234',
        })
        html = response.json()['html']
        self.assertIn('retorno=/monitoramento/%3Floja%3D1234', html)
        self.assertNotIn('retorno=%2Fmonitoramento%2Fdados%2F', html)

    def test_indicadores_documentos_divergencia_ciclo_e_envio(self):
        estado = self._estado(ciclo_atual=2, envio_original_confirmado=True)
        CicloMonitoramento.objects.create(
            inventario=self.inventario_a1, empresa=self.empresa_a, numero=1,
        )
        ciclo = CicloMonitoramento.objects.create(
            inventario=self.inventario_a1, empresa=self.empresa_a, numero=2,
        )
        AuditoriaDocumentalCiclo.objects.create(
            ciclo=ciclo, relatorios_presentes=4, pastas_presentes=6,
            arquivos_finais_presentes=3, observado_em=timezone.now(),
        )
        resultado = CentralMonitoramentoService.consultar(self.admin_a, {})
        self.assertEqual(resultado.indicadores['em_andamento'], 1)
        self.assertEqual(resultado.indicadores['divergencias'], 1)
        self.assertEqual(resultado.indicadores['reabertura'], 1)
        self.assertEqual(resultado.indicadores['envio_original'], 1)
        self.assertEqual(resultado.indicadores['pendencia_documental'], 1)
        self.assertEqual(estado.ciclo_atual, 2)

    def test_notebook_offline_e_contado_uma_unica_vez(self):
        agente = self.novo_agente()
        agente.ultimo_contato = timezone.now() - timedelta(minutes=6)
        agente.save(update_fields=['ultimo_contato', 'atualizado_em'])
        self._estado(agente_atual=agente)
        segundo = Inventario.objects.create(
            cliente=self.cliente, loja='0007777', base=self.base_a1,
            data_inicio=date(2026, 12, 19), tipo='T', criado_por=self.admin_a,
        )
        self._estado(inventario=segundo, agente_atual=agente)
        resultado = CentralMonitoramentoService.consultar(self.admin_a, {})
        self.assertEqual(resultado.indicadores['sem_comunicacao'], 1)

    def test_finalizado_offline_nao_e_alerta_critico(self):
        agente = self.novo_agente()
        agente.ultimo_contato = timezone.now() - timedelta(hours=1)
        agente.save(update_fields=['ultimo_contato', 'atualizado_em'])
        self._estado(
            agente_atual=agente,
            status_operacional=EstadoOperacaoMonitorada.StatusOperacional.FINALIZADO,
            dados_atuais={},
        )
        linha = CentralMonitoramentoService.consultar(self.admin_a, {}).pagina.object_list[0]
        self.assertTrue(linha['finalizado'])
        self.assertFalse(linha['critico'])

    def test_detalhe_exibe_secoes_com_dados_operacionais_e_preserva_zero(self):
        self._estado(dados_atuais={
            'Cadastro': 'Importado',
            'TAGs fechadas / mapeadas': '156 / 168',
            'Transmissões': 0,
            'Sequência importada': 'SEQ-0123',
            'Ruptura Geral': 'Sem vínculo confirmado',
            'Carga · geração observada': 'Observada na leitura',
        })
        response = self.client.get(
            reverse('monitoramento:operacao_detalhe', args=[self.inventario_a1.pk])
        )
        for texto in (
            'Etapas do inventário', 'Contagem e equipe', 'Relatórios da loja',
            'Validação do cadastro', 'Carga dos coletores', 'Linha do tempo',
            'Importado', '156 / 168', 'SEQ-0123', 'Sem vínculo confirmado',
            'Observada na leitura',
        ):
            self.assertContains(response, texto)
        self.assertIn(('Transmissões', 0), dict(response.context['secoes'])['Contagem e equipe'])

    def test_variantes_de_carga_aparecem_no_detalhe(self):
        self._estado(dados_atuais={
            'Carga dos coletores': 'Completa',
            'Carga · arquivos': '12/12',
            'Carga · MC-65': '8',
            'Carga · Android': '4',
            'Carga · atualidade': 'Atual',
            'Carga · consistência': 'Consistente',
        })
        response = self.client.get(
            reverse('monitoramento:operacao_detalhe', args=[self.inventario_a1.pk])
        )
        self.assertEqual(response.status_code, 200)
        for texto in ('Completa', '12/12', 'Atual', 'Consistente'):
            self.assertContains(response, texto)

    def test_campos_canonicos_da_m9_tem_prioridade_na_apresentacao(self):
        dados = {
            'Progresso estimado': '42%',
            'Progresso': 'legado',
            'Total de Peças': 420,
            'Total de peças': 999,
        }
        apresentacao = mapear_dados_apresentacao(dados)
        self.assertEqual(apresentacao['progresso'], '42%')
        self.assertEqual(apresentacao['total'], 420)

    def test_campos_legados_continuam_compativeis(self):
        apresentacao = mapear_dados_apresentacao({
            'Progresso': '18%',
            'Total de peças': 180,
        })
        self.assertEqual(apresentacao['progresso'], '18%')
        self.assertEqual(apresentacao['total'], 180)

    def test_zero_numerico_e_zero_percentual_sao_preservados(self):
        apresentacao = mapear_dados_apresentacao({
            'Progresso estimado': '0%',
            'Total de Peças': 0,
        })
        self.assertEqual(apresentacao['progresso'], '0%')
        self.assertEqual(apresentacao['total'], 0)
        self.assertEqual(mapear_dados_apresentacao({}, total_planejado=0)['total'], 0)

    def test_none_e_texto_vazio_usam_alternativa_e_depois_ausente(self):
        apresentacao = mapear_dados_apresentacao({
            'Progresso estimado': '',
            'Progresso': '7%',
            'Total de Peças': None,
            'Total de peças': 70,
        })
        self.assertEqual(apresentacao['progresso'], '7%')
        self.assertEqual(apresentacao['total'], 70)
        self.assertEqual(mapear_dados_apresentacao({})['progresso'], '—')
        self.assertEqual(mapear_dados_apresentacao({})['total'], '—')

    def test_campos_canonicos_aparecem_em_html_json_e_detalhe(self):
        self._estado(dados_atuais={
            'Progresso estimado': '63%',
            'Total de Peças': 630,
        })
        central = self.client.get(reverse('monitoramento:central'), {
            'data_inicio': '2026-12-18', 'data_fim': '2026-12-18',
        })
        atualizacao = self.client.get(reverse('monitoramento:central_dados'), {
            'data_inicio': '2026-12-18', 'data_fim': '2026-12-18',
        })
        detalhe = self.client.get(
            reverse('monitoramento:operacao_detalhe', args=[self.inventario_a1.pk])
        )
        self.assertContains(central, '63%')
        self.assertContains(central, '630')
        self.assertIn('63%', atualizacao.json()['html'])
        self.assertIn('630', atualizacao.json()['html'])
        self.assertContains(detalhe, '63%')
        self.assertContains(detalhe, '630')

    def test_leitura_m9_sem_sessao_alimenta_central_m11(self):
        agente, token = emitir_credencial(
            numero_serie=self.equipamento_a.numero_serie,
            empresa_id=self.empresa_a.pk,
            usuario=self.admin_a,
        )
        self.client.logout()
        resposta_api = self.client.post(
            reverse('monitoramento:leituras'),
            {
                'evento': str(uuid4()),
                'versao_esquema': 1,
                'numero_serie': agente.numero_serie_snapshot,
                'tipo': 'EVENTO',
                'observado_em': timezone.now().isoformat(),
                'ordem_origem': 1,
                'loja': self.inventario_a1.loja,
                'data_operacional': self.inventario_a1.data_inicio.isoformat(),
                'ciclo': 1,
                'dados': {
                    'Status Collect': 'ABERTO',
                    'Progresso estimado': '51%',
                    'Total de Peças': 510,
                },
                'mudancas': ['Leitura canônica simulada'],
            },
            content_type='application/json',
            secure=True,
            HTTP_AUTHORIZATION=f'Bearer {token}',
        )
        self.assertEqual(resposta_api.status_code, 200)
        self.client.force_login(self.admin_a)
        central = self.client.get(reverse('monitoramento:central'), {
            'data_inicio': '2026-12-18', 'data_fim': '2026-12-18',
        })
        self.assertContains(central, '51%')
        self.assertContains(central, '510')

    def test_abertura_padrao_mostra_somente_inventarios_do_dia(self):
        hoje = timezone.localdate()
        Inventario.objects.create(
            cliente=self.cliente, loja='HOJE001', base=self.base_a1,
            data_inicio=hoje, tipo='T', criado_por=self.admin_a,
        )
        response = self.client.get(reverse('monitoramento:central'))
        self.assertContains(response, 'HOJE001')
        self.assertNotContains(response, self.inventario_a1.loja)

    def test_paginacao_estavel(self):
        for numero in range(30):
            Inventario.objects.create(
                cliente=self.cliente, loja=f'91{numero:05d}', base=self.base_a1,
                data_inicio=date(2026, 12, 18), tipo='T', criado_por=self.admin_a,
            )
        primeira = CentralMonitoramentoService.consultar(self.admin_a, {'pagina': '1'})
        segunda = CentralMonitoramentoService.consultar(self.admin_a, {'pagina': '2'})
        ids_1 = {x['inventario'].pk for x in primeira.pagina}
        ids_2 = {x['inventario'].pk for x in segunda.pagina}
        self.assertEqual(len(ids_1), 25)
        self.assertTrue(ids_1.isdisjoint(ids_2))

    def test_menu_depende_do_modulo_e_da_permissao(self):
        response = self.client.get(reverse('monitoramento:central'))
        self.assertContains(response, 'Monitoramento de Inventários')
        configuracao = ModuloEmpresa.objects.get(
            empresa=self.empresa_a, modulo__codigo='monitoramento',
        )
        configuracao.habilitado = False
        configuracao.save(update_fields=['habilitado', 'atualizado_em'])
        response = self.client.get(reverse('monitoramento:central'))
        self.assertIn(response.status_code, {403, 404})
