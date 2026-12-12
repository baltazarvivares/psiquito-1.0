"""Filtro de logging que oculta las credenciales de Mercado Pago.

Se engancha en el handler del logger "pagos" (ver LOGGING en settings.py):
reemplaza por "[oculto]" el MP_ACCESS_TOKEN y el MP_WEBHOOK_SECRET
configurados y, por las dudas, cualquier cosa con pinta de credencial de MP
(``TEST-...`` / ``APP_USR-...`` largos), aunque no sea la configurada.
"""

import logging
import re

OCULTO = "[oculto]"

# Credenciales de MP: prefijo + un tramo largo de dígitos, letras y guiones
# (p. ej. TEST-1234567890123456-121212-abc...-123456789). El mínimo de 16
# evita tapar textos cortos normales como "TEST-1".
PATRON_CREDENCIAL_MP = re.compile(r"\b(?:TEST|APP_USR)-[0-9A-Za-z_-]{16,}")


def ocultar_secretos(texto):
    """Replace the configured MP credentials and MP-looking tokens in ``texto``."""
    from django.conf import settings

    if not texto:
        return texto
    if settings.configured:
        for nombre in ("MP_ACCESS_TOKEN", "MP_WEBHOOK_SECRET"):
            secreto = getattr(settings, nombre, "")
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
