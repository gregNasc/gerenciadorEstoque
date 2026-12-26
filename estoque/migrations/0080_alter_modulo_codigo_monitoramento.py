from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('estoque', '0078_custodia_local_fisico_livre'),
    ]
    operations = [
        migrations.AlterField(
            model_name='modulo',
            name='codigo',
            field=models.SlugField(
                choices=[
                    ('estoque', 'Estoque'),
                    ('equipamentos', 'Equipamentos'),
                    ('sick', 'SICK'),
                    ('transferencias', 'Transferências'),
                    ('emprestimos', 'Empréstimos'),
                    ('insumos', 'Insumos'),
                    ('checklist', 'Checklist'),
                    ('chamados', 'Chamados'),
                    ('ordens_servico', 'Ordens de serviço'),
                    ('catalogo', 'Catálogo'),
                    ('tory', 'Tory'),
                    ('auditorias', 'Auditorias'),
                    ('documentacao', 'Documentação'),
                    ('usuarios', 'Usuários'),
                    ('cadastros', 'Cadastros'),
                    ('monitoramento', 'Monitoramento de Inventários'),
                ],
                max_length=40,
                unique=True,
            ),
        ),
    ]
