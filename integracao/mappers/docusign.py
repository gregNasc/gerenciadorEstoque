import base64
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings
from django.utils.dateparse import parse_datetime

from estoque.models import TermoDevolucaoCustodia, TermoEntregaCustodia
from integracao.exceptions import DocusignConfigurationError, DocusignWebhookError


class DocusignEnvelopeMapper:
    @classmethod
    def build(cls, *, termo, config, idempotency_key):
        custodia = cls._custodia(termo)
        snapshot = termo.dados_snapshot
        recipients, participants = cls._recipients(
            termo=termo, snapshot=snapshot, config=config,
        )
        with termo.arquivo_pdf.open('rb') as source:
            encoded_document = base64.b64encode(source.read()).decode('ascii')
        is_delivery = isinstance(termo, TermoEntregaCustodia)
        document_label = 'Termo de Entrega' if is_delivery else 'Termo de Devolução'
        filename = Path(termo.arquivo_pdf.name).name or 'termo-custodia.pdf'
        app_url = settings.APP_BASE_URL.rstrip('/')
        if urlparse(app_url).scheme != 'https':
            raise DocusignConfigurationError(
                'APP_BASE_URL deve usar HTTPS para receber webhooks DocuSign.'
            )
        webhook_url = f'{app_url}/integracao/docusign/webhook/'
        payload = {
            'emailSubject': f'{document_label} de ativos em custódia',
            'emailBlurb': (
                'Revise e assine o termo de ativos em custódia. O documento '
                'seguirá, em ordem, para todas as partes informadas no termo.'
            ),
            'documents': [{
                'documentBase64': encoded_document,
                'name': filename,
                'fileExtension': 'pdf',
                'documentId': '1',
            }],
            'recipients': recipients,
            'customFields': {
                'textCustomFields': [
                    {'name': 'idempotency_key', 'value': idempotency_key},
                    {'name': 'empresa_id', 'value': str(custodia.empresa_id)},
                ],
            },
            'eventNotification': {
                'url': webhook_url,
                'deliveryMode': 'SIM',
                'loggingEnabled': 'true',
                'requireAcknowledgment': 'true',
                'includeDocuments': 'false',
                'includeHMAC': 'true',
                'envelopeEvents': [
                    {'envelopeEventStatusCode': status}
                    for status in ('sent', 'delivered', 'completed', 'declined', 'voided')
                ],
                'recipientEvents': [
                    {'recipientEventStatusCode': status}
                    for status in ('Delivered', 'Completed', 'Declined')
                ],
            },
            'status': 'sent',
        }
        return payload, participants

    @classmethod
    def _recipients(cls, *, termo, snapshot, config):
        colaborador = snapshot.get('colaborador') or {}
        if isinstance(termo, TermoEntregaCustodia):
            responsavel = snapshot.get('responsavel_entrega') or {}
            responsavel_anchor = 'RESPONSÁVEL PELA ENTREGA'
        else:
            responsavel = snapshot.get('responsavel_recebimento') or {}
            responsavel_anchor = 'RESPONSÁVEL PELO RECEBIMENTO'
        testemunhas = list(snapshot.get('testemunhas') or [])
        while len(testemunhas) < 2:
            testemunhas.append({})
        if not testemunhas[0].get('email') and config.email_testemunha_rh:
            testemunhas[0] = {
                **testemunhas[0],
                'nome': testemunhas[0].get('nome') or config.nome_testemunha_rh,
                'email': config.email_testemunha_rh,
            }
        pessoas = [
            ('CUSTODIANTE', colaborador, 'CUSTODIANTE'),
            ('RESPONSAVEL', responsavel, responsavel_anchor),
            ('TESTEMUNHA_1', testemunhas[0], 'DEPARTAMENTO PESSOAL'),
            ('TESTEMUNHA_2', testemunhas[1], 'TESTEMUNHA 2'),
        ]
        for papel, pessoa, _anchor in pessoas:
            if not (pessoa.get('nome') or '').strip() or not (pessoa.get('email') or '').strip():
                raise DocusignConfigurationError(
                    f'Nome e e-mail são obrigatórios para {papel.lower().replace("_", " ")}.'
                )
        signers = []
        participants = []
        for index, (papel, pessoa, anchor) in enumerate(pessoas, start=1):
            recipient = {
                'email': pessoa['email'].strip().lower(),
                'name': pessoa['nome'].strip(),
                'recipientId': str(index),
                'routingOrder': str(index),
                'tabs': {'signHereTabs': [{
                    'anchorString': anchor,
                    'anchorUnits': 'pixels',
                    'anchorXOffset': '5',
                    'anchorYOffset': '18',
                }]},
            }
            signers.append(recipient)
            participants.append({
                'role': papel,
                'name': recipient['name'],
                'email': recipient['email'],
                'routing_order': index,
            })
        return {'signers': signers}, participants

    @staticmethod
    def _custodia(termo):
        if isinstance(termo, TermoEntregaCustodia):
            return termo.custodia
        if isinstance(termo, TermoDevolucaoCustodia):
            return termo.devolucao.custodia
        raise DocusignConfigurationError('Tipo de termo não suportado pelo DocuSign.')


class DocusignWebhookMapper:
    SENSITIVE_TOKENS = (
        'authorization', 'password', 'token', 'secret', 'documentpdf',
        'pdfbytes', 'documentbase64',
    )

    @classmethod
    def parse(cls, payload):
        if not isinstance(payload, dict):
            raise DocusignWebhookError('Payload DocuSign inválido.')
        data = payload.get('data') or {}
        summary = data.get('envelopeSummary') or {}
        envelope_id = str(
            data.get('envelopeId') or summary.get('envelopeId') or ''
        ).strip()
        event_type = str(payload.get('event') or '').strip()
        status = str(summary.get('status') or data.get('status') or '').strip()
        occurred_raw = payload.get('generatedDateTime') or data.get('timestamp')
        occurred_at = parse_datetime(occurred_raw) if occurred_raw else None
        if not envelope_id or not event_type:
            raise DocusignWebhookError(
                'Evento DocuSign sem envelope ou tipo de evento.'
            )
        return {
            'envelope_id': envelope_id,
            'event_type': event_type,
            'status': status,
            'occurred_at': occurred_at,
            'payload': cls._sanitize(payload),
        }

    @classmethod
    def _sanitize(cls, value):
        if isinstance(value, dict):
            return {
                key: cls._sanitize(item)
                for key, item in value.items()
                if not any(token in key.lower() for token in cls.SENSITIVE_TOKENS)
            }
        if isinstance(value, list):
            return [cls._sanitize(item) for item in value]
        return value
