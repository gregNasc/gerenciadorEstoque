import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError

from monitoramento.models import AgenteNotebook
from monitoramento.services.credenciais import emitir_credencial, revogar_credencial


class Command(BaseCommand):
    help = 'Emite, rotaciona ou revoga uma credencial individual do agente.'

    def add_arguments(self, parser):
        parser.add_argument('numero_serie')
        parser.add_argument('empresa', type=int)
        parser.add_argument('--usuario', required=True)
        parser.add_argument('--url')
        parser.add_argument('--saida', type=Path)
        parser.add_argument('--rotacionar', action='store_true')
        parser.add_argument('--revogar', action='store_true')
        parser.add_argument('--motivo', default='')

    def handle(self, *args, **options):
        usuario = get_user_model().objects.filter(
            username=options['usuario'], is_active=True,
        ).first()
        if usuario is None:
            raise CommandError('Usuário administrativo inválido.')
        try:
            if options['revogar']:
                agente = AgenteNotebook.objects.filter(
                    numero_serie_snapshot=options['numero_serie'].strip().upper(),
                    empresa_id=options['empresa'],
                ).first()
                if agente is None:
                    raise CommandError('Instalação não encontrada.')
                revogar_credencial(
                    agente=agente,
                    usuario=usuario,
                    motivo=options['motivo'],
                )
                self.stdout.write('Credencial revogada.')
                return

            url = str(options['url'] or '').rstrip('/')
            saida = options['saida']
            parsed = urlsplit(url)
            if (
                parsed.scheme != 'https'
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or saida is None
            ):
                raise CommandError('Informe --url HTTPS e --saida válidos.')
            agente, token = emitir_credencial(
                numero_serie=options['numero_serie'],
                empresa_id=options['empresa'],
                usuario=usuario,
                rotacionar=options['rotacionar'],
            )
            configuracao = {
                'url': url,
                'token': token,
                'numero_serie': agente.numero_serie_snapshot,
                'empresa': agente.empresa_id,
                'versao_esquema': 1,
            }
            saida = saida.resolve()
            saida.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(
                os.open(saida, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                'w', encoding='utf-8',
            ) as arquivo:
                json.dump(configuracao, arquivo, ensure_ascii=False)
            self.stdout.write(
                'Credencial gerada no arquivo informado. Transfira por canal privado.'
            )
        except (PermissionDenied, ValidationError) as exc:
            mensagens = getattr(exc, 'messages', None)
            raise CommandError(' '.join(mensagens) if mensagens else str(exc)) from exc
