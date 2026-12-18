"""Rutas del panel del administrador."""

from django.urls import path

from . import views

app_name = "administracion"

urlpatterns = [
    path("", views.usuarios, name="usuarios"),
]
