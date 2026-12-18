"""Pantalla de planes del profesional: ver su plan, pasarse a Pro o cancelarlo.

Vistas finas: la lógica está en ``planes.services``. Solo psicólogos
(``_psicologo_o_403``, igual que ``pagos``).
"""

import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import services
from .forms import CancelarProForm
from .models import Suscripcion

logger = logging.getLogger("planes")

MENSAJE_SOLO_PROFESIONALES = "Esta sección es solo para profesionales."
MENSAJE_PRO_CANCELADO = (
    "Cancelaste tu suscripción: tu cuenta volvió al plan Gratis y conservás todos tus pacientes."
)
MENSAJE_PRO_CANCELADO_CON_BENEFICIO = (
    "Cancelaste tu suscripción: Mercado Pago no te cobra más cuotas y seguís con Pro "
    "sin cargo hasta el {hasta:%d/%m/%Y}."
)
MENSAJE_PENDIENTE_CANCELADA = "Cancelaste la suscripción pendiente al plan Pro."


def _psicologo_o_403(request):
    if hasattr(request.user, "psicologo"):
        return request.user.psicologo, None
    return None, HttpResponseForbidden(MENSAJE_SOLO_PROFESIONALES)


@login_required
@require_GET
def planes(request):
    """The professional's plan, its status and the Free vs Pro comparison.

    Mercado Pago comes back here (``back_url``, with ``preapproval_id`` in
    the query, never trusted): a pending subscription not updated in the
    last seconds is re-synced with MP (best effort,
    ``services.sincronizar_al_volver``) and, if still pending, a "waiting
    for MP" note is shown.
    """
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    volvio_de_mp = "preapproval_id" in request.GET
    if volvio_de_mp:
        services.sincronizar_al_volver(psicologo)
    resumen = services.resumen_plan(psicologo)
    suscripcion = resumen["suscripcion"]
    pendiente = suscripcion is not None and suscripcion.estado == Suscripcion.ESTADO_PENDIENTE
    return render(
        request,
        "planes/planes.html",
        {
            "psicologo": psicologo,
            "resumen": resumen,
            "pendiente": pendiente,
            "esperando_confirmacion": volvio_de_mp and pendiente,
            "cancelar_form": CancelarProForm(),
            "seccion": "plan",
        },
    )


@login_required
@require_POST
def pasarme_a_pro(request):
    """Start (or continue) the Pro subscription and go to Mercado Pago."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    try:
        suscripcion = services.iniciar_suscripcion(psicologo)
    except services.SuscripcionNoIniciable as exc:
        messages.error(request, str(exc))
        return redirect("planes:planes")
    if not services.init_point_valido(suscripcion.mp_init_point):
        # Nunca se redirige fuera de Mercado Pago (fila adulterada o respuesta rara).
        logger.error(
            "Link de Mercado Pago inválido en la suscripción %s: no se redirige.",
            suscripcion.pk,
        )
        messages.error(request, services.MENSAJE_MP_ERROR)
        return redirect("planes:planes")
    return HttpResponseRedirect(suscripcion.mp_init_point)


@login_required
@require_POST
def cancelar_pro(request):
    """Cancel the current subscription after an explicit confirmation."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    form = CancelarProForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(form.errors.get("confirmar", [])))
        return redirect("planes:planes")
    try:
        suscripcion = services.cancelar_suscripcion(psicologo)
    except services.SuscripcionNoCancelable as exc:
        messages.error(request, str(exc))
        return redirect("planes:planes")
    era_pro = suscripcion.autorizada_en is not None
    beneficio = services.beneficio_vigente(psicologo) if era_pro else None
    if beneficio is not None:
        hasta = timezone.localtime(beneficio.hasta)
        messages.success(request, MENSAJE_PRO_CANCELADO_CON_BENEFICIO.format(hasta=hasta))
    else:
        messages.success(
            request, MENSAJE_PRO_CANCELADO if era_pro else MENSAJE_PENDIENTE_CANCELADA
        )
    return redirect("planes:planes")
