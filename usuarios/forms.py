"""Forms used by the login and registration flows."""

from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordResetForm,
    UserCreationForm,
)
from django.views.decorators.debug import sensitive_variables

from turnos.forms import MENSAJE_MATRICULA_INVALIDA
from turnos.models import (
    Psicologo,
    clave_matricula,
    normalizar_dni,
    normalizar_email,
    normalizar_matricula,
)
from turnos.services import username_para_email


MENSAJE_LOGIN_INVALIDO = "Email o contraseña incorrectos."


class EmailAuthenticationForm(AuthenticationForm):
    """Log in with email + password.

    Every failure (unknown email, wrong password, inactive account) shows the
    same generic message so the form never reveals whether an email exists.
    """

    email = forms.CharField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}),
    )
    field_order = ("email", "password")
    error_messages = {
        "invalid_login": MENSAJE_LOGIN_INVALIDO,
        "inactive": MENSAJE_LOGIN_INVALIDO,
    }

    def __init__(self, request=None, *args, **kwargs):
        super().__init__(request, *args, **kwargs)
        # AuthenticationForm declares "username"; this form uses "email".
        del self.fields["username"]
        self.fields["password"].label = "Contraseña"

    def clean_email(self):
        """Normalize the email (strip + lowercase)."""
        return normalizar_email(self.cleaned_data["email"])

    @sensitive_variables()
    def clean(self):
        """Authenticate by email through the configured backends."""
        email = self.cleaned_data.get("email")
        password = self.cleaned_data.get("password")
        if email and password:
            self.user_cache = authenticate(
                self.request, email=email, password=password
            )
            if self.user_cache is None:
                raise self.get_invalid_login_error()
            self.confirm_login_allowed(self.user_cache)
        return self.cleaned_data


class AdminEmailAuthenticationForm(AdminAuthenticationForm):
    """Admin login form relabelled for email (the field stays "username")."""

    username = forms.CharField(
        label="Email",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email", "autofocus": True}),
    )

    def clean_username(self):
        """Normalize the email (strip + lowercase)."""
        return normalizar_email(self.cleaned_data["username"])


class RegisterForm(UserCreationForm):
    """Validate psychologist account registration data.

    The username is not requested: it is generated from the email, which is
    the login credential.
    """

    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    genero = forms.ChoiceField(
        choices=(
            ("masculino", "Masculino"),
            ("femenino", "Femenino"),
            ("otro", "Otro"),
        )
    )
    matricula = forms.CharField(required=True, max_length=50)

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("email", "dni", "genero", "telefono")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # DNI is optional on the model (patients), but required for professionals.
        self.fields["dni"].required = True

    def clean_email(self):
        """Normalize the email and reject one already used (case-insensitive).

        The site administrator's email (``PANEL_ADMIN_EMAIL``) is rejected
        too, with the same message (nothing is revealed): registration does
        not verify emails, so nobody else may sign up with it.
        """
        email = normalizar_email(self.cleaned_data["email"])
        email_admin = (settings.PANEL_ADMIN_EMAIL or "").strip().lower()
        if (email_admin and email.lower() == email_admin) or (
            self._meta.model.objects.filter(email__iexact=email).exists()
        ):
            raise forms.ValidationError("Ese correo ya está registrado.")
        return email

    def clean_dni(self):
        """Normalize the DNI (no dots, spaces nor hyphens) before the UNIQUE check."""
        dni = normalizar_dni(self.cleaned_data.get("dni"))
        if dni is None:
            raise forms.ValidationError(self.fields["dni"].error_messages["required"])
        return dni

    def clean_matricula(self):
        """Normalize it and reject one already registered.

        Compared by ``clave_matricula`` (ignoring case and separators).
        """
        matricula = normalizar_matricula(self.cleaned_data["matricula"])
        if not matricula:
            raise forms.ValidationError(self.fields["matricula"].error_messages["required"])
        clave = clave_matricula(matricula)
        if not clave:
            raise forms.ValidationError(MENSAJE_MATRICULA_INVALIDA)
        if Psicologo.objects.filter(matricula_clave=clave).exists():
            raise forms.ValidationError("Esa matrícula ya está registrada.")
        return matricula

    def save(self, commit=True):
        """Generate the internal username from the email before saving."""
        self.instance.username = username_para_email(self.cleaned_data["email"])
        return super().save(commit=commit)


class RecuperarContrasenaForm(PasswordResetForm):
    """Password reset request that also serves accounts without a password.

    Patients registered by their psychologist start with an unusable password
    and define it from the welcome email; if that link expired they ask for a
    new one here. Django's form skips those accounts, this one includes every
    active account with the email.

    The link is always built on ``settings.SITE_URL`` (``site_url`` in the
    email context), never on the request's Host header, so a forged Host
    cannot point a real reset email to another site.
    """

    def clean_email(self):
        return normalizar_email(self.cleaned_data["email"])

    def get_users(self, email):
        return get_user_model()._default_manager.filter(
            email__iexact=email, is_active=True
        )

    def save(self, *args, **kwargs):
        sitio = urlsplit(settings.SITE_URL)
        kwargs["domain_override"] = sitio.netloc
        kwargs["use_https"] = sitio.scheme == "https"
        kwargs["extra_email_context"] = {
            **(kwargs.get("extra_email_context") or {}),
            "site_url": settings.SITE_URL.rstrip("/"),
        }
        return super().save(*args, **kwargs)
