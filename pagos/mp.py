"""Cliente de Mercado Pago: el ÚNICO módulo que toca el SDK ``mercadopago``.

Todo lo demás (services, vistas, tests) pasa por estas funciones. Reglas:

- Modelo marketplace: las funciones de cobro (preferencia, consulta,
  búsqueda, devolución) reciben el ``access_token`` de la cuenta del
  profesional (``pagos.cuentas.token_de``) y lo mandan SOLO en las
  opciones de esa llamada (``RequestOptions``); el cliente del SDK no lleva
  ningún token propio. El token nunca se loguea ni va en una excepción.
- Si ``MP_HABILITADO`` está apagado, ninguna función de cobro llama al SDK:
  lanzan ``ErrorMPPermanente("Cobros deshabilitados")``. Las de OAuth
  (``intercambiar_codigo``, ``renovar_token``, ``perfil_usuario``) dependen en cambio de
  ``MP_MARKETPLACE_CONFIGURADO``.
- Los errores se traducen a ``ErrorMPTransitorio`` (timeout, red, 429, 5xx:
  conviene reintentar más tarde) o ``ErrorMPPermanente`` (otros 4xx).
- Los mensajes de las excepciones y los logs llevan solo el código HTTP y,
  como mucho, el ``error``/``message`` corto de MP truncado. NUNCA el token,
  los headers ni el body completo. Las excepciones del SDK o de ``requests``
  no se encadenan (``from None``) para que su texto no termine en un log.
- Las respuestas se reducen a los campos que usa la app: nada de payer,
  tarjeta ni el payload.
"""

import logging
import warnings
from decimal import ROUND_HALF_UP, Decimal

import mercadopago
import requests
from django.conf import settings
from mercadopago.config import RequestOptions
from mercadopago.errors import MercadoPagoError

from .logging_filters import OCULTO, ocultar_secretos

logger = logging.getLogger("pagos")

# Timeout por request (segundos). El default del SDK es 60: demasiado para
# alguien esperando frente a la pantalla de pago.
TIMEOUT_SEGUNDOS = 10.0
# Reintentos automáticos del SDK (urllib3) ante 429/5xx. Pocos: preferimos
# avisarle al paciente que pruebe en unos minutos antes que colgar la vista.
REINTENTOS = 1
# Largo máximo del texto de error de MP que se guarda en una excepción.
MAX_TEXTO_ERROR = 80

CENTAVOS = Decimal("0.01")

MENSAJE_DESHABILITADO = "Cobros deshabilitados"
MENSAJE_SIN_TOKEN = "Falta el token de la cuenta de Mercado Pago."

# Campos de un pago que se devuelven (``obtener_pago``).
CAMPOS_PAGO = (
    "id",
    "status",
    "status_detail",
    "transaction_amount",
    "currency_id",
    "external_reference",
    "date_last_updated",
    "date_approved",
    "transaction_amount_refunded",
    # Cuenta de MP que cobró: tiene que ser la del profesional del turno.
    "collector_id",
)
CAMPOS_REEMBOLSO = ("id", "amount", "status")


class ErrorMP(Exception):
    """Base error of a Mercado Pago call (message never carries secrets).

    ``codigo`` is a short code chosen by us (e.g. ``"invalid_grant"``) when
    the caller has to tell a specific error apart; ``None`` otherwise.
    """

    def __init__(self, mensaje, status=None, codigo=None):
        self.status = status
        self.codigo = codigo
        super().__init__(mensaje)


class ErrorMPTransitorio(ErrorMP):
    """Timeout, network error, 429 or 5xx: retrying later may work."""


class ErrorMPPermanente(ErrorMP):
    """Any other 4xx (or payments disabled): retrying will not help."""


def a_float_centavos(monto):
    """``monto`` (Decimal, str or number) rounded half-up to cents, as float.

    The JSON body needs a number: the float comes from the already
    quantized Decimal, so it is the closest float to an exact cents value.
    """
    return float(Decimal(str(monto)).quantize(CENTAVOS, rounding=ROUND_HALF_UP))


def _sdk():
    """A new SDK client without a token of its own.

    The SDK insists on a token string; ``"-"`` is only a placeholder; every
    call passes the seller's token in its ``RequestOptions`` (``_opciones``),
    which is what the SDK uses.
    """
    return mercadopago.SDK("-")


def _verificar_token(access_token):
    """The seller's token must be a non-empty string (never echoed)."""
    if not isinstance(access_token, str) or not access_token.strip():
        raise ErrorMPPermanente(MENSAJE_SIN_TOKEN)


def _opciones(access_token, clave_idempotencia=None):
    """Per-call options: the seller's token, short timeout, few retries, idempotency key."""
    opciones = RequestOptions(
        access_token=access_token,
        connection_timeout=TIMEOUT_SEGUNDOS,
        max_retries=REINTENTOS,
    )
    if clave_idempotencia:
        # El SDK genera una clave al azar por request; la nuestra la pisa
        # (``custom_headers`` se aplica después). Máximo 64 caracteres.
        opciones.custom_headers = {"x-idempotency-key": str(clave_idempotencia)}
    return opciones


def _verificar_habilitado():
    if not settings.MP_HABILITADO:
        raise ErrorMPPermanente(MENSAJE_DESHABILITADO)


def _texto_corto(cuerpo, secreto=None):
    """Short ``error``/``message`` of an MP error body, truncated (or ``""``).

    ``secreto`` (the seller's token used in the call) is redacted too: it is
    not in the settings, so the logging filter would not know it.
    """
    if not isinstance(cuerpo, dict):
        return ""
    for clave in ("error", "message"):
        valor = cuerpo.get(clave)
        if isinstance(valor, str) and valor.strip():
            # Por si MP repitiera una credencial en el mensaje.
            valor = valor.strip()
            if secreto:
                valor = valor.replace(secreto, OCULTO)
            return ocultar_secretos(valor)[:MAX_TEXTO_ERROR]
    return ""


def _error_por_status(status, cuerpo, operacion, secreto=None):
    """``ErrorMPTransitorio``/``ErrorMPPermanente`` for an HTTP error status."""
    texto = _texto_corto(cuerpo, secreto)
    mensaje = f"Mercado Pago respondió {status} al {operacion}"
    if texto:
        mensaje = f"{mensaje} ({texto})"
    transitorio = not status or status == 429 or status >= 500
    clase = ErrorMPTransitorio if transitorio else ErrorMPPermanente
    logger.warning("%s.", mensaje)
    codigo = CODIGO_INVALID_GRANT if _es_invalid_grant(status, cuerpo) else None
    return clase(mensaje, status=status, codigo=codigo)


def _es_invalid_grant(status, cuerpo):
    """A 400/401 whose ``error`` or ``message`` says ``invalid_grant`` (OAuth)."""
    if status not in (400, 401) or not isinstance(cuerpo, dict):
        return False
    return any(
        isinstance(cuerpo.get(clave), str) and "invalid_grant" in cuerpo[clave].lower()
        for clave in ("error", "message")
    )


def _llamar(operacion, funcion, secreto=None):
    """Run an SDK call and return its ``response`` dict (2xx only).

    Network errors and timeouts (``requests``), the SDK's typed errors and
    non-2xx statuses are translated; nothing of the original exception is
    chained or logged beyond its class name. ``secreto``: the token used in
    the call, redacted from MP's error text.
    """
    try:
        resultado = funcion()
    except requests.RequestException as exc:
        logger.warning(
            "Error de red al %s con Mercado Pago (%s).", operacion, type(exc).__name__
        )
        raise ErrorMPTransitorio(
            f"Mercado Pago no respondió al {operacion}."
        ) from None
    except MercadoPagoError as exc:
        raise _error_por_status(
            getattr(exc, "status_code", 0) or 0, None, operacion
        ) from None
    except Exception as exc:  # noqa: BLE001 - frontera con el SDK
        # Cualquier otra sorpresa del SDK no puede terminar en un 500 ni
        # filtrar su texto: se trata como transitoria.
        logger.warning(
            "Error inesperado al %s con Mercado Pago (%s).", operacion, type(exc).__name__
        )
        raise ErrorMPTransitorio(
            f"Error inesperado al {operacion} con Mercado Pago."
        ) from None
    if not isinstance(resultado, dict):
        raise ErrorMPTransitorio(f"Respuesta inesperada de Mercado Pago al {operacion}.")
    status = resultado.get("status") or 0
    cuerpo = resultado.get("response")
    if not 200 <= status < 300:
        raise _error_por_status(status, cuerpo, operacion, secreto)
    if not isinstance(cuerpo, dict):
        raise ErrorMPTransitorio(f"Respuesta inesperada de Mercado Pago al {operacion}.")
    return cuerpo


def crear_preferencia(datos, clave_idempotencia, *, access_token):
    """Create a Checkout Pro preference; return ``(preference_id, init_point)``.

    ``access_token`` is the professional's (the seller's): the payment goes
    to that account.

    Always ``init_point``, also in the "prueba" environment, even if the
    response carries ``sandbox_init_point``: Mercado Pago's current Checkout
    Pro docs ("Probar la integración",
    https://www.mercadopago.com.ar/developers/es/docs/checkout-pro/integration-test)
    test the flow by opening ``init_point`` while logged in as a *test
    buyer* of the test seller whose credentials created the preference;
    ``sandbox_init_point`` is the legacy sandbox flow.
    """
    _verificar_habilitado()
    _verificar_token(access_token)
    sdk = _sdk()

    def _crear():
        # El SDK marca ``notification_url`` como deprecado (prefiere el webhook
        # configurado en el panel de MP), pero sigue funcionando y nos deja
        # fijar la URL por preferencia sin tocar el panel. Silenciamos solo
        # ese aviso.
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message="notification_url is deprecated",
                category=DeprecationWarning,
            )
            return sdk.preference().create(datos, _opciones(access_token, clave_idempotencia))

    cuerpo = _llamar("crear la preferencia", _crear, access_token)
    preference_id = cuerpo.get("id")
    init_point = cuerpo.get("init_point")
    if not preference_id or not init_point:
        raise ErrorMPTransitorio("Mercado Pago no devolvió el link de pago.")
    return str(preference_id), str(init_point)


def obtener_pago(payment_id, *, access_token):
    """Reduced data of a payment (``CAMPOS_PAGO`` only). 404 is permanent.

    Asked with the seller's ``access_token``: MP answers 404 for a payment
    of another account. A response for another payment id than
    ``payment_id`` raises ``ErrorMPPermanente`` (its data is never applied).
    """
    _verificar_habilitado()
    _verificar_token(access_token)
    sdk = _sdk()
    cuerpo = _llamar(
        "consultar el pago", lambda: sdk.payment().get(payment_id, _opciones(access_token)),
        access_token,
    )
    if str(cuerpo.get("id")) != str(payment_id):
        # Nunca aplicar los datos de otro pago que el pedido.
        logger.error("Mercado Pago devolvió otro pago que el consultado (%s).", payment_id)
        raise ErrorMPPermanente("Mercado Pago devolvió otro pago que el consultado.")
    return {campo: cuerpo.get(campo) for campo in CAMPOS_PAGO}


# Tope de pagos que trae ``buscar_pagos`` (los más recientes primero). Una
# reserva tiene uno o, con reintentos tras rechazos, unos pocos.
MAX_PAGOS_BUSQUEDA = 30


def buscar_pagos(external_reference, *, access_token):
    """Payments with this ``external_reference`` (newest first), reduced.

    Each one carries ``CAMPOS_PAGO`` only. Searched with the seller's
    ``access_token`` (only that account's payments). For the rescue
    reconciliation (``reconciliar_pagos``): finds payments whose
    notification was lost.
    """
    _verificar_habilitado()
    _verificar_token(access_token)
    sdk = _sdk()
    filtros = {
        "external_reference": str(external_reference),
        "sort": "date_created",
        "criteria": "desc",
        "limit": MAX_PAGOS_BUSQUEDA,
    }
    cuerpo = _llamar(
        "buscar los pagos", lambda: sdk.payment().search(filtros, _opciones(access_token)),
        access_token,
    )
    resultados = cuerpo.get("results")
    if not isinstance(resultados, list):
        raise ErrorMPTransitorio("Respuesta inesperada de Mercado Pago al buscar los pagos.")
    return [
        {campo: resultado.get(campo) for campo in CAMPOS_PAGO}
        for resultado in resultados
        if isinstance(resultado, dict)
    ]


def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
    """Refund a payment: in full without ``monto``, partially with it.

    ``access_token`` must be the one of the account that collected the
    payment. ``monto`` (``Decimal`` or number) is sent as a float of the
    value rounded to cents. Returns the refund's ``id``, ``amount`` and
    ``status``.
    """
    _verificar_habilitado()
    _verificar_token(access_token)
    sdk = _sdk()
    datos = None
    if monto is not None:
        datos = {"amount": a_float_centavos(monto)}
    cuerpo = _llamar(
        "devolver el pago",
        lambda: sdk.refund().create(
            payment_id, datos, _opciones(access_token, clave_idempotencia)
        ),
        access_token,
    )
    return {campo: cuerpo.get(campo) for campo in CAMPOS_REEMBOLSO}


def token_sigue_valido(access_token):
    """Whether Mercado Pago still accepts ``access_token`` (``GET /users/me``).

    ``True``: it answered 2xx. ``False``: 401/403 (revoked or expired: the
    account has to be linked again). ``None``: anything else (network,
    429, 5xx or another 4xx): nothing can be concluded now. Never raises
    for MP errors and never logs the token. Needs ``MP_HABILITADO``.
    """
    _verificar_habilitado()
    _verificar_token(access_token)
    sdk = _sdk()
    try:
        _llamar(
            "verificar la cuenta", lambda: sdk.user().get(_opciones(access_token)), access_token
        )
    except ErrorMPPermanente as exc:
        if exc.status in (401, 403):
            return False
        return None
    except ErrorMPTransitorio:
        return None
    return True


# --- OAuth (marketplace): vincular y renovar la cuenta de cada profesional ---

MENSAJE_MARKETPLACE_NO_CONFIGURADO = "Vinculación de cuentas de Mercado Pago no configurada"
# Códigos propios (``ErrorMP.codigo``) de los errores de OAuth.
CODIGO_NO_CONFIGURADO = "no_configurado"
# MP rechazó el refresh token (vencido, revocado o ya usado): la cuenta
# tiene que volver a vincularse.
CODIGO_INVALID_GRANT = "invalid_grant"
# La respuesta del canje no trae refresh token (p. ej. la aplicación de MP no
# tiene el permiso offline_access).
CODIGO_SIN_REFRESH_TOKEN = "sin_refresh_token"
CODIGO_RESPUESTA_INCOMPLETA = "respuesta_incompleta"
# Vigencia del access token según la documentación de MP (180 días), por si
# la respuesta no trae ``expires_in``.
EXPIRES_IN_POR_DEFECTO = 180 * 24 * 60 * 60
# Largo máximo de ``user_id`` (``CuentaMercadoPago.mp_user_id``).
MAX_USER_ID = 32


def _sdk_oauth():
    """SDK client for ``/oauth/token`` (credentials go in the body).

    The SDK insists on a bearer token; ``_opciones_oauth`` removes the
    ``Authorization`` header, so the client secret is only a placeholder
    here and travels just in the body, as in Mercado Pago's OAuth docs.
    """
    return mercadopago.SDK(settings.MP_CLIENT_SECRET or "-")


def _opciones_oauth():
    """Options for the token endpoint: short timeout and NO automatic retries.

    The authorization code is single-use and the refresh token rotates: a
    blind retry after a lost response would send an already-used value and
    get ``invalid_grant``. ``Authorization: None`` makes ``requests`` drop
    the header the SDK always adds.
    """
    opciones = RequestOptions(connection_timeout=TIMEOUT_SEGUNDOS, max_retries=0)
    opciones.custom_headers = {"Authorization": None}
    return opciones


def _verificar_marketplace():
    if not settings.MP_MARKETPLACE_CONFIGURADO:
        raise ErrorMPPermanente(
            MENSAJE_MARKETPLACE_NO_CONFIGURADO, codigo=CODIGO_NO_CONFIGURADO
        )


def _datos_token(cuerpo, operacion):
    """Validated, reduced token response (only the fields the app uses).

    Raises ``ErrorMPPermanente`` (with ``codigo``) when ``access_token``,
    ``refresh_token`` or ``user_id`` are missing; the message names the
    missing field, never a value.
    """
    access_token = cuerpo.get("access_token")
    refresh_token = cuerpo.get("refresh_token")
    user_id = cuerpo.get("user_id")
    if not isinstance(access_token, str) or not access_token.strip():
        logger.error("Mercado Pago no devolvió el access token al %s.", operacion)
        raise ErrorMPPermanente(
            f"Mercado Pago no devolvió el access token al {operacion}.",
            codigo=CODIGO_RESPUESTA_INCOMPLETA,
        )
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        logger.error(
            "Mercado Pago no devolvió el refresh token al %s (¿falta el permiso "
            "offline_access en la aplicación?).",
            operacion,
        )
        raise ErrorMPPermanente(
            f"Mercado Pago no devolvió el refresh token al {operacion}.",
            codigo=CODIGO_SIN_REFRESH_TOKEN,
        )
    if isinstance(user_id, bool) or not isinstance(user_id, (int, str)):
        user_id = ""
    user_id = str(user_id).strip()
    if not user_id.isdigit() or len(user_id) > MAX_USER_ID:
        logger.error("Mercado Pago no devolvió un user_id válido al %s.", operacion)
        raise ErrorMPPermanente(
            f"Mercado Pago no devolvió el usuario al {operacion}.",
            codigo=CODIGO_RESPUESTA_INCOMPLETA,
        )
    expires_in = cuerpo.get("expires_in")
    if isinstance(expires_in, bool) or not str(expires_in).strip().isdigit():
        expires_in = 0
    if int(expires_in) <= 0:
        logger.warning(
            "Mercado Pago no devolvió expires_in al %s: se asumen 180 días.", operacion
        )
        expires_in = EXPIRES_IN_POR_DEFECTO
    live_mode = cuerpo.get("live_mode")
    return {
        "access_token": access_token.strip(),
        "refresh_token": refresh_token.strip(),
        "user_id": user_id,
        "expires_in": int(expires_in),
        # None si MP no lo informa: quien llama decide (la vinculación consulta
        # ``perfil_usuario``).
        "live_mode": live_mode if isinstance(live_mode, bool) else None,
        "scope": cuerpo.get("scope") if isinstance(cuerpo.get("scope"), str) else "",
    }


def intercambiar_codigo(code, code_verifier, redirect_uri):
    """Exchange an OAuth authorization ``code`` (PKCE) for the seller's tokens.

    Returns ``access_token``, ``refresh_token``, ``user_id`` (digits, as
    str), ``expires_in`` (seconds), ``live_mode`` (bool or ``None``) and
    ``scope``. ``redirect_uri`` must be exactly the one used in the
    authorization URL. ``test_token`` asks for test credentials in the
    "prueba" environment. Needs ``MP_MARKETPLACE_CONFIGURADO`` (not
    ``MP_HABILITADO``). The code is single-use: never retried.
    """
    _verificar_marketplace()
    sdk = _sdk_oauth()
    datos = {
        "client_id": settings.MP_CLIENT_ID,
        "client_secret": settings.MP_CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "test_token": "true" if settings.MP_ENTORNO == "prueba" else "false",
    }
    operacion = "vincular la cuenta"
    cuerpo = _llamar(operacion, lambda: sdk.oauth().create(datos, _opciones_oauth()))
    return _datos_token(cuerpo, operacion)


def renovar_token(refresh_token):
    """Get new tokens with ``refresh_token`` (which Mercado Pago rotates).

    Same return value as ``intercambiar_codigo``: the caller MUST store the
    new refresh token. A 400/401 with ``invalid_grant`` (refresh token
    expired, revoked or already used) raises ``ErrorMPPermanente`` with
    ``codigo == CODIGO_INVALID_GRANT``: the account has to be linked again.
    Never retried automatically (the token rotates).
    """
    _verificar_marketplace()
    sdk = _sdk_oauth()
    datos = {
        "client_id": settings.MP_CLIENT_ID,
        "client_secret": settings.MP_CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    operacion = "renovar el token"
    cuerpo = _llamar(operacion, lambda: sdk.oauth().refresh(datos, _opciones_oauth()))
    return _datos_token(cuerpo, operacion)


# Etiqueta de ``/users/me`` de los usuarios de prueba de MP. NO está en la
# documentación de MP: se usa solo como respaldo cuando el canje no trae
# ``live_mode`` o lo trae en ``true`` (ver ``cuentas._validar_tipo_de_cuenta``).
TAG_USUARIO_DE_PRUEBA = "test_user"


def perfil_usuario(access_token):
    """``{"id": <digits as str>, "es_prueba": bool}`` of the seller (``GET /users/me``).

    Asked with the seller's ``access_token`` just obtained in the link.
    ``es_prueba`` is whether ``tags`` contains ``"test_user"`` (undocumented
    by Mercado Pago; missing or non-list ``tags`` -> ``False``). Nothing
    else of the profile is returned. An ``id`` that is not digits raises
    ``ErrorMPPermanente`` (``CODIGO_RESPUESTA_INCOMPLETA``). Same error
    translation as the other calls; the token never ends up in a message.
    Needs ``MP_MARKETPLACE_CONFIGURADO`` (it is part of the link, not of
    charging).
    """
    _verificar_marketplace()
    _verificar_token(access_token)
    sdk = _sdk()
    operacion = "consultar el perfil de la cuenta"
    cuerpo = _llamar(
        operacion, lambda: sdk.user().get(_opciones(access_token)), access_token
    )
    user_id = cuerpo.get("id")
    if isinstance(user_id, bool) or not isinstance(user_id, (int, str)):
        user_id = ""
    user_id = str(user_id).strip()
    if not user_id.isdigit() or len(user_id) > MAX_USER_ID:
        logger.error("Mercado Pago no devolvió un id válido al %s.", operacion)
        raise ErrorMPPermanente(
            f"Mercado Pago no devolvió el usuario al {operacion}.",
            codigo=CODIGO_RESPUESTA_INCOMPLETA,
        )
    tags = cuerpo.get("tags")
    es_prueba = isinstance(tags, list) and TAG_USUARIO_DE_PRUEBA in tags
    return {"id": user_id, "es_prueba": es_prueba}
