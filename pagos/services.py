"""Lógica de negocio de los cobros con Mercado Pago.

Orden de locks OBLIGATORIO (reserva, barrido de vencidos, cancelación del
paciente, ``turnos.services.confirmar_turno_pagado`` y el webhook): primero
el psicólogo, después el turno, después el pago, todo con
``select_for_update`` dentro de una misma transacción. ``cambiar_estado_pago``
solo bloquea el pago (el último de la cadena): quien además necesite el
psicólogo o el turno tiene que bloquearlos ANTES de llamarla.
"""

import logging

from django.db import transaction
from django.utils import timezone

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
    Pago.ESTADO_CANCELADO: frozenset({Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER}),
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
