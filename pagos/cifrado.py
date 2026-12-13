"""Cifrado de los tokens de Mercado Pago de cada profesional (Fernet).

Las claves salen de ``settings.MP_TOKENS_CLAVES`` (variable MP_TOKENS_CLAVE):
la primera cifra y todas descifran, así se puede rotar la clave agregando la
nueva adelante y re-cifrando con ``recifrar``. Se leen en cada llamada para
que ``override_settings`` funcione en los tests.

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


def _multifernet():
    """MultiFernet over the configured keys (first one is the primary)."""
    claves = settings.MP_TOKENS_CLAVES
    if not claves:
        raise ImproperlyConfigured(
            "Falta MP_TOKENS_CLAVE: sin clave no se pueden guardar ni leer los "
            "tokens de Mercado Pago de los profesionales."
        )
    return MultiFernet([Fernet(clave) for clave in claves])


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
