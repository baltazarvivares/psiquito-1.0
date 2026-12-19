"""Reglas de los planes Gratis y Pro.

- Gratis (default): comisión ``PLAN_GRATIS_COMISION_PORCENTAJE`` sobre los
  cobros a pacientes y hasta ``PLAN_GRATIS_MAX_PACIENTES`` pacientes en la
  cartera (``Psicologo.pacientes``).
- Pro: comisión ``PLAN_PRO_COMISION_PORCENTAJE`` y pacientes ilimitados.
  Se es Pro con una suscripción autorizada en Mercado Pago o con un
  beneficio vigente que dio el administrador (``AjustePlan``: prueba
  extendida o Pro sin cargo, ``beneficio_vigente``). El administrador
  también puede fijar una comisión propia para un profesional, que pisa la
  del plan (``comision_porcentaje_de``).

Pasar de Pro a Gratis no quita pacientes: los conserva todos, pero no puede
agregar nuevos mientras tenga el máximo o más (puede quitar pacientes).

Este módulo no importa ``turnos.services`` ni ``pagos.services`` (ellos lo
importan a él): solo sus modelos. El límite de pacientes se chequea bajo el
lock del psicólogo que ya toman los servicios de turnos.

La suscripción Pro (Mercado Pago, cuenta de Psiquito) está en la segunda
mitad: ``iniciar_suscripcion``, ``sincronizar_suscripcion``,
``registrar_cobro``, ``cancelar_suscripcion`` y ``ajustar_montos``.
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.db.models import F, Prefetch, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from pagos.models import Pago
from turnos.models import AltaPaciente, Paciente, Psicologo, Turno

from . import mp
from .cotizacion import cotizacion_para_cobrar, cotizacion_vigente, precio_pro_ars
from .models import (
    HORAS_VENTANA_ALTAS_TOPE,
    AjustePlan,
    ConfiguracionAltas,
    EventoSuscripcion,
    Suscripcion,
)
from .notificaciones import (
    AVISO_COBRO_RECHAZADO,
    AVISO_PRO_ACTIVADO,
    AVISO_PRO_FINALIZADO,
    avisar_suscripcion,
    url_pantalla_planes,
)

logger = logging.getLogger("planes")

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


# Beneficios que da el administrador (``AjustePlan``).
BENEFICIO_PRUEBA = "prueba"
BENEFICIO_PRO = "pro"


@dataclass(frozen=True)
class Beneficio:
    """A current benefit: ``tipo`` (``BENEFICIO_*``) until ``hasta``."""

    tipo: str
    hasta: object  # datetime

    @property
    def es_prueba(self):
        return self.tipo == BENEFICIO_PRUEBA


def _ajuste_de(psicologo):
    """The psychologist's ``AjustePlan`` or ``None`` (one query, never cached)."""
    return AjustePlan.objects.filter(psicologo_id=psicologo.pk).first()


def _beneficio_del_ajuste(ajuste, ahora):
    """``Beneficio`` in force according to ``ajuste`` (no queries), or ``None``.

    Free Pro wins over an extended trial when both are in force (it is
    shown as Pro; when it ends, the trial is shown if still in force).
    """
    if ajuste is None:
        return None
    if ajuste.pro_regalado_hasta and ajuste.pro_regalado_hasta > ahora:
        return Beneficio(BENEFICIO_PRO, ajuste.pro_regalado_hasta)
    if ajuste.prueba_extendida_hasta and ajuste.prueba_extendida_hasta > ahora:
        return Beneficio(BENEFICIO_PRUEBA, ajuste.prueba_extendida_hasta)
    return None


def beneficio_vigente(psicologo, ahora=None):
    """The administrator's benefit in force (``Beneficio``) or ``None`` (one query)."""
    return _beneficio_del_ajuste(_ajuste_de(psicologo), ahora or timezone.now())


def _tiene_suscripcion_autorizada(psicologo):
    return Suscripcion.objects.filter(
        psicologo_id=psicologo.pk, estado=Suscripcion.ESTADO_AUTORIZADA
    ).exists()


def plan_de(psicologo, ahora=None):
    """``PLAN_PRO`` with an authorized subscription (free trial included) or a benefit in force.

    Pending, paused or cancelled subscriptions are Free. The benefit
    (``beneficio_vigente``) is only looked up without an authorized
    subscription: at most two queries.
    """
    if _tiene_suscripcion_autorizada(psicologo) or beneficio_vigente(psicologo, ahora):
        return PLAN_PRO
    return PLAN_GRATIS


def es_pro(psicologo):
    return plan_de(psicologo) == PLAN_PRO


def _comision_del_plan(pro):
    if pro:
        return Decimal(settings.PLAN_PRO_COMISION_PORCENTAJE)
    return Decimal(settings.PLAN_GRATIS_COMISION_PORCENTAJE)


def comision_porcentaje_de(psicologo, ahora=None):
    """Psiquito's fee percentage (Decimal) for the psychologist right now.

    The administrator's fixed one (``AjustePlan.comision_porcentaje``) when
    set; otherwise the current plan's. At most two queries.
    """
    ajuste = _ajuste_de(psicologo)
    if ajuste is not None and ajuste.comision_porcentaje is not None:
        return Decimal(ajuste.comision_porcentaje)
    pro = _beneficio_del_ajuste(ajuste, ahora or timezone.now()) is not None or (
        _tiene_suscripcion_autorizada(psicologo)
    )
    return _comision_del_plan(pro)


def max_pacientes_de(psicologo):
    """Roster limit of the psychologist's plan; ``None`` = unlimited."""
    if es_pro(psicologo):
        return None
    return settings.PLAN_GRATIS_MAX_PACIENTES


def cantidad_pacientes(psicologo):
    """How many patients the roster has (``Psicologo.pacientes``)."""
    return psicologo.pacientes.count()


def _q_reserva_pagada_vigente(ahora):
    """Paid online bookings that still hold their slot (same rule as turnos).

    Mirrors ``turnos.services.q_pendiente_pago_vigente`` (not imported:
    ``turnos.services`` imports this module): "pendiente_pago" with its hold
    not expired yet, or with a payment Mercado Pago is processing or already
    approved.
    """
    return Q(estado=Turno.ESTADO_PENDIENTE_PAGO) & (
        Q(retenido_hasta__gt=ahora)
        | Q(pagos__estado__in=(Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO))
    )


def pacientes_que_cuentan(psicologo, excluir=None, ahora=None):
    """Patients that use up the plan's room (a ``Paciente`` queryset).

    The roster plus every patient outside it with a paid online booking
    still pending (``_q_reserva_pagada_vigente``): that patient joins the
    roster when the payment is approved, which is never blocked
    (``turnos.services.confirmar_turno_pagado``), so their place is
    reserved from the moment the booking is made. ``excluir`` (the patient
    trying to book now) is left out: a second booking of the same patient
    does not count them twice.
    """
    ahora = ahora or timezone.now()
    en_cartera = Psicologo.pacientes.through.objects.filter(
        psicologo_id=psicologo.pk
    ).values("paciente_id")
    con_reserva_pagada = (
        Turno.objects.filter(psicologo_id=psicologo.pk, paciente__isnull=False)
        .filter(_q_reserva_pagada_vigente(ahora))
        .values("paciente_id")
    )
    pacientes = Paciente.objects.filter(
        Q(pk__in=en_cartera) | Q(pk__in=con_reserva_pagada)
    )
    if excluir is not None:
        pacientes = pacientes.exclude(pk=excluir.pk)
    return pacientes


def puede_agregar_paciente(psicologo, paciente=None, ahora=None):
    """Whether ``paciente`` can be in the psychologist's roster.

    ``paciente=None`` means a new account (never in the roster). True if
    they are already in it (never counts as new) or the plan allows one
    more: Free needs fewer than the maximum in ``pacientes_que_cuentan``
    (the roster plus the places held by pending paid bookings of other
    patients). Call it under the psychologist's lock
    (``select_for_update``) right before adding or holding.
    """
    if paciente is not None and psicologo.pacientes.filter(pk=paciente.pk).exists():
        return True
    maximo = max_pacientes_de(psicologo)
    if maximo is None:
        return True
    return pacientes_que_cuentan(psicologo, excluir=paciente, ahora=ahora).count() < maximo


def exigir_cupo_paciente(psicologo, paciente=None, mensaje=None):
    """Raise ``LimitePacientesAlcanzado`` unless ``puede_agregar_paciente``."""
    if not puede_agregar_paciente(psicologo, paciente):
        raise LimitePacientesAlcanzado(mensaje)


# ---------------------------------------------------------------------------
# Límite de altas de pacientes nuevos ("Agregar paciente"), con o sin plan:
# a lo sumo ``maximo`` en una ventana móvil de ``horas`` horas. Lo global está
# en ``ConfiguracionAltas`` (panel del administrador) y cada profesional puede
# tener su máximo propio (``AjustePlan.max_altas_pacientes``). Cada alta queda
# en ``turnos.AltaPaciente``; cuentan aunque después se quite al paciente.
# ---------------------------------------------------------------------------


class LimiteAltasAlcanzado(Exception):
    """The professional reached the maximum of new patients in the window."""


@dataclass(frozen=True)
class LimiteAltas:
    """The limit that applies to a professional: ``maximo`` every ``horas`` hours."""

    maximo: int
    horas: int
    # True: el máximo es el propio del profesional (no el global).
    propio: bool = False

    @property
    def ventana(self):
        return timedelta(hours=self.horas)


def configuracion_altas():
    """The global ``ConfiguracionAltas`` (an unsaved one with the defaults if none)."""
    return ConfiguracionAltas.objects.filter(pk=ConfiguracionAltas.PK_UNICA).first() or (
        ConfiguracionAltas(pk=ConfiguracionAltas.PK_UNICA)
    )


def limite_altas_de(psicologo):
    """``LimiteAltas`` of the professional: their own maximum or the global one."""
    configuracion = configuracion_altas()
    propio = (
        AjustePlan.objects.filter(psicologo_id=psicologo.pk)
        .values_list("max_altas_pacientes", flat=True)
        .first()
    )
    if propio is not None:
        return LimiteAltas(propio, configuracion.horas_ventana, propio=True)
    return LimiteAltas(configuracion.max_altas, configuracion.horas_ventana)


def altas_en_ventana(psicologo, limite=None, ahora=None):
    """How many new patients the professional added inside the current window."""
    limite = limite or limite_altas_de(psicologo)
    ahora = ahora or timezone.now()
    return AltaPaciente.objects.filter(
        psicologo_id=psicologo.pk, creada_en__gt=ahora - limite.ventana
    ).count()


def texto_espera(espera):
    """``timedelta`` -> "en 5 horas" / "en 1 hora" / "en menos de una hora" (rounded up)."""
    if espera < timedelta(hours=1):
        return "en menos de una hora"
    horas = math.ceil(espera / timedelta(hours=1))
    return f"en {horas} {'hora' if horas == 1 else 'horas'}"


def mensaje_limite_altas(limite, libre_en, ahora, correccion=False):
    """Message for the professional: the maximum and when they can add again.

    ``correccion``: for "Corregir el mail" (it invites another address, so
    it counts as a new patient).
    """
    horas = f"{limite.horas} {'hora' if limite.horas == 1 else 'horas'}"
    espera = texto_espera(libre_en - ahora)
    if correccion:
        return (
            f"Llegaste al máximo de {limite.maximo} pacientes nuevos en {horas} "
            f"(corregir un mail cuenta como un paciente nuevo). Vas a poder "
            f"corregirlo {espera}."
        )
    return (
        f"Llegaste al máximo de {limite.maximo} pacientes nuevos en {horas}. "
        f"Vas a poder agregar más {espera}."
    )


def bloqueo_limite_altas(psicologo, ahora=None, correccion=False):
    """``None`` if the professional can add one more patient now, else the message.

    The time left is when enough of the altas inside the window leave it to
    get back under the maximum (with as many altas as the maximum, when the
    oldest one leaves; more if the administrator lowered it).
    """
    ahora = ahora or timezone.now()
    limite = limite_altas_de(psicologo)
    en_ventana = list(
        AltaPaciente.objects.filter(
            psicologo_id=psicologo.pk, creada_en__gt=ahora - limite.ventana
        )
        .order_by("creada_en")
        .values_list("creada_en", flat=True)
    )
    if len(en_ventana) < limite.maximo:
        return None
    # Tienen que salir de la ventana len - maximo + 1 altas (las más viejas).
    libre_en = en_ventana[len(en_ventana) - limite.maximo] + limite.ventana
    return mensaje_limite_altas(limite, libre_en, ahora, correccion)


def exigir_limite_altas(psicologo, ahora=None, correccion=False):
    """Raise ``LimiteAltasAlcanzado`` if the professional cannot add one more now.

    Call it under the psychologist's lock (``select_for_update``) right
    before creating the account, together with ``exigir_cupo_paciente``, and
    log the alta with ``registrar_alta`` in the same transaction.
    """
    mensaje = bloqueo_limite_altas(psicologo, ahora, correccion)
    if mensaje is not None:
        raise LimiteAltasAlcanzado(mensaje)


def registrar_alta(psicologo, ahora=None):
    """Log one alta of the professional and delete their entries outside any window."""
    ahora = ahora or timezone.now()
    AltaPaciente.objects.filter(
        psicologo_id=psicologo.pk,
        creada_en__lte=ahora - timedelta(hours=HORAS_VENTANA_ALTAS_TOPE),
    ).delete()
    return AltaPaciente.objects.create(psicologo_id=psicologo.pk, creada_en=ahora)


def uso_prueba_gratis(psicologo):
    """Whether the psychologist already used their one free trial.

    Any subscription that was ever authorized (with or without trial: an
    authorized one either started the trial or was paid): ``autorizada_en``
    set (``sincronizar_suscripcion`` and ``cancelar_suscripcion`` also set it
    when it ends up cancelled or paused after MP authorized it) or any
    monthly charge recorded (it was authorized even if that status change
    was never seen here). A pending one with trial that was never
    authorized (abandoned checkout) does not use it up.
    """
    return Suscripcion.objects.filter(
        Q(autorizada_en__isnull=False)
        | Q(ultimo_cobro_en__isnull=False)
        | ~Q(ultimo_cobro_estado=""),
        psicologo_id=psicologo.pk,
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


# --- Suscripción Pro con Mercado Pago (cuenta de Psiquito) ---
#
# El flujo: ``iniciar_suscripcion`` crea la Suscripcion local "pendiente" y
# el preapproval en MP (sin plan asociado), y el profesional autoriza en el
# ``init_point``. Desde ahí el estado lo dice MP: el webhook
# (``subscription_preapproval``) llama a ``sincronizar_suscripcion``, que
# siempre relee el preapproval con GET (nunca se confía en el body). Los
# cobros mensuales (``subscription_authorized_payment``) se registran con
# ``registrar_cobro``. ``ajustar_montos`` (comando ``ajustar_suscripciones``,
# diario) actualiza el monto en pesos antes de cada cobro y re-sincroniza
# las que no tuvieron novedades (red de seguridad si se perdió un webhook).

MENSAJE_YA_ES_PRO = "Ya tenés el plan Pro."
MENSAJE_SIN_COTIZACION = (
    "No pudimos obtener la cotización del dólar para calcular el precio del plan Pro "
    "en pesos. Probá de nuevo más tarde."
)
MENSAJE_PLANES_DESHABILITADOS = "La suscripción al plan Pro todavía no está disponible."
MENSAJE_MP_NO_RESPONDE = "Mercado Pago no responde. Probá de nuevo en unos minutos."
MENSAJE_MP_ERROR = (
    "No pudimos iniciar la suscripción con Mercado Pago. Probá de nuevo más tarde."
)
MENSAJE_EN_CURSO = (
    "Ya hay una suscripción en curso. Probá de nuevo en unos segundos."
)
MENSAJE_SIN_SUSCRIPCION = "No tenés una suscripción al plan Pro para cancelar."
MENSAJE_CANCELAR_MP_ERROR = (
    "No pudimos cancelar la suscripción en Mercado Pago. Probá de nuevo en unos minutos."
)

# Un init_point pendiente se reutiliza si es más nuevo que esto y el monto
# no cambió (otro clic en "Pasarme a Pro" no crea otro preapproval).
VIGENCIA_INIT_POINT = timedelta(hours=24)
# Una pendiente sin preapproval todavía (el POST a MP está en curso) más
# nueva que esto bloquea otro pedido; más vieja, quedó colgada y se reemplaza.
CREACION_EN_CURSO = timedelta(minutes=2)
# ``ajustar_montos``: ajusta las que se cobran dentro de estos días...
DIAS_AJUSTE_ANTES_DEL_COBRO = 3
# ...y re-sincroniza las vigentes sin novedades desde hace esto.
SIN_NOVEDADES = timedelta(hours=24)
RAZON_SUSCRIPCION = "Psíquito Pro"
# Prueba gratis de Mercado Pago (``free_trial`` del preapproval), en meses.
# La leen también los términos (``texto_prueba_gratis``).
PRUEBA_GRATIS_MESES = 1
PREFIJO_REFERENCIA = "suscripcion-"

RESULTADO_ACTUALIZADA = "actualizada"
RESULTADO_SIN_CAMBIOS = "sin_cambios"
RESULTADO_VIEJA = "notificacion_vieja"
RESULTADO_DESCONOCIDA = "desconocida"


class SuscripcionNoIniciable(Exception):
    """The subscription could not be started (message for the professional)."""


class SuscripcionNoCancelable(Exception):
    """The subscription could not be cancelled (message for the professional)."""


def referencia_externa(suscripcion):
    """``external_reference`` of the preapproval: our subscription's id."""
    return f"{PREFIJO_REFERENCIA}{suscripcion.pk}"


def _pk_desde_referencia(referencia):
    if isinstance(referencia, str) and referencia.startswith(PREFIJO_REFERENCIA):
        numero = referencia[len(PREFIJO_REFERENCIA):]
        if numero.isdigit():
            return int(numero)
    return None


def _fecha_mp(valor):
    """An MP ISO datetime as an aware datetime, or ``None``."""
    if not isinstance(valor, str) or not valor.strip():
        return None
    try:
        fecha = parse_datetime(valor.strip())
    except ValueError:
        return None
    if fecha is not None and timezone.is_naive(fecha):
        fecha = timezone.make_aware(fecha, dt_timezone.utc)
    return fecha


def _monto_mp(valor):
    """MP amount as Decimal (2 decimals) or ``None`` if unusable."""
    if isinstance(valor, bool) or not isinstance(valor, (int, float, str)):
        return None
    try:
        monto = Decimal(str(valor))
    except InvalidOperation:
        return None
    if not monto.is_finite() or monto < 0:
        return None
    return monto.quantize(Decimal("0.01"))


def _cotizacion_para_cobrar(que_no_se_hace):
    """``cotizacion_para_cobrar()``, logging an error when there is none."""
    cotizacion = cotizacion_para_cobrar()
    if cotizacion is None:
        ultima = cotizacion_vigente()
        if ultima is None:
            logger.error("No hay cotización del dólar guardada: %s.", que_no_se_hace)
        else:
            logger.error(
                "La última cotización del dólar es del %s (más de %s días): %s.",
                f"{ultima.fecha:%d/%m/%Y}", settings.PLAN_COTIZACION_MAX_DIAS, que_no_se_hace,
            )
    return cotizacion


def _reutilizable(suscripcion, monto, ahora):
    return (
        suscripcion.estado == Suscripcion.ESTADO_PENDIENTE
        and bool(suscripcion.mp_init_point)
        and bool(suscripcion.mp_preapproval_id)
        and suscripcion.creada_en > ahora - VIGENCIA_INIT_POINT
        and suscripcion.monto_ars == monto
    )


def _vigente_al_dia(psicologo):
    """``(vigente, conocida_en_mp)``: the current subscription re-read from MP.

    A pending or paused one with a preapproval is re-synced with GET first
    (``sincronizar_suscripcion``): MP may have authorized or cancelled it
    and the webhook not have arrived yet. ``conocida_en_mp`` is False when
    MP does not know its preapproval (400/404): it must not be reused.
    Raises ``SuscripcionNoIniciable`` if MP cannot be asked.
    """
    vigente = suscripcion_vigente_de(psicologo)
    if (
        vigente is None
        or vigente.estado == Suscripcion.ESTADO_AUTORIZADA
        or not vigente.mp_preapproval_id
    ):
        return vigente, True
    try:
        resultado = sincronizar_suscripcion(
            vigente.mp_preapproval_id, origen=EventoSuscripcion.ORIGEN_SISTEMA
        )
    except mp.ErrorMPTransitorio:
        raise SuscripcionNoIniciable(MENSAJE_MP_NO_RESPONDE) from None
    except mp.ErrorMPPermanente:
        logger.error(
            "No se pudo consultar en Mercado Pago la suscripción %s antes de reemplazarla.",
            vigente.pk,
        )
        raise SuscripcionNoIniciable(MENSAJE_MP_ERROR) from None
    return suscripcion_vigente_de(psicologo), resultado != RESULTADO_DESCONOCIDA


def _resincronizar_antes_de_cancelar(suscripcion, origen):
    """``(suscripcion, conocida_en_mp)`` re-read from MP right before a cancel PUT.

    ``sincronizar_suscripcion`` applies whatever MP says (an authorization
    the webhook did not bring yet becomes Pro here and sets
    ``autorizada_en``). ``conocida_en_mp`` is False when MP answered 400/404.
    MP errors propagate.
    """
    resultado = sincronizar_suscripcion(suscripcion.mp_preapproval_id, origen=origen)
    return (
        Suscripcion.objects.get(pk=suscripcion.pk),
        resultado != RESULTADO_DESCONOCIDA,
    )


def _no_existe_en_mp(exc, conocida_en_mp):
    """Whether a cancel PUT error means MP has no such preapproval.

    404 always; 400 only when the GET right before also said MP does not
    know it (otherwise a 400 may be a real problem with a live one).
    """
    return exc.status == 404 or (exc.status == 400 and not conocida_en_mp)


def _cancelar_reemplazada(suscripcion, ahora):
    """Cancel a pending/paused one about to be replaced.

    - Pending: cancelled only here, never in MP (an abandoned checkout is
      harmless there). If the professional authorizes it later anyway,
      ``sincronizar_suscripcion`` cancels it in MP (a cancelled one never
      comes back) and marks its trial as used.
    - Paused (with a preapproval): re-read from MP right before the PUT
      (``_resincronizar_antes_de_cancelar``); if MP authorized it meanwhile
      it is Pro and nothing is replaced (``MENSAJE_YA_ES_PRO``). Otherwise
      cancelled in MP (404, or 400 when MP does not know it, are fine) and
      here. If MP cannot cancel it, nothing changes and nothing new is
      created on top.

    MP calls run outside any transaction (no row is locked while waiting
    for MP); then a short one cancels it here if it is still current.
    """
    if suscripcion.estado == Suscripcion.ESTADO_PAUSADA and suscripcion.mp_preapproval_id:
        try:
            suscripcion, conocida_en_mp = _resincronizar_antes_de_cancelar(
                suscripcion, EventoSuscripcion.ORIGEN_SISTEMA
            )
        except mp.ErrorMPTransitorio:
            raise SuscripcionNoIniciable(MENSAJE_MP_NO_RESPONDE) from None
        except mp.ErrorMPPermanente:
            raise SuscripcionNoIniciable(MENSAJE_MP_ERROR) from None
        if suscripcion.estado == Suscripcion.ESTADO_AUTORIZADA:
            raise SuscripcionNoIniciable(MENSAJE_YA_ES_PRO)
        if suscripcion.estado in Suscripcion.ESTADOS_VIGENTES:
            try:
                mp.cancelar_preapproval(suscripcion.mp_preapproval_id)
            except mp.ErrorMPTransitorio:
                raise SuscripcionNoIniciable(MENSAJE_MP_NO_RESPONDE) from None
            except mp.ErrorMPPermanente as exc:
                if not _no_existe_en_mp(exc, conocida_en_mp):
                    # Puede seguir viva en MP: no se crea otra encima.
                    raise SuscripcionNoIniciable(MENSAJE_MP_ERROR) from None
    with transaction.atomic():
        suscripcion = Suscripcion.objects.select_for_update().get(pk=suscripcion.pk)
        if suscripcion.estado in Suscripcion.ESTADOS_VIGENTES:
            cambiar_estado_suscripcion(
                suscripcion, Suscripcion.ESTADO_CANCELADA, EventoSuscripcion.ORIGEN_SISTEMA,
                detalle="Reemplazada por una suscripción nueva.", ahora=ahora,
            )


def texto_prueba_gratis():
    """``PRUEBA_GRATIS_MESES`` for the screens: ``"un mes"``, ``"2 meses"``."""
    if PRUEBA_GRATIS_MESES == 1:
        return "un mes"
    return f"{PRUEBA_GRATIS_MESES} meses"


def _datos_preapproval(suscripcion, psicologo):
    recurrencia = {
        "frequency": 1,
        "frequency_type": "months",
        "transaction_amount": mp.a_float_centavos(suscripcion.monto_ars),
        "currency_id": "ARS",
    }
    if suscripcion.con_prueba_gratis:
        recurrencia["free_trial"] = {"frequency": PRUEBA_GRATIS_MESES, "frequency_type": "months"}
    return {
        "reason": RAZON_SUSCRIPCION,
        "external_reference": referencia_externa(suscripcion),
        "payer_email": psicologo.email,
        "back_url": url_pantalla_planes(),
        "auto_recurring": recurrencia,
        "status": "pending",
    }


def _crear_pendiente_local(psicologo, cotizacion, monto):
    """Create the local "pendiente" subscription (short transaction).

    The partial unique constraint ``suscripcion_vigente_unica`` is the
    mutex: if another request already has a current one, the insert fails
    and the professional is asked to retry in a few seconds.
    """
    try:
        with transaction.atomic():
            return Suscripcion.objects.create(
                psicologo=psicologo,
                estado=Suscripcion.ESTADO_PENDIENTE,
                con_prueba_gratis=not uso_prueba_gratis(psicologo),
                monto_ars=monto,
                precio_usd=settings.PLAN_PRO_PRECIO_USD,
                cotizacion_usada=cotizacion.valor_venta,
            )
    except IntegrityError:
        raise SuscripcionNoIniciable(MENSAJE_EN_CURSO) from None


def _descartar_pendiente(suscripcion, ahora):
    """Drop the local pending subscription whose preapproval MP did not create.

    Deleted if nothing points to it yet; otherwise (a webhook already linked
    it, so it has events) cancelled here.
    """
    try:
        with transaction.atomic():
            borradas, _ = Suscripcion.objects.filter(
                pk=suscripcion.pk, mp_preapproval_id__isnull=True,
                estado=Suscripcion.ESTADO_PENDIENTE,
            ).delete()
    except ProtectedError:
        borradas = 0
    if borradas:
        return
    with transaction.atomic():
        suscripcion = Suscripcion.objects.select_for_update().get(pk=suscripcion.pk)
        if suscripcion.estado in Suscripcion.ESTADOS_VIGENTES:
            cambiar_estado_suscripcion(
                suscripcion, Suscripcion.ESTADO_CANCELADA, EventoSuscripcion.ORIGEN_SISTEMA,
                detalle="Mercado Pago no pudo crear la suscripción.", ahora=ahora,
            )


def _guardar_preapproval(suscripcion, creada, ahora):
    """Save the new preapproval's id and ``init_point`` (short transaction).

    A webhook may have linked it already by ``external_reference``
    (``_suscripcion_de_preapproval``): its status and id are kept.
    """
    with transaction.atomic():
        suscripcion = Suscripcion.objects.select_for_update().get(pk=suscripcion.pk)
        campos = {"mp_init_point": str(creada["init_point"])[:500]}
        if not suscripcion.mp_preapproval_id:
            campos["mp_preapproval_id"] = creada["id"]
        if suscripcion.mp_fecha_ultima_actualizacion is None:
            campos["mp_fecha_ultima_actualizacion"] = _fecha_mp(creada.get("last_modified"))
        cambiar_estado_suscripcion(
            suscripcion, suscripcion.estado, EventoSuscripcion.ORIGEN_USUARIO,
            detalle="Suscripción creada en Mercado Pago.", ahora=ahora, **campos,
        )
    return suscripcion


def iniciar_suscripcion(psicologo, ahora=None):
    """Start (or reuse) the psychologist's Pro subscription; return it.

    The caller redirects to its ``mp_init_point``. Raises
    ``SuscripcionNoIniciable`` (message for the professional) when: Pro is
    disabled (``MP_HABILITADO`` off), they already have an authorized one,
    there is no recent dollar quote (``cotizacion_para_cobrar``, logged as
    an error), another request is creating one right now, or Mercado Pago
    fails.

    No lock is held while talking to MP. Steps:

    1. The current one is re-read from MP (``_vigente_al_dia``): if MP says
       it is authorized, it is Pro here too ("Ya tenés el plan Pro", no new
       trial). A pending one with a reusable ``init_point``
       (``_reutilizable``: less than 24 h old, same amount, known by MP) is
       returned as is. One whose preapproval is still being created
       (``CREACION_EN_CURSO``) blocks. Any other pending one is cancelled
       here only, and a paused one in MP and here (``_cancelar_reemplazada``).
    2. The local subscription is created "pendiente" in a short transaction
       (free trial only if never used, ``uso_prueba_gratis``); the unique
       constraint ``suscripcion_vigente_unica`` makes a simultaneous
       request fail with ``MENSAJE_EN_CURSO``.
    3. ``POST /preapproval`` outside any transaction
       (``external_reference`` = ``suscripcion-<id>``, idempotency key per
       subscription). If MP fails, the local one is discarded.
    4. A short transaction saves the preapproval id and ``init_point``.
    """
    if not settings.MP_HABILITADO:
        raise SuscripcionNoIniciable(MENSAJE_PLANES_DESHABILITADOS)
    ahora = ahora or timezone.now()
    cotizacion = _cotizacion_para_cobrar("no se puede iniciar una suscripción Pro")
    if cotizacion is None:
        raise SuscripcionNoIniciable(MENSAJE_SIN_COTIZACION)
    monto = precio_pro_ars(cotizacion)

    vigente, conocida_en_mp = _vigente_al_dia(psicologo)
    if vigente is not None:
        if vigente.estado == Suscripcion.ESTADO_AUTORIZADA:
            raise SuscripcionNoIniciable(MENSAJE_YA_ES_PRO)
        if conocida_en_mp and _reutilizable(vigente, monto, ahora):
            return vigente
        if (
            vigente.estado == Suscripcion.ESTADO_PENDIENTE
            and not vigente.mp_preapproval_id
            and vigente.creada_en > ahora - CREACION_EN_CURSO
        ):
            raise SuscripcionNoIniciable(MENSAJE_EN_CURSO)
        _cancelar_reemplazada(vigente, ahora)

    suscripcion = _crear_pendiente_local(psicologo, cotizacion, monto)
    try:
        creada = mp.crear_preapproval(
            _datos_preapproval(suscripcion, psicologo),
            clave_idempotencia=f"psiquito-{referencia_externa(suscripcion)}",
        )
    except mp.ErrorMPTransitorio:
        _descartar_pendiente(suscripcion, ahora)
        raise SuscripcionNoIniciable(MENSAJE_MP_NO_RESPONDE) from None
    except mp.ErrorMPPermanente:
        logger.error(
            "Mercado Pago rechazó crear la suscripción del profesional %s.", psicologo.pk
        )
        _descartar_pendiente(suscripcion, ahora)
        raise SuscripcionNoIniciable(MENSAJE_MP_ERROR) from None
    return _guardar_preapproval(suscripcion, creada, ahora)


def _suscripcion_de_preapproval(preapproval_id, datos):
    """The local subscription (locked) of an MP preapproval, or ``None``."""
    suscripcion = (
        Suscripcion.objects.select_for_update()
        .filter(mp_preapproval_id=str(preapproval_id))
        .first()
    )
    if suscripcion is not None:
        return suscripcion
    # Creada en MP pero sin el id guardado todavía: por external_reference.
    pk = _pk_desde_referencia(datos.get("external_reference"))
    if pk is None:
        return None
    suscripcion = (
        Suscripcion.objects.select_for_update()
        .filter(pk=pk, mp_preapproval_id__isnull=True)
        .first()
    )
    if suscripcion is not None:
        suscripcion.mp_preapproval_id = str(preapproval_id)
    return suscripcion


def _aviso_por_cambio(anterior, nuevo):
    if nuevo == Suscripcion.ESTADO_AUTORIZADA and anterior != nuevo:
        return AVISO_PRO_ACTIVADO
    if anterior == Suscripcion.ESTADO_AUTORIZADA and nuevo in (
        Suscripcion.ESTADO_PAUSADA, Suscripcion.ESTADO_CANCELADA
    ):
        return AVISO_PRO_FINALIZADO
    return None


def _avisar_cambio(suscripcion, anterior, nuevo, ahora=None):
    """Queue the email for a status change (``_aviso_por_cambio``), if any.

    "Pro finalizado" says the account went back to Free: it is not sent
    while an administrator's benefit is in force (the account stays Pro at
    no charge; the plans screen shows until when).
    """
    aviso = _aviso_por_cambio(anterior, nuevo)
    if aviso == AVISO_PRO_FINALIZADO and beneficio_vigente(suscripcion.psicologo, ahora) is not None:
        return
    if aviso:
        avisar_suscripcion(suscripcion, aviso)


def _hubo_autorizacion(suscripcion, datos):
    """Whether a preapproval shows it was authorized at some point.

    Signals: a monthly charge recorded here (``ultimo_cobro_en`` /
    ``ultimo_cobro_estado``), or in MP's preapproval a charge
    (``summarized.charged_quantity`` > 0 or ``last_charged_date``) or a
    card loaded (``card_id``, reduced to ``con_medio_de_pago``: a pending
    checkout nobody completed has none). ``next_payment_date`` is not a
    signal: MP fills it in pending preapprovals too.
    """
    if suscripcion.ultimo_cobro_en is not None or suscripcion.ultimo_cobro_estado:
        return True
    cobros = datos.get("cobros_realizados")
    if isinstance(cobros, (int, float)) and not isinstance(cobros, bool) and cobros > 0:
        return True
    return bool(_fecha_mp(datos.get("fecha_ultimo_cobro")) or datos.get("con_medio_de_pago"))


def sincronizar_suscripcion(preapproval_id, origen=EventoSuscripcion.ORIGEN_WEBHOOK):
    """Apply Mercado Pago's current state of a preapproval to our subscription.

    Always re-reads ``GET /preapproval/{id}`` with Psiquito's token (the
    notification body is never trusted). Returns ``RESULTADO_*``:

    - ``DESCONOCIDA``: MP does not know the id (400/404) or it is not one
      of ours (logged, ignored).
    - ``VIEJA``: MP's ``last_modified`` is older than the last applied one.
    - ``ACTUALIZADA`` / ``SIN_CAMBIOS``: status, ``next_payment_date``
      (``proximo_cobro``), amount and ``last_modified`` saved. An unknown
      MP status keeps ours. A cancelled subscription never comes back: if
      MP says otherwise it is logged and cancelled in MP (best effort).
      One that ends up cancelled or paused without ``autorizada_en`` gets
      it when MP says "authorized" or shows it was authorized
      (``_hubo_autorizacion``): its free trial counts as used.

    Pending -> authorized is Pro; paused/cancelled is Free again (patients
    are never removed, see ``plan_de``). The professional gets an email
    when Pro starts and when it ends (``planes.notificaciones``, on commit;
    not when it ends while an administrator's benefit keeps it Pro:
    ``_avisar_cambio``).
    Transient MP errors propagate (``ErrorMPTransitorio``: the webhook
    answers 503 so MP retries); other permanent ones too.
    """
    try:
        datos = mp.obtener_preapproval(preapproval_id)
    except mp.ErrorMPPermanente as exc:
        if exc.status in (400, 404):
            logger.warning("Mercado Pago no conoce la suscripción %s: ignorada.", preapproval_id)
            return RESULTADO_DESCONOCIDA
        raise
    estado_mp = datos.get("status")
    cancelar_en_mp = False
    with transaction.atomic():
        suscripcion = _suscripcion_de_preapproval(preapproval_id, datos)
        if suscripcion is None:
            logger.warning(
                "Suscripción %s de Mercado Pago sin suscripción de Psiquito: ignorada.",
                preapproval_id,
            )
            return RESULTADO_DESCONOCIDA
        fecha = _fecha_mp(datos.get("last_modified"))
        ultima = suscripcion.mp_fecha_ultima_actualizacion
        if fecha is not None and ultima is not None and fecha < ultima:
            logger.info(
                "Notificación vieja de la suscripción %s: ignorada.", suscripcion.pk
            )
            return RESULTADO_VIEJA
        anterior = suscripcion.estado
        nuevo = Suscripcion.ESTADO_DESDE_MP.get(estado_mp)
        if nuevo is None:
            logger.warning(
                "Estado de suscripción de Mercado Pago desconocido (%r) en la suscripción %s.",
                str(estado_mp)[:30], suscripcion.pk,
            )
            nuevo = anterior
        autorizada_en_mp = estado_mp == "authorized"
        if anterior == Suscripcion.ESTADO_CANCELADA and nuevo != anterior:
            logger.error(
                "La suscripción %s está cancelada en Psiquito pero Mercado Pago dice %r: "
                "se cancela en Mercado Pago.",
                suscripcion.pk, str(estado_mp)[:30],
            )
            cancelar_en_mp = estado_mp in ("pending", "authorized", "paused")
            nuevo = anterior
        campos = {"mp_fecha_ultima_actualizacion": fecha or ultima}
        if (
            suscripcion.autorizada_en is None
            and nuevo in (Suscripcion.ESTADO_CANCELADA, Suscripcion.ESTADO_PAUSADA)
            and (autorizada_en_mp or _hubo_autorizacion(suscripcion, datos))
        ):
            # Termina sin pasar por "autorizada" acá, pero MP la autorizó: la
            # prueba gratis quedó usada (``uso_prueba_gratis``).
            campos["autorizada_en"] = timezone.now()
        proximo = _fecha_mp(datos.get("next_payment_date"))
        if proximo is not None:
            campos["proximo_cobro"] = proximo
        monto = _monto_mp(datos.get("transaction_amount"))
        if monto is not None and monto > 0:
            campos["monto_ars"] = monto
        if datos.get("init_point") and not suscripcion.mp_init_point:
            campos["mp_init_point"] = str(datos["init_point"])[:500]
        cambiar_estado_suscripcion(suscripcion, nuevo, origen, **campos)
        _avisar_cambio(suscripcion, anterior, nuevo)
    if cancelar_en_mp:
        try:
            mp.cancelar_preapproval(preapproval_id)
        except mp.ErrorMP:
            pass  # Ya logueado en ``mp``; la próxima sincronización reintenta.
    return RESULTADO_ACTUALIZADA if anterior != nuevo else RESULTADO_SIN_CAMBIOS


# Estado del ``payment`` de un cobro mensual -> ``Suscripcion.ultimo_cobro_estado``.
COBRO_DESDE_MP = {
    "approved": Suscripcion.COBRO_APROBADO,
    "authorized": Suscripcion.COBRO_APROBADO,
    "rejected": Suscripcion.COBRO_RECHAZADO,
    "cancelled": Suscripcion.COBRO_RECHAZADO,
    "pending": Suscripcion.COBRO_PENDIENTE,
    "in_process": Suscripcion.COBRO_PENDIENTE,
    "in_mediation": Suscripcion.COBRO_PENDIENTE,
    # Cobrado y después devuelto o desconocido por el titular: no es un
    # rechazo (no se avisa "no pudimos cobrar").
    "refunded": Suscripcion.COBRO_DEVUELTO,
    "charged_back": Suscripcion.COBRO_DEVUELTO,
}


def _estado_cobro(datos):
    """``COBRO_*`` of an ``authorized_payment``, or ``None`` if there is nothing to record.

    ``None``: no payment yet (``scheduled``, or MP did not say how it went)
    or an unknown payment status; the previous charge's result is kept.
    """
    pago = datos.get("payment") or {}
    estado = COBRO_DESDE_MP.get(pago.get("status"))
    if estado is None and datos.get("status") == "recycling":
        # MP está reintentando después de un rechazo.
        estado = Suscripcion.COBRO_RECHAZADO
    return estado


def registrar_cobro(authorized_payment_id):
    """Record a monthly charge of a subscription (``authorized_payment``).

    Re-reads ``GET /authorized_payments/{id}`` with Psiquito's token and
    saves ``ultimo_cobro_estado`` / ``ultimo_cobro_en`` / ``detalle``
    (status and ``status_detail``: never card data) on the subscription of
    its ``preapproval_id``. A charge without a payment yet (``scheduled``)
    or with an unknown status does not overwrite the previous result.
    Dates are compared (old notification) only when MP sent one and there
    is a previous one; without a date ``ultimo_cobro_en`` is kept.

    A rejected charge logs an event and, only if the subscription is still
    authorized, emails the professional ("MP retries; check your payment
    method") once per ``authorized_payment`` (``cobro_rechazo_avisado_id``:
    MP's retries of the same charge do not email again). Refunds and
    chargebacks are "devuelto", never "rechazado". It never changes the
    plan: that is the preapproval's status (``sincronizar_suscripcion``).
    Returns ``RESULTADO_*`` like ``sincronizar_suscripcion``.
    """
    try:
        datos = mp.obtener_authorized_payment(authorized_payment_id)
    except mp.ErrorMPPermanente as exc:
        if exc.status in (400, 404):
            logger.warning("Mercado Pago no conoce el cobro %s: ignorado.", authorized_payment_id)
            return RESULTADO_DESCONOCIDA
        raise
    preapproval_id = datos.get("preapproval_id")
    cobro_id = str(authorized_payment_id)
    with transaction.atomic():
        suscripcion = (
            Suscripcion.objects.select_for_update()
            .filter(mp_preapproval_id=str(preapproval_id))
            .first()
            if preapproval_id
            else None
        )
        if suscripcion is None:
            logger.warning(
                "Cobro %s de Mercado Pago sin suscripción de Psiquito: ignorado.",
                authorized_payment_id,
            )
            return RESULTADO_DESCONOCIDA
        estado = _estado_cobro(datos)
        if estado is None:
            pago_status = (datos.get("payment") or {}).get("status")
            if pago_status:
                logger.warning(
                    "Estado de cobro de Mercado Pago desconocido (%r) en la suscripción %s.",
                    str(pago_status)[:30], suscripcion.pk,
                )
            return RESULTADO_SIN_CAMBIOS
        fecha = _fecha_mp(datos.get("last_modified")) or _fecha_mp(datos.get("date_created"))
        if fecha is not None and suscripcion.ultimo_cobro_en and fecha < suscripcion.ultimo_cobro_en:
            logger.info("Notificación vieja del cobro %s: ignorada.", authorized_payment_id)
            return RESULTADO_VIEJA
        pago = datos.get("payment") or {}
        detalle = str(pago.get("status_detail") or datos.get("status") or "")[:100]
        avisar = (
            estado == Suscripcion.COBRO_RECHAZADO
            and suscripcion.estado == Suscripcion.ESTADO_AUTORIZADA
            and suscripcion.cobro_rechazo_avisado_id != cobro_id
        )
        sin_cambios = (
            suscripcion.ultimo_cobro_estado == estado
            and suscripcion.detalle == detalle
            and (fecha is None or suscripcion.ultimo_cobro_en == fecha)
            and not avisar
        )
        if sin_cambios:
            return RESULTADO_SIN_CAMBIOS
        evento = {
            Suscripcion.COBRO_RECHAZADO: f"Cobro {cobro_id} rechazado ({detalle or 'sin detalle'}).",
            Suscripcion.COBRO_APROBADO: f"Cobro {cobro_id} aprobado.",
            Suscripcion.COBRO_DEVUELTO: (
                f"Cobro {cobro_id} devuelto o con contracargo ({detalle or 'sin detalle'})."
            ),
        }.get(estado, "")
        # ``detalle`` (el campo) se asigna directo: el parámetro ``detalle`` de
        # ``cambiar_estado_suscripcion`` es el del evento.
        suscripcion.ultimo_cobro_estado = estado
        if fecha is not None:
            # Sin fecha de MP no se inventa una (now() taparía cobros más nuevos).
            suscripcion.ultimo_cobro_en = fecha
        suscripcion.detalle = detalle
        if avisar:
            suscripcion.cobro_rechazo_avisado_id = cobro_id[:64]
        cambiar_estado_suscripcion(
            suscripcion, suscripcion.estado, EventoSuscripcion.ORIGEN_WEBHOOK, detalle=evento
        )
        if avisar:
            avisar_suscripcion(suscripcion, AVISO_COBRO_RECHAZADO, detalle=detalle)
    return RESULTADO_ACTUALIZADA


@dataclass(frozen=True)
class Cancelacion:
    """Result of ``cancelar_suscripcion``."""

    suscripcion: Suscripcion
    era_pro: bool
    beneficio: object = None  # ``Beneficio`` en vigor, o None


def cancelar_suscripcion(psicologo, ahora=None):
    """Cancel the psychologist's current subscription (the professional asked).

    1. ``sincronizar_suscripcion`` first (origin "usuario"): if MP already
       authorized it (webhook not here yet) it becomes Pro here and gets
       ``autorizada_en`` (the trial counts as used); if MP already
       cancelled it, nothing else is asked to MP.
    2. ``PUT status cancelled`` in MP. A 404, or a 400 when the GET also
       said MP does not know it (``_no_existe_en_mp``), cancels it here
       only: the professional is never stuck with a subscription MP lost.
    3. ``sincronizar_suscripcion`` again; if that re-read fails it is
       cancelled here anyway (MP accepted).

    Raises ``SuscripcionNoCancelable`` without a current subscription or if
    MP cannot be asked or cannot cancel it (nothing changes). Returns a
    ``Cancelacion``: the subscription, whether it had been Pro (authorized
    at some point) and, if so, the administrator's benefit still in force
    (the account stays Pro at no charge until then).
    """
    ahora = ahora or timezone.now()
    suscripcion = suscripcion_vigente_de(psicologo)
    if suscripcion is None:
        raise SuscripcionNoCancelable(MENSAJE_SIN_SUSCRIPCION)
    if suscripcion.mp_preapproval_id:
        try:
            suscripcion, conocida_en_mp = _resincronizar_antes_de_cancelar(
                suscripcion, EventoSuscripcion.ORIGEN_USUARIO
            )
        except mp.ErrorMP:
            raise SuscripcionNoCancelable(MENSAJE_CANCELAR_MP_ERROR) from None
        if suscripcion.estado in Suscripcion.ESTADOS_VIGENTES:
            try:
                mp.cancelar_preapproval(suscripcion.mp_preapproval_id)
            except mp.ErrorMPPermanente as exc:
                if not _no_existe_en_mp(exc, conocida_en_mp):
                    raise SuscripcionNoCancelable(MENSAJE_CANCELAR_MP_ERROR) from None
                conocida_en_mp = False
            except mp.ErrorMPTransitorio:
                raise SuscripcionNoCancelable(MENSAJE_CANCELAR_MP_ERROR) from None
            if conocida_en_mp:
                try:
                    sincronizar_suscripcion(
                        suscripcion.mp_preapproval_id, origen=EventoSuscripcion.ORIGEN_USUARIO
                    )
                except mp.ErrorMP:
                    pass  # Se cancela acá abajo igual: MP ya la canceló.
    with transaction.atomic():
        suscripcion = Suscripcion.objects.select_for_update().get(pk=suscripcion.pk)
        if suscripcion.estado != Suscripcion.ESTADO_CANCELADA:
            anterior = suscripcion.estado
            cambiar_estado_suscripcion(
                suscripcion, Suscripcion.ESTADO_CANCELADA, EventoSuscripcion.ORIGEN_USUARIO,
                ahora=ahora,
            )
            _avisar_cambio(suscripcion, anterior, Suscripcion.ESTADO_CANCELADA, ahora)
        era_pro = suscripcion.autorizada_en is not None
        beneficio = beneficio_vigente(psicologo, ahora) if era_pro else None
    return Cancelacion(suscripcion, era_pro, beneficio)


@dataclass
class ResumenAjuste:
    """What ``ajustar_montos`` did (subscription ids)."""

    ajustadas: list = field(default_factory=list)
    sin_cambio: list = field(default_factory=list)
    sincronizadas: list = field(default_factory=list)
    errores: list = field(default_factory=list)
    # Su preapproval no existe en MP (400/404 al re-sincronizar): revisar.
    no_encontradas: list = field(default_factory=list)
    sin_cotizacion: bool = False

    @property
    def con_problemas(self):
        return bool(self.errores or self.no_encontradas or self.sin_cotizacion)


def _por_ajustar(suscripcion, limite):
    return (
        suscripcion.estado == Suscripcion.ESTADO_AUTORIZADA
        and suscripcion.proximo_cobro is not None
        and suscripcion.proximo_cobro <= limite
        and suscripcion.ajustada_para != suscripcion.proximo_cobro
    )


def _ajustar_una(suscripcion_id, cotizacion, limite):
    """Adjust one subscription's amount for its next charge.

    Returns True (changed in MP), False (same price) or ``None`` (nothing
    to do). The PUT to MP runs outside any transaction (no row locked while
    waiting for MP); then a short lock saves it, re-checking that the
    subscription is still authorized and not adjusted for that cycle yet
    (a webhook or another run may have come in meanwhile: then nothing is
    saved here and the next sync brings MP's amount).
    """
    suscripcion = Suscripcion.objects.get(pk=suscripcion_id)
    if not _por_ajustar(suscripcion, limite):
        return None
    ciclo = suscripcion.proximo_cobro
    monto = precio_pro_ars(cotizacion)
    monto_anterior = suscripcion.monto_ars
    cambio = monto != monto_anterior
    if cambio:
        mp.modificar_monto(suscripcion.mp_preapproval_id, monto)
    with transaction.atomic():
        suscripcion = Suscripcion.objects.select_for_update().get(pk=suscripcion_id)
        if not _por_ajustar(suscripcion, limite) or suscripcion.proximo_cobro != ciclo:
            logger.info(
                "La suscripción %s cambió mientras se ajustaba su monto: no se guarda el ajuste.",
                suscripcion_id,
            )
            return None
        campos = {"ajustada_para": ciclo}
        detalle = ""
        if cambio:
            detalle = (
                f"Monto ajustado de {monto_anterior} a {monto} "
                f"(dólar {cotizacion.valor_venta} del {cotizacion.fecha:%d/%m/%Y})."
            )
            campos.update(
                monto_ars=monto,
                precio_usd=settings.PLAN_PRO_PRECIO_USD,
                cotizacion_usada=cotizacion.valor_venta,
            )
        cambiar_estado_suscripcion(
            suscripcion, suscripcion.estado, EventoSuscripcion.ORIGEN_AJUSTE,
            detalle=detalle, **campos,
        )
        return cambio


def _q_por_ajustar(limite):
    """Authorized ones charged by ``limite`` and not yet adjusted for that charge."""
    return (
        Q(estado=Suscripcion.ESTADO_AUTORIZADA, proximo_cobro__isnull=False)
        & Q(proximo_cobro__lte=limite)
        & ~Q(ajustada_para=F("proximo_cobro"))
    )


def ajustar_montos(ahora=None):
    """Daily job (``ajustar_suscripciones``); returns a ``ResumenAjuste``.

    1. Re-sync first (``GET /preapproval``): every subscription about to be
       adjusted (so the adjustment uses MP's current status and next
       charge date) and, as a safety net for lost webhooks, every
       pending/authorized/paused one without news for ``SIN_NOVEDADES``.
       If MP does not know the preapproval (400/404) it goes to
       ``no_encontradas`` (logged as an error); other failures to
       ``errores``. Neither is adjusted this run.
    2. Then every authorized subscription whose next charge is within
       ``DIAS_AJUSTE_ANTES_DEL_COBRO`` days and not yet adjusted for that
       charge (``ajustada_para``): the ARS price with the current quote; if
       it differs from ``monto_ars`` it is changed in MP (PUT
       ``auto_recurring.transaction_amount``); ``ajustada_para`` is saved
       either way (event origin "ajuste" when it changed). Without a
       recent quote (``cotizacion_para_cobrar``) nothing is adjusted
       (``sin_cotizacion``, logged as an error).

    An error in one never stops the others.
    """
    ahora = ahora or timezone.now()
    resumen = ResumenAjuste()
    limite = ahora + timedelta(days=DIAS_AJUSTE_ANTES_DEL_COBRO)
    por_ajustar = _q_por_ajustar(limite)

    a_sincronizar = (
        Suscripcion.objects.filter(
            estado__in=Suscripcion.ESTADOS_VIGENTES, mp_preapproval_id__isnull=False
        )
        .filter(Q(actualizada_en__lte=ahora - SIN_NOVEDADES) | por_ajustar)
        .order_by("pk")
        .values_list("pk", "mp_preapproval_id")
    )
    con_problemas = set()
    for suscripcion_id, preapproval_id in list(a_sincronizar):
        try:
            resultado = sincronizar_suscripcion(
                preapproval_id, origen=EventoSuscripcion.ORIGEN_SISTEMA
            )
        except Exception as exc:  # noqa: BLE001 - una no frena a las demás
            logger.warning(
                "No se pudo sincronizar la suscripción %s (%s).",
                suscripcion_id, type(exc).__name__,
            )
            resumen.errores.append(suscripcion_id)
            con_problemas.add(suscripcion_id)
            continue
        if resultado == RESULTADO_DESCONOCIDA:
            logger.error(
                "Mercado Pago no encuentra el preapproval de la suscripción %s: revisala "
                "(no se ajustó su monto).",
                suscripcion_id,
            )
            resumen.no_encontradas.append(suscripcion_id)
            con_problemas.add(suscripcion_id)
            continue
        resumen.sincronizadas.append(suscripcion_id)

    a_ajustar = list(
        Suscripcion.objects.filter(por_ajustar, mp_preapproval_id__isnull=False)
        .exclude(pk__in=con_problemas)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    cotizacion = None
    if a_ajustar:
        cotizacion = _cotizacion_para_cobrar(
            "no se ajustó el monto de ninguna suscripción"
        )
        if cotizacion is None:
            resumen.sin_cotizacion = True
            a_ajustar = []
    for suscripcion_id in a_ajustar:
        try:
            cambio = _ajustar_una(suscripcion_id, cotizacion, limite)
        except Exception as exc:  # noqa: BLE001 - una no frena a las demás
            logger.warning(
                "No se pudo ajustar el monto de la suscripción %s (%s).",
                suscripcion_id, type(exc).__name__,
            )
            resumen.errores.append(suscripcion_id)
            continue
        if cambio is True:
            resumen.ajustadas.append(suscripcion_id)
        elif cambio is False:
            resumen.sin_cambio.append(suscripcion_id)
    return resumen


# --- Pantalla de planes y avisos del panel ---

# El aviso de Pacientes aparece cuando al plan Gratis le quedan estos
# lugares o menos.
AVISO_PACIENTES_RESTANTES = 2
# Al volver de MP, una pendiente se relee solo si no se tocó en este lapso.
RESINCRONIZAR_AL_VOLVER_CADA = timedelta(seconds=30)
# Hosts a los que se redirige para autorizar la suscripción (y sus subdominios).
HOSTS_INIT_POINT = ("mercadopago.com.ar", "mercadopago.com")


def init_point_valido(url):
    """Whether ``url`` is a Mercado Pago checkout we may redirect to.

    https, no credentials, default port and a host that is
    ``HOSTS_INIT_POINT`` or one of its subdomains (``www.``...). Anything
    else (a tampered row, an unexpected MP answer) is never followed.
    """
    if not isinstance(url, str) or not url:
        return False
    try:
        partes = urlsplit(url)
        puerto = partes.port
    except ValueError:
        return False
    host = (partes.hostname or "").lower()
    if (
        partes.scheme != "https"
        or partes.username is not None
        or partes.password is not None
        or puerto not in (None, 443)
        or not host
    ):
        return False
    return any(host == base or host.endswith(f".{base}") for base in HOSTS_INIT_POINT)


def _en_prueba(suscripcion, ahora):
    """Free trial in progress: authorized with trial and no charge yet.

    The first charge is on ``proximo_cobro``.
    """
    return bool(
        suscripcion.estado == Suscripcion.ESTADO_AUTORIZADA
        and suscripcion.con_prueba_gratis
        and not suscripcion.ultimo_cobro_estado
        and suscripcion.proximo_cobro
        and suscripcion.proximo_cobro > ahora
    )


def resumen_plan(psicologo, ahora=None):
    """Everything the plans screen shows about the psychologist (a dict).

    ``suscripcion`` is the current one or, if none, the latest (possibly
    cancelled) for history. ``cotizacion`` is ``None`` when there is no
    recent one (``cotizacion_para_cobrar``): no price in pesos is shown and
    Pro cannot be started. ``es_pro`` / ``plan`` / ``max_pacientes`` /
    ``comision`` include the administrator's benefit and fixed fee;
    ``pro_por_suscripcion`` is Pro because of the MP subscription alone (a
    benefit never blocks subscribing nor changes anything in MP).
    """
    ahora = ahora or timezone.now()
    suscripcion = suscripcion_vigente_de(psicologo) or (
        Suscripcion.objects.filter(psicologo_id=psicologo.pk).first()
    )
    pro_por_suscripcion = (
        suscripcion is not None and suscripcion.estado == Suscripcion.ESTADO_AUTORIZADA
    )
    ajuste = _ajuste_de(psicologo)
    beneficio = _beneficio_del_ajuste(ajuste, ahora)
    es_pro = pro_por_suscripcion or beneficio is not None
    comision_personalizada = ajuste is not None and ajuste.comision_porcentaje is not None
    cotizacion = cotizacion_para_cobrar()
    maximo = settings.PLAN_GRATIS_MAX_PACIENTES
    return {
        "plan": PLAN_PRO if es_pro else PLAN_GRATIS,
        "es_pro": es_pro,
        # Pro por la suscripción de MP (con o sin beneficio además).
        "pro_por_suscripcion": pro_por_suscripcion,
        # Beneficio del administrador en vigor (``Beneficio``: tipo y hasta).
        "beneficio": beneficio,
        "pacientes": cantidad_pacientes(psicologo),
        "max_pacientes": None if es_pro else maximo,
        "max_pacientes_gratis": maximo,
        "comision": (
            Decimal(ajuste.comision_porcentaje)
            if comision_personalizada
            else _comision_del_plan(es_pro)
        ),
        "comision_personalizada": comision_personalizada,
        "comision_gratis": Decimal(settings.PLAN_GRATIS_COMISION_PORCENTAJE),
        "comision_pro": Decimal(settings.PLAN_PRO_COMISION_PORCENTAJE),
        "suscripcion": suscripcion,
        "vigente": suscripcion is not None
        and suscripcion.estado in Suscripcion.ESTADOS_VIGENTES,
        "en_prueba": pro_por_suscripcion and _en_prueba(suscripcion, ahora),
        "cobro_rechazado": pro_por_suscripcion
        and suscripcion.ultimo_cobro_estado == Suscripcion.COBRO_RECHAZADO,
        "cotizacion": cotizacion,
        "precio_pro_usd": settings.PLAN_PRO_PRECIO_USD,
        "precio_pro_ars": precio_pro_ars(cotizacion) if cotizacion else None,
        "prueba_disponible": not uso_prueba_gratis(psicologo),
        "mp_habilitado": settings.MP_HABILITADO,
    }


def sincronizar_al_volver(psicologo, ahora=None):
    """Soft re-sync of a pending subscription when coming back from MP.

    Only if it was not updated in the last ``RESINCRONIZAR_AL_VOLVER_CADA``
    (the URL with ``preapproval_id`` can be reloaded at will: it must not
    trigger a GET to MP each time: ``actualizada_en`` is touched before
    each attempt). Never raises (the page must load anyway):
    any error is logged and the webhook or the daily job will catch up.
    Returns the current subscription (or ``None``).
    """
    ahora = ahora or timezone.now()
    vigente = suscripcion_vigente_de(psicologo)
    if (
        vigente is None
        or vigente.estado != Suscripcion.ESTADO_PENDIENTE
        or not vigente.mp_preapproval_id
        or not settings.MP_HABILITADO
        or vigente.actualizada_en > ahora - RESINCRONIZAR_AL_VOLVER_CADA
    ):
        return vigente
    # Marca el intento aunque el sync no guarde la fila (notificación vieja o
    # preapproval desconocido): así recargar la página no repite el GET.
    Suscripcion.objects.filter(pk=vigente.pk).update(actualizada_en=ahora)
    try:
        sincronizar_suscripcion(vigente.mp_preapproval_id, origen=EventoSuscripcion.ORIGEN_SISTEMA)
    except Exception as exc:  # noqa: BLE001 - la pantalla carga igual
        logger.warning(
            "No se pudo sincronizar la suscripción %s al volver de Mercado Pago (%s).",
            vigente.pk, type(exc).__name__,
        )
    return suscripcion_vigente_de(psicologo)


def aviso_limite_pacientes(psicologo):
    """``{"cantidad", "maximo", "lleno", "reservas"}`` when the Free plan is near or at its limit.

    ``cantidad`` is ``pacientes_que_cuentan`` (the same count as
    ``puede_agregar_paciente``): the roster plus places held by pending paid
    bookings of patients outside it (``reservas``). ``None`` with Pro or
    with more than ``AVISO_PACIENTES_RESTANTES`` places left.
    """
    maximo = max_pacientes_de(psicologo)
    if maximo is None:
        return None
    cantidad = pacientes_que_cuentan(psicologo).count()
    if cantidad < maximo - AVISO_PACIENTES_RESTANTES:
        return None
    return {
        "cantidad": cantidad,
        "maximo": maximo,
        "lleno": cantidad >= maximo,
        "reservas": max(cantidad - cantidad_pacientes(psicologo), 0),
    }


def cobro_pro_rechazado(psicologo):
    """Whether the authorized subscription's last monthly charge was rejected."""
    return Suscripcion.objects.filter(
        psicologo_id=psicologo.pk,
        estado=Suscripcion.ESTADO_AUTORIZADA,
        ultimo_cobro_estado=Suscripcion.COBRO_RECHAZADO,
    ).exists()


# --- Estado del plan para el panel del administrador ---

ESTADO_ADMIN_GRATIS = "gratis"
ESTADO_ADMIN_PRUEBA = "prueba"
ESTADO_ADMIN_PRO = "pro"
ESTADO_ADMIN_PRO_MANUAL = "pro_manual"
ESTADO_ADMIN_VENCIDO = "vencido"
ESTADO_ADMIN_CANCELADO = "cancelado"
# En este orden se ofrecen en el filtro de la lista.
ETIQUETAS_ESTADO_ADMIN = {
    ESTADO_ADMIN_GRATIS: "Gratis",
    ESTADO_ADMIN_PRUEBA: "Prueba",
    ESTADO_ADMIN_PRO: "Pro",
    ESTADO_ADMIN_PRO_MANUAL: "Pro manual",
    ESTADO_ADMIN_VENCIDO: "Vencido/pausado",
    ESTADO_ADMIN_CANCELADO: "Cancelado",
}
# Ícono (texto) de cada estado, para que no dependa solo del color.
ICONOS_ESTADO_ADMIN = {
    ESTADO_ADMIN_GRATIS: "○",
    ESTADO_ADMIN_PRUEBA: "◷",
    ESTADO_ADMIN_PRO: "★",
    ESTADO_ADMIN_PRO_MANUAL: "✦",
    ESTADO_ADMIN_VENCIDO: "⏸",
    ESTADO_ADMIN_CANCELADO: "✕",
}
# Estados en los que tiene Pro ahora (comisión del plan Pro).
ESTADOS_ADMIN_PRO = (ESTADO_ADMIN_PRO, ESTADO_ADMIN_PRO_MANUAL, ESTADO_ADMIN_PRUEBA)
# Por qué terminó su Pro (texto secundario de "vencido" y "cancelado").
VENCIDO_PRO_CANCELADO = "pro_cancelado"
VENCIDO_PRO_PAUSADO = "pro_pausado"
VENCIDO_BENEFICIO = "beneficio"
TEXTOS_VENCIDO = {
    VENCIDO_PRO_CANCELADO: "Pro cancelado",
    VENCIDO_PRO_PAUSADO: "Pro pausado",
    VENCIDO_BENEFICIO: "Beneficio vencido",
}


@dataclass(frozen=True)
class EstadoAdmin:
    """A psychologist's plan as the administrator sees it.

    - ``estado``: ``ESTADO_ADMIN_*``.
    - ``hasta``: end of the trial or of the manual Pro (``None`` for a paid
      subscription, which renews, or when not Pro).
    - ``sin_cargo``: it comes from an administrator's benefit.
    - ``vencio_en``: when it stopped being Pro ("vencido"/"cancelado"), if known.
    - ``motivo_vencido``: ``VENCIDO_*`` (what ended: the latest of a
      cancelled subscription and an ended benefit; a paused subscription
      wins, it is the current one). A cancelled subscription is
      ``ESTADO_ADMIN_CANCELADO``; the rest, ``ESTADO_ADMIN_VENCIDO``.
    - ``cobro_rechazado``: Pro by subscription and its last charge was
      rejected (an indicator, not another status).
    - ``comision`` / ``comision_personalizada``: the effective fee (the same
      as ``comision_porcentaje_de``) and whether it is the fixed one.
    """

    estado: str
    comision: Decimal
    comision_personalizada: bool = False
    hasta: object = None
    sin_cargo: bool = False
    vencio_en: object = None
    cobro_rechazado: bool = False
    motivo_vencido: str = ""

    @property
    def etiqueta(self):
        return ETIQUETAS_ESTADO_ADMIN[self.estado]

    @property
    def icono(self):
        return ICONOS_ESTADO_ADMIN[self.estado]

    @property
    def texto_vencido(self):
        return TEXTOS_VENCIDO.get(self.motivo_vencido, "")


def _fue_autorizada(suscripcion):
    """Same rule as ``uso_prueba_gratis``, on an already loaded subscription."""
    return bool(
        suscripcion.autorizada_en
        or suscripcion.ultimo_cobro_en
        or suscripcion.ultimo_cobro_estado
    )


def _calcular_estado_admin(suscripciones, ajuste, ahora):
    """``EstadoAdmin`` from loaded data (no queries).

    Priority when several apply: a paid subscription (authorized, out of
    its trial) > manual Pro (``pro_regalado_hasta`` in force) >
    subscription in its trial / extended trial (the later end is shown) >
    was Pro once (a subscription authorized at some point or a benefit that
    ended): "vencido" if its subscription is paused or what ended last was
    a benefit, "cancelado" if it was a cancelled subscription > "gratis".
    """
    autorizada = next(
        (s for s in suscripciones if s.estado == Suscripcion.ESTADO_AUTORIZADA), None
    )
    beneficio = _beneficio_del_ajuste(ajuste, ahora)
    personalizada = ajuste is not None and ajuste.comision_porcentaje is not None
    cobro_rechazado = (
        autorizada is not None
        and autorizada.ultimo_cobro_estado == Suscripcion.COBRO_RECHAZADO
    )
    datos = {"cobro_rechazado": cobro_rechazado, "comision_personalizada": personalizada}

    if autorizada is not None and not _en_prueba(autorizada, ahora):
        datos.update(estado=ESTADO_ADMIN_PRO)
    elif beneficio is not None and beneficio.tipo == BENEFICIO_PRO:
        datos.update(estado=ESTADO_ADMIN_PRO_MANUAL, hasta=beneficio.hasta, sin_cargo=True)
    elif autorizada is not None:
        hasta = autorizada.proximo_cobro
        sin_cargo = False
        if beneficio is not None and beneficio.hasta > hasta:
            hasta, sin_cargo = beneficio.hasta, True
        datos.update(estado=ESTADO_ADMIN_PRUEBA, hasta=hasta, sin_cargo=sin_cargo)
    elif beneficio is not None:
        datos.update(estado=ESTADO_ADMIN_PRUEBA, hasta=beneficio.hasta, sin_cargo=True)
    else:
        autorizadas = [s for s in suscripciones if _fue_autorizada(s)]
        # (fecha de fin, motivo) de lo que lo tuvo en Pro y ya terminó.
        fines = [
            (s.cancelada_en, VENCIDO_PRO_CANCELADO) for s in autorizadas if s.cancelada_en
        ]
        if ajuste is not None:
            for fin in (ajuste.prueba_extendida_hasta, ajuste.pro_regalado_hasta):
                if fin is not None:  # ya pasó: si no, habría beneficio vigente
                    fines.append((fin, VENCIDO_BENEFICIO))
        if autorizadas or fines:
            if any(s.estado == Suscripcion.ESTADO_PAUSADA for s in autorizadas):
                motivo = VENCIDO_PRO_PAUSADO
            elif fines:
                motivo = max(fines, key=lambda fin: fin[0])[1]
            else:
                motivo = VENCIDO_PRO_CANCELADO
            datos.update(
                estado=(
                    ESTADO_ADMIN_CANCELADO
                    if motivo == VENCIDO_PRO_CANCELADO
                    else ESTADO_ADMIN_VENCIDO
                ),
                vencio_en=max((fecha for fecha, _ in fines), default=None),
                motivo_vencido=motivo,
            )
        else:
            datos.update(estado=ESTADO_ADMIN_GRATIS)

    pro = datos["estado"] in ESTADOS_ADMIN_PRO
    datos["comision"] = (
        Decimal(ajuste.comision_porcentaje) if personalizada else _comision_del_plan(pro)
    )
    return EstadoAdmin(**datos)


# Campos de la suscripción que leen ``_calcular_estado_admin`` y la ficha
# del profesional en el panel (``psicologo`` para el prefetch).
CAMPOS_SUSCRIPCION_ADMIN = (
    "psicologo",
    "estado",
    "con_prueba_gratis",
    "proximo_cobro",
    "ultimo_cobro_estado",
    "ultimo_cobro_en",
    "autorizada_en",
    "cancelada_en",
    "creada_en",
)


def con_datos_de_plan(psicologos):
    """``psicologos`` (a queryset) with what ``estado_admin`` needs preloaded.

    ``select_related`` of the ``AjustePlan`` and ``prefetch_related`` of the
    subscriptions (only ``CAMPOS_SUSCRIPCION_ADMIN``): the status of a whole
    page costs one extra query.
    """
    return psicologos.select_related("ajuste_plan").prefetch_related(
        Prefetch(
            "suscripciones",
            queryset=Suscripcion.objects.only(*CAMPOS_SUSCRIPCION_ADMIN),
        )
    )


def estado_admin(psicologo, ahora=None):
    """``EstadoAdmin`` of ``psicologo``.

    Without queries if it comes from ``con_datos_de_plan``; otherwise two
    (subscriptions and ``AjustePlan``, which get cached on the instance).
    """
    try:
        ajuste = psicologo.ajuste_plan
    except AjustePlan.DoesNotExist:
        ajuste = None
    return _calcular_estado_admin(
        list(psicologo.suscripciones.all()), ajuste, ahora or timezone.now()
    )
