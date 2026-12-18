"""Formularios de la app de pagos."""

from django import forms

from turnos.templatetags.formato import formato_pesos_ui

from .cuentas import (  # noqa: F401 - los mensajes se re-exportan (tests)
    MENSAJE_COBRO_REVINCULAR,
    MENSAJE_COBRO_SIN_CUENTA,
    motivo_no_puede_cobrar,
)
from .models import ConfiguracionCobro, Pago
from .panel import FILTRO_A_DEVOLVER
from .services import saldo_a_devolver


class AceptarPoliticaForm(forms.Form):
    """Payment page: the cancellation policy must be accepted before paying."""

    acepta_politica = forms.BooleanField(
        label="Leí y acepto la política de cancelación",
        required=True,
        error_messages={
            "required": "Para pagar tenés que aceptar la política de cancelación.",
        },
    )


# --- Panel de pagos del profesional ---

OPCIONES_FILTRO_ESTADO = (
    ("", "Todos"),
    (FILTRO_A_DEVOLVER, "A devolver o revisar"),
    *((estado, etiqueta) for estado, etiqueta in Pago.ESTADO_CHOICES if estado != Pago.ESTADO_A_DEVOLVER),
)


class FiltroPagosForm(forms.Form):
    """Filters of the payments list (GET). Invalid values are just ignored."""

    estado = forms.ChoiceField(label="Estado", choices=OPCIONES_FILTRO_ESTADO, required=False)
    desde = forms.DateField(
        label="Turnos desde el día", required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    hasta = forms.DateField(
        label="Hasta el día (inclusive)", required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        datos = super().clean()
        desde, hasta = datos.get("desde"), datos.get("hasta")
        if desde and hasta and desde > hasta:
            self.add_error("hasta", "La fecha final tiene que ser igual o posterior a la inicial.")
        return datos


class _ConfirmacionPagoForm(forms.Form):
    """Explicit confirmation plus the ``monto_devuelto`` the page was built with."""

    # Lo que ya estaba devuelto al mostrar la pantalla: si cambió (doble
    # envío, otra devolución, el webhook), el servicio no hace nada.
    monto_devuelto_esperado = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=0, widget=forms.HiddenInput,
    )

    def __init__(self, *args, pago, **kwargs):
        self.pago = pago
        kwargs.setdefault("initial", {}).setdefault(
            "monto_devuelto_esperado", pago.monto_devuelto
        )
        super().__init__(*args, **kwargs)


class DevolucionForm(_ConfirmacionPagoForm):
    """Refund through Mercado Pago: all that is left, or a partial amount."""

    monto = forms.DecimalField(
        label="Monto a devolver ($)",
        max_digits=10, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.01", "inputmode": "decimal"}),
    )
    confirmar = forms.BooleanField(
        label="Confirmo que quiero devolver este dinero a quien pagó",
        required=True,
        error_messages={"required": "Marcá la confirmación para hacer la devolución."},
    )
    field_order = ("monto", "confirmar", "monto_devuelto_esperado")

    def __init__(self, *args, pago, **kwargs):
        super().__init__(*args, pago=pago, **kwargs)
        saldo = saldo_a_devolver(pago)
        self.fields["monto"].help_text = (
            f"Vacío = todo lo que queda por devolver. Para una devolución parcial "
            f"indicá un monto mayor que cero y de hasta {formato_pesos_ui(saldo)}."
        )
        self.fields["monto"].widget.attrs["max"] = str(saldo)

    def clean_monto(self):
        monto = self.cleaned_data.get("monto")
        if monto is None:
            return None
        if monto <= 0:
            raise forms.ValidationError("El monto tiene que ser mayor que cero.")
        saldo = saldo_a_devolver(self.pago)
        if monto > saldo:
            raise forms.ValidationError(
                f"No puede superar lo que queda por devolver ({formato_pesos_ui(saldo)})."
            )
        return monto


class MarcarDevueltoForm(_ConfirmacionPagoForm):
    """Mark an "a_devolver" payment as refunded outside Mercado Pago."""

    detalle = forms.CharField(
        label="Cómo lo devolviste",
        max_length=150,
        help_text=(
            "Por ejemplo: \"Transferencia del 10/12\". Queda en el historial del pago. "
            "No escribas datos bancarios ni personales."
        ),
        error_messages={"required": "Contá cómo lo devolviste (por ejemplo, transferencia)."},
    )
    confirmar = forms.BooleanField(
        label="Confirmo que ya devolví todo este pago por fuera de Mercado Pago",
        required=True,
        error_messages={"required": "Marcá la confirmación para registrar la devolución."},
    )
    field_order = ("detalle", "confirmar", "monto_devuelto_esperado")

    def clean_detalle(self):
        detalle = self.cleaned_data["detalle"].strip()
        if not detalle:
            raise forms.ValidationError(self.fields["detalle"].error_messages["required"])
        return detalle


class MarcarRevisadoForm(forms.Form):
    """Close a payment's review mark (dispute or chargeback) in the panel."""

    detalle = forms.CharField(
        label="Nota (opcional)",
        max_length=100,
        required=False,
        help_text=(
            "Por ejemplo: \"Lo vi en Mercado Pago\". Queda en el historial del pago. "
            "No escribas datos bancarios ni personales."
        ),
    )
    confirmar = forms.BooleanField(
        label="Confirmo que revisé este pago en Mercado Pago",
        required=True,
        error_messages={"required": "Marcá la confirmación para marcarlo como revisado."},
    )
    field_order = ("detalle", "confirmar")

    def __init__(self, *args, **kwargs):
        # Ids propios: no chocan con los de los otros formularios del detalle.
        kwargs.setdefault("auto_id", "id_revisado_%s")
        super().__init__(*args, **kwargs)

    def clean_detalle(self):
        return self.cleaned_data["detalle"].strip()


# --- Configuración del cobro online ---


class ConfiguracionCobroForm(forms.ModelForm):
    """The professional's own ``ConfiguracionCobro`` (validated by the model's ``clean``).

    A mode other than "sin_pago" needs a usable linked Mercado Pago account
    (``cuentas.motivo_no_puede_cobrar``: one message without an account,
    another for one that has to be linked again): the payments go to that
    account. ``services.guardar_configuracion_cobro`` checks it again under
    the professional's lock.
    """

    # Valor inicial de "Cobro" al agendar un turno a mano (radio accesible).
    cobrar_turnos_del_profesional = forms.TypedChoiceField(
        label="Turnos que creás vos",
        choices=(
            ("False", "Por defecto, sin cobrar"),
            ("True", "Por defecto, cobrar para confirmar"),
        ),
        coerce=lambda valor: valor in (True, "True"),
        empty_value=False,
        required=False,
        widget=forms.RadioSelect,
        help_text=(
            "Qué opción aparece elegida en \"Cobro\" cuando agendás un turno. Con "
            "\"Cobrar para confirmar\", el paciente recibe el link para pagar la seña o "
            "el total (según lo de arriba) y el turno se confirma al acreditarse el "
            "pago. Igual podés cambiarlo en cada turno."
        ),
    )

    def clean_modo(self):
        modo = self.cleaned_data["modo"]
        if modo != ConfiguracionCobro.MODO_SIN_PAGO:
            motivo = motivo_no_puede_cobrar(self.instance.psicologo)
            if motivo:
                raise forms.ValidationError(motivo)
        return modo

    class Meta:
        model = ConfiguracionCobro
        fields = (
            "modo", "monto_fijo", "porcentaje", "minutos_retencion", "politica_cancelacion",
            "cobrar_turnos_del_profesional",
        )
        labels = {
            "modo": "Qué se cobra al reservar online",
            "monto_fijo": "Monto de la seña ($)",
            "porcentaje": "Porcentaje del precio del turno (%)",
            "minutos_retencion": "Minutos para pagar antes de liberar el horario",
            "politica_cancelacion": "Política de cancelación y devoluciones",
        }
        help_texts = {
            "modo": "Solo aplica a las reservas que tus pacientes hacen desde tu agenda online.",
            "monto_fijo": "Solo para \"Seña de monto fijo\". Si es mayor que el precio del turno, se cobra el precio.",
            "porcentaje": "Solo para \"Seña en porcentaje\" (de 1 a 100).",
            "minutos_retencion": "Mientras tanto el horario queda reservado para esa persona.",
            "politica_cancelacion": "La ve el paciente antes de pagar.",
        }
        widgets = {
            "monto_fijo": forms.NumberInput(attrs={"step": "0.01", "min": "0", "inputmode": "decimal"}),
            "porcentaje": forms.NumberInput(attrs={"step": "0.01", "min": "1", "max": "100", "inputmode": "decimal"}),
            "politica_cancelacion": forms.Textarea(attrs={"rows": 4}),
        }


class DesvincularCuentaMPForm(forms.Form):
    """Explicit confirmation to unlink the professional's Mercado Pago account."""

    confirmar = forms.BooleanField(
        label=(
            "Confirmo que quiero desvincular mi cuenta de Mercado Pago y dejar de "
            "cobrar las reservas online"
        ),
        required=True,
        error_messages={"required": "Marcá la confirmación para desvincular la cuenta."},
    )

    def __init__(self, *args, **kwargs):
        # Ids propios: no chocan con los del formulario de configuración.
        kwargs.setdefault("auto_id", "id_desvincular_%s")
        super().__init__(*args, **kwargs)
