"""Panel del administrador del sitio. Vistas finas: ver ``services`` y ``planes.admin_acciones``."""

import posixpath
from urllib.parse import unquote, urlencode, urlsplit

from django.contrib import messages
from django.contrib.auth.views import LoginView, LogoutView
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseNotAllowed, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from planes import admin_acciones
from planes.models import AjustePlan, Suscripcion
from planes.services import altas_en_ventana, configuracion_altas, estado_admin, limite_altas_de
from turnos.models import Persona, Psicologo
from usuarios import bajas as bajas_service
from usuarios.models import BajaCuenta

from . import services
from .decorators import admin_requerido, es_admin_panel, panel_habilitado
from .forms import (
    BajaPorEmailForm,
    BuscarProfesionalForm,
    ConfigurarLimiteAltasForm,
    DarDeBajaForm,
    DarProForm,
    EntrarPanelForm,
    ExtenderPruebaForm,
    FijarComisionForm,
    FijarLimiteAltasForm,
    QuitarBeneficioForm,
    QuitarComisionForm,
    QuitarLimiteAltasForm,
    QuitarProManualForm,
)


class EntrarView(LoginView):
    """Login of the panel (``/panel-admin/entrar/``); shares the site's session.

    Only the administrator can log in here (``EntrarPanelForm``). Panel
    disabled (empty ``ADMIN_EMAIL``): 404 to everyone. Anyone else already
    logged in: 404. The administrator already logged in: to
    the list. After logging in, ``next`` only if it is safe and inside the
    panel; otherwise the list.
    """

    template_name = "administracion/entrar.html"
    authentication_form = EntrarPanelForm
    next_page = reverse_lazy("administracion:usuarios")

    def dispatch(self, request, *args, **kwargs):
        if not panel_habilitado():
            raise Http404
        if request.user.is_authenticated:
            if not es_admin_panel(request.user):
                raise Http404
            return redirect("administracion:usuarios")
        return super().dispatch(request, *args, **kwargs)

    def get_redirect_url(self):
        url = super().get_redirect_url()  # "" si no es seguro
        partes = urlsplit(url)
        if partes.scheme or partes.netloc:
            return ""
        # Como lo resuelve el navegador ("/panel-admin/../x" es "/x").
        ruta = posixpath.normpath(unquote(partes.path).replace("\\", "/")) + "/"
        inicio = reverse("administracion:usuarios")
        fuera = (reverse("administracion:entrar"), reverse("administracion:salir"))
        if not ruta.startswith(inicio) or ruta.startswith(fuera):
            return ""
        return url


class SalirView(LogoutView):
    """Logout of the panel: POST only, always back to the panel's login.

    ``next`` is ignored. Panel disabled or anyone else logged in: 404;
    anonymous: to the panel's login.
    """

    next_page = reverse_lazy("administracion:entrar")

    def get_redirect_url(self, request=None):
        return ""  # siempre next_page

    def dispatch(self, request, *args, **kwargs):
        if not panel_habilitado():
            raise Http404
        if not request.user.is_authenticated:
            return redirect("administracion:entrar")
        if not es_admin_panel(request.user):
            raise Http404
        return super().dispatch(request, *args, **kwargs)


# Parámetros de la lista que se conservan al ir a la ficha y volver.
PARAMETROS_LISTA = ("q", "estado", "pagina")


def _volver_a_la_lista(valor):
    """The list URL with its filters, from the ``volver`` parameter of the detail page.

    Only accepts the list's own path plus a query string; of the query
    string only ``q``, ``estado`` and ``pagina`` are kept (re-encoded).
    Anything else: the plain list.
    """
    lista = reverse("administracion:usuarios")
    partes = urlsplit(valor or "")
    if partes.scheme or partes.netloc or partes.path != lista:
        return lista
    consulta = QueryDict(partes.query)
    parametros = [(clave, consulta[clave]) for clave in PARAMETROS_LISTA if consulta.get(clave)]
    return f"{lista}?{urlencode(parametros)}" if parametros else lista


def _sufijo_volver(volver):
    """``?volver=...`` for the detail page URL, only if the list had filters."""
    if volver == reverse("administracion:usuarios"):
        return ""
    return f"?{urlencode({'volver': volver})}"


# admin_requerido afuera: un POST de quien no es admin también da 404 (no 405).
@admin_requerido
@require_GET
def usuarios(request):
    """List of professionals with their plan, fee and counts (no patient data)."""
    form = BuscarProfesionalForm(request.GET)
    form.is_valid()  # un campo inválido se ignora; el otro filtra igual
    busqueda = form.cleaned_data.get("q", "")
    estado_filtro = form.cleaned_data.get("estado", "")
    ahora = timezone.now()
    pagina = Paginator(
        services.profesionales(busqueda, estado_filtro, ahora),
        services.PROFESIONALES_POR_PAGINA,
    ).get_page(request.GET.get("pagina"))
    parametros = request.GET.copy()
    parametros.pop("pagina", None)
    filas = [(psicologo, estado_admin(psicologo, ahora)) for psicologo in pagina]
    paginas = (
        list(pagina.paginator.get_elided_page_range(pagina.number, on_each_side=1, on_ends=1))
        if pagina.paginator.num_pages > 1
        else []
    )
    return render(
        request,
        "administracion/usuarios.html",
        {
            "form": form,
            "busqueda": busqueda,
            "estado_filtro": estado_filtro,
            "etiqueta_filtro": dict(form.fields["estado"].choices).get(estado_filtro, ""),
            "pagina": pagina,
            "paginas": paginas,
            "elipsis": pagina.paginator.ELLIPSIS,
            "filas": filas,
            "sufijo_ficha": _sufijo_volver(_volver_a_la_lista(request.get_full_path())),
            "parametros": parametros.urlencode(),
        },
    )


# Clave del contexto de la ficha de cada formulario de acción.
FORMS_DE_ACCION = {
    "extender_form": ExtenderPruebaForm,
    "dar_pro_form": DarProForm,
    "quitar_pro_manual_form": QuitarProManualForm,
    "quitar_beneficio_form": QuitarBeneficioForm,
    "comision_form": FijarComisionForm,
    "quitar_comision_form": QuitarComisionForm,
    "limite_altas_form": FijarLimiteAltasForm,
    "quitar_limite_altas_form": QuitarLimiteAltasForm,
    "dar_de_baja_form": DarDeBajaForm,
}

# Para el resumen del error en la ficha: título de la acción (el del <h3>),
# id de su <section> y el id del input de cada campo, en el orden del form.
ACCIONES_DE_LA_FICHA = {
    ExtenderPruebaForm: (
        "Extender la prueba gratis",
        "accion-extender",
        {"cantidad": "extender-cantidad", "unidad": "extender-unidad", "confirmar": "extender-confirmar"},
    ),
    DarProForm: (
        "Dar Pro manual",
        "accion-dar-pro",
        {"meses": "dar-pro-meses", "confirmar": "dar-pro-confirmar"},
    ),
    FijarComisionForm: (
        "Fijar una comisión",
        "accion-fijar-comision",
        {"porcentaje": "fijar-comision", "confirmar": "fijar-comision-confirmar"},
    ),
    QuitarProManualForm: (
        "Quitar el Pro manual",
        "accion-quitar-pro-manual",
        {"confirmar": "quitar-pro-manual-confirmar"},
    ),
    QuitarBeneficioForm: (
        "Quitar la prueba extendida",
        "accion-quitar-prueba",
        {"confirmar": "quitar-beneficio-confirmar"},
    ),
    QuitarComisionForm: (
        "Quitar la comisión personalizada",
        "accion-quitar-comision",
        {"confirmar": "quitar-comision-confirmar"},
    ),
    FijarLimiteAltasForm: (
        "Fijar un límite de altas propio",
        "accion-limite-altas",
        {"maximo": "limite-altas-maximo", "confirmar": "limite-altas-confirmar"},
    ),
    QuitarLimiteAltasForm: (
        "Quitar el límite de altas propio",
        "accion-quitar-limite-altas",
        {"confirmar": "quitar-limite-altas-confirmar"},
    ),
    DarDeBajaForm: (
        "Dar de baja la cuenta",
        "accion-dar-de-baja",
        {"confirmar": "dar-de-baja-confirmar"},
    ),
}


def _accion_fallida(form):
    """Title of the failed action and the anchor of its first field with an error.

    The anchor is the id of the input; with only non-field errors, the id
    of the action's section. ``None`` if there is no failed form.
    """
    if form is None:
        return None
    titulo, seccion, ids_de_campos = ACCIONES_DE_LA_FICHA[type(form)]
    con_error = (nombre for nombre in form.fields if nombre in form.errors)
    ancla = next((ids_de_campos[nombre] for nombre in con_error if nombre in ids_de_campos), seccion)
    return {"titulo": titulo, "ancla": ancla}


def _ficha(request, pk, volver, form_fallido=None, status=200):
    """Render the detail page of professional ``pk``.

    ``form_fallido``: an invalid action form (bound) that replaces the
    empty one of its kind, so the page shows what was typed and the
    errors next to each field. ``suscripciones``: all of them, newest
    first, from the prefetch of ``con_datos_de_plan`` (only the fields the
    panel reads).
    """
    psicologo = services.profesional(pk)
    ahora = timezone.now()
    try:
        ajuste = psicologo.ajuste_plan
    except AjustePlan.DoesNotExist:
        ajuste = None
    suscripcion = admin_acciones.suscripcion_para_mostrar(psicologo)
    limite_altas = limite_altas_de(psicologo)
    tiene_pro_manual = (
        ajuste is not None
        and ajuste.pro_regalado_hasta is not None
        and ajuste.pro_regalado_hasta > ahora
    )
    forms = {
        clave: form_fallido if type(form_fallido) is clase else clase()
        for clave, clase in FORMS_DE_ACCION.items()
    }
    return render(
        request,
        "administracion/profesional.html",
        {
            "psicologo": psicologo,
            "estado": estado_admin(psicologo, ahora),
            "volver": volver,
            # Solo la parte de los filtros (los formularios la mandan de vuelta).
            "volver_filtros": "" if volver == reverse("administracion:usuarios") else volver,
            "ajuste": ajuste,
            "ahora": ahora,
            "tiene_pro_manual": tiene_pro_manual,
            "tiene_prueba_extendida": ajuste is not None
            and ajuste.prueba_extendida_hasta is not None
            and ajuste.prueba_extendida_hasta > ahora,
            "suscripcion": suscripcion,
            "suscripcion_vigente": suscripcion is not None
            and suscripcion.estado in Suscripcion.ESTADOS_VIGENTES,
            "suscripciones": list(psicologo.suscripciones.all()),
            "eventos": services.eventos_de_suscripcion(psicologo),
            "historial": admin_acciones.historial(psicologo),
            "limite_altas": limite_altas,
            # Solo una cantidad (sin datos de los pacientes).
            "altas_en_ventana": altas_en_ventana(psicologo, limite_altas, ahora),
            "accion_fallida": _accion_fallida(form_fallido),
            **forms,
        },
        status=status,
    )


@admin_requerido
@require_GET
def profesional(request, pk):
    """One professional: plan, dates, fee, counts, subscriptions, the actions and their history."""
    return _ficha(request, pk, _volver_a_la_lista(request.GET.get("volver")))


def _accion(form_class, ejecutar):
    """POST view: validate ``form_class``, run ``ejecutar(psicologo, datos, admin)``, redirect.

    Invalid form: the detail page again, with status 400, the typed values
    and the errors next to each field (nothing is run). Otherwise results
    and errors of the action (``AccionNoAplicable``) go as ``messages`` and
    it redirects to the detail page (keeping the list's filters if the
    form sends a valid ``volver``).
    """

    @admin_requerido
    @require_POST
    def vista(request, pk):
        psicologo = get_object_or_404(Psicologo, pk=pk)
        volver = _volver_a_la_lista(request.POST.get("volver"))
        form = form_class(request.POST)
        if not form.is_valid():
            return _ficha(request, psicologo.pk, volver, form_fallido=form, status=400)
        try:
            resultado = ejecutar(psicologo, form.cleaned_data, request.user)
        except admin_acciones.AccionNoAplicable as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, resultado.mensaje)
            if resultado.aviso_mp:
                messages.info(request, resultado.aviso_mp)
        return redirect(
            reverse("administracion:profesional", args=[psicologo.pk]) + _sufijo_volver(volver)
        )

    return vista


extender_prueba = _accion(
    ExtenderPruebaForm,
    lambda psicologo, datos, admin: admin_acciones.extender_prueba(
        psicologo, datos["cantidad"], admin, unidad=datos["unidad"]
    ),
)
dar_pro = _accion(
    DarProForm,
    lambda psicologo, datos, admin: admin_acciones.dar_pro(psicologo, datos["meses"], admin),
)
quitar_pro_manual = _accion(
    QuitarProManualForm,
    lambda psicologo, datos, admin: admin_acciones.quitar_pro_manual(psicologo, admin),
)
# Desde el panel solo quita la prueba extendida (el Pro manual tiene la suya).
quitar_beneficio = _accion(
    QuitarBeneficioForm,
    lambda psicologo, datos, admin: admin_acciones.quitar_beneficio(
        psicologo, admin_acciones.QUITAR_PRUEBA, admin
    ),
)
fijar_comision = _accion(
    FijarComisionForm,
    lambda psicologo, datos, admin: admin_acciones.fijar_comision(
        psicologo, datos["porcentaje"], admin
    ),
)
quitar_comision = _accion(
    QuitarComisionForm,
    lambda psicologo, datos, admin: admin_acciones.quitar_comision(psicologo, admin),
)
fijar_limite_altas = _accion(
    FijarLimiteAltasForm,
    lambda psicologo, datos, admin: admin_acciones.fijar_limite_altas(
        psicologo, datos["maximo"], admin
    ),
)
quitar_limite_altas = _accion(
    QuitarLimiteAltasForm,
    lambda psicologo, datos, admin: admin_acciones.quitar_limite_altas(psicologo, admin),
)

# Id del input de cada campo del límite global (para el resumen del error).
CAMPOS_CONFIGURACION = {
    "maximo": "config-altas-maximo",
    "horas": "config-altas-horas",
    "confirmar": "config-altas-confirmar",
}


def _render_configuracion(request, form=None, status=200):
    configuracion = configuracion_altas()
    if form is None:
        form = ConfigurarLimiteAltasForm(
            initial={"maximo": configuracion.max_altas, "horas": configuracion.horas_ventana}
        )
    ancla = None
    if form.is_bound and form.errors:
        ancla = next(
            (CAMPOS_CONFIGURACION[n] for n in form.fields if n in form.errors),
            "config-altas",
        )
    return render(
        request,
        "administracion/configuracion.html",
        {
            "configuracion": configuracion,
            "form": form,
            "ancla_error": ancla,
            "historial": admin_acciones.historial_global(),
        },
        status=status,
    )


@admin_requerido
def configuracion(request):
    """Global settings: the limit of new patients per professional (maximum and window).

    GET shows the current values and the history of changes. POST
    validates (invalid: the page again, status 400, nothing changes), runs
    ``configurar_limite_altas`` and redirects back with a message.
    """
    if request.method == "POST":
        form = ConfigurarLimiteAltasForm(request.POST)
        if not form.is_valid():
            return _render_configuracion(request, form, status=400)
        try:
            resultado = admin_acciones.configurar_limite_altas(
                form.cleaned_data["maximo"], form.cleaned_data["horas"], request.user
            )
        except admin_acciones.AccionNoAplicable as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, resultado.mensaje)
        return redirect("administracion:configuracion")
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])
    return _render_configuracion(request)


# --- Bajas de cuentas (usuarios.bajas, con las mismas reglas que desde la cuenta) ---


def _mensaje_baja_no_permitida(exc):
    return "No se pudo dar de baja la cuenta: " + " ".join(exc.motivos)


@admin_requerido
@require_POST
def dar_de_baja(request, pk):
    """Close the professional ``pk``'s account from their detail page.

    Same rules as from the account (``usuarios.bajas.dar_de_baja``): blocked
    reasons go as an error message. Logs a ``BajaCuenta`` and an ``AccionAdmin``.
    """
    psicologo = get_object_or_404(Psicologo, pk=pk)
    volver = _volver_a_la_lista(request.POST.get("volver"))
    form = DarDeBajaForm(request.POST)
    if not form.is_valid():
        return _ficha(request, psicologo.pk, volver, form_fallido=form, status=400)
    try:
        bajas_service.dar_de_baja(
            psicologo, origen=BajaCuenta.ORIGEN_ADMIN, admin=request.user
        )
    except bajas_service.BajaNoPermitida as exc:
        messages.error(request, _mensaje_baja_no_permitida(exc))
    else:
        messages.success(
            request, "La cuenta quedó dada de baja: sus datos personales se anonimizaron."
        )
    return redirect(
        reverse("administracion:profesional", args=[psicologo.pk]) + _sufijo_volver(volver)
    )


BAJAS_POR_PAGINA = 50


def _render_bajas(request, form=None, status=200):
    return render(
        request,
        "administracion/bajas.html",
        {
            "form": form or BajaPorEmailForm(),
            # Sin datos personales: tipo, origen y fecha.
            "bajas": list(BajaCuenta.objects.order_by("-realizada_en", "-pk")[:BAJAS_POR_PAGINA]),
        },
        status=status,
    )


@admin_requerido
def bajas_de_cuentas(request):
    """Close any account (patient or professional) by email, e.g. a request by mail.

    GET: the form and the latest bajas (no personal data). POST: validate,
    find the account (``email`` case-insensitive) and run
    ``usuarios.bajas.dar_de_baja`` with origin "admin".
    """
    if request.method == "GET":
        return _render_bajas(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    form = BajaPorEmailForm(request.POST)
    if not form.is_valid():
        return _render_bajas(request, form, status=400)
    persona = (
        Persona.objects.filter(email__iexact=form.cleaned_data["email"]).order_by("pk").first()
    )
    if persona is None:
        form.add_error("email", "No hay ninguna cuenta con ese mail.")
        return _render_bajas(request, form, status=400)
    try:
        baja = bajas_service.dar_de_baja(
            persona, origen=BajaCuenta.ORIGEN_ADMIN, admin=request.user
        )
    except bajas_service.BajaNoPermitida as exc:
        messages.error(request, _mensaje_baja_no_permitida(exc))
        return _render_bajas(request, form, status=400)
    messages.success(
        request,
        f"La cuenta ({baja.get_tipo_display().lower()}) quedó dada de baja: sus datos "
        "personales se anonimizaron y se le avisó por mail.",
    )
    return redirect("administracion:bajas")
