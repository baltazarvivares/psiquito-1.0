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

# Prefijos de las credenciales de Mercado Pago. Las de prueba "clásicas"
# empiezan con TEST-; las de producción (y las de usuarios de prueba) con
# APP_USR-.
PREFIJO_PRUEBA = "TEST-"
PREFIJO_APP_USR = "APP_USR-"

# Límite de Mercado Pago para el texto que aparece en el resumen de la tarjeta.
STATEMENT_DESCRIPTOR_MAX = 22

RETENCION_MINUTOS_MIN = 15
RETENCION_MINUTOS_MAX = 60

# Comisión de Psiquito (marketplace_fee), en porcentaje del monto cobrado.
COMISION_PORCENTAJE_MAX = Decimal("50")


class ConfiguracionIncompletaWarning(UserWarning):
    """A partially configured optional feature (it stays off)."""


def validar_config_mp(entorno, token, secret, permitir_app_usr=False):
    """Validate the Mercado Pago environment and credentials.

    Returns whether payments are enabled (``token`` and ``secret`` both
    set). In "prueba" an empty token skips the prefix check: payments are
    just disabled. Raises ``ImproperlyConfigured`` (never echoing the token or
    the secret) when:

    - ``entorno`` is not "prueba" or "produccion";
    - in "prueba", the token is not a ``TEST-`` one (``APP_USR-`` is also
      accepted, for test-user credentials, only with ``permitir_app_usr``);
    - in "produccion", the token is a ``TEST-`` one, or the token or the
      secret is missing (production must never fall back silently to "no
      payments").
    """
    if entorno not in MP_ENTORNOS:
        raise ImproperlyConfigured(
            'MP_ENTORNO debe ser "prueba" o "produccion".'
        )
    if token:
        if entorno == MP_ENTORNO_PRUEBA:
            es_prueba = token.startswith(PREFIJO_PRUEBA)
            es_app_usr_permitido = permitir_app_usr and token.startswith(PREFIJO_APP_USR)
            if not (es_prueba or es_app_usr_permitido):
                raise ImproperlyConfigured(
                    'Con MP_ENTORNO="prueba", MP_ACCESS_TOKEN tiene que ser una '
                    "credencial de prueba (empieza con TEST-). Si usás las "
                    "credenciales APP_USR- de un usuario de prueba, definí "
                    "MP_PERMITIR_APP_USR_EN_PRUEBA=true."
                )
        elif token.startswith(PREFIJO_PRUEBA):
            raise ImproperlyConfigured(
                'Con MP_ENTORNO="produccion", MP_ACCESS_TOKEN no puede ser una '
                "credencial de prueba (TEST-). Usá las credenciales de producción."
            )
    if entorno == MP_ENTORNO_PRODUCCION and not (token and secret):
        raise ImproperlyConfigured(
            'Con MP_ENTORNO="produccion" hay que definir MP_ACCESS_TOKEN y '
            "MP_WEBHOOK_SECRET."
        )
    return bool(token and secret)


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


def validar_claves_tokens(valor):
    """Parse MP_TOKENS_CLAVE: one or more comma-separated Fernet keys.

    Returns the list of keys (empty if ``valor`` is empty). The first key
    encrypts and all of them decrypt (key rotation, see ``pagos.cifrado``).
    Raises ``ImproperlyConfigured`` if any item is not a valid Fernet key; the
    message says which position, never the value.
    """
    claves = [clave.strip() for clave in (valor or "").split(",") if clave.strip()]
    for posicion, clave in enumerate(claves, start=1):
        try:
            Fernet(clave)
        except (ValueError, TypeError):
            raise ImproperlyConfigured(
                f"MP_TOKENS_CLAVE: la clave número {posicion} no es una clave "
                "Fernet válida. Generá una con:\n"
                '    python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            ) from None
    return claves


def validar_comision_porcentaje(valor):
    """Parse MP_COMISION_PORCENTAJE as a Decimal in [0, 50], max 2 decimals.

    An empty value means no commission (``Decimal("0")``).
    """
    texto = (valor or "").strip() or "0"
    try:
        porcentaje = Decimal(texto)
    except InvalidOperation:
        raise ImproperlyConfigured(
            "MP_COMISION_PORCENTAJE debe ser un número (por ejemplo 5 o 7.5)."
        ) from None
    if not porcentaje.is_finite():
        raise ImproperlyConfigured(
            "MP_COMISION_PORCENTAJE debe ser un número (por ejemplo 5 o 7.5)."
        )
    if not Decimal("0") <= porcentaje <= COMISION_PORCENTAJE_MAX:
        raise ImproperlyConfigured(
            f"MP_COMISION_PORCENTAJE debe estar entre 0 y {COMISION_PORCENTAJE_MAX}."
        )
    if porcentaje.as_tuple().exponent < -2 and porcentaje != porcentaje.quantize(Decimal("0.01")):
        raise ImproperlyConfigured(
            "MP_COMISION_PORCENTAJE puede tener hasta 2 decimales."
        )
    return porcentaje.quantize(Decimal("0.01"))


def validar_marketplace(entorno, client_id, client_secret, webhook_secret, claves):
    """Return whether the Mercado Pago marketplace is fully configured.

    Complete means the application's ``client_id`` and ``client_secret``,
    the webhook secret and at least one token key. Partially configured in
    "prueba" returns False (marketplace off) and, if any of the marketplace
    variables (client id, client secret, token key) is defined, warns with
    ``ConfiguracionIncompletaWarning`` naming the missing ones. In
    "produccion", defining any of them requires all: the error lists the
    missing variable names. Never a value, in the warning nor in the error.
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
    if alguna_definida:
        warnings.warn(
            "La vinculación de cuentas de Mercado Pago (marketplace) queda apagada: "
            f"falta definir {', '.join(faltan)}.",
            ConfiguracionIncompletaWarning,
            stacklevel=2,
        )
    return False
