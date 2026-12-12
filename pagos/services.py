"""Lógica de negocio de los cobros con Mercado Pago."""

import logging

from django.db import transaction
from django.utils import timezone

from .models import EventoPago, Pago

logger = logging.getLogger("pagos")

ESTADOS_PAGO = frozenset(estado for estado, _ in Pago.ESTADO_CHOICES)
# Campos que ``cambiar_estado_pago`` no deja tocar por ``**campos``.
CAMPOS_NO_EDITABLES = frozenset({"id", "turno", "psicologo", "estado", "creado_en"})


def cambiar_estado_pago(pago, nuevo_estado, origen, actor=None, detalle="", **campos):
    """Save a payment's new status (and extra fields) plus its audit event.

    Saves only ``estado``, ``actualizado_en`` and the given ``campos`` (e.g.
    ``mp_payment_id``, ``detalle_estado``, ``monto_devuelto``), and creates
    the ``EventoPago`` in the same transaction. Moving to "aprobado" sets
    ``aprobado_en`` if it was empty and not given. Does nothing (returns
    ``None``) when the status does not change and there are no ``campos``;
    otherwise returns the event. The log line carries only ids and states.

    Callers are expected to hold the payment's row lock when racing
    notifications can arrive (webhook vs. return URL).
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

    estado_anterior = pago.estado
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

    with transaction.atomic():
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
