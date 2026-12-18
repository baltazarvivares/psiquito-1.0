"""Consultas del panel del administrador.

Privacidad: el panel muestra solo profesionales (``Psicologo``). De sus
pacientes y turnos solo se calculan conteos; nunca se cargan sus datos.
"""

from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone

from planes.models import EventoSuscripcion
from planes.services import con_datos_de_plan, estado_admin
from turnos.models import Psicologo, Turno

PROFESIONALES_POR_PAGINA = 50
EVENTOS_POR_FICHA = 50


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


def _buscar(busqueda):
    """Professionals where every word of ``busqueda`` is in the name, surname or email."""
    qs = Psicologo.objects.all()
    for palabra in busqueda.split():
        qs = qs.filter(
            Q(first_name__icontains=palabra)
            | Q(last_name__icontains=palabra)
            | Q(email__icontains=palabra)
        )
    return qs


def _pks_con_estado(psicologos, estado, ahora):
    """Pks of ``psicologos`` whose ``estado_admin`` is ``estado``.

    The status depends on dates and on the subscriptions, so it is
    computed in Python. Only the pk, the ``AjustePlan`` and the
    subscription fields it needs are loaded: two queries whatever the
    number of professionals.
    """
    candidatos = con_datos_de_plan(
        psicologos.order_by().only(
            "pk",
            "ajuste_plan__prueba_extendida_hasta",
            "ajuste_plan__pro_regalado_hasta",
            "ajuste_plan__comision_porcentaje",
        )
    )
    return [p.pk for p in candidatos if estado_admin(p, ahora).estado == estado]


def profesionales(busqueda="", estado="", ahora=None):
    """Professionals for the list, newest first, with counts and plan data.

    ``busqueda``: every word must appear in the name, surname or email.
    ``estado``: only those whose ``estado_admin`` is that ``ESTADO_ADMIN_*``
    (empty = all). Each row has ``cantidad_turnos`` and
    ``cantidad_pacientes`` (roster, ``Psicologo.pacientes``) as COUNT
    subqueries, and what ``estado_admin`` needs preloaded
    (``con_datos_de_plan``): a page costs the same queries whatever its
    size.
    """
    qs = _buscar(busqueda)
    if estado:
        qs = Psicologo.objects.filter(pk__in=_pks_con_estado(qs, estado, ahora or timezone.now()))
    qs = qs.annotate(
        cantidad_turnos=_conteo(Turno.objects.all(), "psicologo_id"),
        cantidad_pacientes=_conteo(Psicologo.pacientes.through.objects.all(), "psicologo_id"),
    )
    return con_datos_de_plan(qs.order_by("-date_joined", "-pk"))


def profesional(pk):
    """The professional ``pk`` with the same counts and plan data as the list (404 if none)."""
    return get_object_or_404(profesionales(), pk=pk)


def eventos_de_suscripcion(psicologo, limite=EVENTOS_POR_FICHA):
    """The latest ``limite`` status changes of the professional's subscriptions.

    Only the event's own fields (``detalle`` never carries personal data);
    nothing of the subscription but its id.
    """
    return list(
        EventoSuscripcion.objects.filter(suscripcion__psicologo_id=psicologo.pk)
        .only("suscripcion_id", "estado_anterior", "estado_nuevo", "origen", "detalle", "creado_en")
        .order_by("-creado_en", "-pk")[:limite]
    )
