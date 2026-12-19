"""Filtro de logging que oculta las credenciales de Mercado Pago.

Se engancha en el handler del logger "pagos" (ver LOGGING en settings.py):
reemplaza por "[oculto]" el MP_WEBHOOK_SECRET, el MP_CLIENT_SECRET, el
MP_PSIQUITO_ACCESS_TOKEN y las
claves de MP_TOKENS_CLAVE (y de NOTAS_CLAVE) configurados y, por las dudas, cualquier cosa con
pinta de credencial de MP (los access tokens ``TEST-...`` / ``APP_USR-...``
largos de cada profesional, y los refresh tokens ``TG-...``).
"""

import logging
import re

OCULTO = "[oculto]"

# Credenciales de MP: prefijo + un tramo largo de dígitos, letras y guiones
# (p. ej. TEST-1234567890123456-121212-abc...-123456789). El mínimo de 16
# evita tapar textos cortos normales como "TEST-1". Los refresh tokens de MP
# empiezan con TG- (p. ej. TG-5f1a2b3c4d5e6f7a8b9c0d1e-123456789).
PATRON_CREDENCIAL_MP = re.compile(r"\b(?:TEST|APP_USR|TG)-[0-9A-Za-z_-]{16,}")


def ocultar_secretos(texto):
    """Replace the configured MP credentials and MP-looking tokens in ``texto``."""
    from django.conf import settings

    if not texto:
        return texto
    if settings.configured:
        secretos = [
            getattr(settings, nombre, "")
            for nombre in ("MP_WEBHOOK_SECRET", "MP_CLIENT_SECRET", "MP_PSIQUITO_ACCESS_TOKEN")
        ]
        secretos.extend(getattr(settings, "MP_TOKENS_CLAVES", None) or ())
        # Las claves de las notas clínicas (NOTAS_CLAVE), por las dudas.
        secretos.extend(getattr(settings, "NOTAS_FERNET_KEYS", None) or ())
        for secreto in secretos:
            if secreto:
                texto = texto.replace(secreto, OCULTO)
    return PATRON_CREDENCIAL_MP.sub(OCULTO, texto)


class OcultarSecretosMP(logging.Filter):
    """Redact Mercado Pago credentials from log records (never drops them).

    The message is rendered with its args and replaced by the redacted text
    (``args`` emptied), and the traceback text is pre-rendered and redacted
    too, so the formatter cannot reintroduce a secret.
    """

    def filter(self, record):
        record.msg = ocultar_secretos(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = ocultar_secretos(record.exc_text)
        if record.stack_info:
            record.stack_info = ocultar_secretos(record.stack_info)
        return True
