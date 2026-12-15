"""Filtros de presentación compartidos por las pantallas del panel.

``{% load formato %}`` y ``{{ turno.precio|pesos }}`` → ``"$ 20.000"``.
No depende de USE_THOUSAND_SEPARATOR ni del locale del servidor.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import template
from django.http import QueryDict

from ..analisis import formato_numero

register = template.Library()

SIN_PRECIO = "—"


def formato_pesos_ui(valor, vacio=SIN_PRECIO):
    """``20000`` → ``"$ 20.000"``; ``20000.5`` → ``"$ 20.000,50"``;
    ``-2700`` → ``"-$ 2.700"``; ``None``/``""``/no numérico → ``vacio``."""
    if valor is None or valor == "":
        return vacio
    try:
        numero = Decimal(str(valor))
    except (InvalidOperation, ValueError, TypeError):
        return vacio
    if not numero.is_finite():
        return vacio
    try:
        # Too many digits to round to cents (p. ej. 1e30): no se formatea.
        numero = numero.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        decimales = 0 if numero == numero.to_integral_value() else 2
        texto = formato_numero(numero, decimales)
    except (InvalidOperation, ValueError, OverflowError):
        return vacio
    if texto.startswith("-"):
        return f"-$ {texto[1:]}"
    return f"$ {texto}"


@register.filter
def pesos(valor):
    """Monto en pesos con miles con punto y decimales con coma."""
    return formato_pesos_ui(valor)


@register.filter
def etiqueta_estado(estado):
    """``"realizado"`` → ``"Asistió"`` (texto visible de ``forms.ESTADO_LABELS``).

    Las retenciones (fuera de ESTADO_LABELS) usan la etiqueta del modelo:
    ``"pendiente_pago"`` → ``"Pendiente de pago"``.
    """
    from ..forms import ESTADO_LABELS
    from ..models import Turno

    if estado in ESTADO_LABELS:
        return ESTADO_LABELS[estado]
    return dict(Turno.ESTADO_CHOICES).get(estado, str(estado).capitalize())


@register.simple_tag(takes_context=True)
def url_filtro_estado(context, estado=""):
    """URL del listado con otro estado, conservando la fecha y la búsqueda
    actuales (``fecha_filtro`` y ``busqueda`` del contexto). Sin ``estado``
    quita solo el filtro de estado."""
    params = QueryDict(mutable=True)
    if estado:
        params["estado"] = estado
    fecha = context.get("fecha_filtro")
    if fecha:
        params["fecha"] = fecha
    busqueda = context.get("busqueda")
    if busqueda:
        params["q"] = busqueda
    ruta = context["request"].path
    return f"{ruta}?{params.urlencode()}" if params else ruta


@register.filter
def slot_ocupado(slot, dia):
    """Si un turno activo (no cancelado) se superpone con la franja ``slot``
    del ``dia`` de la vista semanal (``calendario.construir_semana``). Esas
    franjas no se muestran como link "Agendar": el bloque del turno las tapa."""
    from ..calendario import SLOT_MINUTOS
    from ..models import Turno

    hora = slot.get("hora")
    if hora is None:
        return False
    inicio = hora.hour * 60 + hora.minute
    fin = inicio + SLOT_MINUTOS
    return any(
        item["turno"].estado != Turno.ESTADO_CANCELADO
        and item["inicio"] < fin
        and inicio < item["fin"]
        for item in dia.get("turnos", ())
    )


@register.filter
def nombre_dia(indice):
    """``0`` → ``"lunes"`` … ``6`` → ``"domingo"`` (como ``date.weekday()``)."""
    from ..models import NOMBRES_DIA_SEMANA

    try:
        return NOMBRES_DIA_SEMANA[int(indice)]
    except (TypeError, ValueError, IndexError):
        return ""
