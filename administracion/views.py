"""Panel del administrador del sitio. Vistas finas: ver ``services`` y ``planes.admin_acciones``."""

from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from planes import admin_acciones
from planes.models import AjustePlan, Suscripcion
from planes.services import estado_admin
from turnos.models import Psicologo

from . import services
from .decorators import admin_requerido
from .forms import (
    BuscarProfesionalForm,
    DarProForm,
    ExtenderPruebaForm,
    FijarComisionForm,
    QuitarBeneficioForm,
    QuitarComisionForm,
)


# admin_requerido afuera: un POST de quien no es admin también da 404 (no 405).
@admin_requerido
@require_GET
def usuarios(request):
    """List of professionals with their plan, fee and counts (no patient data)."""
    form = BuscarProfesionalForm(request.GET)
    busqueda = form.cleaned_data["q"] if form.is_valid() else ""
    pagina = Paginator(
        services.profesionales(busqueda), services.PROFESIONALES_POR_PAGINA
    ).get_page(request.GET.get("pagina"))
    ahora = timezone.now()
    filas = [(psicologo, estado_admin(psicologo, ahora)) for psicologo in pagina]
    parametros = request.GET.copy()
    parametros.pop("pagina", None)
    return render(
        request,
        "administracion/usuarios.html",
        {
            "form": form,
            "busqueda": busqueda,
            "pagina": pagina,
            "filas": filas,
            "parametros": parametros.urlencode(),
        },
    )


@admin_requerido
@require_GET
def profesional(request, pk):
    """One professional: plan, dates, fee, counts, the actions and their history."""
    psicologo = services.profesional(pk)
    ahora = timezone.now()
    try:
        ajuste = psicologo.ajuste_plan
    except AjustePlan.DoesNotExist:
        ajuste = None
    suscripcion = admin_acciones.suscripcion_para_mostrar(psicologo)
    return render(
        request,
        "administracion/profesional.html",
        {
            "psicologo": psicologo,
            "estado": estado_admin(psicologo, ahora),
            "ajuste": ajuste,
            "ahora": ahora,
            "tiene_beneficio_vigente": ajuste is not None
            and any(
                hasta is not None and hasta > ahora
                for hasta in (ajuste.prueba_extendida_hasta, ajuste.pro_regalado_hasta)
            ),
            "suscripcion": suscripcion,
            "suscripcion_vigente": suscripcion is not None
            and suscripcion.estado in Suscripcion.ESTADOS_VIGENTES,
            "historial": admin_acciones.historial(psicologo),
            "extender_form": ExtenderPruebaForm(),
            "dar_pro_form": DarProForm(),
            "quitar_beneficio_form": QuitarBeneficioForm(),
            "comision_form": FijarComisionForm(),
            "quitar_comision_form": QuitarComisionForm(),
        },
    )


def _accion(form_class, ejecutar):
    """POST view: validate ``form_class``, run ``ejecutar(psicologo, datos, admin)``, redirect.

    Errors and results go as ``messages``; always back to the detail page.
    """

    @admin_requerido
    @require_POST
    def vista(request, pk):
        psicologo = get_object_or_404(Psicologo, pk=pk)
        form = form_class(request.POST)
        if form.is_valid():
            try:
                resultado = ejecutar(psicologo, form.cleaned_data, request.user)
            except admin_acciones.AccionNoAplicable as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, resultado.mensaje)
                if resultado.aviso_mp:
                    messages.info(request, resultado.aviso_mp)
        else:
            for errores in form.errors.values():
                for error in errores:
                    messages.error(request, error)
        return redirect("administracion:profesional", pk=psicologo.pk)

    return vista


extender_prueba = _accion(
    ExtenderPruebaForm,
    lambda psicologo, datos, admin: admin_acciones.extender_prueba(psicologo, datos["dias"], admin),
)
dar_pro = _accion(
    DarProForm,
    lambda psicologo, datos, admin: admin_acciones.dar_pro(psicologo, datos["meses"], admin),
)
quitar_beneficio = _accion(
    QuitarBeneficioForm,
    lambda psicologo, datos, admin: admin_acciones.quitar_beneficio(
        psicologo, datos["beneficio"], admin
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
