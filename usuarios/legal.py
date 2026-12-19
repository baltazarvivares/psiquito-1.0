"""Versiones de los textos legales, datos del responsable y aceptaciones.

Las versiones y fechas de vigencia están en settings (``LEGAL_VERSION_*`` /
``LEGAL_VIGENCIA_*``); los datos del responsable, en el .env
(``LEGAL_RESPONSABLE_*``, ``LEGAL_CONTACTO_EMAIL``). Ver docs/PRIVACIDAD.md.
"""

from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.utils import timezone

from .config import TEXTO_A_COMPLETAR
from .models import AceptacionLegal

# Clave de la sesión con las versiones ya aceptadas (evita una consulta por
# request en el middleware).
SESION_VERSIONES_ACEPTADAS = "legal_versiones_aceptadas"


@dataclass(frozen=True)
class Versiones:
    privacidad: str
    terminos: str

    @property
    def clave(self):
        """``"privacidad=1.0;terminos=1.0"``: for the session cache."""
        return f"privacidad={self.privacidad};terminos={self.terminos}"


def versiones_vigentes():
    """The current versions of the privacy policy and the terms (from settings)."""
    return Versiones(
        privacidad=settings.LEGAL_VERSION_PRIVACIDAD,
        terminos=settings.LEGAL_VERSION_TERMINOS,
    )


def _fecha(valor):
    if isinstance(valor, date):
        return valor
    return date.fromisoformat(str(valor))


def datos_responsable():
    """What the legal pages show about the data controller.

    Every missing value is ``TEXTO_A_COMPLETAR``; ``completos`` says whether
    none is missing.
    """
    datos = {
        "nombre": settings.LEGAL_RESPONSABLE_NOMBRE,
        "cuit": settings.LEGAL_RESPONSABLE_CUIT,
        "domicilio": settings.LEGAL_RESPONSABLE_DOMICILIO,
        "email": settings.LEGAL_CONTACTO_EMAIL,
    }
    completos = all(datos.values())
    return {
        **{clave: valor or TEXTO_A_COMPLETAR for clave, valor in datos.items()},
        "email_definido": bool(datos["email"]),
        "completos": completos,
    }


def contexto_legal():
    """Context shared by /privacidad/, /terminos/ and the acceptance page."""
    return {
        "responsable": datos_responsable(),
        "version_privacidad": settings.LEGAL_VERSION_PRIVACIDAD,
        "vigencia_privacidad": _fecha(settings.LEGAL_VIGENCIA_PRIVACIDAD),
        "version_terminos": settings.LEGAL_VERSION_TERMINOS,
        "vigencia_terminos": _fecha(settings.LEGAL_VIGENCIA_TERMINOS),
        # Plazo para editar una nota clínica (los textos lo citan).
        "horas_edicion_notas": settings.NOTAS_EDICION_HORAS,
    }


def ultima_aceptacion(persona):
    """The account's newest ``AceptacionLegal``, or ``None``."""
    return AceptacionLegal.objects.filter(persona_id=persona.pk).first()


def acepto_vigentes(persona):
    """Whether the account accepted the current versions of both texts."""
    vigentes = versiones_vigentes()
    return AceptacionLegal.objects.filter(
        persona_id=persona.pk,
        version_privacidad=vigentes.privacidad,
        version_terminos=vigentes.terminos,
    ).exists()


def registrar_aceptacion(persona, origen, versiones=None, aceptada_en=None):
    """Log that ``persona`` accepted ``versiones`` (default: the current ones)."""
    versiones = versiones or versiones_vigentes()
    return AceptacionLegal.objects.create(
        persona_id=persona.pk,
        version_privacidad=versiones.privacidad,
        version_terminos=versiones.terminos,
        aceptada_en=aceptada_en or timezone.now(),
        origen=origen,
    )


def clave_sesion(usuario):
    """``"<pk>:privacidad=...;terminos=..."``: what the session remembers as accepted."""
    return f"{usuario.pk}:{versiones_vigentes().clave}"


def recordar_en_sesion(request, usuario=None):
    """Remember in the session that the current versions are accepted by the user."""
    request.session[SESION_VERSIONES_ACEPTADAS] = clave_sesion(usuario or request.user)
