"""Etiquetas del panel de pagos: ``{% load pagos_panel %}``."""

from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def pagos_a_devolver(context):
    """How many payments of the logged-in professional need a refund (0 otherwise).

    One query per request (``panel.cantidad_a_devolver_del_request``: the
    payments list, the nav and the home page share the cached value).
    """
    request = context.get("request")
    usuario = getattr(request, "user", None)
    if usuario is None or not hasattr(usuario, "psicologo"):
        return 0
    from ..panel import cantidad_a_devolver_del_request

    return cantidad_a_devolver_del_request(request, usuario.psicologo)


@register.inclusion_tag("pagos/_estado_pago.html")
def estado_pago(estado, etiqueta=""):
    """Payment status badge: decorative icon + visible text (never color alone)."""
    from ..models import Pago

    return {"estado": estado, "etiqueta": etiqueta or dict(Pago.ESTADO_CHOICES).get(estado, estado)}
