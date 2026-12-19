"""Lógica de negocio de los cobros con Mercado Pago.

Orden de locks OBLIGATORIO (reserva, barrido de vencidos, cancelación del
paciente, ``turnos.services.confirmar_turno_pagado`` y el webhook): primero
el psicólogo, después el turno, después el pago, todo con
``select_for_update`` dentro de una misma transacción. ``cambiar_estado_pago``
solo bloquea el pago (el último de la cadena): quien además necesite el
psicólogo o el turno tiene que bloquearlos ANTES de llamarla.
"""

import logging
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.urls import reverse
from django.utils import timezone

from planes.services import comision_porcentaje_de
from turnos.models import Psicologo, Turno

from . import cuentas, mp
from .models import CENTAVOS, ConfiguracionCobro, CuentaMercadoPago, EventoPago, Pago

logger = logging.getLogger("pagos")

ESTADOS_PAGO = frozenset(estado for estado, _ in Pago.ESTADO_CHOICES)
# Campos que ``cambiar_estado_pago`` no deja tocar por ``**campos``.
CAMPOS_NO_EDITABLES = frozenset({
    "id", "turno", "psicologo", "estado", "creado_en", "es_adicional",
})

# Transiciones permitidas (estado actual -> estados nuevos posibles). Quedarse
# en el mismo estado (para actualizar campos) siempre se permite.
# - "rechazado" puede pasar a aprobado / en proceso: MP deja reintentar el pago
#   dentro de la misma preferencia.
# - "vencido" y "cancelado" pueden recibir un pago tardío: aprobado (si el
#   turno todavía se puede confirmar) o "a_devolver".
# - "cancelado" (MP canceló el intento con la retención vigente) además deja
#   reintentar, como "rechazado": en proceso o rechazado.
# - "devuelto" es terminal.
TRANSICIONES_PAGO = {
    Pago.ESTADO_PENDIENTE: frozenset({
        Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO, Pago.ESTADO_RECHAZADO,
        Pago.ESTADO_CANCELADO, Pago.ESTADO_VENCIDO,
    }),
    Pago.ESTADO_EN_PROCESO: frozenset({
        Pago.ESTADO_APROBADO, Pago.ESTADO_RECHAZADO, Pago.ESTADO_CANCELADO,
        Pago.ESTADO_VENCIDO,
    }),
    Pago.ESTADO_RECHAZADO: frozenset({Pago.ESTADO_APROBADO, Pago.ESTADO_EN_PROCESO}),
    Pago.ESTADO_VENCIDO: frozenset({Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER}),
    Pago.ESTADO_APROBADO: frozenset({
        Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO_PARCIAL, Pago.ESTADO_A_DEVOLVER,
    }),
    Pago.ESTADO_A_DEVOLVER: frozenset({Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO_PARCIAL}),
    Pago.ESTADO_DEVUELTO_PARCIAL: frozenset({
        Pago.ESTADO_DEVUELTO_PARCIAL, Pago.ESTADO_DEVUELTO,
    }),
    Pago.ESTADO_DEVUELTO: frozenset(),
    Pago.ESTADO_CANCELADO: frozenset({
        Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER, Pago.ESTADO_EN_PROCESO,
        Pago.ESTADO_RECHAZADO,
    }),
}


class TransicionPagoInvalida(Exception):
    """The payment cannot go from its current status to the requested one."""

    def __init__(self, estado_anterior, estado_nuevo):
        self.estado_anterior = estado_anterior
        self.estado_nuevo = estado_nuevo
        super().__init__(
            f"El pago no puede pasar de {estado_anterior!r} a {estado_nuevo!r}."
        )


def transicion_permitida(estado_anterior, estado_nuevo):
    """Whether a payment can move from ``estado_anterior`` to ``estado_nuevo``."""
    return estado_anterior == estado_nuevo or estado_nuevo in TRANSICIONES_PAGO.get(
        estado_anterior, ()
    )


def calcular_comision(monto, porcentaje):
    """Psiquito's fee for ``monto``: ``porcentaje`` percent, half-up to cents."""
    return (Decimal(monto) * Decimal(porcentaje) / 100).quantize(
        CENTAVOS, rounding=ROUND_HALF_UP
    )


def crear_pago(turno, monto, moneda):
    """Create the "pendiente" payment of ``turno`` (validated with ``full_clean``).

    The psychologist is always the appointment's one; amount, currency and
    Psiquito's fee (``calcular_comision`` with the percentage of the
    psychologist's plan right now, ``planes.services.comision_porcentaje_de``;
    sent as ``marketplace_fee``) are fixed now: later changes to the
    configuration or the plan do not affect it.
    """
    pago = Pago(
        turno=turno,
        psicologo_id=turno.psicologo_id,
        monto=monto,
        moneda=moneda,
        estado=Pago.ESTADO_PENDIENTE,
        comision=calcular_comision(monto, comision_porcentaje_de(turno.psicologo)),
    )
    pago.full_clean()
    pago.save()
    return pago


# Pagos "adicionales": un cobro de Mercado Pago del turno que no es su pago
# principal (un segundo pago de la misma reserva, o uno por otro monto o
# moneda). Se reconocen por ``Pago.es_adicional``; el prefijo en el detalle
# del evento con el que se crean queda solo como texto informativo.
PREFIJO_PAGO_ADICIONAL = "Cobro adicional de Mercado Pago. "
ESTADOS_INICIALES_PAGO_ADICIONAL = frozenset({Pago.ESTADO_PENDIENTE, Pago.ESTADO_A_DEVOLVER})


def crear_pago_adicional(turno, monto, moneda, mp_payment_id, estado, origen, detalle="", **campos):
    """Create an extra payment of ``turno`` for an MP charge that is not its main one.

    For the webhook: a second MP payment with money for the same booking
    (created "pendiente", it then follows the normal flow) or a charge for
    another amount or currency (created directly "a_devolver": it must be
    refunded, and the main payment is left untouched). ``estado`` must be
    one of ``ESTADOS_INICIALES_PAGO_ADICIONAL``; this does not go through
    ``TRANSICIONES_PAGO`` (there is no previous status).

    Validated with ``full_clean`` (``ValidationError`` propagates, nothing
    is saved). Saves the payment with ``es_adicional=True`` (what
    ``pago_del_turno`` uses to tell it apart from the main payment) and its
    creation event (same status before and after, ``detalle`` prefixed with
    ``PREFIJO_PAGO_ADICIONAL``, informative only).
    The caller holds the psychologist's and the appointment's locks.
    """
    if estado not in ESTADOS_INICIALES_PAGO_ADICIONAL:
        raise ValueError(f"Un pago adicional no se crea en estado {estado!r}.")
    if origen not in dict(EventoPago.ORIGEN_CHOICES):
        raise ValueError(f"Origen de evento desconocido: {origen!r}.")
    for nombre in campos:
        if nombre in CAMPOS_NO_EDITABLES:
            raise ValueError(f"El campo {nombre!r} no se cambia acá.")
    pago = Pago(
        turno=turno,
        psicologo_id=turno.psicologo_id,
        monto=monto,
        moneda=moneda,
        mp_payment_id=mp_payment_id,
        estado=estado,
        es_adicional=True,
        # No sale de una preferencia nuestra: sin comisión propia.
        comision=Decimal("0"),
        **campos,
    )
    pago.full_clean()
    with transaction.atomic():
        pago.save()
        EventoPago.objects.create(
            pago=pago,
            estado_anterior=estado,
            estado_nuevo=estado,
            origen=origen,
            detalle=(PREFIJO_PAGO_ADICIONAL + (detalle or ""))[:200],
        )
        pago_id, turno_id = pago.pk, turno.pk
        transaction.on_commit(
            lambda: logger.info(
                "Pago adicional %s del turno %s creado en %s (origen=%s).",
                pago_id, turno_id, estado, origen,
            )
        )
    return pago


def guardar_configuracion_cobro(configuracion):
    """Validate (``full_clean``) and save a ``ConfiguracionCobro``.

    Atomic, under the professional's lock (the one ``cuentas.desvincular``
    takes): a mode that charges is checked again against the linked account
    (``cuentas.motivo_no_puede_cobrar``), so unlinking in another tab
    between the form's validation and the save cannot leave the professional
    charging without an account. Raises ``ValidationError`` (on ``modo``,
    message for the professional) and nothing is saved.
    """
    configuracion.full_clean()
    with transaction.atomic():
        psicologo = (
            Psicologo.objects.select_for_update()
            .filter(pk=configuracion.psicologo_id)
            .first()
        )
        if configuracion.modo != ConfiguracionCobro.MODO_SIN_PAGO and psicologo is not None:
            motivo = cuentas.motivo_no_puede_cobrar(psicologo)
            if motivo:
                raise ValidationError({"modo": motivo})
        configuracion.save()
    return configuracion


def cambiar_estado_pago(pago, nuevo_estado, origen, actor=None, detalle="", **campos):
    """Save a payment's new status (and extra fields) plus its audit event.

    Lock order: this only locks the payment; a caller that also needs the
    psychologist or the appointment locks them first (see the module
    docstring). Inside one transaction the payment row is locked (``select_for_update``)
    and ``pago`` is refreshed from the database, so the transition is checked
    against the stored status, not a stale copy. A transition not allowed by
    ``TRANSICIONES_PAGO`` raises ``TransicionPagoInvalida`` and nothing is
    saved.

    Saves only ``estado``, ``actualizado_en`` and the given ``campos`` (e.g.
    ``mp_payment_id``, ``detalle_estado``, ``monto_devuelto``), and creates
    the ``EventoPago`` in the same transaction. Moving to "aprobado" sets
    ``aprobado_en`` if it was empty and not given. Does nothing (returns
    ``None``) when the status does not change and there are no ``campos``;
    otherwise returns the event. The log line carries only ids and states.
    """
    if pago.pk is None:
        raise ValueError("El pago tiene que estar guardado.")
    if nuevo_estado not in ESTADOS_PAGO:
        raise ValueError(f"Estado de pago desconocido: {nuevo_estado!r}.")
    if origen not in dict(EventoPago.ORIGEN_CHOICES):
        raise ValueError(f"Origen de evento desconocido: {origen!r}.")
    for nombre in campos:
        if nombre in CAMPOS_NO_EDITABLES:
            raise ValueError(f"El campo {nombre!r} no se cambia acá.")
        pago._meta.get_field(nombre)  # FieldDoesNotExist si no existe.

    with transaction.atomic():
        Pago.objects.select_for_update().filter(pk=pago.pk).first()
        pago.refresh_from_db()
        estado_anterior = pago.estado
        if not transicion_permitida(estado_anterior, nuevo_estado):
            raise TransicionPagoInvalida(estado_anterior, nuevo_estado)
        if nuevo_estado == estado_anterior and not campos:
            return None

        for nombre, valor in campos.items():
            setattr(pago, nombre, valor)
        pago.estado = nuevo_estado
        update_fields = {"estado", "actualizado_en", *campos}
        if (
            nuevo_estado == Pago.ESTADO_APROBADO
            and pago.aprobado_en is None
            and "aprobado_en" not in campos
        ):
            pago.aprobado_en = timezone.now()
            update_fields.add("aprobado_en")

        pago.save(update_fields=sorted(update_fields))
        evento = EventoPago.objects.create(
            pago=pago,
            estado_anterior=estado_anterior,
            estado_nuevo=nuevo_estado,
            origen=origen,
            actor=actor,
            detalle=(detalle or "")[:200],
        )
        pago_id, actor_id = pago.pk, getattr(actor, "pk", None)
        transaction.on_commit(
            lambda: logger.info(
                "Pago %s: %s -> %s (origen=%s, actor=%s)",
                pago_id, estado_anterior, nuevo_estado, origen, actor_id,
            )
        )
    return evento


# --- Checkout Pro: preferencia, inicio del pago y link a la pantalla de pago ---

# Títulos genéricos del ítem: lo que ve quien paga y lo que queda en Mercado
# Pago. NUNCA el nombre del paciente, del profesional, la modalidad ni nada
# clínico.
TITULO_SENA = "Seña de turno"
TITULO_TOTAL = "Pago de turno"
# Efectivo (Rapipago, Pago Fácil) y cajeros: se acreditan días después, mucho
# más tarde de lo que dura la retención del horario.
TIPOS_PAGO_EXCLUIDOS = ("ticket", "atm")
# Un solo pago: es una seña o el valor de una sesión, montos chicos; las
# cuotas suman costo financiero para el paciente y complican las devoluciones
# parciales. Con 1 cuota máxima MP no ofrece financiación.
CUOTAS_MAXIMAS = 1
# Margen hacia atrás de ``expiration_date_from`` (que sale de cuándo se creó el
# pago): si el reloj del servidor adelanta un poco respecto del de MP, el link
# no queda "todavía no vigente".
MARGEN_INICIO_PREFERENCIA = timedelta(minutes=1)

DETALLE_PREFERENCIA_CREADA = "preferencia creada"

MENSAJE_PROFESIONAL_SIN_COBRO = (
    "El profesional no puede recibir pagos online en este momento. Probá de nuevo "
    "en unos minutos o comunicate con el profesional."
)

# Estados del pago desde los que se puede ir a pagar: el primer intento o un
# reintento después de un rechazo o de un intento cancelado en MP (MP deja
# reintentar en la misma preferencia).
ESTADOS_PAGO_INICIABLES = (
    Pago.ESTADO_PENDIENTE, Pago.ESTADO_RECHAZADO, Pago.ESTADO_CANCELADO,
)

MENSAJE_PAGO_APROBADO = "Este pago ya está acreditado."
MENSAJE_PAGO_EN_PROCESO = (
    "Mercado Pago está procesando tu pago. Cuando se acredite, el turno queda "
    "reservado y te avisamos por mail."
)
MENSAJE_RESERVA_NO_PENDIENTE = "Esta reserva ya no está pendiente de pago."
MENSAJE_RESERVA_VENCIDA = (
    "La reserva venció y el horario se liberó. Si querés el turno, elegí un "
    "horario nuevo en la agenda del profesional."
)
MENSAJE_PAGO_NO_DISPONIBLE = "Este pago ya no se puede completar."
MENSAJE_TURNO_YA_EMPEZO = "Este turno ya pasó: no se puede pagar."
# La cuenta del profesional está bloqueada (se está renovando su token).
MENSAJE_PAGO_PREPARANDOSE = (
    "Estamos terminando de preparar el pago. Probá de nuevo en unos segundos."
)

# Hosts a los que se puede redirigir a pagar (y sus subdominios).
DOMINIOS_MERCADO_PAGO = ("mercadopago.com.ar", "mercadopago.com", "mercadolibre.com")


class PagoNoIniciable(Exception):
    """The payment cannot be started now; ``str(exc)`` is for the user."""


# Prioridad para elegir el pago principal de un turno (menor = primero).
PRIORIDAD_PAGO_PRINCIPAL = {
    Pago.ESTADO_APROBADO: 0,
    Pago.ESTADO_EN_PROCESO: 1,
    Pago.ESTADO_PENDIENTE: 2,
    Pago.ESTADO_RECHAZADO: 2,
    Pago.ESTADO_CANCELADO: 2,
    Pago.ESTADO_VENCIDO: 2,
}
PRIORIDAD_PAGO_RESTO = 3  # a_devolver, devuelto_parcial, devuelto.


def elegir_pago_principal(pagos):
    """The main payment among ``pagos`` (newest first), or ``None``.

    Extra payments (``Pago.es_adicional``) are left out unless approved (an
    approved extra payment is the one that confirmed the appointment). Then
    by status: aprobado > en_proceso > pendiente / rechazado / cancelado /
    vencido > a_devolver / devuelto*; among equals, the newest. If every
    payment is an extra one (should not happen), all of them are considered.
    """
    candidatos = [
        pago for pago in pagos
        if not pago.es_adicional or pago.estado == Pago.ESTADO_APROBADO
    ] or list(pagos)
    return min(
        candidatos,
        key=lambda pago: PRIORIDAD_PAGO_PRINCIPAL.get(pago.estado, PRIORIDAD_PAGO_RESTO),
        default=None,
    )


def pago_del_turno(turno):
    """The appointment's main payment (``elegir_pago_principal``), or ``None``.

    Not just the newest one: after a double payment the extra "a_devolver"
    payment is newer, but the page must keep showing the approved one.
    """
    pagos = list(turno.pagos.order_by("-creado_en", "-pk"))
    return elegir_pago_principal(pagos)


def es_sena(pago, turno=None):
    """Whether ``pago`` is a deposit (less than the appointment's price).

    Derived from the amounts: a payment of the full price (mode "total",
    or a deposit capped at the price) is a full payment. With a price of 0
    (not set), any amount is a deposit.
    """
    turno = turno or pago.turno
    return not (turno.precio and turno.precio > 0 and pago.monto >= turno.precio)


def _fecha_mp(momento):
    """ISO 8601 with milliseconds and offset, in local time.

    The format Mercado Pago documents for ``expiration_date_*`` (e.g.
    ``2026-12-12T10:00:00.000-03:00``).
    """
    return timezone.localtime(momento).isoformat(timespec="milliseconds")


def _site_url_es_https():
    return settings.SITE_URL.startswith("https://")


def _url_absoluta(nombre, *args):
    return settings.SITE_URL + reverse(nombre, args=args)


def datos_preferencia(pago, turno=None, vendedor=""):
    """Body of the Checkout Pro preference of ``pago`` (no personal data).

    One generic item ("Seña de turno" / "Pago de turno"), the appointment's
    ``uuid`` as ``external_reference``, back URLs to ``pagos:retorno``, an
    expiration equal to the hold's end, no payer and no clinical data.
    ``marketplace_fee`` (Psiquito's fee) only when ``pago.comision`` is more
    than zero. ``vendedor`` (the seller's MP user id) goes in the
    ``notification_url`` as a hint for the webhook (which account to ask).

    Deterministic for a given payment and seller (nothing depends on the
    current time): retries reuse the idempotency key
    ``pref-<pago.pk>-<mp_user_id>`` (``clave_idempotencia_preferencia``),
    and Mercado Pago expects the same body for the same key.
    """
    turno = turno or pago.turno
    datos = {
        "items": [
            {
                "id": "turno",
                "title": TITULO_SENA if es_sena(pago, turno) else TITULO_TOTAL,
                "quantity": 1,
                "unit_price": mp.a_float_centavos(pago.monto),
                "currency_id": pago.moneda,
            }
        ],
        # El webhook (P4) encuentra el turno por acá; es el uuid, nunca el id
        # correlativo.
        "external_reference": str(turno.uuid),
        "back_urls": {
            "success": _url_absoluta("pagos:retorno", "exito"),
            "failure": _url_absoluta("pagos:retorno", "fallo"),
            "pending": _url_absoluta("pagos:retorno", "pendiente"),
        },
        # El link de pago vence con la retención del horario (o, en un turno
        # "cobrar para confirmar", que no tiene retención, cuando empieza).
        "expires": True,
        "expiration_date_from": _fecha_mp(pago.creado_en - MARGEN_INICIO_PREFERENCIA),
        "expiration_date_to": _fecha_mp(vencimiento_link_de_pago(turno)),
        # Modo binario: el pago queda aprobado o rechazado al instante, sin
        # quedar "pendiente" (p. ej. en revisión manual). Encaja con una
        # retención corta: no hay que sostener el horario esperando.
        "binary_mode": True,
        "payment_methods": {
            "excluded_payment_types": [{"id": tipo} for tipo in TIPOS_PAGO_EXCLUIDOS],
            "installments": CUOTAS_MAXIMAS,
        },
        "statement_descriptor": settings.MP_STATEMENT_DESCRIPTOR,
        # Sin payer: Checkout Pro no lo necesita (MP le pide los datos a quien
        # paga). Metadata sin nada clínico: solo el id interno del pago.
        "metadata": {"pago_id": pago.pk},
    }
    if pago.comision and pago.comision > 0:
        # Comisión de Psiquito: MP la descuenta del cobro y la acredita en la
        # cuenta de la aplicación. Con 0 no se manda.
        datos["marketplace_fee"] = mp.a_float_centavos(pago.comision)
    if _site_url_es_https():
        # MP rechaza la preferencia si hay auto_return con back_urls http.
        datos["auto_return"] = "approved"
        # MP solo notifica a URLs https. "source_news=webhooks": que mande
        # solo notificaciones de tipo webhook (no las IPN viejas).
        # "vendedor": la cuenta de MP con la que el webhook consulta el pago
        # (solo una pista: el pago se valida con lo que responde MP).
        parametros = {"source_news": "webhooks"}
        if vendedor:
            parametros["vendedor"] = str(vendedor)
        datos["notification_url"] = (
            _url_absoluta("pagos:webhook") + "?" + urlencode(parametros)
        )
    else:
        # En local se usa un túnel https como SITE_URL para recibir los avisos.
        logger.warning(
            "SITE_URL no es https: la preferencia del pago %s va sin "
            "notification_url ni auto_return.",
            pago.pk,
        )
    return datos


def inicio_del_turno(turno):
    """Aware start of ``turno`` (stored as local date + time)."""
    return timezone.make_aware(datetime.combine(turno.fecha, turno.hora))


def es_cobro_para_confirmar(turno):
    """A pending staff appointment that is confirmed by paying it ("cobrar para confirmar")."""
    return turno.cobro_para_confirmar and turno.estado == Turno.ESTADO_PENDIENTE


def vencimiento_link_de_pago(turno):
    """When the Checkout Pro link of ``turno``'s payment expires.

    The end of the hold; a "cobrar para confirmar" appointment has none
    (it is a real appointment): its start.
    """
    if turno.retenido_hasta is None and turno.cobro_para_confirmar:
        return inicio_del_turno(turno)
    return turno.retenido_hasta


def motivo_no_pagable(turno, pago, ahora=None):
    """Message for the user if ``pago`` cannot be started now, else ``None``.

    Payable: the appointment is "pendiente_pago" with its hold current, or
    a "cobrar para confirmar" one still "pendiente" that has not started;
    and the payment is "pendiente", "rechazado" or "cancelado" (a retry).
    """
    ahora = ahora or timezone.now()
    if pago.estado == Pago.ESTADO_APROBADO:
        return MENSAJE_PAGO_APROBADO
    if pago.estado == Pago.ESTADO_EN_PROCESO:
        return MENSAJE_PAGO_EN_PROCESO
    if es_cobro_para_confirmar(turno):
        if inicio_del_turno(turno) <= ahora:
            return MENSAJE_TURNO_YA_EMPEZO
        if pago.estado not in ESTADOS_PAGO_INICIABLES:
            return MENSAJE_PAGO_NO_DISPONIBLE
        return None
    if turno.estado != Turno.ESTADO_PENDIENTE_PAGO:
        if turno.retencion_liberada:
            return MENSAJE_RESERVA_VENCIDA
        return MENSAJE_RESERVA_NO_PENDIENTE
    if turno.retenido_hasta is None or turno.retenido_hasta <= ahora:
        return MENSAJE_RESERVA_VENCIDA
    if pago.estado not in ESTADOS_PAGO_INICIABLES:
        return MENSAJE_PAGO_NO_DISPONIBLE
    return None


# SQLSTATE de PostgreSQL "lock_not_available" (``FOR UPDATE NOWAIT``).
SQLSTATE_LOCK_NO_DISPONIBLE = "55P03"


def _es_lock_no_disponible(exc):
    """Whether ``exc`` (an ``OperationalError``) is a ``NOWAIT`` lock that was busy."""
    causa = exc.__cause__
    codigo = getattr(causa, "sqlstate", None) or getattr(causa, "pgcode", None)
    return codigo == SQLSTATE_LOCK_NO_DISPONIBLE


def _bloquear_pago(pago):
    """Lock psychologist -> appointment -> payment (the mandatory order).

    Must run inside a transaction; returns the fresh ``(turno, pago)``.
    """
    Psicologo.objects.select_for_update().filter(pk=pago.psicologo_id).first()
    turno = Turno.objects.select_for_update().get(pk=pago.turno_id)
    pago = Pago.objects.select_for_update().get(pk=pago.pk)
    return turno, pago


def _preferencia_reutilizable(pago, vendedor):
    """A saved preference and link, created for the same seller's account."""
    return bool(
        pago.mp_preference_id
        and pago.mp_init_point
        and pago.mp_collector_id == str(vendedor)
    )


def _sin_cobro_online(pago, motivo):
    logger.warning(
        "El pago %s no se puede iniciar: la cuenta de MP del profesional %s no se puede "
        "usar (%s).",
        pago.pk, pago.psicologo_id, motivo,
    )
    return PagoNoIniciable(MENSAJE_PROFESIONAL_SIN_COBRO)


# Largo máximo de la clave de idempotencia de Mercado Pago.
MAX_CLAVE_IDEMPOTENCIA = 64


def clave_idempotencia_preferencia(pago, mp_user_id, turno=None):
    """Idempotency key of ``pago``'s preference for the seller ``mp_user_id``.

    ``pref-<pago.pk>-<mp_user_id>`` (at most 64 chars): retries for the same
    seller reuse it; a preference for another account never does. For a
    "cobrar para confirmar" appointment (``turno``) the date and time are
    appended: its link expires when the appointment starts, so a
    rescheduled one needs a new preference (another body, another key).
    """
    clave = f"pref-{pago.pk}-{mp_user_id}"
    if turno is not None and turno.cobro_para_confirmar and turno.retenido_hasta is None:
        clave += f"-{turno.fecha:%Y%m%d}{turno.hora:%H%M}"
    return clave[:MAX_CLAVE_IDEMPOTENCIA]


DETALLE_PREFERENCIA_DESCARTADA = "preferencia descartada: el turno cambió de día u horario"


def descartar_preferencias_del_turno(turno):
    """Forget the Checkout Pro links of ``turno``'s payments that can still be started.

    For a "cobrar para confirmar" appointment moved to another date/time:
    its link expired at the old start, so the next attempt creates a new
    preference (``iniciar_pago``). Audit event (same status, origin
    "sistema"). The caller holds the psychologist's and the appointment's
    locks.
    """
    pagos = Pago.objects.select_for_update().filter(
        turno_id=turno.pk, estado__in=ESTADOS_PAGO_INICIABLES
    ).exclude(mp_preference_id="", mp_init_point="")
    for pago in pagos:
        cambiar_estado_pago(
            pago, pago.estado, EventoPago.ORIGEN_SISTEMA,
            detalle=DETALLE_PREFERENCIA_DESCARTADA,
            mp_preference_id="", mp_init_point="",
        )


def iniciar_pago(pago, ahora=None):
    """Return the Checkout Pro link of ``pago``, creating the preference once.

    The preference is created with the professional's linked Mercado Pago
    account (``cuentas.token_de``): the money goes there. Raises
    ``PagoNoIniciable`` (message for the user) when the appointment or the
    payment is not payable (``motivo_no_pagable``) or the professional has
    no usable account (``MENSAJE_PROFESIONAL_SIN_COBRO``; nothing changes,
    the hold expires on its own), and lets ``mp.ErrorMP`` through when
    Mercado Pago fails (nothing is saved then: the status never changes
    here).

    Three steps, so Mercado Pago is never called while holding row locks:

    1. Under the locks (psychologist -> appointment -> payment): validate.
       If the payment already has a preference and link for the same
       account (the hold is still current, so the preference has not
       expired), reuse it. A preference of another account is never reused
       (should not happen: switching accounts is blocked while a hold is
       current).
    2. Without locks: get the account's token (it may be refreshed, an
       HTTP call) and create the preference (idempotency key
       ``pref-<pago.pk>-<mp_user_id>``; the body is deterministic for the
       payment and seller, so a retry sends the same key with the same
       body, and another account never reuses the key).
    3. Under the locks again: re-validate, re-read the professional's
       account under its lock (it must still be the same one, same ``pk``
       and ``mp_user_id``, that created the preference: if it was unlinked
       or switched meanwhile, ``PagoNoIniciable`` and nothing is saved) and
       save id, link and the collecting account (``mp_collector_id``),
       with an audit event (origin "sistema", same status). The account
       row is locked with ``NOWAIT``: if it is busy (a token refresh holds
       it while calling Mercado Pago), ``PagoNoIniciable``
       (``MENSAJE_PAGO_PREPARANDOSE``) right away and nothing is saved,
       instead of keeping the payment and appointment locks while waiting.

    Accepted race: two requests may both pass step 1 and create two
    preferences for the same payment. It is harmless: the webhook validates
    the payment by ``external_reference`` (the appointment's uuid), not by
    preference, and the idempotency key makes MP return the same preference
    for the second call anyway. Only the first one to reach step 3 is saved.
    """
    cuenta = CuentaMercadoPago.objects.filter(psicologo_id=pago.psicologo_id).first()
    with transaction.atomic():
        turno, pago_bloqueado = _bloquear_pago(pago)
        motivo = motivo_no_pagable(turno, pago_bloqueado, ahora)
        if motivo:
            raise PagoNoIniciable(motivo)
        if cuenta is None:
            raise _sin_cobro_online(pago, cuentas.NO_UTILIZABLE_DESVINCULADA)
        if cuenta.utilizable and _preferencia_reutilizable(pago_bloqueado, cuenta.mp_user_id):
            return pago_bloqueado.mp_init_point
        datos = datos_preferencia(pago_bloqueado, turno, vendedor=cuenta.mp_user_id)

    # Fuera de los locks: renovar el token puede llamar a MP.
    try:
        access_token = cuentas.token_de(cuenta)
    except cuentas.CuentaNoUtilizable as exc:
        raise _sin_cobro_online(pago, exc.codigo) from None
    preference_id, init_point = mp.crear_preferencia(
        datos, clave_idempotencia_preferencia(pago, cuenta.mp_user_id, turno),
        access_token=access_token,
    )

    with transaction.atomic():
        turno, pago_bloqueado = _bloquear_pago(pago)
        # La retención pudo vencer (o el pago cambiar) mientras esperábamos a
        # MP: la preferencia nueva queda huérfana y vence sola.
        motivo = motivo_no_pagable(turno, pago_bloqueado)
        if motivo:
            raise PagoNoIniciable(motivo)
        # La cuenta pudo desvincularse o cambiar por otra mientras tanto: la
        # preferencia cobraría en una cuenta que ya no es la del profesional.
        try:
            # Savepoint: en PostgreSQL el error del NOWAIT aborta la
            # transacción; así se deshace solo hasta acá.
            with transaction.atomic():
                actual = (
                    CuentaMercadoPago.objects.select_for_update(nowait=True)
                    .filter(psicologo_id=pago.psicologo_id)
                    .values_list("pk", "mp_user_id")
                    .first()
                )
        except OperationalError as exc:
            if not _es_lock_no_disponible(exc):
                raise
            logger.info(
                "El pago %s no se guardó: la cuenta de MP %s estaba bloqueada "
                "(renovación, re-cifrado, vinculación o desvinculación en curso).",
                pago.pk, cuenta.pk,
            )
            raise PagoNoIniciable(MENSAJE_PAGO_PREPARANDOSE) from None
        if actual != (cuenta.pk, cuenta.mp_user_id):
            raise _sin_cobro_online(pago, cuentas.NO_UTILIZABLE_DESVINCULADA)
        if _preferencia_reutilizable(pago_bloqueado, cuenta.mp_user_id):
            # Otro request guardó la suya primero: usamos esa.
            return pago_bloqueado.mp_init_point
        cambiar_estado_pago(
            pago_bloqueado,
            pago_bloqueado.estado,
            EventoPago.ORIGEN_SISTEMA,
            detalle=DETALLE_PREFERENCIA_CREADA,
            mp_preference_id=preference_id,
            mp_init_point=init_point,
            mp_collector_id=cuenta.mp_user_id,
        )
    return init_point


def init_point_confiable(url):
    """Whether ``url`` is an https link to Mercado Pago (safe to redirect to).

    Guards against an open redirect if a response ever came back odd.
    """
    try:
        partes = urlsplit(url or "")
        host = (partes.hostname or "").lower()
    except ValueError:
        return False
    if partes.scheme != "https" or not host:
        return False
    return any(host == dominio or host.endswith("." + dominio) for dominio in DOMINIOS_MERCADO_PAGO)


# Link firmado a la pantalla de pago, para quien reservó sin cuenta (o sin
# sesión iniciada): firma el id y el uuid del turno. El token solo da acceso a
# la pantalla; si se puede pagar o no lo decide ``motivo_no_pagable`` con el
# estado real del turno y del pago (así, con la retención vencida se ve el
# mensaje de reserva vencida, y con un pago en proceso, ese aviso).
SALT_PAGAR = "pagos.pagar"
# Tope de seguridad de la antigüedad del link (que circula por mail y queda en
# el historial del navegador). Holgado: pasada la retención el link igual
# sirve para ver en qué quedó el pago.
MAX_EDAD_TOKEN_PAGAR = timedelta(days=3)


def generar_token_pago(turno):
    """Signed token for the payment page of ``turno`` (timestamped)."""
    return signing.dumps(
        {"t": turno.pk, "u": str(turno.uuid)},
        salt=SALT_PAGAR,
        compress=True,
    )


def token_pago_valido(token, turno):
    """Whether ``token`` is an authentic payment link of ``turno``.

    Checks only the signature, the age (``MAX_EDAD_TOKEN_PAGAR``) and that it
    belongs to this appointment; not whether the payment can be made.
    """
    try:
        datos = signing.loads(
            token, salt=SALT_PAGAR, max_age=MAX_EDAD_TOKEN_PAGAR.total_seconds()
        )
    except signing.BadSignature:  # Incluye SignatureExpired.
        return False
    if not isinstance(datos, dict):
        return False
    return datos.get("t") == turno.pk and datos.get("u") == str(turno.uuid)


def url_pagar(turno, con_token=False):
    """Relative URL of the payment page; ``con_token`` for visitors without login."""
    if con_token and turno.retenido_hasta is not None:
        return reverse("pagos:pagar_con_token", args=[turno.uuid, generar_token_pago(turno)])
    return reverse("pagos:pagar", args=[turno.uuid])


# --- Devolución manual desde el panel del profesional ---
#
# Devolver y cancelar el turno son acciones separadas: devolver un pago
# aprobado NO cancela el turno (el profesional decide; ver ``ResultadoDevolucion``).

ESTADOS_DEVOLVIBLES = frozenset({
    Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER, Pago.ESTADO_DEVUELTO_PARCIAL,
})
# Turno que sigue vigente (el aviso después de devolver un pago aprobado).
ESTADOS_TURNO_VIGENTE = (Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO)

# ``status`` de un reembolso de MP.
MP_REEMBOLSO_APROBADO = "approved"
MP_REEMBOLSO_EN_PROCESO = frozenset({"in_process", "pending", "authorized"})

# Resultados de ``devolver_pago``.
DEVOLUCION_REGISTRADA = "registrada"
# Otro request (doble envío) o la notificación de MP ya la registró.
DEVOLUCION_YA_REGISTRADA = "ya_registrada"
# MP la aceptó pero todavía la procesa: se registra cuando llegue el webhook.
DEVOLUCION_EN_PROCESO = "en_proceso"
# MP la aceptó, pero lo guardado cambió mientras tanto de una forma que no
# deja calcular el nuevo total: se registra cuando llegue el webhook.
DEVOLUCION_SIN_CONFIRMAR = "sin_confirmar"

MENSAJE_PAGO_CAMBIO = (
    "El pago cambió mientras tanto (otra devolución u otra notificación de "
    "Mercado Pago). Revisá cómo quedó antes de volver a intentar."
)
MENSAJE_NO_DEVOLVIBLE = "Este pago no se puede devolver en su estado actual."
MENSAJE_NADA_POR_DEVOLVER = "Ya se devolvió todo el pago."
MENSAJE_SIN_PAGO_MP = (
    "Este pago no tiene un cobro de Mercado Pago asociado: no se puede devolver "
    "por Mercado Pago."
)
MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE = (
    "La cuenta de Mercado Pago que cobró este pago ya no está vinculada (o necesita "
    "volver a vincularse): vinculala de nuevo o registrá la devolución como hecha por "
    "fuera de MP."
)
MENSAJE_MP_DESHABILITADO_DEVOLUCION = (
    "Los cobros con Mercado Pago están deshabilitados en este sitio, así que no "
    "se puede devolver por Mercado Pago."
)
MENSAJE_SOLO_A_DEVOLVER = (
    "Solo se puede marcar como devuelto por fuera de Mercado Pago un pago que "
    "está \"A devolver\"."
)
MENSAJE_DETALLE_OBLIGATORIO = "Contá cómo lo devolviste (por ejemplo, transferencia)."
PREFIJO_DEVUELTO_FUERA_MP = "Devuelto por fuera de Mercado Pago: "
# Auditoría de una devolución que MP aceptó pero que ya había registrado su
# notificación (el webhook ganó la carrera) o que no se pudo sumar.
PREFIJO_DEVOLUCION_PEDIDA = "Devolución pedida desde el panel por "

# "Marcar como revisado": cierra las marcas de revisión del panel (disputa
# abierta, contracargo parcial, contracargo sobre un pago ya devuelto) hasta
# que llegue una nueva. Evento sin cambio de estado.
DETALLE_REVISADO_POR_PROFESIONAL = "Revisado por el profesional."
MENSAJE_NADA_PARA_REVISAR = "Este pago no tiene nada pendiente de revisión."

# Eventos cuyo ``detalle`` sigue con texto escrito por el profesional (puede
# nombrar al paciente): en una baja se borra ese texto y queda el prefijo.
PREFIJOS_CON_TEXTO_LIBRE = (PREFIJO_DEVUELTO_FUERA_MP, DETALLE_REVISADO_POR_PROFESIONAL)
TEXTO_ELIMINADO_POR_BAJA = "[texto eliminado por baja]"


def borrar_textos_libres_de_eventos(pagos):
    """Replace the free text of the events of ``pagos`` (a queryset) for a baja.

    Only the part typed by the professional (after a prefix of
    ``PREFIJOS_CON_TEXTO_LIBRE``) is replaced by ``TEXTO_ELIMINADO_POR_BAJA``;
    the prefix, statuses, amounts, origin and dates stay (the system texts,
    e.g. the MP refund id, too). Returns how many events changed.
    """
    cambiados = 0
    for prefijo in PREFIJOS_CON_TEXTO_LIBRE:
        nuevo = f"{prefijo.rstrip()} {TEXTO_ELIMINADO_POR_BAJA}"
        cambiados += (
            EventoPago.objects.filter(pago__in=pagos, detalle__startswith=prefijo)
            .exclude(detalle__in=(prefijo, prefijo.rstrip(), nuevo))
            .update(detalle=nuevo)
        )
    return cambiados


def _pesos(valor):
    """``valor`` with the UI's pesos format (``"$ 1.500"``).

    Imported lazily: ``turnos.templatetags.formato`` ends up importing
    ``turnos.services``, which imports this module.
    """
    from turnos.templatetags.formato import formato_pesos_ui

    return formato_pesos_ui(valor)


class DevolucionNoPermitida(Exception):
    """The refund cannot be made now; ``str(exc)`` is for the professional."""


class RevisionNoPermitida(Exception):
    """The payment cannot be marked as reviewed; ``str(exc)`` is for the professional."""


class ResultadoDevolucion:
    """What ``devolver_pago`` did.

    ``turno_vigente``: the payment was approved and its appointment is still
    pending/confirmed after the refund (it is NOT cancelled automatically).
    """

    def __init__(self, resultado, pago, monto, turno_vigente=False):
        self.resultado = resultado
        self.pago = pago
        self.monto = monto
        self.turno_vigente = turno_vigente


def saldo_a_devolver(pago):
    """What is left to refund of ``pago`` (amount minus what was refunded)."""
    return max(pago.monto - pago.monto_devuelto, Decimal("0"))


def cuenta_que_cobro(pago):
    """The linked MP account to refund ``pago`` with, or ``None``.

    The professional's account whose ``mp_user_id`` is the payment's
    ``mp_collector_id`` (the account that has the money); for a payment
    without a collector (older than the marketplace), the professional's
    current account. Only accounts of the payment's professional.
    """
    cuentas_del_profesional = CuentaMercadoPago.objects.filter(psicologo_id=pago.psicologo_id)
    if pago.mp_collector_id:
        cuentas_del_profesional = cuentas_del_profesional.filter(
            mp_user_id=pago.mp_collector_id
        )
    return cuentas_del_profesional.first()


def motivo_no_devolvible(pago):
    """Message if ``pago`` cannot be refunded through MP now, else ``None``.

    Includes the collecting account (``cuenta_que_cobro``): missing, flagged
    or expired -> ``MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE`` (an "a_devolver"
    payment can still be marked as refunded outside MP). Does not check
    ``MP_HABILITADO`` (the page shows that apart).
    """
    if pago.estado not in ESTADOS_DEVOLVIBLES:
        return MENSAJE_NO_DEVOLVIBLE
    if saldo_a_devolver(pago) <= 0:
        return MENSAJE_NADA_POR_DEVOLVER
    if not pago.mp_payment_id:
        return MENSAJE_SIN_PAGO_MP
    cuenta = cuenta_que_cobro(pago)
    if cuenta is None or not cuenta.utilizable:
        return MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE
    return None


def validar_monto_devolucion(pago, monto):
    """The amount to refund (``None`` = all that is left), or ``DevolucionNoPermitida``.

    Must be more than zero and at most ``saldo_a_devolver``.
    """
    saldo = saldo_a_devolver(pago)
    if monto is None:
        return saldo
    monto = Decimal(monto).quantize(CENTAVOS)
    if monto <= 0:
        raise DevolucionNoPermitida("El monto a devolver tiene que ser mayor que cero.")
    if monto > saldo:
        raise DevolucionNoPermitida(
            f"El monto a devolver no puede superar lo que queda por devolver ({_pesos(saldo)})."
        )
    return monto


def clave_devolucion(pago_id, devuelto_antes, monto):
    """Deterministic idempotency key of one refund attempt.

    A double submit (same amount over the same already-refunded amount)
    sends the same key, so Mercado Pago returns the same refund instead of
    making a second one. Max 64 characters (MP's limit).
    """
    return f"refund-{pago_id}-{devuelto_antes:.2f}-{monto:.2f}"[:64]


def _validar_devolucion(pago, monto, monto_devuelto_esperado):
    if monto_devuelto_esperado is not None and pago.monto_devuelto != monto_devuelto_esperado:
        raise DevolucionNoPermitida(MENSAJE_PAGO_CAMBIO)
    motivo = motivo_no_devolvible(pago)
    if motivo:
        raise DevolucionNoPermitida(motivo)
    return validar_monto_devolucion(pago, monto)


def devolver_pago(pago, actor, monto=None, monto_devuelto_esperado=None):
    """Refund ``pago`` through Mercado Pago (all that is left, or ``monto``).

    ``monto_devuelto_esperado`` is the ``monto_devuelto`` the professional
    saw on the page: if it changed meanwhile (an earlier submit already
    went through, or MP notified a refund), nothing is done
    (``DevolucionNoPermitida``). Three steps, so MP is never called while
    holding row locks:

    1. Under the locks (psychologist -> appointment -> payment): validate.
    2. Without locks: ``mp.reembolsar`` with ``clave_devolucion`` (a double
       submit gets the same refund back from MP, not a second one).
    3. Under the locks again: re-read the payment's ``monto_devuelto``:

       - already ``>= devuelto_antes + monto``: someone else (the other
         submit or the webhook) registered this refund; nothing is added
         (``DEVOLUCION_YA_REGISTRADA``). If it was not the panel (no manual
         event names this MP refund), an audit event without status change
         records that ``actor`` asked for it.
       - between ``devuelto_antes`` and that (another refund registered
         meanwhile, e.g. made from MP's site) or unchanged: this one is added
         on top and it moves to "devuelto" / "devuelto_parcial", with an
         event (origin "devolucion_manual", ``actor``).
       - anything else (it went down, or adding would exceed the amount):
         nothing is added, an audit event is saved, it is logged as an error
         and ``DEVOLUCION_SIN_CONFIRMAR`` is returned (MP's notification
         fixes it).

    The refund is made with the account that collected the payment
    (``cuenta_que_cobro``); its token is obtained (maybe refreshed, an HTTP
    call) before step 1, outside the locks. No such account, or one that
    cannot be used -> ``DevolucionNoPermitida`` with
    ``MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE``.

    Raises ``DevolucionNoPermitida`` (message for the user; also when the
    payment's status no longer allows the transition in step 3) and lets
    ``mp.ErrorMPTransitorio`` / ``mp.ErrorMPPermanente`` through; on any
    error nothing is saved. A refund MP did not approve (rejected) raises
    ``ErrorMPPermanente``; one still in process returns
    ``DEVOLUCION_EN_PROCESO`` without saving (the webhook applies it).
    """
    if not settings.MP_HABILITADO:
        raise DevolucionNoPermitida(MENSAJE_MP_DESHABILITADO_DEVOLUCION)

    # Sin locks: los motivos del pago primero (mensajes más útiles), después
    # la cuenta que cobró y su token (renovarlo puede llamar a MP).
    actual = Pago.objects.filter(pk=pago.pk).first()
    if actual is None:
        raise DevolucionNoPermitida(MENSAJE_PAGO_CAMBIO)
    _validar_devolucion(actual, monto, monto_devuelto_esperado)
    cuenta = cuenta_que_cobro(actual)
    if cuenta is None:
        raise DevolucionNoPermitida(MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE)
    try:
        access_token = cuentas.token_de(cuenta)
    except cuentas.CuentaNoUtilizable as exc:
        logger.warning(
            "No se puede devolver el pago %s: la cuenta de MP que lo cobró no se puede "
            "usar (%s).",
            pago.pk, exc.codigo,
        )
        raise DevolucionNoPermitida(MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE) from None

    with transaction.atomic():
        _turno, bloqueado = _bloquear_pago(pago)
        if bloqueado.mp_collector_id and bloqueado.mp_collector_id != cuenta.mp_user_id:
            # El collector se completó mientras tanto con otra cuenta.
            raise DevolucionNoPermitida(MENSAJE_PAGO_CAMBIO)
        monto = _validar_devolucion(bloqueado, monto, monto_devuelto_esperado)
        devuelto_antes = bloqueado.monto_devuelto
        payment_id = bloqueado.mp_payment_id
        # Sin monto = devolución total (lo que MP espera si nunca se devolvió nada).
        monto_mp = None if devuelto_antes == 0 and monto == bloqueado.monto else monto

    reembolso = mp.reembolsar(
        payment_id, monto_mp,
        clave_idempotencia=clave_devolucion(pago.pk, devuelto_antes, monto),
        access_token=access_token,
    )
    status = reembolso.get("status")
    if status in MP_REEMBOLSO_EN_PROCESO:
        logger.info(
            "Devolución del pago %s en proceso en MP (reembolso %s).", pago.pk, reembolso.get("id")
        )
        return ResultadoDevolucion(DEVOLUCION_EN_PROCESO, pago, monto)
    if status != MP_REEMBOLSO_APROBADO:
        logger.error(
            "MP no aprobó la devolución del pago %s (status %s).", pago.pk, str(status)[:20]
        )
        raise mp.ErrorMPPermanente("Mercado Pago no aprobó la devolución.")

    id_reembolso = str(reembolso.get("id") or "")[:20]
    with transaction.atomic():
        turno, bloqueado = _bloquear_pago(pago)
        actual = bloqueado.monto_devuelto
        if actual >= devuelto_antes + monto:
            # Lo guardado ya incluye esta devolución: la registró el otro
            # envío del mismo formulario o la notificación de MP.
            logger.info(
                "Devolución del pago %s ya registrada (reembolso %s): no se suma de nuevo.",
                pago.pk, id_reembolso,
            )
            if not _devolucion_registrada_por_el_panel(bloqueado, id_reembolso):
                # Ganó el webhook: queda constancia de quién la pidió.
                _auditar_pedido_devolucion(
                    bloqueado, actor, monto, id_reembolso, "Mercado Pago ya la había informado."
                )
            return ResultadoDevolucion(DEVOLUCION_YA_REGISTRADA, bloqueado, monto)
        if actual < devuelto_antes or actual + monto > bloqueado.monto:
            # Cambió de una forma que no cierra con lo que MP aceptó: no se
            # adivina el total; lo corrige la notificación de MP.
            logger.error(
                "Devolución del pago %s aceptada por MP (reembolso %s), pero el monto "
                "devuelto cambió de %s a %s: no se suma, se espera la notificación de MP.",
                pago.pk, id_reembolso, devuelto_antes, actual,
            )
            _auditar_pedido_devolucion(
                bloqueado, actor, monto, id_reembolso,
                "Mercado Pago la aceptó; falta su confirmación.",
            )
            return ResultadoDevolucion(DEVOLUCION_SIN_CONFIRMAR, bloqueado, monto)
        # ``actual`` puede ser mayor que ``devuelto_antes`` si mientras tanto
        # se registró OTRA devolución (p. ej. hecha desde el panel de MP): la
        # nuestra se suma encima.
        estado_antes = bloqueado.estado
        nuevo_monto = actual + monto
        total = nuevo_monto >= bloqueado.monto
        nuevo_estado = Pago.ESTADO_DEVUELTO if total else Pago.ESTADO_DEVUELTO_PARCIAL
        detalle = (
            f"Devolución {'total' if total else 'parcial'} de {_pesos(monto)} {bloqueado.moneda} "
            f"por Mercado Pago (reembolso {id_reembolso})."
        )
        try:
            cambiar_estado_pago(
                bloqueado, nuevo_estado, EventoPago.ORIGEN_DEVOLUCION_MANUAL,
                actor=actor, detalle=detalle, monto_devuelto=nuevo_monto,
            )
        except TransicionPagoInvalida as exc:
            logger.error(
                "Devolución del pago %s aceptada por MP (reembolso %s), pero el pago pasó "
                "a %s: no se registra (revisar).",
                pago.pk, id_reembolso, exc.estado_anterior,
            )
            raise DevolucionNoPermitida(MENSAJE_PAGO_CAMBIO) from exc
        turno_vigente = (
            estado_antes == Pago.ESTADO_APROBADO
            and turno.estado in ESTADOS_TURNO_VIGENTE
            and not turno.retencion_liberada
        )
    return ResultadoDevolucion(DEVOLUCION_REGISTRADA, bloqueado, monto, turno_vigente)


def _devolucion_registrada_por_el_panel(pago, id_reembolso):
    """Whether a panel refund event of ``pago`` already names this MP refund."""
    if not id_reembolso:
        return False
    return pago.eventos.filter(
        origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL,
        detalle__contains=f"(reembolso {id_reembolso})",
    ).exists()


def _auditar_pedido_devolucion(pago, actor, monto, id_reembolso, aclaracion):
    """Audit event (same status, ``actor``) of a refund asked from the panel.

    For when the refund is not added here (MP's notification registered it
    first, or it cannot be added): who asked for it is not lost.
    """
    cambiar_estado_pago(
        pago, pago.estado, EventoPago.ORIGEN_DEVOLUCION_MANUAL, actor=actor,
        detalle=(
            f"{PREFIJO_DEVOLUCION_PEDIDA}{_pesos(monto)} (reembolso {id_reembolso or '?'}). "
            f"{aclaracion}"
        ),
        # Un campo sin cambios para que quede el evento aunque el estado no cambie.
        detalle_estado=pago.detalle_estado,
    )


def marcar_devuelto_fuera_de_mp(pago, actor, detalle, monto_devuelto_esperado=None):
    """Mark an "a_devolver" payment as fully refunded outside MP (e.g. a transfer).

    Does not call Mercado Pago. ``detalle`` (how it was refunded) is
    required and goes into the audit event; ``monto_devuelto`` becomes the
    whole amount. Same staleness check as ``devolver_pago``.
    """
    detalle = (detalle or "").strip()
    if not detalle:
        raise DevolucionNoPermitida(MENSAJE_DETALLE_OBLIGATORIO)
    with transaction.atomic():
        _turno, bloqueado = _bloquear_pago(pago)
        if (
            monto_devuelto_esperado is not None
            and bloqueado.monto_devuelto != monto_devuelto_esperado
        ):
            raise DevolucionNoPermitida(MENSAJE_PAGO_CAMBIO)
        if bloqueado.estado != Pago.ESTADO_A_DEVOLVER:
            raise DevolucionNoPermitida(MENSAJE_SOLO_A_DEVOLVER)
        cambiar_estado_pago(
            bloqueado, Pago.ESTADO_DEVUELTO, EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            actor=actor, detalle=PREFIJO_DEVUELTO_FUERA_MP + detalle,
            monto_devuelto=bloqueado.monto,
        )
    return bloqueado


def marcar_revisado(pago, actor, detalle=""):
    """Close ``pago``'s review mark in the panel ("Marcar como revisado").

    Only when the payment has an open review mark (``panel.motivo_revision``:
    an open dispute, a partial chargeback or a chargeback over a refunded
    payment), checked under the locks; else ``RevisionNoPermitida``. Saves
    an event without status change (``DETALLE_REVISADO_POR_PROFESIONAL`` plus
    the optional ``detalle``, origin "devolucion_manual", ``actor``). A new
    dispute or chargeback after it opens the mark again. "a_devolver"
    payments are not reviewed: they are refunded or marked as refunded.
    """
    from .panel import motivo_revision, pago_anotado  # panel -> conciliacion -> services

    detalle = (detalle or "").strip()
    with transaction.atomic():
        _turno, bloqueado = _bloquear_pago(pago)
        anotado = pago_anotado(bloqueado.pk)
        if anotado is None or not motivo_revision(anotado):
            raise RevisionNoPermitida(MENSAJE_NADA_PARA_REVISAR)
        cambiar_estado_pago(
            bloqueado, bloqueado.estado, EventoPago.ORIGEN_DEVOLUCION_MANUAL, actor=actor,
            detalle=f"{DETALLE_REVISADO_POR_PROFESIONAL} {detalle}".strip(),
            # Un campo sin cambios para que quede el evento aunque el estado no cambie.
            detalle_estado=bloqueado.detalle_estado,
        )
    return bloqueado
