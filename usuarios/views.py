"""HTTP views for account registration and authentication pages."""

from django.contrib.auth import login
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render

from turnos.models import (
    Persona,
    Psicologo,
    clave_matricula,
    normalizar_dni,
    normalizar_matricula,
)

from .forms import RegisterForm


MENSAJE_REGISTRO_FALLIDO = "No se pudo completar el registro. Intentá nuevamente."


def _error_de_registro_concurrente(form):
    """Map an IntegrityError from a concurrent signup to a form error.

    The form validated email, DNI and matrícula as free, but another signup
    may have taken them before the insert. Called after the rollback, so the
    lookups see the row that won the race.
    """
    datos = form.cleaned_data
    if Persona.objects.filter(email__iexact=datos.get("email", "")).exists():
        form.add_error("email", "Ese correo ya está registrado.")
    elif datos.get("dni") and Persona.objects.filter(dni=normalizar_dni(datos["dni"])).exists():
        form.add_error("dni", "Ya existe una cuenta con ese DNI.")
    elif Psicologo.objects.filter(
        matricula_clave=clave_matricula(normalizar_matricula(datos.get("matricula")))
    ).exists():
        form.add_error("matricula", "Esa matrícula ya está registrada.")
    else:
        # Username or public-agenda slug taken concurrently (the slug is
        # already retried in Psicologo.save), or another constraint.
        form.add_error(None, MENSAJE_REGISTRO_FALLIDO)


def register(request):
    """Create and sign in a psychologist account."""
    form = RegisterForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            # Persona and Psicologo rows must be created together or not at all.
            with transaction.atomic():
                user = form.save()
                persona_fields = {
                    field.attname: getattr(user, field.attname)
                    for field in user._meta.concrete_fields
                    if not field.primary_key
                }
                Psicologo.objects.create(
                    **persona_fields,
                    persona_ptr=user,
                    matricula=form.cleaned_data["matricula"],
                )
        except IntegrityError:
            _error_de_registro_concurrente(form)
        else:
            login(request, user)
            return redirect("turnos:agenda")

    return render(request, "usuarios/register.html", {"form": form})
