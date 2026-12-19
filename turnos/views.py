"""HTTP views for psychologist agendas and patient appointments."""

from datetime import date, time, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import ProtectedError
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from pagos.forms import AceptarPoliticaForm
from pagos.models import Pago
from pagos.services import url_pagar
from pagos.views import iniciar_pago_y_redirigir, politica_de_cancelacion
from planes.services import (
    LimiteAltasAlcanzado,
    LimitePacientesAlcanzado,
    bloqueo_limite_altas,
    mensaje_limite_pacientes,
    puede_agregar_paciente,
)
from usuarios.forms import AceptarLegalForm
from usuarios.legal import versiones_vigentes

from . import analisis
from . import calendario as cal
from .forms import (
    ESTADO_LABELS,
    BloqueoForm,
    CompletarPerfilPsicologoForm,
    CorregirEmailPacienteForm,
    ConfiguracionTurnosForm,
    DatosPacienteForm,
    DisponibilidadMesForm,
    EditarTurnoForm,
    EtiquetaPacienteForm,
    HorarioForm,
    ObraSocialForm,
    PacienteNuevoForm,
    PerfilPsicologoForm,
    PrecargaBloqueoForm,
    PrecargaTurnoForm,
    ReprogramarTurnoForm,
    ReservaDiaHoraForm,
    SlugAgendaForm,
    TurnoForm,
)
from .models import Bloqueo, Horario, ObraSocialProfesional, Psicologo, Serie, Turno
from .notificaciones import (
    avisar_alta_paciente_por_profesional,
    avisar_cancelacion_desde_mis_turnos,
    avisar_cancelacion_paciente,
    avisar_cancelacion_por_profesional,
    avisar_cuenta_creada,
    avisar_paciente_agregado,
    avisar_pago_para_confirmar,
    avisar_reprogramacion_paciente,
    avisar_reserva_publica,
    avisar_serie_agendada,
    avisar_verificacion_reserva,
    url_absoluta,
)
from .services import (
    ACCION_CANCELAR,
    ACCION_CONFIRMAR,
    FILTRO_SIN_OBRA_SOCIAL,
    MAX_RETENCIONES_POR_SESION,
    MENSAJE_LIMITE_RETENCIONES,
    MENSAJES_VERIFICACION,
    RETENCION_VERIFICACION,
    VERIFICACION_CONFIRMADA,
    VERIFICACION_CONFIRMADA_CUENTA_NUEVA,
    VERIFICACION_EMAIL_NO_UTILIZABLE,
    VERIFICACION_PENDIENTE,
    VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA,
    VERIFICACION_SIN_CUPO,
    VERIFICACION_VENCIDA,
    VERIFICACIONES_PENDIENTE_PAGO,
    VERIFICACIONES_EXITOSAS,
    RESPUESTA_CANCELADO,
    RESPUESTA_CONFIRMADO,
    RESPUESTA_NO_APLICA,
    RESPUESTA_REQUIERE_PAGO,
    RESPUESTA_VENCIDO,
    RESPUESTA_YA_CANCELADO,
    RESPUESTA_YA_CONFIRMADO,
    CambioNoPermitido,
    CobroParaConfirmarNoDisponible,
    CuentaExistente,
    InvitacionNoDisponible,
    ObraSocialInvalida,
    ObraSocialNoDisponible,
    PacienteConTurnosFuturos,
    PacienteEmailAmbiguo,
    PacienteFueraDeCartera,
    PerfilEnConflicto,
    ReservaLimitada,
    SerieDemasiadoLarga,
    SerieInvalida,
    TokenAccionInvalido,
    TurnoEnElPasado,
    TurnoNoDisponible,
    TurnosAfectadosSinConfirmar,
    VerificacionInvalida,
    actualizar_configuracion_turnos as guardar_configuracion_turnos,
    actualizar_estado_turno,
    actualizar_perfil_psicologo,
    actualizar_slug_agenda,
    anotar_cobro_pagado,
    anotar_pago_en_proceso,
    agregar_paciente_nuevo,
    corregir_email_paciente,
    asignar_obra_social_paciente,
    cancelar_pendiente_pago_paciente,
    cancelar_serie,
    cancelar_turno_paciente,
    clave_ip_reserva,
    completar_perfil_psicologo,
    conteo_pacientes_por_obra_social,
    crear_obra_social,
    crear_serie,
    confirmar_retencion,
    datos_agenda_paciente,
    datos_pago_para_confirmar,
    disponibilidad_del_mes,
    disponibilidad_en_rango,
    eliminar_obra_social,
    enmascarar_email,
    estado_cobro_turno,
    estado_respuesta_posible,
    estado_verificacion,
    filtrar_turnos_psicologo,
    generar_token_accion,
    guardar_bloqueo,
    guardar_turno_con_paciente,
    horarios_para_reprogramar,
    listar_bloqueos,
    listar_pacientes_psicologo,
    motivo_cambio_no_permitido,
    motivo_reprogramacion_no_permitida,
    pacientes_del_psicologo,
    preparar_pago_para_confirmar,
    previsualizar_serie,
    puede_completar_perfil,
    quitar_paciente,
    reenviar_invitacion_paciente,
    renombrar_obra_social,
    reprogramar_turno_paciente,
    reservar_turno_publico,
    responder_reconfirmacion,
    retenciones_vigentes,
    rutina_semanal,
    series_activas,
    sugerir_slug_agenda,
    turno_futuro_activo,
    turnos_cancelables_de_serie,
    turnos_reales,
    validar_token_accion,
    validar_token_verificacion,
    ventana_agenda_publica,
)


RESERVA_PUBLICA_SESSION_KEY = "turnos_reserva_publica"
# Retenciones por verificar creadas desde esta sesión: [{"id", "hasta"}].
RETENCIONES_SESSION_KEY = "turnos_retenciones"


def _safe_next(request):
    """Return the ``next`` URL when it is safe (same host), else ``""``."""
    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return ""


def _safe_redirect_back(request, default_name="turnos:agenda"):
    """Redirect to a safe same-host URL or the default agenda route."""
    return redirect(_safe_next(request) or reverse(default_name))


def _psicologo_o_403(request, mensaje="No tenés permisos para administrar turnos."):
    """Return the user's psychologist profile or a 403 response."""
    if hasattr(request.user, "psicologo"):
        return request.user.psicologo, None
    return None, HttpResponseForbidden(mensaje)


PREFIJO_MATRICULA_PROVISORIA = "PROVISORIA"


def _matricula_provisoria(psicologo):
    """Whether the license number is a placeholder ("PROVISORIA...")."""
    return psicologo.matricula.strip().upper().startswith(PREFIJO_MATRICULA_PROVISORIA)


def _build_agenda_context(
    request,
    psicologo,
    form=None,
    show_create_form=False,
):
    """Assemble HTTP template context around the psychologist's agenda."""
    estado_filtro = request.GET.get("estado", "").strip()
    fecha_filtro = request.GET.get("fecha", "").strip()
    busqueda = request.GET.get("q", "").strip()
    agenda_data = filtrar_turnos_psicologo(
        psicologo,
        estado=estado_filtro,
        fecha=fecha_filtro,
        busqueda=busqueda,
    )

    if form is None:
        form = TurnoForm(psicologo=psicologo)

    # Inicio: turnos de hoy (todos los estados) y de los próximos 7 días
    # (sin cancelados). Solo lectura.
    hoy = timezone.localdate()
    turnos_del_psicologo = anotar_cobro_pagado(
        turnos_reales().filter(psicologo=psicologo).select_related("paciente", "serie")
    )
    turnos_hoy = turnos_del_psicologo.filter(fecha=hoy).order_by("hora")
    turnos_proximos = (
        turnos_del_psicologo.filter(fecha__gt=hoy, fecha__lte=hoy + timedelta(days=7))
        .exclude(estado=Turno.ESTADO_CANCELADO)
        .order_by("fecha", "hora")
    )

    return {
        "es_psicologo": True,
        "psicologo": psicologo,
        "hoy": hoy,
        "turnos_hoy": turnos_hoy,
        "turnos_proximos": turnos_proximos,
        "turnos": agenda_data["turnos"],
        "resumen": agenda_data["resumen"],
        "estado_filtro": agenda_data["estado_filtro"],
        "fecha_filtro": fecha_filtro,
        "busqueda": busqueda,
        "form": form,
        "show_create_form": show_create_form,
        "pacientes_count": psicologo.pacientes.count(),
        "estado_labels": ESTADO_LABELS,
        "matricula_provisoria": _matricula_provisoria(psicologo),
        "seccion": "lista",
    }


@login_required
def agenda(request):
    """Render the authenticated user's role-specific appointment agenda."""
    if hasattr(request.user, "paciente"):
        paciente = request.user.paciente
        estado_filtro = request.GET.get("estado", "").strip()
        busqueda = request.GET.get("q", "").strip()
        agenda_data = datos_agenda_paciente(
            paciente,
            estado=estado_filtro,
            busqueda=busqueda,
        )
        return render(
            request,
            "turnos/mis_turnos_paciente.html",
            {
                "paciente": paciente,
                **agenda_data,
            },
        )

    if hasattr(request.user, "psicologo"):
        context = _build_agenda_context(request, request.user.psicologo)
        return render(request, "turnos/agenda.html", context)

    # Account without profile (neither patient nor psychologist).
    return redirect("turnos:completar_perfil")


@login_required
def crear_turno(request):
    """Create an appointment for the authenticated psychologist."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado

    next_url = _safe_next(request)
    if request.method != "POST":
        # Dedicated page, reachable from the calendar with fecha/hora prefilled.
        precarga = PrecargaTurnoForm(request.GET).valores_iniciales()
        form = TurnoForm(
            psicologo=psicologo,
            initial={"precio": psicologo.precio_turno, **precarga},
        )
        return _render_crear_turno(request, psicologo, form, next_url)

    form = TurnoForm(request.POST, psicologo=psicologo)
    if "volver" in request.POST:
        # "Volver y modificar" from the series preview: show the form again.
        form.is_valid()
    elif form.is_valid() and form.es_serie:
        respuesta = _alta_serie(request, psicologo, form, next_url)
        if respuesta is not None:
            return respuesta
    elif form.is_valid():
        try:
            if form.paciente_elegido is not None:
                # Patient of the roster: re-checked under the lock.
                turno = guardar_turno_con_paciente(
                    psicologo,
                    form.cleaned_data,
                    paciente=form.paciente_elegido,
                    paciente_de_cartera=True,
                )
            else:
                turno = guardar_turno_con_paciente(
                    psicologo,
                    form.cleaned_data,
                    datos_paciente=form.cleaned_data,
                )
                # New account without password: mail with the link to create
                # it (and, with "Cobrar para confirmar", the payment link: one
                # email, not two).
                avisar_alta_paciente_por_profesional(turno)
        except (
            CobroParaConfirmarNoDisponible,
            CuentaExistente,
            LimiteAltasAlcanzado,
            LimitePacientesAlcanzado,
            PacienteEmailAmbiguo,
            PacienteFueraDeCartera,
            TurnoEnElPasado,
            TurnoNoDisponible,
        ) as exc:
            form.add_error(None, str(exc))
        else:
            if turno.pedir_pago and form.paciente_elegido is not None:
                avisar_pago_para_confirmar(turno)
            mensaje = (
                f"Turno agendado para {turno.paciente} el {turno.fecha:%d/%m/%Y} a las "
                f"{turno.hora:%H:%M}."
            )
            if turno.pedir_pago:
                mensaje += " Le mandamos el link para pagarlo: al pagarlo, queda confirmado."
            messages.success(request, mensaje)
            return redirect(next_url or reverse("turnos:agenda"))

    if next_url:
        # Submitted from the dedicated page (e.g. coming from the calendar).
        return _render_crear_turno(request, psicologo, form, next_url)
    context = _build_agenda_context(
        request,
        psicologo,
        form=form,
        show_create_form=True,
    )
    return render(request, "turnos/agenda.html", context)


# Campos del POST que no se reenvían desde la previsualización de una serie.
_CAMPOS_PROPIOS_PREVISUALIZACION = {"csrfmiddlewaretoken", "confirmar_serie", "volver", "fechas"}


def _fechas_confirmadas(request):
    """Valid ISO dates of the ``fechas`` the preview listed as "se agenda"."""
    fechas = set()
    for valor in request.POST.getlist("fechas"):
        try:
            fechas.add(date.fromisoformat(valor))
        except ValueError:
            continue
    return fechas


def _alta_serie(request, psicologo, form, next_url):
    """Preview a new series or, with ``confirmar_serie``, create it.

    Returns a response, or ``None`` after adding the error to ``form`` (the
    caller renders it again).
    """
    if "confirmar_serie" not in request.POST:
        filas = previsualizar_serie(
            psicologo, form.fechas_serie, form.cleaned_data["hora"]
        )
        paciente = form.paciente_elegido
        if paciente is not None:
            paciente_texto = str(paciente)
        else:
            paciente_texto = (
                f"{form.cleaned_data['nombre']} {form.cleaned_data['apellido']} (paciente nuevo)"
            )
        datos = form.cleaned_data
        return render(
            request,
            "turnos/serie_previsualizar.html",
            {
                "psicologo": psicologo,
                "filas": filas,
                "a_crear": sum(1 for fila in filas if fila["se_crea"]),
                "omitidas": sum(1 for fila in filas if not fila["se_crea"]),
                "fuera_de_horario": sum(
                    1 for fila in filas if fila["se_crea"] and fila["fuera_de_horario"]
                ),
                "paciente_texto": paciente_texto,
                "descripcion": Serie(
                    frecuencia=datos["repetir"],
                    fecha_inicio=datos["fecha"],
                    hora=datos["hora"],
                ).descripcion,
                "frecuencia_label": dict(Serie.FRECUENCIA_CHOICES)[datos["repetir"]],
                "datos": datos,
                "reenvio": [
                    (clave, valor)
                    for clave in request.POST
                    if clave not in _CAMPOS_PROPIOS_PREVISUALIZACION
                    for valor in request.POST.getlist(clave)
                ],
                "next_url": next_url,
            },
        )

    try:
        if form.paciente_elegido is not None:
            resultado = crear_serie(
                psicologo,
                form.cleaned_data,
                paciente=form.paciente_elegido,
                paciente_de_cartera=True,
                fechas_confirmadas=_fechas_confirmadas(request),
            )
        else:
            resultado = crear_serie(
                psicologo,
                form.cleaned_data,
                datos_paciente=form.cleaned_data,
                fechas_confirmadas=_fechas_confirmadas(request),
            )
    except (
        CuentaExistente,
        LimiteAltasAlcanzado,
        LimitePacientesAlcanzado,
        PacienteEmailAmbiguo,
        PacienteFueraDeCartera,
        SerieDemasiadoLarga,
        SerieInvalida,
        TurnoNoDisponible,
    ) as exc:
        form.add_error(None, str(exc))
        return None

    # One summary email (with the password link for a new patient).
    avisar_serie_agendada(resultado)
    serie = resultado.serie
    messages.success(
        request,
        f"Se agendaron {len(resultado.turnos)} sesiones de {serie.paciente} "
        f"({serie.descripcion}) a partir del "
        f"{min(t.fecha for t in resultado.turnos):%d/%m/%Y}.",
    )
    if resultado.cambiaron:
        detalle = ", ".join(
            f"{fecha:%d/%m} ({motivo})" for fecha, motivo in resultado.cambiaron
        )
        messages.error(
            request,
            "La agenda cambió mientras confirmabas y estas fechas ya no estaban "
            f"libres, así que no se agendaron: {detalle}.",
        )
    return redirect(next_url or reverse("turnos:agenda"))


def _render_crear_turno(request, psicologo, form, next_url):
    return render(
        request,
        "turnos/crear_turno.html",
        {
            "form": form,
            "psicologo": psicologo,
            "next_url": next_url,
        },
    )


@login_required
def editar_turno(request, id_turno):
    """Edit an appointment owned by the authenticated psychologist."""
    if not hasattr(request.user, "psicologo"):
        return HttpResponseForbidden("No tenés permisos para administrar turnos.")

    psicologo = request.user.psicologo
    turno = get_object_or_404(turnos_reales(), idTurno=id_turno, psicologo=psicologo)

    if request.method == "POST":
        # The patient is fixed: any patient data in the POST is ignored.
        form = EditarTurnoForm(request.POST, instancia=turno, psicologo=psicologo)
        if form.is_valid():
            try:
                turno = guardar_turno_con_paciente(
                    psicologo,
                    form.cleaned_data,
                    instancia=turno,
                )
            except (CobroParaConfirmarNoDisponible, TurnoEnElPasado, TurnoNoDisponible) as exc:
                form.add_error(None, str(exc))
            else:
                if turno.estado == Turno.ESTADO_CANCELADO:
                    # Cancelled from the edit form: same email as the button.
                    # ``estado_anterior`` was read under the lock: if the
                    # patient had already cancelled it, nothing is sent.
                    avisar_cancelacion_por_profesional([turno])
                mensaje = "El turno fue actualizado correctamente."
                if turno.pedir_pago:
                    # "Cobrar para confirmar" just turned on (or the unpaid
                    # appointment moved, which voids the old link).
                    avisar_pago_para_confirmar(turno)
                    mensaje += " Le mandamos al paciente el link para pagarlo."
                messages.success(request, mensaje)
                return _safe_redirect_back(request)
    else:
        form = EditarTurnoForm(instancia=turno, psicologo=psicologo)

    return render(
        request,
        "turnos/editar_turno.html",
        {
            "form": form,
            "turno": turno,
            "serie": turno.serie,
            "turno_activo": turno.estado in (
                Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO
            ),
            "psicologo": psicologo,
            "next_url": _safe_next(request),
        },
    )


ALCANCE_SOLO = "solo"
ALCANCE_SIGUIENTES = "siguientes"
ALCANCE_TODA = "toda"
ALCANCES_SERIE = {
    ALCANCE_SOLO: "Cancelar solo este turno",
    ALCANCE_SIGUIENTES: "Cancelar este y los siguientes",
    ALCANCE_TODA: "Cancelar toda la serie",
}


def _turnos_a_cancelar(turno, alcance):
    if alcance == ALCANCE_SOLO:
        return [turno] if turno.estado in (
            Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO
        ) else []
    desde = turno.fecha if alcance == ALCANCE_SIGUIENTES else None
    return list(turnos_cancelables_de_serie(turno.serie, desde))


@login_required
def cancelar_turnos_serie(request, id_turno):
    """Cancel one appointment of a series, it and the following, or all.

    GET shows what would be cancelled; only the POST (explicit
    confirmation) applies it. ``alcance``: solo | siguientes | toda.
    """
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    turno = get_object_or_404(
        turnos_reales().select_related("serie", "paciente"),
        idTurno=id_turno,
        psicologo=psicologo,
        serie__isnull=False,
    )
    alcance = request.POST.get("alcance") or request.GET.get("alcance", "")
    if alcance not in ALCANCES_SERIE:
        alcance = ALCANCE_SOLO
    next_url = _safe_next(request)

    if request.method == "POST":
        if alcance == ALCANCE_SOLO:
            if not turno_futuro_activo(turno):
                # Done, cancelled or already past: nothing to cancel.
                messages.error(
                    request,
                    "Ese turno no se puede cancelar: ya pasó o no está pendiente ni confirmado.",
                )
                return redirect(next_url or reverse("turnos:series"))
            try:
                turno = actualizar_estado_turno(turno, Turno.ESTADO_CANCELADO)
            except TurnoNoDisponible as exc:
                messages.error(request, str(exc))
            else:
                avisar_cancelacion_por_profesional([turno])
                messages.success(
                    request,
                    f"Se canceló el turno del {turno.fecha:%d/%m/%Y} a las "
                    f"{turno.hora:%H:%M}. El resto de la serie sigue igual.",
                )
        else:
            try:
                _serie, cancelados = cancelar_serie(
                    turno.serie,
                    desde=turno.fecha if alcance == ALCANCE_SIGUIENTES else None,
                )
            except Serie.DoesNotExist as exc:
                raise Http404("La serie ya no existe.") from exc
            # One summary email to the patient with every cancelled date.
            avisar_cancelacion_por_profesional(cancelados)
            messages.success(
                request,
                f"Se cancelaron {len(cancelados)} turno(s) de la serie de {turno.paciente}"
                + (
                    f" desde el {turno.fecha:%d/%m/%Y}; la serie termina ahí."
                    if alcance == ALCANCE_SIGUIENTES
                    else "; la serie quedó terminada."
                ),
            )
        return redirect(next_url or reverse("turnos:series"))

    return render(
        request,
        "turnos/cancelar_serie.html",
        {
            "psicologo": psicologo,
            "serie": turno.serie,
            "turno": turno,
            "alcance": alcance,
            "titulo": ALCANCES_SERIE[alcance],
            "a_cancelar": _turnos_a_cancelar(turno, alcance),
            "accion": reverse("turnos:cancelar_turnos_serie", args=[turno.pk]),
            "next_url": next_url,
        },
    )


@login_required
def cancelar_serie_completa(request, id_serie):
    """Cancel a whole series from now on (GET confirms, POST applies)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    serie = get_object_or_404(
        Serie.objects.select_related("paciente"), pk=id_serie, psicologo=psicologo
    )
    next_url = _safe_next(request)
    if request.method == "POST":
        try:
            _serie, cancelados = cancelar_serie(serie)
        except Serie.DoesNotExist as exc:
            raise Http404("La serie ya no existe.") from exc
        avisar_cancelacion_por_profesional(cancelados)
        messages.success(
            request,
            f"Se cancelaron {len(cancelados)} turno(s) de la serie de {serie.paciente}; "
            "la serie quedó terminada.",
        )
        return redirect(next_url or reverse("turnos:series"))
    return render(
        request,
        "turnos/cancelar_serie.html",
        {
            "psicologo": psicologo,
            "serie": serie,
            "turno": None,
            "alcance": ALCANCE_TODA,
            "titulo": ALCANCES_SERIE[ALCANCE_TODA],
            "a_cancelar": list(turnos_cancelables_de_serie(serie)),
            "accion": reverse("turnos:cancelar_serie", args=[serie.pk]),
            "next_url": next_url,
        },
    )


@login_required
def series(request):
    """Active recurring series of the psychologist."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    return render(
        request,
        "turnos/series.html",
        {
            "psicologo": psicologo,
            "series": series_activas(psicologo),
            "seccion": "series",
        },
    )


@login_required
@require_GET
@never_cache
def disponibilidad_turnos(request):
    """JSON with the free slots of each day of one month (own agenda only).

    ``?mes=YYYY-MM`` and, when editing, ``&excluir=<id>`` so the appointment
    being edited does not count as taken. Used by the date/time picker.
    """
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado

    form = DisponibilidadMesForm(request.GET, psicologo=psicologo)
    valido = form.is_valid()
    if form.excluir_inexistente:
        return JsonResponse({"error": "Turno inexistente."}, status=404)
    if not valido:
        return JsonResponse(
            {"error": "Parámetros inválidos.", "detalle": form.errors},
            status=400,
        )
    excluir = form.cleaned_data["excluir"]

    primer_dia = form.cleaned_data["mes"]
    return JsonResponse(
        {
            "mes": primer_dia.strftime("%Y-%m"),
            "hoy": timezone.localdate().isoformat(),
            "dias": disponibilidad_del_mes(
                psicologo, primer_dia, excluir_turno_id=excluir
            ),
        }
    )


@login_required
def actualizar_configuracion_turnos(request):
    """Update a psychologist's default session duration and price."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar turnos."
    )
    if denegado:
        return denegado

    if request.method != "POST":
        return redirect("turnos:horarios")

    form = ConfiguracionTurnosForm(request.POST)
    if form.is_valid():
        guardar_configuracion_turnos(
            psicologo,
            form.cleaned_data["duracion_turno_minutos"],
            form.cleaned_data["precio_turno"],
            horas_limite_cambios=form.cleaned_data.get("horas_limite_cambios"),
        )
        messages.success(request, "Se actualizaron los datos de tus turnos.")
        return redirect("turnos:horarios")

    return _render_horarios(request, psicologo, config_form=form)


def _render_horarios(request, psicologo, form=None, config_form=None, slug_form=None):
    """Render the weekly routine page with its add-block and settings forms."""
    if slug_form is None:
        slug_form = SlugAgendaForm(psicologo=psicologo, initial={"slug": psicologo.slug})
    if form is None:
        form = HorarioForm(psicologo=psicologo)
    if config_form is None:
        config_form = ConfiguracionTurnosForm(
            initial={
                "duracion_turno_minutos": psicologo.duracion_turno_minutos,
                "precio_turno": psicologo.precio_turno,
                "horas_limite_cambios": psicologo.horas_limite_cambios,
            }
        )
    return render(
        request,
        "turnos/horarios.html",
        {
            "psicologo": psicologo,
            "rutina": rutina_semanal(psicologo),
            "form": form,
            "config_form": config_form,
            "slug_form": slug_form,
            "link_agenda": _link_agenda(psicologo),
            "seccion": "horarios",
        },
    )


@login_required
@require_POST
def actualizar_link_agenda(request):
    """Change the identifier (slug) of the psychologist's public agenda link."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar la agenda."
    )
    if denegado:
        return denegado

    form = SlugAgendaForm(request.POST, psicologo=psicologo)
    if form.is_valid():
        try:
            actualizar_slug_agenda(psicologo, form.cleaned_data["slug"])
        except ValueError as exc:
            form.add_error("slug", str(exc))
        else:
            messages.success(request, "Se actualizó el link de tu agenda.")
            return redirect("turnos:horarios")
    return _render_horarios(request, psicologo, slug_form=form)


@login_required
def horarios_atencion(request):
    """List the weekly routine and add new working blocks."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar horarios."
    )
    if denegado:
        return denegado

    if request.method == "POST":
        form = HorarioForm(request.POST, psicologo=psicologo)
        if form.is_valid():
            horario = form.save()
            messages.success(request, f"Se agregó el horario {horario}.")
            return redirect("turnos:horarios")
        return _render_horarios(request, psicologo, form=form)

    return _render_horarios(request, psicologo)


@login_required
def editar_horario(request, id_horario):
    """Edit one of the authenticated psychologist's working blocks."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar horarios."
    )
    if denegado:
        return denegado

    horario = get_object_or_404(Horario, pk=id_horario, psicologo=psicologo)
    if request.method == "POST":
        form = HorarioForm(request.POST, instance=horario, psicologo=psicologo)
        if form.is_valid():
            horario = form.save()
            messages.success(request, f"Se actualizó el horario {horario}.")
            return redirect("turnos:horarios")
    else:
        form = HorarioForm(instance=horario, psicologo=psicologo)

    return render(
        request,
        "turnos/editar_horario.html",
        {"form": form, "horario": horario, "psicologo": psicologo},
    )


@login_required
@require_POST
def eliminar_horario(request, id_horario):
    """Delete one of the authenticated psychologist's working blocks."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar horarios."
    )
    if denegado:
        return denegado

    horario = get_object_or_404(Horario, pk=id_horario, psicologo=psicologo)
    descripcion = str(horario)
    horario.delete()
    messages.success(request, f"Se eliminó el horario {descripcion}.")
    return redirect("turnos:horarios")


def _render_bloqueos(request, psicologo, form, next_url=""):
    """Render the blocks page: list + create form."""
    return render(
        request,
        "turnos/bloqueos.html",
        {
            "psicologo": psicologo,
            "form": form,
            "next_url": next_url,
            **listar_bloqueos(psicologo),
            "seccion": "bloqueos",
        },
    )


def _guardar_bloqueo_desde_form(form, psicologo, instancia=None):
    """Persist a valid ``BloqueoForm``; return the block or None on conflict."""
    datos = form.cleaned_data
    try:
        return guardar_bloqueo(
            psicologo,
            datos["inicio"],
            datos["fin"],
            motivo=datos.get("motivo", ""),
            todo_el_dia=datos["todo_el_dia"],
            instancia=instancia,
            turnos_confirmados=datos.get("turnos_confirmados", set()),
        )
    except Bloqueo.DoesNotExist as exc:
        # Deleted (e.g. in another tab) while it was being edited.
        raise Http404("El bloqueo ya no existe.") from exc
    except TurnosAfectadosSinConfirmar as exc:
        # Booked while the form was being confirmed: show the new list.
        form.turnos_afectados = exc.turnos
        form.add_error(None, str(exc))
        return None


@login_required
def bloqueos(request):
    """List the psychologist's blocks and create new ones."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar bloqueos."
    )
    if denegado:
        return denegado

    next_url = _safe_next(request)
    if request.method == "POST":
        form = BloqueoForm(request.POST, psicologo=psicologo)
        if form.is_valid():
            bloqueo = _guardar_bloqueo_desde_form(form, psicologo)
            if bloqueo is not None:
                messages.success(request, f"Se agregó el bloqueo {bloqueo.rango_legible}.")
                return redirect(next_url or reverse("turnos:bloqueos"))
        return _render_bloqueos(request, psicologo, form, next_url)

    # Shortcut from the calendar: the visible date comes prefilled.
    precarga = PrecargaBloqueoForm(request.GET).valores_iniciales()
    form = BloqueoForm(psicologo=psicologo, initial=precarga)
    return _render_bloqueos(request, psicologo, form, next_url)


@login_required
def editar_bloqueo(request, id_bloqueo):
    """Edit one of the authenticated psychologist's blocks (past ones too)."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar bloqueos."
    )
    if denegado:
        return denegado

    bloqueo = get_object_or_404(Bloqueo, pk=id_bloqueo, psicologo=psicologo)
    next_url = _safe_next(request)
    if request.method == "POST":
        form = BloqueoForm(request.POST, psicologo=psicologo, instancia=bloqueo)
        if form.is_valid():
            guardado = _guardar_bloqueo_desde_form(form, psicologo, instancia=bloqueo)
            if guardado is not None:
                messages.success(
                    request, f"Se actualizó el bloqueo {guardado.rango_legible}."
                )
                return redirect(next_url or reverse("turnos:bloqueos"))
    else:
        form = BloqueoForm(psicologo=psicologo, instancia=bloqueo)

    return render(
        request,
        "turnos/editar_bloqueo.html",
        {
            "form": form,
            "bloqueo": bloqueo,
            "psicologo": psicologo,
            "next_url": next_url,
        },
    )


@login_required
@require_POST
def eliminar_bloqueo(request, id_bloqueo):
    """Delete one of the authenticated psychologist's blocks."""
    psicologo, denegado = _psicologo_o_403(
        request, "No tenés permisos para configurar bloqueos."
    )
    if denegado:
        return denegado

    bloqueo = get_object_or_404(Bloqueo, pk=id_bloqueo, psicologo=psicologo)
    descripcion = bloqueo.rango_legible
    bloqueo.delete()
    messages.success(request, f"Se eliminó el bloqueo {descripcion}.")
    return redirect(_safe_next(request) or reverse("turnos:bloqueos"))


MENSAJE_SIN_PERMISO_PACIENTES = "No tenés permisos para administrar pacientes."


def _bloqueo_alta_paciente(psicologo):
    """Why "Agregar paciente" would be rejected now (shown inside the panel), or ``""``."""
    if not puede_agregar_paciente(psicologo):
        return mensaje_limite_pacientes()
    return bloqueo_limite_altas(psicologo) or ""


def _render_pacientes(request, psicologo, form=None, form_paciente=None):
    """Render the patients page: counts, filtered list, "Agregar paciente" and
    own health insurances."""
    datos = listar_pacientes_psicologo(
        psicologo,
        obra_social=request.GET.get("os", ""),
        busqueda=request.GET.get("q", ""),
    )
    return render(
        request,
        "turnos/pacientes.html",
        {
            "psicologo": psicologo,
            "form": form or ObraSocialForm(psicologo=psicologo),
            "form_paciente": form_paciente or PacienteNuevoForm(psicologo=psicologo),
            "bloqueo_alta": _bloqueo_alta_paciente(psicologo),
            **datos,
            "conteo": conteo_pacientes_por_obra_social(psicologo),
            "filtro_sin": FILTRO_SIN_OBRA_SOCIAL,
            "seccion": "pacientes",
        },
    )


@login_required
def pacientes(request):
    """List the psychologist's patients, add new ones and create their own
    health insurances."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    if request.method == "POST" and request.POST.get("accion") == ACCION_AGREGAR_PACIENTE:
        return _agregar_paciente(request, psicologo)
    if request.method == "POST":
        form = ObraSocialForm(request.POST, psicologo=psicologo)
        if form.is_valid():
            try:
                obra_social = crear_obra_social(psicologo, form.cleaned_data["nombre"])
            except ObraSocialInvalida as exc:
                form.add_error("nombre", str(exc))
            else:
                messages.success(request, f"Se agregó la obra social {obra_social}.")
                return redirect(_safe_next(request) or reverse("turnos:pacientes"))
        return _render_pacientes(request, psicologo, form)

    return _render_pacientes(request, psicologo)


# POST de la página de pacientes con este "accion": "Agregar paciente" (sin
# él, el alta de una obra social). Misma URL, así un error vuelve a mostrar
# la página con los links y el "next" de siempre.
ACCION_AGREGAR_PACIENTE = "agregar_paciente"


def _agregar_paciente(request, psicologo):
    """Add a NEW patient to the psychologist's roster, without booking a turno.

    Creates the account (no usable password) and emails the patient the link
    to create it. Errors (email already registered, plan limit, limit of new
    patients...) show the patients page again with the form open and send
    no email.
    """
    form = PacienteNuevoForm(request.POST, psicologo=psicologo)
    if form.is_valid():
        try:
            paciente = agregar_paciente_nuevo(
                psicologo,
                form.cleaned_data,
                obra_social=form.cleaned_data.get("obra_social"),
            )
        except (
            CuentaExistente,
            LimitePacientesAlcanzado,
            LimiteAltasAlcanzado,
            ObraSocialNoDisponible,
        ) as exc:
            form.add_error(None, str(exc))
        else:
            avisar_paciente_agregado(psicologo, paciente)
            # El SMTP puede fallar o el mail estar mal tipeado: no se promete la entrega.
            messages.success(
                request,
                f"Se agregó a {paciente} a tus pacientes. Si el mail {paciente.email} "
                "es correcto, le va a llegar un link para crear su contraseña.",
            )
            return redirect(_safe_next(request) or reverse("turnos:pacientes"))
    return _render_pacientes(request, psicologo, form_paciente=form)


@login_required
@require_POST
def asignar_obra_social_paciente_vista(request, id_paciente):
    """Label (or unlabel) one of the psychologist's patients with an own insurance."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    paciente = get_object_or_404(pacientes_del_psicologo(psicologo), pk=id_paciente)
    form = EtiquetaPacienteForm(request.POST, psicologo=psicologo)
    if form.is_valid():
        obra_social = form.cleaned_data["obra_social"]
        try:
            asignar_obra_social_paciente(psicologo, paciente, obra_social)
        except (ObraSocialNoDisponible, PacienteFueraDeCartera) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                f"{paciente}: {obra_social or 'sin obra social'}.",
            )
    else:
        messages.error(request, " ".join(form.errors.get("obra_social", [])))
    return redirect(_safe_next(request) or reverse("turnos:pacientes"))


@login_required
@require_POST
def quitar_paciente_vista(request, id_paciente):
    """Remove one of the psychologist's patients from their roster.

    Only one of the authenticated psychologist's patients (roster or real
    appointments, as in the patients page; else 404): one already removed
    (e.g. a double POST) gets ``MENSAJE_QUITAR_PACIENTE_YA_QUITADO``.
    Blocked, with a message, while they have upcoming appointments or an
    active series (``services.quitar_paciente``).
    """
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    paciente = get_object_or_404(pacientes_del_psicologo(psicologo), pk=id_paciente)
    try:
        quitar_paciente(psicologo, paciente)
    except (PacienteConTurnosFuturos, PacienteFueraDeCartera) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f"Quitaste a {paciente} de tus pacientes. Sus turnos anteriores no se borraron "
            "y, si le escribiste notas clínicas, siguen en \"Notas clínicas\".",
        )
    return redirect(_safe_next(request) or reverse("turnos:pacientes"))


@login_required
@require_POST
def reenviar_invitacion_vista(request, id_paciente):
    """Send again the email to create the password to a roster patient without one.

    Only the authenticated psychologist's roster (else 404). Already has a
    password or too soon after the previous one: a message, no email.
    Does not count for the limit of new patients.
    """
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    paciente = get_object_or_404(psicologo.pacientes.all(), pk=id_paciente)
    try:
        paciente = reenviar_invitacion_paciente(psicologo, paciente)
    except (InvitacionNoDisponible, PacienteFueraDeCartera) as exc:
        messages.error(request, str(exc))
    else:
        avisar_paciente_agregado(psicologo, paciente)
        messages.success(
            request,
            f"Reenviamos la invitación a {paciente}. Si el mail {paciente.email} es "
            "correcto, le va a llegar un link para crear su contraseña.",
        )
    return redirect(_safe_next(request) or reverse("turnos:pacientes"))


@login_required
@require_POST
def corregir_email_paciente_vista(request, id_paciente):
    """Correct the email of a roster patient who never used their account.

    Only the authenticated psychologist's roster (else 404). On success the
    invitation goes to the new email. Any rejection (the account is in use,
    the email has an account, limit of new patients...) is a message and
    sends nothing.
    """
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    paciente = get_object_or_404(psicologo.pacientes.all(), pk=id_paciente)
    form = CorregirEmailPacienteForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(form.errors.get("email", [])))
        return redirect(_safe_next(request) or reverse("turnos:pacientes"))
    try:
        paciente = corregir_email_paciente(psicologo, paciente, form.cleaned_data["email"])
    except (
        CuentaExistente,
        InvitacionNoDisponible,
        LimiteAltasAlcanzado,
        PacienteFueraDeCartera,
    ) as exc:
        messages.error(request, str(exc))
    else:
        avisar_paciente_agregado(psicologo, paciente)
        messages.success(
            request,
            f"Corregiste el mail de {paciente}. Si {paciente.email} es correcto, le "
            "va a llegar un link para crear su contraseña (el link anterior ya no sirve).",
        )
    return redirect(_safe_next(request) or reverse("turnos:pacientes"))


@login_required
@require_POST
def renombrar_obra_social_vista(request, id_obra_social):
    """Rename one of the psychologist's own health insurances."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    obra_social = get_object_or_404(
        ObraSocialProfesional, pk=id_obra_social, psicologo=psicologo
    )
    anterior = obra_social.nombre
    form = ObraSocialForm(request.POST, psicologo=psicologo, instancia=obra_social)
    if form.is_valid():
        try:
            renombrar_obra_social(obra_social, form.cleaned_data["nombre"])
        except ObraSocialInvalida as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request, f"Se renombró la obra social {anterior} a {obra_social}."
            )
    else:
        messages.error(request, " ".join(form.errors.get("nombre", [])))
    return redirect(_safe_next(request) or reverse("turnos:pacientes"))


@login_required
@require_POST
def eliminar_obra_social_vista(request, id_obra_social):
    """Delete an own health insurance; its patients are left without one."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_PACIENTES)
    if denegado:
        return denegado

    obra_social = get_object_or_404(
        ObraSocialProfesional, pk=id_obra_social, psicologo=psicologo
    )
    nombre = obra_social.nombre
    etiquetados = eliminar_obra_social(obra_social)
    mensaje = f"Se eliminó la obra social {nombre}."
    if etiquetados == 1:
        mensaje += " 1 paciente quedó sin obra social."
    elif etiquetados:
        mensaje += f" {etiquetados} pacientes quedaron sin obra social."
    messages.success(request, mensaje)
    # El filtro por la obra social eliminada ya no aplica: vuelve sin él.
    return redirect(reverse("turnos:pacientes"))


@login_required
def calendario(request):
    """Render the psychologist's week (default) or month calendar."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado

    vista = cal.parsear_vista(request.GET.get("vista", ""))
    fecha = cal.parsear_fecha(request.GET.get("fecha", ""))
    mostrar_cancelados = request.GET.get("cancelados") != "0"
    datos = cal.construir_calendario(psicologo, vista, fecha, mostrar_cancelados)
    return render(
        request,
        "turnos/calendario.html",
        {
            "psicologo": psicologo,
            "cal": datos,
            "mostrar_cancelados": mostrar_cancelados,
            "estado_labels": ESTADO_LABELS,
            "link_agenda": _link_agenda(psicologo),
            "seccion": "calendario",
        },
    )




def _render_perfil(request, psicologo, form=None, slug_form=None, sugerencia=False):
    """Render the "Mi perfil" page: personal data form and public link."""
    if form is None:
        form = PerfilPsicologoForm(persona=psicologo)
    if slug_form is None:
        slug_form = SlugAgendaForm(psicologo=psicologo, initial={"slug": psicologo.slug})
    return render(
        request,
        "turnos/perfil.html",
        {
            "psicologo": psicologo,
            "form": form,
            "slug_form": slug_form,
            "slug_sugerido": sugerencia,
            "link_agenda": _link_agenda(psicologo),
            "matricula_provisoria": _matricula_provisoria(psicologo),
            "seccion": "perfil",
        },
    )


@login_required
def perfil(request):
    """Let the psychologist edit their own profile and public-agenda link.

    The email is shown read-only. ``?sugerir_link=1`` proposes a slug built
    from the current name in the link form, without saving it. POST
    ``accion=link`` saves the link; any other POST saves the personal data
    (the slug is never regenerated from the name).
    """
    if not hasattr(request.user, "psicologo"):
        if puede_completar_perfil(request.user):
            return redirect("turnos:completar_perfil")
        return HttpResponseForbidden("Esta sección es solo para profesionales.")
    psicologo = request.user.psicologo

    if request.method == "POST" and request.POST.get("accion") == "link":
        slug_form = SlugAgendaForm(request.POST, psicologo=psicologo)
        if slug_form.is_valid():
            try:
                actualizar_slug_agenda(psicologo, slug_form.cleaned_data["slug"])
            except ValueError as exc:
                slug_form.add_error("slug", str(exc))
            else:
                messages.success(request, "Se actualizó el link de tu agenda.")
                return redirect("turnos:perfil")
        return _render_perfil(request, psicologo, slug_form=slug_form)

    if request.method == "POST":
        form = PerfilPsicologoForm(request.POST, persona=psicologo)
        if form.is_valid():
            try:
                actualizar_perfil_psicologo(psicologo, form.cleaned_data)
            except PerfilEnConflicto as exc:
                psicologo.refresh_from_db()
                form.add_error(exc.campo, str(exc))
            else:
                messages.success(request, "Se actualizaron tus datos.")
                return redirect("turnos:perfil")
        return _render_perfil(request, psicologo, form=form)

    if request.GET.get("sugerir_link"):
        sugerido = sugerir_slug_agenda(psicologo)
        if sugerido is None:
            messages.info(
                request,
                "Cargá tu nombre y apellido para poder sugerirte un link.",
            )
        else:
            slug_form = SlugAgendaForm(psicologo=psicologo, initial={"slug": sugerido})
            return _render_perfil(request, psicologo, slug_form=slug_form, sugerencia=True)
    return _render_perfil(request, psicologo)


@login_required
def completar_perfil(request):
    """Create the psychologist profile of the logged-in account without one.

    Only for the own account, and only if it has neither a patient nor a
    psychologist profile (patients get a 403, psychologists go to their
    profile). Email and password are never touched.
    """
    if hasattr(request.user, "psicologo"):
        return redirect("turnos:perfil")
    if not puede_completar_perfil(request.user):
        return HttpResponseForbidden("Tu cuenta ya tiene un perfil asociado.")

    if request.method == "POST":
        form = CompletarPerfilPsicologoForm(request.POST, persona=request.user)
        if form.is_valid():
            try:
                completar_perfil_psicologo(request.user, form.cleaned_data)
            except PerfilEnConflicto as exc:
                form.add_error(exc.campo, str(exc))
            else:
                messages.success(
                    request,
                    "Listo, ya tenés tu perfil de profesional. Configurá tus horarios "
                    "para empezar a recibir turnos.",
                )
                return redirect("turnos:agenda")
    else:
        form = CompletarPerfilPsicologoForm(persona=request.user)

    return render(request, "turnos/completar_perfil.html", {"form": form})


def _paciente_logueado(request):
    """Return the authenticated user's patient profile, if any."""
    if request.user.is_authenticated and hasattr(request.user, "paciente"):
        return request.user.paciente
    return None


def _psicologo_publico(slug):
    """Return the active psychologist of a public agenda link or raise 404."""
    return get_object_or_404(Psicologo, slug=slug, is_active=True)


def _reserva_en_sesion(request, psicologo):
    """Return the session reservation only if it belongs to this agenda.

    The psychologist always comes from the URL slug; a reservation stored
    for another psychologist (or tampered with) is ignored, so the session
    cannot redirect a booking to a different agenda.
    """
    reserva = request.session.get(RESERVA_PUBLICA_SESSION_KEY)
    if isinstance(reserva, dict) and reserva.get("psicologo_id") == psicologo.pk:
        return reserva
    return None


def _link_agenda(psicologo):
    """Absolute URL (on SITE_URL, not the request Host) of the public agenda."""
    return url_absoluta(reverse("turnos:agenda_publica", args=[psicologo.slug]))


def agenda_publica(request, slug):
    """Public agenda of one professional: pick a day, a free slot and modality."""
    psicologo = _psicologo_publico(slug)
    desde, hasta = ventana_agenda_publica()
    disponibilidad = disponibilidad_en_rango(psicologo, desde, hasta)

    if request.method == "POST":
        form = ReservaDiaHoraForm(request.POST, psicologo=psicologo)
        if form.is_valid():
            seleccion = form.cleaned_data
            reserva = {
                "psicologo_id": psicologo.pk,
                "fecha": seleccion["fecha"].isoformat(),
                "hora": seleccion["hora"].strftime("%H:%M"),
                "modalidad": seleccion["modalidad"],
            }
            paciente = (_reserva_en_sesion(request, psicologo) or {}).get("paciente")
            if paciente:
                reserva["paciente"] = paciente
            request.session[RESERVA_PUBLICA_SESSION_KEY] = reserva
            destino = (
                "turnos:reserva_confirmar"
                if paciente or _paciente_logueado(request)
                else "turnos:reserva_datos"
            )
            return redirect(destino, slug=psicologo.slug)
        fecha = form.cleaned_data.get("fecha")
    else:
        try:
            fecha = date.fromisoformat(request.GET.get("fecha", ""))
        except ValueError:
            fecha = None
        form = None

    if fecha not in disponibilidad:
        # Default: first day with free slots (or today when there are none).
        fecha = next((dia for dia, libres in disponibilidad.items() if libres), desde)
    if form is None:
        modalidad = request.GET.get("modalidad", "")
        form = ReservaDiaHoraForm(
            psicologo=psicologo,
            initial={"fecha": fecha, "modalidad": modalidad},
        )

    return render(
        request,
        "turnos/agenda_publica.html",
        {
            "psicologo": psicologo,
            "form": form,
            "dias": [
                {"fecha": dia, "libres": len(libres)}
                for dia, libres in disponibilidad.items()
            ],
            "fecha_seleccionada": fecha,
            "horarios": disponibilidad[fecha],
            "modalidades": [etiqueta for _, etiqueta in Turno.MODALIDAD_CHOICES],
            "hay_disponibilidad": any(disponibilidad.values()),
            "paso": 1,
        },
    )


def reserva_datos(request, slug):
    """Capture name, surname, email and phone as the second public step.

    No password and no login: what happens with an email that already has a
    patient account is decided when confirming (verification by email).
    """
    psicologo = _psicologo_publico(slug)
    reserva = _reserva_en_sesion(request, psicologo)
    if not reserva:
        return redirect("turnos:agenda_publica", slug=psicologo.slug)
    if _paciente_logueado(request) is not None:
        # Logged-in patients book with their own account: no data to enter.
        return redirect("turnos:reserva_confirmar", slug=psicologo.slug)

    if request.method == "POST":
        form = DatosPacienteForm(request.POST, psicologo=psicologo)
        if form.is_valid():
            datos = form.cleaned_data
            reserva["paciente"] = {
                "email": datos["email"],
                "nombre": datos["nombre"],
                "apellido": datos["apellido"],
                "telefono": datos.get("telefono", ""),
            }
            request.session[RESERVA_PUBLICA_SESSION_KEY] = reserva
            return redirect("turnos:reserva_confirmar", slug=psicologo.slug)
    else:
        form = DatosPacienteForm(psicologo=psicologo, initial=reserva.get("paciente"))

    return render(
        request,
        "turnos/reserva_datos.html",
        {
            "form": form,
            "psicologo": psicologo,
            "paso": 2,
        },
    )


def _retenciones_de_la_sesion(request):
    """Ids of the holds this browser session created that still wait confirmation.

    Confirmed or expired ones no longer count against the session limit.
    """
    ids = [
        pk for pk in request.session.get(RETENCIONES_SESSION_KEY, [])
        if isinstance(pk, int)
    ]
    if not ids:
        return []
    return list(retenciones_vigentes().filter(pk__in=ids).values_list("pk", flat=True))


def _ip_cliente(request):
    """Per-IP booking-limit key of the client, or ``None`` if unknown.

    ``REMOTE_ADDR`` by default. Behind a trusted reverse proxy set
    ``settings.RESERVA_IP_HEADER`` (e.g. ``"HTTP_X_FORWARDED_FOR"``) and
    ``settings.RESERVA_IP_PROXIES_CONFIABLES``: the address at that position
    from the end of the header is used (1 = the last one, appended by the
    proxy; the earlier ones are client-controlled). If the header is missing
    or that entry is not a valid IP, ``REMOTE_ADDR`` is used; if neither is
    valid, ``None``. The key is the IPv4 or the IPv6 /64 network
    (``clave_ip_reserva``).
    """
    cabecera = getattr(settings, "RESERVA_IP_HEADER", None)
    if cabecera:
        posicion = max(1, int(getattr(settings, "RESERVA_IP_PROXIES_CONFIABLES", 1)))
        entradas = request.META.get(cabecera, "").split(",")
        if len(entradas) >= posicion:
            clave = clave_ip_reserva(entradas[-posicion])
            if clave is not None:
                return clave
    return clave_ip_reserva(request.META.get("REMOTE_ADDR", ""))


def _render_reserva_confirmada(request, psicologo, turno, paciente_nuevo):
    request.session.pop(RESERVA_PUBLICA_SESSION_KEY, None)
    pendiente_pago = turno.estado == Turno.ESTADO_PENDIENTE_PAGO
    if pendiente_pago:
        anotar_pago_en_proceso(turno)
    return render(
        request,
        "turnos/reserva_confirmada.html",
        {
            "turno": turno,
            "psicologo": psicologo,
            "paciente_nuevo": paciente_nuevo,
            "pendiente_pago": pendiente_pago,
            # Link firmado: sirve aunque la sesión se cierre antes de pagar.
            "url_pagar": url_pagar(turno, con_token=True) if pendiente_pago else "",
            "paso": 3,
        },
    )


def _reservar_anonimo(request, psicologo, reserva, datos_turno):
    """POST of the last step without login: hold + verify by email.

    Every email (new, a patient's, any other account) gets the same
    response: the "check your email" page with the masked address. Which
    email is sent is decided by the service's result and never shown.
    """
    vigentes = _retenciones_de_la_sesion(request)
    if len(vigentes) >= MAX_RETENCIONES_POR_SESION:
        messages.error(request, MENSAJE_LIMITE_RETENCIONES)
        return redirect("turnos:reserva_confirmar", slug=psicologo.slug)
    # Only the fields the public form asks; anything else is ignored.
    datos_paciente = {
        campo: str(reserva["paciente"].get(campo) or "")
        for campo in ("email", "nombre", "apellido", "telefono")
    }
    if not all(datos_paciente[campo].strip() for campo in ("email", "nombre", "apellido")):
        # Incomplete data in the session: ask for it again.
        reserva.pop("paciente", None)
        request.session[RESERVA_PUBLICA_SESSION_KEY] = reserva
        return redirect("turnos:reserva_datos", slug=psicologo.slug)
    try:
        turno, tipo = reservar_turno_publico(
            psicologo,
            datos_turno,
            datos_paciente,
            ip=_ip_cliente(request),
            versiones_legales=versiones_vigentes(),
        )
    except ReservaLimitada as exc:
        messages.error(request, str(exc))
        return redirect("turnos:reserva_confirmar", slug=psicologo.slug)
    except (TurnoEnElPasado, TurnoNoDisponible) as exc:
        messages.error(request, str(exc))
        return redirect("turnos:agenda_publica", slug=psicologo.slug)

    avisar_verificacion_reserva(turno, tipo)
    request.session[RETENCIONES_SESSION_KEY] = [*vigentes, turno.pk]
    request.session.pop(RESERVA_PUBLICA_SESSION_KEY, None)
    return render(
        request,
        "turnos/reserva_revisa_tu_mail.html",
        {
            "psicologo": psicologo,
            "email_enmascarado": enmascarar_email(turno.reserva_email),
            "minutos": int(RETENCION_VERIFICACION.total_seconds() // 60),
            "paso": 3,
        },
    )


def reserva_confirmar(request, slug):
    """Confirm and atomically create the public appointment.

    A logged-in patient books directly with their account. Without login,
    see ``services.reservar_turno_publico``: any email holds the slot until
    it is confirmed from the emailed link.
    """
    psicologo = _psicologo_publico(slug)
    reserva = _reserva_en_sesion(request, psicologo)
    if not reserva:
        return redirect("turnos:agenda_publica", slug=psicologo.slug)
    paciente_logueado = _paciente_logueado(request)
    if paciente_logueado is None and not reserva.get("paciente"):
        return redirect("turnos:reserva_datos", slug=psicologo.slug)

    try:
        fecha = date.fromisoformat(reserva["fecha"])
        hora = time.fromisoformat(reserva["hora"])
        modalidad = dict(Turno.MODALIDAD_CHOICES)[reserva["modalidad"]]
    except (KeyError, TypeError, ValueError):
        request.session.pop(RESERVA_PUBLICA_SESSION_KEY, None)
        return redirect("turnos:agenda_publica", slug=psicologo.slug)

    # Sin sesión, la reserva puede crear la cuenta: casilla obligatoria de
    # aceptación de los términos y la privacidad (no hace falta con cuenta).
    legal_form = AceptarLegalForm(
        request.POST if request.method == "POST" and paciente_logueado is None else None
    )
    status = 200
    datos_turno = {
        "fecha": fecha,
        "hora": hora,
        "modalidad": reserva["modalidad"],
        "estado": Turno.ESTADO_PENDIENTE,
        "precio": psicologo.precio_turno,
    }
    if request.method == "POST" and paciente_logueado is None:
        if legal_form.is_valid():
            return _reservar_anonimo(request, psicologo, reserva, datos_turno)
        status = 400
    elif request.method == "POST":
        try:
            turno = guardar_turno_con_paciente(
                psicologo,
                datos_turno,
                paciente=paciente_logueado,
                validar_horario=True,
                reserva_online=True,
            )
        except (
            LimitePacientesAlcanzado,
            PacienteEmailAmbiguo,
            TurnoEnElPasado,
            TurnoNoDisponible,
        ) as exc:
            messages.error(request, str(exc))
            return redirect("turnos:agenda_publica", slug=psicologo.slug)

        if turno.estado != Turno.ESTADO_PENDIENTE_PAGO:
            # With a payment pending, nobody is notified until it is approved.
            avisar_reserva_publica(turno)
        return _render_reserva_confirmada(request, psicologo, turno, paciente_nuevo=False)

    if paciente_logueado is not None:
        datos_paciente = {
            "email": paciente_logueado.email,
            "nombre": paciente_logueado.first_name,
            "apellido": paciente_logueado.last_name,
        }
    else:
        datos_paciente = reserva["paciente"]

    return render(
        request,
        "turnos/reserva_confirmar.html",
        {
            "psicologo": psicologo,
            "fecha": fecha,
            "hora": hora,
            "modalidad": modalidad,
            "datos_paciente": datos_paciente,
            "usa_cuenta_propia": paciente_logueado is not None,
            "precio": psicologo.precio_turno,
            "legal_form": legal_form,
            "paso": 3,
        },
        status=status,
    )


def verificar_reserva(request, id_turno, token):
    """Confirm, without login, a hold of a public booking.

    Confirming a hold of an email without account creates it (without
    password): its booking email carries the link to create the password.

    GET only shows the booking and a button; the change happens on POST, so
    mail-client link prefetchers cannot confirm by themselves. Expired holds
    or slots no longer free show a message with the link to the agenda.
    """
    try:
        turno, psicologo_id, fecha_hora = validar_token_verificacion(token, id_turno)
        if request.method == "POST" and turno is not None:
            resultado, turno_final = confirmar_retencion(turno, fecha_hora)
        else:
            resultado = estado_verificacion(turno)
            turno_final = turno
    except VerificacionInvalida as exc:
        return render(
            request,
            "turnos/verificar_reserva.html",
            {
                "error": str(exc),
                "url_agenda": _url_agenda_por_id(exc.psicologo_id),
            },
            status=400,
        )

    if resultado in (VERIFICACION_CONFIRMADA, VERIFICACION_CONFIRMADA_CUENTA_NUEVA):
        avisar_reserva_publica(
            turno_final,
            cuenta_nueva=resultado == VERIFICACION_CONFIRMADA_CUENTA_NUEVA,
        )
    elif resultado == VERIFICACION_PENDIENTE_PAGO_CUENTA_NUEVA:
        # Only the password link: nothing is booked until the payment.
        avisar_cuenta_creada(turno_final)
    pendiente_pago = resultado in VERIFICACIONES_PENDIENTE_PAGO
    if pendiente_pago:
        anotar_pago_en_proceso(turno_final)
    return render(
        request,
        "turnos/verificar_reserva.html",
        {
            # Expired or no longer usable by that account: generic message
            # only, without the booking's details.
            "turno": (
                turno_final
                if resultado not in (VERIFICACION_VENCIDA, VERIFICACION_EMAIL_NO_UTILIZABLE)
                else None
            ),
            "resultado": resultado,
            "pendiente": resultado == VERIFICACION_PENDIENTE,
            "pendiente_pago": pendiente_pago,
            # Quien reservó sin cuenta todavía no puede loguearse: el botón
            # de pago lleva el link firmado.
            "url_pagar": url_pagar(turno_final, con_token=True) if pendiente_pago else "",
            "exito": resultado in VERIFICACIONES_EXITOSAS,
            "mensaje": MENSAJES_VERIFICACION.get(resultado, ""),
            # Sin cupo: elegir otro horario no cambia nada.
            "url_agenda": (
                "" if resultado == VERIFICACION_SIN_CUPO else _url_agenda_por_id(psicologo_id)
            ),
            "minutos": int(RETENCION_VERIFICACION.total_seconds() // 60),
        },
    )


def _url_agenda_por_id(psicologo_id):
    """Relative URL of the public agenda of an active psychologist, or ``""``."""
    if not psicologo_id:
        return ""
    slug = (
        Psicologo.objects.filter(pk=psicologo_id, is_active=True)
        .values_list("slug", flat=True)
        .first()
    )
    return reverse("turnos:agenda_publica", args=[slug]) if slug else ""


MENSAJE_RESPUESTA_PAGADO = "Tu pago ya se acreditó y tu turno está confirmado. Te esperamos."

MENSAJES_RESPUESTA = {
    RESPUESTA_CONFIRMADO: "¡Listo! Confirmaste tu asistencia. Te esperamos.",
    RESPUESTA_YA_CONFIRMADO: "Tu asistencia ya estaba confirmada. Te esperamos.",
    RESPUESTA_CANCELADO: "Cancelaste el turno. Le avisamos al profesional y el horario quedó libre.",
    RESPUESTA_YA_CANCELADO: "Este turno ya está cancelado.",
    RESPUESTA_VENCIDO: "Este turno ya pasó: el link no se puede usar.",
    RESPUESTA_NO_APLICA: "Este turno ya fue cerrado por el profesional: el link no se puede usar.",
    RESPUESTA_REQUIERE_PAGO: "Para confirmar este turno tenés que pagarlo.",
}


def _pagar_para_confirmar(request, turno, fecha_hora):
    """Payment page of a "cobrar para confirmar" appointment (its "confirm" link).

    The signed link is enough (no login). GET shows the professional, date,
    time, modality and the amount, the policy and the "Pagar $X con Mercado
    Pago" button, plus "No puedo ir" (the cancel link). POST (policy
    accepted) creates or reuses the "pendiente" ``Pago``
    (``preparar_pago_para_confirmar``, re-checking the signed date/time
    under the locks) and goes to Mercado Pago (``iniciar_pago``). Errors
    are shown on the page (200), never a 500. An appointment already
    confirmed, cancelled or past shows that instead.
    """
    resultado = estado_respuesta_posible(turno, ACCION_CONFIRMAR)
    if resultado != RESPUESTA_REQUIERE_PAGO:
        mensaje = MENSAJES_RESPUESTA.get(resultado, "")
        if resultado == RESPUESTA_YA_CONFIRMADO and estado_cobro_turno(turno) == Pago.ESTADO_APROBADO:
            mensaje = MENSAJE_RESPUESTA_PAGADO
        return render(
            request,
            "turnos/responder_turno.html",
            {"turno": turno, "resultado": resultado, "mensaje": mensaje},
        )

    error = ""
    form = AceptarPoliticaForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            pago = preparar_pago_para_confirmar(turno, fecha_hora)
        except CobroParaConfirmarNoDisponible as exc:
            error = str(exc)
        else:
            respuesta, error = iniciar_pago_y_redirigir(pago)
            if respuesta is not None:
                return respuesta
        turno.refresh_from_db()
    datos = datos_pago_para_confirmar(turno)
    return render(
        request,
        "turnos/responder_turno.html",
        {
            "turno": turno,
            "pagar_para_confirmar": True,
            "form": form,
            "politica": politica_de_cancelacion(turno.psicologo),
            "error_pago": error,
            "url_cancelar": reverse(
                "turnos:responder_turno",
                args=[turno.pk, generar_token_accion(turno, ACCION_CANCELAR)],
            ),
            **datos,
        },
    )


def responder_turno(request, id_turno, token):
    """Let a patient confirm or cancel from the reminder email, without login.

    GET only shows what will happen with a button; the change happens on
    POST, so mail-client link prefetchers cannot confirm or cancel by
    themselves. Answers are idempotent.
    """
    try:
        turno, accion, fecha_hora = validar_token_accion(token, id_turno)
        if accion == ACCION_CONFIRMAR and turno.cobro_para_confirmar:
            # "Cobrar para confirmar": the confirm link is the payment page.
            return _pagar_para_confirmar(request, turno, fecha_hora)
        if request.method == "POST":
            # Re-checks the signed date/time under the row lock.
            resultado, turno = responder_reconfirmacion(turno, accion, fecha_hora)
    except TokenAccionInvalido as exc:
        return render(
            request,
            "turnos/responder_turno.html",
            {"error": str(exc)},
            status=400,
        )

    if request.method == "POST":
        if resultado == RESPUESTA_CANCELADO:
            avisar_cancelacion_paciente(turno)
        return render(
            request,
            "turnos/responder_turno.html",
            {
                "turno": turno,
                "resultado": resultado,
                "mensaje": MENSAJES_RESPUESTA[resultado],
            },
        )

    resultado = estado_respuesta_posible(turno, accion)
    return render(
        request,
        "turnos/responder_turno.html",
        {
            "turno": turno,
            "accion": accion,
            "es_confirmar": accion == ACCION_CONFIRMAR,
            "resultado": resultado,
            "mensaje": MENSAJES_RESPUESTA.get(resultado, ""),
        },
    )


@login_required
@require_POST
def cambiar_estado_turno(request, id_turno):
    """Change the status of an appointment owned by the psychologist."""
    if not hasattr(request.user, "psicologo"):
        return HttpResponseForbidden("No tenés permisos para administrar turnos.")

    turno = get_object_or_404(
        turnos_reales(), idTurno=id_turno, psicologo=request.user.psicologo
    )
    nuevo_estado = request.POST.get("estado", "").strip()
    estados_validos = set(Turno.ESTADOS_TURNO)

    if nuevo_estado not in estados_validos:
        messages.error(request, "El estado seleccionado no es válido.")
        return _safe_redirect_back(request)

    try:
        turno = actualizar_estado_turno(turno, nuevo_estado)
    except TurnoNoDisponible as exc:
        messages.error(request, str(exc))
        return _safe_redirect_back(request)
    if nuevo_estado == Turno.ESTADO_CANCELADO:
        # Only if it was a future pending/confirmed one (checked there).
        avisar_cancelacion_por_profesional([turno])
    etiqueta = ESTADO_LABELS.get(nuevo_estado, nuevo_estado)
    messages.success(
        request,
        f"Estado del turno de {turno.paciente} actualizado a '{etiqueta}'.",
    )
    return _safe_redirect_back(request)


MENSAJE_TURNO_CON_PAGOS = (
    "Este turno tiene pagos registrados: cancelalo en lugar de eliminarlo."
)


@login_required
@require_POST
def eliminar_turno(request, id_turno):
    """Delete an appointment owned by the authenticated psychologist."""
    if not hasattr(request.user, "psicologo"):
        return HttpResponseForbidden("No tenés permisos para administrar turnos.")

    turno = get_object_or_404(
        turnos_reales(), idTurno=id_turno, psicologo=request.user.psicologo
    )
    paciente_nombre = str(turno.paciente)
    fecha_str = f"{turno.fecha:%d/%m/%Y} {turno.hora:%H:%M}"
    # Payments are PROTECT: an appointment with payments is kept (audit).
    if turno.pagos.exists():
        messages.error(request, MENSAJE_TURNO_CON_PAGOS)
        return _safe_redirect_back(request)
    try:
        turno.delete()
    except ProtectedError:
        # A payment was created between the check and the delete.
        messages.error(request, MENSAJE_TURNO_CON_PAGOS)
        return _safe_redirect_back(request)
    # Deleting a future active appointment cancels it for the patient: the
    # in-memory row still has its data for the email.
    avisar_cancelacion_por_profesional([turno])
    messages.success(
        request,
        f"Se eliminó el turno de {paciente_nombre} ({fecha_str}).",
    )
    return _safe_redirect_back(request)


# Tope de turnos por acción masiva: acota la consulta y el trabajo por pedido.
MAX_TURNOS_ELEGIDOS = 200
MENSAJE_DEMASIADOS_TURNOS = (
    f"Elegiste demasiados turnos: podés cambiar o borrar hasta "
    f"{MAX_TURNOS_ELEGIDOS} por vez. Filtrá la tabla y probá de nuevo."
)


class DemasiadosTurnosElegidos(Exception):
    """More ids than ``MAX_TURNOS_ELEGIDOS`` in a bulk action."""


def _turnos_elegidos(request):
    """Own appointments ticked in the "Todos los turnos" table.

    Ids of other psychologists, that no longer exist or that are not plain
    ASCII digits ("²" passes ``isdigit``) are ignored. Raises
    ``DemasiadosTurnosElegidos`` if more than ``MAX_TURNOS_ELEGIDOS`` were sent.
    """
    valores = request.POST.getlist("turnos")
    if len(valores) > MAX_TURNOS_ELEGIDOS:
        raise DemasiadosTurnosElegidos
    ids = {valor for valor in valores if valor.isascii() and valor.isdigit()}
    return list(
        turnos_reales()
        .filter(psicologo=request.user.psicologo, idTurno__in=ids)
        .select_related("paciente", "psicologo")
        .order_by("fecha", "hora")
    )


def _avisar_cancelaciones_por_paciente(turnos):
    """One cancellation email per patient, with all of their dates."""
    por_paciente = {}
    for turno in turnos:
        por_paciente.setdefault(turno.paciente_id, []).append(turno)
    for turnos_paciente in por_paciente.values():
        avisar_cancelacion_por_profesional(turnos_paciente)


def _cantidad_turnos(cantidad):
    return "1 turno" if cantidad == 1 else f"{cantidad} turnos"


@login_required
@require_POST
def cambiar_estado_turnos_seleccionados(request):
    """Change the status of several appointments of the psychologist at once."""
    if not hasattr(request.user, "psicologo"):
        return HttpResponseForbidden("No tenés permisos para administrar turnos.")

    nuevo_estado = request.POST.get("estado", "").strip()
    if nuevo_estado not in set(Turno.ESTADOS_TURNO):
        messages.error(request, "Elegí a qué estado querés pasar los turnos.")
        return _safe_redirect_back(request)
    try:
        turnos = _turnos_elegidos(request)
    except DemasiadosTurnosElegidos:
        messages.error(request, MENSAJE_DEMASIADOS_TURNOS)
        return _safe_redirect_back(request)
    if not turnos:
        messages.error(request, "No elegiste ningún turno.")
        return _safe_redirect_back(request)

    # Same rules as ``cambiar_estado_turno`` (one ``actualizar_estado_turno``
    # per appointment). Rejections are grouped by their message: an overlap
    # and a patient whose account is no longer active (``PacienteNoDisponible``)
    # are different reasons.
    cambiados, rechazos = [], {}
    for turno in turnos:
        try:
            cambiados.append(actualizar_estado_turno(turno, nuevo_estado))
        except TurnoNoDisponible as exc:
            rechazos[str(exc)] = rechazos.get(str(exc), 0) + 1
        except Turno.DoesNotExist:
            # Borrado entre la lectura y el lock (p. ej. otra pestaña).
            continue
    if nuevo_estado == Turno.ESTADO_CANCELADO:
        _avisar_cancelaciones_por_paciente(cambiados)

    etiqueta = ESTADO_LABELS.get(nuevo_estado, nuevo_estado)
    if cambiados:
        verbo = "quedó" if len(cambiados) == 1 else "quedaron"
        messages.success(
            request,
            f"Listo: {_cantidad_turnos(len(cambiados))} {verbo} como '{etiqueta}'.",
        )
    for motivo, cantidad in rechazos.items():
        no_se = "no se pudo cambiar" if cantidad == 1 else "no se pudieron cambiar"
        messages.error(request, f"{_cantidad_turnos(cantidad)} {no_se}. {motivo}")
    return _safe_redirect_back(request)


@login_required
@require_POST
def eliminar_turnos_seleccionados(request):
    """Delete several appointments of the psychologist at once.

    The ones with payments are kept (same rule as ``eliminar_turno``) and the
    psychologist is told how many were left and why.
    """
    if not hasattr(request.user, "psicologo"):
        return HttpResponseForbidden("No tenés permisos para administrar turnos.")

    try:
        turnos = _turnos_elegidos(request)
    except DemasiadosTurnosElegidos:
        messages.error(request, MENSAJE_DEMASIADOS_TURNOS)
        return _safe_redirect_back(request)
    if not turnos:
        messages.error(request, "No elegiste ningún turno para borrar.")
        return _safe_redirect_back(request)

    borrados, con_pagos = [], 0
    for turno in turnos:
        if turno.pagos.exists():
            con_pagos += 1
            continue
        try:
            with transaction.atomic():
                turno.delete()
        except ProtectedError:
            # Se registró un pago entre el control y el borrado.
            con_pagos += 1
            continue
        borrados.append(turno)

    if borrados:
        _avisar_cancelaciones_por_paciente(borrados)
        if len(borrados) == 1:
            messages.success(request, "Se borró 1 turno.")
        else:
            messages.success(request, f"Se borraron {len(borrados)} turnos.")
    if con_pagos:
        if con_pagos == 1:
            texto = "1 turno no se borró porque tiene pagos registrados"
        else:
            texto = f"{con_pagos} turnos no se borraron porque tienen pagos registrados"
        messages.error(request, f"{texto}: cancelalos en lugar de borrarlos.")
    return _safe_redirect_back(request)


# --- El paciente cancela o cambia su turno desde "Mis turnos" ---


def _turno_propio_del_paciente(request, id_turno, incluir_pendiente_pago=False):
    """Return ``(paciente, turno, None)`` or ``(None, None, response)``.

    Only patients use these views (403 otherwise); an appointment of another
    patient (or a hold) is a 404, so its existence is not revealed.
    ``incluir_pendiente_pago``: also their bookings waiting for the payment
    (only cancelling applies to them).
    """
    paciente = _paciente_logueado(request)
    if paciente is None:
        return None, None, HttpResponseForbidden("Esta sección es solo para pacientes.")
    turnos = turnos_reales()
    if incluir_pendiente_pago:
        turnos = turnos | Turno.objects.filter(estado=Turno.ESTADO_PENDIENTE_PAGO)
    turno = get_object_or_404(
        turnos.select_related("psicologo", "serie"),
        idTurno=id_turno,
        paciente=paciente,
    )
    return paciente, turno, None


def _no_se_puede_cambiar(request, turno):
    """Redirect to "Mis turnos" with the reason if the patient cannot change it."""
    motivo = motivo_cambio_no_permitido(turno)
    if motivo is None:
        return None
    messages.error(request, motivo)
    return redirect("turnos:agenda")


@login_required
def cancelar_turno_paciente_vista(request, id_turno):
    """Patient cancels one of their appointments (GET confirms, POST applies).

    Only before ``Psicologo.horas_limite_cambios`` hours (re-checked by the
    service under the lock). One session of a series: only that one.
    """
    paciente, turno, denegado = _turno_propio_del_paciente(
        request, id_turno, incluir_pendiente_pago=True
    )
    if denegado:
        return denegado
    if turno.estado == Turno.ESTADO_PENDIENTE_PAGO:
        return _cancelar_pendiente_pago(request, paciente, turno)
    respuesta = _no_se_puede_cambiar(request, turno)
    if respuesta is not None:
        return respuesta

    if request.method == "POST":
        try:
            turno = cancelar_turno_paciente(turno, paciente)
        except Turno.DoesNotExist as exc:
            raise Http404("El turno ya no existe.") from exc
        except CambioNoPermitido as exc:
            messages.error(request, str(exc))
            return redirect("turnos:agenda")
        avisar_cancelacion_desde_mis_turnos(turno)
        messages.success(
            request,
            f"Cancelaste tu turno del {turno.fecha:%d/%m/%Y} a las {turno.hora:%H:%M}. "
            "Le avisamos a tu profesional.",
        )
        return redirect("turnos:agenda")

    return render(
        request,
        "turnos/paciente_cancelar_turno.html",
        {"turno": turno, "psicologo": turno.psicologo},
    )


def _cancelar_pendiente_pago(request, paciente, turno):
    """Patient cancels a booking still waiting for the payment.

    It never was an appointment for the professional: nobody is emailed.
    """
    if request.method == "POST":
        try:
            turno = cancelar_pendiente_pago_paciente(turno, paciente)
        except Turno.DoesNotExist as exc:
            raise Http404("El turno ya no existe.") from exc
        except CambioNoPermitido as exc:
            messages.error(request, str(exc))
            return redirect("turnos:agenda")
        messages.success(
            request,
            f"Cancelaste la reserva del {turno.fecha:%d/%m/%Y} a las {turno.hora:%H:%M}: "
            "el horario quedó libre.",
        )
        return redirect("turnos:agenda")

    return render(
        request,
        "turnos/paciente_cancelar_turno.html",
        {"turno": turno, "psicologo": turno.psicologo, "pendiente_pago": True},
    )


@login_required
def reprogramar_turno_paciente_vista(request, id_turno):
    """Patient moves one of their appointments to another free slot.

    Same picker as the public agenda (days of the window with free slots of
    the same psychologist and duration, excluding the appointment itself);
    the modality can change too. GET never changes anything; the POST is
    re-validated by the service under the psychologist's lock.
    """
    paciente, turno, denegado = _turno_propio_del_paciente(request, id_turno)
    if denegado:
        return denegado
    # Also requires an active psychologist (cancelling does not).
    motivo = motivo_reprogramacion_no_permitida(turno)
    if motivo is not None:
        messages.error(request, motivo)
        return redirect("turnos:agenda")

    disponibilidad = horarios_para_reprogramar(turno)
    if request.method == "POST":
        form = ReprogramarTurnoForm(
            request.POST, turno=turno, disponibilidad=disponibilidad
        )
        if form.is_valid():
            datos = form.cleaned_data
            try:
                turno = reprogramar_turno_paciente(
                    turno, paciente, datos["fecha"], datos["hora"], datos["modalidad"]
                )
            except Turno.DoesNotExist as exc:
                raise Http404("El turno ya no existe.") from exc
            except CambioNoPermitido as exc:
                messages.error(request, str(exc))
                return redirect("turnos:agenda")
            except TurnoNoDisponible as exc:
                form.add_error(None, str(exc))
                disponibilidad = horarios_para_reprogramar(turno)
            else:
                avisar_reprogramacion_paciente(turno)
                messages.success(
                    request,
                    f"Listo: tu turno pasó al {turno.fecha:%d/%m/%Y} a las "
                    f"{turno.hora:%H:%M}. Le avisamos a tu profesional.",
                )
                return redirect("turnos:agenda")
        fecha = form.cleaned_data.get("fecha") if hasattr(form, "cleaned_data") else None
    else:
        form = ReprogramarTurnoForm(turno=turno, disponibilidad=disponibilidad)
        try:
            fecha = date.fromisoformat(request.GET.get("fecha", ""))
        except ValueError:
            fecha = None

    if fecha not in disponibilidad:
        fecha = next(
            (dia for dia, libres in disponibilidad.items() if libres),
            next(iter(disponibilidad), None),
        )
    return render(
        request,
        "turnos/paciente_reprogramar_turno.html",
        {
            "turno": turno,
            "psicologo": turno.psicologo,
            "form": form,
            "dias": [
                {"fecha": dia, "libres": len(libres)}
                for dia, libres in disponibilidad.items()
            ],
            "fecha_seleccionada": fecha,
            "horarios": disponibilidad.get(fecha, []),
            "hay_disponibilidad": any(disponibilidad.values()),
        },
    )


# --- Análisis (solo psicólogos, cada uno su propia agenda) ---

MENSAJE_SIN_PERMISO_ANALISIS = "No tenés permisos para ver el análisis de una agenda."


@login_required
@require_GET
def analisis_vista(request):
    """Income and statistics of the psychologist's own agenda for a period."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_ANALISIS)
    if denegado:
        return denegado

    periodo = analisis.resolver_periodo(request.GET)
    if periodo["error"]:
        messages.error(request, periodo["error"])
    desde, hasta = periodo["desde"], periodo["hasta"]
    parametros = {"periodo": periodo["periodo"]}
    if periodo["periodo"] == analisis.PERIODO_RANGO:
        parametros.update(desde=desde.isoformat(), hasta=hasta.isoformat())
    return render(
        request,
        "turnos/analisis.html",
        {
            "psicologo": psicologo,
            "periodo": periodo,
            "periodos": analisis.PERIODOS,
            "max_dias": analisis.MAX_DIAS_RANGO,
            "url_exportar": f"{reverse('turnos:analisis_exportar')}?{urlencode(parametros)}",
            "a": analisis.analisis_del_periodo(psicologo, desde, hasta),
            "seccion": "analisis",
        },
    )


@login_required
@require_GET
def analisis_exportar(request):
    """CSV of the done appointments of the same period as the page."""
    psicologo, denegado = _psicologo_o_403(request, MENSAJE_SIN_PERMISO_ANALISIS)
    if denegado:
        return denegado

    periodo = analisis.resolver_periodo(request.GET)
    desde, hasta = periodo["desde"], periodo["hasta"]
    respuesta = HttpResponse(
        analisis.csv_turnos_atendidos(psicologo, desde, hasta).encode("utf-8"),
        content_type="text/csv; charset=utf-8",
    )
    respuesta["Content-Disposition"] = (
        f'attachment; filename="{analisis.nombre_archivo_csv(desde, hasta)}"'
    )
    return respuesta
