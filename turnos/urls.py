"""URL routes for appointment scheduling."""

from django.urls import path
from . import views

app_name = "turnos"

urlpatterns = [
    path("mi-agenda/", views.agenda, name="agenda"),
    path("mi-perfil/", views.perfil, name="perfil"),
    # El paciente cancela o cambia de horario un turno propio ("Mis turnos").
    path(
        "mi-agenda/turno/<int:id_turno>/cancelar/",
        views.cancelar_turno_paciente_vista,
        name="cancelar_turno_paciente",
    ),
    path(
        "mi-agenda/turno/<int:id_turno>/cambiar-horario/",
        views.reprogramar_turno_paciente_vista,
        name="reprogramar_turno_paciente",
    ),
    path("mi-perfil/completar/", views.completar_perfil, name="completar_perfil"),
    # Agenda pública de cada profesional (no existe un listado general).
    path("agenda/<slug:slug>/", views.agenda_publica, name="agenda_publica"),
    path("agenda/<slug:slug>/datos/", views.reserva_datos, name="reserva_datos"),
    path(
        "agenda/<slug:slug>/confirmar/",
        views.reserva_confirmar,
        name="reserva_confirmar",
    ),
    # Link firmado para confirmar una reserva hecha con el mail de un
    # paciente existente (sin login, vence a los 30 minutos).
    path(
        "reserva/<int:id_turno>/verificar/<str:token>/",
        views.verificar_reserva,
        name="verificar_reserva",
    ),
    # Links firmados de los mails de reconfirmación (sin login).
    path(
        "turno/<int:id_turno>/respuesta/<str:token>/",
        views.responder_turno,
        name="responder_turno",
    ),
    path("turnos/", views.agenda, name="turnos"),
    path("turnos/nuevo/", views.crear_turno, name="crear_turno"),
    path("turnos/calendario/", views.calendario, name="calendario"),
    path(
        "turnos/disponibilidad/",
        views.disponibilidad_turnos,
        name="disponibilidad_turnos",
    ),
    path("turnos/horarios/", views.horarios_atencion, name="horarios"),
    path(
        "turnos/horarios/<int:id_horario>/editar/",
        views.editar_horario,
        name="editar_horario",
    ),
    path(
        "turnos/horarios/<int:id_horario>/eliminar/",
        views.eliminar_horario,
        name="eliminar_horario",
    ),
    path("turnos/bloqueos/", views.bloqueos, name="bloqueos"),
    path(
        "turnos/bloqueos/<int:id_bloqueo>/editar/",
        views.editar_bloqueo,
        name="editar_bloqueo",
    ),
    path(
        "turnos/bloqueos/<int:id_bloqueo>/eliminar/",
        views.eliminar_bloqueo,
        name="eliminar_bloqueo",
    ),
    path("turnos/pacientes/", views.pacientes, name="pacientes"),
    path(
        "turnos/pacientes/<int:id_paciente>/obra-social/",
        views.asignar_obra_social_paciente_vista,
        name="asignar_obra_social_paciente",
    ),
    path(
        "turnos/pacientes/<int:id_paciente>/quitar/",
        views.quitar_paciente_vista,
        name="quitar_paciente",
    ),
    path(
        "turnos/pacientes/<int:id_paciente>/reenviar-invitacion/",
        views.reenviar_invitacion_vista,
        name="reenviar_invitacion",
    ),
    path(
        "turnos/pacientes/<int:id_paciente>/corregir-mail/",
        views.corregir_email_paciente_vista,
        name="corregir_email_paciente",
    ),
    path(
        "turnos/obras-sociales/<int:id_obra_social>/renombrar/",
        views.renombrar_obra_social_vista,
        name="renombrar_obra_social",
    ),
    path(
        "turnos/obras-sociales/<int:id_obra_social>/eliminar/",
        views.eliminar_obra_social_vista,
        name="eliminar_obra_social",
    ),
    # Ingresos y estadísticas de la propia agenda (solo psicólogos).
    path("turnos/analisis/", views.analisis_vista, name="analisis"),
    path(
        "turnos/analisis/exportar.csv",
        views.analisis_exportar,
        name="analisis_exportar",
    ),
    path(
        "turnos/link-agenda/",
        views.actualizar_link_agenda,
        name="actualizar_link_agenda",
    ),
    path(
        "turnos/configuracion/",
        views.actualizar_configuracion_turnos,
        name="actualizar_configuracion_turnos",
    ),
    path(
        "turnos/estado-seleccionados/",
        views.cambiar_estado_turnos_seleccionados,
        name="cambiar_estado_turnos_seleccionados",
    ),
    path(
        "turnos/eliminar-seleccionados/",
        views.eliminar_turnos_seleccionados,
        name="eliminar_turnos_seleccionados",
    ),
    path("turnos/series/", views.series, name="series"),
    path(
        "turnos/series/<int:id_serie>/cancelar/",
        views.cancelar_serie_completa,
        name="cancelar_serie",
    ),
    path(
        "turnos/<int:id_turno>/serie/cancelar/",
        views.cancelar_turnos_serie,
        name="cancelar_turnos_serie",
    ),
    path("turnos/<int:id_turno>/editar/", views.editar_turno, name="editar_turno"),
    path(
        "turnos/<int:id_turno>/estado/",
        views.cambiar_estado_turno,
        name="cambiar_estado_turno",
    ),
    path(
        "turnos/<int:id_turno>/eliminar/",
        views.eliminar_turno,
        name="eliminar_turno",
    ),
]