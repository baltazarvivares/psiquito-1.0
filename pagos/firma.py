"""Firma de las notificaciones (webhooks) de Mercado Pago.

Según la doc de MP ("Notificaciones > Webhooks > Validar origen"):

- el header ``x-signature`` trae ``ts=<timestamp>,v1=<hmac>``;
- el manifest es ``id:<data.id>;request-id:<x-request-id>;ts:<ts>;``, donde
  ``data.id`` sale de la query string (en minúsculas si es alfanumérico) y
  las partes ausentes se omiten;
- ``v1`` es el HMAC-SHA256 en hexadecimal del manifest con la clave secreta
  del webhook (``MP_WEBHOOK_SECRET``).

El SDK 3.7 trae ``mercadopago.webhook.WebhookSignatureValidator``, pero no
lo usamos: interpreta ``ts`` siempre en segundos (MP lo documenta como
milisegundos en algunos lugares y segundos en otros) y no pasa ``data.id``
a minúsculas. La implementación es corta y los tests la comparan con la del
SDK para el mismo manifest.

Nada de acá loguea ni devuelve la firma, el secret ni el manifest: solo el
motivo del rechazo.
"""

import hashlib
import hmac
import time

# Un ``ts`` mayor que esto está en milisegundos (10**11 segundos es el año
# 5138; 10**11 milisegundos, marzo de 1973).
UMBRAL_TS_MILISEGUNDOS = 10**11

MOTIVO_SIN_SECRET = "sin_secret"
MOTIVO_SIN_FIRMA = "sin_firma"
MOTIVO_FIRMA_MAL_FORMADA = "firma_mal_formada"
MOTIVO_FIRMA_NO_COINCIDE = "firma_no_coincide"
MOTIVO_FUERA_DE_TOLERANCIA = "fuera_de_tolerancia"


class FirmaInvalida(Exception):
    """The notification's signature is missing, malformed, wrong or stale.

    ``motivo`` is one of the ``MOTIVO_*`` constants (safe to log).
    """

    def __init__(self, motivo):
        self.motivo = motivo
        super().__init__(f"Firma de Mercado Pago inválida ({motivo}).")


def normalizar_data_id(data_id):
    """``data.id`` as it goes into the manifest: trimmed and lowercased.

    MP's docs: an alphanumeric ``data.id`` must be lowercased (a numeric
    one is unaffected).
    """
    return (data_id or "").strip().lower()


def armar_manifest(data_id, request_id, ts):
    """The signed manifest, omitting the absent parts (MP's documented rule)."""
    partes = []
    data_id = normalizar_data_id(data_id)
    request_id = (request_id or "").strip()
    if data_id:
        partes.append(f"id:{data_id}")
    if request_id:
        partes.append(f"request-id:{request_id}")
    partes.append(f"ts:{ts}")
    return ";".join(partes) + ";"


def calcular_firma(secret, data_id, request_id, ts):
    """Hex HMAC-SHA256 of the manifest with ``secret`` (``v1``)."""
    manifest = armar_manifest(data_id, request_id, ts)
    return hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()


def _partes_firma(x_signature):
    """``(ts, v1)`` from the ``x-signature`` header (``None`` when missing)."""
    ts = v1 = None
    for parte in x_signature.split(","):
        clave, separador, valor = parte.partition("=")
        if not separador:
            continue
        clave, valor = clave.strip().lower(), valor.strip()
        if clave == "ts" and valor:
            ts = valor
        elif clave == "v1" and valor:
            v1 = valor
    return ts, v1


def ts_en_segundos(ts):
    """``ts`` (seconds or milliseconds since the epoch) in seconds."""
    numero = int(ts)
    return numero / 1000 if numero >= UMBRAL_TS_MILISEGUNDOS else numero


def validar_firma(x_signature, x_request_id, data_id, secret, tolerancia_segundos, ahora=None):
    """Raise ``FirmaInvalida`` unless the notification is signed by Mercado Pago.

    ``data_id`` is the ``data.id`` of the query string, as received (it is
    lowercased here). ``ts`` may come in seconds or milliseconds; it must
    be within ``tolerancia_segundos`` of ``ahora`` (a Unix time in seconds,
    ``time.time()`` by default) in either direction. The comparison is
    constant-time (``hmac.compare_digest``).
    """
    if not secret:
        raise FirmaInvalida(MOTIVO_SIN_SECRET)
    x_signature = (x_signature or "").strip()
    if not x_signature:
        raise FirmaInvalida(MOTIVO_SIN_FIRMA)
    ts, v1 = _partes_firma(x_signature)
    if not ts or not v1 or not (ts.isascii() and ts.isdigit()) or len(ts) > 20 or not v1.isascii():
        raise FirmaInvalida(MOTIVO_FIRMA_MAL_FORMADA)
    esperada = calcular_firma(secret, data_id, x_request_id, ts)
    if not hmac.compare_digest(esperada, v1.lower()):
        raise FirmaInvalida(MOTIVO_FIRMA_NO_COINCIDE)
    ahora = time.time() if ahora is None else ahora
    if abs(ahora - ts_en_segundos(ts)) > tolerancia_segundos:
        raise FirmaInvalida(MOTIVO_FUERA_DE_TOLERANCIA)
