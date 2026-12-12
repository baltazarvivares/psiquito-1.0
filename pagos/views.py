"""Vistas de los cobros: pantalla de pago, regreso desde Mercado Pago y webhook."""

import logging

from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from turnos.models import Turno

from . import mp
from .forms import AceptarPoliticaForm
from .models import configuracion_de
from .services import (
    PagoNoIniciable,
    es_sena,
    iniciar_pago,
    init_point_confiable,
    motivo_no_pagable,
    pago_del_turno,
    token_pago_valido,
)

logger = logging.getLogger("pagos")

POLITICA_POR_DEFECTO = (
    "Si no podés asistir, cancelá el turno con anticipación desde \"Mis turnos\" "
    "o avisale al profesional. La devolución de lo que pagaste depende de "
    "cuándo canceles: consultala con el profesional."
)
MENSAJE_MP_NO_RESPONDE = "Mercado Pago no responde, probá en unos minutos."
MENSAJE_MP_ERROR = (
    "No pudimos iniciar el pago con Mercado Pago. Probá más tarde o "
    "comunicate con el profesional."
)


def _paciente_logueado(request):
    """The authenticated user's patient profile, if any."""
    if request.user.is_authenticated and hasattr(request.user, "paciente"):
        return request.user.paciente
    return None


def _turno_y_pago_accesibles(request, uuid_turno, token):
    """``(turno, pago)`` if the visitor may see this payment page, else 404.

    Access: the logged-in patient who owns the appointment, or a valid
    signed link (``token``). Any other case is a 404 that does not reveal
    whether the appointment exists. Access is not the same as payable: the
    page then shows ``motivo_no_pagable`` (expired hold, payment in process,
    ...) from the real state in the database, for both kinds of access.
    """
    turno = (
        Turno.objects.select_related("psicologo")
        .filter(uuid=uuid_turno)
        .first()
    )
    if turno is None:
        raise Http404
    if token is not None:
        if not token_pago_valido(token, turno):
            raise Http404
    else:
        paciente = _paciente_logueado(request)
        if paciente is None or turno.paciente_id != paciente.pk:
            raise Http404
    pago = pago_del_turno(turno)
    if pago is None:
        raise Http404
    return turno, pago


def _url_agenda(psicologo):
    if psicologo.is_active and psicologo.slug:
        return reverse("turnos:agenda_publica", args=[psicologo.slug])
    return ""


@never_cache
@require_http_methods(["GET", "POST"])
def pagar(request, uuid_turno, token=None):
    """Payment page: the booking, the amount, the deadline and the policy.

    GET only shows it. POST (with the policy accepted) starts the payment
    (``iniciar_pago``) and redirects to Mercado Pago's checkout, only if
    the link points to a Mercado Pago host. Mercado Pago or "not payable"
    errors show a message on the page (always 200, so a proxy or CDN never
    swaps the page for its own error page), never a 500.
    """
    turno, pago = _turno_y_pago_accesibles(request, uuid_turno, token)
    error = ""

    if request.method == "POST":
        form = AceptarPoliticaForm(request.POST)
        if form.is_valid():
            try:
                init_point = iniciar_pago(pago)
            except PagoNoIniciable as exc:
                error = str(exc)
            except mp.ErrorMPTransitorio:
                error = MENSAJE_MP_NO_RESPONDE
            except mp.ErrorMP:
                error = MENSAJE_MP_ERROR
            else:
                if init_point_confiable(init_point):
                    return HttpResponseRedirect(init_point)
                logger.error(
                    "El link de pago del pago %s no es de Mercado Pago: no se redirige.",
                    pago.pk,
                )
                error = MENSAJE_MP_ERROR
            turno.refresh_from_db()
            pago.refresh_from_db()
    else:
        form = AceptarPoliticaForm()

    motivo = motivo_no_pagable(turno, pago)
    politica = configuracion_de(turno.psicologo).politica_cancelacion.strip()
    return render(
        request,
        "pagos/pagar.html",
        {
            "turno": turno,
            "pago": pago,
            "form": form,
            "es_sena": es_sena(pago, turno),
            "politica": politica or POLITICA_POR_DEFECTO,
            "pagable": motivo is None,
            "motivo": motivo,
            "error": error,
            "url_agenda": _url_agenda(turno.psicologo) if motivo else "",
            "paciente_logueado": _paciente_logueado(request) is not None,
        },
    )


MENSAJES_RETORNO = {
    # La URL de regreso se puede falsificar: los textos no afirman nada del
    # pago, solo explican qué pasa en cada caso. Lo que vale es el mail (o
    # "Mis turnos"), que salen del estado confirmado por el webhook.
    "exito": (
        "Si el pago se acreditó, te vamos a confirmar el turno por mail en "
        "unos minutos."
    ),
    "fallo": (
        "Parece que el pago no se completó. Si es así, podés volver a "
        "intentarlo antes de que venza la reserva."
    ),
    "pendiente": (
        "Si el pago quedó pendiente de acreditación en Mercado Pago, "
        "confirmamos el turno cuando se acredite y te avisamos por mail."
    ),
}


@never_cache
@require_GET
def retorno(request, estado):
    """Page Mercado Pago sends the buyer back to (``back_urls``).

    It ONLY shows a message: it does not write to the database, does not
    query Mercado Pago and does not confirm anything. The query params MP
    appends (payment_id, status, ...) are ignored on purpose: anyone can
    forge them. The appointment is confirmed only by the webhook, which
    asks Mercado Pago for the payment.
    """
    mensaje = MENSAJES_RETORNO.get(estado)
    if mensaje is None:
        raise Http404
    return render(
        request,
        "pagos/retorno.html",
        {
            "estado": estado,
            "mensaje": mensaje,
            # Sin consultas: ``is_authenticated`` alcanza para ofrecer "Mis
            # turnos" (si no es paciente, esa página lo redirige a lo suyo).
            "logueado": request.user.is_authenticated,
        },
    )


@csrf_exempt
@require_POST
def webhook(request):
    """Provisional Mercado Pago notifications endpoint (replaced in P4).

    Answers 503 to the POST so Mercado Pago retries the notification later,
    when the real handler is in place. Other methods get a 405.
    """
    # TODO(P4): validar la firma, y reconciliar SIEMPRE consultando el pago a
    # MP con ``mp.obtener_pago`` (nunca confiar en el cuerpo de la
    # notificación) antes de tocar el turno o el pago.
    return HttpResponse(status=503)
