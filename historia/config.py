"""Validación de la configuración de las notas clínicas (funciones puras).

``settings.py`` las llama al arrancar; están acá para poder testearlas sin
recargar los settings. Los mensajes nunca incluyen el valor de una clave.
"""

from django.core.exceptions import ImproperlyConfigured

from pagos.config import validar_claves_tokens

INSTRUCCION_GENERAR_CLAVE = (
    "Generá una con:\n"
    '    python -c "from cryptography.fernet import Fernet; '
    'print(Fernet.generate_key().decode())"\n'
    "y agregala al archivo .env como NOTAS_CLAVE=<valor generado>. Guardala "
    "aparte de los backups de la base: sin la clave las notas no se pueden leer."
)

# Límites del plazo de edición de una nota (horas).
NOTAS_EDICION_HORAS_MIN = 1
NOTAS_EDICION_HORAS_MAX = 72


def validar_claves_notas(valor, exigir, claves_mp=()):
    """Parse NOTAS_CLAVE: one or more comma-separated Fernet keys (first = primary).

    Returns the list of keys (empty if ``valor`` is empty and not ``exigir``).
    Raises ``ImproperlyConfigured`` (never echoing a value) when:

    - any item is not a valid Fernet key (``validar_claves_tokens``);
    - it is empty and ``exigir`` (production: DEBUG off and not running the
      tests), with the instruction to generate one;
    - any key is also one of MP_TOKENS_CLAVE (``claves_mp``): the clinical
      notes need their own key, so a leak or a rotation of one does not
      touch the other.

    In development and in the tests it may be empty: using the notes then
    raises ``ImproperlyConfigured`` (``historia.cifrado``) and the pages
    say the notes are not configured.
    """
    claves = validar_claves_tokens(valor, nombre="NOTAS_CLAVE")
    if not claves and exigir:
        raise ImproperlyConfigured(
            "Falta NOTAS_CLAVE: es la clave que cifra las notas clínicas. "
            + INSTRUCCION_GENERAR_CLAVE
        )
    if set(claves) & set(claves_mp or ()):
        raise ImproperlyConfigured(
            "NOTAS_CLAVE no puede repetir una clave de MP_TOKENS_CLAVE: las notas "
            "clínicas necesitan su propia clave. " + INSTRUCCION_GENERAR_CLAVE
        )
    return claves
