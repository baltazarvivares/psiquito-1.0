from decimal import Decimal, InvalidOperation

from django import forms

from planes.admin_acciones import (
    COMISION_MAXIMA,
    MAXIMO_PRUEBA_POR_UNIDAD,
    MESES_PRO_MAXIMO,
    UNIDAD_DIAS,
    UNIDAD_MESES,
    comision_valida,
)
from planes.services import ETIQUETAS_ESTADO_ADMIN
from usuarios.forms import EmailAuthenticationForm

from .decorators import es_admin_panel


class EntrarPanelForm(EmailAuthenticationForm):
    """Login of the panel: same as the site's, but only the administrator gets in.

    Valid credentials of anyone else give the same generic error
    (``MENSAJE_LOGIN_INVALIDO``) and no session is started.
    """

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not es_admin_panel(user):
            raise self.get_invalid_login_error()


class BuscarProfesionalForm(forms.Form):
    """Search box (name, surname or email) and plan status filter of the list."""

    q = forms.CharField(
        label="Buscar por nombre o email",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"type": "search", "autocomplete": "off"}),
    )
    estado = forms.ChoiceField(
        label="Estado del plan",
        required=False,
        choices=(("", "Todos"), *ETIQUETAS_ESTADO_ADMIN.items()),
    )


class _ConfirmarMixin(forms.Form):
    """Mandatory confirmation checkbox: every action asks for it.

    Subclasses set ``texto_confirmar`` (what is going to be done).
    """

    texto_confirmar = "Confirmo que quiero hacer este cambio."

    confirmar = forms.BooleanField(
        error_messages={"required": "Para seguir, marcá la casilla de confirmación."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["confirmar"].label = self.texto_confirmar


class ExtenderPruebaForm(_ConfirmarMixin):
    """``cantidad`` days (1 to 180) or months (1 to 6) of free trial."""

    texto_confirmar = "Confirmo que quiero extenderle la prueba gratis."

    cantidad = forms.IntegerField(
        label="Cantidad a sumar",
        error_messages={
            "required": "Indicá cuántos días o meses.",
            "invalid": "La cantidad tiene que ser un número entero.",
        },
    )
    unidad = forms.ChoiceField(
        label="Unidad",
        choices=((UNIDAD_DIAS, "Días"), (UNIDAD_MESES, "Meses")),
        initial=UNIDAD_DIAS,
        error_messages={
            "required": "Elegí si querés sumar días o meses.",
            "invalid_choice": "Elegí si querés sumar días o meses.",
        },
    )
    field_order = ("cantidad", "unidad", "confirmar")

    def clean(self):
        datos = super().clean()
        cantidad, unidad = datos.get("cantidad"), datos.get("unidad")
        if cantidad is not None and unidad in MAXIMO_PRUEBA_POR_UNIDAD:
            maximo = MAXIMO_PRUEBA_POR_UNIDAD[unidad]
            if not 1 <= cantidad <= maximo:
                nombre = "meses" if unidad == UNIDAD_MESES else "días"
                self.add_error(
                    "cantidad", f"Los {nombre} tienen que ser entre 1 y {maximo}."
                )
        return datos


class DarProForm(_ConfirmarMixin):
    texto_confirmar = "Confirmo que quiero darle Pro manual (sin cargo)."

    meses = forms.IntegerField(
        label="Meses de Pro manual",
        min_value=1,
        max_value=MESES_PRO_MAXIMO,
        error_messages={
            "required": "Indicá cuántos meses.",
            "invalid": "Los meses tienen que ser un número entero.",
            "min_value": f"Los meses tienen que ser entre 1 y {MESES_PRO_MAXIMO}.",
            "max_value": f"Los meses tienen que ser entre 1 y {MESES_PRO_MAXIMO}.",
        },
    )
    field_order = ("meses", "confirmar")


class QuitarProManualForm(_ConfirmarMixin):
    texto_confirmar = "Confirmo que quiero quitarle el Pro manual desde ahora."


class QuitarBeneficioForm(_ConfirmarMixin):
    """Ends the extended trial (the manual Pro has its own action)."""

    texto_confirmar = "Confirmo que quiero quitarle la prueba extendida desde ahora."


MENSAJE_COMISION_INVALIDA = (
    f"La comisión tiene que ser un número entre 0 y {COMISION_MAXIMA}, con hasta 2 decimales."
)


class FijarComisionForm(_ConfirmarMixin):
    """Fee percentage: 0 to 50, up to 2 decimals; accepts a decimal comma."""

    texto_confirmar = "Confirmo que quiero fijarle esta comisión para los cobros nuevos."

    porcentaje = forms.CharField(
        label="Comisión (%)",
        max_length=10,
        error_messages={"required": "Indicá la comisión."},
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )
    field_order = ("porcentaje", "confirmar")

    def clean_porcentaje(self):
        texto = self.cleaned_data["porcentaje"].strip().replace(",", ".")
        try:
            valor = Decimal(texto)
        except InvalidOperation:
            raise forms.ValidationError(MENSAJE_COMISION_INVALIDA) from None
        if not comision_valida(valor):
            raise forms.ValidationError(MENSAJE_COMISION_INVALIDA)
        return valor.quantize(Decimal("0.01"))


class QuitarComisionForm(_ConfirmarMixin):
    texto_confirmar = "Confirmo que vuelve a la comisión de su plan desde ahora."
