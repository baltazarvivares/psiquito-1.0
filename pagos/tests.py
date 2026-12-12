import logging
import uuid
from datetime import date, time
from decimal import Decimal

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings

from turnos.models import Paciente, Psicologo, Turno

from .config import (
    validar_config_mp,
    validar_entero,
    validar_site_url_produccion,
    validar_site_url_sin_debug,
    validar_statement_descriptor,
)
from .logging_filters import OCULTO, OcultarSecretosMP
from .models import ConfiguracionCobro, EventoPago, Pago, configuracion_de
from .services import (
    TRANSICIONES_PAGO,
    TransicionPagoInvalida,
    cambiar_estado_pago,
    crear_pago,
    guardar_configuracion_cobro,
)

TOKEN_PRUEBA = "TEST-0000000000000000-000000-ejemplofalso00000000000000-000000000"
TOKEN_APP_USR = "APP_USR-0000000000000000-000000-ejemplofalso00000000000000-000000000"


class ValidarConfigMPTests(SimpleTestCase):
    def test_sin_token_ni_secret_queda_deshabilitado_en_prueba(self):
        self.assertFalse(validar_config_mp("prueba", "", ""))

    def test_token_sin_secret_queda_deshabilitado_en_prueba(self):
        self.assertFalse(validar_config_mp("prueba", TOKEN_PRUEBA, ""))

    def test_produccion_sin_token_o_sin_secret_es_error(self):
        for token, secret in (("", ""), (TOKEN_APP_USR, ""), ("", "secreto")):
            with self.assertRaises(ImproperlyConfigured) as ctx:
                validar_config_mp("produccion", token, secret)
            self.assertNotIn(TOKEN_APP_USR, str(ctx.exception))
            self.assertNotIn("secreto", str(ctx.exception))

    def test_prueba_con_token_test_habilita(self):
        self.assertTrue(validar_config_mp("prueba", TOKEN_PRUEBA, "secreto"))

    def test_entorno_invalido(self):
        with self.assertRaises(ImproperlyConfigured):
            validar_config_mp("sandbox", "", "")

    def test_prueba_rechaza_app_usr_sin_permiso_y_no_muestra_el_token(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_config_mp("prueba", TOKEN_APP_USR, "secreto")
        self.assertNotIn(TOKEN_APP_USR, str(ctx.exception))
        self.assertNotIn("secreto", str(ctx.exception))

    def test_prueba_acepta_app_usr_con_permiso(self):
        self.assertTrue(
            validar_config_mp("prueba", TOKEN_APP_USR, "secreto", permitir_app_usr=True)
        )

    def test_prueba_rechaza_prefijo_desconocido(self):
        with self.assertRaises(ImproperlyConfigured):
            validar_config_mp("prueba", "otro-token", "secreto", permitir_app_usr=True)

    def test_produccion_rechaza_token_test_y_no_lo_muestra(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_config_mp("produccion", TOKEN_PRUEBA, "secreto")
        self.assertNotIn(TOKEN_PRUEBA, str(ctx.exception))

    def test_produccion_acepta_app_usr(self):
        self.assertTrue(validar_config_mp("produccion", TOKEN_APP_USR, "secreto"))

    def test_statement_descriptor(self):
        self.assertEqual(validar_statement_descriptor("PSIQUITO"), "PSIQUITO")
        self.assertEqual(len(validar_statement_descriptor("X" * 22)), 22)
        with self.assertRaises(ImproperlyConfigured):
            validar_statement_descriptor("X" * 23)
        with self.assertRaises(ImproperlyConfigured):
            validar_statement_descriptor("")

    def test_validar_entero(self):
        self.assertEqual(validar_entero("N", "20", 15, 60), 20)
        for valor in ("14", "61", "veinte", None):
            with self.assertRaises(ImproperlyConfigured):
                validar_entero("N", valor, 15, 60)

    def test_site_url_sin_debug_exige_https(self):
        validar_site_url_sin_debug(False, "https://example.com")
        validar_site_url_sin_debug(True, "http://127.0.0.1:8000")
        with self.assertRaises(ImproperlyConfigured):
            validar_site_url_sin_debug(False, "http://example.com")

    def test_site_url_en_produccion_exige_https(self):
        validar_site_url_produccion("produccion", "https://example.com")
        validar_site_url_produccion("prueba", "http://127.0.0.1:8000")
        with self.assertRaises(ImproperlyConfigured):
            validar_site_url_produccion("produccion", "http://example.com")


class OcultarSecretosTests(SimpleTestCase):
    def _filtrar(self, msg, args=None, exc_info=None):
        record = logging.LogRecord("pagos", logging.INFO, __file__, 1, msg, args, exc_info)
        self.assertTrue(OcultarSecretosMP().filter(record))
        return record

    @override_settings(MP_ACCESS_TOKEN="token-configurado-1", MP_WEBHOOK_SECRET="secreto-webhook-2")
    def test_oculta_token_y_secret_configurados_en_mensaje_y_args(self):
        record = self._filtrar("token=%s secret=%s", ("token-configurado-1", "secreto-webhook-2"))
        mensaje = record.getMessage()
        self.assertNotIn("token-configurado-1", mensaje)
        self.assertNotIn("secreto-webhook-2", mensaje)
        self.assertEqual(mensaje, f"token={OCULTO} secret={OCULTO}")

    @override_settings(MP_ACCESS_TOKEN="", MP_WEBHOOK_SECRET="")
    def test_oculta_credenciales_con_pinta_de_mp_aunque_no_esten_configuradas(self):
        record = self._filtrar(f"Authorization: Bearer {TOKEN_PRUEBA} y {TOKEN_APP_USR}")
        mensaje = record.getMessage()
        self.assertNotIn("ejemplofalso", mensaje)
        self.assertEqual(mensaje, f"Authorization: Bearer {OCULTO} y {OCULTO}")

    @override_settings(MP_ACCESS_TOKEN="", MP_WEBHOOK_SECRET="")
    def test_no_toca_textos_normales(self):
        self.assertEqual(self._filtrar("Pago 3: TEST-1 pendiente").getMessage(), "Pago 3: TEST-1 pendiente")

    @override_settings(MP_ACCESS_TOKEN="token-configurado-1", MP_WEBHOOK_SECRET="")
    def test_oculta_el_token_en_el_traceback(self):
        try:
            raise RuntimeError("fallo con token-configurado-1")
        except RuntimeError:
            import sys

            record = self._filtrar("error", exc_info=sys.exc_info())
        self.assertNotIn("token-configurado-1", record.exc_text)
        self.assertIn(OCULTO, record.exc_text)
        texto = logging.Formatter().format(record)
        self.assertNotIn("token-configurado-1", texto)


class _ActoresMixin:
    def _crear_actores(self):
        self.psicologo = Psicologo.objects.create_user(
            username="dra_pagos",
            email="dra_pagos@example.com",
            first_name="Ana",
            last_name="Pagos",
            password="ClaveSegura123!",
            dni="61000001",
            genero="femenino",
            telefono="1122334455",
            matricula="MN-6001",
        )
        self.paciente = Paciente.objects.create_user(
            username="paciente_pagos",
            email="paciente.pagos@example.com",
            first_name="Marta",
            last_name="Pagos",
            password="ClaveSegura123!",
            dni="61000002",
            genero="femenino",
            telefono="1133445566",
            fechaNacimiento=date(1990, 1, 1),
        )
        self.psicologo.pacientes.add(self.paciente)

    def _crear_turno(self, hora=time(10, 0), **extra):
        datos = {
            "fecha": date(2030, 1, 7),
            "hora": hora,
            "modalidad": Turno.MODALIDAD_VIRTUAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": Decimal("20000"),
            "paciente": self.paciente,
            "psicologo": self.psicologo,
        }
        datos.update(extra)
        return Turno.objects.create(**datos)


class MontoACobrarTests(SimpleTestCase):
    def _config(self, modo, **extra):
        return ConfiguracionCobro(modo=modo, **extra)

    def test_sin_pago_no_cobra(self):
        self.assertIsNone(self._config("sin_pago").monto_a_cobrar(Decimal("20000")))

    def test_sena_fija(self):
        config = self._config("sena_fija", monto_fijo=Decimal("5000"))
        self.assertEqual(config.monto_a_cobrar(Decimal("20000")), Decimal("5000.00"))

    def test_sena_fija_mayor_que_el_precio_cobra_el_precio(self):
        config = self._config("sena_fija", monto_fijo=Decimal("5000"))
        self.assertEqual(config.monto_a_cobrar(Decimal("3000")), Decimal("3000.00"))

    def test_sena_fija_con_precio_cero_cobra_la_sena(self):
        config = self._config("sena_fija", monto_fijo=Decimal("5000"))
        self.assertEqual(config.monto_a_cobrar(Decimal("0")), Decimal("5000.00"))

    def test_sena_fija_sin_monto_no_cobra(self):
        self.assertIsNone(self._config("sena_fija").monto_a_cobrar(Decimal("20000")))
        config = self._config("sena_fija", monto_fijo=Decimal("0"))
        self.assertIsNone(config.monto_a_cobrar(Decimal("20000")))

    def test_sena_porcentaje_redondea_half_up(self):
        config = self._config("sena_porcentaje", porcentaje=Decimal("33.33"))
        # 1234.50 * 33.33 / 100 = 411.45885 -> 411.46
        self.assertEqual(config.monto_a_cobrar(Decimal("1234.50")), Decimal("411.46"))
        config = self._config("sena_porcentaje", porcentaje=Decimal("50"))
        # 0.05 * 50 / 100 = 0.025 -> 0.03 (half-up, no half-even)
        self.assertEqual(config.monto_a_cobrar(Decimal("0.05")), Decimal("0.03"))

    def test_sena_porcentaje_con_precio_cero_no_cobra(self):
        config = self._config("sena_porcentaje", porcentaje=Decimal("30"))
        self.assertIsNone(config.monto_a_cobrar(Decimal("0")))

    def test_total(self):
        config = self._config("total")
        self.assertEqual(config.monto_a_cobrar(Decimal("20000")), Decimal("20000.00"))
        self.assertIsNone(config.monto_a_cobrar(Decimal("0")))


class ConfiguracionCobroTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_clean_sena_fija_exige_monto_positivo(self):
        for monto in (None, Decimal("0")):
            config = ConfiguracionCobro(psicologo=self.psicologo, modo="sena_fija", monto_fijo=monto)
            with self.assertRaises(ValidationError) as ctx:
                config.full_clean()
            self.assertIn("monto_fijo", ctx.exception.message_dict)

    def test_clean_sena_porcentaje_exige_porcentaje(self):
        config = ConfiguracionCobro(psicologo=self.psicologo, modo="sena_porcentaje")
        with self.assertRaises(ValidationError) as ctx:
            config.full_clean()
        self.assertIn("porcentaje", ctx.exception.message_dict)

    def test_validadores_de_rango(self):
        config = ConfiguracionCobro(
            psicologo=self.psicologo, modo="sena_porcentaje",
            porcentaje=Decimal("101"), minutos_retencion=10,
        )
        with self.assertRaises(ValidationError) as ctx:
            config.full_clean()
        self.assertIn("porcentaje", ctx.exception.message_dict)
        self.assertIn("minutos_retencion", ctx.exception.message_dict)

    def test_configuracion_valida(self):
        ConfiguracionCobro(psicologo=self.psicologo, modo="total").full_clean()
        ConfiguracionCobro(
            psicologo=self.psicologo, modo="sena_fija", monto_fijo=Decimal("1000")
        ).full_clean()

    @override_settings(PAGO_RETENCION_MINUTOS_DEFAULT=30)
    def test_minutos_retencion_por_defecto_sale_de_settings(self):
        self.assertEqual(ConfiguracionCobro().minutos_retencion, 30)

    def test_configuracion_de_sin_fila_devuelve_sin_pago_no_guardada(self):
        config = configuracion_de(self.psicologo)
        self.assertIsNone(config.pk)
        self.assertEqual(config.modo, ConfiguracionCobro.MODO_SIN_PAGO)
        self.assertEqual(config.psicologo_id, self.psicologo.pk)
        self.assertIsNone(config.monto_a_cobrar(Decimal("20000")))
        # No queda cacheada en el psicólogo.
        with self.assertRaises(ConfiguracionCobro.DoesNotExist):
            self.psicologo.configuracion_cobro

    def test_configuracion_de_con_fila_devuelve_la_guardada(self):
        guardada = ConfiguracionCobro.objects.create(psicologo=self.psicologo, modo="total")
        self.assertEqual(configuracion_de(self.psicologo).pk, guardada.pk)


class PagoTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.turno = self._crear_turno()
        self.pago = Pago.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000")
        )

    def test_cambiar_estado_crea_evento(self):
        evento = cambiar_estado_pago(
            self.pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK,
            mp_payment_id="123456789", detalle_estado="accredited",
        )
        self.assertIsNotNone(evento)
        self.assertEqual(evento.estado_anterior, Pago.ESTADO_PENDIENTE)
        self.assertEqual(evento.estado_nuevo, Pago.ESTADO_APROBADO)
        self.assertEqual(evento.origen, EventoPago.ORIGEN_WEBHOOK)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "123456789")
        self.assertEqual(self.pago.detalle_estado, "accredited")
        self.assertIsNotNone(self.pago.aprobado_en)
        self.assertEqual(self.pago.eventos.count(), 1)

    def test_cambiar_estado_registra_actor(self):
        cambiar_estado_pago(self.pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        evento = cambiar_estado_pago(
            self.pago, Pago.ESTADO_DEVUELTO, EventoPago.ORIGEN_DEVOLUCION_MANUAL,
            actor=self.psicologo, detalle="Devolución pedida por el profesional",
            monto_devuelto=Decimal("5000"),
        )
        self.assertEqual(evento.actor_id, self.psicologo.pk)
        self.assertEqual(evento.estado_anterior, Pago.ESTADO_APROBADO)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000"))

    def test_sin_cambios_no_crea_evento(self):
        resultado = cambiar_estado_pago(self.pago, Pago.ESTADO_PENDIENTE, EventoPago.ORIGEN_SISTEMA)
        self.assertIsNone(resultado)
        self.assertFalse(EventoPago.objects.exists())

    def test_rechaza_estado_origen_o_campo_invalidos(self):
        with self.assertRaises(ValueError):
            cambiar_estado_pago(self.pago, "inventado", EventoPago.ORIGEN_SISTEMA)
        with self.assertRaises(ValueError):
            cambiar_estado_pago(self.pago, Pago.ESTADO_APROBADO, "inventado")
        with self.assertRaises(ValueError):
            cambiar_estado_pago(
                self.pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_SISTEMA, turno=self.turno
            )
        self.assertFalse(EventoPago.objects.exists())

    def test_mp_payment_id_unico(self):
        self.pago.mp_payment_id = "999"
        self.pago.save()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Pago.objects.create(
                turno=self.turno, psicologo=self.psicologo,
                monto=Decimal("5000"), mp_payment_id="999",
            )
        # Varios sin payment id (NULL) conviven.
        Pago.objects.create(turno=self.turno, psicologo=self.psicologo, monto=Decimal("1"))
        Pago.objects.create(turno=self.turno, psicologo=self.psicologo, monto=Decimal("1"))

    def test_turno_con_pagos_no_se_borra(self):
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.turno.delete()


class TurnoUuidTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_cada_turno_tiene_uuid_distinto(self):
        turnos = [self._crear_turno(hora=time(9 + i, 0)) for i in range(5)]
        uuids = {turno.uuid for turno in turnos}
        self.assertEqual(len(uuids), 5)
        for turno in turnos:
            self.assertIsInstance(turno.uuid, uuid.UUID)
        self.assertEqual(Turno.objects.values("uuid").distinct().count(), Turno.objects.count())

    def test_uuid_unico_en_la_base(self):
        turno = self._crear_turno()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._crear_turno(hora=time(11, 0), uuid=turno.uuid)

    def test_estado_pendiente_pago(self):
        turno = self._crear_turno(estado=Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(turno.get_estado_display(), "Pendiente de pago")
        self.assertNotIn(Turno.ESTADO_PENDIENTE_PAGO, Turno.ESTADOS_TURNO)

    def test_etiqueta_estado_pendiente_pago(self):
        from turnos.templatetags.formato import etiqueta_estado

        self.assertEqual(etiqueta_estado("pendiente_pago"), "Pendiente de pago")
        self.assertEqual(etiqueta_estado("realizado"), "Asistió")


class TransicionesPagoTests(_ActoresMixin, TestCase):
    """Contract of ``cambiar_estado_pago``: only the allowed transitions."""

    def setUp(self):
        self._crear_actores()
        self.turno = self._crear_turno()

    def _pago_en(self, estado):
        return Pago.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000"), estado=estado
        )

    def test_mapa_cubre_todos_los_estados(self):
        self.assertEqual(set(TRANSICIONES_PAGO), {e for e, _ in Pago.ESTADO_CHOICES})

    def test_transiciones_permitidas_y_prohibidas(self):
        todos = [e for e, _ in Pago.ESTADO_CHOICES]
        for anterior in todos:
            for nuevo in todos:
                if nuevo == anterior:
                    continue
                with self.subTest(anterior=anterior, nuevo=nuevo):
                    pago = self._pago_en(anterior)
                    if nuevo in TRANSICIONES_PAGO[anterior]:
                        evento = cambiar_estado_pago(pago, nuevo, EventoPago.ORIGEN_SISTEMA)
                        self.assertEqual(evento.estado_anterior, anterior)
                        pago.refresh_from_db()
                        self.assertEqual(pago.estado, nuevo)
                    else:
                        with self.assertRaises(TransicionPagoInvalida):
                            cambiar_estado_pago(pago, nuevo, EventoPago.ORIGEN_SISTEMA)
                        pago.refresh_from_db()
                        self.assertEqual(pago.estado, anterior)
                        self.assertFalse(pago.eventos.exists())

    def test_ejemplos_del_contrato(self):
        permitido = TRANSICIONES_PAGO
        self.assertIn(Pago.ESTADO_APROBADO, permitido[Pago.ESTADO_RECHAZADO])
        self.assertIn(Pago.ESTADO_A_DEVOLVER, permitido[Pago.ESTADO_VENCIDO])
        self.assertIn(Pago.ESTADO_APROBADO, permitido[Pago.ESTADO_CANCELADO])
        self.assertEqual(permitido[Pago.ESTADO_DEVUELTO], frozenset())
        self.assertNotIn(Pago.ESTADO_VENCIDO, permitido[Pago.ESTADO_RECHAZADO])

    def test_aprobado_no_vuelve_a_pendiente(self):
        pago = self._pago_en(Pago.ESTADO_PENDIENTE)
        cambiar_estado_pago(pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        with self.assertRaises(TransicionPagoInvalida):
            cambiar_estado_pago(pago, Pago.ESTADO_PENDIENTE, EventoPago.ORIGEN_WEBHOOK)
        pago.refresh_from_db()
        self.assertEqual(pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(pago.eventos.count(), 1)

    def test_valida_contra_el_estado_guardado_no_la_copia_vieja(self):
        pago = self._pago_en(Pago.ESTADO_PENDIENTE)
        copia_vieja = Pago.objects.get(pk=pago.pk)
        cambiar_estado_pago(pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        # La copia todavía dice "pendiente", pero en la base está aprobado.
        self.assertEqual(copia_vieja.estado, Pago.ESTADO_PENDIENTE)
        with self.assertRaises(TransicionPagoInvalida):
            cambiar_estado_pago(copia_vieja, Pago.ESTADO_VENCIDO, EventoPago.ORIGEN_VENCIMIENTO)
        evento = cambiar_estado_pago(
            copia_vieja, Pago.ESTADO_DEVUELTO, EventoPago.ORIGEN_DEVOLUCION_MANUAL
        )
        self.assertEqual(evento.estado_anterior, Pago.ESTADO_APROBADO)

    def test_mismo_estado_con_campos_actualiza_sin_validar_transicion(self):
        pago = self._pago_en(Pago.ESTADO_DEVUELTO)
        evento = cambiar_estado_pago(
            pago, Pago.ESTADO_DEVUELTO, EventoPago.ORIGEN_WEBHOOK, detalle_estado="refunded"
        )
        self.assertIsNotNone(evento)
        pago.refresh_from_db()
        self.assertEqual(pago.detalle_estado, "refunded")


class CrearPagoTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.turno = self._crear_turno()
        self.otro_psicologo = Psicologo.objects.create_user(
            username="dr_otro_pagos",
            email="dr_otro_pagos@example.com",
            password="ClaveSegura123!",
            dni="61000003",
            matricula="MN-6002",
        )

    def test_clean_exige_el_psicologo_del_turno(self):
        pago = Pago(turno=self.turno, psicologo=self.otro_psicologo, monto=Decimal("1"))
        with self.assertRaises(ValidationError) as ctx:
            pago.full_clean()
        self.assertIn("psicologo", ctx.exception.message_dict)
        Pago(turno=self.turno, psicologo=self.psicologo, monto=Decimal("1")).full_clean()

    def test_crear_pago_usa_el_psicologo_del_turno(self):
        pago = crear_pago(self.turno, Decimal("5000.00"), "ARS")
        self.assertEqual(pago.psicologo_id, self.turno.psicologo_id)
        self.assertEqual(pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(pago.monto, Decimal("5000.00"))

    def test_guardar_configuracion_valida(self):
        config = ConfiguracionCobro(psicologo=self.psicologo, modo="sena_fija")
        with self.assertRaises(ValidationError):
            guardar_configuracion_cobro(config)
        self.assertFalse(ConfiguracionCobro.objects.exists())
        config.monto_fijo = Decimal("3000")
        guardar_configuracion_cobro(config)
        self.assertTrue(ConfiguracionCobro.objects.filter(pk=config.pk).exists())


class LoggingConFiltroTests(SimpleTestCase):
    def test_handlers_de_raiz_y_django_ocultan_secretos(self):
        for nombre in ("", "django", "pagos"):
            logger = logging.getLogger(nombre)
            with self.subTest(logger=nombre or "root"):
                self.assertTrue(logger.handlers)
                for handler in logger.handlers:
                    self.assertTrue(
                        any(isinstance(f, OcultarSecretosMP) for f in handler.filters),
                        handler,
                    )
        self.assertFalse(logging.getLogger("django").propagate)


# --- P3: cliente de Mercado Pago, preferencia, pantalla de pago y retorno ---

import json  # noqa: E402
import re  # noqa: E402
from datetime import datetime, timedelta, timezone as dt_timezone  # noqa: E402
from unittest import mock  # noqa: E402

import requests  # noqa: E402
from django.urls import reverse  # noqa: E402
from django.utils import timezone  # noqa: E402
from mercadopago.errors import MercadoPagoError, MPServerError  # noqa: E402

from . import mp  # noqa: E402
from .services import (  # noqa: E402
    DETALLE_PREFERENCIA_CREADA,
    MAX_EDAD_TOKEN_PAGAR,
    MENSAJE_PAGO_EN_PROCESO,
    MENSAJE_RESERVA_VENCIDA,
    TITULO_SENA,
    TITULO_TOTAL,
    PagoNoIniciable,
    datos_preferencia,
    generar_token_pago,
    iniciar_pago,
    init_point_confiable,
    token_pago_valido,
    url_pagar,
)

# Un token falso que se nota: si aparece en un mensaje o un log, el test falla.
TOKEN_QUE_SE_NOTA = "TOKEN-SECRETISIMO-NO-DEBE-VERSE-0123456789"
INIT_POINT = "https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=123-abc"
# La función real, guardada antes de que los tests la parcheen.
CREAR_PREFERENCIA_REAL = mp.crear_preferencia
RE_FECHA_MP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$")


def _respuesta(status, cuerpo):
    return {"status": status, "response": cuerpo}


@override_settings(MP_HABILITADO=True, MP_ACCESS_TOKEN=TOKEN_QUE_SE_NOTA)
class ClienteMPTests(SimpleTestCase):
    """``pagos.mp`` with the SDK mocked (never a real call)."""

    def setUp(self):
        parche = mock.patch("pagos.mp._sdk")
        self.sdk = parche.start()()
        self.addCleanup(parche.stop)

    def _assert_sin_token(self, exc, logs=()):
        self.assertNotIn(TOKEN_QUE_SE_NOTA, str(exc))
        self.assertNotIn(TOKEN_QUE_SE_NOTA, repr(exc))
        self.assertIsNone(exc.__cause__)
        for linea in logs:
            self.assertNotIn(TOKEN_QUE_SE_NOTA, linea)

    def test_crear_preferencia_devuelve_id_e_init_point_con_idempotencia(self):
        self.sdk.preference.return_value.create.return_value = _respuesta(201, {
            "id": "123-abc",
            "init_point": INIT_POINT,
            "sandbox_init_point": "https://sandbox.mercadopago.com.ar/checkout/v1/redirect?pref_id=123-abc",
        })
        self.assertEqual(
            mp.crear_preferencia({"items": []}, "pref-7"), ("123-abc", INIT_POINT)
        )
        datos, opciones = self.sdk.preference.return_value.create.call_args.args
        self.assertEqual(datos, {"items": []})
        self.assertEqual(opciones.custom_headers, {"x-idempotency-key": "pref-7"})
        self.assertEqual(opciones.connection_timeout, mp.TIMEOUT_SEGUNDOS)

    def test_crear_preferencia_sin_init_point_es_error(self):
        self.sdk.preference.return_value.create.return_value = _respuesta(201, {"id": "1"})
        with self.assertRaises(mp.ErrorMPTransitorio):
            mp.crear_preferencia({}, "pref-1")

    def test_clasificacion_por_status(self):
        casos = {
            400: mp.ErrorMPPermanente, 401: mp.ErrorMPPermanente,
            403: mp.ErrorMPPermanente, 404: mp.ErrorMPPermanente,
            429: mp.ErrorMPTransitorio, 500: mp.ErrorMPTransitorio,
            503: mp.ErrorMPTransitorio,
        }
        for status, clase in casos.items():
            with self.subTest(status=status):
                self.sdk.preference.return_value.create.return_value = _respuesta(
                    status, {"message": f"fallo con Bearer {TOKEN_QUE_SE_NOTA}", "status": status}
                )
                with self.assertLogs("pagos", "WARNING") as logs:
                    with self.assertRaises(clase) as ctx:
                        mp.crear_preferencia({}, "pref-1")
                self.assertEqual(ctx.exception.status, status)
                self.assertIn(str(status), str(ctx.exception))
                self._assert_sin_token(ctx.exception, logs.output)

    def test_errores_de_red_y_del_sdk(self):
        casos = (
            (requests.Timeout(f"timeout Authorization: Bearer {TOKEN_QUE_SE_NOTA}"), mp.ErrorMPTransitorio),
            (requests.ConnectionError(f"sin red {TOKEN_QUE_SE_NOTA}"), mp.ErrorMPTransitorio),
            (MPServerError(502, {"message": TOKEN_QUE_SE_NOTA}), mp.ErrorMPTransitorio),
            (MercadoPagoError(400, {"message": TOKEN_QUE_SE_NOTA}), mp.ErrorMPPermanente),
            (ValueError(f"raro {TOKEN_QUE_SE_NOTA}"), mp.ErrorMPTransitorio),
        )
        for error, clase in casos:
            with self.subTest(error=type(error).__name__):
                self.sdk.payment.return_value.get.side_effect = error
                with self.assertLogs("pagos", "WARNING") as logs:
                    with self.assertRaises(clase) as ctx:
                        mp.obtener_pago("99")
                self._assert_sin_token(ctx.exception, logs.output)

    def test_mensaje_de_mp_truncado(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(400, {"error": "x" * 500})
        with self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                mp.obtener_pago("99")
        self.assertLess(len(str(ctx.exception)), 200)

    def test_obtener_pago_devuelve_solo_los_campos_reducidos(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(200, {
            "id": 99, "status": "approved", "status_detail": "accredited",
            "transaction_amount": 5000, "currency_id": "ARS",
            "external_reference": "uuid", "date_last_updated": "2026-12-12T10:00:00.000-03:00",
            "date_approved": "2026-12-12T10:00:00.000-03:00",
            "transaction_amount_refunded": 0,
            "payer": {"email": "alguien@example.com"}, "card": {"last_four_digits": "1234"},
        })
        datos = mp.obtener_pago("99")
        self.assertEqual(set(datos), set(mp.CAMPOS_PAGO))
        self.assertEqual(datos["status"], "approved")
        self.assertNotIn("alguien@example.com", json.dumps(datos))

    def test_obtener_pago_404_es_permanente(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(404, {"message": "not found"})
        with self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(mp.ErrorMPPermanente):
                mp.obtener_pago("99")

    def test_reembolso_total_y_parcial(self):
        crear = self.sdk.refund.return_value.create
        crear.return_value = _respuesta(201, {"id": 5, "amount": 5000, "status": "approved", "source": {}})
        self.assertEqual(
            mp.reembolsar("99", clave_idempotencia="dev-1"),
            {"id": 5, "amount": 5000, "status": "approved"},
        )
        payment_id, datos, opciones = crear.call_args.args
        self.assertEqual((payment_id, datos), ("99", None))
        self.assertEqual(opciones.custom_headers, {"x-idempotency-key": "dev-1"})

        mp.reembolsar("99", Decimal("1234.565"), clave_idempotencia="dev-2")
        self.assertEqual(crear.call_args.args[1], {"amount": 1234.57})

    @override_settings(MP_HABILITADO=False)
    def test_deshabilitado_no_llama_al_sdk(self):
        for llamada in (
            lambda: mp.crear_preferencia({}, "pref-1"),
            lambda: mp.obtener_pago("1"),
            lambda: mp.reembolsar("1", clave_idempotencia="x"),
        ):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                llamada()
            self.assertEqual(str(ctx.exception), "Cobros deshabilitados")
        self.assertFalse(self.sdk.mock_calls)


class _PagoPendienteMixin(_ActoresMixin):
    """A "pendiente_pago" appointment with its "pendiente" 5000 deposit."""

    def _crear_reserva_pendiente(self, minutos=20, **extra_pago):
        self._crear_actores()
        self.turno = self._crear_turno(
            estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() + timedelta(minutes=minutos),
        )
        datos = {"monto": Decimal("5000.00"), **extra_pago}
        self.pago = Pago.objects.create(turno=self.turno, psicologo=self.psicologo, **datos)


@override_settings(SITE_URL="https://psiquito.example.com", MP_STATEMENT_DESCRIPTOR="PSIQUITO")
class DatosPreferenciaTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()
        # Nombres que se notan, para buscarlos en toda la preferencia.
        self.paciente.first_name, self.paciente.last_name = "Zoilo", "Quintanilla"
        self.paciente.save()
        self.psicologo.first_name, self.psicologo.last_name = "Ximena", "Urquiza"
        self.psicologo.save()
        self.turno.refresh_from_db()

    def test_referencia_titulo_y_sin_datos_personales(self):
        datos = datos_preferencia(self.pago)
        self.assertEqual(datos["external_reference"], str(self.turno.uuid))
        self.assertEqual(datos["items"], [{
            "id": "turno", "title": TITULO_SENA, "quantity": 1,
            "unit_price": 5000.0, "currency_id": "ARS",
        }])
        self.assertIsInstance(datos["items"][0]["unit_price"], float)
        self.assertNotIn("payer", datos)
        texto = json.dumps(datos, ensure_ascii=False)
        for dato in (
            "Zoilo", "Quintanilla", "Ximena", "Urquiza", self.paciente.email,
            self.psicologo.email, "irtual", self.paciente.telefono,
        ):
            self.assertNotIn(dato, texto)
        self.assertEqual(datos["metadata"], {"pago_id": self.pago.pk})

    def test_titulo_total_cuando_cubre_el_precio(self):
        self.pago.monto = self.turno.precio
        self.assertEqual(datos_preferencia(self.pago)["items"][0]["title"], TITULO_TOTAL)

    def test_expiracion_igual_a_la_retencion_con_formato_de_mp(self):
        self.turno.retenido_hasta = datetime(2026, 12, 12, 13, 0, tzinfo=dt_timezone.utc)
        self.turno.save()
        creado = datetime(2026, 12, 12, 12, 40, 30, 123456, tzinfo=dt_timezone.utc)
        Pago.objects.filter(pk=self.pago.pk).update(creado_en=creado)
        self.pago.refresh_from_db()
        datos = datos_preferencia(self.pago)
        self.assertTrue(datos["expires"])
        self.assertEqual(datos["expiration_date_to"], "2026-12-12T10:00:00.000-03:00")
        self.assertRegex(datos["expiration_date_from"], RE_FECHA_MP)
        # Sale de cuándo se creó el pago (menos el margen), no de "ahora".
        self.assertEqual(datos["expiration_date_from"], "2026-12-12T09:39:30.123-03:00")

    def test_el_cuerpo_no_depende_de_la_hora_actual(self):
        datos = datos_preferencia(self.pago)
        mas_tarde = timezone.now() + timedelta(minutes=10)
        with mock.patch("django.utils.timezone.now", return_value=mas_tarde):
            self.assertEqual(datos_preferencia(self.pago), datos)

    def test_tipos_excluidos_cuotas_y_binary_mode(self):
        datos = datos_preferencia(self.pago)
        self.assertTrue(datos["binary_mode"])
        self.assertEqual(
            datos["payment_methods"],
            {"excluded_payment_types": [{"id": "ticket"}, {"id": "atm"}], "installments": 1},
        )
        self.assertEqual(datos["statement_descriptor"], "PSIQUITO")

    def test_con_https_auto_return_y_notification_url(self):
        datos = datos_preferencia(self.pago)
        self.assertEqual(datos["auto_return"], "approved")
        self.assertEqual(
            datos["notification_url"],
            "https://psiquito.example.com/pagos/webhook/?source_news=webhooks",
        )
        self.assertEqual(datos["back_urls"], {
            "success": "https://psiquito.example.com/pagos/retorno/exito/",
            "failure": "https://psiquito.example.com/pagos/retorno/fallo/",
            "pending": "https://psiquito.example.com/pagos/retorno/pendiente/",
        })

    @override_settings(SITE_URL="http://127.0.0.1:8000")
    def test_sin_https_no_hay_auto_return_ni_notification_url(self):
        with self.assertLogs("pagos", "WARNING"):
            datos = datos_preferencia(self.pago)
        self.assertNotIn("auto_return", datos)
        self.assertNotIn("notification_url", datos)
        self.assertTrue(datos["back_urls"]["success"].startswith("http://127.0.0.1:8000/"))


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class IniciarPagoTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()
        parche = mock.patch(
            "pagos.services.mp.crear_preferencia", return_value=("123-abc", INIT_POINT)
        )
        self.crear = parche.start()
        self.addCleanup(parche.stop)

    def test_crea_la_preferencia_una_vez_y_la_reutiliza(self):
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.crear.assert_called_once()
        datos, clave = self.crear.call_args.args
        self.assertEqual(clave, f"pref-{self.pago.pk}")
        self.assertEqual(datos["external_reference"], str(self.turno.uuid))
        self.pago.refresh_from_db()
        self.assertEqual(
            (self.pago.mp_preference_id, self.pago.mp_init_point, self.pago.estado),
            ("123-abc", INIT_POINT, Pago.ESTADO_PENDIENTE),
        )
        evento = EventoPago.objects.get(pago=self.pago)
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo, evento.origen, evento.detalle),
            (Pago.ESTADO_PENDIENTE, Pago.ESTADO_PENDIENTE, EventoPago.ORIGEN_SISTEMA,
             DETALLE_PREFERENCIA_CREADA),
        )

    def test_error_de_mp_no_cambia_nada(self):
        for error in (mp.ErrorMPTransitorio("x"), mp.ErrorMPPermanente("y")):
            self.crear.side_effect = error
            with self.assertRaises(type(error)):
                iniciar_pago(self.pago)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual((self.pago.mp_preference_id, self.pago.mp_init_point), ("", ""))
        self.assertFalse(EventoPago.objects.exists())

    def test_reintento_tras_error_transitorio_manda_la_misma_clave_y_cuerpo(self):
        self.crear.side_effect = [mp.ErrorMPTransitorio("x"), ("123-abc", INIT_POINT)]
        with self.assertRaises(mp.ErrorMPTransitorio):
            iniciar_pago(self.pago)
        mas_tarde = timezone.now() + timedelta(minutes=2)
        with mock.patch("django.utils.timezone.now", return_value=mas_tarde):
            self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.assertEqual(self.crear.call_count, 2)
        primero, segundo = self.crear.call_args_list
        self.assertEqual(primero.args[1], f"pref-{self.pago.pk}")
        self.assertEqual(primero.args, segundo.args)

    def test_retencion_vencida_no_se_puede(self):
        self.turno.retenido_hasta = timezone.now() - timedelta(seconds=1)
        self.turno.save()
        with self.assertRaises(PagoNoIniciable):
            iniciar_pago(self.pago)
        self.crear.assert_not_called()

    def test_con_preferencia_guardada_y_retencion_vencida_no_la_reutiliza(self):
        Pago.objects.filter(pk=self.pago.pk).update(
            mp_preference_id="123-abc", mp_init_point=INIT_POINT
        )
        self.turno.retenido_hasta = timezone.now() - timedelta(seconds=1)
        self.turno.save()
        with self.assertRaises(PagoNoIniciable):
            iniciar_pago(self.pago)

    def test_pago_aprobado_o_en_proceso_no_se_puede(self):
        for estado in (Pago.ESTADO_APROBADO, Pago.ESTADO_EN_PROCESO, Pago.ESTADO_VENCIDO):
            Pago.objects.filter(pk=self.pago.pk).update(estado=estado)
            with self.subTest(estado=estado), self.assertRaises(PagoNoIniciable):
                iniciar_pago(self.pago)
        self.crear.assert_not_called()

    def test_turno_que_ya_no_esta_pendiente_de_pago(self):
        self.turno.estado = Turno.ESTADO_CANCELADO
        self.turno.save()
        with self.assertRaises(PagoNoIniciable):
            iniciar_pago(self.pago)
        self.crear.assert_not_called()

    def test_rechazado_se_puede_reintentar(self):
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_RECHAZADO)
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)

    def test_si_la_retencion_vence_durante_la_llamada_no_guarda(self):
        def vencer(*_args):
            Turno.objects.filter(pk=self.turno.pk).update(
                retenido_hasta=timezone.now() - timedelta(seconds=1)
            )
            return "123-abc", INIT_POINT

        self.crear.side_effect = vencer
        with self.assertRaises(PagoNoIniciable):
            iniciar_pago(self.pago)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.mp_preference_id, "")
        self.assertFalse(EventoPago.objects.exists())


class InitPointConfiableTests(SimpleTestCase):
    def test_hosts(self):
        for url in (
            INIT_POINT,
            "https://mercadopago.com.ar/checkout",
            "https://sandbox.mercadopago.com.ar/checkout/v1/redirect?pref_id=1",
            "https://www.mercadopago.com/checkout",
            "https://www.mercadolibre.com/checkout",
        ):
            self.assertTrue(init_point_confiable(url), url)
        for url in (
            "http://www.mercadopago.com.ar/checkout",
            "https://mercadopago.com.ar.evil.example/checkout",
            "https://evilmercadopago.com.ar/checkout",
            "https://www.mercadopago.com.ar@evil.example/",
            "javascript:alert(1)",
            "//www.mercadopago.com.ar/",
            "",
            None,
        ):
            self.assertFalse(init_point_confiable(url), url)


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class PantallaPagarTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()
        self.url = reverse("pagos:pagar", args=[self.turno.uuid])
        parche = mock.patch(
            "pagos.services.mp.crear_preferencia", return_value=("123-abc", INIT_POINT)
        )
        self.crear = parche.start()
        self.addCleanup(parche.stop)

    def _otro_paciente(self):
        return Paciente.objects.create_user(
            username="otro_paciente_pagos", email="otro.pagos@example.com",
            password="ClaveSegura123!", dni="61000009",
        )

    def test_dueno_logueado_ve_la_pantalla(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, str(self.psicologo))
        self.assertContains(respuesta, "Seña a pagar")
        self.assertContains(respuesta, "Leí y acepto la política de cancelación")
        hora = timezone.localtime(self.turno.retenido_hasta).strftime("%H:%M")
        self.assertContains(respuesta, f"Tenés hasta las {hora}")
        self.assertContains(respuesta, "consultala con el profesional")  # política por defecto
        self.crear.assert_not_called()

    def test_muestra_la_politica_del_profesional(self):
        ConfiguracionCobro.objects.create(
            psicologo=self.psicologo, modo="sena_fija", monto_fijo=Decimal("5000"),
            politica_cancelacion="Reintegro total hasta 24 hs antes.",
        )
        self.client.force_login(self.paciente)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Reintegro total hasta 24 hs antes.")
        self.assertNotContains(respuesta, "consultala con el profesional")

    def test_sin_acceso_es_404(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)  # anónimo
        self.client.force_login(self._otro_paciente())
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"acepta_politica": "on"}).status_code, 404)
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.paciente)
        inexistente = reverse("pagos:pagar", args=[uuid.uuid4()])
        self.assertEqual(self.client.get(inexistente).status_code, 404)
        self.crear.assert_not_called()

    def test_token_valido_da_acceso_sin_login(self):
        url = url_pagar(self.turno, con_token=True)
        self.assertNotEqual(url, self.url)
        self.assertEqual(self.client.get(url).status_code, 200)
        respuesta = self.client.post(url, {"acepta_politica": "on"})
        self.assertRedirects(respuesta, INIT_POINT, fetch_redirect_response=False)

    def test_token_adulterado_o_de_otro_turno_es_404(self):
        token = generar_token_pago(self.turno)
        adulterado = reverse("pagos:pagar_con_token", args=[self.turno.uuid, token[:-2] + "xx"])
        self.assertEqual(self.client.get(adulterado).status_code, 404)

        otro = self._crear_turno(
            hora=time(11, 0), estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        Pago.objects.create(turno=otro, psicologo=self.psicologo, monto=Decimal("5000"))
        token_otro = generar_token_pago(otro)
        cruzado = reverse("pagos:pagar_con_token", args=[self.turno.uuid, token_otro])
        self.assertEqual(self.client.get(cruzado).status_code, 404)
        self.assertFalse(token_pago_valido(token_otro, self.turno))
        self.assertTrue(token_pago_valido(token, self.turno))

    def test_token_vencido_por_antiguedad_es_404(self):
        viejo = timezone.now() - MAX_EDAD_TOKEN_PAGAR - timedelta(seconds=5)
        with mock.patch("django.core.signing.time.time", return_value=viejo.timestamp()):
            token = generar_token_pago(self.turno)
        url = reverse("pagos:pagar_con_token", args=[self.turno.uuid, token])
        self.assertFalse(token_pago_valido(token, self.turno))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"acepta_politica": "on"}).status_code, 404)
        self.crear.assert_not_called()

    def test_token_con_retencion_vencida_muestra_reserva_vencida(self):
        url = url_pagar(self.turno, con_token=True)
        Turno.objects.filter(pk=self.turno.pk).update(
            retenido_hasta=timezone.now() - timedelta(seconds=1)
        )
        respuesta = self.client.get(url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, MENSAJE_RESERVA_VENCIDA)
        self.assertNotContains(respuesta, "Leí y acepto")
        respuesta = self.client.post(url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, MENSAJE_RESERVA_VENCIDA)
        self.crear.assert_not_called()

    def test_token_con_pago_en_proceso_pasada_la_retencion(self):
        # La retención se sostiene con un pago en proceso aunque haya pasado
        # retenido_hasta: el link muestra que se está procesando, no un 404.
        url = url_pagar(self.turno, con_token=True)
        Turno.objects.filter(pk=self.turno.pk).update(
            retenido_hasta=timezone.now() - timedelta(minutes=5)
        )
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_EN_PROCESO)
        respuesta = self.client.get(url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, MENSAJE_PAGO_EN_PROCESO)
        self.assertNotContains(respuesta, "Leí y acepto")
        self.assertNotContains(respuesta, MENSAJE_RESERVA_VENCIDA)

    def test_sin_checkbox_muestra_el_error_y_no_llama_a_mp(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.post(self.url, {})
        self.assertEqual(respuesta.status_code, 200)
        # Una sola vez, ligado al checkbox, que recibe el foco.
        self.assertContains(respuesta, "tenés que aceptar la política de cancelación", count=1)
        self.assertNotContains(respuesta, "form-errors")
        self.assertContains(respuesta, 'aria-invalid="true"')
        self.assertContains(respuesta, 'aria-describedby="id_acepta_politica-error" autofocus')
        self.assertContains(respuesta, 'id="id_acepta_politica-error"')
        self.crear.assert_not_called()

    def test_sin_error_el_checkbox_no_tiene_autofocus(self):
        self.client.force_login(self.paciente)
        self.assertNotContains(self.client.get(self.url), "autofocus")

    def test_post_ok_redirige_al_init_point(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertRedirects(respuesta, INIT_POINT, fetch_redirect_response=False)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.mp_init_point, INIT_POINT)

    def test_init_point_con_host_raro_no_redirige(self):
        self.crear.return_value = ("123-abc", "https://evil.example.com/checkout")
        self.client.force_login(self.paciente)
        with self.assertLogs("pagos", "ERROR"):
            respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "No pudimos iniciar el pago")
        self.assertNotContains(respuesta, "evil.example.com")

    def test_init_point_guardado_no_confiable_no_redirige(self):
        Pago.objects.filter(pk=self.pago.pk).update(
            mp_preference_id="123-abc", mp_init_point="https://evil.example.com/checkout"
        )
        self.client.force_login(self.paciente)
        with self.assertLogs("pagos", "ERROR"):
            respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "No pudimos iniciar el pago")
        self.assertNotContains(respuesta, "evil.example.com")
        self.crear.assert_not_called()

    def test_mp_no_responde_muestra_el_aviso_con_200(self):
        self.client.force_login(self.paciente)
        self.crear.side_effect = mp.ErrorMPTransitorio("x")
        respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'role="alert"')
        self.assertContains(respuesta, "Mercado Pago no responde")
        # Se puede reintentar desde la misma pantalla.
        self.assertContains(respuesta, "con Mercado Pago</button>")

    def test_error_permanente_de_mp_muestra_mensaje_sin_500(self):
        self.client.force_login(self.paciente)
        self.crear.side_effect = mp.ErrorMPPermanente("Mercado Pago respondió 400")
        respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'role="alert"')
        self.assertContains(respuesta, "No pudimos iniciar el pago")
        self.assertNotContains(respuesta, "respondió 400")

    @override_settings(MP_HABILITADO=False)
    def test_con_cobros_deshabilitados_muestra_mensaje_y_no_llama_al_sdk(self):
        self.crear.side_effect = CREAR_PREFERENCIA_REAL
        self.client.force_login(self.paciente)
        with mock.patch("pagos.mp._sdk") as sdk:
            respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        sdk.assert_not_called()
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "No pudimos iniciar el pago")
        self.assertNotContains(respuesta, "Cobros deshabilitados")
        self.pago.refresh_from_db()
        self.assertEqual((self.pago.estado, self.pago.mp_init_point), (Pago.ESTADO_PENDIENTE, ""))

    def test_retencion_vencida_en_el_post_muestra_el_motivo(self):
        self.client.force_login(self.paciente)
        Turno.objects.filter(pk=self.turno.pk).update(
            retenido_hasta=timezone.now() - timedelta(seconds=1)
        )
        respuesta = self.client.post(self.url, {"acepta_politica": "on"})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "La reserva venció")
        self.assertNotContains(respuesta, "con Mercado Pago</button>")
        self.crear.assert_not_called()

    def test_en_proceso_aprobado_o_vencido_muestra_el_estado_sin_boton(self):
        self.client.force_login(self.paciente)
        for estado, texto in (
            (Pago.ESTADO_EN_PROCESO, "Mercado Pago está procesando tu pago"),
            (Pago.ESTADO_APROBADO, "Este pago ya está acreditado"),
        ):
            Pago.objects.filter(pk=self.pago.pk).update(estado=estado)
            with self.subTest(estado=estado):
                respuesta = self.client.get(self.url)
                self.assertContains(respuesta, texto)
                self.assertNotContains(respuesta, "Leí y acepto")
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_PENDIENTE)
        Turno.objects.filter(pk=self.turno.pk).update(
            retenido_hasta=timezone.now() - timedelta(seconds=1)
        )
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "La reserva venció")
        self.assertNotContains(respuesta, "Leí y acepto")

    def test_mis_turnos_tiene_el_boton_pagar_sin_token(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertContains(respuesta, "Pagar ahora")
        self.assertContains(respuesta, f'href="{self.url}"')


class RetornoTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()

    def test_solo_muestran_un_mensaje_sin_tocar_la_base(self):
        textos = {
            "exito": "Si el pago se acreditó, te vamos a confirmar el turno por mail",
            "fallo": "Si es así, podés volver a intentarlo",
            "pendiente": "Si el pago quedó pendiente de acreditación",
        }
        parametros = {
            "payment_id": "987654", "status": "approved",
            "external_reference": str(self.turno.uuid), "preference_id": "123-abc",
            "merchant_order_id": "555",
        }
        antes = (Pago.objects.count(), EventoPago.objects.count(), Turno.objects.count())
        with mock.patch("pagos.mp._sdk") as sdk:
            for estado, texto in textos.items():
                with self.subTest(estado=estado):
                    url = reverse("pagos:retorno", args=[estado])
                    with self.assertNumQueries(0):
                        respuesta = self.client.get(url, parametros)
                    self.assertContains(respuesta, texto)
                    # Nada afirma que el pago llegó: la URL es falsificable.
                    self.assertNotContains(respuesta, "Recibimos tu pago")
                    self.assertNotContains(respuesta, "Pago recibido")
                    self.assertNotContains(respuesta, "987654")
                    self.assertNotContains(respuesta, str(self.turno.uuid))
            sdk.assert_not_called()
        self.assertEqual(
            antes, (Pago.objects.count(), EventoPago.objects.count(), Turno.objects.count())
        )
        self.pago.refresh_from_db()
        self.turno.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    def test_fallo_con_paciente_logueado_ofrece_mis_turnos(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.get(reverse("pagos:retorno", args=["fallo"]))
        self.assertContains(respuesta, reverse("turnos:agenda"))
        self.client.logout()
        respuesta = self.client.get(reverse("pagos:retorno", args=["fallo"]))
        self.assertNotContains(respuesta, "Ir a Mis turnos")

    def test_estado_desconocido_es_404(self):
        self.assertEqual(self.client.get("/pagos/retorno/otro/").status_code, 404)


class WebhookProvisorioTests(SimpleTestCase):
    def test_post_responde_503_sin_csrf_y_get_405(self):
        cliente = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(cliente.post("/pagos/webhook/?source_news=webhooks").status_code, 503)
        self.assertEqual(cliente.get(reverse("pagos:webhook")).status_code, 405)
