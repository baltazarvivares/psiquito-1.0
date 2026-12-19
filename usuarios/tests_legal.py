"""Tests de legal y privacidad: páginas, consentimiento, middleware, mis datos y bajas."""

import json
import warnings
from datetime import date, time, timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.contrib.messages import get_messages
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.html import escape
from django.utils.http import urlsafe_base64_encode

from pagos.cuentas import DesvinculacionNoPermitida
from pagos.models import CuentaMercadoPago, EventoPago, Pago
from pagos.services import (
    DETALLE_REVISADO_POR_PROFESIONAL,
    PREFIJO_DEVUELTO_FUERA_MP,
    TEXTO_ELIMINADO_POR_BAJA,
)
from planes.models import AccionAdmin, Suscripcion
from planes.services import SuscripcionNoCancelable
from turnos.models import (
    Bloqueo,
    EnvioVerificacionReserva,
    FichaPaciente,
    Horario,
    ObraSocialProfesional,
    Paciente,
    Persona,
    Psicologo,
    Serie,
    Turno,
)
from turnos import services as servicios
from turnos.tests import RE_LINK_VERIFICAR, _AgendaPublicaMixin

from . import bajas
from .config import (
    DatosLegalesIncompletosWarning,
    TEXTO_A_COMPLETAR,
    avisar_datos_legales_faltantes,
    validar_cuit,
    validar_email_contacto,
)
from .forms import MENSAJE_ACEPTAR_LEGAL, MENSAJE_INTENTOS_BAJA_AGOTADOS, TEXTO_CONFIRMAR_BAJA
from .middleware import _ruta_exenta
from .models import AceptacionLegal, BajaCuenta, ExportacionDatos, IntentoBajaFallido

CLAVE = "ClaveSegura123!"
ADMIN_EMAIL = "admin.sitio@example.com"
PEDIR_ACEPTACION = override_settings(LEGAL_PEDIR_ACEPTACION=True)


def _psicologo(numero=1, **extra):
    datos = {
        "username": f"psico{numero}",
        "email": f"psico{numero}@example.com",
        "first_name": "Ana",
        "last_name": f"Profesional{numero}",
        "password": CLAVE,
        "dni": f"5200000{numero}",
        "genero": "femenino",
        "telefono": "1122334455",
        "matricula": f"MN-70{numero}",
        **extra,
    }
    return Psicologo.objects.create_user(**datos)


def _paciente(numero=1, **extra):
    datos = {
        "username": f"paciente{numero}",
        "email": f"paciente{numero}@example.com",
        "first_name": "Marta",
        "last_name": f"Paciente{numero}",
        "password": CLAVE,
        "dni": f"5300000{numero}",
        "genero": "femenino",
        "telefono": "1133445566",
        "fechaNacimiento": date(1990, 1, 1),
        **extra,
    }
    return Paciente.objects.create_user(**datos)


def _turno(psicologo, paciente, dias, estado=Turno.ESTADO_REALIZADO, hora=time(10), **extra):
    return Turno.objects.create(
        psicologo=psicologo,
        paciente=paciente,
        fecha=timezone.localdate() + timedelta(days=dias),
        hora=hora,
        duracion_minutos=60,
        modalidad=Turno.MODALIDAD_VIRTUAL,
        estado=estado,
        precio=Decimal("10000.00"),
        **extra,
    )


def _pago(turno, estado=Pago.ESTADO_APROBADO, **extra):
    return Pago.objects.create(
        turno=turno,
        psicologo=turno.psicologo,
        monto=Decimal("5000.00"),
        estado=estado,
        mp_preference_id="pref-123",
        mp_init_point="https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=pref-123",
        mp_payment_id=extra.pop("mp_payment_id", f"pay-{turno.pk}"),
        mp_collector_id="777888999",
        **extra,
    )


def _cuenta_mp(psicologo):
    return CuentaMercadoPago.objects.create(
        psicologo=psicologo,
        mp_user_id="777888999",
        access_token_cifrado="TOKEN-CIFRADO-SECRETO",
        refresh_token_cifrado="REFRESH-CIFRADO-SECRETO",
        vence_en=timezone.now() + timedelta(days=100),
        live_mode=False,
    )


def _mensajes(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


# --- Configuración y páginas legales ---


class ConfigLegalTests(TestCase):
    def test_cuit_se_normaliza(self):
        self.assertEqual(validar_cuit("X", "20123456789"), "20-12345678-9")
        self.assertEqual(validar_cuit("X", " 20-12345678-9 "), "20-12345678-9")
        self.assertEqual(validar_cuit("X", ""), "")

    def test_cuit_invalido_no_muestra_el_valor(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_cuit("LEGAL_RESPONSABLE_CUIT", "123-secreto")
        self.assertIn("LEGAL_RESPONSABLE_CUIT", str(ctx.exception))
        self.assertNotIn("secreto", str(ctx.exception))

    def test_email_de_contacto(self):
        self.assertEqual(validar_email_contacto("X", " Datos@Ejemplo.com "), "datos@ejemplo.com")
        with self.assertRaises(ImproperlyConfigured):
            validar_email_contacto("LEGAL_CONTACTO_EMAIL", "no-es-mail")

    def test_avisa_las_variables_que_faltan(self):
        with self.assertWarns(DatosLegalesIncompletosWarning) as ctx:
            faltan = avisar_datos_legales_faltantes(
                {"LEGAL_RESPONSABLE_NOMBRE": "Ana", "LEGAL_RESPONSABLE_CUIT": ""}
            )
        self.assertEqual(faltan, ["LEGAL_RESPONSABLE_CUIT"])
        self.assertIn("LEGAL_RESPONSABLE_CUIT", str(ctx.warning))
        self.assertNotIn("Ana", str(ctx.warning))

    def test_sin_faltantes_no_avisa(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(avisar_datos_legales_faltantes({"A": "x"}), [])


@override_settings(
    LEGAL_RESPONSABLE_NOMBRE="",
    LEGAL_RESPONSABLE_CUIT="",
    LEGAL_RESPONSABLE_DOMICILIO="",
    LEGAL_CONTACTO_EMAIL="",
)
class PaginasLegalesTests(TestCase):
    def test_privacidad_es_publica_y_tiene_version_y_vigencia(self):
        response = self.client.get(reverse("usuarios:privacidad"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Política de privacidad")
        self.assertContains(response, f"Versión {settings.LEGAL_VERSION_PRIVACIDAD}")
        self.assertContains(response, "18 de diciembre de 2026")
        self.assertContains(response, "AGENCIA DE ACCESO A LA INFORMACIÓN PÚBLICA")
        self.assertContains(response, "10 días corridos")
        self.assertContains(response, "5 días hábiles")
        self.assertContains(response, "Brasil")
        # El aviso de borrador va en un comentario de la plantilla, no en la página.
        self.assertNotContains(response, "abogado")

    def test_sin_datos_del_responsable_muestra_completar(self):
        response = self.client.get(reverse("usuarios:privacidad"))

        self.assertContains(response, TEXTO_A_COMPLETAR, count=6)
        self.assertNotContains(response, "mailto:")

    @override_settings(
        LEGAL_RESPONSABLE_NOMBRE="Psiquito Servicios S.A.S.",
        LEGAL_RESPONSABLE_CUIT="30-71234567-8",
        LEGAL_RESPONSABLE_DOMICILIO="Av. Siempreviva 742, CABA",
        LEGAL_CONTACTO_EMAIL="datos@psiquito.example",
    )
    def test_muestra_los_datos_del_responsable_de_settings(self):
        for nombre in ("usuarios:privacidad", "usuarios:terminos"):
            response = self.client.get(reverse(nombre))
            self.assertContains(response, "Psiquito Servicios S.A.S.")
            self.assertContains(response, "30-71234567-8")
            self.assertContains(response, "Av. Siempreviva 742, CABA")
            self.assertContains(response, "datos@psiquito.example")
            self.assertNotContains(response, TEXTO_A_COMPLETAR)

    @override_settings(
        PLAN_GRATIS_COMISION_PORCENTAJE=Decimal("4.50"),
        PLAN_PRO_COMISION_PORCENTAJE=Decimal("0"),
        PLAN_GRATIS_MAX_PACIENTES=20,
        PLAN_PRO_PRECIO_USD=Decimal("12.00"),
    )
    def test_terminos_leen_planes_y_comisiones_de_settings(self):
        response = self.client.get(reverse("usuarios:terminos"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "comisión del 4,5%")
        self.assertContains(response, "comisión del 0%")
        self.assertContains(response, "hasta 20 pacientes")
        self.assertContains(response, "USD 12 por mes")
        self.assertContains(response, "no presta servicios de salud")
        self.assertContains(response, "República Argentina")

    @override_settings(LEGAL_VERSION_TERMINOS="2.3", LEGAL_VIGENCIA_TERMINOS="2027-03-01")
    def test_version_de_los_terminos_sale_de_settings(self):
        response = self.client.get(reverse("usuarios:terminos"))

        self.assertContains(response, "Versión 2.3")
        self.assertContains(response, "1 de marzo de 2027")

    def test_pie_con_los_links_en_login_registro_y_agenda_publica(self):
        psicologo = _psicologo()
        for url in (
            reverse("usuarios:login"),
            reverse("usuarios:register"),
            reverse("turnos:agenda_publica", args=[psicologo.slug]),
        ):
            response = self.client.get(url)
            self.assertContains(response, f'href="{reverse("usuarios:privacidad")}"')
            self.assertContains(response, f'href="{reverse("usuarios:terminos")}"')


# --- Consentimiento en los flujos que crean cuenta ---


class ConsentimientoRegistroTests(TestCase):
    def _datos(self, **extra):
        return {
            "email": "nueva.psico@example.com",
            "dni": "87654321",
            "genero": "femenino",
            "telefono": "1199887766",
            "matricula": "MN-11111",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
            **extra,
        }

    def test_la_casilla_no_viene_marcada(self):
        response = self.client.get(reverse("usuarios:register"))

        self.assertContains(response, 'name="acepta_legal"')
        self.assertNotContains(response, "checked")

    def test_sin_aceptar_no_crea_la_cuenta(self):
        response = self.client.post(reverse("usuarios:register"), self._datos())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, MENSAJE_ACEPTAR_LEGAL)
        self.assertFalse(Persona.objects.filter(email="nueva.psico@example.com").exists())

    def test_aceptando_registra_la_aceptacion_con_las_versiones(self):
        response = self.client.post(
            reverse("usuarios:register"), self._datos(acepta_legal="on")
        )

        self.assertRedirects(response, reverse("turnos:agenda"), fetch_redirect_response=False)
        psicologo = Psicologo.objects.get(email="nueva.psico@example.com")
        aceptacion = AceptacionLegal.objects.get(persona=psicologo)
        self.assertEqual(aceptacion.origen, AceptacionLegal.ORIGEN_REGISTRO)
        self.assertEqual(aceptacion.version_privacidad, settings.LEGAL_VERSION_PRIVACIDAD)
        self.assertEqual(aceptacion.version_terminos, settings.LEGAL_VERSION_TERMINOS)


class ConsentimientoReservaPublicaTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def _hasta_el_paso_3(self):
        self.assertRedirects(self._elegir("09:00"), self._url("reserva_datos"))
        self.assertRedirects(
            self.client.post(self._url("reserva_datos"), self._datos_minimos()),
            self._url("reserva_confirmar"),
        )

    def test_el_paso_3_sin_cuenta_muestra_la_casilla(self):
        self._hasta_el_paso_3()
        response = self.client.get(self._url("reserva_confirmar"))

        self.assertContains(response, 'name="acepta_legal"')
        self.assertContains(response, 'form="confirmar-reserva"')

    def test_sin_aceptar_no_retiene_el_horario(self):
        self._hasta_el_paso_3()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url("reserva_confirmar"))

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, MENSAJE_ACEPTAR_LEGAL, status_code=400)
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(mail.outbox, [])

    def test_aceptando_la_cuenta_creada_al_confirmar_registra_la_aceptacion(self):
        self._hasta_el_paso_3()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        retencion = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(retencion.reserva_version_privacidad, settings.LEGAL_VERSION_PRIVACIDAD)
        self.assertEqual(retencion.reserva_version_terminos, settings.LEGAL_VERSION_TERMINOS)

        self._confirmar_desde_el_mail()

        paciente = Paciente.objects.get(email="nueva.paciente@example.com")
        aceptacion = AceptacionLegal.objects.get(persona=paciente)
        self.assertEqual(aceptacion.origen, AceptacionLegal.ORIGEN_RESERVA_PUBLICA)
        self.assertEqual(aceptacion.version_privacidad, settings.LEGAL_VERSION_PRIVACIDAD)
        self.assertEqual(aceptacion.aceptada_en, retencion.creado_en)
        retencion.refresh_from_db()
        self.assertEqual(retencion.paciente_id, paciente.pk)
        self.assertEqual(retencion.reserva_version_privacidad, "")
        self.assertEqual(retencion.reserva_version_terminos, "")

    def test_con_cuenta_propia_no_pide_la_casilla(self):
        self.client.force_login(self.paciente)
        self.assertRedirects(self._elegir("09:00"), self._url("reserva_confirmar"))
        response = self.client.get(self._url("reserva_confirmar"))
        self.assertNotContains(response, 'name="acepta_legal"')

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url("reserva_confirmar"))

        self.assertTemplateUsed(response, "turnos/reserva_confirmada.html")
        self.assertTrue(
            Turno.objects.filter(psicologo=self.psicologo, paciente=self.paciente).exists()
        )


class ConsentimientoInvitacionTests(TestCase):
    NUEVA = "Nube-clara_731!Puerta"

    def _url_formulario(self, persona):
        uid = urlsafe_base64_encode(force_bytes(persona.pk))
        token = default_token_generator.make_token(persona)
        response = self.client.get(
            reverse("usuarios:password_reset_confirm", args=[uid, token]), follow=True
        )
        self.assertEqual(response.status_code, 200)
        return response.redirect_chain[-1][0], response

    def test_cuenta_creada_por_el_profesional_pide_aceptar_al_crear_la_contrasena(self):
        paciente = _paciente()
        paciente.set_unusable_password()
        paciente.save()
        url, response = self._url_formulario(paciente)
        self.assertContains(response, 'name="acepta_legal"')

        response = self.client.post(
            url, {"new_password1": self.NUEVA, "new_password2": self.NUEVA}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, MENSAJE_ACEPTAR_LEGAL)
        paciente.refresh_from_db()
        self.assertFalse(paciente.has_usable_password())

        response = self.client.post(
            url,
            {"new_password1": self.NUEVA, "new_password2": self.NUEVA, "acepta_legal": "on"},
        )
        self.assertRedirects(response, reverse("usuarios:password_reset_complete"))
        aceptacion = AceptacionLegal.objects.get(persona=paciente)
        self.assertEqual(aceptacion.origen, AceptacionLegal.ORIGEN_INVITACION)

    def test_recuperar_una_contrasena_olvidada_no_pide_la_casilla(self):
        paciente = _paciente()
        url, response = self._url_formulario(paciente)
        self.assertNotContains(response, 'name="acepta_legal"')

        response = self.client.post(
            url, {"new_password1": self.NUEVA, "new_password2": self.NUEVA}
        )
        self.assertRedirects(response, reverse("usuarios:password_reset_complete"))
        self.assertFalse(AceptacionLegal.objects.filter(persona=paciente).exists())


# --- Middleware: aceptar la versión vigente ---


@PEDIR_ACEPTACION
class MiddlewareAceptacionTests(TestCase):
    def setUp(self):
        self.psicologo = _psicologo()
        self.client.force_login(self.psicologo)

    def test_sin_aceptacion_redirige_a_aceptar_con_next(self):
        response = self.client.get(reverse("turnos:agenda"))

        self.assertRedirects(
            response,
            f"{reverse('usuarios:aceptar_legal')}?next=%2Fmi-agenda%2F",
            fetch_redirect_response=False,
        )

    def test_aceptar_registra_y_vuelve_a_donde_iba(self):
        response = self.client.get(reverse("usuarios:aceptar_legal") + "?next=/turnos/horarios/")
        self.assertContains(response, "Antes de seguir")
        self.assertContains(response, 'name="acepta_legal"')

        response = self.client.post(
            reverse("usuarios:aceptar_legal"),
            {"next": "/turnos/horarios/", "acepta_legal": "on"},
        )

        self.assertRedirects(response, "/turnos/horarios/", fetch_redirect_response=False)
        aceptacion = AceptacionLegal.objects.get(persona=self.psicologo)
        self.assertEqual(aceptacion.origen, AceptacionLegal.ORIGEN_REACEPTACION)
        self.assertEqual(self.client.get(reverse("turnos:agenda")).status_code, 200)

    def test_sin_marcar_la_casilla_no_acepta(self):
        response = self.client.post(reverse("usuarios:aceptar_legal"), {"next": "/mi-agenda/"})

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, MENSAJE_ACEPTAR_LEGAL, status_code=400)
        self.assertFalse(AceptacionLegal.objects.exists())

    def test_next_externo_se_ignora(self):
        response = self.client.post(
            reverse("usuarios:aceptar_legal"),
            {"next": "https://otro-sitio.example/robar", "acepta_legal": "on"},
        )

        self.assertRedirects(response, reverse("turnos:agenda"), fetch_redirect_response=False)

    def test_una_version_nueva_pide_aceptar_otra_vez(self):
        AceptacionLegal.objects.create(
            persona=self.psicologo, version_privacidad=settings.LEGAL_VERSION_PRIVACIDAD,
            version_terminos=settings.LEGAL_VERSION_TERMINOS,
            origen=AceptacionLegal.ORIGEN_REGISTRO,
        )
        self.assertEqual(self.client.get(reverse("turnos:agenda")).status_code, 200)

        with override_settings(LEGAL_VERSION_TERMINOS="2.0"):
            response = self.client.get(reverse("turnos:agenda"))
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith(reverse("usuarios:aceptar_legal")))
            response = self.client.get(response.url)
            self.assertContains(response, "Actualizamos nuestros textos legales")
            self.client.post(
                reverse("usuarios:aceptar_legal"), {"next": "/mi-agenda/", "acepta_legal": "on"}
            )
            self.assertEqual(self.client.get(reverse("turnos:agenda")).status_code, 200)
            ultima = AceptacionLegal.objects.filter(persona=self.psicologo).first()
            self.assertEqual(ultima.version_terminos, "2.0")
        self.assertEqual(AceptacionLegal.objects.filter(persona=self.psicologo).count(), 2)

    def test_rutas_exentas_no_redirigen(self):
        for url in (
            reverse("usuarios:privacidad"),
            reverse("usuarios:terminos"),
            reverse("usuarios:baja_cuenta"),
            reverse("usuarios:cuenta_dada_de_baja"),
            reverse("administracion:usuarios"),
            "/admin/",
        ):
            response = self.client.get(url)
            destino = response.get("Location", "")
            self.assertNotIn(reverse("usuarios:aceptar_legal"), destino, url)
        response = self.client.post(reverse("usuarios:descargar_mis_datos"))
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse("pagos:webhook"), content_type="application/json")
        self.assertNotIn(reverse("usuarios:aceptar_legal"), response.get("Location", ""))
        self.assertTrue(_ruta_exenta("/static/css/turnos.css"))
        self.assertFalse(_ruta_exenta("/mi-agenda/"))

    def test_post_sin_aceptar_no_ejecuta_y_no_lleva_next_a_la_url_del_post(self):
        paciente = _paciente()
        self.psicologo.pacientes.add(paciente)
        turno = _turno(self.psicologo, paciente, 5, estado=Turno.ESTADO_PENDIENTE)
        url = reverse("turnos:cambiar_estado_turno", args=[turno.pk])

        response = self.client.post(url, {"estado": Turno.ESTADO_CANCELADO})

        self.assertRedirects(
            response, reverse("usuarios:aceptar_legal"), fetch_redirect_response=False
        )
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_post_sin_aceptar_vuelve_al_referer_del_sitio_y_no_a_uno_externo(self):
        paciente = _paciente()
        self.psicologo.pacientes.add(paciente)
        turno = _turno(self.psicologo, paciente, 5, estado=Turno.ESTADO_PENDIENTE)
        url = reverse("turnos:cambiar_estado_turno", args=[turno.pk])

        response = self.client.post(
            url, {"estado": Turno.ESTADO_CANCELADO}, HTTP_REFERER="http://testserver/mi-agenda/"
        )
        self.assertRedirects(
            response,
            f"{reverse('usuarios:aceptar_legal')}?next=http%3A%2F%2Ftestserver%2Fmi-agenda%2F",
            fetch_redirect_response=False,
        )
        response = self.client.post(
            url, {"estado": Turno.ESTADO_CANCELADO}, HTTP_REFERER="https://otro.example/x"
        )
        self.assertEqual(response.url, reverse("usuarios:aceptar_legal"))
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_callback_de_mercado_pago_no_se_redirige(self):
        response = self.client.get(reverse("pagos:mp_callback"), {"code": "x", "state": "y"})

        self.assertNotIn(reverse("usuarios:aceptar_legal"), response.get("Location", ""))
        self.assertTrue(_ruta_exenta(reverse("pagos:mp_callback")))

    def test_links_de_mail_pasan_por_la_aceptacion_y_vuelven_con_el_token(self):
        url = reverse("turnos:verificar_reserva", args=[123, "token-firmado"])

        response = self.client.get(url)
        self.assertRedirects(
            response,
            f"{reverse('usuarios:aceptar_legal')}?next=%2Freserva%2F123%2Fverificar%2Ftoken-firmado%2F",
            fetch_redirect_response=False,
        )
        response = self.client.post(
            reverse("usuarios:aceptar_legal"), {"next": url, "acepta_legal": "on"}
        )
        self.assertRedirects(response, url, fetch_redirect_response=False)
        # Ya aceptó: el link se atiende (aunque el token sea inválido).
        response = self.client.get(url)
        self.assertNotIn(reverse("usuarios:aceptar_legal"), response.get("Location", ""))
        # Sin sesión, los links nunca pasan por la aceptación.
        self.client.logout()
        response = Client().get(url)
        self.assertNotIn(reverse("usuarios:aceptar_legal"), response.get("Location", ""))

    def test_logout_no_redirige(self):
        response = self.client.post(reverse("usuarios:logout"))

        self.assertRedirects(response, reverse("usuarios:login"), fetch_redirect_response=False)

    def test_anonimo_no_se_ve_afectado(self):
        self.client.logout()

        self.assertEqual(self.client.get(reverse("usuarios:login")).status_code, 200)

    @override_settings(LEGAL_PEDIR_ACEPTACION=False)
    def test_apagado_no_pide_nada(self):
        self.assertEqual(self.client.get(reverse("turnos:agenda")).status_code, 200)


# --- Descargar mis datos ---


class ExportacionTests(TestCase):
    def setUp(self):
        self.psicologo = _psicologo()
        self.otro_psicologo = _psicologo(2, first_name="Otro")
        self.paciente = _paciente()
        self.otro_paciente = _paciente(2, first_name="Ajena", email="ajena@example.com")
        self.psicologo.pacientes.add(self.paciente, self.otro_paciente)
        obra = ObraSocialProfesional.objects.create(psicologo=self.psicologo, nombre="OSDE")
        FichaPaciente.objects.create(psicologo=self.psicologo, paciente=self.paciente, obra_social=obra)
        self.turno = _turno(self.psicologo, self.paciente, -7)
        self.pago = _pago(self.turno)
        self.turno_ajeno = _turno(self.psicologo, self.otro_paciente, -6)
        _cuenta_mp(self.psicologo)

    def _exportar(self, persona):
        self.client.force_login(persona)
        response = self.client.post(reverse("usuarios:descargar_mis_datos"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "no-store")
        return response.content.decode("utf-8"), json.loads(response.content)

    def test_paciente_descarga_solo_lo_suyo(self):
        texto, datos = self._exportar(self.paciente)

        self.assertEqual(datos["cuenta"]["email"], "paciente1@example.com")
        self.assertEqual(datos["cuenta"]["dni"], "53000001")
        self.assertEqual(datos["paciente"]["fecha_de_nacimiento"], "1990-01-01")
        self.assertEqual(len(datos["paciente"]["turnos"]), 1)
        self.assertEqual(datos["paciente"]["turnos"][0]["profesional"], "Ana Profesional1")
        self.assertEqual(datos["paciente"]["pagos"][0]["monto"], "5000.00")
        self.assertEqual(
            datos["paciente"]["obras_sociales_que_te_asignaron"],
            [{"profesional": "Ana Profesional1", "obra_social": "OSDE"}],
        )
        self.assertIsNone(datos["profesional"])
        self.assertNotIn("ajena@example.com", texto)
        self.assertNotIn("Ajena", texto)

    def test_sin_secretos_ni_datos_internos_de_mercado_pago(self):
        for persona in (self.paciente, self.psicologo):
            texto, _datos = self._exportar(persona)
            ExportacionDatos.objects.all().delete()
            for secreto in (
                "TOKEN-CIFRADO-SECRETO", "REFRESH-CIFRADO-SECRETO", "pref-123",
                "mercadopago.com.ar/checkout", "777888999", "password", "pbkdf2",
            ):
                self.assertNotIn(secreto, texto)

    def test_profesional_incluye_sus_turnos_con_el_nombre_del_paciente_sin_contacto(self):
        texto, datos = self._exportar(self.psicologo)

        profesional = datos["profesional"]
        self.assertEqual(profesional["matricula"], "MN-701")
        self.assertEqual(
            sorted(t["paciente"] for t in profesional["turnos"]),
            ["Ajena Paciente2", "Marta Paciente1"],
        )
        self.assertEqual(profesional["cuenta_mercadopago"]["usuario"], "•••8999")
        self.assertEqual(profesional["pagos"][0]["comision_psiquito"], "0.00")
        for dato_de_paciente in (
            "paciente1@example.com", "ajena@example.com", "53000001", "53000002", "1133445566",
        ):
            self.assertNotIn(dato_de_paciente, texto)

    def test_una_exportacion_cada_diez_minutos(self):
        self._exportar(self.paciente)

        response = self.client.post(reverse("usuarios:descargar_mis_datos"))
        self.assertRedirects(response, reverse("usuarios:mi_cuenta"), fetch_redirect_response=False)
        self.assertIn("Ya descargaste tus datos hace poco", " ".join(_mensajes(response)))

        mas_tarde = timezone.now() + timedelta(minutes=11)
        with mock.patch("usuarios.exportacion.timezone.now", return_value=mas_tarde):
            response = self.client.post(reverse("usuarios:descargar_mis_datos"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ExportacionDatos.objects.filter(persona=self.paciente).count(), 1)

    def test_el_limite_es_por_cuenta(self):
        self._exportar(self.paciente)
        self._exportar(self.otro_paciente)

    def test_solo_post_y_con_sesion(self):
        response = self.client.post(reverse("usuarios:descargar_mis_datos"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response.url)
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(reverse("usuarios:descargar_mis_datos")).status_code, 405)

    def test_mi_cuenta_para_paciente_y_profesional(self):
        for persona in (self.paciente, self.psicologo):
            self.client.force_login(persona)
            response = self.client.get(reverse("usuarios:mi_cuenta"))
            self.assertContains(response, "Descargar mis datos")
            self.assertContains(response, reverse("usuarios:baja_cuenta"))

    def test_mi_cuenta_barra_lateral_solo_para_el_profesional(self):
        self.client.force_login(self.psicologo)
        contenido = self.client.get(reverse("usuarios:mi_cuenta")).content.decode()
        self.assertEqual(contenido.count('aria-label="Secciones del panel"'), 1)
        self.assertLess(contenido.index("data-sidebar"), contenido.index("<main"))
        self.client.force_login(self.paciente)
        response = self.client.get(reverse("usuarios:mi_cuenta"))
        self.assertNotContains(response, "data-sidebar")
        self.assertNotContains(response, 'aria-label="Secciones del panel"')


# --- Baja del paciente ---


class BajaPacienteTests(TestCase):
    def setUp(self):
        self.psicologo = _psicologo()
        self.paciente = _paciente()
        self.psicologo.pacientes.add(self.paciente)
        obra = ObraSocialProfesional.objects.create(psicologo=self.psicologo, nombre="OSDE")
        FichaPaciente.objects.create(psicologo=self.psicologo, paciente=self.paciente, obra_social=obra)
        self.turno_pasado = _turno(self.psicologo, self.paciente, -7)
        self.pago = _pago(self.turno_pasado)
        AceptacionLegal.objects.create(
            persona=self.paciente, version_privacidad="1.0", version_terminos="1.0",
            origen=AceptacionLegal.ORIGEN_RESERVA_PUBLICA,
        )
        EnvioVerificacionReserva.objects.create(email=self.paciente.email)

    def _dar_de_baja(self, datos=None, cliente=None):
        cliente = cliente or self.client
        cliente.force_login(self.paciente)
        with self.captureOnCommitCallbacks(execute=True):
            return cliente.post(
                reverse("usuarios:baja_cuenta"),
                datos if datos is not None else {"password": CLAVE, "confirmar": "on"},
            )

    def test_pagina_explica_y_pide_contrasena_y_confirmacion(self):
        self.client.force_login(self.paciente)
        response = self.client.get(reverse("usuarios:baja_cuenta"))

        self.assertContains(response, "La baja es definitiva")
        self.assertContains(response, 'name="password"')
        self.assertContains(response, TEXTO_CONFIRMAR_BAJA)
        self.assertContains(response, "Paciente dado de baja")

    def test_baja_anonimiza_todo_y_conserva_turnos_y_pagos(self):
        response = self._dar_de_baja()

        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        persona = Persona.objects.get(pk=self.paciente.pk)
        self.assertEqual(persona.email, f"baja-{persona.pk}@invalid")
        self.assertEqual(persona.username, f"baja.{persona.pk}")
        self.assertEqual((persona.first_name, persona.last_name), ("", ""))
        self.assertIsNone(persona.dni)
        self.assertEqual((persona.genero, persona.telefono), ("", ""))
        self.assertFalse(persona.is_active)
        self.assertFalse(persona.has_usable_password())
        self.assertIsNotNone(persona.dado_de_baja_en)
        paciente = Paciente.objects.get(pk=self.paciente.pk)
        self.assertIsNone(paciente.fechaNacimiento)
        self.assertEqual(str(paciente), "Paciente dado de baja")
        self.assertFalse(FichaPaciente.objects.filter(paciente=paciente).exists())
        self.assertFalse(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        self.assertFalse(EnvioVerificacionReserva.objects.exists())
        # Turnos, pagos y la prueba del consentimiento se conservan.
        self.turno_pasado.refresh_from_db()
        self.assertEqual(self.turno_pasado.paciente_id, paciente.pk)
        self.assertTrue(Pago.objects.filter(pk=self.pago.pk).exists())
        self.assertTrue(AceptacionLegal.objects.filter(persona=paciente).exists())
        baja = BajaCuenta.objects.get()
        self.assertEqual(
            (baja.persona_id, baja.tipo, baja.origen, baja.admin_id),
            (paciente.pk, BajaCuenta.TIPO_PACIENTE, BajaCuenta.ORIGEN_USUARIO, None),
        )
        # Se cerró la sesión.
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_aviso_por_mail_a_la_direccion_original(self):
        self._dar_de_baja()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["paciente1@example.com"])
        self.assertIn("dada de baja", mail.outbox[0].subject)
        self.assertIn("Hola Marta", mail.outbox[0].body)
        self.assertIn(reverse("usuarios:privacidad"), mail.outbox[0].body)

    def test_cierra_las_otras_sesiones(self):
        otro_navegador = Client()
        otro_navegador.force_login(self.paciente)
        self.assertEqual(otro_navegador.get(reverse("turnos:agenda")).status_code, 200)

        self._dar_de_baja()

        # La sesión del otro navegador ya no sirve (cuenta inactiva y hash
        # nuevo), aunque su fila siga hasta que la borre clearsessions.
        response = otro_navegador.get(reverse("turnos:agenda"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response.url)
        self.assertTrue(Session.objects.exists())

    def test_si_falla_el_aviso_por_mail_no_da_500_ni_deshace_la_baja(self):
        error = OSError("SMTP caído al escribir a paciente1@example.com")
        with mock.patch("usuarios.bajas.send_mail", side_effect=error):
            with self.assertLogs("usuarios.bajas", level="ERROR") as logs:
                response = self._dar_de_baja()

        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        self.assertIsNotNone(Persona.objects.get(pk=self.paciente.pk).dado_de_baja_en)
        salida = "\n".join(logs.output)
        self.assertIn("OSError", salida)
        self.assertNotIn("paciente1@example.com", salida)
        self.assertNotIn("SMTP caído", salida)

    def test_borra_el_texto_libre_de_los_eventos_de_sus_pagos(self):
        libre = EventoPago.objects.create(
            pago=self.pago, estado_anterior=Pago.ESTADO_A_DEVOLVER,
            estado_nuevo=Pago.ESTADO_DEVUELTO, origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            detalle=PREFIJO_DEVUELTO_FUERA_MP + "transferencia a Marta Paciente1",
        )
        revisado = EventoPago.objects.create(
            pago=self.pago, estado_anterior=Pago.ESTADO_APROBADO,
            estado_nuevo=Pago.ESTADO_APROBADO, origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            detalle=f"{DETALLE_REVISADO_POR_PROFESIONAL} Hablé con Marta",
        )
        sistema = EventoPago.objects.create(
            pago=self.pago, estado_anterior=Pago.ESTADO_APROBADO,
            estado_nuevo=Pago.ESTADO_DEVUELTO, origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            detalle="Devolución total de $ 5.000 ARS por Mercado Pago (reembolso 99).",
        )

        self._dar_de_baja()

        libre.refresh_from_db()
        revisado.refresh_from_db()
        sistema.refresh_from_db()
        self.assertEqual(
            libre.detalle, f"{PREFIJO_DEVUELTO_FUERA_MP.rstrip()} {TEXTO_ELIMINADO_POR_BAJA}"
        )
        self.assertEqual(
            revisado.detalle, f"{DETALLE_REVISADO_POR_PROFESIONAL} {TEXTO_ELIMINADO_POR_BAJA}"
        )
        self.assertEqual(
            (libre.estado_anterior, libre.estado_nuevo),
            (Pago.ESTADO_A_DEVOLVER, Pago.ESTADO_DEVUELTO),
        )
        self.assertIn("(reembolso 99)", sistema.detalle)
        self.assertEqual(Pago.objects.get(pk=self.pago.pk).monto, Decimal("5000.00"))

    def test_limite_de_contrasenas_incorrectas(self):
        for _ in range(bajas.MAX_INTENTOS_BAJA):
            response = self._dar_de_baja({"password": "otra", "confirmar": "on"})
            self.assertEqual(response.status_code, 400)
        response = self._dar_de_baja()
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, escape(MENSAJE_INTENTOS_BAJA_AGOTADOS), status_code=429)
        self.assertIsNone(Persona.objects.get(pk=self.paciente.pk).dado_de_baja_en)
        # El intento bloqueado no suma otro.
        self.assertEqual(IntentoBajaFallido.objects.count(), bajas.MAX_INTENTOS_BAJA)

        mas_tarde = timezone.now() + timedelta(hours=1, minutes=1)
        with mock.patch("usuarios.bajas.timezone.now", return_value=mas_tarde):
            response = self._dar_de_baja()
        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        self.assertFalse(IntentoBajaFallido.objects.exists())

    def test_el_limite_es_por_cuenta(self):
        otro = _paciente(2)
        for _ in range(bajas.MAX_INTENTOS_BAJA):
            self._dar_de_baja({"password": "otra", "confirmar": "on"})
        self.assertFalse(bajas.intentos_baja_agotados(otro))

    def test_no_puede_volver_a_ingresar_y_el_mail_queda_libre(self):
        self._dar_de_baja()

        self.assertFalse(self.client.login(email="paciente1@example.com", password=CLAVE))
        response = self.client.post(
            reverse("usuarios:login"), {"email": "paciente1@example.com", "password": CLAVE}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        response = self.client.post(
            reverse("usuarios:register"),
            {
                "email": "paciente1@example.com", "dni": "53000001", "genero": "femenino",
                "telefono": "1100000000", "matricula": "MN-99999",
                "password1": "UnaClaveSegura123!", "password2": "UnaClaveSegura123!",
                "acepta_legal": "on",
            },
        )
        self.assertRedirects(response, reverse("turnos:agenda"), fetch_redirect_response=False)

    def test_series_quedan_inactivas_y_reservas_por_verificar_se_borran(self):
        serie = Serie.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, frecuencia=Serie.FRECUENCIA_SEMANAL,
            fecha_inicio=timezone.localdate() - timedelta(days=60), hora=time(10),
            duracion_minutos=60, modalidad="virtual", precio=Decimal("1"),
            fecha_fin=timezone.localdate() - timedelta(days=1),
            generada_hasta=timezone.localdate() - timedelta(days=1),
        )
        vencida = _turno(
            self.psicologo, None, 3, estado=Turno.ESTADO_POR_VERIFICAR, hora=time(15),
            reserva_email="paciente1@example.com", reserva_nombre="Marta",
            reserva_ip="10.0.0.1", retenido_hasta=timezone.now() - timedelta(minutes=5),
        )
        self.turno_pasado.reserva_ip = "10.0.0.2"
        self.turno_pasado.save(update_fields=["reserva_ip"])

        self._dar_de_baja()

        serie.refresh_from_db()
        self.assertFalse(serie.activa)
        self.assertFalse(Turno.objects.filter(pk=vencida.pk).exists())
        self.turno_pasado.refresh_from_db()
        self.assertIsNone(self.turno_pasado.reserva_ip)

    def test_rechaza_con_turnos_futuros(self):
        _turno(self.psicologo, self.paciente, 5, estado=Turno.ESTADO_CONFIRMADO)

        response = self._dar_de_baja()

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, escape(bajas.MENSAJE_PACIENTE_TURNOS_FUTUROS), status_code=400)
        self.paciente.refresh_from_db()
        self.assertTrue(self.paciente.is_active)
        self.assertEqual(self.paciente.email, "paciente1@example.com")
        self.assertFalse(BajaCuenta.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_un_turno_futuro_cancelado_no_impide(self):
        _turno(self.psicologo, self.paciente, 5, estado=Turno.ESTADO_CANCELADO)

        self.assertRedirects(self._dar_de_baja(), reverse("usuarios:cuenta_dada_de_baja"))

    def test_rechaza_con_pagos_en_curso_o_a_devolver(self):
        for estado, mensaje in (
            (Pago.ESTADO_EN_PROCESO, bajas.MENSAJE_PAGOS_EN_CURSO),
            (Pago.ESTADO_A_DEVOLVER, bajas.MENSAJE_PAGOS_A_DEVOLVER_PACIENTE),
        ):
            with self.subTest(estado=estado):
                Pago.objects.filter(pk=self.pago.pk).update(estado=estado)
                response = self._dar_de_baja()
                self.assertContains(response, escape(mensaje), status_code=400)
                self.paciente.refresh_from_db()
                self.assertIsNone(self.paciente.dado_de_baja_en)

    def test_contrasena_incorrecta_o_sin_confirmar_no_da_de_baja(self):
        for datos in (
            {"password": "otra", "confirmar": "on"},
            {"password": CLAVE},
        ):
            response = self._dar_de_baja(datos)
            self.assertEqual(response.status_code, 400)
        self.paciente.refresh_from_db()
        self.assertTrue(self.paciente.is_active)

    def test_el_profesional_ve_paciente_dado_de_baja_sin_sus_datos(self):
        self._dar_de_baja()
        self.client.force_login(self.psicologo)

        response = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(response, "Paciente dado de baja")
        self.assertNotContains(response, f"baja-{self.paciente.pk}@invalid")
        response = self.client.get(reverse("pagos:panel"))
        self.assertContains(response, "Paciente dado de baja")

    def test_cuenta_de_administracion_no_se_da_de_baja(self):
        with override_settings(ADMIN_EMAIL="paciente1@example.com"):
            self.assertEqual(bajas.motivos_baja(self.paciente), [bajas.MENSAJE_CUENTA_ADMIN])


# --- Baja del profesional ---


class BajaProfesionalTests(TestCase):
    def setUp(self):
        self.psicologo = _psicologo()
        self.paciente = _paciente()
        self.psicologo.pacientes.add(self.paciente)
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=0, horaInicio=time(9), horaFin=time(12)
        )
        Bloqueo.objects.create(
            psicologo=self.psicologo, motivo="Turno médico de Juan",
            inicio=timezone.now() + timedelta(days=3), fin=timezone.now() + timedelta(days=4),
        )
        self.turno_pasado = _turno(self.psicologo, self.paciente, -7)
        self.pago = _pago(self.turno_pasado)
        self.cuenta = _cuenta_mp(self.psicologo)

    def _dar_de_baja(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("usuarios:baja_cuenta"), {"password": CLAVE, "confirmar": "on"}
            )

    def test_baja_anonimiza_desvincula_mp_y_conserva_a_los_pacientes(self):
        slug = self.psicologo.slug
        response = self._dar_de_baja()

        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        psicologo = Psicologo.objects.get(pk=self.psicologo.pk)
        self.assertEqual(psicologo.matricula, "")
        self.assertEqual(psicologo.matricula_clave, f"BAJA-{psicologo.pk}")
        self.assertNotEqual(psicologo.slug, slug)
        self.assertEqual(psicologo.email, f"baja-{psicologo.pk}@invalid")
        self.assertIsNone(psicologo.dni)
        self.assertFalse(psicologo.is_active)
        self.assertEqual(str(psicologo), "Profesional dado de baja")
        self.assertFalse(CuentaMercadoPago.objects.exists())
        self.assertFalse(Horario.objects.exists())
        self.assertFalse(Bloqueo.objects.exists())
        self.assertFalse(psicologo.pacientes.exists())
        # El paciente conserva su cuenta y sus turnos pasados.
        paciente = Paciente.objects.get(pk=self.paciente.pk)
        self.assertTrue(paciente.is_active)
        self.assertEqual(paciente.email, "paciente1@example.com")
        self.turno_pasado.refresh_from_db()
        self.assertEqual(self.turno_pasado.psicologo_id, psicologo.pk)
        self.assertTrue(Pago.objects.filter(pk=self.pago.pk).exists())
        # Agenda pública: 404 con el link viejo y con el nuevo.
        self.assertEqual(
            self.client.get(reverse("turnos:agenda_publica", args=[slug])).status_code, 404
        )
        self.assertEqual(
            self.client.get(reverse("turnos:agenda_publica", args=[psicologo.slug])).status_code,
            404,
        )
        self.assertFalse(self.client.login(email="psico1@example.com", password=CLAVE))
        self.assertEqual(BajaCuenta.objects.get().tipo, BajaCuenta.TIPO_PROFESIONAL)
        self.assertEqual(mail.outbox[-1].to, ["psico1@example.com"])

    def test_rechaza_con_turnos_futuros(self):
        _turno(self.psicologo, self.paciente, 4, estado=Turno.ESTADO_PENDIENTE)

        response = self._dar_de_baja()

        self.assertContains(response, escape(bajas.MENSAJE_PROFESIONAL_TURNOS_FUTUROS), status_code=400)
        self.assertTrue(CuentaMercadoPago.objects.exists())
        self.assertTrue(Psicologo.objects.get(pk=self.psicologo.pk).is_active)

    def test_rechaza_si_mercado_pago_no_se_puede_desvincular(self):
        # Turno futuro cancelado con un pago aprobado: puede haber que devolverlo.
        cancelado = _turno(self.psicologo, self.paciente, 4, estado=Turno.ESTADO_CANCELADO)
        _pago(cancelado)

        response = self._dar_de_baja()

        self.assertContains(response, "La cuenta de Mercado Pago no se puede desvincular", status_code=400)
        self.assertTrue(CuentaMercadoPago.objects.exists())
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)

    def test_rechaza_con_reservas_esperando_pago(self):
        _turno(
            self.psicologo, self.paciente, 4, estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() + timedelta(minutes=10),
        )

        response = self._dar_de_baja()

        self.assertContains(response, escape(bajas.MENSAJE_RESERVAS_EN_CURSO), status_code=400)

    def test_cancela_la_suscripcion_pro_antes(self):
        suscripcion = Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            mp_preapproval_id="pre-1", monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )

        def cancelar(psicologo, ahora=None):
            Suscripcion.objects.filter(pk=suscripcion.pk).update(
                estado=Suscripcion.ESTADO_CANCELADA
            )

        self.client.force_login(self.psicologo)
        self.assertContains(
            self.client.get(reverse("usuarios:baja_cuenta")), "Cancelamos tu suscripción"
        )
        with mock.patch("usuarios.bajas.cancelar_suscripcion", side_effect=cancelar) as llamada:
            response = self._dar_de_baja()

        llamada.assert_called_once()
        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        # La suscripción queda como historial de cobro (PROTECT).
        self.assertTrue(Suscripcion.objects.filter(pk=suscripcion.pk).exists())

    def test_si_la_pro_se_cancelo_y_despues_se_rechaza_lo_dice(self):
        suscripcion = Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            mp_preapproval_id="pre-1", monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )

        def cancelar(psicologo, ahora=None):
            Suscripcion.objects.filter(pk=suscripcion.pk).update(
                estado=Suscripcion.ESTADO_CANCELADA
            )

        error = DesvinculacionNoPermitida("Hay un pago que solo esa cuenta puede devolver.")
        with mock.patch("usuarios.bajas.cancelar_suscripcion", side_effect=cancelar), \
                mock.patch("usuarios.bajas.desvincular", side_effect=error):
            response = self._dar_de_baja()

        self.assertContains(response, escape(bajas.MENSAJE_SUSCRIPCION_YA_CANCELADA), status_code=400)
        self.assertContains(response, "solo esa cuenta puede devolver", status_code=400)
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)

    def test_borra_el_texto_libre_de_los_eventos_de_todos_sus_pagos(self):
        evento = EventoPago.objects.create(
            pago=self.pago, estado_anterior=Pago.ESTADO_A_DEVOLVER,
            estado_nuevo=Pago.ESTADO_DEVUELTO, origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            detalle=PREFIJO_DEVUELTO_FUERA_MP + "efectivo en mano a Marta",
        )

        self._dar_de_baja()

        evento.refresh_from_db()
        self.assertNotIn("Marta", evento.detalle)
        self.assertIn(TEXTO_ELIMINADO_POR_BAJA, evento.detalle)

    def test_si_mercado_pago_no_cancela_la_suscripcion_no_hay_baja(self):
        Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            mp_preapproval_id="pre-1", monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )
        error = SuscripcionNoCancelable("Mercado Pago no responde.")
        with mock.patch("usuarios.bajas.cancelar_suscripcion", side_effect=error):
            response = self._dar_de_baja()

        self.assertContains(response, "No se pudo cancelar la suscripción", status_code=400)
        self.assertTrue(CuentaMercadoPago.objects.exists())
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)

    def test_no_se_llama_a_mercado_pago_si_hay_otro_impedimento(self):
        Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            mp_preapproval_id="pre-1", monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )
        _turno(self.psicologo, self.paciente, 4, estado=Turno.ESTADO_CONFIRMADO)
        with mock.patch("usuarios.bajas.cancelar_suscripcion") as llamada:
            response = self._dar_de_baja()

        self.assertEqual(response.status_code, 400)
        llamada.assert_not_called()


# --- Panel del administrador ---


@override_settings(ADMIN_EMAIL=ADMIN_EMAIL)
class AdminBajasTests(TestCase):
    def setUp(self):
        self.admin = Persona.objects.create_user(
            username="admin_sitio", email=ADMIN_EMAIL, password=CLAVE, is_staff=True,
        )
        self.psicologo = _psicologo()
        self.paciente = _paciente()
        self.psicologo.pacientes.add(self.paciente)
        self.client.force_login(self.admin)

    def test_baja_de_paciente_por_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("administracion:bajas"),
                {"email": "PACIENTE1@example.com", "confirmar": "on"},
            )

        self.assertRedirects(response, reverse("administracion:bajas"))
        paciente = Paciente.objects.get(pk=self.paciente.pk)
        self.assertIsNotNone(paciente.dado_de_baja_en)
        baja = BajaCuenta.objects.get()
        self.assertEqual(
            (baja.tipo, baja.origen, baja.admin_id),
            (BajaCuenta.TIPO_PACIENTE, BajaCuenta.ORIGEN_ADMIN, self.admin.pk),
        )
        self.assertEqual(mail.outbox[-1].to, ["paciente1@example.com"])
        response = self.client.get(reverse("administracion:bajas"))
        self.assertContains(response, "Desde el panel de administración")
        self.assertNotContains(response, "paciente1@example.com")

    def test_email_desconocido_o_sin_confirmar(self):
        response = self.client.post(
            reverse("administracion:bajas"), {"email": "nadie@example.com", "confirmar": "on"}
        )
        self.assertContains(response, "No hay ninguna cuenta con ese mail.", status_code=400)
        response = self.client.post(reverse("administracion:bajas"), {"email": "paciente1@example.com"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(BajaCuenta.objects.exists())

    def test_con_impedimentos_muestra_los_motivos(self):
        _turno(self.psicologo, self.paciente, 3, estado=Turno.ESTADO_CONFIRMADO)

        response = self.client.post(
            reverse("administracion:bajas"), {"email": "paciente1@example.com", "confirmar": "on"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(bajas.MENSAJE_PACIENTE_TURNOS_FUTUROS, " ".join(_mensajes(response)))
        self.assertFalse(BajaCuenta.objects.exists())

    def test_no_da_de_baja_la_cuenta_del_administrador(self):
        response = self.client.post(
            reverse("administracion:bajas"), {"email": ADMIN_EMAIL, "confirmar": "on"}
        )

        self.assertEqual(response.status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_baja_de_profesional_desde_su_ficha(self):
        ficha = reverse("administracion:profesional", args=[self.psicologo.pk])
        self.assertContains(self.client.get(ficha), "Dar de baja la cuenta")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("administracion:dar_de_baja", args=[self.psicologo.pk]),
                {"confirmar": "on"},
            )

        self.assertRedirects(response, ficha)
        accion = AccionAdmin.objects.get(psicologo=self.psicologo)
        self.assertEqual(accion.accion, AccionAdmin.ACCION_DAR_DE_BAJA)
        self.assertEqual(accion.admin, self.admin)
        self.assertNotIn("psico1", accion.detalle)
        response = self.client.get(ficha)
        self.assertContains(response, "Cuenta dada de baja")
        self.assertContains(response, "Profesional dado de baja")
        self.assertNotContains(response, 'id="titulo-acciones"')
        response = self.client.get(reverse("administracion:usuarios"))
        self.assertContains(response, "Profesional dado de baja")

    def test_ficha_sin_confirmar_da_400(self):
        response = self.client.post(
            reverse("administracion:dar_de_baja", args=[self.psicologo.pk]), {}
        )

        self.assertEqual(response.status_code, 400)
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)

    def test_ficha_con_impedimentos_muestra_los_motivos_y_no_hace_nada(self):
        _turno(self.psicologo, self.paciente, 3, estado=Turno.ESTADO_CONFIRMADO)
        ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

        response = self.client.post(
            reverse("administracion:dar_de_baja", args=[self.psicologo.pk]),
            {"confirmar": "on"}, follow=True,
        )

        self.assertRedirects(response, ficha)
        self.assertContains(response, escape(bajas.MENSAJE_PROFESIONAL_TURNOS_FUTUROS))
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)
        self.assertFalse(AccionAdmin.objects.filter(psicologo=self.psicologo).exists())

    def test_quien_no_es_admin_recibe_404(self):
        self.client.force_login(self.psicologo)
        for url in (
            reverse("administracion:bajas"),
            reverse("administracion:dar_de_baja", args=[self.psicologo.pk]),
        ):
            self.assertEqual(self.client.post(url, {"confirmar": "on"}).status_code, 404)
        self.assertFalse(BajaCuenta.objects.exists())


# --- Carrera entre reservar y darse de baja (paciente) ---


class CarreraReservaBajaTests(_AgendaPublicaMixin, TestCase):
    """Nada le da un turno, una serie o una retención a una cuenta dada de baja."""

    def setUp(self):
        self._configurar_agenda()
        self.psicologo.pacientes.add(self.paciente)

    def _anonimizar(self, *args, **kwargs):
        bajas._anonimizar_persona(self.paciente.pk, timezone.now())

    def _datos(self, hora=time(9), **extra):
        return {
            "fecha": self.fecha, "hora": hora, "modalidad": Turno.MODALIDAD_VIRTUAL,
            "estado": Turno.ESTADO_PENDIENTE, "precio": Decimal("10000.00"), **extra,
        }

    def test_turno_del_profesional_para_un_paciente_dado_de_baja(self):
        self._anonimizar()

        with self.assertRaises(servicios.PacienteNoDisponible) as error:
            servicios.guardar_turno_con_paciente(
                self.psicologo, self._datos(), paciente=self.paciente, paciente_de_cartera=True
            )
        self.assertEqual(str(error.exception), servicios.MENSAJE_PACIENTE_NO_DISPONIBLE)
        self.assertFalse(Turno.objects.exists())

    def test_reserva_online_con_sesion_de_una_cuenta_dada_de_baja(self):
        self._anonimizar()

        with self.assertRaises(servicios.PacienteNoDisponible) as error:
            servicios.guardar_turno_con_paciente(
                self.psicologo, self._datos(), paciente=self.paciente,
                validar_horario=True, reserva_online=True,
            )
        self.assertEqual(str(error.exception), servicios.MENSAJE_CUENTA_NO_DISPONIBLE)
        self.assertFalse(Turno.objects.exists())

    def test_serie_para_un_paciente_dado_de_baja(self):
        self._anonimizar()
        datos = self._datos(
            repetir=Serie.FRECUENCIA_SEMANAL, termina=servicios.TERMINA_SESIONES, sesiones=3,
            fecha_fin=None,
        )

        with self.assertRaises(servicios.PacienteNoDisponible):
            servicios.crear_serie(
                self.psicologo, datos, paciente=self.paciente, paciente_de_cartera=True
            )
        self.assertFalse(Serie.objects.exists())
        self.assertFalse(Turno.objects.exists())

    def test_baja_entre_el_formulario_y_el_lock(self):
        """La baja se confirma justo antes de que la reserva tome el lock."""
        original = servicios._paciente_a_validar_al_guardar

        def baja_en_el_medio(*args, **kwargs):
            self._anonimizar()
            return original(*args, **kwargs)

        with mock.patch(
            "turnos.services._paciente_a_validar_al_guardar", side_effect=baja_en_el_medio
        ):
            with self.assertRaises(servicios.PacienteNoDisponible):
                servicios.guardar_turno_con_paciente(
                    self.psicologo, self._datos(), paciente=self.paciente,
                    validar_horario=True, reserva_online=True,
                )
        self.assertFalse(Turno.objects.exists())
        self.assertFalse(Pago.objects.exists())

    def test_baja_antes_de_confirmar_una_retencion_de_su_mail(self):
        retencion, tipo = servicios.reservar_turno_publico(
            self.psicologo, self._datos(),
            {"email": self.paciente.email, "nombre": "Marta", "apellido": "Calendario"},
        )
        self.assertEqual(tipo, servicios.RETENCION_PACIENTE)
        original = servicios._bloquear_cuenta_de_retencion

        def baja_en_el_medio(turno_id):
            self._anonimizar()
            return original(turno_id)

        with mock.patch(
            "turnos.services._bloquear_cuenta_de_retencion", side_effect=baja_en_el_medio
        ):
            resultado, turno = servicios.confirmar_retencion(
                retencion, servicios.fecha_hora_firmada(retencion)
            )

        self.assertEqual(resultado, servicios.VERIFICACION_EMAIL_NO_UTILIZABLE)
        self.assertIsNone(turno)
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())

    def test_retencion_publica_con_el_mail_de_una_cuenta_dada_de_baja_no_la_apunta(self):
        email = self.paciente.email
        self._anonimizar()

        retencion, tipo = servicios.reservar_turno_publico(
            self.psicologo, self._datos(), {"email": email, "nombre": "X", "apellido": "Y"},
        )

        self.assertEqual(tipo, servicios.RETENCION_EMAIL_NUEVO)
        self.assertIsNone(retencion.paciente_id)

    def test_reprogramar_con_la_cuenta_dada_de_baja(self):
        turno = Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, fecha=self.fecha, hora=time(9),
            duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE, precio=Decimal("1"),
        )
        self._anonimizar()

        with self.assertRaises(servicios.PacienteNoDisponible):
            servicios.reprogramar_turno_paciente(
                turno, self.paciente, self.fecha, time(10), Turno.MODALIDAD_VIRTUAL
            )
        turno.refresh_from_db()
        self.assertEqual(turno.hora, time(9))

    def test_reactivar_un_turno_futuro_no_pero_cerrar_uno_pasado_si(self):
        futuro = Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, fecha=self.fecha, hora=time(9),
            duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_CANCELADO, precio=Decimal("1"),
        )
        pasado = _turno(self.psicologo, self.paciente, -3, estado=Turno.ESTADO_PENDIENTE)
        self._anonimizar()

        with self.assertRaises(servicios.PacienteNoDisponible):
            servicios.actualizar_estado_turno(futuro, Turno.ESTADO_PENDIENTE)
        with self.assertRaises(servicios.PacienteNoDisponible):
            servicios.guardar_turno_con_paciente(
                self.psicologo, self._datos(), instancia=futuro
            )
        futuro.refresh_from_db()
        self.assertEqual(futuro.estado, Turno.ESTADO_CANCELADO)

        servicios.actualizar_estado_turno(pasado, Turno.ESTADO_REALIZADO)
        servicios.guardar_turno_con_paciente(
            self.psicologo,
            {"fecha": pasado.fecha, "hora": pasado.hora, "modalidad": pasado.modalidad,
             "estado": Turno.ESTADO_AUSENTE, "precio": pasado.precio},
            instancia=pasado,
        )
        pasado.refresh_from_db()
        self.assertEqual(pasado.estado, Turno.ESTADO_AUSENTE)


# --- Ningún mail a cuentas dadas de baja ---


class MailsACuentasDadasDeBajaTests(TestCase):
    def test_turnos_y_planes_no_escriben_a_mails_de_baja(self):
        from planes import notificaciones as notif_planes
        from turnos import notificaciones as notif_turnos

        notif_turnos._enviar("Asunto", "bienvenida_paciente", {}, "baja-7@invalid")
        notif_turnos._enviar("Asunto", "bienvenida_paciente", {}, "BAJA-7@INVALID ")
        notif_planes._enviar(notif_planes.AVISO_PRO_FINALIZADO, {}, "baja-7@invalid")
        self.assertEqual(mail.outbox, [])

    def test_el_aviso_de_baja_tampoco(self):
        bajas._avisar_baja("baja-7@invalid", "", BajaCuenta.TIPO_PACIENTE)
        self.assertEqual(mail.outbox, [])

    def test_olvide_mi_contrasena_no_le_escribe_a_una_cuenta_dada_de_baja(self):
        paciente = _paciente()
        bajas._anonimizar_persona(paciente.pk, timezone.now())
        Persona.objects.filter(pk=paciente.pk).update(is_active=True)  # defensa en profundidad

        self.client.post(reverse("usuarios:password_reset"), {"email": f"baja-{paciente.pk}@invalid"})

        self.assertEqual(mail.outbox, [])

    def test_los_destinatarios_validos(self):
        from turnos.models import destinatarios_validos, es_email_de_baja

        self.assertTrue(es_email_de_baja("baja-1@invalid"))
        self.assertFalse(es_email_de_baja("ana@invalid.com"))
        self.assertEqual(destinatarios_validos(["a@example.com", "baja-1@invalid", ""]), ["a@example.com"])
