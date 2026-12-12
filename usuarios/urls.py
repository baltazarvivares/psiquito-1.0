"""Authentication and account-management routes."""

from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordChangeDoneView,
    PasswordChangeView,
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)
from django.urls import path, reverse_lazy

from . import views
from .forms import EmailAuthenticationForm, RecuperarContrasenaForm

app_name = "usuarios"

urlpatterns = [
    path(
        "",
        LoginView.as_view(
            template_name="usuarios/login.html",
            authentication_form=EmailAuthenticationForm,
            redirect_authenticated_user=True,
        ),
        name="login",
    ),
    path("register/", views.register, name="register"),
    path(
        "logout/",
        LogoutView.as_view(next_page=reverse_lazy("usuarios:login")),
        name="logout",
    ),
    path(
        "recuperar-contrasena/",
        PasswordResetView.as_view(
            # Includes accounts without a usable password and builds the
            # link on SITE_URL (not on the request's Host).
            form_class=RecuperarContrasenaForm,
            template_name="usuarios/password_reset_form.html",
            email_template_name="usuarios/password_reset_email.txt",
            subject_template_name="usuarios/password_reset_subject.txt",
            success_url=reverse_lazy("usuarios:password_reset_done"),
        ),
        name="password_reset",
    ),
    path(
        "recuperar-contrasena/enviado/",
        PasswordResetDoneView.as_view(
            template_name="usuarios/password_reset_done.html",
        ),
        name="password_reset_done",
    ),
    path(
        "recuperar-contrasena/confirmar/<uidb64>/<token>/",
        PasswordResetConfirmView.as_view(
            template_name="usuarios/password_reset_confirm.html",
            success_url=reverse_lazy("usuarios:password_reset_complete"),
        ),
        name="password_reset_confirm",
    ),
    path(
        "recuperar-contrasena/completado/",
        PasswordResetCompleteView.as_view(
            template_name="usuarios/password_reset_complete.html",
        ),
        name="password_reset_complete",
    ),
    # Cambio de contraseña con sesión iniciada (pide la actual).
    path(
        "cambiar-contrasena/",
        PasswordChangeView.as_view(
            template_name="usuarios/password_change_form.html",
            success_url=reverse_lazy("usuarios:password_change_done"),
        ),
        name="password_change",
    ),
    path(
        "cambiar-contrasena/listo/",
        PasswordChangeDoneView.as_view(
            template_name="usuarios/password_change_done.html",
        ),
        name="password_change_done",
    ),
]
