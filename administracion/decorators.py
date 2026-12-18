"""Acceso al panel del administrador del sitio.

Hay un único administrador: la cuenta activa y con ``is_staff`` cuyo email
coincide (sin distinguir mayúsculas) con ``settings.ADMIN_EMAIL``. Con
el setting vacío el panel está deshabilitado.

``is_staff`` no lo da el registro (que no verifica el email): lo pone el
comando ``manage.py habilitar_admin_panel``. Así, registrarse con ese email
no alcanza para entrar.
"""

from functools import wraps

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import Http404
from django.urls import reverse


def es_admin_panel(usuario):
    """Whether ``usuario`` is the site administrator (``ADMIN_EMAIL`` and staff)."""
    email_admin = (settings.ADMIN_EMAIL or "").strip().lower()
    return bool(
        email_admin
        and usuario.is_authenticated
        and usuario.is_active
        and usuario.is_staff
        and (usuario.email or "").strip().lower() == email_admin
    )


def admin_requerido(vista):
    """Only the administrator gets in.

    Anonymous: redirect to the panel's own login (``administracion:entrar``).
    Anyone else logged in, or the panel disabled: 404, so the panel's
    existence is not revealed.
    """

    @wraps(vista)
    def envoltura(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(
                request.get_full_path(), reverse("administracion:entrar")
            )
        if not es_admin_panel(request.user):
            raise Http404
        return vista(request, *args, **kwargs)

    return envoltura
