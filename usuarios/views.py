"""HTTP views for account registration, the legal pages and "Mi cuenta"."""

import json
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from planes.services import texto_prueba_gratis
from turnos.models import (
    Persona,
    Psicologo,
    clave_matricula,
    normalizar_dni,
    normalizar_matricula,
)

from . import bajas, exportacion
from .forms import AceptarLegalForm, ConfirmarBajaForm, RegisterForm
from .legal import (
    acepto_vigentes,
    contexto_legal,
    recordar_en_sesion,
    registrar_aceptacion,
    ultima_aceptacion,
)
from .models import AceptacionLegal, BajaCuenta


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
                registrar_aceptacion(user, AceptacionLegal.ORIGEN_REGISTRO)
        except IntegrityError:
            _error_de_registro_concurrente(form)
        else:
            login(request, user)
            recordar_en_sesion(request, user)
            return redirect("turnos:agenda")

    return render(request, "usuarios/register.html", {"form": form})


# --- Páginas legales (públicas) ---


@require_GET
def privacidad(request):
    """Privacy policy (Ley 25.326), public. Draft for a lawyer's review (see the template)."""
    return render(request, "usuarios/privacidad.html", contexto_legal())


def _numero(valor):
    """``Decimal("1.50")`` -> ``"1,5"``; ``Decimal("10.00")`` -> ``"10"``."""
    return f"{Decimal(str(valor)).normalize():f}".replace(".", ",")


@require_GET
def terminos(request):
    """Terms and conditions, public; plan fees and limits read from settings."""
    return render(
        request,
        "usuarios/terminos.html",
        {
            **contexto_legal(),
            "comision_gratis": f"{_numero(settings.PLAN_GRATIS_COMISION_PORCENTAJE)}%",
            "comision_pro": f"{_numero(settings.PLAN_PRO_COMISION_PORCENTAJE)}%",
            "max_pacientes_gratis": settings.PLAN_GRATIS_MAX_PACIENTES,
            "precio_pro_usd": _numero(settings.PLAN_PRO_PRECIO_USD),
            # La duración real de la prueba de Mercado Pago (planes.services).
            "prueba_gratis": texto_prueba_gratis(),
        },
    )


def _siguiente_seguro(request, valor, por_defecto="turnos:agenda"):
    if valor and url_has_allowed_host_and_scheme(
        valor, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return valor
    return reverse(por_defecto)


@login_required
@never_cache
def aceptar_legal(request):
    """Accept the current versions (the middleware sends here whoever did not)."""
    siguiente = _siguiente_seguro(request, request.POST.get("next") or request.GET.get("next"))
    if acepto_vigentes(request.user):
        recordar_en_sesion(request)
        return redirect(siguiente)
    form = AceptarLegalForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        registrar_aceptacion(request.user, AceptacionLegal.ORIGEN_REACEPTACION)
        recordar_en_sesion(request)
        return redirect(siguiente)
    return render(
        request,
        "usuarios/aceptar_legal.html",
        {
            **contexto_legal(),
            "form": form,
            "next": siguiente,
            "acepto_antes": ultima_aceptacion(request.user) is not None,
        },
        status=400 if form.is_bound else 200,
    )


# --- Mi cuenta: descargar mis datos y baja ---


@login_required
@never_cache
def mi_cuenta(request):
    """Account page for patients and professionals: legal texts, export, closing."""
    roles = bajas.roles_de(request.user)
    return render(
        request,
        "usuarios/mi_cuenta.html",
        {
            "es_profesional": roles.psicologo is not None,
            "es_paciente": roles.paciente is not None,
            "ultima_aceptacion": ultima_aceptacion(request.user),
            "minutos_entre_exportaciones": int(
                exportacion.INTERVALO_EXPORTACION.total_seconds() // 60
            ),
            "seccion": "perfil",
        },
    )


@login_required
@require_POST
def descargar_mis_datos(request):
    """JSON with the account's own data (one every ``INTERVALO_EXPORTACION``)."""
    try:
        exportacion.registrar_exportacion(request.user)
    except exportacion.ExportacionLimitada as exc:
        messages.error(request, str(exc))
        return redirect("usuarios:mi_cuenta")
    datos = exportacion.datos_de(request.user)
    respuesta = HttpResponse(
        json.dumps(datos, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2),
        content_type="application/json; charset=utf-8",
    )
    nombre = f"mis-datos-psiquito-{timezone.localdate():%Y%m%d}.json"
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre}"'
    respuesta["Cache-Control"] = "no-store"
    return respuesta


@login_required
@never_cache
def baja_cuenta(request):
    """Close the own account: what happens, what blocks it, password + confirmation.

    POST runs ``bajas.dar_de_baja``; on success, logout of this request
    (the account's other sessions already stopped working) and the "dada de
    baja" page. A professional with clinical notes sees how many will be
    deleted, a link to download them and a required checkbox. Blocked: the
    same page with the reasons (status 400). After
    ``bajas.MAX_INTENTOS_BAJA`` wrong passwords in the window, the password
    is not even checked (status 429).
    """
    usuario = request.user
    roles = bajas.roles_de(usuario)
    # Notas clínicas del profesional: se borran con la baja (aviso + casilla).
    cantidad_notas, pacientes_con_notas = bajas.tiene_notas_clinicas(roles)
    form = ConfirmarBajaForm(
        request.POST or None,
        usuario=usuario,
        intentos_agotados=request.method == "POST" and bajas.intentos_baja_agotados(usuario),
        con_notas=cantidad_notas > 0,
    )
    motivos = bajas.motivos_baja(usuario, roles=roles)
    status = 200
    if request.method == "POST":
        status = 400
        valido = form.is_valid()
        if form.has_error("password", code="contrasena_incorrecta"):
            bajas.registrar_intento_baja_fallido(usuario)
        if form.has_error("password", code="intentos_agotados"):
            status = 429
        if valido and not motivos:
            try:
                bajas.dar_de_baja(
                    usuario,
                    origen=BajaCuenta.ORIGEN_USUARIO,
                    confirmo_borrar_notas=form.cleaned_data.get("confirmar_notas", False),
                )
            except bajas.BajaNoPermitida as exc:
                motivos = exc.motivos
            else:
                logout(request)
                return redirect("usuarios:cuenta_dada_de_baja")
    return render(
        request,
        "usuarios/baja_cuenta.html",
        {
            "form": form,
            "motivos": motivos,
            "es_profesional": roles.psicologo is not None,
            "es_paciente": roles.paciente is not None,
            "suscripcion_vigente": bajas.tiene_suscripcion_vigente(usuario, roles),
            "cantidad_notas": cantidad_notas,
            "pacientes_con_notas": pacientes_con_notas,
            "seccion": "perfil",
        },
        status=status,
    )


@require_GET
def cuenta_dada_de_baja(request):
    """Public page shown after closing the account."""
    return render(request, "usuarios/cuenta_dada_de_baja.html")
