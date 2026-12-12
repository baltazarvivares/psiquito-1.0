# El límite de reservas públicas por IP cuenta por "clave de IP": la IPv4 tal
# cual o la red /64 de una IPv6 ("2001:db8:1:2::/64", ver
# services.clave_ip_reserva). Esa red no es una dirección, así que la columna
# pasa a texto. Los valores ya guardados (direcciones sueltas) quedan como
# están: son retenciones de 30 minutos.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0016_serie'),
    ]

    operations = [
        migrations.AlterField(
            model_name='turno',
            name='reserva_ip',
            field=models.CharField(blank=True, max_length=45, null=True),
        ),
    ]
