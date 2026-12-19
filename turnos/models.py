"""Database models for users, professional schedules, and appointments."""

import re
import uuid
from datetime import timedelta

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Lower
from django.core.validators import MaxValueValidator, MinValueValidator
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.text import slugify


def normalizar_email(email):
    """Normalize an email address (strip + lowercase) for storage and lookups."""
    return (email or "").strip().lower()


# Separadores que la gente tipea en un DNI ("40.404.040", "40 404 040", "40-404-040").
_SEPARADORES_DNI = re.compile(r"[.\s-]+")


def normalizar_dni(dni):
    """Return the DNI without dots, spaces nor hyphens, or None when empty.

    ``"40.404.040"`` and ``"40404040"`` are the same DNI for the UNIQUE.
    NULL never collides in UNIQUE, so an empty DNI is stored as NULL.
    """
    return _SEPARADORES_DNI.sub("", dni or "") or None


def normalizar_matricula(matricula):
    """Strip, collapse inner whitespace and uppercase a license number.

    ``" mn  1234 "`` -> ``"MN 1234"``. Stored this way, and unique
    case-insensitively and ignoring separators (``clave_matricula``).
    """
    return " ".join((matricula or "").split()).upper()


# Separadores que no distinguen matrículas ("MN 1234", "MN-1234", "MN1234").
_SEPARADORES_MATRICULA = re.compile(r"[\s./\\-]+")


def clave_matricula(matricula):
    """Uniqueness key of a license number: uppercase, without separators.

    Spaces, dots, hyphens and slashes are dropped, so ``"MN 1234"``,
    ``"mn-1234"`` and ``"MN1234"`` are the same license
    (``psicologo_matricula_clave_unica``). Empty when it has no letters or
    digits (the forms reject it).
    """
    return _SEPARADORES_MATRICULA.sub("", matricula or "").upper()


SLUG_MAX_LENGTH = 60
# Intentos de guardado si el slug auto-generado choca con uno creado en paralelo.
SLUG_REINTENTOS = 3
SLUG_ALFABETO_SUFIJO = "abcdefghijkmnpqrstuvwxyz23456789"
# Tope de Psicologo.horas_limite_cambios (una semana).
HORAS_LIMITE_CAMBIOS_MAX = 168


def slug_disponible(base, excluir_pk=None):
    """Return ``base`` (or ``base-2``, ``base-3``...) not used by another psychologist."""
    base = base[: SLUG_MAX_LENGTH - 4].strip("-")
    otros = Psicologo.objects.all()
    if excluir_pk is not None:
        otros = otros.exclude(pk=excluir_pk)
    usados = set(
        otros.filter(slug__startswith=base).values_list("slug", flat=True)
    )
    slug = base
    sufijo = 2
    while slug in usados:
        slug = f"{base}-{sufijo}"
        sufijo += 1
    return slug


def generar_slug_psicologo(psicologo):
    """Build a unique public-agenda slug from the psychologist's full name.

    Without a name (registration does not ask for it) a random suffix is used
    instead of the email, so the public link never exposes the address.
    """
    base = slugify(f"{psicologo.first_name} {psicologo.last_name}")
    if not base:
        base = f"profesional-{get_random_string(6, SLUG_ALFABETO_SUFIJO)}"
    return slug_disponible(base, excluir_pk=psicologo.pk)


# Dominio de los mails que reemplazan al de una cuenta dada de baja
# (``usuarios.bajas.email_de_baja``). Sin punto: no es un mail válido para los
# formularios, así que nadie puede registrarse con él. Nunca se le manda nada
# (``es_email_de_baja``, usado por cada punto de envío de mails).
DOMINIO_BAJA = "invalid"
SUFIJO_EMAIL_BAJA = f"@{DOMINIO_BAJA}"


def es_email_de_baja(email):
    """Whether ``email`` is the placeholder of a closed account (never emailed)."""
    return (email or "").strip().lower().endswith(SUFIJO_EMAIL_BAJA)


def destinatarios_validos(destinatarios):
    """``destinatarios`` without the placeholders of closed accounts (nor empty ones)."""
    return [d for d in destinatarios if d and not es_email_de_baja(d)]


class Persona(AbstractUser):
    """Shared authentication identity for patients and psychologists."""

    # first_name, last_name y username vienen de AbstractUser. El email se
    # redefine como obligatorio: es la credencial de inicio de sesión.
    email = models.EmailField("email", max_length=254)
    # Opcionales: la reserva pública solo pide nombre, apellido, email,
    # teléfono y contraseña. Vacío se guarda como NULL (ver save()).
    dni = models.CharField(max_length=20, unique=True, null=True, blank=True)
    genero = models.CharField(max_length=20, blank=True)
    telefono = models.CharField(max_length=20)
    # Baja de la cuenta (usuarios.bajas): sus datos personales se anonimizaron
    # y el acceso quedó bloqueado. Sus turnos y pagos se conservan.
    dado_de_baja_en = models.DateTimeField(null=True, blank=True, editable=False)

    # Cómo se muestra una cuenta dada de baja (Paciente y Psicologo tienen el suyo).
    TEXTO_DADO_DE_BAJA = "Cuenta dada de baja"

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                name="persona_email_unico_ci",
                violation_error_message="Ya existe una cuenta con ese email.",
            ),
        ]

    def clean(self):
        """Normalize the email and DNI before model validation."""
        super().clean()
        self.email = normalizar_email(self.email)
        self.dni = normalizar_dni(self.dni)

    def save(self, *args, **kwargs):
        """Always store the email normalized (lowercase) and an empty DNI as NULL."""
        self.email = normalizar_email(self.email)
        self.dni = normalizar_dni(self.dni)
        super().save(*args, **kwargs)

    def __str__(self):
        """Return the person's full name or username as a fallback.

        A closed account (baja) shows ``TEXTO_DADO_DE_BAJA`` ("Paciente dado
        de baja", "Profesional dado de baja"): its data was anonymized.
        """
        if self.dado_de_baja_en is not None:
            return self.TEXTO_DADO_DE_BAJA
        full_name = f"{self.first_name} {self.last_name}".strip()
        return full_name or self.username


class ObraSocial(models.Model):
    """Health insurance provider associated with a patient."""

    numero = models.CharField(max_length=20, primary_key=True)
    nombreObraSocial = models.CharField(max_length=100)

    def __str__(self):
        """Return the provider's display name."""
        return self.nombreObraSocial


class Paciente(Persona):
    """Patient profile extending the shared account identity."""

    fechaNacimiento = models.DateField(null=True, blank=True)
    obraSocial = models.ForeignKey(
        ObraSocial,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="paciente",
    )
    aporte = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )  # lo que la obra social le paga al profesional

    TEXTO_DADO_DE_BAJA = "Paciente dado de baja"


class Psicologo(Persona):
    """Psychologist profile and its patient roster."""

    # Normalizada al guardar (normalizar_matricula), como se muestra.
    matricula = models.CharField(max_length=50)
    # Calculada en save (clave_matricula): la unicidad ignora mayúsculas y
    # separadores. Quien guarde sin pasar por save() debe completarla.
    matricula_clave = models.CharField(max_length=50, editable=False)
    pacientes = models.ManyToManyField(
        Paciente,
        blank=True,
        related_name="psicologos",
    )
    duracion_turno_minutos = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(1440)],
    )
    precio_turno = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    # Identificador del link público de la agenda: /agenda/<slug>/.
    slug = models.SlugField(max_length=SLUG_MAX_LENGTH, unique=True)
    # Hasta cuántas horas antes del turno el paciente puede cancelarlo o
    # cambiarlo desde "Mis turnos" (0 = hasta que empieza). No aplica al
    # "No puedo ir" del mail de reconfirmación.
    horas_limite_cambios = models.PositiveSmallIntegerField(
        default=24,
        validators=[MaxValueValidator(HORAS_LIMITE_CAMBIOS_MAX)],
    )

    TEXTO_DADO_DE_BAJA = "Profesional dado de baja"

    class Meta:
        # Mismos nombres que heredaba sin Meta propio (de AbstractUser).
        verbose_name = "user"
        verbose_name_plural = "users"
        constraints = [
            models.UniqueConstraint(
                fields=("matricula_clave",),
                name="psicologo_matricula_clave_unica",
                violation_error_message="Esa matrícula ya está registrada.",
            ),
        ]

    def save(self, *args, **kwargs):
        """Normalize the license number; generate the slug on the first save.

        ``generar_slug_psicologo`` checks availability before inserting, so a
        concurrent registration with the same name can still take the slug
        first. Each attempt runs in its own savepoint; if the UNIQUE on
        ``slug`` fails, it retries with a random suffix (up to
        ``SLUG_REINTENTOS`` attempts). Any other IntegrityError is re-raised.
        """
        self.matricula = normalizar_matricula(self.matricula)
        self.matricula_clave = clave_matricula(self.matricula)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "matricula" in update_fields:
            kwargs["update_fields"] = {*update_fields, "matricula_clave"}
        if self.slug:
            return super().save(*args, **kwargs)

        self.slug = generar_slug_psicologo(self)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = {*update_fields, "slug"}
        # A rolled-back multi-table insert may leave the parent pk set on the
        # instance: restore it before retrying.
        pk_original = (self.id, self.persona_ptr_id)
        base = self.slug[: SLUG_MAX_LENGTH - 7].strip("-")
        for intento in range(1, SLUG_REINTENTOS + 1):
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                self.id, self.persona_ptr_id = pk_original
                slug_tomado = Psicologo.objects.filter(slug=self.slug)
                if pk_original[1] is not None:
                    slug_tomado = slug_tomado.exclude(pk=pk_original[1])
                if intento == SLUG_REINTENTOS or not slug_tomado.exists():
                    raise
                self.slug = f"{base}-{get_random_string(6, SLUG_ALFABETO_SUFIJO)}"


def normalizar_nombre_obra_social(nombre):
    """Strip and collapse inner whitespace: ``"  Obra   Social "`` -> ``"Obra Social"``."""
    return " ".join((nombre or "").split())


def clave_obra_social(nombre):
    """Uniqueness key of a psychologist's health insurance name.

    Normalized and case-folded, so ``"OSDE"``, ``" osde "`` and ``"Osde"``
    are the same one. Computed in Python (``casefold``) because SQLite's
    ``LOWER`` ignores non-ASCII letters.
    """
    return normalizar_nombre_obra_social(nombre).casefold()


class ObraSocialProfesional(models.Model):
    """A health insurance label defined by one psychologist.

    Only used to organize the psychologist's own patients (``FichaPaciente``);
    it has nothing to do with prices or billing. Each psychologist manages
    their own list: the same name may exist for several psychologists.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="obras_sociales"
    )
    # Normalizado al guardar (normalizar_nombre_obra_social).
    nombre = models.CharField(max_length=100)
    # Calculada en save (clave_obra_social): la unicidad por profesional
    # ignora mayúsculas y espacios sobrantes.
    nombre_clave = models.CharField(max_length=100, editable=False)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("nombre_clave", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("psicologo", "nombre_clave"),
                name="obra_social_profesional_nombre_unico",
                violation_error_message="Ya tenés una obra social con ese nombre.",
            ),
        ]

    def clean(self):
        """Normalize the name and refresh its uniqueness key."""
        super().clean()
        self.nombre = normalizar_nombre_obra_social(self.nombre)
        self.nombre_clave = clave_obra_social(self.nombre)

    def save(self, *args, **kwargs):
        """Always store the name normalized together with its key."""
        self.nombre = normalizar_nombre_obra_social(self.nombre)
        self.nombre_clave = clave_obra_social(self.nombre)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "nombre" in update_fields:
            kwargs["update_fields"] = {*update_fields, "nombre_clave"}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nombre


class FichaPaciente(models.Model):
    """What one psychologist records about one of their patients.

    A patient may see several psychologists: each one keeps their own
    ``FichaPaciente`` (and labels it with one of their own
    ``ObraSocialProfesional``). Deleting the health insurance leaves the
    patient without one.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="fichas_pacientes"
    )
    paciente = models.ForeignKey(
        Paciente, on_delete=models.CASCADE, related_name="fichas"
    )
    obra_social = models.ForeignKey(
        ObraSocialProfesional,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="fichas",
    )
    # Último mail de invitación para crear la contraseña que le mandó este
    # profesional ("Agregar paciente", "Reenviar invitación", "Corregir el
    # mail"): para la espera mínima entre reenvíos.
    invitacion_enviada_en = models.DateTimeField(null=True, blank=True)
    # Paciente que dio de baja su cuenta con notas clínicas de este
    # profesional (historia.services.conservar_historias_del_paciente): la
    # ficha no se borra (Ley 26.529, art. 18: la historia clínica se conserva)
    # y guarda cómo se identificaba al paciente ANTES de anonimizar su cuenta.
    # Vacíos mientras el paciente tenga su cuenta.
    baja_nombre = models.CharField(max_length=150, blank=True, editable=False)
    baja_apellido = models.CharField(max_length=150, blank=True, editable=False)
    baja_dni = models.CharField(max_length=20, blank=True, editable=False)
    baja_fecha_nacimiento = models.DateField(null=True, blank=True, editable=False)
    paciente_dado_de_baja_en = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("psicologo", "paciente"),
                name="ficha_paciente_unica_por_psicologo",
            ),
        ]

    @property
    def paciente_dado_de_baja(self):
        """Whether the patient closed their account (the file is read-only history)."""
        return self.paciente_dado_de_baja_en is not None

    def nombre_paciente(self):
        """How the professional identifies the patient (snapshot after a baja)."""
        if self.paciente_dado_de_baja:
            nombre = f"{self.baja_nombre} {self.baja_apellido}".strip()
            return nombre or Paciente.TEXTO_DADO_DE_BAJA
        return str(self.paciente)

    def dni_paciente(self):
        """The patient's DNI (snapshot after a baja), or ``""``."""
        if self.paciente_dado_de_baja:
            return self.baja_dni
        return self.paciente.dni or ""

    def fecha_nacimiento_paciente(self):
        """The patient's birth date (snapshot after a baja), or ``None``."""
        if self.paciente_dado_de_baja:
            return self.baja_fecha_nacimiento
        return self.paciente.fechaNacimiento

    def clean(self):
        """The health insurance must be one of the same psychologist's."""
        super().clean()
        if (
            self.obra_social_id is not None
            and self.psicologo_id is not None
            and self.obra_social.psicologo_id != self.psicologo_id
        ):
            raise ValidationError(
                {"obra_social": "Esa obra social no es una de las tuyas."}
            )

    def __str__(self):
        return f"Ficha de {self.paciente} ({self.psicologo})"


class AltaPaciente(models.Model):
    """One new patient account a professional created from "Agregar paciente".

    Only for the limit of new patients per moving window
    (``planes.services.exigir_limite_altas``): it keeps no reference to the
    patient (data minimization) and so it still counts if the patient is
    later removed from the roster. A correction of the email of a patient
    who never used their account also logs one (it invites a new address).
    Rows older than the longest possible window are deleted when new ones
    are logged.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="altas_pacientes"
    )
    creada_en = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "alta de paciente"
        verbose_name_plural = "altas de pacientes"
        indexes = [
            models.Index(fields=("psicologo", "creada_en"), name="alta_paciente_psico_idx"),
        ]

    def __str__(self):
        return f"Alta de paciente de {self.psicologo_id} ({self.creada_en:%d/%m %H:%M})"


class ReenvioInvitacion(models.Model):
    """One "Reenviar invitación" of a professional (the email to create the password).

    Only for the total limit of resends per professional in a moving hour
    (``services.MAX_REENVIOS_INVITACION``); it does not count for the limit
    of new patients and keeps no reference to the patient. Rows outside the
    window are deleted when new ones are logged.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="reenvios_invitacion"
    )
    enviado_en = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "reenvío de invitación"
        verbose_name_plural = "reenvíos de invitación"
        indexes = [
            models.Index(fields=("psicologo", "enviado_en"), name="reenvio_invit_psico_idx"),
        ]

    def __str__(self):
        return f"Reenvío de invitación de {self.psicologo_id} ({self.enviado_en:%d/%m %H:%M})"


class Horario(models.Model):
    """A recurring weekly block of hours available for a psychologist."""

    # Mismos índices que date.weekday(): lunes=0 ... domingo=6.
    LUNES, MARTES, MIERCOLES, JUEVES, VIERNES, SABADO, DOMINGO = range(7)
    DIA_SEMANA_CHOICES = (
        (LUNES, "Lunes"),
        (MARTES, "Martes"),
        (MIERCOLES, "Miércoles"),
        (JUEVES, "Jueves"),
        (VIERNES, "Viernes"),
        (SABADO, "Sábado"),
        (DOMINGO, "Domingo"),
    )

    id = models.AutoField(primary_key=True)
    dia_semana = models.PositiveSmallIntegerField(
        choices=DIA_SEMANA_CHOICES,
        validators=[MaxValueValidator(6)],
    )
    horaInicio = models.TimeField()
    horaFin = models.TimeField()
    # relación "atiende" (1 psicologo a N horarios)
    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="horarios"
    )

    class Meta:
        ordering = ("dia_semana", "horaInicio")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(horaInicio__lt=models.F("horaFin")),
                name="horario_inicio_antes_de_fin",
            ),
            models.CheckConstraint(
                condition=models.Q(dia_semana__lte=6),
                name="horario_dia_semana_valido",
            ),
        ]

    def clean(self):
        """Require start < end and no overlap with the same day's blocks."""
        super().clean()
        if self.horaInicio is None or self.horaFin is None:
            return
        if self.horaInicio >= self.horaFin:
            raise ValidationError(
                {"horaFin": "La hora de fin debe ser posterior a la de inicio."}
            )
        if self.psicologo_id is None or self.dia_semana is None:
            return
        # Rangos semiabiertos [inicio, fin): 9-12 y 12-15 no se solapan.
        solapados = Horario.objects.filter(
            psicologo_id=self.psicologo_id,
            dia_semana=self.dia_semana,
            horaInicio__lt=self.horaFin,
            horaFin__gt=self.horaInicio,
        )
        if self.pk is not None:
            solapados = solapados.exclude(pk=self.pk)
        otro = solapados.first()
        if otro is not None:
            raise ValidationError(
                "Este tramo se superpone con otro del mismo día "
                f"({otro.horaInicio:%H:%M}–{otro.horaFin:%H:%M})."
            )

    def __str__(self):
        """Return a readable summary of the schedule block."""
        return (
            f"{self.get_dia_semana_display()} "
            f"({self.horaInicio:%H:%M}-{self.horaFin:%H:%M})"
        )


class Bloqueo(models.Model):
    """A period in which the psychologist does not take appointments.

    Days off, holidays, vacations or a one-off absence. ``[inicio, fin)`` is
    half-open (same rule as appointments) and may span several days.
    ``todo_el_dia`` only affects how it is displayed: whole-day blocks are
    stored from 00:00 (local) of the first day to 00:00 of the day after the
    last one. ``motivo`` is private: it is never shown to patients.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="bloqueos"
    )
    inicio = models.DateTimeField()
    fin = models.DateTimeField()
    motivo = models.CharField(max_length=100, blank=True)
    todo_el_dia = models.BooleanField(default=False)

    class Meta:
        ordering = ("inicio", "pk")
        indexes = [
            models.Index(
                fields=("psicologo", "inicio", "fin"),
                name="bloqueo_psicologo_rango_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(inicio__lt=models.F("fin")),
                name="bloqueo_inicio_antes_de_fin",
            ),
        ]

    def clean(self):
        """Require start < end."""
        super().clean()
        if self.inicio is not None and self.fin is not None and self.inicio >= self.fin:
            raise ValidationError(
                {"fin": "El fin del bloqueo debe ser posterior al inicio."}
            )

    @property
    def inicio_local(self):
        return timezone.localtime(self.inicio)

    @property
    def fin_local(self):
        return timezone.localtime(self.fin)

    @property
    def ultimo_dia(self):
        """Last local date touched by the block (``fin`` is exclusive)."""
        return (self.fin_local - timedelta(microseconds=1)).date()

    @property
    def rango_legible(self):
        """Human readable range, e.g. ``20/12/2026 – 05/01/2027``."""
        inicio, fin = self.inicio_local, self.fin_local
        if self.todo_el_dia:
            if inicio.date() == self.ultimo_dia:
                return f"{inicio:%d/%m/%Y} (todo el día)"
            return f"{inicio:%d/%m/%Y} – {self.ultimo_dia:%d/%m/%Y}"
        if inicio.date() == fin.date():
            return f"{inicio:%d/%m/%Y} {inicio:%H:%M} – {fin:%H:%M}"
        return f"{inicio:%d/%m/%Y %H:%M} – {fin:%d/%m/%Y %H:%M}"

    def __str__(self):
        """Return the range and the private reason, if any."""
        motivo = f" · {self.motivo}" if self.motivo else ""
        return f"Bloqueo {self.rango_legible}{motivo}"


NOMBRES_DIA_SEMANA = (
    "lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo",
)


def descripcion_recurrencia(frecuencia, fecha_inicio, hora):
    """``"cada semana, martes 10:00"`` (used in pages and emails)."""
    hhmm = hora.strftime("%H:%M")
    if frecuencia == Serie.FRECUENCIA_MENSUAL:
        dia = fecha_inicio.day
        extra = " (o el último día del mes si no existe)" if dia > 28 else ""
        return f"cada mes, el día {dia}{extra} a las {hhmm}"
    cada = "cada semana" if frecuencia == Serie.FRECUENCIA_SEMANAL else "cada 2 semanas"
    return f"{cada}, {NOMBRES_DIA_SEMANA[fecha_inicio.weekday()]} {hhmm}"


MODALIDAD_CHOICES = (
    ("presencial", "Presencial"),
    ("virtual", "Virtual"),
)


class Serie(models.Model):
    """Recurring sessions of one patient with one psychologist.

    The appointments are real ``Turno`` rows (``Turno.serie``) generated
    ahead of time by ``services.crear_serie`` and ``services.extender_series``;
    the series only remembers the rule to keep generating them.

    Frequency (the interval is implicit):

    - ``semanal``: every 7 days from ``fecha_inicio``.
    - ``quincenal``: every 14 days (every 2 weeks) from ``fecha_inicio``.
    - ``mensual``: the same day of the month as ``fecha_inicio``; when that
      day does not exist in a month (e.g. 31 in April, 29-31 in February)
      the session falls on the last day of that month. The day is always
      taken from ``fecha_inicio`` (31/01 -> 28/02 -> 31/03), it never
      "drifts" after a short month.

    ``fecha_fin`` (inclusive) is the last date a session may fall on; NULL =
    no end (generated ``services.HORIZONTE_SERIES`` months ahead and
    extended by the ``extender_series`` command). ``generada_hasta``: last
    date already considered (generated or skipped), so extensions never
    re-create sessions that were cancelled, moved or omitted.
    """

    FRECUENCIA_SEMANAL = "semanal"
    FRECUENCIA_QUINCENAL = "quincenal"
    FRECUENCIA_MENSUAL = "mensual"
    FRECUENCIA_CHOICES = (
        (FRECUENCIA_SEMANAL, "Cada semana"),
        (FRECUENCIA_QUINCENAL, "Cada 2 semanas"),
        (FRECUENCIA_MENSUAL, "Cada mes"),
    )
    # "Sesión semanal", mostrado en el calendario y en "Mis turnos".
    ETIQUETAS_SESION = {
        FRECUENCIA_SEMANAL: "Sesión semanal",
        FRECUENCIA_QUINCENAL: "Sesión quincenal",
        FRECUENCIA_MENSUAL: "Sesión mensual",
    }

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="series"
    )
    paciente = models.ForeignKey(
        Paciente, on_delete=models.CASCADE, related_name="series"
    )
    frecuencia = models.CharField(max_length=20, choices=FRECUENCIA_CHOICES)
    fecha_inicio = models.DateField()
    hora = models.TimeField()
    duracion_minutos = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(1440)],
    )
    modalidad = models.CharField(max_length=50, choices=MODALIDAD_CHOICES)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    fecha_fin = models.DateField(null=True, blank=True)
    activa = models.BooleanField(default=True)
    generada_hasta = models.DateField()
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("fecha_inicio", "hora", "pk")
        indexes = [
            models.Index(
                fields=("activa", "generada_hasta"),
                name="serie_activa_generada_idx",
            ),
        ]

    @property
    def descripcion(self):
        """``"cada semana, martes 10:00"``."""
        return descripcion_recurrencia(self.frecuencia, self.fecha_inicio, self.hora)

    @property
    def etiqueta_sesion(self):
        """``"Sesión semanal"`` / ``"Sesión quincenal"`` / ``"Sesión mensual"``."""
        return self.ETIQUETAS_SESION.get(self.frecuencia, "Sesión recurrente")

    def __str__(self):
        return f"Serie {self.pk} · {self.paciente} · {self.get_frecuencia_display()}"


class Turno(models.Model):
    """An appointment between a patient and a psychologist."""

    MODALIDAD_PRESENCIAL = "presencial"
    MODALIDAD_VIRTUAL = "virtual"
    MODALIDAD_CHOICES = MODALIDAD_CHOICES
    ESTADO_PENDIENTE = "pendiente"
    ESTADO_CONFIRMADO = "confirmado"
    ESTADO_CANCELADO = "cancelado"
    ESTADO_REALIZADO = "realizado"
    # El paciente no se presentó. Como "realizado", es un turno cerrado: ya
    # pasó, ocupa su horario y no admite reconfirmación ni cambios.
    ESTADO_AUSENTE = "ausente"
    # Reserva pública anónima (cualquier email): retiene el horario hasta
    # ``retenido_hasta`` mientras el dueño del email la confirma desde el link
    # que recibe. Todavía no es un turno: no aparece en las listas, el
    # resumen, "Mis turnos" ni las reconfirmaciones. Con un email sin cuenta
    # no tiene paciente (la cuenta se crea al confirmar, con ``reserva_*``).
    ESTADO_POR_VERIFICAR = "por_verificar"
    # Reserva online esperando el pago en Mercado Pago. Como "por_verificar",
    # es una retención: ocupa el horario hasta ``retenido_hasta`` y todavía no
    # es un turno real (no va en ESTADOS_TURNO). A diferencia de aquella,
    # siempre tiene paciente (el pago se pide después de verificar el email).
    ESTADO_PENDIENTE_PAGO = "pendiente_pago"
    ESTADO_CHOICES = (
        (ESTADO_PENDIENTE, "Pendiente"),
        (ESTADO_CONFIRMADO, "Confirmado"),
        (ESTADO_CANCELADO, "Cancelado"),
        (ESTADO_REALIZADO, "Realizado"),
        (ESTADO_AUSENTE, "Ausente"),
        (ESTADO_POR_VERIFICAR, "Por verificar"),
        (ESTADO_PENDIENTE_PAGO, "Pendiente de pago"),
    )
    # Estados de un turno real (todos menos las retenciones por verificar y
    # pendiente de pago).
    ESTADOS_TURNO = (
        ESTADO_PENDIENTE,
        ESTADO_CONFIRMADO,
        ESTADO_CANCELADO,
        ESTADO_REALIZADO,
        ESTADO_AUSENTE,
    )
    # Turnos cerrados: ya atendidos o con ausencia registrada.
    ESTADOS_CERRADOS = (ESTADO_REALIZADO, ESTADO_AUSENTE)

    idTurno = models.AutoField(primary_key=True)
    # Identificador público y no adivinable del turno: es lo que viaja a
    # Mercado Pago como ``external_reference`` (nunca el id correlativo).
    uuid = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    fecha = models.DateField()
    hora = models.TimeField()
    duracion_minutos = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(1440)],
    )
    modalidad = models.CharField(max_length=50, choices=MODALIDAD_CHOICES)
    estado = models.CharField(max_length=50, choices=ESTADO_CHOICES)
    precio = models.DecimalField(max_digits=10, decimal_places=2)
    # relación "asiste" (1 paciente a N turnos). NULL solo en una retención
    # por verificar de un email sin cuenta (constraint de Meta).
    paciente = models.ForeignKey(
        Paciente, on_delete=models.CASCADE, related_name="turnos",
        null=True, blank=True,
    )
    # relación "atiende" (1 psicologo a N turnos)
    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="turnos"
    )
    # Cuándo se le envió al paciente el pedido de reconfirmación (día previo).
    # NULL = todavía no se envió; evita mandarlo dos veces.
    reconfirmacion_enviada_en = models.DateTimeField(null=True, blank=True)
    # Alta del turno: los reservados hace poco no reciben la reconfirmación.
    creado_en = models.DateTimeField(auto_now_add=True)
    # Solo en reservas que pasaron por verificación por email: hasta cuándo se
    # retiene el horario. Una retención vencida cuenta como libre sin
    # necesitar un job (la disponibilidad la compara con la hora actual) y se
    # borra (por verificar) o se cancela (pendiente de pago, porque tiene un
    # Pago) bajo el lock del psicólogo antes de insertar otro turno. Se
    # conserva al confirmarse (marca que la reserva pasó por verificación).
    # Al pasar a "pendiente_pago" se renueva con los minutos de retención de
    # la configuración de cobro.
    retenido_hasta = models.DateTimeField(null=True, blank=True)
    # Datos de la reserva pública mientras está por verificar: el email al
    # que se mandó el link (todas las retenciones; los límites anti-abuso
    # cuentan por él), la IP que la pidió y, solo para un email sin cuenta,
    # lo que tipeó (con eso se crea la cuenta al confirmar). Se vacían al
    # confirmar.
    reserva_email = models.EmailField(max_length=254, blank=True)
    reserva_nombre = models.CharField(max_length=150, blank=True)
    reserva_apellido = models.CharField(max_length=150, blank=True)
    reserva_telefono = models.CharField(max_length=20, blank=True)
    # Clave del límite por IP (services.clave_ip_reserva): la IPv4 tal cual
    # o la red /64 de una IPv6 ("2001:db8:1:2::/64").
    reserva_ip = models.CharField(max_length=45, null=True, blank=True)
    # Versiones de la política de privacidad y de los términos que aceptó
    # quien reservó sin sesión (casilla obligatoria del paso 3). Si al
    # confirmar se crea su cuenta, quedan como su primera AceptacionLegal.
    # Se vacían al confirmar, como el resto de los datos de la reserva.
    reserva_version_privacidad = models.CharField(max_length=20, blank=True)
    reserva_version_terminos = models.CharField(max_length=20, blank=True)
    # Una reserva pendiente de pago que nunca llegó a ser turno: venció sin
    # pago o la canceló el paciente antes de pagar. Queda "cancelado" (libera
    # el horario) pero no se puede borrar porque tiene pagos (PROTECT), así
    # que esta marca la saca de ``services.turnos_reales``: no aparece en las
    # listas, el resumen, el análisis ni "Mis turnos".
    retencion_liberada = models.BooleanField(default=False)
    # "Cobrar para confirmar": turno que agendó el profesional y que queda
    # "pendiente" (sin confirmar) hasta que el paciente lo paga por Mercado
    # Pago; al aprobarse el pago pasa a "confirmado". No retiene ni libera el
    # horario (es un turno real desde el principio): si no se paga, sigue
    # sin confirmar. Nunca en series ni en reservas públicas (ver
    # docs/PAGOS.md, "Cobrar para confirmar").
    cobro_para_confirmar = models.BooleanField(default=False)
    # Sesión generada por una serie recurrente. Editar el turno lo cambia
    # solo a él (queda como excepción, sigue perteneciendo a la serie).
    serie = models.ForeignKey(
        Serie, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="turnos",
    )

    class Meta:
        # Las retenciones (por verificar y pendiente de pago) también ocupan el
        # UNIQUE del horario: dos reservas simultáneas no pueden retener el
        # mismo turno. Las vencidas se borran o se cancelan antes de insertar
        # (services.borrar_retenciones_vencidas).
        constraints = [
            models.UniqueConstraint(
                fields=("psicologo", "fecha", "hora"),
                name="unique_psychologist_appointment_slot",
                condition=~models.Q(estado="cancelado"),
            ),
            models.CheckConstraint(
                condition=models.Q(paciente__isnull=False)
                | models.Q(estado="por_verificar"),
                name="turno_sin_paciente_solo_por_verificar",
            ),
        ]
        indexes = [
            models.Index(
                fields=("psicologo", "estado", "reserva_email"),
                name="turno_retencion_email_idx",
            ),
        ]

    @property
    def sin_reconfirmar(self):
        """Pending appointment whose reconfirmation request got no answer."""
        return (
            self.estado == self.ESTADO_PENDIENTE
            and self.reconfirmacion_enviada_en is not None
        )

    @classmethod
    def from_db(cls, db, field_names, values):
        """Remember the stored patient to know if a save changes it.

        ``field_names``/``values`` are the loaded columns: with ``.only()`` /
        ``.defer()`` without ``paciente_id`` nothing is remembered (and
        ``clean`` does not treat the deferred patient as a change).
        """
        instancia = super().from_db(db, field_names, values)
        if "paciente_id" in field_names:
            instancia._paciente_id_guardado = values[field_names.index("paciente_id")]
        return instancia

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        """Reload and, if the patient was reloaded, remember it as stored."""
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None or {"paciente", "paciente_id"} & set(fields):
            self._paciente_id_guardado = self.paciente_id

    def _paciente_sin_cambios(self):
        """Whether the patient is the stored one (or was not even loaded)."""
        if self._state.adding:
            return False
        if "paciente_id" in self.get_deferred_fields():
            return True
        return self.paciente_id == getattr(self, "_paciente_id_guardado", None)

    def clean(self):
        """Ensure a newly assigned patient belongs to the psychologist's roster.

        An appointment that keeps its stored patient is not re-checked: it
        stays editable even if the patient was later removed from the roster
        (editing never re-adds them).
        """
        super().clean()
        if self.estado in (self.ESTADO_POR_VERIFICAR, self.ESTADO_PENDIENTE_PAGO):
            # Holds: the patient joins the roster only when confirming (by
            # email, or once the payment is approved).
            return
        if self._paciente_sin_cambios():
            return
        if self.paciente_id is None:
            raise ValidationError({"paciente": "El turno necesita un paciente."})
        if (
            self.psicologo_id
            and self.paciente_id
            and not self.psicologo.pacientes.filter(pk=self.paciente_id).exists()
        ):
            raise ValidationError(
                {"paciente": "El paciente no pertenece a la cartera de este psicólogo."}
            )

    def save(self, *args, **kwargs):
        """Validate patient ownership before persisting the appointment.

        Afterwards the saved patient becomes the stored one (unless
        ``update_fields`` left it out, or it was never loaded).
        """
        self.clean()
        resultado = super().save(*args, **kwargs)
        update_fields = kwargs.get("update_fields")
        if "paciente_id" not in self.get_deferred_fields() and (
            update_fields is None or {"paciente", "paciente_id"} & set(update_fields)
        ):
            self._paciente_id_guardado = self.paciente_id
        return resultado

    def __str__(self):
        """Return the appointment identifier and scheduled time."""
        return f"Turno {self.idTurno} - {self.fecha} {self.hora}"


class EnvioVerificacionReserva(models.Model):
    """One verification email of a public booking (anti-abuse log).

    Holds are deleted when they expire or keep no trace of the email once
    confirmed, so the hourly cap of emails per address is counted here.
    Rows older than the window are deleted when new ones are logged.
    """

    email = models.EmailField(max_length=254)
    creado_en = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=("email", "creado_en"), name="envio_verif_email_idx"),
        ]

    def __str__(self):
        return f"Verificación a {self.email} ({self.creado_en:%d/%m %H:%M})"


class Factura(models.Model):
    """Invoice generated for a single appointment."""

    numeroFactura = models.AutoField(primary_key=True)
    hora = models.TimeField()
    fecha = models.DateField()
    # relación "genera" (1 a 1 con turno)
    turno = models.OneToOneField(
        Turno, on_delete=models.CASCADE, related_name="factura"
    )

    def __str__(self):
        """Return the invoice number."""
        return f"Factura {self.numeroFactura}"