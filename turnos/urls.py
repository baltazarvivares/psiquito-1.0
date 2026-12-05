from django.urls import path, reverse_lazy
from . import views
from django.contrib.auth.views import (
    LoginView,
    LogoutView,
    PasswordResetCompleteView,
    PasswordResetConfirmView,
    PasswordResetDoneView,
    PasswordResetView,
)

app_name = 'turnos'

urlpatterns = [
    path(
        "",
        LoginView.as_view(
            template_name="turnos/login.html",
            redirect_authenticated_user=True,
        ),
        name="login",
    ),
    path("mi-agenda/", views.agenda, name="agenda"),
    path("register/", views.Register, name="register"),
    path("logout/", LogoutView.as_view(next_page="turnos:login"), name="logout"),
    path(
        "recuperar-contrasena/",
        PasswordResetView.as_view(
            template_name="turnos/password_reset_form.html",
            email_template_name="turnos/password_reset_email.txt",
            subject_template_name="turnos/password_reset_subject.txt",
            success_url=reverse_lazy("turnos:password_reset_done"),
        ),
        name="password_reset",
    ),
    path(
        "recuperar-contrasena/enviado/",
        PasswordResetDoneView.as_view(
            template_name="turnos/password_reset_done.html",
        ),
        name="password_reset_done",
    ),
    path(
        "recuperar-contrasena/confirmar/<uidb64>/<token>/",
        PasswordResetConfirmView.as_view(
            template_name="turnos/password_reset_confirm.html",
            success_url=reverse_lazy("turnos:password_reset_complete"),
        ),
        name="password_reset_confirm",
    ),
    path(
        "recuperar-contrasena/completado/",
        PasswordResetCompleteView.as_view(
            template_name="turnos/password_reset_complete.html",
        ),
        name="password_reset_complete",
    ),
]