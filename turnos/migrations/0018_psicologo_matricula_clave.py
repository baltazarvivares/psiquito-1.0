# Matrícula única ignorando mayúsculas Y separadores: "MN 1234", "MN-1234",
# "MN.1234", "MN/1234" y "MN1234" son la misma. Se agrega la columna
# ``matricula_clave`` (calculada en Psicologo.save con clave_matricula), se
# completa para los profesionales existentes y pasa a ser la única; reemplaza
# a la restricción anterior sobre UPPER(matricula), que queda incluida.
#
# Si dos profesionales quedan con la misma clave (o alguno sin letras ni
# dígitos), la migración falla sin tocar nada y lista los casos: hay que
# corregir esas matrículas a mano y volver a migrar.

import re
from collections import defaultdict

from django.db import migrations, models


# Copia congelada de turnos.models.clave_matricula.
def _clave_matricula(matricula):
    return re.sub(r"[\s./\\-]+", "", matricula or "").upper()


def completar_clave(apps, schema_editor):
    Psicologo = apps.get_model('turnos', 'Psicologo')
    filas = list(Psicologo.objects.values_list('pk', 'matricula'))
    por_clave = defaultdict(list)
    for pk, matricula in filas:
        por_clave[_clave_matricula(matricula)].append((pk, matricula))

    errores = []
    for clave, profesionales in por_clave.items():
        if not clave:
            errores.append(
                f"Matrícula sin letras ni dígitos en los profesionales {profesionales}"
            )
        elif len(profesionales) > 1:
            errores.append(
                f"Matrícula {clave!r} repetida (sin separadores) en los profesionales "
                f"(id, matrícula) {profesionales}"
            )
    if errores:
        raise RuntimeError(
            "No se puede hacer única la matrícula sin separadores. Corregí estos "
            "datos y volvé a correr migrate:\n- " + "\n- ".join(errores)
        )
    for clave, [(pk, _matricula)] in por_clave.items():
        Psicologo.objects.filter(pk=pk).update(matricula_clave=clave)


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0017_reserva_ip_clave_de_red'),
    ]

    operations = [
        migrations.AddField(
            model_name='psicologo',
            name='matricula_clave',
            field=models.CharField(editable=False, max_length=50, null=True),
        ),
        migrations.RunPython(completar_clave, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='psicologo',
            name='matricula_clave',
            field=models.CharField(editable=False, max_length=50),
        ),
        migrations.RemoveConstraint(
            model_name='psicologo',
            name='psicologo_matricula_unica_ci',
        ),
        migrations.AddConstraint(
            model_name='psicologo',
            constraint=models.UniqueConstraint(fields=('matricula_clave',), name='psicologo_matricula_clave_unica', violation_error_message='Esa matrícula ya está registrada.'),
        ),
    ]
