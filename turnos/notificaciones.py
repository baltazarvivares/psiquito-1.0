"""Emails sent to professionals and patients about appointments.

Every email has a plain-text body (``turnos/emails/<nombre>.txt``) and, when
present, an HTML alternative (``turnos/emails/<nombre>.html``).

Booking and cancellation notices are queued with ``transaction.on_commit``
and never raise: an SMTP failure is logged but does not undo the booking.
The day-before reconfirmation (``enviar_reconfirmacion``) does raise, so the
management command can release the reminder and retry it on its next run.

Absolute links are always built from ``settings.SITE_URL``, never from the
request's Host header: a forged Host must not be able to point the links of
a real email to another site. Subjects are collapsed to a single line.
"""

import logging

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.encoding import force_bytes
from django.utils.http import urlencode, urlsafe_base64_encode

from pagos.models import Pago
from pagos.services import es_sena, pago_del_turno

from .models import es_email_de_baja
from .templatetags.formato import formato_pesos_ui

from .services import (
    ACCION_CANCELAR,
    ACCION_CONFIRMAR,
    RETENCION_EMAIL_NO_UTILIZABLE,
    RETENCION_SIN_CUPO,
    RETENCION_VERIFICACION,
    datos_pago_para_confirmar,
    estado_cobro_turno,
    generar_token_accion,
    generar_token_verificacion,
    requiere_pago_para_confirmar,
    turno_futuro_activo,
)


logger = logging.getLogger(__name__)


def url_absoluta(path):
    """Return the absolute URL of ``path`` on ``settings.SITE_URL``."""
    return f"{settings.SITE_URL.rstrip('/')}{path}"


def asunto_una_linea(asunto):
    """Collapse whitespace and line breaks so a subject stays one header line."""
    return " ".join(str(asunto).split())


def url_turno_en_panel(turno):
    """Link to edit the appointment, returning to its week in the calendar."""
    calendario = (
        f"{reverse('turnos:calendario')}?"
        f"{urlencode({'vista': 'semana', 'fecha': turno.fecha.isoformat()})}"
    )
    path = (
        f"{reverse('turnos:editar_turno', args=[turno.pk])}?"
        f"{urlencode({'next': calendario})}"
    )
    return url_absoluta(path)


def url_accion_turno(turno, accion):
    """Signed link that lets the patient confirm or cancel without logging in."""
    path = reverse(
        "turnos:responder_turno",
        args=[turno.pk, generar_token_accion(turno, accion)],
    )
    return url_absoluta(path)


def url_definir_contrasena(persona):
    """Password-reset link (Django's token flow) to define the password.

    Works for accounts with an unusable password: the token depends on the
    current password hash, so it stops working once a password is set.
    """
    path = reverse(
        "usuarios:password_reset_confirm",
        kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(persona.pk)),
            "token": default_token_generator.make_token(persona),
        },
    )
    return url_absoluta(path)


def texto_vigencia_link():
    """How long the link of ``url_definir_contrasena`` lasts, from ``PASSWORD_RESET_TIMEOUT``.

    ``259200`` -> ``"3 días"``; whole hours -> ``"N horas"``; otherwise
    minutes (rounded down, at least 1).
    """
    segundos = int(settings.PASSWORD_RESET_TIMEOUT)
    for unidad, singular, plural in ((86400, "día", "días"), (3600, "hora", "horas")):
        if segundos >= unidad and segundos % unidad == 0:
            cantidad = segundos // unidad
            return f"{cantidad} {singular if cantidad == 1 else plural}"
    minutos = max(1, segundos // 60)
    return f"{minutos} {'minuto' if minutos == 1 else 'minutos'}"


def _enviar(asunto, plantilla, contexto, destinatario):
    """Render and send one email; raises on SMTP errors.

    Never to a closed account (``es_email_de_baja``: its email was replaced
    by a non-routable placeholder) nor to an empty address: skipped silently.
    """
    if not destinatario or es_email_de_baja(destinatario):
        return
    # Links a los textos legales, disponibles en todas las plantillas.
    contexto = {
        "url_privacidad": url_absoluta(reverse("usuarios:privacidad")),
        "url_terminos": url_absoluta(reverse("usuarios:terminos")),
        **contexto,
    }
    # Fixed language: mails must not depend on the visitor's browser.
    with translation.override(settings.LANGUAGE_CODE):
        texto = render_to_string(f"turnos/emails/{plantilla}.txt", contexto)
        try:
            html = render_to_string(f"turnos/emails/{plantilla}.html", contexto)
        except TemplateDoesNotExist:
            html = None
    mensaje = EmailMultiAlternatives(
        subject=asunto_una_linea(asunto),
        body=texto,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[destinatario],
    )
    if html:
        mensaje.attach_alternative(html, "text/html")
    mensaje.send(fail_silently=False)


def _enviar_sin_fallar(asunto, plantilla, contexto, destinatario, turno_id):
    """Send an email, logging (not raising) any failure."""
    try:
        _enviar(asunto, plantilla, contexto, destinatario)
    except Exception:
        logger.exception(
            "No se pudo enviar el mail '%s' del turno %s.", plantilla, turno_id
        )


def _programar(asunto, plantilla, contexto, destinatario, turno_id):
    """Send after the current transaction commits (immediately if none)."""
    transaction.on_commit(
        lambda: _enviar_sin_fallar(asunto, plantilla, contexto, destinatario, turno_id)
    )


def _contexto_turno(turno):
    return {
        "turno": turno,
        "paciente": turno.paciente,
        "psicologo": turno.psicologo,
    }


def url_mis_turnos():
    """"Mis turnos" of the patient (login required), on SITE_URL."""
    return url_absoluta(reverse("turnos:agenda"))


def url_verificar_reserva(turno):
    """Signed link to confirm a hold of a public booking."""
    path = reverse(
        "turnos:verificar_reserva",
        args=[turno.pk, generar_token_verificacion(turno)],
    )
    return url_absoluta(path)


def avisar_reserva_publica(turno, cuenta_nueva=False, pagado=False):
    """Notify the professional and the patient of a new public booking.

    ``cuenta_nueva``: the booking created the patient's account (without a
    password), so their email also carries the link to create it.

    ``pagado``: the booking was paid online (``services.confirmar_turno_pagado``,
    called from the Mercado Pago webhook) and is already "confirmado": both emails say it is confirmed and paid (with the amount
    of the approved payment) instead of announcing the day-before
    reconfirmation, which it will not get.
    """
    contexto = _contexto_turno(turno)
    if pagado:
        pago = pago_del_turno(turno)
        if pago is not None and pago.estado == Pago.ESTADO_APROBADO:
            contexto.update(pago_monto=pago.monto, pago_es_sena=es_sena(pago, turno))
    contexto["pagado"] = pagado
    _programar(
        (
            f"Turno pagado y confirmado: {turno.paciente} el {turno.fecha:%d/%m} "
            f"a las {turno.hora:%H:%M}"
            if pagado
            else f"Nuevo turno: {turno.paciente} el {turno.fecha:%d/%m} a las {turno.hora:%H:%M}"
        ),
        "reserva_profesional",
        {**contexto, "url_turno": url_turno_en_panel(turno)},
        turno.psicologo.email,
        turno.pk,
    )
    contexto_paciente = {
        **contexto,
        "url_mis_turnos": url_mis_turnos(),
    }
    if cuenta_nueva:
        contexto_paciente.update(
            url_definir_contrasena=url_definir_contrasena(turno.paciente),
            url_recuperar=url_absoluta(reverse("usuarios:password_reset")),
        )
    _programar(
        f"Tu turno con {turno.psicologo} quedó "
        f"{'confirmado' if pagado else 'reservado'}",
        "reserva_paciente_nuevo" if cuenta_nueva else "reserva_paciente",
        contexto_paciente,
        turno.paciente.email,
        turno.pk,
    )


def avisar_cuenta_creada(turno):
    """Email only the link to create the password of an account just created.

    For a public booking of a new email that is waiting for the payment: the
    booking created the account (without a password) but nothing is booked
    yet, so the email has no appointment data. The "turno reservado" email
    is sent once the payment is approved (see
    ``services.confirmar_turno_pagado``).
    """
    paciente = turno.paciente
    _programar(
        "Creá tu contraseña de Psiquito",
        "cuenta_creada_paciente",
        {
            "paciente": paciente,
            "url_definir_contrasena": url_definir_contrasena(paciente),
            "url_recuperar": url_absoluta(reverse("usuarios:password_reset")),
            "url_mis_turnos": url_mis_turnos(),
        },
        paciente.email,
        turno.pk,
    )


def avisar_verificacion_reserva(turno, tipo):
    """Email the address typed in a public booking held for verification.

    Exactly one email per hold, whatever ``tipo`` (``services.RETENCION_*``)
    is, so the booking response never depends on it:

    - new email or a patient's email: "Confirmá tu reserva" with the signed
      link (30 minutes);
    - an account that cannot book as a patient: a neutral notice to its
      owner, without a link (the hold just expires);
    - a new patient when the professional's roster is full for their plan:
      "not taking new patients", without a link (the hold just expires).

    Only to the email: the professional is notified once it is confirmed.
    """
    url_agenda = url_absoluta(
        reverse("turnos:agenda_publica", args=[turno.psicologo.slug])
    )
    contexto = {
        "turno": turno,
        "psicologo": turno.psicologo,
        "url_agenda": url_agenda,
    }
    if tipo == RETENCION_EMAIL_NO_UTILIZABLE:
        _programar(
            f"Intento de reserva con {turno.psicologo} usando tu email",
            "reserva_email_no_utilizable",
            contexto,
            turno.reserva_email,
            turno.pk,
        )
        return
    if tipo == RETENCION_SIN_CUPO:
        _programar(
            f"Tu reserva con {turno.psicologo} no se pudo hacer",
            "reserva_sin_cupo",
            contexto,
            turno.reserva_email,
            turno.pk,
        )
        return
    # Only the name of an existing account: for a new email the typed name
    # is third-party text in a mail to whoever owns the address, so the
    # greeting stays neutral ("Hola,").
    nombre = ""
    if turno.paciente is not None:
        nombre = turno.paciente.first_name or str(turno.paciente)
    _programar(
        f"Confirmá tu reserva con {turno.psicologo}",
        "verificar_reserva",
        {
            **contexto,
            "nombre": nombre,
            "url_confirmar": url_verificar_reserva(turno),
            "minutos_retencion": int(RETENCION_VERIFICACION.total_seconds() // 60),
            "retenido_hasta": turno.retenido_hasta,
        },
        turno.reserva_email,
        turno.pk,
    )


def enviar_reconfirmacion(turno):
    """Ask the patient to confirm tomorrow's appointment. Raises on failure.

    A "cobrar para confirmar" appointment still unpaid asks to pay it
    instead: "Pagar para confirmar" (the same signed link) replaces
    "Confirmo"; "No puedo ir" stays. If its payment is in process, the
    email says so (no "Confirmo": it is confirmed when the payment is
    credited).
    """
    contexto = {
        **_contexto_turno(turno),
        "url_confirmar": url_accion_turno(turno, ACCION_CONFIRMAR),
        "url_cancelar": url_accion_turno(turno, ACCION_CANCELAR),
        "url_mis_turnos": url_mis_turnos(),
    }
    asunto = f"Confirmá tu turno de mañana con {turno.psicologo}"
    if requiere_pago_para_confirmar(turno):
        estado_cobro = estado_cobro_turno(turno)
        if estado_cobro == Pago.ESTADO_PENDIENTE:
            contexto.update(_contexto_pago_para_confirmar(turno))
            asunto = f"Pagá tu turno de mañana con {turno.psicologo} para confirmarlo"
        elif estado_cobro == Pago.ESTADO_EN_PROCESO:
            contexto["pago_en_proceso"] = True
            asunto = f"Tu turno de mañana con {turno.psicologo}: tu pago se está procesando"
    _enviar(asunto, "reconfirmacion", contexto, turno.paciente.email)


def avisar_cancelacion_paciente(turno):
    """Tell the professional the patient cancelled through the email link."""
    _programar(
        f"Turno cancelado: {turno.paciente} el {turno.fecha:%d/%m} a las {turno.hora:%H:%M}",
        "cancelacion_profesional",
        {**_contexto_turno(turno), "url_turno": url_turno_en_panel(turno)},
        turno.psicologo.email,
        turno.pk,
    )


def avisar_cancelacion_desde_mis_turnos(turno):
    """The patient cancelled from "Mis turnos": notify the professional and them."""
    contexto = _contexto_turno(turno)
    _programar(
        f"{turno.paciente} canceló su turno del {turno.fecha:%d/%m} a las {turno.hora:%H:%M}",
        "cancelacion_profesional",
        {**contexto, "url_turno": url_turno_en_panel(turno), "desde_mis_turnos": True},
        turno.psicologo.email,
        turno.pk,
    )
    _programar(
        f"Cancelaste tu turno del {turno.fecha:%d/%m} a las {turno.hora:%H:%M} con {turno.psicologo}",
        "cancelacion_paciente",
        {**contexto, "url_mis_turnos": url_mis_turnos()},
        turno.paciente.email,
        turno.pk,
    )


def avisar_reprogramacion_paciente(turno):
    """The patient moved their appointment: notify the professional and them.

    ``turno`` comes from ``services.reprogramar_turno_paciente`` (with
    ``fecha_anterior``/``hora_anterior``).
    """
    contexto = {
        **_contexto_turno(turno),
        "fecha_anterior": turno.fecha_anterior,
        "hora_anterior": turno.hora_anterior,
    }
    _programar(
        f"{turno.paciente} cambió su turno del {turno.fecha_anterior:%d/%m} "
        f"{turno.hora_anterior:%H:%M} al {turno.fecha:%d/%m} {turno.hora:%H:%M}",
        "reprogramacion_profesional",
        {**contexto, "url_turno": url_turno_en_panel(turno)},
        turno.psicologo.email,
        turno.pk,
    )
    _programar(
        f"Tu turno con {turno.psicologo} cambió al {turno.fecha:%d/%m} a las {turno.hora:%H:%M}",
        "reprogramacion_paciente",
        {**contexto, "url_mis_turnos": url_mis_turnos()},
        turno.paciente.email,
        turno.pk,
    )


def avisar_cancelacion_por_profesional(turnos, ahora=None):
    """ONE email to the patient when the professional cancels appointments.

    ``turnos``: the appointments of one patient just cancelled (or about to
    be deleted) by the professional: one from the panel, or a series / "this
    one and the following". Only the ones that were pending/confirmed and
    had not started count (their ``estado_anterior`` when present, else
    ``estado``); done or past ones never trigger an email. One summary with
    every date, never one email per appointment. Inactive accounts get
    nothing. Sent after the commit; failures are only logged.
    """
    avisables = []
    for turno in turnos:
        estado = getattr(turno, "estado_anterior", turno.estado)
        if turno.paciente_id is None:
            continue
        if turno_futuro_activo(turno, ahora, estado=estado):
            avisables.append(turno)
    if not avisables:
        return
    avisables.sort(key=lambda t: (t.fecha, t.hora))
    paciente = avisables[0].paciente
    psicologo = avisables[0].psicologo
    if not paciente.is_active:
        return
    primero = avisables[0]
    if len(avisables) == 1:
        asunto = (
            f"{psicologo} canceló tu turno del {primero.fecha:%d/%m} a las {primero.hora:%H:%M}"
        )
    else:
        asunto = f"{psicologo} canceló {len(avisables)} turnos tuyos desde el {primero.fecha:%d/%m}"
    _programar(
        asunto,
        "cancelacion_por_profesional",
        {
            "paciente": paciente,
            "psicologo": psicologo,
            "turnos": [
                {
                    "fecha": t.fecha,
                    "hora": t.hora,
                    "modalidad": t.get_modalidad_display(),
                }
                for t in avisables
            ],
            "url_mis_turnos": url_mis_turnos(),
            "url_agenda": url_absoluta(
                reverse("turnos:agenda_publica", args=[psicologo.slug])
            ),
        },
        paciente.email,
        primero.pk,
    )


def _falta_pagar(turno):
    """A "cobrar para confirmar" appointment still pending and without a payment going on."""
    return (
        requiere_pago_para_confirmar(turno)
        and estado_cobro_turno(turno) == Pago.ESTADO_PENDIENTE
    )


def _contexto_pago_para_confirmar(turno):
    """Payment request of a "cobrar para confirmar" appointment (for the emails).

    The link is the signed "confirm" one of ``responder_turno``: for these
    appointments it opens the payment page, without logging in. ``monto``
    is the current configuration's (the payment is created, and its amount
    fixed, when the patient goes to pay).
    """
    return {
        "pagar_para_confirmar": True,
        "monto_a_pagar": datos_pago_para_confirmar(turno)["monto"],
        "url_pagar": url_accion_turno(turno, ACCION_CONFIRMAR),
        "url_cancelar": url_accion_turno(turno, ACCION_CANCELAR),
    }


def avisar_alta_paciente_por_profesional(turno):
    """Welcome a patient the professional registered, with a link to set a password.

    If the appointment asks for the payment to confirm it (``turno.pedir_pago``,
    "cobrar para confirmar"), the same email carries the payment request:
    one email, never a welcome plus a separate payment one.

    Sent after the commit; an SMTP failure is logged and does not undo the
    appointment (the patient can ask for a new link with "Olvidé mi
    contraseña").
    """
    contexto = {
        **_contexto_turno(turno),
        "url_definir_contrasena": url_definir_contrasena(turno.paciente),
        "url_recuperar": url_absoluta(reverse("usuarios:password_reset")),
    }
    asunto = f"{turno.psicologo} te agendó un turno el {turno.fecha:%d/%m} a las {turno.hora:%H:%M}"
    if getattr(turno, "pedir_pago", False):
        contexto.update(_contexto_pago_para_confirmar(turno))
        asunto += ": pagalo para confirmarlo"
    _programar(asunto, "bienvenida_paciente", contexto, turno.paciente.email, turno.pk)


def avisar_paciente_agregado(psicologo, paciente):
    """Welcome a patient the professional added from "Pacientes", without a turno.

    Only the link to create the password (the account has none) and how
    long it lasts. Also for "Reenviar invitación" and after "Corregir el
    mail" (call it after the email was saved: the token depends on it).
    Sent after the commit; an SMTP failure is logged and does not undo the
    account (the patient can ask for a new link with "Olvidé mi contraseña").
    """
    _programar(
        f"{psicologo} te agregó como paciente en Psiquito",
        "alta_paciente_profesional",
        {
            "paciente": paciente,
            "psicologo": psicologo,
            "url_definir_contrasena": url_definir_contrasena(paciente),
            "vigencia_link": texto_vigencia_link(),
            "url_recuperar": url_absoluta(reverse("usuarios:password_reset")),
        },
        paciente.email,
        None,
    )


def avisar_pago_para_confirmar(turno):
    """Ask the patient to pay a "cobrar para confirmar" appointment to confirm it.

    "Tenés un turno el dd/mm a las hh:mm con X. Pagá $X para confirmarlo",
    with the "Pagar para confirmar" button (signed link, no login) and "No
    puedo ir". For a patient that already has an account (a new one gets it
    inside the welcome email, ``avisar_alta_paciente_por_profesional``).
    Inactive accounts get nothing. Sent after the commit; failures are only
    logged.
    """
    if not turno.paciente.is_active or not _falta_pagar(turno):
        return
    _programar(
        f"Pagá tu turno del {turno.fecha:%d/%m} a las {turno.hora:%H:%M} con "
        f"{turno.psicologo} para confirmarlo",
        "pago_para_confirmar",
        {
            **_contexto_turno(turno),
            **_contexto_pago_para_confirmar(turno),
            "url_mis_turnos": url_mis_turnos(),
        },
        turno.paciente.email,
        turno.pk,
    )


def avisar_turno_pagado_para_confirmar(turno):
    """A "cobrar para confirmar" appointment was paid: it is confirmed now.

    To the professional ("X pagó su turno: quedó confirmado") and to the
    patient (the paid booking email, without the password block). Called by
    the Mercado Pago webhook after ``confirmar_turno_pagado``; sent after
    the commit, failures only logged.
    """
    contexto = _contexto_turno(turno)
    pago = pago_del_turno(turno)
    if pago is not None and pago.estado == Pago.ESTADO_APROBADO:
        contexto.update(pago_monto=pago.monto, pago_es_sena=es_sena(pago, turno))
    _programar(
        f"{turno.paciente} pagó su turno del {turno.fecha:%d/%m} a las {turno.hora:%H:%M}: "
        "quedó confirmado",
        "pago_confirmado_profesional",
        {**contexto, "url_turno": url_turno_en_panel(turno)},
        turno.psicologo.email,
        turno.pk,
    )
    _programar(
        f"Tu turno con {turno.psicologo} quedó confirmado",
        "reserva_paciente",
        {**contexto, "pagado": True, "url_mis_turnos": url_mis_turnos()},
        turno.paciente.email,
        turno.pk,
    )


def avisar_pago_sobre_turno_confirmado(turno, pago):
    """A payment was approved for an appointment that was already confirmed.

    E.g. the professional confirmed it by hand (and removed the charge)
    while the patient still had a live Mercado Pago link. Only to the
    professional, so they know the money came in (and can refund it if the
    patient had already paid another way). Called once by the webhook, when
    the payment becomes "aprobado"; sent after the commit, failures only
    logged.
    """
    _programar(
        f"Entró un pago de {formato_pesos_ui(pago.monto)} por Mercado Pago para el turno "
        f"del {turno.fecha:%d/%m} de {turno.paciente}, que ya estaba confirmado",
        "pago_turno_ya_confirmado_profesional",
        {
            **_contexto_turno(turno),
            "pago_monto": pago.monto,
            "url_turno": url_turno_en_panel(turno),
        },
        turno.psicologo.email,
        turno.pk,
    )


def avisar_serie_agendada(resultado):
    """ONE summary email to the patient of a new series (never one per session).

    ``resultado``: ``services.ResultadoSerie``. "Se agendaron N sesiones
    (cada semana, martes 10:00) a partir del dd/mm". For a patient created
    with the series (no password yet) the same email carries the link to
    create the password, instead of a separate welcome email. Inactive
    accounts get nothing. Sent after the commit; failures are only logged.
    """
    serie = resultado.serie
    paciente = serie.paciente
    if not paciente.is_active or not resultado.turnos:
        return
    primera = min(turno.fecha for turno in resultado.turnos)
    contexto = {
        "serie": serie,
        "paciente": paciente,
        "psicologo": serie.psicologo,
        "cantidad": len(resultado.turnos),
        "fechas": sorted(turno.fecha for turno in resultado.turnos),
        "primera": primera,
        "url_mis_turnos": url_absoluta(reverse("turnos:agenda")),
    }
    if resultado.paciente_nuevo:
        contexto.update(
            url_definir_contrasena=url_definir_contrasena(paciente),
            url_recuperar=url_absoluta(reverse("usuarios:password_reset")),
        )
    _programar(
        f"{serie.psicologo} te agendó {len(resultado.turnos)} sesiones a partir del {primera:%d/%m}",
        "serie_paciente_nuevo" if resultado.paciente_nuevo else "serie_paciente",
        contexto,
        paciente.email,
        resultado.turnos[0].pk,
    )


def avisar_cuenta_mp_requiere_revincular(psicologo):
    """Tell the professional their Mercado Pago account must be linked again.

    Queued with ``transaction.on_commit`` (immediately if there is no
    transaction); an SMTP failure is logged, never raised. The caller sends
    it only once per flag transition (``pagos.cuentas.marcar_requiere_revincular``).
    The email carries no token nor Mercado Pago data: just the link to
    "Cobro online".
    """
    if not psicologo.is_active or not psicologo.email:
        return
    contexto = {
        "psicologo": psicologo,
        "url_cobro_online": url_absoluta(reverse("pagos:configuracion_cobro")),
    }
    destinatario, psicologo_id = psicologo.email, psicologo.pk

    def _enviar_aviso():
        try:
            _enviar(
                "Tu cuenta de Mercado Pago necesita volver a vincularse",
                "cuenta_mp_revincular",
                contexto,
                destinatario,
            )
        except Exception:
            logger.exception(
                "No se pudo enviar el mail 'cuenta_mp_revincular' al profesional %s.",
                psicologo_id,
            )

    transaction.on_commit(_enviar_aviso)
