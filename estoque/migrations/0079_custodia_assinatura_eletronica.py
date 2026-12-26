from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('estoque', '0078_custodia_local_fisico_livre'),
    ]
    run_before = [('estoque', '0080_alter_modulo_codigo_monitoramento')]

    operations = [
        migrations.AddField(
            model_name='custodia',
            name='tipo_assinatura',
            field=models.CharField(
                choices=[
                    ('PRESENCIAL', 'Assinatura presencial'),
                    ('ELETRONICA', 'Assinatura eletrônica'),
                ],
                default='PRESENCIAL',
                max_length=20,
                verbose_name='Forma de assinatura',
            ),
        ),
        migrations.AddField(
            model_name='custodia',
            name='responsavel_entrega_email',
            field=models.EmailField(
                blank=True,
                default='',
                max_length=254,
                verbose_name='E-mail do responsável pela entrega',
            ),
        ),
        migrations.AddConstraint(
            model_name='custodia',
            constraint=models.CheckConstraint(
                condition=models.Q(tipo_assinatura__in=('PRESENCIAL', 'ELETRONICA')),
                name='custodia_tipo_assinatura_valido',
            ),
        ),
    ]
