from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('monitoramento','0005_equipamento_opcional')]
    operations = [
        migrations.CreateModel(name='InstalacaoPendente', fields=[
            ('identidade',models.CharField(max_length=64,primary_key=True,serialize=False)),
            ('serie',models.CharField(max_length=100)),
            ('publica',models.CharField(max_length=564)),
            ('prefixo',models.CharField(max_length=8)),
            ('versao',models.CharField(max_length=40)),
            ('criada',models.DateTimeField(auto_now_add=True)),
            ('contato',models.DateTimeField(db_index=True)),
            ('envelope',models.CharField(max_length=512,blank=True)),
            ('agente',models.OneToOneField(null=True,on_delete=models.CASCADE,to='monitoramento.agentenotebook')),
        ])
    ]
