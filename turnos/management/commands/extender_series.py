"""Extend the active recurring series up to the generation horizon.

Las series "sin fin" se generan al crearlas hasta ``HORIZONTE_SERIES`` meses
adelante (6, en turnos/services.py). Este comando agrega las sesiones que
faltan para mantener ese horizonte a medida que pasa el tiempo.

- Respeta turnos, retenciones vigentes de reservas online y bloqueos: la
  fecha que choca se omite (queda registrada en el log y en la salida) y
  no se reintenta.
- Nunca genera fechas u horarios pasados.
- No extiende series inactivas, ni las de psicólogos o pacientes inactivos,
  ni las de pacientes que ya no están en la cartera del psicólogo.
- Las sesiones nuevas se crean "sin confirmar"; el pedido de reconfirmación
  del día anterior (``enviar_reconfirmaciones``) les llega como a cualquier
  turno. No se manda ningún mail al extender.

Es idempotente y seguro de correr muchas veces (por ejemplo cada hora):
trabaja bajo el lock del psicólogo y avanza ``Serie.generada_hasta``, así
dos corridas no generan la misma sesión.

Uso:
    python manage.py extender_series            # extiende
    python manage.py extender_series --dry-run  # solo lista qué series extendería

Programarlo (cada hora, o al menos una vez por día; ajustá las rutas):

* Windows - Programador de tareas:
    schtasks /Create /SC HOURLY /TN "Psiquito extender series" ^
      /TR "C:\\ruta\\psiquito-1.0\\venv\\Scripts\\python.exe C:\\ruta\\psiquito-1.0\\manage.py extender_series"

* Linux/macOS - cron (minuto 10 de cada hora):
    10 * * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py extender_series >> logs/series.log 2>&1
"""

from django.core.management.base import BaseCommand

from turnos.services import extender_series, horizonte_series, series_para_extender


class Command(BaseCommand):
    help = "Genera las sesiones de las series activas hasta el horizonte (6 meses)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Lista las series que se extenderían sin crear nada.",
        )

    def handle(self, *args, dry_run=False, **options):
        if dry_run:
            # Solo ids (sin paciente, horario ni motivos de bloqueo): la salida
            # va a /var/log/psiquito/ (datos de salud, Ley 25.326).
            series = list(series_para_extender())
            for serie in series:
                self.stdout.write(
                    f"[dry-run] serie {serie.pk} · generada hasta {serie.generada_hasta:%d/%m/%Y}"
                )
            self.stdout.write(
                f"{len(series)} serie(s) se extenderían hasta el "
                f"{horizonte_series():%d/%m/%Y} (no se creó nada)."
            )
            return

        resumen = extender_series()
        # Sin el detalle: puede llevar el motivo del bloqueo (texto libre).
        for serie_id, fecha, _detalle in resumen.omitidos:
            self.stdout.write(
                f"Serie {serie_id}: se omitió el {fecha:%d/%m/%Y} (choca con la agenda)."
            )
        mensaje = (
            f"Series extendidas: {resumen.series} · turnos creados: {resumen.creados} · "
            f"fechas omitidas: {len(resumen.omitidos)}"
        )
        if resumen.errores:
            self.stderr.write(f"{mensaje} · psicólogos con error: {resumen.errores}")
        else:
            self.stdout.write(self.style.SUCCESS(mensaje))
