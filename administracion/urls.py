"""Rutas del panel del administrador."""

from django.urls import path

from . import views

app_name = "administracion"

urlpatterns = [
    path("", views.usuarios, name="usuarios"),
    path("entrar/", views.EntrarView.as_view(), name="entrar"),
    path("salir/", views.SalirView.as_view(), name="salir"),
    path("configuracion/", views.configuracion, name="configuracion"),
    path("bajas/", views.bajas_de_cuentas, name="bajas"),
    path("<int:pk>/", views.profesional, name="profesional"),
    path("<int:pk>/extender-prueba/", views.extender_prueba, name="extender_prueba"),
    path("<int:pk>/dar-pro/", views.dar_pro, name="dar_pro"),
    path("<int:pk>/quitar-pro-manual/", views.quitar_pro_manual, name="quitar_pro_manual"),
    path("<int:pk>/quitar-beneficio/", views.quitar_beneficio, name="quitar_beneficio"),
    path("<int:pk>/fijar-comision/", views.fijar_comision, name="fijar_comision"),
    path("<int:pk>/quitar-comision/", views.quitar_comision, name="quitar_comision"),
    path("<int:pk>/limite-altas/", views.fijar_limite_altas, name="fijar_limite_altas"),
    path(
        "<int:pk>/quitar-limite-altas/", views.quitar_limite_altas, name="quitar_limite_altas"
    ),
    path("<int:pk>/dar-de-baja/", views.dar_de_baja, name="dar_de_baja"),
]
