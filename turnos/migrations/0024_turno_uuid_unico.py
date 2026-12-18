# Paso 3 de 3 para Turno.uuid: ya con un valor distinto en cada fila, pasa a
# ser obligatorio y único.

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0023_llenar_uuid_turnos'),
    ]

    operations = [
        migrations.AlterField(
            model_name='turno',
            name='uuid',
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
