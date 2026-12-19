"""Reglas de las notas clínicas: acceso, alta, edición, agregados, bajas y descargas.

Acceso: una historia (las notas de un profesional sobre un paciente) la ve
solo el profesional de la ficha. Puede abrirla si el paciente está entre
los suyos (``turnos.services.pacientes_del_psicologo``: cartera o turnos
reales) o si ya tiene notas en su ficha (aunque el paciente haya salido de
la cartera o dado de baja su cuenta). Cualquier otro caso es
``HistoriaNoEncontrada`` (404 en la vista: no se revela si existe).

Escritura (nota nueva, edición, borrado, agregado): en una transacción con
el orden de locks del resto de la app: profesional -> persona del paciente
-> nota. El lock de la persona es el mismo que toma la baja del paciente
(``usuarios.bajas``), así una nota nueva no se pierde ni entra a un paciente
ya dado de baja. Bajo los locks se vuelven a revisar las reglas; el plazo de
edición (``settings.NOTAS_EDICION_HORAS``) se valida acá, no en la pantalla.

Privacidad: el texto nunca va a un log, a una excepción ni a un mensaje
(``sensitive_variables`` en las funciones que lo reciben).
"""

import io
import zipfile
from dataclasses import dataclass, field

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, Max, OuterRef
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from turnos.models import FichaPaciente, Paciente, Persona, Psicologo
from turnos.services import pacientes_del_psicologo, turnos_reales

from . import cifrado
from .models import (
    MAX_TEXTO_NOTA,
    AgregadoNota,
    DescargaNotas,
    NotaClinica,
)

MENSAJE_TEXTO_VACIO = "Escribí el texto de la nota."
MENSAJE_TEXTO_LARGO = (
    f"El texto puede tener hasta {MAX_TEXTO_NOTA:,} caracteres.".replace(",", ".")
)
MENSAJE_FECHA_FUTURA = "La fecha de la sesión no puede ser posterior a hoy."
MENSAJE_TURNO_AJENO = "Ese turno no es de este paciente con vos."
MENSAJE_PACIENTE_DADO_DE_BAJA = (
    "Este paciente dio de baja su cuenta: sus notas se conservan, pero no se pueden "
    "agregar notas ni agregados nuevos."
)
MENSAJE_NOTA_FIJA = (
    "Pasaron más de {horas} horas desde que escribiste esta nota: ya no se puede "
    "editar ni borrar. Si necesitás corregir o sumar algo, agregale un agregado."
)
MENSAJE_AGREGADO_EDITABLE = (
    "Esta nota todavía se puede editar: corregila directamente. Los agregados son "
    "para las notas que ya quedaron fijas."
)
MENSAJE_NOTA_INEXISTENTE = "Esa nota ya no existe."
MENSAJE_CUENTA_DADA_DE_BAJA = "Tu cuenta fue dada de baja."
MENSAJE_NO_CONFIGURADO = (
    "Las notas clínicas no están disponibles: falta configurar NOTAS_CLAVE en el "
    "servidor."
)


class HistoriaNoEncontrada(Exception):
    """The patient's history does not exist for this professional (404)."""


class NotaNoPermitida(Exception):
    """The change is not allowed now (message for the screen, never the text)."""


@dataclass
class Historia:
    """One professional's view of one patient's clinical notes."""

    paciente: Paciente
    ficha: FichaPaciente | None
    solo_lectura: bool
    notas: list = field(default_factory=list)

    @property
    def puede_escribir(self):
        return not self.solo_lectura

    def nombre_paciente(self):
        return self.ficha.nombre_paciente() if self.ficha else str(self.paciente)

    def dni_paciente(self):
        return self.ficha.dni_paciente() if self.ficha else (self.paciente.dni or "")


def _dado_de_baja(paciente, ficha):
    return paciente.dado_de_baja_en is not None or (
        ficha is not None and ficha.paciente_dado_de_baja
    )


def _tiene_notas(ficha):
    return ficha is not None and ficha.notas_clinicas.exists()


def _historia(psicologo, paciente, ficha):
    """Access rules (see the module docstring); raises ``HistoriaNoEncontrada``."""
    con_notas = _tiene_notas(ficha)
    if _dado_de_baja(paciente, ficha):
        if not con_notas:
            raise HistoriaNoEncontrada()
        return Historia(paciente, ficha, solo_lectura=True)
    if not con_notas and not pacientes_del_psicologo(psicologo).filter(pk=paciente.pk).exists():
        raise HistoriaNoEncontrada()
    return Historia(paciente, ficha, solo_lectura=False)


def historia_de(psicologo, id_paciente):
    """The history of patient ``id_paciente`` for ``psicologo`` (read only, no locks).

    Raises ``HistoriaNoEncontrada`` when the professional cannot open it.
    ``notas`` comes loaded (with their appointment and addenda).
    """
    paciente = Paciente.objects.filter(pk=id_paciente).first()
    if paciente is None:
        raise HistoriaNoEncontrada()
    ficha = FichaPaciente.objects.filter(psicologo_id=psicologo.pk, paciente_id=paciente.pk).first()
    historia = _historia(psicologo, paciente, ficha)
    if ficha is not None:
        historia.notas = list(notas_de(ficha))
    return historia


def notas_de(ficha, cronologico=False):
    """The file's notes with their appointment and addenda (newest first by default)."""
    notas = (
        NotaClinica.objects.filter(ficha_id=ficha.pk)
        .select_related("turno")
        .prefetch_related("agregados")
    )
    if cronologico:
        notas = notas.order_by("fecha_sesion", "creada_en", "pk")
    return notas


def turnos_para_nota(psicologo, paciente):
    """Appointments a note can point to: real ones of this patient with this professional."""
    return (
        turnos_reales()
        .filter(psicologo_id=psicologo.pk, paciente_id=paciente.pk)
        .order_by("-fecha", "-hora")
    )


def nota_del_psicologo(psicologo, id_nota):
    """The note ``id_nota`` if it belongs to one of ``psicologo``'s files, else ``None``."""
    return (
        NotaClinica.objects.select_related("ficha")
        .filter(pk=id_nota, ficha__psicologo_id=psicologo.pk)
        .first()
    )


# --- Validaciones ---


def normalizar_saltos(texto):
    """``\r\n`` and lone ``\r`` -> ``\n``."""
    return (texto or "").replace("\r\n", "\n").replace("\r", "\n")


@sensitive_variables("texto")
def _texto_valido(texto):
    # Los navegadores mandan los saltos de línea como \r\n: se guardan como \n
    # (y el largo se cuenta así, igual que el maxlength del textarea).
    texto = normalizar_saltos(texto).strip()
    if not texto:
        raise NotaNoPermitida(MENSAJE_TEXTO_VACIO)
    if len(texto) > MAX_TEXTO_NOTA:
        raise NotaNoPermitida(MENSAJE_TEXTO_LARGO)
    return texto


def _validar_fecha(fecha_sesion, ahora):
    if fecha_sesion > timezone.localdate(ahora):
        raise NotaNoPermitida(MENSAJE_FECHA_FUTURA)


def _validar_turno(psicologo, paciente, turno):
    if turno is None:
        return None
    if not turnos_para_nota(psicologo, paciente).filter(pk=turno.pk).exists():
        raise NotaNoPermitida(MENSAJE_TURNO_AJENO)
    return turno


def _exigir_configurado():
    if not cifrado.configurado():
        raise NotaNoPermitida(MENSAJE_NO_CONFIGURADO)


def _bloquear(psicologo_id, paciente_id):
    """Lock the professional, then the patient's account (in this order).

    Call inside ``transaction.atomic``. Returns both fresh from the database.
    """
    psicologo = Psicologo.objects.select_for_update().get(pk=psicologo_id)
    if psicologo.dado_de_baja_en is not None:
        raise NotaNoPermitida(MENSAJE_CUENTA_DADA_DE_BAJA)
    # Solo la fila de Persona (of=self), como turnos.services.bloquear_paciente_activo
    # y la baja: Paciente.select_for_update() sin of= bloquearía también la
    # tabla del paciente, en otro orden que la baja (persona -> UPDATE paciente).
    persona = (
        Persona.objects.select_for_update(of=("self",)).filter(pk=paciente_id).only("pk").first()
    )
    if persona is None:
        raise HistoriaNoEncontrada()
    paciente = Paciente.objects.filter(pk=paciente_id).first()
    if paciente is None:
        raise HistoriaNoEncontrada()
    return psicologo, paciente


def _ficha_para_escribir(psicologo, paciente):
    """Get or create the professional's file of the patient (under the locks).

    Another path (labelling the health insurance) can create it in between:
    the UNIQUE fails in a savepoint and the existing one is read.
    """
    try:
        with transaction.atomic():
            ficha, _creada = FichaPaciente.objects.get_or_create(
                psicologo=psicologo, paciente=paciente
            )
    except IntegrityError:
        ficha = FichaPaciente.objects.get(psicologo=psicologo, paciente=paciente)
    return ficha


def _nota_bloqueada(psicologo, nota):
    """Lock professional -> patient -> note; the note must still be theirs and writable."""
    psicologo, paciente = _bloquear(psicologo.pk, nota.ficha.paciente_id)
    nota = (
        NotaClinica.objects.select_for_update(of=("self",))
        .select_related("ficha")
        .filter(pk=nota.pk, ficha__psicologo_id=psicologo.pk)
        .first()
    )
    if nota is None:
        raise NotaNoPermitida(MENSAJE_NOTA_INEXISTENTE)
    if _dado_de_baja(paciente, nota.ficha):
        raise NotaNoPermitida(MENSAJE_PACIENTE_DADO_DE_BAJA)
    return nota


def _hora_bajo_lock(ahora):
    """The time for the deadline check: taken AFTER the locks (unless given).

    If the request waited for a lock (another edit of the same note, a
    baja...), the window is checked against the moment the change is
    actually applied, not when the request arrived: a note can never be
    changed after its deadline, even by a few milliseconds of lock wait.
    ``ahora`` is a parameter only for the tests.
    """
    return ahora or timezone.now()


def _exigir_editable(nota, ahora):
    if not nota.es_editable(ahora):
        raise NotaNoPermitida(MENSAJE_NOTA_FIJA.format(horas=settings.NOTAS_EDICION_HORAS))


# --- Escritura ---


@sensitive_variables("texto")
def crear_nota(psicologo, paciente, fecha_sesion, texto, turno=None, ahora=None):
    """Write a new note in the professional's file of ``paciente``.

    Raises ``HistoriaNoEncontrada`` if the professional cannot open the
    patient's history and ``NotaNoPermitida`` (message for the screen) when
    the patient closed their account, the text is empty or too long, the
    date is in the future or the appointment is not this patient's with this
    professional. Creates the file if it did not exist yet.
    """
    _exigir_configurado()
    texto = _texto_valido(texto)
    with transaction.atomic():
        psicologo, paciente = _bloquear(psicologo.pk, paciente.pk)
        # La hora se toma con los locks ya tomados (ver _hora_bajo_lock).
        ahora = _hora_bajo_lock(ahora)
        _validar_fecha(fecha_sesion, ahora)
        ficha = FichaPaciente.objects.filter(
            psicologo_id=psicologo.pk, paciente_id=paciente.pk
        ).first()
        if _dado_de_baja(paciente, ficha):
            if not _tiene_notas(ficha):
                raise HistoriaNoEncontrada()
            raise NotaNoPermitida(MENSAJE_PACIENTE_DADO_DE_BAJA)
        _historia(psicologo, paciente, ficha)
        turno = _validar_turno(psicologo, paciente, turno)
        ficha = ficha or _ficha_para_escribir(psicologo, paciente)
        nota = NotaClinica(ficha=ficha, turno=turno, fecha_sesion=fecha_sesion, creada_en=ahora)
        nota.guardar_texto(texto)
        nota.save()
    return nota


@sensitive_variables("texto")
def editar_nota(psicologo, nota, fecha_sesion, texto, turno=None, ahora=None):
    """Change a note while it is editable (``NOTAS_EDICION_HORAS`` since it was written).

    The window does not restart with an edit. Same validations as
    ``crear_nota``; past the window, ``NotaNoPermitida``.
    """
    _exigir_configurado()
    texto = _texto_valido(texto)
    with transaction.atomic():
        nota = _nota_bloqueada(psicologo, nota)
        ahora = _hora_bajo_lock(ahora)
        _validar_fecha(fecha_sesion, ahora)
        _exigir_editable(nota, ahora)
        nota.turno = _validar_turno(psicologo, nota.ficha.paciente, turno)
        nota.fecha_sesion = fecha_sesion
        nota.guardar_texto(texto)
        nota.editada_en = ahora
        nota.save(update_fields=["turno", "fecha_sesion", "texto_cifrado", "editada_en"])
    return nota


def borrar_nota(psicologo, nota, ahora=None):
    """Delete a note while it is editable; past the window, ``NotaNoPermitida``.

    An editable note has no addenda (they are only allowed on fixed notes),
    so nothing else is deleted.
    """
    with transaction.atomic():
        nota = _nota_bloqueada(psicologo, nota)
        _exigir_editable(nota, _hora_bajo_lock(ahora))
        nota.delete()


@sensitive_variables("texto")
def agregar_agregado(psicologo, nota, texto, ahora=None):
    """Add an addendum (immutable, with its date and time) to a fixed note.

    While the note is still editable it is corrected directly
    (``MENSAJE_AGREGADO_EDITABLE``). Not for a patient who closed their
    account.
    """
    _exigir_configurado()
    texto = _texto_valido(texto)
    with transaction.atomic():
        nota = _nota_bloqueada(psicologo, nota)
        ahora = _hora_bajo_lock(ahora)
        if nota.es_editable(ahora):
            raise NotaNoPermitida(MENSAJE_AGREGADO_EDITABLE)
        agregado = AgregadoNota(nota=nota, creado_en=ahora)
        agregado.guardar_texto(texto)
        agregado.save()
    return agregado


# --- Listados y resúmenes (sin descifrar nada) ---


def historias_del_psicologo(psicologo):
    """The professional's files with notes, split in current patients and closed accounts.

    Each file has ``cantidad_notas`` and ``ultima_sesion`` annotated.
    """
    fichas = (
        FichaPaciente.objects.filter(psicologo_id=psicologo.pk)
        .annotate(cantidad_notas=Count("notas_clinicas"), ultima_sesion=Max("notas_clinicas__fecha_sesion"))
        .filter(cantidad_notas__gt=0)
        .select_related("paciente")
    )
    activas = fichas.filter(
        paciente_dado_de_baja_en__isnull=True, paciente__dado_de_baja_en__isnull=True
    ).order_by("paciente__last_name", "paciente__first_name", "pk")
    dadas_de_baja = fichas.exclude(
        paciente_dado_de_baja_en__isnull=True, paciente__dado_de_baja_en__isnull=True
    ).order_by("baja_apellido", "baja_nombre", "pk")
    return {"activas": list(activas), "dadas_de_baja": list(dadas_de_baja)}


def resumen_notas(psicologo):
    """``(notas, pacientes)``: how many notes the professional wrote and about how many patients."""
    notas = NotaClinica.objects.filter(ficha__psicologo_id=psicologo.pk)
    return notas.count(), notas.values("ficha_id").distinct().count()


def notas_por_profesional(paciente):
    """The patient's files with notes: ``[(psicologo, cantidad)]`` (never the text)."""
    fichas = (
        FichaPaciente.objects.filter(paciente_id=paciente.pk)
        .annotate(cantidad_notas=Count("notas_clinicas"))
        .filter(cantidad_notas__gt=0)
        .select_related("psicologo")
        .order_by("psicologo__last_name", "pk")
    )
    return [(ficha.psicologo, ficha.cantidad_notas) for ficha in fichas]


# --- Baja del paciente ---


def conservar_historias_del_paciente(paciente_id, ahora):
    """Before anonymizing a patient: snapshot their identity in every file with notes.

    Copies first name, last name, DNI and birth date (as they are now) to
    each ``FichaPaciente`` of the patient that has clinical notes, marks it
    as of a closed account and drops its health-insurance label and
    invitation date (not needed for the history). Files without notes are
    left for ``usuarios.bajas`` to delete. Call it inside the baja's
    transaction, under the patient's lock and BEFORE anonymizing.
    Returns how many files were kept.
    """
    paciente = Paciente.objects.get(pk=paciente_id)
    return FichaPaciente.objects.filter(paciente_id=paciente_id).filter(
        Exists(NotaClinica.objects.filter(ficha_id=OuterRef("pk")))
    ).update(
        baja_nombre=paciente.first_name,
        baja_apellido=paciente.last_name,
        baja_dni=paciente.dni or "",
        baja_fecha_nacimiento=paciente.fechaNacimiento,
        paciente_dado_de_baja_en=ahora,
        obra_social=None,
        invitacion_enviada_en=None,
    )


def fichas_sin_notas(queryset):
    """``queryset`` of ``FichaPaciente`` without any clinical note."""
    return queryset.exclude(Exists(NotaClinica.objects.filter(ficha_id=OuterRef("pk"))))


# --- Descargas ---


def _fecha(valor):
    return valor.strftime("%d/%m/%Y") if valor else ""


def _fecha_hora(valor):
    local = timezone.localtime(valor)
    return f"{local:%d/%m/%Y} a las {local:%H:%M}"


def texto_historia(ficha, ahora=None):
    """The patient's notes as plain text (UTF-8), oldest first, for a copy.

    Header: professional and license, patient (snapshot if they closed their
    account) and when it was generated. Raises ``ImproperlyConfigured``
    without NOTAS_CLAVE; an undecryptable note shows ``TEXTO_ILEGIBLE``.
    """
    ahora = ahora or timezone.now()
    psicologo = ficha.psicologo
    notas = list(notas_de(ficha, cronologico=True))
    lineas = [
        "NOTAS CLÍNICAS",
        f"Copia generada con Psiquito el {_fecha_hora(ahora)}.",
        "",
        f"Profesional: {psicologo}",
        f"Matrícula: {psicologo.matricula or '-'}",
        "",
        f"Paciente: {ficha.nombre_paciente()}",
        f"DNI: {ficha.dni_paciente() or 'no cargado'}",
    ]
    nacimiento = ficha.fecha_nacimiento_paciente()
    if nacimiento:
        lineas.append(f"Fecha de nacimiento: {_fecha(nacimiento)}")
    if ficha.paciente_dado_de_baja:
        lineas.append(
            f"El paciente dio de baja su cuenta de Psiquito el "
            f"{_fecha(timezone.localtime(ficha.paciente_dado_de_baja_en))}."
        )
    lineas += [
        "",
        f"Cantidad de notas: {len(notas)}",
        "Orden cronológico. Cada nota se pudo editar solo durante las "
        f"{settings.NOTAS_EDICION_HORAS} horas siguientes a escribirla; lo sumado "
        "después figura como agregado, con su fecha y hora.",
    ]
    for nota in notas:
        encabezado = f"Sesión del {_fecha(nota.fecha_sesion)}"
        if nota.turno_id:
            encabezado += f" (turno del {_fecha(nota.turno.fecha)} a las {nota.turno.hora:%H:%M})"
        escrita = f"Escrita el {_fecha_hora(nota.creada_en)}"
        if nota.editada_en:
            escrita += f"; editada el {_fecha_hora(nota.editada_en)}"
        lineas += ["", "=" * 60, encabezado, escrita + ".", "-" * 60, nota.texto_para_mostrar]
        for agregado in nota.agregados.all():
            lineas += [
                "",
                f"Agregado del {_fecha_hora(agregado.creado_en)}:",
                agregado.texto_para_mostrar,
            ]
    lineas.append("")
    return "\n".join(lineas)


def nombre_archivo_historia(ficha):
    """File name without personal data: ``notas-paciente-<id>.txt``."""
    return f"notas-paciente-{ficha.paciente_id}.txt"


def descargar_historia(psicologo, ficha, ahora=None):
    """``(nombre, texto)`` of one patient's notes, logging a ``DescargaNotas``.

    The file must be the professional's and have notes (else
    ``HistoriaNoEncontrada``).
    """
    ahora = ahora or timezone.now()
    if ficha.psicologo_id != psicologo.pk or not _tiene_notas(ficha):
        raise HistoriaNoEncontrada()
    texto = texto_historia(ficha, ahora)
    DescargaNotas.objects.create(psicologo_id=psicologo.pk, ficha=ficha, creada_en=ahora)
    return nombre_archivo_historia(ficha), texto


def descargar_todas(psicologo, ahora=None):
    """``(nombre, bytes)`` of a .zip with one .txt per patient with notes (closed accounts too).

    Logs a ``DescargaNotas`` (``completa``). Returns ``None`` if the
    professional has no notes.
    """
    ahora = ahora or timezone.now()
    fichas = list(
        FichaPaciente.objects.filter(psicologo_id=psicologo.pk)
        .filter(Exists(NotaClinica.objects.filter(ficha_id=OuterRef("pk"))))
        .select_related("psicologo", "paciente")
        .order_by("pk")
    )
    if not fichas:
        return None
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archivo:
        for ficha in fichas:
            archivo.writestr(nombre_archivo_historia(ficha), texto_historia(ficha, ahora).encode("utf-8"))
    DescargaNotas.objects.create(psicologo_id=psicologo.pk, completa=True, creada_en=ahora)
    nombre = f"notas-clinicas-{timezone.localtime(ahora):%Y%m%d}.zip"
    return nombre, buffer.getvalue()


# --- Rotación de la clave ---


@dataclass
class ResultadoRecifrado:
    pendientes: list = field(default_factory=list)  # ("nota"|"agregado", id)
    al_dia: int = 0
    ilegibles: list = field(default_factory=list)


def _modelos_cifrados():
    return (("nota", NotaClinica), ("agregado", AgregadoNota))


def revisar_cifrado():
    """Which notes/addenda are not encrypted with the primary key (read only)."""
    resultado = ResultadoRecifrado()
    for etiqueta, modelo in _modelos_cifrados():
        for pk, valor in modelo.objects.values_list("pk", "texto_cifrado").iterator():
            if cifrado.cifrado_con_clave_primaria(valor):
                resultado.al_dia += 1
                continue
            try:
                cifrado.descifrar(valor)
            except cifrado.TextoIlegible:
                resultado.ilegibles.append((etiqueta, pk))
            else:
                resultado.pendientes.append((etiqueta, pk))
    return resultado


def recifrar_notas():
    """Re-encrypt every note and addendum with the primary key (key rotation).

    Each row in its own transaction, under its lock. Only the encryption
    changes (the text, also of the immutable addenda, stays the same).
    Unreadable rows are reported and skipped.
    """
    resultado = ResultadoRecifrado()
    for etiqueta, modelo in _modelos_cifrados():
        for pk in list(modelo.objects.values_list("pk", flat=True)):
            with transaction.atomic():
                fila = modelo.objects.select_for_update().filter(pk=pk).first()
                if fila is None:
                    continue
                if cifrado.cifrado_con_clave_primaria(fila.texto_cifrado):
                    resultado.al_dia += 1
                    continue
                try:
                    nuevo = cifrado.recifrar(fila.texto_cifrado)
                except cifrado.TextoIlegible:
                    resultado.ilegibles.append((etiqueta, pk))
                    continue
                modelo.objects.filter(pk=pk).update(texto_cifrado=nuevo)
                resultado.pendientes.append((etiqueta, pk))
    return resultado

