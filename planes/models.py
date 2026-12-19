"""Planes de Psiquito: suscripción Pro con Mercado Pago y cotización del dólar.

Todo psicólogo está en el plan Gratis salvo que tenga una ``Suscripcion``
"autorizada" o un beneficio vigente que le dio el administrador
(``AjustePlan``; ver ``planes.services.plan_de``). La suscripción se cobra en la
cuenta de MP de Psiquito (no la del profesional), sin plan asociado
(``POST /preapproval``): el monto en pesos es propio de cada suscriptor y se
ajusta por API cada mes según la cotización del dólar.

Privacidad: acá no se guarda el payload de Mercado Pago ni datos de la
tarjeta. Solo identificadores de MP, estados, montos y códigos cortos.
"""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Suscripcion(models.Model):
    """A psychologist's Pro subscription (an MP preapproval without plan).

    Status mapping with Mercado Pago's ``preapproval.status``
    (``ESTADO_DESDE_MP``): pending -> pendiente, authorized -> autorizada
    (also during the free trial), paused -> pausada, cancelled -> cancelada.
    No other status is stored: an unknown MP status must not change ours.

    At most one "vigente" (pendiente, autorizada or pausada) per
    psychologist (``suscripcion_vigente_unica``); cancelled ones are kept
    as history (PROTECT: billing records are never deleted in cascade).
    """

    ESTADO_PENDIENTE = "pendiente"
    ESTADO_AUTORIZADA = "autorizada"
    ESTADO_PAUSADA = "pausada"
    ESTADO_CANCELADA = "cancelada"
    ESTADO_CHOICES = (
        (ESTADO_PENDIENTE, "Pendiente"),
        (ESTADO_AUTORIZADA, "Autorizada"),
        (ESTADO_PAUSADA, "Pausada"),
        (ESTADO_CANCELADA, "Cancelada"),
    )
    # A lo sumo una de estas por psicólogo.
    ESTADOS_VIGENTES = (ESTADO_PENDIENTE, ESTADO_AUTORIZADA, ESTADO_PAUSADA)
    ESTADO_DESDE_MP = {
        "pending": ESTADO_PENDIENTE,
        "authorized": ESTADO_AUTORIZADA,
        "paused": ESTADO_PAUSADA,
        "cancelled": ESTADO_CANCELADA,
    }

    # Resultado del último cobro mensual informado por MP
    # (``authorized_payment``). "devuelto": MP lo cobró y después lo devolvió
    # o hubo un contracargo (no es un rechazo: no se avisa como tal).
    COBRO_APROBADO = "aprobado"
    COBRO_RECHAZADO = "rechazado"
    COBRO_PENDIENTE = "pendiente"
    COBRO_DEVUELTO = "devuelto"
    COBRO_CHOICES = (
        (COBRO_APROBADO, "Aprobado"),
        (COBRO_RECHAZADO, "Rechazado"),
        (COBRO_PENDIENTE, "Pendiente"),
        (COBRO_DEVUELTO, "Devuelto o contracargo"),
    )

    psicologo = models.ForeignKey(
        "turnos.Psicologo", on_delete=models.PROTECT, related_name="suscripciones"
    )
    estado = models.CharField(
        max_length=20, choices=ESTADO_CHOICES, default=ESTADO_PENDIENTE
    )
    # NULL hasta que MP crea el preapproval; UNIQUE para no mezclar dos.
    mp_preapproval_id = models.CharField(max_length=64, null=True, blank=True, unique=True)
    # Link de MP donde el profesional carga la tarjeta y autoriza.
    mp_init_point = models.URLField(max_length=500, blank=True)
    # Se pidió con el mes de prueba gratis (solo la primera vez).
    con_prueba_gratis = models.BooleanField(default=False)
    # Monto mensual vigente en MP (``auto_recurring.transaction_amount``).
    monto_ars = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0"))]
    )
    # Precio del plan y cotización con los que se calculó ``monto_ars``.
    precio_usd = models.DecimalField(
        max_digits=8, decimal_places=2, validators=[MinValueValidator(Decimal("0"))]
    )
    cotizacion_usada = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0"))]
    )
    # ``next_payment_date`` de MP.
    proximo_cobro = models.DateTimeField(null=True, blank=True)
    # ``proximo_cobro`` del ciclo para el que ya se ajustó el monto (el
    # comando de ajuste no lo repite para el mismo ciclo).
    ajustada_para = models.DateTimeField(null=True, blank=True)
    ultimo_cobro_estado = models.CharField(max_length=20, choices=COBRO_CHOICES, blank=True)
    ultimo_cobro_en = models.DateTimeField(null=True, blank=True)
    # Código corto de MP (p. ej. "cc_rejected_insufficient_amount"); nunca
    # datos de la tarjeta ni el body de la respuesta.
    detalle = models.CharField(max_length=100, blank=True)
    # Id del ``authorized_payment`` del último mail de cobro rechazado: MP
    # reintenta el mismo cobro varias veces y se avisa una sola vez por cobro.
    cobro_rechazo_avisado_id = models.CharField(max_length=64, blank=True)
    # ``last_modified`` de MP: una notificación más vieja no pisa el estado.
    mp_fecha_ultima_actualizacion = models.DateTimeField(null=True, blank=True)
    # Primera vez que quedó autorizada: con esto ya usó la prueba gratis.
    autorizada_en = models.DateTimeField(null=True, blank=True)
    creada_en = models.DateTimeField(auto_now_add=True)
    actualizada_en = models.DateTimeField(auto_now=True)
    cancelada_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-creada_en", "-pk")
        verbose_name = "suscripción"
        verbose_name_plural = "suscripciones"
        constraints = [
            models.UniqueConstraint(
                fields=("psicologo",),
                condition=Q(estado__in=("pendiente", "autorizada", "pausada")),
                name="suscripcion_vigente_unica",
            ),
        ]
        indexes = [
            models.Index(fields=("psicologo", "estado"), name="suscripcion_psico_estado_idx"),
        ]

    def __str__(self):
        return f"Suscripción {self.pk} · {self.psicologo} · {self.get_estado_display()}"


class EventoSuscripcion(models.Model):
    """Audit trail of a subscription's status changes (append-only).

    ``detalle`` must never carry personal or card data.
    """

    ORIGEN_WEBHOOK = "webhook"
    ORIGEN_SISTEMA = "sistema"
    ORIGEN_USUARIO = "usuario"
    ORIGEN_AJUSTE = "ajuste"
    ORIGEN_CHOICES = (
        (ORIGEN_WEBHOOK, "Notificación de Mercado Pago"),
        (ORIGEN_SISTEMA, "Sistema"),
        (ORIGEN_USUARIO, "Profesional"),
        (ORIGEN_AJUSTE, "Ajuste de monto"),
    )

    # PROTECT: la auditoría no se borra en cascada.
    suscripcion = models.ForeignKey(
        Suscripcion, on_delete=models.PROTECT, related_name="eventos"
    )
    estado_anterior = models.CharField(max_length=20, choices=Suscripcion.ESTADO_CHOICES)
    estado_nuevo = models.CharField(max_length=20, choices=Suscripcion.ESTADO_CHOICES)
    origen = models.CharField(max_length=20, choices=ORIGEN_CHOICES)
    detalle = models.CharField(max_length=200, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("creado_en", "pk")
        verbose_name = "evento de suscripción"
        verbose_name_plural = "eventos de suscripción"

    def __str__(self):
        return f"Suscripción {self.suscripcion_id}: {self.estado_anterior} → {self.estado_nuevo}"


class CotizacionDolar(models.Model):
    """Daily dollar quote (selling price) used to price the Pro plan in ARS.

    One row per day and "casa" (``oficial``, ``blue``...); if the API fails
    the last saved one is used.
    """

    fecha = models.DateField()
    casa = models.CharField(max_length=30)
    valor_venta = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    # De dónde salió (p. ej. "dolarapi").
    fuente = models.CharField(max_length=50)
    obtenida_en = models.DateTimeField(default=timezone.now)
    # Valor que la API dio después de esta cotización y se rechazó por saltar
    # más de ``FACTOR_MAXIMO_DE_SALTO`` veces: si la corrida siguiente lo
    # repite, se acepta (``planes.cotizacion._verificar_salto``).
    salto_rechazado = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ("-fecha", "casa")
        verbose_name = "cotización del dólar"
        verbose_name_plural = "cotizaciones del dólar"
        constraints = [
            models.UniqueConstraint(fields=("fecha", "casa"), name="cotizacion_fecha_casa_unica"),
        ]

    def __str__(self):
        return f"Dólar {self.casa} {self.fecha:%d/%m/%Y}: {self.valor_venta}"


# Tope de la comisión personalizada que fija el administrador (porcentaje).
COMISION_PERSONALIZADA_MAXIMA = Decimal("50")

# Límite de altas de pacientes nuevos por profesional ("Agregar paciente"):
# rangos permitidos y valores por defecto (``ConfiguracionAltas``).
MAX_ALTAS_MINIMO = 1
MAX_ALTAS_TOPE = 500
HORAS_VENTANA_ALTAS_MINIMO = 1
HORAS_VENTANA_ALTAS_TOPE = 720
MAX_ALTAS_POR_DEFECTO = 20
HORAS_VENTANA_ALTAS_POR_DEFECTO = 24


class ConfiguracionAltas(models.Model):
    """Global limit of new patients a professional can add ("Agregar paciente").

    At most ``max_altas`` in a moving window of ``horas_ventana`` hours,
    whatever the plan (a per-professional ``AjustePlan.max_altas_pacientes``
    overrides the maximum). A single row (pk 1, ``configuracion_altas_unica``);
    while it does not exist the defaults apply
    (``planes.services.configuracion_altas``). Edited only from the
    administrator panel, which logs each change in ``AccionAdmin``.
    """

    PK_UNICA = 1

    max_altas = models.PositiveSmallIntegerField(
        default=MAX_ALTAS_POR_DEFECTO,
        validators=[MinValueValidator(MAX_ALTAS_MINIMO), MaxValueValidator(MAX_ALTAS_TOPE)],
    )
    horas_ventana = models.PositiveSmallIntegerField(
        default=HORAS_VENTANA_ALTAS_POR_DEFECTO,
        validators=[
            MinValueValidator(HORAS_VENTANA_ALTAS_MINIMO),
            MaxValueValidator(HORAS_VENTANA_ALTAS_TOPE),
        ],
    )
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "configuración de altas de pacientes"
        verbose_name_plural = "configuración de altas de pacientes"
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="configuracion_altas_unica"),
            models.CheckConstraint(
                condition=Q(max_altas__gte=1, max_altas__lte=500),
                name="configuracion_altas_max_1_500",
            ),
            models.CheckConstraint(
                condition=Q(horas_ventana__gte=1, horas_ventana__lte=720),
                name="configuracion_altas_horas_1_720",
            ),
        ]

    def __str__(self):
        return f"Hasta {self.max_altas} altas cada {self.horas_ventana} horas"


class AjustePlan(models.Model):
    """What the site administrator changed by hand on a psychologist's plan.

    - ``prueba_extendida_hasta``: extended free trial; while it is in the
      future the psychologist is Pro at no charge (shown as "prueba").
    - ``pro_regalado_hasta``: "Pro manual", Pro given for free; while it is
      in the future the psychologist is Pro at no charge.
    - ``comision_porcentaje``: fixed fee for this psychologist (0 to
      ``COMISION_PERSONALIZADA_MAXIMA``); when set it overrides the plan's
      (``planes.services.comision_porcentaje_de``).
    - ``max_altas_pacientes``: own maximum of new patients in the window of
      ``ConfiguracionAltas`` (1 to ``MAX_ALTAS_TOPE``); empty = the global
      one (``planes.services.limite_altas_de``).

    None of this touches Mercado Pago: an existing subscription keeps being
    charged on its own. CASCADE: it is a setting with no meaning without
    its psychologist; the history of who changed what is ``AccionAdmin``
    (PROTECT).
    """

    psicologo = models.OneToOneField(
        "turnos.Psicologo", on_delete=models.CASCADE, related_name="ajuste_plan"
    )
    prueba_extendida_hasta = models.DateTimeField(null=True, blank=True)
    pro_regalado_hasta = models.DateTimeField(null=True, blank=True)
    comision_porcentaje = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[
            MinValueValidator(Decimal("0")),
            MaxValueValidator(COMISION_PERSONALIZADA_MAXIMA),
        ],
    )
    max_altas_pacientes = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(MAX_ALTAS_MINIMO), MaxValueValidator(MAX_ALTAS_TOPE)],
    )
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "ajuste de plan"
        verbose_name_plural = "ajustes de plan"
        constraints = [
            models.CheckConstraint(
                condition=Q(comision_porcentaje__isnull=True)
                | Q(comision_porcentaje__gte=0, comision_porcentaje__lte=50),
                name="ajuste_plan_comision_0_50",
            ),
            models.CheckConstraint(
                condition=Q(max_altas_pacientes__isnull=True)
                | Q(max_altas_pacientes__gte=1, max_altas_pacientes__lte=500),
                name="ajuste_plan_max_altas_1_500",
            ),
        ]

    def __str__(self):
        return f"Ajuste de plan · {self.psicologo}"


class AccionAdmin(models.Model):
    """Audit trail of what the administrator did on a psychologist's plan (append-only).

    ``psicologo`` is empty for global changes (``ACCION_CONFIGURAR_ALTAS``,
    the limit of new patients of ``ConfiguracionAltas``).

    ``detalle`` must never carry personal data (only dates, percentages,
    short notes). PROTECT: the audit trail is never deleted in cascade.
    """

    ACCION_EXTENDER_PRUEBA = "extender_prueba"
    ACCION_DAR_PRO = "dar_pro"
    ACCION_QUITAR_BENEFICIO = "quitar_beneficio"
    ACCION_FIJAR_COMISION = "fijar_comision"
    ACCION_QUITAR_COMISION = "quitar_comision"
    ACCION_QUITAR_PRO_MANUAL = "quitar_pro_manual"
    ACCION_FIJAR_LIMITE_ALTAS = "fijar_limite_altas"
    ACCION_QUITAR_LIMITE_ALTAS = "quitar_limite_altas"
    ACCION_CONFIGURAR_ALTAS = "configurar_altas"
    # Baja de la cuenta desde el panel (usuarios.bajas): sin datos personales.
    ACCION_DAR_DE_BAJA = "dar_de_baja"
    ACCION_CHOICES = (
        (ACCION_EXTENDER_PRUEBA, "Extender la prueba gratis"),
        (ACCION_DAR_PRO, "Dar Pro manual"),
        (ACCION_QUITAR_PRO_MANUAL, "Quitar el Pro manual"),
        # Desde el panel, hoy solo la prueba extendida (el detalle dice qué
        # se quitó; las más viejas pueden ser del Pro manual).
        (ACCION_QUITAR_BENEFICIO, "Quitar el beneficio"),
        (ACCION_FIJAR_COMISION, "Fijar una comisión"),
        (ACCION_QUITAR_COMISION, "Quitar la comisión fija"),
        (ACCION_FIJAR_LIMITE_ALTAS, "Fijar un límite de altas propio"),
        (ACCION_QUITAR_LIMITE_ALTAS, "Quitar el límite de altas propio"),
        (ACCION_CONFIGURAR_ALTAS, "Cambiar el límite global de altas"),
        (ACCION_DAR_DE_BAJA, "Dar de baja la cuenta"),
    )

    # Vacío: cambio global (sin profesional).
    psicologo = models.ForeignKey(
        "turnos.Psicologo",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="acciones_admin",
    )
    # SET_NULL: si se borra la cuenta del administrador, la acción queda.
    admin = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="acciones_admin_hechas",
    )
    accion = models.CharField(max_length=30, choices=ACCION_CHOICES)
    detalle = models.CharField(max_length=200, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-creado_en", "-pk")
        verbose_name = "acción del administrador"
        verbose_name_plural = "acciones del administrador"

    def __str__(self):
        return f"{self.get_accion_display()} · {self.psicologo or 'Configuración global'}"
