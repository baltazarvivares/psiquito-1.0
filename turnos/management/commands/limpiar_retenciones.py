"""Delete expired public-booking holds, release expired payment holds and old logs.

De TODOS los psicólogos:

* borra las retenciones "por verificar" vencidas (pasaron los 30 minutos sin
  que se confirmara el mail), junto con lo que guardaban de quien reservó:
  email, nombre, apellido, teléfono e IP;
* libera las reservas "pendiente de pago" vencidas: no se pueden borrar
  porque tienen un pago (auditoría), así que el turno pasa a cancelado (el
  horario queda libre) y su pago pendiente a "vencido". Las que tienen un
  pago que Mercado Pago está procesando (o ya aprobó) no se tocan;
* borra los registros de mails de verificación (``EnvioVerificacionReserva``)
  de hace más de 1 hora, que solo sirven para el tope de mails por hora.

La reserva pública ya borra las vencidas del mismo psicólogo antes de retener
un horario, pero si ese psicólogo no recibe más reservas los datos quedarían
guardados indefinidamente: este comando acota cuánto tiempo se conservan.

Es seguro correrlo en cualquier momento y en paralelo con reservas: una
retención vencida ya no se puede confirmar, y una confirmada deja de estar
"por verificar" y no se toca. Las pendientes de pago se liberan bajo el lock
de su psicólogo, releyéndolas ahí.

Uso:
    python manage.py limpiar_retenciones            # borra
    python manage.py limpiar_retenciones --dry-run  # solo cuenta

Programarlo cada hora (ejemplos, ajustá las rutas):

* Windows - Programador de tareas:
    schtasks /Create /SC HOURLY /TN "Psiquito limpiar retenciones" ^
      /TR "C:\\ruta\\psiquito-1.0\\venv\\Scripts\\python.exe C:\\ruta\\psiquito-1.0\\manage.py limpiar_retenciones"
  (o desde la interfaz: Crear tarea > Desencadenador "Diariamente" con
  "Repetir la tarea cada 1 hora" > Acción "Iniciar un programa" con python.exe
  del venv y como argumentos "manage.py limpiar_retenciones", "Iniciar en"
  = carpeta del proyecto).

* Linux/macOS - cron (minuto 15 de cada hora):
    15 * * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py limpiar_retenciones >> logs/limpiar_retenciones.log 2>&1
"""

from django.core.management.base import BaseCommand

from turnos.services import liberar_pagos_vencidos, limpiar_datos_de_reservas


class Command(BaseCommand):
    help = (
        "Borra las retenciones de reserva pública vencidas (con los datos de quien "
        "reservó), libera las reservas pendientes de pago vencidas y borra los "
        "registros de mails de verificación de más de 1 hora."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Solo cuenta lo que se borraría o liberaría, sin cambiar nada.",
        )

    def handle(self, *args, dry_run=False, **options):
        retenciones, envios = limpiar_datos_de_reservas(dry_run=dry_run)
        pendientes_pago = liberar_pagos_vencidos(dry_run=dry_run)
        if dry_run:
            self.stdout.write(
                f"[dry-run] Se borrarían {retenciones} retención(es) vencida(s) y "
                f"{envios} registro(s) de mails de verificación, y se liberarían "
                f"{pendientes_pago} reserva(s) pendiente(s) de pago vencida(s) "
                "(no se cambió nada)."
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Borradas {retenciones} retención(es) vencida(s) y "
                    f"{envios} registro(s) de mails de verificación. Liberadas "
                    f"{pendientes_pago} reserva(s) pendiente(s) de pago vencida(s)."
                )
            )
