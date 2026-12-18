"""Validación de la configuración de los planes (funciones puras).

``settings.py`` las llama al arrancar; están acá para poder testearlas sin
recargar los settings. Los mensajes de error nunca muestran el valor
recibido: solo dicen qué variable revisar (igual que ``pagos.config``).
"""

import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

PRECIO_USD_MAX = Decimal("1000")
# Casas de dolarapi.com: oficial, blue, bolsa, contadoconliqui, mayorista,
# cripto, tarjeta... Solo letras minúsculas (va en la URL).
PATRON_CASA = re.compile(r"^[a-z]{1,30}$")
MARCADOR_CASA = "{casa}"


def validar_precio_usd(nombre, valor, default="10"):
    """Parse ``valor`` as a Decimal price in USD: > 0, <= 1000, up to 2 decimals."""
    texto = (valor or "").strip() or default
    try:
        precio = Decimal(texto)
    except InvalidOperation:
        raise ImproperlyConfigured(f"{nombre} debe ser un número (por ejemplo 10 o 9.99).") from None
    if not precio.is_finite():
        raise ImproperlyConfigured(f"{nombre} debe ser un número (por ejemplo 10 o 9.99).")
    if not Decimal("0") < precio <= PRECIO_USD_MAX:
        raise ImproperlyConfigured(f"{nombre} debe ser mayor que 0 y hasta {PRECIO_USD_MAX}.")
    if precio != precio.quantize(Decimal("0.01")):
        raise ImproperlyConfigured(f"{nombre} puede tener hasta 2 decimales.")
    return precio.quantize(Decimal("0.01"))


def validar_casa_dolar(nombre, valor, default="oficial"):
    """The dolarapi "casa" (``oficial``, ``blue``...): lowercase letters only."""
    casa = (valor or "").strip().lower() or default
    if not PATRON_CASA.match(casa):
        raise ImproperlyConfigured(
            f'{nombre} tiene que ser el nombre de una cotización de dolarapi.com '
            '(solo letras, por ejemplo "oficial" o "blue").'
        )
    return casa


def validar_url_cotizacion(nombre, valor, default):
    """https URL of the quote API with the ``{casa}`` placeholder."""
    url = (valor or "").strip() or default
    partes = urlsplit(url)
    if partes.scheme != "https" or not partes.netloc:
        raise ImproperlyConfigured(f"{nombre} tiene que ser una URL https.")
    if url.count(MARCADOR_CASA) != 1 or "{" in url.replace(MARCADOR_CASA, ""):
        raise ImproperlyConfigured(
            f"{nombre} tiene que incluir una vez {MARCADOR_CASA} (donde va la cotización)."
        )
    return url


def validar_token_opcional(nombre, valor):
    """Optional access token: empty, or a single word (no spaces)."""
    token = (valor or "").strip()
    if token and any(caracter.isspace() for caracter in token):
        raise ImproperlyConfigured(f"{nombre} no puede tener espacios.")
    return token
