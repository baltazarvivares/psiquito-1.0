"""Validación de los datos del responsable que muestran /privacidad/ y /terminos/.

Los datos (nombre o razón social, CUIT, domicilio y mail de contacto) vienen
del entorno (``LEGAL_*``, ver .env.example) y nunca están escritos en el
código. Si faltan, las páginas muestran ``TEXTO_A_COMPLETAR``; en producción
``settings`` avisa al arrancar con un warning que nombra las variables
faltantes (no impide arrancar).
"""

import re
import warnings

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import validate_email

# Lo que muestran las páginas legales en lugar de un dato que falta.
TEXTO_A_COMPLETAR = "[completar]"

_SEPARADORES_CUIT = re.compile(r"[\s.-]+")


class DatosLegalesIncompletosWarning(UserWarning):
    """Some ``LEGAL_*`` variable is missing: the legal pages show ``[completar]``."""


def validar_cuit(nombre, valor):
    """``valor`` normalized as ``XX-XXXXXXXX-X``, or ``""`` if empty.

    Accepts the 11 digits with or without hyphens, dots or spaces. Anything
    else raises ``ImproperlyConfigured`` (only the variable's name, never
    the value).
    """
    valor = (valor or "").strip()
    if not valor:
        return ""
    digitos = _SEPARADORES_CUIT.sub("", valor)
    if not (digitos.isdigit() and len(digitos) == 11):
        raise ImproperlyConfigured(
            f"{nombre} tiene que ser un CUIT de 11 dígitos (por ejemplo 20-12345678-9)."
        )
    return f"{digitos[:2]}-{digitos[2:10]}-{digitos[10]}"


def validar_email_contacto(nombre, valor):
    """``valor`` as a valid email (lowercase), or ``""`` if empty."""
    valor = (valor or "").strip()
    if not valor:
        return ""
    try:
        validate_email(valor)
    except ValidationError as exc:
        raise ImproperlyConfigured(f"{nombre} tiene que ser un mail válido.") from exc
    return valor.lower()


def avisar_datos_legales_faltantes(datos):
    """Warn (``DatosLegalesIncompletosWarning``) naming the empty variables of ``datos``.

    ``datos``: ``{"LEGAL_RESPONSABLE_NOMBRE": valor, ...}``. Returns the
    list of missing names (empty if all are set).
    """
    faltan = [nombre for nombre, valor in datos.items() if not valor]
    if faltan:
        warnings.warn(
            "Las páginas /privacidad/ y /terminos/ muestran \"[completar]\" en lugar de "
            f"los datos del responsable: falta definir {', '.join(faltan)} en el .env.",
            DatosLegalesIncompletosWarning,
            stacklevel=2,
        )
    return faltan
