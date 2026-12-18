"""Tests de la configuración del proyecto: páginas de error, ADMINS y estáticos."""

import logging
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.staticfiles.storage import ManifestStaticFilesStorage
from django.core import mail
from django.core.exceptions import (
    ImproperlyConfigured,
    PermissionDenied,
    SuspiciousOperation,
)
from django.db import DataError, IntegrityError
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, override_settings
from django.urls import path, reverse

from psiquito.estaticos import EstaticosConHash
from psiquito.reporte_errores import (
    DescartarServicioNoDisponible,
    FiltroReporteErrores,
    MailErroresAdmins,
    ReporteErrores,
    sin_valores_del_usuario,
    texto_seguro_de_excepcion,
)
from psiquito.settings import env_admins
from psiquito.urls import urlpatterns as urlpatterns_del_sitio


def _vista_que_falla(request):
    raise RuntimeError("falla de prueba")


def _vista_sin_permiso(request):
    raise PermissionDenied


def _vista_pedido_invalido(request):
    raise SuspiciousOperation("pedido de prueba")


def _vista_con_token_que_falla(request, id_turno, token):
    # El mensaje repite la ruta, como un NoReverseMatch o un Resolver404.
    raise RuntimeError(f"falla en {request.path}")


DETALLE_BASE = (
    'duplicate key value violates unique constraint "turnos_persona_email_key"\n'
    "DETAIL:  Key (email)=(paciente.secreta@ejemplo.com) already exists."
)


class _ErrorDelDriver(Exception):
    """Como psycopg.errors.UniqueViolation (la causa del IntegrityError)."""


_ErrorDelDriver.__module__ = "psycopg.errors"


def _vista_integrity_error(request):
    try:
        raise _ErrorDelDriver(DETALLE_BASE)
    except _ErrorDelDriver as exc:
        raise IntegrityError(DETALLE_BASE) from exc


# Armado acá para que el valor no aparezca en las líneas de código que el
# traceback del mail muestra (en la app real el valor viene del usuario).
SECRETO_DATA_ERROR = "-".join(("abc", "secreto"))
VALOR_DATA_ERROR = f'invalid input syntax for type uuid: "{SECRETO_DATA_ERROR}"'


class _DataErrorDelDriver(Exception):
    """Como psycopg.errors.InvalidTextRepresentation (SQLSTATE 22P02)."""

    sqlstate = "22P02"


_DataErrorDelDriver.__module__ = "psycopg.errors"


def _vista_data_error(request):
    try:
        raise _DataErrorDelDriver(f"{VALOR_DATA_ERROR}\nLINE 1: ... '{SECRETO_DATA_ERROR}'")
    except _DataErrorDelDriver as exc:
        raise DataError(VALOR_DATA_ERROR) from exc


def _vista_post(request):
    return HttpResponse("ok")


def _vista_503_intencional(request, token):
    return HttpResponse(status=503)


def _vista_500_intencional(request):
    return HttpResponse(status=500)


# URLconf de estos tests (override_settings(ROOT_URLCONF="psiquito.tests")):
# las vistas de prueba más las del sitio (el mail del 500 resuelve settings
# como LOGIN_REDIRECT_URL, que usan los namespaces del sitio).
urlpatterns = [
    path("falla/", _vista_que_falla),
    path("sin-permiso/", _vista_sin_permiso),
    path("pedido-invalido/", _vista_pedido_invalido),
    path("reserva/<int:id_turno>/verificar/<str:token>/", _vista_con_token_que_falla),
    path("falla-base/", _vista_integrity_error),
    path("falla-datos/", _vista_data_error),
    path("no-disponible/<str:token>/", _vista_503_intencional),
    path("error-intencional/", _vista_500_intencional),
    path("formulario/", _vista_post),
    *urlpatterns_del_sitio,
]


@override_settings(DEBUG=False)
class PaginasDeErrorTests(SimpleTestCase):
    def test_404_usa_la_plantilla_propia(self):
        respuesta = self.client.get("/no-existe-esta-pagina/")

        self.assertEqual(respuesta.status_code, 404)
        self.assertTemplateUsed(respuesta, "404.html")
        self.assertContains(respuesta, "No encontramos esta página", status_code=404)
        self.assertContains(respuesta, 'lang="es"', status_code=404)
        # No repite la ruta pedida (podría llevar datos en el path).
        self.assertNotContains(respuesta, "no-existe-esta-pagina", status_code=404)

    @override_settings(ROOT_URLCONF="psiquito.tests")
    def test_403_usa_la_plantilla_propia(self):
        respuesta = self.client.get("/sin-permiso/")

        self.assertEqual(respuesta.status_code, 403)
        self.assertTemplateUsed(respuesta, "403.html")
        self.assertContains(respuesta, "No podés ver esta página", status_code=403)

    @override_settings(ROOT_URLCONF="psiquito.tests")
    def test_400_usa_la_plantilla_propia(self):
        respuesta = self.client.get("/pedido-invalido/")

        self.assertEqual(respuesta.status_code, 400)
        self.assertContains(respuesta, "No pudimos procesar el pedido", status_code=400)

    @override_settings(ROOT_URLCONF="psiquito.tests", ADMINS=[])
    def test_500_usa_la_plantilla_propia_sin_mostrar_el_error(self):
        cliente = Client(raise_request_exception=False)

        with self.assertLogs("django.request", "ERROR"):
            respuesta = cliente.get("/falla/")

        self.assertEqual(respuesta.status_code, 500)
        self.assertContains(respuesta, "Algo salió mal de nuestro lado", status_code=500)
        self.assertNotContains(respuesta, "falla de prueba", status_code=500)
        self.assertNotContains(respuesta, "RuntimeError", status_code=500)

    def test_500_no_depende_del_contexto(self):
        # Django la renderiza con un Context vacío: sin etiquetas ni variables.
        ruta = settings.BASE_DIR / "templates" / "500.html"
        contenido = ruta.read_text(encoding="utf-8")

        self.assertNotIn("{%", contenido)
        self.assertNotIn("{{", contenido)

    @override_settings(
        ROOT_URLCONF="psiquito.tests",
        ADMINS=["Admin <admin@ejemplo.com>"],
        SERVER_EMAIL="errores@ejemplo.com",
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )
    def test_500_avisa_por_mail_a_admins(self):
        cliente = Client(raise_request_exception=False)

        # Sin assertLogs: reemplazaría los handlers del logger (y el de mail).
        cliente.get("/falla/")

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["Admin <admin@ejemplo.com>"])
        self.assertEqual(mail.outbox[0].from_email, "errores@ejemplo.com")

    @override_settings(
        ROOT_URLCONF="psiquito.tests",
        ADMINS=["admin@ejemplo.com"],
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    )
    def test_mail_del_500_no_lleva_los_datos_del_pedido(self):
        cliente = Client(raise_request_exception=False)

        cliente.post(
            "/falla/?token=firmado-secreto",
            {"nombre": "Paciente Ejemplar", "notas": "dato de salud"},
            HTTP_REFERER="https://ejemplo.com/agenda/?token=otro-secreto",
        )

        self.assertEqual(len(mail.outbox), 1)
        cuerpo = mail.outbox[0].body
        self.assertIn("falla de prueba", cuerpo)  # el error sí llega
        self.assertIn("nombre", cuerpo)  # y los nombres de los campos
        for dato in ("Paciente Ejemplar", "dato de salud", "firmado-secreto", "otro-secreto"):
            self.assertNotIn(dato, cuerpo)
            self.assertNotIn(dato, mail.outbox[0].subject)


@override_settings(
    DEBUG=False,
    ROOT_URLCONF="psiquito.tests",
    ADMINS=["admin@ejemplo.com"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class MailDel500SinDatosTests(SimpleTestCase):
    def _mail(self, ruta, **extra):
        Client(raise_request_exception=False).get(ruta, **extra)
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def test_el_token_de_la_ruta_no_aparece_en_el_mail_ni_en_el_asunto(self):
        token = "tok3n-firmado-Secreto"
        mensaje = self._mail(f"/reserva/4821/verificar/{token}/")

        for texto in (mensaje.subject, mensaje.body):
            self.assertNotIn(token, texto)
            self.assertNotIn("4821", texto)
        # En su lugar va el patrón de la URL (sirve para saber qué vista falló).
        self.assertIn("/reserva/<int:id_turno>/verificar/<str:token>/", mensaje.subject)
        self.assertIn("/reserva/<int:id_turno>/verificar/<str:token>/", mensaje.body)
        self.assertIn("falla en", mensaje.body)  # el error sí llega
        self.assertEqual(mensaje.alternatives, [])  # nunca la versión HTML
        self.assertIn("USER: anónimo", mensaje.body)

    def test_el_detail_de_postgresql_no_filtra_el_mail(self):
        mensaje = self._mail("/falla-base/")

        for texto in (mensaje.subject, mensaje.body):
            self.assertNotIn("paciente.secreta@ejemplo.com", texto)
            self.assertNotIn("DETAIL", texto)
        self.assertIn("IntegrityError", mensaje.body)
        self.assertIn("turnos_persona_email_key", mensaje.body)

    def test_el_valor_de_un_data_error_no_filtra_el_mail(self):
        mensaje = self._mail("/falla-datos/")

        for texto in (mensaje.subject, mensaje.body):
            self.assertNotIn("abc-secreto", texto)
        self.assertIn("DataError", mensaje.body)
        self.assertIn('invalid input syntax for type uuid: "…"', mensaje.body)

    def test_sin_settings_ni_cookies(self):
        # (Con sessionid el middleware consultaría la base: ver el test del filtro.)
        mensaje = self._mail("/falla/", HTTP_COOKIE="preferencias=valor-secreto-123")

        self.assertNotIn("valor-secreto-123", mensaje.body)
        self.assertIn("preferencias", mensaje.body)
        self.assertNotIn("INSTALLED_APPS", mensaje.body)
        self.assertNotIn("EMAIL_HOST", mensaje.body)
        self.assertIn("Settings: no se incluyen", mensaje.body)


class _UsuarioDePrueba:
    is_authenticated = True
    pk = 7

    def __str__(self):
        return "ana@ejemplo.com"


@override_settings(DEBUG=False, ROOT_URLCONF="psiquito.tests")
class ReporteErroresUsuarioTests(SimpleTestCase):
    def test_del_usuario_solo_va_el_id(self):
        request = RequestFactory().get("/falla/")
        request.user = _UsuarioDePrueba()
        try:
            raise RuntimeError("falla de prueba")
        except RuntimeError:
            texto = ReporteErrores(request, *sys.exc_info(), is_email=True).get_traceback_text()

        self.assertIn("USER: id 7", texto)
        self.assertNotIn("ana@ejemplo.com", texto)

    def test_oculta_la_cookie_de_sesion(self):
        request = RequestFactory().get("/falla/", HTTP_COOKIE="sessionid=sesion-secreta-123")

        cookies = FiltroReporteErrores().get_safe_cookies(request)

        self.assertEqual(list(cookies), ["sessionid"])
        self.assertNotIn("sesion-secreta-123", str(cookies))

    @override_settings(DEBUG=True)
    def test_con_debug_no_se_oculta_nada(self):
        request = RequestFactory().get("/reserva/5/verificar/abc/")
        try:
            raise RuntimeError("falla de prueba")
        except RuntimeError:
            texto = ReporteErrores(request, *sys.exc_info()).get_traceback_text()

        self.assertIn("/reserva/5/verificar/abc/", texto)


@override_settings(DEBUG=False, ROOT_URLCONF="psiquito.tests")
class FallaDeCsrfTests(SimpleTestCase):
    def test_usa_la_plantilla_propia_en_espanol(self):
        cliente = Client(enforce_csrf_checks=True)

        with self.assertLogs("django.security.csrf", "WARNING"):
            respuesta = cliente.post("/formulario/", {"dato": "x"})

        self.assertEqual(respuesta.status_code, 403)
        self.assertTemplateUsed(respuesta, "403_csrf.html")
        self.assertContains(respuesta, "Volvé a cargar la página", status_code=403)
        self.assertContains(respuesta, 'lang="es"', status_code=403)
        self.assertNotContains(respuesta, "CSRF verification failed", status_code=403)


class EstaticosConHashTests(SimpleTestCase):
    def setUp(self):
        self.carpeta = tempfile.TemporaryDirectory()
        self.addCleanup(self.carpeta.cleanup)
        css = Path(self.carpeta.name) / "css"
        css.mkdir()
        (css / "estilo.css").write_text("body { color: black; }", encoding="utf-8")
        self.storage = EstaticosConHash(location=self.carpeta.name, base_url="/static/")
        # Lo que haría collectstatic: un manifiesto con estilo.css.
        self.storage.hashed_files = {"css/estilo.css": "css/estilo.abc123def456.css"}

    def test_usa_el_nombre_con_hash_del_manifiesto(self):
        self.assertEqual(
            self.storage.url("css/estilo.css"), "/static/css/estilo.abc123def456.css"
        )

    def test_un_archivo_que_falta_no_rompe_la_pagina(self):
        # p. ej. el logo de Mercado Pago, que no se versiona.
        self.assertEqual(
            self.storage.url("pagos/img/mercadopago.svg"), "/static/pagos/img/mercadopago.svg"
        )

    def test_el_storage_de_django_si_falla(self):
        # Lo que evita EstaticosConHash: con el de Django la página da 500.
        storage = ManifestStaticFilesStorage(location=self.carpeta.name, base_url="/static/")
        storage.hashed_files = {}
        with self.assertRaises(ValueError):
            storage.url("pagos/img/mercadopago.svg")


class EnvAdminsTests(SimpleTestCase):
    def _admins(self, valor):
        with mock.patch.dict("os.environ", {"ADMINS_PRUEBA": valor}):
            return env_admins("ADMINS_PRUEBA")

    def test_vacio_es_lista_vacia(self):
        self.assertEqual(self._admins(""), [])

    def test_acepta_mails_y_nombre_con_mail(self):
        self.assertEqual(
            self._admins(" ana@ejemplo.com , Beto <beto@ejemplo.com> ,"),
            ["ana@ejemplo.com", "Beto <beto@ejemplo.com>"],
        )

    def test_mail_invalido_no_arranca_sin_mostrarlo(self):
        with self.assertRaises(ImproperlyConfigured) as contexto:
            self._admins("ana@ejemplo.com,no-es-un-mail")

        self.assertIn("ADMINS_PRUEBA", str(contexto.exception))
        self.assertNotIn("no-es-un-mail", str(contexto.exception))


class TextoSeguroDeExcepcionTests(SimpleTestCase):
    def test_data_error_de_django_sin_lo_que_escribio_el_usuario(self):
        texto = texto_seguro_de_excepcion(DataError(VALOR_DATA_ERROR))

        self.assertEqual(texto, 'invalid input syntax for type uuid: "…"')

    def test_data_error_del_driver_por_sqlstate(self):
        texto = texto_seguro_de_excepcion(_DataErrorDelDriver("valor: 'secreto'"))

        self.assertNotIn("secreto", texto)

    def test_otros_errores_de_base_no_se_tocan_mas_alla_de_la_primera_linea(self):
        texto = texto_seguro_de_excepcion(IntegrityError(DETALLE_BASE))

        self.assertIn('"turnos_persona_email_key"', texto)
        self.assertNotIn("paciente.secreta", texto)

    def test_sin_comillas_o_con_comilla_suelta_queda_lo_de_antes_de_los_dos_puntos(self):
        self.assertEqual(sin_valores_del_usuario("valor invalido: secreto"), "valor invalido")
        self.assertEqual(
            sin_valores_del_usuario('tipo uuid: "ok" y "secreto'), "tipo uuid"
        )
        self.assertEqual(sin_valores_del_usuario("numeric field overflow"), "numeric field overflow")


@override_settings(
    DEBUG=False,
    ROOT_URLCONF="psiquito.tests",
    ADMINS=["admin@ejemplo.com"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class MailReducidoTests(SimpleTestCase):
    def test_si_armar_el_reporte_falla_llega_un_mail_minimo_sin_datos(self):
        token = "tok3n-firmado-Secreto"
        with mock.patch.object(
            ReporteErrores, "get_traceback_text", side_effect=ValueError("rompió")
        ):
            Client(raise_request_exception=False).post(
                f"/reserva/4821/verificar/{token}/?q=query-secreta",
                {"nombre": "Paciente Ejemplar"},
            )

        self.assertEqual(len(mail.outbox), 1)
        mensaje = mail.outbox[0]
        self.assertIn("/reserva/<int:id_turno>/verificar/<str:token>/", mensaje.subject)
        self.assertIn("Excepción: RuntimeError", mensaje.body)
        self.assertIn("Falla al armar el reporte: ValueError", mensaje.body)
        for dato in (token, "4821", "query-secreta", "Paciente Ejemplar", "nombre",
                     "falla en", "rompió", "Traceback"):
            self.assertNotIn(dato, mensaje.subject)
            self.assertNotIn(dato, mensaje.body)

    def test_si_tambien_falla_el_mail_minimo_va_a_handle_error(self):
        handler = MailErroresAdmins()
        record = logging.LogRecord("django.request", logging.ERROR, __file__, 1, "x", None, None)
        with mock.patch.object(ReporteErrores, "get_traceback_text", side_effect=ValueError), \
                mock.patch("django.core.mail.mail_admins", side_effect=OSError), \
                mock.patch.object(handler, "handleError") as handle_error:
            handler.emit(record)

        handle_error.assert_called_once_with(record)
        self.assertEqual(mail.outbox, [])


@override_settings(
    DEBUG=False,
    ROOT_URLCONF="psiquito.tests",
    ADMINS=["admin@ejemplo.com"],
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class Filtro503IntencionalTests(SimpleTestCase):
    def test_un_503_devuelto_a_proposito_no_manda_mail(self):
        respuesta = Client().get("/no-disponible/abc/")

        self.assertEqual(respuesta.status_code, 503)
        self.assertEqual(mail.outbox, [])

    @override_settings(MP_HABILITADO=False)
    def test_el_webhook_con_los_cobros_deshabilitados_no_manda_mail(self):
        respuesta = Client().post(reverse("pagos:webhook"), "{}", content_type="application/json")

        self.assertEqual(respuesta.status_code, 503)
        self.assertEqual(mail.outbox, [])

    def test_un_500_devuelto_a_proposito_si_manda_mail(self):
        Client().get("/error-intencional/")

        self.assertEqual(len(mail.outbox), 1)

    def test_un_error_no_capturado_sigue_mandando_mail(self):
        Client(raise_request_exception=False).get("/falla/")

        self.assertEqual(len(mail.outbox), 1)

    def test_el_filtro_solo_descarta_503_sin_excepcion_de_django_request(self):
        try:
            raise RuntimeError("x")
        except RuntimeError:
            exc_info = sys.exc_info()
        con_excepcion = logging.LogRecord(
            "django.request", logging.ERROR, __file__, 1, "x", None, exc_info
        )
        con_excepcion.status_code = 503
        sin_excepcion = logging.LogRecord(
            "django.request", logging.ERROR, __file__, 1, "x", None, None
        )
        sin_excepcion.status_code = 503
        otro_logger = logging.LogRecord("pagos", logging.ERROR, __file__, 1, "x", None, None)
        otro_logger.status_code = 503

        filtro = DescartarServicioNoDisponible()
        self.assertTrue(filtro.filter(con_excepcion))
        self.assertFalse(filtro.filter(sin_excepcion))
        self.assertTrue(filtro.filter(otro_logger))
