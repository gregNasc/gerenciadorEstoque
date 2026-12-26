from django.db import migrations


CODIGO = 'monitoramento'


def criar_modulo(apps, schema_editor):
    Modulo = apps.get_model('estoque', 'Modulo')
    ModuloEmpresa = apps.get_model('estoque', 'ModuloEmpresa')
    Empresa = apps.get_model('estoque', 'Empresa')
    modulo, _ = Modulo.objects.update_or_create(
        codigo=CODIGO,
        defaults={
            'nome': 'Monitoramento de Inventários',
            'descricao': 'Central operacional OXXO e comunicação dos notebooks.',
            'ativo': True,
            'ordem': 85,
        },
    )
    ModuloEmpresa.objects.bulk_create([
        ModuloEmpresa(empresa_id=empresa_id, modulo=modulo, habilitado=False)
        for empresa_id in Empresa.objects.values_list('pk', flat=True)
        if not ModuloEmpresa.objects.filter(empresa_id=empresa_id, modulo=modulo).exists()
    ])


def remover_modulo(apps, schema_editor):
    Modulo = apps.get_model('estoque', 'Modulo')
    ModuloEmpresa = apps.get_model('estoque', 'ModuloEmpresa')
    modulos = Modulo.objects.filter(codigo=CODIGO)
    ModuloEmpresa.objects.filter(modulo__in=modulos).delete()
    modulos.delete()


class Migration(migrations.Migration):
    dependencies = [
        ('estoque', '0078_custodia_local_fisico_livre'),
        ('monitoramento', '0002_auditoriacredencialagente_decisaovinculoevento_and_more'),
    ]
    operations = [migrations.RunPython(criar_modulo, remover_modulo)]
