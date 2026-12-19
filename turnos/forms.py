"""Forms for psychologist settings, appointments, and public reservations."""

import re
import unicodedata
from datetime import date, datetime, time, timedelta
from decimal import InvalidOperation

from django import forms
from django.utils import timezone

from pagos.models import ConfiguracionCobro
from pagos.services import ESTADOS_PAGO_INICIABLES
from planes.services import bloqueo_limite_altas

from .calendario import FECHA_MAXIMA, FECHA_MINIMA
from .models import (
    HORAS_LIMITE_CAMBIOS_MAX,
    Horario,
    ObraSocialProfesional,
    Serie,
    Paciente,
    Persona,
    Psicologo,
    Turno,
    clave_matricula,
    normalizar_dni,
    normalizar_matricula,
)
from .services import (
    ESTADOS_PAGO_COBRO_CERRADO,
    MAX_SESIONES_SERIE,
    MENSAJE_COBRO_LINK_ACTIVO,
    MENSAJE_COBRO_PRECIO_CERO,
    MENSAJE_COBRO_SOLO_SIN_CONFIRMAR,
    cobro_para_confirmar,
    config_y_cuenta_de_cobro,
    estado_cobro_turno,
    tiene_link_de_pago_activo,
    TERMINA_FECHA,
    TERMINA_NUNCA,
    TERMINA_SESIONES,
    MENSAJE_EMAIL_YA_REGISTRADO,
    SerieDemasiadoLarga,
    fecha_maxima_serie,
    mensaje_fecha_maxima_serie,
    planificar_serie,
    MENSAJE_PACIENTE_YA_EN_CARTERA,
    bloqueo_en_horario,
    inicio_del_dia,
    meses_permitidos_selector,
    mensaje_horario_bloqueado,
    mensaje_turnos_afectados,
    turnos_nuevos_afectados,
    existe_cuenta_con_email,
    fecha_hora_esta_en_pasado,
    hay_conflicto_horario,
    horarios_disponibles,
    normalizar_email,
    turnos_reales,
    ventana_agenda_publica,
    MENSAJE_OBRA_SOCIAL_NO_DISPONIBLE,
    ObraSocialInvalida,
    validar_nombre_obra_social,
)
from .models import SLUG_MAX_LENGTH
from .templatetags.formato import formato_pesos_ui


ESTADO_LABELS = {
    Turno.ESTADO_PENDIENTE: "Sin confirmar",
    Turno.ESTADO_CONFIRMADO: "Confirmado",
    Turno.ESTADO_CANCELADO: "Cancelado",
    Turno.ESTADO_REALIZADO: "Asistió",
    Turno.ESTADO_AUSENTE: "Ausente",
}

GENERO_CHOICES = (
    ("masculino", "Masculino"),
    ("femenino", "Femenino"),
    ("otro", "Otro"),
)


class DatosPacienteForm(forms.Form):
    """Capture the patient data of a booking.

    Public booking asks only name, surname, email and (optional) phone, with
    no password, and never looks the email up: every email must confirm the
    booking from a link (see ``services.reservar_turno_publico``), so the
    form cannot reveal whether it has an account. The typed data never
    modifies an existing account. The staff form also offers DNI,
    gender and birth date and only creates NEW patients (existing ones are
    picked from the roster, ``TurnoForm.paciente``).
    """

    email = forms.EmailField(label="Mail", max_length=254)
    nombre = forms.CharField(label="Nombre", max_length=150)
    apellido = forms.CharField(label="Apellido", max_length=150)
    dni = forms.CharField(label="DNI", max_length=20, required=False)
    genero = forms.ChoiceField(
        label="Género",
        choices=(("", "Sin especificar"), *GENERO_CHOICES),
        required=False,
    )
    telefono = forms.CharField(
        label="Teléfono",
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
    )
    fechaNacimiento = forms.DateField(
        label="Fecha de nacimiento",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )

    # Anonymous public booking; the staff form overrides it.
    es_reserva_publica = True
    # Optional data only collected by the staff form.
    CAMPOS_SOLO_STAFF = ("dni", "genero", "fechaNacimiento")
    # Fields of the new patient (all of them, staff form).
    CAMPOS_PACIENTE_NUEVO = (
        "email", "nombre", "apellido", "dni", "genero", "telefono",
        "fechaNacimiento",
    )
    CAMPOS_OBLIGATORIOS_STAFF = ("email", "nombre", "apellido", "telefono")

    def __init__(self, *args, psicologo=None, **kwargs):
        self.psicologo = psicologo
        super().__init__(*args, **kwargs)
        self._configurar_campos_paciente()

    def _configurar_campos_paciente(self):
        """Adapt the patient fields to the public or the staff form."""
        if self.es_reserva_publica:
            for field_name in self.CAMPOS_SOLO_STAFF:
                self.fields.pop(field_name, None)
            self.fields["email"].widget.attrs.setdefault("autocomplete", "email")
            self.fields["nombre"].widget.attrs.setdefault("autocomplete", "given-name")
            self.fields["apellido"].widget.attrs.setdefault("autocomplete", "family-name")
            return

        # Staff: the new-patient block is only one of two options (the other
        # is picking a patient of the roster), so no field is required in the
        # HTML; clean() enforces them when the new-patient option is chosen.
        for field_name in self.CAMPOS_OBLIGATORIOS_STAFF:
            self.fields[field_name].required = False

    def valida_paciente_nuevo(self):
        """Whether the submitted data must be validated as a new patient."""
        return True

    @staticmethod
    def _validar_texto_de_una_linea(valor):
        """Reject control characters (line breaks, tabs, NUL...) in a name."""
        # C*: control/format chars (\r, \n, \t, NUL...); Zl/Zp: U+2028/U+2029.
        if any(
            unicodedata.category(caracter)[0] == "C"
            or unicodedata.category(caracter) in ("Zl", "Zp")
            for caracter in valor
        ):
            raise forms.ValidationError(
                "No puede contener saltos de línea ni caracteres de control."
            )
        return valor

    def clean_nombre(self):
        return self._validar_texto_de_una_linea(self.cleaned_data["nombre"])

    def clean_apellido(self):
        return self._validar_texto_de_una_linea(self.cleaned_data["apellido"])

    def clean_email(self):
        """Normalize the email; staff: reject one that already has an account.

        Public: never looked up here (any answer would reveal whether the
        email has an account); the service decides when confirming. Staff at
        their limit of new patients: not looked up either (the service
        rejects it with the limit's message), so the form cannot be used to
        keep checking emails once the professional cannot add anyone.
        """
        email = normalizar_email(self.cleaned_data["email"])
        if not email or not self.valida_paciente_nuevo() or self.es_reserva_publica:
            return email
        if self._al_limite_de_altas():
            return email
        if (
            self.psicologo is not None
            and self.psicologo.pacientes.filter(email__iexact=email).exists()
        ):
            raise forms.ValidationError(MENSAJE_PACIENTE_YA_EN_CARTERA)
        if existe_cuenta_con_email(email):
            # Another psychologist's patient, a professional or any other
            # account: same message, it never reveals which one.
            raise forms.ValidationError(MENSAJE_EMAIL_YA_REGISTRADO)
        return email

    def _al_limite_de_altas(self):
        """Staff at their limit of new patients (computed once per form).

        Then neither the email nor the DNI is looked up: the service rejects
        the sign-up with the limit's message, and the form cannot be used to
        keep checking which emails or DNIs have an account.
        """
        if not hasattr(self, "_al_limite_de_altas_cache"):
            self._al_limite_de_altas_cache = (
                self.psicologo is not None
                and not self.es_reserva_publica
                and bloqueo_limite_altas(self.psicologo) is not None
            )
        return self._al_limite_de_altas_cache

    def clean_dni(self):
        """Normalize the DNI (no dots, spaces nor hyphens; empty -> None)."""
        return normalizar_dni(self.cleaned_data.get("dni"))

    def clean(self):
        """Enforce the staff's mandatory fields and a free DNI."""
        cleaned_data = super().clean()
        if not self.valida_paciente_nuevo():
            return cleaned_data

        if not self.es_reserva_publica:
            for field_name in self.CAMPOS_OBLIGATORIOS_STAFF:
                if not cleaned_data.get(field_name) and field_name not in self.errors:
                    self.add_error(
                        field_name,
                        "Este campo es obligatorio para pacientes nuevos.",
                    )

        dni = cleaned_data.get("dni")
        if self._al_limite_de_altas():
            return cleaned_data
        if cleaned_data.get("email") and dni and Persona.objects.filter(
            dni=dni
        ).exists():
            self.add_error("dni", "Ya existe una cuenta con ese DNI.")
        return cleaned_data


class RadioConOpcionesDeshabilitadas(forms.RadioSelect):
    """Radio group where some options are disabled (with extra attributes).

    ``atributos_por_opcion``: ``{valor: {"disabled": True, ...}}``.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.atributos_por_opcion = {}

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        opcion = super().create_option(name, value, label, selected, index, subindex, attrs)
        opcion["attrs"].update(self.atributos_por_opcion.get(str(value), {}))
        return opcion


COBRO_NO = "no"
COBRO_SI = "si"


class DatosTurnoForm(forms.Form):
    """Date, time, modality, status and price of a staff appointment.

    Validates past times, overlaps with other appointments and blocks. Used
    as is to edit an appointment (its patient cannot be changed) and as the
    base of ``TurnoForm`` to create one.

    "Cobro" ("Sin cobrar" / "Cobrar para confirmar ($X)"): only with a
    ``psicologo``. Its initial value is the configuration's
    ``cobrar_turnos_del_profesional`` (or the appointment's, when editing).
    The "cobrar" option is disabled, with the reason (``cobro_motivo``),
    when it cannot be charged (``services.cobro_para_confirmar``), except
    when the only reason is a price of 0 (the price sent decides). When the
    amount depends on the price the label says "según el precio del turno"
    and ``cobro_calculo`` lets turnos.js recalculate it. With a status other
    than "Sin confirmar" "cobrar" is never the default and
    ``cobro_solo_sin_confirmar`` shows a hint. An
    appointment that already has an approved or in-process payment shows
    it as text (``cobro_bloqueado``) and the field is removed. Everything
    is validated again here (never trusting the POST) and once more under
    the lock (``guardar_turno_con_paciente``). ``cleaned_data`` gets
    ``cobro_para_confirmar`` (absent when the field is not there).
    """

    cobro = forms.ChoiceField(
        label="Cobro",
        choices=((COBRO_NO, "Sin cobrar"), (COBRO_SI, "Cobrar para confirmar")),
        widget=RadioConOpcionesDeshabilitadas,
        required=False,
    )

    fecha = forms.DateField(
        label="Fecha",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    hora = forms.TimeField(
        label="Hora",
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        input_formats=["%H:%M", "%H:%M:%S"],
    )
    modalidad = forms.ChoiceField(
        label="Modalidad",
        choices=Turno.MODALIDAD_CHOICES,
    )
    estado = forms.ChoiceField(
        label="Estado",
        choices=(
            (Turno.ESTADO_PENDIENTE, "Sin confirmar"),
            (Turno.ESTADO_CONFIRMADO, "Confirmado"),
            (Turno.ESTADO_CANCELADO, "Cancelado"),
            (Turno.ESTADO_REALIZADO, "Asistió"),
            (Turno.ESTADO_AUSENTE, "Ausente"),
        ),
        initial=Turno.ESTADO_PENDIENTE,
    )
    precio = forms.DecimalField(
        label="Precio ($)",
        max_digits=10,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "min": "0", "placeholder": "0.00"}
        ),
    )

    def __init__(self, *args, psicologo=None, instancia=None, **kwargs):
        """Prefill the appointment's current values when editing."""
        if instancia is None:
            instancia = kwargs.pop("instance", None)
        self.instancia = instancia
        self.psicologo = psicologo
        if instancia is not None:
            initial = kwargs.setdefault("initial", {})
            initial.setdefault("fecha", instancia.fecha)
            initial.setdefault("hora", instancia.hora)
            initial.setdefault("modalidad", instancia.modalidad)
            initial.setdefault("estado", instancia.estado)
            initial.setdefault("precio", instancia.precio)
        super().__init__(*args, **kwargs)
        self._configurar_cobro()

    def _configurar_cobro(self):
        """Labels, initial value and availability of "Cobro" (see the class docstring)."""
        self.cobro_monto = None
        self.cobro_motivo = None
        self.cobro_bloqueado = None
        self.cobro_calculo = None
        self.cobro_solo_sin_confirmar = False
        if self.psicologo is None:
            del self.fields["cobro"]
            return
        if self.instancia is not None:
            estado_cobro = estado_cobro_turno(self.instancia)
            if estado_cobro in ESTADOS_PAGO_COBRO_CERRADO:
                self.cobro_bloqueado = estado_cobro
                del self.fields["cobro"]
                return
        datos_cobro = config_y_cuenta_de_cobro(self.psicologo)
        configuracion = datos_cobro[0]
        # "Sin confirmar" is the only status that can charge: with another one
        # the hint is shown and "cobrar" is never the default (turnos.js also
        # switches to "Sin cobrar" when the status changes).
        estado = self["estado"].value()
        self.cobro_solo_sin_confirmar = bool(estado) and estado != Turno.ESTADO_PENDIENTE
        if self.instancia is not None:
            precio = self.instancia.precio
            ya_cobra = self.instancia.cobro_para_confirmar
            inicial = COBRO_SI if ya_cobra else COBRO_NO
        else:
            precio = self.initial.get("precio", self.psicologo.precio_turno)
            ya_cobra = False
        if self.is_bound:
            # Re-rendered with errors: the label shows the amount of the
            # price that was sent, only if it is a valid price (same field
            # validation: digits, decimals, >= 0). Otherwise the initial one;
            # the field shows its own error.
            try:
                enviado = self.fields["precio"].clean(self["precio"].value())
            except forms.ValidationError:
                enviado = None
            if enviado is not None:
                precio = enviado
        if self.instancia is None:
            inicial = (
                COBRO_SI
                if configuracion.cobrar_turnos_del_profesional
                and not self.cobro_solo_sin_confirmar
                else COBRO_NO
            )
        try:
            self.cobro_monto, self.cobro_motivo = cobro_para_confirmar(
                self.psicologo, precio, datos_cobro
            )
        except (InvalidOperation, ValueError, TypeError):
            # An initial price out of range (should not happen): as price 0.
            self.cobro_monto, self.cobro_motivo = None, MENSAJE_COBRO_PRECIO_CERO
        # A price of 0 does not disable the option: the price typed in the
        # form decides (``_clean_cobro``). An incomplete configuration does
        # (``MENSAJE_COBRO_CONFIG_INCOMPLETA``).
        solo_por_precio = self.cobro_motivo == MENSAJE_COBRO_PRECIO_CERO
        if solo_por_precio:
            self.cobro_motivo = None
        # The amount of a payment already created (the patient opened the
        # link) is fixed: shown as is, never recalculated.
        monto_fijado = None
        if ya_cobra:
            monto_fijado = (
                self.instancia.pagos.filter(
                    estado__in=ESTADOS_PAGO_INICIABLES, es_adicional=False
                )
                .order_by("-creado_en", "-pk")
                .values_list("monto", flat=True)
                .first()
            )
        if monto_fijado is not None:
            self.cobro_monto, self.cobro_motivo, solo_por_precio = monto_fijado, None, False
        # The amount depends on the price typed (percentage, total, or a
        # fixed deposit capped at the price): the label says so and
        # turnos.js recalculates it (``cobro_calculo``) when the price changes.
        segun_precio = monto_fijado is None and (
            configuracion.modo in (
                ConfiguracionCobro.MODO_SENA_PORCENTAJE, ConfiguracionCobro.MODO_TOTAL,
            ) or (
                configuracion.modo == ConfiguracionCobro.MODO_SENA_FIJA
                and self.cobro_monto != configuracion.monto_fijo
            )
        )
        self.cobro_calculo = None
        if monto_fijado is None and (self.cobro_monto is not None or solo_por_precio):
            self.cobro_calculo = {
                "modo": configuracion.modo,
                "fijo": "" if configuracion.monto_fijo is None else str(configuracion.monto_fijo),
                "porcentaje": (
                    "" if configuracion.porcentaje is None else str(configuracion.porcentaje)
                ),
            }
        campo = self.fields["cobro"]
        etiqueta = "Cobrar para confirmar"
        if self.cobro_monto is not None:
            sufijo = ", según el precio del turno" if segun_precio else ""
            etiqueta += f" ({formato_pesos_ui(self.cobro_monto)}{sufijo})"
        elif solo_por_precio:
            etiqueta += " (según el precio del turno)"
        campo.choices = ((COBRO_NO, "Sin cobrar"), (COBRO_SI, etiqueta))
        if self.cobro_monto is None and not solo_por_precio and not ya_cobra:
            # Not available: the option is shown disabled with the reason.
            inicial = COBRO_NO
            campo.widget.atributos_por_opcion = {
                COBRO_SI: {
                    "disabled": True,
                    "aria-describedby": f"{self['cobro'].auto_id}-motivo",
                },
            }
        self.initial["cobro"] = inicial

    @property
    def meses_selector(self):
        """First and last month (first days) the date picker may request.

        Same range the availability endpoint accepts: it also includes the
        month of the appointment being edited, even if it is out of range.
        """
        fecha = self.instancia.fecha if self.instancia is not None else None
        return rango_meses_selector(fecha)

    def clean_fecha(self):
        """Reject absurd dates (year 9999 overflows the aware datetimes)."""
        fecha = self.cleaned_data["fecha"]
        if not FECHA_MINIMA <= fecha <= FECHA_MAXIMA:
            raise forms.ValidationError(
                f"Elegí una fecha entre el {FECHA_MINIMA:%d/%m/%Y} y el "
                f"{FECHA_MAXIMA:%d/%m/%Y}."
            )
        return fecha

    def clean(self):
        """Reject past dates and overlapping active appointments."""
        cleaned_data = super().clean()
        fecha = cleaned_data.get("fecha")
        hora = cleaned_data.get("hora")
        estado = cleaned_data.get("estado")

        horario_modificado = self.instancia is None or (
            fecha != self.instancia.fecha or hora != self.instancia.hora
        )
        if (
            fecha
            and hora
            and horario_modificado
            and fecha_hora_esta_en_pasado(fecha, hora)
        ):
            self.add_error(
                "fecha",
                "No se pueden agendar turnos en una fecha u hora pasada.",
            )

        if self.psicologo and fecha and hora and estado:
            duracion = (
                self.instancia.duracion_minutos
                if self.instancia is not None and not horario_modificado
                else self.psicologo.duracion_turno_minutos
            )
            if hay_conflicto_horario(
                self.psicologo,
                fecha,
                hora,
                excluir_turno_id=self.instancia.pk if self.instancia else None,
                estado=estado,
                duracion_minutos=duracion,
            ):
                # add_error (not raise): subclasses still validate their
                # own fields after this.
                self.add_error(
                    None, "Ese horario se superpone con otro turno reservado."
                )
            # An appointment that was already there when the block was created
            # keeps its time; only new times inside a block are rejected.
            elif horario_modificado and estado != Turno.ESTADO_CANCELADO:
                bloqueo = bloqueo_en_horario(self.psicologo, fecha, hora, duracion)
                if bloqueo is not None:
                    self.add_error("hora", mensaje_horario_bloqueado(bloqueo))

        self._clean_cobro(cleaned_data)
        return cleaned_data

    def _clean_cobro(self, cleaned_data):
        """Validate "Cobro" on the server: status "Sin confirmar" and availability."""
        if "cobro" not in self.fields:
            cleaned_data.pop("cobro_para_confirmar", None)
            return
        cobra = cleaned_data.get("cobro") == COBRO_SI
        cleaned_data["cobro_para_confirmar"] = cobra
        ya_cobra = self.instancia is not None and self.instancia.cobro_para_confirmar
        estado = cleaned_data.get("estado")
        if not cobra:
            # Moving it discards its stored link (``guardar_turno_con_paciente``).
            mismo_horario = ya_cobra and (
                cleaned_data.get("fecha"), cleaned_data.get("hora")
            ) == (self.instancia.fecha, self.instancia.hora)
            if (
                mismo_horario
                and estado == Turno.ESTADO_PENDIENTE
                and tiene_link_de_pago_activo(self.instancia)
            ):
                self.add_error("cobro", MENSAJE_COBRO_LINK_ACTIVO)
            return
        cancela_uno_con_cobro = ya_cobra and estado == Turno.ESTADO_CANCELADO
        if estado and estado != Turno.ESTADO_PENDIENTE and not cancela_uno_con_cobro:
            self.add_error("cobro", MENSAJE_COBRO_SOLO_SIN_CONFIRMAR)
            return
        if ya_cobra:
            return
        precio = cleaned_data.get("precio")
        if precio is None:
            return
        _monto, motivo = cobro_para_confirmar(self.psicologo, precio)
        if motivo:
            self.add_error("cobro", motivo)


class EditarTurnoForm(DatosTurnoForm):
    """Edit an appointment: everything but its patient, which is fixed."""

    def __init__(self, *args, instancia, **kwargs):
        super().__init__(*args, instancia=instancia, **kwargs)


class PacienteDeCarteraField(forms.ModelChoiceField):
    """Select of the roster showing "Apellido, Nombre — email"."""

    def label_from_instance(self, obj):
        nombre = ", ".join(parte for parte in (obj.last_name, obj.first_name) if parte)
        return f"{nombre or obj.username} — {obj.email}"


class TurnoForm(DatosPacienteForm, DatosTurnoForm):
    """Create a staff appointment for an existing or a new patient.

    ``modo_paciente`` picks one of two separate paths:

    - ``existente``: ``paciente`` is chosen from the psychologist's roster
      (a pk outside it is an invalid choice); their data is never touched.
    - ``nuevo``: the patient fields create a new account. An email that
      already has an account is rejected (see ``DatosPacienteForm``).

    The fields of the option not chosen are ignored.
    """

    es_reserva_publica = False

    MODO_EXISTENTE = "existente"
    MODO_NUEVO = "nuevo"
    MODO_PACIENTE_CHOICES = (
        (MODO_EXISTENTE, "Paciente existente"),
        (MODO_NUEVO, "Paciente nuevo"),
    )

    modo_paciente = forms.ChoiceField(
        label="Paciente",
        choices=MODO_PACIENTE_CHOICES,
        widget=forms.RadioSelect,
        error_messages={"required": "Elegí si es un paciente existente o nuevo."},
    )
    paciente = PacienteDeCarteraField(
        label="Paciente de tu cartera",
        queryset=Paciente.objects.none(),
        required=False,
        empty_label="Elegí un paciente",
        error_messages={
            "invalid_choice": "Elegí un paciente de tu cartera.",
        },
    )

    # Repetición (sesiones recurrentes). "No se repite" = un turno suelto.
    REPETIR_NO = "no"
    REPETIR_CHOICES = ((REPETIR_NO, "No se repite"), *Serie.FRECUENCIA_CHOICES)
    TERMINA_CHOICES = (
        (TERMINA_FECHA, "En una fecha"),
        (TERMINA_SESIONES, "Después de N sesiones"),
        (TERMINA_NUNCA, "Sin fin"),
    )

    repetir = forms.ChoiceField(
        label="Repetir",
        choices=REPETIR_CHOICES,
        required=False,
        initial=REPETIR_NO,
    )
    termina = forms.ChoiceField(
        label="Termina",
        choices=TERMINA_CHOICES,
        required=False,
        initial=TERMINA_SESIONES,
        widget=forms.RadioSelect,
    )
    fecha_fin = forms.DateField(
        label="Última fecha",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    sesiones = forms.IntegerField(
        label="Cantidad de sesiones",
        required=False,
        min_value=2,
        max_value=MAX_SESIONES_SERIE,
        initial=8,
        widget=forms.NumberInput(attrs={"min": "2", "max": str(MAX_SESIONES_SERIE)}),
    )

    def __init__(self, *args, psicologo, **kwargs):
        # DatosTurnoForm.__init__ stores psicologo/instancia and builds the
        # form; then the patient fields are configured for staff.
        DatosTurnoForm.__init__(self, *args, psicologo=psicologo, **kwargs)
        self._configurar_campos_paciente()

        cartera = psicologo.pacientes.order_by("last_name", "first_name", "pk")
        self.fields["paciente"].queryset = cartera
        self.cartera_vacia = not cartera.exists()

        if self.is_bound:
            modo = self.data.get(self.add_prefix("modo_paciente"))
        else:
            modo = self.initial.get("modo_paciente") or (
                self.MODO_NUEVO if self.cartera_vacia else self.MODO_EXISTENTE
            )
            self.initial["modo_paciente"] = modo
        self.modo_paciente = (
            modo if modo in dict(self.MODO_PACIENTE_CHOICES) else None
        )

    def valida_paciente_nuevo(self):
        return self.modo_paciente == self.MODO_NUEVO

    def clean(self):
        """Keep only the data of the chosen patient option."""
        cleaned_data = super().clean()
        if self.modo_paciente == self.MODO_EXISTENTE:
            ignorados = self.CAMPOS_PACIENTE_NUEVO
            if cleaned_data.get("paciente") is None and "paciente" not in self.errors:
                self.add_error("paciente", "Elegí un paciente de tu cartera.")
        elif self.modo_paciente == self.MODO_NUEVO:
            ignorados = ("paciente",)
        else:
            ignorados = (*self.CAMPOS_PACIENTE_NUEVO, "paciente")
        for field_name in ignorados:
            self._errors.pop(field_name, None)
            cleaned_data.pop(field_name, None)
        self._clean_repeticion(cleaned_data)
        return cleaned_data

    @property
    def es_serie(self):
        """Whether the submitted appointment repeats (creates a ``Serie``)."""
        return (self.cleaned_data.get("repetir") or self.REPETIR_NO) != self.REPETIR_NO

    def _clean_repeticion(self, cleaned_data):
        """Validate "Repetir"/"Termina"; plan the dates (``self.fechas_serie``)."""
        self.fechas_serie = []
        repetir = cleaned_data.get("repetir") or self.REPETIR_NO
        cleaned_data["repetir"] = repetir
        if repetir == self.REPETIR_NO:
            for campo in ("termina", "fecha_fin", "sesiones"):
                self._errors.pop(campo, None)
                cleaned_data.pop(campo, None)
            return
        # "Cobrar para confirmar" no aplica a las series (en esta versión):
        # el campo se ignora.
        self._errors.pop("cobro", None)
        cleaned_data["cobro"] = COBRO_NO
        cleaned_data["cobro_para_confirmar"] = False
        if cleaned_data.get("estado") not in (
            Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO,
        ):
            self.add_error(
                "estado",
                "Las sesiones de una serie se agendan sin confirmar o confirmadas.",
            )
        termina = cleaned_data.get("termina")
        if not termina:
            if "termina" not in self.errors:
                self.add_error("termina", "Elegí cuándo termina la serie.")
            return
        ignorar = {"fecha_fin", "sesiones"} - {
            {TERMINA_FECHA: "fecha_fin", TERMINA_SESIONES: "sesiones"}.get(termina)
        }
        for campo in ignorar:
            self._errors.pop(campo, None)
            cleaned_data[campo] = None
        fecha = cleaned_data.get("fecha")
        # Bounded dates: a year 9999 would overflow the date arithmetic.
        maxima = fecha_maxima_serie()
        if fecha is not None and fecha > maxima:
            self.add_error("fecha", mensaje_fecha_maxima_serie())
            return
        if termina == TERMINA_FECHA:
            fecha_fin = cleaned_data.get("fecha_fin")
            if fecha_fin is None:
                if "fecha_fin" not in self.errors:
                    self.add_error("fecha_fin", "Indicá la última fecha de la serie.")
                return
            if fecha_fin > maxima:
                self.add_error("fecha_fin", mensaje_fecha_maxima_serie())
                return
            if fecha and fecha_fin <= fecha:
                self.add_error(
                    "fecha_fin", "La última fecha tiene que ser posterior a la primera sesión."
                )
                return
        elif termina == TERMINA_SESIONES and cleaned_data.get("sesiones") is None:
            if "sesiones" not in self.errors:
                self.add_error("sesiones", "Indicá cuántas sesiones.")
            return
        if fecha is None:
            return
        try:
            self.fechas_serie, _fin, _hasta = planificar_serie(
                repetir,
                fecha,
                termina,
                fecha_fin=cleaned_data.get("fecha_fin"),
                sesiones=cleaned_data.get("sesiones"),
            )
        except SerieDemasiadoLarga as exc:
            self.add_error(
                "fecha_fin" if termina == TERMINA_FECHA else "sesiones", str(exc)
            )
        except (ValueError, OverflowError) as exc:
            # Out of range or no session at all: a form error, never a 500.
            self.fechas_serie = []
            self.add_error(
                "fecha_fin" if termina == TERMINA_FECHA else "fecha", str(exc)
            )

    @property
    def paciente_elegido(self):
        """The roster patient chosen (existing mode), else ``None``."""
        if self.modo_paciente != self.MODO_EXISTENTE:
            return None
        return self.cleaned_data.get("paciente")


class ReservaDiaHoraForm(forms.Form):
    """Select a free slot of one psychologist's public agenda.

    The psychologist comes from the URL (``/agenda/<slug>/``), never from the
    submitted data, so a booking cannot be redirected to another agenda.
    """

    fecha = forms.DateField(
        label="Día",
        widget=forms.HiddenInput,
        input_formats=["%Y-%m-%d"],
    )
    hora = forms.ChoiceField(
        label="Horario",
        choices=(),
        error_messages={
            "required": "Elegí un horario.",
            "invalid_choice": "Ese horario ya no está disponible.",
        },
    )
    modalidad = forms.ChoiceField(
        label="Modalidad",
        choices=Turno.MODALIDAD_CHOICES,
        widget=forms.RadioSelect,
        error_messages={"required": "Elegí si la sesión es presencial o virtual."},
    )

    def __init__(self, *args, psicologo, **kwargs):
        """Populate time choices from the psychologist's free slots that day.

        Only needed to validate a submission: the page renders the slot
        buttons from the availability the view already computed.
        """
        super().__init__(*args, **kwargs)
        self.psicologo = psicologo
        if not self.is_bound:
            return
        fecha = self.data.get(self.add_prefix("fecha"))
        if isinstance(fecha, str):
            try:
                fecha = date.fromisoformat(fecha)
            except ValueError:
                fecha = None
        desde, hasta = ventana_agenda_publica()
        if isinstance(fecha, date) and desde <= fecha <= hasta:
            self.fields["hora"].choices = [
                (slot.strftime("%H:%M"), slot.strftime("%H:%M"))
                for slot in horarios_disponibles(psicologo, fecha)
            ]

    def clean_fecha(self):
        """Only days inside the public agenda window can be booked."""
        fecha = self.cleaned_data["fecha"]
        desde, hasta = ventana_agenda_publica()
        if not desde <= fecha <= hasta:
            raise forms.ValidationError("Elegí un día dentro de la agenda.")
        return fecha

    def clean(self):
        """Convert the chosen slot to a time and reject past ones."""
        cleaned_data = super().clean()
        fecha = cleaned_data.get("fecha")
        hora_value = cleaned_data.get("hora")
        if not (fecha and hora_value):
            return cleaned_data

        hora = time.fromisoformat(hora_value)
        if fecha_hora_esta_en_pasado(fecha, hora):
            self.add_error("hora", "Elegí una fecha y hora futuras.")
        else:
            cleaned_data["hora"] = hora
        return cleaned_data


SLUG_REGEX = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SlugAgendaForm(forms.Form):
    """Edit the identifier of the psychologist's public agenda link."""

    slug = forms.CharField(
        label="Identificador del link",
        min_length=3,
        max_length=SLUG_MAX_LENGTH,
        help_text="Solo minúsculas, números y guiones (por ejemplo: ana-perez).",
    )

    def __init__(self, *args, psicologo, **kwargs):
        super().__init__(*args, **kwargs)
        self.psicologo = psicologo

    def clean_slug(self):
        """Lowercase, validate the format and check it is not taken."""
        slug = self.cleaned_data["slug"].strip().lower()
        if not SLUG_REGEX.match(slug):
            raise forms.ValidationError(
                "Usá solo letras minúsculas sin acentos, números y guiones "
                "(sin guiones al principio, al final ni repetidos)."
            )
        if Psicologo.objects.filter(slug=slug).exclude(pk=self.psicologo.pk).exists():
            raise forms.ValidationError("Ese link ya está en uso por otro profesional.")
        return slug


class ConfiguracionTurnosForm(forms.Form):
    """Validate a psychologist's session duration, price and change limit.

    ``horas_limite_cambios`` may be missing from the POST (older clients):
    then the current value is kept.
    """

    duracion_turno_minutos = forms.IntegerField(
        label="Duración de cada turno (minutos)",
        min_value=1,
        max_value=1440,
    )
    precio_turno = forms.DecimalField(
        label="Precio por turno ($)",
        max_digits=10,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
    )
    horas_limite_cambios = forms.IntegerField(
        label="Cancelación o cambio online hasta (horas antes del turno)",
        min_value=0,
        max_value=HORAS_LIMITE_CAMBIOS_MAX,
        required=False,
        help_text=(
            "Tus pacientes pueden cancelar o cambiar el horario desde \"Mis turnos\" "
            "hasta esta cantidad de horas antes (0 = hasta que empieza el turno). "
            f"Máximo {HORAS_LIMITE_CAMBIOS_MAX} (una semana)."
        ),
    )


class ObraSocialForm(forms.Form):
    """Name of one of the psychologist's own health insurances (new or renamed).

    Unique per psychologist ignoring case and extra spaces; the service
    (``crear_obra_social`` / ``renombrar_obra_social``) checks it again.
    """

    nombre = forms.CharField(
        label="Nombre",
        max_length=ObraSocialProfesional._meta.get_field("nombre").max_length,
        widget=forms.TextInput(attrs={"placeholder": "Ej.: OSDE, IOMA, Particular"}),
        error_messages={"required": "Escribí el nombre de la obra social."},
    )

    def __init__(self, *args, psicologo, instancia=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.psicologo = psicologo
        self.instancia = instancia
        if instancia is not None:
            self.initial.setdefault("nombre", instancia.nombre)

    def clean_nombre(self):
        try:
            return validar_nombre_obra_social(
                self.psicologo,
                self.cleaned_data["nombre"],
                excluir_pk=self.instancia.pk if self.instancia else None,
            )
        except ObraSocialInvalida as exc:
            raise forms.ValidationError(str(exc)) from exc


class EtiquetaPacienteForm(forms.Form):
    """Health insurance (of the logged psychologist) to label a patient with.

    Empty = "Sin obra social". Another psychologist's id is an invalid
    choice: the queryset only has the psychologist's own.
    """

    obra_social = forms.ModelChoiceField(
        label="Obra social",
        queryset=ObraSocialProfesional.objects.none(),
        required=False,
        empty_label="Sin obra social",
        error_messages={"invalid_choice": MENSAJE_OBRA_SOCIAL_NO_DISPONIBLE},
    )

    def __init__(self, *args, psicologo, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["obra_social"].queryset = ObraSocialProfesional.objects.filter(
            psicologo=psicologo
        )


class PacienteNuevoForm(DatosPacienteForm):
    """"Agregar paciente" of the patients page: a new patient, without a turno.

    The staff data of a new patient (``DatosPacienteForm``) plus, optionally,
    one of the psychologist's own health insurances. Prefixed ("paciente-")
    so its fields never clash with the health insurance form of the page.
    """

    es_reserva_publica = False

    obra_social = forms.ModelChoiceField(
        label="Obra social",
        queryset=ObraSocialProfesional.objects.none(),
        required=False,
        empty_label="Sin obra social",
        error_messages={"invalid_choice": MENSAJE_OBRA_SOCIAL_NO_DISPONIBLE},
    )

    def __init__(self, *args, psicologo, **kwargs):
        kwargs.setdefault("prefix", "paciente")
        super().__init__(*args, psicologo=psicologo, **kwargs)
        # Only this option exists here: the mandatory fields are required
        # in the HTML too (clean() enforces them anyway).
        for field_name in self.CAMPOS_OBLIGATORIOS_STAFF:
            self.fields[field_name].required = True
        self.fields["obra_social"].queryset = ObraSocialProfesional.objects.filter(
            psicologo=psicologo
        )


class CorregirEmailPacienteForm(forms.Form):
    """New email for a patient whose account was never used ("Corregir el mail").

    Only the format here: who can be corrected and whether the email is
    free is checked under the locks (``services.corregir_email_paciente``).
    """

    email = forms.EmailField(
        label="Mail correcto",
        max_length=254,
        error_messages={
            "required": "Escribí el mail correcto.",
            "invalid": "Escribí un mail válido, por ejemplo nombre@ejemplo.com.",
        },
    )

    def clean_email(self):
        return normalizar_email(self.cleaned_data["email"])


class ReprogramarTurnoForm(forms.Form):
    """New day, time and modality the patient picks to move their appointment.

    ``disponibilidad`` is ``services.horarios_para_reprogramar`` (computed
    by the view once for the page and the validation). The service checks
    everything again under the psychologist's lock.
    """

    fecha = forms.DateField(label="Día", widget=forms.HiddenInput, input_formats=["%Y-%m-%d"])
    hora = forms.ChoiceField(
        label="Horario",
        choices=(),
        error_messages={
            "required": "Elegí un horario.",
            "invalid_choice": "Ese horario ya no está disponible.",
        },
    )
    modalidad = forms.ChoiceField(
        label="Modalidad",
        choices=Turno.MODALIDAD_CHOICES,
        widget=forms.RadioSelect,
        error_messages={"required": "Elegí si la sesión es presencial o virtual."},
    )

    def __init__(self, *args, turno, disponibilidad, **kwargs):
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("modalidad", turno.modalidad)
        super().__init__(*args, **kwargs)
        self.turno = turno
        self.disponibilidad = disponibilidad
        if self.is_bound:
            try:
                fecha = date.fromisoformat(self.data.get(self.add_prefix("fecha")) or "")
            except (TypeError, ValueError):
                fecha = None
            self.fields["hora"].choices = [
                (hora.strftime("%H:%M"), hora.strftime("%H:%M"))
                for hora in disponibilidad.get(fecha, ())
            ]

    def clean_fecha(self):
        fecha = self.cleaned_data["fecha"]
        if fecha not in self.disponibilidad:
            raise forms.ValidationError("Elegí un día de la lista.")
        return fecha

    def clean(self):
        cleaned_data = super().clean()
        hora = cleaned_data.get("hora")
        if hora:
            cleaned_data["hora"] = time.fromisoformat(hora)
        fecha, modalidad = cleaned_data.get("fecha"), cleaned_data.get("modalidad")
        if fecha and hora and modalidad and (
            fecha, cleaned_data["hora"], modalidad
        ) == (self.turno.fecha, self.turno.hora, self.turno.modalidad):
            raise forms.ValidationError(
                "Elegiste el mismo día, horario y modalidad que ya tenías."
            )
        return cleaned_data


class PrecargaTurnoForm(forms.Form):
    """Validate the optional ``fecha``/``hora`` GET params of a new appointment.

    Used when the calendar links to the creation page; invalid values are
    simply ignored instead of breaking the page.
    """

    fecha = forms.DateField(required=False, input_formats=["%Y-%m-%d"])
    hora = forms.TimeField(required=False, input_formats=["%H:%M"])

    def valores_iniciales(self):
        """Return only the valid, present values as form initial data."""
        self.is_valid()
        return {
            campo: valor
            for campo in ("fecha", "hora")
            if campo not in self.errors
            and (valor := self.cleaned_data.get(campo)) is not None
        }


def rango_meses_selector(fecha_turno=None):
    """``meses_permitidos_selector`` widened to include ``fecha_turno``'s month."""
    minimo, maximo = meses_permitidos_selector()
    if fecha_turno is not None:
        mes_turno = fecha_turno.replace(day=1)
        minimo, maximo = min(minimo, mes_turno), max(maximo, mes_turno)
    return minimo, maximo


class DisponibilidadMesForm(forms.Form):
    """Validate the GET params of the psychologist's availability endpoint.

    ``mes`` is ``YYYY-MM`` inside ``meses_permitidos_selector``, widened to
    the month of the appointment being edited (``excluir``, its optional id),
    so an old appointment still loads its own month. ``turno_excluido`` is
    that appointment, or ``None`` if it is not one of the psychologist's
    (``excluir_inexistente`` is then True and the view answers 404).
    """

    mes = forms.RegexField(
        regex=r"^\d{4}-(0[1-9]|1[0-2])$",
        error_messages={"invalid": "Usá el formato AAAA-MM."},
    )
    excluir = forms.IntegerField(required=False, min_value=1)

    def __init__(self, *args, psicologo, **kwargs):
        super().__init__(*args, **kwargs)
        self.psicologo = psicologo
        self.turno_excluido = None
        self.excluir_inexistente = False

    def clean_mes(self):
        anio, mes = self.cleaned_data["mes"].split("-")
        return date(int(anio), int(mes), 1)

    def clean(self):
        cleaned_data = super().clean()
        excluir = cleaned_data.get("excluir")
        if excluir is not None:
            self.turno_excluido = turnos_reales().filter(
                pk=excluir, psicologo=self.psicologo
            ).first()
            self.excluir_inexistente = self.turno_excluido is None
        primer_dia = cleaned_data.get("mes")
        if primer_dia is not None:
            minimo, maximo = rango_meses_selector(
                self.turno_excluido.fecha if self.turno_excluido else None
            )
            if not minimo <= primer_dia <= maximo:
                self.add_error("mes", "Ese mes está fuera del rango permitido.")
        return cleaned_data


PASO_GRILLA_HORARIO_MINUTOS = 30
GRILLA_HORARIO = tuple(
    f"{minutos // 60:02d}:{minutos % 60:02d}"
    for minutos in range(0, 24 * 60, PASO_GRILLA_HORARIO_MINUTOS)
)
# Última opción de "Hasta": fin del día. Se guarda y muestra literal (23:59)
# porque horaFin es un TimeField y no puede valer 24:00; los servicios la
# interpretan como cualquier otra hora (un turno debe terminar <= 23:59).
FIN_DEL_DIA_HORARIO = "23:59"


def _hora_hhmm(valor):
    """Return ``valor`` (time or string) as "HH:MM", or None if unparseable."""
    if isinstance(valor, time):
        return valor.strftime("%H:%M")
    if isinstance(valor, str):
        for formato in ("%H:%M", "%H:%M:%S"):
            try:
                return datetime.strptime(valor.strip(), formato).strftime("%H:%M")
            except ValueError:
                continue
    return None


class SelectorHora(forms.Select):
    """``<select>`` of times; renders ``time`` values as "HH:MM" options.

    Used with a ``forms.TimeField``, so the server still parses and validates
    any time (the choices are only the UI, not a whitelist).
    """

    def format_value(self, value):
        """Match the stored/posted value against the "HH:MM" option values."""
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        hhmm = _hora_hhmm(value)
        if hhmm is not None:
            return [hhmm]
        return super().format_value(value)


class HorarioForm(forms.ModelForm):
    """Create or edit a weekly working block of the given psychologist.

    Start < end and non-overlap with the same day's blocks are validated in
    ``Horario.clean`` (run by the ModelForm), so admin and forms share it.

    "Desde"/"Hasta" are selects with a 30-minute grid (00:00 to 23:30);
    "Hasta" also offers 23:59 (end of the day). A current value off the grid
    (e.g. 09:15 when editing, or a posted value) is added as an extra option
    so it is shown selected and never lost.
    New blocks start at 09:00-13:00 (a typical morning shift).
    """

    INICIAL_NUEVO = {"horaInicio": time(9, 0), "horaFin": time(13, 0)}

    class Meta:
        model = Horario
        fields = ("dia_semana", "horaInicio", "horaFin")
        labels = {
            "dia_semana": "Día",
            "horaInicio": "Desde",
            "horaFin": "Hasta",
        }
        widgets = {
            "horaInicio": SelectorHora(),
            "horaFin": SelectorHora(),
        }

    def __init__(self, *args, psicologo, **kwargs):
        """Bind the block to its owner and build the time options."""
        super().__init__(*args, **kwargs)
        self.instance.psicologo = psicologo
        if self.instance.pk is None:
            for nombre, valor in self.INICIAL_NUEVO.items():
                self.initial.setdefault(nombre, valor)
        for nombre in ("horaInicio", "horaFin"):
            campo = self.fields[nombre]
            if self.is_bound:
                actual = _hora_hhmm(self.data.get(self.add_prefix(nombre)))
            else:
                actual = _hora_hhmm(self.get_initial_for_field(campo, nombre))
            opciones = set(GRILLA_HORARIO)
            if nombre == "horaFin":
                opciones.add(FIN_DEL_DIA_HORARIO)
            if actual:
                opciones.add(actual)
            campo.widget.choices = [(hora, hora) for hora in sorted(opciones)]


class BloqueoForm(forms.Form):
    """Create or edit a block of the agenda (day off, vacation, absence).

    Two modes:

    - ``dias``: from ``fecha_desde`` to ``fecha_hasta`` inclusive, stored as
      00:00 (local) of the first day to 00:00 of the day after the last one.
    - ``horas``: one ``fecha`` from ``hora_desde`` to ``hora_hasta``. An end
      time earlier than the start means it ends the next day (e.g. 22:00 to
      02:00); 00:00 as end means midnight.

    Active appointments overlapping the block are listed in
    ``turnos_afectados`` and require the explicit confirmation checkbox. The
    hidden ``turnos_confirmados`` carries the ids the psychologist saw, so if
    another appointment is booked meanwhile it has to be confirmed again.
    """

    MODO_DIAS = "dias"
    MODO_HORAS = "horas"
    MODO_CHOICES = (
        (MODO_DIAS, "Días completos"),
        (MODO_HORAS, "Rango horario"),
    )

    modo = forms.ChoiceField(
        label="Tipo de bloqueo",
        choices=MODO_CHOICES,
        initial=MODO_DIAS,
        widget=forms.RadioSelect,
    )
    fecha_desde = forms.DateField(
        label="Desde el día",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    fecha_hasta = forms.DateField(
        label="Hasta el día (inclusive)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
        help_text="Vacío: solo el día de inicio.",
    )
    fecha = forms.DateField(
        label="Día",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        input_formats=["%Y-%m-%d"],
    )
    hora_desde = forms.TimeField(
        label="Desde",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        input_formats=["%H:%M"],
    )
    hora_hasta = forms.TimeField(
        label="Hasta",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        input_formats=["%H:%M"],
        help_text="Si es anterior a la hora de inicio, termina al día siguiente.",
    )
    motivo = forms.CharField(
        label="Motivo (opcional, solo lo ves vos)",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Vacaciones, feriado, congreso..."}),
    )
    confirmar_turnos_afectados = forms.BooleanField(
        label="Guardar igual (los turnos quedan como están)",
        required=False,
    )
    turnos_confirmados = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, psicologo, instancia=None, **kwargs):
        """Prefill the right mode from an existing block."""
        self.psicologo = psicologo
        self.instancia = instancia
        if instancia is not None:
            initial = kwargs.setdefault("initial", {})
            inicio, fin = instancia.inicio_local, instancia.fin_local
            initial.setdefault("motivo", instancia.motivo)
            if instancia.todo_el_dia:
                initial.setdefault("modo", self.MODO_DIAS)
                initial.setdefault("fecha_desde", inicio.date())
                initial.setdefault("fecha_hasta", instancia.ultimo_dia)
                initial.setdefault("fecha", inicio.date())
            else:
                initial.setdefault("modo", self.MODO_HORAS)
                initial.setdefault("fecha", inicio.date())
                initial.setdefault("hora_desde", inicio.time())
                initial.setdefault("hora_hasta", fin.time())
                initial.setdefault("fecha_desde", inicio.date())
        super().__init__(*args, **kwargs)
        self.turnos_afectados = []

    @property
    def ids_turnos_afectados(self):
        """Comma separated ids for the hidden confirmation field."""
        return ",".join(str(turno.pk) for turno in self.turnos_afectados)

    def clean_turnos_confirmados(self):
        """Parse the ids; anything malformed is ignored (asks again)."""
        valor = self.cleaned_data.get("turnos_confirmados") or ""
        return {int(parte) for parte in valor.split(",") if parte.strip().isdigit()}

    def _fecha_en_rango(self, campo):
        """Reject absurd dates (year 1 or 9999 overflow the aware datetimes)."""
        valor = self.cleaned_data.get(campo)
        if valor is not None and not FECHA_MINIMA <= valor <= FECHA_MAXIMA:
            raise forms.ValidationError(
                f"Elegí una fecha entre el {FECHA_MINIMA:%d/%m/%Y} y el "
                f"{FECHA_MAXIMA:%d/%m/%Y}."
            )
        return valor

    def clean_fecha_desde(self):
        return self._fecha_en_rango("fecha_desde")

    def clean_fecha_hasta(self):
        return self._fecha_en_rango("fecha_hasta")

    def clean_fecha(self):
        return self._fecha_en_rango("fecha")

    def _requerido(self, campo):
        valor = self.cleaned_data.get(campo)
        if valor is None and campo not in self.errors:
            self.add_error(campo, "Este campo es obligatorio.")
        return valor

    def clean(self):
        """Build the aware ``inicio``/``fin`` and check affected appointments."""
        cleaned_data = super().clean()
        modo = cleaned_data.get("modo")
        inicio = fin = None
        if modo == self.MODO_DIAS:
            desde = self._requerido("fecha_desde")
            hasta = cleaned_data.get("fecha_hasta") or desde
            if desde and hasta:
                if hasta < desde:
                    self.add_error(
                        "fecha_hasta",
                        "El último día no puede ser anterior al primero.",
                    )
                else:
                    inicio = inicio_del_dia(desde)
                    fin = inicio_del_dia(hasta + timedelta(days=1))
        elif modo == self.MODO_HORAS:
            fecha = self._requerido("fecha")
            hora_desde = self._requerido("hora_desde")
            hora_hasta = self._requerido("hora_hasta")
            if fecha and hora_desde is not None and hora_hasta is not None:
                if hora_hasta == hora_desde:
                    self.add_error(
                        "hora_hasta",
                        "La hora de fin debe ser distinta de la de inicio.",
                    )
                else:
                    inicio = timezone.make_aware(datetime.combine(fecha, hora_desde))
                    dia_fin = fecha + timedelta(days=1) if hora_hasta < hora_desde else fecha
                    fin = timezone.make_aware(datetime.combine(dia_fin, hora_hasta))

        if inicio is None or fin is None or self.errors:
            return cleaned_data
        if inicio >= fin:
            raise forms.ValidationError("El fin del bloqueo debe ser posterior al inicio.")

        cleaned_data["inicio"] = inicio
        cleaned_data["fin"] = fin
        cleaned_data["todo_el_dia"] = modo == self.MODO_DIAS
        # Editing: only the appointments the new range adds need confirmation.
        self.turnos_afectados = turnos_nuevos_afectados(
            self.psicologo, inicio, fin, bloqueo_actual=self.instancia
        )
        ids = {turno.pk for turno in self.turnos_afectados}
        if ids and not (
            cleaned_data.get("confirmar_turnos_afectados")
            and ids <= cleaned_data.get("turnos_confirmados", set())
        ):
            raise forms.ValidationError(mensaje_turnos_afectados(len(ids)))
        return cleaned_data


class PrecargaBloqueoForm(forms.Form):
    """Validate the optional ``fecha`` GET param of the new-block shortcut."""

    fecha = forms.DateField(required=False, input_formats=["%Y-%m-%d"])

    def valores_iniciales(self):
        """Prefill both modes with the date, or nothing if it is invalid."""
        if not self.is_valid() or self.cleaned_data.get("fecha") is None:
            return {}
        fecha = self.cleaned_data["fecha"]
        return {"fecha_desde": fecha, "fecha": fecha}


MENSAJE_MATRICULA_EN_USO = "Esa matrícula ya está registrada."
MENSAJE_MATRICULA_INVALIDA = "Ingresá una matrícula válida (con letras o números)."
MENSAJE_DNI_EN_USO = "Ya existe una cuenta con ese DNI."


class _DatosProfesionalForm(forms.Form):
    """Name, surname, phone and license number of a psychologist profile.

    ``persona`` is the account being edited/completed: its own license
    number and DNI do not count as taken.
    """

    nombre = forms.CharField(label="Nombre", max_length=150)
    apellido = forms.CharField(label="Apellido", max_length=150)
    telefono = forms.CharField(
        label="Teléfono",
        max_length=20,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
    )
    matricula = forms.CharField(label="Matrícula", max_length=50)

    def __init__(self, *args, persona, **kwargs):
        self.persona = persona
        super().__init__(*args, **kwargs)

    def clean_nombre(self):
        return DatosPacienteForm._validar_texto_de_una_linea(
            self.cleaned_data["nombre"].strip()
        )

    def clean_apellido(self):
        return DatosPacienteForm._validar_texto_de_una_linea(
            self.cleaned_data["apellido"].strip()
        )

    def clean_telefono(self):
        telefono = self.cleaned_data["telefono"].strip()
        if not telefono:
            raise forms.ValidationError("Este campo es obligatorio.")
        return telefono

    def clean_matricula(self):
        """Normalize it and reject one used by another professional.

        Compared by ``clave_matricula`` (ignoring case, spaces, dots,
        hyphens and slashes), like the DB constraint.
        """
        matricula = normalizar_matricula(self.cleaned_data["matricula"])
        if not matricula:
            raise forms.ValidationError("Este campo es obligatorio.")
        clave = clave_matricula(matricula)
        if not clave:
            raise forms.ValidationError(MENSAJE_MATRICULA_INVALIDA)
        if (
            Psicologo.objects.filter(matricula_clave=clave)
            .exclude(pk=self.persona.pk)
            .exists()
        ):
            raise forms.ValidationError(MENSAJE_MATRICULA_EN_USO)
        return matricula


class PerfilPsicologoForm(_DatosProfesionalForm):
    """Edit the psychologist's own profile (the email is not editable here).

    Changing the name does NOT regenerate the public-agenda slug: a link
    already shared must keep working.
    """

    dni = forms.CharField(label="DNI", max_length=20, required=False)
    genero = forms.ChoiceField(
        label="Género",
        choices=(("", "Sin especificar"), *GENERO_CHOICES),
        required=False,
    )

    def __init__(self, *args, persona, **kwargs):
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("nombre", persona.first_name)
        initial.setdefault("apellido", persona.last_name)
        initial.setdefault("telefono", persona.telefono)
        initial.setdefault("matricula", persona.matricula)
        initial.setdefault("dni", persona.dni or "")
        initial.setdefault("genero", persona.genero)
        super().__init__(*args, persona=persona, **kwargs)

    def clean_dni(self):
        """Optional, but unique among all accounts if it is filled in."""
        dni = normalizar_dni(self.cleaned_data.get("dni"))
        if dni and Persona.objects.filter(dni=dni).exclude(pk=self.persona.pk).exists():
            raise forms.ValidationError(MENSAJE_DNI_EN_USO)
        return dni


class CompletarPerfilPsicologoForm(_DatosProfesionalForm):
    """Create the psychologist profile of an account that has none."""

    def __init__(self, *args, persona, **kwargs):
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("nombre", persona.first_name)
        initial.setdefault("apellido", persona.last_name)
        initial.setdefault("telefono", persona.telefono)
        super().__init__(*args, persona=persona, **kwargs)
