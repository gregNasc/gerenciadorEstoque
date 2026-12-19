from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from monitoramento.models import DecisaoVinculoEvento
from monitoramento.services.ingestao import reprocessar_decisao


class Command(BaseCommand):
    help = 'Reprocessa pendências persistidas sem exigir reenvio do notebook.'

    def add_arguments(self, parser):
        parser.add_argument('--usuario', required=True)
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument('--evento')
        group.add_argument('--pendentes', action='store_true')

    def handle(self, *args, **options):
        usuario = get_user_model().objects.filter(
            username=options['usuario'], is_active=True,
        ).first()
        if usuario is None or not (
            usuario.is_superuser
            or usuario.has_perm('monitoramento.reprocessar_pendencias')
        ):
            raise CommandError('Usuário sem autorização para reprocessar pendências.')
        queryset = DecisaoVinculoEvento.objects.filter(
            estado_aplicado=False,
            status__in=(
                DecisaoVinculoEvento.Status.PENDENTE_AGENDA,
                DecisaoVinculoEvento.Status.AMBIGUO,
            ),
        ).order_by('processada_em', 'pk')
        if options['evento']:
            queryset = queryset.filter(evento__evento=options['evento'])
        total = 0
        aplicados = 0
        for decisao in queryset.iterator(chunk_size=100):
            total += 1
            resultado = reprocessar_decisao(decisao)
            aplicados += int(resultado.estado_aplicado)
        self.stdout.write(f'Reprocessados: {total}. Aplicados: {aplicados}.')
