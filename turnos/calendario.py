"""Week and month calendar construction for the psychologist's agenda.

Everything the calendar templates need (date ranges, time rows, clickable
slots, appointment and block positions) is computed here so views stay thin.
Each view issues one query for the appointments of the visible range (with
the patient joined), one for the psychologist's weekly blocks and one for the
agenda blocks (``Bloqueo``) touching the visible range.

Positions are returned as strings with a dot as decimal separator so they can
be dropped into inline CSS without template localization turning them into
``12,5%``.
"""

import calendar
from collections import defaultdict
from datetime import date, time, timedelta

from django.db.models import Q
from django.utils import timezone

from .models import Horario, Turno
from .services import (
    anotar_cobro_pagado,
    bloqueos_del_rango,
    ESTADOS_RETENCION,
    q_ocupa_horario,
    fecha_hora_esta_en_pasado,
    tramos_diarios,
    turno_en_conflicto,
)


VISTA_SEMANA = "semana"
VISTA_MES = "mes"
VISTAS = (VISTA_SEMANA, VISTA_MES)

# Granularity of the clickable free slots in the week view.
SLOT_MINUTOS = 30
# Hours shown when the psychologist has no working blocks (08:00-20:00).
RANGO_POR_DEFECTO = (8 * 60, 20 * 60)
# Appointments listed per day in the month view before "+N más".
MAX_TURNOS_DIA_MES = 3
MINUTOS_DIA = 24 * 60

NOMBRES_DIA_CORTOS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
NOMBRES_MES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def parsear_vista(valor):
    """Return a supported view name, defaulting to the week view."""
    return valor if valor in VISTAS else VISTA_SEMANA


# Navigable dates; keeps prev/next arithmetic far from date.min/date.max.
FECHA_MINIMA = date(1900, 1, 1)
FECHA_MAXIMA = date(9998, 12, 31)


def parsear_fecha(valor):
    """Parse an ISO date from the querystring, falling back to today."""
    try:
        fecha = date.fromisoformat(valor) if valor else None
    except (TypeError, ValueError):
        fecha = None
    if fecha is None or not FECHA_MINIMA <= fecha <= FECHA_MAXIMA:
        return timezone.localdate()
    return fecha


def inicio_semana(fecha):
    """Return the Monday of the week containing ``fecha``."""
    return fecha - timedelta(days=fecha.weekday())


def _minutos(hora):
    return hora.hour * 60 + hora.minute


def _hora_desde_minutos(minutos):
    minutos %= MINUTOS_DIA
    return time(minutos // 60, minutos % 60)


def _porcentaje(parte, total):
    return f"{parte * 100 / total:.4f}"


def _hhmm(minutos):
    """``HH:MM`` of a minute of the day; 1440 is shown as ``24:00``."""
    return f"{minutos // 60:02d}:{minutos % 60:02d}"


def _cubre_dia_completo(tramos):
    """Whether the union of (start, end) minutes covers the whole day."""
    cubierto = 0
    for inicio, fin in sorted(tramos):
        if inicio > cubierto:
            return False
        cubierto = max(cubierto, fin)
    return cubierto >= MINUTOS_DIA


def bloqueos_por_fecha(psicologo, desde, hasta):
    """Return ``(bloqueos, {fecha: [(bloqueo, inicio_min, fin_min)]})``.

    One query. Blocks spanning several days or crossing midnight are split
    per local day and clipped to [desde, hasta]. The list of blocks is
    fetched one day further so an appointment of the last day crossing
    midnight is still checked for conflicts.
    """
    bloqueos = bloqueos_del_rango(psicologo, desde, hasta + timedelta(days=1))
    por_fecha = defaultdict(list)
    for bloqueo in bloqueos:
        for fecha, inicio, fin in tramos_diarios(
            bloqueo.inicio, bloqueo.fin, desde, hasta
        ):
            por_fecha[fecha].append((bloqueo, inicio, fin))
    return bloqueos, por_fecha


def _marcar_conflictos(turnos, bloqueos):
    """Flag active appointments that overlap a block (they are kept as is)."""
    for turno in turnos:
        turno.en_conflicto_bloqueo = turno_en_conflicto(turno, bloqueos)


def turnos_en_rango(psicologo, desde, hasta, mostrar_cancelados=True):
    """Return ``(turnos, retenciones)`` between two dates (inclusive).

    One query. ``retenciones``: current holds of public bookings (waiting
    for the email verification or for the payment; expired ones are free
    and are not shown). They are not appointments yet, so they never appear
    among ``turnos``; neither do released payment holds (cancelled, see
    ``Turno.retencion_liberada``).
    """
    filas = anotar_cobro_pagado(
        Turno.objects.filter(
            Q(estado__in=Turno.ESTADOS_TURNO) | q_ocupa_horario(),
            psicologo=psicologo,
            fecha__range=(desde, hasta),
        )
        .exclude(retencion_liberada=True)
        .select_related("paciente", "serie")
        .order_by("fecha", "hora", "idTurno")
    )
    if not mostrar_cancelados:
        filas = filas.exclude(estado=Turno.ESTADO_CANCELADO)
    turnos, retenciones = [], []
    for fila in filas:
        if fila.estado in ESTADOS_RETENCION:
            retenciones.append(fila)
        else:
            turnos.append(fila)
    return turnos, retenciones


def tramos_por_dia(psicologo):
    """Map weekday (0=lunes) to its working blocks as (start, end) minutes."""
    tramos = defaultdict(list)
    for horario in Horario.objects.filter(psicologo=psicologo).order_by(
        "dia_semana", "horaInicio"
    ):
        tramos[horario.dia_semana].append(
            (_minutos(horario.horaInicio), _minutos(horario.horaFin))
        )
    return tramos


def _fin_turno(turno):
    """End minute of an appointment, clipped to midnight of the same day."""
    return min(_minutos(turno.hora) + turno.duracion_minutos, MINUTOS_DIA)


def rango_horario(tramos, turnos=()):
    """Return the (start, end) minutes, rounded to whole hours, to display.

    It spans every working block of the week and is widened to include any
    appointment booked outside those hours, so nothing is hidden.
    """
    inicios = [inicio for bloques in tramos.values() for inicio, _ in bloques]
    fines = [fin for bloques in tramos.values() for _, fin in bloques]
    inicio, fin = (min(inicios), max(fines)) if inicios else RANGO_POR_DEFECTO
    for turno in turnos:
        inicio = min(inicio, _minutos(turno.hora))
        fin = max(fin, _fin_turno(turno))
    inicio = (inicio // 60) * 60
    fin = min(-(-fin // 60) * 60, MINUTOS_DIA)
    return inicio, fin


def _asignar_carriles(items):
    """Place overlapping appointments side by side.

    ``items`` must be sorted by start. Each item gets ``carril`` (its column)
    and ``carriles`` (columns used by its group of overlapping items).
    """
    grupo = []
    fines_carriles = []
    fin_grupo = None

    def cerrar_grupo():
        for item in grupo:
            item["carriles"] = len(fines_carriles)

    for item in items:
        if grupo and item["inicio"] >= fin_grupo:
            cerrar_grupo()
            grupo, fines_carriles = [], []
        for indice, fin in enumerate(fines_carriles):
            if fin <= item["inicio"]:
                fines_carriles[indice] = item["fin"]
                item["carril"] = indice
                break
        else:
            fines_carriles.append(item["fin"])
            item["carril"] = len(fines_carriles) - 1
        grupo.append(item)
        fin_grupo = item["fin"] if len(grupo) == 1 else max(fin_grupo, item["fin"])
    if grupo:
        cerrar_grupo()


def _titulo_semana(lunes, domingo):
    if lunes.year != domingo.year:
        return (
            f"{lunes.day} de {NOMBRES_MES[lunes.month - 1]} de {lunes.year} – "
            f"{domingo.day} de {NOMBRES_MES[domingo.month - 1]} de {domingo.year}"
        )
    if lunes.month != domingo.month:
        return (
            f"{lunes.day} de {NOMBRES_MES[lunes.month - 1]} – "
            f"{domingo.day} de {NOMBRES_MES[domingo.month - 1]} de {domingo.year}"
        )
    return f"{lunes.day} – {domingo.day} de {NOMBRES_MES[lunes.month - 1]} de {lunes.year}"


def _sumar_meses(fecha, meses):
    """Return the first day of the month ``meses`` away from ``fecha``."""
    indice = fecha.year * 12 + fecha.month - 1 + meses
    return date(indice // 12, indice % 12 + 1, 1)


def construir_semana(psicologo, fecha, mostrar_cancelados=True):
    """Build the week view (lunes..domingo) containing ``fecha``."""
    lunes = inicio_semana(fecha)
    domingo = lunes + timedelta(days=6)
    hoy = timezone.localdate()
    turnos, retenciones = turnos_en_rango(psicologo, lunes, domingo, mostrar_cancelados)
    tramos = tramos_por_dia(psicologo)
    bloqueos, bloqueos_fecha = bloqueos_por_fecha(psicologo, lunes, domingo)
    _marcar_conflictos(turnos, bloqueos)
    rango_inicio, rango_fin = rango_horario(tramos, [*turnos, *retenciones])
    total = rango_fin - rango_inicio

    turnos_por_fecha = defaultdict(list)
    for turno in turnos:
        turnos_por_fecha[turno.fecha].append(turno)
    retenciones_por_fecha = defaultdict(list)
    for retencion in retenciones:
        retenciones_por_fecha[retencion.fecha].append(
            (_minutos(retencion.hora), _fin_turno(retencion))
        )

    dias = []
    for indice in range(7):
        dia = lunes + timedelta(days=indice)
        tramos_dia = tramos.get(indice, [])

        atencion = []
        for inicio, fin in tramos_dia:
            inicio, fin = max(inicio, rango_inicio), min(fin, rango_fin)
            if inicio < fin:
                atencion.append(
                    {
                        "top": _porcentaje(inicio - rango_inicio, total),
                        "alto": _porcentaje(fin - inicio, total),
                    }
                )

        bloqueos_dia = bloqueos_fecha.get(dia, [])
        retenidos_dia = retenciones_por_fecha.get(dia, [])
        slots = []
        for minuto in range(rango_inicio, rango_fin, SLOT_MINUTOS):
            hora = _hora_desde_minutos(minuto)
            slots.append(
                {
                    "hora": hora,
                    "en_punto": minuto % 60 == 0,
                    "en_atencion": any(
                        inicio <= minuto < fin for inicio, fin in tramos_dia
                    ),
                    "pasado": fecha_hora_esta_en_pasado(dia, hora),
                    # Any overlap with a block: no "create appointment" link.
                    "bloqueado": any(
                        minuto < fin and inicio < minuto + SLOT_MINUTOS
                        for _, inicio, fin in bloqueos_dia
                    ),
                    # Held by a public booking waiting for email confirmation.
                    "retenido": any(
                        minuto < fin and inicio < minuto + SLOT_MINUTOS
                        for inicio, fin in retenidos_dia
                    ),
                }
            )

        items_bloqueo = []
        for bloqueo, inicio, fin in bloqueos_dia:
            visible_inicio = max(inicio, rango_inicio)
            visible_fin = min(fin, rango_fin)
            if visible_inicio < visible_fin:
                items_bloqueo.append(
                    {
                        "bloqueo": bloqueo,
                        "inicio": visible_inicio,
                        "fin": visible_fin,
                        "desde": _hhmm(inicio),
                        "hasta": _hhmm(fin),
                    }
                )
        _asignar_carriles(items_bloqueo)
        for item in items_bloqueo:
            item["top"] = _porcentaje(item["inicio"] - rango_inicio, total)
            item["alto"] = _porcentaje(item["fin"] - item["inicio"], total)
            item["izquierda"] = _porcentaje(item["carril"], item["carriles"])
            item["ancho"] = _porcentaje(1, item["carriles"])
        tramos_bloqueo = [(inicio, fin) for _, inicio, fin in bloqueos_dia]

        items_retenido = []
        for inicio, fin in retenidos_dia:
            visible_inicio, visible_fin = max(inicio, rango_inicio), min(fin, rango_fin)
            if visible_inicio < visible_fin:
                items_retenido.append(
                    {
                        "top": _porcentaje(visible_inicio - rango_inicio, total),
                        "alto": _porcentaje(visible_fin - visible_inicio, total),
                        "desde": _hhmm(inicio),
                        "hasta": _hhmm(fin),
                    }
                )

        items = [
            {"turno": turno, "inicio": _minutos(turno.hora), "fin": _fin_turno(turno)}
            for turno in turnos_por_fecha[dia]
        ]
        _asignar_carriles(items)
        for item in items:
            item["hora_fin"] = _hora_desde_minutos(item["fin"])
            item["top"] = _porcentaje(item["inicio"] - rango_inicio, total)
            item["alto"] = _porcentaje(item["fin"] - item["inicio"], total)
            item["izquierda"] = _porcentaje(item["carril"], item["carriles"])
            item["ancho"] = _porcentaje(1, item["carriles"])

        dias.append(
            {
                "fecha": dia,
                "nombre": NOMBRES_DIA_CORTOS[indice],
                "es_hoy": dia == hoy,
                "cerrado": not tramos_dia,
                "bloqueado_completo": _cubre_dia_completo(tramos_bloqueo),
                "atencion": atencion,
                "slots": slots,
                "turnos": items,
                "bloqueos": items_bloqueo,
                "retenidos": items_retenido,
            }
        )

    horas = [
        _hora_desde_minutos(minuto)
        for minuto in range(rango_inicio, rango_fin, SLOT_MINUTOS)
    ]
    return {
        "vista": VISTA_SEMANA,
        "fecha": fecha,
        "desde": lunes,
        "hasta": domingo,
        "titulo": _titulo_semana(lunes, domingo),
        "anterior": lunes - timedelta(days=7),
        "siguiente": lunes + timedelta(days=7),
        "hoy": hoy,
        "rango_inicio": _hora_desde_minutos(rango_inicio),
        "rango_fin": _hora_desde_minutos(rango_fin),
        "filas": len(horas),
        "horas": horas,
        "dias": dias,
        "turnos": turnos,
        "bloqueos": bloqueos,
    }


def construir_mes(psicologo, fecha, mostrar_cancelados=True):
    """Build the month view: full weeks (lunes..domingo) covering the month."""
    primero = fecha.replace(day=1)
    ultimo = primero.replace(day=calendar.monthrange(primero.year, primero.month)[1])
    desde = inicio_semana(primero)
    hasta = inicio_semana(ultimo) + timedelta(days=6)
    hoy = timezone.localdate()
    # Holds are only shown in the week view (where slots are bookable).
    turnos, _retenciones = turnos_en_rango(psicologo, desde, hasta, mostrar_cancelados)
    dias_con_atencion = set(tramos_por_dia(psicologo))
    bloqueos, bloqueos_fecha = bloqueos_por_fecha(psicologo, desde, hasta)
    _marcar_conflictos(turnos, bloqueos)

    turnos_por_fecha = defaultdict(list)
    for turno in turnos:
        turnos_por_fecha[turno.fecha].append(turno)

    semanas = []
    dia = desde
    while dia <= hasta:
        semana = []
        for _ in range(7):
            del_dia = turnos_por_fecha[dia]
            bloqueos_dia = bloqueos_fecha.get(dia, [])
            completo = _cubre_dia_completo(
                [(inicio, fin) for _, inicio, fin in bloqueos_dia]
            )
            semana.append(
                {
                    "fecha": dia,
                    "del_mes": dia.month == primero.month,
                    "es_hoy": dia == hoy,
                    "pasado": dia < hoy,
                    "atiende": dia.weekday() in dias_con_atencion,
                    "turnos": del_dia[:MAX_TURNOS_DIA_MES],
                    "mas": max(0, len(del_dia) - MAX_TURNOS_DIA_MES),
                    "total": len(del_dia),
                    "bloqueado_completo": completo,
                    # Block shown in the "Bloqueado: <motivo>" banner.
                    "bloqueo_principal": (
                        _bloqueo_principal(bloqueos_dia) if completo else None
                    ),
                    "bloqueos_parciales": [] if completo else [
                        {"bloqueo": bloqueo, "desde": _hhmm(inicio), "hasta": _hhmm(fin)}
                        for bloqueo, inicio, fin in bloqueos_dia
                    ],
                }
            )
            dia += timedelta(days=1)
        semanas.append(semana)

    return {
        "vista": VISTA_MES,
        "fecha": fecha,
        "desde": desde,
        "hasta": hasta,
        "titulo": f"{NOMBRES_MES[primero.month - 1].capitalize()} {primero.year}",
        "anterior": _sumar_meses(primero, -1),
        "siguiente": _sumar_meses(primero, 1),
        "hoy": hoy,
        "nombres_dias": NOMBRES_DIA_CORTOS,
        "semanas": semanas,
        "turnos": turnos,
        "bloqueos": bloqueos,
    }


def _bloqueo_principal(bloqueos_dia):
    """Prefer the first block with a reason among the day's blocks."""
    con_motivo = [bloqueo for bloqueo, _, _ in bloqueos_dia if bloqueo.motivo]
    return con_motivo[0] if con_motivo else bloqueos_dia[0][0]


def construir_calendario(psicologo, vista, fecha, mostrar_cancelados=True):
    """Dispatch to the week or month builder."""
    if vista == VISTA_MES:
        return construir_mes(psicologo, fecha, mostrar_cancelados)
    return construir_semana(psicologo, fecha, mostrar_cancelados)
