from django.db import migrations, models


class Migration(migrations.Migration):
    """Optional patient data, public-agenda slug (nullable for now) and reminders."""

    dependencies = [
        ("turnos", "0007_persona_email_obligatorio_unico"),
    ]

    operations = [
        migrations.AlterField(
            model_name="persona",
            name="dni",
            field=models.CharField(blank=True, max_length=20, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name="persona",
            name="genero",
            field=models.CharField(blank=True, max_length=20),
        ),
        migrations.AlterField(
            model_name="paciente",
            name="fechaNacimiento",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="turno",
            name="reconfirmacion_enviada_en",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="psicologo",
            name="slug",
            field=models.SlugField(max_length=60, null=True),
        ),
    ]
