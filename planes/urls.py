"""Rutas de la pantalla de planes (Gratis y Pro)."""

from django.urls import path

from . import views

app_name = "planes"

urlpatterns = [
    # También es la back_url de Mercado Pago y el link de los mails.
    path("", views.planes, name="planes"),
    path("pro/", views.pasarme_a_pro, name="pasarme_a_pro"),
    path("pro/cancelar/", views.cancelar_pro, name="cancelar_pro"),
]
