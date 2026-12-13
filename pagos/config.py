"""Validación de la configuración de Mercado Pago (funciones puras).

``settings.py`` las llama al arrancar; están acá para poder testearlas sin
recargar los settings. Los mensajes de error NUNCA incluyen el valor del
token ni del secret: solo dicen qué variable revisar.
"""

from urllib.parse import urlsplit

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
        if "://" not in origen:
            raise ImproperlyConfigured(
                "Cada origen de CSRF_TRUSTED_ORIGINS tiene que incluir el esquema "
                "(por ejemplo https://psiquito.com.ar)."
            )
        if origen not in origenes:
            origenes.append(origen)
    return origenes
