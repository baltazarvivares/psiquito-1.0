from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("turnos", "0009_datos_slug_y_dni_vacio"),
    ]

    operations = [
        migrations.AlterField(
            model_name="psicologo",
            name="slug",
            field=models.SlugField(max_length=60, unique=True),
        ),
    ]
