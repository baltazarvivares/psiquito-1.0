"""Filtros de formato de la pestaña "Análisis" (montos y porcentajes)."""

from django import template

from ..analisis import SIN_INFORMACION, formato_porcentaje
from .formato import formato_pesos_ui

register = template.Library()


@register.filter
def pesos(valor):
    """``4500`` → ``"$ 4.500"``; ``None`` → "sin información".

    Mismo formato que ``formato.pesos`` (resto del panel)."""
    return formato_pesos_ui(valor, vacio=SIN_INFORMACION)


@register.filter
def porcentaje(valor):
    """``25`` → ``"25,0 %"``; ``None`` → "sin información"."""
    return formato_porcentaje(valor)
