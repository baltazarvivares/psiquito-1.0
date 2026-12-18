from decimal import Decimal, InvalidOperation

from django import forms

from planes.admin_acciones import (
    DIAS_PRUEBA_MAXIMO,
    MESES_PRO_MAXIMO,
    QUITAR_PRO,
    QUITAR_PRUEBA,
    QUITAR_TODOS,
)


class BuscarProfesionalForm(forms.Form):
    """Search box of the professionals list (name, surname or email)."""

    q = forms.CharField(
        label="Buscar por nombre o email",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"type": "search", "autocomplete": "off"}),
    )


class _ConfirmarMixin(forms.Form):
    """Explicit confirmation checkbox for actions that take something away."""

    confirmar = forms.BooleanField(
        label="Confirmo que quiero hacer este cambio.",
        error_messages={"required": "Para seguir, marcá la casilla de confirmación."},
    )


class ExtenderPruebaForm(forms.Form):
    dias = forms.IntegerField(
        label="Días a sumar",
        min_value=1,
        max_value=DIAS_PRUEBA_MAXIMO,
        error_messages={
            "required": "Indicá cuántos días.",
            "invalid": "Los días tienen que ser un número entero.",
            "min_value": f"Los días tienen que ser entre 1 y {DIAS_PRUEBA_MAXIMO}.",
            "max_value": f"Los días tienen que ser entre 1 y {DIAS_PRUEBA_MAXIMO}.",
        },
    )


class DarProForm(forms.Form):
    meses = forms.IntegerField(
        label="Meses de Pro sin cargo",
        min_value=1,
        max_value=MESES_PRO_MAXIMO,
        error_messages={
            "required": "Indicá cuántos meses.",
            "invalid": "Los meses tienen que ser un número entero.",
            "min_value": f"Los meses tienen que ser entre 1 y {MESES_PRO_MAXIMO}.",
            "max_value": f"Los meses tienen que ser entre 1 y {MESES_PRO_MAXIMO}.",
        },
    )


class QuitarBeneficioForm(_ConfirmarMixin):
    beneficio = forms.ChoiceField(
        label="Beneficio a quitar",
        choices=(
            (QUITAR_TODOS, "Todos los vigentes"),
            (QUITAR_PRUEBA, "La prueba extendida"),
            (QUITAR_PRO, "El Pro sin cargo"),
        ),
        initial=QUITAR_TODOS,
        error_messages={"required": "Elegí qué beneficio quitar.",
                        "invalid_choice": "Elegí qué beneficio quitar."},
    )
    field_order = ("beneficio", "confirmar")


MENSAJE_COMISION_INVALIDA = "La comisión tiene que ser un número entre 0 y 100, con hasta 2 decimales."


class FijarComisionForm(forms.Form):
    """Fee percentage: 0 to 100, up to 2 decimals; accepts a decimal comma."""

    porcentaje = forms.CharField(
        label="Comisión (%)",
        max_length=10,
        error_messages={"required": "Indicá la comisión."},
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )

    def clean_porcentaje(self):
        texto = self.cleaned_data["porcentaje"].strip().replace(",", ".")
        try:
            valor = Decimal(texto)
        except InvalidOperation:
            raise forms.ValidationError(MENSAJE_COMISION_INVALIDA) from None
        if (
            not valor.is_finite()
            or not Decimal("0") <= valor <= Decimal("100")
            or valor.as_tuple().exponent < -2
        ):
            raise forms.ValidationError(MENSAJE_COMISION_INVALIDA)
        return valor.quantize(Decimal("0.01"))


class QuitarComisionForm(_ConfirmarMixin):
    pass
