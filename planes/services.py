"""Reglas de los planes Gratis y Pro.

- Gratis (default): comisión ``PLAN_GRATIS_COMISION_PORCENTAJE`` sobre los
  cobros a pacientes y hasta ``PLAN_GRATIS_MAX_PACIENTES`` pacientes en la
  cartera (``Psicologo.pacientes``).
- Pro: comisión ``PLAN_PRO_COMISION_PORCENTAJE`` y pacientes ilimitados.

Pasar de Pro a Gratis no quita pacientes: los conserva todos, pero no puede
agregar nuevos mientras tenga el máximo o más (puede quitar pacientes).

Este módulo no importa ``turnos.services`` ni ``pagos.services`` (ellos lo
importan a él). El límite de pacientes se chequea bajo el lock del
psicólogo que ya toman los servicios de turnos.
"""

from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import EventoSuscripcion, Suscripcion

PLAN_GRATIS = "gratis"
PLAN_PRO = "pro"

# Para el paciente (reserva online): nunca menciona planes.
MENSAJE_SIN_CUPO_PACIENTE = (
    "Este profesional no está tomando pacientes nuevos por el momento."
)


def mensaje_limite_pacientes():
    """Message for the professional when the Free plan's limit is reached."""
    maximo = settings.PLAN_GRATIS_MAX_PACIENTES
    return (
        f"El plan Gratis permite hasta {maximo} pacientes y ya llegaste a ese "
        "número. Para agregar un paciente nuevo pasate al plan Pro (pacientes "
        "ilimitados) o quitá de tu lista a pacientes con los que ya no trabajás."
    )


class LimitePacientesAlcanzado(Exception):
    """A new patient cannot join the roster: the plan's limit is reached.

    Without a message it carries the one for the professional
    (``mensaje_limite_pacientes``); public bookings raise it with
    ``MENSAJE_SIN_CUPO_PACIENTE``.
    """

    def __init__(self, mensaje=None):
        super().__init__(mensaje or mensaje_limite_pacientes())


def plan_de(psicologo):
    """``PLAN_PRO`` with an authorized subscription (free trial included), else ``PLAN_GRATIS``.

    Pending, paused or cancelled subscriptions are Free.
    """
    pro = Suscripcion.objects.filter(
        psicologo_id=psicologo.pk, estado=Suscripcion.ESTADO_AUTORIZADA
    ).exists()
    return PLAN_PRO if pro else PLAN_GRATIS


def es_pro(psicologo):
    return plan_de(psicologo) == PLAN_PRO


def comision_porcentaje_de(psicologo):
    """Psiquito's fee percentage (Decimal) for the psychologist's current plan."""
    if es_pro(psicologo):
        return Decimal(settings.PLAN_PRO_COMISION_PORCENTAJE)
    return Decimal(settings.PLAN_GRATIS_COMISION_PORCENTAJE)


def max_pacientes_de(psicologo):
    """Roster limit of the psychologist's plan; ``None`` = unlimited."""
    if es_pro(psicologo):
        return None
    return settings.PLAN_GRATIS_MAX_PACIENTES


def cantidad_pacientes(psicologo):
    """How many patients the roster has (what the limit counts)."""
    return psicologo.pacientes.count()


def puede_agregar_paciente(psicologo, paciente=None):
    """Whether ``paciente`` can be in the psychologist's roster.

    ``paciente=None`` means a new account (never in the roster). True if
    they are already in it (never counts as new) or the plan allows one
    more (Free: fewer than the maximum now). Call it under the
    psychologist's lock (``select_for_update``) right before adding.
    """
    if paciente is not None and psicologo.pacientes.filter(pk=paciente.pk).exists():
        return True
    maximo = max_pacientes_de(psicologo)
    return maximo is None or cantidad_pacientes(psicologo) < maximo


def exigir_cupo_paciente(psicologo, paciente=None, mensaje=None):
    """Raise ``LimitePacientesAlcanzado`` unless ``puede_agregar_paciente``."""
    if not puede_agregar_paciente(psicologo, paciente):
        raise LimitePacientesAlcanzado(mensaje)


def uso_prueba_gratis(psicologo):
    """Whether the psychologist already used their one free trial.

    Any subscription that was ever authorized (with or without trial: an
    authorized one either started the trial or was paid). A pending one
    with trial that was never authorized (abandoned checkout) does not use
    it up.
    """
    return Suscripcion.objects.filter(
        psicologo_id=psicologo.pk, autorizada_en__isnull=False
    ).exists()


def suscripcion_vigente_de(psicologo):
    """The pending, authorized or paused subscription, or ``None``."""
    return Suscripcion.objects.filter(
        psicologo_id=psicologo.pk, estado__in=Suscripcion.ESTADOS_VIGENTES
    ).first()


def cambiar_estado_suscripcion(suscripcion, estado_nuevo, origen, detalle="", ahora=None, **campos):
    """Set ``estado`` (and ``campos``), save and log an ``EventoSuscripcion``.

    Keeps ``autorizada_en`` (first authorization) and ``cancelada_en`` in
    sync. The event is logged only if the status changed or ``detalle`` is
    given. The caller locks the row if needed.
    """
    if estado_nuevo not in dict(Suscripcion.ESTADO_CHOICES):
        raise ValueError(f"Estado de suscripción desconocido: {estado_nuevo!r}.")
    if origen not in dict(EventoSuscripcion.ORIGEN_CHOICES):
        raise ValueError(f"Origen de evento desconocido: {origen!r}.")
    ahora = ahora or timezone.now()
    anterior = suscripcion.estado
    suscripcion.estado = estado_nuevo
    for nombre, valor in campos.items():
        setattr(suscripcion, nombre, valor)
    if estado_nuevo == Suscripcion.ESTADO_AUTORIZADA and suscripcion.autorizada_en is None:
        suscripcion.autorizada_en = ahora
    if estado_nuevo == Suscripcion.ESTADO_CANCELADA and suscripcion.cancelada_en is None:
        suscripcion.cancelada_en = ahora
    with transaction.atomic():
        suscripcion.save()
        if anterior != estado_nuevo or detalle:
            EventoSuscripcion.objects.create(
                suscripcion=suscripcion,
                estado_anterior=anterior,
                estado_nuevo=estado_nuevo,
                origen=origen,
                detalle=(detalle or "")[:200],
            )
    return suscripcion
