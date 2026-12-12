"""Formularios de la app de pagos."""

from django import forms


class AceptarPoliticaForm(forms.Form):
    """Payment page: the cancellation policy must be accepted before paying."""

    acepta_politica = forms.BooleanField(
        label="Leí y acepto la política de cancelación",
        required=True,
        error_messages={
            "required": "Para pagar tenés que aceptar la política de cancelación.",
        },
    )
