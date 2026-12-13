"""Cliente de Mercado Pago: el ÚNICO módulo que toca el SDK ``mercadopago``.

Todo lo demás (services, vistas, tests) pasa por estas funciones. Reglas:

- Si ``MP_HABILITADO`` está apagado, ninguna función llama al SDK: lanzan
  ``ErrorMPPermanente("Cobros deshabilitados")``.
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

from .logging_filters import ocultar_secretos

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
)
CAMPOS_REEMBOLSO = ("id", "amount", "status")


class ErrorMP(Exception):
    """Base error of a Mercado Pago call (message never carries secrets)."""

    def __init__(self, mensaje, status=None):
        self.status = status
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
    """A new SDK client with the configured access token."""
    return mercadopago.SDK(settings.MP_ACCESS_TOKEN)


def _opciones(clave_idempotencia=None):
    """Per-call request options: short timeout, few retries, idempotency key."""
    opciones = RequestOptions(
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


def _texto_corto(cuerpo):
    """Short ``error``/``message`` of an MP error body, truncated (or ``""``)."""
    if not isinstance(cuerpo, dict):
        return ""
    for clave in ("error", "message"):
        valor = cuerpo.get(clave)
        if isinstance(valor, str) and valor.strip():
            # Por si MP repitiera una credencial en el mensaje.
            return ocultar_secretos(valor.strip())[:MAX_TEXTO_ERROR]
    return ""


def _error_por_status(status, cuerpo, operacion):
    """``ErrorMPTransitorio``/``ErrorMPPermanente`` for an HTTP error status."""
    texto = _texto_corto(cuerpo)
    mensaje = f"Mercado Pago respondió {status} al {operacion}"
    if texto:
        mensaje = f"{mensaje} ({texto})"
    transitorio = not status or status == 429 or status >= 500
    clase = ErrorMPTransitorio if transitorio else ErrorMPPermanente
    logger.warning("%s.", mensaje)
    return clase(mensaje, status=status)


def _llamar(operacion, funcion):
    """Run an SDK call and return its ``response`` dict (2xx only).

    Network errors and timeouts (``requests``), the SDK's typed errors and
    non-2xx statuses are translated; nothing of the original exception is
    chained or logged beyond its class name.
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
        raise _error_por_status(status, cuerpo, operacion)
    if not isinstance(cuerpo, dict):
        raise ErrorMPTransitorio(f"Respuesta inesperada de Mercado Pago al {operacion}.")
    return cuerpo


def crear_preferencia(datos, clave_idempotencia):
    """Create a Checkout Pro preference; return ``(preference_id, init_point)``.

    Always ``init_point``, also in the "prueba" environment, even if the
    response carries ``sandbox_init_point``: Mercado Pago's current Checkout
    Pro docs ("Probar la integración",
    https://www.mercadopago.com.ar/developers/es/docs/checkout-pro/integration-test)
    test the flow by opening ``init_point`` while logged in as a *test
    buyer* of the test seller whose credentials created the preference;
    ``sandbox_init_point`` is the legacy sandbox flow.
    """
    _verificar_habilitado()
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
            return sdk.preference().create(datos, _opciones(clave_idempotencia))

    cuerpo = _llamar("crear la preferencia", _crear)
    preference_id = cuerpo.get("id")
    init_point = cuerpo.get("init_point")
    if not preference_id or not init_point:
        raise ErrorMPTransitorio("Mercado Pago no devolvió el link de pago.")
    return str(preference_id), str(init_point)


def obtener_pago(payment_id):
    """Reduced data of a payment (``CAMPOS_PAGO`` only). 404 is permanent.

    A response for another payment id than ``payment_id`` raises
    ``ErrorMPPermanente`` (its data is never applied).
    """
    _verificar_habilitado()
    sdk = _sdk()
    cuerpo = _llamar(
        "consultar el pago", lambda: sdk.payment().get(payment_id, _opciones())
    )
    if str(cuerpo.get("id")) != str(payment_id):
        # Nunca aplicar los datos de otro pago que el pedido.
        logger.error("Mercado Pago devolvió otro pago que el consultado (%s).", payment_id)
        raise ErrorMPPermanente("Mercado Pago devolvió otro pago que el consultado.")
    return {campo: cuerpo.get(campo) for campo in CAMPOS_PAGO}


# Tope de pagos que trae ``buscar_pagos`` (los más recientes primero). Una
# reserva tiene uno o, con reintentos tras rechazos, unos pocos.
MAX_PAGOS_BUSQUEDA = 30


def buscar_pagos(external_reference):
    """Payments with this ``external_reference`` (newest first), reduced.

    Each one carries ``CAMPOS_PAGO`` only. For the rescue reconciliation
    (``reconciliar_pagos``): finds payments whose notification was lost.
    """
    _verificar_habilitado()
    sdk = _sdk()
    filtros = {
        "external_reference": str(external_reference),
        "sort": "date_created",
        "criteria": "desc",
        "limit": MAX_PAGOS_BUSQUEDA,
    }
    cuerpo = _llamar(
        "buscar los pagos", lambda: sdk.payment().search(filtros, _opciones())
    )
    resultados = cuerpo.get("results")
    if not isinstance(resultados, list):
        raise ErrorMPTransitorio("Respuesta inesperada de Mercado Pago al buscar los pagos.")
    return [
        {campo: resultado.get(campo) for campo in CAMPOS_PAGO}
        for resultado in resultados
        if isinstance(resultado, dict)
    ]


def reembolsar(payment_id, monto=None, *, clave_idempotencia):
    """Refund a payment: in full without ``monto``, partially with it.

    ``monto`` (``Decimal`` or number) is sent as a float of the value
    rounded to cents. Returns the refund's ``id``, ``amount`` and ``status``.
    """
    _verificar_habilitado()
    sdk = _sdk()
    datos = None
    if monto is not None:
        datos = {"amount": a_float_centavos(monto)}
    cuerpo = _llamar(
        "devolver el pago",
        lambda: sdk.refund().create(payment_id, datos, _opciones(clave_idempotencia)),
    )
    return {campo: cuerpo.get(campo) for campo in CAMPOS_REEMBOLSO}
