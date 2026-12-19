""""Descargar mis datos" (derecho de acceso, Ley 25.326 art. 14).

Arma un JSON con los datos personales de la cuenta, sus turnos, sus pagos y
sus aceptaciones legales. Solo los de la propia cuenta y nunca datos
internos de Mercado Pago (tokens, ids de preferencia, links de pago, la
cuenta que cobró): de la cuenta de MP vinculada, solo si está vinculada,
desde cuándo y los últimos 4 dígitos del usuario.

Profesional: sus turnos incluyen el nombre y apellido de cada paciente,
porque son registros de su propia agenda (ya los ve en su panel y en el
CSV de "Análisis"); NO van el mail, el DNI ni el teléfono de los pacientes,
que son datos de ellos y no hacen falta para entender el registro.

Notas clínicas (app historia): nunca su texto. El paciente ve, por cada
profesional que le escribió notas, solo cuántas son y que para pedir una
copia tiene que contactarlo (las notas son la historia clínica que lleva el
profesional, Ley 26.529). El profesional ve solo cuántas escribió y la
indicación de usar "Notas clínicas > Descargar todas" (son datos de salud de
sus pacientes, no datos de su cuenta).

Una exportación por cuenta cada ``INTERVALO_EXPORTACION`` (``ExportacionDatos``).
"""

from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from historia.services import notas_por_profesional, resumen_notas
from pagos.cuentas import enmascarar_user_id
from pagos.models import ConfiguracionCobro, CuentaMercadoPago, Pago
from planes.models import Suscripcion
from turnos.models import FichaPaciente, Persona, Psicologo, Serie
from turnos.services import texto_minutos, turnos_reales

from .bajas import roles_de
from .models import AceptacionLegal, ExportacionDatos

INTERVALO_EXPORTACION = timedelta(minutes=10)


class ExportacionLimitada(Exception):
    """Another export of the same account is too recent (message for the screen)."""


def registrar_exportacion(persona, ahora=None):
    """Log an export, or raise ``ExportacionLimitada`` if the previous one is too recent.

    Under the account's row lock, so two simultaneous clicks count as two.
    Rows older than the interval are deleted.
    """
    ahora = ahora or timezone.now()
    with transaction.atomic():
        Persona.objects.select_for_update(of=("self",)).get(pk=persona.pk)
        anterior = (
            ExportacionDatos.objects.filter(
                persona_id=persona.pk, creada_en__gt=ahora - INTERVALO_EXPORTACION
            )
            .order_by("-creada_en")
            .first()
        )
        if anterior is not None:
            espera = anterior.creada_en + INTERVALO_EXPORTACION - ahora
            raise ExportacionLimitada(
                "Ya descargaste tus datos hace poco. Vas a poder volver a descargarlos "
                f"en {texto_minutos(espera)}."
            )
        ExportacionDatos.objects.filter(
            persona_id=persona.pk, creada_en__lte=ahora - INTERVALO_EXPORTACION
        ).delete()
        return ExportacionDatos.objects.create(persona_id=persona.pk, creada_en=ahora)


def _fecha_hora(valor):
    return timezone.localtime(valor).isoformat() if valor else None


def _cuenta(persona, roles):
    return {
        "email": persona.email,
        "nombre": persona.first_name,
        "apellido": persona.last_name,
        "dni": persona.dni or "",
        "genero": persona.genero,
        "telefono": persona.telefono,
        "fecha_de_alta": _fecha_hora(persona.date_joined),
        "ultimo_ingreso": _fecha_hora(persona.last_login),
        "perfiles": [
            nombre
            for nombre, perfil in (("paciente", roles.paciente), ("profesional", roles.psicologo))
            if perfil is not None
        ],
    }


def _aceptaciones(persona):
    return [
        {
            "version_privacidad": aceptacion.version_privacidad,
            "version_terminos": aceptacion.version_terminos,
            "aceptada_en": _fecha_hora(aceptacion.aceptada_en),
            "como": aceptacion.get_origen_display(),
        }
        for aceptacion in AceptacionLegal.objects.filter(persona_id=persona.pk).order_by(
            "aceptada_en", "pk"
        )
    ]


def _turno(turno, con_profesional=False, con_paciente=False):
    datos = {
        "fecha": turno.fecha.isoformat(),
        "hora": turno.hora.strftime("%H:%M"),
        "duracion_minutos": turno.duracion_minutos,
        "modalidad": turno.get_modalidad_display(),
        "estado": turno.get_estado_display(),
        "precio": turno.precio,
        "de_una_serie": turno.serie_id is not None,
        "creado_en": _fecha_hora(turno.creado_en),
    }
    if con_profesional:
        datos["profesional"] = str(turno.psicologo)
    if con_paciente:
        datos["paciente"] = str(turno.paciente) if turno.paciente_id else ""
    return datos


def _pago(pago, con_profesional=False, con_comision=False):
    datos = {
        "turno": f"{pago.turno.fecha.isoformat()} {pago.turno.hora:%H:%M}",
        "estado": pago.get_estado_display(),
        "monto": pago.monto,
        "moneda": pago.moneda,
        "monto_devuelto": pago.monto_devuelto,
        "creado_en": _fecha_hora(pago.creado_en),
        "aprobado_en": _fecha_hora(pago.aprobado_en),
        # Número de operación que figura en el comprobante de Mercado Pago.
        "numero_de_operacion_mp": pago.mp_payment_id or "",
    }
    if con_profesional:
        datos["profesional"] = str(pago.psicologo)
    if con_comision:
        datos["comision_psiquito"] = pago.comision
    return datos


def _paciente(paciente):
    profesionales = Psicologo.objects.filter(pacientes=paciente).order_by("last_name", "pk")
    fichas = FichaPaciente.objects.filter(paciente_id=paciente.pk).select_related(
        "psicologo", "obra_social"
    )
    turnos = (
        turnos_reales()
        .filter(paciente_id=paciente.pk)
        .select_related("psicologo")
        .order_by("fecha", "hora")
    )
    pagos = (
        Pago.objects.filter(turno__paciente_id=paciente.pk)
        .select_related("turno", "psicologo")
        .order_by("creado_en", "pk")
    )
    return {
        "fecha_de_nacimiento": (
            paciente.fechaNacimiento.isoformat() if paciente.fechaNacimiento else None
        ),
        "profesionales": [
            {"nombre": str(psicologo), "matricula": psicologo.matricula}
            for psicologo in profesionales
        ],
        "obras_sociales_que_te_asignaron": [
            {"profesional": str(ficha.psicologo), "obra_social": ficha.obra_social.nombre}
            for ficha in fichas
            if ficha.obra_social_id
        ],
        "turnos": [_turno(turno, con_profesional=True) for turno in turnos],
        "pagos": [_pago(pago, con_profesional=True) for pago in pagos],
        # Solo la cantidad: nunca el texto de las notas.
        "notas_clinicas": [
            {
                "profesional": str(psicologo),
                "cantidad": cantidad,
                "aviso": (
                    f"Tu profesional ({psicologo}) registró {cantidad} "
                    f"nota{'s' if cantidad != 1 else ''} clínica{'s' if cantidad != 1 else ''}. "
                    "Para pedir una copia, contactalo/a."
                ),
            }
            for psicologo, cantidad in notas_por_profesional(paciente)
        ],
    }


def _profesional(psicologo):
    configuracion = ConfiguracionCobro.configuracion_de(psicologo)
    cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
    turnos = (
        turnos_reales()
        .filter(psicologo_id=psicologo.pk)
        .select_related("paciente")
        .order_by("fecha", "hora")
    )
    pagos = (
        Pago.objects.filter(psicologo_id=psicologo.pk)
        .select_related("turno", "psicologo")
        .order_by("creado_en", "pk")
    )
    return {
        "matricula": psicologo.matricula,
        "link_de_la_agenda": reverse("turnos:agenda_publica", args=[psicologo.slug]),
        "duracion_turno_minutos": psicologo.duracion_turno_minutos,
        "precio_turno": psicologo.precio_turno,
        "horas_limite_cambios": psicologo.horas_limite_cambios,
        "horarios": [
            {
                "dia": horario.get_dia_semana_display(),
                "desde": horario.horaInicio.strftime("%H:%M"),
                "hasta": horario.horaFin.strftime("%H:%M"),
            }
            for horario in psicologo.horarios.all()
        ],
        "dias_bloqueados": [
            {"periodo": bloqueo.rango_legible, "motivo": bloqueo.motivo}
            for bloqueo in psicologo.bloqueos.all()
        ],
        "obras_sociales": [obra.nombre for obra in psicologo.obras_sociales.all()],
        "series": [
            {
                "paciente": str(serie.paciente),
                "frecuencia": serie.get_frecuencia_display(),
                "desde": serie.fecha_inicio.isoformat(),
                "hasta": serie.fecha_fin.isoformat() if serie.fecha_fin else None,
                "activa": serie.activa,
            }
            for serie in Serie.objects.filter(psicologo_id=psicologo.pk).select_related("paciente")
        ],
        "cobro_online": {
            "modo": configuracion.get_modo_display(),
            "monto_fijo": configuracion.monto_fijo,
            "porcentaje": configuracion.porcentaje,
            "politica_de_cancelacion": configuracion.politica_cancelacion,
        },
        "cuenta_mercadopago": (
            {
                "vinculada": True,
                "usuario": enmascarar_user_id(cuenta.mp_user_id),
                "vinculada_en": _fecha_hora(cuenta.vinculada_en),
            }
            if cuenta is not None
            else {"vinculada": False}
        ),
        "suscripciones_pro": [
            {
                "estado": suscripcion.get_estado_display(),
                "monto_mensual_ars": suscripcion.monto_ars,
                "creada_en": _fecha_hora(suscripcion.creada_en),
                "cancelada_en": _fecha_hora(suscripcion.cancelada_en),
            }
            for suscripcion in Suscripcion.objects.filter(psicologo_id=psicologo.pk).order_by(
                "creada_en", "pk"
            )
        ],
        # Con el nombre del paciente (registro de la propia agenda), sin su
        # mail, DNI ni teléfono.
        "turnos": [_turno(turno, con_paciente=True) for turno in turnos],
        "pagos": [_pago(pago, con_comision=True) for pago in pagos],
        "notas_clinicas": _notas_profesional(psicologo),
    }


def _notas_profesional(psicologo):
    """Only how many notes there are: they are health data of the patients."""
    cantidad, pacientes = resumen_notas(psicologo)
    return {
        "cantidad": cantidad,
        "pacientes": pacientes,
        "aviso": (
            "Las notas clínicas no van en este archivo: son datos de salud de tus "
            "pacientes. Para descargarlas, entrá a \"Notas clínicas\" y tocá "
            "\"Descargar todas las notas\"."
        ),
    }


def datos_de(persona, ahora=None):
    """Everything exportable of ``persona`` as a JSON-serializable dict.

    Decimals and dates are left for ``DjangoJSONEncoder``.
    """
    ahora = ahora or timezone.now()
    roles = roles_de(persona)
    return {
        "generado_en": _fecha_hora(ahora),
        "descripcion": (
            "Copia de los datos personales que Psiquito guarda de tu cuenta "
            "(Ley 25.326, art. 14)."
        ),
        "cuenta": _cuenta(persona, roles),
        "aceptaciones_legales": _aceptaciones(persona),
        "paciente": _paciente(roles.paciente) if roles.paciente is not None else None,
        "profesional": _profesional(roles.psicologo) if roles.psicologo is not None else None,
    }
