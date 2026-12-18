"""Acciones del administrador sobre el plan de un profesional (``AjustePlan``).

Cada acción corre en una transacción: lock del psicólogo
(``select_for_update``, el mismo orden que el resto de los servicios), y
bajo ese lock el ``AjustePlan`` (``get_or_create`` + ``select_for_update``).
Deja un ``AccionAdmin`` con el administrador y un ``detalle`` corto, sin
datos personales.

Nada de esto toca Mercado Pago: una suscripción existente se sigue cobrando
igual. Los cambios valen desde ahora: la comisión de pagos ya creados no
cambia (``pagos.services.crear_pago`` la fija al crear el pago).
"""

import calendar
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from turnos.models import Psicologo

from .models import AccionAdmin, AjustePlan, Suscripcion
from .services import _en_prueba, suscripcion_vigente_de

DIAS_PRUEBA_MAXIMO = 180
MESES_PRO_MAXIMO = 24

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
    return AccionAdmin.objects.create(
        psicologo_id=psicologo.pk, admin=admin, accion=accion, detalle=detalle[:200]
    )


def _aviso_mp(psicologo):
    return AVISO_SUSCRIPCION_MP if suscripcion_vigente_de(psicologo) is not None else ""


def extender_prueba(psicologo, dias, admin, ahora=None):
    """Extend the free trial ``dias`` days (1 to ``DIAS_PRUEBA_MAXIMO``).

    From the latest of: now, the current extended trial, the end of the
    Mercado Pago trial in progress. MP's charges are not touched.
    """
    if not 1 <= dias <= DIAS_PRUEBA_MAXIMO:
        raise AccionNoAplicable(f"Los días tienen que ser entre 1 y {DIAS_PRUEBA_MAXIMO}.")
    ahora = ahora or timezone.now()
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        desde = [ahora]
        if ajuste.prueba_extendida_hasta:
            desde.append(ajuste.prueba_extendida_hasta)
        vigente = suscripcion_vigente_de(psicologo)
        if vigente is not None and _en_prueba(vigente, ahora):
            desde.append(vigente.proximo_cobro)
        ajuste.prueba_extendida_hasta = max(desde) + timedelta(days=dias)
        ajuste.save(update_fields=["prueba_extendida_hasta", "actualizado_en"])
        hasta = _fecha(ajuste.prueba_extendida_hasta)
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_EXTENDER_PRUEBA, f"+{dias} días, hasta {hasta}"
        )
        aviso = AVISO_SUSCRIPCION_MP if vigente is not None else ""
    return ResultadoAccion(accion, f"Prueba gratis extendida hasta el {hasta}.", aviso)


def dar_pro(psicologo, meses, admin, ahora=None):
    """Give Pro at no charge for ``meses`` calendar months (1 to ``MESES_PRO_MAXIMO``).

    From the latest of now and the current free Pro. MP is not touched.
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
        unidad = "mes" if meses == 1 else "meses"
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_DAR_PRO, f"+{meses} {unidad}, hasta {hasta}"
        )
        aviso = _aviso_mp(psicologo)
    return ResultadoAccion(accion, f"Pro sin cargo hasta el {hasta}.", aviso)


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
    nombres = {"prueba_extendida_hasta": "Prueba extendida", "pro_regalado_hasta": "Pro sin cargo"}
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
    return ResultadoAccion(accion, f"Beneficio quitado. {detalle}.")


def fijar_comision(psicologo, porcentaje, admin):
    """Fix the psychologist's fee (0 to 100, two decimals) from now on."""
    porcentaje = Decimal(porcentaje)
    if not porcentaje.is_finite() or not Decimal("0") <= porcentaje <= Decimal("100") or porcentaje.as_tuple().exponent < -2:
        raise AccionNoAplicable("La comisión tiene que ser entre 0 y 100, con hasta 2 decimales.")
    with transaction.atomic():
        ajuste = _bloquear(psicologo)
        ajuste.comision_porcentaje = porcentaje
        ajuste.save(update_fields=["comision_porcentaje", "actualizado_en"])
        texto = formatear_porcentaje(porcentaje)
        accion = _registrar(
            psicologo, admin, AccionAdmin.ACCION_FIJAR_COMISION, f"Comisión {texto}"
        )
    return ResultadoAccion(
        accion, f"Comisión fijada en {texto} para los cobros que se creen desde ahora."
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
    return ResultadoAccion(accion, "Comisión personalizada quitada: vuelve a la del plan.")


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
