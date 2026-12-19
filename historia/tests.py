"""Tests de las notas clínicas: cifrado, permisos, plazo de edición, bajas y descargas."""

import io
import json
import zipfile
from datetime import date, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib import admin
from django.contrib.messages import get_messages
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.db.models import ProtectedError
from django.test.utils import CaptureQueriesContext
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from planes.models import AccionAdmin, Suscripcion
from planes.services import pacientes_que_cuentan
from turnos.models import FichaPaciente, Paciente, Persona, Psicologo, Turno
from turnos.services import quitar_paciente
from usuarios import bajas
from usuarios.exportacion import datos_de
from usuarios.models import AceptacionLegal, BajaCuenta

from . import cifrado, services
from .config import validar_claves_notas
from .forms import AgregadoNotaForm, NotaClinicaForm
from .models import (
    MAX_TEXTO_NOTA,
    TEXTO_ILEGIBLE,
    AgregadoNota,
    DescargaNotas,
    NotaClinica,
)
from .services import HistoriaNoEncontrada, NotaNoPermitida

CLAVE = "ClaveSegura123!"
CLAVE_NOTAS = Fernet.generate_key().decode()
CLAVE_NOTAS_NUEVA = Fernet.generate_key().decode()
CON_CLAVE = override_settings(NOTAS_FERNET_KEYS=[CLAVE_NOTAS], NOTAS_EDICION_HORAS=24)
TEXTO = "El paciente refiere ansiedad SECRETO-CLINICO-123 al hablar del trabajo."


def _psicologo(numero=1, **extra):
    return Psicologo.objects.create_user(
        username=f"psico{numero}",
        email=f"psico{numero}@example.com",
        first_name="Ana",
        last_name=f"Profesional{numero}",
        password=CLAVE,
        dni=f"6200000{numero}",
        genero="femenino",
        telefono="1122334455",
        matricula=f"MN-80{numero}",
        **extra,
    )


def _paciente(numero=1, **extra):
    return Paciente.objects.create_user(
        username=f"paciente{numero}",
        email=f"paciente{numero}@example.com",
        first_name="Marta",
        last_name=f"Paciente{numero}",
        password=CLAVE,
        dni=f"6300000{numero}",
        genero="femenino",
        telefono="1133445566",
        fechaNacimiento=date(1990, 1, 2),
        **extra,
    )


def _turno(psicologo, paciente, dias, estado=Turno.ESTADO_REALIZADO, hora=time(10)):
    return Turno.objects.create(
        psicologo=psicologo,
        paciente=paciente,
        fecha=timezone.localdate() + timedelta(days=dias),
        hora=hora,
        duracion_minutos=60,
        modalidad=Turno.MODALIDAD_VIRTUAL,
        estado=estado,
        precio=Decimal("10000.00"),
    )


def _nota(psicologo, paciente, texto=TEXTO, horas_atras=0, fecha_sesion=None, turno=None):
    """A note written ``horas_atras`` hours ago (simulated time)."""
    ficha, _ = FichaPaciente.objects.get_or_create(psicologo=psicologo, paciente=paciente)
    creada = timezone.now() - timedelta(hours=horas_atras)
    nota = NotaClinica(
        ficha=ficha,
        turno=turno,
        fecha_sesion=fecha_sesion or timezone.localtime(creada).date(),
        creada_en=creada,
    )
    nota.guardar_texto(texto)
    nota.save()
    return nota


def _mensajes(response):
    return [str(m) for m in get_messages(response.wsgi_request)]


class _Base(TestCase):
    def setUp(self):
        self.psicologo = _psicologo()
        self.paciente = _paciente()
        self.psicologo.pacientes.add(self.paciente)
        self.client.force_login(self.psicologo)

    def _url(self, nombre, *args):
        return reverse(f"historia:{nombre}", args=args)


# --- Configuración y cifrado ---


class ConfigNotasTests(TestCase):
    def test_sin_clave_en_produccion_no_arranca_y_dice_como_generarla(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_claves_notas("", exigir=True)
        self.assertIn("NOTAS_CLAVE", str(ctx.exception))
        self.assertIn("Fernet.generate_key", str(ctx.exception))

    def test_sin_clave_en_desarrollo_queda_vacia(self):
        self.assertEqual(validar_claves_notas("", exigir=False), [])

    def test_clave_invalida_no_muestra_el_valor(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_claves_notas(f"{CLAVE_NOTAS},no-es-una-clave-secreta", exigir=True)
        self.assertIn("NOTAS_CLAVE", str(ctx.exception))
        self.assertIn("número 2", str(ctx.exception))
        self.assertNotIn("no-es-una-clave-secreta", str(ctx.exception))

    def test_varias_claves_la_primera_es_la_primaria(self):
        self.assertEqual(
            validar_claves_notas(f" {CLAVE_NOTAS_NUEVA} , {CLAVE_NOTAS} ", exigir=True),
            [CLAVE_NOTAS_NUEVA, CLAVE_NOTAS],
        )

    def test_no_puede_repetir_una_clave_de_mercado_pago(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_claves_notas(CLAVE_NOTAS, exigir=True, claves_mp=[CLAVE_NOTAS])
        self.assertIn("MP_TOKENS_CLAVE", str(ctx.exception))
        self.assertNotIn(CLAVE_NOTAS, str(ctx.exception))

    @override_settings(NOTAS_FERNET_KEYS=[])
    def test_sin_clave_cifrar_falla_claro(self):
        self.assertFalse(cifrado.configurado())
        with self.assertRaises(ImproperlyConfigured) as ctx:
            cifrado.cifrar("hola")
        self.assertIn("NOTAS_CLAVE", str(ctx.exception))


@CON_CLAVE
class CifradoTests(_Base):
    def test_el_texto_no_queda_en_claro_en_la_base(self):
        nota = services.crear_nota(self.psicologo, self.paciente, timezone.localdate(), TEXTO)
        agregado = AgregadoNota(nota=nota)
        agregado.guardar_texto("Agregado SECRETO-AGREGADO-456")
        agregado.save()

        with connection.cursor() as cursor:
            cursor.execute("SELECT texto_cifrado FROM historia_notaclinica WHERE id = %s", [nota.pk])
            crudo_nota = cursor.fetchone()[0]
            cursor.execute("SELECT texto_cifrado FROM historia_agregadonota WHERE id = %s", [agregado.pk])
            crudo_agregado = cursor.fetchone()[0]
        self.assertNotIn("SECRETO-CLINICO-123", crudo_nota)
        self.assertNotIn("ansiedad", crudo_nota)
        self.assertNotIn("SECRETO-AGREGADO-456", crudo_agregado)
        self.assertEqual(NotaClinica.objects.get(pk=nota.pk).texto, TEXTO)
        self.assertEqual(AgregadoNota.objects.get(pk=agregado.pk).texto, "Agregado SECRETO-AGREGADO-456")

    def test_rotacion_de_clave(self):
        nota = _nota(self.psicologo, self.paciente)
        with override_settings(NOTAS_FERNET_KEYS=[CLAVE_NOTAS_NUEVA, CLAVE_NOTAS]):
            self.assertEqual(NotaClinica.objects.get(pk=nota.pk).texto, TEXTO)
            self.assertEqual(services.revisar_cifrado().pendientes, [("nota", nota.pk)])

            salida = StringIO()
            call_command("recifrar_notas_clinicas", stdout=salida)
            self.assertIn("Re-cifradas: 1", salida.getvalue())
            self.assertNotIn(TEXTO, salida.getvalue())
            self.assertEqual(services.revisar_cifrado().pendientes, [])
        # Ya se puede sacar la clave vieja.
        with override_settings(NOTAS_FERNET_KEYS=[CLAVE_NOTAS_NUEVA]):
            self.assertEqual(NotaClinica.objects.get(pk=nota.pk).texto, TEXTO)

    def test_texto_ilegible_no_rompe_la_pagina_y_no_se_loguea(self):
        nota = _nota(self.psicologo, self.paciente)
        with override_settings(NOTAS_FERNET_KEYS=[CLAVE_NOTAS_NUEVA]):
            with self.assertLogs("historia.models", level="ERROR") as logs:
                response = self.client.get(self._url("paciente", self.paciente.pk))

        self.assertContains(response, TEXTO_ILEGIBLE)
        self.assertNotContains(response, "SECRETO-CLINICO-123")
        self.assertIn(str(nota.pk), " ".join(logs.output))
        self.assertNotIn("SECRETO-CLINICO-123", " ".join(logs.output))
        self.assertNotIn(nota.texto_cifrado, " ".join(logs.output))

    def test_recifrar_informa_ilegibles_sin_contenido(self):
        nota = _nota(self.psicologo, self.paciente)
        with override_settings(NOTAS_FERNET_KEYS=[CLAVE_NOTAS_NUEVA]):
            salida, errores = StringIO(), StringIO()
            with self.assertRaises(Exception):
                call_command("recifrar_notas_clinicas", "--dry-run", stdout=salida, stderr=errores)
        self.assertIn(f"nota {nota.pk}", errores.getvalue())
        self.assertNotIn("SECRETO", errores.getvalue() + salida.getvalue())

    @override_settings(NOTAS_FERNET_KEYS=[])
    def test_sin_clave_las_pantallas_avisan(self):
        response = self.client.get(self._url("paciente", self.paciente.pk))
        self.assertContains(response, "falta configurar NOTAS_CLAVE")
        self.assertNotContains(response, 'name="texto"')

        response = self.client.post(
            self._url("paciente", self.paciente.pk),
            {"fecha_sesion": timezone.localdate().isoformat(), "texto": TEXTO},
        )
        self.assertFalse(NotaClinica.objects.exists())
        self.assertContains(self.client.get(self._url("indice")), "falta configurar NOTAS_CLAVE")


# --- Permisos ---


@CON_CLAVE
class PermisosTests(_Base):
    def setUp(self):
        super().setUp()
        self.nota = _nota(self.psicologo, self.paciente)
        self.otro = _psicologo(2)

    def test_anonimo_va_al_login(self):
        self.client.logout()
        for url in (self._url("indice"), self._url("paciente", self.paciente.pk)):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("usuarios:login"), response.url)

    def test_el_paciente_no_accede(self):
        self.client.force_login(self.paciente)
        for url in (self._url("indice"), self._url("paciente", self.paciente.pk)):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)
            self.assertNotContains(response, "SECRETO-CLINICO-123", status_code=403)
        response = self.client.post(self._url("descargar_paciente", self.paciente.pk))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(DescargaNotas.objects.exists())

    def test_el_paciente_no_ve_las_notas_en_mis_turnos(self):
        self.client.force_login(self.paciente)
        response = self.client.get(reverse("turnos:agenda"))
        self.assertNotContains(response, "SECRETO-CLINICO-123")
        self.assertNotContains(response, "Notas clínicas")

    def test_otro_profesional_recibe_404_en_todo(self):
        self.client.force_login(self.otro)
        self.assertEqual(self.client.get(self._url("paciente", self.paciente.pk)).status_code, 404)
        for nombre in ("editar_nota", "borrar_nota", "agregar_agregado"):
            response = self.client.post(
                self._url(nombre, self.nota.pk),
                {"fecha_sesion": timezone.localdate().isoformat(), "texto": "pisado"},
            )
            self.assertEqual(response.status_code, 404, nombre)
        response = self.client.post(self._url("descargar_paciente", self.paciente.pk))
        self.assertEqual(response.status_code, 404)
        self.assertFalse(DescargaNotas.objects.exists())
        self.assertNotContains(self.client.get(self._url("indice")), "Paciente1")
        self.assertEqual(NotaClinica.objects.get().texto, TEXTO)

    def test_paciente_inexistente_o_ajeno_da_404(self):
        ajeno = _paciente(2)
        self.assertEqual(self.client.get(self._url("paciente", ajeno.pk)).status_code, 404)
        self.assertEqual(self.client.get(self._url("paciente", 999999)).status_code, 404)

    def test_cambios_solo_por_post(self):
        for nombre in ("editar_nota", "borrar_nota", "agregar_agregado"):
            self.assertEqual(self.client.get(self._url(nombre, self.nota.pk)).status_code, 405)
        self.assertEqual(
            self.client.get(self._url("descargar_paciente", self.paciente.pk)).status_code, 405
        )
        self.assertEqual(self.client.get(self._url("descargar_todas")).status_code, 405)

    def test_no_estan_en_el_admin_de_django(self):
        for modelo in (NotaClinica, AgregadoNota, DescargaNotas):
            self.assertNotIn(modelo, admin.site._registry)

    def test_str_nunca_lleva_el_texto(self):
        self.assertNotIn("SECRETO", str(self.nota))


# --- Alta de notas ---


@CON_CLAVE
class CrearNotaTests(_Base):
    def _post(self, **datos):
        datos = {"fecha_sesion": timezone.localdate().isoformat(), "texto": TEXTO, **datos}
        return self.client.post(self._url("paciente", self.paciente.pk), datos)

    def test_caso_feliz_crea_la_ficha_y_se_ve_solo_en_su_pagina(self):
        self.assertFalse(FichaPaciente.objects.exists())
        turno = _turno(self.psicologo, self.paciente, -1)

        response = self._post(turno=turno.pk)

        nota = NotaClinica.objects.get()
        self.assertRedirects(response, self._url("paciente", self.paciente.pk) + f"#nota-{nota.pk}")
        self.assertEqual(nota.texto, TEXTO)
        self.assertEqual(nota.turno, turno)
        self.assertEqual(nota.ficha.psicologo_id, self.psicologo.pk)
        response = self.client.get(self._url("paciente", self.paciente.pk))
        self.assertContains(response, "SECRETO-CLINICO-123")
        self.assertContains(response, "Editable hasta el")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertContains(self.client.get(reverse("turnos:pacientes")), "Notas clínicas")

    def test_turno_de_otro_paciente_rechazado(self):
        otro = _paciente(2)
        self.psicologo.pacientes.add(otro)
        turno_ajeno = _turno(self.psicologo, otro, -1)

        response = self._post(turno=turno_ajeno.pk)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(NotaClinica.objects.exists())
        # El servicio también lo rechaza (no solo el formulario).
        with self.assertRaisesMessage(NotaNoPermitida, services.MENSAJE_TURNO_AJENO):
            services.crear_nota(
                self.psicologo, self.paciente, timezone.localdate(), TEXTO, turno=turno_ajeno
            )

    def test_turno_de_otro_profesional_rechazado(self):
        otro = _psicologo(2)
        otro.pacientes.add(self.paciente)
        turno = _turno(otro, self.paciente, -1)
        with self.assertRaises(NotaNoPermitida):
            services.crear_nota(self.psicologo, self.paciente, timezone.localdate(), TEXTO, turno=turno)

    def test_fecha_futura_texto_vacio_o_largo(self):
        manana = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(self._post(fecha_sesion=manana).status_code, 400)
        self.assertEqual(self._post(texto="   ").status_code, 400)
        self.assertEqual(self._post(texto="x" * (MAX_TEXTO_NOTA + 1)).status_code, 400)
        self.assertFalse(NotaClinica.objects.exists())
        with self.assertRaisesMessage(NotaNoPermitida, services.MENSAJE_FECHA_FUTURA):
            services.crear_nota(
                self.psicologo, self.paciente, timezone.localdate() + timedelta(days=1), TEXTO
            )
        with self.assertRaises(NotaNoPermitida):
            services.crear_nota(
                self.psicologo, self.paciente, timezone.localdate(), "x" * (MAX_TEXTO_NOTA + 1)
            )

    def test_paciente_que_no_es_suyo_404(self):
        ajeno = _paciente(2)
        response = self.client.post(
            self._url("paciente", ajeno.pk),
            {"fecha_sesion": timezone.localdate().isoformat(), "texto": TEXTO},
        )
        self.assertEqual(response.status_code, 404)
        with self.assertRaises(HistoriaNoEncontrada):
            services.crear_nota(self.psicologo, ajeno, timezone.localdate(), TEXTO)
        self.assertFalse(NotaClinica.objects.exists())

    def test_todos_los_planes_tienen_notas(self):
        # Plan Gratis por defecto (sin suscripción): igual puede escribir.
        self.assertEqual(self._post().status_code, 302)


# --- Plazo de edición ---


@CON_CLAVE
class PlazoEdicionTests(_Base):
    def _editar(self, nota, texto="Corregido"):
        return self.client.post(
            self._url("editar_nota", nota.pk),
            {"fecha_sesion": nota.fecha_sesion.isoformat(), "texto": texto},
        )

    def test_editar_dentro_del_plazo(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=23)

        response = self._editar(nota)

        self.assertRedirects(response, self._url("paciente", self.paciente.pk) + f"#nota-{nota.pk}")
        nota.refresh_from_db()
        self.assertEqual(nota.texto, "Corregido")
        self.assertIsNotNone(nota.editada_en)

    def test_editar_no_reinicia_el_plazo(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=23)
        creada = nota.creada_en
        self._editar(nota)
        nota.refresh_from_db()
        self.assertEqual(nota.creada_en, creada)
        self.assertFalse(nota.es_editable(timezone.now() + timedelta(hours=2)))

    def test_pasado_el_plazo_no_se_edita_y_el_texto_no_se_pierde(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=25)

        response = self._editar(nota, texto="Corrección tardía")

        self.assertEqual(response.status_code, 400)
        nota.refresh_from_db()
        self.assertEqual(nota.texto, TEXTO)
        self.assertIsNone(nota.editada_en)
        # Se le ofrece como agregado, con lo que escribió.
        self.assertContains(response, "Corrección tardía", status_code=400)
        self.assertContains(response, reverse("historia:agregar_agregado", args=[nota.pk]), status_code=400)

    def test_el_plazo_se_valida_en_el_servicio_con_tiempo_simulado(self):
        nota = _nota(self.psicologo, self.paciente)
        despues = timezone.now() + timedelta(hours=24, seconds=1)
        with self.assertRaises(NotaNoPermitida):
            services.editar_nota(self.psicologo, nota, nota.fecha_sesion, "x", ahora=despues)
        with self.assertRaises(NotaNoPermitida):
            services.borrar_nota(self.psicologo, nota, ahora=despues)
        antes = timezone.now() + timedelta(hours=23)
        services.editar_nota(self.psicologo, nota, nota.fecha_sesion, "ok", ahora=antes)
        services.borrar_nota(self.psicologo, nota, ahora=antes)
        self.assertFalse(NotaClinica.objects.exists())

    @override_settings(NOTAS_EDICION_HORAS=2)
    def test_el_plazo_sale_de_settings(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=3)
        self.assertFalse(nota.es_editable())
        self.assertEqual(self._editar(nota).status_code, 400)

    def test_borrar_dentro_y_fuera_del_plazo(self):
        fresca = _nota(self.psicologo, self.paciente, horas_atras=1)
        fija = _nota(self.psicologo, self.paciente, horas_atras=30, fecha_sesion=date(2026, 1, 5))

        response = self.client.post(self._url("borrar_nota", fresca.pk))
        self.assertRedirects(response, self._url("paciente", self.paciente.pk))
        self.assertFalse(NotaClinica.objects.filter(pk=fresca.pk).exists())

        response = self.client.post(self._url("borrar_nota", fija.pk))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(NotaClinica.objects.filter(pk=fija.pk).exists())
        self.assertIn("ya no se puede", " ".join(_mensajes(response)))

    def test_la_pagina_muestra_editar_solo_en_las_editables(self):
        fresca = _nota(self.psicologo, self.paciente, horas_atras=1)
        fija = _nota(self.psicologo, self.paciente, horas_atras=30)
        response = self.client.get(self._url("paciente", self.paciente.pk))
        self.assertContains(response, reverse("historia:editar_nota", args=[fresca.pk]))
        self.assertContains(response, reverse("historia:borrar_nota", args=[fresca.pk]))
        self.assertNotContains(response, reverse("historia:editar_nota", args=[fija.pk]))
        self.assertNotContains(response, reverse("historia:borrar_nota", args=[fija.pk]))
        self.assertContains(response, reverse("historia:agregar_agregado", args=[fija.pk]))
        self.assertNotContains(response, reverse("historia:agregar_agregado", args=[fresca.pk]))


@CON_CLAVE
class AgregadosTests(_Base):
    def test_agregado_en_una_nota_fija(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=48)

        response = self.client.post(
            self._url("agregar_agregado", nota.pk), {"texto": "Agregado posterior"}
        )

        self.assertRedirects(response, self._url("paciente", self.paciente.pk) + f"#nota-{nota.pk}")
        agregado = AgregadoNota.objects.get()
        self.assertEqual(agregado.texto, "Agregado posterior")
        self.assertContains(self.client.get(self._url("paciente", self.paciente.pk)), "Agregado posterior")

    def test_una_nota_editable_no_admite_agregados(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=1)
        with self.assertRaisesMessage(NotaNoPermitida, services.MENSAJE_AGREGADO_EDITABLE):
            services.agregar_agregado(self.psicologo, nota, "x")
        self.client.post(self._url("agregar_agregado", nota.pk), {"texto": "x"})
        self.assertFalse(AgregadoNota.objects.exists())

    def test_agregado_vacio(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=48)
        response = self.client.post(self._url("agregar_agregado", nota.pk), {"texto": " "})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(AgregadoNota.objects.exists())

    def test_los_agregados_no_tienen_edicion_ni_borrado(self):
        rutas = {p.name for p in __import__("historia.urls", fromlist=["urlpatterns"]).urlpatterns}
        self.assertNotIn("editar_agregado", rutas)
        self.assertNotIn("borrar_agregado", rutas)


# --- Baja del paciente ---


@CON_CLAVE
class BajaPacienteConNotasTests(_Base):
    def setUp(self):
        super().setUp()
        self.nota = _nota(self.psicologo, self.paciente, horas_atras=48)
        AgregadoNota.objects.create(nota=self.nota, texto_cifrado=cifrado.cifrar("agregado"))
        # Otro profesional sin notas: su ficha se borra como siempre.
        self.otro = _psicologo(2)
        self.otro.pacientes.add(self.paciente)
        FichaPaciente.objects.create(psicologo=self.otro, paciente=self.paciente)

    def _baja(self):
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(Persona.objects.get(pk=self.paciente.pk))

    def test_conserva_la_ficha_con_notas_y_el_snapshot(self):
        self._baja()

        ficha = FichaPaciente.objects.get(psicologo=self.psicologo, paciente=self.paciente)
        self.assertEqual(
            (ficha.baja_nombre, ficha.baja_apellido, ficha.baja_dni, ficha.baja_fecha_nacimiento),
            ("Marta", "Paciente1", "63000001", date(1990, 1, 2)),
        )
        self.assertIsNotNone(ficha.paciente_dado_de_baja_en)
        self.assertEqual(ficha.nombre_paciente(), "Marta Paciente1")
        self.assertEqual(NotaClinica.objects.get().texto, TEXTO)
        self.assertEqual(AgregadoNota.objects.count(), 1)
        # La cuenta sí se anonimizó y salió de las carteras.
        paciente = Paciente.objects.get(pk=self.paciente.pk)
        self.assertEqual(paciente.first_name, "")
        self.assertIsNone(paciente.dni)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
        # La ficha sin notas (del otro profesional) se borró.
        self.assertFalse(FichaPaciente.objects.filter(psicologo=self.otro).exists())

    def test_el_profesional_la_ve_en_el_listado_de_dados_de_baja_solo_lectura(self):
        self._baja()

        response = self.client.get(self._url("indice"))
        self.assertContains(response, "Pacientes dados de baja con notas clínicas")
        self.assertContains(response, "Marta Paciente1")
        self.assertContains(response, "63000001")

        response = self.client.get(self._url("paciente", self.paciente.pk))
        self.assertContains(response, "SECRETO-CLINICO-123")
        self.assertContains(response, "dio de baja su cuenta")
        self.assertNotContains(response, 'name="texto"')
        self.assertNotContains(response, reverse("historia:agregar_agregado", args=[self.nota.pk]))

    def test_no_se_pueden_agregar_notas_ni_agregados(self):
        self._baja()

        response = self.client.post(
            self._url("paciente", self.paciente.pk),
            {"fecha_sesion": timezone.localdate().isoformat(), "texto": "nueva"},
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.post(self._url("agregar_agregado", self.nota.pk), {"texto": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(NotaClinica.objects.count(), 1)
        self.assertEqual(AgregadoNota.objects.count(), 1)
        paciente = Paciente.objects.get(pk=self.paciente.pk)
        with self.assertRaises(NotaNoPermitida):
            services.crear_nota(self.psicologo, paciente, timezone.localdate(), "x")
        with self.assertRaises(NotaNoPermitida):
            services.agregar_agregado(self.psicologo, self.nota, "x")

    def test_edicion_dentro_del_plazo_tampoco(self):
        fresca = _nota(self.psicologo, self.paciente, horas_atras=1, fecha_sesion=date(2026, 2, 1))
        self._baja()
        with self.assertRaises(NotaNoPermitida):
            services.editar_nota(self.psicologo, fresca, fresca.fecha_sesion, "x")
        with self.assertRaises(NotaNoPermitida):
            services.borrar_nota(self.psicologo, fresca)

    def test_la_descarga_usa_el_snapshot(self):
        self._baja()
        response = self.client.post(self._url("descargar_paciente", self.paciente.pk))
        contenido = response.content.decode("utf-8")
        self.assertIn("Paciente: Marta Paciente1", contenido)
        self.assertIn("DNI: 63000001", contenido)
        self.assertIn("dio de baja su cuenta", contenido)

    def test_paciente_dado_de_baja_sin_notas_404(self):
        otro_paciente = _paciente(3)
        self.psicologo.pacientes.add(otro_paciente)
        _turno(self.psicologo, otro_paciente, -3)
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(Persona.objects.get(pk=otro_paciente.pk))
        self.assertEqual(self.client.get(self._url("paciente", otro_paciente.pk)).status_code, 404)
        self.assertNotContains(
            self.client.get(reverse("turnos:pacientes")),
            reverse("historia:paciente", args=[otro_paciente.pk]),
        )


# --- Baja del profesional ---


@CON_CLAVE
class BajaProfesionalConNotasTests(_Base):
    def _post(self, **datos):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("usuarios:baja_cuenta"), {"password": CLAVE, "confirmar": "on", **datos}
            )

    def test_sin_notas_no_pide_la_casilla(self):
        response = self.client.get(reverse("usuarios:baja_cuenta"))
        self.assertNotContains(response, "confirmar_notas")
        self.assertRedirects(self._post(), reverse("usuarios:cuenta_dada_de_baja"))

    def test_con_notas_avisa_y_exige_la_casilla(self):
        _nota(self.psicologo, self.paciente)
        _nota(self.psicologo, self.paciente, fecha_sesion=date(2026, 3, 1))
        otro = _paciente(2)
        self.psicologo.pacientes.add(otro)
        _nota(self.psicologo, otro)

        response = self.client.get(reverse("usuarios:baja_cuenta"))
        self.assertContains(
            response,
            "Al eliminar tu cuenta se borran todas tus notas clínicas (3 notas de 2 pacientes) "
            "y no se pueden recuperar.",
        )
        self.assertContains(response, reverse("historia:descargar_todas"))
        self.assertContains(response, 'name="confirmar_notas"')

        response = self._post()
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(Psicologo.objects.get(pk=self.psicologo.pk).dado_de_baja_en)
        self.assertEqual(NotaClinica.objects.count(), 3)

    def test_con_la_casilla_se_borran_todas_incluidas_las_de_dados_de_baja(self):
        nota = _nota(self.psicologo, self.paciente, horas_atras=48)
        AgregadoNota.objects.create(nota=nota, texto_cifrado=cifrado.cifrar("agregado"))
        dado_de_baja = _paciente(2)
        self.psicologo.pacientes.add(dado_de_baja)
        _nota(self.psicologo, dado_de_baja)
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(Persona.objects.get(pk=dado_de_baja.pk))
        self.assertTrue(FichaPaciente.objects.filter(paciente=dado_de_baja).exists())
        DescargaNotas.objects.create(psicologo=self.psicologo, completa=True)

        response = self._post(confirmar_notas="on")

        self.assertRedirects(response, reverse("usuarios:cuenta_dada_de_baja"))
        self.assertFalse(NotaClinica.objects.exists())
        self.assertFalse(AgregadoNota.objects.exists())
        self.assertFalse(FichaPaciente.objects.exists())
        # La auditoría (sin contenido) queda.
        self.assertTrue(DescargaNotas.objects.exists())

    def test_el_servicio_tambien_exige_la_confirmacion(self):
        _nota(self.psicologo, self.paciente)
        with self.assertRaises(bajas.BajaNoPermitida) as ctx:
            bajas.dar_de_baja(Persona.objects.get(pk=self.psicologo.pk))
        self.assertIn(bajas.MENSAJE_CONFIRMAR_BORRADO_NOTAS, ctx.exception.motivos)
        self.assertEqual(NotaClinica.objects.count(), 1)

    def test_la_baja_desde_el_panel_admin_las_borra_igual(self):
        _nota(self.psicologo, self.paciente)
        admin_persona = Persona.objects.create_user(
            username="admin_sitio", email="admin.sitio@example.com", password=CLAVE, is_staff=True
        )
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(
                Persona.objects.get(pk=self.psicologo.pk),
                origen=BajaCuenta.ORIGEN_ADMIN,
                admin=admin_persona,
            )
        self.assertFalse(NotaClinica.objects.exists())


# --- Descargas ---


@CON_CLAVE
class DescargasTests(_Base):
    def setUp(self):
        super().setUp()
        turno = _turno(self.psicologo, self.paciente, -10)
        self.vieja = _nota(
            self.psicologo, self.paciente, texto="Primera sesión", horas_atras=240,
            fecha_sesion=turno.fecha, turno=turno,
        )
        AgregadoNota.objects.create(nota=self.vieja, texto_cifrado=cifrado.cifrar("Agregado a la primera"))
        self.nueva = _nota(self.psicologo, self.paciente, texto="Segunda sesión")

    def test_descarga_por_paciente(self):
        response = self.client.post(self._url("descargar_paciente", self.paciente.pk))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="notas-paciente-{self.paciente.pk}.txt"',
        )
        self.assertIn("no-store", response["Cache-Control"])
        contenido = response.content.decode("utf-8")
        for esperado in (
            "Profesional: Ana Profesional1",
            "Matrícula: MN-801",
            "Paciente: Marta Paciente1",
            "DNI: 63000001",
            "Fecha de nacimiento: 02/01/1990",
            "Copia generada con Psiquito el",
            "Agregado a la primera",
        ):
            self.assertIn(esperado, contenido)
        # Orden cronológico.
        self.assertLess(contenido.index("Primera sesión"), contenido.index("Agregado a la primera"))
        self.assertLess(contenido.index("Agregado a la primera"), contenido.index("Segunda sesión"))
        descarga = DescargaNotas.objects.get()
        self.assertEqual((descarga.psicologo_id, descarga.ficha_id, descarga.completa),
                         (self.psicologo.pk, self.vieja.ficha_id, False))

    def test_descarga_completa_zip_con_dados_de_baja(self):
        otro = _paciente(2)
        self.psicologo.pacientes.add(otro)
        _nota(self.psicologo, otro, texto="Nota del que se va")
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(Persona.objects.get(pk=otro.pk))
        sin_notas = _paciente(3)
        self.psicologo.pacientes.add(sin_notas)

        response = self.client.post(self._url("descargar_todas"))

        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        archivo = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(
            sorted(archivo.namelist()),
            sorted([f"notas-paciente-{self.paciente.pk}.txt", f"notas-paciente-{otro.pk}.txt"]),
        )
        self.assertIn("Nota del que se va", archivo.read(f"notas-paciente-{otro.pk}.txt").decode("utf-8"))
        descarga = DescargaNotas.objects.get()
        self.assertTrue(descarga.completa)
        self.assertIsNone(descarga.ficha_id)

    def test_sin_notas_no_descarga(self):
        NotaClinica.objects.all().delete()
        response = self.client.post(self._url("descargar_paciente", self.paciente.pk))
        self.assertEqual(response.status_code, 302)
        response = self.client.post(self._url("descargar_todas"))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DescargaNotas.objects.exists())

    def test_otro_profesional_no_descarga(self):
        self.client.force_login(_psicologo(2))
        self.assertEqual(
            self.client.post(self._url("descargar_paciente", self.paciente.pk)).status_code, 404
        )
        self.assertEqual(self.client.post(self._url("descargar_todas")).status_code, 302)
        self.assertFalse(DescargaNotas.objects.exists())


# --- Exportación de datos ---


@CON_CLAVE
class ExportacionSinTextoTests(_Base):
    def test_paciente_ve_solo_la_cantidad_y_el_aviso(self):
        _nota(self.psicologo, self.paciente)
        _nota(self.psicologo, self.paciente, fecha_sesion=date(2026, 1, 1))

        datos = datos_de(Persona.objects.get(pk=self.paciente.pk))

        self.assertEqual(
            datos["paciente"]["notas_clinicas"],
            [{
                "profesional": "Ana Profesional1",
                "cantidad": 2,
                "aviso": "Tu profesional (Ana Profesional1) registró 2 notas clínicas. "
                "Para pedir una copia, contactalo/a.",
            }],
        )
        self.assertNotIn("SECRETO-CLINICO", json.dumps(datos, default=str))

    def test_profesional_ve_solo_el_total(self):
        _nota(self.psicologo, self.paciente)
        datos = datos_de(Persona.objects.get(pk=self.psicologo.pk))
        self.assertEqual(datos["profesional"]["notas_clinicas"]["cantidad"], 1)
        self.assertEqual(datos["profesional"]["notas_clinicas"]["pacientes"], 1)
        self.assertIn("Descargar todas las notas", datos["profesional"]["notas_clinicas"]["aviso"])
        self.assertNotIn("SECRETO-CLINICO", json.dumps(datos, default=str))


# --- Quitar de la cartera ---


@CON_CLAVE
class QuitarPacienteTests(_Base):
    def test_quitar_de_la_cartera_no_borra_las_notas_ni_cuenta_para_el_plan(self):
        _nota(self.psicologo, self.paciente)

        quitar_paciente(self.psicologo, self.paciente)

        self.assertEqual(NotaClinica.objects.count(), 1)
        self.assertTrue(FichaPaciente.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(pacientes_que_cuentan(self.psicologo).exists())
        # Sigue accesible (no aparece en Pacientes porque no tiene turnos).
        response = self.client.get(self._url("indice"))
        self.assertContains(response, reverse("historia:paciente", args=[self.paciente.pk]))
        response = self.client.get(self._url("paciente", self.paciente.pk))
        self.assertContains(response, "SECRETO-CLINICO-123")
        # Y se le puede seguir escribiendo.
        services.crear_nota(self.psicologo, self.paciente, timezone.localdate(), "otra")
        self.assertEqual(NotaClinica.objects.count(), 2)


# --- Reportes de error ---


@CON_CLAVE
@override_settings(
    ADMINS=["admin@ejemplo.com"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class ReporteDeErroresTests(_Base):
    def test_el_mail_del_500_no_lleva_el_texto_de_la_nota(self):
        cliente = Client(raise_request_exception=False)
        cliente.force_login(self.psicologo)
        with mock.patch.object(services, "crear_nota", side_effect=RuntimeError("falla de prueba")):
            response = cliente.post(
                self._url("paciente", self.paciente.pk),
                {"fecha_sesion": timezone.localdate().isoformat(), "texto": TEXTO},
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(mail.outbox), 1)
        for parte in (mail.outbox[0].subject, mail.outbox[0].body):
            self.assertNotIn("SECRETO-CLINICO-123", parte)
        self.assertIn("texto", mail.outbox[0].body)  # el nombre del campo sí


# --- Textos legales ---


@override_settings(
    LEGAL_RESPONSABLE_NOMBRE="", LEGAL_RESPONSABLE_CUIT="",
    LEGAL_RESPONSABLE_DOMICILIO="", LEGAL_CONTACTO_EMAIL="",
)
class TextosLegalesTests(TestCase):
    def test_la_privacidad_explica_las_notas_clinicas(self):
        response = self.client.get(reverse("usuarios:privacidad"))
        self.assertContains(response, f"Versión {settings.LEGAL_VERSION_PRIVACIDAD}")
        for texto in (
            'id="notas-clinicas"', "dato sensible", "cifradas", "solo el profesional",
            "encargado del tratamiento", "Ley 26.529", "se conservan",
            "se borran todas las notas que escribió",
        ):
            self.assertContains(response, texto)
        self.assertNotContains(response, "Psiquito no tiene dónde cargarlos")

    def test_los_terminos_hablan_de_la_historia_clinica(self):
        response = self.client.get(reverse("usuarios:terminos"))
        self.assertContains(response, "Notas clínicas")
        self.assertContains(response, "responsable de la historia clínica")

    def test_la_version_nueva_pide_aceptar_otra_vez(self):
        self.assertNotEqual(settings.LEGAL_VERSION_PRIVACIDAD, "1.0")
        psicologo = _psicologo()
        AceptacionLegal.objects.create(
            persona=psicologo, version_privacidad="1.0", version_terminos="1.0",
            origen=AceptacionLegal.ORIGEN_REGISTRO,
        )
        self.client.force_login(psicologo)
        with override_settings(LEGAL_PEDIR_ACEPTACION=True):
            response = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("usuarios:aceptar_legal")))


# --- Revisión N1b ---


@CON_CLAVE
class LocksTests(_Base):
    def test_bloquea_solo_la_fila_de_persona_del_paciente(self):
        """Same order as the baja: Persona with of=self, never the Paciente table."""
        with CaptureQueriesContext(connection) as consultas:
            services.crear_nota(self.psicologo, self.paciente, timezone.localdate(), TEXTO)
        bloqueos = [c["sql"] for c in consultas.captured_queries if "FOR UPDATE" in c["sql"]]
        self.assertTrue(
            any('FOR UPDATE OF "turnos_persona"' in sql and f"= {self.paciente.pk}" in sql
                for sql in bloqueos),
            bloqueos,
        )
        for sql in bloqueos:
            # Ningún lock sobre la tabla del paciente (la baja la actualiza
            # después de tomar la persona: sería un orden cruzado).
            self.assertFalse(
                'FROM "turnos_paciente"' in sql and "FOR UPDATE OF" not in sql, sql
            )
            self.assertNotIn('OF "turnos_paciente"', sql)


@CON_CLAVE
class ProteccionDeNotasTests(_Base):
    def setUp(self):
        super().setUp()
        self.nota = _nota(self.psicologo, self.paciente, horas_atras=48)
        AgregadoNota.objects.create(nota=self.nota, texto_cifrado=cifrado.cifrar("agregado"))

    def test_borrar_paciente_profesional_o_ficha_con_notas_falla(self):
        with self.assertRaises(ProtectedError):
            Paciente.objects.get(pk=self.paciente.pk).delete()
        with self.assertRaises(ProtectedError):
            Psicologo.objects.get(pk=self.psicologo.pk).delete()
        with self.assertRaises(ProtectedError):
            FichaPaciente.objects.filter(psicologo=self.psicologo).delete()
        self.assertEqual(NotaClinica.objects.count(), 1)
        self.assertEqual(AgregadoNota.objects.count(), 1)

    def test_borrar_nota_editable_sigue_funcionando(self):
        fresca = _nota(self.psicologo, self.paciente, fecha_sesion=date(2026, 4, 1))
        services.borrar_nota(self.psicologo, fresca)
        self.assertFalse(NotaClinica.objects.filter(pk=fresca.pk).exists())

    def test_la_baja_del_profesional_igual_borra_todo(self):
        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(
                Persona.objects.get(pk=self.psicologo.pk), confirmo_borrar_notas=True
            )
        self.assertFalse(NotaClinica.objects.exists())
        self.assertFalse(AgregadoNota.objects.exists())
        self.assertFalse(FichaPaciente.objects.exists())


@CON_CLAVE
class BajaProConNotasTests(_Base):
    def test_sin_la_casilla_no_se_llama_a_mercado_pago(self):
        _nota(self.psicologo, self.paciente)
        Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            mp_preapproval_id="pre-1", monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )
        with mock.patch("usuarios.bajas.cancelar_suscripcion") as cancelar:
            with self.assertRaises(bajas.BajaNoPermitida) as ctx:
                bajas.dar_de_baja(Persona.objects.get(pk=self.psicologo.pk))
            response = self.client.post(
                reverse("usuarios:baja_cuenta"), {"password": CLAVE, "confirmar": "on"}
            )

        cancelar.assert_not_called()
        self.assertEqual(ctx.exception.motivos, [bajas.MENSAJE_CONFIRMAR_BORRADO_NOTAS])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            Suscripcion.objects.get().estado, Suscripcion.ESTADO_AUTORIZADA
        )
        self.assertEqual(NotaClinica.objects.count(), 1)


@CON_CLAVE
class BajaAdminRegistraNotasTests(_Base):
    def test_el_historial_del_panel_guarda_cuantas_notas_se_borraron(self):
        _nota(self.psicologo, self.paciente)
        _nota(self.psicologo, self.paciente, fecha_sesion=date(2026, 3, 1))
        otro = _paciente(2)
        self.psicologo.pacientes.add(otro)
        _nota(self.psicologo, otro)
        admin_persona = Persona.objects.create_user(
            username="admin_sitio", email="admin.sitio@example.com", password=CLAVE, is_staff=True
        )

        with self.captureOnCommitCallbacks(execute=True):
            bajas.dar_de_baja(
                Persona.objects.get(pk=self.psicologo.pk),
                origen=BajaCuenta.ORIGEN_ADMIN,
                admin=admin_persona,
            )

        accion = AccionAdmin.objects.get(psicologo_id=self.psicologo.pk)
        self.assertIn("Notas clínicas borradas: 3 (de 2 pacientes)", accion.detalle)
        self.assertNotIn("SECRETO", accion.detalle)
        self.assertNotIn("Paciente", accion.detalle.replace("pacientes", ""))
        self.assertFalse(NotaClinica.objects.exists())


@CON_CLAVE
class SaltosDeLineaTests(_Base):
    def test_crlf_cuenta_como_un_caracter(self):
        # 10.000 líneas de "x" + salto: con \r\n serían 30.000 caracteres;
        # normalizado, 19.999 (entra en el límite de 20.000).
        texto = "\r\n".join(["x"] * 10000)
        form = NotaClinicaForm(
            {"fecha_sesion": timezone.localdate().isoformat(), "texto": texto},
            psicologo=self.psicologo, paciente=self.paciente,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("\r", form.cleaned_data["texto"])
        self.assertEqual(len(form.cleaned_data["texto"]), 19999)
        self.assertTrue(AgregadoNotaForm({"texto": texto}).is_valid())

    def test_el_servicio_guarda_saltos_normalizados(self):
        nota = services.crear_nota(
            self.psicologo, self.paciente, timezone.localdate(), "línea 1\r\nlínea 2\rlínea 3"
        )
        self.assertEqual(NotaClinica.objects.get(pk=nota.pk).texto, "línea 1\nlínea 2\nlínea 3")

    def test_por_la_vista_tambien(self):
        self.client.post(
            self._url("paciente", self.paciente.pk),
            {"fecha_sesion": timezone.localdate().isoformat(), "texto": "a\r\nb"},
        )
        self.assertEqual(NotaClinica.objects.get().texto, "a\nb")


@CON_CLAVE
class AuditoriaDescargasTests(_Base):
    def test_se_registra_cada_descarga_sin_contenido(self):
        nota = _nota(self.psicologo, self.paciente)

        self.client.post(self._url("descargar_paciente", self.paciente.pk))
        self.client.post(self._url("descargar_todas"))
        self.client.post(self._url("descargar_paciente", self.paciente.pk))

        descargas = list(DescargaNotas.objects.order_by("pk"))
        self.assertEqual(
            [(d.psicologo_id, d.ficha_id, d.completa) for d in descargas],
            [
                (self.psicologo.pk, nota.ficha_id, False),
                (self.psicologo.pk, None, True),
                (self.psicologo.pk, nota.ficha_id, False),
            ],
        )
        campos = {f.name for f in DescargaNotas._meta.get_fields()}
        self.assertEqual(campos, {"id", "psicologo", "ficha", "completa", "creada_en"})


@CON_CLAVE
class VencimientoDelPlazoTests(_Base):
    def test_justo_al_vencer_ya_no_se_edita_ni_se_borra(self):
        nota = _nota(self.psicologo, self.paciente)
        vence = nota.editable_hasta
        with self.assertRaises(NotaNoPermitida):
            services.editar_nota(self.psicologo, nota, nota.fecha_sesion, "x", ahora=vence)
        with self.assertRaises(NotaNoPermitida):
            services.borrar_nota(self.psicologo, nota, ahora=vence)
        # Un instante antes, sí; y en ese instante todavía no admite agregados.
        un_instante_antes = vence - timedelta(microseconds=1)
        with self.assertRaises(NotaNoPermitida):
            services.agregar_agregado(self.psicologo, nota, "x", ahora=un_instante_antes)
        services.editar_nota(self.psicologo, nota, nota.fecha_sesion, "ok", ahora=un_instante_antes)
        # Al vencer, ya admite agregados.
        services.agregar_agregado(self.psicologo, nota, "agregado", ahora=vence)
        self.assertEqual(AgregadoNota.objects.count(), 1)

    def _con_reloj_que_avanza_en_el_lock(self, nota, despues):
        """Simulated clock: the deadline passes while the request waits for the lock."""
        reloj = {"ahora": nota.editable_hasta - timedelta(seconds=1)}
        original = services._nota_bloqueada

        def lock_lento(*args, **kwargs):
            resultado = original(*args, **kwargs)
            reloj["ahora"] = despues
            return resultado

        return (
            mock.patch.object(services.timezone, "now", side_effect=lambda: reloj["ahora"]),
            mock.patch.object(services, "_nota_bloqueada", side_effect=lock_lento),
        )

    def test_la_hora_se_toma_despues_del_lock(self):
        nota = _nota(self.psicologo, self.paciente)
        vencido = nota.editable_hasta + timedelta(seconds=1)
        reloj, lock = self._con_reloj_que_avanza_en_el_lock(nota, vencido)
        with reloj, lock:
            with self.assertRaises(NotaNoPermitida):
                services.editar_nota(self.psicologo, nota, nota.fecha_sesion, "tarde")
        reloj, lock = self._con_reloj_que_avanza_en_el_lock(nota, vencido)
        with reloj, lock:
            with self.assertRaises(NotaNoPermitida):
                services.borrar_nota(self.psicologo, nota)
        self.assertEqual(NotaClinica.objects.get(pk=nota.pk).texto, TEXTO)


# --- Navegación: la barra lateral marca "Notas clínicas" ---


@CON_CLAVE
class BarraLateralNotasTests(_Base):
    def test_indice_y_paciente_marcan_notas_en_la_barra_lateral(self):
        for url in (self._url("indice"), self._url("paciente", self.paciente.pk)):
            contenido = self.client.get(url).content.decode()
            # Una sola barra, dentro del bloque sidebar (antes del <main>).
            self.assertEqual(contenido.count('aria-label="Secciones del panel"'), 1)
            self.assertLess(contenido.index("data-sidebar"), contenido.index('<main'))
            self.assertRegex(
                contenido,
                r'section-tabs__item--active" aria-current="page">.*?'
                r'<span class="sidebar__texto">Notas clínicas</span>',
            )
