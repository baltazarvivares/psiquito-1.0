"""URL routes of the clinical notes (professionals only)."""

from django.urls import path

from . import views

app_name = "historia"

urlpatterns = [
    path("notas-clinicas/", views.indice, name="indice"),
    path("notas-clinicas/descargar/", views.descargar_todas, name="descargar_todas"),
    path("notas-clinicas/paciente/<int:id_paciente>/", views.paciente, name="paciente"),
    path(
        "notas-clinicas/paciente/<int:id_paciente>/descargar/",
        views.descargar_paciente,
        name="descargar_paciente",
    ),
    path("notas-clinicas/nota/<int:id_nota>/editar/", views.editar_nota, name="editar_nota"),
    path("notas-clinicas/nota/<int:id_nota>/borrar/", views.borrar_nota, name="borrar_nota"),
    path(
        "notas-clinicas/nota/<int:id_nota>/agregado/",
        views.agregar_agregado,
        name="agregar_agregado",
    ),
]
