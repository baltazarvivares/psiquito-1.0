import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("turnos", "0010_psicologo_slug_unico"),
    ]

    operations = [
        # Las filas existentes toman el momento de la migración; las nuevas,
        # el de su alta (auto_now_add).
        migrations.AddField(
            model_name="turno",
            name="creado_en",
            field=models.DateTimeField(
                auto_now_add=True, default=django.utils.timezone.now
            ),
            preserve_default=False,
        ),
    ]
