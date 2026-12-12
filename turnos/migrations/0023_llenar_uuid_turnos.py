# Paso 2 de 3 para Turno.uuid: un uuid4 distinto por cada turno existente.

import uuid

from django.db import migrations

TAMANIO_LOTE = 500


def llenar_uuids(apps, schema_editor):
    Turno = apps.get_model('turnos', 'Turno')
    pendientes = []
    for turno in Turno.objects.only('pk').iterator(chunk_size=TAMANIO_LOTE):
        turno.uuid = uuid.uuid4()
        pendientes.append(turno)
        if len(pendientes) >= TAMANIO_LOTE:
            Turno.objects.bulk_update(pendientes, ['uuid'])
            pendientes = []
    if pendientes:
        Turno.objects.bulk_update(pendientes, ['uuid'])


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0022_turno_uuid_y_pendiente_pago'),
    ]

    operations = [
        # Al revertir no hace falta deshacer nada: 0022 borra la columna.
        migrations.RunPython(llenar_uuids, migrations.RunPython.noop),
    ]
