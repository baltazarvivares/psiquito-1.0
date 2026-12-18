"""Mail de errores 500 a ADMINS sin los datos que mandó el usuario.

Django adjunta al mail del 500 el POST, el GET, los archivos, la URL
completa, el usuario y los settings. En Psiquito eso puede llevar datos de
salud de pacientes (Ley 25.326: nombres, teléfonos, notas) y links firmados,
así que con DEBUG desactivado el mail:

- no lleva los valores del POST, el GET ni los archivos (sí los nombres de
  los campos, que sirven para diagnosticar);
- no lleva la ruta pedida: hay tokens EN LA RUTA (pagos/pagar/<uuid>/<token>/,
  reserva/<id>/verificar/<token>/, turno/<id>/respuesta/<token>/,
  recuperar-contrasena/confirmar/<uidb64>/<token>/). En su lugar va el
  patrón de la URL ("/pagos/pagar/<uuid:uuid_turno>/<str:token>/"), en el
  asunto, en la primera línea, en Request URL y en META;
- de las excepciones de la base (IntegrityError, DataError...) deja solo la
  primera línea: el "DETAIL: Key (email)=(...)" de PostgreSQL trae datos; y
  de las DataError (SQLSTATE clase 22: 'invalid input syntax for type uuid:
  "<lo que escribió el usuario>"') además saca lo que está entre comillas;
- del usuario, solo el id;
- no lleva la sección Settings (con lo que falla alcanza el traceback).

Con DEBUG activado (desarrollo) no se oculta nada, como hace Django con los
settings sensibles.
"""

import logging
import re
from copy import copy
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.db import DataError
from django.db import Error as ErrorDeBase
from django.urls import resolve
from django.utils.log import AdminEmailHandler
from django.views.debug import ExceptionReporter, SafeExceptionReporterFilter

from pagos.logging_filters import ocultar_secretos

# Cabeceras de request.META que repiten la query string o la URL anterior.
META_CON_URL = ("QUERY_STRING", "HTTP_REFERER", "RAW_URI", "REQUEST_URI")

RUTA_DESCONOCIDA = "[ruta sin patrón conocido]"


def ruta_segura(request):
    """El patrón de la URL pedida, sin los valores (tokens, ids, uuids)."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        try:
            match = resolve(request.path_info, getattr(request, "urlconf", None))
        except Exception:
            return RUTA_DESCONOCIDA
    ruta = match.route or ""
    return ruta if ruta.startswith("/") else "/" + ruta


def sin_ruta(texto, request, segura):
    """Reemplaza en el texto la ruta pedida (y sus variantes) por el patrón."""
    if not isinstance(texto, str) or request is None:
        return texto
    variantes = set()
    for ruta in (getattr(request, "path", ""), getattr(request, "path_info", "")):
        # "/" sola no se reemplaza: rompería cualquier texto con barras.
        if ruta and ruta != "/":
            variantes.add(ruta)
            # Así la escribe log_response en el mensaje (args escapados).
            variantes.add(ruta.encode("unicode_escape").decode("ascii"))
    # De la más larga a la más corta (path incluye a path_info).
    for variante in sorted(variantes, key=len, reverse=True):
        texto = texto.replace(variante, segura)
    return texto


def es_error_de_base(exc):
    if isinstance(exc, ErrorDeBase):
        return True
    modulo = type(exc).__module__ or ""
    return modulo.split(".")[0] in ("psycopg", "psycopg2")


def es_error_de_datos(exc):
    """DataError de Django o del driver (psycopg), o SQLSTATE de clase 22.

    Son los errores por un valor inválido ("invalid input syntax for type
    uuid: "<valor>"", "value too long..."): el mensaje repite lo que mandó
    el usuario.
    """
    if isinstance(exc, DataError):
        return True
    if not es_error_de_base(exc):
        return False
    if any(clase.__name__ == "DataError" for clase in type(exc).__mro__):
        return True
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return isinstance(sqlstate, str) and sqlstate.startswith("22")


ENTRE_COMILLAS = re.compile(r""""[^"]*"|'[^']*'""")


def sin_valores_del_usuario(linea):
    """'...uuid: "abc"' -> '...uuid: "…"'; sin comillas completas, lo de antes del ':'."""
    limpia, reemplazos = ENTRE_COMILLAS.subn('"…"', linea)
    residuo = limpia.replace('"…"', "")
    if reemplazos and '"' not in residuo and "'" not in residuo:
        return limpia
    # Sin comillas o con una comilla suelta (el valor puede seguir después).
    for corte in (":", '"', "'"):
        if corte in linea:
            return linea.split(corte, 1)[0].rstrip()
    return linea


def texto_seguro_de_excepcion(exc):
    """De una excepción de la base, solo la primera línea (sin DETAIL).

    Si es una DataError, tampoco el valor que la causó (ver
    ``sin_valores_del_usuario``).
    """
    if exc is None or not es_error_de_base(exc):
        return exc
    lineas = str(exc).strip().splitlines()
    primera = lineas[0] if lineas else ""
    if es_error_de_datos(exc):
        primera = sin_valores_del_usuario(primera)
    return primera


class FiltroReporteErrores(SafeExceptionReporterFilter):
    def get_post_parameters(self, request):
        if request is None or not self.is_active(request):
            return super().get_post_parameters(request)
        return {clave: self.cleansed_substitute for clave in request.POST}

    def get_safe_cookies(self, request):
        # Django solo oculta las que parecen secretas (csrftoken); la de
        # sesión (sessionid) sirve para entrar como el usuario.
        if request is None or not self.is_active(request):
            return super().get_safe_cookies(request)
        return {clave: self.cleansed_substitute for clave in request.COOKIES}

    def get_safe_request_meta(self, request):
        meta = super().get_safe_request_meta(request)
        if request is None or not self.is_active(request):
            return meta
        for clave in META_CON_URL:
            if meta.get(clave):
                meta[clave] = self.cleansed_substitute
        # PATH_INFO, SCRIPT_URL y cualquier otra que repita la ruta.
        segura = ruta_segura(request)
        return {clave: sin_ruta(valor, request, segura) for clave, valor in meta.items()}


class ReporteErrores(ExceptionReporter):
    text_template_path_seguro = Path(__file__).with_name("reporte_500.txt")

    def _activo(self):
        return self.request is not None and self.filter.is_active(self.request)

    @property
    def text_template_path(self):
        # La plantilla propia no tiene la sección Settings ni la ruta pedida.
        if self._activo():
            return self.text_template_path_seguro
        return super().text_template_path

    def get_traceback_data(self):
        datos = super().get_traceback_data()
        if not self._activo():
            return datos
        request = self.request
        oculto = self.filter.cleansed_substitute
        segura = ruta_segura(request)
        datos["ruta_segura"] = segura
        datos["request_GET_items"] = [(clave, oculto) for clave in request.GET]
        datos["request_FILES_items"] = [(clave, oculto) for clave in request.FILES]

        partes = urlsplit(datos.get("request_insecure_uri") or "")
        uri = f"{partes.scheme}://{partes.netloc}{segura}" if partes.netloc else segura
        datos["request_insecure_uri"] = uri + (f"?{oculto}" if partes.query else "")

        datos["user_str"] = self._usuario()
        datos.pop("settings", None)

        if "exception_value" in datos:
            valor = texto_seguro_de_excepcion(datos["exception_value"])
            datos["exception_value"] = sin_ruta(str(valor), request, segura)
        if "exception_notes" in datos:
            datos["exception_notes"] = sin_ruta(datos["exception_notes"], request, segura)
        for frame in datos.get("frames", []):
            if frame.get("exc_cause") is not None:
                causa = texto_seguro_de_excepcion(frame["exc_cause"])
                frame["exc_cause"] = sin_ruta(str(causa), request, segura)
        return datos

    def _usuario(self):
        try:
            usuario = self.request.user
        except Exception:
            # request.user puede fallar si la base no responde.
            return "[no se pudo obtener el usuario]"
        if not getattr(usuario, "is_authenticated", False):
            return "anónimo"
        return f"id {usuario.pk}"


class MailErroresAdmins(AdminEmailHandler):
    """AdminEmailHandler sin la ruta pedida en el asunto ni en el cuerpo.

    El mensaje del log de Django es "Internal Server Error: <ruta>"; acá la
    ruta se cambia por el patrón antes de armar el asunto. Nunca manda la
    versión HTML (lleva las variables locales de cada frame). El filtro
    ocultar_secretos_mp sigue en el handler (settings.LOGGING) y además se
    aplica al asunto y al cuerpo ya armados.
    """

    def __init__(self, *args, **kwargs):
        kwargs["include_html"] = False
        super().__init__(*args, **kwargs)

    def emit(self, record):
        if not settings.ADMINS:
            return
        try:
            request = getattr(record, "request", None)
            if request is not None and hasattr(request, "path_info"):
                record = copy(record)
                record.msg = sin_ruta(record.getMessage(), request, ruta_segura(request))
                record.args = None
            super().emit(record)
        except Exception as falla:
            # Red de seguridad: si armar (o mandar) el reporte falla, igual
            # avisa, pero sin ningún dato del pedido ni el texto del error.
            try:
                self._mail_minimo(record, falla)
            except Exception:
                self.handleError(record)

    def _mail_minimo(self, record, falla):
        """Solo el patrón de la ruta (si se puede) y los tipos de excepción."""
        ruta = RUTA_DESCONOCIDA
        request = getattr(record, "request", None)
        if request is not None:
            try:
                ruta = ruta_segura(request)
            except Exception:
                pass
        exc_info = getattr(record, "exc_info", None)
        tipo = exc_info[0].__name__ if exc_info and exc_info[0] else "sin excepción"
        self.send_mail(
            f"{record.levelname}: error en {ruta} (reporte reducido)",
            "No se pudo armar el reporte completo de este error.\n\n"
            f"Ruta: {ruta}\n"
            f"Excepción: {tipo}\n"
            f"Falla al armar el reporte: {type(falla).__name__}\n\n"
            "Mirá el log de gunicorn (journalctl -u gunicorn-psiquito) para el detalle.",
        )

    def send_mail(self, subject, message, *args, **kwargs):
        kwargs.pop("html_message", None)
        super().send_mail(
            ocultar_secretos(subject), ocultar_secretos(message), *args, **kwargs
        )


class DescartarServicioNoDisponible(logging.Filter):
    """Descarta los 503 que devuelve la app a propósito (sin excepción).

    p. ej. el webhook de Mercado Pago con los cobros deshabilitados o con
    MP caído: MP reintenta y cada reintento sería un mail a ADMINS. Un error
    no capturado da 500 CON excepción (record.exc_info) y sigue avisando;
    también los 500 que devuelve la app a propósito (ver docs/DESPLIEGUE.md).
    """

    def filter(self, record):
        return not (
            record.name == "django.request"
            and getattr(record, "status_code", None) == 503
            and not record.exc_info
        )
