"""Panel del administrador del sitio. Vistas finas: ver ``services``."""

from django.core.paginator import Paginator
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from planes.services import estado_admin

from . import services
from .decorators import admin_requerido
from .forms import BuscarProfesionalForm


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
