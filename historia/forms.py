"""Formularios de las notas clínicas (la validación final está en historia.services)."""

from django import forms
from django.utils import timezone

from turnos.forms import ESTADO_LABELS

from .models import MAX_TEXTO_NOTA
from .services import (
    MENSAJE_FECHA_FUTURA,
    MENSAJE_TEXTO_VACIO,
    normalizar_saltos,
    turnos_para_nota,
)

# Turnos que se ofrecen para vincular una nota (los más recientes primero).
MAX_TURNOS_EN_SELECTOR = 200


class _TurnoChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, turno):
        estado = ESTADO_LABELS.get(turno.estado, turno.get_estado_display())
        return f"{turno.fecha:%d/%m/%Y} a las {turno.hora:%H:%M} ({estado})"


class _CampoTexto(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(
            max_length=MAX_TEXTO_NOTA,
            strip=True,
            widget=forms.Textarea(attrs={"rows": 8, "maxlength": MAX_TEXTO_NOTA}),
            error_messages={
                "required": MENSAJE_TEXTO_VACIO,
                "max_length": f"El texto puede tener hasta {MAX_TEXTO_NOTA} caracteres "
                "(ahora tiene %(show_value)d).",
            },
            **kwargs,
        )

    def to_python(self, value):
        # El navegador manda cada salto de línea como \r\n (dos caracteres) y
        # el maxlength del textarea lo cuenta como uno: se normaliza ANTES de
        # validar el largo, así lo que el textarea acepta, el servidor también.
        return super().to_python(normalizar_saltos(value) if isinstance(value, str) else value)


class NotaClinicaForm(forms.Form):
    """New note or edition of an editable one: session date, optional appointment, text."""

    fecha_sesion = forms.DateField(
        label="Fecha de la sesión",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        error_messages={
            "required": "Elegí la fecha de la sesión.",
            "invalid": "Escribí una fecha válida.",
        },
    )
    turno = _TurnoChoiceField(
        label="Turno",
        queryset=None,
        required=False,
        empty_label="Sin turno",
        error_messages={"invalid_choice": "Ese turno no es de este paciente con vos."},
    )
    texto = _CampoTexto(label="Nota")

    def __init__(self, *args, psicologo, paciente, **kwargs):
        kwargs.setdefault("initial", {})
        kwargs["initial"].setdefault("fecha_sesion", timezone.localdate())
        super().__init__(*args, **kwargs)
        ids = list(
            turnos_para_nota(psicologo, paciente).values_list("pk", flat=True)[:MAX_TURNOS_EN_SELECTOR]
        )
        turno_inicial = self.initial.get("turno")
        if turno_inicial is not None:
            ids.append(getattr(turno_inicial, "pk", turno_inicial))
        self.fields["turno"].queryset = turnos_para_nota(psicologo, paciente).filter(pk__in=ids)
        hoy = timezone.localdate()
        self.fields["fecha_sesion"].widget.attrs["max"] = hoy.isoformat()

    def clean_fecha_sesion(self):
        fecha = self.cleaned_data["fecha_sesion"]
        if fecha > timezone.localdate():
            raise forms.ValidationError(MENSAJE_FECHA_FUTURA)
        return fecha


class AgregadoNotaForm(forms.Form):
    """An addendum to a fixed note."""

    texto = _CampoTexto(label="Agregado")
