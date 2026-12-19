"""Pantallas de notas clínicas (solo para el profesional de cada ficha).

Toda historia ajena, inexistente o sin acceso da 404 (no 403): no se revela
si un paciente tiene notas con otro profesional. Quien no es profesional
recibe 403, como en el resto del panel. Los cambios son solo por POST (con
CSRF). Las páginas y las descargas no se guardan en caché
(``never_cache`` / ``Cache-Control: no-store``) y el texto de las notas no
va a los reportes de error (``sensitive_post_parameters``; además el mail de
500 nunca lleva valores del POST, ver psiquito/reporte_errores.py).
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import cifrado, services
from .forms import AgregadoNotaForm, NotaClinicaForm
from .services import HistoriaNoEncontrada, NotaNoPermitida

MENSAJE_SIN_PERMISO = "Solo los profesionales tienen notas clínicas."


def _psicologo_o_403(request):
    if hasattr(request.user, "psicologo"):
        return request.user.psicologo, None
    return None, HttpResponseForbidden(MENSAJE_SIN_PERMISO)


def _historia_o_404(psicologo, id_paciente):
    try:
        return services.historia_de(psicologo, id_paciente)
    except HistoriaNoEncontrada:
        raise Http404() from None


def _nota_o_404(psicologo, id_nota):
    nota = services.nota_del_psicologo(psicologo, id_nota)
    if nota is None:
        raise Http404()
    return nota


def _url_paciente(id_paciente, nota=None):
    url = reverse("historia:paciente", args=[id_paciente])
    return f"{url}#nota-{nota}" if nota else url


def _form_nota(psicologo, paciente, nota=None, data=None):
    initial = {}
    auto_id = "nueva-nota-%s"
    if nota is not None:
        initial = {"fecha_sesion": nota.fecha_sesion, "turno": nota.turno, "texto": nota.texto}
        auto_id = f"nota-{nota.pk}-%s"
    return NotaClinicaForm(
        data, initial=initial, psicologo=psicologo, paciente=paciente, auto_id=auto_id
    )


def _form_agregado(nota, data=None):
    return AgregadoNotaForm(data, auto_id=f"agregado-{nota.pk}-%s")


def _render_paciente(request, psicologo, historia, form=None, error_nota=None, status=200):
    """The patient's notes page.

    ``error_nota`` is ``(id_nota, form)``: the edition or addendum form of
    that note, bound and with its errors.
    """
    configurado = cifrado.configurado()
    ahora = timezone.now()
    for nota in historia.notas:
        nota.editable = nota.es_editable(ahora)
        if not (historia.puede_escribir and configurado):
            continue
        form_error = error_nota[1] if error_nota and error_nota[0] == nota.pk else None
        if nota.editable:
            if isinstance(form_error, NotaClinicaForm):
                nota.form_edicion, nota.con_error = form_error, True
            else:
                nota.form_edicion = _form_nota(psicologo, historia.paciente, nota)
        elif isinstance(form_error, AgregadoNotaForm):
            nota.form_agregado, nota.con_error = form_error, True
        else:
            nota.form_agregado = _form_agregado(nota)
        if form_error is not None and not getattr(nota, "con_error", False):
            # El estado de la nota cambió (p. ej. se venció el plazo): el error va arriba.
            for error in form_error.non_field_errors():
                messages.error(request, error)
    if historia.puede_escribir and configurado and form is None:
        form = _form_nota(psicologo, historia.paciente)
    return render(
        request,
        "historia/paciente.html",
        {
            "psicologo": psicologo,
            "historia": historia,
            "paciente": historia.paciente,
            "form": form,
            "configurado": configurado,
            "horas_edicion": settings.NOTAS_EDICION_HORAS,
            "seccion": "notas",
        },
        status=status,
    )


@login_required
@never_cache
def indice(request):
    """The professional's histories: current patients and closed accounts with notes."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    cantidad_notas, cantidad_pacientes = services.resumen_notas(psicologo)
    return render(
        request,
        "historia/indice.html",
        {
            "psicologo": psicologo,
            **services.historias_del_psicologo(psicologo),
            "cantidad_notas": cantidad_notas,
            "cantidad_pacientes": cantidad_pacientes,
            "configurado": cifrado.configurado(),
            "horas_edicion": settings.NOTAS_EDICION_HORAS,
            "seccion": "notas",
        },
    )


@login_required
@never_cache
@sensitive_post_parameters("texto")
def paciente(request, id_paciente):
    """GET: the patient's notes. POST: write a new note."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    historia = _historia_o_404(psicologo, id_paciente)
    if request.method != "POST":
        return _render_paciente(request, psicologo, historia)

    if not historia.puede_escribir:
        messages.error(request, services.MENSAJE_PACIENTE_DADO_DE_BAJA)
        return redirect(_url_paciente(id_paciente))
    if not cifrado.configurado():
        messages.error(request, services.MENSAJE_NO_CONFIGURADO)
        return redirect(_url_paciente(id_paciente))
    form = _form_nota(psicologo, historia.paciente, data=request.POST)
    if form.is_valid():
        try:
            nota = services.crear_nota(
                psicologo,
                historia.paciente,
                form.cleaned_data["fecha_sesion"],
                form.cleaned_data["texto"],
                turno=form.cleaned_data["turno"],
            )
        except HistoriaNoEncontrada:
            raise Http404() from None
        except NotaNoPermitida as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Guardaste la nota.")
            return redirect(_url_paciente(id_paciente, nota.pk))
    return _render_paciente(request, psicologo, historia, form=form, status=400)


@login_required
@never_cache
@require_POST
@sensitive_post_parameters("texto")
def editar_nota(request, id_nota):
    """Edit a note while it is editable (the window is checked in the service)."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    nota = _nota_o_404(psicologo, id_nota)
    id_paciente = nota.ficha.paciente_id
    historia = _historia_o_404(psicologo, id_paciente)
    if not cifrado.configurado():
        messages.error(request, services.MENSAJE_NO_CONFIGURADO)
        return redirect(_url_paciente(id_paciente))
    form = _form_nota(psicologo, historia.paciente, nota=nota, data=request.POST)
    if form.is_valid():
        try:
            services.editar_nota(
                psicologo,
                nota,
                form.cleaned_data["fecha_sesion"],
                form.cleaned_data["texto"],
                turno=form.cleaned_data["turno"],
            )
        except NotaNoPermitida as exc:
            historia = _historia_o_404(psicologo, id_paciente)
            nota_actual = next((n for n in historia.notas if n.pk == nota.pk), None)
            if nota_actual is None or not historia.puede_escribir:
                messages.error(request, str(exc))
                return redirect(_url_paciente(id_paciente))
            if not nota_actual.es_editable():
                # Se venció el plazo mientras escribía: no se pierde el texto,
                # se ofrece como agregado.
                form = _form_agregado(nota, data={"texto": form.cleaned_data["texto"]})
                form.is_valid()
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Guardaste los cambios de la nota.")
            return redirect(_url_paciente(id_paciente, nota.pk))
    return _render_paciente(request, psicologo, historia, error_nota=(nota.pk, form), status=400)


@login_required
@never_cache
@require_POST
def borrar_nota(request, id_nota):
    """Delete a note while it is editable."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    nota = _nota_o_404(psicologo, id_nota)
    id_paciente = nota.ficha.paciente_id
    _historia_o_404(psicologo, id_paciente)
    try:
        services.borrar_nota(psicologo, nota)
    except NotaNoPermitida as exc:
        messages.error(request, str(exc))
        return redirect(_url_paciente(id_paciente, nota.pk))
    messages.success(request, "Borraste la nota.")
    return redirect(_url_paciente(id_paciente))


@login_required
@never_cache
@require_POST
@sensitive_post_parameters("texto")
def agregar_agregado(request, id_nota):
    """Add an addendum to a fixed note."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    nota = _nota_o_404(psicologo, id_nota)
    id_paciente = nota.ficha.paciente_id
    historia = _historia_o_404(psicologo, id_paciente)
    if not cifrado.configurado():
        messages.error(request, services.MENSAJE_NO_CONFIGURADO)
        return redirect(_url_paciente(id_paciente))
    form = _form_agregado(nota, data=request.POST)
    if form.is_valid():
        try:
            services.agregar_agregado(psicologo, nota, form.cleaned_data["texto"])
        except NotaNoPermitida as exc:
            if not historia.puede_escribir:
                messages.error(request, str(exc))
                return redirect(_url_paciente(id_paciente))
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Guardaste el agregado.")
            return redirect(_url_paciente(id_paciente, nota.pk))
    return _render_paciente(request, psicologo, historia, error_nota=(nota.pk, form), status=400)


def _adjunto(contenido, content_type, nombre):
    respuesta = HttpResponse(contenido, content_type=content_type)
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre}"'
    respuesta["Cache-Control"] = "no-store"
    return respuesta


@login_required
@never_cache
@require_POST
def descargar_paciente(request, id_paciente):
    """The patient's notes as a .txt (to give the patient a copy). Logged, no content."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    historia = _historia_o_404(psicologo, id_paciente)
    if not cifrado.configurado():
        messages.error(request, services.MENSAJE_NO_CONFIGURADO)
        return redirect(_url_paciente(id_paciente))
    if historia.ficha is None or not historia.notas:
        messages.error(request, "Todavía no hay notas de este paciente para descargar.")
        return redirect(_url_paciente(id_paciente))
    nombre, texto = services.descargar_historia(psicologo, historia.ficha)
    return _adjunto(texto.encode("utf-8"), "text/plain; charset=utf-8", nombre)


@login_required
@never_cache
@require_POST
def descargar_todas(request):
    """A .zip with one .txt per patient with notes (closed accounts too). Logged."""
    psicologo, denegado = _psicologo_o_403(request)
    if denegado:
        return denegado
    if not cifrado.configurado():
        messages.error(request, services.MENSAJE_NO_CONFIGURADO)
        return redirect("historia:indice")
    resultado = services.descargar_todas(psicologo)
    if resultado is None:
        messages.error(request, "Todavía no escribiste notas clínicas.")
        return redirect("historia:indice")
    nombre, contenido = resultado
    return _adjunto(contenido, "application/zip", nombre)
