from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('monitoramento', '0004_ocorrencias_tempo_real'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.AlterField(
            model_name='agentenotebook', name='equipamento',
            field=models.OneToOneField(blank=True, null=True, on_delete=models.PROTECT,
                related_name='agente_monitoramento', to='estoque.equipamento'),
        ),
    ]
