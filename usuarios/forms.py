"""Forms used by the login and registration flows."""

from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordResetForm,
    SetPasswordForm,
    UserCreationForm,
)
from django.views.decorators.debug import sensitive_variables

from turnos.forms import MENSAJE_MATRICULA_INVALIDA
from turnos.models import (
    SUFIJO_EMAIL_BAJA,
    Psicologo,
    clave_matricula,
    normalizar_dni,
    normalizar_email,
    normalizar_matricula,
)
from turnos.services import username_para_email

from .legal import acepto_vigentes, registrar_aceptacion
from .models import AceptacionLegal


MENSAJE_LOGIN_INVALIDO = "Email o contraseña incorrectos."
MENSAJE_ACEPTAR_LEGAL = (
    "Para seguir, marcá la casilla de aceptación de los términos y la política de privacidad."
)


def campo_aceptacion_legal():
    """Mandatory, never pre-checked checkbox: accept the terms and the privacy policy.

    The label with the links is in the templates
    (``usuarios/_aceptar_legal.html``).
    """
    return forms.BooleanField(
        required=True,
        label="Leí y acepto los términos y condiciones y la política de privacidad.",
        error_messages={"required": MENSAJE_ACEPTAR_LEGAL},
    )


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
    acepta_legal = campo_aceptacion_legal()

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("email", "dni", "genero", "telefono")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # DNI is optional on the model (patients), but required for professionals.
        self.fields["dni"].required = True

    def clean_email(self):
        """Normalize the email and reject one already used (case-insensitive).

        The site administrator's email (``ADMIN_EMAIL``) is rejected
        too, with the same message (nothing is revealed): registration does
        not verify emails, so nobody else may sign up with it.
        """
        email = normalizar_email(self.cleaned_data["email"])
        email_admin = (settings.ADMIN_EMAIL or "").strip().lower()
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
        # Nunca a una cuenta dada de baja (inactiva y con mail de baja).
        return get_user_model()._default_manager.filter(
            email__iexact=email, is_active=True, dado_de_baja_en__isnull=True
        ).exclude(email__iendswith=SUFIJO_EMAIL_BAJA)

    def save(self, *args, **kwargs):
        sitio = urlsplit(settings.SITE_URL)
        kwargs["domain_override"] = sitio.netloc
        kwargs["use_https"] = sitio.scheme == "https"
        kwargs["extra_email_context"] = {
            **(kwargs.get("extra_email_context") or {}),
            "site_url": settings.SITE_URL.rstrip("/"),
        }
        return super().save(*args, **kwargs)


class AceptarLegalForm(forms.Form):
    """Only the acceptance checkbox (public booking, new version of the texts)."""

    acepta_legal = campo_aceptacion_legal()


class DefinirContrasenaForm(SetPasswordForm):
    """Set the password from the emailed link; asks for the acceptance when it applies.

    An account created by a professional ("Agregar paciente", a booking
    with a new patient) starts without a usable password and never accepted
    the texts: defining the password from the invitation is where it signs
    up, so the checkbox is mandatory there (``pide_aceptacion``). For an
    account that already had a password (a forgotten one) or already
    accepted the current versions, no checkbox (the middleware asks for a
    new version after logging in).
    """

    def __init__(self, user, *args, **kwargs):
        super().__init__(user, *args, **kwargs)
        self.pide_aceptacion = not user.has_usable_password() and not acepto_vigentes(user)
        if self.pide_aceptacion:
            self.fields["acepta_legal"] = campo_aceptacion_legal()

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit and self.pide_aceptacion:
            registrar_aceptacion(user, AceptacionLegal.ORIGEN_INVITACION)
        return user


TEXTO_CONFIRMAR_BAJA = (
    "Entiendo que la baja es definitiva: mis datos personales se borran y no voy a "
    "poder volver a entrar con esta cuenta."
)


TEXTO_CONFIRMAR_BORRADO_NOTAS = "Entiendo que se borran todas mis notas clínicas."
MENSAJE_CONFIRMAR_BORRADO_NOTAS = (
    "Para dar de baja la cuenta, marcá la casilla que confirma que entendés que se "
    "borran todas tus notas clínicas."
)


MENSAJE_INTENTOS_BAJA_AGOTADOS = (
    "Escribiste mal la contraseña demasiadas veces. Por seguridad, esperá una hora "
    "y volvé a intentarlo."
)


class ConfirmarBajaForm(forms.Form):
    """Closing the account: the current password again and an explicit confirmation."""

    password = forms.CharField(
        label="Tu contraseña",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
        error_messages={"required": "Escribí tu contraseña para confirmar la baja."},
    )
    confirmar = forms.BooleanField(
        label=TEXTO_CONFIRMAR_BAJA,
        error_messages={"required": "Para dar de baja la cuenta, marcá la casilla de confirmación."},
    )

    confirmar_notas = forms.BooleanField(
        label=TEXTO_CONFIRMAR_BORRADO_NOTAS,
        required=False,
        error_messages={"required": MENSAJE_CONFIRMAR_BORRADO_NOTAS},
    )

    def __init__(
        self, *args, usuario=None, intentos_agotados=False, con_notas=False, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.usuario = usuario
        # Límite de contraseñas incorrectas (``usuarios.bajas``): ni se prueba.
        self.intentos_agotados = intentos_agotados
        # Profesional con notas clínicas: la casilla de que se borran es
        # obligatoria (``bajas.dar_de_baja`` lo vuelve a exigir bajo el lock).
        self.con_notas = con_notas
        self.fields["confirmar_notas"].required = con_notas

    @sensitive_variables("password")
    def clean_password(self):
        password = self.cleaned_data["password"]
        if self.intentos_agotados:
            raise forms.ValidationError(MENSAJE_INTENTOS_BAJA_AGOTADOS, code="intentos_agotados")
        if not self.usuario.check_password(password):
            raise forms.ValidationError(
                "La contraseña no es correcta.", code="contrasena_incorrecta"
            )
        return password
