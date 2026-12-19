"""Baja de cuentas (derecho de supresión, Ley 25.326 art. 16): anonimización.

Una cuenta dada de baja no se borra: sus turnos y pagos son también registros
del profesional y de la contabilidad. Lo que se hace es reemplazar todos sus
datos personales y bloquear el acceso (ver docs/PRIVACIDAD.md, con la lista
de qué se anonimiza y qué se conserva).

Reglas (``motivos_baja``): no se puede con turnos próximos sin cancelar,
series activas, reservas online en curso, pagos de Mercado Pago sin resolver
o "a devolver". El profesional, además, tiene que poder desvincular su
cuenta de Mercado Pago (``pagos.cuentas.desvincular`` y sus bloqueos); su
suscripción Pro vigente se cancela antes (``planes.services.cancelar_suscripcion``).

Concurrencia: la suscripción se cancela ANTES y FUERA de la transacción
(llama a Mercado Pago). La baja corre en una transacción con el lock del
profesional (el mismo que toman las reservas, así no entra un turno nuevo en
el medio) y el de su fila de ``Persona``; un paciente toma solo el de su
``Persona``. Todo camino que le da a una cuenta EXISTENTE un turno, una serie
o una retención toma ese mismo lock (``turnos.services.bloquear_paciente_activo``)
después del del profesional y antes de las filas de turnos: así la baja espera
a la reserva (y la ve al revisar de nuevo las reglas) o la reserva espera a la
baja (y la rechaza). Orden: profesional -> persona -> turnos/series/pagos. La
baja de un paciente que no es profesional nunca toma un profesional, así que
no hay ciclo. Excepción conocida: ``Psicologo`` hereda de ``Persona`` y su
``select_for_update()`` sin ``of=`` también bloquea la ``Persona`` del
profesional, así que dos profesionales que se agendan mutuamente como
pacientes en el mismo instante pueden cruzarse; PostgreSQL detecta el
deadlock y aborta una transacción (se reintenta; nada queda inconsistente).
Ver docs/PAGOS.md (concurrencia). Bajo el
lock se vuelven a revisar las reglas. Nada de HTTP con el lock tomado.

Notas clínicas (app historia, ver docs/PRIVACIDAD.md): las fichas de un
paciente que tienen notas NO se borran: antes de anonimizar se copian en la
ficha su nombre, apellido, DNI y fecha de nacimiento
(``historia.services.conservar_historias_del_paciente``), porque la historia
clínica se conserva (Ley 26.529, art. 18). Las fichas sin notas se borran
como siempre. Las de un profesional se borran todas: primero sus notas, en
forma explícita (``NotaClinica.ficha`` es PROTECT), y después las fichas; si la baja la pide el propio profesional y tiene notas, tiene que
confirmar que entiende que se borran (``confirmo_borrar_notas``).

Sesiones: no se borran filas de sesión. Quedan inválidas solas: la cuenta
queda inactiva y con otro hash de contraseña, y ``ModelBackend.get_user`` las
rechaza en el próximo request. Las filas vencidas las limpia
``manage.py clearsessions`` (cron diario, ver docs/PRIVACIDAD.md).
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.crypto import get_random_string

from historia.models import NotaClinica
from historia.services import (
    conservar_historias_del_paciente,
    fichas_sin_notas,
    resumen_notas,
)
from pagos.cuentas import DesvinculacionNoPermitida, desvincular, motivo_no_desvinculable
from pagos.models import CuentaMercadoPago, Pago
from pagos.services import borrar_textos_libres_de_eventos
from planes.models import AccionAdmin
from planes.services import SuscripcionNoCancelable, cancelar_suscripcion, suscripcion_vigente_de
from turnos.models import (
    DOMINIO_BAJA,
    AltaPaciente,
    Bloqueo,
    EnvioVerificacionReserva,
    FichaPaciente,
    Horario,
    ObraSocialProfesional,
    Paciente,
    Persona,
    Psicologo,
    ReenvioInvitacion,
    SLUG_ALFABETO_SUFIJO,
    Serie,
    Turno,
    es_email_de_baja,
)

from .models import BajaCuenta, ExportacionDatos, IntentoBajaFallido

logger = logging.getLogger(__name__)

ESTADOS_ACTIVOS = (Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO)
ESTADOS_RETENCION = (Turno.ESTADO_POR_VERIFICAR, Turno.ESTADO_PENDIENTE_PAGO)

MENSAJE_YA_DADA_DE_BAJA = "La cuenta ya fue dada de baja."
MENSAJE_CUENTA_ADMIN = (
    "Las cuentas de administración del sitio no se pueden dar de baja desde acá."
)
MENSAJE_PACIENTE_TURNOS_FUTUROS = (
    "Hay turnos próximos sin cancelar o una serie de turnos activa. Cancelalos desde "
    "\"Mis turnos\" (o pedile al profesional que los cancele) y volvé a intentarlo."
)
MENSAJE_PROFESIONAL_TURNOS_FUTUROS = (
    "Hay turnos próximos sin cancelar o series de turnos activas. Cancelalos desde la "
    "agenda y desde \"Series de turnos\" y volvé a intentarlo."
)
MENSAJE_RESERVAS_EN_CURSO = (
    "Hay reservas online en curso (esperando la confirmación por mail o el pago). "
    "Esperá a que se confirmen o venzan (como mucho una hora) y volvé a intentarlo."
)
MENSAJE_PAGOS_EN_CURSO = (
    "Hay pagos de Mercado Pago sin resolver (pendientes o en proceso). Esperá a que se "
    "acrediten o venzan y volvé a intentarlo."
)
MENSAJE_PAGOS_A_DEVOLVER_PACIENTE = (
    "Hay pagos marcados \"A devolver\" que el profesional todavía no te devolvió. "
    "La cuenta se puede dar de baja cuando se resuelvan."
)
MENSAJE_PAGOS_A_DEVOLVER_PROFESIONAL = (
    "Hay pagos marcados \"A devolver\". Resolvelos desde \"Pagos\" y volvé a intentarlo."
)
MENSAJE_MP_NO_DESVINCULABLE = "La cuenta de Mercado Pago no se puede desvincular todavía: {motivo}"
MENSAJE_SUSCRIPCION_NO_CANCELADA = (
    "No se pudo cancelar la suscripción al plan Pro ({motivo}). La cuenta no se dio de "
    "baja: probá de nuevo en unos minutos."
)
MENSAJE_CONFIRMAR_BORRADO_NOTAS = (
    "Tenés notas clínicas: para dar de baja la cuenta, marcá la casilla que confirma "
    "que entendés que se borran todas."
)
MENSAJE_SUSCRIPCION_VIGENTE = (
    "La suscripción al plan Pro todavía figura vigente. Probá de nuevo en unos minutos."
)
# Primer motivo cuando la suscripción ya se canceló (paso 2) y después la
# revisión bajo el lock rechazó la baja: la cancelación no se deshace.
MENSAJE_SUSCRIPCION_YA_CANCELADA = (
    "Tu suscripción al plan Pro ya fue cancelada (no se te va a volver a cobrar), "
    "pero la cuenta no se dio de baja por lo siguiente:"
)

# ``DOMINIO_BAJA`` viene de turnos.models (compartido con los puntos de envío
# de mails, que nunca le escriben): dominio sin punto, no es un mail válido
# para los formularios, así que nadie puede registrarse con él.


class BajaNoPermitida(Exception):
    """The account cannot be closed now; ``motivos`` are messages for the screen."""

    def __init__(self, motivos):
        self.motivos = list(motivos)
        super().__init__(" ".join(self.motivos))


@dataclass(frozen=True)
class Roles:
    paciente: object = None  # Paciente o None
    psicologo: object = None  # Psicologo o None

    @property
    def tipo(self):
        if self.psicologo is not None:
            return BajaCuenta.TIPO_PROFESIONAL
        if self.paciente is not None:
            return BajaCuenta.TIPO_PACIENTE
        return BajaCuenta.TIPO_SIN_PERFIL


# Contraseñas incorrectas al confirmar la baja: como mucho MAX por ventana.
MAX_INTENTOS_BAJA = 5
VENTANA_INTENTOS_BAJA = timedelta(hours=1)


def intentos_baja_agotados(persona, ahora=None):
    """Whether the account already typed a wrong password ``MAX_INTENTOS_BAJA`` times in the window."""
    ahora = ahora or timezone.now()
    return (
        IntentoBajaFallido.objects.filter(
            persona_id=persona.pk, creado_en__gt=ahora - VENTANA_INTENTOS_BAJA
        ).count()
        >= MAX_INTENTOS_BAJA
    )


def registrar_intento_baja_fallido(persona, ahora=None):
    """Log a wrong password on the baja page (and drop the account's old rows)."""
    ahora = ahora or timezone.now()
    IntentoBajaFallido.objects.filter(
        persona_id=persona.pk, creado_en__lte=ahora - VENTANA_INTENTOS_BAJA
    ).delete()
    IntentoBajaFallido.objects.create(persona_id=persona.pk, creado_en=ahora)


def roles_de(persona):
    """The account's patient and professional profiles (either may be ``None``)."""
    return Roles(
        paciente=Paciente.objects.filter(pk=persona.pk).first(),
        psicologo=Psicologo.objects.filter(pk=persona.pk).first(),
    )


def es_cuenta_admin(persona):
    """Staff, superuser or the panel's administrator (``ADMIN_EMAIL``)."""
    email_admin = (settings.ADMIN_EMAIL or "").strip().lower()
    return bool(
        persona.is_staff
        or persona.is_superuser
        or (email_admin and (persona.email or "").strip().lower() == email_admin)
    )


def _q_futuro(ahora):
    """Appointments that start now or later (local date and time)."""
    local = timezone.localtime(ahora)
    hoy, hora = local.date(), local.time().replace(tzinfo=None)
    return Q(fecha__gt=hoy) | Q(fecha=hoy, hora__gte=hora)


def _q_serie_activa(ahora):
    hoy = timezone.localtime(ahora).date()
    return Q(activa=True) & (Q(fecha_fin__isnull=True) | Q(fecha_fin__gte=hoy))


def _q_pagos_en_curso():
    return Q(estado=Pago.ESTADO_PENDIENTE) & ~Q(mp_preference_id="") | Q(
        estado=Pago.ESTADO_EN_PROCESO
    )


def _motivos_paciente(paciente, ahora):
    motivos = []
    turnos = Turno.objects.filter(paciente_id=paciente.pk)
    if turnos.filter(estado__in=ESTADOS_ACTIVOS).filter(_q_futuro(ahora)).exists() or (
        Serie.objects.filter(paciente_id=paciente.pk).filter(_q_serie_activa(ahora)).exists()
    ):
        motivos.append(MENSAJE_PACIENTE_TURNOS_FUTUROS)
    if turnos.filter(
        estado=Turno.ESTADO_PENDIENTE_PAGO, retencion_liberada=False, retenido_hasta__gt=ahora
    ).exists():
        motivos.append(MENSAJE_RESERVAS_EN_CURSO)
    pagos = Pago.objects.filter(turno__paciente_id=paciente.pk)
    if pagos.filter(_q_pagos_en_curso()).exists():
        motivos.append(MENSAJE_PAGOS_EN_CURSO)
    if pagos.filter(estado=Pago.ESTADO_A_DEVOLVER).exists():
        motivos.append(MENSAJE_PAGOS_A_DEVOLVER_PACIENTE)
    return motivos


def _motivos_profesional(psicologo, ahora):
    motivos = []
    turnos = Turno.objects.filter(psicologo_id=psicologo.pk)
    if turnos.filter(estado__in=ESTADOS_ACTIVOS).filter(_q_futuro(ahora)).exists() or (
        Serie.objects.filter(psicologo_id=psicologo.pk).filter(_q_serie_activa(ahora)).exists()
    ):
        motivos.append(MENSAJE_PROFESIONAL_TURNOS_FUTUROS)
    if turnos.filter(
        estado__in=ESTADOS_RETENCION, retencion_liberada=False, retenido_hasta__gt=ahora
    ).exists():
        motivos.append(MENSAJE_RESERVAS_EN_CURSO)
    pagos = Pago.objects.filter(psicologo_id=psicologo.pk)
    if pagos.filter(_q_pagos_en_curso()).exists():
        motivos.append(MENSAJE_PAGOS_EN_CURSO)
    if pagos.filter(estado=Pago.ESTADO_A_DEVOLVER).exists():
        motivos.append(MENSAJE_PAGOS_A_DEVOLVER_PROFESIONAL)
    if not motivos:
        cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
        if cuenta is not None:
            motivo = motivo_no_desvinculable(psicologo, ahora=ahora, cuenta=cuenta)
            if motivo:
                motivos.append(MENSAJE_MP_NO_DESVINCULABLE.format(motivo=motivo))
    return motivos


def motivos_baja(persona, ahora=None, roles=None):
    """Why the account cannot be closed now (list of messages; empty = it can).

    Only reads. The Pro subscription is not a reason: ``dar_de_baja``
    cancels it first.
    """
    ahora = ahora or timezone.now()
    if persona.dado_de_baja_en is not None:
        return [MENSAJE_YA_DADA_DE_BAJA]
    if es_cuenta_admin(persona):
        return [MENSAJE_CUENTA_ADMIN]
    roles = roles or roles_de(persona)
    motivos = []
    if roles.paciente is not None:
        motivos += _motivos_paciente(roles.paciente, ahora)
    if roles.psicologo is not None:
        motivos += [m for m in _motivos_profesional(roles.psicologo, ahora) if m not in motivos]
    return motivos


def tiene_suscripcion_vigente(persona, roles=None):
    """Whether the professional has a Pro subscription that the baja will cancel."""
    roles = roles or roles_de(persona)
    return roles.psicologo is not None and suscripcion_vigente_de(roles.psicologo) is not None


def email_de_baja(persona_id):
    """The non-routable, unique email that replaces the account's one."""
    return f"baja-{persona_id}@{DOMINIO_BAJA}"


def _anonimizar_persona(persona_id, ahora):
    """Replace every personal field of ``Persona`` and block the access.

    ``username`` with a dot: ``username_para_email`` (slugify) never
    generates one, so it cannot collide with a real account.
    """
    Persona.objects.filter(pk=persona_id).update(
        username=f"baja.{persona_id}",
        email=email_de_baja(persona_id),
        first_name="",
        last_name="",
        dni=None,
        genero="",
        telefono="",
        password=make_password(None),
        is_active=False,
        is_staff=False,
        is_superuser=False,
        last_login=None,
        dado_de_baja_en=ahora,
    )
    persona = Persona.objects.get(pk=persona_id)
    persona.groups.clear()
    persona.user_permissions.clear()


def _anonimizar_paciente(paciente, email_original):
    Paciente.objects.filter(pk=paciente.pk).update(
        fechaNacimiento=None, obraSocial=None, aporte=None
    )
    # La etiqueta de obra social que le puso cada profesional y las carteras.
    # Las fichas con notas clínicas se conservan (ya con la copia de sus
    # datos, ver conservar_historias_del_paciente en _dar_de_baja_bajo_lock).
    fichas_sin_notas(FichaPaciente.objects.filter(paciente_id=paciente.pk)).delete()
    Psicologo.pacientes.through.objects.filter(paciente_id=paciente.pk).delete()
    Serie.objects.filter(paciente_id=paciente.pk).update(activa=False)
    # Reservas por verificar (nunca tienen pagos): con su cuenta o con su mail.
    Turno.objects.filter(estado=Turno.ESTADO_POR_VERIFICAR).filter(
        Q(paciente_id=paciente.pk) | Q(paciente__isnull=True, reserva_email__iexact=email_original)
    ).delete()
    _vaciar_datos_de_reserva(Turno.objects.filter(paciente_id=paciente.pk))


def _anonimizar_profesional(psicologo):
    sufijo = get_random_string(6, SLUG_ALFABETO_SUFIJO)
    # update(): Psicologo.save recalcularía la clave desde la matrícula vacía.
    # "BAJA-<id>" no choca con ninguna clave real (clave_matricula saca los guiones).
    Psicologo.objects.filter(pk=psicologo.pk).update(
        matricula="",
        matricula_clave=f"BAJA-{psicologo.pk}",
        slug=f"baja-{psicologo.pk}-{sufijo}",
    )
    Horario.objects.filter(psicologo_id=psicologo.pk).delete()
    # El motivo de un bloqueo es texto libre (puede nombrar personas).
    Bloqueo.objects.filter(psicologo_id=psicologo.pk).delete()
    # Sus notas clínicas (los agregados caen por CASCADE), también las de
    # pacientes que ya habían dado de baja su cuenta. Explícito y antes de las
    # fichas: NotaClinica.ficha es PROTECT, así ningún otro borrado se las lleva.
    NotaClinica.objects.filter(ficha__psicologo_id=psicologo.pk).delete()
    FichaPaciente.objects.filter(psicologo_id=psicologo.pk).delete()
    ObraSocialProfesional.objects.filter(psicologo_id=psicologo.pk).delete()
    # Sus pacientes conservan sus cuentas: solo salen de la cartera.
    Psicologo.pacientes.through.objects.filter(psicologo_id=psicologo.pk).delete()
    Serie.objects.filter(psicologo_id=psicologo.pk).update(activa=False)
    AltaPaciente.objects.filter(psicologo_id=psicologo.pk).delete()
    ReenvioInvitacion.objects.filter(psicologo_id=psicologo.pk).delete()
    # Reservas por verificar vencidas (las vigentes impiden la baja).
    Turno.objects.filter(psicologo_id=psicologo.pk, estado=Turno.ESTADO_POR_VERIFICAR).delete()
    _vaciar_datos_de_reserva(Turno.objects.filter(psicologo_id=psicologo.pk))


def _vaciar_datos_de_reserva(turnos):
    turnos.exclude(
        reserva_email="", reserva_nombre="", reserva_apellido="", reserva_telefono="",
        reserva_ip__isnull=True,
    ).update(
        reserva_email="",
        reserva_nombre="",
        reserva_apellido="",
        reserva_telefono="",
        reserva_ip=None,
        reserva_version_privacidad="",
        reserva_version_terminos="",
    )


def _borrar_textos_libres(roles):
    """Free text typed by the professional in the payment events of the account.

    ``EventoPago.detalle`` after "Devuelto por fuera de Mercado Pago:" or
    "Revisado por el profesional." may name the patient: replaced (see
    ``pagos.services.borrar_textos_libres_de_eventos``), with the statuses
    and amounts kept. ``AccionAdmin.detalle`` is always generated by the
    system (dates, percentages, limits): nothing to clean there.
    """
    if roles.paciente is not None:
        borrar_textos_libres_de_eventos(Pago.objects.filter(turno__paciente_id=roles.paciente.pk))
    if roles.psicologo is not None:
        borrar_textos_libres_de_eventos(Pago.objects.filter(psicologo_id=roles.psicologo.pk))


def _avisar_baja(email, nombre, tipo):
    """Email the account's (original) address that it was closed. Never raises.

    Runs after the commit: any error is logged with its type only (a
    traceback could carry the address of an account that is already
    anonymized) and never reaches the response.
    """
    if not email or es_email_de_baja(email):
        return
    try:
        contexto = {
            "nombre": nombre,
            "es_profesional": tipo == BajaCuenta.TIPO_PROFESIONAL,
            "url_privacidad": f"{settings.SITE_URL.rstrip('/')}{reverse('usuarios:privacidad')}",
            "email_contacto": settings.LEGAL_CONTACTO_EMAIL,
        }
        with translation.override(settings.LANGUAGE_CODE):
            texto = render_to_string("usuarios/emails/baja_cuenta.txt", contexto)
        send_mail(
            "Tu cuenta de Psiquito fue dada de baja",
            texto,
            settings.DEFAULT_FROM_EMAIL,
            [email],
            fail_silently=False,
        )
    except Exception as exc:
        # Solo el tipo: ni el mail ni el traceback (la cuenta ya está anonimizada).
        logger.error("No se pudo enviar el aviso de baja de una cuenta (%s).", type(exc).__name__)


def tiene_notas_clinicas(roles):
    """``(notas, pacientes)`` the professional wrote, or ``(0, 0)`` (not a professional)."""
    if roles.psicologo is None:
        return 0, 0
    return resumen_notas(roles.psicologo)


def _motivos_notas(roles, origen, confirmo_borrar_notas):
    """The checkbox about deleting the clinical notes (own baja of a professional with notes)."""
    if (
        origen == BajaCuenta.ORIGEN_USUARIO
        and not confirmo_borrar_notas
        and tiene_notas_clinicas(roles)[0]
    ):
        return [MENSAJE_CONFIRMAR_BORRADO_NOTAS]
    return []


def dar_de_baja(
    persona,
    origen=BajaCuenta.ORIGEN_USUARIO,
    admin=None,
    ahora=None,
    confirmo_borrar_notas=False,
):
    """Close the account: anonymize it, keep its appointments and payments.

    Raises ``BajaNoPermitida`` (nothing changes) when ``motivos_baja`` gives
    any reason, when the Pro subscription cannot be cancelled, or when the
    Mercado Pago account cannot be unlinked. A professional closing their own
    account (``origen`` usuario) who has clinical notes must also pass
    ``confirmo_borrar_notas`` (checked again under the lock): the notes are
    deleted. From the admin panel they are deleted all the same. Steps:

    1. ``motivos_baja`` (read only, no lock).
    2. Professional with a current Pro subscription: ``cancelar_suscripcion``
       (calls Mercado Pago: outside any transaction or lock).
    3. One transaction: lock (the professional, or the account's row), check
       the rules again, unlink the MP account (``pagos.cuentas.desvincular``,
       same lock), anonymize (``_anonimizar_*``), log a ``BajaCuenta`` (and,
       from the panel for a professional, an ``AccionAdmin``).
    4. After the commit: the notice to the original email (never raises).
       The sessions are not deleted: they stop working by themselves (see
       the module docstring); the view logs out the current one.

    Returns the ``BajaCuenta``.
    """
    ahora = ahora or timezone.now()
    roles = roles_de(persona)
    # La casilla de las notas también va ANTES de cancelar la suscripción en
    # Mercado Pago (y se revisa otra vez bajo el lock).
    motivos = motivos_baja(persona, ahora, roles) + _motivos_notas(
        roles, origen, confirmo_borrar_notas
    )
    if motivos:
        raise BajaNoPermitida(motivos)
    suscripcion_cancelada = False
    if roles.psicologo is not None and suscripcion_vigente_de(roles.psicologo) is not None:
        try:
            cancelar_suscripcion(roles.psicologo, ahora=ahora)
        except SuscripcionNoCancelable as exc:
            motivo = str(exc).rstrip(".")
            raise BajaNoPermitida([MENSAJE_SUSCRIPCION_NO_CANCELADA.format(motivo=motivo)]) from None
        suscripcion_cancelada = True

    try:
        return _dar_de_baja_bajo_lock(
            persona, origen, admin, ahora, roles, confirmo_borrar_notas
        )
    except BajaNoPermitida as exc:
        if suscripcion_cancelada:
            raise BajaNoPermitida([MENSAJE_SUSCRIPCION_YA_CANCELADA, *exc.motivos]) from None
        raise


def _dar_de_baja_bajo_lock(persona, origen, admin, ahora, roles, confirmo_borrar_notas=False):
    """Step 3 of ``dar_de_baja`` (one transaction); returns the ``BajaCuenta``."""
    with transaction.atomic():
        if roles.psicologo is not None:
            Psicologo.objects.select_for_update().get(pk=persona.pk)
        persona = Persona.objects.select_for_update(of=("self",)).get(pk=persona.pk)
        roles = roles_de(persona)
        motivos = motivos_baja(persona, ahora, roles)
        if roles.psicologo is not None and suscripcion_vigente_de(roles.psicologo) is not None:
            motivos.append(MENSAJE_SUSCRIPCION_VIGENTE)
        motivos += _motivos_notas(roles, origen, confirmo_borrar_notas)
        if motivos:
            raise BajaNoPermitida(motivos)
        if roles.psicologo is not None:
            try:
                desvincular(roles.psicologo, actor=admin or persona)
            except DesvinculacionNoPermitida as exc:
                raise BajaNoPermitida([str(exc)]) from None

        email_original, nombre = persona.email, persona.first_name
        # Cuántas notas se borran (solo los números, para el historial del panel).
        notas_borradas, pacientes_con_notas = tiene_notas_clinicas(roles)
        if roles.paciente is not None:
            # ANTES de anonimizar: copia sus datos en las fichas con notas.
            conservar_historias_del_paciente(persona.pk, ahora)
        _anonimizar_persona(persona.pk, ahora)
        if roles.paciente is not None:
            _anonimizar_paciente(roles.paciente, email_original)
        if roles.psicologo is not None:
            _anonimizar_profesional(roles.psicologo)
        _borrar_textos_libres(roles)
        EnvioVerificacionReserva.objects.filter(email__iexact=email_original).delete()
        ExportacionDatos.objects.filter(persona_id=persona.pk).delete()
        IntentoBajaFallido.objects.filter(persona_id=persona.pk).delete()

        baja = BajaCuenta.objects.create(
            persona_id=persona.pk,
            tipo=roles.tipo,
            origen=origen,
            admin=admin if origen == BajaCuenta.ORIGEN_ADMIN else None,
            realizada_en=ahora,
        )
        if origen == BajaCuenta.ORIGEN_ADMIN and roles.psicologo is not None:
            AccionAdmin.objects.create(
                psicologo_id=persona.pk,
                admin=admin,
                accion=AccionAdmin.ACCION_DAR_DE_BAJA,
                detalle=(
                    "Cuenta dada de baja y anonimizada. Notas clínicas borradas: "
                    f"{notas_borradas} (de {pacientes_con_notas} "
                    f"paciente{'' if pacientes_con_notas == 1 else 's'})."
                ),
            )
        tipo = roles.tipo
        transaction.on_commit(lambda: _avisar_baja(email_original, nombre, tipo))
    return baja
