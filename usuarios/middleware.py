"""Pide aceptar la versión vigente de los términos y la política de privacidad.

A quien inició sesión y no aceptó las versiones de ``LEGAL_VERSION_*`` (una
cuenta anterior a los textos, o los textos cambiaron) lo manda a
``usuarios:aceptar_legal``. La acción pedida NUNCA se ejecuta:

- GET/HEAD: con ``next`` a la URL pedida (al aceptar vuelve ahí por GET).
- Cualquier otro método (POST de un formulario): sin ``next`` a esa URL, que
  no se puede repetir por GET; si el Referer es del propio sitio
  (``url_has_allowed_host_and_scheme``), ``next`` es esa página, para volver
  al formulario y mandarlo de nuevo.

Exentos (se comparan por ``resolver_match.view_name``, en ``process_view``:
sin ``reverse()`` por request):

- logout, las páginas legales, la de aceptación y la de "cuenta dada de
  baja": hacen falta para poder aceptar o irse;
- "Descargar mis datos" y la baja de la cuenta: los derechos de acceso y
  supresión no dependen de aceptar textos nuevos;
- el webhook de Mercado Pago (``pagos:webhook``: lo llama MP, sin sesión
  útil) y el callback OAuth de la vinculación (``pagos:mp_callback``: MP
  vuelve con un ``code`` de un solo uso y un ``state`` atado a la sesión;
  desviarlo haría perder la vinculación en curso);
- el panel del administrador (namespace ``administracion``) y el admin de
  Django (namespace ``admin``); y los estáticos (por prefijo de ruta).

Los links de los mails (verificar una reserva, responder un turno, pagar)
NO están exentos: son GET y casi siempre los abre alguien sin sesión (a quien
esto no afecta). Si quien los abre tiene sesión y le falta aceptar, pasa por
la aceptación y vuelve al mismo link por GET (``next`` conserva el token);
la confirmación misma es un POST desde esa página, que ya aceptó.

Con ``settings.LEGAL_PEDIR_ACEPTACION`` en False no hace nada (los tests).
La versión aceptada se recuerda en la sesión para no consultar la base en
cada request.
"""

from urllib.parse import urlencode

from django.conf import settings
from django.shortcuts import redirect
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme

from .legal import SESION_VERSIONES_ACEPTADAS, acepto_vigentes, clave_sesion

# Vistas exentas, por ``view_name`` (ver el docstring del módulo).
VISTAS_EXENTAS = frozenset(
    {
        "usuarios:logout",
        "usuarios:privacidad",
        "usuarios:terminos",
        "usuarios:aceptar_legal",
        "usuarios:cuenta_dada_de_baja",
        "usuarios:descargar_mis_datos",
        "usuarios:baja_cuenta",
        "pagos:webhook",
        "pagos:mp_callback",
    }
)
# Namespaces exentos completos.
NAMESPACES_EXENTOS = frozenset({"administracion", "admin"})
METODOS_SEGUROS = ("GET", "HEAD")


def _vista_exenta(match):
    if match is None:
        return False
    return match.view_name in VISTAS_EXENTAS or bool(
        NAMESPACES_EXENTOS.intersection(match.namespaces)
    )


def _prefijo_estaticos():
    static_url = settings.STATIC_URL or ""
    if not static_url:
        return None
    return static_url if static_url.startswith("/") else f"/{static_url}"


def _ruta_exenta(ruta):
    """Whether ``ruta`` (a path) is exempt: static files or an exempt view."""
    prefijo = _prefijo_estaticos()
    if prefijo and ruta.startswith(prefijo):
        return True
    try:
        return _vista_exenta(resolve(ruta))
    except Resolver404:
        return False


def _referer_seguro(request):
    referer = request.META.get("HTTP_REFERER", "")
    if referer and url_has_allowed_host_and_scheme(
        referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return referer
    return None


class AceptacionLegalMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        """Runs after URL resolution: compare by ``view_name``, no ``reverse()``."""
        if not self._debe_aceptar(request):
            return None
        destino = reverse("usuarios:aceptar_legal")
        if request.method in METODOS_SEGUROS:
            siguiente = request.get_full_path()
        else:
            # Nunca a la URL del POST (no se repite por GET ni se ejecuta acá).
            siguiente = _referer_seguro(request)
        if siguiente:
            return redirect(f"{destino}?{urlencode({'next': siguiente})}")
        return redirect(destino)

    def _debe_aceptar(self, request):
        if not getattr(settings, "LEGAL_PEDIR_ACEPTACION", True):
            return False
        usuario = getattr(request, "user", None)
        if usuario is None or not usuario.is_authenticated:
            return False
        prefijo = _prefijo_estaticos()
        if prefijo and request.path_info.startswith(prefijo):
            return False
        if _vista_exenta(getattr(request, "resolver_match", None)):
            return False
        clave = clave_sesion(usuario)
        if request.session.get(SESION_VERSIONES_ACEPTADAS) == clave:
            return False
        if acepto_vigentes(usuario):
            request.session[SESION_VERSIONES_ACEPTADAS] = clave
            return False
        return True
