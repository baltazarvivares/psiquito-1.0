"""Notas clínicas: lo que cada profesional escribe de las sesiones con un paciente.

Son datos de salud (dato sensible, Ley 25.326 arts. 2 y 7) y forman la
historia clínica que lleva el profesional (Ley 26.529). Reglas (ver
docs/PRIVACIDAD.md):

- Las ve SOLO el profesional de la ficha (``FichaPaciente.psicologo``): ni el
  paciente, ni otros profesionales, ni el panel de administración. Estos
  modelos no se registran en el admin de Django.
- El texto se guarda cifrado (``historia.cifrado``, clave NOTAS_CLAVE).
- Una nota se puede editar o borrar durante ``settings.NOTAS_EDICION_HORAS``
  desde que se escribió; después queda fija y solo admite agregados
  (``AgregadoNota``), que no se editan ni se borran.
- Si el paciente da de baja su cuenta, la ficha con notas se conserva con
  una copia de sus datos identificatorios; si el profesional da de baja la
  suya, se borran explícitamente sus notas (los agregados caen por CASCADE)
  y después sus fichas. ``NotaClinica.ficha`` es PROTECT: ningún otro borrado
  de fichas, pacientes o profesionales puede llevarse notas.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from turnos.models import FichaPaciente, Psicologo, Turno

from . import cifrado

logger = logging.getLogger(__name__)

# Largo máximo del texto de una nota o de un agregado (en caracteres).
MAX_TEXTO_NOTA = 20000

TEXTO_ILEGIBLE = "[No se pudo descifrar esta nota]"


def plazo_edicion():
    """How long a note can be edited or deleted after it was written."""
    return timedelta(hours=settings.NOTAS_EDICION_HORAS)


class _TextoCifrado(models.Model):
    """The encrypted ``texto_cifrado`` column and its safe reading."""

    texto_cifrado = models.TextField(editable=False)

    class Meta:
        abstract = True

    @property
    def texto(self):
        """The decrypted text, or ``TEXTO_ILEGIBLE`` (logged without the content).

        Raises ``ImproperlyConfigured`` if NOTAS_CLAVE is not set (the views
        check ``cifrado.configurado()`` first).
        """
        cache = getattr(self, "_texto_cache", None)
        if cache is not None and cache[0] == self.texto_cifrado:
            return cache[1]
        try:
            texto = cifrado.descifrar(self.texto_cifrado)
        except cifrado.TextoIlegible:
            # Solo el tipo y el id: nunca el contenido (ni cifrado).
            logger.error("No se pudo descifrar el texto de %s %s.", type(self).__name__, self.pk)
            texto = None
        self._texto_cache = (self.texto_cifrado, texto)
        return texto

    @property
    def legible(self):
        return self.texto is not None

    @property
    def texto_para_mostrar(self):
        return self.texto if self.texto is not None else TEXTO_ILEGIBLE

    def guardar_texto(self, texto):
        """Encrypt ``texto`` into ``texto_cifrado`` (does not save)."""
        self.texto_cifrado = cifrado.cifrar(texto)
        self._texto_cache = (self.texto_cifrado, texto)


class NotaClinica(_TextoCifrado):
    """One clinical note of a professional about one patient's session."""

    # PROTECT: borrar una ficha, un paciente o un profesional con notas falla
    # (ProtectedError) en vez de borrarlas en silencio. Las únicas que se
    # borran son las del profesional que da de baja su cuenta, explícitamente
    # (usuarios.bajas._anonimizar_profesional).
    ficha = models.ForeignKey(
        FichaPaciente, on_delete=models.PROTECT, related_name="notas_clinicas"
    )
    # Turno de la sesión (opcional): del mismo profesional y paciente que la
    # ficha (lo validan historia.services y el formulario). Si el turno se
    # borra, la nota queda sin turno.
    turno = models.ForeignKey(
        Turno,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notas_clinicas",
    )
    fecha_sesion = models.DateField()
    creada_en = models.DateTimeField(default=timezone.now, editable=False)
    editada_en = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ("-fecha_sesion", "-creada_en", "-pk")
        verbose_name = "nota clínica"
        verbose_name_plural = "notas clínicas"
        indexes = [
            models.Index(fields=("ficha", "-fecha_sesion"), name="nota_clinica_ficha_idx"),
        ]

    def __str__(self):
        # Nunca el texto.
        return f"Nota clínica {self.pk} ({self.fecha_sesion:%d/%m/%Y})"

    @property
    def editable_hasta(self):
        return self.creada_en + plazo_edicion()

    def es_editable(self, ahora=None):
        """Whether it can still be edited or deleted (only by its professional)."""
        return (ahora or timezone.now()) < self.editable_hasta


class AgregadoNota(_TextoCifrado):
    """An addendum to a note that can no longer be edited. Immutable once created."""

    nota = models.ForeignKey(NotaClinica, on_delete=models.CASCADE, related_name="agregados")
    creado_en = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ("creado_en", "pk")
        verbose_name = "agregado de nota clínica"
        verbose_name_plural = "agregados de notas clínicas"

    def __str__(self):
        return f"Agregado {self.pk} de la nota {self.nota_id}"


class DescargaNotas(models.Model):
    """Audit log: a professional downloaded clinical notes. Never the content.

    ``ficha`` is the patient's file for a per-patient download, or ``None``
    for the full download (``completa``). If the file is deleted later (the
    professional closed their account) the row stays, without the file.
    """

    psicologo = models.ForeignKey(
        Psicologo, on_delete=models.CASCADE, related_name="descargas_notas"
    )
    ficha = models.ForeignKey(
        FichaPaciente,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="descargas_notas",
    )
    completa = models.BooleanField(default=False)
    creada_en = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-creada_en", "-pk")
        verbose_name = "descarga de notas clínicas"
        verbose_name_plural = "descargas de notas clínicas"

    def __str__(self):
        alcance = "todas" if self.completa else f"ficha {self.ficha_id}"
        return f"Descarga de notas ({alcance}) de {self.psicologo_id}"
