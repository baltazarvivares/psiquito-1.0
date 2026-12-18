# Paso 1 de 3 para Turno.uuid (patrón de Django para agregar un campo único
# a una tabla con filas): se agrega con NULL y sin UNIQUE. El default se
# evalúa una sola vez para las filas existentes (todas quedarían con el
# mismo valor), por eso 0023 les genera uno distinto a cada una.

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0021_estado_ausente'),
    ]

    operations = [
        migrations.AddField(
            model_name='turno',
            name='uuid',
            field=models.UUIDField(default=uuid.uuid4, editable=False, null=True),
        ),
        migrations.AlterField(
            model_name='turno',
            name='estado',
            field=models.CharField(choices=[('pendiente', 'Pendiente'), ('confirmado', 'Confirmado'), ('cancelado', 'Cancelado'), ('realizado', 'Realizado'), ('ausente', 'Ausente'), ('por_verificar', 'Por verificar'), ('pendiente_pago', 'Pendiente de pago')], max_length=50),
        ),
    ]
