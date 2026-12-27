import json
import secrets

from django.test import TestCase
from django.urls import reverse

from monitoramento.models import AgenteNotebook, InstalacaoPendente


class InscricaoRenderTests(TestCase):
    def setUp(self):
        self.token = secrets.token_urlsafe(32)
        self.body = dict(versao_esquema=1, versao_agente="M.13.7",
                         numero_serie="C1GB1M3", chave_instalacao="A"*563+"=")

    def enviar(self):
        return self.client.post(reverse("monitoramento:identificacao"),
                                json.dumps(self.body), content_type="application/json",
                                secure=True, HTTP_AUTHORIZATION="Bearer "+self.token)

    def test_inscricao_repetida_nao_autoriza(self):
        for _ in range(2):
            r = self.enviar()
            self.assertEqual(r.status_code, 202)
            self.assertEqual(r.json(), {"situacao":"AGUARDANDO_TI"})
        self.assertEqual(InstalacaoPendente.objects.count(), 1)
        self.assertFalse(AgenteNotebook.objects.exists())

    def test_painel_requer_login(self):
        url = reverse("monitoramento:instalacoes")
        self.assertEqual(url, "/monitoramento/instalacoes/")
        self.assertEqual(self.client.get(url, secure=True).status_code, 302)

    def test_contrato_preservado(self):
        self.body["outro"] = True
        self.assertEqual(self.enviar().status_code, 400)
        self.assertFalse(InstalacaoPendente.objects.exists())
