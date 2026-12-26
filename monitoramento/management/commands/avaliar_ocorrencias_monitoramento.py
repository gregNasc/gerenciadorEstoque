from django.core.management.base import BaseCommand

from monitoramento.services.ocorrencias import avaliar_ocorrencias


class Command(BaseCommand):
    help = 'Avalia ocorrências temporais do Inventory Monitor de forma idempotente.'

    def handle(self, *args, **options):
        resultado = avaliar_ocorrencias()
        if resultado['concorrente']:
            self.stdout.write('Avaliação ignorada: outra execução mantém o bloqueio.')
            return
        self.stdout.write(self.style.SUCCESS(
            f"Avaliadas: {resultado['avaliadas']} | Alteradas: {resultado['alteradas']}"
        ))
