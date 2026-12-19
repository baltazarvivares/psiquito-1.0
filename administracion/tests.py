from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from urllib.parse import urlencode
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.messages import get_messages
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from pagos.services import crear_pago
from planes import admin_acciones, mp
from planes.models import AccionAdmin, AjustePlan, EventoSuscripcion, Suscripcion
from planes.services import (
    PLAN_GRATIS,
    PLAN_PRO,
    LimitePacientesAlcanzado,
    comision_porcentaje_de,
    con_datos_de_plan,
    estado_admin,
    exigir_cupo_paciente,
    plan_de,
    puede_agregar_paciente,
)
from turnos.models import Paciente, Persona, Psicologo, Turno
from usuarios.forms import MENSAJE_LOGIN_INVALIDO

from .decorators import es_admin_panel

ADMIN_EMAIL = "admin.sitio@example.com"


class _PanelMixin:
    def setUp(self):
        ajuste = override_settings(ADMIN_EMAIL=ADMIN_EMAIL)
        ajuste.enable()
        self.addCleanup(ajuste.disable)
        self.url = reverse("administracion:usuarios")
        self.admin = Persona.objects.create_user(
            username="admin_sitio", email=ADMIN_EMAIL, password="ClaveSegura123!",
            first_name="Ada", last_name="Administradora", is_staff=True,
        )
        self.psicologo = self._psicologo(1, first_name="Ana", last_name="Horarios")
        self.paciente = Paciente.objects.create_user(
            username="paciente_secreta", email="zoraida.secreta@example.com",
            password="ClaveSegura123!", first_name="Zoraida", last_name="Reservadísima",
            dni="61000001", telefono="1199990000", fechaNacimiento=date(1990, 1, 1),
        )
        self.psicologo.pacientes.add(self.paciente)
        self.ahora = timezone.now()

    def _psicologo(self, numero, **extra):
        datos = {
            "username": f"psico{numero}",
            "email": f"psico{numero}@example.com",
            "first_name": f"Nombre{numero}",
            "last_name": f"Apellido{numero}",
            "matricula": f"MN-{9000 + numero}",
            "telefono": "1122334455",
            **extra,
        }
        return Psicologo.objects.create(**datos)

    def _suscripcion(self, psicologo, estado=Suscripcion.ESTADO_AUTORIZADA, **extra):
        return Suscripcion.objects.create(
            psicologo=psicologo, estado=estado, monto_ars=Decimal("15000"),
            precio_usd=Decimal("10"), cotizacion_usada=Decimal("1500"), **extra,
        )

    def _turno(self, psicologo, dia, paciente=None):
        return Turno.objects.create(
            psicologo=psicologo, paciente=paciente,
            fecha=timezone.localdate() + timedelta(days=dia), hora=time(10),
            duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE, precio=Decimal("10000"),
        )


class AccesoTests(_PanelMixin, TestCase):
    def test_url(self):
        self.assertEqual(self.url, "/panel-admin/")

    def test_anonimo_va_al_login_del_panel(self):
        url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])
        for url in (self.url, url_ficha, f"{self.url}?q=ana"):
            with self.subTest(url=url):
                respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 302)
                # El login del panel, no el general.
                self.assertTrue(respuesta["Location"].startswith("/panel-admin/entrar/?next="))
        respuesta = self.client.get(url_ficha)
        self.assertEqual(
            respuesta["Location"], f"/panel-admin/entrar/?next=/panel-admin/{self.psicologo.pk}/"
        )
        # Las acciones (POST) también.
        respuesta = self.client.post(
            reverse("administracion:dar_pro", args=[self.psicologo.pk]),
            {"meses": 1, "confirmar": "on"},
        )
        self.assertTrue(respuesta["Location"].startswith("/panel-admin/entrar/?next="))
        self.assertFalse(AjustePlan.objects.exists())

    def test_psicologo_no_admin_404(self):
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        # Tampoco revela que existe con otro método.
        self.assertEqual(self.client.post(self.url).status_code, 404)

    def test_paciente_404(self):
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_admin_entra(self):
        self.client.force_login(self.admin)
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertTemplateUsed(respuesta, "administracion/usuarios.html")
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_admin_con_mayusculas_distintas(self):
        self.client.force_login(self.admin)
        with self.settings(ADMIN_EMAIL="  Admin.Sitio@EXAMPLE.com "):
            self.assertEqual(self.client.get(self.url).status_code, 200)
        # El email de la cuenta también se compara sin mayúsculas.
        Persona.objects.filter(pk=self.admin.pk).update(email="ADMIN.sitio@example.com")
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_setting_vacio_deshabilita_el_panel(self):
        self.client.force_login(self.admin)
        with self.settings(ADMIN_EMAIL=""):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_cuenta_inactiva_no_es_admin(self):
        self.admin.is_active = False
        self.assertFalse(es_admin_panel(self.admin))
        self.admin.is_active = True
        self.assertTrue(es_admin_panel(self.admin))

    def test_sin_is_staff_no_es_admin(self):
        # Registrarse con el email del admin no alcanza (el registro no lo verifica).
        Persona.objects.filter(pk=self.admin.pk).update(is_staff=False)
        self.admin.refresh_from_db()
        self.assertFalse(es_admin_panel(self.admin))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("administracion:profesional", args=[self.psicologo.pk])).status_code,
            404,
        )

    def test_staff_con_otro_email_no_es_admin(self):
        self.psicologo.is_staff = True
        self.psicologo.save(update_fields=["is_staff"])
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_otro_email_404(self):
        self.client.force_login(self.admin)
        with self.settings(ADMIN_EMAIL="otra.persona@example.com"):
            self.assertEqual(self.client.get(self.url).status_code, 404)


class ListaTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_sin_datos_de_pacientes(self):
        self._turno(self.psicologo, 3, paciente=self.paciente)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Ana Horarios")
        self.assertContains(respuesta, "psico1@example.com")
        for dato in ("Zoraida", "Reservadísima", "zoraida.secreta", "61000001", "1199990000"):
            self.assertNotContains(respuesta, dato)
        # Ni pacientes ni el admin aparecen como filas: solo psicólogos.
        self.assertNotContains(respuesta, ADMIN_EMAIL)
        self.assertEqual(len(respuesta.context["filas"]), 1)

    def test_conteos(self):
        otro = self._psicologo(2)
        segundo = Paciente.objects.create(
            username="p2", email="p2@example.com", first_name="P", last_name="Dos",
        )
        self.psicologo.pacientes.add(segundo)
        otro.pacientes.add(self.paciente)
        for dia in (1, 2, 3):
            self._turno(self.psicologo, dia, paciente=self.paciente)
        self._turno(self.psicologo, 4, paciente=segundo)
        self._turno(otro, 1, paciente=self.paciente)
        respuesta = self.client.get(self.url)
        filas = {p.pk: p for p, _ in respuesta.context["filas"]}
        self.assertEqual(filas[self.psicologo.pk].cantidad_turnos, 4)
        self.assertEqual(filas[self.psicologo.pk].cantidad_pacientes, 2)
        self.assertEqual(filas[otro.pk].cantidad_turnos, 1)
        self.assertEqual(filas[otro.pk].cantidad_pacientes, 1)
        tercero = self._psicologo(3)
        respuesta = self.client.get(self.url)
        filas = {p.pk: p for p, _ in respuesta.context["filas"]}
        self.assertEqual(filas[tercero.pk].cantidad_turnos, 0)
        self.assertEqual(filas[tercero.pk].cantidad_pacientes, 0)

    def test_estados_y_comision(self):
        ahora = self.ahora
        en_prueba = self._psicologo(2)
        self._suscripcion(
            en_prueba, con_prueba_gratis=True, autorizada_en=ahora,
            proximo_cobro=ahora + timedelta(days=20),
        )
        extendida = self._psicologo(3)
        AjustePlan.objects.create(
            psicologo=extendida, prueba_extendida_hasta=ahora + timedelta(days=40)
        )
        pro = self._psicologo(4)
        self._suscripcion(
            pro, autorizada_en=ahora - timedelta(days=60),
            ultimo_cobro_estado=Suscripcion.COBRO_RECHAZADO,
        )
        regalado = self._psicologo(5)
        AjustePlan.objects.create(
            psicologo=regalado, pro_regalado_hasta=ahora + timedelta(days=90),
            comision_porcentaje=Decimal("1.5"),
        )
        cancelado = self._psicologo(6)
        self._suscripcion(
            cancelado, Suscripcion.ESTADO_CANCELADA,
            autorizada_en=ahora - timedelta(days=90), cancelada_en=ahora - timedelta(days=5),
        )
        vencido = self._psicologo(7)
        AjustePlan.objects.create(psicologo=vencido, pro_regalado_hasta=ahora - timedelta(days=1))

        respuesta = self.client.get(self.url)
        estados = {p.pk: e for p, e in respuesta.context["filas"]}
        esperados = {
            self.psicologo.pk: "gratis",
            en_prueba.pk: "prueba",
            extendida.pk: "prueba",
            pro.pk: "pro",
            regalado.pk: "pro_manual",
            cancelado.pk: "cancelado",
            vencido.pk: "vencido",
        }
        self.assertEqual({pk: e.estado for pk, e in estados.items()}, esperados)
        self.assertTrue(estados[pro.pk].cobro_rechazado)
        self.assertEqual(estados[regalado.pk].comision, Decimal("1.5"))
        self.assertTrue(estados[regalado.pk].comision_personalizada)
        fecha = f"{timezone.localtime(ahora + timedelta(days=90)):%d/%m/%Y}"
        self.assertContains(respuesta, f"Sin cargo, hasta el {fecha}")
        self.assertContains(respuesta, "Cobro rechazado")
        self.assertContains(respuesta, "Personalizada")
        self.assertContains(respuesta, "Suscripción paga")
        for etiqueta in ("Gratis", "Prueba", "Pro", "Pro manual", "Vencido/pausado", "Cancelado"):
            self.assertContains(respuesta, etiqueta)
        for icono in ("○", "◷", "★", "✦", "⏸", "✕"):
            self.assertContains(respuesta, icono)
        self.assertEqual(estados[regalado.pk].icono, "✦")

    def test_busqueda(self):
        self._psicologo(2, first_name="Bruno", last_name="Diaz", email="bruno@example.com")
        respuesta = self.client.get(self.url, {"q": "bruno"})
        self.assertEqual([p.first_name for p, _ in respuesta.context["filas"]], ["Bruno"])
        respuesta = self.client.get(self.url, {"q": "ana horarios"})
        self.assertEqual([p.pk for p, _ in respuesta.context["filas"]], [self.psicologo.pk])
        respuesta = self.client.get(self.url, {"q": "psico1@EXAMPLE"})
        self.assertEqual(len(respuesta.context["filas"]), 1)
        # Buscar por el nombre de un paciente no lo muestra.
        respuesta = self.client.get(self.url, {"q": "Zoraida"})
        self.assertEqual(respuesta.context["filas"], [])
        self.assertContains(respuesta, "No hay profesionales que coincidan")

    def test_orden_por_alta_descendente_y_paginacion(self):
        base = timezone.now() - timedelta(days=100)
        Psicologo.objects.filter(pk=self.psicologo.pk).update(date_joined=base)
        for numero in range(2, 53):  # 51 más: 52 en total
            psicologo = self._psicologo(numero)
            Psicologo.objects.filter(pk=psicologo.pk).update(
                date_joined=base + timedelta(days=numero)
            )
        respuesta = self.client.get(self.url)
        filas = respuesta.context["filas"]
        self.assertEqual(len(filas), 50)
        self.assertEqual(filas[0][0].username, "psico52")
        self.assertContains(respuesta, "Página 1 de 2")
        respuesta = self.client.get(self.url, {"pagina": 2})
        self.assertEqual([p.username for p, _ in respuesta.context["filas"]], ["psico2", "psico1"])
        # La búsqueda se conserva al paginar.
        respuesta = self.client.get(self.url, {"q": "example"})
        self.assertContains(respuesta, "q=example&amp;pagina=2")

    def test_consultas_no_crecen_con_los_psicologos(self):
        def contar():
            with CaptureQueriesContext(connection) as consultas:
                self.assertEqual(self.client.get(self.url).status_code, 200)
            return len(consultas)

        self._suscripcion(self.psicologo, autorizada_en=self.ahora)
        pocas = contar()
        for numero in range(2, 12):
            psicologo = self._psicologo(numero)
            self._suscripcion(psicologo, autorizada_en=self.ahora)
            AjustePlan.objects.create(psicologo=psicologo, comision_porcentaje=Decimal("1"))
            psicologo.pacientes.add(self.paciente)
            self._turno(psicologo, 1, paciente=self.paciente)
        self.assertEqual(contar(), pocas)
        # Sesión + usuario + conteo del paginador + página + suscripciones.
        self.assertLessEqual(pocas, 6)


# --- A2: ficha del profesional, acciones y comando ---

PLANES = {
    "PLAN_GRATIS_COMISION_PORCENTAJE": Decimal("3.00"),
    "PLAN_PRO_COMISION_PORCENTAJE": Decimal("0.00"),
}


def _mensajes(respuesta):
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


def _errores(respuesta):
    """Errors of the action form that came back invalid (the detail page with status 400)."""
    from administracion.views import FORMS_DE_ACCION

    return [
        error
        for clave in FORMS_DE_ACCION
        for errores in respuesta.context[clave].errors.values()
        for error in errores
    ]


def _fecha(valor):
    return f"{timezone.localtime(valor):%d/%m/%Y}"


class FichaTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def test_url_y_404(self):
        self.assertEqual(self.url_ficha, f"/panel-admin/{self.psicologo.pk}/")
        # Un pk que no es un psicólogo (el paciente, el admin) o que no existe.
        for pk in (self.paciente.pk, self.admin.pk, 999999):
            with self.subTest(pk=pk):
                respuesta = self.client.get(reverse("administracion:profesional", args=[pk]))
                self.assertEqual(respuesta.status_code, 404)

    def test_no_admin_404(self):
        for usuario in (self.psicologo, self.paciente):
            with self.subTest(usuario=usuario.username):
                self.client.force_login(usuario)
                self.assertEqual(self.client.get(self.url_ficha).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.url_ficha).status_code, 302)

    def test_la_lista_linkea_a_la_ficha(self):
        self.assertContains(self.client.get(self.url), f'href="{self.url_ficha}"')

    def test_contenido_sin_datos_de_pacientes(self):
        self._turno(self.psicologo, 2, paciente=self.paciente)
        self._suscripcion(
            self.psicologo, autorizada_en=self.ahora, proximo_cobro=self.ahora + timedelta(days=12)
        )
        AjustePlan.objects.create(psicologo=self.psicologo, comision_porcentaje=Decimal("1.5"))
        admin_acciones.fijar_comision(self.psicologo, Decimal("1.5"), self.admin)
        respuesta = self.client.get(self.url_ficha)
        self.assertEqual(respuesta.status_code, 200)
        self.assertTemplateUsed(respuesta, "administracion/profesional.html")
        self.assertContains(respuesta, "Ana Horarios")
        self.assertContains(respuesta, "psico1@example.com")
        self.assertContains(respuesta, "Autorizada")
        self.assertContains(respuesta, f"Próximo cobro: {_fecha(self.ahora + timedelta(days=12))}")
        self.assertContains(respuesta, "1,50%")
        self.assertContains(respuesta, "personalizada")
        self.assertContains(respuesta, "Tiene una suscripción en Mercado Pago")
        self.assertContains(respuesta, "Comisión 1,50%")
        self.assertContains(respuesta, ADMIN_EMAIL)  # en el historial
        self.assertEqual(respuesta.context["psicologo"].cantidad_turnos, 1)
        self.assertEqual(respuesta.context["psicologo"].cantidad_pacientes, 1)
        for dato in ("Zoraida", "Reservadísima", "zoraida.secreta", "61000001", "1199990000"):
            self.assertNotContains(respuesta, dato)
        # Cada formulario con su CSRF (más el de cerrar sesión).
        # Salir + 6 acciones con la baja (las de quitar que no aplican no tienen form).
        self.assertContains(respuesta, "csrfmiddlewaretoken", count=7)

    def test_formularios_de_quitar_solo_si_aplican(self):
        urls = {
            nombre: reverse(f"administracion:{nombre}", args=[self.psicologo.pk])
            for nombre in ("quitar_pro_manual", "quitar_beneficio", "quitar_comision")
        }
        respuesta = self.client.get(self.url_ficha)
        for url in urls.values():
            self.assertNotContains(respuesta, url)
        ajuste = AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=5),
            comision_porcentaje=Decimal("2"),
        )
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, urls["quitar_pro_manual"])
        self.assertNotContains(respuesta, urls["quitar_beneficio"])
        self.assertContains(respuesta, urls["quitar_comision"])
        ajuste.pro_regalado_hasta = None
        ajuste.prueba_extendida_hasta = self.ahora + timedelta(days=5)
        ajuste.save()
        respuesta = self.client.get(self.url_ficha)
        self.assertNotContains(respuesta, urls["quitar_pro_manual"])
        self.assertContains(respuesta, urls["quitar_beneficio"])

    def test_todas_las_acciones_tienen_casilla_obligatoria(self):
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=5),
            prueba_extendida_hasta=self.ahora + timedelta(days=5), comision_porcentaje=Decimal("2"),
            max_altas_pacientes=5,
        )
        respuesta = self.client.get(self.url_ficha)
        # 9 acciones (con la baja), cada una con su casilla "required" y el nombre de la cuenta.
        self.assertContains(respuesta, 'type="checkbox" name="confirmar"', count=9)
        self.assertContains(respuesta, "Cuenta: Ana Horarios (psico1@example.com).", count=9)
        for texto in (
            "Confirmo que quiero extenderle la prueba gratis.",
            "Confirmo que quiero darle Pro manual (sin cargo).",
            "Confirmo que quiero quitarle el Pro manual desde ahora.",
            "Confirmo que quiero quitarle la prueba extendida desde ahora.",
            "Confirmo que quiero fijarle esta comisión para los cobros nuevos.",
            "Confirmo que vuelve a la comisión de su plan desde ahora.",
            "Confirmo que quiero fijarle este límite de altas propio.",
            "Confirmo que vuelve al límite de altas global desde ahora.",
            "Confirmo que quiero dar de baja esta cuenta",
        ):
            self.assertContains(respuesta, texto)

    def test_historial_ultimas_50(self):
        for numero in range(55):
            AccionAdmin.objects.create(
                psicologo=self.psicologo, admin=self.admin,
                accion=AccionAdmin.ACCION_FIJAR_COMISION, detalle=f"Comisión {numero}",
            )
        otro = self._psicologo(2)
        AccionAdmin.objects.create(
            psicologo=otro, admin=None, accion=AccionAdmin.ACCION_DAR_PRO, detalle="de otro",
        )
        respuesta = self.client.get(self.url_ficha)
        historial = respuesta.context["historial"]
        self.assertEqual(len(historial), 50)
        self.assertEqual(historial[0].detalle, "Comisión 54")
        self.assertNotContains(respuesta, "de otro")

    def test_historial_con_admin_borrado(self):
        AccionAdmin.objects.create(
            psicologo=self.psicologo, admin=None, accion=AccionAdmin.ACCION_DAR_PRO, detalle="x",
        )
        self.assertContains(self.client.get(self.url_ficha), "Cuenta borrada")

    def test_vencido_con_motivo(self):
        otro = self._psicologo(2)
        self._suscripcion(
            self.psicologo, Suscripcion.ESTADO_CANCELADA,
            autorizada_en=self.ahora - timedelta(days=60), cancelada_en=self.ahora - timedelta(days=2),
        )
        AjustePlan.objects.create(psicologo=otro, pro_regalado_hasta=self.ahora - timedelta(days=1))
        respuesta = self.client.get(self.url)
        estados = {p.pk: e for p, e in respuesta.context["filas"]}
        self.assertEqual(estados[self.psicologo.pk].estado, "cancelado")
        self.assertEqual(estados[self.psicologo.pk].texto_vencido, "Pro cancelado")
        self.assertEqual(estados[otro.pk].estado, "vencido")
        self.assertEqual(estados[otro.pk].texto_vencido, "Beneficio vencido")
        self.assertContains(respuesta, "Pro cancelado, desde el")
        self.assertContains(respuesta, "Beneficio vencido, desde el")
        self.assertContains(self.client.get(self.url_ficha), "Pro cancelado")

    def test_prefetch_solo_campos_necesarios(self):
        self._suscripcion(self.psicologo, autorizada_en=self.ahora)
        psicologo = con_datos_de_plan(Psicologo.objects.filter(pk=self.psicologo.pk)).get()
        suscripcion = list(psicologo.suscripciones.all())[0]
        self.assertIn("mp_init_point", suscripcion.get_deferred_fields())
        self.assertIn("monto_ars", suscripcion.get_deferred_fields())
        self.assertNotIn("estado", suscripcion.get_deferred_fields())
        with self.assertNumQueries(0):
            estado_admin(psicologo, self.ahora)
            admin_acciones.suscripcion_para_mostrar(psicologo)


@override_settings(**PLANES)
class AccionesTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def _post(self, nombre, datos=None, psicologo=None, confirmar=True):
        """POST to the action ``nombre`` (with the confirmation checkbox unless ``confirmar=False``)."""
        url = reverse(f"administracion:{nombre}", args=[(psicologo or self.psicologo).pk])
        datos = dict(datos or {})
        if confirmar:
            datos.setdefault("confirmar", "on")
        return self.client.post(url, datos)

    def _extender(self, cantidad, unidad="dias", **extra):
        return self._post("extender_prueba", {"cantidad": cantidad, "unidad": unidad}, **extra)

    def _ajuste(self):
        return AjustePlan.objects.get(psicologo=self.psicologo)

    # -- acceso --

    def test_no_admin_404_y_get_405(self):
        acciones = (
            "extender_prueba", "dar_pro", "quitar_pro_manual", "quitar_beneficio",
            "fijar_comision", "quitar_comision",
        )
        self.client.force_login(self.psicologo)
        datos = {"cantidad": 5, "unidad": "dias", "meses": 1, "porcentaje": "1"}
        for nombre in acciones:
            with self.subTest(nombre=nombre):
                self.assertEqual(self._post(nombre, datos).status_code, 404)
        self.assertFalse(AjustePlan.objects.exists())
        self.client.force_login(self.admin)
        for nombre in acciones:
            with self.subTest(nombre=nombre):
                url = reverse(f"administracion:{nombre}", args=[self.psicologo.pk])
                self.assertEqual(self.client.get(url).status_code, 405)
        # Un pk que no es psicólogo.
        respuesta = self._post("dar_pro", {"meses": 1}, psicologo=self.paciente)
        self.assertEqual(respuesta.status_code, 404)
        respuesta = self._post("quitar_pro_manual", psicologo=self.paciente)
        self.assertEqual(respuesta.status_code, 404)

    def test_csrf_obligatorio(self):
        cliente = Client(enforce_csrf_checks=True)
        cliente.force_login(self.admin)
        url = reverse("administracion:dar_pro", args=[self.psicologo.pk])
        self.assertEqual(cliente.post(url, {"meses": 1, "confirmar": "on"}).status_code, 403)
        self.assertFalse(AjustePlan.objects.exists())

    # -- extender la prueba --

    def test_extender_prueba_desde_ahora(self):
        respuesta = self._extender(30)
        self.assertRedirects(respuesta, self.url_ficha)
        hasta = self._ajuste().prueba_extendida_hasta
        self.assertAlmostEqual(hasta, self.ahora + timedelta(days=30), delta=timedelta(minutes=1))
        accion = AccionAdmin.objects.get()
        self.assertEqual(accion.admin, self.admin)
        self.assertEqual(accion.accion, AccionAdmin.ACCION_EXTENDER_PRUEBA)
        self.assertEqual(accion.detalle, f"+30 días, hasta {_fecha(hasta)}")
        self.assertIn(f"Prueba gratis extendida hasta el {_fecha(hasta)}.", _mensajes(respuesta))
        self.assertTrue(comision_porcentaje_de(self.psicologo) == Decimal("0.00"))

    def test_extender_prueba_suma_a_la_actual(self):
        actual = self.ahora + timedelta(days=10)
        AjustePlan.objects.create(psicologo=self.psicologo, prueba_extendida_hasta=actual)
        self._extender(5)
        self.assertEqual(self._ajuste().prueba_extendida_hasta, actual + timedelta(days=5))

    def test_extender_prueba_vencida_cuenta_desde_ahora(self):
        AjustePlan.objects.create(
            psicologo=self.psicologo, prueba_extendida_hasta=self.ahora - timedelta(days=10)
        )
        self._extender(5)
        self.assertAlmostEqual(
            self._ajuste().prueba_extendida_hasta, self.ahora + timedelta(days=5),
            delta=timedelta(minutes=1),
        )

    def test_extender_prueba_desde_el_fin_de_la_prueba_de_mp_sin_tocar_mp(self):
        fin_mp = self.ahora + timedelta(days=20)
        suscripcion = self._suscripcion(
            self.psicologo, con_prueba_gratis=True, autorizada_en=self.ahora, proximo_cobro=fin_mp,
        )
        respuesta = self._extender(10)
        self.assertEqual(self._ajuste().prueba_extendida_hasta, fin_mp + timedelta(days=10))
        mensajes = _mensajes(respuesta)
        self.assertIn(admin_acciones.AVISO_SUSCRIPCION_MP, mensajes)
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.proximo_cobro, fin_mp)
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_extender_prueba_limites(self):
        invalidos = (
            ("0", "dias"), ("181", "dias"), ("abc", "dias"), ("", "dias"),
            ("0", "meses"), ("7", "meses"), ("180", "meses"), ("5", "semanas"), ("5", ""),
        )
        for cantidad, unidad in invalidos:
            with self.subTest(cantidad=cantidad, unidad=unidad):
                respuesta = self._extender(cantidad, unidad)
                self.assertEqual(respuesta.status_code, 400)
                self.assertTrue(_errores(respuesta))
        self.assertIn("Los meses tienen que ser entre 1 y 6.", _errores(self._extender("7", "meses")))
        self.assertIn("Los días tienen que ser entre 1 y 180.", _errores(self._extender("181")))
        self.assertFalse(AjustePlan.objects.exists())
        self.assertFalse(AccionAdmin.objects.exists())
        self._extender("180")
        self._extender("6", "meses")
        self.assertEqual(AccionAdmin.objects.count(), 2)
        with self.assertRaises(admin_acciones.AccionNoAplicable):
            admin_acciones.extender_prueba(self.psicologo, 7, self.admin, unidad="meses")

    def test_extender_prueba_por_meses(self):
        actual = self.ahora + timedelta(days=10)
        AjustePlan.objects.create(psicologo=self.psicologo, prueba_extendida_hasta=actual)
        respuesta = self._extender(2, "meses")
        hasta = self._ajuste().prueba_extendida_hasta
        self.assertEqual(hasta, admin_acciones.sumar_meses(actual, 2))
        self.assertEqual(AccionAdmin.objects.get().detalle, f"+2 meses, hasta {_fecha(hasta)}")
        self.assertIn(f"Prueba gratis extendida hasta el {_fecha(hasta)}.", _mensajes(respuesta))
        self._extender(1, "meses")
        self._extender(1)
        detalles = [a.detalle[:8] for a in AccionAdmin.objects.order_by("pk")]
        self.assertEqual(detalles, ["+2 meses", "+1 mes, ", "+1 día, "])

    def test_extender_prueba_sin_confirmar_no_hace_nada(self):
        respuesta = self._extender(5, confirmar=False)
        self.assertEqual(respuesta.status_code, 400)
        self.assertIn("Para seguir, marcá la casilla de confirmación.", _errores(respuesta))
        self.assertFalse(AjustePlan.objects.exists())

    # -- dar Pro --

    def test_sumar_meses_recorta_el_dia(self):
        tz = ZoneInfo("America/Argentina/Buenos_Aires")
        casos = (
            (datetime(2027, 1, 31, 10, tzinfo=tz), 1, datetime(2027, 2, 28, 10, tzinfo=tz)),
            (datetime(2028, 1, 31, 10, tzinfo=tz), 1, datetime(2028, 2, 29, 10, tzinfo=tz)),
            (datetime(2027, 3, 31, 10, tzinfo=tz), 1, datetime(2027, 4, 30, 10, tzinfo=tz)),
            (datetime(2027, 11, 15, 10, tzinfo=tz), 3, datetime(2028, 2, 15, 10, tzinfo=tz)),
            (datetime(2027, 1, 31, 10, tzinfo=tz), 24, datetime(2029, 1, 31, 10, tzinfo=tz)),
        )
        for desde, meses, esperado in casos:
            with self.subTest(desde=desde, meses=meses):
                self.assertEqual(admin_acciones.sumar_meses(desde, meses), esperado)

    def test_dar_pro(self):
        respuesta = self._post("dar_pro", {"meses": 3})
        self.assertRedirects(respuesta, self.url_ficha)
        hasta = self._ajuste().pro_regalado_hasta
        esperado = admin_acciones.sumar_meses(self.ahora, 3)
        self.assertAlmostEqual(hasta, esperado, delta=timedelta(minutes=1))
        accion = AccionAdmin.objects.get()
        self.assertEqual(accion.accion, AccionAdmin.ACCION_DAR_PRO)
        self.assertEqual(accion.detalle, f"+3 meses, hasta {_fecha(hasta)}")
        self.assertEqual(accion.get_accion_display(), "Dar Pro manual")
        self.assertIn(f"Pro manual activado: vence el {_fecha(hasta)}.", _mensajes(respuesta))
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("0.00"))
        # Sin suscripción de MP no hay aviso.
        self.assertNotIn(admin_acciones.AVISO_SUSCRIPCION_MP, _mensajes(respuesta))

    def test_dar_pro_suma_al_actual(self):
        actual = self.ahora + timedelta(days=40)
        AjustePlan.objects.create(psicologo=self.psicologo, pro_regalado_hasta=actual)
        self._post("dar_pro", {"meses": 1})
        self.assertEqual(self._ajuste().pro_regalado_hasta, admin_acciones.sumar_meses(actual, 1))
        self.assertEqual(AccionAdmin.objects.get().detalle[:8], "+1 mes, ")

    def test_dar_pro_limites(self):
        for meses in ("0", "25", "1.5"):
            with self.subTest(meses=meses):
                self._post("dar_pro", {"meses": meses})
        self._post("dar_pro", {"meses": "2"}, confirmar=False)
        self.assertFalse(AccionAdmin.objects.exists())

    # -- quitar el Pro manual --

    def test_quitar_pro_manual(self):
        hasta = self.ahora + timedelta(days=50)
        prueba = self.ahora + timedelta(days=10)
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=hasta, prueba_extendida_hasta=prueba,
        )
        sin_confirmar = self._post("quitar_pro_manual", confirmar=False)
        self.assertIn("marcá la casilla", " ".join(_errores(sin_confirmar)))
        self.assertEqual(self._ajuste().pro_regalado_hasta, hasta)
        self.assertFalse(AccionAdmin.objects.exists())

        respuesta = self._post("quitar_pro_manual")
        self.assertRedirects(respuesta, self.url_ficha)
        ajuste = self._ajuste()
        self.assertLessEqual(ajuste.pro_regalado_hasta, timezone.now())
        self.assertEqual(ajuste.prueba_extendida_hasta, prueba)  # la prueba no se toca
        accion = AccionAdmin.objects.get()
        self.assertEqual(accion.accion, AccionAdmin.ACCION_QUITAR_PRO_MANUAL)
        self.assertEqual(accion.detalle, f"Era hasta {_fecha(hasta)}")
        self.assertIn("Pro manual quitado", " ".join(_mensajes(respuesta)))
        # Sigue con la prueba extendida.
        estado = estado_admin(Psicologo.objects.get(pk=self.psicologo.pk))
        self.assertEqual(estado.estado, "prueba")

    def test_quitar_pro_manual_sin_vigente_no_hace_nada(self):
        respuesta = self._post("quitar_pro_manual")
        self.assertIn("No tiene Pro manual vigente", " ".join(_mensajes(respuesta)))
        self.assertFalse(AjustePlan.objects.exists())
        vencido = self.ahora - timedelta(days=3)
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=vencido,
            prueba_extendida_hasta=self.ahora + timedelta(days=3),
        )
        self._post("quitar_pro_manual")
        self.assertEqual(self._ajuste().pro_regalado_hasta, vencido)
        self.assertFalse(AccionAdmin.objects.exists())

    # -- quitar la prueba extendida --

    def test_quitar_prueba_extendida(self):
        pro = self.ahora + timedelta(days=50)
        AjustePlan.objects.create(
            psicologo=self.psicologo,
            prueba_extendida_hasta=self.ahora + timedelta(days=10),
            pro_regalado_hasta=pro,
        )
        sin_confirmar = self._post("quitar_beneficio", confirmar=False)
        self.assertIn("marcá la casilla", " ".join(_errores(sin_confirmar)))
        self.assertFalse(AccionAdmin.objects.exists())

        # Solo la prueba extendida, aunque se mande otro "beneficio".
        self._post("quitar_beneficio", {"beneficio": "todos"})
        ajuste = self._ajuste()
        self.assertLessEqual(ajuste.prueba_extendida_hasta, timezone.now())
        self.assertEqual(ajuste.pro_regalado_hasta, pro)
        self.assertIn("Prueba extendida", AccionAdmin.objects.get().detalle)

        self._post("quitar_pro_manual")
        # Queda como beneficio vencido.
        respuesta = self.client.get(self.url)
        estado = dict((p.pk, e) for p, e in respuesta.context["filas"])[self.psicologo.pk]
        self.assertEqual(estado.estado, "vencido")
        self.assertEqual(estado.texto_vencido, "Beneficio vencido")

    def test_quitar_prueba_extendida_sin_vigente_no_hace_nada(self):
        respuesta = self._post("quitar_beneficio")
        self.assertIn("No tiene ese beneficio vigente", " ".join(_mensajes(respuesta)))
        self.assertFalse(AjustePlan.objects.exists())
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=3)
        )
        self._post("quitar_beneficio")
        self.assertGreater(self._ajuste().pro_regalado_hasta, timezone.now())
        self.assertFalse(AccionAdmin.objects.exists())

    # -- comisión --

    def test_fijar_comision_con_coma(self):
        respuesta = self._post("fijar_comision", {"porcentaje": " 1,5 "})
        self.assertRedirects(respuesta, self.url_ficha)
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("1.50"))
        self.assertEqual(AccionAdmin.objects.get().detalle, "Comisión 1,50%")
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("1.50"))
        for valor in ("0", "50", "50,00", "2.25"):
            self._post("fijar_comision", {"porcentaje": valor})
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("2.25"))
        self.assertEqual(AccionAdmin.objects.count(), 5)

    def test_fijar_comision_invalida(self):
        for valor in ("-1", "50,01", "51", "100", "1,505", "abc", "", "NaN", "1.000,5", "Infinity"):
            with self.subTest(valor=valor):
                respuesta = self._post("fijar_comision", {"porcentaje": valor})
                self.assertEqual(respuesta.status_code, 400)
                self.assertTrue(_errores(respuesta))
        self.assertIn(
            "La comisión tiene que ser un número entre 0 y 50, con hasta 2 decimales.",
            _errores(self._post("fijar_comision", {"porcentaje": "60"})),
        )
        self._post("fijar_comision", {"porcentaje": "5"}, confirmar=False)
        self.assertFalse(AccionAdmin.objects.exists())
        with self.assertRaises(admin_acciones.AccionNoAplicable):
            admin_acciones.fijar_comision(self.psicologo, Decimal("50.01"), self.admin)

    def test_quitar_comision(self):
        respuesta = self._post("quitar_comision")
        self.assertIn("No tiene una comisión personalizada", " ".join(_mensajes(respuesta)))
        self.assertFalse(AccionAdmin.objects.exists())
        self._post("fijar_comision", {"porcentaje": "7"})
        self._post("quitar_comision", confirmar=False)
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("7.00"))
        self._post("quitar_comision")
        self.assertIsNone(self._ajuste().comision_porcentaje)
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("3.00"))
        self.assertEqual(
            AccionAdmin.objects.first().detalle, "Vuelve a la del plan (era 7,00%)"
        )

    def test_la_comision_de_pagos_ya_creados_no_cambia(self):
        def turno():
            return Turno.objects.create(
                psicologo=self.psicologo, paciente=self.paciente,
                fecha=timezone.localdate() + timedelta(days=3), hora=time(9 + Turno.objects.count()),
                duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
                estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
                retenido_hasta=timezone.now() + timedelta(minutes=20),
            )

        anterior = crear_pago(turno(), Decimal("10000.00"), "ARS")
        self.assertEqual(anterior.comision, Decimal("300.00"))
        self._post("fijar_comision", {"porcentaje": "1,5"})
        anterior.refresh_from_db()
        self.assertEqual(anterior.comision, Decimal("300.00"))
        nuevo = crear_pago(turno(), Decimal("10000.00"), "ARS")
        self.assertEqual(nuevo.comision, Decimal("150.00"))
        self._post("dar_pro", {"meses": 1})
        self._post("quitar_comision")
        nuevo.refresh_from_db()
        self.assertEqual(nuevo.comision, Decimal("150.00"))
        self.assertEqual(crear_pago(turno(), Decimal("10000.00"), "ARS").comision, Decimal("0.00"))

    def test_acciones_de_un_psicologo_no_tocan_a_otro(self):
        otro = self._psicologo(2)
        self._post("dar_pro", {"meses": 2})
        self._post("fijar_comision", {"porcentaje": "1"})
        self.assertFalse(AjustePlan.objects.filter(psicologo=otro).exists())
        self.assertEqual(AccionAdmin.objects.filter(psicologo=otro).count(), 0)


class HabilitarAdminPanelTests(TestCase):
    def setUp(self):
        self.cuenta = Persona.objects.create_user(
            username="admin_sitio", email=ADMIN_EMAIL, password="ClaveSegura123!",
        )

    def _correr(self):
        salida, errores = StringIO(), StringIO()
        call_command("habilitar_admin_panel", stdout=salida, stderr=errores)
        return salida.getvalue(), errores.getvalue()

    def test_setting_vacio(self):
        with self.settings(ADMIN_EMAIL=""):
            with self.assertRaisesMessage(CommandError, "ADMIN_EMAIL está vacío"):
                self._correr()

    def test_sin_cuenta(self):
        with self.settings(ADMIN_EMAIL="nadie@example.com"):
            with self.assertRaisesMessage(CommandError, "No hay ninguna cuenta"):
                self._correr()

    def test_habilita_sin_tocar_superuser_ni_clave_e_idempotente(self):
        clave = self.cuenta.password
        with self.settings(ADMIN_EMAIL="  Admin.Sitio@EXAMPLE.com "):
            salida, _ = self._correr()
            self.assertIn("habilitada", salida)
            self.cuenta.refresh_from_db()
            self.assertTrue(self.cuenta.is_staff)
            self.assertFalse(self.cuenta.is_superuser)
            self.assertEqual(self.cuenta.password, clave)
            self.assertTrue(es_admin_panel(self.cuenta))
            salida, _ = self._correr()
            self.assertIn("ya estaba habilitada", salida)
            self.cuenta.refresh_from_db()
            self.assertTrue(self.cuenta.is_staff)

    def test_cuenta_inactiva_avisa(self):
        Persona.objects.filter(pk=self.cuenta.pk).update(is_active=False)
        with self.settings(ADMIN_EMAIL=ADMIN_EMAIL):
            _, errores = self._correr()
        self.assertIn("inactiva", errores)


# --- T1: login propio, filtro por estado, privacidad, ficha, Mercado Pago ---

CLAVE = "ClaveSegura123!"


class EntrarSalirTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url_entrar = reverse("administracion:entrar")
        self.url_salir = reverse("administracion:salir")
        self.psicologo.set_password(CLAVE)
        self.psicologo.save(update_fields=["password"])

    def _entrar(self, email=ADMIN_EMAIL, clave=CLAVE, **extra):
        return self.client.post(self.url_entrar, {"email": email, "password": clave, **extra})

    def _logueado(self):
        return "_auth_user_id" in self.client.session

    def test_urls(self):
        self.assertEqual(self.url_entrar, "/panel-admin/entrar/")
        self.assertEqual(self.url_salir, "/panel-admin/salir/")

    def test_pantalla(self):
        respuesta = self.client.get(self.url_entrar)
        self.assertEqual(respuesta.status_code, 200)
        self.assertTemplateUsed(respuesta, "administracion/entrar.html")
        self.assertContains(respuesta, "csrfmiddlewaretoken")
        self.assertContains(respuesta, f'action="{self.url_entrar}"')

    def test_admin_entra_y_va_a_la_lista(self):
        respuesta = self._entrar(email=" Admin.Sitio@EXAMPLE.com ")
        self.assertRedirects(respuesta, self.url)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.admin.pk)
        # Misma sesión que el resto del sitio.
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_next_solo_si_es_seguro_y_del_panel(self):
        ficha = reverse("administracion:profesional", args=[self.psicologo.pk])
        casos = (
            (ficha, ficha),
            (f"{self.url}?q=ana&estado=pro", f"{self.url}?q=ana&estado=pro"),
            ("/agenda/", self.url),
            ("https://malo.example.com/panel-admin/", self.url),
            ("//malo.example.com/panel-admin/", self.url),
            ("/panel-admin/../agenda/", self.url),
            ("/panel-admin/%2e%2e/agenda/", self.url),
            ("/panel-admin/salir/", self.url),
            ("/panel-admin/entrar/", self.url),
            ("", self.url),
        )
        for siguiente, destino in casos:
            with self.subTest(next=siguiente):
                self.client.logout()
                respuesta = self._entrar(next=siguiente)
                self.assertRedirects(respuesta, destino, fetch_redirect_response=False)

    def test_otro_usuario_con_credenciales_validas_no_entra(self):
        respuesta = self._entrar(email="psico1@example.com")
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, MENSAJE_LOGIN_INVALIDO)
        self.assertFalse(self._logueado())

    def test_mismo_error_generico(self):
        Persona.objects.filter(pk=self.admin.pk).update(is_staff=False)
        casos = (
            {"clave": "otra-clave"},
            {"email": "nadie@example.com"},
            {},  # admin sin is_staff
        )
        for datos in casos:
            with self.subTest(**datos):
                respuesta = self._entrar(**datos)
                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual(
                    respuesta.context["form"].non_field_errors(), [MENSAJE_LOGIN_INVALIDO]
                )
                self.assertFalse(self._logueado())

    def test_setting_vacio_nadie_entra(self):
        with self.settings(ADMIN_EMAIL=""):
            respuesta = self._entrar()
        self.assertEqual(respuesta.status_code, 404)
        self.assertFalse(self._logueado())

    def test_setting_vacio_todo_404_tambien_al_anonimo(self):
        ficha = reverse("administracion:profesional", args=[self.psicologo.pk])
        accion = reverse("administracion:dar_pro", args=[self.psicologo.pk])
        with self.settings(ADMIN_EMAIL=""):
            for url in (self.url, self.url_entrar, ficha):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)
            for url in (self.url_entrar, self.url_salir, accion):
                with self.subTest(url=url, metodo="POST"):
                    self.assertEqual(self.client.post(url).status_code, 404)
            # Logueado como el admin, tampoco.
            self.client.force_login(self.admin)
            for url in (self.url, self.url_entrar, ficha):
                with self.subTest(url=url, logueado=True):
                    self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(self.url_salir).status_code, 404)
            self.assertTrue(self._logueado())
        self.assertFalse(AjustePlan.objects.exists())

    def test_salir_ignora_next(self):
        for siguiente in (
            reverse("administracion:profesional", args=[self.psicologo.pk]),
            "/agenda/",
            "https://malo.example.com/",
        ):
            with self.subTest(next=siguiente):
                self.client.force_login(self.admin)
                respuesta = self.client.post(f"{self.url_salir}?next={siguiente}", {"next": siguiente})
                self.assertRedirects(respuesta, self.url_entrar, fetch_redirect_response=False)
                self.assertFalse(self._logueado())
        # Anónimo, igual.
        respuesta = self.client.post(self.url_salir, {"next": "/agenda/"})
        self.assertRedirects(respuesta, self.url_entrar, fetch_redirect_response=False)

    def test_pantalla_de_entrar_accesible(self):
        respuesta = self.client.get(self.url_entrar)
        self.assertContains(respuesta, "<h1>Panel de administración</h1>", html=True)
        self.assertContains(respuesta, 'autocomplete="username"')
        self.assertContains(respuesta, 'autocomplete="current-password"')
        respuesta = self._entrar(clave="otra-clave")
        self.assertContains(respuesta, 'role="alert" id="login-error"')
        self.assertContains(respuesta, 'aria-describedby="login-error"', count=2)

    def test_csrf_obligatorio(self):
        cliente = Client(enforce_csrf_checks=True)
        respuesta = cliente.post(self.url_entrar, {"email": ADMIN_EMAIL, "password": CLAVE})
        self.assertEqual(respuesta.status_code, 403)
        self.assertNotIn("_auth_user_id", cliente.session)

    def test_no_admin_logueado_404_en_entrar_y_salir(self):
        for usuario in (self.psicologo, self.paciente):
            with self.subTest(usuario=usuario.username):
                self.client.force_login(usuario)
                self.assertEqual(self.client.get(self.url_entrar).status_code, 404)
                self.assertEqual(self.client.post(self.url_entrar).status_code, 404)
                self.assertEqual(self.client.get(self.url_salir).status_code, 404)
                self.assertEqual(self.client.post(self.url_salir).status_code, 404)
                self.assertTrue(self._logueado())  # no lo desloguea

    def test_admin_logueado_en_entrar_va_a_la_lista(self):
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(self.url_entrar), self.url)

    def test_salir_solo_por_post(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url_salir).status_code, 405)
        self.assertTrue(self._logueado())
        respuesta = self.client.post(self.url_salir)
        self.assertRedirects(respuesta, self.url_entrar)
        self.assertFalse(self._logueado())
        # Anónimo: al login del panel.
        self.assertRedirects(self.client.post(self.url_salir), self.url_entrar)

    def test_salir_con_csrf(self):
        cliente = Client(enforce_csrf_checks=True)
        cliente.force_login(self.admin)
        self.assertEqual(cliente.post(self.url_salir).status_code, 403)
        self.assertIn("_auth_user_id", cliente.session)

    def test_el_panel_cierra_sesion_con_su_ruta(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.url), f'action="{self.url_salir}"')


class FiltroEstadoTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        ahora = self.ahora
        # self.psicologo: gratis.
        self.prueba = self._psicologo(2, first_name="Prueba")
        AjustePlan.objects.create(psicologo=self.prueba, prueba_extendida_hasta=ahora + timedelta(days=9))
        self.pro = self._psicologo(3, first_name="Pagador")
        self._suscripcion(self.pro, autorizada_en=ahora - timedelta(days=60))
        self.pro_manual = self._psicologo(4, first_name="Regalado")
        AjustePlan.objects.create(psicologo=self.pro_manual, pro_regalado_hasta=ahora + timedelta(days=30))
        self.pausado = self._psicologo(5, first_name="Pausado")
        self._suscripcion(self.pausado, Suscripcion.ESTADO_PAUSADA, autorizada_en=ahora - timedelta(days=60))
        self.cancelado = self._psicologo(6, first_name="Cancelado")
        self._suscripcion(
            self.cancelado, Suscripcion.ESTADO_CANCELADA,
            autorizada_en=ahora - timedelta(days=90), cancelada_en=ahora - timedelta(days=3),
        )

    def _pks(self, **parametros):
        respuesta = self.client.get(self.url, parametros)
        self.assertEqual(respuesta.status_code, 200)
        return {p.pk for p, _ in respuesta.context["filas"]}

    def test_cada_estado(self):
        esperados = {
            "gratis": {self.psicologo.pk},
            "prueba": {self.prueba.pk},
            "pro": {self.pro.pk},
            "pro_manual": {self.pro_manual.pk},
            "vencido": {self.pausado.pk},
            "cancelado": {self.cancelado.pk},
        }
        for estado, pks in esperados.items():
            with self.subTest(estado=estado):
                self.assertEqual(self._pks(estado=estado), pks)
        self.assertEqual(len(self._pks()), 6)
        self.assertEqual(len(self._pks(estado="")), 6)

    def test_opciones_del_filtro(self):
        respuesta = self.client.get(self.url, {"estado": "pro_manual"})
        self.assertContains(respuesta, '<option value="pro_manual" selected>Pro manual</option>', html=True)
        for valor, texto in (("", "Todos"), ("vencido", "Vencido/pausado"), ("cancelado", "Cancelado")):
            self.assertContains(respuesta, f'<option value="{valor}">{texto}</option>', html=True)
        self.assertContains(respuesta, "en estado «Pro manual»")

    def test_con_busqueda(self):
        self.assertEqual(self._pks(q="Regalado", estado="pro_manual"), {self.pro_manual.pk})
        self.assertEqual(self._pks(q="Regalado", estado="gratis"), set())
        respuesta = self.client.get(self.url, {"q": "Regalado", "estado": "gratis"})
        self.assertContains(respuesta, "No hay profesionales que coincidan con «Regalado» en estado «Gratis».")

    def test_estado_invalido_se_ignora_y_la_busqueda_sigue(self):
        self.assertEqual(len(self._pks(estado="inexistente")), 6)
        self.assertEqual(self._pks(estado="inexistente", q="Pausado"), {self.pausado.pk})

    def test_paginacion_conserva_q_y_estado(self):
        for numero in range(10, 62):  # 52 gratis más
            self._psicologo(numero)
        respuesta = self.client.get(self.url, {"q": "example", "estado": "gratis"})
        self.assertEqual(len(respuesta.context["filas"]), 50)
        self.assertContains(respuesta, "q=example&amp;estado=gratis&amp;pagina=2")
        respuesta = self.client.get(self.url, {"q": "example", "estado": "gratis", "pagina": 2})
        self.assertEqual(len(respuesta.context["filas"]), 3)  # 53 gratis en total
        self.assertContains(respuesta, "q=example&amp;estado=gratis&amp;pagina=1")

    def test_consultas_con_filtro_no_crecen(self):
        def contar():
            with CaptureQueriesContext(connection) as consultas:
                self.assertEqual(self.client.get(self.url, {"estado": "pro"}).status_code, 200)
            return len(consultas)

        pocas = contar()
        for numero in range(10, 25):
            psicologo = self._psicologo(numero)
            self._suscripcion(psicologo, autorizada_en=self.ahora - timedelta(days=40))
            AjustePlan.objects.create(psicologo=psicologo, comision_porcentaje=Decimal("1"))
            psicologo.pacientes.add(self.paciente)
            self._turno(psicologo, 1, paciente=self.paciente)
        self.assertEqual(contar(), pocas)
        # Sesión + usuario + candidatos + sus suscripciones + conteo + página + suscripciones.
        self.assertLessEqual(pocas, 7)

    def test_candidatos_cargan_solo_lo_necesario(self):
        from administracion import services

        with CaptureQueriesContext(connection) as consultas:
            services._pks_con_estado(Psicologo.objects.all(), "gratis", self.ahora)
        self.assertEqual(len(consultas), 2)
        sql = consultas[0]["sql"]
        for columna in ("first_name", "last_name", "email", "telefono", "matricula", "password"):
            self.assertNotIn(f'"{columna}"', sql)
        # Suscripciones: solo los campos del estado.
        self.assertNotIn('"mp_init_point"', consultas[1]["sql"])
        self.assertNotIn('"mp_preapproval_id"', consultas[1]["sql"])


def _fuera_de_count(sql):
    """``sql`` without its ``(SELECT COUNT(...) ...)`` subqueries."""
    marca = "(SELECT COUNT("
    partes, i = [], 0
    while (j := sql.find(marca, i)) != -1:
        partes.append(sql[i:j])
        nivel, k = 0, j
        while True:
            if sql[k] == "(":
                nivel += 1
            elif sql[k] == ")":
                nivel -= 1
                if nivel == 0:
                    break
            k += 1
        i = k + 1
    partes.append(sql[i:])
    return "".join(partes)


class PrivacidadSQLTests(_PanelMixin, TestCase):
    """Lo que el panel lee de la base: de pacientes y turnos, solo COUNT."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        otro = self._psicologo(2)
        otro.pacientes.add(self.paciente)
        for dia in (1, 2):
            self._turno(self.psicologo, dia, paciente=self.paciente)
        self._turno(otro, 3, paciente=self.paciente)
        suscripcion = self._suscripcion(self.psicologo, autorizada_en=self.ahora)
        EventoSuscripcion.objects.create(
            suscripcion=suscripcion, estado_anterior="pendiente", estado_nuevo="autorizada",
            origen=EventoSuscripcion.ORIGEN_WEBHOOK,
        )
        admin_acciones.fijar_comision(self.psicologo, Decimal("2"), self.admin)
        self.tablas = {
            "paciente": Paciente._meta.db_table,
            "persona": Persona._meta.db_table,
            "psicologo": Psicologo._meta.db_table,
            "turno": Turno._meta.db_table,
            "cartera": Psicologo.pacientes.through._meta.db_table,
        }

    def _revisar(self, url, parametros=None):
        with CaptureQueriesContext(connection) as consultas:
            respuesta = self.client.get(url, parametros or {})
        self.assertEqual(respuesta.status_code, 200)
        for dato in ("Zoraida", "Reservadísima", "zoraida.secreta", "61000001", "1199990000"):
            self.assertNotContains(respuesta, dato)
        t = self.tablas
        usaron_count = False
        for consulta in consultas:
            sql = consulta["sql"]
            fuera = _fuera_de_count(sql)
            usaron_count = usaron_count or fuera != sql
            with self.subTest(sql=sql):
                # La tabla de pacientes no se lee (ni siquiera en un COUNT).
                self.assertNotIn(f'"{t["paciente"]}"', sql)
                # Turnos y cartera (M2M psicólogo-pacientes): solo dentro de COUNT.
                self.assertNotIn(f'"{t["turno"]}"', fuera)
                self.assertNotIn(f'"{t["cartera"]}"', fuera)
                # Filas de personas: solo psicólogos (join con su tabla), los
                # admins del historial o la cuenta de la sesión.
                if f'"{t["persona"]}"' in fuera:
                    self.assertTrue(
                        f'"{t["psicologo"]}"' in fuera
                        or '"planes_accionadmin"' in fuera
                        or f'"{t["persona"]}"."id" = {self.admin.pk}' in fuera,
                        sql,
                    )
        self.assertTrue(usaron_count)  # los conteos sí se calculan
        return respuesta

    def test_lista(self):
        self._revisar(self.url)

    def test_lista_con_filtro_y_busqueda(self):
        self._revisar(self.url, {"estado": "pro"})
        self._revisar(self.url, {"estado": "gratis", "q": "Nombre2"})

    def test_ficha(self):
        respuesta = self._revisar(reverse("administracion:profesional", args=[self.psicologo.pk]))
        self.assertEqual(respuesta.context["psicologo"].cantidad_turnos, 2)


class FichaHistorialTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def _evento(self, suscripcion, detalle, **extra):
        return EventoSuscripcion.objects.create(
            suscripcion=suscripcion, estado_anterior=Suscripcion.ESTADO_PENDIENTE,
            estado_nuevo=Suscripcion.ESTADO_AUTORIZADA, origen=EventoSuscripcion.ORIGEN_WEBHOOK,
            detalle=detalle, **extra,
        )

    def test_suscripciones_y_eventos(self):
        vieja = self._suscripcion(
            self.psicologo, Suscripcion.ESTADO_CANCELADA,
            autorizada_en=self.ahora - timedelta(days=90), cancelada_en=self.ahora - timedelta(days=40),
        )
        nueva = self._suscripcion(
            self.psicologo, autorizada_en=self.ahora - timedelta(days=10),
            proximo_cobro=self.ahora + timedelta(days=20),
        )
        Suscripcion.objects.filter(pk=vieja.pk).update(creada_en=self.ahora - timedelta(days=100))
        for numero in range(55):
            self._evento(vieja if numero < 30 else nueva, f"evento {numero}")
        ajena = self._suscripcion(self._psicologo(2))
        self._evento(ajena, "evento ajeno")

        respuesta = self.client.get(self.url_ficha)
        self.assertEqual([s.pk for s in respuesta.context["suscripciones"]], [nueva.pk, vieja.pk])
        diferidos = respuesta.context["suscripciones"][0].get_deferred_fields()
        self.assertIn("mp_init_point", diferidos)
        self.assertIn("mp_preapproval_id", diferidos)
        eventos = respuesta.context["eventos"]
        self.assertEqual(len(eventos), 50)
        self.assertEqual(eventos[0].detalle, "evento 54")
        self.assertNotIn("evento ajeno", [e.detalle for e in eventos])
        self.assertContains(respuesta, "Historial de suscripción")
        self.assertContains(respuesta, "Eventos del plan")
        self.assertContains(respuesta, "Pendiente → Autorizada")
        self.assertContains(respuesta, "Notificación de Mercado Pago")
        self.assertNotContains(respuesta, "evento ajeno")
        self.assertContains(respuesta, "Tiene una suscripción en Mercado Pago (autorizada)")

    def test_sin_suscripciones(self):
        respuesta = self.client.get(self.url_ficha)
        self.assertEqual(respuesta.context["suscripciones"], [])
        self.assertEqual(respuesta.context["eventos"], [])
        self.assertContains(respuesta, "Nunca se suscribió.")
        self.assertContains(respuesta, "Todavía no hay eventos del plan.")
        self.assertNotContains(respuesta, "Tiene una suscripción en Mercado Pago")

    def test_el_aviso_va_arriba_de_las_acciones(self):
        self._suscripcion(self.psicologo, Suscripcion.ESTADO_PAUSADA, autorizada_en=self.ahora)
        html = self.client.get(self.url_ficha).content.decode()
        aviso = html.index("Tiene una suscripción en Mercado Pago (pausada)")
        self.assertLess(aviso, html.index(reverse("administracion:extender_prueba", args=[self.psicologo.pk])))


@override_settings(**PLANES)
class SinMercadoPagoTests(_PanelMixin, TestCase):
    """Ninguna acción llama a Mercado Pago ni cambia la suscripción."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.suscripcion = self._suscripcion(
            self.psicologo, autorizada_en=self.ahora - timedelta(days=40),
            proximo_cobro=self.ahora + timedelta(days=5), mp_preapproval_id="pre-123",
        )
        AjustePlan.objects.create(
            psicologo=self.psicologo, prueba_extendida_hasta=self.ahora + timedelta(days=5),
            pro_regalado_hasta=self.ahora + timedelta(days=5),
        )

    def test_ninguna_accion_toca_mp(self):
        acciones = (
            ("extender_prueba", {"cantidad": 3, "unidad": "meses"}),
            ("dar_pro", {"meses": 2}),
            ("fijar_comision", {"porcentaje": "4"}),
            ("quitar_comision", {}),
            ("quitar_beneficio", {}),
            ("quitar_pro_manual", {}),
        )
        antes = list(Suscripcion.objects.values())
        eventos = EventoSuscripcion.objects.count()
        nombres = ("_http", "crear_preapproval", "obtener_preapproval", "modificar_monto",
                   "cancelar_preapproval", "obtener_authorized_payment", "token_psiquito")
        parches = [mock.patch.object(mp, nombre, side_effect=AssertionError(nombre)) for nombre in nombres]
        mocks = [parche.start() for parche in parches]
        for parche in parches:
            self.addCleanup(parche.stop)
        for nombre, datos in acciones:
            with self.subTest(accion=nombre):
                url = reverse(f"administracion:{nombre}", args=[self.psicologo.pk])
                respuesta = self.client.post(url, {**datos, "confirmar": "on"})
                mensajes = _mensajes(respuesta)
                self.assertIn(admin_acciones.AVISO_SUSCRIPCION_MP, mensajes, mensajes)
        self.assertEqual(AccionAdmin.objects.count(), len(acciones))
        for falso in mocks:
            falso.assert_not_called()
        self.assertEqual(list(Suscripcion.objects.values()), antes)
        self.assertEqual(EventoSuscripcion.objects.count(), eventos)


@override_settings(**PLANES, PLAN_GRATIS_MAX_PACIENTES=15)
class ProManualPuntaAPuntaTests(_PanelMixin, TestCase):
    """Pro manual con más de 15 pacientes: al vencer conserva todos pero no suma nuevos."""

    def _paciente(self, numero):
        return Paciente.objects.create(
            username=f"pac{numero}", email=f"pac{numero}@example.com",
            first_name="Pac", last_name=f"Nro{numero}",
        )

    def test_vence_y_vuelve_a_gratis_sin_perder_pacientes(self):
        self.client.force_login(self.admin)
        url = reverse("administracion:dar_pro", args=[self.psicologo.pk])
        self.client.post(url, {"meses": 1, "confirmar": "on"})
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        # Con Pro manual entra más allá del límite de Gratis (ya tiene 1).
        for numero in range(17):
            self.assertTrue(puede_agregar_paciente(self.psicologo))
            self.psicologo.pacientes.add(self._paciente(numero))
        self.assertEqual(self.psicologo.pacientes.count(), 18)

        vence = AjustePlan.objects.get(psicologo=self.psicologo).pro_regalado_hasta
        despues = vence + timedelta(minutes=1)
        with mock.patch("django.utils.timezone.now", return_value=despues):
            self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
            self.assertEqual(self.psicologo.pacientes.count(), 18)  # los conserva
            self.assertFalse(puede_agregar_paciente(self.psicologo))
            with self.assertRaises(LimitePacientesAlcanzado):
                exigir_cupo_paciente(self.psicologo)
            # Uno que ya está en su cartera no cuenta como nuevo.
            self.assertTrue(puede_agregar_paciente(self.psicologo, self.paciente))
            estado = estado_admin(Psicologo.objects.get(pk=self.psicologo.pk))
            self.assertEqual(estado.estado, "vencido")
            self.assertEqual(estado.texto_vencido, "Beneficio vencido")
            # Hasta bajar de 15.
            sobrantes = list(self.psicologo.pacientes.order_by("-pk")[:3])
            self.psicologo.pacientes.remove(*sobrantes)
            self.assertEqual(self.psicologo.pacientes.count(), 15)
            self.assertFalse(puede_agregar_paciente(self.psicologo))
            self.psicologo.pacientes.remove(self.psicologo.pacientes.order_by("-pk").first())
            self.assertEqual(self.psicologo.pacientes.count(), 14)
            self.assertTrue(puede_agregar_paciente(self.psicologo))
            exigir_cupo_paciente(self.psicologo)  # no lanza

    def test_crear_pago_usa_la_comision_personalizada(self):
        self.client.force_login(self.admin)
        url = reverse("administracion:fijar_comision", args=[self.psicologo.pk])
        self.client.post(url, {"porcentaje": "50", "confirmar": "on"})
        turno = Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente,
            fecha=timezone.localdate() + timedelta(days=3), hora=time(9),
            duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        pago = crear_pago(turno, Decimal("10000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("5000.00"))


class InterfazTests(_PanelMixin, TestCase):
    """Textos y estructura de la interfaz del panel."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def test_barra_superior_del_panel(self):
        for url in (self.url, self.url_ficha):
            with self.subTest(url=url):
                respuesta = self.client.get(url)
                # Botón "Salir" que manda POST a la salida del panel.
                self.assertContains(
                    respuesta,
                    f'<form method="post" action="{reverse("administracion:salir")}" class="inline-form">',
                )
                self.assertContains(respuesta, '<button type="submit" class="btn btn-secondary">Salir</button>', html=True)
                self.assertNotContains(respuesta, "Cerrar sesión")
                # El logo va a la lista del panel, no a la agenda.
                self.assertContains(respuesta, f'<a href="{self.url}" class="brand">Psiquito</a>', html=True)
                self.assertNotContains(respuesta, f'href="{reverse("turnos:agenda")}"')
                # Sin la navegación del profesional.
                self.assertNotContains(respuesta, "section-nav")

    def test_la_app_no_linkea_al_panel(self):
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(respuesta.status_code, 200)
        self.assertNotContains(respuesta, "/panel-admin/")
        self.assertContains(respuesta, f'href="{reverse("turnos:agenda")}" class="brand"')

    def test_estado_con_icono_y_texto(self):
        respuesta = self.client.get(self.url)
        self.assertContains(
            respuesta,
            '<span class="estado-admin__etiqueta estado-admin--neutro">'
            '<span class="estado-admin__icono" aria-hidden="true">○</span> Gratis</span>',
            html=True,
        )
        AjustePlan.objects.create(psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=5))
        respuesta = self.client.get(self.url)
        self.assertContains(
            respuesta,
            '<span class="estado-admin__etiqueta estado-admin--exito">'
            '<span class="estado-admin__icono" aria-hidden="true">✦</span> Pro manual</span>',
            html=True,
        )

    def test_resumen_y_tabla(self):
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, '<p class="admin-resumen">')
        self.assertNotContains(respuesta, "aria-live")
        self.assertContains(respuesta, "<strong>1 profesional</strong>", html=True)
        self._psicologo(2)
        respuesta = self.client.get(self.url, {"estado": "gratis"})
        self.assertContains(respuesta, "<strong>2 profesionales</strong>", html=True)
        # Roles explícitos: la tabla sigue siendo tabla aunque en el celular
        # sea display:block; sin region con tabindex (en tarjetas no hay scroll).
        self.assertContains(respuesta, '<table class="tabla-admin tabla-admin--apilable" role="table">')
        self.assertContains(respuesta, '<thead role="rowgroup">')
        self.assertContains(respuesta, '<th scope="col" role="columnheader">Nombre</th>', html=True)
        self.assertContains(respuesta, '<th scope="row" role="rowheader" data-label="Nombre">')
        self.assertContains(respuesta, '<td role="cell" data-label="Email"')
        self.assertNotContains(respuesta, 'tabindex="0"')
        self.assertNotContains(respuesta, '<td data-label=')
        self.assertContains(respuesta, "Limpiar filtros")
        for etiqueta in ("Nombre", "Email", "Plan/estado", "Alta", "Turnos", "Pacientes", "Comisión"):
            self.assertContains(respuesta, f'data-label="{etiqueta}"')
        self.assertNotContains(self.client.get(self.url), "Limpiar filtros")

    def test_estado_vacio(self):
        Psicologo.objects.all().delete()
        self.assertContains(self.client.get(self.url), "Todavía no hay profesionales registrados.")

    def test_paginacion_con_aria_current(self):
        for numero in range(2, 53):
            self._psicologo(numero)
        respuesta = self.client.get(self.url, {"q": "example", "estado": "gratis", "pagina": 2})
        self.assertContains(respuesta, '<nav class="paginacion paginacion-admin" aria-label="Páginas de profesionales">')
        self.assertContains(
            respuesta,
            '<a class="paginacion-admin__link" href="?q=example&amp;estado=gratis&amp;pagina=2" aria-current="page">',
        )
        self.assertContains(respuesta, 'aria-current="page"', count=1)
        self.assertContains(respuesta, "q=example&amp;estado=gratis&amp;pagina=1")

    def test_ficha_conserva_los_filtros_de_la_lista(self):
        respuesta = self.client.get(self.url, {"q": "ana", "estado": "gratis"})
        volver = f"{self.url}?q=ana&estado=gratis"
        sufijo = "?" + urlencode({"volver": volver})
        self.assertContains(respuesta, f'href="{self.url_ficha}{escape(sufijo)}"')
        respuesta = self.client.get(self.url_ficha + sufijo)
        self.assertEqual(respuesta.context["volver"], volver)
        self.assertContains(respuesta, f'<a href="{escape(volver)}">', count=1)
        self.assertContains(respuesta, f'name="volver" value="{escape(volver)}"', count=5)
        # Las acciones vuelven a la ficha con los filtros.
        respuesta = self.client.post(
            reverse("administracion:dar_pro", args=[self.psicologo.pk]),
            {"meses": 1, "confirmar": "on", "volver": volver},
        )
        self.assertRedirects(respuesta, self.url_ficha + sufijo)

    def test_volver_solo_acepta_la_lista(self):
        for valor in (
            "https://malo.example.com/panel-admin/?q=ana",
            "//malo.example.com/panel-admin/",
            "/agenda/?q=ana",
            "/panel-admin/1/",
            "javascript:alert(1)",
        ):
            with self.subTest(volver=valor):
                respuesta = self.client.get(self.url_ficha, {"volver": valor})
                self.assertEqual(respuesta.context["volver"], self.url)
                self.assertEqual(respuesta.context["volver_filtros"], "")
        # De la querystring solo quedan q, estado y pagina.
        respuesta = self.client.get(
            self.url_ficha, {"volver": f"{self.url}?q=ana&next=//malo&pagina=2"}
        )
        self.assertEqual(respuesta.context["volver"], f"{self.url}?q=ana&pagina=2")
        respuesta = self.client.post(
            reverse("administracion:dar_pro", args=[self.psicologo.pk]),
            {"meses": 1, "confirmar": "on", "volver": "https://malo.example.com/"},
        )
        self.assertRedirects(respuesta, self.url_ficha)

    def test_aviso_de_mercado_pago(self):
        self._suscripcion(self.psicologo, autorizada_en=self.ahora)
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, '<div class="alert alert--aviso admin-aviso-mp" role="status">')
        self.assertContains(respuesta, "Las acciones de este panel no tocan Mercado Pago.")

    def test_acciones_que_no_aplican_se_explican(self):
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, "No aplica: no tiene un Pro manual vigente.")
        self.assertContains(respuesta, "No aplica: no tiene una prueba extendida vigente.")
        self.assertContains(respuesta, "No aplica: ya tiene la comisión de su plan.")
        self.assertContains(respuesta, "No aplica: ya tiene el límite global.")
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=5),
            prueba_extendida_hasta=self.ahora + timedelta(days=5), comision_porcentaje=Decimal("2"),
            max_altas_pacientes=5,
        )
        respuesta = self.client.get(self.url_ficha)
        self.assertNotContains(respuesta, "No aplica")
        # Las 4 de quitar y la de dar de baja.
        self.assertContains(respuesta, 'class="btn btn-danger"', count=5)
        self.assertContains(respuesta, "Volver a la lista")


    def test_elipsis_de_la_paginacion_oculta_en_el_li(self):
        for numero in range(2, 7):
            self._psicologo(numero)
        with mock.patch("administracion.services.PROFESIONALES_POR_PAGINA", 1):
            respuesta = self.client.get(self.url)
        self.assertContains(
            respuesta,
            '<li aria-hidden="true"><span class="paginacion-admin__elipsis">…</span></li>',
            html=True,
        )
        self.assertNotContains(respuesta, 'class="paginacion-admin__elipsis" aria-hidden')

    def test_ficha_muestra_el_estado_una_sola_vez(self):
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, 'class="estado-admin__etiqueta', count=1)
        self.assertNotContains(respuesta, "<dt>Estado</dt>", html=True)
        self.assertContains(respuesta, "<dt>Hasta</dt>", html=True)
        # Historiales: roles explícitos; el contenedor con scroll es enfocable
        # (no tiene links) y se nombra con el título de su sección.
        self._suscripcion(self.psicologo, autorizada_en=self.ahora)
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, '<td role="cell" data-label="Creada"')
        self.assertContains(
            respuesta,
            '<div class="table-wrap admin-tabla-wrap" role="group"'
            ' aria-labelledby="titulo-suscripciones" tabindex="0">',
        )
        self.assertContains(respuesta, 'tabindex="0"', count=1)
        # Sin form fallido no hay resumen de error.
        self.assertNotContains(respuesta, 'role="alert"')


class ErroresDeAccionTests(_PanelMixin, TestCase):
    """Form de una acción inválido: la ficha con 400, lo tipeado y el error junto al campo."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def _contiene(self, respuesta, texto, **extra):
        self.assertContains(respuesta, texto, status_code=400, **extra)

    def _no_contiene(self, respuesta, texto, **extra):
        self.assertNotContains(respuesta, texto, status_code=400, **extra)

    def _post(self, nombre, datos):
        return self.client.post(reverse(f"administracion:{nombre}", args=[self.psicologo.pk]), datos)

    def test_extender_conserva_lo_tipeado_y_liga_el_error(self):
        respuesta = self._post("extender_prueba", {"cantidad": "7", "unidad": "meses", "confirmar": "on"})
        self.assertEqual(respuesta.status_code, 400)
        self.assertTemplateUsed(respuesta, "administracion/profesional.html")
        self._contiene(
            respuesta,
            '<input type="number" name="cantidad" id="extender-cantidad" value="7" min="1" max="180"'
            ' inputmode="numeric" required aria-describedby="extender-cantidad-ayuda extender-cantidad-error"'
            ' aria-invalid="true">',
            html=True,
        )
        self._contiene(
            respuesta,
            '<div class="field-error" id="extender-cantidad-error" data-para="extender-cantidad">'
            "Los meses tienen que ser entre 1 y 6.</div>",
            html=True,
        )
        self._contiene(respuesta, '<option value="meses" selected>Meses</option>', html=True)
        # La casilla marcada se conserva; sin error en ella.
        self._contiene(respuesta, 'id="extender-confirmar" required checked>')
        self._no_contiene(respuesta, 'id="extender-confirmar-error"')
        # Los otros formularios quedan vacíos y sin errores.
        self._contiene(respuesta, 'class="field-error"', count=1)
        self._contiene(respuesta, 'id="dar-pro-meses" value="" ')
        self.assertFalse(AccionAdmin.objects.exists())
        self.assertFalse(AjustePlan.objects.exists())

    def test_resumen_del_error_con_link_al_primer_campo(self):
        respuesta = self._post("extender_prueba", {"cantidad": "7", "unidad": "meses"})
        self._contiene(
            respuesta,
            '<div class="alert alert--error admin-error-accion" role="alert">'
            '<span class="alert__icono" aria-hidden="true">⚠</span>'
            "<span>No se pudo hacer «Extender la prueba gratis»: "
            '<a href="#extender-cantidad">revisá el campo marcado</a>.</span></div>',
            html=True,
        )
        self._contiene(respuesta, 'role="alert"', count=1)
        self._contiene(respuesta, 'id="accion-extender"')
        self._contiene(respuesta, 'id="extender-cantidad"')
        # Solo falta la casilla: el link va a la casilla.
        respuesta = self._post("quitar_comision", {})
        self._contiene(respuesta, "No se pudo hacer «Quitar la comisión personalizada»")
        self._contiene(respuesta, '<a href="#quitar-comision-confirmar">')
        self._contiene(respuesta, 'id="quitar-comision-confirmar"')

    def test_comision_invalida_conserva_el_texto(self):
        respuesta = self._post("fijar_comision", {"porcentaje": "60,5", "confirmar": "on"})
        self.assertEqual(respuesta.status_code, 400)
        self._contiene(respuesta, 'id="fijar-comision" value="60,5"')
        self._contiene(
            respuesta,
            'aria-describedby="fijar-comision-ayuda fijar-comision-error" aria-invalid="true"',
        )
        self._contiene(respuesta, 'id="fijar-comision-error" data-para="fijar-comision"')
        # Sin mensajes sueltos: el error va solo junto al campo.
        self.assertEqual(_mensajes(respuesta), [])

    def test_sin_confirmar_marca_la_casilla(self):
        respuesta = self._post("dar_pro", {"meses": "3"})
        self.assertEqual(respuesta.status_code, 400)
        self._contiene(respuesta, 'id="dar-pro-meses" value="3"')
        self._contiene(
            respuesta,
            '<input type="checkbox" name="confirmar" id="dar-pro-confirmar" required'
            ' aria-invalid="true" aria-describedby="dar-pro-confirmar-error">',
            html=True,
        )
        self._contiene(
            respuesta,
            '<div class="field-error" id="dar-pro-confirmar-error" data-para="dar-pro-confirmar">'
            "Para seguir, marcá la casilla de confirmación.</div>",
            html=True,
        )

    def test_quitar_sin_confirmar_muestra_el_form_aunque_ya_no_aplique(self):
        respuesta = self._post("quitar_pro_manual", {})
        self.assertEqual(respuesta.status_code, 400)
        self._contiene(respuesta, 'id="quitar-pro-manual-confirmar-error"')

    def test_conserva_los_filtros_de_la_lista(self):
        volver = f"{self.url}?q=ana"
        respuesta = self._post("dar_pro", {"meses": "99", "confirmar": "on", "volver": volver})
        self.assertEqual(respuesta.status_code, 400)
        self.assertEqual(respuesta.context["volver"], volver)
        self._contiene(respuesta, f'name="volver" value="{escape(volver)}"')

    def test_no_admin_sigue_siendo_404(self):
        self.client.force_login(self.psicologo)
        self.assertEqual(self._post("dar_pro", {"meses": "99"}).status_code, 404)


class NombreYAccionesTests(_PanelMixin, TestCase):
    """Profesional sin nombre cargado y columna "Acciones" de la lista."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def _sin_nombre(self, numero=2, first_name="", last_name=""):
        psicologo = self._psicologo(numero, first_name=first_name, last_name=last_name)
        return psicologo, reverse("administracion:profesional", args=[psicologo.pk])

    def test_sin_nombre_en_la_lista_linkea_a_la_ficha(self):
        # Vacío o solo espacios: el link nunca queda sin texto.
        for numero, nombre, apellido in ((2, "", ""), (3, "   ", " ")):
            with self.subTest(nombre=nombre, apellido=apellido):
                _, url_ficha = self._sin_nombre(numero, nombre, apellido)
                respuesta = self.client.get(self.url)
                self.assertContains(
                    respuesta,
                    f'<a href="{url_ficha}" class="tabla-admin__sin-nombre">Sin nombre cargado</a>',
                    html=True,
                )
        # Con nombre: el nombre completo, sin la clase.
        self.assertContains(
            self.client.get(self.url),
            f'<a href="{self.url_ficha}">Ana Horarios</a>',
            html=True,
        )

    def test_sin_nombre_en_la_ficha(self):
        _, url_ficha = self._sin_nombre()
        respuesta = self.client.get(url_ficha)
        self.assertContains(respuesta, "<title>Sin nombre cargado · Administración · Psiquito</title>", html=True)
        self.assertContains(respuesta, "<h1>Sin nombre cargado</h1>", html=True)
        # La casilla de confirmación de cada acción nombra la cuenta.
        self.assertContains(respuesta, "Cuenta: Sin nombre cargado (psico2@example.com).")
        self.assertNotContains(respuesta, "Cuenta:  (")

    def test_columna_acciones(self):
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, '<th scope="col" role="columnheader">Acciones</th>', html=True)
        self.assertContains(
            respuesta,
            f'<td role="cell" class="tabla-admin__acciones">'
            f'<a href="{self.url_ficha}" class="btn btn-secondary btn-sm">Ver y modificar'
            f'<span class="visually-hidden">&nbsp;la cuenta de Ana Horarios</span></a></td>',
            html=True,
        )
        # "Acciones" va después de "Comisión".
        contenido = respuesta.content.decode()
        self.assertLess(contenido.index(">Comisión</th>"), contenido.index(">Acciones</th>"))

    def test_acciones_sin_nombre_usa_el_email(self):
        _, url_ficha = self._sin_nombre()
        respuesta = self.client.get(self.url)
        self.assertContains(
            respuesta,
            f'<a href="{url_ficha}" class="btn btn-secondary btn-sm">Ver y modificar'
            f'<span class="visually-hidden">&nbsp;la cuenta de psico2@example.com</span></a>',
            html=True,
        )

    def test_acciones_conserva_volver(self):
        respuesta = self.client.get(self.url, {"q": "ana", "estado": "gratis"})
        sufijo = "?" + urlencode({"volver": f"{self.url}?q=ana&estado=gratis"})
        # El link del nombre y el botón "Ver y modificar", con el mismo sufijo.
        self.assertContains(respuesta, f'href="{self.url_ficha}{escape(sufijo)}"', count=2)
        self.assertContains(
            respuesta,
            f'<a href="{self.url_ficha}{escape(sufijo)}" class="btn btn-secondary btn-sm">Ver y modificar'
            f'<span class="visually-hidden">&nbsp;la cuenta de Ana Horarios</span></a>',
            html=True,
        )


# ---------------------------------------------------------------------------
# Límite de altas de pacientes: global (configuración) y propio (ficha).
# ---------------------------------------------------------------------------

from planes.models import ConfiguracionAltas  # noqa: E402
from planes.services import limite_altas_de  # noqa: E402
from turnos.models import AltaPaciente  # noqa: E402


class LimiteAltasGlobalTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url_config = reverse("administracion:configuracion")

    def test_permisos(self):
        respuesta = self.client.get(self.url_config)
        self.assertTrue(respuesta["Location"].startswith("/panel-admin/entrar/?next="))
        respuesta = self.client.post(
            self.url_config, {"maximo": 5, "horas": 24, "confirmar": "on"}
        )
        self.assertTrue(respuesta["Location"].startswith("/panel-admin/entrar/?next="))
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self.url_config).status_code, 404)
        self.assertEqual(
            self.client.post(
                self.url_config, {"maximo": 5, "horas": 24, "confirmar": "on"}
            ).status_code,
            404,
        )
        self.assertFalse(ConfiguracionAltas.objects.exists())
        self.assertFalse(AccionAdmin.objects.exists())

    def test_muestra_los_valores_por_defecto(self):
        self.client.force_login(self.admin)
        respuesta = self.client.get(self.url_config)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Hasta 20 pacientes nuevos cada 24 horas")
        self.assertContains(respuesta, 'id="config-altas-maximo" value="20"')
        self.assertContains(respuesta, 'id="config-altas-horas" value="24"')
        # La lista tiene el link.
        self.assertContains(self.client.get(self.url), self.url_config)

    def test_cambia_el_global_y_lo_registra(self):
        self.client.force_login(self.admin)
        respuesta = self.client.post(
            self.url_config, {"maximo": 30, "horas": 48, "confirmar": "on"}, follow=True
        )
        self.assertRedirects(respuesta, self.url_config)
        configuracion = ConfiguracionAltas.objects.get()
        self.assertEqual((configuracion.max_altas, configuracion.horas_ventana), (30, 48))
        accion = AccionAdmin.objects.get()
        self.assertIsNone(accion.psicologo)
        self.assertEqual(accion.admin, self.admin)
        self.assertEqual(accion.accion, AccionAdmin.ACCION_CONFIGURAR_ALTAS)
        self.assertEqual(accion.detalle, "30 altas cada 48 horas (era 20 altas cada 24 horas)")
        self.assertContains(respuesta, "Límite global de altas: 30 altas cada 48 horas.")
        self.assertContains(respuesta, "Cambiar el límite global de altas")  # historial
        limite = limite_altas_de(self.psicologo)
        self.assertEqual((limite.maximo, limite.horas), (30, 48))
        # No aparece en el historial de ningún profesional.
        self.assertEqual(admin_acciones.historial(self.psicologo), [])

    def test_sin_confirmar_o_fuera_de_rango_no_cambia_nada(self):
        self.client.force_login(self.admin)
        casos = (
            {"maximo": 30, "horas": 48},
            {"maximo": 0, "horas": 24, "confirmar": "on"},
            {"maximo": 501, "horas": 24, "confirmar": "on"},
            {"maximo": 20, "horas": 0, "confirmar": "on"},
            {"maximo": 20, "horas": 721, "confirmar": "on"},
            {"maximo": "x", "horas": 24, "confirmar": "on"},
        )
        for datos in casos:
            with self.subTest(datos=datos):
                respuesta = self.client.post(self.url_config, datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertContains(respuesta, "revisá el campo marcado", status_code=400)
        self.assertFalse(ConfiguracionAltas.objects.exists())
        self.assertFalse(AccionAdmin.objects.exists())

    def test_rangos_limite_aceptados(self):
        self.client.force_login(self.admin)
        self.client.post(self.url_config, {"maximo": 500, "horas": 720, "confirmar": "on"})
        self.client.post(self.url_config, {"maximo": 1, "horas": 1, "confirmar": "on"})
        configuracion = ConfiguracionAltas.objects.get()
        self.assertEqual((configuracion.max_altas, configuracion.horas_ventana), (1, 1))
        self.assertEqual(AccionAdmin.objects.count(), 2)

    def test_mismos_valores_no_registra(self):
        self.client.force_login(self.admin)
        respuesta = self.client.post(
            self.url_config, {"maximo": 20, "horas": 24, "confirmar": "on"}, follow=True
        )
        self.assertContains(respuesta, "no se cambió nada")
        self.assertFalse(AccionAdmin.objects.exists())

    def test_servicio_valida_rangos(self):
        for maximo, horas in ((0, 24), (501, 24), (20, 0), (20, 721)):
            with self.subTest(maximo=maximo, horas=horas):
                with self.assertRaises(admin_acciones.AccionNoAplicable):
                    admin_acciones.configurar_limite_altas(maximo, horas, self.admin)
        self.assertFalse(AccionAdmin.objects.exists())


class LimiteAltasPropioTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])
        self.url_fijar = reverse("administracion:fijar_limite_altas", args=[self.psicologo.pk])
        self.url_quitar = reverse(
            "administracion:quitar_limite_altas", args=[self.psicologo.pk]
        )

    def test_ficha_muestra_el_limite_y_las_altas_en_la_ventana(self):
        AltaPaciente.objects.create(psicologo=self.psicologo)
        AltaPaciente.objects.create(
            psicologo=self.psicologo, creada_en=self.ahora - timedelta(hours=30)
        )
        self.client.force_login(self.admin)
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, "Límite de altas de pacientes")
        self.assertContains(respuesta, "Hasta 20 cada 24 horas")
        self.assertContains(respuesta, "El global · 1 en la ventana actual")
        self.assertContains(respuesta, "No aplica: ya tiene el límite global.")

    def test_fija_y_quita_el_limite_propio(self):
        self.client.force_login(self.admin)
        respuesta = self.client.post(self.url_fijar, {"maximo": 5, "confirmar": "on"})
        self.assertRedirects(respuesta, self.url_ficha)
        self.assertEqual(AjustePlan.objects.get().max_altas_pacientes, 5)
        accion = AccionAdmin.objects.get()
        self.assertEqual(accion.psicologo, self.psicologo)
        self.assertEqual(accion.accion, AccionAdmin.ACCION_FIJAR_LIMITE_ALTAS)
        self.assertEqual(accion.detalle, "Máximo propio 5 (era el global)")
        self.assertEqual(limite_altas_de(self.psicologo).maximo, 5)
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, "Hasta 5 cada 24 horas")
        self.assertContains(respuesta, "Propio")

        respuesta = self.client.post(self.url_quitar, {"confirmar": "on"})
        self.assertRedirects(respuesta, self.url_ficha)
        self.assertIsNone(AjustePlan.objects.get().max_altas_pacientes)
        ultima = AccionAdmin.objects.first()
        self.assertEqual(ultima.accion, AccionAdmin.ACCION_QUITAR_LIMITE_ALTAS)
        self.assertEqual(ultima.detalle, "Vuelve al global (era 5)")
        self.assertEqual(limite_altas_de(self.psicologo).maximo, 20)

    def test_quitar_sin_limite_propio_avisa(self):
        self.client.force_login(self.admin)
        respuesta = self.client.post(self.url_quitar, {"confirmar": "on"}, follow=True)
        self.assertContains(respuesta, "No tiene un límite de altas propio")
        self.assertFalse(AccionAdmin.objects.exists())

    def test_invalido_400_sin_cambios(self):
        self.client.force_login(self.admin)
        for datos in ({"maximo": 5}, {"maximo": 0, "confirmar": "on"},
                      {"maximo": 501, "confirmar": "on"}, {"confirmar": "on"}):
            with self.subTest(datos=datos):
                respuesta = self.client.post(self.url_fijar, datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertContains(
                    respuesta, "Fijar un límite de altas propio", status_code=400
                )
        self.assertFalse(AjustePlan.objects.exists())
        self.assertFalse(AccionAdmin.objects.exists())

    def test_no_admin_404(self):
        self.client.force_login(self.psicologo)
        respuesta = self.client.post(self.url_fijar, {"maximo": 500, "confirmar": "on"})
        self.assertEqual(respuesta.status_code, 404)
        self.assertFalse(AjustePlan.objects.exists())
