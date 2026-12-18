"""Consultas del panel del administrador.

Privacidad: el panel muestra solo profesionales (``Psicologo``). De sus
pacientes y turnos solo se calculan conteos; nunca se cargan sus datos.
"""

from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404

from planes.services import con_datos_de_plan
from turnos.models import Psicologo, Turno

PROFESIONALES_POR_PAGINA = 50


def _conteo(queryset, campo):
    """Correlated subquery with how many rows of ``queryset`` each professional has."""
    subconsulta = (
        queryset.filter(**{campo: OuterRef("pk")})
        .order_by()
        .values(campo)
        .annotate(cantidad=Count("pk"))
        .values("cantidad")
    )
    return Coalesce(Subquery(subconsulta, output_field=IntegerField()), 0)


def profesionales(busqueda=""):
    """Professionals for the list, newest first, with counts and plan data.

    ``busqueda``: every word must appear in the name, surname or email.
    Each row has ``cantidad_turnos`` and ``cantidad_pacientes`` (roster,
    ``Psicologo.pacientes``) as subqueries, and what ``estado_admin``
    needs preloaded (``con_datos_de_plan``): a page costs the same queries
    whatever its size.
    """
    qs = Psicologo.objects.annotate(
        cantidad_turnos=_conteo(Turno.objects.all(), "psicologo_id"),
        cantidad_pacientes=_conteo(Psicologo.pacientes.through.objects.all(), "psicologo_id"),
    )
    for palabra in busqueda.split():
        qs = qs.filter(
            Q(first_name__icontains=palabra)
            | Q(last_name__icontains=palabra)
            | Q(email__icontains=palabra)
        )
    return con_datos_de_plan(qs.order_by("-date_joined", "-pk"))


def profesional(pk):
    """The professional ``pk`` with the same counts and plan data as the list (404 if none)."""
    return get_object_or_404(profesionales(), pk=pk)
