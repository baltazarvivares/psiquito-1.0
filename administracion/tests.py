from datetime import date, time, timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from planes.models import AjustePlan, Suscripcion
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
            first_name="Ada", last_name="Administradora",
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
