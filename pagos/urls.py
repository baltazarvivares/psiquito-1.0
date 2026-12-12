"""Rutas de los cobros con Mercado Pago."""

from django.urls import path

from . import views

app_name = "pagos"

urlpatterns = [
    # Pantalla de pago: el paciente logueado dueño del turno...
    path("pagar/<uuid:uuid_turno>/", views.pagar, name="pagar"),
    # ...o quien tenga el link firmado (reservó sin cuenta o sin sesión).
    path("pagar/<uuid:uuid_turno>/<str:token>/", views.pagar, name="pagar_con_token"),
    # Regreso desde Mercado Pago (back_urls): solo muestran un mensaje.
    path(
        "retorno/<str:estado>/",
        views.retorno,
        name="retorno",
    ),
    # Notificaciones de Mercado Pago (provisoria: la reemplaza P4).
    path("webhook/", views.webhook, name="webhook"),
]
