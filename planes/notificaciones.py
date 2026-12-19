"""Mails al profesional sobre su suscripción Pro.

Se encolan con ``transaction.on_commit`` (si no hay transacción, se mandan
ya) y nunca lanzan: un error de SMTP se loguea y no deshace el cambio de
estado. No llevan datos de la tarjeta ni de Mercado Pago más allá del
monto. Mismo formato que ``turnos.notificaciones`` (texto plano, asunto en
una línea, links absolutos desde ``SITE_URL``).
"""

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import translation

from turnos.models import es_email_de_baja

logger = logging.getLogger("planes")

AVISO_PRO_ACTIVADO = "pro_activado"
AVISO_COBRO_RECHAZADO = "cobro_rechazado"
AVISO_PRO_FINALIZADO = "pro_finalizado"
ASUNTOS = {
    AVISO_PRO_ACTIVADO: "Ya tenés el plan Pro de Psiquito",
    AVISO_COBRO_RECHAZADO: "No pudimos cobrar tu plan Pro",
    AVISO_PRO_FINALIZADO: "Tu plan Pro terminó: volviste al plan Gratis",
}


def url_pantalla_planes():
    """Absolute URL of the plans screen (``planes:planes``): back_url and emails."""
    from django.urls import reverse

    return f"{settings.SITE_URL.rstrip('/')}{reverse('planes:planes')}"


def _enviar(aviso, contexto, destinatario):
    if not destinatario or es_email_de_baja(destinatario):
        return  # Cuenta dada de baja: nunca se le escribe.
    with translation.override(settings.LANGUAGE_CODE):
        texto = render_to_string(f"planes/emails/{aviso}.txt", contexto)
    mensaje = EmailMultiAlternatives(
        subject=" ".join(ASUNTOS[aviso].split()),
        body=texto,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[destinatario],
    )
    mensaje.send(fail_silently=False)


def avisar_suscripcion(suscripcion, aviso, detalle=""):
    """Queue the ``aviso`` email (``AVISO_*``) to the subscription's professional."""
    psicologo = suscripcion.psicologo
    if not psicologo.is_active or not psicologo.email:
        return
    contexto = {
        "psicologo": psicologo,
        "suscripcion": suscripcion,
        "estado": suscripcion.get_estado_display().lower(),
        "detalle": detalle,
        "max_pacientes": settings.PLAN_GRATIS_MAX_PACIENTES,
        "comision_gratis": settings.PLAN_GRATIS_COMISION_PORCENTAJE.normalize(),
        "url_planes": url_pantalla_planes(),
    }
    destinatario, suscripcion_id = psicologo.email, suscripcion.pk

    def _enviar_aviso():
        try:
            _enviar(aviso, contexto, destinatario)
        except Exception:
            logger.exception(
                "No se pudo enviar el mail '%s' de la suscripción %s.", aviso, suscripcion_id
            )

    transaction.on_commit(_enviar_aviso)
