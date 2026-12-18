"""Cobros con Mercado Pago: configuración por profesional, pagos y auditoría.

Privacidad: acá no se guarda el payload de Mercado Pago, ni el email, el
nombre o los datos de la tarjeta de quien paga. Solo los identificadores de
MP, el estado y los montos. Los tokens de la cuenta de MP de cada
profesional se guardan solo cifrados (``CuentaMercadoPago``).
"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from . import cifrado
from .config import RETENCION_MINUTOS_MAX, RETENCION_MINUTOS_MIN

CENTAVOS = Decimal("0.01")


def minutos_retencion_default():
    """Default hold minutes for a new payment configuration (from settings)."""
    return settings.PAGO_RETENCION_MINUTOS_DEFAULT


class ConfiguracionCobro(models.Model):
    """How a psychologist charges online bookings (one per psychologist).

    A psychologist without a row charges nothing ("sin_pago"): use
    ``configuracion_de`` instead of reading the relation directly.
    """

    MODO_SIN_PAGO = "sin_pago"
    MODO_SENA_FIJA = "sena_fija"
    MODO_SENA_PORCENTAJE = "sena_porcentaje"
    MODO_TOTAL = "total"
    MODO_CHOICES = (
        (MODO_SIN_PAGO, "Sin pago"),
        (MODO_SENA_FIJA, "Seña de monto fijo"),
        (MODO_SENA_PORCENTAJE, "Seña en porcentaje"),
        (MODO_TOTAL, "Pago total"),
    )
    MONEDA_ARS = "ARS"
    MONEDA_CHOICES = ((MONEDA_ARS, "Pesos argentinos"),)

    psicologo = models.OneToOneField(
        "turnos.Psicologo",
        on_delete=models.CASCADE,
        related_name="configuracion_cobro",
    )
    modo = models.CharField(max_length=20, choices=MODO_CHOICES, default=MODO_SIN_PAGO)
    # Solo para "sena_fija". Si es mayor que el precio del turno se cobra el
    # precio (ver ``monto_a_cobrar``).
    monto_fijo = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
    )
    # Solo para "sena_porcentaje": porcentaje del precio del turno.
    porcentaje = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("1")), MaxValueValidator(Decimal("100"))],
    )
    moneda = models.CharField(max_length=3, choices=MONEDA_CHOICES, default=MONEDA_ARS)
    # Cuánto se retiene el horario esperando el pago antes de liberarlo.
    minutos_retencion = models.PositiveSmallIntegerField(
        default=minutos_retencion_default,
        validators=[
            MinValueValidator(RETENCION_MINUTOS_MIN),
            MaxValueValidator(RETENCION_MINUTOS_MAX),
        ],
    )
    # Texto que ve el paciente antes de pagar (reintegros, cancelaciones).
    politica_cancelacion = models.TextField(blank=True)
    # Valor inicial de "Cobro" al agendar un turno a mano ("Cobrar para
    # confirmar", ``Turno.cobro_para_confirmar``). No cambia nada de las
    # reservas online (esas dependen de ``modo``).
    cobrar_turnos_del_profesional = models.BooleanField(default=False)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "configuración de cobro"
        verbose_name_plural = "configuraciones de cobro"

    def __str__(self):
        return f"Cobro de {self.psicologo} · {self.get_modo_display()}"

    def clean(self):
        """Require the amount the chosen mode needs."""
        super().clean()
        if self.modo == self.MODO_SENA_FIJA and not (
            self.monto_fijo is not None and self.monto_fijo > 0
        ):
            raise ValidationError(
                {"monto_fijo": "Indicá el monto de la seña (mayor que cero)."}
            )
        if self.modo == self.MODO_SENA_PORCENTAJE and self.porcentaje is None:
            raise ValidationError(
                {"porcentaje": "Indicá el porcentaje del precio a cobrar como seña."}
            )

    def monto_a_cobrar(self, precio):
        """Amount to charge for an appointment of ``precio``, or ``None``.

        ``None`` means nothing is charged: mode "sin_pago", a missing
        amount/percentage, or a result of zero or less. A fixed deposit is
        capped at the price (unless the price is 0: then the deposit itself);
        a percentage is rounded half-up to cents. A price that is not a
        finite number, or an amount too large to round to cents, also gives
        ``None`` (never ``InvalidOperation``: it runs on form renders).
        """
        try:
            return self._monto_a_cobrar(Decimal(str(precio or 0)))
        except (InvalidOperation, ValueError, TypeError):
            return None

    def _monto_a_cobrar(self, precio):
        if not precio.is_finite():
            return None
        if self.modo == self.MODO_SENA_FIJA:
            if self.monto_fijo is None:
                return None
            monto = min(self.monto_fijo, precio) if precio > 0 else self.monto_fijo
        elif self.modo == self.MODO_SENA_PORCENTAJE:
            if self.porcentaje is None:
                return None
            monto = precio * self.porcentaje / Decimal("100")
        elif self.modo == self.MODO_TOTAL:
            monto = precio
        else:
            return None
        monto = Decimal(monto).quantize(CENTAVOS, rounding=ROUND_HALF_UP)
        if monto <= 0:
            return None
        return monto

    @classmethod
    def configuracion_de(cls, psicologo):
        """The psychologist's configuration, or an unsaved "sin_pago" one.

        The unsaved instance gets ``psicologo_id`` (not ``psicologo``) so it
        is not cached as ``psicologo.configuracion_cobro``.
        """
        try:
            return cls.objects.get(psicologo_id=psicologo.pk)
        except cls.DoesNotExist:
            return cls(psicologo_id=psicologo.pk, modo=cls.MODO_SIN_PAGO)


def configuracion_de(psicologo):
    """Shortcut for ``ConfiguracionCobro.configuracion_de``."""
    return ConfiguracionCobro.configuracion_de(psicologo)


class CuentaMercadoPago(models.Model):
    """The psychologist's own Mercado Pago account, linked by OAuth.

    Payments for their appointments are collected into this account
    (marketplace model: Psiquito only takes ``marketplace_fee``).

    Privacy: the access and refresh tokens are stored ONLY encrypted
    (``pagos.cifrado``) and are never logged, shown in the admin, or put in
    exceptions or ``__str__``. ``motivo_error`` is a short code chosen by us,
    never the token nor Mercado Pago's response body.
    """

    psicologo = models.OneToOneField(
        "turnos.Psicologo",
        on_delete=models.CASCADE,
        related_name="cuenta_mercadopago",
    )
    # ``user_id`` de MP del profesional (el collector de sus pagos).
    mp_user_id = models.CharField(max_length=32, unique=True)
    access_token_cifrado = models.TextField()
    refresh_token_cifrado = models.TextField()
    vence_en = models.DateTimeField()
    # False con credenciales de prueba (sandbox), True con las reales.
    live_mode = models.BooleanField()
    vinculada_en = models.DateTimeField(auto_now_add=True)
    renovada_en = models.DateTimeField(null=True, blank=True)
    # MP rechazó el refresh (revocó el permiso, etc.): el profesional tiene
    # que volver a vincular la cuenta.
    requiere_revincular = models.BooleanField(default=False)
    # Código corto propio (p. ej. "invalid_grant"); nunca el token ni el body.
    motivo_error = models.CharField(max_length=100, blank=True)

    class Meta:
        verbose_name = "cuenta de Mercado Pago"
        verbose_name_plural = "cuentas de Mercado Pago"

    def __str__(self):
        return f"Cuenta de MP {self.mp_user_id} · {self.psicologo}"

    @property
    def access_token(self):
        """Decrypted access token (raises ``cifrado.TokenIlegible``)."""
        return cifrado.descifrar(self.access_token_cifrado)

    @property
    def refresh_token(self):
        """Decrypted refresh token (raises ``cifrado.TokenIlegible``)."""
        return cifrado.descifrar(self.refresh_token_cifrado)

    def set_tokens(self, access_token, refresh_token, expires_in, ahora=None):
        """Encrypt and store new tokens; ``vence_en`` = ahora + expires_in seconds.

        Fresh tokens make the account usable again (clears
        ``requiere_revincular`` and ``motivo_error``). Does not save, and does
        not touch ``renovada_en``: the caller knows if it is a link or a
        refresh.
        """
        ahora = ahora or timezone.now()
        self.access_token_cifrado = cifrado.cifrar(access_token)
        self.refresh_token_cifrado = cifrado.cifrar(refresh_token)
        self.vence_en = ahora + timedelta(seconds=int(expires_in))
        self.requiere_revincular = False
        self.motivo_error = ""

    @property
    def utilizable(self):
        """Whether payments can be created with it: not flagged, not expired."""
        return not self.requiere_revincular and self.vence_en > timezone.now()


def cuenta_utilizable_de(psicologo):
    """The psychologist's usable Mercado Pago account, or ``None``."""
    cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
    if cuenta is not None and cuenta.utilizable:
        return cuenta
    return None


class Pago(models.Model):
    """A Mercado Pago charge (Checkout Pro preference) for an appointment.

    ``turno`` is PROTECT: an appointment with payments is never deleted
    silently. The "por_verificar" holds deleted by ``turnos.services`` never
    have a Pago: the payment is created only after the email is verified.
    """

    ESTADO_PENDIENTE = "pendiente"
    ESTADO_APROBADO = "aprobado"
    ESTADO_RECHAZADO = "rechazado"
    ESTADO_CANCELADO = "cancelado"
    ESTADO_EN_PROCESO = "en_proceso"
    ESTADO_DEVUELTO = "devuelto"
    ESTADO_DEVUELTO_PARCIAL = "devuelto_parcial"
    # Aprobado en MP, pero el turno ya no se pudo confirmar (p. ej. la
    # retención venció y el horario lo tomó otro): hay que devolverlo.
    ESTADO_A_DEVOLVER = "a_devolver"
    # La preferencia no se pagó antes de que venciera la retención.
    ESTADO_VENCIDO = "vencido"
    ESTADO_CHOICES = (
        (ESTADO_PENDIENTE, "Pendiente"),
        (ESTADO_APROBADO, "Aprobado"),
        (ESTADO_RECHAZADO, "Rechazado"),
        (ESTADO_CANCELADO, "Cancelado"),
        (ESTADO_EN_PROCESO, "En proceso"),
        (ESTADO_DEVUELTO, "Devuelto"),
        (ESTADO_DEVUELTO_PARCIAL, "Devuelto en parte"),
        (ESTADO_A_DEVOLVER, "A devolver"),
        (ESTADO_VENCIDO, "Vencido"),
    )

    turno = models.ForeignKey(
        "turnos.Turno", on_delete=models.PROTECT, related_name="pagos"
    )
    # Desnormalizado (es el del turno) para filtrar permisos sin join.
    psicologo = models.ForeignKey(
        "turnos.Psicologo", on_delete=models.PROTECT, related_name="pagos"
    )
    mp_preference_id = models.CharField(max_length=64, blank=True, db_index=True)
    # Link de Checkout Pro de esa preferencia: se reutiliza mientras la
    # retención siga vigente (no se crea otra preferencia en cada intento).
    mp_init_point = models.URLField(max_length=500, blank=True)
    # NULL hasta que MP informa un pago; UNIQUE para no procesarlo dos veces.
    mp_payment_id = models.CharField(max_length=32, null=True, blank=True, unique=True)
    estado = models.CharField(
        max_length=20, choices=ESTADO_CHOICES, default=ESTADO_PENDIENTE
    )
    # ``status_detail`` de MP (p. ej. "cc_rejected_insufficient_amount").
    detalle_estado = models.CharField(max_length=100, blank=True)
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    moneda = models.CharField(max_length=3, default=ConfiguracionCobro.MONEDA_ARS)
    monto_devuelto = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0")
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)
    aprobado_en = models.DateTimeField(null=True, blank=True)
    # ``date_last_updated`` de MP: una notificación con una fecha anterior es
    # vieja y no debe pisar un estado más nuevo.
    mp_fecha_ultima_actualizacion = models.DateTimeField(null=True, blank=True)
    # Cobro de MP del turno que no es su pago principal (un segundo pago de la
    # misma reserva, u otro monto o moneda): ``services.crear_pago_adicional``.
    # Sin índice propio: siempre se consulta junto con el turno o el psicólogo.
    es_adicional = models.BooleanField(default=False)
    # Cuenta de MP que cobró (``collector_id`` del pago); se completa cuando
    # MP informa el pago. Vacío en los pagos anteriores al marketplace.
    mp_collector_id = models.CharField(max_length=32, blank=True)
    # Comisión de Psiquito (``marketplace_fee``), calculada al crear el pago y
    # guardada para que la preferencia sea siempre la misma.
    comision = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))

    class Meta:
        ordering = ("-creado_en",)
        indexes = [
            models.Index(fields=("psicologo", "estado"), name="pago_psicologo_estado_idx"),
        ]
        permissions = [("ver_pagos", "Puede ver todos los pagos")]

    def __str__(self):
        return f"Pago {self.pk} · turno {self.turno_id} · {self.get_estado_display()}"

    def clean(self):
        """The denormalized psychologist must be the appointment's one."""
        super().clean()
        if (
            self.turno_id is not None
            and self.psicologo_id is not None
            and self.turno.psicologo_id != self.psicologo_id
        ):
            raise ValidationError(
                {"psicologo": "El pago tiene que ser del mismo profesional que el turno."}
            )


class EventoPago(models.Model):
    """Audit trail of a payment's status changes (append-only).

    ``detalle`` must never carry personal or card data.
    """

    ORIGEN_WEBHOOK = "webhook"
    ORIGEN_RETORNO = "retorno"
    ORIGEN_DEVOLUCION_MANUAL = "devolucion_manual"
    ORIGEN_VENCIMIENTO = "vencimiento"
    ORIGEN_SISTEMA = "sistema"
    ORIGEN_CHOICES = (
        (ORIGEN_WEBHOOK, "Notificación de Mercado Pago"),
        (ORIGEN_RETORNO, "Regreso desde Mercado Pago"),
        (ORIGEN_DEVOLUCION_MANUAL, "Devolución manual"),
        (ORIGEN_VENCIMIENTO, "Vencimiento"),
        (ORIGEN_SISTEMA, "Sistema"),
    )

    # PROTECT: la auditoría no se borra en cascada.
    pago = models.ForeignKey(Pago, on_delete=models.PROTECT, related_name="eventos")
    estado_anterior = models.CharField(max_length=20, choices=Pago.ESTADO_CHOICES)
    estado_nuevo = models.CharField(max_length=20, choices=Pago.ESTADO_CHOICES)
    origen = models.CharField(max_length=20, choices=ORIGEN_CHOICES)
    # Quién lo hizo a mano (devolución manual); NULL si fue automático.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="eventos_pago",
    )
    detalle = models.CharField(max_length=200, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("creado_en", "pk")
        verbose_name = "evento de pago"
        verbose_name_plural = "eventos de pago"

    def __str__(self):
        return f"Pago {self.pago_id}: {self.estado_anterior} → {self.estado_nuevo}"
