"""Consultas (solo lectura) del panel de pagos del profesional.

Cada profesional ve únicamente SUS pagos (``Pago.psicologo``). Lo que se
muestra es solo lo guardado en la base: ids de Mercado Pago, estados,
montos y la auditoría; nunca el payload ni datos de tarjeta.

Filtro "A devolver" (``FILTRO_A_DEVOLVER``): todo pago que necesita que el
profesional haga algo con la plata:

- estado "a_devolver" (incluye los pagos adicionales por otro monto, que
  se crean directamente así); se resuelven devolviendo o marcando devuelto;
- aprobado o devuelto en parte con una disputa (mediación) de MP abierta;
- devuelto en parte por un contracargo parcial;
- devuelto (todo o en parte) con un contracargo posterior a la devolución.

Las tres últimas son marcas de revisión: cada una sale del último evento de
su grupo (disputa: apertura / cierre de MP / revisado; contracargo:
contracargo parcial / contracargo sobre devuelto / revisado). Queda abierta
si ese último evento la abrió; "Marcar como revisado"
(``services.marcar_revisado``) agrega un evento de revisión que la cierra,
y una disputa o contracargo nuevos, posteriores, la vuelven a abrir.
"""

from django.db.models import Count, OuterRef, Q, Subquery

from .conciliacion import (
    DETALLE_CONTRACARGO_PARCIAL,
    DETALLE_CONTRACARGO_SOBRE_DEVUELTO,
    DETALLE_MEDIACION,
    DETALLE_MEDIACION_CERRADA,
)
from .models import EventoPago, Pago
from .services import DETALLE_REVISADO_POR_PROFESIONAL

FILTRO_A_DEVOLVER = "a_devolver"
PAGOS_POR_PAGINA = 25

MOTIVO_MEDIACION = "En disputa en Mercado Pago"
MOTIVO_CONTRACARGO_PARCIAL = "Contracargo parcial"
MOTIVO_CONTRACARGO_SOBRE_DEVUELTO = "Contracargo sobre un pago ya devuelto"

ESTADOS_CON_DINERO_ACREDITADO = (Pago.ESTADO_APROBADO, Pago.ESTADO_DEVUELTO_PARCIAL)
ESTADOS_DEVUELTOS = (Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO_PARCIAL)

# Prefijos del ``detalle`` de los eventos de cada grupo de revisión.
EVENTOS_DISPUTA = (DETALLE_MEDIACION, DETALLE_MEDIACION_CERRADA, DETALLE_REVISADO_POR_PROFESIONAL)
EVENTOS_CONTRACARGO = (
    DETALLE_CONTRACARGO_PARCIAL, DETALLE_CONTRACARGO_SOBRE_DEVUELTO,
    DETALLE_REVISADO_POR_PROFESIONAL,
)

# Dónde se guarda en el request la cantidad "A devolver" (una consulta por
# request: la usan la lista, la navegación y el inicio).
ATRIBUTO_CACHE_CANTIDAD = "_pagos_cantidad_a_devolver"


def _ultimo_detalle(prefijos):
    """Subquery: ``detalle`` of the payment's newest event among ``prefijos``."""
    filtro = Q()
    for prefijo in prefijos:
        filtro |= Q(detalle__startswith=prefijo)
    return Subquery(
        EventoPago.objects.filter(filtro, pago=OuterRef("pk"))
        .order_by("-creado_en", "-pk")
        .values("detalle")[:1]
    )


def _anotar_revision(pagos):
    """Annotate ``ultimo_evento_disputa`` and ``ultimo_evento_contracargo``."""
    return pagos.annotate(
        ultimo_evento_disputa=_ultimo_detalle(EVENTOS_DISPUTA),
        ultimo_evento_contracargo=_ultimo_detalle(EVENTOS_CONTRACARGO),
    )


def _q_revision():
    return (
        Q(
            estado__in=ESTADOS_CON_DINERO_ACREDITADO,
            ultimo_evento_disputa__startswith=DETALLE_MEDIACION,
        )
        | Q(
            estado=Pago.ESTADO_DEVUELTO_PARCIAL,
            ultimo_evento_contracargo__startswith=DETALLE_CONTRACARGO_PARCIAL,
        )
        | Q(
            estado__in=ESTADOS_DEVUELTOS,
            ultimo_evento_contracargo__startswith=DETALLE_CONTRACARGO_SOBRE_DEVUELTO,
        )
    )


def _q_a_devolver():
    return Q(estado=Pago.ESTADO_A_DEVOLVER) | _q_revision()


def pagos_del_psicologo(psicologo):
    """All the payments of ``psicologo`` (with appointment and patient), annotated."""
    return _anotar_revision(
        Pago.objects.filter(psicologo=psicologo).select_related("turno", "turno__paciente")
    )


def pagos_a_devolver(psicologo):
    """Payments of ``psicologo`` in the "A devolver" filter (module docstring)."""
    return pagos_del_psicologo(psicologo).filter(_q_a_devolver())


def cantidad_a_devolver(psicologo):
    """How many payments of ``psicologo`` need a refund or a review."""
    return pagos_a_devolver(psicologo).count()


def cantidad_a_devolver_del_request(request, psicologo):
    """``cantidad_a_devolver`` computed once per request (cached on it)."""
    if not hasattr(request, ATRIBUTO_CACHE_CANTIDAD):
        setattr(request, ATRIBUTO_CACHE_CANTIDAD, cantidad_a_devolver(psicologo))
    return getattr(request, ATRIBUTO_CACHE_CANTIDAD)


def filtrar_pagos(psicologo, estado="", desde=None, hasta=None):
    """Payments of ``psicologo`` filtered by status and appointment date range.

    ``estado``: ``FILTRO_A_DEVOLVER`` (the extended filter), one of
    ``Pago.ESTADO_CHOICES`` or empty (all). ``desde`` / ``hasta``: dates
    of the appointment, both inclusive. Newest payments first.
    """
    pagos = pagos_del_psicologo(psicologo)
    if estado == FILTRO_A_DEVOLVER:
        pagos = pagos.filter(_q_a_devolver())
    elif estado:
        pagos = pagos.filter(estado=estado)
    if desde:
        pagos = pagos.filter(turno__fecha__gte=desde)
    if hasta:
        pagos = pagos.filter(turno__fecha__lte=hasta)
    return pagos.order_by("-creado_en", "-pk")


def resumen_por_estado(psicologo):
    """``{estado: cantidad}`` of the psychologist's payments, plus ``total``."""
    conteos = dict(
        Pago.objects.filter(psicologo=psicologo)
        .order_by()  # Sin el ordering del modelo, que se colaría en el GROUP BY.
        .values("estado")
        .annotate(cantidad=Count("pk"))
        .values_list("estado", "cantidad")
    )
    conteos["total"] = sum(conteos.values())
    return conteos


def motivo_revision(pago):
    """Why an annotated payment has an open review mark, or ``""``.

    Same rules as ``_q_revision``. "a_devolver" payments have none (their
    status already says it).
    """
    disputa = getattr(pago, "ultimo_evento_disputa", None) or ""
    contracargo = getattr(pago, "ultimo_evento_contracargo", None) or ""
    if pago.estado in ESTADOS_CON_DINERO_ACREDITADO and disputa.startswith(DETALLE_MEDIACION):
        return MOTIVO_MEDIACION
    if pago.estado in ESTADOS_DEVUELTOS and contracargo.startswith(
        DETALLE_CONTRACARGO_SOBRE_DEVUELTO
    ):
        return MOTIVO_CONTRACARGO_SOBRE_DEVUELTO
    if pago.estado == Pago.ESTADO_DEVUELTO_PARCIAL and contracargo.startswith(
        DETALLE_CONTRACARGO_PARCIAL
    ):
        return MOTIVO_CONTRACARGO_PARCIAL
    return ""


def pago_anotado(id_pago):
    """The annotated payment ``id_pago`` (any professional's), or ``None``.

    For services that already checked ownership (``services.marcar_revisado``).
    """
    return _anotar_revision(Pago.objects.filter(pk=id_pago)).first()


def pago_del_panel(psicologo, id_pago):
    """The annotated payment ``id_pago`` of ``psicologo``, or ``None``."""
    return pagos_del_psicologo(psicologo).filter(pk=id_pago).first()
