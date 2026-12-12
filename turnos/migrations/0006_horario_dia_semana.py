"""Replace the free-text Horario.nomDia with a numeric weekday (lunes=0)."""

import unicodedata

import django.core.validators
from django.db import migrations, models


DIAS = (
    "lunes",
    "martes",
    "miercoles",
    "jueves",
    "viernes",
    "sabado",
    "domingo",
)


def _normalizar_dia(dia):
    """Same normalization the app used for nomDia (case and accent free)."""
    return (
        unicodedata.normalize("NFKD", (dia or "").strip().lower())
        .encode("ascii", "ignore")
        .decode("ascii")
    )


def nomdia_a_dia_semana(apps, schema_editor):
    Horario = apps.get_model("turnos", "Horario")
    invalidos = []
    for horario in Horario.objects.all():
        nombre = _normalizar_dia(horario.nomDia)
        if nombre not in DIAS:
            invalidos.append(f"#{horario.pk} ({horario.nomDia!r})")
            continue
        horario.dia_semana = DIAS.index(nombre)
        horario.save(update_fields=["dia_semana"])
    if invalidos:
        raise ValueError(
            "No se pudo convertir el día de estos horarios: "
            + ", ".join(invalidos)
            + ". Corregí nomDia y volvé a migrar."
        )


def dia_semana_a_nomdia(apps, schema_editor):
    Horario = apps.get_model("turnos", "Horario")
    for horario in Horario.objects.all():
        horario.nomDia = DIAS[horario.dia_semana]
        horario.save(update_fields=["nomDia"])


DIA_SEMANA_CHOICES = [
    (0, "Lunes"),
    (1, "Martes"),
    (2, "Miércoles"),
    (3, "Jueves"),
    (4, "Viernes"),
    (5, "Sábado"),
    (6, "Domingo"),
]


class Migration(migrations.Migration):

    dependencies = [
        ("turnos", "0005_psicologo_duracion_turno_minutos_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="horario",
            name="dia_semana",
            field=models.PositiveSmallIntegerField(
                choices=DIA_SEMANA_CHOICES,
                null=True,
                validators=[django.core.validators.MaxValueValidator(6)],
            ),
        ),
        migrations.AlterField(
            model_name="horario",
            name="nomDia",
            field=models.CharField(max_length=20, blank=True, default=""),
        ),
        migrations.RunPython(nomdia_a_dia_semana, dia_semana_a_nomdia),
        migrations.RemoveField(
            model_name="horario",
            name="nomDia",
        ),
        migrations.AlterField(
            model_name="horario",
            name="dia_semana",
            field=models.PositiveSmallIntegerField(
                choices=DIA_SEMANA_CHOICES,
                validators=[django.core.validators.MaxValueValidator(6)],
            ),
        ),
        migrations.AlterModelOptions(
            name="horario",
            options={"ordering": ("dia_semana", "horaInicio")},
        ),
        migrations.AddConstraint(
            model_name="horario",
            constraint=models.CheckConstraint(
                condition=models.Q(horaInicio__lt=models.F("horaFin")),
                name="horario_inicio_antes_de_fin",
            ),
        ),
        migrations.AddConstraint(
            model_name="horario",
            constraint=models.CheckConstraint(
                condition=models.Q(dia_semana__lte=6),
                name="horario_dia_semana_valido",
            ),
        ),
    ]
