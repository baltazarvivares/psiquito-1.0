"""Avisos del plan en el panel del profesional: ``{% load planes_panel %}``."""

from django import template

register = template.Library()


def _psicologo(context):
    usuario = getattr(context.get("request"), "user", None)
    return getattr(usuario, "psicologo", None) if usuario is not None else None


@register.inclusion_tag("planes/_aviso_limite_pacientes.html", takes_context=True)
def aviso_limite_pacientes(context):
    """Notice on Pacientes when the Free plan is near or at its patient limit."""
    from ..services import aviso_limite_pacientes as calcular_aviso

    psicologo = _psicologo(context)
    return {"aviso": calcular_aviso(psicologo) if psicologo else None}


@register.inclusion_tag("planes/_aviso_cobro_rechazado.html", takes_context=True)
def aviso_cobro_rechazado(context):
    """Discreet notice on the home page when the last Pro charge was rejected."""
    from ..services import cobro_pro_rechazado

    psicologo = _psicologo(context)
    return {"rechazado": bool(psicologo and cobro_pro_rechazado(psicologo))}
