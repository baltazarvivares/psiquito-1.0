"""Validación de la configuración de Mercado Pago (funciones puras).

``settings.py`` las llama al arrancar; están acá para poder testearlas sin
recargar los settings. Los mensajes de error NUNCA incluyen el valor del
token ni del secret: solo dicen qué variable revisar.
"""

import warnings
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

MP_ENTORNO_PRUEBA = "prueba"
MP_ENTORNO_PRODUCCION = "produccion"
MP_ENTORNOS = (MP_ENTORNO_PRUEBA, MP_ENTORNO_PRODUCCION)

# Límite de Mercado Pago para el texto que aparece en el resumen de la tarjeta.
STATEMENT_DESCRIPTOR_MAX = 22

RETENCION_MINUTOS_MIN = 15
RETENCION_MINUTOS_MAX = 60

# Comisión de Psiquito (marketplace_fee) de cada plan, en porcentaje del monto cobrado.
COMISION_PORCENTAJE_MAX = Decimal("50")


class ConfiguracionIncompletaWarning(UserWarning):
    """A partially configured optional feature (it stays off)."""


def validar_config_mp(entorno, client_id, client_secret, webhook_secret, claves):
    """Validate the Mercado Pago environment and return whether payments are enabled.

    Payments work only as a marketplace (each professional links their own
    account), so they are enabled when the marketplace is fully configured
    (``validar_marketplace``: client id, client secret, webhook secret and
    a token key). Raises ``ImproperlyConfigured`` (never echoing a value,
    only variable names) when:

    - ``entorno`` is not "prueba" or "produccion";
    - in "produccion", any of the four is missing (production must never
      fall back silently to "no payments").

    In "prueba" a partial configuration only warns (see
    ``validar_marketplace``) and payments stay off.
    """
    if entorno not in MP_ENTORNOS:
        raise ImproperlyConfigured(
            'MP_ENTORNO debe ser "prueba" o "produccion".'
        )
    if entorno == MP_ENTORNO_PRODUCCION:
        requeridas = (
            ("MP_CLIENT_ID", client_id),
            ("MP_CLIENT_SECRET", client_secret),
            ("MP_WEBHOOK_SECRET", webhook_secret),
            ("MP_TOKENS_CLAVE", claves),
        )
        faltan = [nombre for nombre, valor in requeridas if not valor]
        if faltan:
            raise ImproperlyConfigured(
                'Con MP_ENTORNO="produccion" hay que definir: '
                f"{', '.join(faltan)}."
            )
    return validar_marketplace(entorno, client_id, client_secret, webhook_secret, claves)


def validar_statement_descriptor(valor):
    """Return the card-statement text, or raise if empty or too long."""
    if not valor:
        raise ImproperlyConfigured("MP_STATEMENT_DESCRIPTOR no puede estar vacío.")
    if len(valor) > STATEMENT_DESCRIPTOR_MAX:
        raise ImproperlyConfigured(
            f"MP_STATEMENT_DESCRIPTOR puede tener hasta {STATEMENT_DESCRIPTOR_MAX} caracteres."
        )
    return valor


def validar_entero(nombre, valor, minimo=None, maximo=None):
    """Parse ``valor`` (raw env string) as an int within ``[minimo, maximo]``."""
    try:
        numero = int(valor)
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured(f"{nombre} debe ser un número entero.") from exc
    if minimo is not None and numero < minimo:
        raise ImproperlyConfigured(f"{nombre} debe ser {minimo} o más.")
    if maximo is not None and numero > maximo:
        raise ImproperlyConfigured(f"{nombre} debe ser {maximo} o menos.")
    return numero


def validar_site_url_sin_debug(debug, site_url):
    """With DEBUG off, SITE_URL must be https (emails, Mercado Pago return URLs)."""
    if not debug and not site_url.startswith("https://"):
        raise ImproperlyConfigured(
            "Con DEBUG desactivado, SITE_URL tiene que empezar con https://."
        )


def validar_site_url_produccion(entorno, site_url):
    """With Mercado Pago in production, SITE_URL must be https (return URLs)."""
    if entorno == MP_ENTORNO_PRODUCCION and not site_url.startswith("https://"):
        raise ImproperlyConfigured(
            'Con MP_ENTORNO="produccion", SITE_URL tiene que empezar con https://.'
        )


def origenes_csrf_confiables(site_url, extra=()):
    """CSRF_TRUSTED_ORIGINS: the https origin of SITE_URL plus ``extra``.

    Behind an https tunnel (sandbox tests) or a proxy without
    SECURE_PROXY_SSL_HEADER, Django sees the request as http and rejects every
    POST whose Origin is the public https host. Trusting SITE_URL's origin
    fixes it; an http SITE_URL needs nothing (same origin). ``extra`` comes
    from the CSRF_TRUSTED_ORIGINS variable and must carry the scheme.
    """
    origenes = []
    partes = urlsplit(site_url or "")
    if partes.scheme == "https" and partes.netloc:
        origenes.append(f"https://{partes.netloc}")
    for origen in extra:
        if "*" in origen:
            raise ImproperlyConfigured(
                "CSRF_TRUSTED_ORIGINS no admite comodines (*): listá cada origen "
                "completo (por ejemplo https://www.psiquito.com.ar)."
            )
        if "://" not in origen:
            raise ImproperlyConfigured(
                "Cada origen de CSRF_TRUSTED_ORIGINS tiene que incluir el esquema "
                "(por ejemplo https://psiquito.com.ar)."
            )
        if origen not in origenes:
            origenes.append(origen)
    return origenes


def validar_claves_tokens(valor, nombre="MP_TOKENS_CLAVE"):
    """Parse MP_TOKENS_CLAVE: one or more comma-separated Fernet keys.

    Returns the list of keys (empty if ``valor`` is empty). The first key
    encrypts and all of them decrypt (key rotation, see ``pagos.cifrado``).
    Raises ``ImproperlyConfigured`` if any item is not a valid Fernet key; the
    message says which position, never the value. ``nombre`` is the
    variable named in the message (also used for NOTAS_CLAVE, see
    ``historia.config``).
    """
    claves = [clave.strip() for clave in (valor or "").split(",") if clave.strip()]
    for posicion, clave in enumerate(claves, start=1):
        try:
            Fernet(clave)
        except (ValueError, TypeError):
            raise ImproperlyConfigured(
                f"{nombre}: la clave número {posicion} no es una clave "
                "Fernet válida. Generá una con:\n"
                '    python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            ) from None
    return claves


def validar_comision_porcentaje(nombre, valor, default="0"):
    """Parse the fee percentage ``nombre`` as a Decimal in [0, 50], max 2 decimals.

    For the plans' fees (``PLAN_GRATIS_COMISION_PORCENTAJE``,
    ``PLAN_PRO_COMISION_PORCENTAJE``). An empty value means ``default``.
    """
    texto = (valor or "").strip() or default
    try:
        porcentaje = Decimal(texto)
    except InvalidOperation:
        raise ImproperlyConfigured(
            f"{nombre} debe ser un número (por ejemplo 5 o 7.5)."
        ) from None
    if not porcentaje.is_finite():
        raise ImproperlyConfigured(
            f"{nombre} debe ser un número (por ejemplo 5 o 7.5)."
        )
    if not Decimal("0") <= porcentaje <= COMISION_PORCENTAJE_MAX:
        raise ImproperlyConfigured(
            f"{nombre} debe estar entre 0 y {COMISION_PORCENTAJE_MAX}."
        )
    if porcentaje.as_tuple().exponent < -2 and porcentaje != porcentaje.quantize(Decimal("0.01")):
        raise ImproperlyConfigured(
            f"{nombre} puede tener hasta 2 decimales."
        )
    return porcentaje.quantize(Decimal("0.01"))


def validar_marketplace(entorno, client_id, client_secret, webhook_secret, claves):
    """Return whether the Mercado Pago marketplace is fully configured.

    Complete means the application's ``client_id`` and ``client_secret``,
    the webhook secret and at least one token key. Partially configured in
    "prueba" returns False (marketplace off) and, if any of the four is
    defined (also the webhook secret alone), warns with
    ``ConfiguracionIncompletaWarning`` naming the missing ones. In
    "produccion", defining any of the client id, client secret or token key
    requires all: the error lists the missing variable names (with the
    webhook secret alone this function returns False; ``validar_config_mp``
    already requires the four in "produccion"). Never a value, in the
    warning nor in the error.
    """
    requeridas = (
        ("MP_CLIENT_ID", client_id),
        ("MP_CLIENT_SECRET", client_secret),
        ("MP_WEBHOOK_SECRET", webhook_secret),
        ("MP_TOKENS_CLAVE", claves),
    )
    faltan = [nombre for nombre, valor in requeridas if not valor]
    if not faltan:
        return True
    alguna_definida = bool(client_id or client_secret or claves)
    if entorno == MP_ENTORNO_PRODUCCION and alguna_definida:
        raise ImproperlyConfigured(
            'Con MP_ENTORNO="produccion", para cobrar como marketplace hay que '
            f"definir también: {', '.join(faltan)}."
        )
    if alguna_definida or (webhook_secret and entorno != MP_ENTORNO_PRODUCCION):
        warnings.warn(
            "La vinculación de cuentas de Mercado Pago (marketplace) queda apagada: "
            f"falta definir {', '.join(faltan)}.",
            ConfiguracionIncompletaWarning,
            stacklevel=2,
        )
    return False
