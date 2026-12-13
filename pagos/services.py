"""Lógica de negocio de los cobros con Mercado Pago.

Orden de locks OBLIGATORIO (reserva, barrido de vencidos, cancelación del
paciente, ``turnos.services.confirmar_turno_pagado`` y el webhook): primero
el psicólogo, después el turno, después el pago, todo con
``select_for_update`` dentro de una misma transacción. ``cambiar_estado_pago``
solo bloquea el pago (el último de la cadena): quien además necesite el
psicólogo o el turno tiene que bloquearlos ANTES de llamarla.
"""

import logging
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from turnos.models import Psicologo, Turno

from . import mp
from .models import EventoPago, Pago

logger = logging.getLogger("pagos")

ESTADOS_PAGO = frozenset(estado for estado, _ in Pago.ESTADO_CHOICES)
# Campos que ``cambiar_estado_pago`` no deja tocar por ``**campos``.
CAMPOS_NO_EDITABLES = frozenset({"id", "turno", "psicologo", "estado", "creado_en"})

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


def crear_pago(turno, monto, moneda):
    """Create the "pendiente" payment of ``turno`` (validated with ``full_clean``).

    The psychologist is always the appointment's one; amount and currency
    are fixed now (later changes to the configuration do not affect it).
    """
    pago = Pago(
        turno=turno,
        psicologo_id=turno.psicologo_id,
        monto=monto,
        moneda=moneda,
        estado=Pago.ESTADO_PENDIENTE,
    )
    pago.full_clean()
    pago.save()
    return pago


# Pagos "adicionales": un cobro de Mercado Pago del turno que no es su pago
# principal (un segundo pago de la misma reserva, o uno por otro monto o
# moneda). Se reconocen por el detalle del evento con el que se crean.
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
    is saved). Saves the payment and its creation event (same status before
    and after, ``detalle`` prefixed with ``PREFIJO_PAGO_ADICIONAL``: that is
    what ``pago_del_turno`` uses to tell it apart from the main payment).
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
    """Validate (``full_clean``) and save a ``ConfiguracionCobro``."""
    configuracion.full_clean()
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


def ids_pagos_adicionales(turno_id):
    """Ids of the extra payments of an appointment (``crear_pago_adicional``)."""
    return set(
        EventoPago.objects.filter(
            pago__turno_id=turno_id, detalle__startswith=PREFIJO_PAGO_ADICIONAL
        ).values_list("pago_id", flat=True)
    )


def elegir_pago_principal(pagos, ids_adicionales):
    """The main payment among ``pagos`` (newest first), or ``None``.

    Extra payments (``ids_adicionales``) are left out unless approved (an
    approved extra payment is the one that confirmed the appointment). Then
    by status: aprobado > en_proceso > pendiente / rechazado / cancelado /
    vencido > a_devolver / devuelto*; among equals, the newest. If every
    payment is an extra one (should not happen), all of them are considered.
    """
    candidatos = [
        pago for pago in pagos
        if pago.pk not in ids_adicionales or pago.estado == Pago.ESTADO_APROBADO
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
    return elegir_pago_principal(pagos, ids_pagos_adicionales(turno.pk))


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


def datos_preferencia(pago, turno=None):
    """Body of the Checkout Pro preference of ``pago`` (no personal data).

    One generic item ("Seña de turno" / "Pago de turno"), the appointment's
    ``uuid`` as ``external_reference``, back URLs to ``pagos:retorno``, an
    expiration equal to the hold's end, no payer and no clinical data.

    Deterministic for a given payment (nothing depends on the current time):
    retries reuse the idempotency key ``pref-<pago.pk>``, and Mercado Pago
    expects the same body for the same key.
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
        # El link de pago vence con la retención del horario.
        "expires": True,
        "expiration_date_from": _fecha_mp(pago.creado_en - MARGEN_INICIO_PREFERENCIA),
        "expiration_date_to": _fecha_mp(turno.retenido_hasta),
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
    if _site_url_es_https():
        # MP rechaza la preferencia si hay auto_return con back_urls http.
        datos["auto_return"] = "approved"
        # MP solo notifica a URLs https. "source_news=webhooks": que mande
        # solo notificaciones de tipo webhook (no las IPN viejas).
        datos["notification_url"] = (
            _url_absoluta("pagos:webhook") + "?source_news=webhooks"
        )
    else:
        # En local se usa un túnel https como SITE_URL para recibir los avisos.
        logger.warning(
            "SITE_URL no es https: la preferencia del pago %s va sin "
            "notification_url ni auto_return.",
            pago.pk,
        )
    return datos


def motivo_no_pagable(turno, pago, ahora=None):
    """Message for the user if ``pago`` cannot be started now, else ``None``.

    Payable: the appointment is "pendiente_pago" with its hold current, and
    the payment is "pendiente", "rechazado" or "cancelado" (a retry).
    """
    ahora = ahora or timezone.now()
    if pago.estado == Pago.ESTADO_APROBADO:
        return MENSAJE_PAGO_APROBADO
    if pago.estado == Pago.ESTADO_EN_PROCESO:
        return MENSAJE_PAGO_EN_PROCESO
    if turno.estado != Turno.ESTADO_PENDIENTE_PAGO:
        if turno.retencion_liberada:
            return MENSAJE_RESERVA_VENCIDA
        return MENSAJE_RESERVA_NO_PENDIENTE
    if turno.retenido_hasta is None or turno.retenido_hasta <= ahora:
        return MENSAJE_RESERVA_VENCIDA
    if pago.estado not in ESTADOS_PAGO_INICIABLES:
        return MENSAJE_PAGO_NO_DISPONIBLE
    return None


def _bloquear_pago(pago):
    """Lock psychologist -> appointment -> payment (the mandatory order).

    Must run inside a transaction; returns the fresh ``(turno, pago)``.
    """
    Psicologo.objects.select_for_update().filter(pk=pago.psicologo_id).first()
    turno = Turno.objects.select_for_update().get(pk=pago.turno_id)
    pago = Pago.objects.select_for_update().get(pk=pago.pk)
    return turno, pago


def _preferencia_reutilizable(pago):
    return bool(pago.mp_preference_id and pago.mp_init_point)


def iniciar_pago(pago, ahora=None):
    """Return the Checkout Pro link of ``pago``, creating the preference once.

    Raises ``PagoNoIniciable`` (message for the user) when the appointment
    or the payment is not payable (``motivo_no_pagable``), and lets
    ``mp.ErrorMP`` through when Mercado Pago fails (nothing is saved then:
    the status never changes here).

    Three steps, so Mercado Pago is never called while holding row locks:

    1. Under the locks (psychologist -> appointment -> payment): validate.
       If the payment already has a preference and link (the hold is still
       current, so the preference has not expired), reuse it.
    2. Without locks: create the preference (idempotency key
       ``pref-<pago.pk>``; the body is deterministic for the payment, so a
       retry sends the same key with the same body).
    3. Under the locks again: re-validate and save id and link, with an
       audit event (origin "sistema", same status).

    Accepted race: two requests may both pass step 1 and create two
    preferences for the same payment. It is harmless: the webhook validates
    the payment by ``external_reference`` (the appointment's uuid), not by
    preference, and the idempotency key makes MP return the same preference
    for the second call anyway. Only the first one to reach step 3 is saved.
    """
    with transaction.atomic():
        turno, pago_bloqueado = _bloquear_pago(pago)
        motivo = motivo_no_pagable(turno, pago_bloqueado, ahora)
        if motivo:
            raise PagoNoIniciable(motivo)
        if _preferencia_reutilizable(pago_bloqueado):
            return pago_bloqueado.mp_init_point
        datos = datos_preferencia(pago_bloqueado, turno)

    preference_id, init_point = mp.crear_preferencia(datos, f"pref-{pago.pk}")

    with transaction.atomic():
        turno, pago_bloqueado = _bloquear_pago(pago)
        # La retención pudo vencer (o el pago cambiar) mientras esperábamos a
        # MP: la preferencia nueva queda huérfana y vence sola.
        motivo = motivo_no_pagable(turno, pago_bloqueado)
        if motivo:
            raise PagoNoIniciable(motivo)
        if _preferencia_reutilizable(pago_bloqueado):
            # Otro request guardó la suya primero: usamos esa.
            return pago_bloqueado.mp_init_point
        cambiar_estado_pago(
            pago_bloqueado,
            pago_bloqueado.estado,
            EventoPago.ORIGEN_SISTEMA,
            detalle=DETALLE_PREFERENCIA_CREADA,
            mp_preference_id=preference_id,
            mp_init_point=init_point,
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
