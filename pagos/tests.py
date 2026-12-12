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
