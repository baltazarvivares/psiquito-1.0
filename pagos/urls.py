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
    # Notificaciones de Mercado Pago (webhook firmado).
    path("webhook/", views.webhook, name="webhook"),
    # Panel del profesional: sus pagos, el detalle y las devoluciones.
    path("panel/", views.panel_pagos, name="panel"),
    path("panel/<int:id_pago>/", views.detalle_pago, name="detalle"),
    path("panel/<int:id_pago>/devolver/", views.devolver, name="devolver"),
    path(
        "panel/<int:id_pago>/marcar-devuelto/",
        views.marcar_devuelto,
        name="marcar_devuelto",
    ),
    path(
        "panel/<int:id_pago>/marcar-revisado/",
        views.marcar_revisado_vista,
        name="marcar_revisado",
    ),
    # Configuración del cobro de las reservas online.
    path("configuracion/", views.configuracion_cobro, name="configuracion_cobro"),
    # Cuenta de Mercado Pago del profesional (OAuth). La URL del callback
    # tiene que coincidir EXACTO con la registrada en la aplicación de MP.
    path("mercadopago/vincular/", views.vincular_mercadopago, name="mp_vincular"),
    path("mercadopago/callback/", views.callback_mercadopago, name="mp_callback"),
    path("mercadopago/desvincular/", views.desvincular_mercadopago, name="mp_desvincular"),
]
