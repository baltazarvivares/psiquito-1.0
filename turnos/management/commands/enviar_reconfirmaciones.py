"""Send tomorrow's reconfirmation emails to patients with pending appointments.

Busca los turnos PENDIENTES cuya fecha (local, según TIME_ZONE) es mañana y
que todavía no tienen recordatorio enviado, y le manda a cada paciente un mail
con dos links firmados: "Confirmo asistencia" y "No puedo ir".

Es seguro correrlo muchas veces (por ejemplo cada hora): cada turno se marca
con ``reconfirmacion_enviada_en`` mediante un UPDATE condicional antes de
enviar, así dos ejecuciones simultáneas no mandan el mismo mail. Si el envío
falla (excepción SMTP) se desmarca y se reintenta en la próxima corrida.

Garantía de entrega: "como mucho una vez". Si el proceso muere entre marcar
el turno y enviar el mail (corte de luz, kill, reinicio), el turno queda
marcado sin que el mail haya salido y no se reintenta: ese paciente no recibe
la reconfirmación. Se prefiere eso a arriesgar mails duplicados.

No se piden reconfirmaciones de turnos creados hace menos de
``ANTIGUEDAD_MINIMA_RECONFIRMACION`` (12 horas, en turnos/services.py): quien
acaba de reservar para mañana no necesita confirmar de nuevo.

Uso:
    python manage.py enviar_reconfirmaciones            # envía
    python manage.py enviar_reconfirmaciones --dry-run  # solo lista

Configurá ``SITE_URL`` (en .env) con la URL pública del sitio: los links de
los mails se arman con ella.

Programarlo (ejemplos, ajustá las rutas):

* Windows - Programador de tareas (cada hora):
    schtasks /Create /SC HOURLY /TN "Psiquito reconfirmaciones" ^
      /TR "C:\\ruta\\psiquito-1.0\\venv\\Scripts\\python.exe C:\\ruta\\psiquito-1.0\\manage.py enviar_reconfirmaciones"
  (o desde la interfaz: Crear tarea > Desencadenador "Diariamente" con
  "Repetir la tarea cada 1 hora" > Acción "Iniciar un programa" con python.exe
  del venv y como argumentos "manage.py enviar_reconfirmaciones", "Iniciar en"
  = carpeta del proyecto).

* Linux/macOS - cron (minuto 5 de cada hora):
    5 * * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py enviar_reconfirmaciones >> logs/reconfirmaciones.log 2>&1
"""

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from turnos.notificaciones import enviar_reconfirmacion
from turnos.services import (
    desmarcar_reconfirmacion_enviada,
    marcar_reconfirmacion_enviada,
    turnos_para_reconfirmar,
)


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Envía el pedido de reconfirmación a los pacientes con turno pendiente mañana."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Lista los turnos que recibirían el mail sin enviar ni marcar nada.",
        )

    def handle(self, *args, dry_run=False, **options):
        manana = timezone.localdate() + timedelta(days=1)
        turnos = list(turnos_para_reconfirmar(manana))
        enviados = fallidos = 0

        for turno in turnos:
            # Solo el id: la salida va a /var/log/psiquito/ y el nombre, el
            # mail y el horario del paciente son datos de salud (Ley 25.326).
            descripcion = f"turno {turno.pk}"
            if dry_run:
                self.stdout.write(f"[dry-run] {descripcion}")
                continue

            momento = timezone.now()
            if not marcar_reconfirmacion_enviada(turno, momento):
                # Otra ejecución lo tomó o el turno cambió de estado.
                continue
            try:
                enviar_reconfirmacion(turno)
            except Exception:
                logger.exception("Falló el envío de reconfirmación del %s", descripcion)
                desmarcar_reconfirmacion_enviada(turno, momento)
                fallidos += 1
                self.stderr.write(f"Error al enviar: {descripcion}")
            else:
                enviados += 1
                self.stdout.write(f"Enviado: {descripcion}")

        if dry_run:
            self.stdout.write(
                f"{len(turnos)} turno(s) del {manana:%d/%m/%Y} recibirían el mail (no se envió nada)."
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Reconfirmaciones del {manana:%d/%m/%Y}: {enviados} enviada(s), "
                    f"{fallidos} con error."
                )
            )
