"""Cifrado de los tokens de Mercado Pago de cada profesional (Fernet).

Las claves salen de ``settings.MP_TOKENS_CLAVES`` (variable MP_TOKENS_CLAVE):
la primera (la primaria) cifra y todas descifran. Rotación: agregar la clave
nueva adelante, correr ``python manage.py recifrar_tokens_mp`` (usa
``recifrar`` en cada cuenta) y, cuando ``recifrar_tokens_mp --dry-run``
informa 0 cuentas pendientes (``cifrado_con_clave_primaria``), sacar la
vieja. Se leen en cada llamada para que ``override_settings`` funcione en
los tests.

Privacidad: nunca se loguea el token, ni cifrado ni en claro, y los errores
no lo incluyen.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class TokenIlegible(Exception):
    """A stored token could not be decrypted (wrong/rotated-out key or corrupt)."""

    def __init__(self):
        super().__init__("No se pudo descifrar un token de Mercado Pago guardado.")


def _claves():
    """The configured keys (first one is the primary); raises if there is none."""
    claves = settings.MP_TOKENS_CLAVES
    if not claves:
        raise ImproperlyConfigured(
            "Falta MP_TOKENS_CLAVE: sin clave no se pueden guardar ni leer los "
            "tokens de Mercado Pago de los profesionales."
        )
    return claves


def _multifernet():
    """MultiFernet over the configured keys (first one is the primary)."""
    return MultiFernet([Fernet(clave) for clave in _claves()])


def cifrar(texto):
    """Encrypt ``texto`` with the primary key; returns an ASCII token string."""
    return _multifernet().encrypt(texto.encode("utf-8")).decode("ascii")


def descifrar(texto):
    """Decrypt a value produced by ``cifrar`` with any configured key.

    Raises ``TokenIlegible`` (without the value nor the original exception,
    which could carry it) if no key can decrypt it.
    """
    try:
        return _multifernet().decrypt(texto.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        raise TokenIlegible() from None


def recifrar(texto):
    """Re-encrypt ``texto`` (already encrypted) with the primary key (rotation).

    Raises ``TokenIlegible`` if no configured key can decrypt it.
    """
    try:
        return _multifernet().rotate(texto.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        raise TokenIlegible() from None


def cifrado_con_clave_primaria(texto):
    """Whether ``texto`` decrypts with the primary key (the first one) alone.

    False if it needs an older key or no key can decrypt it (corrupt). Never
    raises for the value (only ``ImproperlyConfigured`` without keys).
    """
    primaria = Fernet(_claves()[0])
    try:
        primaria.decrypt(texto.encode("ascii"))
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        return False
    return True
