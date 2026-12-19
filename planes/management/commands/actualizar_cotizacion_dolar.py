"""Update the dollar quote used to price the Pro plan (daily).

Consulta ``PLAN_DOLAR_API_URL`` (dolarapi.com) y guarda el valor de venta
del dólar ``PLAN_PRO_DOLAR_CASA`` de hoy (``planes.cotizacion``). Si la API
falla, la app sigue usando la última cotización guardada y el comando
termina con error (para que la tarea programada lo muestre).

Correrlo una vez por día (p. ej. a las 3:00), antes de ``ajustar_suscripciones``.

Uso:
    python manage.py actualizar_cotizacion_dolar
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from planes.cotizacion import obtener_cotizacion_del_dia, precio_pro_ars


class Command(BaseCommand):
    help = "Guarda la cotización del dólar de hoy para el precio en pesos del plan Pro."

    def handle(self, *args, **options):
        cotizacion = obtener_cotizacion_del_dia()
        if cotizacion is None:
            raise CommandError(
                "No se pudo obtener la cotización del dólar y no hay ninguna guardada: "
                "no se pueden crear suscripciones Pro hasta que se obtenga una."
            )
        if cotizacion.fecha != timezone.localdate():
            raise CommandError(
                f"No se pudo actualizar la cotización del dólar: se sigue usando la del "
                f"{cotizacion.fecha:%d/%m/%Y} ({cotizacion.valor_venta})."
            )
        self.stdout.write(
            self.style.SUCCESS(
                f"Cotización del dólar {cotizacion.casa} del {cotizacion.fecha:%d/%m/%Y}: "
                f"{cotizacion.valor_venta}. Plan Pro: $ {precio_pro_ars(cotizacion)} por mes."
            )
        )
