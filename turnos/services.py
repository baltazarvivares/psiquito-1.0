"""Business rules and queries for appointment scheduling."""

import calendar
import ipaddress
import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.db.models import (
    BooleanField,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Subquery,
)
from django.urls import reverse
from django.utils.crypto import get_random_string
from django.utils.text import slugify
from django.utils import timezone

from .models import (
    SLUG_ALFABETO_SUFIJO,
    SLUG_MAX_LENGTH,
    SLUG_REINTENTOS,
    Bloqueo,
    EnvioVerificacionReserva,
    FichaPaciente,
    Horario,
    ObraSocialProfesional,
    Paciente,
    Persona,
    Psicologo,
    ReenvioInvitacion,
    Serie,
    Turno,
    clave_matricula,
    clave_obra_social,
    generar_slug_psicologo,
    normalizar_dni,
    normalizar_email,
    normalizar_matricula,
    normalizar_nombre_obra_social,
    slug_disponible,
)
from pagos.models import (
    ConfiguracionCobro,
    CuentaMercadoPago,
    EventoPago,
    Pago,
    configuracion_de,
    cuenta_utilizable_de,
)
from pagos.services import (
    ESTADOS_PAGO_INICIABLES,
    MENSAJE_PAGO_APROBADO,
    MENSAJE_PROFESIONAL_SIN_COBRO,
    TransicionPagoInvalida,
    cambiar_estado_pago,
    crear_pago,
    descartar_preferencias_del_turno,
    elegir_pago_principal,
)
from planes.services import (
    MENSAJE_SIN_CUPO_PACIENTE,
    LimiteAltasAlcanzado,  # noqa: F401 (re-exportada para las vistas)
    exigir_cupo_paciente,
    exigir_limite_altas,
    puede_agregar_paciente,
    registrar_alta,
)


logger = logging.getLogger(__name__)
logger_pagos = logging.getLogger("pagos")


# Turnos reales que ocupan su horario. Las retenciones (por verificar y
# pendientes de pago) lo ocupan solo mientras están vigentes (ver
# ``q_ocupa_horario``).
ESTADOS_QUE_RESERVAN_CUPO = tuple(
    estado for estado in Turno.ESTADOS_TURNO if estado != Turno.ESTADO_CANCELADO
)
# Estados de retención: todavía no son turnos para el profesional.
ESTADOS_RETENCION = (Turno.ESTADO_POR_VERIFICAR, Turno.ESTADO_PENDIENTE_PAGO)
# Pagos que retienen el horario de un turno pendiente de pago aunque su
# retención haya vencido: Mercado Pago lo está procesando, o ya lo aprobó y
# falta confirmar el turno. Esos turnos no se liberan al vencer (decide la
# notificación de MP, ver ``confirmar_turno_pagado``).
ESTADOS_PAGO_QUE_RETIENEN = (Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO)


def _turnos_con_pago_que_retiene():
    """Subquery: ids of appointments with a payment in process or approved."""
    return Pago.objects.filter(estado__in=ESTADOS_PAGO_QUE_RETIENEN).values("turno_id")


def q_pendiente_pago_vigente(ahora=None):
    """Payment holds that still take their slot.

    Not expired yet, or (even if expired) with a payment Mercado Pago is
    processing or already approved.
    """
    ahora = ahora or timezone.now()
    return Q(estado=Turno.ESTADO_PENDIENTE_PAGO) & (
        Q(retenido_hasta__gt=ahora) | Q(pk__in=_turnos_con_pago_que_retiene())
    )


def q_ocupa_horario(ahora=None):
    """Filter of the rows that take their slot right now.

    Active appointments, plus email-verification holds not yet expired and
    current payment holds (``q_pendiente_pago_vigente``).
    """
    ahora = ahora or timezone.now()
    return (
        Q(estado__in=ESTADOS_QUE_RESERVAN_CUPO)
        | Q(estado=Turno.ESTADO_POR_VERIFICAR, retenido_hasta__gt=ahora)
        | q_pendiente_pago_vigente(ahora)
    )


def turnos_reales():
    """Appointments without holds (by verify, pending payment, or released)."""
    return Turno.objects.exclude(estado__in=ESTADOS_RETENCION).exclude(
        retencion_liberada=True
    )


class PacienteEmailAmbiguo(Exception):
    """Raised when an email matches multiple patient accounts."""


class TurnoNoDisponible(Exception):
    """Raised when a requested appointment slot can no longer be booked."""


class TurnoEnElPasado(Exception):
    """Raised when a new or rescheduled appointment is in the past."""


class CuentaExistente(Exception):
    """Raised when a new account would reuse an existing email or DNI."""


class PacienteFueraDeCartera(Exception):
    """Raised when the chosen patient is no longer in the psychologist's roster."""


class PacienteNoDisponible(TurnoNoDisponible):
    """The patient's account was closed (``dado_de_baja_en``) or deactivated.

    A ``TurnoNoDisponible``: every view that books already shows its message.
    """


# Staff: el paciente elegido ya no tiene una cuenta activa.
MENSAJE_PACIENTE_NO_DISPONIBLE = (
    "La cuenta de ese paciente ya no está activa: no se le pueden agendar turnos."
)
# El propio paciente (reserva online, reprogramación): no revela nada más.
MENSAJE_CUENTA_NO_DISPONIBLE = "No se pudo completar la operación: tu cuenta ya no está activa."


def bloquear_paciente_activo(paciente_id, mensaje=MENSAJE_PACIENTE_NO_DISPONIBLE):
    """Lock the patient's ``Persona`` row and require an active, not closed account.

    Taken by every path that gives an EXISTING account a new appointment,
    series or hold (or moves one), inside the transaction and always AFTER
    the psychologist's lock and BEFORE any appointment/series row lock (the
    same order as ``usuarios.bajas.dar_de_baja``: persona -> its rows; a
    patient's baja never locks a psychologist, so there is no cycle). Once
    it returns, a concurrent baja either already committed (and it raised
    ``PacienteNoDisponible`` with ``mensaje``) or waits for this transaction
    and then sees the new appointment in its own re-check (``motivos_baja``).
    """
    persona = (
        Persona.objects.select_for_update(of=("self",))
        .filter(pk=paciente_id)
        .only("pk", "is_active", "dado_de_baja_en")
        .first()
    )
    if persona is None or persona.dado_de_baja_en is not None or not persona.is_active:
        raise PacienteNoDisponible(mensaje)
    return persona


def buscar_paciente_en_cartera(email, psicologo):
    """Find one patient by email only inside the psychologist's roster."""
    email = normalizar_email(email)
    propios = list(psicologo.pacientes.filter(email__iexact=email).order_by("pk")[:2])
    if len(propios) > 1:
        raise PacienteEmailAmbiguo(
            "Hay más de un paciente con ese mail en tu cartera."
        )
    return propios[0] if propios else None


def buscar_paciente_por_email(email):
    """Find one patient by email among all registered patients."""
    email = normalizar_email(email)
    pacientes = list(
        Paciente.objects.filter(email__iexact=email).order_by("pk")[:2]
    )
    if len(pacientes) > 1:
        raise PacienteEmailAmbiguo(
            "Hay más de un paciente registrado con ese mail. Contactá al consultorio."
        )
    return pacientes[0] if pacientes else None


def existe_cuenta_con_email(email):
    """Return whether any account (patient or professional) uses the email."""
    return Persona.objects.filter(email__iexact=normalizar_email(email)).exists()


def resumen_estados(turnos):
    """Return appointment totals grouped by status for a queryset."""
    return turnos.aggregate(
        total=Count("idTurno"),
        pendiente=Count("idTurno", filter=Q(estado=Turno.ESTADO_PENDIENTE)),
        confirmado=Count("idTurno", filter=Q(estado=Turno.ESTADO_CONFIRMADO)),
        cancelado=Count("idTurno", filter=Q(estado=Turno.ESTADO_CANCELADO)),
        realizado=Count("idTurno", filter=Q(estado=Turno.ESTADO_REALIZADO)),
        ausente=Count("idTurno", filter=Q(estado=Turno.ESTADO_AUSENTE)),
    )


def filtrar_turnos_psicologo(psicologo, estado="", fecha="", busqueda=""):
    """Build the psychologist's private appointment list and its filters."""
    base_qs = (
        turnos_reales()
        .filter(psicologo=psicologo)
        .select_related("paciente", "serie")
        .order_by("fecha", "hora")
    )
    turnos = base_qs
    estados_validos = set(Turno.ESTADOS_TURNO)
    if estado in estados_validos:
        turnos = turnos.filter(estado=estado)
    else:
        estado = ""

    if fecha:
        turnos = turnos.filter(fecha=fecha)

    if busqueda:
        turnos = turnos.filter(
            Q(paciente__first_name__icontains=busqueda)
            | Q(paciente__last_name__icontains=busqueda)
            | Q(paciente__username__icontains=busqueda)
            | Q(paciente__dni__icontains=busqueda)
            | Q(paciente__email__icontains=busqueda)
        )

    # Etiqueta que el propio profesional le puso al paciente (sin N+1) y si
    # un turno "cobrar para confirmar" ya está pagado.
    turnos = anotar_cobro_pagado(turnos).annotate(
        obra_social_paciente=Subquery(
            FichaPaciente.objects.filter(
                psicologo_id=psicologo.pk, paciente_id=OuterRef("paciente_id")
            ).values("obra_social__nombre")[:1]
        )
    )

    return {
        "turnos": turnos,
        "resumen": resumen_estados(base_qs),
        "estado_filtro": estado,
    }


def datos_agenda_paciente(paciente, estado="", busqueda=""):
    """Return all of a patient's appointments across their psychologists.

    ``turnos`` is a list annotated by ``anotar_cambios_paciente``.
    """
    base_qs = (
        turnos_reales()
        .filter(paciente=paciente)
        .select_related("psicologo", "serie")
        .order_by("fecha", "hora")
    )
    proximo_turno = base_qs.filter(
        fecha__gte=timezone.localdate(),
        estado__in=(Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO),
    ).first()

    turnos = base_qs
    estados_validos = set(Turno.ESTADOS_TURNO)
    if estado in estados_validos:
        turnos = turnos.filter(estado=estado)
    else:
        estado = ""

    if busqueda:
        turnos = turnos.filter(
            Q(psicologo__first_name__icontains=busqueda)
            | Q(psicologo__last_name__icontains=busqueda)
            | Q(psicologo__username__icontains=busqueda)
            | Q(psicologo__matricula__icontains=busqueda)
        )

    # Each appointment says whether the patient can cancel/move it online,
    # and the "cobrar para confirmar" ones still unpaid carry their payment
    # data and the signed link to pay them (``cobro_pendiente``).
    # Their payments and each professional's configuration are read once
    # (not one query per appointment).
    ahora = timezone.now()
    turnos = list(turnos)
    con_cobro = [
        turno for turno in turnos
        if requiere_pago_para_confirmar(turno) and turno_futuro_activo(turno, ahora)
    ]
    pagos_por_turno = defaultdict(list)
    if con_cobro:
        for pago in Pago.objects.filter(
            turno_id__in=[turno.pk for turno in con_cobro]
        ).order_by("-creado_en", "-pk"):
            pagos_por_turno[pago.turno_id].append(pago)
    datos_cobro_por_psicologo = {}
    for turno in turnos:
        anotar_cambios_paciente(turno, ahora)
        turno.cobro_pendiente = None
    for turno in con_cobro:
        if turno.psicologo_id not in datos_cobro_por_psicologo:
            datos_cobro_por_psicologo[turno.psicologo_id] = config_y_cuenta_de_cobro(
                turno.psicologo
            )
        turno.cobro_pendiente = datos_pago_para_confirmar(
            turno, ahora,
            pagos=pagos_por_turno[turno.pk],
            datos_cobro=datos_cobro_por_psicologo[turno.psicologo_id],
        )
        turno.url_pagar_para_confirmar = reverse(
            "turnos:responder_turno",
            args=[turno.pk, generar_token_accion(turno, ACCION_CONFIRMAR)],
        )

    return {
        "turnos": turnos,
        "pendientes_pago": pendientes_pago_del_paciente(paciente, ahora),
        "resumen": resumen_estados(base_qs),
        "proximo_turno": proximo_turno,
        "estado_filtro": estado,
        "busqueda": busqueda,
    }


def anotar_pago_en_proceso(turno):
    """Set ``turno.pago_en_proceso`` (a payment in process or approved).

    Also ``turno.monto_a_pagar``: the amount of its main payment (for the
    "Pagar $X con Mercado Pago" button), or ``None``.
    """
    turno.pago_en_proceso = turno.pagos.filter(
        estado__in=ESTADOS_PAGO_QUE_RETIENEN
    ).exists()
    pago = elegir_pago_principal(list(turno.pagos.order_by("-creado_en", "-pk")))
    turno.monto_a_pagar = pago.monto if pago is not None else None
    return turno


def pendientes_pago_del_paciente(paciente, ahora=None):
    """The patient's current payment holds, for "Mis turnos".

    Each one carries ``pago_en_proceso`` (Mercado Pago is processing a
    payment, or approved it and the appointment is being confirmed: it
    cannot be cancelled now) and ``puede_cancelar``.
    """
    ahora = ahora or timezone.now()
    en_proceso = Pago.objects.filter(
        turno_id=OuterRef("pk"), estado__in=ESTADOS_PAGO_QUE_RETIENEN
    )
    a_pagar = Pago.objects.filter(
        turno_id=OuterRef("pk"), es_adicional=False
    ).order_by("-creado_en", "-pk").values("monto")[:1]
    turnos = list(
        Turno.objects.filter(q_pendiente_pago_vigente(ahora), paciente=paciente)
        .annotate(pago_en_proceso=Exists(en_proceso), monto_a_pagar=Subquery(a_pagar))
        .select_related("psicologo")
        .order_by("fecha", "hora")
    )
    for turno in turnos:
        turno.puede_cancelar = not turno.pago_en_proceso
    return turnos


# Días hacia adelante (incluido hoy) que muestra la agenda pública.
DIAS_AGENDA_PUBLICA = 21


def _minutos(hora):
    return hora.hour * 60 + hora.minute


def _se_superpone(inicio, fin, intervalos):
    """Return whether [inicio, fin) overlaps any half-open interval."""
    return any(
        inicio < fin_ocupado and inicio_ocupado < fin
        for inicio_ocupado, fin_ocupado in intervalos
    )


def intervalos_ocupados(psicologo, desde, hasta, excluir_turno_id=None):
    """Map each date to the (start, end) minutes of its active appointments.

    One query for the whole range. Cancelled appointments and expired
    email-verification holds free their slot; current holds take it.
    """
    turnos = Turno.objects.filter(
        q_ocupa_horario(),
        psicologo=psicologo,
        fecha__range=(desde, hasta),
    )
    if excluir_turno_id is not None:
        turnos = turnos.exclude(pk=excluir_turno_id)
    ocupados = defaultdict(list)
    for fecha, hora, duracion in turnos.values_list("fecha", "hora", "duracion_minutos"):
        inicio = _minutos(hora)
        ocupados[fecha].append((inicio, inicio + duracion))
    return ocupados


MINUTOS_DIA = 24 * 60


def inicio_del_dia(fecha):
    """Aware datetime of 00:00 (local time) of ``fecha``."""
    return timezone.make_aware(datetime.combine(fecha, time.min))


def intervalo_turno(fecha, hora, duracion_minutos):
    """Aware ``(inicio, fin)`` of an appointment stored as local date + time."""
    inicio = timezone.make_aware(datetime.combine(fecha, hora))
    return inicio, inicio + timedelta(minutes=duracion_minutos)


def tramos_diarios(inicio, fin, desde=None, hasta=None):
    """Split the aware range ``[inicio, fin)`` into per-day local minutes.

    Yields ``(fecha, inicio_min, fin_min)`` with ``0 <= inicio_min < fin_min
    <= 1440`` for every local date it touches, optionally clipped to
    ``[desde, hasta]``. A range crossing midnight yields one piece per day; a
    range ending exactly at 00:00 does not touch that last day.
    """
    inicio, fin = timezone.localtime(inicio), timezone.localtime(fin)
    fecha = inicio.date() if desde is None else max(inicio.date(), desde)
    ultima = fin.date() if hasta is None else min(fin.date(), hasta)
    while fecha <= ultima:
        desde_min = _minutos(inicio) if fecha == inicio.date() else 0
        hasta_min = _minutos(fin) if fecha == fin.date() else MINUTOS_DIA
        if desde_min < hasta_min:
            yield fecha, desde_min, hasta_min
        fecha += timedelta(days=1)


def _bloqueos_que_tocan(psicologo, desde, hasta):
    """Blocks of the psychologist overlapping the local dates [desde, hasta]."""
    return Bloqueo.objects.filter(
        psicologo=psicologo,
        inicio__lt=inicio_del_dia(hasta + timedelta(days=1)),
        fin__gt=inicio_del_dia(desde),
    )


def bloqueos_del_rango(psicologo, desde, hasta):
    """Block objects overlapping the local dates [desde, hasta] (one query)."""
    return list(_bloqueos_que_tocan(psicologo, desde, hasta).order_by("inicio", "pk"))


def bloqueos_en_rango(psicologo, desde, hasta):
    """Map each date to the (start, end) minutes the professional is NOT available.

    One query. A whole day is ``(0, 1440)``; blocks spanning several days or
    crossing midnight are split per day. Overlapping blocks are simply listed
    together: ``_se_superpone`` treats the list as their union.
    """
    bloqueos = defaultdict(list)
    for inicio, fin in _bloqueos_que_tocan(psicologo, desde, hasta).values_list(
        "inicio", "fin"
    ):
        for fecha, desde_min, hasta_min in tramos_diarios(inicio, fin, desde, hasta):
            bloqueos[fecha].append((desde_min, hasta_min))
    return bloqueos


def bloqueo_en_horario(psicologo, fecha, hora, duracion_minutos):
    """Return a block overlapping the appointment ``[fecha hora, +duración)``.

    Compared as aware datetimes, so an appointment crossing midnight is also
    checked against the next day's blocks. ``None`` when the time is free.
    """
    inicio, fin = intervalo_turno(fecha, hora, duracion_minutos)
    return (
        Bloqueo.objects.filter(psicologo=psicologo, inicio__lt=fin, fin__gt=inicio)
        .order_by("inicio", "pk")
        .first()
    )


def mensaje_horario_bloqueado(bloqueo):
    """Error shown to the psychologist when a time falls inside a block."""
    motivo = f" ({bloqueo.motivo})" if bloqueo.motivo else ""
    return (
        f"Ese horario está bloqueado en tu agenda{motivo}: "
        f"{bloqueo.rango_legible}. Elegí otro horario o modificá el bloqueo."
    )


ESTADOS_ACTIVOS = (Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO)


def turno_en_conflicto(turno, bloqueos):
    """Whether an active appointment overlaps any of the given blocks."""
    if turno.estado not in ESTADOS_ACTIVOS:
        return False
    inicio, fin = intervalo_turno(turno.fecha, turno.hora, turno.duracion_minutos)
    return any(b.inicio < fin and inicio < b.fin for b in bloqueos)


def turnos_afectados_por_bloqueo(psicologo, inicio, fin):
    """Active (pending/confirmed) appointments overlapping ``[inicio, fin)``.

    One query: candidates are fetched by date (from the day before, for
    appointments crossing midnight) and compared exactly in memory.
    """
    candidatos = (
        Turno.objects.filter(
            psicologo=psicologo,
            estado__in=ESTADOS_ACTIVOS,
            fecha__range=(
                timezone.localtime(inicio).date() - timedelta(days=1),
                timezone.localtime(fin).date(),
            ),
        )
        .select_related("paciente")
        .order_by("fecha", "hora", "idTurno")
    )
    afectados = []
    for turno in candidatos:
        t_inicio, t_fin = intervalo_turno(turno.fecha, turno.hora, turno.duracion_minutos)
        if t_inicio < fin and inicio < t_fin:
            afectados.append(turno)
    return afectados


def turnos_nuevos_afectados(psicologo, inicio, fin, bloqueo_actual=None):
    """Active appointments ``[inicio, fin)`` overlaps that need confirmation.

    For a new block, all the overlapped ones. When editing (``bloqueo_actual``
    with its stored range) the ones it already overlapped were confirmed when
    it was saved, so only the appointments the new range adds are returned.
    """
    afectados = turnos_afectados_por_bloqueo(psicologo, inicio, fin)
    if bloqueo_actual is None or bloqueo_actual.pk is None:
        return afectados
    previos = {
        turno.pk
        for turno in turnos_afectados_por_bloqueo(
            psicologo, bloqueo_actual.inicio, bloqueo_actual.fin
        )
    }
    return [turno for turno in afectados if turno.pk not in previos]


def hay_conflicto_horario(
    psicologo,
    fecha,
    hora,
    excluir_turno_id=None,
    estado=Turno.ESTADO_PENDIENTE,
    duracion_minutos=None,
):
    """Check overlap using half-open appointment ranges [start, end)."""
    if estado == Turno.ESTADO_CANCELADO:
        return False

    duracion_minutos = (
        duracion_minutos or psicologo.duracion_turno_minutos
    )
    if not 1 <= duracion_minutos <= 1440:
        raise ValueError("La duración del turno debe estar entre 1 y 1440 minutos.")
    inicio_solicitado = _minutos(hora)
    ocupados = intervalos_ocupados(
        psicologo, fecha, fecha, excluir_turno_id=excluir_turno_id
    )
    return _se_superpone(
        inicio_solicitado, inicio_solicitado + duracion_minutos, ocupados[fecha]
    )


def fecha_hora_esta_en_pasado(fecha, hora):
    """Return whether a local appointment date and time has already passed."""
    hoy = timezone.localdate()
    ahora = timezone.localtime().time().replace(tzinfo=None)
    return fecha < hoy or (fecha == hoy and hora < ahora)


def disponibilidad_en_rango(
    psicologo, desde, hasta, excluir_turno_id=None, duracion_minutos=None
):
    """Return ``{fecha: [free start times]}`` for every date in [desde, hasta].

    Runs a constant number of queries (working blocks + active appointments
    of the whole range) and compares in memory, with the same half-open
    overlap rule as ``hay_conflicto_horario``. Past dates/times are never
    offered. Ranges from ``bloqueos_en_rango`` are subtracted too.
    ``excluir_turno_id``: appointment being edited, its own slot counts as free.
    ``duracion_minutos``: slot length (default: the psychologist's current
    one); a patient moving an appointment keeps its own duration.
    """
    hoy = timezone.localdate()
    dias = {}
    fecha = desde
    while fecha <= hasta:
        dias[fecha] = []
        fecha += timedelta(days=1)

    duracion = duracion_minutos or psicologo.duracion_turno_minutos
    desde_efectivo = max(desde, hoy)
    if not 1 <= duracion <= 1440 or desde_efectivo > hasta:
        return dias

    bloques_por_dia = defaultdict(list)
    for dia_semana, inicio, fin in Horario.objects.filter(
        psicologo=psicologo
    ).values_list("dia_semana", "horaInicio", "horaFin"):
        bloques_por_dia[dia_semana].append((_minutos(inicio), _minutos(fin)))
    if not bloques_por_dia:
        return dias

    ocupados = intervalos_ocupados(
        psicologo, desde_efectivo, hasta, excluir_turno_id=excluir_turno_id
    )
    bloqueos = bloqueos_en_rango(psicologo, desde_efectivo, hasta)
    ahora = timezone.localtime().time().replace(tzinfo=None)

    fecha = desde_efectivo
    while fecha <= hasta:
        no_disponibles = [*ocupados.get(fecha, ()), *bloqueos.get(fecha, ())]
        libres = set()
        for inicio_bloque, fin_bloque in bloques_por_dia.get(fecha.weekday(), ()):
            inicio = inicio_bloque
            while inicio + duracion <= fin_bloque:
                hora_inicio = time(inicio // 60, inicio % 60)
                en_pasado = fecha == hoy and hora_inicio < ahora
                if not en_pasado and not _se_superpone(
                    inicio, inicio + duracion, no_disponibles
                ):
                    libres.add(hora_inicio)
                inicio += duracion
        dias[fecha] = sorted(libres)
        fecha += timedelta(days=1)
    return dias


def horarios_disponibles(psicologo, fecha):
    """Generate free start times inside the psychologist's working blocks."""
    if fecha < timezone.localdate():
        return []
    return disponibilidad_en_rango(psicologo, fecha, fecha)[fecha]


def rango_del_mes(primer_dia):
    """Return ``(first, last)`` dates of the month of ``primer_dia``."""
    primer_dia = primer_dia.replace(day=1)
    siguiente = (primer_dia + timedelta(days=32)).replace(day=1)
    return primer_dia, siguiente - timedelta(days=1)


# Meses que el selector de fecha del psicólogo puede consultar hacia atrás y
# hacia adelante del mes actual (los meses pasados solo sirven para mostrar
# turnos históricos en edición: no ofrecen horarios).
MESES_SELECTOR_ATRAS = 12
MESES_SELECTOR_ADELANTE = 24


def _sumar_meses(primer_dia, meses):
    indice = primer_dia.year * 12 + primer_dia.month - 1 + meses
    return date(indice // 12, indice % 12 + 1, 1)


def meses_permitidos_selector():
    """Return the first day of the first and last month the selector may ask."""
    actual = timezone.localdate().replace(day=1)
    return (
        _sumar_meses(actual, -MESES_SELECTOR_ATRAS),
        _sumar_meses(actual, MESES_SELECTOR_ADELANTE),
    )


def disponibilidad_del_mes(psicologo, primer_dia, excluir_turno_id=None):
    """Free slots of every day of a month as ``{"YYYY-MM-DD": ["HH:MM", ...]}``.

    Same constant number of queries as ``disponibilidad_en_rango``.
    """
    desde, hasta = rango_del_mes(primer_dia)
    dias = disponibilidad_en_rango(
        psicologo, desde, hasta, excluir_turno_id=excluir_turno_id
    )
    return {
        fecha.isoformat(): [hora.strftime("%H:%M") for hora in libres]
        for fecha, libres in dias.items()
    }


def ventana_agenda_publica():
    """Return the (first, last) dates offered by the public agenda."""
    hoy = timezone.localdate()
    return hoy, hoy + timedelta(days=DIAS_AGENDA_PUBLICA - 1)


def username_para_email(email):
    """Create an available internal username based on an email address.

    Login is by email; the username only satisfies AbstractUser's unique
    field, so it is derived from the email's local part.
    """
    base = slugify(normalizar_email(email).partition("@")[0])[:130] or "usuario"
    username = base
    suffix = 1
    while Persona.objects.filter(username__iexact=username).exists():
        username = f"{base[:140]}-{suffix}"
        suffix += 1
    return username


MENSAJE_CUENTA_EXISTENTE = (
    "Ya existe una cuenta con ese mail. Iniciá sesión para reservar con tu cuenta."
)
MENSAJE_DNI_EXISTENTE = "Ya existe una cuenta con ese DNI."
# Staff: the email already has an account outside the psychologist's roster
# (another psychologist's patient, a professional, an account without
# profile...). One message for every case, so it never reveals the type of
# account nor anything else about it.
MENSAJE_EMAIL_YA_REGISTRADO = (
    "Ese mail ya tiene una cuenta en Psiquito. Si es tu paciente, compartile "
    "el link de tu agenda para que reserve y quede vinculado/a."
)
# Staff, "paciente nuevo": the email already belongs to a patient of the roster.
MENSAJE_PACIENTE_YA_EN_CARTERA = (
    "Ese mail ya es de un paciente de tu cartera. Elegilo en \"Paciente existente\"."
)
MENSAJE_PACIENTE_YA_NO_EN_CARTERA = (
    "Ese paciente no está en tu cartera. Elegí otro o agendalo como paciente nuevo."
)


def _crear_paciente(
    datos_paciente,
    email,
    mensaje_email_existente=MENSAJE_CUENTA_EXISTENTE,
    con_contrasena=True,
):
    """Create a patient account from validated reservation details.

    ``con_contrasena``: store the ``password_hash`` given in the data.
    Otherwise (public and staff bookings) the account is created with an
    unusable password and the patient defines it from the email they get.
    The phone is optional here: the staff form makes it mandatory.

    A concurrent request may create an account with the same email, DNI or
    username between validation and save. The insert runs in a savepoint so
    the outer transaction survives, and the IntegrityError is translated to
    ``CuentaExistente`` (email/DNI) or retried with a new username.
    """
    # DNI, género y fecha de nacimiento son opcionales.
    required_fields = ("nombre", "apellido")
    if con_contrasena:
        required_fields += ("password_hash",)
    if any(not datos_paciente.get(field) for field in required_fields):
        raise ValueError("Faltan datos obligatorios para crear la cuenta del paciente.")

    fecha_nacimiento = datos_paciente.get("fechaNacimiento") or None
    if isinstance(fecha_nacimiento, str):
        fecha_nacimiento = date.fromisoformat(fecha_nacimiento)

    email = normalizar_email(email)
    dni = normalizar_dni(datos_paciente.get("dni"))
    for _intento in range(3):
        paciente = Paciente(
            username=username_para_email(email),
            email=email,
            first_name=datos_paciente["nombre"].strip(),
            last_name=datos_paciente["apellido"].strip(),
            dni=dni,
            genero=datos_paciente.get("genero") or "",
            telefono=(datos_paciente.get("telefono") or "").strip(),
            fechaNacimiento=fecha_nacimiento,
        )
        if con_contrasena:
            paciente.password = datos_paciente["password_hash"]
        else:
            paciente.set_unusable_password()
        try:
            with transaction.atomic():
                paciente.save()
        except IntegrityError as exc:
            if Persona.objects.filter(email__iexact=email).exists():
                raise CuentaExistente(mensaje_email_existente) from exc
            if dni and Persona.objects.filter(dni=dni).exists():
                raise CuentaExistente(MENSAJE_DNI_EXISTENTE) from exc
            if Persona.objects.filter(username__iexact=paciente.username).exists():
                continue  # Username taken concurrently: generate another one.
            raise
        return paciente
    raise CuentaExistente("No se pudo crear la cuenta. Intentá nuevamente.")


def _crear_paciente_nuevo(psicologo, datos_paciente, ahora=None):
    """Create a NEW patient account for the professional; never reuse one.

    The only way the professional creates accounts: "Agregar paciente", an
    appointment and a series with a new patient. Call it inside
    ``transaction.atomic`` with the psychologist's row already locked
    (``select_for_update``).

    First the limit of new patients in the window (``LimiteAltasAlcanzado``,
    checked before looking up the email, so a professional at the limit
    learns nothing about which emails have an account); the alta is logged
    (``registrar_alta``) in the same transaction, so it is rolled back with
    the account if anything later fails.

    Existing patients are chosen explicitly (``paciente=``), never resolved
    by email, so an email that already has an account is always rejected: a
    patient of the roster -> ``MENSAJE_PACIENTE_YA_EN_CARTERA`` (pick them as
    existing); any other account -> ``MENSAJE_EMAIL_YA_REGISTRADO`` (not
    linked nor revealed). The account is created without a usable password
    (see ``_crear_paciente``): the patient defines it from the email they get.
    (Anonymous public bookings never create accounts here: see
    ``reservar_turno_publico``.)
    """
    ahora = ahora or timezone.now()
    exigir_limite_altas(psicologo, ahora)
    email = normalizar_email(datos_paciente["email"])
    if psicologo.pacientes.filter(email__iexact=email).exists():
        raise CuentaExistente(MENSAJE_PACIENTE_YA_EN_CARTERA)
    if existe_cuenta_con_email(email):
        raise CuentaExistente(MENSAJE_EMAIL_YA_REGISTRADO)
    paciente = _crear_paciente(
        datos_paciente,
        email,
        mensaje_email_existente=MENSAJE_EMAIL_YA_REGISTRADO,
        con_contrasena=False,
    )
    registrar_alta(psicologo, ahora)
    return paciente


def guardar_turno_con_paciente(
    psicologo,
    datos_turno,
    datos_paciente=None,
    instancia=None,
    validar_horario=False,
    paciente=None,
    paciente_de_cartera=False,
    reserva_online=False,
):
    """Create the patient if needed and atomically save their appointment.

    Two ways to say who the patient is:

    - ``paciente``: an existing account (its data is never modified). With
      ``paciente_de_cartera`` (staff choosing from their roster) it must
      still be in the roster under the lock, else ``PacienteFueraDeCartera``;
      otherwise (patient booking for themselves) it joins the roster.
    - ``datos_paciente``: data of a NEW patient, whose account is created
      (see ``_crear_paciente_nuevo``; staff only). It counts for the limit
      of new patients: ``LimiteAltasAlcanzado`` and nothing is created.

    Editing (``instancia``) without any of them keeps the current patient.
    An edited appointment is returned with ``estado_anterior``: its status
    read under the lock, right before saving (it may differ from the one the
    form was opened with, e.g. the patient cancelled it meanwhile).

    ``reserva_online``: a logged-in patient booking from the public agenda.
    Only then (never for the professional's appointments nor when editing)
    the booking may require a payment (``cobro_online``): the appointment is
    saved "pendiente_pago" with its "pendiente" ``Pago``, and the patient
    joins the roster only when the payment is approved.

    A patient not yet in the roster (a new account, or a logged-in patient
    booking online) needs room in the plan (``planes.services``): otherwise
    ``LimitePacientesAlcanzado``, with the message for the professional, or
    for the patient (``MENSAJE_SIN_CUPO_PACIENTE``) when ``reserva_online``.

    ``datos_turno["cobro_para_confirmar"]`` ("Cobrar para confirmar", staff
    only; absent = unchanged when editing, off when creating) is checked
    again under the lock (``CobroParaConfirmarNoDisponible``): only with the
    status "pendiente" (an appointment that already had it may also be
    cancelled), turning it on needs ``cobro_para_confirmar`` to give an
    amount, and it cannot change once the appointment has an approved or
    in-process payment. The returned appointment carries ``pedir_pago``:
    the patient must get the payment email now (it was just turned on, or
    an unpaid one moved to another date/time, which voids the old link).
    """
    if paciente is None and datos_paciente is None and instancia is None:
        raise ValueError("Se requiere un paciente o sus datos.")
    fecha = datos_turno["fecha"]
    hora = datos_turno["hora"]
    if isinstance(hora, str):
        hora = time.fromisoformat(hora)
    estado = datos_turno.get("estado", Turno.ESTADO_PENDIENTE)

    if instancia is None or (fecha, hora) != (instancia.fecha, instancia.hora):
        if fecha_hora_esta_en_pasado(fecha, hora):
            raise TurnoEnElPasado(
                "No se puede agendar un turno en una fecha u hora pasada."
            )

    psicologo_id = psicologo.pk
    # Defined before the transaction: the outer IntegrityError handler uses it
    # even when the error happens before the duration is resolved (None makes
    # hay_conflicto_horario fall back to the psychologist's default).
    duracion = None

    try:
        with transaction.atomic():
            psicologo = Psicologo.objects.select_for_update().get(pk=psicologo_id)
            # The patient's account must still be active (a concurrent baja
            # waits for us or already won): before any appointment lock.
            paciente_a_validar = _paciente_a_validar_al_guardar(
                paciente, datos_paciente, instancia, estado, fecha, hora
            )
            if paciente_a_validar is not None:
                bloquear_paciente_activo(
                    paciente_a_validar,
                    MENSAJE_CUENTA_NO_DISPONIBLE if reserva_online else MENSAJE_PACIENTE_NO_DISPONIBLE,
                )
            borrar_retenciones_vencidas(psicologo)
            if instancia is not None:
                instancia = Turno.objects.select_for_update().get(
                    pk=instancia.pk,
                    psicologo=psicologo,
                )
                estado_anterior = instancia.estado
            horario_igual = (
                instancia is not None
                and (fecha, hora) == (instancia.fecha, instancia.hora)
            )
            duracion = (
                instancia.duracion_minutos
                if horario_igual
                else psicologo.duracion_turno_minutos
            )
            if validar_horario:
                # Free slots already exclude appointments and blocks.
                if hora not in horarios_disponibles(psicologo, fecha):
                    raise TurnoNoDisponible(
                        "Ese horario ya no está disponible en la agenda del profesional."
                    )
            elif estado != Turno.ESTADO_CANCELADO and not horario_igual:
                # Staff booking by hand: anywhere except inside a block.
                # Appointments that already were there keep their time.
                bloqueo = bloqueo_en_horario(psicologo, fecha, hora, duracion)
                if bloqueo is not None:
                    raise TurnoNoDisponible(mensaje_horario_bloqueado(bloqueo))
            # Editing keeps the appointment's patient: it is never (re)added
            # to the roster (it may have been removed from it on purpose).
            paciente_de_instancia = paciente is None and datos_paciente is None
            if paciente_de_instancia:
                paciente = instancia.paciente
            elif paciente is None:
                paciente = _crear_paciente_nuevo(psicologo, datos_paciente)

            precio = datos_turno.get(
                "precio",
                psicologo.precio_turno or Decimal("0.00"),
            )
            cobro = None
            if reserva_online and instancia is None and estado != Turno.ESTADO_CANCELADO:
                cobro = cobro_online(psicologo, precio)

            tenia_cobro = instancia is not None and instancia.cobro_para_confirmar
            if reserva_online:
                cobro_confirmar = False
            elif "cobro_para_confirmar" in datos_turno:
                cobro_confirmar = bool(datos_turno["cobro_para_confirmar"])
            else:
                cobro_confirmar = tenia_cobro
            _validar_cobro_para_confirmar(
                psicologo, instancia, estado, precio, cobro_confirmar, tenia_cobro,
                horario_igual=horario_igual,
            )

            if (
                not paciente_de_instancia
                and not psicologo.pacientes.filter(pk=paciente.pk).exists()
            ):
                if paciente_de_cartera:
                    # Removed from the roster after the form was validated.
                    raise PacienteFueraDeCartera(MENSAJE_PACIENTE_YA_NO_EN_CARTERA)
                # A new patient: the plan's limit, under the lock. Checked
                # also for an online booking that must be paid (it joins the
                # roster when the payment is approved, and that is never
                # blocked: see ``confirmar_turno_pagado``).
                exigir_cupo_paciente(
                    psicologo,
                    paciente,
                    mensaje=MENSAJE_SIN_CUPO_PACIENTE if reserva_online else None,
                )
                if cobro is None:
                    psicologo.pacientes.add(paciente)

            if estado != Turno.ESTADO_CANCELADO and hay_conflicto_horario(
                psicologo,
                fecha,
                hora,
                excluir_turno_id=instancia.pk if instancia else None,
                estado=estado,
                duracion_minutos=duracion,
            ):
                raise TurnoNoDisponible(
                    "Ese horario se superpone con otro turno reservado."
                )

            turno = instancia or Turno()
            if instancia is not None and not horario_igual:
                # Moved to another day/time: the reminder must be sent again.
                turno.reconfirmacion_enviada_en = None
            turno.psicologo = psicologo
            turno.paciente = paciente
            turno.fecha = fecha
            turno.hora = hora
            turno.duracion_minutos = duracion
            turno.modalidad = datos_turno["modalidad"]
            turno.estado = estado
            turno.precio = precio
            turno.cobro_para_confirmar = cobro_confirmar
            if cobro is not None:
                _pasar_a_pendiente_pago(turno, cobro)
            try:
                with transaction.atomic():
                    turno.save()
            except IntegrityError as exc:
                raise TurnoNoDisponible(
                    "Ese horario acaba de ser reservado. Elegí otro horario disponible."
                ) from exc
            if cobro is not None:
                _crear_pago_de_reserva(turno, cobro)
            if tenia_cobro and not horario_igual:
                # Its payment link expired at the old start time.
                descartar_preferencias_del_turno(turno)

            if instancia is not None:
                turno.estado_anterior = estado_anterior
            turno.pedir_pago = (
                cobro_confirmar
                and estado == Turno.ESTADO_PENDIENTE
                and (not tenia_cobro or not horario_igual)
            )
            return turno
    except IntegrityError as exc:
        if estado != Turno.ESTADO_CANCELADO and hay_conflicto_horario(
            psicologo,
            fecha,
            hora,
            excluir_turno_id=instancia.pk if instancia else None,
            estado=estado,
            duracion_minutos=duracion,
        ):
            raise TurnoNoDisponible(
                "Ese horario acaba de ser reservado. Elegí otro horario disponible."
            ) from exc
        raise


def _paciente_a_validar_al_guardar(paciente, datos_paciente, instancia, estado, fecha, hora):
    """Id of the existing account ``guardar_turno_con_paciente`` must lock, or None.

    An explicit ``paciente`` always. When editing and keeping the
    appointment's patient, only if the result is an active appointment in
    the future (the professional may still close or cancel past or
    cancelled appointments of a closed account). A NEW account (``datos_paciente``)
    needs nothing. Read under the psychologist's lock: an appointment's
    patient only changes under it.
    """
    if paciente is not None:
        return paciente.pk
    if datos_paciente is not None or instancia is None:
        return None
    if estado not in ESTADOS_ACTIVOS or fecha_hora_esta_en_pasado(fecha, hora):
        return None
    return (
        Turno.objects.filter(pk=instancia.pk).values_list("paciente_id", flat=True).first()
    )


def _validar_cobro_para_confirmar(
    psicologo, instancia, estado, precio, cobro, tenia_cobro, horario_igual=True
):
    """Re-check "Cobrar para confirmar" under the lock (see ``guardar_turno_con_paciente``).

    An appointment with an approved or in-process payment keeps its value
    (and any status: it is paid). One that stays "Sin confirmar" at the
    same date/time cannot drop the charge while the patient has a live
    Mercado Pago link (``tiene_link_de_pago_activo``): paying it would leave
    a paid appointment still unconfirmed. Cancelling it, confirming it by
    hand or moving it (its stored link is discarded) is allowed; a payment
    arriving later is then "a devolver", approved with an email to the
    professional, or confirms it (``confirmar_turno_pagado``).
    """
    if instancia is not None and instancia.pagos.filter(
        estado__in=ESTADOS_PAGO_COBRO_CERRADO
    ).exists():
        if cobro != tenia_cobro:
            raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_YA_PAGADO)
        return
    if not cobro:
        if (
            tenia_cobro
            and horario_igual
            and estado == Turno.ESTADO_PENDIENTE
            and tiene_link_de_pago_activo(instancia)
        ):
            raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_LINK_ACTIVO)
        return
    cancela_uno_con_cobro = tenia_cobro and estado == Turno.ESTADO_CANCELADO
    if estado != Turno.ESTADO_PENDIENTE and not cancela_uno_con_cobro:
        raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_SOLO_SIN_CONFIRMAR)
    if not tenia_cobro:
        _monto, motivo = cobro_para_confirmar(psicologo, precio)
        if motivo:
            raise CobroParaConfirmarNoDisponible(motivo)


def actualizar_estado_turno(turno, nuevo_estado):
    """Change an appointment's status without double-booking its slot.

    Reactivating a cancelled appointment must not overlap another active one;
    otherwise ``TurnoNoDisponible`` is raised and the status is left unchanged.
    The returned appointment carries ``estado_anterior`` (read under the
    lock), so the caller knows whether it really was cancelled now.
    """
    mensaje = (
        "No se puede reactivar el turno: su horario se superpone con otro "
        "turno reservado."
    )
    try:
        with transaction.atomic():
            psicologo = Psicologo.objects.select_for_update().get(
                pk=turno.psicologo_id
            )
            if nuevo_estado in ESTADOS_ACTIVOS:
                # Reactivating a future appointment gives it back to its
                # patient: the account must still be active (locked before
                # the appointment, as in ``guardar_turno_con_paciente``).
                actual = (
                    Turno.objects.filter(pk=turno.pk, psicologo=psicologo)
                    .values("paciente_id", "estado", "fecha", "hora")
                    .first()
                )
                if (
                    actual is not None
                    and actual["estado"] not in ESTADOS_ACTIVOS
                    and actual["paciente_id"] is not None
                    and not fecha_hora_esta_en_pasado(actual["fecha"], actual["hora"])
                ):
                    bloquear_paciente_activo(actual["paciente_id"])
            borrar_retenciones_vencidas(psicologo)
            turno = Turno.objects.select_for_update().get(
                pk=turno.pk,
                psicologo=psicologo,
            )
            reactiva = (
                turno.estado == Turno.ESTADO_CANCELADO
                and nuevo_estado != Turno.ESTADO_CANCELADO
            )
            if reactiva and hay_conflicto_horario(
                psicologo,
                turno.fecha,
                turno.hora,
                excluir_turno_id=turno.pk,
                estado=nuevo_estado,
                duracion_minutos=turno.duracion_minutos,
            ):
                raise TurnoNoDisponible(mensaje)
            estado_anterior = turno.estado
            turno.estado = nuevo_estado
            turno.save(update_fields=["estado"])
            turno.estado_anterior = estado_anterior
    except IntegrityError as exc:
        raise TurnoNoDisponible(mensaje) from exc
    return turno


class TurnosAfectadosSinConfirmar(Exception):
    """Raised when a block overlaps active appointments not yet confirmed."""

    def __init__(self, turnos):
        self.turnos = turnos
        super().__init__(mensaje_turnos_afectados(len(turnos)))


def mensaje_turnos_afectados(cantidad):
    """Ask the psychologist to explicitly confirm saving over appointments."""
    if cantidad == 1:
        detalle = "1 turno activo"
    else:
        detalle = f"{cantidad} turnos activos"
    return (
        f"Este bloqueo se superpone con {detalle}. Revisalos y marcá "
        "\"Guardar igual\" para confirmar: no se cancelan ni se avisa a los pacientes."
    )


def guardar_bloqueo(
    psicologo, inicio, fin, motivo="", todo_el_dia=False, instancia=None,
    turnos_confirmados=(),
):
    """Create or update a block, under the psychologist's row lock.

    Overlapping active appointments are NOT cancelled; they must have been
    shown to and confirmed by the psychologist (``turnos_confirmados`` = their
    ids). The overlap is re-checked under the lock, so an appointment booked
    after the form was validated raises ``TurnosAfectadosSinConfirmar``
    instead of being silently left in conflict. Public bookings take the same
    lock before checking availability, so they cannot slip into a new block.

    When editing, appointments the block already overlapped (with its stored
    range) were accepted before and do not need a new confirmation: only the
    ones the new range adds do. ``Bloqueo.DoesNotExist`` is raised if the
    block was deleted meanwhile (or belongs to another psychologist).
    """
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
        if instancia is not None:
            bloqueo = Bloqueo.objects.select_for_update().get(
                pk=instancia.pk, psicologo=psicologo
            )
        else:
            bloqueo = Bloqueo(psicologo=psicologo)
        nuevos = turnos_nuevos_afectados(
            psicologo,
            inicio,
            fin,
            bloqueo_actual=bloqueo if instancia is not None else None,
        )
        if not {turno.pk for turno in nuevos} <= set(turnos_confirmados):
            raise TurnosAfectadosSinConfirmar(nuevos)
        bloqueo.inicio = inicio
        bloqueo.fin = fin
        bloqueo.motivo = (motivo or "").strip()
        bloqueo.todo_el_dia = todo_el_dia
        bloqueo.full_clean(exclude=("psicologo",))
        bloqueo.save()
    return bloqueo


# Bloqueos ya terminados que se siguen mostrando en la lista.
DIAS_BLOQUEOS_RECIENTES = 30


def listar_bloqueos(psicologo, ahora=None):
    """Upcoming/current blocks and the ones that ended in the last 30 days.

    Each block gets ``turnos_en_conflicto`` (active appointments overlapping
    it). Two queries: the blocks and the active appointments of their span.
    """
    ahora = ahora or timezone.now()
    bloqueos = list(
        Bloqueo.objects.filter(
            psicologo=psicologo,
            fin__gt=ahora - timedelta(days=DIAS_BLOQUEOS_RECIENTES),
        ).order_by("inicio", "pk")
    )
    for bloqueo in bloqueos:
        bloqueo.turnos_en_conflicto = []
    if bloqueos:
        desde = min(timezone.localtime(b.inicio).date() for b in bloqueos)
        hasta = max(timezone.localtime(b.fin).date() for b in bloqueos)
        turnos = Turno.objects.filter(
            psicologo=psicologo,
            estado__in=ESTADOS_ACTIVOS,
            fecha__range=(desde - timedelta(days=1), hasta),
        ).select_related("paciente").order_by("fecha", "hora", "idTurno")
        for turno in turnos:
            for bloqueo in bloqueos:
                if turno_en_conflicto(turno, (bloqueo,)):
                    bloqueo.turnos_en_conflicto.append(turno)
    return {
        "proximos": [b for b in bloqueos if b.fin > ahora],
        "recientes": [b for b in bloqueos if b.fin <= ahora][::-1],
    }


def rutina_semanal(psicologo):
    """Return the weekly routine: one entry per weekday (lunes..domingo).

    Each entry has the weekday number, its name and its blocks ordered by
    start time; an empty ``tramos`` list means the day is closed.
    """
    tramos = {dia: [] for dia, _ in Horario.DIA_SEMANA_CHOICES}
    for horario in Horario.objects.filter(psicologo=psicologo).order_by(
        "dia_semana", "horaInicio"
    ):
        tramos[horario.dia_semana].append(horario)
    return [
        {"dia_semana": dia, "nombre": nombre, "tramos": tramos[dia]}
        for dia, nombre in Horario.DIA_SEMANA_CHOICES
    ]


def actualizar_configuracion_turnos(
    psicologo, duracion_turno_minutos, precio_turno, horas_limite_cambios=None
):
    """Persist the default session duration and price and the change limit.

    ``horas_limite_cambios`` (None keeps the current one): hours before an
    appointment until which the patient can cancel or move it online.
    """
    psicologo.duracion_turno_minutos = duracion_turno_minutos
    psicologo.precio_turno = precio_turno
    campos = ["duracion_turno_minutos", "precio_turno"]
    if horas_limite_cambios is not None:
        psicologo.horas_limite_cambios = horas_limite_cambios
        campos.append("horas_limite_cambios")
    psicologo.save(update_fields=campos)
    return psicologo


def actualizar_slug_agenda(psicologo, slug):
    """Change the public-agenda slug; ``ValueError`` if another one took it."""
    psicologo.slug = slug
    try:
        with transaction.atomic():
            psicologo.save(update_fields=("slug",))
    except IntegrityError as exc:
        psicologo.refresh_from_db(fields=("slug",))
        raise ValueError("Ese link ya está en uso por otro profesional.") from exc
    return psicologo


def sugerir_slug_agenda(psicologo):
    """Free slug built from the psychologist's current name (not saved).

    ``None`` when the name gives no usable slug. The current slug counts as
    free, so a link that already matches the name is suggested unchanged.
    """
    base = slugify(f"{psicologo.first_name} {psicologo.last_name}")
    if len(base) < 3:
        return None
    return slug_disponible(base, excluir_pk=psicologo.pk)


# --- Perfil del psicólogo ---

PERFIL_YA_EXISTENTE = "Tu cuenta ya tiene un perfil asociado."


class PerfilEnConflicto(Exception):
    """Raised when profile data collides with another account.

    ``campo`` is the form field to attach the message to (None: whole form).
    """

    def __init__(self, campo, mensaje):
        self.campo = campo
        super().__init__(mensaje)


def _conflicto_de_perfil(persona_pk, matricula, dni=None):
    """Translate an IntegrityError of a profile save to ``PerfilEnConflicto``."""
    clave = clave_matricula(normalizar_matricula(matricula))
    if Psicologo.objects.filter(matricula_clave=clave).exclude(pk=persona_pk).exists():
        return PerfilEnConflicto("matricula", "Esa matrícula ya está registrada.")
    if dni and Persona.objects.filter(dni=dni).exclude(pk=persona_pk).exists():
        return PerfilEnConflicto("dni", MENSAJE_DNI_EXISTENTE)
    return PerfilEnConflicto(None, "No se pudieron guardar los datos. Intentá nuevamente.")


def actualizar_perfil_psicologo(psicologo, datos):
    """Save the psychologist's editable profile data.

    Only these columns are written (never email, password or slug): the
    public link stays the same even if the name changes.
    """
    psicologo.first_name = datos["nombre"]
    psicologo.last_name = datos["apellido"]
    psicologo.telefono = datos["telefono"]
    psicologo.matricula = normalizar_matricula(datos["matricula"])
    psicologo.dni = normalizar_dni(datos.get("dni"))
    psicologo.genero = datos.get("genero") or ""
    try:
        with transaction.atomic():
            psicologo.save(
                update_fields=(
                    "first_name", "last_name", "telefono", "matricula", "dni", "genero",
                )
            )
    except IntegrityError as exc:
        raise _conflicto_de_perfil(psicologo.pk, psicologo.matricula, psicologo.dni) from exc
    return psicologo


def puede_completar_perfil(persona):
    """Whether the account has neither a patient nor a psychologist profile."""
    return not (
        Paciente.objects.filter(pk=persona.pk).exists()
        or Psicologo.objects.filter(pk=persona.pk).exists()
    )


def completar_perfil_psicologo(persona, datos):
    """Create the psychologist profile of an existing account without one.

    Runs under the account's row lock. Only name, surname and phone are
    updated on the shared ``Persona`` row (never email nor password); the
    ``Psicologo`` row is inserted alone with ``save_base(raw=True)``, which
    skips re-saving the parent. Raises ``PerfilEnConflicto`` if the account
    already has a profile or the license number is taken.
    """
    with transaction.atomic():
        persona = Persona.objects.select_for_update().get(pk=persona.pk)
        if not puede_completar_perfil(persona):
            raise PerfilEnConflicto(None, PERFIL_YA_EXISTENTE)

        persona.first_name = datos["nombre"]
        persona.last_name = datos["apellido"]
        persona.telefono = datos["telefono"]
        persona.save(update_fields=("first_name", "last_name", "telefono"))

        matricula = normalizar_matricula(datos["matricula"])
        # save_base(raw=True) below skips Psicologo.save: set the key here.
        psicologo = Psicologo(matricula=matricula, matricula_clave=clave_matricula(matricula))
        for field in Persona._meta.concrete_fields:
            setattr(psicologo, field.attname, getattr(persona, field.attname))
        psicologo.persona_ptr_id = persona.pk
        psicologo.slug = generar_slug_psicologo(psicologo)
        base = psicologo.slug[: SLUG_MAX_LENGTH - 7].strip("-")
        for intento in range(1, SLUG_REINTENTOS + 1):
            try:
                with transaction.atomic():
                    psicologo.save_base(raw=True, force_insert=True)
            except IntegrityError as exc:
                if Psicologo.objects.filter(pk=persona.pk).exists():
                    raise PerfilEnConflicto(None, PERFIL_YA_EXISTENTE) from exc
                slug_tomado = Psicologo.objects.filter(slug=psicologo.slug).exists()
                if not slug_tomado or intento == SLUG_REINTENTOS:
                    raise _conflicto_de_perfil(persona.pk, psicologo.matricula) from exc
                psicologo.slug = f"{base}-{get_random_string(6, SLUG_ALFABETO_SUFIJO)}"
            else:
                break
        psicologo._state.adding = False
    return psicologo


# --- Links firmados para que el paciente responda la reconfirmación ---

ACCION_CONFIRMAR = "confirmar"
ACCION_CANCELAR = "cancelar"
ACCIONES_TURNO = (ACCION_CONFIRMAR, ACCION_CANCELAR)
SALT_ACCION_TURNO = "turnos.accion_turno"
# Tope absoluto de validez de un link, además de vencer al empezar el turno.
MAX_EDAD_TOKEN_SEGUNDOS = 60 * 24 * 60 * 60


class TokenAccionInvalido(Exception):
    """Raised when an action link is tampered, expired or no longer applies."""


MENSAJE_TURNO_REPROGRAMADO = (
    "El turno cambió de día u horario. Revisá el último mail que te enviamos."
)


def fecha_hora_firmada(turno):
    """Return the ``(fecha ISO, "HH:MM")`` pair that action tokens sign."""
    return turno.fecha.isoformat(), turno.hora.strftime("%H:%M")


def generar_token_accion(turno, accion):
    """Sign the appointment id, its date/time and the action for an email link.

    Date and time are included so a link stops working if the appointment is
    rescheduled (the patient would be answering for a time they never saw).

    The links of a "cobrar para confirmar" appointment ("pay to confirm"
    and its "No puedo ir") are sent when it is booked, maybe months ahead:
    they also sign ``"v"`` (the appointment's date), and are accepted past
    ``MAX_EDAD_TOKEN_SEGUNDOS`` until that day while the appointment still
    has the charge (they stop anyway when it starts or is rescheduled, see
    ``validar_token_accion``).
    """
    if accion not in ACCIONES_TURNO:
        raise ValueError(f"Acción desconocida: {accion}")
    fecha, hora = fecha_hora_firmada(turno)
    datos = {"t": turno.pk, "a": accion, "f": fecha, "h": hora}
    if turno.cobro_para_confirmar:
        datos["v"] = fecha
    return signing.dumps(datos, salt=SALT_ACCION_TURNO, compress=True)


def _datos_token_accion(token):
    """``(datos, extendido)`` of an action link (``signing`` errors propagate).

    Older than ``MAX_EDAD_TOKEN_SEGUNDOS`` it is still accepted when it
    signs a ``"v"`` date that has not passed (local time): then
    ``extendido`` is True and the caller must check the appointment still
    has the charge that justified it (``validar_token_accion``).
    """
    try:
        return (
            signing.loads(token, salt=SALT_ACCION_TURNO, max_age=MAX_EDAD_TOKEN_SEGUNDOS),
            False,
        )
    except signing.SignatureExpired:
        datos = signing.loads(token, salt=SALT_ACCION_TURNO)
        vence = datos.get("v") if isinstance(datos, dict) else None
        try:
            vigente = vence is not None and date.fromisoformat(vence) >= timezone.localdate()
        except (TypeError, ValueError):
            vigente = False
        if not vigente:
            raise
        return datos, True


def validar_token_accion(token, id_turno):
    """Return ``(turno, accion, fecha_hora)`` or raise ``TokenAccionInvalido``.

    The token must be authentic, not older than the absolute limit, belong to
    ``id_turno`` and match the appointment's current date/time. ``fecha_hora``
    is the signed ``(fecha ISO, "HH:MM")`` pair: pass it to
    ``responder_reconfirmacion`` so it is checked again under the row lock.
    A link older than the absolute limit, accepted only for the extended
    validity of a "cobrar para confirmar" appointment, has expired if the
    appointment no longer has that charge.
    """
    try:
        datos, extendido = _datos_token_accion(token)
    except signing.SignatureExpired as exc:
        raise TokenAccionInvalido("El link venció.") from exc
    except signing.BadSignature as exc:
        raise TokenAccionInvalido("El link no es válido.") from exc
    if (
        not isinstance(datos, dict)
        or datos.get("t") != id_turno
        or datos.get("a") not in ACCIONES_TURNO
    ):
        raise TokenAccionInvalido("El link no es válido.")
    turno = (
        Turno.objects.select_related("paciente", "psicologo")
        .filter(pk=id_turno)
        .first()
    )
    if turno is None:
        raise TokenAccionInvalido("El turno ya no existe.")
    if extendido and not turno.cobro_para_confirmar:
        raise TokenAccionInvalido("El link venció.")
    fecha_hora = (datos.get("f"), datos.get("h"))
    if fecha_hora_firmada(turno) != fecha_hora:
        raise TokenAccionInvalido(MENSAJE_TURNO_REPROGRAMADO)
    return turno, datos["a"], fecha_hora


# Resultados de responder_reconfirmacion (la vista elige el mensaje).
RESPUESTA_CONFIRMADO = "confirmado"
RESPUESTA_YA_CONFIRMADO = "ya_confirmado"
RESPUESTA_CANCELADO = "cancelado"
RESPUESTA_YA_CANCELADO = "ya_cancelado"
RESPUESTA_VENCIDO = "vencido"
RESPUESTA_NO_APLICA = "no_aplica"
# "Cobrar para confirmar": se confirma pagando, nunca con el link solo.
RESPUESTA_REQUIERE_PAGO = "requiere_pago"


def estado_respuesta_posible(turno, accion):
    """Return None if ``accion`` can be applied now, else the result code.

    Confirming a "cobrar para confirmar" appointment that is still pending
    is ``RESPUESTA_REQUIERE_PAGO``: it is confirmed only by its payment.
    """
    if turno.estado == Turno.ESTADO_CANCELADO:
        return RESPUESTA_YA_CANCELADO
    if fecha_hora_esta_en_pasado(turno.fecha, turno.hora):
        return RESPUESTA_VENCIDO
    if turno.estado in (*Turno.ESTADOS_CERRADOS, *ESTADOS_RETENCION):
        return RESPUESTA_NO_APLICA
    if accion == ACCION_CONFIRMAR and turno.estado == Turno.ESTADO_CONFIRMADO:
        return RESPUESTA_YA_CONFIRMADO
    if accion == ACCION_CONFIRMAR and requiere_pago_para_confirmar(turno):
        return RESPUESTA_REQUIERE_PAGO
    return None


def responder_reconfirmacion(turno, accion, fecha_hora):
    """Apply the patient's answer (confirm / cancel) idempotently.

    ``fecha_hora`` is the ``(fecha ISO, "HH:MM")`` signed in the link. It is
    compared again with the locked row, so an appointment rescheduled between
    validating the link and applying the answer raises
    ``TokenAccionInvalido`` instead of confirming/cancelling the new time.

    Returns ``(resultado, turno)``. Cancelling frees the slot (cancelled
    appointments do not reserve it). Repeating the same answer is harmless.
    """
    with transaction.atomic():
        turno = (
            Turno.objects.select_for_update(of=("self",))
            .select_related("paciente", "psicologo")
            .filter(pk=turno.pk)
            .first()
        )
        if turno is None:
            raise TokenAccionInvalido("El turno ya no existe.")
        if fecha_hora_firmada(turno) != tuple(fecha_hora):
            raise TokenAccionInvalido(MENSAJE_TURNO_REPROGRAMADO)
        resultado = estado_respuesta_posible(turno, accion)
        if resultado is not None:
            return resultado, turno
        if accion == ACCION_CONFIRMAR:
            turno.estado = Turno.ESTADO_CONFIRMADO
            resultado = RESPUESTA_CONFIRMADO
        else:
            turno.estado = Turno.ESTADO_CANCELADO
            resultado = RESPUESTA_CANCELADO
        turno.save(update_fields=["estado"])
    return resultado, turno


# Un turno reservado hace menos que esto no recibe el pedido de
# reconfirmación: quien acaba de reservar no necesita confirmar de nuevo.
ANTIGUEDAD_MINIMA_RECONFIRMACION = timedelta(hours=12)


def turnos_para_reconfirmar(fecha, ahora=None):
    """Pending appointments on ``fecha`` that have not been reminded yet.

    Appointments created less than ``ANTIGUEDAD_MINIMA_RECONFIRMACION`` ago
    are excluded.
    """
    ahora = ahora or timezone.now()
    return (
        Turno.objects.filter(
            fecha=fecha,
            estado=Turno.ESTADO_PENDIENTE,
            reconfirmacion_enviada_en__isnull=True,
            creado_en__lte=ahora - ANTIGUEDAD_MINIMA_RECONFIRMACION,
        )
        .select_related("paciente", "psicologo")
        .order_by("hora", "pk")
    )


def marcar_reconfirmacion_enviada(turno, momento):
    """Atomically claim the reminder; True only for the caller that claimed it.

    The conditional UPDATE makes two concurrent runs of the command unable to
    send the same reminder twice.
    """
    return (
        Turno.objects.filter(
            pk=turno.pk,
            estado=Turno.ESTADO_PENDIENTE,
            reconfirmacion_enviada_en__isnull=True,
        ).update(reconfirmacion_enviada_en=momento)
        == 1
    )


def desmarcar_reconfirmacion_enviada(turno, momento):
    """Release a claimed reminder whose email failed, to retry next run."""
    Turno.objects.filter(pk=turno.pk, reconfirmacion_enviada_en=momento).update(
        reconfirmacion_enviada_en=None
    )


# --- Reserva pública solo con email ---
#
# Todo email pasa por la verificación: se retiene el horario (Turno en estado
# "por_verificar" con ``retenido_hasta``) y se manda un mail al email
# tipeado. Recién al confirmar desde el link pasa a turno pendiente.
#
# - Email sin cuenta: la retención no tiene paciente y guarda lo tipeado
#   (nombre, apellido, teléfono); la cuenta se crea al confirmar.
# - Email de un paciente activo: la retención es suya; sus datos no se tocan.
# - Cualquier otra cuenta (profesional, inactiva, sin perfil...): se retiene
#   igual y su dueño recibe un mail neutro, sin link para confirmar.
# - Email nuevo o de un paciente que no está en la cartera, con la cartera
#   llena para el plan del profesional (``planes.services``): se retiene
#   igual y se manda un mail sin link que dice que el profesional no está
#   tomando pacientes nuevos. NO se rechaza en pantalla: eso revelaría si
#   el email es de un paciente de ese profesional.
#
# Las cuatro ramas son indistinguibles para quien reserva: mismos límites,
# misma pantalla y un mail en cada una (enviado tras el commit, así la
# latencia del SMTP tampoco las diferencia).

RETENCION_VERIFICACION = timedelta(minutes=30)
# Retenciones vigentes por email y psicólogo, por sesión y por IP y psicólogo.
MAX_RETENCIONES_POR_EMAIL = 3
MAX_RETENCIONES_POR_SESION = 3
MAX_RETENCIONES_POR_IP = 5
# Intervalo mínimo entre dos retenciones sin confirmar del mismo email con el
# mismo psicólogo.
ESPERA_REENVIO_VERIFICACION = timedelta(minutes=2)
# Tope de mails de verificación por email (todos los psicólogos).
MAX_MAILS_VERIFICACION_POR_HORA = 5
VENTANA_MAILS_VERIFICACION = timedelta(hours=1)
SALT_VERIFICAR_RESERVA = "turnos.verificar_reserva"

MENSAJE_EMAIL_NO_UTILIZABLE = (
    "No pudimos usar ese mail para reservar. Probá con otro o contactá al profesional."
)
MENSAJE_LIMITE_RETENCIONES = (
    "Ya tenés reservas esperando confirmación. Revisá tu mail y confirmalas "
    "(o esperá a que venzan) antes de reservar otro horario."
)
MENSAJE_LIMITE_IP = (
    "Hay demasiadas reservas esperando confirmación desde tu conexión. "
    "Confirmalas desde el mail o esperá a que venzan (30 minutos) antes de "
    "reservar otro horario."
)
MENSAJE_VERIFICACION_RECIENTE = (
    "Hace menos de 2 minutos enviamos un mail a esa dirección para confirmar una "
    "reserva con este profesional. Revisá tu casilla (y la carpeta de spam) o "
    "esperá un momento para volver a intentarlo."
)
MENSAJE_LIMITE_MAILS_HORA = (
    "Ya enviamos varios mails de confirmación a esa dirección en la última hora. "
    "Revisá tu casilla (y la carpeta de spam) o volvé a intentarlo más tarde."
)
MENSAJE_HORARIO_NO_DISPONIBLE = (
    "Ese horario ya no está disponible en la agenda del profesional."
)

# Tipo de email de una retención (decide qué mail se manda; la respuesta
# de la reserva es la misma para los cuatro).
RETENCION_EMAIL_NUEVO = "email_nuevo"
RETENCION_PACIENTE = "paciente"
RETENCION_EMAIL_NO_UTILIZABLE = "no_utilizable"
RETENCION_SIN_CUPO = "sin_cupo"

# Estados de una verificación por link (la vista elige el mensaje).
VERIFICACION_PENDIENTE = "pendiente"
VERIFICACION_CONFIRMADA = "confirmada"
VERIFICACION_CONFIRMADA_CUENTA_NUEVA = "confirmada_cuenta_nueva"
VERIFICACION_YA_CONFIRMADA = "ya_confirmada"
VERIFICACION_VENCIDA = "vencida"
VERIFICACION_NO_DISPONIBLE = "no_disponible"
VERIFICACION_EMAIL_NO_UTILIZABLE = "email_no_utilizable"
VERIFICACION_PROFESIONAL_INACTIVO = "profesional_inactivo"
# La cartera del profesional se llenó entre la reserva y la confirmación.
VERIFICACION_SIN_CUPO = "sin_cupo"
# Email verificado, pero el profesional cobra la reserva online: el turno
# queda "pendiente_pago" hasta que se apruebe el pago. "_cuenta_nueva": además
# se creó la cuenta ahora (sin contraseña): se le manda solo el link para
# crearla (``notificaciones.avisar_cuenta_creada``), sin "turno reservado".
VERIFICACION_PENDIENTE_PAGO = "pendiente_pago"
VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA = "pendiente_pago_cuenta_nueva"
VERIFICACIONES_PENDIENTE_PAGO = (
    VERIFICACION_PENDIENTE_PAGO,
    VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA,
)
VERIFICACIONES_EXITOSAS = (
    VERIFICACION_CONFIRMADA,
    VERIFICACION_CONFIRMADA_CUENTA_NUEVA,
    VERIFICACION_YA_CONFIRMADA,
)


class EmailNoUtilizable(Exception):
    """The email belongs to an account that cannot book as a patient."""


class ReservaLimitada(Exception):
    """Anti-abuse limit reached (holds per email/IP/session, resend, emails/hour)."""


class VerificacionInvalida(Exception):
    """A reservation-verification link is tampered or does not apply.

    ``psicologo_id`` (when the signed data is readable) lets the page link
    back to the agenda to pick another time.
    """

    def __init__(self, mensaje, psicologo_id=None):
        self.psicologo_id = psicologo_id
        super().__init__(mensaje)


def enmascarar_email(email):
    """``lucia@example.com`` -> ``l***@example.com`` (shown after booking)."""
    local, _, dominio = normalizar_email(email).partition("@")
    return f"{local[:1]}***@{dominio}"


def paciente_para_reserva_publica(email):
    """Resolve the email typed in the public booking.

    ``None``: no account uses it. A ``Paciente``: an active patient account.
    Any other account raises ``EmailNoUtilizable`` (generic message).
    """
    persona = (
        Persona.objects.select_related("paciente")
        .filter(email__iexact=normalizar_email(email))
        .order_by("pk")
        .first()
    )
    if persona is None:
        return None
    paciente = getattr(persona, "paciente", None)
    if paciente is None or not persona.is_active:
        raise EmailNoUtilizable(MENSAJE_EMAIL_NO_UTILIZABLE)
    return paciente


def clasificar_email_reserva(email):
    """Return ``(tipo, paciente or None)`` of the email of a public booking."""
    try:
        paciente = paciente_para_reserva_publica(email)
    except EmailNoUtilizable:
        return RETENCION_EMAIL_NO_UTILIZABLE, None
    if paciente is None:
        return RETENCION_EMAIL_NUEVO, None
    return RETENCION_PACIENTE, paciente


def retenciones_vencidas(ahora=None):
    """Expired email-verification holds of every psychologist."""
    ahora = ahora or timezone.now()
    return Turno.objects.filter(
        Q(retenido_hasta__lte=ahora) | Q(retenido_hasta__isnull=True),
        estado=Turno.ESTADO_POR_VERIFICAR,
    )


def borrar_retenciones_vencidas(psicologo, ahora=None):
    """Delete the psychologist's expired email-verification holds.

    Called under the psychologist's row lock before inserting (or moving)
    an appointment: an expired hold already counts as free for
    availability, and must not keep the slot's UNIQUE taken either. Expired
    payment holds cannot be deleted (they have a ``Pago``): they are
    cancelled instead (``liberar_pagos_vencidos``). Other psychologists'
    expired holds are left to the ``limpiar_retenciones`` command: a booking
    only writes inside its own agenda.
    """
    retenciones_vencidas(ahora).filter(psicologo=psicologo).delete()
    liberar_pagos_vencidos(psicologo, ahora)


def pendientes_pago_vencidos(ahora=None):
    """Expired payment holds that can be released (all psychologists).

    Holds with a payment in process or approved are excluded: Mercado Pago
    decides those (see ``ESTADOS_PAGO_QUE_RETIENEN``).
    """
    ahora = ahora or timezone.now()
    return Turno.objects.filter(
        Q(retenido_hasta__lte=ahora) | Q(retenido_hasta__isnull=True),
        estado=Turno.ESTADO_PENDIENTE_PAGO,
    ).exclude(pk__in=_turnos_con_pago_que_retiene())


DETALLE_PAGO_VENCIDO = "La retención del horario venció sin que se acreditara el pago."


# Orden de locks OBLIGATORIO en todo lo que toca turnos con pagos (reserva,
# barrido de vencidos, cancelación del paciente, confirmar_turno_pagado y el
# webhook de Mercado Pago): primero el psicólogo, después el turno, después
# sus pagos (``select_for_update`` en ese orden, dentro de una transacción).
# Tomarlos en otro orden puede trabar dos transacciones entre sí.


def _liberar_pendiente_pago(turno, estado_pago, origen, actor=None, detalle=""):
    """Cancel a payment hold (frees the slot) and move its pending payments.

    The caller holds the psychologist's and the appointment's locks; here
    the appointment's payments are locked (third in the lock order) and
    re-evaluated. If any is "en_proceso" or "aprobado" (it changed since
    the hold was selected) nothing is done and ``False`` is returned.
    Otherwise the appointment is cancelled and flagged as a released hold
    (never a real appointment), its "pendiente" payments go to
    ``estado_pago`` (others are left as they are) and ``True`` is returned.
    ``TransicionPagoInvalida`` propagates: callers run this in a savepoint.
    """
    pagos = list(turno.pagos.select_for_update().order_by("pk"))
    if any(pago.estado in ESTADOS_PAGO_QUE_RETIENEN for pago in pagos):
        return False
    turno.estado = Turno.ESTADO_CANCELADO
    turno.retencion_liberada = True
    turno.save(update_fields=["estado", "retencion_liberada"])
    for pago in pagos:
        if pago.estado == Pago.ESTADO_PENDIENTE:
            cambiar_estado_pago(pago, estado_pago, origen, actor=actor, detalle=detalle)
    return True


def liberar_pagos_vencidos(psicologo=None, ahora=None, dry_run=False):
    """Release expired payment holds: appointment cancelled, payment "vencido".

    A hold with a ``Pago`` is never deleted (PROTECT): it is cancelled
    (frees the slot's UNIQUE, which skips cancelled rows) and flagged with
    ``retencion_liberada``; its "pendiente" payments become "vencido"
    (origin "vencimiento", with an audit event). Holds with a payment "en
    proceso" or "aprobado" are not touched (``pendientes_pago_vencidos``).

    ``psicologo=None``: every psychologist (the ``limpiar_retenciones``
    command). Each psychologist is processed in its own transaction under
    their row lock (re-entrant when the caller already holds it); the holds
    and then their payments are re-read locked there (lock order:
    psychologist, appointment, payment). A hold whose payment moved to "en
    proceso"/"aprobado" meanwhile is skipped. Each hold runs in its own
    savepoint: a ``TransicionPagoInvalida`` only skips that hold (logged to
    "pagos" with ids only) and never breaks the sweep nor the booking of
    someone else that triggered it. Returns how many holds were released
    (or would be, with ``dry_run``).
    """
    ahora = ahora or timezone.now()
    candidatos = pendientes_pago_vencidos(ahora)
    if psicologo is not None:
        candidatos = candidatos.filter(psicologo_id=psicologo.pk)
    if dry_run:
        return candidatos.count()
    liberados = 0
    for psicologo_id in sorted(set(candidatos.values_list("psicologo_id", flat=True))):
        with transaction.atomic():
            Psicologo.objects.select_for_update().filter(pk=psicologo_id).first()
            turnos = list(
                pendientes_pago_vencidos(ahora)
                .filter(psicologo_id=psicologo_id)
                .select_for_update()
                .order_by("pk")
            )
            for turno in turnos:
                try:
                    with transaction.atomic():
                        liberado = _liberar_pendiente_pago(
                            turno, Pago.ESTADO_VENCIDO, EventoPago.ORIGEN_VENCIMIENTO,
                            detalle=DETALLE_PAGO_VENCIDO,
                        )
                except TransicionPagoInvalida as exc:
                    logger_pagos.warning(
                        "No se liberó el turno %s: transición de pago inválida (%s -> %s).",
                        turno.pk, exc.estado_anterior, exc.estado_nuevo,
                    )
                    continue
                if liberado:
                    liberados += 1
    return liberados


def envios_verificacion_viejos(ahora=None):
    """Verification-email log entries outside the hourly-cap window."""
    ahora = ahora or timezone.now()
    return EnvioVerificacionReserva.objects.filter(
        creado_en__lte=ahora - VENTANA_MAILS_VERIFICACION
    )


def limpiar_datos_de_reservas(ahora=None, dry_run=False):
    """Delete expired holds (all psychologists) and old verification logs.

    Privacy: an expired hold still carries what a stranger typed (email,
    name, surname, phone) and the IP; ``borrar_retenciones_vencidas`` only
    runs when the same psychologist gets a new booking, so this sweep (the
    ``limpiar_retenciones`` command) bounds how long that data is kept.

    Safe without the psychologists' locks: an expired hold can no longer be
    confirmed (``confirmar_retencion`` re-checks the expiration under its
    row lock), and a hold confirmed meanwhile is no longer ``por_verificar``
    so the filtered DELETE skips it.

    Returns ``(holds, log entries)`` deleted (or that would be, with
    ``dry_run``).
    """
    ahora = ahora or timezone.now()
    retenciones = retenciones_vencidas(ahora)
    envios = envios_verificacion_viejos(ahora)
    if dry_run:
        return retenciones.count(), envios.count()
    with transaction.atomic():
        _total, por_modelo = retenciones.delete()
        cantidad_retenciones = por_modelo.get(Turno._meta.label, 0)
        cantidad_envios, _ = envios.delete()
    return cantidad_retenciones, cantidad_envios


def retenciones_vigentes(ahora=None):
    """Holds still waiting for the confirmation by email."""
    return Turno.objects.filter(
        estado=Turno.ESTADO_POR_VERIFICAR,
        retenido_hasta__gt=ahora or timezone.now(),
    )


def clave_ip_reserva(valor):
    """Per-IP limit key of an address, or ``None`` if it is not a valid IP.

    IPv4 as is. IPv6: its /64 network (``"2001:db8:1:2::/64"``), since one
    client usually gets a whole /64 and could rotate addresses inside it.
    An IPv4-mapped IPv6 (``::ffff:1.2.3.4``) counts as its IPv4.
    """
    try:
        ip = ipaddress.ip_address((valor or "").strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        return str(ip)
    # int() drops a zone id ("fe80::1%eth0").
    return str(ipaddress.IPv6Network((int(ip), 64), strict=False))


def verificar_limites_reserva(psicologo, email, ip, ahora):
    """Raise ``ReservaLimitada`` if a new hold would exceed an anti-abuse limit.

    The same checks for every kind of email, so a limit never reveals
    whether the email has an account. Only unconfirmed holds count for the
    resend interval and the per-email/IP limits (a confirmed one is already
    an appointment); the hourly cap counts every verification email sent.
    """
    sin_confirmar = retenciones_vigentes(ahora).filter(psicologo=psicologo)
    del_email = sin_confirmar.filter(reserva_email=email)
    if del_email.filter(creado_en__gt=ahora - ESPERA_REENVIO_VERIFICACION).exists():
        raise ReservaLimitada(MENSAJE_VERIFICACION_RECIENTE)
    if del_email.count() >= MAX_RETENCIONES_POR_EMAIL:
        raise ReservaLimitada(MENSAJE_LIMITE_RETENCIONES)
    if ip and sin_confirmar.filter(reserva_ip=ip).count() >= MAX_RETENCIONES_POR_IP:
        raise ReservaLimitada(MENSAJE_LIMITE_IP)
    if (
        EnvioVerificacionReserva.objects.filter(
            email=email, creado_en__gt=ahora - VENTANA_MAILS_VERIFICACION
        ).count()
        >= MAX_MAILS_VERIFICACION_POR_HORA
    ):
        raise ReservaLimitada(MENSAJE_LIMITE_MAILS_HORA)


def registrar_envio_verificacion(email, ahora=None):
    """Log one verification email and drop the entries outside the window."""
    ahora = ahora or timezone.now()
    envios_verificacion_viejos(ahora).delete()
    EnvioVerificacionReserva.objects.create(email=email, creado_en=ahora)


def reservar_turno_publico(psicologo, datos_turno, datos_paciente, ip=None, versiones_legales=None):
    """Anonymous public booking: hold the slot until the email confirms it.

    ``datos_paciente``: email, name, surname and (optional) phone typed in
    the form. ``ip``: per-IP limit key of the client (``clave_ip_reserva``;
    None skips that limit). ``versiones_legales``: the versions of the
    privacy policy and the terms the visitor accepted (``usuarios.legal.Versiones``),
    kept in the hold until it is confirmed.

    Under the psychologist's lock: expired holds are deleted, the
    anti-abuse limits are checked (``ReservaLimitada``), the slot must still
    be free (``TurnoNoDisponible``) and the email is resolved (see the
    section comment). No account is created nor modified, and nobody joins
    the roster here: that happens when confirming (``confirmar_retencion``).
    A new email or a patient outside the roster when the plan has no room
    for them (``planes.services.puede_agregar_paciente``) is held the same
    way, as ``RETENCION_SIN_CUPO``: never rejected on screen.

    Returns ``(retencion, tipo)``; ``tipo`` (``RETENCION_*``) only picks the
    email to send and must never change the response.
    """
    email = normalizar_email(datos_paciente.get("email"))
    nombre = (datos_paciente.get("nombre") or "").strip()
    apellido = (datos_paciente.get("apellido") or "").strip()
    if not (email and nombre and apellido):
        raise ValueError("Faltan datos obligatorios para la reserva.")
    fecha = datos_turno["fecha"]
    hora = datos_turno["hora"]
    if fecha_hora_esta_en_pasado(fecha, hora):
        raise TurnoEnElPasado("No se puede agendar un turno en una fecha u hora pasada.")
    ahora = timezone.now()
    try:
        with transaction.atomic():
            psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
            # The email's account, locked before any appointment row (the
            # order of ``bloquear_paciente_activo``): a concurrent baja either
            # committed (the email is resolved below, after this lock, and no
            # longer points to it) or waits and then deletes this hold.
            _tipo, previo = clasificar_email_reserva(email)
            if previo is not None:
                Persona.objects.select_for_update(of=("self",)).filter(pk=previo.pk).first()
            borrar_retenciones_vencidas(psicologo, ahora)
            verificar_limites_reserva(psicologo, email, ip, ahora)
            if hora not in horarios_disponibles(psicologo, fecha):
                raise TurnoNoDisponible(MENSAJE_HORARIO_NO_DISPONIBLE)
            # Only decides which email is sent: an account created after
            # this point is resolved again when confirming.
            tipo, paciente = clasificar_email_reserva(email)
            if tipo != RETENCION_EMAIL_NO_UTILIZABLE and not puede_agregar_paciente(
                psicologo, paciente
            ):
                # Full roster for a new patient: held anyway (same response)
                # and its email says so; checked again when confirming.
                tipo = RETENCION_SIN_CUPO
            turno = Turno(
                psicologo=psicologo,
                paciente=paciente,
                fecha=fecha,
                hora=hora,
                duracion_minutos=psicologo.duracion_turno_minutos,
                modalidad=datos_turno["modalidad"],
                estado=Turno.ESTADO_POR_VERIFICAR,
                precio=psicologo.precio_turno or Decimal("0.00"),
                retenido_hasta=ahora + RETENCION_VERIFICACION,
                reserva_email=email,
                reserva_ip=ip or None,
            )
            if versiones_legales is not None:
                turno.reserva_version_privacidad = versiones_legales.privacidad
                turno.reserva_version_terminos = versiones_legales.terminos
            if tipo == RETENCION_EMAIL_NUEVO:
                # The account is created with this data when confirming.
                turno.reserva_nombre = nombre
                turno.reserva_apellido = apellido
                turno.reserva_telefono = (datos_paciente.get("telefono") or "").strip()
            turno.save()
            registrar_envio_verificacion(email, ahora)
    except IntegrityError as exc:
        raise TurnoNoDisponible(
            "Ese horario acaba de ser reservado. Elegí otro horario disponible."
        ) from exc
    return turno, tipo


def generar_token_verificacion(turno):
    """Signed link data of a hold: id, psychologist and date/time."""
    fecha, hora = fecha_hora_firmada(turno)
    return signing.dumps(
        {"t": turno.pk, "p": turno.psicologo_id, "f": fecha, "h": hora},
        salt=SALT_VERIFICAR_RESERVA,
        compress=True,
    )


def validar_token_verificacion(token, id_turno):
    """Return ``(turno or None, psicologo_id, fecha_hora)`` of a valid link.

    The link expires with the hold (``RETENCION_VERIFICACION``); an expired
    or not applicable link raises ``VerificacionInvalida`` carrying the
    psychologist so the page can offer their agenda. ``turno`` is ``None``
    when the hold no longer exists (it expired and was cleaned up).
    """
    try:
        datos = signing.loads(
            token,
            salt=SALT_VERIFICAR_RESERVA,
            max_age=RETENCION_VERIFICACION.total_seconds(),
        )
        vencido = False
    except signing.SignatureExpired:
        # Authentic but old: read it only to offer the agenda link.
        datos = signing.loads(token, salt=SALT_VERIFICAR_RESERVA)
        vencido = True
    except signing.BadSignature as exc:
        raise VerificacionInvalida("El link no es válido.") from exc
    if not isinstance(datos, dict) or datos.get("t") != id_turno:
        raise VerificacionInvalida("El link no es válido.")
    psicologo_id = datos.get("p")
    if vencido:
        raise VerificacionInvalida(MENSAJES_VERIFICACION[VERIFICACION_VENCIDA], psicologo_id)
    turno = (
        Turno.objects.select_related("paciente", "psicologo")
        .filter(pk=id_turno, psicologo_id=psicologo_id)
        .first()
    )
    fecha_hora = (datos.get("f"), datos.get("h"))
    if turno is not None and fecha_hora_firmada(turno) != fecha_hora:
        raise VerificacionInvalida("El link no es válido.", psicologo_id)
    return turno, psicologo_id, fecha_hora


MENSAJES_VERIFICACION = {
    VERIFICACION_CONFIRMADA: (
        "¡Listo! Tu turno quedó reservado. Te enviamos un mail con el resumen."
    ),
    VERIFICACION_CONFIRMADA_CUENTA_NUEVA: (
        "¡Listo! Tu turno quedó reservado. Te enviamos un mail con el resumen "
        "y un link para crear tu contraseña."
    ),
    VERIFICACION_YA_CONFIRMADA: "Esta reserva ya estaba confirmada.",
    VERIFICACION_VENCIDA: (
        "La reserva venció: pasaron más de 30 minutos y el horario se liberó. "
        "Elegí un horario nuevo en la agenda."
    ),
    VERIFICACION_NO_DISPONIBLE: (
        "Ese horario ya no está disponible. Elegí otro en la agenda del profesional."
    ),
    VERIFICACION_EMAIL_NO_UTILIZABLE: MENSAJE_EMAIL_NO_UTILIZABLE,
    VERIFICACION_PROFESIONAL_INACTIVO: (
        "El profesional no está tomando reservas online en este momento, así que "
        "la reserva no se pudo confirmar."
    ),
    VERIFICACION_SIN_CUPO: (
        f"{MENSAJE_SIN_CUPO_PACIENTE} La reserva no se pudo confirmar y el "
        "horario se liberó."
    ),
    VERIFICACION_PENDIENTE_PAGO: (
        "Verificamos tu email. Para que el turno quede reservado falta el pago."
    ),
    VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA: (
        "Verificamos tu email. Para que el turno quede reservado falta el pago. "
        "Te enviamos un mail con un link para crear tu contraseña."
    ),
}


def cobro_online(psicologo, precio):
    """``(configuracion, monto)`` if an online booking must be paid, else ``None``.

    Only public bookings of patients ask for a payment (never appointments
    made by the professional). The amount comes from the psychologist's
    ``ConfiguracionCobro``. When the configuration asks for a payment but
    Mercado Pago is not configured (``MP_HABILITADO`` off) or the
    psychologist has no usable linked Mercado Pago account
    (``cuenta_utilizable_de``: the money would have nowhere to go), the
    booking goes on without payment (it is never blocked for this) and a
    warning is logged (only the psychologist's id).
    """
    configuracion = configuracion_de(psicologo)
    monto = configuracion.monto_a_cobrar(precio)
    if monto is None:
        return None
    if not settings.MP_HABILITADO:
        logger_pagos.warning(
            "El psicólogo %s cobra las reservas online pero Mercado Pago no está "
            "habilitado: la reserva sigue sin pago.",
            psicologo.pk,
        )
        return None
    if cuenta_utilizable_de(psicologo) is None:
        logger_pagos.warning(
            "El psicólogo %s cobra las reservas online pero no tiene una cuenta de "
            "Mercado Pago utilizable: la reserva sigue sin pago.",
            psicologo.pk,
        )
        return None
    return configuracion, monto


def _pasar_a_pendiente_pago(turno, cobro, ahora=None):
    """Set a booking as a payment hold (not saved) for ``cobro_online``'s result.

    The hold lasts the configuration's ``minutos_retencion`` from now.
    """
    configuracion, _monto = cobro
    turno.estado = Turno.ESTADO_PENDIENTE_PAGO
    turno.retenido_hasta = (ahora or timezone.now()) + timedelta(
        minutes=configuracion.minutos_retencion
    )


def _crear_pago_de_reserva(turno, cobro):
    """Create the "pendiente" payment of a payment hold (amount fixed now)."""
    configuracion, monto = cobro
    return crear_pago(turno, monto, configuracion.moneda)


# --- "Cobrar para confirmar": turnos que agenda el profesional ---
#
# Un turno agendado a mano con ``Turno.cobro_para_confirmar`` queda
# "pendiente" (sin confirmar) como cualquier otro: ocupa su horario y no
# tiene retención ni vencimiento. El paciente recibe un link firmado (el de
# "Confirmo" de ``responder_turno``) que, en vez de confirmar, lleva a pagar;
# el ``Pago`` "pendiente" se crea recién cuando toca pagar
# (``preparar_pago_para_confirmar``, monto de la configuración vigente) y,
# cuando Mercado Pago lo aprueba, ``confirmar_turno_pagado`` pasa el turno a
# "confirmado". Si nunca se paga, el turno sigue sin confirmar (no se cancela
# solo). Las series y las reservas públicas no usan esto.

MENSAJE_COBRO_MP_DESHABILITADO = (
    "Los cobros con Mercado Pago están deshabilitados en este sitio."
)
MENSAJE_COBRO_SIN_CUENTA_MP = (
    "Para cobrar, vinculá tu cuenta de Mercado Pago en \"Cobro online\"."
)
MENSAJE_COBRO_CUENTA_REVINCULAR = (
    "Tu cuenta de Mercado Pago necesita volver a vincularse (en \"Cobro online\") "
    "para cobrar."
)
MENSAJE_COBRO_SIN_PAGO = (
    "Tu cobro online está en \"Sin pago\": elegí una seña o el pago total en "
    "\"Cobro online\" para poder cobrar."
)
MENSAJE_COBRO_CONFIG_INCOMPLETA = (
    "Completá la configuración de cobro en \"Cobro online\": falta el monto o el "
    "porcentaje de la seña."
)
MENSAJE_COBRO_PRECIO_CERO = (
    "Con este precio no hay nada para cobrar: poné un precio mayor que $ 0."
)
MENSAJE_COBRO_SOLO_SIN_CONFIRMAR = (
    "\"Cobrar para confirmar\" solo se puede usar con el estado \"Sin confirmar\": "
    "el turno se confirma solo cuando el paciente paga. Elegí \"Sin confirmar\" "
    "o \"Sin cobrar\"."
)
MENSAJE_COBRO_YA_PAGADO = (
    "Este turno ya tiene un pago acreditado o en proceso: el cobro no se puede cambiar."
)
MENSAJE_COBRO_LINK_ACTIVO = (
    "El paciente ya tiene un link de pago de Mercado Pago activo para este turno: "
    "no se puede quitar el cobro mientras siga \"Sin confirmar\". Podés confirmarlo "
    "o cancelarlo, o esperar a que pase el turno."
)
# Para el paciente (link del mail y "Mis turnos").
MENSAJE_COBRO_TURNO_NO_PENDIENTE = "Este turno ya no está esperando un pago."
MENSAJE_COBRO_TURNO_PASADO = "Este turno ya pasó: no se puede pagar."
MENSAJE_COBRO_PAGO_EN_PROCESO = (
    "Mercado Pago está procesando tu pago. Cuando se acredite, el turno queda "
    "confirmado y te avisamos por mail."
)

# Pagos con los que el cobro de un turno ya no se puede cambiar (ni pedir otro).
ESTADOS_PAGO_COBRO_CERRADO = (Pago.ESTADO_APROBADO, Pago.ESTADO_EN_PROCESO)


class CobroParaConfirmarNoDisponible(Exception):
    """The "cobrar para confirmar" action cannot be done; ``str(exc)`` is for the user."""


def config_y_cuenta_de_cobro(psicologo):
    """``(ConfiguracionCobro, CuentaMercadoPago or None)`` of ``psicologo``, in one query.

    Without a saved configuration, an unsaved "sin_pago" one (like
    ``configuracion_de``).
    """
    fila = (
        Psicologo.objects.select_related("configuracion_cobro", "cuenta_mercadopago")
        .filter(pk=psicologo.pk)
        .first()
    )
    try:
        configuracion = fila.configuracion_cobro
    except (AttributeError, ConfiguracionCobro.DoesNotExist):
        configuracion = ConfiguracionCobro(
            psicologo_id=psicologo.pk, modo=ConfiguracionCobro.MODO_SIN_PAGO
        )
    try:
        cuenta = fila.cuenta_mercadopago
    except (AttributeError, CuentaMercadoPago.DoesNotExist):
        cuenta = None
    return configuracion, cuenta


def _configuracion_incompleta(configuracion):
    """A deposit mode without its amount / percentage (it can never charge anything)."""
    if configuracion.modo == ConfiguracionCobro.MODO_SENA_FIJA:
        return configuracion.monto_fijo is None or configuracion.monto_fijo <= 0
    if configuracion.modo == ConfiguracionCobro.MODO_SENA_PORCENTAJE:
        return configuracion.porcentaje is None or configuracion.porcentaje <= 0
    return False


def cobro_para_confirmar(psicologo, precio, datos_cobro=None):
    """``(monto, motivo)`` of charging a staff appointment to confirm it.

    Exactly one of both is ``None``: ``monto`` (from the psychologist's
    ``ConfiguracionCobro``: deposit or total, never chosen per appointment)
    when it can be charged; otherwise ``motivo``, a message for the
    professional (Mercado Pago disabled, no usable linked account, mode
    "sin_pago", or nothing to charge for that price). ``datos_cobro``: the
    result of ``config_y_cuenta_de_cobro`` if the caller already has it.
    Never logs: it runs on every render of the appointment form.
    """
    if not settings.MP_HABILITADO:
        return None, MENSAJE_COBRO_MP_DESHABILITADO
    configuracion, cuenta = datos_cobro or config_y_cuenta_de_cobro(psicologo)
    if cuenta is None:
        return None, MENSAJE_COBRO_SIN_CUENTA_MP
    if not cuenta.utilizable:
        return None, MENSAJE_COBRO_CUENTA_REVINCULAR
    if configuracion.modo == ConfiguracionCobro.MODO_SIN_PAGO:
        return None, MENSAJE_COBRO_SIN_PAGO
    if _configuracion_incompleta(configuracion):
        return None, MENSAJE_COBRO_CONFIG_INCOMPLETA
    monto = configuracion.monto_a_cobrar(precio)
    if monto is None:
        return None, MENSAJE_COBRO_PRECIO_CERO
    return monto, None


def cobro_para_confirmar_disponible(psicologo, precio):
    """The amount to charge to confirm a staff appointment of ``precio``, or ``None``."""
    monto, _motivo = cobro_para_confirmar(psicologo, precio)
    return monto


def estado_cobro_turno(turno):
    """Payment state of a "cobrar para confirmar" appointment, for the UI.

    ``None`` (it does not ask for a payment), ``Pago.ESTADO_APROBADO``
    (paid), ``Pago.ESTADO_EN_PROCESO`` (Mercado Pago is processing it) or
    ``Pago.ESTADO_PENDIENTE`` (not paid yet, whatever its attempts).
    """
    if not turno.cobro_para_confirmar or turno.pk is None:
        return None
    estados = set(turno.pagos.values_list("estado", flat=True))
    for estado in ESTADOS_PAGO_COBRO_CERRADO:
        if estado in estados:
            return estado
    return Pago.ESTADO_PENDIENTE


def anotar_cobro_pagado(turnos):
    """Annotate ``cobro_pagado`` (an approved payment) on an appointments queryset.

    For the "Pago pendiente" / "Pagado" labels of the professional's lists
    and calendar, without one query per appointment.
    """
    return turnos.annotate(
        cobro_pagado=Exists(
            Pago.objects.filter(turno_id=OuterRef("pk"), estado=Pago.ESTADO_APROBADO)
        )
    )


def tiene_link_de_pago_activo(turno, ahora=None):
    """Whether the patient may still pay ``turno`` with a Mercado Pago link already made.

    A payment that can still be paid ("pendiente", "rechazado", "cancelado")
    with a Checkout Pro preference, and the appointment not started (its
    preference expires at the start).
    """
    if turno is None or turno.pk is None:
        return False
    if inicio_turno(turno) <= (ahora or timezone.now()):
        return False
    return (
        turno.pagos.filter(estado__in=ESTADOS_PAGO_INICIABLES)
        .filter(~Q(mp_preference_id="") | ~Q(mp_init_point=""))
        .exists()
    )


def requiere_pago_para_confirmar(turno):
    """Whether confirming ``turno`` means paying it now (pending + "cobrar para confirmar")."""
    return turno.cobro_para_confirmar and turno.estado == Turno.ESTADO_PENDIENTE


def datos_pago_para_confirmar(turno, ahora=None, pagos=None, datos_cobro=None):
    """What the patient's payment page of a "cobrar para confirmar" appointment shows.

    A dict with ``monto`` (of the pending payment if there is one, else of
    the current configuration), ``es_sena``, ``pago_en_proceso``,
    ``pagado`` and ``motivo`` (why it cannot be paid now, for the patient;
    ``None`` if it can). No writes. For lists, ``pagos`` (the appointment's
    payments, newest first) and ``datos_cobro`` (``config_y_cuenta_de_cobro``
    of its professional) avoid the queries.
    """
    ahora = ahora or timezone.now()
    if pagos is None:
        pagos = list(turno.pagos.order_by("-creado_en", "-pk"))
    pago = elegir_pago_principal(pagos)
    datos = {
        "monto": None,
        "es_sena": False,
        "pago_en_proceso": pago is not None and pago.estado == Pago.ESTADO_EN_PROCESO,
        "pagado": pago is not None and pago.estado == Pago.ESTADO_APROBADO,
        "motivo": None,
    }
    if pago is not None and pago.estado in (
        *ESTADOS_PAGO_INICIABLES, *ESTADOS_PAGO_COBRO_CERRADO
    ):
        datos["monto"] = pago.monto
    else:
        datos["monto"], _motivo = cobro_para_confirmar(
            turno.psicologo, turno.precio, datos_cobro
        )
    if datos["monto"] is not None:
        datos["es_sena"] = not (turno.precio and datos["monto"] >= turno.precio)
    if datos["pagado"]:
        datos["motivo"] = MENSAJE_PAGO_APROBADO
    elif datos["pago_en_proceso"]:
        datos["motivo"] = MENSAJE_COBRO_PAGO_EN_PROCESO
    elif not requiere_pago_para_confirmar(turno):
        datos["motivo"] = MENSAJE_COBRO_TURNO_NO_PENDIENTE
    elif inicio_turno(turno) <= ahora:
        datos["motivo"] = MENSAJE_COBRO_TURNO_PASADO
    elif datos["monto"] is None or not settings.MP_HABILITADO:
        datos["motivo"] = MENSAJE_PROFESIONAL_SIN_COBRO
    return datos


def preparar_pago_para_confirmar(turno, fecha_hora=None, ahora=None):
    """The "pendiente" ``Pago`` to start for a "cobrar para confirmar" appointment.

    Under the locks (psychologist -> appointment -> its payments): the
    appointment must still be "pendiente" with ``cobro_para_confirmar``, not
    started, and (with ``fecha_hora``, the pair signed in the link) at the
    same date and time, else ``TokenAccionInvalido``. An approved or
    in-process payment -> ``CobroParaConfirmarNoDisponible``. The main
    payment is reused while it can be started again ("pendiente",
    "rechazado", "cancelado"); otherwise a new one is created with the
    amount and currency of the current configuration (fixed from now on).
    If the professional cannot charge now (``cobro_para_confirmar``) ->
    ``CobroParaConfirmarNoDisponible`` with ``MENSAJE_PROFESIONAL_SIN_COBRO``.
    Does not call Mercado Pago (``pagos.services.iniciar_pago`` does).
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=turno.psicologo_id)
        turno = (
            Turno.objects.select_for_update(of=("self",))
            .select_related("paciente")
            .filter(pk=turno.pk)
            .first()
        )
        if turno is None:
            raise TokenAccionInvalido("El turno ya no existe.")
        turno.psicologo = psicologo
        if fecha_hora is not None and fecha_hora_firmada(turno) != tuple(fecha_hora):
            raise TokenAccionInvalido(MENSAJE_TURNO_REPROGRAMADO)
        pagos = list(
            Pago.objects.select_for_update()
            .filter(turno_id=turno.pk)
            .order_by("-creado_en", "-pk")
        )
        principal = elegir_pago_principal(pagos)
        if principal is not None and principal.estado == Pago.ESTADO_APROBADO:
            raise CobroParaConfirmarNoDisponible(MENSAJE_PAGO_APROBADO)
        if principal is not None and principal.estado == Pago.ESTADO_EN_PROCESO:
            raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_PAGO_EN_PROCESO)
        if not requiere_pago_para_confirmar(turno):
            raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_TURNO_NO_PENDIENTE)
        if inicio_turno(turno) <= ahora:
            raise CobroParaConfirmarNoDisponible(MENSAJE_COBRO_TURNO_PASADO)
        if principal is not None and principal.estado in ESTADOS_PAGO_INICIABLES:
            return principal
        configuracion, cuenta = config_y_cuenta_de_cobro(psicologo)
        monto, motivo = cobro_para_confirmar(psicologo, turno.precio, (configuracion, cuenta))
        if monto is None:
            logger_pagos.info(
                "El turno %s pide pago para confirmar pero su profesional %s no puede "
                "cobrar ahora.",
                turno.pk, psicologo.pk,
            )
            raise CobroParaConfirmarNoDisponible(MENSAJE_PROFESIONAL_SIN_COBRO)
        return crear_pago(turno, monto, configuracion.moneda)


def estado_verificacion(turno, ahora=None):
    """What confirming the hold would do now (no writes).

    Used by the GET page of the link and again, under the locks, by
    ``confirmar_retencion``. A hold made for a patient must still resolve
    to that same active patient (``_paciente_sigue_siendo_del_email``).
    """
    ahora = ahora or timezone.now()
    if turno is None:
        return VERIFICACION_VENCIDA
    if turno.estado in (
        Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO, *Turno.ESTADOS_CERRADOS
    ):
        return VERIFICACION_YA_CONFIRMADA
    if turno.estado == Turno.ESTADO_PENDIENTE_PAGO:
        # Already verified: waiting for the payment (or expired without it).
        vigente = Turno.objects.filter(
            q_pendiente_pago_vigente(ahora), pk=turno.pk
        ).exists()
        return VERIFICACION_PENDIENTE_PAGO if vigente else VERIFICACION_VENCIDA
    if turno.estado != Turno.ESTADO_POR_VERIFICAR:
        return VERIFICACION_NO_DISPONIBLE
    if not turno.psicologo.is_active:
        return VERIFICACION_PROFESIONAL_INACTIVO
    if (
        turno.retenido_hasta is None
        or turno.retenido_hasta <= ahora
        or fecha_hora_esta_en_pasado(turno.fecha, turno.hora)
    ):
        return VERIFICACION_VENCIDA
    libres = disponibilidad_en_rango(
        turno.psicologo, turno.fecha, turno.fecha, excluir_turno_id=turno.pk
    )[turno.fecha]
    if turno.hora not in libres:
        return VERIFICACION_NO_DISPONIBLE
    if turno.paciente_id is not None and not _paciente_sigue_siendo_del_email(turno):
        # The account was deactivated or its email changed since the hold:
        # the GET page already shows the generic message (no button).
        return VERIFICACION_EMAIL_NO_UTILIZABLE
    if not _hay_cupo_para_retencion(turno):
        return VERIFICACION_SIN_CUPO
    return VERIFICACION_PENDIENTE


def _hay_cupo_para_retencion(turno):
    """Whether the hold's patient could join the roster now (plan's limit).

    The hold's patient, or (email without account at booking time) the
    patient account that email resolves to now, if any (``None`` = a new
    account). An email that is no longer usable is left to
    ``_paciente_al_confirmar``. Under the psychologist's lock when called
    from ``confirmar_retencion``.
    """
    if turno.paciente_id is not None:
        candidato = turno.paciente
    else:
        tipo, candidato = clasificar_email_reserva(turno.reserva_email)
        if tipo == RETENCION_EMAIL_NO_UTILIZABLE:
            return True
    return puede_agregar_paciente(turno.psicologo, candidato)


def _paciente_al_confirmar(turno):
    """Patient of a hold made with an email that had no account.

    Resolved again now (under the psychologist's and the hold's locks):

    - still no account: it is created with the typed data, without a
      usable password -> ``(paciente, True)``;
    - a patient account was created meanwhile: it is used as is, its data
      is never modified -> ``(paciente, False)``;
    - any other account -> ``(None, False)``.

    A concurrent signup between the lookup and the insert surfaces as
    ``CuentaExistente``: the email is resolved once more with that account.
    """
    tipo, paciente = clasificar_email_reserva(turno.reserva_email)
    if tipo != RETENCION_EMAIL_NUEVO:
        return paciente, False
    datos = {
        "nombre": turno.reserva_nombre,
        "apellido": turno.reserva_apellido,
        "telefono": turno.reserva_telefono,
    }
    try:
        return _crear_paciente(datos, turno.reserva_email, con_contrasena=False), True
    except CuentaExistente:
        _tipo, paciente = clasificar_email_reserva(turno.reserva_email)
        return paciente, False


def _paciente_sigue_siendo_del_email(turno):
    """Whether a hold made for a patient can still be confirmed for them.

    Between the request and the click the account may have been deactivated
    or its email changed (and maybe reused by another account): the email
    must still resolve to that same active patient.
    """
    tipo, paciente = clasificar_email_reserva(turno.reserva_email)
    return (
        tipo == RETENCION_PACIENTE
        and paciente.pk == turno.paciente_id
        and paciente.is_active
        and normalizar_email(paciente.email) == normalizar_email(turno.reserva_email)
    )


def _registrar_aceptacion_de_reserva(turno, paciente):
    """The account created by confirming a hold: its first ``AceptacionLegal``.

    With the versions the visitor accepted in the public booking (stored in
    the hold) and the hold's creation as the date. Holds made before the
    legal texts existed have no versions: nothing is logged (the middleware
    asks for the acceptance at the first login).
    """
    if not (turno.reserva_version_privacidad and turno.reserva_version_terminos):
        return
    # Import diferido: usuarios (forms) importa este módulo.
    from usuarios.legal import Versiones, registrar_aceptacion
    from usuarios.models import AceptacionLegal

    registrar_aceptacion(
        paciente,
        AceptacionLegal.ORIGEN_RESERVA_PUBLICA,
        versiones=Versiones(turno.reserva_version_privacidad, turno.reserva_version_terminos),
        aceptada_en=turno.creado_en,
    )


def _bloquear_cuenta_de_retencion(turno_id):
    """Lock the ``Persona`` a hold would be confirmed for; its id, or None.

    The hold's patient, or (email without account at booking time) the
    patient account the email resolves to now. Only locks: whether that
    account can still get the appointment is decided by the usual checks
    (``estado_verificacion``), which run after this and see a baja that
    committed meanwhile. Called under the psychologist's lock, before the
    hold's row lock (a hold's patient only changes under that lock).
    """
    previo = (
        Turno.objects.filter(pk=turno_id, estado=Turno.ESTADO_POR_VERIFICAR)
        .values("paciente_id", "reserva_email")
        .first()
    )
    if previo is None:
        return None
    paciente_id = previo["paciente_id"]
    if paciente_id is None:
        tipo, paciente = clasificar_email_reserva(previo["reserva_email"])
        if tipo != RETENCION_PACIENTE:
            return None
        paciente_id = paciente.pk
    Persona.objects.select_for_update(of=("self",)).filter(pk=paciente_id).first()
    return paciente_id


def confirmar_retencion(turno, fecha_hora):
    """Turn a valid hold into a pending appointment (POST of the link).

    Under the psychologist's and the row's locks, re-checks the signed
    date/time, the psychologist, the expiration and the availability. A
    hold that cannot be confirmed is deleted (frees the slot right away),
    also when the psychologist's plan no longer has room for a new patient
    (``VERIFICACION_SIN_CUPO``, from ``estado_verificacion``: checked before
    any account is created). A hold without patient gets it now
    (``_paciente_al_confirmar``); one with patient must still match its
    email (``_paciente_sigue_siendo_del_email``, checked by
    ``estado_verificacion``), otherwise it is deleted with the generic
    not-usable message. On success the patient joins the roster and the typed booking data is
    cleared. Idempotent: a second POST returns ``VERIFICACION_YA_CONFIRMADA``.

    If the psychologist charges online bookings (``cobro_online``), the
    appointment becomes "pendiente_pago" instead, held for the
    configuration's minutes, and its "pendiente" ``Pago`` (amount and
    currency fixed now) is created in the same transaction. The account is
    created/linked the same way, but the patient joins the roster only when
    the payment is approved (``confirmar_turno_pagado``). Then the result is
    ``VERIFICACION_PENDIENTE_PAGO`` (also for a second POST while the hold
    is current), or ``VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA`` when the
    account was created now (the view emails only the password link).

    Returns ``(resultado, turno or None)``; ``VERIFICACION_CONFIRMADA_CUENTA_NUEVA``
    when the account was created now (its email carries the password link).
    """
    with transaction.atomic():
        Psicologo.objects.select_for_update().get(pk=turno.psicologo_id)
        # The account the hold would go to, locked BEFORE the hold (the order
        # of ``usuarios.bajas``: persona -> its rows; the patient's baja
        # deletes their holds). A concurrent baja either committed (then the
        # checks below see the anonymized account, or the hold is gone) or
        # waits and then sees the confirmed appointment.
        cuenta_bloqueada = _bloquear_cuenta_de_retencion(turno.pk)
        turno = (
            Turno.objects.select_for_update(of=("self",))
            .select_related("paciente", "psicologo")
            .filter(pk=turno.pk)
            .first()
        )
        if turno is not None and fecha_hora_firmada(turno) != tuple(fecha_hora):
            raise VerificacionInvalida("El link no es válido.", turno.psicologo_id)
        resultado = estado_verificacion(turno)
        if resultado != VERIFICACION_PENDIENTE:
            if turno is not None and turno.estado == Turno.ESTADO_POR_VERIFICAR:
                turno.delete()
                turno = None
            return resultado, turno

        resultado = VERIFICACION_CONFIRMADA
        if turno.paciente_id is None:
            paciente, cuenta_nueva = _paciente_al_confirmar(turno)
            if paciente is not None and not cuenta_nueva and paciente.pk != cuenta_bloqueada:
                # The email resolved to an account other than the one locked
                # above (created in between): lock it too and re-check it.
                try:
                    bloquear_paciente_activo(paciente.pk)
                except PacienteNoDisponible:
                    paciente = None
            if paciente is None:
                turno.delete()
                return VERIFICACION_EMAIL_NO_UTILIZABLE, None
            turno.paciente = paciente
            if cuenta_nueva:
                resultado = VERIFICACION_CONFIRMADA_CUENTA_NUEVA
                _registrar_aceptacion_de_reserva(turno, paciente)
        cobro = cobro_online(turno.psicologo, turno.precio)
        if cobro is None:
            turno.psicologo.pacientes.add(turno.paciente)
            turno.estado = Turno.ESTADO_PENDIENTE
        else:
            # The roster gets the patient when the payment is approved.
            _pasar_a_pendiente_pago(turno, cobro)
            resultado = (
                VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA
                if resultado == VERIFICACION_CONFIRMADA_CUENTA_NUEVA
                else VERIFICACION_PENDIENTE_PAGO
            )
        turno.reserva_email = ""
        turno.reserva_nombre = ""
        turno.reserva_apellido = ""
        turno.reserva_telefono = ""
        turno.reserva_ip = None
        turno.reserva_version_privacidad = ""
        turno.reserva_version_terminos = ""
        turno.save(
            update_fields=[
                "estado", "paciente", "retenido_hasta", "reserva_email",
                "reserva_nombre", "reserva_apellido", "reserva_telefono",
                "reserva_ip", "reserva_version_privacidad", "reserva_version_terminos",
            ]
        )
        if cobro is not None:
            _crear_pago_de_reserva(turno, cobro)
    return resultado, turno


# Resultados de confirmar_turno_pagado.
PAGO_TURNO_CONFIRMADO = "confirmado"
PAGO_TURNO_YA_CONFIRMADO = "ya_confirmado"
PAGO_TURNO_NO_DISPONIBLE = "no_disponible"
PAGO_TURNO_EXITOSOS = (PAGO_TURNO_CONFIRMADO, PAGO_TURNO_YA_CONFIRMADO)


def confirmar_turno_pagado(turno, pago=None, ahora=None):
    """Turn a payment hold into a confirmed appointment once its payment is approved.

    For the Mercado Pago notification (it never raises for a hold that
    cannot be confirmed). Locks in the mandatory order: psychologist, then
    the appointment, then ``pago`` if given (the webhook passes the payment
    it is processing; it is only locked here, its status is not checked nor
    changed). A ``pago`` of another appointment -> ``PAGO_TURNO_NO_DISPONIBLE``.
    Then:

    - "pendiente_pago" with the hold current, or expired but its slot still
      free (no other appointment or current hold overlaps it, no block, not
      in the past): it becomes "confirmado" (the payment already shows the
      patient will attend, so it is not asked to reconfirm the day before:
      ``turnos_para_reconfirmar`` only takes "pendiente") and the patient
      joins the roster -> ``PAGO_TURNO_CONFIRMADO``. No other field changes:
      confirming by the reconfirmation link only sets ``estado`` too;
    - "pendiente" with ``cobro_para_confirmar`` (a staff appointment that
      asked for the payment to confirm it): it becomes "confirmado" ->
      ``PAGO_TURNO_CONFIRMADO``. It never had a hold, so its slot is its
      own; the patient is not (re)added to the roster (they were in it when
      it was booked: if the professional removed them since, that stays);
    - already a real appointment (pending, confirmed, done, absent) ->
      ``PAGO_TURNO_YA_CONFIRMADO`` (idempotent, nothing changes);
    - anything else (cancelled / released, expired with the slot taken, the
      appointment no longer exists) -> ``PAGO_TURNO_NO_DISPONIBLE``: the
      caller must handle the payment (e.g. "a_devolver").

    Returns ``(resultado, turno or None)``. The payment itself is not
    touched here.

    After ``PAGO_TURNO_CONFIRMADO`` the caller (P4 webhook) sends
    ``notificaciones.avisar_reserva_publica(turno, cuenta_nueva=not
    turno.paciente.has_usable_password())``: an account created by the
    booking still has no password unless the patient already used the link
    sent when verifying (then the normal booking email is enough).
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().filter(pk=turno.psicologo_id).first()
        turno = (
            Turno.objects.select_for_update(of=("self",))
            .select_related("paciente")
            .filter(pk=turno.pk)
            .first()
        )
        if psicologo is None or turno is None:
            return PAGO_TURNO_NO_DISPONIBLE, turno
        pago_bloqueado = None
        if pago is not None:
            pago_bloqueado = (
                Pago.objects.select_for_update().filter(pk=pago.pk, turno_id=turno.pk).first()
            )
            if pago_bloqueado is None:
                return PAGO_TURNO_NO_DISPONIBLE, turno
        turno.psicologo = psicologo
        if requiere_pago_para_confirmar(turno) and turno.paciente_id is not None:
            turno.estado = Turno.ESTADO_CONFIRMADO
            turno.save(update_fields=["estado"])
            return PAGO_TURNO_CONFIRMADO, turno
        if (
            turno.estado == Turno.ESTADO_PENDIENTE
            and turno.paciente_id is not None
            and pago_bloqueado is not None
            and not pago_bloqueado.es_adicional
        ):
            # Defensa: el cobro se quitó mientras el paciente tenía un link de
            # pago vivo (p. ej. uno descartado al mover el turno). Pagó el
            # cobro de este turno: queda confirmado y vuelve a ser "cobrar
            # para confirmar" (así el profesional recibe el aviso de pago).
            logger_pagos.warning(
                "Pago %s del turno %s sin cobro para confirmar: se confirma igual.",
                pago_bloqueado.pk, turno.pk,
            )
            turno.estado = Turno.ESTADO_CONFIRMADO
            turno.cobro_para_confirmar = True
            turno.save(update_fields=["estado", "cobro_para_confirmar"])
            return PAGO_TURNO_CONFIRMADO, turno
        if turno.estado in (*ESTADOS_ACTIVOS, *Turno.ESTADOS_CERRADOS):
            return PAGO_TURNO_YA_CONFIRMADO, turno
        if turno.estado != Turno.ESTADO_PENDIENTE_PAGO or turno.paciente_id is None:
            return PAGO_TURNO_NO_DISPONIBLE, turno
        vigente = turno.retenido_hasta is not None and turno.retenido_hasta > ahora
        if not vigente and (
            fecha_hora_esta_en_pasado(turno.fecha, turno.hora)
            or bloqueo_en_horario(psicologo, turno.fecha, turno.hora, turno.duracion_minutos)
            or hay_conflicto_horario(
                psicologo, turno.fecha, turno.hora,
                excluir_turno_id=turno.pk,
                duracion_minutos=turno.duracion_minutos,
            )
        ):
            return PAGO_TURNO_NO_DISPONIBLE, turno
        # Never blocked by the plan's patient limit: the money already came
        # in (the limit was checked when the booking started and when the
        # email was verified). It may leave a Free roster above the limit.
        psicologo.pacientes.add(turno.paciente)
        turno.estado = Turno.ESTADO_CONFIRMADO
        turno.save(update_fields=["estado"])
    return PAGO_TURNO_CONFIRMADO, turno


# --- Series de sesiones recurrentes ---
#
# Una serie (``Serie``) genera turnos reales por adelantado: los finitos
# ("termina en fecha X" / "después de N sesiones") se generan todos al
# crearla; los "sin fin", hasta HORIZONTE_SERIES meses adelante, y el comando
# ``extender_series`` (cada hora o cada día) los va extendiendo para mantener
# ese horizonte. Las fechas que chocan con turnos, retenciones vigentes o
# bloqueos se omiten (nunca se pisa nada); las que caen fuera del horario de
# atención se generan igual (el psicólogo decide, con una advertencia).

# Meses hacia adelante que se generan las series sin fin.
HORIZONTE_SERIES = 6
# Tope de sesiones de una serie (y de cada tanda de extensión).
MAX_SESIONES_SERIE = 60
# La primera y la última fecha de una serie no pueden pasar de hoy + N años
# (evita fechas absurdas que desbordan los cálculos, p. ej. el año 9999).
ANIOS_MAXIMOS_SERIE = 5

TERMINA_FECHA = "fecha"
TERMINA_SESIONES = "sesiones"
TERMINA_NUNCA = "nunca"

CONFLICTO_PASADO = "pasado"
CONFLICTO_TURNO = "turno"
CONFLICTO_RETENCION = "retencion"
CONFLICTO_BLOQUEO = "bloqueo"


class SerieDemasiadoLarga(ValueError):
    """The series would have more than ``MAX_SESIONES_SERIE`` sessions."""


class SerieInvalida(Exception):
    """The series' dates cannot be planned (out of range, no sessions...)."""


def fecha_maxima_serie(hoy=None):
    """Latest first/last date a series may have (today + ANIOS_MAXIMOS_SERIE)."""
    return sumar_meses_a_fecha(hoy or timezone.localdate(), 12 * ANIOS_MAXIMOS_SERIE)


def mensaje_fecha_maxima_serie(hoy=None):
    return (
        f"Elegí una fecha hasta el {fecha_maxima_serie(hoy):%d/%m/%Y} "
        f"(como máximo {ANIOS_MAXIMOS_SERIE} años adelante)."
    )


def sumar_meses_a_fecha(fecha, meses, dia=None):
    """``fecha`` + ``meses`` keeping ``dia`` (default: fecha's day).

    When the day does not exist in the target month, the last day of that
    month is used (31/01 + 1 month -> 28/02 or 29/02).
    """
    dia = dia or fecha.day
    anio, mes = divmod(fecha.year * 12 + fecha.month - 1 + meses, 12)
    mes += 1
    return date(anio, mes, min(dia, calendar.monthrange(anio, mes)[1]))


def horizonte_series(hoy=None):
    """Last date generated for series without end (today + HORIZONTE_SERIES months)."""
    return sumar_meses_a_fecha(hoy or timezone.localdate(), HORIZONTE_SERIES)


def ocurrencia_serie(frecuencia, fecha_inicio, indice):
    """Date of the ``indice``-th session (0 = ``fecha_inicio``).

    Monthly sessions always use ``fecha_inicio``'s day (clamped to the
    month's last day), so they never drift after a short month.
    """
    if frecuencia == Serie.FRECUENCIA_SEMANAL:
        return fecha_inicio + timedelta(weeks=indice)
    if frecuencia == Serie.FRECUENCIA_QUINCENAL:
        return fecha_inicio + timedelta(weeks=2 * indice)
    if frecuencia == Serie.FRECUENCIA_MENSUAL:
        return sumar_meses_a_fecha(fecha_inicio, indice)
    raise ValueError(f"Frecuencia desconocida: {frecuencia}")


def fechas_de_serie(frecuencia, fecha_inicio, hasta, desde=None, limite=None):
    """Session dates in ``[desde or fecha_inicio, hasta]``, at most ``limite``."""
    indice = 0
    if desde is not None and desde > fecha_inicio:
        # Start near ``desde`` instead of walking from the first session.
        if frecuencia == Serie.FRECUENCIA_MENSUAL:
            indice = max(
                0,
                (desde.year - fecha_inicio.year) * 12
                + desde.month - fecha_inicio.month - 1,
            )
        else:
            paso = 7 if frecuencia == Serie.FRECUENCIA_SEMANAL else 14
            indice = (desde - fecha_inicio).days // paso
    fechas = []
    while True:
        fecha = ocurrencia_serie(frecuencia, fecha_inicio, indice)
        if fecha > hasta:
            break
        if desde is None or fecha >= desde:
            fechas.append(fecha)
            if limite is not None and len(fechas) >= limite:
                break
        indice += 1
    return fechas


def planificar_serie(frecuencia, fecha_inicio, termina, fecha_fin=None,
                     sesiones=None, hoy=None):
    """Dates of the first batch of a new series.

    Returns ``(fechas, fecha_fin, generada_hasta)``:

    - ``TERMINA_FECHA``: every session up to ``fecha_fin`` (inclusive).
    - ``TERMINA_SESIONES``: ``sesiones`` sessions of the rule (dates that are
      later omitted because of a conflict still count); ``fecha_fin`` is the
      last one.
    - ``TERMINA_NUNCA``: up to the horizon (at least the first session);
      ``fecha_fin`` is ``None``.

    More than ``MAX_SESIONES_SERIE`` sessions raise ``SerieDemasiadoLarga``.
    ``fecha_inicio`` (and ``fecha_fin`` when given) later than
    ``fecha_maxima_serie``, a date overflow or a plan without any session
    raise ``ValueError`` (forms show it as an error; ``crear_serie``
    translates it to ``SerieInvalida``).
    """
    maxima = fecha_maxima_serie(hoy)
    if fecha_inicio > maxima or (
        termina == TERMINA_FECHA and fecha_fin is not None and fecha_fin > maxima
    ):
        raise ValueError(mensaje_fecha_maxima_serie(hoy))
    try:
        if termina == TERMINA_SESIONES:
            if not sesiones or sesiones > MAX_SESIONES_SERIE:
                raise SerieDemasiadoLarga(mensaje_serie_demasiado_larga())
            fecha_fin = ocurrencia_serie(frecuencia, fecha_inicio, sesiones - 1)
            hasta = fecha_fin
        elif termina == TERMINA_FECHA:
            if fecha_fin is None:
                raise ValueError("Falta la fecha de fin de la serie.")
            hasta = fecha_fin
        elif termina == TERMINA_NUNCA:
            fecha_fin = None
            hasta = max(horizonte_series(hoy), fecha_inicio)
        else:
            raise ValueError(f"Fin de serie desconocido: {termina}")
        fechas = fechas_de_serie(
            frecuencia, fecha_inicio, hasta, limite=MAX_SESIONES_SERIE + 1
        )
    except OverflowError as exc:
        raise ValueError(mensaje_fecha_maxima_serie(hoy)) from exc
    if not fechas:
        raise ValueError("La serie no tiene ninguna sesión entre esas fechas.")
    if len(fechas) > MAX_SESIONES_SERIE:
        if termina != TERMINA_NUNCA:
            raise SerieDemasiadoLarga(mensaje_serie_demasiado_larga())
        fechas = fechas[:MAX_SESIONES_SERIE]
        hasta = fechas[-1]
    return fechas, fecha_fin, hasta


def mensaje_serie_demasiado_larga():
    return (
        f"Una serie puede tener como máximo {MAX_SESIONES_SERIE} sesiones. "
        "Elegí una fecha de fin anterior, menos sesiones o \"Sin fin\"."
    )


class AgendaEnMemoria:
    """Appointments, holds, blocks and working hours of a date range.

    Three queries in total, then every candidate date is checked in memory
    (``evaluar``). Same rules as single bookings: appointments overlap on
    the same date with half-open ``[inicio, fin)`` minutes (like
    ``hay_conflicto_horario``), blocks are compared as aware datetimes
    (like ``bloqueo_en_horario``), current holds (email verification or
    pending payment) take their slot. ``ocupar`` adds a session just planned, so the next ones (of
    the same or another series) see it.
    """

    def __init__(self, psicologo, desde, hasta, ahora=None):
        ahora = ahora or timezone.now()
        self.ocupados = defaultdict(list)
        for fecha, hora, duracion, estado in Turno.objects.filter(
            q_ocupa_horario(ahora),
            psicologo=psicologo,
            fecha__range=(desde, hasta),
        ).values_list("fecha", "hora", "duracion_minutos", "estado"):
            inicio = _minutos(hora)
            self.ocupados[fecha].append(
                (inicio, inicio + duracion, estado in ESTADOS_RETENCION)
            )
        # Sessions may cross midnight: blocks of the following day count too.
        self.bloqueos = list(
            _bloqueos_que_tocan(psicologo, desde, hasta + timedelta(days=1))
            .order_by("inicio", "pk")
            .values_list("inicio", "fin", "motivo")
        )
        self.tramos = defaultdict(list)
        for dia, inicio, fin in Horario.objects.filter(psicologo=psicologo).values_list(
            "dia_semana", "horaInicio", "horaFin"
        ):
            self.tramos[dia].append((_minutos(inicio), _minutos(fin)))

    def evaluar(self, fecha, hora, duracion):
        """Return ``(conflicto or None, detalle, fuera_de_horario)``."""
        inicio = _minutos(hora)
        fin = inicio + duracion
        fuera = not any(
            t_inicio <= inicio and fin <= t_fin
            for t_inicio, t_fin in self.tramos.get(fecha.weekday(), ())
        )
        if fecha_hora_esta_en_pasado(fecha, hora):
            return CONFLICTO_PASADO, "la fecha ya pasó", fuera
        choques = [
            es_retencion
            for o_inicio, o_fin, es_retencion in self.ocupados.get(fecha, ())
            if inicio < o_fin and o_inicio < fin
        ]
        if choques and not all(choques):
            return CONFLICTO_TURNO, "se superpone con otro turno", fuera
        if choques:
            return (
                CONFLICTO_RETENCION,
                "está retenido por una reserva online sin confirmar",
                fuera,
            )
        a_inicio, a_fin = intervalo_turno(fecha, hora, duracion)
        for b_inicio, b_fin, motivo in self.bloqueos:
            if b_inicio < a_fin and a_inicio < b_fin:
                detalle = "cae en un bloqueo de tu agenda"
                if motivo:
                    detalle += f" ({motivo})"
                return CONFLICTO_BLOQUEO, detalle, fuera
        return None, "", fuera

    def ocupar(self, fecha, hora, duracion):
        inicio = _minutos(hora)
        self.ocupados[fecha].append((inicio, inicio + duracion, False))


def previsualizar_serie(psicologo, fechas, hora, duracion_minutos=None, ahora=None):
    """What creating the series would do with each date (no writes).

    Returns one dict per date: ``fecha``, ``hora``, ``conflicto`` (None or
    ``CONFLICTO_*``), ``detalle``, ``fuera_de_horario`` and ``se_crea``.
    Constant number of queries (``AgendaEnMemoria``), whatever the dates.
    """
    duracion = duracion_minutos or psicologo.duracion_turno_minutos
    if not fechas:
        return []
    agenda = AgendaEnMemoria(psicologo, fechas[0], fechas[-1], ahora)
    filas = []
    for fecha in fechas:
        conflicto, detalle, fuera = agenda.evaluar(fecha, hora, duracion)
        if conflicto is None:
            agenda.ocupar(fecha, hora, duracion)
        filas.append(
            {
                "fecha": fecha,
                "hora": hora,
                "conflicto": conflicto,
                "detalle": detalle,
                "fuera_de_horario": fuera,
                "se_crea": conflicto is None,
            }
        )
    return filas


class ResultadoSerie:
    """Outcome of ``crear_serie``.

    ``omitidas``: ``(fecha, detalle)`` of the dates skipped now because of a
    conflict. ``cambiaron``: the subset that was free in the preview the
    psychologist confirmed (the agenda changed in between).
    """

    def __init__(self, serie, turnos, omitidas, cambiaron, paciente_nuevo):
        self.serie = serie
        self.turnos = turnos
        self.omitidas = omitidas
        self.cambiaron = cambiaron
        self.paciente_nuevo = paciente_nuevo


def crear_serie(
    psicologo,
    datos,
    paciente=None,
    datos_paciente=None,
    paciente_de_cartera=False,
    fechas_confirmadas=None,
):
    """Create a series and its first batch of appointments atomically.

    ``datos``: cleaned data of ``TurnoForm`` (``fecha``, ``hora``,
    ``modalidad``, ``estado``, ``precio``, ``repetir``, ``termina``,
    ``fecha_fin``, ``sesiones``). The patient is resolved as in
    ``guardar_turno_con_paciente`` (roster patient re-checked under the
    lock, or a NEW account from ``datos_paciente``).

    Everything runs under the psychologist's row lock and every date is
    re-checked there. ``fechas_confirmadas`` (the dates the preview said
    would be created): only those are created; any of them that is no longer
    free is skipped and reported in ``ResultadoSerie.cambiaron``. Past dates
    are never generated. If no date is left, nothing is created and
    ``TurnoNoDisponible`` is raised. Dates that cannot be planned
    (``planificar_serie``'s ``ValueError``) raise ``SerieInvalida``. A
    patient not yet in the roster needs room in the plan
    (``LimitePacientesAlcanzado``); a NEW account also counts for the limit
    of new patients (``LimiteAltasAlcanzado``, see ``_crear_paciente_nuevo``).
    No email is sent here (see ``notificaciones.avisar_serie_agendada``).
    """
    if paciente is None and datos_paciente is None:
        raise ValueError("Se requiere un paciente o sus datos.")
    estado = datos.get("estado") or Turno.ESTADO_PENDIENTE
    if estado not in ESTADOS_ACTIVOS:
        raise ValueError("Una serie solo puede crear turnos pendientes o confirmados.")
    frecuencia = datos["repetir"]
    hora = datos["hora"]
    try:
        fechas, fecha_fin, generada_hasta = planificar_serie(
            frecuencia,
            datos["fecha"],
            datos["termina"],
            fecha_fin=datos.get("fecha_fin"),
            sesiones=datos.get("sesiones"),
        )
    except SerieDemasiadoLarga:
        raise
    except (ValueError, OverflowError) as exc:
        raise SerieInvalida(str(exc)) from exc
    confirmadas = set(fechas_confirmadas) if fechas_confirmadas is not None else None

    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
        ahora = timezone.now()
        if paciente is not None:
            # Existing account: still active (see ``bloquear_paciente_activo``).
            bloquear_paciente_activo(paciente.pk)
        borrar_retenciones_vencidas(psicologo, ahora)
        paciente_nuevo = paciente is None
        if paciente_nuevo:
            # Limit of new patients and the alta: inside _crear_paciente_nuevo.
            paciente = _crear_paciente_nuevo(psicologo, datos_paciente, ahora)
            # The plan's limit (the new account and its alta are rolled back with it).
            exigir_cupo_paciente(psicologo, paciente)
            psicologo.pacientes.add(paciente)
        elif not psicologo.pacientes.filter(pk=paciente.pk).exists():
            if paciente_de_cartera:
                raise PacienteFueraDeCartera(MENSAJE_PACIENTE_YA_NO_EN_CARTERA)
            exigir_cupo_paciente(psicologo, paciente)
            psicologo.pacientes.add(paciente)

        duracion = psicologo.duracion_turno_minutos
        agenda = AgendaEnMemoria(psicologo, fechas[0], fechas[-1], ahora)
        a_crear, omitidas, cambiaron = [], [], []
        for fecha in fechas:
            if confirmadas is not None and fecha not in confirmadas:
                continue  # Shown as omitted in the preview.
            conflicto, detalle, _fuera = agenda.evaluar(fecha, hora, duracion)
            if conflicto is not None:
                omitidas.append((fecha, detalle))
                if confirmadas is not None:
                    cambiaron.append((fecha, detalle))
                continue
            agenda.ocupar(fecha, hora, duracion)
            a_crear.append(fecha)
        if not a_crear:
            raise TurnoNoDisponible(
                "Ninguna de las fechas de la serie está disponible: no se creó la serie."
            )

        precio = datos.get("precio")
        if precio is None:
            precio = psicologo.precio_turno or Decimal("0.00")
        serie = Serie.objects.create(
            psicologo=psicologo,
            paciente=paciente,
            frecuencia=frecuencia,
            fecha_inicio=datos["fecha"],
            hora=hora,
            duracion_minutos=duracion,
            modalidad=datos["modalidad"],
            precio=precio,
            fecha_fin=fecha_fin,
            generada_hasta=generada_hasta,
        )
        turnos = [
            Turno(
                psicologo=psicologo,
                paciente=paciente,
                serie=serie,
                fecha=fecha,
                hora=hora,
                duracion_minutos=duracion,
                modalidad=serie.modalidad,
                estado=estado,
                precio=precio,
            )
            for fecha in a_crear
        ]
        try:
            with transaction.atomic():
                # One INSERT; the roster was already checked above.
                Turno.objects.bulk_create(turnos)
        except IntegrityError as exc:
            raise TurnoNoDisponible(
                "Uno de los horarios acaba de ser reservado. Revisá las fechas e intentá de nuevo."
            ) from exc
    return ResultadoSerie(serie, turnos, omitidas, cambiaron, paciente_nuevo)


def series_para_extender(hoy=None):
    """Active series whose generated range is behind the horizon.

    Skipped (not extended): inactive series, series already generated up to
    their ``fecha_fin``, inactive psychologists or patients, and patients
    no longer in the psychologist's roster.
    """
    horizonte = horizonte_series(hoy)
    en_cartera = Psicologo.pacientes.through.objects.filter(
        psicologo_id=OuterRef("psicologo_id"), paciente_id=OuterRef("paciente_id")
    )
    return Serie.objects.filter(
        Q(fecha_fin__isnull=True) | Q(fecha_fin__gt=F("generada_hasta")),
        Exists(en_cartera),
        activa=True,
        generada_hasta__lt=horizonte,
        psicologo__is_active=True,
        paciente__is_active=True,
    )


class ResumenExtension:
    def __init__(self):
        self.series = 0
        self.creados = 0
        self.omitidos = []  # (serie_id, fecha, detalle)
        self.errores = 0


def extender_series(hoy=None):
    """Generate the sessions of active series up to the horizon. Idempotent.

    One transaction per psychologist, under their row lock: the series are
    re-read locked there (two concurrent runs cannot both extend one),
    conflicting dates are omitted and logged, and ``generada_hasta``
    advances so they are never retried. Queries are per psychologist (not
    per date): agenda in 3 queries, one bulk INSERT, one bulk UPDATE.
    Extended sessions are created pending (the day-before reconfirmation
    applies to them as to any appointment).
    """
    hoy = hoy or timezone.localdate()
    resumen = ResumenExtension()
    psicologo_ids = sorted(
        set(series_para_extender(hoy).values_list("psicologo_id", flat=True))
    )
    for psicologo_id in psicologo_ids:
        try:
            _extender_series_de(psicologo_id, hoy, resumen)
        except Exception:
            resumen.errores += 1
            logger.exception(
                "No se pudieron extender las series del psicólogo %s.", psicologo_id
            )
    return resumen


def _extender_series_de(psicologo_id, hoy, resumen):
    horizonte = horizonte_series(hoy)
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=psicologo_id)
        ahora = timezone.now()
        borrar_retenciones_vencidas(psicologo, ahora)
        series = list(
            series_para_extender(hoy)
            .filter(psicologo=psicologo)
            .select_for_update()
            .order_by("pk")
        )
        planes = []
        for serie in series:
            hasta = horizonte if serie.fecha_fin is None else min(serie.fecha_fin, horizonte)
            desde = max(serie.generada_hasta + timedelta(days=1), hoy)
            fechas = fechas_de_serie(
                serie.frecuencia, serie.fecha_inicio, hasta, desde=desde,
                limite=MAX_SESIONES_SERIE,
            )
            if len(fechas) == MAX_SESIONES_SERIE:
                hasta = fechas[-1]
            planes.append((serie, fechas, hasta))
        todas = [fecha for _, fechas, _ in planes for fecha in fechas]
        nuevos = []
        if todas:
            agenda = AgendaEnMemoria(psicologo, min(todas), max(todas), ahora)
            for serie, fechas, _hasta in planes:
                for fecha in fechas:
                    conflicto, detalle, _fuera = agenda.evaluar(
                        fecha, serie.hora, serie.duracion_minutos
                    )
                    if conflicto is not None:
                        resumen.omitidos.append((serie.pk, fecha, detalle))
                        logger.info(
                            "Serie %s: se omitió la sesión del %s %s (%s).",
                            serie.pk, fecha, serie.hora, detalle,
                        )
                        continue
                    agenda.ocupar(fecha, serie.hora, serie.duracion_minutos)
                    nuevos.append(
                        Turno(
                            psicologo=psicologo,
                            paciente_id=serie.paciente_id,
                            serie=serie,
                            fecha=fecha,
                            hora=serie.hora,
                            duracion_minutos=serie.duracion_minutos,
                            modalidad=serie.modalidad,
                            estado=Turno.ESTADO_PENDIENTE,
                            precio=serie.precio,
                        )
                    )
        for serie, _fechas, hasta in planes:
            serie.generada_hasta = max(serie.generada_hasta, hasta)
        if nuevos:
            Turno.objects.bulk_create(nuevos)
        if series:
            Serie.objects.bulk_update(series, ["generada_hasta"])
    resumen.series += len(series)
    resumen.creados += len(nuevos)


def turnos_cancelables_de_serie(serie, desde=None):
    """Future pending/confirmed appointments of the series (from ``desde``).

    Past appointments (date/time already passed) and done or cancelled ones
    are never touched.
    """
    ahora = timezone.localtime()
    hoy, hora_actual = ahora.date(), ahora.time().replace(tzinfo=None)
    turnos = Turno.objects.filter(serie=serie, estado__in=ESTADOS_ACTIVOS).filter(
        Q(fecha__gt=hoy) | Q(fecha=hoy, hora__gte=hora_actual)
    )
    if desde is not None:
        turnos = turnos.filter(fecha__gte=desde)
    return turnos.order_by("fecha", "hora", "idTurno")


def cancelar_serie(serie, desde=None):
    """End a series and cancel its future active appointments.

    Only pending/confirmed appointments whose date/time has not passed are
    cancelled (``turnos_cancelables_de_serie``); past, done and already
    cancelled ones are left as they are.

    - ``desde=None``: the whole series from now on. It becomes inactive and
      its ``fecha_fin`` is set to yesterday (if that is earlier), so it is
      never extended again; today's appointments not yet started are
      cancelled too.
    - ``desde=<date>``: "this one and the following". ``fecha_fin`` becomes
      the day before ``desde`` (if that is earlier than the current one) and
      the appointments from ``desde`` on are cancelled. A future ``desde``
      keeps the series active (its earlier sessions still belong to it);
      ``extender_series`` never generates past ``fecha_fin``. With ``desde``
      today or earlier the series becomes inactive.

    Returns ``(serie, cancelados)``: ``cancelados`` is the list of the
    appointments cancelled now (with their previous data, for the email to
    the patient). Under the psychologist's lock; ``Serie.DoesNotExist`` if
    the series is not theirs anymore.
    """
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=serie.psicologo_id)
        serie = Serie.objects.select_for_update().get(pk=serie.pk, psicologo=psicologo)
        hoy = timezone.localdate()
        if desde is None or desde <= hoy:
            serie.activa = False
        nuevo_fin = (desde or hoy) - timedelta(days=1)
        if serie.fecha_fin is None or nuevo_fin < serie.fecha_fin:
            serie.fecha_fin = nuevo_fin
        serie.save(update_fields=["activa", "fecha_fin"])
        # Rows locked: the patient's "No puedo ir" (which only locks its own
        # row) cannot change them between the SELECT and the UPDATE.
        cancelados = list(turnos_cancelables_de_serie(serie, desde).select_for_update())
        Turno.objects.filter(pk__in=[turno.pk for turno in cancelados]).update(
            estado=Turno.ESTADO_CANCELADO
        )
        for turno in cancelados:
            turno.estado_anterior = turno.estado
            turno.estado = Turno.ESTADO_CANCELADO
    return serie, cancelados


def series_activas(psicologo):
    """Active series of the psychologist with their next session (one query)."""
    ahora = timezone.localtime()
    hoy, hora_actual = ahora.date(), ahora.time().replace(tzinfo=None)
    proximos = (
        Turno.objects.filter(serie=OuterRef("pk"), estado__in=ESTADOS_ACTIVOS)
        .filter(Q(fecha__gt=hoy) | Q(fecha=hoy, hora__gte=hora_actual))
        .order_by("fecha", "hora")
    )
    return (
        Serie.objects.filter(psicologo=psicologo, activa=True)
        .filter(Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=hoy))
        .annotate(
            proxima_fecha=Subquery(proximos.values("fecha")[:1]),
            proxima_hora=Subquery(proximos.values("hora")[:1]),
        )
        .select_related("paciente")
        .order_by("paciente__last_name", "paciente__first_name", "pk")
    )


# --- Cambios del paciente desde "Mis turnos" ---
#
# El paciente logueado puede cancelar o cambiar de horario sus turnos
# pendientes o confirmados mientras falte MÁS de
# ``Psicologo.horas_limite_cambios`` horas para el inicio (0 = hasta que
# empieza). El límite se valida siempre en el servidor, bajo el lock del
# psicólogo; la pantalla solo decide qué botones mostrar.
#
# El "No puedo ir" del mail de reconfirmación (``responder_reconfirmacion``)
# NO aplica este límite: ese mail llega el día anterior y el paciente
# siempre tiene que poder avisar que no va (mejor que no presentarse).


class CambioNoPermitido(Exception):
    """The patient cannot cancel or move this appointment online (now)."""


MENSAJE_TURNO_NO_ACTIVO = "Este turno ya no está pendiente ni confirmado."
MENSAJE_TURNO_YA_PASO = "Este turno ya pasó."
MENSAJE_MISMO_HORARIO = (
    "Elegiste el mismo día, horario y modalidad que ya tenías. Elegí otro horario."
)
MENSAJE_PROFESIONAL_SIN_RESERVAS = (
    "El profesional no está tomando turnos online en este momento. Contactalo "
    "para cambiar el horario."
)


def mensaje_limite_cambios(psicologo):
    """"Para cambios con menos de X horas, contactá a tu profesional"."""
    return (
        f"Para cambios con menos de {psicologo.horas_limite_cambios} horas, "
        "contactá a tu profesional."
    )


def inicio_turno(turno):
    """Aware start of an appointment (stored as local date + time)."""
    return intervalo_turno(turno.fecha, turno.hora, turno.duracion_minutos)[0]


def limite_cambios_paciente(turno):
    """Moment from which the patient can no longer change ``turno`` online."""
    return inicio_turno(turno) - timedelta(hours=turno.psicologo.horas_limite_cambios)


def motivo_cambio_no_permitido(turno, ahora=None):
    """``None`` if the patient can cancel/move ``turno`` now, else why not.

    Allowed only for pending/confirmed appointments that have not started,
    while ``ahora`` is strictly before ``limite_cambios_paciente`` (exactly
    at the limit it is no longer allowed). Compared in local time.
    """
    if turno.estado not in ESTADOS_ACTIVOS:
        return MENSAJE_TURNO_NO_ACTIVO
    ahora = timezone.localtime(ahora or timezone.now())
    if timezone.localtime(inicio_turno(turno)) <= ahora:
        return MENSAJE_TURNO_YA_PASO
    if ahora >= timezone.localtime(limite_cambios_paciente(turno)):
        return mensaje_limite_cambios(turno.psicologo)
    return None


def motivo_reprogramacion_no_permitida(turno, ahora=None):
    """``None`` if the patient can move ``turno`` now, else why not.

    Same as ``motivo_cambio_no_permitido`` plus: the psychologist must be
    active (taking bookings). Cancelling does not require it.
    """
    motivo = motivo_cambio_no_permitido(turno, ahora)
    if motivo is not None:
        return motivo
    if not turno.psicologo.is_active:
        return MENSAJE_PROFESIONAL_SIN_RESERVAS
    return None


def anotar_cambios_paciente(turno, ahora=None):
    """Set ``turno.futuro_activo`` and ``turno.puede_cambiar`` for "Mis turnos".

    ``futuro_activo``: pending/confirmed and not started. ``puede_cambiar``:
    besides, outside the psychologist's change limit (buttons are shown);
    a future active appointment that cannot change shows the contact text.
    """
    motivo = motivo_cambio_no_permitido(turno, ahora)
    turno.puede_cambiar = motivo is None
    turno.futuro_activo = motivo is None or motivo not in (
        MENSAJE_TURNO_NO_ACTIVO, MENSAJE_TURNO_YA_PASO,
    )
    return turno


def turno_futuro_activo(turno, ahora=None, estado=None):
    """Pending/confirmed appointment that has not started yet.

    ``estado``: check this status instead of the current one (e.g. the one
    it had before being cancelled).
    """
    if (estado or turno.estado) not in ESTADOS_ACTIVOS:
        return False
    return inicio_turno(turno) > (ahora or timezone.now())


def _turno_del_paciente_bloqueado(turno, paciente, exigir_cuenta_activa=False):
    """Lock the psychologist and the patient's appointment (in a transaction).

    ``Turno.DoesNotExist`` if it is not the patient's (or a hold).
    ``exigir_cuenta_activa``: also lock the patient's account, in between
    (``bloquear_paciente_activo``; ``PacienteNoDisponible`` if it was closed).
    """
    psicologo = Psicologo.objects.select_for_update().get(pk=turno.psicologo_id)
    if exigir_cuenta_activa:
        bloquear_paciente_activo(paciente.pk, MENSAJE_CUENTA_NO_DISPONIBLE)
    turno = (
        turnos_reales()
        .select_for_update()
        .get(pk=turno.pk, paciente=paciente, psicologo=psicologo)
    )
    turno.psicologo = psicologo
    return turno


def cancelar_turno_paciente(turno, paciente, ahora=None):
    """The patient cancels one of their appointments from "Mis turnos".

    Under the psychologist's and the row's locks the change limit is
    re-checked (``CambioNoPermitido``). Cancelling frees the slot. For an
    appointment of a series only this session is cancelled: the series and
    its other sessions stay as they are. Returns the cancelled appointment.
    """
    with transaction.atomic():
        turno = _turno_del_paciente_bloqueado(turno, paciente)
        motivo = motivo_cambio_no_permitido(turno, ahora)
        if motivo is not None:
            raise CambioNoPermitido(motivo)
        turno.estado = Turno.ESTADO_CANCELADO
        turno.save(update_fields=["estado"])
    return turno


MENSAJE_PAGO_EN_PROCESO = (
    "Mercado Pago está procesando tu pago: esperá a que termine antes de "
    "cancelar la reserva."
)
MENSAJE_RESERVA_YA_NO_PENDIENTE_PAGO = "Esta reserva ya no está pendiente de pago."
MENSAJE_PAGO_CAMBIO_DE_ESTADO = (
    "El estado de tu pago acaba de cambiar y no pudimos cancelar la reserva. "
    "Revisá \"Mis turnos\" en unos minutos."
)
DETALLE_PAGO_CANCELADO_PACIENTE = "El paciente canceló la reserva antes de pagar."


def cancelar_pendiente_pago_paciente(turno, paciente):
    """The patient cancels a booking still waiting for the payment.

    Under the psychologist's, the row's and its payments' locks (in that
    order): the appointment must still be the patient's "pendiente_pago"
    and without a payment in process or approved; otherwise, or if a
    payment transition is not allowed, ``CambioNoPermitido``. It is
    cancelled and flagged as a released hold (frees the slot, it never was
    an appointment for the professional) and its "pendiente" payments
    become "cancelado" (origin "sistema", actor: the patient). Returns the
    cancelled appointment. ``Turno.DoesNotExist`` if it is not theirs.
    """
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=turno.psicologo_id)
        turno = Turno.objects.select_for_update().get(
            pk=turno.pk, paciente=paciente, psicologo=psicologo
        )
        turno.psicologo = psicologo
        if turno.estado != Turno.ESTADO_PENDIENTE_PAGO:
            raise CambioNoPermitido(MENSAJE_RESERVA_YA_NO_PENDIENTE_PAGO)
        try:
            with transaction.atomic():
                liberado = _liberar_pendiente_pago(
                    turno, Pago.ESTADO_CANCELADO, EventoPago.ORIGEN_SISTEMA,
                    actor=paciente, detalle=DETALLE_PAGO_CANCELADO_PACIENTE,
                )
        except TransicionPagoInvalida as exc:
            logger_pagos.warning(
                "No se canceló el turno %s: transición de pago inválida (%s -> %s).",
                turno.pk, exc.estado_anterior, exc.estado_nuevo,
            )
            raise CambioNoPermitido(MENSAJE_PAGO_CAMBIO_DE_ESTADO) from exc
        if not liberado:
            raise CambioNoPermitido(MENSAJE_PAGO_EN_PROCESO)
    return turno


def ventana_reprogramacion():
    """Dates the patient can move an appointment to (same as the public agenda)."""
    return ventana_agenda_publica()


def horarios_para_reprogramar(turno, desde=None, hasta=None, ahora=None):
    """``{fecha: [start times]}`` the patient can move ``turno`` to.

    Same psychologist, same duration as the appointment, inside the
    psychologist's working hours, without appointments, current holds nor
    blocks (``disponibilidad_en_rango``; the appointment's own slot counts
    as free), and starting more than ``horas_limite_cambios`` from now.
    Default range: ``ventana_reprogramacion``. Constant number of queries.
    """
    ventana_desde, ventana_hasta = ventana_reprogramacion()
    desde = max(desde or ventana_desde, ventana_desde)
    hasta = min(hasta or ventana_hasta, ventana_hasta)
    if desde > hasta:
        return {}
    minimo = (ahora or timezone.now()) + timedelta(
        hours=turno.psicologo.horas_limite_cambios
    )
    dias = disponibilidad_en_rango(
        turno.psicologo,
        desde,
        hasta,
        excluir_turno_id=turno.pk,
        duracion_minutos=turno.duracion_minutos,
    )
    return {
        fecha: [
            hora for hora in horas
            if intervalo_turno(fecha, hora, turno.duracion_minutos)[0] > minimo
        ]
        for fecha, horas in dias.items()
    }


def reprogramar_turno_paciente(turno, paciente, fecha, hora, modalidad, ahora=None):
    """The patient moves one of their appointments to another free slot.

    Same row (its id, price, duration and series stay): only date, time and
    modality change. It goes back to pending and the day-before
    reconfirmation is sent again (``reconfirmacion_enviada_en`` reset). An
    appointment of a series stays in it as an exception (the series never
    regenerates that date).

    Under the psychologist's lock: expired holds are deleted, the original
    appointment must still be changeable (``CambioNoPermitido``) and the new
    slot must be in ``horarios_para_reprogramar`` (appointments, current
    holds, blocks, past and the change limit; ``TurnoNoDisponible``).
    Returns the moved appointment with ``fecha_anterior``/``hora_anterior``.
    """
    if modalidad not in dict(Turno.MODALIDAD_CHOICES):
        raise ValueError(f"Modalidad desconocida: {modalidad}")
    if isinstance(hora, str):
        hora = time.fromisoformat(hora)
    ahora = ahora or timezone.now()
    try:
        with transaction.atomic():
            turno = _turno_del_paciente_bloqueado(turno, paciente, exigir_cuenta_activa=True)
            borrar_retenciones_vencidas(turno.psicologo, ahora)
            motivo = motivo_reprogramacion_no_permitida(turno, ahora)
            if motivo is not None:
                raise CambioNoPermitido(motivo)
            if (fecha, hora, modalidad) == (turno.fecha, turno.hora, turno.modalidad):
                raise CambioNoPermitido(MENSAJE_MISMO_HORARIO)
            libres = horarios_para_reprogramar(turno, fecha, fecha, ahora).get(fecha, [])
            if hora not in libres:
                raise TurnoNoDisponible(MENSAJE_HORARIO_NO_DISPONIBLE)

            fecha_anterior, hora_anterior = turno.fecha, turno.hora
            # "Cobrar para confirmar" ya pagado: el pago lo confirmó y sigue
            # confirmado. Si no está pagado, su link de pago venció con el
            # horario viejo (ver ``descartar_preferencias_del_turno``).
            pagado = turno.cobro_para_confirmar and turno.pagos.filter(
                estado__in=ESTADOS_PAGO_COBRO_CERRADO
            ).exists()
            turno.fecha = fecha
            turno.hora = hora
            turno.modalidad = modalidad
            if not pagado:
                turno.estado = Turno.ESTADO_PENDIENTE
            turno.reconfirmacion_enviada_en = None
            with transaction.atomic():
                turno.save(
                    update_fields=[
                        "fecha", "hora", "modalidad", "estado",
                        "reconfirmacion_enviada_en",
                    ]
                )
            if turno.cobro_para_confirmar and not pagado:
                descartar_preferencias_del_turno(turno)
    except IntegrityError as exc:
        raise TurnoNoDisponible(
            "Ese horario acaba de ser reservado. Elegí otro horario disponible."
        ) from exc
    turno.fecha_anterior = fecha_anterior
    turno.hora_anterior = hora_anterior
    return turno


# --- Obras sociales propias del psicólogo y fichas de sus pacientes ---
#
# Solo sirven para organizar a los pacientes (etiquetarlos y contarlos): no
# tienen que ver con precios ni cobros. Cada profesional carga las suyas; el
# mismo paciente puede tener una etiqueta distinta con cada profesional.

# Valor del filtro "Sin obra social" en la pantalla de pacientes.
FILTRO_SIN_OBRA_SOCIAL = "sin"
MENSAJE_OBRA_SOCIAL_DUPLICADA = "Ya tenés una obra social con ese nombre."
MENSAJE_OBRA_SOCIAL_VACIA = "Escribí el nombre de la obra social."
MENSAJE_OBRA_SOCIAL_NO_DISPONIBLE = "Esa obra social no existe o no es una de las tuyas."
MENSAJE_PACIENTE_AJENO = "Ese paciente no es uno de los tuyos."
# Tope de obras sociales propias por profesional (evita listas sin fin).
MAX_OBRAS_SOCIALES = 100
MENSAJE_OBRAS_SOCIALES_TOPE = (
    f"Llegaste al máximo de {MAX_OBRAS_SOCIALES} obras sociales. "
    "Eliminá alguna que no uses para agregar otra."
)


class ObraSocialInvalida(ValueError):
    """Raised when a health insurance name is empty or already used."""


class ObraSocialNoDisponible(Exception):
    """Raised when the health insurance does not exist or is another's."""


def pacientes_del_psicologo(psicologo):
    """The psychologist's patients: their roster plus anyone with real appointments.

    Appointments always add the patient to the roster, but the roster can be
    edited by hand (admin), so patients with appointments are included too.
    """
    en_cartera = Psicologo.pacientes.through.objects.filter(
        psicologo_id=psicologo.pk, paciente_id=OuterRef("pk")
    )
    con_turnos = turnos_reales().filter(
        psicologo_id=psicologo.pk, paciente_id=OuterRef("pk")
    )
    return Paciente.objects.filter(Exists(en_cartera) | Exists(con_turnos))


class PacienteConTurnosFuturos(Exception):
    """The patient cannot leave the roster: upcoming appointments or an active series."""


MENSAJE_QUITAR_PACIENTE_YA_QUITADO = "Ese paciente ya no estaba en tu lista de pacientes."


def mensaje_quitar_con_turnos(paciente):
    return (
        f"No se puede quitar a {paciente} de tus pacientes porque tiene turnos "
        "próximos o una serie activa con vos. Cancelalos primero y volvé a intentarlo."
    )


def tiene_turnos_futuros_o_serie(psicologo, paciente, ahora=None):
    """Whether the patient has an upcoming non-cancelled appointment or an active series.

    Upcoming = starts now or later. Counts every status that takes its slot
    (``q_ocupa_horario``: pending, confirmed, current holds and payment
    holds, "pendiente_pago" included); an active series counts even without
    upcoming sessions generated yet (as ``series_activas``).
    """
    ahora = ahora or timezone.now()
    local = timezone.localtime(ahora)
    hoy, hora_actual = local.date(), local.time().replace(tzinfo=None)
    turnos = (
        Turno.objects.filter(psicologo_id=psicologo.pk, paciente_id=paciente.pk)
        .filter(q_ocupa_horario(ahora))
        .filter(Q(fecha__gt=hoy) | Q(fecha=hoy, hora__gte=hora_actual))
    )
    series = Serie.objects.filter(
        psicologo_id=psicologo.pk, paciente_id=paciente.pk, activa=True
    ).filter(Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=hoy))
    return turnos.exists() or series.exists()


def quitar_paciente(psicologo, paciente, ahora=None):
    """Remove ``paciente`` from the psychologist's roster (``pacientes.remove``).

    Under the psychologist's lock (the one every booking path takes before
    adding to the roster). Raises ``PacienteFueraDeCartera`` if they were
    not in it, and ``PacienteConTurnosFuturos`` if they have upcoming
    appointments or an active series with the psychologist. Nothing else is
    touched: past appointments, the ``FichaPaciente`` (with its clinical
    notes, reachable from "Notas clínicas") and the account stay
    (with past appointments they keep showing in the patients page, see
    ``pacientes_del_psicologo``, but no longer count for the plan's limit).
    """
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
        if not psicologo.pacientes.filter(pk=paciente.pk).exists():
            raise PacienteFueraDeCartera(MENSAJE_QUITAR_PACIENTE_YA_QUITADO)
        if tiene_turnos_futuros_o_serie(psicologo, paciente, ahora):
            raise PacienteConTurnosFuturos(mensaje_quitar_con_turnos(paciente))
        psicologo.pacientes.remove(paciente)


def validar_nombre_obra_social(psicologo, nombre, excluir_pk=None):
    """Return the normalized name or raise ``ObraSocialInvalida``."""
    nombre = normalizar_nombre_obra_social(nombre)
    if not nombre:
        raise ObraSocialInvalida(MENSAJE_OBRA_SOCIAL_VACIA)
    repetidas = ObraSocialProfesional.objects.filter(
        psicologo_id=psicologo.pk, nombre_clave=clave_obra_social(nombre)
    )
    if excluir_pk is not None:
        repetidas = repetidas.exclude(pk=excluir_pk)
    if repetidas.exists():
        raise ObraSocialInvalida(MENSAJE_OBRA_SOCIAL_DUPLICADA)
    return nombre


def crear_obra_social(psicologo, nombre):
    """Create one of the psychologist's own health insurances.

    Unique per psychologist ignoring case and extra spaces; raises
    ``ObraSocialInvalida`` when the name is empty or already used (also if a
    concurrent request created it first: the UNIQUE decides).
    """
    nombre = validar_nombre_obra_social(psicologo, nombre)
    try:
        with transaction.atomic():
            # Bajo el lock del psicólogo: dos altas simultáneas no pasan el tope.
            Psicologo.objects.select_for_update().filter(pk=psicologo.pk).first()
            if (
                ObraSocialProfesional.objects.filter(psicologo_id=psicologo.pk).count()
                >= MAX_OBRAS_SOCIALES
            ):
                raise ObraSocialInvalida(MENSAJE_OBRAS_SOCIALES_TOPE)
            return ObraSocialProfesional.objects.create(
                psicologo=psicologo, nombre=nombre
            )
    except IntegrityError as exc:
        raise ObraSocialInvalida(MENSAJE_OBRA_SOCIAL_DUPLICADA) from exc


def renombrar_obra_social(obra_social, nombre):
    """Rename a health insurance (same rules as ``crear_obra_social``)."""
    nombre = validar_nombre_obra_social(
        obra_social.psicologo, nombre, excluir_pk=obra_social.pk
    )
    obra_social.nombre = nombre
    try:
        with transaction.atomic():
            obra_social.save(update_fields=["nombre"])
    except IntegrityError as exc:
        raise ObraSocialInvalida(MENSAJE_OBRA_SOCIAL_DUPLICADA) from exc
    return obra_social


def eliminar_obra_social(obra_social):
    """Delete a health insurance; its patients are left without one.

    Returns how many patients were labeled with it.
    """
    with transaction.atomic():
        # Bloqueada: una asignación concurrente espera y luego no la encuentra.
        bloqueada = (
            ObraSocialProfesional.objects.select_for_update()
            .filter(pk=obra_social.pk)
            .first()
        )
        if bloqueada is None:
            return 0
        etiquetados = bloqueada.fichas.count()
        bloqueada.delete()  # FichaPaciente.obra_social: SET_NULL.
    return etiquetados


def _ficha_paciente(psicologo, paciente):
    """Get or create the psychologist's file of the patient.

    A concurrent request may create it between the SELECT and the INSERT:
    the UNIQUE fails and the existing one is read (savepoint, no 500).
    """
    try:
        with transaction.atomic():
            ficha, _creada = FichaPaciente.objects.get_or_create(
                psicologo=psicologo, paciente=paciente
            )
    except IntegrityError:
        ficha = FichaPaciente.objects.get(psicologo=psicologo, paciente=paciente)
    return ficha


def asignar_obra_social_paciente(psicologo, paciente, obra_social):
    """Label one of the psychologist's patients (``obra_social=None`` removes it).

    Raises ``PacienteFueraDeCartera`` if the patient is not theirs and
    ``ObraSocialNoDisponible`` if the health insurance is another
    psychologist's (or was deleted meanwhile). The label only affects this
    psychologist's ``FichaPaciente``. A patient who closed their account
    (``dado_de_baja_en``) cannot be labelled again: ``PacienteFueraDeCartera``.
    """
    if not pacientes_del_psicologo(psicologo).filter(pk=paciente.pk).exists():
        raise PacienteFueraDeCartera(MENSAJE_PACIENTE_AJENO)
    if Paciente.objects.filter(pk=paciente.pk, dado_de_baja_en__isnull=False).exists():
        raise PacienteFueraDeCartera(MENSAJE_PACIENTE_DADO_DE_BAJA)
    with transaction.atomic():
        if obra_social is not None:
            # Bloqueada: no puede borrarse entre la validación y el guardado.
            obra_social = (
                ObraSocialProfesional.objects.select_for_update()
                .filter(pk=obra_social.pk, psicologo_id=psicologo.pk)
                .first()
            )
            if obra_social is None:
                raise ObraSocialNoDisponible(MENSAJE_OBRA_SOCIAL_NO_DISPONIBLE)
        ficha = _ficha_paciente(psicologo, paciente)
        ficha.obra_social = obra_social
        ficha.clean()
        ficha.save(update_fields=["obra_social"])
    return ficha


def agregar_paciente_nuevo(psicologo, datos_paciente, obra_social=None, ahora=None):
    """Create a NEW patient account and add it to the psychologist's roster.

    The "Agregar paciente" of the patients page: no appointment is booked.
    Same rules as a staff appointment with a new patient
    (``_crear_paciente_nuevo``): an email (or DNI) that already has an
    account is rejected (``CuentaExistente``) and the account has no usable
    password. Under the psychologist's lock, the plan must have room for one
    more patient (``LimitePacientesAlcanzado``) and the professional must be
    under their limit of new patients in the window
    (``LimiteAltasAlcanzado``); the alta is logged (``registrar_alta``) in
    the same transaction. ``obra_social`` (one of the psychologist's own,
    optional) labels the patient; if it was deleted meanwhile,
    ``ObraSocialNoDisponible`` and nothing is created. No email is sent here
    (``notificaciones.avisar_paciente_agregado``).
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
        exigir_cupo_paciente(psicologo)
        # Límite de altas y registro del alta: dentro de _crear_paciente_nuevo.
        paciente = _crear_paciente_nuevo(psicologo, datos_paciente, ahora)
        psicologo.pacientes.add(paciente)
        if obra_social is not None:
            asignar_obra_social_paciente(psicologo, paciente, obra_social)
        _marcar_invitacion(psicologo, paciente, ahora)
    return paciente


# Espera mínima entre dos invitaciones (mail para crear la contraseña) del
# mismo profesional al mismo paciente ("Reenviar invitación").
ESPERA_REENVIO_INVITACION = timedelta(minutes=10)
# Tope total de reenvíos por profesional (a cualquier paciente) en una
# ventana móvil: frena el uso de "Reenviar invitación" para mandar muchos
# mails. Aparte de la espera por paciente; no cuenta para el límite de altas.
MAX_REENVIOS_INVITACION = 30
VENTANA_REENVIOS_INVITACION = timedelta(hours=1)
MENSAJE_INVITACION_NO_APLICA = (
    "Este paciente ya creó su contraseña: puede entrar con su mail. Si la "
    "olvidó, que use \"Olvidé mi contraseña\"."
)
# Una sola respuesta para cualquier motivo (ya usó la cuenta, la usa con otro
# profesional...): no revela nada más de la cuenta.
MENSAJE_EMAIL_NO_CORREGIBLE = (
    "No se puede corregir el mail de esta cuenta: solo se puede mientras el "
    "paciente no la haya empezado a usar."
)
MENSAJE_EMAIL_IGUAL = "Ese ya es el mail del paciente."


MENSAJE_PACIENTE_DADO_DE_BAJA = (
    "Ese paciente dio de baja su cuenta: sus datos personales se borraron."
)


class InvitacionNoDisponible(Exception):
    """The invitation cannot be sent (or the email corrected) now (message for the professional)."""


def _marcar_invitacion(psicologo, paciente, ahora):
    """Remember when the professional last invited the patient (their ``FichaPaciente``)."""
    FichaPaciente.objects.filter(pk=_ficha_paciente(psicologo, paciente).pk).update(
        invitacion_enviada_en=ahora
    )


def _paciente_de_cartera_bloqueado(psicologo, paciente):
    """Lock the psychologist, then the patient (in this order); the patient must be in the roster.

    Call inside ``transaction.atomic``. Returns ``(psicologo, paciente)``
    fresh from the database.
    """
    psicologo = Psicologo.objects.select_for_update().get(pk=psicologo.pk)
    if not psicologo.pacientes.filter(pk=paciente.pk).exists():
        raise PacienteFueraDeCartera(MENSAJE_PACIENTE_AJENO)
    paciente = Paciente.objects.select_for_update().get(pk=paciente.pk)
    return psicologo, paciente


def texto_minutos(espera):
    """``timedelta`` -> "1 minuto" / "N minutos" (rounded up, at least 1)."""
    minutos = max(1, -(-int(espera.total_seconds()) // 60))
    return f"{minutos} {'minuto' if minutos == 1 else 'minutos'}"


def _exigir_tope_reenvios(psicologo, ahora):
    """Raise ``InvitacionNoDisponible`` if the professional used up the resends of the window.

    At most ``MAX_REENVIOS_INVITACION`` in ``VENTANA_REENVIOS_INVITACION``
    (moving). The message says when the next one is allowed (when enough of
    the resends inside the window leave it). Call it under the
    psychologist's lock.
    """
    en_ventana = list(
        ReenvioInvitacion.objects.filter(
            psicologo_id=psicologo.pk, enviado_en__gt=ahora - VENTANA_REENVIOS_INVITACION
        )
        .order_by("enviado_en")
        .values_list("enviado_en", flat=True)
    )
    if len(en_ventana) < MAX_REENVIOS_INVITACION:
        return
    libre_en = (
        en_ventana[len(en_ventana) - MAX_REENVIOS_INVITACION] + VENTANA_REENVIOS_INVITACION
    )
    raise InvitacionNoDisponible(
        f"Llegaste al máximo de {MAX_REENVIOS_INVITACION} reenvíos de invitación por "
        f"hora. Vas a poder reenviar otra en {texto_minutos(libre_en - ahora)}."
    )


def _registrar_reenvio(psicologo, ahora):
    """Log one resend and delete the professional's resends outside the window."""
    ReenvioInvitacion.objects.filter(
        psicologo_id=psicologo.pk, enviado_en__lte=ahora - VENTANA_REENVIOS_INVITACION
    ).delete()
    ReenvioInvitacion.objects.create(psicologo_id=psicologo.pk, enviado_en=ahora)


def reenviar_invitacion_paciente(psicologo, paciente, ahora=None):
    """Allow a new invitation email (link to create the password) to a roster patient.

    Only while the account has no usable password
    (``MENSAJE_INVITACION_NO_APLICA``) and at least
    ``ESPERA_REENVIO_INVITACION`` after the previous invitation of the same
    professional (``InvitacionNoDisponible``), and while the professional
    has not used up their resends of the window (``_exigir_tope_reenvios``,
    also ``InvitacionNoDisponible``). Not in the roster:
    ``PacienteFueraDeCartera``. Does not count for the limit of new
    patients (it logs a ``ReenvioInvitacion``, not an ``AltaPaciente``).
    Returns the patient; the caller sends the email
    (``notificaciones.avisar_paciente_agregado``).
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        psicologo, paciente = _paciente_de_cartera_bloqueado(psicologo, paciente)
        if paciente.has_usable_password():
            raise InvitacionNoDisponible(MENSAJE_INVITACION_NO_APLICA)
        ficha = _ficha_paciente(psicologo, paciente)
        anterior = ficha.invitacion_enviada_en
        if anterior is not None and ahora < anterior + ESPERA_REENVIO_INVITACION:
            falta = anterior + ESPERA_REENVIO_INVITACION - ahora
            raise InvitacionNoDisponible(
                "Ya le enviamos una invitación hace poco. Vas a poder reenviarla "
                f"en {texto_minutos(falta)}."
            )
        _exigir_tope_reenvios(psicologo, ahora)
        _registrar_reenvio(psicologo, ahora)
        _marcar_invitacion(psicologo, paciente, ahora)
    return paciente


def email_corregible(psicologo, paciente):
    """Whether the professional may correct the patient's email (read under the locks).

    Only an account that was never used: no usable password, never logged
    in, and no other professional has them in their roster or has real
    appointments with them.
    """
    if paciente.has_usable_password() or paciente.last_login is not None:
        return False
    otros = Psicologo.pacientes.through.objects.filter(paciente_id=paciente.pk).exclude(
        psicologo_id=psicologo.pk
    )
    if otros.exists():
        return False
    return not turnos_reales().filter(paciente_id=paciente.pk).exclude(
        psicologo_id=psicologo.pk
    ).exists()


def corregir_email_paciente(psicologo, paciente, email_nuevo, ahora=None):
    """Correct the email of a roster patient whose account was never used.

    Conditions in ``email_corregible`` (else ``InvitacionNoDisponible`` with
    one generic message). The new email follows the "Agregar paciente"
    rules: one of the roster's -> ``MENSAJE_PACIENTE_YA_EN_CARTERA``, any
    other account -> ``MENSAJE_EMAIL_YA_REGISTRADO`` (``CuentaExistente``,
    also if another request takes it meanwhile). It invites a new address,
    so it counts for the limit of new patients (``LimiteAltasAlcanzado``)
    and logs an alta. The internal username is regenerated from the new
    email (the mistyped one is not kept). The old invitation link stops
    working (Django's token depends on the email). Returns the patient; the
    caller sends the invitation to the new email.
    """
    ahora = ahora or timezone.now()
    email = normalizar_email(email_nuevo)
    with transaction.atomic():
        psicologo, paciente = _paciente_de_cartera_bloqueado(psicologo, paciente)
        if not email_corregible(psicologo, paciente):
            raise InvitacionNoDisponible(MENSAJE_EMAIL_NO_CORREGIBLE)
        if email == paciente.email:
            raise InvitacionNoDisponible(MENSAJE_EMAIL_IGUAL)
        # Antes de buscar el mail (como en _crear_paciente_nuevo): con el
        # límite agotado no se revela si un mail tiene cuenta.
        exigir_limite_altas(psicologo, ahora, correccion=True)
        if psicologo.pacientes.filter(email__iexact=email).exists():
            raise CuentaExistente(MENSAJE_PACIENTE_YA_EN_CARTERA)
        if existe_cuenta_con_email(email):
            raise CuentaExistente(MENSAJE_EMAIL_YA_REGISTRADO)
        for _intento in range(3):
            paciente.email = email
            paciente.username = username_para_email(email)
            try:
                with transaction.atomic():
                    paciente.save(update_fields=["email", "username"])
            except IntegrityError as exc:
                if Persona.objects.filter(email__iexact=email).exclude(pk=paciente.pk).exists():
                    raise CuentaExistente(MENSAJE_EMAIL_YA_REGISTRADO) from exc
                if Persona.objects.filter(username__iexact=paciente.username).exists():
                    continue  # Username tomado en paralelo: otro.
                raise
            break
        else:
            raise CuentaExistente("No se pudo corregir el mail. Intentá nuevamente.")
        registrar_alta(psicologo, ahora)
        _marcar_invitacion(psicologo, paciente, ahora)
    return paciente


def _q_busqueda_paciente(busqueda):
    """Every word must match the first/last name, email or DNI."""
    filtro = Q()
    for palabra in busqueda.split():
        q_palabra = (
            Q(first_name__icontains=palabra)
            | Q(last_name__icontains=palabra)
            | Q(email__icontains=palabra)
            | Q(dni__icontains=palabra)
        )
        dni = normalizar_dni(palabra)
        if dni and dni != palabra:
            # "40.404.040" encuentra el DNI guardado como "40404040".
            q_palabra |= Q(dni__icontains=dni)
        filtro &= q_palabra
    return filtro


def listar_pacientes_psicologo(psicologo, obra_social="", busqueda=""):
    """The psychologist's patients with their own label, filtered.

    ``obra_social``: ``""`` (all), ``FILTRO_SIN_OBRA_SOCIAL`` or the id of
    one of the psychologist's health insurances (anything else is ignored).
    Each patient gets ``obra_social_id_ficha`` / ``obra_social_nombre``,
    ``en_cartera``, ``tiene_notas`` (clinical notes in the file) and ``sin_contrasena`` (no usable password yet: they can
    be sent the invitation again) annotated: no extra query per patient.
    """
    ficha = FichaPaciente.objects.filter(
        psicologo_id=psicologo.pk, paciente_id=OuterRef("pk")
    )
    en_cartera = Psicologo.pacientes.through.objects.filter(
        psicologo_id=psicologo.pk, paciente_id=OuterRef("pk")
    )
    pacientes = pacientes_del_psicologo(psicologo).annotate(
        obra_social_id_ficha=Subquery(ficha.values("obra_social_id")[:1]),
        obra_social_nombre=Subquery(ficha.values("obra_social__nombre")[:1]),
        # False: quitado de la cartera, se lista por sus turnos pasados.
        en_cartera=Exists(en_cartera),
        # Tiene notas clínicas de este profesional (app historia).
        tiene_notas=Exists(ficha.filter(notas_clinicas__isnull=False)),
        sin_contrasena=ExpressionWrapper(
            Q(password__startswith=UNUSABLE_PASSWORD_PREFIX), output_field=BooleanField()
        ),
    )

    obra_social_filtrada = None
    obra_social = (obra_social or "").strip()
    if obra_social == FILTRO_SIN_OBRA_SOCIAL:
        pacientes = pacientes.filter(obra_social_id_ficha__isnull=True)
    elif obra_social.isdigit():
        obra_social_filtrada = ObraSocialProfesional.objects.filter(
            psicologo_id=psicologo.pk, pk=int(obra_social)
        ).first()
        if obra_social_filtrada is None:
            obra_social = ""
        else:
            pacientes = pacientes.filter(obra_social_id_ficha=obra_social_filtrada.pk)
    else:
        obra_social = ""

    busqueda = (busqueda or "").strip()
    if busqueda:
        pacientes = pacientes.filter(_q_busqueda_paciente(busqueda))

    return {
        "pacientes": pacientes.order_by("last_name", "first_name", "pk"),
        "obra_social_filtro": obra_social,
        "obra_social_filtrada": obra_social_filtrada,
        "busqueda": busqueda,
    }


def conteo_pacientes_por_obra_social(psicologo):
    """How many of the psychologist's patients have each of their labels.

    Returns ``total``, ``sin_obra_social`` and ``obras_sociales`` (all of the
    psychologist's health insurances, with ``cantidad``, including zeros).
    """
    pacientes = pacientes_del_psicologo(psicologo)
    obras_sociales = list(
        ObraSocialProfesional.objects.filter(psicologo_id=psicologo.pk).annotate(
            cantidad=Count(
                "fichas",
                filter=Q(
                    fichas__psicologo_id=psicologo.pk,
                    fichas__paciente__in=pacientes.values("pk"),
                ),
            )
        )
    )
    total = pacientes.count()
    return {
        "total": total,
        "sin_obra_social": total - sum(o.cantidad for o in obras_sociales),
        "obras_sociales": obras_sociales,
    }
