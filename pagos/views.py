"""Vistas de los cobros: pantalla de pago, regreso desde Mercado Pago, webhook
y el panel de pagos del profesional (lista, detalle, devolución, configuración)."""

import json
import logging
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    QueryDict,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from turnos.models import Turno
from turnos.services import ESTADOS_RETENCION
from turnos.templatetags.formato import formato_pesos_ui

from . import conciliacion, cuentas, firma, mp, panel
from .forms import (
    AceptarPoliticaForm,
    ConfiguracionCobroForm,
    DesvincularCuentaMPForm,
    DevolucionForm,
    FiltroPagosForm,
    MarcarDevueltoForm,
    MarcarRevisadoForm,
)
from .models import ConfiguracionCobro, CuentaMercadoPago, Pago, configuracion_de
from .services import (
    DEVOLUCION_EN_PROCESO,
    DEVOLUCION_SIN_CONFIRMAR,
    DEVOLUCION_YA_REGISTRADA,
    ESTADOS_DEVOLVIBLES,
    ESTADOS_TURNO_VIGENTE,
    MENSAJE_MP_DESHABILITADO_DEVOLUCION,
    DevolucionNoPermitida,
    PagoNoIniciable,
    RevisionNoPermitida,
    devolver_pago,
    guardar_configuracion_cobro,
    marcar_devuelto_fuera_de_mp,
    marcar_revisado,
    motivo_no_devolvible,
    saldo_a_devolver,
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


def politica_de_cancelacion(psicologo):
    """The professional's cancellation policy, or the default one."""
    politica = configuracion_de(psicologo).politica_cancelacion.strip()
    return politica or POLITICA_POR_DEFECTO


def iniciar_pago_y_redirigir(pago):
    """``(respuesta, error)``: the redirect to Mercado Pago, or a message for the user.

    Starts the payment (``iniciar_pago``) and redirects only to a Mercado
    Pago host (``init_point_confiable``). "Not payable" and Mercado Pago
    errors come back as ``error`` (``respuesta`` is ``None``), never raised.
    Shared by the payment page and the "cobrar para confirmar" link.
    """
    try:
        init_point = iniciar_pago(pago)
    except PagoNoIniciable as exc:
        return None, str(exc)
    except mp.ErrorMPTransitorio:
        return None, MENSAJE_MP_NO_RESPONDE
    except mp.ErrorMP:
        return None, MENSAJE_MP_ERROR
    if init_point_confiable(init_point):
        return HttpResponseRedirect(init_point), ""
    logger.error(
        "El link de pago del pago %s no es de Mercado Pago: no se redirige.", pago.pk
    )
    return None, MENSAJE_MP_ERROR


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
            respuesta, error = iniciar_pago_y_redirigir(pago)
            if respuesta is not None:
                return respuesta
            turno.refresh_from_db()
            pago.refresh_from_db()
    else:
        form = AceptarPoliticaForm()

    motivo = motivo_no_pagable(turno, pago)
    return render(
        request,
        "pagos/pagar.html",
        {
            "turno": turno,
            "pago": pago,
            "form": form,
            "es_sena": es_sena(pago, turno),
            "politica": politica_de_cancelacion(turno.psicologo),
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


# Largo máximo aceptado de ``data.id`` (el de ``Pago.mp_payment_id``).
MAX_DATA_ID = 32
TIPO_PAGO = "payment"
# Vinculación / desvinculación de la aplicación por parte de un vendedor.
TIPO_MP_CONNECT = "mp-connect"
# Suscripciones Pro (cuenta de Psiquito, app ``planes``). También se aceptan
# los nombres de "topic" de las notificaciones IPN.
TIPO_SUSCRIPCION = "subscription_preapproval"
TIPO_COBRO_SUSCRIPCION = "subscription_authorized_payment"
TIPOS_SUSCRIPCION = frozenset({TIPO_SUSCRIPCION, "preapproval"})
TIPOS_COBRO_SUSCRIPCION = frozenset({TIPO_COBRO_SUSCRIPCION, "authorized_payment"})
TIPOS_ACEPTADOS = frozenset(
    {TIPO_PAGO, TIPO_MP_CONNECT} | TIPOS_SUSCRIPCION | TIPOS_COBRO_SUSCRIPCION
)
# ``data.id`` de un preapproval: alfanumérico (MP usa hex de 32).
PATRON_PREAPPROVAL_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _tipo_notificacion(request, cuerpo):
    """``type`` (or the legacy ``topic``) from the query string or the body."""
    for fuente in (request.GET, cuerpo):
        for clave in ("type", "topic"):
            valor = fuente.get(clave)
            if isinstance(valor, str) and valor:
                return valor
    return ""


@csrf_exempt
@require_POST
def webhook(request):
    """Mercado Pago notifications (webhooks) endpoint.

    1. Payments disabled (``MP_HABILITADO`` off) -> 503 (MP retries later).
    2. Signature (``x-signature`` / ``x-request-id`` headers and the query's
       ``data.id``, see ``pagos.firma``) missing, wrong or out of
       ``MP_WEBHOOK_TOLERANCIA_SEGUNDOS`` -> 401, nothing else is read.
    3. Body that is not a JSON object -> 400. Types other than "payment",
       "mp-connect" and the Pro subscription ones -> 200, ignored.
    3b. "subscription_preapproval" / "subscription_authorized_payment": see
       ``_notificacion_suscripcion`` (always Psiquito's token).
    4. "mp-connect": see ``_mp_connect``.
    5. "payment": missing or non-numeric ``data.id`` -> 400. The body is
       never trusted: the seller candidates (query ``vendedor``, which our
       preferences put in ``notification_url``, and the body's ``user_id``)
       are only a hint to pick which linked account's token asks Mercado
       Pago for the payment (``conciliacion.procesar_notificacion_pago``),
       and the payment is applied only if it belongs to that account and
       to one of its professional's appointments. 200 when processed or
       deliberately discarded (stale, unknown payment or seller, a
       transition not allowed); 503 on a transient MP error; 500 when the
       account cannot be used (needs a new link: ``reconciliar_pagos``
       rescues it later) or on other MP errors (e.g. a rejected token), so
       MP retries; a payment MP does not know (404/400) -> 200.

    Logs carry only ids and reasons: never the headers, the signature nor
    the payload.
    """
    if not settings.MP_HABILITADO:
        return HttpResponse(status=503)

    data_id = request.GET.get("data.id", "")
    try:
        firma.validar_firma(
            request.headers.get("x-signature"),
            request.headers.get("x-request-id"),
            data_id,
            settings.MP_WEBHOOK_SECRET,
            settings.MP_WEBHOOK_TOLERANCIA_SEGUNDOS,
        )
    except firma.FirmaInvalida as exc:
        logger.warning("Notificación de Mercado Pago rechazada: %s.", exc.motivo)
        return HttpResponse(status=401)

    try:
        cuerpo = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        cuerpo = None
    if not isinstance(cuerpo, dict):
        logger.warning("Notificación de Mercado Pago con un cuerpo que no es JSON válido.")
        return HttpResponse(status=400)

    tipo = _tipo_notificacion(request, cuerpo)
    if tipo not in TIPOS_ACEPTADOS:
        logger.info("Notificación de Mercado Pago de tipo %r ignorada.", tipo[:30])
        return HttpResponse(status=200)
    if tipo == TIPO_MP_CONNECT:
        return _mp_connect(cuerpo)
    if tipo in TIPOS_SUSCRIPCION or tipo in TIPOS_COBRO_SUSCRIPCION:
        return _notificacion_suscripcion(tipo, data_id)

    payment_id = firma.normalizar_data_id(data_id)
    if not payment_id.isdigit() or len(payment_id) > MAX_DATA_ID:
        logger.warning("Notificación de pago de Mercado Pago sin data.id válido.")
        return HttpResponse(status=400)

    vendedores = conciliacion.vendedores_candidatos(
        request.GET.get("vendedor"), cuerpo.get("user_id")
    )
    try:
        resultado = conciliacion.procesar_notificacion_pago(payment_id, vendedores)
    except cuentas.CuentaNoUtilizable:
        # Ya logueado: que MP reintente; si la cuenta vuelve a vincularse,
        # ``reconciliar_pagos`` lo rescata.
        logger.error(
            "No se pudo consultar el pago %s: la cuenta de MP del profesional no se puede usar.",
            payment_id,
        )
        return HttpResponse(status=500)
    except mp.ErrorMPTransitorio:
        # Ya logueado en ``mp``: que MP reintente.
        return HttpResponse(status=503)
    except mp.ErrorMPPermanente:
        # Token rechazado u otro error de configuración: que MP reintente
        # (y queda el comando ``reconciliar_pagos`` de rescate).
        logger.error("No se pudo consultar el pago %s a Mercado Pago.", payment_id)
        return HttpResponse(status=500)
    if resultado == conciliacion.RESULTADO_VENDEDOR_DESCONOCIDO:
        logger.warning(
            "Notificación del pago %s de Mercado Pago de un vendedor sin cuenta vinculada "
            "(%s): ignorada.",
            payment_id, ", ".join(vendedores) or "sin vendedor",
        )
    elif resultado == conciliacion.RESULTADO_PAGO_DESCONOCIDO:
        logger.warning("Mercado Pago no conoce el pago %s: notificación ignorada.", payment_id)
    else:
        logger.info("Notificación del pago %s de Mercado Pago: %s.", payment_id, resultado)
    return HttpResponse(status=200)


def _notificacion_suscripcion(tipo, data_id):
    """A Pro subscription changed (``subscription_preapproval``) or was charged.

    Always asked to Mercado Pago with Psiquito's own token (the
    subscriptions are charged to Psiquito's account, never a seller's): the
    query's ``vendedor`` and the body are ignored. Invalid ``data.id`` ->
    400. Processed, stale, or unknown to MP / to us -> 200 (logged);
    transient MP error -> 503 and any other MP error (e.g. Psiquito's token
    rejected) -> 500, so MP retries (``ajustar_suscripciones`` re-syncs
    daily anyway).
    """
    from planes import services as planes_services

    objeto_id = (data_id or "").strip()
    es_cobro = tipo in TIPOS_COBRO_SUSCRIPCION
    valido = (
        objeto_id.isdigit() and len(objeto_id) <= MAX_DATA_ID
        if es_cobro
        else bool(PATRON_PREAPPROVAL_ID.match(objeto_id))
    )
    if not valido:
        logger.warning("Notificación de suscripción de Mercado Pago sin data.id válido.")
        return HttpResponse(status=400)
    try:
        if es_cobro:
            resultado = planes_services.registrar_cobro(objeto_id)
        else:
            resultado = planes_services.sincronizar_suscripcion(
                objeto_id, origen=planes_services.EventoSuscripcion.ORIGEN_WEBHOOK
            )
    except mp.ErrorMPTransitorio:
        return HttpResponse(status=503)
    except mp.ErrorMPPermanente:
        logger.error(
            "No se pudo consultar %s %s a Mercado Pago.",
            "el cobro de suscripción" if es_cobro else "la suscripción", objeto_id,
        )
        return HttpResponse(status=500)
    logger.info("Notificación %s %s de Mercado Pago: %s.", tipo, objeto_id, resultado)
    return HttpResponse(status=200)


def _es_desautorizacion(cuerpo):
    accion = cuerpo.get("action")
    return isinstance(accion, str) and "deauthoriz" in accion.lower()


def _mp_connect(cuerpo):
    """A seller linked or unlinked Psiquito's application ("mp-connect").

    Only a deauthorization of a linked account does something, and the body
    is not trusted: ``cuentas.verificar_desautorizacion`` asks Mercado Pago
    with the account's token and flags the account only if MP rejects it.
    MP could not tell -> 503 (MP retries). Anything else -> 200.
    """
    if not _es_desautorizacion(cuerpo):
        logger.info("Notificación mp-connect que no es una desautorización: ignorada.")
        return HttpResponse(status=200)
    candidatos = conciliacion.vendedores_candidatos(cuerpo.get("user_id"))
    if not candidatos:
        logger.warning("Notificación de desautorización de Mercado Pago sin user_id válido.")
        return HttpResponse(status=200)
    resultado = cuentas.verificar_desautorizacion(candidatos[0])
    if resultado == cuentas.DESAUTORIZACION_NO_VERIFICABLE:
        return HttpResponse(status=503)
    logger.info("Notificación de desautorización de Mercado Pago: %s.", resultado)
    return HttpResponse(status=200)


# --- Panel de pagos del profesional ---
#
# Solo el profesional logueado y solo SUS pagos (como el resto del panel): un
# pago de otro profesional es 404, una cuenta sin perfil de profesional 403.
# El staff con ``pagos.ver_pagos`` mira todos desde el admin (solo lectura).

MENSAJE_SOLO_PROFESIONALES = "Esta sección es solo para profesionales."
MENSAJE_DEVOLUCION_MP_NO_RESPONDE = (
    "No se pudo contactar a Mercado Pago: no se devolvió nada. Probá de nuevo en unos minutos."
)
MENSAJE_DEVOLUCION_MP_ERROR = (
    "Mercado Pago rechazó la devolución y no se devolvió nada. Revisá el pago en tu "
    "cuenta de Mercado Pago; si hace falta, devolvelo por otro medio."
)
MENSAJE_DEVOLUCION_EN_PROCESO = (
    "Mercado Pago está procesando la devolución. Cuando la confirme, el pago se "
    "actualiza solo."
)
MENSAJE_DEVOLUCION_YA_REGISTRADA = "Esta devolución ya estaba registrada: no se devolvió dos veces."
MENSAJE_DEVOLUCION_SIN_CONFIRMAR = (
    "Mercado Pago aceptó la devolución; el panel se actualiza cuando Mercado Pago "
    "lo confirme."
)
MENSAJE_TURNO_SIGUE_VIGENTE = (
    "El turno sigue vigente: devolver el pago no lo cancela. Si querés cancelarlo, "
    "hacelo desde el detalle del pago."
)


def _psicologo_o_403(request):
    if hasattr(request.user, "psicologo"):
        return request.user.psicologo, None
    return None, HttpResponseForbidden(MENSAJE_SOLO_PROFESIONALES)


def _pago_propio_o_404(psicologo, id_pago):
    pago = panel.pago_del_panel(psicologo, id_pago)
    if pago is None:
        raise Http404
    return pago


@login_required
@require_GET
def panel_pagos(request):
    """List of the professional's payments, with filters and pagination."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado

    filtros = FiltroPagosForm(request.GET or None)
    filtros.is_valid()
    # Un filtro inválido se ignora (y el campo muestra su error).
    estado = filtros.cleaned_data.get("estado", "") if filtros.is_bound else ""
    desde = filtros.cleaned_data.get("desde") if filtros.is_bound else None
    hasta = filtros.cleaned_data.get("hasta") if filtros.is_bound else None
    if filtros.is_bound and "hasta" in filtros.errors:
        desde = hasta = None

    pagos = panel.filtrar_pagos(psicologo, estado, desde, hasta)
    pagina = Paginator(pagos, panel.PAGOS_POR_PAGINA).get_page(request.GET.get("pagina"))
    for pago in pagina:
        pago.motivo_revision = panel.motivo_revision(pago)

    parametros = request.GET.copy()
    parametros.pop("pagina", None)
    # Los filtros rápidos por estado conservan el rango de fechas.
    fechas = QueryDict(mutable=True)
    if desde:
        fechas["desde"] = desde.isoformat()
    if hasta:
        fechas["hasta"] = hasta.isoformat()
    return render(
        request,
        "pagos/panel.html",
        {
            "psicologo": psicologo,
            "filtros": filtros,
            "estado_filtro": estado,
            "filtro_a_devolver": panel.FILTRO_A_DEVOLVER,
            "hay_filtros": bool(estado or desde or hasta),
            "pagina": pagina,
            "parametros": parametros.urlencode(),
            "parametros_fechas": fechas.urlencode(),
            "resumen": panel.resumen_por_estado(psicologo),
            "cantidad_a_devolver": panel.cantidad_a_devolver_del_request(request, psicologo),
            "cobra_online": configuracion_de(psicologo).modo != ConfiguracionCobro.MODO_SIN_PAGO,
            "mp_habilitado": settings.MP_HABILITADO,
            "seccion": "pagos",
        },
    )


def _turno_vigente(turno):
    return turno.estado in ESTADOS_TURNO_VIGENTE and not turno.retencion_liberada


def _render_detalle(
    request, psicologo, pago, devolucion_form=None, marcar_form=None, revisado_form=None,
    status=200,
):
    turno = pago.turno
    motivo = motivo_no_devolvible(pago)
    puede_devolver = motivo is None
    if puede_devolver and devolucion_form is None:
        devolucion_form = DevolucionForm(pago=pago)
    puede_marcar = pago.estado == Pago.ESTADO_A_DEVOLVER
    if puede_marcar and marcar_form is None:
        marcar_form = MarcarDevueltoForm(pago=pago)
    motivo_revision = panel.motivo_revision(pago)
    if motivo_revision and revisado_form is None:
        revisado_form = MarcarRevisadoForm()
    es_turno_real = turno.estado not in ESTADOS_RETENCION and not turno.retencion_liberada
    return render(
        request,
        "pagos/detalle.html",
        {
            "psicologo": psicologo,
            "pago": pago,
            "turno": turno,
            "eventos": pago.eventos.select_related("actor").order_by("creado_en", "pk"),
            "saldo": saldo_a_devolver(pago),
            "motivo_revision": motivo_revision,
            "revisado_form": revisado_form,
            "es_devolvible": pago.estado in ESTADOS_DEVOLVIBLES,
            "puede_devolver": puede_devolver,
            "motivo_no_devolvible": motivo,
            "devolucion_form": devolucion_form,
            "puede_marcar": puede_marcar,
            "marcar_form": marcar_form,
            "mp_habilitado": settings.MP_HABILITADO,
            "es_turno_real": es_turno_real,
            # Devolución y cancelación son acciones separadas: si se devolvió
            # (todo o en parte) y el turno sigue en pie, se ofrece cancelarlo.
            "ofrecer_cancelar_turno": (
                es_turno_real
                and _turno_vigente(turno)
                and pago.estado in (Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO_PARCIAL)
            ),
            "seccion": "pagos",
        },
        status=status,
    )


@login_required
@require_GET
def detalle_pago(request, id_pago):
    """A payment: data, appointment, audit trail and the refund actions."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    return _render_detalle(request, psicologo, _pago_propio_o_404(psicologo, id_pago))


@login_required
@require_POST
def devolver(request, id_pago):
    """Refund a payment through Mercado Pago (all that is left or a partial amount).

    Validation errors re-render the page (400) with the errors next to the
    fields. MP errors and business refusals come back as a message on the
    detail page; nothing is saved in those cases.
    """
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    pago = _pago_propio_o_404(psicologo, id_pago)
    url_detalle = reverse("pagos:detalle", args=[pago.pk])

    if not settings.MP_HABILITADO:
        messages.error(request, MENSAJE_MP_DESHABILITADO_DEVOLUCION)
        return redirect(url_detalle)
    form = DevolucionForm(request.POST, pago=pago)
    if not form.is_valid():
        return _render_detalle(request, psicologo, pago, devolucion_form=form, status=400)

    try:
        resultado = devolver_pago(
            pago,
            request.user,
            monto=form.cleaned_data["monto"],
            monto_devuelto_esperado=form.cleaned_data["monto_devuelto_esperado"],
        )
    except DevolucionNoPermitida as exc:
        messages.error(request, str(exc))
    except mp.ErrorMPTransitorio:
        messages.error(request, MENSAJE_DEVOLUCION_MP_NO_RESPONDE)
    except mp.ErrorMPPermanente as exc:
        logger.error(
            "No se pudo devolver el pago %s por Mercado Pago (status %s).", pago.pk, exc.status
        )
        messages.error(request, MENSAJE_DEVOLUCION_MP_ERROR)
    else:
        if resultado.resultado == DEVOLUCION_EN_PROCESO:
            messages.info(request, MENSAJE_DEVOLUCION_EN_PROCESO)
        elif resultado.resultado == DEVOLUCION_YA_REGISTRADA:
            messages.info(request, MENSAJE_DEVOLUCION_YA_REGISTRADA)
        elif resultado.resultado == DEVOLUCION_SIN_CONFIRMAR:
            messages.warning(request, MENSAJE_DEVOLUCION_SIN_CONFIRMAR)
        else:
            messages.success(
                request,
                f"Listo: se devolvieron {formato_pesos_ui(resultado.monto)} por Mercado Pago.",
            )
            if resultado.turno_vigente:
                messages.info(request, MENSAJE_TURNO_SIGUE_VIGENTE)
    return redirect(url_detalle)


@login_required
@require_POST
def marcar_devuelto(request, id_pago):
    """Mark an "a_devolver" payment as refunded outside MP (no MP call)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    pago = _pago_propio_o_404(psicologo, id_pago)
    form = MarcarDevueltoForm(request.POST, pago=pago)
    if not form.is_valid():
        return _render_detalle(request, psicologo, pago, marcar_form=form, status=400)
    try:
        marcar_devuelto_fuera_de_mp(
            pago,
            request.user,
            form.cleaned_data["detalle"],
            monto_devuelto_esperado=form.cleaned_data["monto_devuelto_esperado"],
        )
    except DevolucionNoPermitida as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Listo: el pago quedó registrado como devuelto.")
    return redirect("pagos:detalle", pago.pk)


@login_required
@require_POST
def marcar_revisado_vista(request, id_pago):
    """Close a payment's review mark (open dispute or chargeback) after checking it."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    pago = _pago_propio_o_404(psicologo, id_pago)
    form = MarcarRevisadoForm(request.POST)
    if not form.is_valid():
        return _render_detalle(request, psicologo, pago, revisado_form=form, status=400)
    try:
        marcar_revisado(pago, request.user, form.cleaned_data["detalle"])
    except RevisionNoPermitida as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Listo: el pago quedó marcado como revisado.")
    return redirect("pagos:detalle", pago.pk)


def _render_configuracion(request, psicologo, form=None, desvincular_form=None, status=200):
    """The "Cobro online" page: the linked MP account and the charge settings."""
    if form is None:
        form = ConfiguracionCobroForm(instance=configuracion_de(psicologo))
    cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
    motivo_desvincular = None
    if cuenta is not None:
        motivo_desvincular = cuentas.motivo_no_desvinculable(psicologo, cuenta=cuenta)
        if motivo_desvincular is None and desvincular_form is None:
            desvincular_form = DesvincularCuentaMPForm()
    return render(
        request,
        "pagos/configuracion_cobro.html",
        {
            "psicologo": psicologo,
            "form": form,
            "cuenta_mp": cuenta,
            "cuenta_mp_utilizable": cuenta is not None and cuenta.utilizable,
            "cuenta_mp_user_id": cuentas.enmascarar_user_id(cuenta.mp_user_id) if cuenta else "",
            "motivo_no_desvinculable": motivo_desvincular,
            "desvincular_form": desvincular_form,
            "mp_marketplace_configurado": settings.MP_MARKETPLACE_CONFIGURADO,
            "mp_habilitado": settings.MP_HABILITADO,
            "seccion": "cobro",
        },
        status=status,
    )


@login_required
def configuracion_cobro(request):
    """The professional's online-booking charge settings (``ConfiguracionCobro``)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    form = None
    if request.method == "POST":
        form = ConfiguracionCobroForm(request.POST, instance=configuracion_de(psicologo))
        if form.is_valid():
            try:
                guardar_configuracion_cobro(form.instance)
            except ValidationError as exc:
                # La cuenta se desvinculó mientras tanto (otra pestaña).
                form.add_error(None, exc)
            else:
                messages.success(request, "Se guardó la configuración del cobro online.")
                return redirect("pagos:configuracion_cobro")
    return _render_configuracion(request, psicologo, form=form)


# --- Cuenta de Mercado Pago del profesional (OAuth) ---
#
# Nunca se loguean el code ni el state que vuelven de Mercado Pago.

MENSAJE_VINCULACION_CANCELADA = (
    "Cancelaste la vinculación: tu cuenta de Mercado Pago no se vinculó."
)
MENSAJE_VINCULACION_ERROR_MP = (
    "Mercado Pago no completó la vinculación. Volvé a intentarlo en unos minutos."
)
MENSAJE_VINCULACION_OK = (
    "Listo: vinculaste tu cuenta de Mercado Pago. Ya podés elegir qué cobrar al reservar."
)
MENSAJE_VINCULACION_SIN_SESION = (
    "Tu sesión se había cerrado antes de terminar la vinculación con Mercado Pago, así "
    "que la cuenta no se vinculó. Volvé a tocar \"Vincular Mercado Pago\"."
)
# El login no muestra mensajes: este se ve en "Cobro online" al volver a entrar.
MENSAJE_DESVINCULACION_OK = (
    "Desvinculaste tu cuenta de Mercado Pago y las reservas online quedaron sin pago. "
    "Si querés, revocá también el permiso de Psiquito desde tu cuenta de Mercado Pago."
)


@login_required
@require_POST
def vincular_mercadopago(request):
    """Start linking the professional's Mercado Pago account (redirect to MP's OAuth)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    try:
        url = cuentas.iniciar_vinculacion(request)
    except cuentas.VinculacionFallida as exc:
        messages.error(request, str(exc))
        return redirect("pagos:configuracion_cobro")
    return HttpResponseRedirect(url)


@never_cache
@require_GET
def callback_mercadopago(request):
    """Mercado Pago's OAuth redirect: ``?code=&state=`` or ``?error=``.

    Always ends on "Cobro online" with a message. The state is checked and
    consumed by ``cuentas.completar_vinculacion``; on ``?error=`` (e.g. the
    professional cancelled) the link in progress is discarded only if the
    state received is the session's current one. Without a session (it
    expired while on MP's site) it goes to the login with a message and
    ``next`` = "Cobro online", never carrying the code or the state (they
    would end up in the login URL, the browser history and logs; the link
    in progress was in the lost session anyway).
    """
    if not request.user.is_authenticated:
        messages.info(request, MENSAJE_VINCULACION_SIN_SESION)
        return redirect_to_login(reverse("pagos:configuracion_cobro"))
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    error = request.GET.get("error", "")
    if error:
        cuentas.descartar_vinculacion_en_curso(request, request.GET.get("state", ""))
        if error == "access_denied":
            messages.info(request, MENSAJE_VINCULACION_CANCELADA)
        else:
            # Solo un código corto y saneado, por si viniera cualquier cosa.
            codigo = "".join(c for c in error[:40] if c.isalnum() or c == "_")
            logger.warning(
                "Mercado Pago devolvió error %r al vincular la cuenta del profesional %s.",
                codigo, psicologo.pk,
            )
            messages.error(request, MENSAJE_VINCULACION_ERROR_MP)
        return redirect("pagos:configuracion_cobro")
    try:
        cuentas.completar_vinculacion(
            request, psicologo, request.GET.get("code", ""), request.GET.get("state", "")
        )
    except cuentas.VinculacionFallida as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, MENSAJE_VINCULACION_OK)
    return redirect("pagos:configuracion_cobro")


@login_required
@require_POST
def desvincular_mercadopago(request):
    """Unlink the professional's Mercado Pago account (explicit confirmation required)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    form = DesvincularCuentaMPForm(request.POST)
    if not form.is_valid():
        return _render_configuracion(request, psicologo, desvincular_form=form, status=400)
    try:
        desvinculada = cuentas.desvincular(psicologo, request.user)
    except cuentas.DesvinculacionNoPermitida as exc:
        messages.error(request, str(exc))
    else:
        if desvinculada:
            messages.success(request, MENSAJE_DESVINCULACION_OK)
        else:
            messages.info(request, cuentas.MENSAJE_SIN_CUENTA)
    return redirect("pagos:configuracion_cobro")
