"""Cliente de Mercado Pago de las suscripciones Pro (cuenta de Psiquito).

Las suscripciones se cobran en la cuenta de MP **de Psiquito**, nunca en la
de un profesional: todas las llamadas de este módulo usan
``token_psiquito()``. Mismas reglas que ``pagos.mp``:

- Si ``MP_HABILITADO`` está apagado no se llama a MP:
  ``ErrorMPPermanente("Cobros deshabilitados")``.
- Errores traducidos a ``ErrorMPTransitorio`` (timeout, red, 429, 5xx) o
  ``ErrorMPPermanente`` (otros 4xx), las mismas clases que ``pagos.mp``
  (el webhook las trata igual). Nada de las excepciones de ``requests`` se
  encadena ni se loguea más allá del nombre de su clase.
- Logs y mensajes con el código HTTP y, como mucho, el ``message`` corto de
  MP truncado y sin credenciales. Nunca el token, headers ni el body.
- Las respuestas se reducen a los campos que usa la app (nada de payer ni
  tarjeta).

Se usa ``requests`` directo (no el SDK): son cinco endpoints simples y así
el token va solo en el header de cada llamada.

Token: ``MP_PSIQUITO_ACCESS_TOKEN`` si está definido; si no, uno pedido con
``grant_type=client_credentials`` (``MP_CLIENT_ID``/``MP_CLIENT_SECRET``: la
cuenta dueña de la aplicación) y guardado en memoria del proceso (no en la
cache de Django, para que no termine en un backend compartido) hasta poco
antes de que venza. Si MP responde 401 con ese token, se descarta y se pide
otro una vez.
"""

import logging
import threading
import time

import requests
from django.conf import settings

from pagos.logging_filters import OCULTO, ocultar_secretos
from pagos.mp import (
    MENSAJE_DESHABILITADO,
    ErrorMP,
    ErrorMPPermanente,
    ErrorMPTransitorio,
    a_float_centavos,
)

__all__ = [
    "ErrorMP",
    "ErrorMPPermanente",
    "ErrorMPTransitorio",
    "cancelar_preapproval",
    "crear_preapproval",
    "modificar_monto",
    "obtener_authorized_payment",
    "obtener_preapproval",
    "token_psiquito",
]

logger = logging.getLogger("planes")

URL_API = "https://api.mercadopago.com"
URL_OAUTH = f"{URL_API}/oauth/token"
TIMEOUT_SEGUNDOS = 10.0
MAX_TEXTO_ERROR = 80
# El token de client_credentials se renueva este margen antes de vencer.
MARGEN_TOKEN_SEGUNDOS = 10 * 60
# Si MP no informa ``expires_in`` (o es inválido), se guarda por esto.
VIGENCIA_TOKEN_POR_DEFECTO = 6 * 60 * 60
MENSAJE_SIN_CREDENCIALES = "Falta la cuenta de Mercado Pago de Psiquito."

CAMPOS_PREAPPROVAL = (
    "id",
    "status",
    "external_reference",
    "init_point",
    "next_payment_date",
    "last_modified",
    "date_created",
)

_token_cache = {"token": None, "vence": 0.0}
_token_lock = threading.Lock()


def _verificar_habilitado():
    if not settings.MP_HABILITADO:
        raise ErrorMPPermanente(MENSAJE_DESHABILITADO)


def _texto_corto(cuerpo, secreto=None):
    """Short ``message``/``error`` of an MP error body, redacted and truncated."""
    if not isinstance(cuerpo, dict):
        return ""
    for clave in ("message", "error"):
        valor = cuerpo.get(clave)
        if isinstance(valor, str) and valor.strip():
            valor = valor.strip()
            if secreto:
                valor = valor.replace(secreto, OCULTO)
            return ocultar_secretos(valor)[:MAX_TEXTO_ERROR]
    return ""


def _error_por_status(status, cuerpo, operacion, secreto=None):
    texto = _texto_corto(cuerpo, secreto)
    mensaje = f"Mercado Pago respondió {status} al {operacion}"
    if texto:
        mensaje = f"{mensaje} ({texto})"
    transitorio = not status or status == 429 or status >= 500
    clase = ErrorMPTransitorio if transitorio else ErrorMPPermanente
    logger.warning("%s.", mensaje)
    return clase(mensaje, status=status)


def _cuerpo_json(respuesta):
    try:
        return respuesta.json()
    except ValueError:
        return None


def _http(metodo, url, operacion, **kwargs):
    """``requests.request`` translating network errors (never chained)."""
    try:
        return requests.request(metodo, url, timeout=TIMEOUT_SEGUNDOS, **kwargs)
    except requests.RequestException as exc:
        logger.warning(
            "Error de red al %s con Mercado Pago (%s).", operacion, type(exc).__name__
        )
        raise ErrorMPTransitorio(f"Mercado Pago no respondió al {operacion}.") from None


# --- Token de la cuenta de Psiquito ---


def _pedir_token_client_credentials():
    """``(token, segundos)`` from ``/oauth/token`` with client_credentials."""
    if not (settings.MP_CLIENT_ID and settings.MP_CLIENT_SECRET):
        raise ErrorMPPermanente(MENSAJE_SIN_CREDENCIALES)
    operacion = "pedir el token de Psiquito"
    respuesta = _http(
        "POST",
        URL_OAUTH,
        operacion,
        json={
            "client_id": settings.MP_CLIENT_ID,
            "client_secret": settings.MP_CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
    )
    cuerpo = _cuerpo_json(respuesta)
    if not 200 <= respuesta.status_code < 300:
        raise _error_por_status(respuesta.status_code, cuerpo, operacion)
    token = cuerpo.get("access_token") if isinstance(cuerpo, dict) else None
    if not isinstance(token, str) or not token.strip():
        logger.error("Mercado Pago no devolvió el token de Psiquito.")
        raise ErrorMPTransitorio("Mercado Pago no devolvió el token de Psiquito.")
    expires_in = cuerpo.get("expires_in")
    if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in <= 0:
        expires_in = VIGENCIA_TOKEN_POR_DEFECTO
    return token.strip(), expires_in


def token_psiquito():
    """Access token of Psiquito's MP account (the one that charges Pro).

    ``MP_PSIQUITO_ACCESS_TOKEN`` if defined; else a client_credentials
    token kept in memory until ``MARGEN_TOKEN_SEGUNDOS`` before it expires.
    """
    if settings.MP_PSIQUITO_ACCESS_TOKEN:
        return settings.MP_PSIQUITO_ACCESS_TOKEN
    with _token_lock:
        ahora = time.monotonic()
        if _token_cache["token"] and ahora < _token_cache["vence"]:
            return _token_cache["token"]
        token, segundos = _pedir_token_client_credentials()
        _token_cache["token"] = token
        _token_cache["vence"] = ahora + max(segundos - MARGEN_TOKEN_SEGUNDOS, 60)
        return token


def olvidar_token():
    """Drop the cached client_credentials token (MP rejected it, or tests)."""
    with _token_lock:
        _token_cache["token"] = None
        _token_cache["vence"] = 0.0


def _llamar(metodo, ruta, operacion, json=None, clave_idempotencia=None):
    """Call ``URL_API + ruta`` with Psiquito's token; return the JSON dict (2xx only).

    A 401 with a cached client_credentials token drops it and retries once
    with a new one.
    """
    _verificar_habilitado()
    for intento in (1, 2):
        token = token_psiquito()
        headers = {"Authorization": f"Bearer {token}"}
        if clave_idempotencia:
            headers["X-Idempotency-Key"] = str(clave_idempotencia)[:64]
        respuesta = _http(
            metodo, f"{URL_API}{ruta}", operacion, json=json, headers=headers
        )
        if (
            respuesta.status_code == 401
            and intento == 1
            and not settings.MP_PSIQUITO_ACCESS_TOKEN
        ):
            olvidar_token()
            continue
        break
    cuerpo = _cuerpo_json(respuesta)
    if not 200 <= respuesta.status_code < 300:
        raise _error_por_status(respuesta.status_code, cuerpo, operacion, token)
    if not isinstance(cuerpo, dict):
        raise ErrorMPTransitorio(f"Respuesta inesperada de Mercado Pago al {operacion}.")
    return cuerpo


def _reducir_preapproval(cuerpo, operacion, preapproval_id=None):
    if preapproval_id is not None and str(cuerpo.get("id")) != str(preapproval_id):
        logger.error("Mercado Pago devolvió otra suscripción que la pedida al %s.", operacion)
        raise ErrorMPPermanente("Mercado Pago devolvió otra suscripción que la pedida.")
    datos = {campo: cuerpo.get(campo) for campo in CAMPOS_PREAPPROVAL}
    recurrencia = cuerpo.get("auto_recurring")
    recurrencia = recurrencia if isinstance(recurrencia, dict) else {}
    datos["transaction_amount"] = recurrencia.get("transaction_amount")
    datos["currency_id"] = recurrencia.get("currency_id")
    # Señales de que el preapproval llegó a autorizarse (ver
    # ``services._hubo_autorizacion``). De la tarjeta solo si hay una cargada
    # (nunca su id); de ``summarized`` la cantidad de cobros y la fecha del último.
    resumen = cuerpo.get("summarized")
    resumen = resumen if isinstance(resumen, dict) else {}
    datos["cobros_realizados"] = resumen.get("charged_quantity")
    datos["fecha_ultimo_cobro"] = resumen.get("last_charged_date")
    datos["con_medio_de_pago"] = bool(cuerpo.get("card_id"))
    return datos


def crear_preapproval(datos, clave_idempotencia):
    """``POST /preapproval`` (subscription without plan, status "pending").

    Returns the reduced preapproval (``CAMPOS_PREAPPROVAL`` plus
    ``transaction_amount``/``currency_id``); ``id`` and ``init_point`` are
    guaranteed.
    """
    operacion = "crear la suscripción"
    cuerpo = _llamar("POST", "/preapproval", operacion, json=datos,
                     clave_idempotencia=clave_idempotencia)
    resultado = _reducir_preapproval(cuerpo, operacion)
    if not resultado["id"] or not resultado["init_point"]:
        raise ErrorMPTransitorio("Mercado Pago no devolvió el link de la suscripción.")
    resultado["id"] = str(resultado["id"])
    return resultado


def obtener_preapproval(preapproval_id):
    """``GET /preapproval/{id}`` reduced. 404 (unknown) is permanent."""
    operacion = "consultar la suscripción"
    cuerpo = _llamar("GET", f"/preapproval/{preapproval_id}", operacion)
    return _reducir_preapproval(cuerpo, operacion, preapproval_id)


def modificar_monto(preapproval_id, monto):
    """Change the monthly amount (``auto_recurring.transaction_amount``, ARS)."""
    operacion = "modificar el monto de la suscripción"
    cuerpo = _llamar(
        "PUT",
        f"/preapproval/{preapproval_id}",
        operacion,
        json={
            "auto_recurring": {
                "transaction_amount": a_float_centavos(monto),
                "currency_id": "ARS",
            }
        },
    )
    return _reducir_preapproval(cuerpo, operacion, preapproval_id)


def cancelar_preapproval(preapproval_id):
    """``PUT /preapproval/{id}`` with status "cancelled" (final in MP)."""
    operacion = "cancelar la suscripción"
    cuerpo = _llamar(
        "PUT", f"/preapproval/{preapproval_id}", operacion, json={"status": "cancelled"}
    )
    return _reducir_preapproval(cuerpo, operacion, preapproval_id)


def obtener_authorized_payment(authorized_payment_id):
    """``GET /authorized_payments/{id}`` (one monthly charge), reduced.

    Returns ``id``, ``preapproval_id``, ``status`` (of the charge:
    scheduled, processed, recycling, cancelled), ``last_modified``,
    ``date_created``, ``transaction_amount`` and ``payment`` reduced to
    ``id``/``status``/``status_detail`` (never card data).
    """
    operacion = "consultar el cobro de la suscripción"
    cuerpo = _llamar("GET", f"/authorized_payments/{authorized_payment_id}", operacion)
    if str(cuerpo.get("id")) != str(authorized_payment_id):
        logger.error("Mercado Pago devolvió otro cobro que el consultado.")
        raise ErrorMPPermanente("Mercado Pago devolvió otro cobro que el consultado.")
    pago = cuerpo.get("payment")
    pago = pago if isinstance(pago, dict) else {}
    return {
        "id": cuerpo.get("id"),
        "preapproval_id": cuerpo.get("preapproval_id"),
        "status": cuerpo.get("status"),
        "last_modified": cuerpo.get("last_modified"),
        "date_created": cuerpo.get("date_created"),
        "transaction_amount": cuerpo.get("transaction_amount"),
        "payment": {
            "id": pago.get("id"),
            "status": pago.get("status"),
            "status_detail": pago.get("status_detail"),
        },
    }
