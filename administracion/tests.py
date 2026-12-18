from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from zoneinfo import ZoneInfo

from django.contrib.messages import get_messages
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pagos.services import crear_pago
from planes import admin_acciones
from planes.models import AccionAdmin, AjustePlan, Suscripcion
from planes.services import comision_porcentaje_de, con_datos_de_plan, estado_admin
from turnos.models import Paciente, Persona, Psicologo, Turno

from .decorators import es_admin_panel

ADMIN_EMAIL = "admin.sitio@example.com"


class _PanelMixin:
    def setUp(self):
        ajuste = override_settings(PANEL_ADMIN_EMAIL=ADMIN_EMAIL)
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
        self.assertEqual(self.url, "/administracion/")

    def test_anonimo_va_al_login(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn(reverse("usuarios:login"), respuesta["Location"])
        self.assertIn("next=/administracion/", respuesta["Location"])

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
        with self.settings(PANEL_ADMIN_EMAIL="  Admin.Sitio@EXAMPLE.com "):
            self.assertEqual(self.client.get(self.url).status_code, 200)
        # El email de la cuenta también se compara sin mayúsculas.
        Persona.objects.filter(pk=self.admin.pk).update(email="ADMIN.sitio@example.com")
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_setting_vacio_deshabilita_el_panel(self):
        self.client.force_login(self.admin)
        with self.settings(PANEL_ADMIN_EMAIL=""):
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
        with self.settings(PANEL_ADMIN_EMAIL="otra.persona@example.com"):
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
            regalado.pk: "pro",
            cancelado.pk: "vencido",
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
        for etiqueta in ("Gratis", "Prueba", "Pro", "Vencido"):
            self.assertContains(respuesta, etiqueta)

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


def _fecha(valor):
    return f"{timezone.localtime(valor):%d/%m/%Y}"


class FichaTests(_PanelMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url_ficha = reverse("administracion:profesional", args=[self.psicologo.pk])

    def test_url_y_404(self):
        self.assertEqual(self.url_ficha, f"/administracion/{self.psicologo.pk}/")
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
        self.assertContains(respuesta, "csrfmiddlewaretoken", count=5)

    def test_formularios_de_quitar_solo_si_aplican(self):
        respuesta = self.client.get(self.url_ficha)
        self.assertNotContains(respuesta, reverse("administracion:quitar_beneficio", args=[self.psicologo.pk]))
        self.assertNotContains(respuesta, reverse("administracion:quitar_comision", args=[self.psicologo.pk]))
        AjustePlan.objects.create(
            psicologo=self.psicologo, pro_regalado_hasta=self.ahora + timedelta(days=5),
            comision_porcentaje=Decimal("2"),
        )
        respuesta = self.client.get(self.url_ficha)
        self.assertContains(respuesta, reverse("administracion:quitar_beneficio", args=[self.psicologo.pk]))
        self.assertContains(respuesta, reverse("administracion:quitar_comision", args=[self.psicologo.pk]))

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
        self.assertEqual(estados[self.psicologo.pk].texto_vencido, "Pro cancelado")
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

    def _post(self, nombre, datos=None, psicologo=None):
        url = reverse(f"administracion:{nombre}", args=[(psicologo or self.psicologo).pk])
        return self.client.post(url, datos or {})

    def _ajuste(self):
        return AjustePlan.objects.get(psicologo=self.psicologo)

    # -- acceso --

    def test_no_admin_404_y_get_405(self):
        acciones = ("extender_prueba", "dar_pro", "quitar_beneficio", "fijar_comision", "quitar_comision")
        self.client.force_login(self.psicologo)
        for nombre in acciones:
            with self.subTest(nombre=nombre):
                self.assertEqual(self._post(nombre, {"dias": 5, "meses": 1}).status_code, 404)
        self.assertFalse(AjustePlan.objects.exists())
        self.client.force_login(self.admin)
        for nombre in acciones:
            with self.subTest(nombre=nombre):
                url = reverse(f"administracion:{nombre}", args=[self.psicologo.pk])
                self.assertEqual(self.client.get(url).status_code, 405)
        # Un pk que no es psicólogo.
        respuesta = self._post("dar_pro", {"meses": 1}, psicologo=self.paciente)
        self.assertEqual(respuesta.status_code, 404)

    def test_csrf_obligatorio(self):
        cliente = Client(enforce_csrf_checks=True)
        cliente.force_login(self.admin)
        url = reverse("administracion:dar_pro", args=[self.psicologo.pk])
        self.assertEqual(cliente.post(url, {"meses": 1}).status_code, 403)
        self.assertFalse(AjustePlan.objects.exists())

    # -- extender la prueba --

    def test_extender_prueba_desde_ahora(self):
        respuesta = self._post("extender_prueba", {"dias": 30})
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
        self._post("extender_prueba", {"dias": 5})
        self.assertEqual(self._ajuste().prueba_extendida_hasta, actual + timedelta(days=5))

    def test_extender_prueba_vencida_cuenta_desde_ahora(self):
        AjustePlan.objects.create(
            psicologo=self.psicologo, prueba_extendida_hasta=self.ahora - timedelta(days=10)
        )
        self._post("extender_prueba", {"dias": 5})
        self.assertAlmostEqual(
            self._ajuste().prueba_extendida_hasta, self.ahora + timedelta(days=5),
            delta=timedelta(minutes=1),
        )

    def test_extender_prueba_desde_el_fin_de_la_prueba_de_mp_sin_tocar_mp(self):
        fin_mp = self.ahora + timedelta(days=20)
        suscripcion = self._suscripcion(
            self.psicologo, con_prueba_gratis=True, autorizada_en=self.ahora, proximo_cobro=fin_mp,
        )
        respuesta = self._post("extender_prueba", {"dias": 10})
        self.assertEqual(self._ajuste().prueba_extendida_hasta, fin_mp + timedelta(days=10))
        mensajes = _mensajes(respuesta)
        self.assertIn(admin_acciones.AVISO_SUSCRIPCION_MP, mensajes)
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.proximo_cobro, fin_mp)
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_extender_prueba_limites(self):
        for dias in ("0", "181", "abc", ""):
            with self.subTest(dias=dias):
                respuesta = self._post("extender_prueba", {"dias": dias})
                self.assertRedirects(respuesta, self.url_ficha)
                self.assertTrue(_mensajes(respuesta))
        self.assertFalse(AjustePlan.objects.exists())
        self.assertFalse(AccionAdmin.objects.exists())
        self._post("extender_prueba", {"dias": "180"})
        self.assertEqual(AccionAdmin.objects.count(), 1)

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
        self.assertFalse(AccionAdmin.objects.exists())

    # -- quitar beneficio --

    def test_quitar_beneficio(self):
        AjustePlan.objects.create(
            psicologo=self.psicologo,
            prueba_extendida_hasta=self.ahora + timedelta(days=10),
            pro_regalado_hasta=self.ahora + timedelta(days=50),
        )
        sin_confirmar = self._post("quitar_beneficio", {"beneficio": "pro"})
        self.assertIn("marcá la casilla", " ".join(_mensajes(sin_confirmar)))
        self.assertFalse(AccionAdmin.objects.exists())

        self._post("quitar_beneficio", {"beneficio": "pro", "confirmar": "on"})
        ajuste = self._ajuste()
        self.assertLessEqual(ajuste.pro_regalado_hasta, timezone.now())
        self.assertGreater(ajuste.prueba_extendida_hasta, timezone.now())
        self.assertIn("Pro sin cargo", AccionAdmin.objects.get().detalle)

        self._post("quitar_beneficio", {"beneficio": "todos", "confirmar": "on"})
        ajuste = self._ajuste()
        self.assertLessEqual(ajuste.prueba_extendida_hasta, timezone.now())
        self.assertEqual(AccionAdmin.objects.count(), 2)
        # Queda como beneficio vencido.
        respuesta = self.client.get(self.url)
        estado = dict((p.pk, e) for p, e in respuesta.context["filas"])[self.psicologo.pk]
        self.assertEqual(estado.estado, "vencido")
        self.assertEqual(estado.texto_vencido, "Beneficio vencido")

    def test_quitar_beneficio_sin_vigente_no_hace_nada(self):
        respuesta = self._post("quitar_beneficio", {"beneficio": "todos", "confirmar": "on"})
        self.assertIn("No tiene ese beneficio vigente", " ".join(_mensajes(respuesta)))
        self.assertFalse(AjustePlan.objects.exists())
        vencido = self.ahora - timedelta(days=3)
        AjustePlan.objects.create(psicologo=self.psicologo, pro_regalado_hasta=vencido)
        self._post("quitar_beneficio", {"beneficio": "pro", "confirmar": "on"})
        self.assertEqual(self._ajuste().pro_regalado_hasta, vencido)
        self.assertFalse(AccionAdmin.objects.exists())

    # -- comisión --

    def test_fijar_comision_con_coma(self):
        respuesta = self._post("fijar_comision", {"porcentaje": " 1,5 "})
        self.assertRedirects(respuesta, self.url_ficha)
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("1.50"))
        self.assertEqual(AccionAdmin.objects.get().detalle, "Comisión 1,50%")
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("1.50"))
        for valor in ("0", "100", "2.25"):
            self._post("fijar_comision", {"porcentaje": valor})
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("2.25"))

    def test_fijar_comision_invalida(self):
        for valor in ("-1", "100,01", "1,505", "abc", "", "NaN", "1.000,5", "Infinity"):
            with self.subTest(valor=valor):
                respuesta = self._post("fijar_comision", {"porcentaje": valor})
                self.assertRedirects(respuesta, self.url_ficha)
                self.assertTrue(_mensajes(respuesta))
        self.assertFalse(AccionAdmin.objects.exists())

    def test_quitar_comision(self):
        respuesta = self._post("quitar_comision", {"confirmar": "on"})
        self.assertIn("No tiene una comisión personalizada", " ".join(_mensajes(respuesta)))
        self.assertFalse(AccionAdmin.objects.exists())
        self._post("fijar_comision", {"porcentaje": "7"})
        self._post("quitar_comision", {})  # sin confirmar
        self.assertEqual(self._ajuste().comision_porcentaje, Decimal("7.00"))
        self._post("quitar_comision", {"confirmar": "on"})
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
        self._post("quitar_comision", {"confirmar": "on"})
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
        with self.settings(PANEL_ADMIN_EMAIL=""):
            with self.assertRaisesMessage(CommandError, "PANEL_ADMIN_EMAIL está vacío"):
                self._correr()

    def test_sin_cuenta(self):
        with self.settings(PANEL_ADMIN_EMAIL="nadie@example.com"):
            with self.assertRaisesMessage(CommandError, "No hay ninguna cuenta"):
                self._correr()

    def test_habilita_sin_tocar_superuser_ni_clave_e_idempotente(self):
        clave = self.cuenta.password
        with self.settings(PANEL_ADMIN_EMAIL="  Admin.Sitio@EXAMPLE.com "):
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
        with self.settings(PANEL_ADMIN_EMAIL=ADMIN_EMAIL):
            _, errores = self._correr()
        self.assertIn("inactiva", errores)
