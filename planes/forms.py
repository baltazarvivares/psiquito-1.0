"""Formularios de la pantalla de planes."""

from django import forms


class CancelarProForm(forms.Form):
    """Explicit confirmation before cancelling the Pro subscription."""

    confirmar = forms.BooleanField(
        label="Entiendo que vuelvo al plan Gratis y quiero cancelar mi suscripción.",
        error_messages={
            "required": "Para cancelar, marcá la casilla de confirmación.",
        },
    )
