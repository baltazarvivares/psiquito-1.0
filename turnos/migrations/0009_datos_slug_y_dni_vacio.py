from django.db import migrations
from django.utils.crypto import get_random_string
from django.utils.text import slugify

SLUG_MAX_LENGTH = 60


def completar_slugs_y_dni(apps, schema_editor):
    """Empty DNIs become NULL; every psychologist gets a unique agenda slug.

    The slug logic is inlined (not imported from models) so this migration
    keeps working if the model helpers change later.
    """
    Persona = apps.get_model("turnos", "Persona")
    Psicologo = apps.get_model("turnos", "Psicologo")
    Persona.objects.filter(dni="").update(dni=None)

    usados = set(
        Psicologo.objects.exclude(slug__isnull=True)
        .exclude(slug="")
        .values_list("slug", flat=True)
    )
    for psicologo in Psicologo.objects.filter(slug__isnull=True).order_by("pk"):
        base = slugify(f"{psicologo.first_name} {psicologo.last_name}")
        if not base:
            base = f"profesional-{get_random_string(6, 'abcdefghijkmnpqrstuvwxyz23456789')}"
        base = base[: SLUG_MAX_LENGTH - 4].strip("-")
        slug, sufijo = base, 2
        while slug in usados:
            slug = f"{base}-{sufijo}"
            sufijo += 1
        usados.add(slug)
        Psicologo.objects.filter(pk=psicologo.pk).update(slug=slug)


class Migration(migrations.Migration):

    dependencies = [
        ("turnos", "0008_reserva_publica_campos"),
    ]

    operations = [
        migrations.RunPython(completar_slugs_y_dni, migrations.RunPython.noop),
    ]
