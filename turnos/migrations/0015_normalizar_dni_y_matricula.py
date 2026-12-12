# Normaliza DNI (sin puntos, espacios ni guiones) y matrícula (sin espacios
# de más, en mayúsculas) y hace la matrícula única sin importar mayúsculas.
#
# Si la normalización deja dos cuentas con el mismo DNI o dos profesionales
# con la misma matrícula, la migración falla sin tocar nada y lista los
# valores repetidos: hay que corregirlos a mano y volver a migrar.

import re
from collections import defaultdict

import django.db.models.functions.text
from django.db import migrations, models


# Copias congeladas de turnos.models.normalizar_dni / normalizar_matricula.
def _normalizar_dni(dni):
    return re.sub(r"[.\s-]+", "", dni or "") or None


def _normalizar_matricula(matricula):
    return " ".join((matricula or "").split()).upper()


def _repetidos(filas, normalizar):
    """``{valor normalizado: [pk, ...]}`` of the values that would collide."""
    por_valor = defaultdict(list)
    for pk, valor in filas:
        normalizado = normalizar(valor)
        if normalizado is not None:
            por_valor[normalizado].append(pk)
    return {valor: pks for valor, pks in por_valor.items() if len(pks) > 1}


def normalizar(apps, schema_editor):
    Persona = apps.get_model('turnos', 'Persona')
    Psicologo = apps.get_model('turnos', 'Psicologo')

    personas = list(Persona.objects.exclude(dni__isnull=True).values_list('pk', 'dni'))
    psicologos = list(Psicologo.objects.values_list('pk', 'matricula'))
    errores = []
    for valor, pks in _repetidos(personas, _normalizar_dni).items():
        errores.append(f"DNI {valor!r} quedaría repetido en las cuentas {pks}")
    for valor, pks in _repetidos(psicologos, _normalizar_matricula).items():
        errores.append(f"Matrícula {valor!r} quedaría repetida en los profesionales {pks}")
    vacias = [pk for pk, matricula in psicologos if not _normalizar_matricula(matricula)]
    if vacias:
        errores.append(f"Matrícula vacía en los profesionales {vacias}")
    if errores:
        raise RuntimeError(
            "No se puede normalizar DNI/matrícula sin generar duplicados. "
            "Corregí estos datos y volvé a correr migrate:\n- " + "\n- ".join(errores)
        )

    # Normalizing is idempotent: with no collisions among the normalized
    # values, no intermediate update can hit the UNIQUE either.
    for pk, dni in personas:
        normalizado = _normalizar_dni(dni)
        if normalizado != dni:
            Persona.objects.filter(pk=pk).update(dni=normalizado)
    for pk, matricula in psicologos:
        normalizada = _normalizar_matricula(matricula)
        if normalizada != matricula:
            Psicologo.objects.filter(pk=pk).update(matricula=normalizada)


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0014_reserva_publica_siempre_verificada'),
    ]

    operations = [
        migrations.RunPython(normalizar, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='psicologo',
            name='matricula',
            field=models.CharField(max_length=50),
        ),
        migrations.AddConstraint(
            model_name='psicologo',
            constraint=models.UniqueConstraint(django.db.models.functions.text.Upper('matricula'), name='psicologo_matricula_unica_ci', violation_error_message='Esa matrícula ya está registrada.'),
        ),
    ]
