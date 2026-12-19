"""Acciones del administrador sobre el plan de un profesional (``AjustePlan``).

Cada acción corre en una transacción: lock del psicólogo
(``select_for_update``, el mismo orden que el resto de los servicios), y
bajo ese lock el ``AjustePlan`` (``get_or_create`` + ``select_for_update``).
Deja un ``AccionAdmin`` con el administrador y un ``detalle`` corto, sin
datos personales.

Nada de esto toca Mercado Pago: una suscripción existente se sigue cobrando
igual (si hay una vigente, el resultado trae ``aviso_mp``). Los cambios valen
desde ahora: la comisión de pagos ya creados no
cambia (``pagos.services.crear_pago`` la fija al crear el pago).

El límite de altas de pacientes nuevos también se maneja acá: el propio de
un profesional (``AjustePlan.max_altas_pacientes``) y el global
(``ConfiguracionAltas``, ``configurar_limite_altas``: sin profesional, con su
propio lock de la fila única).
"""

import calendar
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from turnos.models import Psicologo

from .models import (
    COMISION_PERSONALIZADA_MAXIMA,
    HORAS_VENTANA_ALTAS_MINIMO,
    HORAS_VENTANA_ALTAS_TOPE,
    MAX_ALTAS_MINIMO,
    MAX_ALTAS_TOPE,
    AccionAdmin,
    AjustePlan,
    ConfiguracionAltas,
    Suscripcion,
)
from .services import _en_prueba, suscripcion_vigente_de

# Unidades para extender la prueba.
UNIDAD_DIAS = "dias"
UNIDAD_MESES = "meses"
DIAS_PRUEBA_MAXIMO = 180
MESES_PRUEBA_MAXIMO = 6
MAXIMO_PRUEBA_POR_UNIDAD = {UNIDAD_DIAS: DIAS_PRUEBA_MAXIMO, UNIDAD_MESES: MESES_PRUEBA_MAXIMO}
MESES_PRO_MAXIMO = 24
COMISION_MAXIMA = COMISION_PERSONALIZADA_MAXIMA

QUITAR_PRUEBA = "prueba"
QUITAR_PRO = "pro"
QUITAR_TODOS = "todos"

AVISO_SUSCRIPCION_MP = (
    "Tiene una suscripción en Mercado Pago: sus cobros siguen igual."
)


class AccionNoAplicable(Exception):
    """The action does not apply to the psychologist now (message for the admin)."""


@dataclass(frozen=True)
class ResultadoAccion:
    """What an action did: the logged ``AccionAdmin``, a message and, if any, an MP note."""

    accion: AccionAdmin
    mensaje: str
    aviso_mp: str = ""


def sumar_meses(fecha, meses):
    """``fecha`` plus ``meses`` calendar months, in local time.

    The day is clipped to the last day of the target month (31/01 + 1 month
    = 28/02 or 29/02). Keeps the time of day.
    """
    local = timezone.localtime(fecha)
    total = local.month - 1 + meses
    anio, mes = local.year + total // 12, total % 12 + 1
    dia = min(local.day, calendar.monthrange(anio, mes)[1])
    ingenua = local.replace(tzinfo=None, year=anio, month=mes, day=dia)
    return timezone.make_aware(ingenua, timezone.get_current_timezone())


def _fecha(valor):
    return f"{timezone.localtime(valor):%d/%m/%Y}"


def _cantidad(cantidad, unidad):
    """``(1, "dias")`` -> ``"1 día"``; ``(3, "meses")`` -> ``"3 meses"``."""
    if unidad == UNIDAD_MESES:
        return f"{cantidad} {'mes' if cantidad == 1 else 'meses'}"
    return f"{cantidad} {'día' if cantidad == 1 else 'días'}"


def comision_valida(porcentaje):
    """Whether ``porcentaje`` (Decimal) is a valid fixed fee: 0 to 50, up to 2 decimals."""
    return bool(
        porcentaje.is_finite()
        and Decimal("0") <= porcentaje <= COMISION_MAXIMA
        and porcentaje.as_tuple().exponent >= -2
    )


def formatear_porcentaje(valor):
    """``Decimal("1.5")`` -> ``"1,50%"``."""
    return f"{Decimal(valor):.2f}%".replace(".", ",")


def _bloquear(psicologo, crear=True):
    """Lock the psychologist and return its ``AjustePlan`` locked (or ``None``).

    Call inside ``transaction.atomic``. Under the psychologist's lock the
    ``get_or_create`` cannot race with another action.
    """
    Psicologo.objects.select_for_update().get(pk=psicologo.pk)
    if crear:
        AjustePlan.objects.get_or_create(psicologo_id=psicologo.pk)
    return AjustePlan.objects.select_for_update().filter(psicologo_id=psicologo.pk).first()


def _registrar(psicologo, admin, accion, detalle):
    """Log the action; ``psicologo=None`` for a global change."""
    return AccionAdmin.objects.create(
        psicologo_id=psicologo.pk if psicologo is not None else None,
        admin=admin,
        accion=accion,
        detalle=detalle[:200],
    )


def _aviso_mp(psicologo):
    return AVISO_SUSCRIPCION_MP if suscripcion_vigente_de(psicologo) is not None else ""


def extender_prueba(psicologo, cantidad, admin, unidad=UNIDAD_DIAS, ahora=None):
    """Extend the free trial ``cantidad`` days (1 to 180) or calendar months (1 to 6).

    From the latest of: now, the current extended trial, the end of the
    Mercado Pago trial in progress. Months use ``sumar_meses``. MP's
    charges are not touched.
    """
    maximo = MAXIMO_PRUEBA_POR_UNIDAD.get(unidad)
    if maximo is None:
        raise AccionNoAplicable("Elegí si querés sumar días o meses.")
    if not 1 <= cantidad <= maximo:
        nombre = "meses" if unidad == UNIDAD_MESES else "días"
        raise AccionNoAplicable(f"Los {nombre} tienen que ser entre 1 y {maximo}.")
    ahora = ahora or timezone.now()
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        desde = [ahora]
        if ajuste.prueba_extendida_hasta:
            desde.append(ajuste.prueba_extendida_hasta)
        vigente = suscripcion_vigente_de(psicologo)
        if vigente is not None and _en_prueba(vigente, ahora):
            desde.append(vigente.proximo_cobro)
        if unidad == UNIDAD_MESES:
            ajuste.prueba_extendida_hasta = sumar_meses(max(desde), cantidad)
        else:
            ajuste.prueba_extendida_hasta = max(desde) + timedelta(days=cantidad)
        ajuste.save(update_fields=["prueba_extendida_hasta", "actualizado_en"])
        hasta = _fecha(ajuste.prueba_extendida_hasta)
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_EXTENDER_PRUEBA,
            f"+{_cantidad(cantidad, unidad)}, hasta {hasta}",
        )
        aviso = AVISO_SUSCRIPCION_MP if vigente is not None else ""
    return ResultadoAccion(accion, f"Prueba gratis extendida hasta el {hasta}.", aviso)


def dar_pro(psicologo, meses, admin, ahora=None):
    """Give "Pro manual" (Pro at no charge) for ``meses`` calendar months (1 to ``MESES_PRO_MAXIMO``).

    From the latest of now and the current manual Pro. MP is not touched.
    When it ends the psychologist goes back to their plan (Free unless they
    pay): their patients stay, but no new one gets in while they have
    ``PLAN_GRATIS_MAX_PACIENTES`` or more (``puede_agregar_paciente``).
    """
    if not 1 <= meses <= MESES_PRO_MAXIMO:
        raise AccionNoAplicable(f"Los meses tienen que ser entre 1 y {MESES_PRO_MAXIMO}.")
    ahora = ahora or timezone.now()
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        desde = max(ahora, ajuste.pro_regalado_hasta or ahora)
        ajuste.pro_regalado_hasta = sumar_meses(desde, meses)
        ajuste.save(update_fields=["pro_regalado_hasta", "actualizado_en"])
        hasta = _fecha(ajuste.pro_regalado_hasta)
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_DAR_PRO,
            f"+{_cantidad(meses, UNIDAD_MESES)}, hasta {hasta}",
        )
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(accion, f"Pro manual activado: vence el {hasta}.", aviso)


def quitar_pro_manual(psicologo, admin, ahora=None):
    """End the manual Pro now (only if it is in force).

    The date is set to now (it is shown as an ended benefit). MP is not
    touched.
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        ajuste = _bloquear(psicologo, crear=False)
        hasta = ajuste.pro_regalado_hasta if ajuste is not None else None
        if hasta is None or hasta <= ahora:
            raise AccionNoAplicable("No tiene Pro manual vigente: no se cambió nada.")
        ajuste.pro_regalado_hasta = ahora
        ajuste.save(update_fields=["pro_regalado_hasta", "actualizado_en"])
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_QUITAR_PRO_MANUAL,
            f"Era hasta {_fecha(hasta)}",
        )
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(
        accion, "Pro manual quitado: desde ahora vale su plan sin el beneficio.", aviso
    )


def quitar_beneficio(psicologo, cual, admin, ahora=None):
    """End the extended trial and/or the free Pro now (``QUITAR_*``).

    The date is set to now (it is shown as an ended benefit). Only benefits
    in force are touched; if none of the chosen ones is, nothing changes.
    """
    if cual not in (QUITAR_PRUEBA, QUITAR_PRO, QUITAR_TODOS):
        raise AccionNoAplicable("Elegí qué beneficio quitar.")
    ahora = ahora or timezone.now()
    campos = {
        QUITAR_PRUEBA: ("prueba_extendida_hasta",),
        QUITAR_PRO: ("pro_regalado_hasta",),
        QUITAR_TODOS: ("prueba_extendida_hasta", "pro_regalado_hasta"),
    }[cual]
    nombres = {"prueba_extendida_hasta": "Prueba extendida", "pro_regalado_hasta": "Pro manual"}
    with transaction.atomic():
        ajuste = _bloquear(psicologo, crear=False)
        quitados = []
        for campo in campos:
            valor = getattr(ajuste, campo) if ajuste is not None else None
            if valor is not None and valor > ahora:
                quitados.append(f"{nombres[campo]} (era hasta {_fecha(valor)})")
                setattr(ajuste, campo, ahora)
        if not quitados:
            raise AccionNoAplicable("No tiene ese beneficio vigente: no se cambió nada.")
        ajuste.save(update_fields=[*campos, "actualizado_en"])
        detalle = "Quitado: " + "; ".join(quitados)
        accion = _registrar(psicologo, admin, AccionAdmin.ACCION_QUITAR_BENEFICIO, detalle)
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(accion, f"Beneficio quitado. {detalle}.", aviso)


def fijar_comision(psicologo, porcentaje, admin):
    """Fix the psychologist's fee (0 to 50, two decimals) from now on."""
    porcentaje = Decimal(porcentaje)
    if not comision_valida(porcentaje):
        raise AccionNoAplicable("La comisión tiene que ser entre 0 y 50, con hasta 2 decimales.")
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        ajuste.comision_porcentaje = porcentaje
        ajuste.save(update_fields=["comision_porcentaje", "actualizado_en"])
        texto = formatear_porcentaje(porcentaje)
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_FIJAR_COMISION, f"Comisión {texto}"
        )
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(
        accion, f"Comisión fijada en {texto} para los cobros que se creen desde ahora.", aviso
    )


def quitar_comision(psicologo, admin):
    """Remove the fixed fee: the plan's applies again from now on."""
    with transaction.atomic():
        ajuste = _bloquear(psicologo, crear=False)
        if ajuste is None or ajuste.comision_porcentaje is None:
            raise AccionNoAplicable("No tiene una comisión personalizada: no se cambió nada.")
        anterior = formatear_porcentaje(ajuste.comision_porcentaje)
        ajuste.comision_porcentaje = None
        ajuste.save(update_fields=["comision_porcentaje", "actualizado_en"])
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_QUITAR_COMISION,
            f"Vuelve a la del plan (era {anterior})",
        )
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(accion, "Comisión personalizada quitada: vuelve a la del plan.", aviso)


def max_altas_valido(maximo):
    """Whether ``maximo`` is a valid maximum of new patients (1 to 500)."""
    return isinstance(maximo, int) and MAX_ALTAS_MINIMO <= maximo <= MAX_ALTAS_TOPE


def horas_ventana_validas(horas):
    """Whether ``horas`` is a valid window for the limit of new patients (1 to 720)."""
    return isinstance(horas, int) and HORAS_VENTANA_ALTAS_MINIMO <= horas <= HORAS_VENTANA_ALTAS_TOPE


MENSAJE_MAX_ALTAS_INVALIDO = (
    f"El máximo tiene que ser un número entero entre {MAX_ALTAS_MINIMO} y {MAX_ALTAS_TOPE}."
)
MENSAJE_HORAS_ALTAS_INVALIDAS = (
    f"Las horas tienen que ser un número entero entre {HORAS_VENTANA_ALTAS_MINIMO} y "
    f"{HORAS_VENTANA_ALTAS_TOPE}."
)


def _texto_limite(maximo, horas):
    """``(20, 24)`` -> ``"20 altas cada 24 horas"``."""
    return (
        f"{maximo} {'alta' if maximo == 1 else 'altas'} cada {horas} "
        f"{'hora' if horas == 1 else 'horas'}"
    )


def fijar_limite_altas(psicologo, maximo, admin):
    """Give the psychologist their own maximum of new patients (1 to 500), from now on.

    The window stays the global one. Altas already made keep counting.
    """
    if not max_altas_valido(maximo):
        raise AccionNoAplicable(MENSAJE_MAX_ALTAS_INVALIDO)
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        anterior = ajuste.max_altas_pacientes
        ajuste.max_altas_pacientes = maximo
        ajuste.save(update_fields=["max_altas_pacientes", "actualizado_en"])
        detalle = f"Máximo propio {maximo}" + (
            f" (era {anterior})" if anterior is not None else " (era el global)"
        )
        accion = _registrar(psicologo, admin, AccionAdmin.ACCION_FIJAR_LIMITE_ALTAS, detalle)
    return ResultadoAccion(
        accion,
        f"Límite de altas propio fijado: hasta {maximo} pacientes nuevos en la ventana global.",
    )


def quitar_limite_altas(psicologo, admin):
    """Remove the psychologist's own maximum of new patients: the global one applies again."""
    with transaction.atomic():
        ajuste = _bloquear(psicologo, crear=False)
        if ajuste is None or ajuste.max_altas_pacientes is None:
            raise AccionNoAplicable("No tiene un límite de altas propio: no se cambió nada.")
        anterior = ajuste.max_altas_pacientes
        ajuste.max_altas_pacientes = None
        ajuste.save(update_fields=["max_altas_pacientes", "actualizado_en"])
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_QUITAR_LIMITE_ALTAS,
            f"Vuelve al global (era {anterior})",
        )
    return ResultadoAccion(accion, "Límite de altas propio quitado: vuelve al global.")


def configurar_limite_altas(maximo, horas, admin):
    """Set the global limit of new patients: ``maximo`` (1 to 500) every ``horas`` (1 to 720).

    Single row ``ConfiguracionAltas`` (created with the defaults if it does
    not exist), locked while it changes. Logged as an ``AccionAdmin``
    without psychologist. Unchanged values: ``AccionNoAplicable``.
    """
    if not max_altas_valido(maximo):
        raise AccionNoAplicable(MENSAJE_MAX_ALTAS_INVALIDO)
    if not horas_ventana_validas(horas):
        raise AccionNoAplicable(MENSAJE_HORAS_ALTAS_INVALIDAS)
    with transaction.atomic():
        ConfiguracionAltas.objects.get_or_create(pk=ConfiguracionAltas.PK_UNICA)
        configuracion = ConfiguracionAltas.objects.select_for_update().get(
            pk=ConfiguracionAltas.PK_UNICA
        )
        anterior = _texto_limite(configuracion.max_altas, configuracion.horas_ventana)
        if (configuracion.max_altas, configuracion.horas_ventana) == (maximo, horas):
            raise AccionNoAplicable(f"Ya es de {anterior}: no se cambió nada.")
        configuracion.max_altas = maximo
        configuracion.horas_ventana = horas
        configuracion.save(update_fields=["max_altas", "horas_ventana", "actualizado_en"])
        nuevo = _texto_limite(maximo, horas)
        accion = _registrar(
            None, admin, AccionAdmin.ACCION_CONFIGURAR_ALTAS, f"{nuevo} (era {anterior})"
        )
    return ResultadoAccion(accion, f"Límite global de altas: {nuevo}.")


def historial_global(limite=50):
    """The latest ``limite`` global changes (without psychologist), with the admin's email."""
    return list(
        AccionAdmin.objects.filter(psicologo__isnull=True)
        .select_related("admin")
        .only("accion", "detalle", "creado_en", "admin__email")[:limite]
    )


def historial(psicologo, limite=50):
    """The latest ``limite`` actions on the psychologist (with the admin's email)."""
    return list(
        AccionAdmin.objects.filter(psicologo_id=psicologo.pk)
        .select_related("admin")
        .only("accion", "detalle", "creado_en", "admin__email")[:limite]
    )


def suscripcion_para_mostrar(psicologo):
    """The current subscription or, if none, the latest one (from the prefetch if loaded)."""
    suscripciones = list(psicologo.suscripciones.all())
    return next(
        (s for s in suscripciones if s.estado in Suscripcion.ESTADOS_VIGENTES),
        suscripciones[0] if suscripciones else None,
    )
