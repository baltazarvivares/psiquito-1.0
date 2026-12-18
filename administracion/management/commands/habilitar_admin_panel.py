"""Enable the site administrator's account for the panel (``/administracion/``).

Busca la cuenta cuyo email es ``PANEL_ADMIN_EMAIL`` (sin distinguir
mayúsculas) y le pone ``is_staff=True``: el panel exige las dos cosas
(``administracion.decorators.es_admin_panel``). No toca ``is_superuser`` ni
la contraseña. Se puede correr varias veces.

Uso:
    python manage.py habilitar_admin_panel
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Habilita para el panel del administrador la cuenta de PANEL_ADMIN_EMAIL (is_staff)."

    def handle(self, *args, **options):
        email = (settings.PANEL_ADMIN_EMAIL or "").strip().lower()
        if not email:
            raise CommandError(
                "PANEL_ADMIN_EMAIL está vacío: definilo en el .env con el email de la "
                "cuenta del administrador y volvé a correr el comando."
            )
        cuentas = list(get_user_model()._default_manager.filter(email__iexact=email)[:2])
        if not cuentas:
            raise CommandError(
                "No hay ninguna cuenta con el email de PANEL_ADMIN_EMAIL. Creala (por "
                "ejemplo con createsuperuser; el registro no acepta ese email) y volvé a "
                "correr el comando."
            )
        if len(cuentas) > 1:
            raise CommandError(
                "Hay más de una cuenta con el email de PANEL_ADMIN_EMAIL: resolvelo a mano "
                "antes de habilitar el panel."
            )
        cuenta = cuentas[0]
        if cuenta.is_staff:
            self.stdout.write("La cuenta de PANEL_ADMIN_EMAIL ya estaba habilitada para el panel.")
        else:
            cuenta.is_staff = True
            cuenta.save(update_fields=["is_staff"])
            self.stdout.write(
                self.style.SUCCESS("Cuenta de PANEL_ADMIN_EMAIL habilitada para el panel.")
            )
        if not cuenta.is_active:
            self.stderr.write(
                self.style.WARNING(
                    "Atención: la cuenta está inactiva; no va a poder entrar al panel "
                    "hasta que se active."
                )
            )
