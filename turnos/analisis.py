"""Métricas de la pestaña "Análisis" del psicólogo.

Funciones puras ``(psicologo, desde, hasta)``: cada consulta se filtra por
el psicólogo y usa solo turnos reales (``turnos_reales``: sin retenciones
por verificar). El período es de fechas locales inclusivas y se agrupa por
la fecha del turno (``Turno.fecha`` ya es fecha local de
America/Argentina/Buenos_Aires, no hace falta convertir zonas horarias).

No hay registro de cobros: los ingresos se estiman sumando el precio de los
turnos marcados como realizados.

Los valores que no se pueden calcular (división por cero) son ``None`` y se
muestran como "sin información" (``formato_*``).
"""

import csv
import io
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Min, Q, Sum
from django.utils import timezone

from .calendario import tramos_por_dia
from .models import Turno
from .services import (
    _sumar_meses,
    bloqueos_en_rango,
    intervalo_turno,
    rango_del_mes,
    tramos_diarios,
    turnos_reales,
)


SIN_INFORMACION = "sin información"

PERIODO_MES = "mes"
PERIODO_RANGO = "rango"
PERIODOS = (
    (PERIODO_MES, "Mes actual"),
    (PERIODO_RANGO, "Rango de fechas"),
)
# Rango máximo que se puede consultar (un año, con bisiesto).
MAX_DIAS_RANGO = 366
# Hasta esta cantidad de días los ingresos se agrupan por día; más, por mes.
MAX_DIAS_AGRUPAR_POR_DIA = 62
# Fechas aceptadas en un rango: desde el 1/1 de este año hasta hoy + estos
# años (fuera de eso se trata como fecha inválida).
ANIO_MINIMO = 2000
ANIOS_ADELANTE = 5
CANTIDAD_TOP_PACIENTES = 5

MENSAJE_FECHAS_INVALIDAS = (
    "Las fechas del rango no son válidas. Te mostramos el mes actual."
)
MENSAJE_DESDE_POSTERIOR = (
    "La fecha \"desde\" es posterior a \"hasta\". Te mostramos el mes actual."
)
MENSAJE_RANGO_LARGO = (
    f"El rango puede abarcar como máximo {MAX_DIAS_RANGO} días. "
    "Te mostramos el mes actual."
)

DIAS_SEMANA = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
MESES = (
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio",
    "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
)

CIEN = Decimal(100)


# --- Período ---


def mes_actual(hoy=None):
    """``(primer día, último día)`` del mes de hoy (fecha local)."""
    return rango_del_mes(hoy or timezone.localdate())


def fechas_permitidas(hoy=None):
    """``(mínima, máxima)`` dates a range may use: from ``ANIO_MINIMO`` up to
    ``ANIOS_ADELANTE`` years after today (29/2 → 28/2 when not leap)."""
    hoy = hoy or timezone.localdate()
    anio = hoy.year + ANIOS_ADELANTE
    try:
        maxima = hoy.replace(year=anio)
    except ValueError:
        maxima = hoy.replace(year=anio, day=28)
    return date(ANIO_MINIMO, 1, 1), maxima


def resolver_periodo(params, hoy=None):
    """Interpret the GET parameters of the period selector.

    Returns ``{"periodo", "desde", "hasta", "error"}``. ``periodo=rango``
    with valid ``desde``/``hasta`` (YYYY-MM-DD, inclusive, at most
    ``MAX_DIAS_RANGO`` days, both within ``fechas_permitidas``) uses that
    range; anything else falls back to the
    current month (``error`` explains why when a range was asked).
    """
    hoy = hoy or timezone.localdate()
    desde_mes, hasta_mes = mes_actual(hoy)
    resultado = {
        "periodo": PERIODO_MES,
        "desde": desde_mes,
        "hasta": hasta_mes,
        "error": None,
    }
    if (params.get("periodo") or "").strip() != PERIODO_RANGO:
        return resultado
    try:
        desde = date.fromisoformat((params.get("desde") or "").strip())
        hasta = date.fromisoformat((params.get("hasta") or "").strip())
    except (ValueError, OverflowError):
        resultado["error"] = MENSAJE_FECHAS_INVALIDAS
        return resultado
    minima, maxima = fechas_permitidas(hoy)
    if not (minima <= desde <= maxima and minima <= hasta <= maxima):
        # Extreme dates would overflow date arithmetic (day before/after,
        # previous period, aware datetimes) further down.
        resultado["error"] = MENSAJE_FECHAS_INVALIDAS
        return resultado
    if desde > hasta:
        resultado["error"] = MENSAJE_DESDE_POSTERIOR
        return resultado
    if (hasta - desde).days + 1 > MAX_DIAS_RANGO:
        resultado["error"] = MENSAJE_RANGO_LARGO
        return resultado
    resultado.update(periodo=PERIODO_RANGO, desde=desde, hasta=hasta)
    return resultado


def periodo_anterior(desde, hasta):
    """Same number of days, ending the day before ``desde``."""
    dias = (hasta - desde).days + 1
    anterior_hasta = desde - timedelta(days=1)
    return anterior_hasta - timedelta(days=dias - 1), anterior_hasta


def turnos_del_periodo(psicologo, desde, hasta):
    """Real appointments of the psychologist dated in ``[desde, hasta]``."""
    return turnos_reales().filter(psicologo=psicologo, fecha__range=(desde, hasta))


def _no_cancelados(turnos):
    return turnos.exclude(estado=Turno.ESTADO_CANCELADO)


def _cociente(parte, total):
    """``parte / total`` as Decimal, ``None`` when ``total`` is 0."""
    if not total:
        return None
    return Decimal(parte) / Decimal(total)


def _porcentaje(parte, total):
    cociente = _cociente(parte, total)
    return None if cociente is None else cociente * CIEN


# --- Finanzas ---


def ingresos(psicologo, desde, hasta):
    """Sum of the prices of the done appointments of the period.

    ``{"total": Decimal, "realizados": int, "ticket_promedio": Decimal|None}``.
    """
    datos = (
        turnos_del_periodo(psicologo, desde, hasta)
        .filter(estado=Turno.ESTADO_REALIZADO)
        .aggregate(total=Sum("precio"), realizados=Count("idTurno"))
    )
    total = datos["total"] or Decimal("0")
    realizados = datos["realizados"]
    ticket = _cociente(total, realizados)
    return {
        "total": total,
        "realizados": realizados,
        "ticket_promedio": ticket,
    }


def comparacion_ingresos(psicologo, desde, hasta, total_actual=None):
    """Income of the previous period of equal length and the variation.

    ``variacion_porcentaje`` is ``None`` when the previous income is 0.
    """
    if total_actual is None:
        total_actual = ingresos(psicologo, desde, hasta)["total"]
    anterior_desde, anterior_hasta = periodo_anterior(desde, hasta)
    anterior = ingresos(psicologo, anterior_desde, anterior_hasta)["total"]
    diferencia = total_actual - anterior
    return {
        "desde": anterior_desde,
        "hasta": anterior_hasta,
        "anterior": anterior,
        "diferencia": diferencia,
        "variacion_porcentaje": _porcentaje(diferencia, anterior),
    }


def agrupa_por_dia(desde, hasta):
    """Whether the income table groups by day (short periods) or by month."""
    return (hasta - desde).days + 1 <= MAX_DIAS_AGRUPAR_POR_DIA


def ingresos_agrupados(psicologo, desde, hasta):
    """Income per day (only days with done appointments) or per month.

    Returns ``{"por_dia": bool, "filas": [{"etiqueta", "desde", "total",
    "cantidad"}]}``. By month every month of the period is listed (also
    with 0), each clipped to the period.
    """
    por_dia = agrupa_por_dia(desde, hasta)
    totales = defaultdict(lambda: [Decimal("0"), 0])
    realizados = (
        turnos_del_periodo(psicologo, desde, hasta)
        .filter(estado=Turno.ESTADO_REALIZADO)
        .values_list("fecha", "precio")
    )
    for fecha, precio in realizados:
        clave = fecha if por_dia else fecha.replace(day=1)
        totales[clave][0] += precio
        totales[clave][1] += 1

    filas = []
    if por_dia:
        for fecha in sorted(totales):
            total, cantidad = totales[fecha]
            filas.append({
                "etiqueta": f"{DIAS_SEMANA[fecha.weekday()]} {fecha:%d/%m/%Y}",
                "desde": fecha,
                "total": total,
                "cantidad": cantidad,
            })
    else:
        mes = desde.replace(day=1)
        while mes <= hasta:
            total, cantidad = totales[mes] if mes in totales else (Decimal("0"), 0)
            filas.append({
                "etiqueta": f"{MESES[mes.month - 1]} {mes.year}",
                "desde": max(mes, desde),
                "total": total,
                "cantidad": cantidad,
            })
            mes = _sumar_meses(mes, 1)
    return {"por_dia": por_dia, "filas": filas}


def turnos_atendidos(psicologo, desde, hasta):
    """Done appointments of the period, by date and time."""
    return (
        turnos_del_periodo(psicologo, desde, hasta)
        .filter(estado=Turno.ESTADO_REALIZADO)
        .select_related("paciente")
        .order_by("fecha", "hora", "idTurno")
    )


# --- Estadísticas ---


def reservas_por_estado(psicologo, desde, hasta):
    """Total real appointments of the period and how many of each status."""
    return turnos_del_periodo(psicologo, desde, hasta).aggregate(
        total=Count("idTurno"),
        **{
            estado: Count("idTurno", filter=Q(estado=estado))
            for estado in Turno.ESTADOS_TURNO
        },
    )


def indice_ausentismo(reservas):
    """Absent / (done + absent), in %. Unmarked appointments do not count."""
    ausentes = reservas[Turno.ESTADO_AUSENTE]
    return _porcentaje(ausentes, reservas[Turno.ESTADO_REALIZADO] + ausentes)


def tasa_cancelacion(reservas):
    """Cancelled / all reservations of the period, in %."""
    return _porcentaje(reservas[Turno.ESTADO_CANCELADO], reservas["total"])


def _union(intervalos):
    """Merge half-open (start, end) intervals into disjoint sorted ones."""
    unidos = []
    for inicio, fin in sorted(intervalos):
        if inicio >= fin:
            continue
        if unidos and inicio <= unidos[-1][1]:
            unidos[-1][1] = max(unidos[-1][1], fin)
        else:
            unidos.append([inicio, fin])
    return [tuple(intervalo) for intervalo in unidos]


def _restar(intervalos, a_restar):
    """``intervalos`` minus ``a_restar`` (both lists of disjoint intervals)."""
    resultado = []
    for inicio, fin in intervalos:
        cortes = [(inicio, fin)]
        for r_inicio, r_fin in a_restar:
            nuevos = []
            for c_inicio, c_fin in cortes:
                if r_fin <= c_inicio or c_fin <= r_inicio:
                    nuevos.append((c_inicio, c_fin))
                    continue
                if c_inicio < r_inicio:
                    nuevos.append((c_inicio, r_inicio))
                if r_fin < c_fin:
                    nuevos.append((r_fin, c_fin))
            cortes = nuevos
        resultado.extend(cortes)
    return resultado


def _interseccion_minutos(a, b):
    """Minutes shared by two lists of disjoint intervals."""
    return sum(
        max(0, min(a_fin, b_fin) - max(a_inicio, b_inicio))
        for a_inicio, a_fin in a
        for b_inicio, b_fin in b
    )


def minutos_disponibles_por_dia(psicologo, desde, hasta):
    """``{fecha: [(inicio, fin)]}`` working minutes minus blocks, per day.

    Working blocks are the weekly ``Horario`` of each weekday (a block ending
    23:59 counts up to minute 1439, as everywhere else); blocks
    (``bloqueos_en_rango``, a whole day is ``(0, 1440)``) are subtracted.
    """
    tramos = tramos_por_dia(psicologo)
    bloqueos = bloqueos_en_rango(psicologo, desde, hasta)
    disponibles = {}
    fecha = desde
    while fecha <= hasta:
        del_dia = _union(tramos.get(fecha.weekday(), ()))
        if del_dia:
            del_dia = _restar(del_dia, _union(bloqueos.get(fecha, ())))
        disponibles[fecha] = del_dia
        fecha += timedelta(days=1)
    return disponibles


def ocupacion(psicologo, desde, hasta):
    """Reserved minutes / available minutes of the period, in %.

    Reserved: non-cancelled appointments, split per local day (one crossing
    midnight counts on both days), merged (overlaps count once) and
    intersected with the available minutes, so time outside the working
    hours or inside a block never pushes it above 100%.
    """
    disponibles = minutos_disponibles_por_dia(psicologo, desde, hasta)
    total_disponible = sum(
        fin - inicio for intervalos in disponibles.values() for inicio, fin in intervalos
    )
    reservados_por_dia = defaultdict(list)
    turnos = _no_cancelados(
        turnos_del_periodo(psicologo, desde - timedelta(days=1), hasta)
    ).values_list("fecha", "hora", "duracion_minutos")
    for fecha, hora, duracion in turnos:
        inicio, fin = intervalo_turno(fecha, hora, duracion)
        for dia, desde_min, hasta_min in tramos_diarios(inicio, fin, desde, hasta):
            reservados_por_dia[dia].append((desde_min, hasta_min))
    total_reservado = sum(
        _interseccion_minutos(_union(intervalos), disponibles.get(dia, ()))
        for dia, intervalos in reservados_por_dia.items()
    )
    return {
        "disponibles": total_disponible,
        "reservados": total_reservado,
        "porcentaje": _porcentaje(total_reservado, total_disponible),
    }


def _con_barra(filas):
    """Add ``barra`` (0-100, relative to the largest ``cantidad``)."""
    maximo = max((fila["cantidad"] for fila in filas), default=0)
    for fila in filas:
        fila["barra"] = round(fila["cantidad"] * 100 / maximo) if maximo else 0
    return filas


def dias_y_horarios_mas_pedidos(psicologo, desde, hasta):
    """Non-cancelled appointments per weekday and per 1-hour start slot.

    Most requested first (ties: calendar order); only slots with at least
    one appointment.
    """
    por_dia, por_hora = Counter(), Counter()
    for fecha, hora in _no_cancelados(
        turnos_del_periodo(psicologo, desde, hasta)
    ).values_list("fecha", "hora"):
        por_dia[fecha.weekday()] += 1
        por_hora[hora.hour] += 1
    dias = [
        {"etiqueta": DIAS_SEMANA[dia], "cantidad": cantidad}
        for dia, cantidad in sorted(por_dia.items(), key=lambda x: (-x[1], x[0]))
    ]
    horas = [
        {"etiqueta": f"{hora:02d}:00 a {(hora + 1) % 24:02d}:00", "cantidad": cantidad}
        for hora, cantidad in sorted(por_hora.items(), key=lambda x: (-x[1], x[0]))
    ]
    return {"dias": _con_barra(dias), "horas": _con_barra(horas)}


def nuevos_y_recurrentes(psicologo, desde, hasta):
    """Patients with a non-cancelled appointment in the period, split by whether
    their first non-cancelled appointment with THIS psychologist (whole
    history) falls inside the period (new) or before it (recurrent)."""
    en_periodo = _no_cancelados(turnos_del_periodo(psicologo, desde, hasta)).values(
        "paciente_id"
    )
    primeras = (
        _no_cancelados(turnos_reales().filter(psicologo=psicologo))
        .filter(paciente_id__in=en_periodo)
        .values("paciente_id")
        .annotate(primera=Min("fecha"))
        .values_list("primera", flat=True)
    )
    nuevos = recurrentes = 0
    for primera in primeras:
        if primera >= desde:
            nuevos += 1
        else:
            recurrentes += 1
    return {"total": nuevos + recurrentes, "nuevos": nuevos, "recurrentes": recurrentes}


def nombre_paciente(first_name, last_name, username):
    """Same as ``Persona.__str__`` from already fetched values."""
    return f"{first_name} {last_name}".strip() or username


def top_pacientes(psicologo, desde, hasta, cantidad=CANTIDAD_TOP_PACIENTES):
    """The patients with most non-cancelled appointments in the period."""
    filas = (
        _no_cancelados(turnos_del_periodo(psicologo, desde, hasta))
        .values(
            "paciente_id",
            "paciente__first_name",
            "paciente__last_name",
            "paciente__username",
        )
        .annotate(cantidad=Count("idTurno"))
        .order_by("-cantidad", "paciente__last_name", "paciente__first_name", "paciente_id")
    )[:cantidad]
    return [
        {
            "nombre": nombre_paciente(
                fila["paciente__first_name"],
                fila["paciente__last_name"],
                fila["paciente__username"],
            ),
            "cantidad": fila["cantidad"],
        }
        for fila in filas
    ]


def analisis_del_periodo(psicologo, desde, hasta):
    """Every metric of the "Análisis" tab for ``[desde, hasta]``."""
    datos_ingresos = ingresos(psicologo, desde, hasta)
    reservas = reservas_por_estado(psicologo, desde, hasta)
    return {
        "desde": desde,
        "hasta": hasta,
        "dias": (hasta - desde).days + 1,
        "ingresos": datos_ingresos,
        "comparacion": comparacion_ingresos(
            psicologo, desde, hasta, total_actual=datos_ingresos["total"]
        ),
        "ingresos_agrupados": ingresos_agrupados(psicologo, desde, hasta),
        "turnos_atendidos": turnos_atendidos(psicologo, desde, hasta),
        "reservas": reservas,
        "ausentismo": indice_ausentismo(reservas),
        "cancelacion": tasa_cancelacion(reservas),
        "ocupacion": ocupacion(psicologo, desde, hasta),
        "pedidos": dias_y_horarios_mas_pedidos(psicologo, desde, hasta),
        "pacientes": nuevos_y_recurrentes(psicologo, desde, hasta),
        "top_pacientes": top_pacientes(psicologo, desde, hasta),
    }


# --- Formato ---


def _redondear(valor, decimales):
    return Decimal(valor).quantize(Decimal(1).scaleb(-decimales), rounding=ROUND_HALF_UP)


def _miles(entero):
    return f"{entero:,}".replace(",", ".")


def formato_numero(valor, decimales=2):
    """``1234.5`` → ``"1.234,50"`` (thousands with dot, decimal comma)."""
    valor = _redondear(valor, decimales)
    signo = "-" if valor < 0 else ""
    entero, _, fraccion = f"{abs(valor):.{decimales}f}".partition(".")
    texto = _miles(int(entero))
    if fraccion:
        texto = f"{texto},{fraccion}"
    return f"{signo}{texto}"


def formato_pesos(valor):
    """``Decimal("4500")`` → ``"$4.500"``; ``"$1.500,50"`` with cents;
    ``None`` → "sin información"."""
    if valor is None:
        return SIN_INFORMACION
    valor = _redondear(valor, 2)
    decimales = 0 if valor == valor.to_integral_value() else 2
    texto = formato_numero(valor, decimales)
    if texto.startswith("-"):
        return f"-${texto[1:]}"
    return f"${texto}"


def formato_porcentaje(valor):
    """``Decimal("25")`` → ``"25,0 %"``; ``None`` → "sin información"."""
    if valor is None:
        return SIN_INFORMACION
    return f"{formato_numero(valor, 1)} %"


def formato_monto_csv(valor):
    """``Decimal("1500")`` → ``"1500,00"`` (no thousands, decimal comma)."""
    return f"{_redondear(valor, 2):.2f}".replace(".", ",")


# --- Exportación CSV ---

# Celdas que una planilla interpretaría como fórmula (los nombres de los
# pacientes los cargan terceros desde la reserva pública).
INICIOS_DE_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def celda_segura(valor):
    """Prefix ``'`` to a cell a spreadsheet would run as a formula."""
    texto = str(valor)
    if texto.startswith(INICIOS_DE_FORMULA):
        return f"'{texto}"
    return texto


def nombre_archivo_csv(desde, hasta):
    return f"turnos-atendidos_{desde.isoformat()}_a_{hasta.isoformat()}.csv"


def csv_turnos_atendidos(psicologo, desde, hasta):
    """CSV (UTF-8 with BOM, ``;``) of the done appointments of the period."""
    salida = io.StringIO()
    salida.write("﻿")
    escritor = csv.writer(salida, delimiter=";", lineterminator="\r\n")
    escritor.writerow(["Fecha", "Hora", "Paciente", "Precio"])
    for turno in turnos_atendidos(psicologo, desde, hasta):
        escritor.writerow([
            turno.fecha.strftime("%d/%m/%Y"),
            turno.hora.strftime("%H:%M"),
            celda_segura(turno.paciente),
            formato_monto_csv(turno.precio),
        ])
    return salida.getvalue()
