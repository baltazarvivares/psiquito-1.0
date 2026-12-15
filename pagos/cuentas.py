"""Cuenta de Mercado Pago de cada profesional: vincular, renovar y desvincular.

Modelo marketplace: cada profesional autoriza a Psiquito (OAuth con PKCE
S256) y los pagos de sus pacientes entran a SU cuenta. Este módulo tiene la
lógica; las llamadas a Mercado Pago están en ``pagos.mp``.

Reglas de privacidad: nunca se loguean ni se ponen en mensajes el code, el
state, el code_verifier ni los tokens (solo ids de cuenta/profesional y
códigos cortos propios).

Orden de locks (el mismo que ``pagos.services``): primero el profesional
(``Psicologo``), después su ``CuentaMercadoPago``. La renovación del token y
el re-cifrado (``recifrar_tokens``) toman solo la fila de la cuenta.
"""

import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from turnos.models import Psicologo, Turno

from . import cifrado, mp
from .config import MP_ENTORNO_PRODUCCION
from .models import ConfiguracionCobro, CuentaMercadoPago, Pago

logger = logging.getLogger("pagos")

URL_AUTORIZACION = "https://auth.mercadopago.com/authorization"
# Clave de la sesión con el state y el code_verifier de la vinculación en curso.
SESION_VINCULACION = "pagos_mp_vinculacion"
# El code de MP dura 10 minutos: el state vence igual.
VIGENCIA_STATE = timedelta(minutes=10)
# Se renueva el access token cuando le quedan menos de 30 días (dura 180).
MARGEN_RENOVACION = timedelta(days=30)

MENSAJE_NO_CONFIGURADO = (
    "La vinculación con Mercado Pago todavía no está disponible en este sitio."
)
MENSAJE_STATE_INVALIDO = (
    "No pudimos validar la respuesta de Mercado Pago (el pedido venció o ya se usó). "
    "Volvé a tocar \"Vincular Mercado Pago\"."
)
MENSAJE_MP_NO_RESPONDE = (
    "Mercado Pago no respondió y la cuenta no se vinculó. Probá de nuevo en unos minutos."
)
MENSAJE_MP_RECHAZO = (
    "Mercado Pago no aceptó la vinculación. Volvé a tocar \"Vincular Mercado Pago\" "
    "y aceptá los permisos."
)
MENSAJE_SIN_REFRESH = (
    "Mercado Pago no otorgó el permiso para mantener la cuenta vinculada. "
    "Avisale al soporte de Psiquito."
)
MENSAJE_LIVE_MODE_PRUEBA = (
    "Este sitio está en modo de prueba: vinculá una cuenta de prueba de Mercado Pago, "
    "no tu cuenta real."
)
MENSAJE_LIVE_MODE_PRODUCCION = (
    "Esa es una cuenta de prueba de Mercado Pago: para cobrar tenés que vincular tu "
    "cuenta real."
)
MENSAJE_LIVE_MODE_DESCONOCIDO = (
    "No pudimos verificar el tipo de cuenta de Mercado Pago. Probá de nuevo más tarde."
)
MENSAJE_CUENTA_DE_OTRO = (
    "Esa cuenta de Mercado Pago ya está vinculada a otro profesional de Psiquito. "
    "Vinculá otra cuenta, o pedile a quien la tiene vinculada que la desvincule."
)
MENSAJE_CAMBIO_DE_CUENTA_BLOQUEADO = (
    "No podés cambiar a otra cuenta de Mercado Pago todavía: {motivo}"
)
MENSAJE_RESERVAS_ESPERANDO_PAGO = (
    "tenés reservas online esperando el pago. Esperá a que se paguen o venzan."
)
MENSAJE_PAGOS_EN_CURSO = (
    "tenés pagos de Mercado Pago sin resolver (pendientes o en proceso). "
    "Esperá a que se acrediten o venzan."
)
MENSAJE_PAGOS_A_DEVOLVER = (
    "tenés pagos marcados \"A devolver\". Resolvelos desde Pagos antes de desvincular."
)
MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS = (
    "tenés pagos aprobados de turnos que todavía no pasaron: si hubiera que "
    "devolverlos, solo se puede desde esta cuenta. Vas a poder desvincularla (o "
    "cambiarla por otra) cuando esos turnos hayan pasado o los pagos se hayan devuelto."
)
MENSAJE_SIN_CUENTA = "No tenés una cuenta de Mercado Pago vinculada."
MENSAJE_REQUIERE_REVINCULAR = (
    "Tu cuenta de Mercado Pago necesita volver a vincularse."
)
MENSAJE_CUENTA_VENCIDA = (
    "El permiso de tu cuenta de Mercado Pago venció: volvé a vincularla."
)
MENSAJE_TOKEN_ILEGIBLE = (
    "No se pudo usar la cuenta de Mercado Pago vinculada. Avisale al soporte de Psiquito."
)

# Códigos de ``CuentaNoUtilizable.codigo`` y de ``CuentaMercadoPago.motivo_error``.
MOTIVO_INVALID_GRANT = mp.CODIGO_INVALID_GRANT
NO_UTILIZABLE_REQUIERE_REVINCULAR = "requiere_revincular"
NO_UTILIZABLE_VENCIDA = "vencida"
NO_UTILIZABLE_DESVINCULADA = "desvinculada"
NO_UTILIZABLE_ILEGIBLE = "ilegible"
# ``motivo_error`` de una cuenta que MP confirmó desautorizada (mp-connect).
MOTIVO_DESAUTORIZADA = "desautorizada"

# Resultados de ``verificar_desautorizacion``.
DESAUTORIZACION_SIN_CUENTA = "sin_cuenta"
DESAUTORIZACION_YA_NO_UTILIZABLE = "ya_no_utilizable"
DESAUTORIZACION_SIGUE_VALIDA = "sigue_valida"
DESAUTORIZACION_NO_VERIFICABLE = "no_verificable"
DESAUTORIZACION_MARCADA = "marcada"


class ErrorCuentaMP(Exception):
    """Business error about the Mercado Pago account; ``str()`` is for the user."""


class VinculacionFallida(ErrorCuentaMP):
    """The OAuth link could not be completed (message for the professional)."""


class DesvinculacionNoPermitida(ErrorCuentaMP):
    """The account cannot be unlinked now (message for the professional)."""


class CuentaNoUtilizable(ErrorCuentaMP):
    """No usable access token: ``codigo`` says why (see ``NO_UTILIZABLE_*``)."""

    def __init__(self, mensaje, codigo):
        self.codigo = codigo
        super().__init__(mensaje)


# --- Vinculación (OAuth con PKCE) ---


def redirect_uri():
    """Callback URL registered in the Mercado Pago application (exact match).

    Always from ``SITE_URL``, never from the request's Host header.
    """
    return f"{settings.SITE_URL.rstrip('/')}{reverse('pagos:mp_callback')}"


def _code_challenge(verifier):
    """PKCE S256 challenge: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def iniciar_vinculacion(request):
    """Start the OAuth link: store state + PKCE verifier in the session, return MP's URL.

    The state (random, single-use) and the ``code_verifier`` (86 url-safe
    chars, within PKCE's 43-128) are kept in the session with a timestamp
    and the user id; they expire after ``VIGENCIA_STATE``. A new call
    replaces any link in progress. Raises ``VinculacionFallida`` if the
    marketplace is not configured.
    """
    if not settings.MP_MARKETPLACE_CONFIGURADO:
        raise VinculacionFallida(MENSAJE_NO_CONFIGURADO)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    request.session[SESION_VINCULACION] = {
        "state": state,
        "verifier": verifier,
        "creado": time.time(),
        "usuario_id": request.user.pk,
    }
    parametros = {
        "client_id": settings.MP_CLIENT_ID,
        "response_type": "code",
        "platform_id": "mp",
        "state": state,
        "redirect_uri": redirect_uri(),
        "code_challenge": _code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    return f"{URL_AUTORIZACION}?{urlencode(parametros)}"


def descartar_vinculacion_en_curso(request, state):
    """Forget the link in progress, only if ``state`` is the session's current one.

    For Mercado Pago's ``?error=`` redirect (e.g. the professional
    cancelled): a stray or forged ``?error=`` with another (or no) state
    must not cancel a link the professional has open in another tab.
    Constant-time comparison. Returns whether it was discarded.
    """
    datos = request.session.get(SESION_VINCULACION)
    esperado = datos.get("state") if isinstance(datos, dict) else None
    if not (
        isinstance(esperado, str)
        and isinstance(state, str)
        and state
        and hmac.compare_digest(esperado.encode("utf-8"), state.encode("utf-8"))
    ):
        return False
    request.session.pop(SESION_VINCULACION, None)
    return True


def _validar_state(request, state, ahora_ts=None):
    """Pop the link in progress from the session and check ``state``; return the verifier.

    The session entry is ALWAYS removed (single use), even if the check
    fails. Constant-time comparison. Raises ``VinculacionFallida``.
    """
    datos = request.session.pop(SESION_VINCULACION, None)
    if not isinstance(datos, dict):
        datos = {}
    esperado = datos.get("state")
    verifier = datos.get("verifier")
    creado = datos.get("creado")
    ahora_ts = time.time() if ahora_ts is None else ahora_ts
    valido = (
        isinstance(esperado, str)
        and isinstance(state, str)
        and hmac.compare_digest(esperado.encode("utf-8"), state.encode("utf-8"))
        and isinstance(verifier, str)
        and isinstance(creado, (int, float))
        and 0 <= ahora_ts - creado <= VIGENCIA_STATE.total_seconds()
        and datos.get("usuario_id") == request.user.pk
    )
    if not valido:
        logger.warning(
            "Vinculación de Mercado Pago del usuario %s con state inválido o vencido.",
            request.user.pk,
        )
        raise VinculacionFallida(MENSAJE_STATE_INVALIDO)
    return verifier


def _canjear_codigo(code, verifier):
    """``mp.intercambiar_codigo`` with its errors turned into ``VinculacionFallida``."""
    try:
        return mp.intercambiar_codigo(code, verifier, redirect_uri())
    except mp.ErrorMPTransitorio:
        raise VinculacionFallida(MENSAJE_MP_NO_RESPONDE) from None
    except mp.ErrorMPPermanente as exc:
        if exc.codigo == mp.CODIGO_NO_CONFIGURADO:
            raise VinculacionFallida(MENSAJE_NO_CONFIGURADO) from None
        if exc.codigo == mp.CODIGO_SIN_REFRESH_TOKEN:
            raise VinculacionFallida(MENSAJE_SIN_REFRESH) from None
        raise VinculacionFallida(MENSAJE_MP_RECHAZO) from None


def _tipo_de_token(access_token):
    """Only the token's kind by prefix, for logs: ``"TEST"``, ``"APP_USR"`` or ``"otro"``."""
    if access_token.startswith("TEST-"):
        return "TEST"
    if access_token.startswith("APP_USR-"):
        return "APP_USR"
    return "otro"


def _rechazo_tipo_de_cuenta(psicologo, datos, test_user, mensaje):
    """Log an account-type rejection (no token, only its kind); return the ``VinculacionFallida``.

    ``test_user``: the profile's tag (True/False), ``"sin consultar"``,
    ``"error"`` or ``"id distinto"`` (the profile is another user's).
    """
    logger.warning(
        "Vinculación de MP del profesional %s rechazada por el tipo de cuenta "
        "(MP_ENTORNO=%s, live_mode=%s, test_user=%s, token=%s).",
        psicologo.pk, settings.MP_ENTORNO, datos["live_mode"], test_user,
        _tipo_de_token(datos["access_token"]),
    )
    return VinculacionFallida(mensaje)


def _validar_tipo_de_cuenta(psicologo, datos):
    """The linked MP account must be a test one in "prueba" and a real one in "produccion".

    ``datos`` is the code exchange's result. Returns the ``live_mode`` to
    store. Rules:

    - prueba + ``live_mode`` False -> accepted, no extra call.
    - produccion + ``live_mode`` False -> rejected, no extra call.
    - ``live_mode`` True or missing -> ``GET /users/me`` with the new token
      (``mp.perfil_usuario``): its ``id`` must be the exchange's ``user_id``,
      and the ``test_user`` tag decides (prueba needs it, produccion must
      not have it). That tag is NOT documented by Mercado Pago: it is only
      the fallback for when ``live_mode`` does not settle it (in the current
      MP test scheme the app belongs to a test user and the exchange may
      come without ``live_mode``).

    When the profile was consulted, the stored ``live_mode`` is always the
    deduced one (``not es_prueba``), never the exchange's raw value (a test
    account may come with ``live_mode`` True). Every rejection logs one
    warning without the token (``test_user="id distinto"`` when the
    profile's id does not match). HTTP call:
    must run outside any transaction or lock.
    """
    produccion = settings.MP_ENTORNO == MP_ENTORNO_PRODUCCION
    live_mode = datos["live_mode"]
    if live_mode is False:
        if produccion:
            raise _rechazo_tipo_de_cuenta(
                psicologo, datos, "sin consultar", MENSAJE_LIVE_MODE_PRODUCCION
            )
        return False
    try:
        perfil = mp.perfil_usuario(datos["access_token"])
    except mp.ErrorMP as exc:
        mensaje = (
            MENSAJE_MP_NO_RESPONDE
            if isinstance(exc, mp.ErrorMPTransitorio)
            else MENSAJE_LIVE_MODE_DESCONOCIDO
        )
        raise _rechazo_tipo_de_cuenta(psicologo, datos, "error", mensaje) from None
    if perfil["id"] != datos["user_id"]:
        # Un solo warning: el tag del perfil no importa (es de otro usuario).
        raise _rechazo_tipo_de_cuenta(
            psicologo, datos, "id distinto", MENSAJE_LIVE_MODE_DESCONOCIDO
        )
    if perfil["es_prueba"] == produccion:
        raise _rechazo_tipo_de_cuenta(
            psicologo, datos, perfil["es_prueba"],
            MENSAJE_LIVE_MODE_PRODUCCION if produccion else MENSAJE_LIVE_MODE_PRUEBA,
        )
    # Lo que decidió el perfil (no el valor crudo del canje, que pudo ser True
    # en una cuenta de prueba).
    return not perfil["es_prueba"]


def completar_vinculacion(request, psicologo, code, state):
    """Finish the OAuth link (callback): check state, exchange the code, save the account.

    Steps: single-use state check (``_validar_state``); code exchange with
    the PKCE verifier (outside any lock: it is an HTTP call); a refresh
    token present (checked before any other call to MP); account type
    coherent with ``MP_ENTORNO`` (``_validar_tipo_de_cuenta``, which may also
    call MP: outside any lock too). Then, under the
    professional's lock: the MP user must not be linked to ANOTHER
    professional, and switching to a different MP account is allowed only
    when ``motivo_no_desvinculable`` is ``None`` (same rule as unlinking).
    Creates or updates the ``CuentaMercadoPago`` (encrypted tokens,
    ``requiere_revincular`` cleared). Returns the account; raises
    ``VinculacionFallida`` with a message for the professional.
    """
    verifier = _validar_state(request, state)
    if not isinstance(code, str) or not code.strip():
        raise VinculacionFallida(MENSAJE_STATE_INVALIDO)
    datos = _canjear_codigo(code.strip(), verifier)
    # Antes de consultar /users/me: sin refresh token no hay nada que guardar.
    if not datos["refresh_token"]:
        raise VinculacionFallida(MENSAJE_SIN_REFRESH)
    live_mode = _validar_tipo_de_cuenta(psicologo, datos)

    mp_user_id = datos["user_id"]
    ahora = timezone.now()
    try:
        with transaction.atomic():
            Psicologo.objects.select_for_update().filter(pk=psicologo.pk).first()
            if (
                CuentaMercadoPago.objects.filter(mp_user_id=mp_user_id)
                .exclude(psicologo_id=psicologo.pk)
                .exists()
            ):
                logger.warning(
                    "El profesional %s quiso vincular una cuenta de MP que ya es de otro "
                    "profesional.",
                    psicologo.pk,
                )
                raise VinculacionFallida(MENSAJE_CUENTA_DE_OTRO)
            cuenta = (
                CuentaMercadoPago.objects.select_for_update()
                .filter(psicologo_id=psicologo.pk)
                .first()
            )
            if cuenta is not None and cuenta.mp_user_id != mp_user_id:
                motivo = motivo_no_desvinculable(psicologo, cuenta=cuenta)
                if motivo:
                    raise VinculacionFallida(
                        MENSAJE_CAMBIO_DE_CUENTA_BLOQUEADO.format(motivo=motivo)
                    )
            nueva = cuenta is None
            if nueva:
                cuenta = CuentaMercadoPago(psicologo_id=psicologo.pk)
            cuenta.mp_user_id = mp_user_id
            cuenta.live_mode = live_mode
            cuenta.set_tokens(
                datos["access_token"], datos["refresh_token"], datos["expires_in"], ahora=ahora
            )
            # Cada vinculación (también volver a vincular) cuenta desde ahora.
            cuenta.vinculada_en = ahora
            cuenta.renovada_en = None
            cuenta.save()
            cuenta_id, psicologo_id = cuenta.pk, psicologo.pk
            transaction.on_commit(
                lambda: logger.info(
                    "Cuenta de MP %s del profesional %s %s.",
                    cuenta_id, psicologo_id, "vinculada" if nueva else "vinculada de nuevo",
                )
            )
    except IntegrityError:
        # Carrera: otro profesional vinculó la misma cuenta de MP a la vez.
        raise VinculacionFallida(MENSAJE_CUENTA_DE_OTRO) from None
    return cuenta


# --- Uso y renovación del token ---


def _necesita_renovar(cuenta, ahora):
    return cuenta.vence_en - ahora < MARGEN_RENOVACION


def _verificar_no_marcada(cuenta):
    if cuenta.requiere_revincular:
        raise CuentaNoUtilizable(MENSAJE_REQUIERE_REVINCULAR, NO_UTILIZABLE_REQUIERE_REVINCULAR)


def _descifrar_access(cuenta):
    try:
        return cuenta.access_token
    except cifrado.TokenIlegible:
        logger.error("No se pudo descifrar el access token de la cuenta de MP %s.", cuenta.pk)
        raise CuentaNoUtilizable(MENSAJE_TOKEN_ILEGIBLE, NO_UTILIZABLE_ILEGIBLE) from None


def _renovar(cuenta_id, ahora):
    """Refresh the account's tokens if still needed; return ``(cuenta, renovada)``.

    Runs under ``select_for_update`` of the account row and RE-READS it
    inside the lock: if another process already refreshed it (the refresh
    token rotates, a second refresh with the old one would fail with
    ``invalid_grant``), it does nothing. The HTTP call to Mercado Pago runs
    INSIDE the lock on purpose: it is the only exception to "no HTTP inside a
    transaction" in the app, because the rotation makes a concurrent second
    refresh destructive. It locks only this account's row, with the short
    ``mp.TIMEOUT_SEGUNDOS`` and no retries.

    Errors (raised after the transaction, so the flag is committed):
    ``invalid_grant`` -> the account is flagged (``marcar_requiere_revincular``)
    and ``CuentaNoUtilizable``; other MP errors -> the original ``mp.ErrorMP``
    (the caller decides whether the current token still serves).
    """
    error = None
    with transaction.atomic():
        cuenta = CuentaMercadoPago.objects.select_for_update().filter(pk=cuenta_id).first()
        if cuenta is None:
            raise CuentaNoUtilizable(MENSAJE_SIN_CUENTA, NO_UTILIZABLE_DESVINCULADA)
        _verificar_no_marcada(cuenta)
        if not _necesita_renovar(cuenta, ahora):
            return cuenta, False
        try:
            refresh_token = cuenta.refresh_token
        except cifrado.TokenIlegible:
            logger.error("No se pudo descifrar el refresh token de la cuenta de MP %s.", cuenta.pk)
            raise CuentaNoUtilizable(MENSAJE_TOKEN_ILEGIBLE, NO_UTILIZABLE_ILEGIBLE) from None
        try:
            datos = mp.renovar_token(refresh_token)
        except mp.ErrorMPPermanente as exc:
            if exc.codigo == mp.CODIGO_INVALID_GRANT:
                marcar_requiere_revincular(cuenta, MOTIVO_INVALID_GRANT)
                error = CuentaNoUtilizable(
                    MENSAJE_REQUIERE_REVINCULAR, NO_UTILIZABLE_REQUIERE_REVINCULAR
                )
            else:
                error = exc
        except mp.ErrorMPTransitorio as exc:
            error = exc
        else:
            if datos["user_id"] != cuenta.mp_user_id:
                # No debería pasar: el refresh es de esta cuenta. No se pisa.
                logger.error(
                    "La renovación de la cuenta de MP %s devolvió otro usuario: no se guarda.",
                    cuenta.pk,
                )
                error = mp.ErrorMPPermanente("Mercado Pago devolvió otro usuario al renovar.")
            else:
                cuenta.set_tokens(
                    datos["access_token"], datos["refresh_token"], datos["expires_in"], ahora=ahora
                )
                cuenta.renovada_en = ahora
                cuenta.save(update_fields=[
                    "access_token_cifrado", "refresh_token_cifrado", "vence_en",
                    "requiere_revincular", "motivo_error", "renovada_en",
                ])
                cuenta_id_ = cuenta.pk
                transaction.on_commit(
                    lambda: logger.info("Token de la cuenta de MP %s renovado.", cuenta_id_)
                )
                return cuenta, True
    raise error


def token_de(cuenta, ahora=None):
    """The account's current access token, refreshing it first if it expires within 30 days.

    - Flagged account (``requiere_revincular``) -> ``CuentaNoUtilizable``.
    - More than ``MARGEN_RENOVACION`` left -> the stored token, no call.
    - Otherwise ``_renovar`` (locked, re-read). If Mercado Pago says
      ``invalid_grant`` the account is flagged (one email) and
      ``CuentaNoUtilizable`` is raised. On any other MP error, the current
      token is returned if it has not expired yet (logged), else
      ``CuentaNoUtilizable("vencida")``.

    ``cuenta`` is refreshed in memory with what was stored.
    """
    ahora = ahora or timezone.now()
    _verificar_no_marcada(cuenta)
    if not _necesita_renovar(cuenta, ahora):
        return _descifrar_access(cuenta)
    try:
        actual, _renovada = _renovar(cuenta.pk, ahora)
    except mp.ErrorMP as exc:
        _releer_o_desvinculada(cuenta)
        if cuenta.vence_en > ahora and not cuenta.requiere_revincular:
            logger.warning(
                "No se pudo renovar el token de la cuenta de MP %s (%s): se usa el actual, "
                "que vence el %s.",
                cuenta.pk, type(exc).__name__, cuenta.vence_en.date().isoformat(),
            )
            return _descifrar_access(cuenta)
        raise CuentaNoUtilizable(MENSAJE_CUENTA_VENCIDA, NO_UTILIZABLE_VENCIDA) from None
    except CuentaNoUtilizable as exc:
        if exc.codigo != NO_UTILIZABLE_DESVINCULADA:
            _releer_o_desvinculada(cuenta)
        raise
    _releer_o_desvinculada(cuenta)
    return _descifrar_access(actual)


def _releer_o_desvinculada(cuenta):
    """``cuenta.refresh_from_db()``; if it was deleted meanwhile, ``CuentaNoUtilizable``.

    The professional may unlink the account (another tab) between a failed
    refresh and this re-read.
    """
    try:
        cuenta.refresh_from_db()
    except CuentaMercadoPago.DoesNotExist:
        raise CuentaNoUtilizable(MENSAJE_SIN_CUENTA, NO_UTILIZABLE_DESVINCULADA) from None


def marcar_requiere_revincular(cuenta, motivo):
    """Flag the account as needing a new link; email the professional ONCE.

    The flag is set with a conditional UPDATE (``requiere_revincular=False``
    -> ``True``), so the email goes out only on the real transition, even
    with concurrent callers. The email is queued with
    ``transaction.on_commit`` and an SMTP failure is only logged.
    ``motivo`` is a short code of ours (e.g. "invalid_grant"), never MP's
    body. Returns whether this call made the transition.
    """
    motivo = (motivo or "")[:100]
    with transaction.atomic():
        cambiadas = CuentaMercadoPago.objects.filter(
            pk=cuenta.pk, requiere_revincular=False
        ).update(requiere_revincular=True, motivo_error=motivo)
        cuenta.requiere_revincular = True
        cuenta.motivo_error = motivo
        if cambiadas:
            cuenta_id, psicologo_id = cuenta.pk, cuenta.psicologo_id
            transaction.on_commit(
                lambda: logger.warning(
                    "La cuenta de MP %s del profesional %s requiere volver a vincularse (%s).",
                    cuenta_id, psicologo_id, motivo,
                )
            )
            # Import diferido: turnos.notificaciones importa pagos.services.
            from turnos.notificaciones import avisar_cuenta_mp_requiere_revincular

            psicologo = Psicologo.objects.filter(pk=cuenta.psicologo_id).first()
            if psicologo is not None:
                avisar_cuenta_mp_requiere_revincular(psicologo)
    return bool(cambiadas)


def verificar_desautorizacion(mp_user_id):
    """Check with Mercado Pago whether the linked account ``mp_user_id`` was deauthorized.

    For the "mp-connect" notification (the professional revoked Psiquito's
    permission from their MP account). The notification body is NOT
    trusted: the account's token is tried (``mp.token_sigue_valido``) and
    only if MP rejects it (401/403) the account is flagged
    (``marcar_requiere_revincular``, motivo "desautorizada", one email).
    Returns one of the ``DESAUTORIZACION_*`` codes:

    - ``SIN_CUENTA``: no linked account with that user id (ignored).
    - ``YA_NO_UTILIZABLE``: already flagged, or ``token_de`` could not
      give a token (e.g. the refresh got ``invalid_grant``: flagged there).
    - ``SIGUE_VALIDA``: MP still accepts the token (ignored).
    - ``NO_VERIFICABLE``: MP did not answer clearly (retry later).
    - ``MARCADA``: flagged now (or by a concurrent call).
    """
    cuenta = CuentaMercadoPago.objects.filter(mp_user_id=str(mp_user_id)).first()
    if cuenta is None:
        return DESAUTORIZACION_SIN_CUENTA
    if cuenta.requiere_revincular:
        return DESAUTORIZACION_YA_NO_UTILIZABLE
    try:
        access_token = token_de(cuenta)
    except CuentaNoUtilizable:
        return DESAUTORIZACION_YA_NO_UTILIZABLE
    valido = mp.token_sigue_valido(access_token)
    if valido is None:
        return DESAUTORIZACION_NO_VERIFICABLE
    if valido:
        logger.info(
            "Aviso de desautorización de la cuenta de MP %s, pero su token sigue valiendo: "
            "se ignora.",
            cuenta.pk,
        )
        return DESAUTORIZACION_SIGUE_VALIDA
    marcar_requiere_revincular(cuenta, MOTIVO_DESAUTORIZADA)
    return DESAUTORIZACION_MARCADA


# --- ¿Puede cobrar? (configuración del cobro online) ---

MENSAJE_COBRO_SIN_CUENTA = (
    "Vinculá tu cuenta de Mercado Pago (en \"Tu cuenta de Mercado Pago\", más "
    "arriba) para cobrar las reservas online. Mientras tanto solo podés elegir "
    "\"Sin pago\"."
)
MENSAJE_COBRO_REVINCULAR = (
    "Tu cuenta de Mercado Pago necesita volver a vincularse para cobrar las "
    "reservas online. Mientras tanto solo podés elegir \"Sin pago\"."
)


def motivo_no_puede_cobrar(psicologo):
    """Why the professional cannot charge online bookings now, or ``None``.

    No linked account -> ``MENSAJE_COBRO_SIN_CUENTA``; an account that is
    flagged or expired (not ``utilizable``) -> ``MENSAJE_COBRO_REVINCULAR``.
    Only reads the database (no token refresh).
    """
    cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
    if cuenta is None:
        return MENSAJE_COBRO_SIN_CUENTA
    if not cuenta.utilizable:
        return MENSAJE_COBRO_REVINCULAR
    return None


# --- Desvinculación ---


def motivo_no_desvinculable(psicologo, ahora=None, cuenta=None):
    """Why the professional cannot unlink (or switch) their MP account now, or ``None``.

    Blocked while money may still flow through the current account:
    "pendiente_pago" bookings with a current hold, payments "pendiente"
    with a preference already created, "en_proceso" ones, "a_devolver"
    ones (refunding them needs the account), and "aprobado" or
    "devuelto_parcial" ones collected by this account (``mp_collector_id``
    equal to its ``mp_user_id``, or empty: older than the marketplace)
    whose appointment has not started yet (date and time >= now, local
    time, whatever the appointment's status: a cancelled one may still need
    a refund), since only the collecting account can refund them.

    ``cuenta`` is the professional's current account (read if not given;
    without an account that last check is skipped).
    """
    ahora = ahora or timezone.now()
    if Turno.objects.filter(
        psicologo_id=psicologo.pk,
        estado=Turno.ESTADO_PENDIENTE_PAGO,
        retencion_liberada=False,
        retenido_hasta__gt=ahora,
    ).exists():
        return MENSAJE_RESERVAS_ESPERANDO_PAGO
    pagos = Pago.objects.filter(psicologo_id=psicologo.pk)
    if pagos.filter(
        Q(estado=Pago.ESTADO_PENDIENTE) & ~Q(mp_preference_id="")
        | Q(estado=Pago.ESTADO_EN_PROCESO)
    ).exists():
        return MENSAJE_PAGOS_EN_CURSO
    if pagos.filter(estado=Pago.ESTADO_A_DEVOLVER).exists():
        return MENSAJE_PAGOS_A_DEVOLVER
    if cuenta is None:
        cuenta = CuentaMercadoPago.objects.filter(psicologo_id=psicologo.pk).first()
    if cuenta is not None:
        local = timezone.localtime(ahora)
        hoy, hora_actual = local.date(), local.time().replace(tzinfo=None)
        if pagos.filter(
            estado__in=(Pago.ESTADO_APROBADO, Pago.ESTADO_DEVUELTO_PARCIAL),
            mp_collector_id__in=(cuenta.mp_user_id, ""),
        ).filter(
            Q(turno__fecha__gt=hoy) | Q(turno__fecha=hoy, turno__hora__gte=hora_actual)
        ).exists():
            return MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS
    return None


def desvincular(psicologo, actor):
    """Unlink the professional's MP account and turn online charging off.

    Atomic, under the professional's lock (the same one that guards new
    bookings, so no "pendiente_pago" booking slips in meanwhile). Raises
    ``DesvinculacionNoPermitida`` with ``motivo_no_desvinculable``'s message
    when blocked. Deletes the ``CuentaMercadoPago`` (the encrypted tokens
    with it: there is no Mercado Pago API to revoke them, the professional
    can also revoke the permission from their MP account) and sets the
    ``ConfiguracionCobro`` to "sin_pago", keeping amounts and policy.
    Returns whether an account was deleted.
    """
    with transaction.atomic():
        Psicologo.objects.select_for_update().filter(pk=psicologo.pk).first()
        cuenta = (
            CuentaMercadoPago.objects.select_for_update()
            .filter(psicologo_id=psicologo.pk)
            .first()
        )
        if cuenta is None:
            return False
        motivo = motivo_no_desvinculable(psicologo, cuenta=cuenta)
        if motivo:
            raise DesvinculacionNoPermitida(f"No podés desvincular la cuenta todavía: {motivo}")
        cuenta_id = cuenta.pk
        cuenta.delete()
        configuracion = (
            ConfiguracionCobro.objects.select_for_update()
            .filter(psicologo_id=psicologo.pk)
            .first()
        )
        if configuracion is not None and configuracion.modo != ConfiguracionCobro.MODO_SIN_PAGO:
            configuracion.modo = ConfiguracionCobro.MODO_SIN_PAGO
            configuracion.save(update_fields=["modo", "actualizado_en"])
        psicologo_id, actor_id = psicologo.pk, getattr(actor, "pk", None)
        transaction.on_commit(
            lambda: logger.info(
                "Cuenta de MP %s del profesional %s desvinculada (actor=%s).",
                cuenta_id, psicologo_id, actor_id,
            )
        )
    return True


# --- Renovación programada (comando renovar_tokens_mp) ---


def cuentas_por_vencer(ahora=None):
    """Accounts not flagged whose token expires within ``MARGEN_RENOVACION``."""
    ahora = ahora or timezone.now()
    return CuentaMercadoPago.objects.filter(
        requiere_revincular=False, vence_en__lt=ahora + MARGEN_RENOVACION
    ).order_by("vence_en", "pk")


@dataclass
class ResultadoRenovacion:
    """Account ids by outcome of ``renovar_cuentas_por_vencer`` (never tokens)."""

    renovadas: list = field(default_factory=list)
    sin_cambios: list = field(default_factory=list)
    requieren_revincular: list = field(default_factory=list)
    errores: list = field(default_factory=list)


def renovar_cuentas_por_vencer(ahora=None):
    """Refresh every account expiring within 30 days; return a ``ResultadoRenovacion``.

    One account failing does not stop the rest. ``sin_cambios``: another
    process refreshed it meanwhile. ``requieren_revincular``: MP said
    ``invalid_grant`` (flagged, professional emailed). ``errores``:
    transient or other MP errors, or an unreadable token (retried next run).
    """
    ahora = ahora or timezone.now()
    resultado = ResultadoRenovacion()
    for cuenta_id in list(cuentas_por_vencer(ahora).values_list("pk", flat=True)):
        try:
            _cuenta, renovada = _renovar(cuenta_id, ahora)
        except CuentaNoUtilizable as exc:
            if exc.codigo == NO_UTILIZABLE_REQUIERE_REVINCULAR:
                resultado.requieren_revincular.append(cuenta_id)
            elif exc.codigo == NO_UTILIZABLE_DESVINCULADA:
                resultado.sin_cambios.append(cuenta_id)
            else:
                resultado.errores.append(cuenta_id)
        except mp.ErrorMP:
            # Ya logueado en ``mp`` (sin datos sensibles).
            resultado.errores.append(cuenta_id)
        else:
            (resultado.renovadas if renovada else resultado.sin_cambios).append(cuenta_id)
    return resultado


# --- Rotación de la clave de los tokens (comando recifrar_tokens_mp) ---


@dataclass
class ResultadoRecifrado:
    """Account ids by outcome of ``recifrar_tokens``/``revisar_cifrado`` (never tokens).

    ``pendientes``: some token is not encrypted with the primary key yet
    (re-encrypted when not a dry run). ``al_dia``: both already with the
    primary key. ``ilegibles``: no configured key decrypts some token.
    """

    pendientes: list = field(default_factory=list)
    al_dia: list = field(default_factory=list)
    ilegibles: list = field(default_factory=list)


def _clasificar_tokens(cuenta):
    """``"al_dia"``, ``"pendiente"`` or ``"ilegible"`` for the account's two tokens."""
    tokens = (cuenta.access_token_cifrado, cuenta.refresh_token_cifrado)
    if all(cifrado.cifrado_con_clave_primaria(token) for token in tokens):
        return "al_dia"
    try:
        for token in tokens:
            cifrado.descifrar(token)
    except cifrado.TokenIlegible:
        return "ilegible"
    return "pendiente"


def _anotar(resultado, cuenta_id, clase):
    {
        "al_dia": resultado.al_dia,
        "pendiente": resultado.pendientes,
        "ilegible": resultado.ilegibles,
    }[clase].append(cuenta_id)


def revisar_cifrado():
    """Classify every account's tokens by key, without changing anything (dry run)."""
    resultado = ResultadoRecifrado()
    for cuenta in CuentaMercadoPago.objects.only(
        "pk", "access_token_cifrado", "refresh_token_cifrado"
    ).order_by("pk"):
        _anotar(resultado, cuenta.pk, _clasificar_tokens(cuenta))
    return resultado


def recifrar_tokens():
    """Re-encrypt every account's tokens with the primary key (key rotation).

    Each account in its own transaction, under ``select_for_update`` of its
    row only (the same lock as the token refresh, so a concurrent refresh
    never gets overwritten with the old tokens) and re-read inside it. An
    account deleted meanwhile is skipped; an unreadable one is reported in
    ``ilegibles`` (logged by id) and the rest go on. ``pendientes`` are the
    re-encrypted ones.
    """
    resultado = ResultadoRecifrado()
    for cuenta_id in list(CuentaMercadoPago.objects.order_by("pk").values_list("pk", flat=True)):
        with transaction.atomic():
            cuenta = CuentaMercadoPago.objects.select_for_update().filter(pk=cuenta_id).first()
            if cuenta is None:
                continue
            clase = _clasificar_tokens(cuenta)
            if clase == "pendiente":
                cuenta.access_token_cifrado = cifrado.recifrar(cuenta.access_token_cifrado)
                cuenta.refresh_token_cifrado = cifrado.recifrar(cuenta.refresh_token_cifrado)
                cuenta.save(update_fields=["access_token_cifrado", "refresh_token_cifrado"])
            elif clase == "ilegible":
                logger.error(
                    "No se pudo descifrar un token de la cuenta de MP %s al re-cifrar.", cuenta_id
                )
        _anotar(resultado, cuenta_id, clase)
    return resultado


def enmascarar_user_id(mp_user_id):
    """``"•••6789"``: the last 4 digits of the MP user id, for the screen."""
    texto = str(mp_user_id or "")
    if len(texto) <= 4:
        return "•" * len(texto)
    return f"•••{texto[-4:]}"
