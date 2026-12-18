from django import forms


class BuscarProfesionalForm(forms.Form):
    """Search box of the professionals list (name, surname or email)."""

    q = forms.CharField(
        label="Buscar por nombre o email",
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"type": "search", "autocomplete": "off"}),
    )
