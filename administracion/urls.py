"""Rutas del panel del administrador."""

from django.urls import path

from . import views

app_name = "administracion"

urlpatterns = [
    path("", views.usuarios, name="usuarios"),
    path("<int:pk>/", views.profesional, name="profesional"),
    path("<int:pk>/extender-prueba/", views.extender_prueba, name="extender_prueba"),
    path("<int:pk>/dar-pro/", views.dar_pro, name="dar_pro"),
    path("<int:pk>/quitar-beneficio/", views.quitar_beneficio, name="quitar_beneficio"),
    path("<int:pk>/fijar-comision/", views.fijar_comision, name="fijar_comision"),
    path("<int:pk>/quitar-comision/", views.quitar_comision, name="quitar_comision"),
]
