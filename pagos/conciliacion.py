"""Aplicar a la base el estado de un pago de Mercado Pago (webhook y rescate).

Un único servicio (``procesar_pago_mp``) para el webhook y para el comando
``reconciliar_pagos``. Reglas:

- NUNCA se confía en el cuerpo de la notificación: los datos vienen de
  consultar a MP (``mp.obtener_pago`` / ``mp.buscar_pagos``) con el token de
  la cuenta vinculada del profesional (marketplace), siempre SIN locks
  tomados. Después se toman los locks en el orden obligatorio (psicólogo ->
  turno -> pagos) y se decide todo con lo que hay en la base.
- El pago tiene que ser de esa cuenta (``collector_id``) y de un turno de
  ESE profesional; si no, se ignora (y se loguea solo con ids).
- El pago local se ubica por ``mp_payment_id``; si ninguno lo tiene, por
  ``external_reference`` (el uuid del turno) -> el pago principal del
  turno (``services.elegir_pago_principal``, el mismo de ``pago_del_turno``).
- Idempotente: una notificación repetida (o concurrente: los locks las
  serializan) no cambia de estado, no crea eventos ni manda otro mail.
- Una notificación con ``date_last_updated`` anterior a la última aplicada
  se descarta, pero solo si es del mismo pago de MP (o el pago local todavía
  no tiene ninguno). Con otro ``payment_id`` decide el estado: un pago con
  dinero (aprobado / en proceso) nunca pierde contra el rechazo o la
  cancelación de otro intento, aunque ese intento se haya actualizado
  después (dos pestañas). Entre dos intentos sin dinero, sí gana el más nuevo.
- Monto o moneda distintos de los del pago principal: el pago principal NO
  se toca (sigue "pendiente" y el paciente puede pagar bien dentro de la
  retención). Si el cobro de MP tiene dinero, se registra como un ``Pago``
  adicional del turno creado directamente "a_devolver"
  (``services.crear_pago_adicional``), se loguea como error y queda para
  devolver a mano. Si no tiene dinero (rechazado, cancelado...), se ignora.
  Nunca se aprueba un pago por otro monto. Si el cobro es de otra cuenta de
  MP que la que creó la preferencia del pago principal, no se registra (se
  ignora con un error en el log).
- Aprobado pero el turno ya no se puede confirmar (retención vencida con el
  horario tomado, turno cancelado/liberado, u otro pago del mismo turno ya
  aprobado): el pago queda "a_devolver" (la devolución es manual, P5).
- "Cobrar para confirmar" (turno del profesional "pendiente" con
  ``Turno.cobro_para_confirmar``): aprobado -> el turno pasa a "confirmado"
  (``confirmar_turno_pagado``) con sus propios mails; cancelado en MP antes
  de que empiece el turno -> "cancelado" (se puede reintentar). No tiene
  retención: rechazado o vencido nunca libera el horario.
- Segundo pago con dinero para un turno cuyo pago ya tiene otro pago de MP
  aprobado / en proceso / devuelto (p. ej. pagó dos veces la misma
  preferencia en dos pestañas): se crea otro ``Pago`` del mismo turno para
  ese ``mp_payment_id``, así cada cobro de MP queda registrado y se puede
  devolver.

Privacidad: a la base y a los logs van solo ids, estados, montos y el
``status_detail`` de MP; nunca el payload.
"""

import logging
import uuid
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from turnos import notificaciones
from turnos.models import Psicologo, Turno
from turnos.services import (
    PAGO_TURNO_CONFIRMADO,
    PAGO_TURNO_YA_CONFIRMADO,
    confirmar_turno_pagado,
)

from . import cuentas, mp
from .models import CENTAVOS, CuentaMercadoPago, EventoPago, Pago
from .services import (
    cambiar_estado_pago,
    crear_pago_adicional,
    elegir_pago_principal,
    es_cobro_para_confirmar,
    inicio_del_turno,
    transicion_permitida,
)

logger = logging.getLogger("pagos")

# ``status`` de un pago de MP.
MP_APROBADO = "approved"
MP_EN_PROCESO = frozenset({"in_process", "pending", "authorized"})
MP_RECHAZADO = "rejected"
MP_CANCELADO = "cancelled"
MP_CONTRACARGO = "charged_back"
MP_DEVUELTOS = frozenset({"refunded", MP_CONTRACARGO})
MP_EN_MEDIACION = "in_mediation"
# Pagos de MP que tienen (o pueden llegar a tener) dinero acreditado.
MP_CON_DINERO = frozenset({MP_APROBADO, *MP_EN_PROCESO})

# Estados locales de un pago que ya tiene dinero de un pago de MP: si llega
# OTRO pago de MP con dinero para el mismo turno, va a un ``Pago`` nuevo.
ESTADOS_CON_DINERO = frozenset({
    Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER,
    Pago.ESTADO_DEVUELTO_PARCIAL, Pago.ESTADO_DEVUELTO,
})
# Estados locales con el pago ya acreditado (un "approved" repetido no cambia nada).
ESTADOS_ACREDITADOS = frozenset({
    Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER,
    Pago.ESTADO_DEVUELTO_PARCIAL, Pago.ESTADO_DEVUELTO,
})

ESTADOS_SIN_DINERO = frozenset({
    Pago.ESTADO_RECHAZADO, Pago.ESTADO_CANCELADO, Pago.ESTADO_VENCIDO,
})

# Resultados de ``procesar_pago_mp`` (para logs, el comando y los tests).
RESULTADO_CONFIRMADO = "confirmado"  # Pago aprobado y turno confirmado (con mail).
RESULTADO_ACTUALIZADO = "actualizado"  # Cambió el estado del pago.
RESULTADO_SIN_CAMBIOS = "sin_cambios"  # Ya estaba aplicado (repetida).
RESULTADO_A_DEVOLVER = "a_devolver"  # Aprobado, pero el turno no se pudo confirmar.
RESULTADO_VIEJO = "notificacion_vieja"  # date_last_updated anterior a la aplicada.
RESULTADO_MONTO_NO_COINCIDE = "monto_no_coincide"
RESULTADO_TRANSICION_INVALIDA = "transicion_invalida"
RESULTADO_SIN_PAGO = "sin_pago"  # No hay pago local para ese pago de MP.
RESULTADO_IGNORADO = "ignorado"  # Status desconocido u otro intento sin dinero.
# Notificaciones (``procesar_notificacion_pago``): ninguna cuenta vinculada
# entre los vendedores de la notificación, o MP no conoce el pago en ninguna.
RESULTADO_VENDEDOR_DESCONOCIDO = "vendedor_desconocido"
RESULTADO_PAGO_DESCONOCIDO = "pago_desconocido"

DETALLE_APROBADO = "Aprobado en Mercado Pago."
DETALLE_A_DEVOLVER = (
    "Aprobado en Mercado Pago, pero el turno ya no se pudo confirmar: devolver."
)
DETALLE_A_DEVOLVER_DUPLICADO = (
    "Aprobado en Mercado Pago, pero el turno ya estaba pagado con otro pago: devolver."
)
DETALLE_EN_PROCESO = "Mercado Pago está procesando el pago."
DETALLE_RECHAZADO = "Rechazado en Mercado Pago."
DETALLE_CANCELADO = "Cancelado en Mercado Pago."
DETALLE_DEVUELTO = "Devuelto en Mercado Pago."
DETALLE_DEVUELTO_PARCIAL = "Devuelto en parte en Mercado Pago."
DETALLE_CONTRACARGO = "Contracargo en Mercado Pago (desconocido por quien pagó)."
DETALLE_CONTRACARGO_PARCIAL = "Contracargo parcial en Mercado Pago (desconocido por quien pagó)."
DETALLE_CONTRACARGO_SOBRE_DEVUELTO = "Contracargo sobre un pago ya devuelto: revisar."
DETALLE_MEDIACION = "En disputa (mediación) en Mercado Pago."
DETALLE_MEDIACION_CERRADA = "Disputa (mediación) cerrada en Mercado Pago: el pago sigue acreditado."
DETALLE_SEGUNDO_PAGO = "Otro pago de Mercado Pago para el mismo turno."
DETALLE_MONTO_DISTINTO = "Monto o moneda distintos al esperado: revisar y devolver."
DETALLE_RECONCILIACION = " (reconciliación)"


def _texto_id(valor):
    """MP payment id as text (``None`` if missing or not numeric)."""
    texto = str(valor).strip() if valor is not None else ""
    if not texto.isdigit() or len(texto) > Pago._meta.get_field("mp_payment_id").max_length:
        return None
    return texto


def _decimal(valor):
    """``valor`` as a Decimal rounded to cents, or ``None``."""
    if valor is None or isinstance(valor, bool):
        return None
    try:
        return Decimal(str(valor)).quantize(CENTAVOS)
    except (InvalidOperation, ValueError):
        return None


def _fecha(valor):
    """An aware datetime from MP's ISO 8601 text, or ``None``."""
    if not isinstance(valor, str):
        return None
    try:
        fecha = parse_datetime(valor)
    except ValueError:
        return None
    if fecha is not None and timezone.is_naive(fecha):
        return None
    return fecha


def _monto_coincide(pago, datos):
    return (
        _decimal(datos.get("transaction_amount")) == pago.monto
        and datos.get("currency_id") == pago.moneda
    )


def _uuid_turno(external_reference):
    try:
        return uuid.UUID(str(external_reference))
    except (TypeError, ValueError, AttributeError):
        return None


def _turno_de(payment_id, external_reference):
    """``(turno_id, psicologo_id)`` of an MP payment (read-only, no locks), or ``None``."""
    fila = (
        Pago.objects.filter(mp_payment_id=payment_id)
        .values_list("turno_id", "turno__psicologo_id")
        .first()
    )
    if fila is not None:
        return fila
    uuid_turno = _uuid_turno(external_reference)
    if uuid_turno is None:
        return None
    return Turno.objects.filter(uuid=uuid_turno).values_list("pk", "psicologo_id").first()


# Largo máximo de un user id de MP (``CuentaMercadoPago.mp_user_id``).
MAX_USER_ID = CuentaMercadoPago._meta.get_field("mp_user_id").max_length


def _user_id(valor):
    """An MP user id as text (digits only), or ``None``."""
    if valor is None or isinstance(valor, bool):
        return None
    texto = str(valor).strip()
    if not texto.isdigit() or not texto.isascii() or len(texto) > MAX_USER_ID:
        return None
    return texto


def vendedores_candidatos(*valores):
    """Valid MP user ids among ``valores``, in order and without duplicates."""
    candidatos = []
    for valor in valores:
        user_id = _user_id(valor)
        if user_id is not None and user_id not in candidatos:
            candidatos.append(user_id)
    return candidatos


def procesar_notificacion_pago(payment_id, vendedores, origen=EventoPago.ORIGEN_WEBHOOK):
    """Ask Mercado Pago for ``payment_id`` with each candidate seller's token and apply it.

    ``vendedores``: candidate MP user ids (``vendedores_candidatos``; from
    the notification, so only a hint). For each one that is a linked
    account, in order: its token (``cuentas.token_de``) -> ``mp.obtener_pago``
    -> ``procesar_pago_mp``. A 400/404 (MP does not know the payment in that
    account) tries the next one. So do an account that cannot be used
    (``cuentas.CuentaNoUtilizable``) and a 401/403 with its token (revoked
    or expired; checked with ``cuentas.verificar_desautorizacion``, which
    asks Mercado Pago and flags the account only if MP rejects the token
    there too, never because of the notification): the error is kept and
    the next candidate is tried. MP calls happen before (and outside) any
    transaction or lock.

    Returns ``RESULTADO_VENDEDOR_DESCONOCIDO`` (none is a linked account),
    ``RESULTADO_PAGO_DESCONOCIDO`` (no account knows the payment) or
    ``procesar_pago_mp``'s result. When no candidate had the payment and
    one of them failed, raises the first such error:
    ``cuentas.CuentaNoUtilizable`` or the 401/403 ``mp.ErrorMPPermanente``
    (the webhook answers 500 so MP retries; ``reconciliar_pagos`` rescues
    it after the account is linked again). ``mp.ErrorMPTransitorio`` and
    other ``mp.ErrorMPPermanente`` are raised right away.
    """
    por_user_id = {
        cuenta.mp_user_id: cuenta
        for cuenta in CuentaMercadoPago.objects.filter(mp_user_id__in=list(vendedores))
    }
    candidatas = [por_user_id[user_id] for user_id in vendedores if user_id in por_user_id]
    if not candidatas:
        return RESULTADO_VENDEDOR_DESCONOCIDO
    error = None
    for cuenta in candidatas:
        try:
            access_token = cuentas.token_de(cuenta)
        except cuentas.CuentaNoUtilizable as exc:
            logger.warning(
                "No se puede consultar el pago %s de MP: la cuenta de MP %s no se puede "
                "usar (%s).",
                payment_id, cuenta.pk, exc.codigo,
            )
            error = error or exc
            continue
        try:
            datos = mp.obtener_pago(payment_id, access_token=access_token)
        except mp.ErrorMPPermanente as exc:
            if exc.status in (400, 404):
                continue
            if exc.status in (401, 403):
                logger.warning(
                    "Mercado Pago rechazó el token de la cuenta de MP %s (%s) al consultar "
                    "el pago %s: se prueba con la siguiente.",
                    cuenta.pk, exc.status, payment_id,
                )
                _verificar_token_rechazado(cuenta)
                error = error or exc
                continue
            raise
        return procesar_pago_mp(datos, cuenta, origen)
    if error is not None:
        raise error
    return RESULTADO_PAGO_DESCONOCIDO


def _verificar_token_rechazado(cuenta):
    """After a 401/403 with ``cuenta``'s token: flag it if MP confirms (never raises).

    ``cuentas.verificar_desautorizacion`` asks Mercado Pago again
    (``mp.token_sigue_valido``) and flags the account (one email) only if MP
    rejects the token there too. The flag is saved in the database; the
    caller's ``cuenta`` object is not updated (it moves on to the next
    candidate account and does not use it again).
    """
    try:
        cuentas.verificar_desautorizacion(cuenta.mp_user_id)
    except mp.ErrorMP as exc:
        logger.warning(
            "No se pudo verificar la cuenta de MP %s (%s).", cuenta.pk, type(exc).__name__
        )


def procesar_pago_mp(datos, cuenta, origen=EventoPago.ORIGEN_WEBHOOK, ahora=None):
    """Apply a payment as Mercado Pago reports it (``mp.CAMPOS_PAGO``).

    ``datos`` must come from asking Mercado Pago with ``cuenta``'s token
    (never from a notification body). The payment must belong to that
    account (``collector_id == cuenta.mp_user_id``) and to an appointment of
    ``cuenta``'s professional; otherwise ``RESULTADO_IGNORADO`` (logged with
    ids). The applied payment gets ``mp_collector_id`` if it had none.

    Must be called without row locks held and without pending MP calls
    inside: it opens its own transaction and takes the locks in the
    mandatory order (psychologist -> appointment -> payments). Returns one
    of the ``RESULTADO_*`` constants. Never raises for business cases (an
    unknown payment, a stale notification, a transition not allowed): they
    are logged with ids only and reported in the result, so the webhook
    answers 200 and Mercado Pago does not retry forever.

    After ``RESULTADO_CONFIRMADO`` the booking emails are queued
    (``transaction.on_commit``); a failure there is logged, never raised.
    """
    ahora = ahora or timezone.now()
    payment_id = _texto_id(datos.get("id"))
    if payment_id is None:
        logger.warning("Pago de Mercado Pago sin id válido: se ignora.")
        return RESULTADO_IGNORADO
    if _user_id(datos.get("collector_id")) != cuenta.mp_user_id:
        logger.error(
            "Pago %s de MP de otra cuenta que la consultada (cuenta de MP %s): se ignora.",
            payment_id, cuenta.pk,
        )
        return RESULTADO_IGNORADO
    turno = _turno_de(payment_id, datos.get("external_reference"))
    if turno is None:
        logger.warning(
            "Pago %s de Mercado Pago sin turno local (external_reference desconocido).",
            payment_id,
        )
        return RESULTADO_SIN_PAGO
    turno_id, psicologo_id = turno
    if psicologo_id != cuenta.psicologo_id:
        logger.error(
            "Pago %s de MP (cuenta de MP %s) para el turno %s de otro profesional: se ignora.",
            payment_id, cuenta.pk, turno_id,
        )
        return RESULTADO_IGNORADO

    with transaction.atomic():
        resultado, turno_confirmado = _aplicar(
            turno_id, payment_id, datos, cuenta.mp_user_id, origen, ahora
        )

    if turno_confirmado is not None:
        _avisar_turno_confirmado(turno_confirmado)
    return resultado


def _avisar_pago_sobre_turno_confirmado(turno, pago):
    """Queue the professional's email (after the commit); a failure is logged, never raised."""
    try:
        notificaciones.avisar_pago_sobre_turno_confirmado(turno, pago)
    except Exception as exc:  # noqa: BLE001 - un mail no rompe el webhook
        logger.error(
            "No se pudo programar el aviso del pago %s del turno %s ya confirmado (%s).",
            pago.pk, turno.pk, type(exc).__name__,
        )


def _avisar_turno_confirmado(turno):
    """Queue the booking emails; a failure is logged, never raised.

    A "cobrar para confirmar" appointment (booked by the professional) gets
    its own emails ("X pagó y confirmó su turno"), not the public booking ones.
    """
    try:
        if turno.cobro_para_confirmar:
            notificaciones.avisar_turno_pagado_para_confirmar(turno)
            return
        notificaciones.avisar_reserva_publica(
            turno,
            cuenta_nueva=not turno.paciente.has_usable_password(),
            pagado=True,
        )
    except Exception as exc:  # noqa: BLE001 - un mail no rompe el webhook
        logger.error(
            "No se pudo programar el aviso del turno %s confirmado por pago (%s).",
            turno.pk, type(exc).__name__,
        )


def _bloquear_turno_y_pagos(turno_id):
    """Lock psychologist -> appointment -> its payments; ``(turno, pagos)``.

    ``pagos`` newest first (the order ``elegir_pago_principal`` expects). ``turno`` is
    ``None`` if it no longer exists.
    """
    psicologo_id = (
        Turno.objects.filter(pk=turno_id).values_list("psicologo_id", flat=True).first()
    )
    if psicologo_id is None:
        return None, []
    Psicologo.objects.select_for_update().filter(pk=psicologo_id).first()
    turno = Turno.objects.select_for_update().filter(pk=turno_id).first()
    if turno is None:
        return None, []
    pagos = list(
        Pago.objects.select_for_update()
        .filter(turno_id=turno.pk)
        .order_by("-creado_en", "-pk")
    )
    return turno, pagos


def _elegir_pago(turno, principal, payment_id, status, collector, origen):
    """The local payment for an MP payment no local payment has yet, or ``None``.

    ``principal`` is the appointment's main payment (under the locks). It is
    reused unless it already has another MP payment with money; then a
    second MP payment with money gets an extra ``Pago`` (see the module
    docstring) and one without money is ignored.
    """
    if principal.mp_payment_id is None or principal.estado not in ESTADOS_CON_DINERO:
        return principal
    if status not in MP_CON_DINERO:
        # Otro intento sin dinero (rechazado, cancelado...) mientras el pago
        # del turno ya tiene uno con dinero: no cambia nada.
        logger.info(
            "Pago %s de MP (%s) ignorado: el pago %s ya tiene otro pago de MP.",
            payment_id, status, principal.pk,
        )
        return None
    nuevo = crear_pago_adicional(
        turno, principal.monto, principal.moneda, payment_id, Pago.ESTADO_PENDIENTE,
        origen, detalle=DETALLE_SEGUNDO_PAGO, mp_preference_id=principal.mp_preference_id,
        mp_collector_id=collector,
    )
    logger.warning(
        "Segundo pago de MP (%s) para el turno %s: se registra como pago %s.",
        payment_id, turno.pk, nuevo.pk,
    )
    return nuevo


def _es_vieja(pago, payment_id, status, fecha_mp):
    """Whether this MP data is older than what ``pago`` already has applied.

    Only compared for the same MP payment (or a local payment without one):
    for another ``payment_id`` the status decides (a payment with money
    always wins over another attempt's rejection or cancellation), except
    between two attempts without money, where the newest one wins.
    """
    if (
        fecha_mp is None
        or pago.mp_fecha_ultima_actualizacion is None
        or fecha_mp >= pago.mp_fecha_ultima_actualizacion
    ):
        return False
    if pago.mp_payment_id is None or pago.mp_payment_id == payment_id:
        return True
    return status not in MP_CON_DINERO and pago.estado in ESTADOS_SIN_DINERO


def _aplicar(turno_id, payment_id, datos, collector, origen, ahora):
    """Body of ``procesar_pago_mp`` (inside its transaction): ``(resultado, turno)``.

    ``collector``: the MP user id of the account that collected the payment
    (already checked against ``datos``).

    ``turno`` is not ``None`` only when the appointment was just confirmed
    (the caller sends the emails).
    """
    turno, pagos = _bloquear_turno_y_pagos(turno_id)
    if turno is None:
        return RESULTADO_SIN_PAGO, None
    status = datos.get("status")
    pago = next((pago for pago in pagos if pago.mp_payment_id == payment_id), None)
    if pago is None:
        if Pago.objects.filter(mp_payment_id=payment_id).exists():
            # Lo tiene un pago de otro turno: external_reference no coincide.
            logger.error(
                "Pago %s de Mercado Pago asociado a otro turno: se ignora (revisar).",
                payment_id,
            )
            return RESULTADO_IGNORADO, None
        principal = elegir_pago_principal(pagos)
        if principal is None:
            logger.warning(
                "El turno %s no tiene pagos: se ignora el pago %s de MP.", turno.pk, payment_id
            )
            return RESULTADO_IGNORADO, None
        # El monto se valida ANTES de crear o tocar cualquier pago.
        if not _monto_coincide(principal, datos):
            return _registrar_monto_distinto(
                turno, principal, payment_id, datos, collector, origen
            ), None
        pago = _elegir_pago(turno, principal, payment_id, status, collector, origen)
        if pago is None:
            return RESULTADO_IGNORADO, None
    elif not _monto_coincide(pago, datos):
        # El mismo pago de MP con otro monto que el registrado: no debería
        # pasar (MP no cambia el monto de un pago). No se toca nada.
        logger.error(
            "Pago %s: el pago %s de MP ahora informa otro monto o moneda; no se aplica (revisar).",
            pago.pk, payment_id,
        )
        return RESULTADO_MONTO_NO_COINCIDE, None

    if pago.mp_collector_id and pago.mp_collector_id != collector:
        # La preferencia de este pago se creó con otra cuenta de MP: no
        # debería pasar (cambiar de cuenta está bloqueado con pagos en curso).
        logger.error(
            "Pago %s: el pago %s de MP es de otra cuenta que la que creó la preferencia; "
            "no se aplica (revisar).",
            pago.pk, payment_id,
        )
        return RESULTADO_IGNORADO, None

    fecha_mp = _fecha(datos.get("date_last_updated"))
    if _es_vieja(pago, payment_id, status, fecha_mp):
        logger.info(
            "Notificación vieja del pago %s de MP (pago %s): se descarta.", payment_id, pago.pk
        )
        return RESULTADO_VIEJO, None

    sufijo = DETALLE_RECONCILIACION if origen == EventoPago.ORIGEN_SISTEMA else ""
    campos = {
        "mp_payment_id": payment_id,
        "detalle_estado": str(datos.get("status_detail") or "")[:100],
    }
    if fecha_mp is not None:
        campos["mp_fecha_ultima_actualizacion"] = fecha_mp
    if not pago.mp_collector_id:
        campos["mp_collector_id"] = collector
    reembolsado = _decimal(datos.get("transaction_amount_refunded")) or Decimal("0")

    if status == MP_APROBADO:
        if pago.estado in ESTADOS_ACREDITADOS:
            if mediacion_abierta(pago):
                # Volvió a "approved" después de una disputa: se cerró a favor
                # del vendedor (si hubiera devolución, llega como tal).
                _cerrar_mediacion(pago, origen, sufijo)
            if reembolsado > 0 and pago.estado != Pago.ESTADO_DEVUELTO:
                # Una devolución parcial deja el pago "approved" en MP.
                return _devolver(pago, datos, reembolsado, campos, origen, sufijo), None
            return _actualizar_sin_evento(pago, campos), None
        return _aprobar(turno, pago, datos, campos, origen, sufijo, ahora)

    if status in MP_EN_PROCESO:
        return _cambiar(pago, Pago.ESTADO_EN_PROCESO, origen, DETALLE_EN_PROCESO + sufijo, campos), None

    if status == MP_RECHAZADO:
        return _cambiar(pago, Pago.ESTADO_RECHAZADO, origen, DETALLE_RECHAZADO + sufijo, campos), None

    if status == MP_CANCELADO:
        retencion_vigente = (
            turno.estado == Turno.ESTADO_PENDIENTE_PAGO
            and turno.retenido_hasta is not None
            and turno.retenido_hasta > ahora
        )
        # "Cobrar para confirmar": sin retención; se puede reintentar hasta
        # que empiece el turno.
        cobro_vigente = es_cobro_para_confirmar(turno) and inicio_del_turno(turno) > ahora
        nuevo = (
            Pago.ESTADO_CANCELADO if retencion_vigente or cobro_vigente else Pago.ESTADO_VENCIDO
        )
        return _cambiar(pago, nuevo, origen, DETALLE_CANCELADO + sufijo, campos), None

    if status in MP_DEVUELTOS:
        if reembolsado <= 0:
            # "refunded" es devolución total, y un contracargo se lleva todo
            # el pago aunque MP no informe el monto devuelto.
            reembolsado = pago.monto
        if reembolsado > 0 and pago.estado in (Pago.ESTADO_PENDIENTE, Pago.ESTADO_EN_PROCESO):
            # Plata devuelta de un pago que acá nunca se vio acreditado: no
            # se aplica, pero alguien tiene que mirarlo.
            logger.error(
                "Pago %s en %s: MP informa %s (pago %s de MP); no se aplica, revisar.",
                pago.pk, pago.estado, status, payment_id,
            )
            return RESULTADO_TRANSICION_INVALIDA, None
        return _devolver(
            pago, datos, reembolsado, campos, origen, sufijo,
            contracargo=status == MP_CONTRACARGO,
        ), None

    if status == MP_EN_MEDIACION:
        return _registrar_mediacion(pago, campos, origen, sufijo), None

    logger.warning(
        "Pago %s de MP con status desconocido (%s): no se aplica.", payment_id, status
    )
    return RESULTADO_IGNORADO, None


def _actualizar_sin_evento(pago, campos):
    """Same status: save MP's fields that changed, without an audit event."""
    cambios = {
        nombre: valor for nombre, valor in campos.items() if getattr(pago, nombre) != valor
    }
    if cambios:
        Pago.objects.filter(pk=pago.pk).update(**cambios, actualizado_en=timezone.now())
    return RESULTADO_SIN_CAMBIOS


def _cambiar(pago, nuevo_estado, origen, detalle, campos):
    """Move ``pago`` to ``nuevo_estado`` if allowed (else log and skip)."""
    if pago.estado == nuevo_estado:
        return _actualizar_sin_evento(pago, campos)
    if not transicion_permitida(pago.estado, nuevo_estado):
        # Sin dinero de por medio (p. ej. un rechazo sobre un pago ya vencido)
        # no hace falta que alguien lo mire.
        nivel = logging.INFO if nuevo_estado in ESTADOS_SIN_DINERO else logging.WARNING
        logger.log(
            nivel,
            "Pago %s: transición no permitida %s -> %s (pago %s de MP): no se aplica.",
            pago.pk, pago.estado, nuevo_estado, campos["mp_payment_id"],
        )
        return RESULTADO_TRANSICION_INVALIDA
    cambiar_estado_pago(pago, nuevo_estado, origen, detalle=detalle, **campos)
    return RESULTADO_ACTUALIZADO


def _registrar_monto_distinto(turno, principal, payment_id, datos, collector, origen):
    """An MP payment for another amount or currency than ``principal``'s.

    ``principal`` is never touched. With money (approved / in process) the
    charge is saved as an extra payment of the appointment, created directly
    "a_devolver" with MP's amount and currency (what has to be refunded),
    and logged as an error. Without money it is only logged. A charge of
    another account than the one that created ``principal``'s preference
    (``principal.mp_collector_id`` set and different from ``collector``) is
    never mixed in: ignored and logged as an error (ids only).
    """
    if principal.mp_collector_id and principal.mp_collector_id != collector:
        logger.error(
            "Pago %s: el pago %s de MP (otro monto o moneda) es de otra cuenta que la que "
            "creó la preferencia; no se aplica (revisar).",
            principal.pk, payment_id,
        )
        return RESULTADO_IGNORADO
    status = datos.get("status")
    monto_mp = _decimal(datos.get("transaction_amount"))
    moneda_mp = str(datos.get("currency_id") or "")[:3]
    if status not in MP_CON_DINERO:
        logger.info(
            "Pago %s de MP (%s) con otro monto o moneda que el pago %s y sin dinero: se ignora.",
            payment_id, status, principal.pk,
        )
        return RESULTADO_IGNORADO
    campos = {
        "detalle_estado": str(datos.get("status_detail") or "")[:100],
        "mp_collector_id": collector,
    }
    fecha_mp = _fecha(datos.get("date_last_updated"))
    if fecha_mp is not None:
        campos["mp_fecha_ultima_actualizacion"] = fecha_mp
    fecha_aprobado = _fecha(datos.get("date_approved"))
    if status == MP_APROBADO and fecha_aprobado is not None:
        campos["aprobado_en"] = fecha_aprobado
    detalle = (
        f"{DETALLE_MONTO_DISTINTO} MP: {monto_mp} {moneda_mp}; "
        f"esperado: {principal.monto} {principal.moneda}."
    )
    try:
        nuevo = crear_pago_adicional(
            turno, monto_mp, moneda_mp, payment_id, Pago.ESTADO_A_DEVOLVER, origen,
            detalle=detalle, mp_preference_id=principal.mp_preference_id, **campos,
        )
    except ValidationError:
        # Monto o moneda que ni siquiera se pueden guardar.
        logger.error(
            "Pago %s de MP con monto o moneda inválidos para el turno %s: no se registra, revisar.",
            payment_id, turno.pk,
        )
        return RESULTADO_MONTO_NO_COINCIDE
    logger.error(
        "Pago %s de MP con otro monto o moneda que el pago %s: registrado como pago %s a devolver.",
        payment_id, principal.pk, nuevo.pk,
    )
    return RESULTADO_MONTO_NO_COINCIDE


def eventos_de_mediacion():
    """Events that open or close a dispute (for ``mediacion_abierta`` and the panel)."""
    return EventoPago.objects.filter(
        Q(detalle__startswith=DETALLE_MEDIACION)
        | Q(detalle__startswith=DETALLE_MEDIACION_CERRADA)
    )


def mediacion_abierta(pago):
    """Whether ``pago``'s last dispute event opened one (not closed since)."""
    ultimo = (
        eventos_de_mediacion()
        .filter(pago_id=pago.pk)
        .order_by("-creado_en", "-pk")
        .values_list("detalle", flat=True)
        .first()
    )
    return bool(ultimo) and ultimo.startswith(DETALLE_MEDIACION)


def _cerrar_mediacion(pago, origen, sufijo):
    """Audit event (same status) for a dispute that ended with the money kept."""
    cambiar_estado_pago(
        pago, pago.estado, origen, detalle=DETALLE_MEDIACION_CERRADA + sufijo,
        detalle_estado=pago.detalle_estado,
    )
    pago.refresh_from_db()


def _registrar_mediacion(pago, campos, origen, sufijo):
    """A dispute (mediation) in MP: an audit event, same status, once per dispute."""
    if mediacion_abierta(pago):
        return _actualizar_sin_evento(pago, campos)
    cambiar_estado_pago(pago, pago.estado, origen, detalle=DETALLE_MEDIACION + sufijo, **campos)
    logger.warning(
        "Pago %s: el pago %s de MP está en disputa (mediación).", pago.pk, campos["mp_payment_id"]
    )
    return RESULTADO_ACTUALIZADO


def _aprobar(turno, pago, datos, campos, origen, sufijo, ahora):
    """Approve ``pago`` and confirm its appointment, or leave it "a_devolver".

    The amount was already checked by ``_aplicar``.
    """
    if not transicion_permitida(pago.estado, Pago.ESTADO_APROBADO):
        return _cambiar(pago, Pago.ESTADO_APROBADO, origen, "", campos), None

    campos_aprobado = dict(campos)
    fecha_aprobado = _fecha(datos.get("date_approved"))
    if fecha_aprobado is not None and pago.aprobado_en is None:
        campos_aprobado["aprobado_en"] = fecha_aprobado

    otro_aprobado = (
        Pago.objects.filter(turno_id=turno.pk, estado=Pago.ESTADO_APROBADO)
        .exclude(pk=pago.pk)
        .exists()
    )
    if otro_aprobado:
        resultado_turno, detalle_devolver = None, DETALLE_A_DEVOLVER_DUPLICADO
    else:
        # Re-entra en los locks que ya tenemos (mismo orden); no llama a MP.
        resultado_turno, turno = confirmar_turno_pagado(turno, pago, ahora)
        detalle_devolver = DETALLE_A_DEVOLVER

    if resultado_turno in (PAGO_TURNO_CONFIRMADO, PAGO_TURNO_YA_CONFIRMADO):
        cambiar_estado_pago(
            pago, Pago.ESTADO_APROBADO, origen, detalle=DETALLE_APROBADO + sufijo,
            **campos_aprobado,
        )
        if resultado_turno == PAGO_TURNO_CONFIRMADO:
            return RESULTADO_CONFIRMADO, turno
        if not pago.es_adicional and turno is not None and turno.estado != Turno.ESTADO_PENDIENTE:
            # El turno ya estaba confirmado (p. ej. a mano, con el link de
            # pago todavía vivo): se avisa al profesional. Una sola vez: un
            # reintento del webhook no vuelve a pasar a "aprobado".
            logger.info(
                "Pago %s aprobado para el turno %s, que ya estaba confirmado: se avisa al "
                "profesional.",
                pago.pk, turno.pk,
            )
            _avisar_pago_sobre_turno_confirmado(turno, pago)
        return RESULTADO_ACTUALIZADO, None

    # El turno no se pudo confirmar: el dinero hay que devolverlo (a mano).
    if transicion_permitida(pago.estado, Pago.ESTADO_A_DEVOLVER):
        cambiar_estado_pago(
            pago, Pago.ESTADO_A_DEVOLVER, origen, detalle=detalle_devolver + sufijo,
            **campos_aprobado,
        )
    else:
        # Desde pendiente / en proceso / rechazado se pasa por "aprobado" (lo
        # que pasó en MP) y después a "a_devolver": dos eventos honestos.
        cambiar_estado_pago(
            pago, Pago.ESTADO_APROBADO, origen, detalle=DETALLE_APROBADO + sufijo,
            **campos_aprobado,
        )
        cambiar_estado_pago(
            pago, Pago.ESTADO_A_DEVOLVER, origen, detalle=detalle_devolver + sufijo
        )
    logger.warning(
        "Pago %s aprobado en MP (pago %s) pero el turno %s no se pudo confirmar: a devolver.",
        pago.pk, campos["mp_payment_id"], turno.pk if turno else None,
    )
    return RESULTADO_A_DEVOLVER, None


def _devolver(pago, datos, reembolsado, campos, origen, sufijo, contracargo=False):
    """Refund (full or partial) reported by MP: "devuelto" / "devuelto_parcial".

    ``contracargo``: a chargeback (the payer disputed it with the card
    issuer), told apart from a refund in the event's detail.

    ``reembolsado`` is MP's accumulated refunded amount. It never lowers the
    local ``monto_devuelto``: a refund already registered by hand
    (``services.devolver_pago``) or a late notification of an earlier
    partial refund only updates MP's fields, without another event. The
    exception is the first chargeback over a payment already refunded that
    way: it gets a review event (``_registrar_contracargo_sobre_devuelto``).
    """
    total = _decimal(datos.get("transaction_amount")) or pago.monto
    parcial = Decimal("0") < reembolsado < total
    nuevo = Pago.ESTADO_DEVUELTO_PARCIAL if parcial else Pago.ESTADO_DEVUELTO
    if contracargo:
        detalle = DETALLE_CONTRACARGO_PARCIAL if parcial else DETALLE_CONTRACARGO
    else:
        detalle = DETALLE_DEVUELTO_PARCIAL if parcial else DETALLE_DEVUELTO
    detalle += sufijo
    if reembolsado <= pago.monto_devuelto and pago.estado in (
        Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO_PARCIAL,
    ):
        if contracargo and not _tiene_contracargo(pago):
            return _registrar_contracargo_sobre_devuelto(pago, campos, origen, sufijo)
        return _actualizar_sin_evento(pago, campos)
    campos = {**campos, "monto_devuelto": reembolsado}
    if pago.estado == nuevo and pago.monto_devuelto != reembolsado:
        # Otra devolución parcial: mismo estado, pero cambió la plata.
        cambiar_estado_pago(pago, nuevo, origen, detalle=detalle, **campos)
        return RESULTADO_ACTUALIZADO
    return _cambiar(pago, nuevo, origen, detalle, campos)


def _tiene_contracargo(pago):
    """Whether ``pago`` already has a chargeback event (of any kind)."""
    return EventoPago.objects.filter(pago_id=pago.pk).filter(
        Q(detalle__startswith=DETALLE_CONTRACARGO)
        | Q(detalle__startswith=DETALLE_CONTRACARGO_PARCIAL)
        | Q(detalle__startswith=DETALLE_CONTRACARGO_SOBRE_DEVUELTO)
    ).exists()


def _registrar_contracargo_sobre_devuelto(pago, campos, origen, sufijo):
    """A chargeback over money already refunded here: flag it, once per payment.

    The payer may end up getting the money twice (the refund plus the
    chargeback). Event without status change (the panel lists it for review
    until the professional marks it as reviewed) and an error in the log.
    The caller checked there was no chargeback event yet.
    """
    cambiar_estado_pago(
        pago, pago.estado, origen, detalle=DETALLE_CONTRACARGO_SOBRE_DEVUELTO + sufijo, **campos
    )
    logger.error(
        "Pago %s: contracargo en MP (pago %s) sobre un pago ya devuelto (%s): revisar.",
        pago.pk, campos["mp_payment_id"], pago.estado,
    )
    return RESULTADO_ACTUALIZADO
