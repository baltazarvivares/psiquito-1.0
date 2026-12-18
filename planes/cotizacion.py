"""Cotización del dólar para el precio en pesos del plan Pro.

El precio del plan está en dólares (``PLAN_PRO_PRECIO_USD``) y se cobra en
pesos con el valor de venta del dólar ``PLAN_PRO_DOLAR_CASA`` ("oficial"
por defecto) que publica una API pública (``PLAN_DOLAR_API_URL``,
dolarapi.com). Se guarda una fila por día y casa (``CotizacionDolar``); el
comando ``actualizar_cotizacion_dolar`` la actualiza una vez por día.

Si la API falla se usa la última guardada, mientras no tenga más de
``PLAN_COTIZACION_MAX_DIAS`` días (``cotizacion_para_cobrar``); sin una
cotización reciente no se puede suscribir ni se ajustan montos
(``planes.services``).

Los logs llevan solo el código HTTP o la clase del error: nunca el body.
"""

import logging
from decimal import ROUND_CEILING, Decimal, InvalidOperation

import requests
from django.conf import settings
from django.utils import timezone

from .models import CotizacionDolar

logger = logging.getLogger("planes")

FUENTE_DOLARAPI = "dolarapi"
TIMEOUT_SEGUNDOS = 5.0
# Rango razonable del valor de venta (pesos por dólar): fuera de esto es un
# dato roto de la API, no una cotización.
VALOR_MINIMO = Decimal("1")
VALOR_MAXIMO = Decimal("1000000")
# Un salto mayor que este factor respecto de la última guardada (para arriba
# o para abajo) se rechaza: protege de un dato con la coma corrida (x10,
# x100). Una devaluación real grande (la de 2023 fue x2,2) pasa. Si dos
# corridas seguidas dan el mismo valor que salta (con esta tolerancia
# relativa), se acepta: el salto es real (``_verificar_salto``).
FACTOR_MAXIMO_DE_SALTO = Decimal("3")
TOLERANCIA_SALTO_REPETIDO = Decimal("0.05")
CENTAVOS = Decimal("0.01")
UN_PESO = Decimal("1")


class CotizacionInvalida(Exception):
    """The quote API failed or returned an unusable value (safe to log)."""


def _casa():
    return settings.PLAN_PRO_DOLAR_CASA


def cotizacion_vigente(casa=None):
    """The latest saved quote of ``casa`` (today's if there is one), or ``None``."""
    hoy = timezone.localdate()
    return (
        CotizacionDolar.objects.filter(casa=casa or _casa(), fecha__lte=hoy)
        .order_by("-fecha")
        .first()
    )


def cotizacion_vencida(cotizacion, hoy=None):
    """Whether ``cotizacion`` is older than ``PLAN_COTIZACION_MAX_DIAS`` days."""
    hoy = hoy or timezone.localdate()
    return (hoy - cotizacion.fecha).days > settings.PLAN_COTIZACION_MAX_DIAS


def cotizacion_para_cobrar(casa=None):
    """The current quote if it is recent enough to charge with, else ``None``.

    ``None`` when there is none or the last one is older than
    ``PLAN_COTIZACION_MAX_DIAS`` (``cotizacion_vencida``): the API has been
    failing for days and the price in pesos may be far off.
    """
    cotizacion = cotizacion_vigente(casa)
    if cotizacion is None or cotizacion_vencida(cotizacion):
        return None
    return cotizacion


def _valor_venta(cuerpo):
    """``venta`` of the API response as a Decimal (2 decimals), validated."""
    if not isinstance(cuerpo, dict):
        raise CotizacionInvalida("respuesta que no es un objeto JSON")
    venta = cuerpo.get("venta")
    if isinstance(venta, bool) or not isinstance(venta, (int, float, str)):
        raise CotizacionInvalida("respuesta sin valor de venta")
    try:
        valor = Decimal(str(venta).strip())
    except InvalidOperation:
        raise CotizacionInvalida("valor de venta que no es un número") from None
    if not valor.is_finite() or not VALOR_MINIMO <= valor <= VALOR_MAXIMO:
        raise CotizacionInvalida("valor de venta fuera de rango")
    return valor.quantize(CENTAVOS)


def _consultar_api(casa):
    """Ask the quote API; return the validated selling price or raise ``CotizacionInvalida``."""
    url = settings.PLAN_DOLAR_API_URL.replace("{casa}", casa)
    try:
        respuesta = requests.get(
            url, timeout=TIMEOUT_SEGUNDOS, headers={"Accept": "application/json"}
        )
    except requests.RequestException as exc:
        raise CotizacionInvalida(f"error de red ({type(exc).__name__})") from None
    if respuesta.status_code != 200:
        raise CotizacionInvalida(f"la API respondió {respuesta.status_code}")
    try:
        cuerpo = respuesta.json()
    except ValueError:
        raise CotizacionInvalida("respuesta que no es JSON") from None
    return _valor_venta(cuerpo)


def _verificar_salto(valor, anterior):
    """Reject ``valor`` if it jumps more than ``FACTOR_MAXIMO_DE_SALTO`` times.

    The rejected value is kept on ``anterior`` (``salto_rechazado``): if the
    next run gets it again (within ``TOLERANCIA_SALTO_REPETIDO``) it is
    accepted, since a data error rarely repeats and a real jump does. Any
    accepted value clears the candidate (``obtener_cotizacion_del_dia``).
    """
    if anterior is None:
        return
    previo = anterior.valor_venta
    if previo / FACTOR_MAXIMO_DE_SALTO <= valor <= previo * FACTOR_MAXIMO_DE_SALTO:
        return
    candidato = anterior.salto_rechazado
    if candidato is not None and abs(valor - candidato) <= candidato * TOLERANCIA_SALTO_REPETIDO:
        logger.warning(
            "La cotización del dólar %s saltó más de %s veces respecto de la del %s y se "
            "repitió en dos corridas seguidas: se acepta.",
            anterior.casa, FACTOR_MAXIMO_DE_SALTO, f"{anterior.fecha:%d/%m/%Y}",
        )
        return
    anterior.salto_rechazado = valor
    anterior.save(update_fields=["salto_rechazado"])
    raise CotizacionInvalida(
        f"salto demasiado grande respecto de la cotización del {anterior.fecha:%d/%m/%Y} "
        "(si la próxima corrida da lo mismo, se acepta)"
    )


def obtener_cotizacion_del_dia(ahora=None):
    """Fetch today's quote and save (or update) it; return the quote to use.

    On success, today's ``CotizacionDolar`` (created or updated). If the
    API fails or returns an unusable value, a warning is logged (never the
    body) and the last saved one is returned (``cotizacion_vigente``), or
    ``None`` if there is none. Compare ``fecha`` with today to know which
    happened.
    """
    ahora = ahora or timezone.now()
    hoy = timezone.localdate(ahora)
    casa = _casa()
    anterior = cotizacion_vigente(casa)
    try:
        valor = _consultar_api(casa)
        _verificar_salto(valor, anterior)
    except CotizacionInvalida as exc:
        logger.warning(
            "No se pudo actualizar la cotización del dólar %s: %s. Se usa la última guardada.",
            casa, exc,
        )
        return anterior
    cotizacion, _creada = CotizacionDolar.objects.update_or_create(
        fecha=hoy,
        casa=casa,
        defaults={
            "valor_venta": valor,
            "fuente": FUENTE_DOLARAPI,
            "obtenida_en": ahora,
            "salto_rechazado": None,
        },
    )
    if anterior is not None and anterior.pk != cotizacion.pk and anterior.salto_rechazado:
        CotizacionDolar.objects.filter(pk=anterior.pk).update(salto_rechazado=None)
    return cotizacion


def precio_pro_ars(cotizacion, precio_usd=None):
    """Monthly price of the Pro plan in pesos: USD price x selling price.

    ``cotizacion``: a ``CotizacionDolar`` or the selling price (Decimal).
    Rounded UP to whole pesos (``ROUND_CEILING``): the charge is never
    below the USD price and the amount shown/charged has no cents (e.g.
    10 x 1234.56 = 12345.60 -> 12346).
    """
    valor = getattr(cotizacion, "valor_venta", cotizacion)
    precio_usd = settings.PLAN_PRO_PRECIO_USD if precio_usd is None else precio_usd
    return (Decimal(precio_usd) * Decimal(valor)).quantize(UN_PESO, rounding=ROUND_CEILING)
