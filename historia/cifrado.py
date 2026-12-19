"""Cifrado en reposo del texto de las notas clínicas y sus agregados (Fernet).

Mismo esquema que ``pagos.cifrado`` pero con una clave aparte:
``settings.NOTAS_FERNET_KEYS`` (variable NOTAS_CLAVE). La primera clave cifra y
todas descifran. Rotación: agregar la clave nueva adelante, correr
``python manage.py recifrar_notas_clinicas`` y, cuando ``--dry-run`` informa
0 pendientes, sacar la vieja. Se leen en cada llamada para que
``override_settings`` funcione en los tests.

Privacidad: nunca se loguea el texto, ni cifrado ni en claro, y los errores
no lo incluyen.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.views.decorators.debug import sensitive_variables


class TextoIlegible(Exception):
    """A stored note could not be decrypted (wrong/rotated-out key or corrupt)."""

    def __init__(self):
        super().__init__("No se pudo descifrar una nota clínica guardada.")


def configurado():
    """Whether NOTAS_CLAVE has at least one key (the notes can be used)."""
    return bool(getattr(settings, "NOTAS_FERNET_KEYS", None))


def _claves():
    """The configured keys (first one is the primary); raises if there is none."""
    claves = getattr(settings, "NOTAS_FERNET_KEYS", None)
    if not claves:
        raise ImproperlyConfigured(
            "Falta NOTAS_CLAVE: sin clave no se pueden guardar ni leer las notas "
            "clínicas (ver .env.example y docs/DESPLIEGUE.md)."
        )
    return claves


def _multifernet():
    return MultiFernet([Fernet(clave) for clave in _claves()])


@sensitive_variables("texto")
def cifrar(texto):
    """Encrypt ``texto`` with the primary key; returns an ASCII token string."""
    return _multifernet().encrypt(texto.encode("utf-8")).decode("ascii")


def descifrar(cifrado):
    """Decrypt a value produced by ``cifrar`` with any configured key.

    Raises ``TextoIlegible`` (without the value nor the original exception)
    if no key can decrypt it.
    """
    try:
        return _multifernet().decrypt(cifrado.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        raise TextoIlegible() from None


def recifrar(cifrado):
    """Re-encrypt an encrypted value with the primary key (rotation)."""
    try:
        return _multifernet().rotate(cifrado.encode("ascii")).decode("ascii")
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        raise TextoIlegible() from None


def cifrado_con_clave_primaria(cifrado):
    """Whether ``cifrado`` decrypts with the primary key alone (never raises for the value)."""
    primaria = Fernet(_claves()[0])
    try:
        primaria.decrypt(cifrado.encode("ascii"))
    except (InvalidToken, UnicodeError, AttributeError, TypeError):
        return False
    return True
