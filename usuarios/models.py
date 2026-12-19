"""Registros de la parte legal de las cuentas (Ley 25.326).

- ``AceptacionLegal``: cada vez que alguien aceptó la política de
  privacidad y los términos (historial, con las versiones aceptadas).
- ``ExportacionDatos``: cada "Descargar mis datos" (solo para el límite de
  frecuencia).
- ``BajaCuenta``: cada cuenta dada de baja, sin datos personales.
- ``IntentoBajaFallido``: contraseña incorrecta al confirmar una baja (solo
  para el límite de intentos).

Ver docs/PRIVACIDAD.md.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone


class AceptacionLegal(models.Model):
    """One acceptance of the privacy policy and the terms, with their versions.

    Append-only history: a new version adds a row, nothing is overwritten.
    It is the proof of consent, so it is kept when the account is closed
    (the account itself is anonymized; nothing personal is stored here).
    """

    ORIGEN_REGISTRO = "registro"
    ORIGEN_RESERVA_PUBLICA = "reserva_publica"
    ORIGEN_INVITACION = "invitacion"
    ORIGEN_REACEPTACION = "reaceptacion"
    ORIGEN_CHOICES = (
        (ORIGEN_REGISTRO, "Registro de profesional"),
        (ORIGEN_RESERVA_PUBLICA, "Reserva online sin cuenta"),
        (ORIGEN_INVITACION, "Contraseña creada desde la invitación"),
        (ORIGEN_REACEPTACION, "Aceptación de una versión nueva"),
    )

    persona = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="aceptaciones_legales"
    )
    version_privacidad = models.CharField(max_length=20)
    version_terminos = models.CharField(max_length=20)
    aceptada_en = models.DateTimeField(default=timezone.now)
    origen = models.CharField(max_length=20, choices=ORIGEN_CHOICES)

    class Meta:
        ordering = ("-aceptada_en", "-pk")
        verbose_name = "aceptación de términos y privacidad"
        verbose_name_plural = "aceptaciones de términos y privacidad"
        indexes = [
            models.Index(fields=("persona", "-aceptada_en"), name="aceptacion_persona_idx"),
        ]

    def __str__(self):
        return (
            f"Aceptación de {self.persona_id}: privacidad {self.version_privacidad}, "
            f"términos {self.version_terminos}"
        )


class ExportacionDatos(models.Model):
    """One "Descargar mis datos" of an account: only for the frequency limit.

    Deleted with the account's other rows when it is closed.
    """

    persona = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="exportaciones_datos"
    )
    creada_en = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "exportación de datos"
        verbose_name_plural = "exportaciones de datos"
        indexes = [
            models.Index(fields=("persona", "creada_en"), name="exportacion_persona_idx"),
        ]

    def __str__(self):
        return f"Exportación de {self.persona_id} ({self.creada_en:%d/%m %H:%M})"


class IntentoBajaFallido(models.Model):
    """A wrong password when confirming the account's baja: only for the limit.

    Rows older than the window are deleted when a new one is logged, and all
    of them with the account's other rows when it is closed.
    """

    persona = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="intentos_baja_fallidos"
    )
    creado_en = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "intento de baja fallido"
        verbose_name_plural = "intentos de baja fallidos"
        indexes = [
            models.Index(fields=("persona", "creado_en"), name="intento_baja_persona_idx"),
        ]

    def __str__(self):
        return f"Intento de baja de {self.persona_id} ({self.creado_en:%d/%m %H:%M})"


class BajaCuenta(models.Model):
    """Log of one closed account, without personal data.

    ``persona`` points to the anonymized account (it is never deleted: its
    appointments and payments are kept). ``admin``: who did it from the
    panel (empty if the person did it from their account).
    """

    TIPO_PACIENTE = "paciente"
    TIPO_PROFESIONAL = "profesional"
    TIPO_SIN_PERFIL = "sin_perfil"
    TIPO_CHOICES = (
        (TIPO_PACIENTE, "Paciente"),
        (TIPO_PROFESIONAL, "Profesional"),
        (TIPO_SIN_PERFIL, "Cuenta sin perfil"),
    )
    ORIGEN_USUARIO = "usuario"
    ORIGEN_ADMIN = "admin"
    ORIGEN_CHOICES = (
        (ORIGEN_USUARIO, "Desde su cuenta"),
        (ORIGEN_ADMIN, "Desde el panel de administración"),
    )

    persona = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bajas",
    )
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    origen = models.CharField(max_length=20, choices=ORIGEN_CHOICES)
    admin = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bajas_hechas",
    )
    realizada_en = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-realizada_en", "-pk")
        verbose_name = "baja de cuenta"
        verbose_name_plural = "bajas de cuentas"

    def __str__(self):
        return f"Baja de la cuenta {self.persona_id} ({self.get_tipo_display()})"
