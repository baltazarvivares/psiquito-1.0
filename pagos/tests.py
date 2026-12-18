import logging
import uuid
from datetime import date, time
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings

from turnos.models import Paciente, Psicologo, Turno

from .config import (
    validar_config_mp,
    validar_entero,
    origenes_csrf_confiables,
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


CLAVE_CONFIG = "clave-fernet-de-prueba"  # validar_config_mp no la parsea (ya viene validada)


class ValidarConfigMPTests(SimpleTestCase):
    def test_sin_nada_queda_deshabilitado_en_prueba(self):
        self.assertFalse(validar_config_mp("prueba", "", "", "", []))

    def test_completo_habilita_en_los_dos_entornos(self):
        for entorno in ("prueba", "produccion"):
            with self.subTest(entorno=entorno):
                self.assertTrue(
                    validar_config_mp(entorno, "123", "client-secret", "secreto", [CLAVE_CONFIG])
                )

    def test_incompleto_en_prueba_queda_deshabilitado_y_avisa(self):
        from .config import ConfiguracionIncompletaWarning

        with self.assertWarns(ConfiguracionIncompletaWarning):
            self.assertFalse(validar_config_mp("prueba", "123", "", "secreto", [CLAVE_CONFIG]))
        # Solo el secret del webhook: apagado, y también avisa (cualquiera de las cuatro).
        with self.assertWarns(ConfiguracionIncompletaWarning):
            self.assertFalse(validar_config_mp("prueba", "", "", "secreto", []))

    def test_produccion_exige_todo_y_no_muestra_valores(self):
        casos = (
            ("", "", "", [], "MP_CLIENT_ID"),
            ("", "", "secreto", [], "MP_CLIENT_SECRET"),
            ("123", "client-secret", "", [CLAVE_CONFIG], "MP_WEBHOOK_SECRET"),
            ("123", "client-secret", "secreto", [], "MP_TOKENS_CLAVE"),
        )
        for client_id, client_secret, secret, claves, falta in casos:
            with self.subTest(falta=falta):
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    validar_config_mp("produccion", client_id, client_secret, secret, claves)
                mensaje = str(ctx.exception)
                self.assertIn(falta, mensaje)
                for valor in ("client-secret", "secreto", CLAVE_CONFIG):
                    self.assertNotIn(valor, mensaje)

    def test_entorno_invalido(self):
        with self.assertRaises(ImproperlyConfigured):
            validar_config_mp("sandbox", "", "", "", [])

    def test_settings_sin_cuenta_unica(self):
        from django.conf import settings

        self.assertFalse(hasattr(settings, "MP_ACCESS_TOKEN"))
        self.assertFalse(hasattr(settings, "MP_PERMITIR_APP_USR_EN_PRUEBA"))
        self.assertEqual(settings.MP_HABILITADO, settings.MP_MARKETPLACE_CONFIGURADO)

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

    def test_origenes_csrf_toma_el_de_site_url_https(self):
        self.assertEqual(
            origenes_csrf_confiables("https://abc.trycloudflare.com/"),
            ["https://abc.trycloudflare.com"],
        )
        self.assertEqual(origenes_csrf_confiables("http://127.0.0.1:8000"), [])
        self.assertEqual(
            origenes_csrf_confiables(
                "https://psiquito.com.ar",
                ["https://www.psiquito.com.ar", "https://psiquito.com.ar"],
            ),
            ["https://psiquito.com.ar", "https://www.psiquito.com.ar"],
        )

    def test_origenes_csrf_extra_sin_esquema_no_arranca(self):
        with self.assertRaises(ImproperlyConfigured):
            origenes_csrf_confiables("https://psiquito.com.ar", ["psiquito.com.ar"])


class OcultarSecretosTests(SimpleTestCase):
    def _filtrar(self, msg, args=None, exc_info=None):
        record = logging.LogRecord("pagos", logging.INFO, __file__, 1, msg, args, exc_info)
        self.assertTrue(OcultarSecretosMP().filter(record))
        return record

    @override_settings(MP_CLIENT_SECRET="token-configurado-1", MP_WEBHOOK_SECRET="secreto-webhook-2")
    def test_oculta_token_y_secret_configurados_en_mensaje_y_args(self):
        record = self._filtrar("token=%s secret=%s", ("token-configurado-1", "secreto-webhook-2"))
        mensaje = record.getMessage()
        self.assertNotIn("token-configurado-1", mensaje)
        self.assertNotIn("secreto-webhook-2", mensaje)
        self.assertEqual(mensaje, f"token={OCULTO} secret={OCULTO}")

    @override_settings(MP_CLIENT_SECRET="", MP_WEBHOOK_SECRET="")
    def test_oculta_credenciales_con_pinta_de_mp_aunque_no_esten_configuradas(self):
        record = self._filtrar(f"Authorization: Bearer {TOKEN_PRUEBA} y {TOKEN_APP_USR}")
        mensaje = record.getMessage()
        self.assertNotIn("ejemplofalso", mensaje)
        self.assertEqual(mensaje, f"Authorization: Bearer {OCULTO} y {OCULTO}")

    @override_settings(MP_CLIENT_SECRET="", MP_WEBHOOK_SECRET="")
    def test_no_toca_textos_normales(self):
        self.assertEqual(self._filtrar("Pago 3: TEST-1 pendiente").getMessage(), "Pago 3: TEST-1 pendiente")

    @override_settings(MP_CLIENT_SECRET="token-configurado-1", MP_WEBHOOK_SECRET="")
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
        # Un intento cancelado en MP con la retención vigente se puede reintentar.
        self.assertIn(Pago.ESTADO_EN_PROCESO, permitido[Pago.ESTADO_CANCELADO])
        self.assertIn(Pago.ESTADO_RECHAZADO, permitido[Pago.ESTADO_CANCELADO])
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
        # Sin cuenta de MP vinculada no puede cobrar (revalidado al guardar).
        with self.assertRaises(ValidationError) as ctx:
            guardar_configuracion_cobro(config)
        self.assertIn("modo", ctx.exception.message_dict)
        self.assertFalse(ConfiguracionCobro.objects.exists())
        from .models import CuentaMercadoPago

        CuentaMercadoPago.objects.create(
            psicologo=self.psicologo, mp_user_id="1", access_token_cifrado="-",
            refresh_token_cifrado="-", vence_en=timezone.now() + timedelta(days=90),
            live_mode=False,
        )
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

from cryptography.fernet import Fernet  # noqa: E402

from . import mp  # noqa: E402
from .models import CuentaMercadoPago  # noqa: E402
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


@override_settings(MP_HABILITADO=True)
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
            mp.crear_preferencia({"items": []}, "pref-7", access_token=TOKEN_QUE_SE_NOTA), ("123-abc", INIT_POINT)
        )
        datos, opciones = self.sdk.preference.return_value.create.call_args.args
        self.assertEqual(datos, {"items": []})
        self.assertEqual(opciones.custom_headers, {"x-idempotency-key": "pref-7"})
        self.assertEqual(opciones.connection_timeout, mp.TIMEOUT_SEGUNDOS)

    def test_crear_preferencia_sin_init_point_es_error(self):
        self.sdk.preference.return_value.create.return_value = _respuesta(201, {"id": "1"})
        with self.assertRaises(mp.ErrorMPTransitorio):
            mp.crear_preferencia({}, "pref-1", access_token=TOKEN_QUE_SE_NOTA)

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
                        mp.crear_preferencia({}, "pref-1", access_token=TOKEN_QUE_SE_NOTA)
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
                        mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)
                self._assert_sin_token(ctx.exception, logs.output)

    def test_mensaje_de_mp_truncado(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(400, {"error": "x" * 500})
        with self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)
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
        datos = mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)
        self.assertEqual(set(datos), set(mp.CAMPOS_PAGO))
        self.assertEqual(datos["status"], "approved")
        self.assertNotIn("alguien@example.com", json.dumps(datos))

    def test_obtener_pago_de_otro_id_es_permanente(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(200, {
            "id": 100, "status": "approved", "transaction_amount": 5000, "currency_id": "ARS",
        })
        with self.assertLogs("pagos", "ERROR"):
            with self.assertRaises(mp.ErrorMPPermanente):
                mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)
        # El id puede venir como número o como texto: lo que importa es el valor.
        self.sdk.payment.return_value.get.return_value = _respuesta(200, {"id": 99})
        self.assertEqual(mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)["id"], 99)

    def test_obtener_pago_404_es_permanente(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(404, {"message": "not found"})
        with self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(mp.ErrorMPPermanente):
                mp.obtener_pago("99", access_token=TOKEN_QUE_SE_NOTA)

    def test_reembolso_total_y_parcial(self):
        crear = self.sdk.refund.return_value.create
        crear.return_value = _respuesta(201, {"id": 5, "amount": 5000, "status": "approved", "source": {}})
        self.assertEqual(
            mp.reembolsar("99", clave_idempotencia="dev-1", access_token=TOKEN_QUE_SE_NOTA),
            {"id": 5, "amount": 5000, "status": "approved"},
        )
        payment_id, datos, opciones = crear.call_args.args
        self.assertEqual((payment_id, datos), ("99", None))
        self.assertEqual(opciones.custom_headers, {"x-idempotency-key": "dev-1"})

        mp.reembolsar("99", Decimal("1234.565"), clave_idempotencia="dev-2", access_token=TOKEN_QUE_SE_NOTA)
        self.assertEqual(crear.call_args.args[1], {"amount": 1234.57})

    @override_settings(MP_HABILITADO=False)
    def test_deshabilitado_no_llama_al_sdk(self):
        for llamada in (
            lambda: mp.crear_preferencia({}, "pref-1", access_token=TOKEN_QUE_SE_NOTA),
            lambda: mp.obtener_pago("1", access_token=TOKEN_QUE_SE_NOTA),
            lambda: mp.reembolsar("1", clave_idempotencia="x", access_token=TOKEN_QUE_SE_NOTA),
        ):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                llamada()
            self.assertEqual(str(ctx.exception), "Cobros deshabilitados")
        self.assertFalse(self.sdk.mock_calls)


# Cuenta de MP vinculada de ``self.psicologo`` en los tests de cobro: su
# user id (el collector de sus pagos) y la clave con la que se cifra su token
# (por override_settings, no depende de MP_TOKENS_CLAVE del entorno).
VENDEDOR = "777000111"
CLAVE_TOKENS_TESTS = Fernet.generate_key().decode()
REFRESH_VENDEDOR = "TG-0a0a0a0a0a0a0a0a0a0a0a0a-777000111"


class _PagoPendienteMixin(_ActoresMixin):
    """A "pendiente_pago" appointment with its "pendiente" 5000 deposit.

    The psychologist has a linked Mercado Pago account (``self.cuenta_mp``,
    user id ``VENDEDOR``, access token ``TOKEN_QUE_SE_NOTA``).
    """

    def _activar_clave_tokens(self):
        if not getattr(self, "_clave_tokens_activa", False):
            ajuste = override_settings(MP_TOKENS_CLAVES=[CLAVE_TOKENS_TESTS])
            ajuste.enable()
            self.addCleanup(ajuste.disable)
            self._clave_tokens_activa = True

    def _vincular_cuenta(
        self, psicologo=None, mp_user_id=VENDEDOR, access_token=TOKEN_QUE_SE_NOTA,
        vence_en_dias=150, requiere_revincular=False,
    ):
        self._activar_clave_tokens()
        cuenta = CuentaMercadoPago(
            psicologo=psicologo or self.psicologo, mp_user_id=mp_user_id, live_mode=False,
        )
        cuenta.set_tokens(access_token, REFRESH_VENDEDOR, 60)
        cuenta.vence_en = timezone.now() + timedelta(days=vence_en_dias)
        cuenta.requiere_revincular = requiere_revincular
        cuenta.save()
        return cuenta

    def _crear_reserva_pendiente(self, minutos=20, **extra_pago):
        self._crear_actores()
        self.cuenta_mp = self._vincular_cuenta()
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
        self.assertEqual(clave, f"pref-{self.pago.pk}-{VENDEDOR}")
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
        self.assertEqual(primero.args[1], f"pref-{self.pago.pk}-{VENDEDOR}")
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
        def vencer(*_args, **_kwargs):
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
            mp_preference_id="123-abc", mp_init_point="https://evil.example.com/checkout",
            mp_collector_id=VENDEDOR,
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
        self.assertContains(respuesta, '<button type="submit" class="btn-mp">')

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
        self.assertNotContains(respuesta, 'class="btn-mp"')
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
        self.assertContains(respuesta, "Pagar $ 5.000 con Mercado Pago")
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


# --- P4: webhook firmado, procesamiento del pago y reconciliación ---

import hashlib  # noqa: E402
import hmac  # noqa: E402
import time as time_mod  # noqa: E402
from io import StringIO  # noqa: E402

from django.core import mail  # noqa: E402
from django.core.management import CommandError, call_command  # noqa: E402
from mercadopago.webhook import WebhookSignatureValidator  # noqa: E402

from turnos import services as turnos_services  # noqa: E402

from . import conciliacion, firma  # noqa: E402
from .services import (  # noqa: E402
    MENSAJE_PAGO_APROBADO,
    MENSAJE_RESERVA_NO_PENDIENTE,
    PREFIJO_PAGO_ADICIONAL,
    motivo_no_pagable,
    pago_del_turno,
)

SECRET_WEBHOOK = "secreto-del-webhook-que-se-nota-42"
URL_WEBHOOK = "/pagos/webhook/"


def _header_firmado_sin_normalizar(data_id, request_id, ts):
    """``x-signature`` over the manifest with ``data_id`` as is (not lowercased)."""
    manifest = f"id:{data_id};request-id:{request_id};ts:{ts};"
    v1 = hmac.new(SECRET_WEBHOOK.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return f"ts={ts},v1={v1}"


class FirmaWebhookTests(SimpleTestCase):
    """``pagos.firma`` (pure functions, no request)."""

    AHORA = 1_765_000_000  # Unix time fijo (segundos).

    def _header(self, data_id="123", request_id="req-1", ts=None, secret=SECRET_WEBHOOK):
        ts = self.AHORA if ts is None else ts
        return f"ts={ts},v1={firma.calcular_firma(secret, data_id, request_id, ts)}"

    def _validar(self, header, data_id="123", request_id="req-1", tolerancia=300):
        firma.validar_firma(header, request_id, data_id, SECRET_WEBHOOK, tolerancia, ahora=self.AHORA)

    def _motivo(self, *args, **kwargs):
        with self.assertRaises(firma.FirmaInvalida) as ctx:
            self._validar(*args, **kwargs)
        return ctx.exception.motivo

    def test_manifest_segun_la_doc_y_omitiendo_partes_ausentes(self):
        self.assertEqual(firma.armar_manifest("123", "req-1", "17"), "id:123;request-id:req-1;ts:17;")
        self.assertEqual(firma.armar_manifest("", "req-1", "17"), "request-id:req-1;ts:17;")
        self.assertEqual(firma.armar_manifest("123", None, "17"), "id:123;ts:17;")
        self.assertEqual(firma.armar_manifest("ABC", None, "17"), "id:abc;ts:17;")

    def test_firma_valida_en_segundos_y_en_milisegundos(self):
        self._validar(self._header())
        self._validar(self._header(ts=self.AHORA * 1000 + 250))
        # Orden y espacios del header no importan.
        v1 = firma.calcular_firma(SECRET_WEBHOOK, "123", "req-1", self.AHORA)
        self._validar(f" v1={v1} , ts={self.AHORA}")

    def test_coincide_con_el_validador_del_sdk(self):
        WebhookSignatureValidator.validate(
            self._header(), "req-1", "123", SECRET_WEBHOOK, tolerance_seconds=300,
            now=lambda: self.AHORA * 1000,
        )

    def test_data_id_alfanumerico_se_firma_en_minusculas(self):
        self._validar(self._header(data_id="abc123"), data_id="ABC123")
        # Firmado con el id en mayúsculas (no es lo que hace MP): no coincide.
        self.assertEqual(
            self._motivo(_header_firmado_sin_normalizar("ABC123", "req-1", self.AHORA),
                         data_id="ABC123"),
            firma.MOTIVO_FIRMA_NO_COINCIDE,
        )

    def test_firma_invalida_ausente_mal_formada_y_vencida(self):
        self.assertEqual(self._motivo(None), firma.MOTIVO_SIN_FIRMA)
        self.assertEqual(self._motivo("   "), firma.MOTIVO_SIN_FIRMA)
        self.assertEqual(self._motivo("cualquier-cosa"), firma.MOTIVO_FIRMA_MAL_FORMADA)
        self.assertEqual(self._motivo(f"ts={self.AHORA}"), firma.MOTIVO_FIRMA_MAL_FORMADA)
        self.assertEqual(self._motivo("ts=abc,v1=00"), firma.MOTIVO_FIRMA_MAL_FORMADA)
        self.assertEqual(self._motivo(f"ts={self.AHORA},v1=ñ"), firma.MOTIVO_FIRMA_MAL_FORMADA)
        # "²" es isdigit() pero no es un dígito ASCII (int() no lo acepta).
        self.assertEqual(self._motivo("ts=17²,v1=00"), firma.MOTIVO_FIRMA_MAL_FORMADA)
        self.assertEqual(
            self._motivo(self._header(secret="otro-secret")), firma.MOTIVO_FIRMA_NO_COINCIDE
        )
        self.assertEqual(
            self._motivo(self._header(), data_id="124"), firma.MOTIVO_FIRMA_NO_COINCIDE
        )
        self.assertEqual(
            self._motivo(self._header(), request_id="req-2"), firma.MOTIVO_FIRMA_NO_COINCIDE
        )
        for ts in (self.AHORA - 301, self.AHORA + 301, (self.AHORA - 301) * 1000):
            self.assertEqual(
                self._motivo(self._header(ts=ts)), firma.MOTIVO_FUERA_DE_TOLERANCIA
            )

    def test_sin_secret_rechaza(self):
        with self.assertRaises(firma.FirmaInvalida) as ctx:
            firma.validar_firma(self._header(), "req-1", "123", "", 300, ahora=self.AHORA)
        self.assertEqual(ctx.exception.motivo, firma.MOTIVO_SIN_SECRET)


@override_settings(MP_HABILITADO=True)
class BuscarPagosMPTests(SimpleTestCase):
    def setUp(self):
        parche = mock.patch("pagos.mp._sdk")
        self.sdk = parche.start()()
        self.addCleanup(parche.stop)

    def test_devuelve_solo_los_campos_reducidos(self):
        buscar = self.sdk.payment.return_value.search
        buscar.return_value = _respuesta(200, {
            "paging": {"total": 1},
            "results": [{"id": 9, "status": "approved", "payer": {"email": "x@example.com"}}],
        })
        pagos = mp.buscar_pagos("uuid-1", access_token=TOKEN_QUE_SE_NOTA)
        self.assertEqual(pagos[0]["id"], 9)
        self.assertNotIn("payer", pagos[0])
        self.assertEqual(set(pagos[0]), set(mp.CAMPOS_PAGO))
        self.assertEqual(buscar.call_args.args[0]["external_reference"], "uuid-1")

    def test_errores_transitorios_y_respuesta_rara(self):
        buscar = self.sdk.payment.return_value.search
        buscar.return_value = _respuesta(500, {"message": "boom"})
        with self.assertRaises(mp.ErrorMPTransitorio):
            mp.buscar_pagos("uuid-1", access_token=TOKEN_QUE_SE_NOTA)
        buscar.return_value = _respuesta(200, {"results": "no-es-lista"})
        with self.assertRaises(mp.ErrorMPTransitorio):
            mp.buscar_pagos("uuid-1", access_token=TOKEN_QUE_SE_NOTA)

    @override_settings(MP_HABILITADO=False)
    def test_deshabilitado_no_llama_al_sdk(self):
        with self.assertRaises(mp.ErrorMPPermanente):
            mp.buscar_pagos("uuid-1", access_token=TOKEN_QUE_SE_NOTA)
        self.assertFalse(self.sdk.mock_calls)


class _NotificacionesMPMixin(_PagoPendienteMixin):
    """MP payment data for ``self.turno`` / ``self.pago`` (with a preference)."""

    def _preparar(self, minutos=20):
        self._crear_reserva_pendiente(minutos=minutos)
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        self.instante_mp = timezone.now()

    def _datos_mp(self, status="approved", payment_id="123", segundos=0, **extra):
        fecha = (self.instante_mp + timedelta(seconds=segundos)).isoformat(timespec="milliseconds")
        datos = {
            "id": int(payment_id),
            "status": status,
            "status_detail": "accredited" if status == "approved" else status,
            "transaction_amount": 5000.0,
            "currency_id": "ARS",
            "external_reference": str(self.turno.uuid),
            "date_last_updated": fecha,
            "date_approved": fecha if status == "approved" else None,
            "transaction_amount_refunded": 0,
            "collector_id": int(VENDEDOR),
        }
        datos.update(extra)
        return datos

    def _procesar(self, datos, *args, **kwargs):
        """``conciliacion.procesar_pago_mp`` with the psychologist's linked account."""
        return conciliacion.procesar_pago_mp(datos, self.cuenta_mp, *args, **kwargs)

    def _mails_paciente(self):
        return [m for m in mail.outbox if self.paciente.email in m.to]

    def _eventos(self, **filtros):
        return EventoPago.objects.filter(pago=self.pago, **filtros)

    def _vencer_retencion(self):
        self.turno.retenido_hasta = timezone.now() - timedelta(minutes=5)
        self.turno.save(update_fields=["retenido_hasta"])


@override_settings(
    MP_HABILITADO=True,
    MP_WEBHOOK_SECRET=SECRET_WEBHOOK,
    MP_WEBHOOK_TOLERANCIA_SEGUNDOS=300,
    SITE_URL="https://psiquito.example.com",
)
class WebhookTests(_NotificacionesMPMixin, TestCase):
    def setUp(self):
        self._preparar()
        parche = mock.patch("pagos.mp.obtener_pago")
        self.obtener = parche.start()
        self.addCleanup(parche.stop)
        self.cliente = self.client_class(enforce_csrf_checks=True)

    def _notificar(
        self, payment_id="123", tipo="payment", ts=None, request_id="req-1",
        firma_data_id=None, secret=SECRET_WEBHOOK, cuerpo=None, x_signature=None,
        query=None,
    ):
        ts = int(time_mod.time()) if ts is None else ts
        if x_signature is None:
            id_firmado = payment_id if firma_data_id is None else firma_data_id
            v1 = firma.calcular_firma(secret, id_firmado, request_id, ts)
            x_signature = f"ts={ts},v1={v1}"
        if query is None:
            query = f"?source_news=webhooks&vendedor={VENDEDOR}&data.id={payment_id}&type={tipo}"
        if cuerpo is None:
            cuerpo = json.dumps({
                "action": "payment.updated", "api_version": "v1", "type": tipo,
                "data": {"id": payment_id}, "live_mode": False,
            })
        headers = {"HTTP_X_REQUEST_ID": request_id}
        if x_signature:
            headers["HTTP_X_SIGNATURE"] = x_signature
        with self.captureOnCommitCallbacks(execute=True):
            return self.cliente.post(
                URL_WEBHOOK + query, cuerpo, content_type="application/json", **headers
            )

    def _refrescar(self):
        self.turno.refresh_from_db()
        self.pago.refresh_from_db()

    # -- firma, método y formato -------------------------------------------

    def test_get_es_405(self):
        self.assertEqual(self.cliente.get(URL_WEBHOOK).status_code, 405)

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado_responde_503(self):
        self.assertEqual(self._notificar().status_code, 503)
        self.obtener.assert_not_called()

    def test_firma_invalida_ausente_o_vencida_es_401_sin_procesar(self):
        with self.assertLogs("pagos", "WARNING") as logs:
            casos = (
                self._notificar(secret="otro-secret"),
                self._notificar(x_signature=""),
                self._notificar(ts=int(time_mod.time()) - 3600),
                self._notificar(firma_data_id="999"),
            )
        for respuesta in casos:
            self.assertEqual(respuesta.status_code, 401)
        self.obtener.assert_not_called()
        texto = "\n".join(logs.output)
        self.assertNotIn(SECRET_WEBHOOK, texto)
        self.assertNotIn("v1=", texto)
        self.assertIn(firma.MOTIVO_SIN_FIRMA, texto)
        self.assertIn(firma.MOTIVO_FIRMA_NO_COINCIDE, texto)
        self.assertIn(firma.MOTIVO_FUERA_DE_TOLERANCIA, texto)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)

    def test_ts_en_milisegundos_se_acepta(self):
        self.obtener.return_value = self._datos_mp()
        self.assertEqual(self._notificar(ts=int(time_mod.time() * 1000)).status_code, 200)

    def test_data_id_con_mayusculas_se_firma_en_minusculas(self):
        # La firma pasa (no es 401) con el data.id en minúsculas; después no
        # es un id de pago numérico: 400.
        respuesta = self._notificar(payment_id="ABC123", firma_data_id="abc123")
        self.assertEqual(respuesta.status_code, 400)
        ts = int(time_mod.time())
        respuesta = self._notificar(
            payment_id="ABC123",
            x_signature=_header_firmado_sin_normalizar("ABC123", "req-1", ts),
        )
        self.assertEqual(respuesta.status_code, 401)
        self.obtener.assert_not_called()

    def test_tipo_que_no_es_payment_se_ignora_con_200(self):
        self.assertEqual(self._notificar(tipo="merchant_order").status_code, 200)
        self.assertEqual(self._notificar(query="?data.id=123&topic=chargebacks").status_code, 200)
        # Sin tipo en la query: vale el del cuerpo.
        cuerpo = json.dumps({"type": "plan", "data": {"id": "123"}})
        self.assertEqual(self._notificar(query="?data.id=123", cuerpo=cuerpo).status_code, 200)
        self.obtener.assert_not_called()

    def test_tipo_payment_en_el_cuerpo_se_procesa(self):
        self.obtener.return_value = self._datos_mp()
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": int(VENDEDOR)})
        self.assertEqual(self._notificar(query="?data.id=123", cuerpo=cuerpo).status_code, 200)
        self.obtener.assert_called_once_with("123", access_token=TOKEN_QUE_SE_NOTA)

    def test_cuerpo_invalido_o_sin_data_id_es_400(self):
        self.assertEqual(self._notificar(cuerpo="{no es json").status_code, 400)
        self.assertEqual(self._notificar(cuerpo="[1, 2]").status_code, 400)
        self.assertEqual(self._notificar(cuerpo="").status_code, 400)
        self.assertEqual(self._notificar(payment_id="", query="?type=payment").status_code, 400)
        self.obtener.assert_not_called()

    # -- errores de Mercado Pago ------------------------------------------

    def test_error_transitorio_es_503_para_que_mp_reintente(self):
        self.obtener.side_effect = mp.ErrorMPTransitorio("MP no respondió", status=502)
        self.assertEqual(self._notificar().status_code, 503)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)

    def test_pago_inexistente_es_200(self):
        self.obtener.side_effect = mp.ErrorMPPermanente("no existe", status=404)
        self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)

    def test_token_rechazado_es_500_para_que_mp_reintente(self):
        self.obtener.side_effect = mp.ErrorMPPermanente("no autorizado", status=401)
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 500)

    def test_pago_de_un_turno_desconocido_es_200(self):
        self.obtener.return_value = self._datos_mp(external_reference=str(uuid.uuid4()))
        self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertIsNone(self.pago.mp_payment_id)

    # -- aprobado -------------------------------------------------------------

    def test_aprobado_con_retencion_vigente_confirma_y_manda_un_mail(self):
        self.obtener.return_value = self._datos_mp()
        self.assertEqual(self._notificar().status_code, 200)
        self.obtener.assert_called_once_with("123", access_token=TOKEN_QUE_SE_NOTA)
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "123")
        self.assertEqual(self.pago.detalle_estado, "accredited")
        self.assertIsNotNone(self.pago.aprobado_en)
        self.assertEqual(
            self.pago.mp_fecha_ultima_actualizacion.replace(microsecond=0),
            self.instante_mp.replace(microsecond=0),
        )
        self.assertEqual(len(self._mails_paciente()), 1)
        evento = self._eventos(estado_nuevo=Pago.ESTADO_APROBADO).get()
        self.assertEqual(evento.origen, EventoPago.ORIGEN_WEBHOOK)

    def test_turno_pagado_no_se_pide_reconfirmar(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(self.turno.get_estado_display(), "Confirmado")
        # Aunque la reserva sea vieja, no entra en el pedido de reconfirmación.
        Turno.objects.filter(pk=self.turno.pk).update(
            creado_en=timezone.now() - timedelta(days=3)
        )
        ahora = timezone.now()
        self.assertNotIn(
            self.turno, turnos_services.turnos_para_reconfirmar(self.turno.fecha, ahora)
        )
        self.assertFalse(turnos_services.marcar_reconfirmacion_enviada(self.turno, ahora))

    def test_mails_de_turno_pagado_dicen_confirmado_y_pagado(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        (al_paciente,) = self._mails_paciente()
        (al_profesional,) = [m for m in mail.outbox if self.psicologo.email in m.to]
        self.assertIn("quedó confirmado", al_paciente.subject)
        self.assertIn("Tu pago se acreditó y tu turno quedó confirmado", al_paciente.body)
        self.assertIn("Seña pagada: $ 5.000", al_paciente.body)
        self.assertIn("No hace falta que confirmes tu asistencia", al_paciente.body)
        self.assertIn("el resto del valor del turno lo arreglás", al_paciente.body.lower())
        self.assertNotIn("te vamos a enviar un mail para que confirmes", al_paciente.body)
        self.assertIn("Turno pagado y confirmado", al_profesional.subject)
        self.assertIn("lo pagó por Mercado Pago (seña de $ 5.000)", al_profesional.body)
        self.assertIn("Queda confirmado", al_profesional.body)
        self.assertNotIn("pre-confirmado", al_profesional.body)
        self.assertNotIn("le pediremos al paciente que confirme", al_profesional.body)

    def test_mail_de_turno_pagado_total_a_cuenta_nueva(self):
        self.paciente.set_unusable_password()
        self.paciente.save(update_fields=["password"])
        Pago.objects.filter(pk=self.pago.pk).update(monto=Decimal("20000.00"))
        self.obtener.return_value = self._datos_mp(transaction_amount=20000.0)
        self._notificar()
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        (al_paciente,) = self._mails_paciente()
        self.assertIn("Creamos tu cuenta en Psiquito", al_paciente.body)
        self.assertIn("Pago total del turno: $ 20.000", al_paciente.body)
        self.assertIn("No hace falta que confirmes tu asistencia", al_paciente.body)
        self.assertNotIn("arreglás con el profesional", al_paciente.body)
        self.assertNotIn("te vamos a enviar un mail para que confirmes", al_paciente.body)

    def test_misma_notificacion_dos_veces_un_solo_mail_y_evento(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        mails = len(mail.outbox)
        eventos = EventoPago.objects.count()
        self.assertEqual(self._notificar(request_id="req-2").status_code, 200)
        self.assertEqual(len(mail.outbox), mails)
        self.assertEqual(len(self._mails_paciente()), 1)
        self.assertEqual(EventoPago.objects.count(), eventos)
        # Y procesando los mismos datos directo (p. ej. el rescate).
        self.assertEqual(
            self._procesar(self._datos_mp()), conciliacion.RESULTADO_SIN_CAMBIOS
        )
        self.assertEqual(EventoPago.objects.count(), eventos)

    def test_aprobado_tardio_con_la_reserva_liberada_y_el_horario_tomado_queda_a_devolver(self):
        self._vencer_retencion()
        self.assertEqual(turnos_services.liberar_pagos_vencidos(), 1)
        otro = self._crear_turno(hora=time(10, 0))
        self.obtener.return_value = self._datos_mp()
        self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(self.pago.mp_payment_id, "123")
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)
        otro.refresh_from_db()
        self.assertEqual(otro.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(self._mails_paciente(), [])
        evento = self._eventos().last()
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_VENCIDO, Pago.ESTADO_A_DEVOLVER),
        )

    def test_aprobado_tardio_sin_liberar_con_superposicion_pasa_por_aprobado_y_a_devolver(self):
        self._vencer_retencion()
        self._crear_turno(hora=time(10, 30))
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(
            list(self._eventos().values_list("estado_anterior", "estado_nuevo")),
            [
                (Pago.ESTADO_PENDIENTE, Pago.ESTADO_APROBADO),
                (Pago.ESTADO_APROBADO, Pago.ESTADO_A_DEVOLVER),
            ],
        )
        self.assertEqual(self._mails_paciente(), [])
        # Repetida: nada nuevo.
        self._notificar(request_id="req-2")
        self.assertEqual(self._eventos().count(), 2)

    def test_aprobado_tardio_con_el_horario_libre_confirma(self):
        self._vencer_retencion()
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(len(self._mails_paciente()), 1)

    def _pagos_adicionales(self):
        return Pago.objects.filter(turno=self.turno).exclude(pk=self.pago.pk)

    def test_monto_distinto_no_toca_el_pago_y_registra_otro_a_devolver(self):
        self.obtener.return_value = self._datos_mp(transaction_amount=1.0)
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        # El pago original no se toca: sigue pendiente y se puede pagar bien.
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertIsNone(self.pago.mp_payment_id)
        self.assertFalse(self._eventos().exists())
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertIsNone(motivo_no_pagable(self.turno, self.pago))
        self.assertEqual(pago_del_turno(self.turno), self.pago)
        # El cobro por otro monto queda como otro pago del turno, a devolver.
        otro = self._pagos_adicionales().get()
        self.assertEqual(otro.mp_payment_id, "123")
        self.assertEqual(otro.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(otro.monto, Decimal("1.00"))
        self.assertEqual(otro.mp_preference_id, "pref-1")
        self.assertTrue(otro.es_adicional)
        self.pago.refresh_from_db()
        self.assertFalse(self.pago.es_adicional)
        evento = otro.eventos.get()
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_A_DEVOLVER, Pago.ESTADO_A_DEVOLVER),
        )
        self.assertTrue(evento.detalle.startswith(PREFIJO_PAGO_ADICIONAL))
        self.assertIn(conciliacion.DETALLE_MONTO_DISTINTO, evento.detalle)
        self.assertEqual(self._mails_paciente(), [])
        # Repetida: no crea otro pago ni otro evento.
        self._notificar(request_id="req-2")
        self.assertEqual(self._pagos_adicionales().count(), 1)
        self.assertEqual(otro.eventos.count(), 1)
        # Después paga bien (otro payment id): se aprueba el pago original.
        self.obtener.return_value = self._datos_mp(payment_id="124", segundos=60)
        self._notificar(payment_id="124")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(len(self._mails_paciente()), 1)
        otro.refresh_from_db()
        self.assertEqual(otro.estado, Pago.ESTADO_A_DEVOLVER)
        # Y la devolución del cobro equivocado se aplica a ese pago.
        self.obtener.return_value = self._datos_mp(
            "refunded", transaction_amount=1.0, transaction_amount_refunded=1.0, segundos=120
        )
        self._notificar(request_id="req-3")
        otro.refresh_from_db()
        self.assertEqual(otro.estado, Pago.ESTADO_DEVUELTO)

    def test_moneda_distinta_registra_otro_pago_a_devolver(self):
        self.obtener.return_value = self._datos_mp(currency_id="USD")
        with self.assertLogs("pagos", "ERROR"):
            self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertIsNone(self.pago.mp_payment_id)
        otro = self._pagos_adicionales().get()
        self.assertEqual((otro.estado, otro.moneda), (Pago.ESTADO_A_DEVOLVER, "USD"))

    def test_monto_distinto_en_proceso_tambien_queda_a_devolver(self):
        self.obtener.return_value = self._datos_mp("in_process", transaction_amount=1.0)
        with self.assertLogs("pagos", "ERROR"):
            self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(self._pagos_adicionales().get().estado, Pago.ESTADO_A_DEVOLVER)

    def test_monto_distinto_sin_dinero_se_ignora(self):
        for numero, status in enumerate(("rejected", "cancelled"), start=1):
            with self.subTest(status=status):
                self.obtener.return_value = self._datos_mp(
                    status, payment_id=str(200 + numero), transaction_amount=1.0
                )
                with self.assertLogs("pagos", "INFO") as logs:
                    self.assertEqual(self._notificar(payment_id=str(200 + numero)).status_code, 200)
                self.assertIn("sin dinero", "\n".join(logs.output))
                self._refrescar()
                self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
                self.assertIsNone(self.pago.mp_payment_id)
                self.assertFalse(self._pagos_adicionales().exists())
                self.assertFalse(EventoPago.objects.exists())

    # -- otros estados ------------------------------------------------------

    def test_rechazado_y_despues_se_puede_reintentar(self):
        self.obtener.return_value = self._datos_mp(
            "rejected", status_detail="cc_rejected_insufficient_amount"
        )
        self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.assertEqual(self.pago.detalle_estado, "cc_rejected_insufficient_amount")
        self.assertIsNone(motivo_no_pagable(self.turno, self.pago))
        # Reintento aprobado en la misma preferencia (otro payment id).
        self.obtener.return_value = self._datos_mp("approved", payment_id="124", segundos=60)
        self._notificar(payment_id="124")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        # El rechazo viejo llega tarde: no cambia nada.
        self.obtener.return_value = self._datos_mp("rejected", payment_id="123")
        self._notificar(payment_id="123")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")

    def test_en_proceso_sostiene_la_retencion(self):
        self.obtener.return_value = self._datos_mp("in_process", status_detail="pending_contingency")
        self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_EN_PROCESO)
        # La retención vence, pero el barrido no la libera.
        mas_tarde = timezone.now() + timedelta(hours=1)
        self.assertEqual(turnos_services.liberar_pagos_vencidos(ahora=mas_tarde), 0)
        self.assertTrue(
            Turno.objects.filter(
                turnos_services.q_ocupa_horario(mas_tarde), pk=self.turno.pk
            ).exists()
        )
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        # Después se aprueba.
        self.obtener.return_value = self._datos_mp("approved", segundos=60)
        self._notificar(request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)

    def test_dos_pestanas_el_aprobado_gana_al_rechazo_mas_nuevo(self):
        # Pestaña A rechazada a T+10, pestaña B aprobada a T+8: la de A se
        # procesa primero. La de B es "más vieja" pero es otro pago de MP, con
        # dinero: no se descarta.
        self.obtener.return_value = self._datos_mp("rejected", payment_id="123", segundos=600)
        self._notificar(payment_id="123")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.obtener.return_value = self._datos_mp("approved", payment_id="124", segundos=480)
        self.assertEqual(self._notificar(payment_id="124").status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(len(self._mails_paciente()), 1)
        # El rechazo de A repetido no cambia nada.
        self.obtener.return_value = self._datos_mp("rejected", payment_id="123", segundos=600)
        self._notificar(payment_id="123", request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(Pago.objects.filter(turno=self.turno).count(), 1)

    def test_entre_dos_intentos_sin_dinero_gana_el_mas_nuevo(self):
        self.obtener.return_value = self._datos_mp("rejected", payment_id="123", segundos=600)
        self._notificar(payment_id="123")
        self.assertEqual(
            self._procesar(
                self._datos_mp("cancelled", payment_id="124", segundos=480)
            ),
            conciliacion.RESULTADO_VIEJO,
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.assertEqual(self.pago.mp_payment_id, "123")

    def test_notificacion_vieja_se_descarta(self):
        self.obtener.return_value = self._datos_mp("approved", segundos=60)
        self._notificar()
        eventos = EventoPago.objects.count()
        self.obtener.return_value = self._datos_mp("in_process", segundos=0)
        self.assertEqual(self._notificar(request_id="req-2").status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(EventoPago.objects.count(), eventos)
        self.assertEqual(
            self._procesar(self._datos_mp("in_process", segundos=0)),
            conciliacion.RESULTADO_VIEJO,
        )

    def test_transicion_no_permitida_responde_200_y_no_cambia(self):
        self._vencer_retencion()
        turnos_services.liberar_pagos_vencidos()
        self.obtener.return_value = self._datos_mp("in_process")
        self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_VENCIDO)

    def test_cancelado_con_retencion_vigente_se_puede_reintentar(self):
        self.obtener.return_value = self._datos_mp("cancelled")
        self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_CANCELADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertIsNone(motivo_no_pagable(self.turno, self.pago))
        with mock.patch(
            "pagos.services.mp.crear_preferencia", return_value=("pref-2", INIT_POINT)
        ) as crear:
            self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        crear.assert_called_once()
        # La pantalla de pago lo ofrece.
        self.client.force_login(self.paciente)
        respuesta = self.client.get(reverse("pagos:pagar", args=[self.turno.uuid]))
        self.assertContains(respuesta, "Leí y acepto la política de cancelación")
        # Reintento en proceso y después aprobado (otro payment id).
        self.obtener.return_value = self._datos_mp("in_process", payment_id="124", segundos=60)
        self._notificar(payment_id="124")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_EN_PROCESO)
        self.obtener.return_value = self._datos_mp("approved", payment_id="124", segundos=120)
        self._notificar(payment_id="124", request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)

    def test_cancelado_y_despues_rechazado(self):
        self.obtener.return_value = self._datos_mp("cancelled")
        self._notificar()
        self.obtener.return_value = self._datos_mp("rejected", payment_id="124", segundos=60)
        self._notificar(payment_id="124")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.assertIsNone(motivo_no_pagable(self.turno, self.pago))

    def test_cancelado_con_retencion_vigente_o_vencida(self):
        self.obtener.return_value = self._datos_mp("cancelled")
        self._notificar()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_CANCELADO)

        otro = self._crear_turno(
            hora=time(15, 0), estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() - timedelta(minutes=1),
        )
        pago = Pago.objects.create(turno=otro, psicologo=self.psicologo, monto=Decimal("5000.00"))
        datos = self._datos_mp("cancelled", payment_id="555", external_reference=str(otro.uuid))
        self._procesar(datos)
        pago.refresh_from_db()
        self.assertEqual(pago.estado, Pago.ESTADO_VENCIDO)

    def test_devoluciones_parcial_y_total(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        # Devolución parcial: MP deja el pago "approved" con monto devuelto.
        self.obtener.return_value = self._datos_mp(
            "approved", segundos=60, transaction_amount_refunded=2000.0,
            status_detail="partially_refunded",
        )
        self._notificar(request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        self.assertEqual(self.pago.monto_devuelto, Decimal("2000.00"))
        self.obtener.return_value = self._datos_mp(
            "refunded", segundos=120, transaction_amount_refunded=5000.0
        )
        self._notificar(request_id="req-3")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))

    def test_contracargo_es_devolucion_total(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self.obtener.return_value = self._datos_mp("charged_back", segundos=60)
        self._notificar(request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, self.pago.monto)
        evento = self._eventos(estado_nuevo=Pago.ESTADO_DEVUELTO).get()
        self.assertEqual(evento.detalle, conciliacion.DETALLE_CONTRACARGO)
        self.assertNotIn("Devuelto", evento.detalle)

    def test_devolucion_normal_no_dice_contracargo(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self.obtener.return_value = self._datos_mp(
            "refunded", segundos=60, transaction_amount_refunded=5000.0
        )
        self._notificar(request_id="req-2")
        evento = self._eventos(estado_nuevo=Pago.ESTADO_DEVUELTO).get()
        self.assertEqual(evento.detalle, conciliacion.DETALLE_DEVUELTO)

    def test_devolucion_sobre_pago_pendiente_o_en_proceso_no_se_aplica_y_loguea_error(self):
        for status in ("refunded", "charged_back"):
            with self.subTest(status=status):
                self.obtener.return_value = self._datos_mp(
                    status, transaction_amount_refunded=5000.0
                )
                with self.assertLogs("pagos", "ERROR") as logs:
                    self.assertEqual(self._notificar().status_code, 200)
                self.assertIn("revisar", "\n".join(logs.output))
                self._refrescar()
                self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
                self.assertEqual(self.pago.monto_devuelto, Decimal("0"))
        self.assertFalse(EventoPago.objects.exists())
        # En proceso.
        self.obtener.return_value = self._datos_mp("in_process")
        self._notificar()
        self.assertEqual(
            self._procesar(
                self._datos_mp("refunded", segundos=60, transaction_amount_refunded=5000.0)
            ),
            conciliacion.RESULTADO_TRANSICION_INVALIDA,
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_EN_PROCESO)

    def test_mediacion_registra_un_evento_sin_cambiar_el_estado(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self.obtener.return_value = self._datos_mp(
            "in_mediation", segundos=60, status_detail="in_mediation"
        )
        with self.assertLogs("pagos", "WARNING"):
            self._notificar(request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.detalle_estado, "in_mediation")
        evento = self._eventos(detalle=conciliacion.DETALLE_MEDIACION).get()
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_APROBADO, Pago.ESTADO_APROBADO),
        )
        # Repetida (o con otra fecha): no suma otro evento.
        eventos = EventoPago.objects.count()
        self._notificar(request_id="req-3")
        self.obtener.return_value = self._datos_mp("in_mediation", segundos=90)
        self._notificar(request_id="req-4")
        self.assertEqual(EventoPago.objects.count(), eventos)

    def test_segundo_pago_aprobado_del_mismo_turno_queda_a_devolver(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self.obtener.return_value = self._datos_mp(payment_id="456", segundos=30)
        self._notificar(payment_id="456")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        duplicado = Pago.objects.get(mp_payment_id="456")
        self.assertEqual(duplicado.turno_id, self.turno.pk)
        self.assertEqual(duplicado.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(duplicado.monto, self.pago.monto)
        self.assertTrue(duplicado.es_adicional)
        self.assertEqual(len(self._mails_paciente()), 1)
        evento = duplicado.eventos.order_by("pk").first()
        self.assertTrue(evento.detalle.startswith(PREFIJO_PAGO_ADICIONAL))
        # Repetida: no crea otro pago.
        self._notificar(payment_id="456", request_id="req-2")
        self.assertEqual(Pago.objects.filter(turno=self.turno).count(), 2)

    def test_pantalla_de_pago_tras_doble_pago_dice_acreditado(self):
        self.obtener.return_value = self._datos_mp()
        self._notificar()
        self.obtener.return_value = self._datos_mp(payment_id="456", segundos=30)
        self._notificar(payment_id="456")
        self.assertEqual(Pago.objects.get(mp_payment_id="456").estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(pago_del_turno(self.turno), self.pago)
        self.client.force_login(self.paciente)
        respuesta = self.client.get(reverse("pagos:pagar", args=[self.turno.uuid]))
        self.assertContains(respuesta, MENSAJE_PAGO_APROBADO)
        self.assertNotContains(respuesta, MENSAJE_RESERVA_NO_PENDIENTE)
        self.client.logout()
        self.turno.refresh_from_db()
        respuesta = self.client.get(
            reverse("pagos:pagar_con_token", args=[self.turno.uuid, generar_token_pago(self.turno)])
        )
        self.assertContains(respuesta, MENSAJE_PAGO_APROBADO)

    def test_pago_del_turno_prioriza_el_pago_principal(self):
        # En proceso el original, y un segundo pago aprobado confirma el turno:
        # el principal es el aprobado (aunque sea el adicional).
        self.obtener.return_value = self._datos_mp("in_process")
        self._notificar()
        self.obtener.return_value = self._datos_mp(payment_id="456", segundos=30)
        self._notificar(payment_id="456")
        segundo = Pago.objects.get(mp_payment_id="456")
        self.assertEqual(segundo.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(pago_del_turno(self.turno), segundo)
        # El original se aprueba después: queda a devolver, y el principal
        # sigue siendo el aprobado.
        self.obtener.return_value = self._datos_mp(segundos=60)
        self._notificar(request_id="req-2")
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(pago_del_turno(self.turno), segundo)

    def test_el_mail_que_falla_no_rompe_el_webhook(self):
        self.obtener.return_value = self._datos_mp()
        with mock.patch(
            "turnos.notificaciones.avisar_reserva_publica", side_effect=RuntimeError("smtp")
        ), self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)

    def test_no_guarda_ni_loguea_el_payload(self):
        self.obtener.return_value = self._datos_mp()
        cuerpo = json.dumps({
            "type": "payment", "data": {"id": "123"},
            "payer": {"email": "dato.personal@example.com"},
        })
        with self.assertLogs("pagos", "INFO") as logs:
            self._notificar(cuerpo=cuerpo)
        self.assertNotIn("dato.personal", "\n".join(logs.output))
        self.assertFalse(EventoPago.objects.filter(detalle__contains="dato.personal").exists())


@override_settings(
    MP_HABILITADO=True,
    SITE_URL="https://psiquito.example.com",
)
class ReconciliarPagosTests(_NotificacionesMPMixin, TestCase):
    def setUp(self):
        self._preparar()
        parche = mock.patch("pagos.mp.buscar_pagos")
        self.buscar = parche.start()
        self.addCleanup(parche.stop)

    def _correr(self, *args):
        salida, errores = StringIO(), StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("reconciliar_pagos", *args, stdout=salida, stderr=errores)
        return salida.getvalue(), errores.getvalue()

    def test_aplica_un_aprobado_perdido_con_la_misma_logica_que_el_webhook(self):
        self.buscar.return_value = [self._datos_mp()]
        salida, _ = self._correr()
        self.buscar.assert_called_once_with(self.turno.uuid, access_token=TOKEN_QUE_SE_NOTA)
        self.pago.refresh_from_db()
        self.turno.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(len(self._mails_paciente()), 1)
        evento = self._eventos(estado_nuevo=Pago.ESTADO_APROBADO).get()
        self.assertEqual(evento.origen, EventoPago.ORIGEN_SISTEMA)
        self.assertIn("reconciliación", evento.detalle)
        self.assertIn(conciliacion.RESULTADO_CONFIRMADO, salida)
        # Otra corrida: el pago ya no está sin resolver, no se busca de nuevo.
        self.buscar.reset_mock()
        self._correr()
        self.buscar.assert_not_called()
        self.assertEqual(len(self._mails_paciente()), 1)

    def test_dry_run_no_cambia_nada(self):
        self.buscar.return_value = [self._datos_mp()]
        salida, _ = self._correr("--dry-run")
        self.assertIn("[dry-run]", salida)
        self.assertIn("'approved'", salida)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(EventoPago.objects.count(), 0)
        self.assertEqual(mail.outbox, [])

    def test_aplica_en_orden_rechazado_y_despues_aprobado(self):
        self.buscar.return_value = [
            self._datos_mp("approved", payment_id="124", segundos=60),
            self._datos_mp("rejected", payment_id="123"),
        ]
        self._correr()
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")

    def test_dos_pestanas_el_aprobado_mas_viejo_no_se_descarta(self):
        # El webhook ya aplicó el rechazo de la pestaña A (T+10); la
        # notificación del aprobado de la pestaña B (T+8) se perdió.
        self._procesar(
            self._datos_mp("rejected", payment_id="123", segundos=600)
        )
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.buscar.return_value = [
            self._datos_mp("rejected", payment_id="123", segundos=600),
            self._datos_mp("approved", payment_id="124", segundos=480),
        ]
        self._correr()
        self.pago.refresh_from_db()
        self.turno.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.mp_payment_id, "124")
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertEqual(len(self._mails_paciente()), 1)

    def test_reserva_ya_liberada_queda_a_devolver(self):
        self._vencer_retencion()
        turnos_services.liberar_pagos_vencidos()
        self._crear_turno(hora=time(10, 0))
        self.buscar.return_value = [self._datos_mp()]
        self._correr()
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_A_DEVOLVER)

    def test_ignora_pagos_sin_preferencia_o_viejos(self):
        self.pago.mp_preference_id = ""
        self.pago.save(update_fields=["mp_preference_id"])
        self.buscar.return_value = []
        self._correr()
        self.buscar.assert_not_called()
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        Pago.objects.filter(pk=self.pago.pk).update(creado_en=timezone.now() - timedelta(hours=49))
        self._correr()
        self.buscar.assert_not_called()
        self._correr("--horas", "50")
        self.buscar.assert_called_once()

    def test_error_de_mp_sigue_con_el_resto(self):
        otro = self._crear_turno(
            hora=time(15, 0), estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        Pago.objects.create(
            turno=otro, psicologo=self.psicologo, monto=Decimal("5000.00"),
            mp_preference_id="pref-2",
        )
        self.buscar.side_effect = [
            mp.ErrorMPTransitorio("MP no respondió"),
            [self._datos_mp("approved", payment_id="777", external_reference=str(otro.uuid))],
        ]
        salida, errores = self._correr()
        self.assertIn("No se pudieron buscar", errores)
        self.assertIn("1 error", salida)
        self.assertEqual(Pago.objects.get(turno=otro).estado, Pago.ESTADO_APROBADO)

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado_es_error(self):
        with self.assertRaises(CommandError):
            self._correr()
        self.buscar.assert_not_called()


# --- P5: pagos adicionales por campo, panel de pagos y devolución manual ---

import importlib  # noqa: E402

from django.apps import apps as apps_registry  # noqa: E402
from django.contrib.messages import get_messages  # noqa: E402

from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

from . import panel as panel_pagos  # noqa: E402
from . import services as pagos_services  # noqa: E402
from . import views as pagos_views  # noqa: E402

migracion_0003 = importlib.import_module("pagos.migrations.0003_pago_es_adicional")


def _mensajes(respuesta):
    return [str(m) for m in get_messages(respuesta.wsgi_request)]


class PagoAdicionalCampoTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()

    def test_crear_pago_adicional_marca_es_adicional(self):
        self.assertFalse(self.pago.es_adicional)
        otro = pagos_services.crear_pago_adicional(
            self.turno, Decimal("5000.00"), "ARS", "777", Pago.ESTADO_A_DEVOLVER,
            EventoPago.ORIGEN_WEBHOOK, detalle="x",
        )
        otro.refresh_from_db()
        self.assertTrue(otro.es_adicional)
        self.assertTrue(otro.eventos.get().detalle.startswith(PREFIJO_PAGO_ADICIONAL))

    def test_es_adicional_no_se_puede_pasar_por_campos(self):
        with self.assertRaises(ValueError):
            pagos_services.crear_pago_adicional(
                self.turno, Decimal("1"), "ARS", "778", Pago.ESTADO_A_DEVOLVER,
                EventoPago.ORIGEN_WEBHOOK, es_adicional=False,
            )
        with self.assertRaises(ValueError):
            cambiar_estado_pago(
                self.pago, self.pago.estado, EventoPago.ORIGEN_SISTEMA, es_adicional=True
            )

    def test_pago_del_turno_usa_el_campo_y_no_el_texto_del_evento(self):
        # Adicional sin evento con prefijo: igual se reconoce por el campo.
        adicional = Pago.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000.00"),
            estado=Pago.ESTADO_PENDIENTE, es_adicional=True,
        )
        self.assertEqual(pago_del_turno(self.turno), self.pago)
        # Un evento con el prefijo en un pago NO adicional ya no lo vuelve adicional.
        EventoPago.objects.create(
            pago=adicional, estado_anterior="pendiente", estado_nuevo="pendiente",
            origen=EventoPago.ORIGEN_SISTEMA, detalle=PREFIJO_PAGO_ADICIONAL + "texto",
        )
        adicional.es_adicional = False
        adicional.save(update_fields=["es_adicional"])
        # Dos pendientes no adicionales: gana el más nuevo.
        self.assertEqual(pago_del_turno(self.turno), adicional)

    def test_data_migration_marca_los_adicionales_por_el_evento(self):
        adicional = Pago.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("1.00"),
            estado=Pago.ESTADO_A_DEVOLVER, mp_payment_id="900",
        )
        EventoPago.objects.create(
            pago=adicional, estado_anterior="a_devolver", estado_nuevo="a_devolver",
            origen=EventoPago.ORIGEN_WEBHOOK,
            detalle=migracion_0003.PREFIJO_PAGO_ADICIONAL + "Monto distinto.",
        )
        EventoPago.objects.create(
            pago=self.pago, estado_anterior="pendiente", estado_nuevo="pendiente",
            origen=EventoPago.ORIGEN_SISTEMA, detalle="preferencia creada",
        )
        self.assertEqual(migracion_0003.PREFIJO_PAGO_ADICIONAL, PREFIJO_PAGO_ADICIONAL)
        migracion_0003.marcar_pagos_adicionales(apps_registry, None)
        adicional.refresh_from_db()
        self.pago.refresh_from_db()
        self.assertTrue(adicional.es_adicional)
        self.assertFalse(self.pago.es_adicional)
        # Reversible.
        migracion_0003.desmarcar_pagos_adicionales(apps_registry, None)
        adicional.refresh_from_db()
        self.assertFalse(adicional.es_adicional)

    def test_data_migration_procesa_en_lotes_y_la_reversa_desmarca_todo(self):
        adicionales = []
        for indice in range(5):
            adicional = Pago.objects.create(
                turno=self.turno, psicologo=self.psicologo, monto=Decimal("1.00"),
                estado=Pago.ESTADO_A_DEVOLVER, mp_payment_id=str(910 + indice),
            )
            # Dos eventos con el prefijo en el mismo pago: el id va una sola vez.
            for _ in range(2):
                EventoPago.objects.create(
                    pago=adicional, estado_anterior="a_devolver", estado_nuevo="a_devolver",
                    origen=EventoPago.ORIGEN_WEBHOOK,
                    detalle=migracion_0003.PREFIJO_PAGO_ADICIONAL + "x",
                )
            adicionales.append(adicional.pk)
        with mock.patch.object(migracion_0003, "TAMANO_LOTE", 2):
            with self.assertNumQueries(1 + 3):  # SELECT de ids + 3 UPDATE (2, 2, 1)
                migracion_0003.marcar_pagos_adicionales(apps_registry, None)
        self.assertEqual(
            set(Pago.objects.filter(es_adicional=True).values_list("pk", flat=True)),
            set(adicionales),
        )
        self.assertFalse(Pago.objects.get(pk=self.pago.pk).es_adicional)
        migracion_0003.desmarcar_pagos_adicionales(apps_registry, None)
        self.assertFalse(Pago.objects.filter(es_adicional=True).exists())


class _PanelPagosMixin(_NotificacionesMPMixin):
    """An approved payment (appointment confirmed) of ``self.psicologo`` plus another professional."""

    def _preparar_panel(self):
        self._preparar()
        self._procesar(self._datos_mp())
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertIn(self.turno.estado, pagos_services.ESTADOS_TURNO_VIGENTE)
        self.otro_psicologo = Psicologo.objects.create_user(
            username="otro_pagos", email="otro_pagos@example.com", first_name="Otro",
            last_name="Profesional", password="ClaveSegura123!", dni="61000009",
            genero="otro", telefono="1100000000", matricula="MN-6009",
        )
        self.client.force_login(self.psicologo)

    def _refrescar(self):
        self.turno.refresh_from_db()
        self.pago.refresh_from_db()

    def _turno_y_pago(self, estado_pago, hora, psicologo=None, fecha=None, **extra):
        psicologo = psicologo or self.psicologo
        if psicologo != self.psicologo:
            psicologo.pacientes.add(self.paciente)
        datos_turno = {"hora": hora, "psicologo": psicologo, "estado": Turno.ESTADO_CONFIRMADO}
        if fecha:
            datos_turno["fecha"] = fecha
        turno = self._crear_turno(**datos_turno)
        return Pago.objects.create(
            turno=turno, psicologo=psicologo, monto=Decimal("5000.00"),
            estado=estado_pago, **extra,
        )

    def _url_detalle(self, pago=None):
        return reverse("pagos:detalle", args=[(pago or self.pago).pk])

    def _url_devolver(self, pago=None):
        return reverse("pagos:devolver", args=[(pago or self.pago).pk])

    def _url_marcar(self, pago=None):
        return reverse("pagos:marcar_devuelto", args=[(pago or self.pago).pk])

    def _url_revisado(self, pago=None):
        return reverse("pagos:marcar_revisado", args=[(pago or self.pago).pk])


REEMBOLSO_OK = {"id": 555, "amount": 5000.0, "status": "approved"}


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class PanelPagosAccesoTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        self.ajeno = self._turno_y_pago(
            Pago.ESTADO_A_DEVOLVER, time(12, 0), psicologo=self.otro_psicologo,
            mp_payment_id="999",
        )

    def test_anonimo_va_al_login(self):
        self.client.logout()
        for url in (reverse("pagos:panel"), self._url_detalle(),
                    reverse("pagos:configuracion_cobro")):
            respuesta = self.client.get(url)
            self.assertEqual(respuesta.status_code, 302)
            self.assertIn(reverse("usuarios:login"), respuesta["Location"])
        respuesta = self.client.post(self._url_devolver(), {"confirmar": "on"})
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn(reverse("usuarios:login"), respuesta["Location"])

    def test_paciente_recibe_403(self):
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(reverse("pagos:panel")).status_code, 403)
        self.assertEqual(self.client.get(self._url_detalle()).status_code, 403)
        self.assertEqual(
            self.client.post(self._url_devolver(), {"confirmar": "on"}).status_code, 403
        )
        self.assertEqual(self.client.get(reverse("pagos:configuracion_cobro")).status_code, 403)

    def test_pago_de_otro_profesional_es_404(self):
        with mock.patch("pagos.mp.reembolsar") as reembolsar:
            self.assertEqual(self.client.get(self._url_detalle(self.ajeno)).status_code, 404)
            datos = {"confirmar": "on", "monto_devuelto_esperado": "0", "detalle": "x"}
            self.assertEqual(self.client.post(self._url_devolver(self.ajeno), datos).status_code, 404)
            self.assertEqual(self.client.post(self._url_marcar(self.ajeno), datos).status_code, 404)
            self.assertEqual(
                self.client.post(self._url_revisado(self.ajeno), datos).status_code, 404
            )
        reembolsar.assert_not_called()
        self.ajeno.refresh_from_db()
        self.assertEqual(self.ajeno.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertFalse(self.ajeno.eventos.exists())

    def test_marcar_revisado_ajeno_en_disputa_es_404(self):
        ajeno = self._turno_y_pago(
            Pago.ESTADO_APROBADO, time(13, 0), psicologo=self.otro_psicologo, mp_payment_id="998",
        )
        cambiar_estado_pago(
            ajeno, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_MEDIACION, detalle_estado="in_mediation",
        )
        respuesta = self.client.post(self._url_revisado(ajeno), {"confirmar": "on"})
        self.assertEqual(respuesta.status_code, 404)
        self.assertFalse(
            ajeno.eventos.filter(detalle__startswith=pagos_services.DETALLE_REVISADO_POR_PROFESIONAL)
            .exists()
        )

    def test_la_lista_muestra_solo_los_pagos_propios(self):
        respuesta = self.client.get(reverse("pagos:panel"))
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(list(respuesta.context["pagina"].object_list), [self.pago])
        self.assertNotContains(respuesta, ">999<")
        self.assertContains(respuesta, ">123<")  # id de MP propio
        # El contador tampoco cuenta los ajenos.
        self.assertEqual(respuesta.context["cantidad_a_devolver"], 0)

    def test_get_del_detalle_muestra_datos_e_historial(self):
        respuesta = self.client.get(self._url_detalle())
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, conciliacion.DETALLE_APROBADO)
        self.assertContains(respuesta, '<ol class="linea-tiempo">')
        self.assertContains(respuesta, reverse("turnos:editar_turno", args=[self.turno.idTurno]))
        self.assertContains(respuesta, "Devolver por Mercado Pago")
        self.assertContains(respuesta, 'name="csrfmiddlewaretoken"')


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class PanelPagosFiltrosTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        self.a_devolver = self._turno_y_pago(
            Pago.ESTADO_A_DEVOLVER, time(11, 0), fecha=date(2030, 2, 4), mp_payment_id="201",
        )
        self.adicional = self._turno_y_pago(
            Pago.ESTADO_A_DEVOLVER, time(12, 0), fecha=date(2030, 3, 4), mp_payment_id="202",
            es_adicional=True,
        )
        self.en_disputa = self._turno_y_pago(
            Pago.ESTADO_APROBADO, time(13, 0), mp_payment_id="203",
        )
        cambiar_estado_pago(
            self.en_disputa, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_MEDIACION, detalle_estado="in_mediation",
        )
        self.disputa_cerrada = self._turno_y_pago(
            Pago.ESTADO_APROBADO, time(14, 0), mp_payment_id="204",
        )
        for detalle in (conciliacion.DETALLE_MEDIACION, conciliacion.DETALLE_MEDIACION_CERRADA):
            cambiar_estado_pago(
                self.disputa_cerrada, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK,
                detalle=detalle, detalle_estado=detalle[:10],
            )
        self.contracargo = self._turno_y_pago(
            Pago.ESTADO_APROBADO, time(15, 0), mp_payment_id="205",
        )
        cambiar_estado_pago(
            self.contracargo, Pago.ESTADO_DEVUELTO_PARCIAL, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_CONTRACARGO_PARCIAL, monto_devuelto=Decimal("100"),
        )
        self.devuelto = self._turno_y_pago(
            Pago.ESTADO_DEVUELTO, time(16, 0), mp_payment_id="206",
            monto_devuelto=Decimal("5000"),
        )

    def _lista(self, **params):
        respuesta = self.client.get(reverse("pagos:panel"), params)
        self.assertEqual(respuesta.status_code, 200)
        return respuesta, set(respuesta.context["pagina"].object_list)

    def test_filtro_a_devolver_incluye_disputa_abierta_y_contracargo_parcial(self):
        respuesta, pagos = self._lista(estado=panel_pagos.FILTRO_A_DEVOLVER)
        self.assertEqual(
            pagos, {self.a_devolver, self.adicional, self.en_disputa, self.contracargo}
        )
        self.assertContains(respuesta, panel_pagos.MOTIVO_MEDIACION)
        self.assertContains(respuesta, panel_pagos.MOTIVO_CONTRACARGO_PARCIAL)
        self.assertContains(respuesta, "Adicional")
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 4)

    def test_filtro_por_estado(self):
        _, pagos = self._lista(estado=Pago.ESTADO_APROBADO)
        self.assertEqual(pagos, {self.pago, self.en_disputa, self.disputa_cerrada})
        _, pagos = self._lista(estado=Pago.ESTADO_DEVUELTO)
        self.assertEqual(pagos, {self.devuelto})

    def test_filtro_por_rango_de_fechas_del_turno(self):
        _, pagos = self._lista(desde="2030-02-01", hasta="2030-02-28")
        self.assertEqual(pagos, {self.a_devolver})
        _, pagos = self._lista(desde="2030-02-01")
        self.assertEqual(pagos, {self.a_devolver, self.adicional})

    def test_filtros_invalidos_se_ignoran_con_error(self):
        respuesta, pagos = self._lista(desde="2030-03-01", hasta="2030-02-01")
        self.assertEqual(len(pagos), 7)
        self.assertContains(respuesta, "igual o posterior")
        respuesta, pagos = self._lista(estado="inventado")
        self.assertEqual(len(pagos), 7)

    def test_paginacion(self):
        with mock.patch.object(panel_pagos, "PAGOS_POR_PAGINA", 3):
            respuesta, pagos = self._lista()
            self.assertEqual(len(pagos), 3)
            self.assertEqual(respuesta.context["pagina"].paginator.num_pages, 3)
            self.assertContains(respuesta, "pagina=2")
            respuesta, pagos = self._lista(pagina=3)
            self.assertEqual(len(pagos), 1)
            # Los filtros se conservan en los links de página.
            respuesta, _ = self._lista(estado=panel_pagos.FILTRO_A_DEVOLVER)
            self.assertContains(respuesta, "estado=a_devolver&amp;pagina=2")

    def test_chips_de_estado_conservan_el_rango_de_fechas(self):
        respuesta, _ = self._lista(desde="2030-02-01", hasta="2030-03-31")
        self.assertContains(respuesta, "?desde=2030-02-01&amp;hasta=2030-03-31&amp;estado=a_devolver")
        self.assertContains(respuesta, "?desde=2030-02-01&amp;hasta=2030-03-31&amp;estado=aprobado")
        self.assertContains(respuesta, 'href="/pagos/panel/?desde=2030-02-01&amp;hasta=2030-03-31"')
        # Sin fechas, los chips van sin ellas.
        respuesta, _ = self._lista()
        self.assertContains(respuesta, 'href="/pagos/panel/?estado=aprobado"')

    def test_la_lista_no_hace_una_consulta_por_pago(self):
        def consultas():
            with CaptureQueriesContext(connection) as capturadas:
                self._lista()
            return len(capturadas)

        con_7 = consultas()
        for hora in range(17, 22):
            self._turno_y_pago(Pago.ESTADO_APROBADO, time(hora, 0), mp_payment_id=f"3{hora}")
        self.assertEqual(consultas(), con_7)
        # Sesión, usuario, perfil, count del paginador + lista, resumen y el
        # contador "A devolver" (uno solo, compartido con la navegación): 8 hoy.
        self.assertLessEqual(con_7, 8)

    def test_paginas_del_profesional_con_contador_tienen_tope_de_consultas(self):
        # Detalle del pago (7 hoy, con la cuenta de MP que lo cobró) e inicio de
        # la agenda (14 hoy, con la nav, el aviso de pagos, el aviso de cobro
        # rechazado del plan Pro y la configuración de cobro + cuenta de MP del
        # "Cobro" del alta rápida, en una consulta): el contador es una sola
        # consulta en ambas.
        for url, tope in ((self._url_detalle(), 7), (reverse("turnos:agenda"), 14)):
            with self.subTest(url=url):
                with CaptureQueriesContext(connection) as capturadas:
                    respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 200)
                self.assertLessEqual(len(capturadas), tope)

    def test_el_contador_se_calcula_una_vez_por_request(self):
        for url in (reverse("pagos:panel"), reverse("turnos:agenda"), self._url_detalle()):
            with self.subTest(url=url):
                with mock.patch.object(
                    panel_pagos, "cantidad_a_devolver", wraps=panel_pagos.cantidad_a_devolver
                ) as contar:
                    respuesta = self.client.get(url)
                self.assertEqual(respuesta.status_code, 200)
                self.assertEqual(contar.call_count, 1)

    def test_contador_en_la_navegacion_y_el_inicio(self):
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertContains(respuesta, '<span class="visually-hidden"> a devolver</span>')
        self.assertContains(respuesta, "Tenés 4 pagos para devolver o revisar.")
        self.assertContains(respuesta, reverse("pagos:panel"))

    def test_sin_pagos_a_devolver_no_hay_contador(self):
        Pago.objects.filter(estado=Pago.ESTADO_A_DEVOLVER).update(estado=Pago.ESTADO_DEVUELTO)
        cambiar_estado_pago(
            self.en_disputa, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_MEDIACION_CERRADA, detalle_estado="accredited",
        )
        Pago.objects.filter(pk=self.contracargo.pk).update(estado=Pago.ESTADO_DEVUELTO)
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertNotContains(respuesta, "a devolver</span>")
        self.assertNotContains(respuesta, "pagos para devolver")
        # La entrada de la navegación está siempre.
        self.assertContains(respuesta, reverse("pagos:panel"))


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class DevolucionManualTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        parche = mock.patch("pagos.mp.reembolsar", return_value=dict(REEMBOLSO_OK))
        self.reembolsar = parche.start()
        self.addCleanup(parche.stop)

    def _devolver(self, monto="", esperado="0", confirmar=True, pago=None):
        datos = {"monto": monto, "monto_devuelto_esperado": esperado}
        if confirmar:
            datos["confirmar"] = "on"
        return self.client.post(self._url_devolver(pago), datos)

    def _eventos_manuales(self):
        return self._eventos(origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL)

    def test_devolucion_total(self):
        respuesta = self._devolver()
        self.assertRedirects(respuesta, self._url_detalle(), fetch_redirect_response=False)
        self.reembolsar.assert_called_once_with(
            "123", None, clave_idempotencia=f"refund-{self.pago.pk}-0.00-5000.00",
            access_token=TOKEN_QUE_SE_NOTA,
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        evento = self._eventos_manuales().get()
        self.assertEqual(evento.actor_id, self.psicologo.pk)
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_APROBADO, Pago.ESTADO_DEVUELTO),
        )
        self.assertIn("555", evento.detalle)
        mensajes = _mensajes(respuesta)
        self.assertTrue(any("se devolvieron $ 5.000" in m for m in mensajes), mensajes)
        # El turno NO se cancela: se avisa que sigue vigente.
        self.assertIn(pagos_views.MENSAJE_TURNO_SIGUE_VIGENTE, mensajes)
        self.assertIn(self.turno.estado, pagos_services.ESTADOS_TURNO_VIGENTE)
        detalle = self.client.get(self._url_detalle())
        self.assertContains(detalle, "El turno sigue vigente.")
        self.assertContains(
            detalle, reverse("turnos:cambiar_estado_turno", args=[self.turno.idTurno])
        )
        self.assertNotContains(detalle, f'action="{self._url_devolver()}"')

    def test_devolucion_parcial_y_despues_el_resto(self):
        self._devolver(monto="2000")
        self.reembolsar.assert_called_once_with(
            "123", Decimal("2000.00"), clave_idempotencia=f"refund-{self.pago.pk}-0.00-2000.00",
            access_token=TOKEN_QUE_SE_NOTA,
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        self.assertEqual(self.pago.monto_devuelto, Decimal("2000.00"))
        self.reembolsar.reset_mock()
        self._devolver(esperado="2000.00")
        self.reembolsar.assert_called_once_with(
            "123", Decimal("3000.00"),
            clave_idempotencia=f"refund-{self.pago.pk}-2000.00-3000.00",
            access_token=TOKEN_QUE_SE_NOTA,
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        self.assertEqual(self._eventos_manuales().count(), 2)

    def test_monto_invalido_o_sin_confirmar_no_llama_a_mp(self):
        for datos in (
            {"monto": "0"}, {"monto": "-5"}, {"monto": "5000.01"}, {"monto": "abc"},
            {"confirmar": False},
        ):
            with self.subTest(datos=datos):
                respuesta = self._devolver(**datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertContains(respuesta, 'class="field-error"', status_code=400)
        self.reembolsar.assert_not_called()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("0"))

    def test_servicio_valida_el_monto_bajo_lock(self):
        for monto in (Decimal("0"), Decimal("6000")):
            with self.assertRaises(pagos_services.DevolucionNoPermitida):
                pagos_services.devolver_pago(self.pago, self.psicologo, monto=monto)
        self.reembolsar.assert_not_called()

    def test_doble_envio_secuencial_no_devuelve_dos_veces(self):
        self._devolver(monto="1000")
        # El mismo formulario enviado otra vez (con lo devuelto que vio antes).
        respuesta = self._devolver(monto="1000")
        self.assertEqual(self.reembolsar.call_count, 1)
        self.assertIn(pagos_services.MENSAJE_PAGO_CAMBIO, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("1000.00"))
        self.assertEqual(self._eventos_manuales().count(), 1)

    def test_doble_envio_concurrente_usa_la_misma_clave_y_registra_una_vez(self):
        claves = []
        resultados = []

        def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
            claves.append(clave_idempotencia)
            if len(claves) == 1:
                # El segundo envío llega mientras MP responde al primero.
                resultados.append(pagos_services.devolver_pago(
                    self.pago, self.psicologo, monto_devuelto_esperado=Decimal("0")
                ))
            return dict(REEMBOLSO_OK)

        self.reembolsar.side_effect = reembolsar
        primero = pagos_services.devolver_pago(
            self.pago, self.psicologo, monto_devuelto_esperado=Decimal("0")
        )
        self.assertEqual(len(claves), 2)
        self.assertEqual(len(set(claves)), 1)
        self.assertEqual(resultados[0].resultado, pagos_services.DEVOLUCION_REGISTRADA)
        self.assertEqual(primero.resultado, pagos_services.DEVOLUCION_YA_REGISTRADA)
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        self.assertEqual(self._eventos_manuales().count(), 1)

    def test_error_transitorio_no_cambia_nada(self):
        self.reembolsar.side_effect = mp.ErrorMPTransitorio("timeout")
        respuesta = self._devolver()
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_MP_NO_RESPONDE, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertFalse(self._eventos_manuales().exists())
        # Reintentar manda la misma clave (MP no devuelve dos veces).
        self.reembolsar.side_effect = None
        self._devolver()
        self.assertEqual(
            self.reembolsar.call_args_list[0].kwargs, self.reembolsar.call_args_list[1].kwargs
        )

    def test_error_permanente_avisa_y_loguea(self):
        self.reembolsar.side_effect = mp.ErrorMPPermanente("400", status=400)
        with self.assertLogs("pagos", "ERROR") as logs:
            respuesta = self._devolver()
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_MP_ERROR, _mensajes(respuesta))
        self.assertNotIn(TOKEN_QUE_SE_NOTA, "\n".join(logs.output))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertFalse(self._eventos_manuales().exists())

    def test_reembolso_rechazado_por_mp_es_error_permanente(self):
        self.reembolsar.return_value = {"id": 1, "amount": 5000.0, "status": "rejected"}
        with self.assertLogs("pagos", "ERROR"):
            respuesta = self._devolver()
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_MP_ERROR, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)

    def test_reembolso_en_proceso_no_cambia_nada_y_avisa(self):
        self.reembolsar.return_value = {"id": 1, "amount": 5000.0, "status": "in_process"}
        respuesta = self._devolver()
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_EN_PROCESO, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado_boton_deshabilitado_y_post_sin_efecto(self):
        detalle = self.client.get(self._url_detalle())
        self.assertContains(detalle, 'id="devolver-deshabilitado"')
        self.assertContains(detalle, 'disabled aria-describedby="devolver-deshabilitado"')
        self.assertNotContains(detalle, f'action="{self._url_devolver()}"')
        respuesta = self._devolver()
        self.assertIn(pagos_services.MENSAJE_MP_DESHABILITADO_DEVOLUCION, _mensajes(respuesta))
        self.reembolsar.assert_not_called()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)

    def test_pago_no_devolvible(self):
        pendiente = self._turno_y_pago(Pago.ESTADO_PENDIENTE, time(18, 0))
        respuesta = self._devolver(pago=pendiente)
        self.assertIn(pagos_services.MENSAJE_NO_DEVOLVIBLE, _mensajes(respuesta))
        self.reembolsar.assert_not_called()
        detalle = self.client.get(self._url_detalle(pendiente))
        self.assertNotContains(detalle, "Devolver por Mercado Pago")

    def test_a_devolver_no_avisa_turno_vigente(self):
        a_devolver = self._turno_y_pago(
            Pago.ESTADO_A_DEVOLVER, time(18, 0), mp_payment_id="301"
        )
        respuesta = self._devolver(pago=a_devolver)
        self.assertNotIn(pagos_views.MENSAJE_TURNO_SIGUE_VIGENTE, _mensajes(respuesta))
        a_devolver.refresh_from_db()
        self.assertEqual(a_devolver.estado, Pago.ESTADO_DEVUELTO)

    # -- el webhook posterior es idempotente con la devolución manual --------

    def test_webhook_refunded_despues_de_la_devolucion_total_no_duplica(self):
        self._devolver()
        eventos = EventoPago.objects.count()
        resultado = self._procesar(self._datos_mp(
            "refunded", segundos=60, transaction_amount_refunded=5000.0
        ))
        self.assertEqual(resultado, conciliacion.RESULTADO_SIN_CAMBIOS)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        self.assertEqual(EventoPago.objects.count(), eventos)

    def test_webhook_de_devolucion_parcial_despues_de_la_manual_no_suma(self):
        self._devolver(monto="2000")
        eventos = EventoPago.objects.count()
        self._procesar(self._datos_mp(
            "approved", segundos=60, transaction_amount_refunded=2000.0,
            status_detail="partially_refunded",
        ))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        self.assertEqual(self.pago.monto_devuelto, Decimal("2000.00"))
        self.assertEqual(EventoPago.objects.count(), eventos)

    def test_webhook_tardio_de_una_devolucion_anterior_no_baja_el_monto(self):
        self._devolver(monto="1000")
        self._devolver(monto="1000", esperado="1000.00")
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("2000.00"))
        eventos = EventoPago.objects.count()
        self._procesar(self._datos_mp(
            "approved", segundos=60, transaction_amount_refunded=1000.0,
        ))
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("2000.00"))
        self.assertEqual(EventoPago.objects.count(), eventos)
        # Una devolución hecha después en MP (más plata) sí se aplica.
        self._procesar(self._datos_mp(
            "refunded", segundos=120, transaction_amount_refunded=5000.0,
        ))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))

    def test_si_el_webhook_registra_antes_que_la_vista_no_se_suma_dos_veces(self):
        def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
            # La notificación de MP llega antes de que la vista guarde.
            self._procesar(self._datos_mp(
                "refunded", segundos=60, transaction_amount_refunded=5000.0
            ))
            return dict(REEMBOLSO_OK)

        self.reembolsar.side_effect = reembolsar
        respuesta = self._devolver()
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_YA_REGISTRADA, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        self.assertEqual(
            self._eventos(estado_anterior=Pago.ESTADO_APROBADO, estado_nuevo=Pago.ESTADO_DEVUELTO)
            .count(),
            1,
        )
        # No se pierde quién la pidió: evento sin cambio de estado con el actor.
        auditoria = self._eventos_manuales().get()
        self.assertEqual(auditoria.actor_id, self.psicologo.pk)
        self.assertEqual(auditoria.estado_anterior, auditoria.estado_nuevo)
        self.assertTrue(
            auditoria.detalle.startswith(pagos_services.PREFIJO_DEVOLUCION_PEDIDA + "$ 5.000"),
            auditoria.detalle,
        )
        self.assertIn("reembolso 555", auditoria.detalle)

    def test_otra_devolucion_registrada_mientras_tanto_se_suma_la_propia(self):
        # Mientras MP procesa la del panel (2000), llega la notificación de
        # OTRA devolución de 1000 hecha desde el sitio de MP.
        def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
            self._procesar(self._datos_mp(
                "approved", segundos=60, transaction_amount_refunded=1000.0,
            ))
            return dict(REEMBOLSO_OK)

        self.reembolsar.side_effect = reembolsar
        respuesta = self._devolver(monto="2000")
        mensajes = _mensajes(respuesta)
        self.assertTrue(any("se devolvieron $ 2.000" in m for m in mensajes), mensajes)
        self.assertNotIn(pagos_views.MENSAJE_DEVOLUCION_YA_REGISTRADA, mensajes)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        self.assertEqual(self.pago.monto_devuelto, Decimal("3000.00"))
        evento = self._eventos_manuales().get()
        self.assertEqual(evento.actor_id, self.psicologo.pk)
        self.assertIn("$ 2.000", evento.detalle)

    def test_cambio_que_no_cierra_no_suma_y_avisa_que_falta_la_confirmacion(self):
        # Pide 3000 y mientras tanto queda registrado 2500 devuelto: sumar
        # daría 5500 (> 5000), así que no se adivina el total.
        def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
            self._procesar(self._datos_mp(
                "approved", segundos=60, transaction_amount_refunded=2500.0,
            ))
            return dict(REEMBOLSO_OK)

        self.reembolsar.side_effect = reembolsar
        with self.assertLogs("pagos", "ERROR"):
            respuesta = self._devolver(monto="3000")
        self.assertIn(pagos_views.MENSAJE_DEVOLUCION_SIN_CONFIRMAR, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("2500.00"))
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        auditoria = self._eventos_manuales().get()
        self.assertEqual(auditoria.actor_id, self.psicologo.pk)
        self.assertEqual(auditoria.estado_anterior, auditoria.estado_nuevo)
        self.assertIn("$ 3.000", auditoria.detalle)

    def test_transicion_invalida_en_el_paso_3_es_devolucion_no_permitida(self):
        # El pago quedó "devuelto" (terminal) sin cambiar el monto: una
        # devolución parcial ya no puede pasar a "devuelto_parcial".
        def reembolsar(payment_id, monto=None, *, clave_idempotencia, access_token):
            Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_DEVUELTO)
            return dict(REEMBOLSO_OK)

        self.reembolsar.side_effect = reembolsar
        with self.assertLogs("pagos", "ERROR"):
            with self.assertRaisesMessage(
                pagos_services.DevolucionNoPermitida, pagos_services.MENSAJE_PAGO_CAMBIO
            ):
                pagos_services.devolver_pago(self.pago, self.psicologo, monto=Decimal("1000"))
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("0"))
        self.assertFalse(self._eventos_manuales().exists())
        # Por la vista: mensaje, sin 500.
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_APROBADO)
        with self.assertLogs("pagos", "ERROR"):
            respuesta = self._devolver(monto="1000")
        self.assertIn(pagos_services.MENSAJE_PAGO_CAMBIO, _mensajes(respuesta))

    def test_montos_de_los_mensajes_con_formato_de_pesos(self):
        with self.assertRaisesMessage(pagos_services.DevolucionNoPermitida, "($ 5.000)"):
            pagos_services.validar_monto_devolucion(self.pago, Decimal("6000"))
        respuesta = self._devolver(monto="5000.01")
        self.assertContains(respuesta, "($ 5.000)", status_code=400)
        self.assertNotContains(respuesta, "5000.00)", status_code=400)
        detalle = self.client.get(self._url_detalle())
        self.assertContains(detalle, "de hasta $ 5.000.")


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class MarcarDevueltoFueraDeMPTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        self.a_devolver = self._turno_y_pago(
            Pago.ESTADO_A_DEVOLVER, time(18, 0), mp_payment_id="401"
        )

    def _marcar(self, pago, detalle="Transferencia del 10/12", confirmar=True, esperado="0"):
        datos = {"detalle": detalle, "monto_devuelto_esperado": esperado}
        if confirmar:
            datos["confirmar"] = "on"
        return self.client.post(self._url_marcar(pago), datos)

    def test_marca_devuelto_sin_llamar_a_mp(self):
        with mock.patch("pagos.mp.reembolsar") as reembolsar:
            respuesta = self._marcar(self.a_devolver)
        reembolsar.assert_not_called()
        self.assertRedirects(
            respuesta, self._url_detalle(self.a_devolver), fetch_redirect_response=False
        )
        self.a_devolver.refresh_from_db()
        self.assertEqual(self.a_devolver.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self.a_devolver.monto_devuelto, Decimal("5000.00"))
        evento = self.a_devolver.eventos.get(origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL)
        self.assertEqual(evento.actor_id, self.psicologo.pk)
        self.assertEqual(
            evento.detalle, pagos_services.PREFIJO_DEVUELTO_FUERA_MP + "Transferencia del 10/12"
        )

    def test_detalle_y_confirmacion_obligatorios(self):
        for datos in ({"detalle": "   "}, {"confirmar": False}):
            with self.subTest(datos=datos):
                respuesta = self._marcar(self.a_devolver, **datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertContains(respuesta, 'class="field-error"', status_code=400)
        self.a_devolver.refresh_from_db()
        self.assertEqual(self.a_devolver.estado, Pago.ESTADO_A_DEVOLVER)

    def test_solo_para_pagos_a_devolver(self):
        respuesta = self._marcar(self.pago)
        self.assertIn(pagos_services.MENSAJE_SOLO_A_DEVOLVER, _mensajes(respuesta))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertNotContains(self.client.get(self._url_detalle()), "Marcar como devuelto")
        self.assertContains(
            self.client.get(self._url_detalle(self.a_devolver)), "Marcar como devuelto"
        )

    def test_monto_devuelto_esperado_desactualizado_no_marca(self):
        respuesta = self._marcar(self.a_devolver, esperado="100.00")
        self.assertIn(pagos_services.MENSAJE_PAGO_CAMBIO, _mensajes(respuesta))
        self.a_devolver.refresh_from_db()
        self.assertEqual(self.a_devolver.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(self.a_devolver.monto_devuelto, Decimal("0"))
        self.assertFalse(
            self.a_devolver.eventos.filter(origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL).exists()
        )

    def test_doble_envio_no_registra_dos_veces(self):
        self._marcar(self.a_devolver)
        respuesta = self._marcar(self.a_devolver)
        self.assertTrue(_mensajes(respuesta))
        self.assertEqual(
            self.a_devolver.eventos.filter(origen=EventoPago.ORIGEN_DEVOLUCION_MANUAL).count(), 1
        )


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class MediacionCierreTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()

    def test_aprobado_despues_de_la_disputa_la_cierra_y_otra_disputa_se_registra(self):
        with self.assertLogs("pagos", "WARNING"):
            self._procesar(self._datos_mp("in_mediation", segundos=60))
        self.assertTrue(conciliacion.mediacion_abierta(self.pago))
        self.assertIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))
        self._procesar(self._datos_mp("approved", segundos=120))
        self.assertFalse(conciliacion.mediacion_abierta(self.pago))
        cierres = self._eventos(detalle=conciliacion.DETALLE_MEDIACION_CERRADA)
        self.assertEqual(cierres.count(), 1)
        self.assertNotIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))
        # Repetida: no suma otro cierre.
        self._procesar(self._datos_mp("approved", segundos=130))
        self.assertEqual(cierres.count(), 1)
        # Una disputa nueva se vuelve a registrar.
        with self.assertLogs("pagos", "WARNING"):
            self._procesar(self._datos_mp("in_mediation", segundos=180))
        self.assertEqual(self._eventos(detalle=conciliacion.DETALLE_MEDIACION).count(), 2)
        self.assertTrue(conciliacion.mediacion_abierta(self.pago))


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class MarcarRevisadoTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()

    def _abrir_disputa(self, segundos=60):
        with self.assertLogs("pagos", "WARNING"):
            self._procesar(self._datos_mp("in_mediation", segundos=segundos))

    def _revisar(self, pago=None, detalle="", confirmar=True):
        datos = {"detalle": detalle}
        if confirmar:
            datos["confirmar"] = "on"
        return self.client.post(self._url_revisado(pago), datos)

    def _revisiones(self, pago=None):
        return EventoPago.objects.filter(
            pago=pago or self.pago,
            detalle__startswith=pagos_services.DETALLE_REVISADO_POR_PROFESIONAL,
        )

    def test_disputa_abierta_se_marca_revisada_y_una_nueva_la_reabre(self):
        self._abrir_disputa()
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 1)
        detalle = self.client.get(self._url_detalle())
        self.assertContains(detalle, f'action="{self._url_revisado()}"')
        self.assertContains(detalle, "Marcar como revisado")

        respuesta = self._revisar(detalle="  Lo vi en MP  ")
        self.assertRedirects(respuesta, self._url_detalle(), fetch_redirect_response=False)
        evento = self._revisiones().get()
        self.assertEqual(evento.actor_id, self.psicologo.pk)
        self.assertEqual(evento.origen, EventoPago.ORIGEN_DEVOLUCION_MANUAL)
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_APROBADO, Pago.ESTADO_APROBADO),
        )
        self.assertEqual(
            evento.detalle, pagos_services.DETALLE_REVISADO_POR_PROFESIONAL + " Lo vi en MP"
        )
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 0)
        self.assertNotContains(self.client.get(self._url_detalle()), "Marcar como revisado")
        # La disputa sigue abierta en MP: una notificación repetida no la reabre.
        self._procesar(self._datos_mp("in_mediation", segundos=90))
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 0)
        # MP la cierra y abre otra: vuelve a "A devolver".
        self._procesar(self._datos_mp("approved", segundos=120))
        self._abrir_disputa(segundos=180)
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 1)

    def test_contracargo_parcial_se_marca_revisado_y_otro_lo_reabre(self):
        cambiar_estado_pago(
            self.pago, Pago.ESTADO_DEVUELTO_PARCIAL, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_CONTRACARGO_PARCIAL, monto_devuelto=Decimal("100"),
        )
        self.pago.refresh_from_db()
        self.assertEqual(
            panel_pagos.motivo_revision(panel_pagos.pago_anotado(self.pago.pk)),
            panel_pagos.MOTIVO_CONTRACARGO_PARCIAL,
        )
        self._revisar()
        self.assertEqual(self._revisiones().count(), 1)
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 0)
        cambiar_estado_pago(
            self.pago, Pago.ESTADO_DEVUELTO_PARCIAL, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_CONTRACARGO_PARCIAL, monto_devuelto=Decimal("200"),
        )
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 1)

    def test_cerrar_la_disputa_no_resuelve_el_contracargo(self):
        cambiar_estado_pago(
            self.pago, Pago.ESTADO_DEVUELTO_PARCIAL, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_CONTRACARGO_PARCIAL, monto_devuelto=Decimal("100"),
        )
        cambiar_estado_pago(
            self.pago, Pago.ESTADO_DEVUELTO_PARCIAL, EventoPago.ORIGEN_WEBHOOK,
            detalle=conciliacion.DETALLE_MEDIACION_CERRADA, detalle_estado="x",
        )
        self.assertEqual(panel_pagos.cantidad_a_devolver(self.psicologo), 1)

    def test_sin_marca_abierta_no_se_puede_y_no_se_muestra(self):
        self.assertNotContains(self.client.get(self._url_detalle()), "Marcar como revisado")
        respuesta = self._revisar()
        self.assertIn(pagos_services.MENSAJE_NADA_PARA_REVISAR, _mensajes(respuesta))
        self.assertFalse(self._revisiones().exists())
        # Tampoco para un pago "a_devolver": se resuelve devolviéndolo.
        a_devolver = self._turno_y_pago(Pago.ESTADO_A_DEVOLVER, time(18, 0), mp_payment_id="501")
        self.assertNotContains(self.client.get(self._url_detalle(a_devolver)), "Marcar como revisado")
        respuesta = self._revisar(pago=a_devolver)
        self.assertIn(pagos_services.MENSAJE_NADA_PARA_REVISAR, _mensajes(respuesta))
        self.assertFalse(self._revisiones(a_devolver).exists())

    def test_requiere_confirmacion_y_detalle_corto(self):
        self._abrir_disputa()
        for datos in ({"confirmar": False}, {"detalle": "x" * 101}):
            with self.subTest(datos=datos):
                respuesta = self._revisar(**datos)
                self.assertEqual(respuesta.status_code, 400)
                self.assertContains(respuesta, 'class="field-error"', status_code=400)
        self.assertFalse(self._revisiones().exists())

    def test_doble_envio_registra_una_sola_revision(self):
        self._abrir_disputa()
        self._revisar()
        respuesta = self._revisar()
        self.assertIn(pagos_services.MENSAJE_NADA_PARA_REVISAR, _mensajes(respuesta))
        self.assertEqual(self._revisiones().count(), 1)

    def test_get_y_paciente_no_pueden(self):
        self._abrir_disputa()
        self.assertEqual(self.client.get(self._url_revisado()).status_code, 405)
        self.client.force_login(self.paciente)
        self.assertEqual(self._revisar().status_code, 403)
        self.assertFalse(self._revisiones().exists())

    def test_exige_csrf(self):
        self._abrir_disputa()
        cliente = self.client_class(enforce_csrf_checks=True)
        cliente.force_login(self.psicologo)
        respuesta = cliente.post(self._url_revisado(), {"confirmar": "on"})
        self.assertEqual(respuesta.status_code, 403)
        self.assertFalse(self._revisiones().exists())


@override_settings(MP_HABILITADO=True,
                   SITE_URL="https://psiquito.example.com")
class ContracargoSobreDevueltoTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        parche = mock.patch("pagos.mp.reembolsar", return_value=dict(REEMBOLSO_OK))
        parche.start()
        self.addCleanup(parche.stop)

    def _contracargo(self, segundos, **extra):
        return self._procesar(self._datos_mp("charged_back", segundos=segundos, **extra))

    def _marcas(self):
        return self._eventos(detalle__startswith=conciliacion.DETALLE_CONTRACARGO_SOBRE_DEVUELTO)

    def test_contracargo_sobre_pago_devuelto_se_marca_una_vez_y_se_revisa(self):
        pagos_services.devolver_pago(self.pago, self.psicologo)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        with self.assertLogs("pagos", "ERROR") as logs:
            resultado = self._contracargo(60)
        self.assertEqual(resultado, conciliacion.RESULTADO_ACTUALIZADO)
        self.assertIn("contracargo", "\n".join(logs.output))
        evento = self._marcas().get()
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo),
            (Pago.ESTADO_DEVUELTO, Pago.ESTADO_DEVUELTO),
        )
        self._refrescar()
        self.assertEqual(self.pago.monto_devuelto, Decimal("5000.00"))
        # Aparece para revisar.
        self.assertIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))
        detalle = self.client.get(self._url_detalle())
        self.assertContains(detalle, panel_pagos.MOTIVO_CONTRACARGO_SOBRE_DEVUELTO)
        # Idempotente: la misma notificación no suma otra marca.
        self.assertEqual(self._contracargo(90), conciliacion.RESULTADO_SIN_CAMBIOS)
        self.assertEqual(self._marcas().count(), 1)
        # Marcado como revisado, deja de aparecer.
        self.client.post(self._url_revisado(), {"confirmar": "on"})
        self.assertNotIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))
        self.assertEqual(self._contracargo(120), conciliacion.RESULTADO_SIN_CAMBIOS)
        self.assertNotIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))

    def test_contracargo_sobre_devolucion_parcial_ya_registrada(self):
        pagos_services.devolver_pago(self.pago, self.psicologo, monto=Decimal("2000"))
        with self.assertLogs("pagos", "ERROR"):
            self._contracargo(60, transaction_amount_refunded=2000.0)
        self.assertEqual(self._marcas().count(), 1)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO_PARCIAL)
        self.assertIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))

    def test_contracargo_repetido_no_es_contracargo_sobre_devuelto(self):
        # El contracargo es lo que lo dejó devuelto: repetirlo no es una alerta nueva.
        self._contracargo(60)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)
        self.assertEqual(self._contracargo(90), conciliacion.RESULTADO_SIN_CAMBIOS)
        self.assertFalse(self._marcas().exists())
        self.assertNotIn(self.pago, panel_pagos.pagos_a_devolver(self.psicologo))


class ConfiguracionCobroVistaTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("pagos:configuracion_cobro")
        # Cobrar exige una cuenta de MP vinculada (M2): se crea una utilizable.
        from cryptography.fernet import Fernet

        from .models import CuentaMercadoPago

        claves = override_settings(MP_TOKENS_CLAVES=[Fernet.generate_key().decode()])
        claves.enable()
        self.addCleanup(claves.disable)
        cuenta = CuentaMercadoPago(psicologo=self.psicologo, mp_user_id="700001", live_mode=False)
        cuenta.set_tokens("APP_USR-acceso-de-prueba", "TG-refresh-de-prueba", 15552000)
        cuenta.save()

    def test_get_muestra_el_formulario_sin_configuracion_previa(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Qué se cobra al reservar online")
        self.assertFalse(ConfiguracionCobro.objects.exists())

    def test_guarda_una_sena_fija_y_la_edita(self):
        respuesta = self.client.post(self.url, {
            "modo": "sena_fija", "monto_fijo": "3000", "porcentaje": "",
            "minutos_retencion": "30", "politica_cancelacion": "Avisá 24 hs antes.",
        })
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        config = ConfiguracionCobro.objects.get(psicologo=self.psicologo)
        self.assertEqual(config.modo, "sena_fija")
        self.assertEqual(config.monto_fijo, Decimal("3000"))
        self.assertEqual(config.minutos_retencion, 30)
        # Editar la existente no crea otra.
        self.client.post(self.url, {
            "modo": "total", "monto_fijo": "", "porcentaje": "",
            "minutos_retencion": "20", "politica_cancelacion": "",
        })
        self.assertEqual(ConfiguracionCobro.objects.get().modo, "total")

    def test_solo_edita_la_configuracion_propia(self):
        otro = Psicologo.objects.create_user(
            username="otro_cobro", email="otro_cobro@example.com", first_name="Otro",
            last_name="Cobro", password="ClaveSegura123!", dni="61000019",
            genero="otro", telefono="1100000001", matricula="MN-6019",
        )
        ajena = ConfiguracionCobro.objects.create(
            psicologo=otro, modo="total", minutos_retencion=45,
        )
        respuesta = self.client.post(self.url, {
            "modo": "sena_fija", "monto_fijo": "3000", "porcentaje": "",
            "minutos_retencion": "30", "politica_cancelacion": "",
            # Campos que no son del formulario se ignoran.
            "psicologo": str(otro.pk), "id": str(ajena.pk),
        })
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        ajena.refresh_from_db()
        self.assertEqual((ajena.modo, ajena.minutos_retencion), ("total", 45))
        propia = ConfiguracionCobro.objects.get(psicologo=self.psicologo)
        self.assertEqual(propia.modo, "sena_fija")
        self.assertNotEqual(propia.pk, ajena.pk)
        # El GET muestra la propia, no la del otro.
        self.assertEqual(self.client.get(self.url).context["form"].instance, propia)

    def test_valida_con_las_reglas_del_modelo(self):
        casos = (
            ({"modo": "sena_fija", "monto_fijo": ""}, "monto_fijo"),
            ({"modo": "sena_porcentaje", "porcentaje": ""}, "porcentaje"),
            ({"modo": "sena_porcentaje", "porcentaje": "150"}, "porcentaje"),
            ({"modo": "total", "minutos_retencion": "5"}, "minutos_retencion"),
        )
        for datos, campo in casos:
            with self.subTest(datos=datos):
                completos = {
                    "monto_fijo": "", "porcentaje": "", "minutos_retencion": "20",
                    "politica_cancelacion": "", **datos,
                }
                respuesta = self.client.post(self.url, completos)
                self.assertEqual(respuesta.status_code, 200)
                self.assertIn(campo, respuesta.context["form"].errors)
                self.assertContains(respuesta, f'id="id_{campo}-error"')
        self.assertFalse(ConfiguracionCobro.objects.exists())


# --- M1: marketplace (configuración, cifrado de tokens, cuenta de MP) ---

from cryptography.fernet import Fernet  # noqa: E402

from . import cifrado  # noqa: E402
from .config import (  # noqa: E402
    ConfiguracionIncompletaWarning,
    validar_claves_tokens,
    validar_comision_porcentaje,
    validar_marketplace,
)
from .logging_filters import ocultar_secretos  # noqa: E402
from .models import CuentaMercadoPago, cuenta_utilizable_de  # noqa: E402

CLAVE_A = Fernet.generate_key().decode()
CLAVE_B = Fernet.generate_key().decode()
ACCESS_FALSO = "APP_USR-1111111111111111-121212-accesofalso000000000000000-123456789"
REFRESH_FALSO = "TG-5f1a2b3c4d5e6f7a8b9c0d1e-123456789"


class OrigenesCsrfComodinTests(SimpleTestCase):
    def test_origen_extra_con_comodin_no_arranca(self):
        for origen in ("https://*.psiquito.com.ar", "*", "https://*"):
            with self.subTest(origen=origen):
                with self.assertRaises(ImproperlyConfigured):
                    origenes_csrf_confiables("https://psiquito.com.ar", [origen])


class ValidarMarketplaceConfigTests(SimpleTestCase):
    def test_claves_tokens_una_o_varias(self):
        self.assertEqual(validar_claves_tokens(""), [])
        self.assertEqual(validar_claves_tokens(None), [])
        self.assertEqual(validar_claves_tokens(CLAVE_A), [CLAVE_A])
        self.assertEqual(
            validar_claves_tokens(f" {CLAVE_A} , {CLAVE_B} ,"), [CLAVE_A, CLAVE_B]
        )

    def test_clave_invalida_no_arranca_y_no_la_muestra(self):
        for valor in ("no-es-fernet-123", f"{CLAVE_A},no-es-fernet-123"):
            with self.subTest(valor=valor):
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    validar_claves_tokens(valor)
                self.assertNotIn("no-es-fernet-123", str(ctx.exception))
                self.assertNotIn(CLAVE_A, str(ctx.exception))
        with self.assertRaises(ImproperlyConfigured) as ctx:
            validar_claves_tokens(f"{CLAVE_A},xx")
        self.assertIn("número 2", str(ctx.exception))

    def test_comision_porcentaje(self):
        nombre = "PLAN_GRATIS_COMISION_PORCENTAJE"
        self.assertEqual(validar_comision_porcentaje(nombre, ""), Decimal("0"))
        self.assertEqual(validar_comision_porcentaje(nombre, None), Decimal("0"))
        self.assertEqual(validar_comision_porcentaje(nombre, " ", default="3"), Decimal("3"))
        self.assertEqual(validar_comision_porcentaje(nombre, "0"), Decimal("0"))
        self.assertEqual(validar_comision_porcentaje(nombre, "7.5"), Decimal("7.50"))
        self.assertEqual(validar_comision_porcentaje(nombre, "12.25"), Decimal("12.25"))
        self.assertEqual(validar_comision_porcentaje(nombre, "50"), Decimal("50"))
        self.assertIsInstance(validar_comision_porcentaje(nombre, "5"), Decimal)

    def test_comision_porcentaje_invalida(self):
        for valor in ("-1", "50.01", "100", "abc", "5.125", "NaN", "Infinity", "5,5"):
            with self.subTest(valor=valor):
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    validar_comision_porcentaje("PLAN_PRO_COMISION_PORCENTAJE", valor)
                self.assertIn("PLAN_PRO_COMISION_PORCENTAJE", str(ctx.exception))

    def test_marketplace_completo(self):
        for entorno in ("prueba", "produccion"):
            self.assertTrue(
                validar_marketplace(entorno, "123", "client-secret", "wh-secret", [CLAVE_A])
            )

    def test_marketplace_incompleto_en_prueba_queda_apagado(self):
        self.assertFalse(validar_marketplace("prueba", "", "", "", []))
        with self.assertWarns(ConfiguracionIncompletaWarning):
            self.assertFalse(validar_marketplace("prueba", "123", "", "wh-secret", [CLAVE_A]))
        with self.assertWarns(ConfiguracionIncompletaWarning):
            self.assertFalse(validar_marketplace("prueba", "123", "client-secret", "", [CLAVE_A]))

    def test_marketplace_parcial_en_prueba_avisa_solo_los_nombres(self):
        with self.assertWarns(ConfiguracionIncompletaWarning) as ctx:
            validar_marketplace("prueba", "", "client-secret", "wh-secret", [CLAVE_A])
        mensaje = str(ctx.warning)
        self.assertIn("MP_CLIENT_ID", mensaje)
        self.assertNotIn("MP_CLIENT_SECRET", mensaje)
        for secreto in ("client-secret", "wh-secret", CLAVE_A):
            self.assertNotIn(secreto, mensaje)

    def test_marketplace_sin_variables_en_prueba_no_avisa(self):
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertFalse(validar_marketplace("prueba", "", "", "", []))

    def test_marketplace_solo_con_webhook_secret_en_prueba_avisa(self):
        with self.assertWarns(ConfiguracionIncompletaWarning) as ctx:
            self.assertFalse(validar_marketplace("prueba", "", "", "wh-secret", []))
        mensaje = str(ctx.warning)
        for falta in ("MP_CLIENT_ID", "MP_CLIENT_SECRET", "MP_TOKENS_CLAVE"):
            self.assertIn(falta, mensaje)
        self.assertNotIn("MP_WEBHOOK_SECRET", mensaje)
        self.assertNotIn("wh-secret", mensaje)

    def test_marketplace_sin_variables_en_produccion_no_es_error(self):
        import warnings

        # El webhook secret solo no lo activa ni avisa acá (``validar_config_mp``
        # ya exige las cuatro en "produccion").
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertFalse(validar_marketplace("produccion", "", "", "wh-secret", []))

    def test_marketplace_incompleto_en_produccion_no_arranca_ni_muestra_secretos(self):
        casos = (
            ("123", "", "wh-secret", [CLAVE_A], "MP_CLIENT_SECRET"),
            ("", "client-secret", "wh-secret", [CLAVE_A], "MP_CLIENT_ID"),
            ("123", "client-secret", "", [CLAVE_A], "MP_WEBHOOK_SECRET"),
            ("123", "client-secret", "wh-secret", [], "MP_TOKENS_CLAVE"),
            ("", "", "", [CLAVE_A], "MP_CLIENT_ID"),
        )
        for client_id, secret, webhook, claves, falta in casos:
            with self.subTest(falta=falta):
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    validar_marketplace("produccion", client_id, secret, webhook, claves)
                mensaje = str(ctx.exception)
                self.assertIn(falta, mensaje)
                for secreto in ("client-secret", "wh-secret", CLAVE_A):
                    self.assertNotIn(secreto, mensaje)

    def test_settings_expone_las_variables(self):
        from django.conf import settings

        self.assertFalse(hasattr(settings, "MP_COMISION_PORCENTAJE"))
        self.assertIsInstance(settings.PLAN_GRATIS_COMISION_PORCENTAJE, Decimal)
        self.assertIsInstance(settings.PLAN_PRO_COMISION_PORCENTAJE, Decimal)
        self.assertIsInstance(settings.MP_TOKENS_CLAVES, list)
        self.assertIsInstance(settings.MP_MARKETPLACE_CONFIGURADO, bool)
        self.assertIsInstance(settings.MP_CLIENT_ID, str)
        self.assertIsInstance(settings.MP_CLIENT_SECRET, str)


@override_settings(MP_TOKENS_CLAVES=[CLAVE_A])
class CifradoTests(SimpleTestCase):
    def test_ida_y_vuelta(self):
        cifrado_ = cifrado.cifrar(ACCESS_FALSO)
        self.assertIsInstance(cifrado_, str)
        self.assertNotIn(ACCESS_FALSO, cifrado_)
        self.assertNotIn("accesofalso", cifrado_)
        self.assertEqual(cifrado.descifrar(cifrado_), ACCESS_FALSO)
        # Fernet usa IV aleatorio: dos cifrados del mismo texto difieren.
        self.assertNotEqual(cifrado.cifrar(ACCESS_FALSO), cifrado_)

    def test_rotacion_con_dos_claves(self):
        viejo = cifrado.cifrar(REFRESH_FALSO)  # cifrado con CLAVE_A
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B, CLAVE_A]):
            # La vieja sigue descifrando...
            self.assertEqual(cifrado.descifrar(viejo), REFRESH_FALSO)
            # ...y lo nuevo (y lo re-cifrado) queda con la primaria (B).
            nuevo = cifrado.cifrar(REFRESH_FALSO)
            recifrado = cifrado.recifrar(viejo)
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B]):
            self.assertEqual(cifrado.descifrar(nuevo), REFRESH_FALSO)
            self.assertEqual(cifrado.descifrar(recifrado), REFRESH_FALSO)
            with self.assertRaises(cifrado.TokenIlegible):
                cifrado.descifrar(viejo)

    def test_token_ilegible_sin_mostrar_el_valor(self):
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B]):
            ajeno = cifrado.cifrar(ACCESS_FALSO)
        for valor in (ajeno, "basura", "", "ñ"):
            with self.subTest(valor=valor[:10]):
                with self.assertRaises(cifrado.TokenIlegible) as ctx:
                    cifrado.descifrar(valor)
                self.assertNotIn(ajeno, str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)
                self.assertTrue(ctx.exception.__suppress_context__)
        with self.assertRaises(cifrado.TokenIlegible):
            cifrado.recifrar("basura")

    @override_settings(MP_TOKENS_CLAVES=[])
    def test_sin_clave_es_error_de_configuracion(self):
        with self.assertRaises(ImproperlyConfigured):
            cifrado.cifrar(ACCESS_FALSO)


class OcultarTokensMarketplaceTests(SimpleTestCase):
    @override_settings(MP_WEBHOOK_SECRET="", MP_CLIENT_SECRET="")
    def test_oculta_access_y_refresh_tokens_con_pinta_de_mp(self):
        texto = f"a={ACCESS_FALSO} t={TOKEN_PRUEBA} r={REFRESH_FALSO}"
        self.assertEqual(ocultar_secretos(texto), f"a={OCULTO} t={OCULTO} r={OCULTO}")

    @override_settings(MP_WEBHOOK_SECRET="", MP_CLIENT_SECRET="")
    def test_no_tapa_textos_cortos_con_tg(self):
        self.assertEqual(ocultar_secretos("Ver TG-12 y TEST-1"), "Ver TG-12 y TEST-1")

    @override_settings(
        MP_WEBHOOK_SECRET="",
        MP_CLIENT_SECRET="secreto-de-la-app-9", MP_TOKENS_CLAVES=[CLAVE_A, CLAVE_B],
    )
    def test_oculta_client_secret_y_claves_configuradas(self):
        texto = f"cs=secreto-de-la-app-9 k1={CLAVE_A} k2={CLAVE_B}"
        self.assertEqual(ocultar_secretos(texto), f"cs={OCULTO} k1={OCULTO} k2={OCULTO}")


@override_settings(MP_TOKENS_CLAVES=[CLAVE_A])
class CuentaMercadoPagoTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.ahora = timezone.now()

    def _crear_cuenta(self, expires_in=21600, ahora=None, **extra):
        cuenta = CuentaMercadoPago(
            psicologo=self.psicologo, mp_user_id="123456789", live_mode=False, **extra
        )
        cuenta.set_tokens(ACCESS_FALSO, REFRESH_FALSO, expires_in, ahora=ahora or self.ahora)
        cuenta.save()
        return cuenta

    def test_set_tokens_cifra_y_calcula_vencimiento(self):
        cuenta = self._crear_cuenta(expires_in=15552000)
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.vence_en, self.ahora + timedelta(seconds=15552000))
        for campo in (cuenta.access_token_cifrado, cuenta.refresh_token_cifrado):
            self.assertNotIn("accesofalso", campo)
            self.assertNotIn(REFRESH_FALSO, campo)
        self.assertEqual(cuenta.access_token, ACCESS_FALSO)
        self.assertEqual(cuenta.refresh_token, REFRESH_FALSO)
        self.assertEqual(self.psicologo.cuenta_mercadopago, cuenta)

    def test_set_tokens_rehabilita_una_cuenta_marcada(self):
        cuenta = self._crear_cuenta(requiere_revincular=True, motivo_error="invalid_grant")
        self.assertFalse(cuenta.requiere_revincular)
        self.assertEqual(cuenta.motivo_error, "")

    def test_set_tokens_acepta_expires_in_como_texto(self):
        cuenta = self._crear_cuenta(expires_in="60")
        self.assertEqual(cuenta.vence_en, self.ahora + timedelta(seconds=60))

    def test_str_no_incluye_tokens(self):
        cuenta = self._crear_cuenta()
        texto = str(cuenta)
        self.assertIn("123456789", texto)
        for secreto in (ACCESS_FALSO, REFRESH_FALSO, cuenta.access_token_cifrado):
            self.assertNotIn(secreto, texto)

    def test_utilizable(self):
        cuenta = self._crear_cuenta()
        self.assertTrue(cuenta.utilizable)
        cuenta.requiere_revincular = True
        self.assertFalse(cuenta.utilizable)
        vencida = self._crear_cuenta_vencida()
        self.assertFalse(vencida.utilizable)

    def _crear_cuenta_vencida(self):
        otro = Psicologo.objects.create_user(
            username="dr_vencido", email="dr_vencido@example.com", first_name="Vic",
            last_name="Vencido", password="ClaveSegura123!", dni="61000091",
            genero="otro", telefono="1100000091", matricula="MN-6091",
        )
        cuenta = CuentaMercadoPago(psicologo=otro, mp_user_id="999", live_mode=False)
        cuenta.set_tokens(ACCESS_FALSO, REFRESH_FALSO, 60, ahora=self.ahora - timedelta(hours=1))
        cuenta.save()
        return cuenta

    def test_cuenta_utilizable_de(self):
        self.assertIsNone(cuenta_utilizable_de(self.psicologo))
        cuenta = self._crear_cuenta()
        self.assertEqual(cuenta_utilizable_de(self.psicologo), cuenta)
        cuenta.requiere_revincular = True
        cuenta.motivo_error = "invalid_grant"
        cuenta.save()
        self.assertIsNone(cuenta_utilizable_de(self.psicologo))
        vencida = self._crear_cuenta_vencida()
        self.assertIsNone(cuenta_utilizable_de(vencida.psicologo))

    def test_mp_user_id_unico(self):
        self._crear_cuenta()
        otro = Psicologo.objects.create_user(
            username="dr_dup", email="dr_dup@example.com", first_name="Dup",
            last_name="Licado", password="ClaveSegura123!", dni="61000092",
            genero="otro", telefono="1100000092", matricula="MN-6092",
        )
        cuenta = CuentaMercadoPago(psicologo=otro, mp_user_id="123456789", live_mode=False)
        cuenta.set_tokens(ACCESS_FALSO, REFRESH_FALSO, 60)
        with self.assertRaises(IntegrityError), transaction.atomic():
            cuenta.save()

    def test_token_ilegible_con_otra_clave(self):
        cuenta = self._crear_cuenta()
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B]):
            with self.assertRaises(cifrado.TokenIlegible):
                cuenta.access_token

    def test_pago_nuevos_campos_por_defecto(self):
        pago = Pago.objects.create(
            turno=self._crear_turno(), psicologo=self.psicologo, monto=Decimal("1000"),
        )
        pago.refresh_from_db()
        self.assertEqual(pago.comision, Decimal("0"))
        self.assertEqual(pago.mp_collector_id, "")


class CuentaMercadoPagoAdminTests(_ActoresMixin, TestCase):
    @override_settings(MP_TOKENS_CLAVES=[CLAVE_A])
    def test_admin_no_muestra_tokens_cifrados_y_es_solo_lectura(self):
        from django.contrib.auth import get_user_model

        self._crear_actores()
        cuenta = CuentaMercadoPago(psicologo=self.psicologo, mp_user_id="555", live_mode=True)
        cuenta.set_tokens(ACCESS_FALSO, REFRESH_FALSO, 3600)
        cuenta.save()
        admin_user = get_user_model().objects.create_superuser(
            username="admin_mp", email="admin_mp@example.com", password="ClaveSegura123!",
        )
        self.client.force_login(admin_user)
        url = reverse("admin:pagos_cuentamercadopago_change", args=[cuenta.pk])
        respuesta = self.client.get(url)
        self.assertEqual(respuesta.status_code, 200)
        contenido = respuesta.content.decode()
        self.assertIn("555", contenido)
        for secreto in (cuenta.access_token_cifrado, cuenta.refresh_token_cifrado, ACCESS_FALSO, REFRESH_FALSO):
            self.assertNotIn(secreto, contenido)
        self.assertNotIn("access_token_cifrado", contenido)
        self.assertEqual(
            self.client.post(url, {"mp_user_id": "666"}).status_code, 403
        )
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.mp_user_id, "555")
        self.assertEqual(
            self.client.get(reverse("admin:pagos_cuentamercadopago_add")).status_code, 403
        )


# --- M2: vincular, renovar y desvincular la cuenta de MP del profesional ---

import base64  # noqa: E402
import hashlib  # noqa: E402
from io import StringIO  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402

from django.core import mail  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402
from django.utils.html import escape  # noqa: E402

from . import cuentas  # noqa: E402
from .forms import MENSAJE_COBRO_REVINCULAR, MENSAJE_COBRO_SIN_CUENTA  # noqa: E402

CLIENT_SECRET_QUE_SE_NOTA = "CLIENT-SECRET-QUE-NO-DEBE-VERSE-987654"
# Si el code o el state aparecieran en un log o un mensaje, el test lo nota.
CODE_QUE_SE_NOTA = "codigo-de-autorizacion-que-no-debe-verse-42"
ACCESS_NUEVO = "APP_USR-2222222222222222-121212-accesonuevo00000000000000-123456789"
REFRESH_NUEVO = "TG-6a6a6a6a6a6a6a6a6a6a6a6a-123456789"
REFRESH_REVOCADO = "TG-7b7b7b7b7b7b7b7b7b7b7b7b-777"
REDIRECT_URI = "https://psiquito.example.com/pagos/mercadopago/callback/"
MARKETPLACE = {
    "MP_MARKETPLACE_CONFIGURADO": True,
    # Vincular cuentas depende de MP_MARKETPLACE_CONFIGURADO, no de MP_HABILITADO.
    "MP_HABILITADO": False,
    "MP_CLIENT_ID": "1234567890",
    "MP_CLIENT_SECRET": CLIENT_SECRET_QUE_SE_NOTA,
    "MP_ENTORNO": "prueba",
    "SITE_URL": "https://psiquito.example.com",
    # Clave generada para la suite: no depende de MP_TOKENS_CLAVE del entorno.
    "MP_TOKENS_CLAVES": [Fernet.generate_key().decode()],
}


def _datos_token(**extra):
    datos = {
        "access_token": ACCESS_NUEVO,
        "refresh_token": REFRESH_NUEVO,
        "user_id": "123456789",
        "expires_in": 15552000,
        "live_mode": False,
        "scope": "offline_access read write",
    }
    datos.update(extra)
    return datos


def _nuevo_psicologo(numero):
    return Psicologo.objects.create_user(
        username=f"dr_m2_{numero}", email=f"dr_m2_{numero}@example.com", first_name="Otro",
        last_name=f"Profesional {numero}", password="ClaveSegura123!", dni=f"6200{numero:04d}",
        genero="otro", telefono=f"11000{numero:05d}", matricula=f"MN-72{numero:02d}",
    )


@override_settings(**MARKETPLACE)
class ClienteOAuthMPTests(SimpleTestCase):
    """``mp.intercambiar_codigo`` / ``mp.renovar_token`` with the SDK mocked."""

    def setUp(self):
        parche = mock.patch("pagos.mp._sdk_oauth")
        self.sdk = parche.start()()
        self.addCleanup(parche.stop)
        self.oauth = self.sdk.oauth.return_value

    def _assert_sin_secretos(self, textos):
        for texto in textos:
            for secreto in (
                CLIENT_SECRET_QUE_SE_NOTA, CODE_QUE_SE_NOTA, REFRESH_FALSO, REFRESH_NUEVO,
                ACCESS_NUEVO, "verifier-secreto",
            ):
                self.assertNotIn(secreto, texto)

    def test_intercambiar_codigo_manda_pkce_y_test_token_y_reduce_la_respuesta(self):
        self.oauth.create.return_value = _respuesta(200, {
            **_datos_token(user_id=123456789), "public_key": "APP_USR-pk", "token_type": "bearer",
        })
        datos = mp.intercambiar_codigo(CODE_QUE_SE_NOTA, "verifier-secreto", REDIRECT_URI)
        self.assertEqual(datos, {
            "access_token": ACCESS_NUEVO, "refresh_token": REFRESH_NUEVO, "user_id": "123456789",
            "expires_in": 15552000, "live_mode": False, "scope": "offline_access read write",
        })
        cuerpo, opciones = self.oauth.create.call_args.args
        self.assertEqual(cuerpo, {
            "client_id": "1234567890",
            "client_secret": CLIENT_SECRET_QUE_SE_NOTA,
            "grant_type": "authorization_code",
            "code": CODE_QUE_SE_NOTA,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": "verifier-secreto",
            "test_token": "true",
        })
        # Sin reintentos (el code es de un solo uso) y sin header Authorization.
        self.assertEqual(opciones.max_retries, 0)
        self.assertEqual(opciones.connection_timeout, mp.TIMEOUT_SEGUNDOS)
        # El SDK completa el token antes de armar los headers; requests
        # descarta los headers en None.
        opciones.access_token = "placeholder"
        preparado = requests.Session().prepare_request(
            requests.Request("POST", "https://api.mercadopago.com/oauth/token",
                             headers=opciones.get_headers())
        )
        self.assertNotIn("Authorization", preparado.headers)

    @override_settings(MP_ENTORNO="produccion")
    def test_en_produccion_no_pide_token_de_prueba(self):
        self.oauth.create.return_value = _respuesta(200, _datos_token(live_mode=True))
        self.assertTrue(mp.intercambiar_codigo("c", "v", REDIRECT_URI)["live_mode"])
        self.assertEqual(self.oauth.create.call_args.args[0]["test_token"], "false")

    @override_settings(MP_MARKETPLACE_CONFIGURADO=False, MP_HABILITADO=True)
    def test_sin_marketplace_no_llama_al_sdk(self):
        for llamada in (
            lambda: mp.intercambiar_codigo("c", "v", REDIRECT_URI),
            lambda: mp.renovar_token(REFRESH_FALSO),
        ):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                llamada()
            self.assertEqual(ctx.exception.codigo, mp.CODIGO_NO_CONFIGURADO)
        self.sdk.oauth.assert_not_called()

    def test_respuesta_incompleta_es_error_claro(self):
        casos = (
            ("access_token", mp.CODIGO_RESPUESTA_INCOMPLETA, "access token"),
            ("refresh_token", mp.CODIGO_SIN_REFRESH_TOKEN, "refresh token"),
            ("user_id", mp.CODIGO_RESPUESTA_INCOMPLETA, "usuario"),
        )
        for falta, codigo, texto in casos:
            with self.subTest(falta=falta):
                cuerpo = _datos_token()
                del cuerpo[falta]
                self.oauth.create.return_value = _respuesta(200, cuerpo)
                with self.assertLogs("pagos", "ERROR") as logs:
                    with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                        mp.intercambiar_codigo(CODE_QUE_SE_NOTA, "verifier-secreto", REDIRECT_URI)
                self.assertEqual(ctx.exception.codigo, codigo)
                self.assertIn(texto, str(ctx.exception))
                self._assert_sin_secretos([str(ctx.exception), *logs.output])

    def test_user_id_raro_es_error(self):
        for user_id in ("abc", True, None, "1" * 40, {"id": 1}):
            with self.subTest(user_id=user_id):
                self.oauth.create.return_value = _respuesta(200, _datos_token(user_id=user_id))
                with self.assertLogs("pagos", "ERROR"), self.assertRaises(mp.ErrorMPPermanente):
                    mp.intercambiar_codigo("c", "v", REDIRECT_URI)

    def test_sin_expires_in_asume_180_dias_y_live_mode_desconocido_es_none(self):
        cuerpo = _datos_token()
        del cuerpo["expires_in"]
        del cuerpo["live_mode"]
        self.oauth.create.return_value = _respuesta(200, cuerpo)
        with self.assertLogs("pagos", "WARNING"):
            datos = mp.intercambiar_codigo("c", "v", REDIRECT_URI)
        self.assertEqual(datos["expires_in"], 180 * 24 * 3600)
        self.assertIsNone(datos["live_mode"])

    def test_renovar_token_manda_el_refresh_y_devuelve_el_nuevo(self):
        self.oauth.refresh.return_value = _respuesta(200, _datos_token())
        datos = mp.renovar_token(REFRESH_FALSO)
        self.assertEqual(datos["refresh_token"], REFRESH_NUEVO)
        cuerpo, opciones = self.oauth.refresh.call_args.args
        self.assertEqual(cuerpo, {
            "client_id": "1234567890", "client_secret": CLIENT_SECRET_QUE_SE_NOTA,
            "grant_type": "refresh_token", "refresh_token": REFRESH_FALSO,
        })
        self.assertEqual(opciones.max_retries, 0)

    def test_renovar_distingue_invalid_grant(self):
        casos = (
            (400, {"error": "invalid_grant", "message": "invalid_grant", "status": 400},
             mp.CODIGO_INVALID_GRANT),
            (401, {"message": "Invalid_Grant: refresh token expirado"}, mp.CODIGO_INVALID_GRANT),
            (400, {"error": "invalid_client", "message": "invalid client"}, None),
            (403, {"error": "invalid_grant"}, None),
        )
        for status, cuerpo, codigo in casos:
            with self.subTest(status=status, cuerpo=cuerpo):
                self.oauth.refresh.return_value = _respuesta(status, cuerpo)
                with self.assertLogs("pagos", "WARNING") as logs:
                    with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                        mp.renovar_token(REFRESH_FALSO)
                self.assertEqual(ctx.exception.codigo, codigo)
                self.assertEqual(ctx.exception.status, status)
                self._assert_sin_secretos([str(ctx.exception), *logs.output])

    def test_renovar_errores_transitorios_y_de_red_sin_secretos(self):
        self.oauth.refresh.return_value = _respuesta(503, {"message": "down"})
        with self.assertLogs("pagos", "WARNING"), self.assertRaises(mp.ErrorMPTransitorio):
            mp.renovar_token(REFRESH_FALSO)
        self.oauth.refresh.side_effect = requests.Timeout(
            f"timeout con {CLIENT_SECRET_QUE_SE_NOTA} y {REFRESH_FALSO}"
        )
        with self.assertLogs("pagos", "WARNING") as logs:
            with self.assertRaises(mp.ErrorMPTransitorio) as ctx:
                mp.renovar_token(REFRESH_FALSO)
        self.assertIsNone(ctx.exception.__cause__)
        self._assert_sin_secretos([str(ctx.exception), repr(ctx.exception), *logs.output])

    def test_mensaje_de_mp_con_un_token_se_tapa(self):
        self.oauth.refresh.return_value = _respuesta(
            400, {"error": f"invalid_grant {REFRESH_FALSO}"}
        )
        with self.assertLogs("pagos", "WARNING") as logs:
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                mp.renovar_token(REFRESH_FALSO)
        self.assertEqual(ctx.exception.codigo, mp.CODIGO_INVALID_GRANT)
        self._assert_sin_secretos([str(ctx.exception), *logs.output])


@override_settings(**MARKETPLACE)
class PerfilUsuarioMPTests(SimpleTestCase):
    """``mp.perfil_usuario`` (``GET /users/me``) with the SDK mocked."""

    def setUp(self):
        parche = mock.patch("pagos.mp._sdk")
        self.sdk = parche.start()()
        self.addCleanup(parche.stop)
        self.get = self.sdk.user.return_value.get

    def test_tags_con_y_sin_test_user(self):
        casos = (
            ({"id": 123456789, "tags": ["normal", "test_user", "user_info_verified"]}, True),
            ({"id": "123456789", "tags": ["normal", "user_info_verified"]}, False),
            ({"id": 123456789}, False),
            ({"id": 123456789, "tags": None}, False),
            ({"id": 123456789, "tags": "test_user"}, False),
        )
        for cuerpo, es_prueba in casos:
            with self.subTest(cuerpo=cuerpo):
                self.get.return_value = _respuesta(200, {
                    **cuerpo, "email": "vendedor@example.com", "nickname": "TESTUSER1",
                })
                self.get.reset_mock()
                self.assertEqual(
                    mp.perfil_usuario(TOKEN_QUE_SE_NOTA),
                    {"id": "123456789", "es_prueba": es_prueba},
                )
                self.get.assert_called_once()
                opciones = self.get.call_args.args[0]
                self.assertEqual(opciones.access_token, TOKEN_QUE_SE_NOTA)
                self.assertEqual(opciones.connection_timeout, mp.TIMEOUT_SEGUNDOS)

    def test_id_invalido_es_error_permanente(self):
        for user_id in ("abc", True, None, "1" * 40, {"id": 1}, ""):
            with self.subTest(user_id=user_id):
                self.get.return_value = _respuesta(200, {"id": user_id, "tags": ["test_user"]})
                with self.assertLogs("pagos", "ERROR"), \
                        self.assertRaises(mp.ErrorMPPermanente) as ctx:
                    mp.perfil_usuario(TOKEN_QUE_SE_NOTA)
                self.assertEqual(ctx.exception.codigo, mp.CODIGO_RESPUESTA_INCOMPLETA)

    def test_errores_http_y_de_red_sin_el_token(self):
        casos = (
            (_respuesta(401, {"message": f"invalid token {TOKEN_QUE_SE_NOTA}"}),
             mp.ErrorMPPermanente),
            (_respuesta(500, {"message": "boom"}), mp.ErrorMPTransitorio),
            (_respuesta(429, {"message": "too many"}), mp.ErrorMPTransitorio),
            (requests.Timeout(f"timeout {TOKEN_QUE_SE_NOTA}"), mp.ErrorMPTransitorio),
        )
        for respuesta, clase in casos:
            with self.subTest(clase=clase.__name__, respuesta=str(respuesta)[:30]):
                if isinstance(respuesta, Exception):
                    self.get.side_effect, self.get.return_value = respuesta, None
                else:
                    self.get.side_effect, self.get.return_value = None, respuesta
                with self.assertLogs("pagos", "WARNING") as logs:
                    with self.assertRaises(clase) as ctx:
                        mp.perfil_usuario(TOKEN_QUE_SE_NOTA)
                self.assertIsNone(ctx.exception.__cause__)
                for texto in (str(ctx.exception), *logs.output):
                    self.assertNotIn(TOKEN_QUE_SE_NOTA, texto)

    def test_sin_token_o_sin_marketplace_no_llama(self):
        for token in ("", None, "   "):
            with self.subTest(token=token), self.assertRaises(mp.ErrorMPPermanente):
                mp.perfil_usuario(token)
        with override_settings(MP_MARKETPLACE_CONFIGURADO=False), \
                self.assertRaises(mp.ErrorMPPermanente) as ctx:
            mp.perfil_usuario(TOKEN_QUE_SE_NOTA)
        self.assertEqual(ctx.exception.codigo, mp.CODIGO_NO_CONFIGURADO)
        self.assertFalse(self.sdk.mock_calls)


class _CuentaMPMixin(_ActoresMixin):
    def _crear_cuenta(
        self, psicologo=None, mp_user_id="123456789", vence_en_dias=150,
        refresh=REFRESH_FALSO, requiere_revincular=False,
    ):
        cuenta = CuentaMercadoPago(
            psicologo=psicologo or self.psicologo, mp_user_id=mp_user_id, live_mode=False,
        )
        cuenta.set_tokens(ACCESS_FALSO, refresh, 60)
        cuenta.vence_en = timezone.now() + timedelta(days=vence_en_dias)
        cuenta.requiere_revincular = requiere_revincular
        cuenta.save()
        return cuenta

    def _assert_sin_secretos(self, textos, extra=()):
        for texto in textos:
            for secreto in (
                CLIENT_SECRET_QUE_SE_NOTA, CODE_QUE_SE_NOTA, ACCESS_FALSO, REFRESH_FALSO,
                ACCESS_NUEVO, REFRESH_NUEVO, REFRESH_REVOCADO, *extra,
            ):
                self.assertNotIn(secreto, texto)


@override_settings(**MARKETPLACE)
class VinculacionTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url_vincular = reverse("pagos:mp_vincular")
        self.url_callback = reverse("pagos:mp_callback")
        self.url_config = reverse("pagos:configuracion_cobro")
        parche = mock.patch("pagos.mp.intercambiar_codigo", return_value=_datos_token())
        self.intercambiar = parche.start()
        self.addCleanup(parche.stop)
        parche = mock.patch(
            "pagos.mp.perfil_usuario", return_value={"id": "123456789", "es_prueba": True}
        )
        self.perfil = parche.start()
        self.addCleanup(parche.stop)

    def _iniciar(self):
        respuesta = self.client.post(self.url_vincular)
        self.assertEqual(respuesta.status_code, 302)
        return respuesta["Location"]

    def _state(self):
        return self.client.session[cuentas.SESION_VINCULACION]["state"]

    def _callback(self, **params):
        return self.client.get(self.url_callback, params)

    def test_redirect_uri_sale_de_site_url(self):
        self.assertEqual(cuentas.redirect_uri(), REDIRECT_URI)

    def test_vincular_redirige_a_mp_con_pkce_s256_y_state_en_sesion(self):
        url = self._iniciar()
        partes = urlsplit(url)
        self.assertEqual((partes.scheme, partes.netloc, partes.path),
                         ("https", "auth.mercadopago.com", "/authorization"))
        parametros = {clave: valores[0] for clave, valores in parse_qs(partes.query).items()}
        sesion = self.client.session[cuentas.SESION_VINCULACION]
        verifier = sesion["verifier"]
        self.assertTrue(43 <= len(verifier) <= 128)
        self.assertRegex(verifier, r"^[A-Za-z0-9_-]+$")
        esperado = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()
        self.assertEqual(parametros, {
            "client_id": "1234567890",
            "response_type": "code",
            "platform_id": "mp",
            "state": sesion["state"],
            "redirect_uri": REDIRECT_URI,
            "code_challenge": esperado,
            "code_challenge_method": "S256",
        })
        # El verifier nunca viaja en la URL.
        self.assertNotIn(verifier, url)
        self.assertGreaterEqual(len(sesion["state"]), 32)
        # Cada inicio genera otro state.
        self._iniciar()
        self.assertNotEqual(self._state(), sesion["state"])

    @override_settings(MP_MARKETPLACE_CONFIGURADO=False)
    def test_vincular_sin_marketplace_vuelve_a_cobro_online(self):
        respuesta = self.client.post(self.url_vincular)
        self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
        self.assertIn(cuentas.MENSAJE_NO_CONFIGURADO, _mensajes(respuesta))
        self.assertNotIn(cuentas.SESION_VINCULACION, self.client.session)

    def test_callback_exitoso_guarda_tokens_cifrados(self):
        self._iniciar()
        sesion = self.client.session[cuentas.SESION_VINCULACION]
        with self.assertLogs("pagos", "INFO") as logs, self.captureOnCommitCallbacks(execute=True):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=sesion["state"])
        self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
        self.assertIn(pagos_views.MENSAJE_VINCULACION_OK, _mensajes(respuesta))
        self.intercambiar.assert_called_once_with(CODE_QUE_SE_NOTA, sesion["verifier"], REDIRECT_URI)
        cuenta = CuentaMercadoPago.objects.get(psicologo=self.psicologo)
        self.assertEqual((cuenta.mp_user_id, cuenta.live_mode, cuenta.requiere_revincular),
                         ("123456789", False, False))
        self.assertEqual(cuenta.access_token, ACCESS_NUEVO)
        self.assertEqual(cuenta.refresh_token, REFRESH_NUEVO)
        # En la base, solo cifrados.
        fila = CuentaMercadoPago.objects.filter(pk=cuenta.pk).values().get()
        self._assert_sin_secretos([str(valor) for valor in fila.values()])
        self.assertNotIn("accesonuevo", str(fila))
        self.assertNotIn(cuentas.SESION_VINCULACION, self.client.session)
        self.assertTrue(any("vinculada" in linea for linea in logs.output))
        self._assert_sin_secretos(logs.output, extra=(sesion["state"], sesion["verifier"]))

    def test_state_invalido_no_canjea_y_consume_el_pedido(self):
        self._iniciar()
        state = self._state()
        with self.assertLogs("pagos", "WARNING") as logs:
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state="otro-state")
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self.intercambiar.assert_not_called()
        self._assert_sin_secretos(logs.output, extra=(state, "otro-state"))
        # El pedido se consumió: ni el state correcto sirve ahora.
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=state)
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self.intercambiar.assert_not_called()
        self.assertFalse(CuentaMercadoPago.objects.exists())

    def test_state_reusado_falla(self):
        self._iniciar()
        state = self._state()
        self._callback(code=CODE_QUE_SE_NOTA, state=state)
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=state)
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self.assertEqual(self.intercambiar.call_count, 1)

    def test_state_vencido_falla(self):
        self._iniciar()
        state = self._state()
        creado = self.client.session[cuentas.SESION_VINCULACION]["creado"]
        with mock.patch("pagos.cuentas.time.time", return_value=creado + 601):
            with self.assertLogs("pagos", "WARNING"):
                respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=state)
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self.intercambiar.assert_not_called()

    def test_callback_sin_vinculacion_iniciada_o_sin_code(self):
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state="x")
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self._iniciar()
        respuesta = self._callback(state=self._state())
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))
        self.intercambiar.assert_not_called()

    def test_state_de_otro_usuario_falla(self):
        self._iniciar()
        sesion = self.client.session
        datos = sesion[cuentas.SESION_VINCULACION]
        datos["usuario_id"] = self.psicologo.pk + 1000
        sesion[cuentas.SESION_VINCULACION] = datos
        sesion.save()
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=datos["state"])
        self.assertIn(cuentas.MENSAJE_STATE_INVALIDO, _mensajes(respuesta))

    def test_profesional_cancela_en_mp(self):
        self._iniciar()
        respuesta = self._callback(error="access_denied", state=self._state())
        self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
        self.assertIn(pagos_views.MENSAJE_VINCULACION_CANCELADA, _mensajes(respuesta))
        self.assertNotIn(cuentas.SESION_VINCULACION, self.client.session)
        self.intercambiar.assert_not_called()

    def test_otro_error_de_mp_loguea_solo_el_codigo_saneado(self):
        self._iniciar()
        state = self._state()
        with self.assertLogs("pagos", "WARNING") as logs:
            respuesta = self._callback(
                error="server_error<script>", code=CODE_QUE_SE_NOTA, state=state
            )
        self.assertIn(pagos_views.MENSAJE_VINCULACION_ERROR_MP, _mensajes(respuesta))
        self.assertIn("server_errorscript", logs.output[0])
        self._assert_sin_secretos(logs.output, extra=(state,))
        self.intercambiar.assert_not_called()

    def _vincular(self, entorno, live_mode, perfil=None, perfil_error=None):
        """Run a whole link in ``entorno``; return ``(mensajes, logs.output)``."""
        self.intercambiar.return_value = _datos_token(live_mode=live_mode)
        self.perfil.reset_mock()
        self.perfil.return_value = perfil
        self.perfil.side_effect = perfil_error
        with override_settings(MP_ENTORNO=entorno), \
                self.assertLogs("pagos", "DEBUG") as logs:
            logging.getLogger("pagos").debug("inicio")
            self._iniciar()
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        return _mensajes(respuesta), logs.output

    def _assert_rechazo(self, mensajes, logs, mensaje, live_mode, test_user):
        self.assertIn(mensaje, mensajes)
        self.assertFalse(CuentaMercadoPago.objects.exists())
        rechazo = [linea for linea in logs if "tipo de cuenta" in linea]
        self.assertEqual(len(rechazo), 1, logs)
        self.assertIn(f"profesional {self.psicologo.pk} ", rechazo[0])
        self.assertIn(f"live_mode={live_mode}", rechazo[0])
        self.assertIn(f"test_user={test_user}", rechazo[0])
        self.assertIn("token=APP_USR)", rechazo[0])
        self._assert_sin_secretos(logs)

    def test_prueba_live_mode_false_acepta_sin_consultar_el_perfil(self):
        mensajes, _logs = self._vincular("prueba", False)
        self.assertIn(pagos_views.MENSAJE_VINCULACION_OK, mensajes)
        self.perfil.assert_not_called()
        self.assertFalse(CuentaMercadoPago.objects.get().live_mode)

    def test_prueba_live_mode_true_o_none_con_test_user_acepta(self):
        for live_mode in (True, None):
            with self.subTest(live_mode=live_mode):
                CuentaMercadoPago.objects.all().delete()
                mensajes, _logs = self._vincular(
                    "prueba", live_mode, perfil={"id": "123456789", "es_prueba": True}
                )
                self.assertIn(pagos_views.MENSAJE_VINCULACION_OK, mensajes)
                self.perfil.assert_called_once_with(ACCESS_NUEVO)
                cuenta = CuentaMercadoPago.objects.get()
                # Se guarda lo que decidió el perfil (cuenta de prueba -> False),
                # también si el canje dijo live_mode=True.
                self.assertIs(cuenta.live_mode, False)

    def test_prueba_live_mode_true_o_none_sin_test_user_rechaza(self):
        for live_mode in (True, None):
            with self.subTest(live_mode=live_mode):
                mensajes, logs = self._vincular(
                    "prueba", live_mode, perfil={"id": "123456789", "es_prueba": False}
                )
                self.perfil.assert_called_once_with(ACCESS_NUEVO)
                self._assert_rechazo(
                    mensajes, logs, cuentas.MENSAJE_LIVE_MODE_PRUEBA, live_mode, False
                )

    def test_produccion_live_mode_false_rechaza_sin_consultar_el_perfil(self):
        mensajes, logs = self._vincular("produccion", False)
        self.perfil.assert_not_called()
        self._assert_rechazo(
            mensajes, logs, cuentas.MENSAJE_LIVE_MODE_PRODUCCION, False, "sin consultar"
        )

    def test_produccion_live_mode_true_o_none_con_test_user_rechaza(self):
        for live_mode in (True, None):
            with self.subTest(live_mode=live_mode):
                mensajes, logs = self._vincular(
                    "produccion", live_mode, perfil={"id": "123456789", "es_prueba": True}
                )
                self.perfil.assert_called_once_with(ACCESS_NUEVO)
                self._assert_rechazo(
                    mensajes, logs, cuentas.MENSAJE_LIVE_MODE_PRODUCCION, live_mode, True
                )

    def test_produccion_live_mode_true_o_none_sin_test_user_acepta(self):
        for live_mode in (True, None):
            with self.subTest(live_mode=live_mode):
                CuentaMercadoPago.objects.all().delete()
                mensajes, _logs = self._vincular(
                    "produccion", live_mode, perfil={"id": "123456789", "es_prueba": False}
                )
                self.assertIn(pagos_views.MENSAJE_VINCULACION_OK, mensajes)
                self.perfil.assert_called_once_with(ACCESS_NUEVO)
                # None se reemplaza por el deducido (cuenta real -> True).
                self.assertIs(CuentaMercadoPago.objects.get().live_mode, True)

    def test_perfil_de_otro_usuario_rechaza(self):
        for entorno, es_prueba in (("prueba", True), ("produccion", False)):
            with self.subTest(entorno=entorno):
                mensajes, logs = self._vincular(
                    entorno, None, perfil={"id": "999", "es_prueba": es_prueba}
                )
                # Un solo warning (el de rechazo), sin el tag del perfil ajeno.
                self.assertEqual(
                    [linea for linea in logs if linea.startswith("WARNING")],
                    [linea for linea in logs if "tipo de cuenta" in linea],
                )
                self._assert_rechazo(
                    mensajes, logs, cuentas.MENSAJE_LIVE_MODE_DESCONOCIDO, None, "id distinto"
                )

    def test_falla_al_consultar_el_perfil_rechaza_con_mensaje_controlado(self):
        casos = (
            (mp.ErrorMPTransitorio(f"timeout {ACCESS_NUEVO}"), cuentas.MENSAJE_MP_NO_RESPONDE),
            (mp.ErrorMPPermanente("x", status=401), cuentas.MENSAJE_LIVE_MODE_DESCONOCIDO),
            (mp.ErrorMPPermanente("x", codigo=mp.CODIGO_RESPUESTA_INCOMPLETA),
             cuentas.MENSAJE_LIVE_MODE_DESCONOCIDO),
        )
        for error, mensaje in casos:
            with self.subTest(error=type(error).__name__, mensaje=mensaje):
                mensajes, logs = self._vincular("prueba", None, perfil_error=error)
                self._assert_rechazo(mensajes, logs, mensaje, None, "error")

    def test_log_de_rechazo_solo_clasifica_el_token(self):
        casos = (
            ("TEST-3333333333333333-121212-tokendeprueba0000000-123456789", "TEST"),
            (ACCESS_NUEVO, "APP_USR"),
            ("raro-token-sin-prefijo-conocido-0000", "otro"),
        )
        for token, tipo in casos:
            with self.subTest(tipo=tipo):
                self.intercambiar.return_value = _datos_token(
                    live_mode=True, access_token=token
                )
                self.perfil.return_value = {"id": "123456789", "es_prueba": False}
                self._iniciar()
                with self.assertLogs("pagos", "WARNING") as logs:
                    self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
                salida = "\n".join(logs.output)
                self.assertIn(f"token={tipo})", salida)
                self.assertNotIn(token, salida)
                # Ni pedazos del token más allá del prefijo.
                self.assertNotIn(token[-12:], salida)
                self.assertFalse(CuentaMercadoPago.objects.exists())

    def test_sin_refresh_token(self):
        self.intercambiar.side_effect = mp.ErrorMPPermanente(
            "sin refresh", codigo=mp.CODIGO_SIN_REFRESH_TOKEN
        )
        self._iniciar()
        respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        self.assertIn(cuentas.MENSAJE_SIN_REFRESH, _mensajes(respuesta))
        # Y si llegara vacío igual (defensa en profundidad): se rechaza antes
        # de consultar el perfil (/users/me), aunque live_mode lo pidiera.
        self.intercambiar.side_effect = None
        self.intercambiar.return_value = _datos_token(refresh_token="", live_mode=True)
        self.perfil.reset_mock()
        self._iniciar()
        respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        self.assertIn(cuentas.MENSAJE_SIN_REFRESH, _mensajes(respuesta))
        self.perfil.assert_not_called()
        self.assertFalse(CuentaMercadoPago.objects.exists())

    def test_errores_de_mp_al_canjear(self):
        casos = (
            (mp.ErrorMPTransitorio("x"), cuentas.MENSAJE_MP_NO_RESPONDE),
            (mp.ErrorMPPermanente("x", status=400, codigo=mp.CODIGO_INVALID_GRANT),
             cuentas.MENSAJE_MP_RECHAZO),
            (mp.ErrorMPPermanente("x", codigo=mp.CODIGO_NO_CONFIGURADO),
             cuentas.MENSAJE_NO_CONFIGURADO),
        )
        for error, mensaje in casos:
            with self.subTest(error=error):
                self.intercambiar.side_effect = error
                self._iniciar()
                respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
                self.assertIn(mensaje, _mensajes(respuesta))
        self.assertFalse(CuentaMercadoPago.objects.exists())

    def test_cuenta_de_mp_de_otro_profesional(self):
        otro = _nuevo_psicologo(1)
        ajena = self._crear_cuenta(psicologo=otro, mp_user_id="123456789")
        self._iniciar()
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        self.assertIn(cuentas.MENSAJE_CUENTA_DE_OTRO, _mensajes(respuesta))
        self.assertFalse(CuentaMercadoPago.objects.filter(psicologo=self.psicologo).exists())
        ajena.refresh_from_db()
        self.assertEqual(ajena.access_token, ACCESS_FALSO)

    def test_volver_a_vincular_la_misma_cuenta_limpia_la_marca(self):
        cuenta = self._crear_cuenta(requiere_revincular=True)
        CuentaMercadoPago.objects.filter(pk=cuenta.pk).update(motivo_error="invalid_grant")
        self._iniciar()
        self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        cuenta.refresh_from_db()
        self.assertFalse(cuenta.requiere_revincular)
        self.assertEqual(cuenta.motivo_error, "")
        self.assertEqual(cuenta.refresh_token, REFRESH_NUEVO)
        self.assertEqual(CuentaMercadoPago.objects.count(), 1)

    def test_cambiar_a_otra_cuenta_solo_sin_pagos_en_curso(self):
        cuenta = self._crear_cuenta(mp_user_id="555")
        turno = self._crear_turno(
            estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        self._iniciar()
        respuesta = self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        self.assertIn(
            cuentas.MENSAJE_CAMBIO_DE_CUENTA_BLOQUEADO.format(
                motivo=cuentas.MENSAJE_RESERVAS_ESPERANDO_PAGO
            ),
            _mensajes(respuesta),
        )
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.mp_user_id, "555")
        # Sin la reserva pendiente, el cambio se permite.
        Turno.objects.filter(pk=turno.pk).update(
            retenido_hasta=timezone.now() - timedelta(minutes=1)
        )
        self._iniciar()
        self._callback(code=CODE_QUE_SE_NOTA, state=self._state())
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.mp_user_id, "123456789")
        self.assertEqual(cuenta.access_token, ACCESS_NUEVO)


@override_settings(**MARKETPLACE)
class TokenDeTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        parche = mock.patch("pagos.mp.renovar_token", return_value=_datos_token())
        self.renovar = parche.start()
        self.addCleanup(parche.stop)

    def test_sin_renovacion_si_faltan_mas_de_30_dias(self):
        cuenta = self._crear_cuenta(vence_en_dias=31)
        self.assertEqual(cuentas.token_de(cuenta), ACCESS_FALSO)
        self.renovar.assert_not_called()

    def test_renueva_y_guarda_el_refresh_rotado(self):
        cuenta = self._crear_cuenta(vence_en_dias=29)
        ahora = timezone.now()
        self.assertEqual(cuentas.token_de(cuenta, ahora=ahora), ACCESS_NUEVO)
        self.renovar.assert_called_once_with(REFRESH_FALSO)
        cuenta.refresh_from_db()
        self.assertEqual(cuenta.access_token, ACCESS_NUEVO)
        self.assertEqual(cuenta.refresh_token, REFRESH_NUEVO)
        self.assertEqual(cuenta.vence_en, ahora + timedelta(seconds=15552000))
        self.assertEqual(cuenta.renovada_en, ahora)
        # La siguiente llamada ya no renueva.
        self.assertEqual(cuentas.token_de(cuenta), ACCESS_NUEVO)
        self.assertEqual(self.renovar.call_count, 1)

    def test_relee_dentro_del_lock_y_no_renueva_dos_veces(self):
        cuenta = self._crear_cuenta(vence_en_dias=10)
        vieja = CuentaMercadoPago.objects.get(pk=cuenta.pk)  # copia desactualizada
        cuentas.token_de(cuenta)
        self.assertEqual(self.renovar.call_count, 1)
        # Otro proceso con la copia vieja: dentro del lock ve que ya se renovó.
        self.assertEqual(cuentas.token_de(vieja), ACCESS_NUEVO)
        self.assertEqual(self.renovar.call_count, 1)
        self.assertEqual(vieja.refresh_token, REFRESH_NUEVO)

    def test_invalid_grant_marca_la_cuenta_y_manda_un_solo_mail(self):
        cuenta = self._crear_cuenta(vence_en_dias=10)
        self.renovar.side_effect = mp.ErrorMPPermanente(
            "rechazado", status=400, codigo=mp.CODIGO_INVALID_GRANT
        )
        with self.assertLogs("pagos", "WARNING"):
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertRaises(cuentas.CuentaNoUtilizable) as ctx:
                    cuentas.token_de(cuenta)
        self.assertEqual(ctx.exception.codigo, cuentas.NO_UTILIZABLE_REQUIERE_REVINCULAR)
        cuenta.refresh_from_db()
        self.assertTrue(cuenta.requiere_revincular)
        self.assertEqual(cuenta.motivo_error, "invalid_grant")
        self.assertEqual(len(mail.outbox), 1)
        aviso = mail.outbox[0]
        self.assertEqual(aviso.to, [self.psicologo.email])
        self.assertEqual(aviso.subject, "Tu cuenta de Mercado Pago necesita volver a vincularse")
        self.assertIn("https://psiquito.example.com/pagos/configuracion/", aviso.body)
        self._assert_sin_secretos([aviso.body, aviso.subject])
        # Ni otra llamada ni otra marca mandan otro mail (ni llaman a MP).
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(cuentas.CuentaNoUtilizable):
                cuentas.token_de(cuenta)
            self.assertFalse(cuentas.marcar_requiere_revincular(cuenta, "invalid_grant"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.renovar.call_count, 1)

    def test_falla_del_mail_se_loguea_y_no_se_propaga(self):
        cuenta = self._crear_cuenta()
        with mock.patch("turnos.notificaciones._enviar", side_effect=OSError("smtp caído")):
            with self.assertLogs("turnos.notificaciones", "ERROR"):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertTrue(cuentas.marcar_requiere_revincular(cuenta, "invalid_grant"))
        cuenta.refresh_from_db()
        self.assertTrue(cuenta.requiere_revincular)

    def test_error_transitorio_con_token_vigente_usa_el_actual(self):
        cuenta = self._crear_cuenta(vence_en_dias=10)
        self.renovar.side_effect = mp.ErrorMPTransitorio("no responde")
        with self.assertLogs("pagos", "WARNING") as logs:
            self.assertEqual(cuentas.token_de(cuenta), ACCESS_FALSO)
        cuenta.refresh_from_db()
        self.assertFalse(cuenta.requiere_revincular)
        self.assertEqual(cuenta.refresh_token, REFRESH_FALSO)
        self._assert_sin_secretos(logs.output)

    def test_error_con_token_vencido_es_cuenta_no_utilizable(self):
        cuenta = self._crear_cuenta(vence_en_dias=-1)
        for error in (mp.ErrorMPTransitorio("x"), mp.ErrorMPPermanente("x", status=401)):
            with self.subTest(error=error):
                self.renovar.side_effect = error
                with self.assertRaises(cuentas.CuentaNoUtilizable) as ctx:
                    cuentas.token_de(cuenta)
                self.assertEqual(ctx.exception.codigo, cuentas.NO_UTILIZABLE_VENCIDA)
        cuenta.refresh_from_db()
        self.assertFalse(cuenta.requiere_revincular)

    def test_cuenta_marcada_no_llama_a_mp(self):
        cuenta = self._crear_cuenta(requiere_revincular=True)
        with self.assertRaises(cuentas.CuentaNoUtilizable):
            cuentas.token_de(cuenta)
        self.renovar.assert_not_called()

    def test_token_ilegible(self):
        cuenta = self._crear_cuenta()
        with override_settings(MP_TOKENS_CLAVES=[Fernet.generate_key().decode()]):
            with self.assertLogs("pagos", "ERROR"):
                with self.assertRaises(cuentas.CuentaNoUtilizable) as ctx:
                    cuentas.token_de(cuenta)
        self.assertEqual(ctx.exception.codigo, cuentas.NO_UTILIZABLE_ILEGIBLE)


@override_settings(**MARKETPLACE)
class DesvincularTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("pagos:mp_desvincular")
        self.url_config = reverse("pagos:configuracion_cobro")
        self.cuenta = self._crear_cuenta()

    def _bloqueos(self):
        """(descripción, función que crea el bloqueo, mensaje esperado)."""
        def reserva():
            self._crear_turno(
                estado=Turno.ESTADO_PENDIENTE_PAGO,
                retenido_hasta=timezone.now() + timedelta(minutes=20),
            )

        def pago(estado, preferencia=""):
            def crear():
                turno = self._crear_turno(estado=Turno.ESTADO_CONFIRMADO)
                Pago.objects.create(
                    turno=turno, psicologo=self.psicologo, monto=Decimal("1000"),
                    estado=estado, mp_preference_id=preferencia,
                )
            return crear

        return (
            ("reserva esperando el pago", reserva, cuentas.MENSAJE_RESERVAS_ESPERANDO_PAGO),
            ("pendiente con preferencia", pago(Pago.ESTADO_PENDIENTE, "pref-1"),
             cuentas.MENSAJE_PAGOS_EN_CURSO),
            ("en proceso", pago(Pago.ESTADO_EN_PROCESO), cuentas.MENSAJE_PAGOS_EN_CURSO),
            ("a devolver", pago(Pago.ESTADO_A_DEVOLVER), cuentas.MENSAJE_PAGOS_A_DEVOLVER),
        )

    def test_bloqueada_con_dinero_en_curso(self):
        for descripcion, crear, mensaje in self._bloqueos():
            with self.subTest(descripcion), transaction.atomic():
                crear()
                self.assertEqual(cuentas.motivo_no_desvinculable(self.psicologo), mensaje)
                respuesta = self.client.post(self.url, {"confirmar": "on"})
                self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
                self.assertTrue(any(mensaje in texto for texto in _mensajes(respuesta)))
                self.assertTrue(CuentaMercadoPago.objects.filter(pk=self.cuenta.pk).exists())
                # La pantalla muestra el motivo y no ofrece el botón.
                pagina = self.client.get(self.url_config)
                self.assertContains(pagina, escape(mensaje))
                self.assertNotContains(pagina, f'action="{self.url}"')
                transaction.set_rollback(True)

    def test_no_bloquean_retenciones_vencidas_ni_pendientes_sin_preferencia(self):
        self._crear_turno(
            estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=timezone.now() - timedelta(minutes=1),
            hora=time(9, 0),
        )
        Pago.objects.create(
            turno=self._crear_turno(estado=Turno.ESTADO_CONFIRMADO), psicologo=self.psicologo,
            monto=Decimal("1000"), estado=Pago.ESTADO_PENDIENTE,
        )
        # El aprobado es de un turno que ya pasó (uno futuro bloquea: ver
        # DesvincularConPagosAprobadosTests).
        for hora, estado, fecha in (
            (11, Pago.ESTADO_APROBADO, date(2020, 1, 6)),
            (12, Pago.ESTADO_DEVUELTO, date(2030, 1, 7)),
            (13, Pago.ESTADO_VENCIDO, date(2030, 1, 7)),
        ):
            Pago.objects.create(
                turno=self._crear_turno(
                    estado=Turno.ESTADO_CONFIRMADO, hora=time(hora, 0), fecha=fecha
                ),
                psicologo=self.psicologo, monto=Decimal("1000"), estado=estado,
                mp_preference_id="pref-x",
            )
        self.assertIsNone(cuentas.motivo_no_desvinculable(self.psicologo))

    def test_pagos_de_otro_profesional_no_bloquean(self):
        otro = _nuevo_psicologo(2)
        otro.pacientes.add(self.paciente)
        turno = self._crear_turno(estado=Turno.ESTADO_CONFIRMADO, psicologo=otro)
        Pago.objects.create(turno=turno, psicologo=otro, monto=Decimal("1"),
                            estado=Pago.ESTADO_EN_PROCESO)
        self.assertIsNone(cuentas.motivo_no_desvinculable(self.psicologo))

    def test_desvincular_borra_la_cuenta_y_pasa_a_sin_pago(self):
        ConfiguracionCobro.objects.create(
            psicologo=self.psicologo, modo="sena_fija", monto_fijo=Decimal("3000"),
            porcentaje=Decimal("30"), minutos_retencion=45, politica_cancelacion="Avisá antes.",
        )
        respuesta = self.client.post(self.url, {"confirmar": "on"})
        self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
        self.assertIn(pagos_views.MENSAJE_DESVINCULACION_OK, _mensajes(respuesta))
        self.assertFalse(CuentaMercadoPago.objects.exists())
        config = ConfiguracionCobro.objects.get(psicologo=self.psicologo)
        self.assertEqual(config.modo, ConfiguracionCobro.MODO_SIN_PAGO)
        self.assertEqual(
            (config.monto_fijo, config.porcentaje, config.minutos_retencion,
             config.politica_cancelacion),
            (Decimal("3000"), Decimal("30"), 45, "Avisá antes."),
        )
        # Sin cuenta, otro POST no rompe.
        respuesta = self.client.post(self.url, {"confirmar": "on"})
        self.assertIn(cuentas.MENSAJE_SIN_CUENTA, _mensajes(respuesta))

    def test_desvincular_sin_configuracion_no_la_crea(self):
        self.assertTrue(cuentas.desvincular(self.psicologo, self.psicologo))
        self.assertFalse(ConfiguracionCobro.objects.exists())

    def test_sin_confirmar_no_desvincula(self):
        respuesta = self.client.post(self.url, {})
        self.assertEqual(respuesta.status_code, 400)
        self.assertContains(respuesta, 'id="id_desvincular_confirmar-error"', status_code=400)
        self.assertTrue(CuentaMercadoPago.objects.exists())

    def test_solo_desvincula_la_cuenta_propia(self):
        otro = _nuevo_psicologo(3)
        ajena = self._crear_cuenta(psicologo=otro, mp_user_id="999")
        self.client.post(self.url, {"confirmar": "on", "psicologo": str(otro.pk)})
        self.assertTrue(CuentaMercadoPago.objects.filter(pk=ajena.pk).exists())
        self.assertFalse(CuentaMercadoPago.objects.filter(pk=self.cuenta.pk).exists())


@override_settings(**MARKETPLACE)
class CobroOnlineCuentaMPTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("pagos:configuracion_cobro")

    def _post_config(self, modo, **extra):
        datos = {
            "modo": modo, "monto_fijo": "3000", "porcentaje": "", "minutos_retencion": "20",
            "politica_cancelacion": "", **extra,
        }
        return self.client.post(self.url, datos)

    def test_sin_cuenta_ofrece_vincular(self):
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Tu cuenta de Mercado Pago")
        self.assertContains(respuesta, "Vincular Mercado Pago")
        self.assertContains(respuesta, f'action="{reverse("pagos:mp_vincular")}"')
        self.assertNotContains(respuesta, 'role="alert"')
        self.assertNotContains(respuesta, reverse("pagos:mp_desvincular"))

    @override_settings(MP_MARKETPLACE_CONFIGURADO=False)
    def test_sin_marketplace_no_ofrece_vincular(self):
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, cuentas.MENSAJE_NO_CONFIGURADO)
        self.assertNotContains(respuesta, reverse("pagos:mp_vincular"))

    def test_vinculada_muestra_el_id_enmascarado_y_desvincular(self):
        self._crear_cuenta(mp_user_id="123456789")
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Vinculada")
        self.assertContains(respuesta, "•••6789")
        self.assertNotContains(respuesta, "123456789")
        self.assertNotContains(respuesta, "Vincular Mercado Pago")
        self.assertContains(respuesta, f'action="{reverse("pagos:mp_desvincular")}"')
        self.assertContains(respuesta, 'id="id_desvincular_confirmar"')
        self._assert_sin_secretos([respuesta.content.decode()])

    def test_requiere_revincular_muestra_aviso_destacado(self):
        self._crear_cuenta(requiere_revincular=True)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, 'role="alert"')
        self.assertContains(respuesta, "necesita volver a vincularse")
        self.assertContains(respuesta, "Volver a vincular")
        self.assertContains(respuesta, "Requiere volver a vincular")

    def test_cuenta_vencida_tambien_pide_volver_a_vincular(self):
        self._crear_cuenta(vence_en_dias=-1)
        self.assertContains(self.client.get(self.url), "Volver a vincular")

    def test_form_rechaza_cobrar_sin_cuenta_utilizable(self):
        # Sin cuenta, y con una que hay que volver a vincular (marcada o vencida):
        # mensajes distintos.
        casos = (
            (lambda: None, MENSAJE_COBRO_SIN_CUENTA),
            (lambda: self._crear_cuenta(requiere_revincular=True), MENSAJE_COBRO_REVINCULAR),
            (
                lambda: CuentaMercadoPago.objects.filter(psicologo=self.psicologo).update(
                    requiere_revincular=False, vence_en=timezone.now() - timedelta(days=1)
                ),
                MENSAJE_COBRO_REVINCULAR,
            ),
        )
        self.assertNotEqual(MENSAJE_COBRO_SIN_CUENTA, MENSAJE_COBRO_REVINCULAR)
        for preparar, mensaje in casos:
            preparar()
            for modo in ("sena_fija", "sena_porcentaje", "total"):
                with self.subTest(modo=modo, mensaje=mensaje[:20]):
                    respuesta = self._post_config(modo, porcentaje="50")
                    self.assertEqual(respuesta.status_code, 200)
                    self.assertEqual(respuesta.context["form"].errors["modo"], [mensaje])
                    self.assertContains(respuesta, 'id="id_modo-error"')
        self.assertFalse(ConfiguracionCobro.objects.exists())

    def test_form_permite_sin_pago_sin_cuenta_y_cobrar_con_cuenta(self):
        respuesta = self._post_config("sin_pago")
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        self._crear_cuenta()
        respuesta = self._post_config("sena_fija")
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        self.assertEqual(ConfiguracionCobro.objects.get().modo, "sena_fija")

    def test_enmascarar_user_id(self):
        self.assertEqual(cuentas.enmascarar_user_id("123456789"), "•••6789")
        self.assertEqual(cuentas.enmascarar_user_id("1234"), "••••")
        self.assertEqual(cuentas.enmascarar_user_id(""), "")


@override_settings(**MARKETPLACE)
class CuentaMPPermisosTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.urls_post = (reverse("pagos:mp_vincular"), reverse("pagos:mp_desvincular"))
        self.url_callback = reverse("pagos:mp_callback")

    def test_anonimo_va_al_login(self):
        for url in self.urls_post:
            respuesta = self.client.post(url, {"confirmar": "on"})
            self.assertEqual(respuesta.status_code, 302)
            self.assertIn(reverse("usuarios:login"), respuesta["Location"])
        respuesta = self.client.get(self.url_callback, {"code": "c", "state": "s"})
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn(reverse("usuarios:login"), respuesta["Location"])

    def test_paciente_recibe_403(self):
        self.client.force_login(self.paciente)
        with mock.patch("pagos.mp.intercambiar_codigo") as intercambiar:
            for url in self.urls_post:
                self.assertEqual(self.client.post(url, {"confirmar": "on"}).status_code, 403)
            self.assertEqual(
                self.client.get(self.url_callback, {"code": "c", "state": "s"}).status_code, 403
            )
        intercambiar.assert_not_called()
        self.assertNotIn(cuentas.SESION_VINCULACION, self.client.session)

    def test_metodos_obligatorios(self):
        self.client.force_login(self.psicologo)
        cuenta = self._crear_cuenta()
        for url in self.urls_post:
            self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(self.url_callback).status_code, 405)
        self.assertTrue(CuentaMercadoPago.objects.filter(pk=cuenta.pk).exists())
        self.assertNotIn(cuentas.SESION_VINCULACION, self.client.session)


@override_settings(**MARKETPLACE)
class RenovarTokensComandoTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.lejana = self._crear_cuenta(mp_user_id="111", vence_en_dias=100)
        self.cercana = self._crear_cuenta(
            psicologo=_nuevo_psicologo(4), mp_user_id="123456789", vence_en_dias=5,
        )
        self.revocada = self._crear_cuenta(
            psicologo=_nuevo_psicologo(5), mp_user_id="777", vence_en_dias=2,
            refresh=REFRESH_REVOCADO,
        )
        self.marcada = self._crear_cuenta(
            psicologo=_nuevo_psicologo(6), mp_user_id="888", vence_en_dias=1,
            requiere_revincular=True,
        )

        def renovar(refresh_token):
            if refresh_token == REFRESH_REVOCADO:
                raise mp.ErrorMPPermanente("rechazado", status=400, codigo=mp.CODIGO_INVALID_GRANT)
            return _datos_token()

        parche = mock.patch("pagos.mp.renovar_token", side_effect=renovar)
        self.renovar = parche.start()
        self.addCleanup(parche.stop)

    def _correr(self, *args):
        salida, errores = StringIO(), StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("renovar_tokens_mp", *args, stdout=salida, stderr=errores)
        return salida.getvalue(), errores.getvalue()

    def test_dry_run_no_llama_a_mp(self):
        salida, _ = self._correr("--dry-run")
        self.assertIn("2 cuenta(s) por renovar", salida)
        self.assertIn(str(self.cercana.pk), salida)
        self.assertIn(str(self.revocada.pk), salida)
        self.renovar.assert_not_called()

    def test_renueva_las_cercanas_y_marca_las_revocadas(self):
        with self.assertLogs("pagos", "WARNING"):
            salida, errores = self._correr()
        self.assertEqual(self.renovar.call_count, 2)
        self.cercana.refresh_from_db()
        self.assertEqual(self.cercana.refresh_token, REFRESH_NUEVO)
        self.assertIsNotNone(self.cercana.renovada_en)
        self.revocada.refresh_from_db()
        self.assertTrue(self.revocada.requiere_revincular)
        self.lejana.refresh_from_db()
        self.assertIsNone(self.lejana.renovada_en)
        self.assertIn(f"Renovadas: 1 ({self.cercana.pk})", salida)
        self.assertIn(f"Requieren volver a vincular: 1 ({self.revocada.pk})", errores)
        self.assertIn("Revisadas 2 cuenta(s).", salida)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.revocada.psicologo.email])
        self._assert_sin_secretos([salida, errores])

    def test_error_transitorio_cuenta_como_error_y_sigue(self):
        self.renovar.side_effect = mp.ErrorMPTransitorio("no responde")
        salida, errores = self._correr()
        self.assertEqual(self.renovar.call_count, 2)
        self.assertIn("Con error (se reintenta en la próxima corrida): 2", errores)
        self.assertIn("Renovadas: 0 (ninguna).", salida)

    @override_settings(MP_MARKETPLACE_CONFIGURADO=False)
    def test_sin_marketplace_es_error(self):
        with self.assertRaises(CommandError):
            call_command("renovar_tokens_mp", stdout=StringIO())


class SinClaveFijaDeTestsTests(SimpleTestCase):
    @override_settings(MP_TOKENS_CLAVES=[])
    def test_cifrado_sin_clave_falla_tambien_en_tests(self):
        # settings.py ya no agrega una clave fija al correr la suite.
        with self.assertRaises(ImproperlyConfigured):
            cifrado.cifrar("x")


class CuentaMPAdminListaTests(_CuentaMPMixin, TestCase):
    @override_settings(MP_TOKENS_CLAVES=[CLAVE_A])
    def test_lista_sin_consultas_por_fila(self):
        from django.contrib.auth import get_user_model

        self._crear_actores()
        self._crear_cuenta()
        for numero in (7, 8, 9):
            self._crear_cuenta(psicologo=_nuevo_psicologo(numero), mp_user_id=str(numero))
        admin_user = get_user_model().objects.create_superuser(
            username="admin_mp2", email="admin_mp2@example.com", password="ClaveSegura123!",
        )
        self.client.force_login(admin_user)
        url = reverse("admin:pagos_cuentamercadopago_changelist")
        with CaptureQueriesContext(connection) as consultas:
            respuesta = self.client.get(url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Otro Profesional 9")
        con_psicologo = [
            consulta["sql"] for consulta in consultas.captured_queries
            if "turnos_psicologo" in consulta["sql"]
        ]
        self.assertLessEqual(len(con_psicologo), 1)


# --- M3: cobros con el token del profesional (marketplace) ---

from . import cuentas as cuentas_mod  # noqa: E402
from .services import (  # noqa: E402
    MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE,
    MENSAJE_PROFESIONAL_SIN_COBRO,
    DevolucionNoPermitida,
    calcular_comision,
    devolver_pago,
)

OTRO_VENDEDOR = "888000222"
TOKEN_OTRO_VENDEDOR = "TOKEN-DEL-OTRO-VENDEDOR-QUE-SE-NOTA-55"
# La función real, antes de que los tests la parcheen.
SDK_REAL = mp._sdk


@override_settings(MP_HABILITADO=True)
class ClienteMPTokenPorVendedorTests(SimpleTestCase):
    """``pagos.mp`` sends the seller's token only in each call's options."""

    def setUp(self):
        parche = mock.patch("pagos.mp._sdk")
        self.sdk = parche.start()()
        self.addCleanup(parche.stop)

    def test_cada_llamada_lleva_el_token_del_vendedor_en_sus_opciones(self):
        self.sdk.preference.return_value.create.return_value = _respuesta(
            201, {"id": "1", "init_point": INIT_POINT}
        )
        self.sdk.payment.return_value.get.return_value = _respuesta(200, {"id": 9})
        self.sdk.payment.return_value.search.return_value = _respuesta(200, {"results": []})
        self.sdk.refund.return_value.create.return_value = _respuesta(201, {"id": 1})
        mp.crear_preferencia({}, "pref-1", access_token="tok-a")
        mp.obtener_pago("9", access_token="tok-b")
        mp.buscar_pagos("uuid", access_token="tok-c")
        mp.reembolsar("9", clave_idempotencia="r", access_token="tok-d")
        opciones = (
            self.sdk.preference.return_value.create.call_args.args[1],
            self.sdk.payment.return_value.get.call_args.args[1],
            self.sdk.payment.return_value.search.call_args.args[1],
            self.sdk.refund.return_value.create.call_args.args[2],
        )
        self.assertEqual(
            [o.access_token for o in opciones], ["tok-a", "tok-b", "tok-c", "tok-d"]
        )

    def test_el_cliente_del_sdk_no_lleva_un_token_propio(self):
        with mock.patch("pagos.mp.mercadopago.SDK") as sdk_clase:
            SDK_REAL()
        sdk_clase.assert_called_once_with("-")

    def test_sin_token_no_llama_al_sdk(self):
        for token in ("", None, "   "):
            for llamada in (
                lambda: mp.crear_preferencia({}, "pref-1", access_token=token),
                lambda: mp.obtener_pago("1", access_token=token),
                lambda: mp.buscar_pagos("u", access_token=token),
                lambda: mp.reembolsar("1", clave_idempotencia="x", access_token=token),
                lambda: mp.token_sigue_valido(token),
            ):
                with self.subTest(token=token), self.assertRaises(mp.ErrorMPPermanente):
                    llamada()
        self.assertFalse(self.sdk.mock_calls)

    def test_collector_id_entre_los_campos_del_pago(self):
        self.assertIn("collector_id", mp.CAMPOS_PAGO)
        self.sdk.payment.return_value.get.return_value = _respuesta(
            200, {"id": 9, "collector_id": 123, "payer": {"email": "x@example.com"}}
        )
        datos = mp.obtener_pago("9", access_token="tok")
        self.assertEqual(datos["collector_id"], 123)
        self.assertNotIn("payer", datos)

    def test_token_sigue_valido(self):
        usuario = self.sdk.user.return_value.get
        casos = (
            (_respuesta(200, {"id": 1}), True),
            (_respuesta(401, {"message": f"invalid token {TOKEN_QUE_SE_NOTA}"}), False),
            (_respuesta(403, {"message": "forbidden"}), False),
            (_respuesta(404, {"message": "not found"}), None),
            (_respuesta(500, {"message": "boom"}), None),
            (requests.Timeout(f"timeout {TOKEN_QUE_SE_NOTA}"), None),
        )
        for respuesta, esperado in casos:
            with self.subTest(esperado=esperado):
                if isinstance(respuesta, Exception):
                    usuario.side_effect, usuario.return_value = respuesta, None
                else:
                    usuario.side_effect, usuario.return_value = None, respuesta
                with self.assertLogs("pagos", "DEBUG") as logs:
                    logging.getLogger("pagos").debug("inicio")
                    self.assertIs(mp.token_sigue_valido(TOKEN_QUE_SE_NOTA), esperado)
                self.assertNotIn(TOKEN_QUE_SE_NOTA, "\n".join(logs.output))
        self.assertEqual(usuario.call_args.args[0].access_token, TOKEN_QUE_SE_NOTA)

    def test_el_token_que_mp_repite_en_el_error_no_aparece(self):
        self.sdk.payment.return_value.get.return_value = _respuesta(
            400, {"message": "token raro-del-vendedor-123 invalido"}
        )
        with self.assertLogs("pagos", "WARNING") as logs:
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                mp.obtener_pago("9", access_token="raro-del-vendedor-123")
        self.assertNotIn("raro-del-vendedor-123", str(ctx.exception))
        self.assertNotIn("raro-del-vendedor-123", "\n".join(logs.output))

    @override_settings(MP_HABILITADO=False)
    def test_token_sigue_valido_deshabilitado_no_llama(self):
        with self.assertRaises(mp.ErrorMPPermanente):
            mp.token_sigue_valido("tok")
        self.assertFalse(self.sdk.mock_calls)


class ComisionTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()

    @override_settings(
        PLAN_GRATIS_COMISION_PORCENTAJE=Decimal("3.00"),
        PLAN_PRO_COMISION_PORCENTAJE=Decimal("0.00"),
    )
    def test_comision_segun_el_plan_al_crear_el_pago(self):
        # Plan Gratis (sin suscripción): 3%.
        pago = crear_pago(self.turno, Decimal("5000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("150.00"))
        # Plan Pro: 0%. El pago anterior conserva su comisión.
        from planes.models import Suscripcion

        Suscripcion.objects.create(
            psicologo=self.psicologo, estado=Suscripcion.ESTADO_AUTORIZADA,
            monto_ars=Decimal("15000"), precio_usd=Decimal("10"),
            cotizacion_usada=Decimal("1500"),
        )
        pro = crear_pago(self.turno, Decimal("5000.00"), "ARS")
        self.assertEqual(pro.comision, Decimal("0.00"))
        pago.refresh_from_db()
        self.assertEqual(pago.comision, Decimal("150.00"))

    @override_settings(PLAN_GRATIS_COMISION_PORCENTAJE=Decimal("10.00"))
    def test_comision_redondeada_y_guardada(self):
        diez = Decimal("10")
        self.assertEqual(calcular_comision(Decimal("3333.35"), diez), Decimal("333.34"))  # 333.335
        self.assertEqual(calcular_comision(Decimal("3333.25"), diez), Decimal("333.33"))  # 333.325
        pago = crear_pago(self.turno, Decimal("3333.35"), "ARS")
        pago.refresh_from_db()
        self.assertEqual(pago.comision, Decimal("333.34"))

    @override_settings(PLAN_GRATIS_COMISION_PORCENTAJE=Decimal("10.00"))
    def test_pago_adicional_sin_comision(self):
        adicional = pagos_services.crear_pago_adicional(
            self.turno, Decimal("5000.00"), "ARS", "777", Pago.ESTADO_A_DEVOLVER,
            EventoPago.ORIGEN_WEBHOOK, mp_collector_id=VENDEDOR,
        )
        adicional.refresh_from_db()
        self.assertEqual(adicional.comision, Decimal("0"))
        self.assertEqual(adicional.mp_collector_id, VENDEDOR)


@override_settings(SITE_URL="https://psiquito.example.com", MP_STATEMENT_DESCRIPTOR="PSIQUITO")
class DatosPreferenciaMarketplaceTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()

    def test_sin_comision_no_manda_marketplace_fee(self):
        self.pago.comision = Decimal("0")
        self.assertNotIn("marketplace_fee", datos_preferencia(self.pago, vendedor=VENDEDOR))

    def test_con_comision_manda_marketplace_fee_en_float(self):
        self.pago.comision = Decimal("500.00")
        datos = datos_preferencia(self.pago, vendedor=VENDEDOR)
        self.assertEqual(datos["marketplace_fee"], 500.0)
        self.assertIsInstance(datos["marketplace_fee"], float)

    def test_notification_url_lleva_el_vendedor(self):
        datos = datos_preferencia(self.pago, vendedor=VENDEDOR)
        self.assertEqual(
            datos["notification_url"],
            f"https://psiquito.example.com/pagos/webhook/?source_news=webhooks&vendedor={VENDEDOR}",
        )

    def test_determinista_con_comision_y_vendedor(self):
        self.pago.comision = Decimal("333.34")
        datos = datos_preferencia(self.pago, vendedor=VENDEDOR)
        mas_tarde = timezone.now() + timedelta(minutes=10)
        with mock.patch("django.utils.timezone.now", return_value=mas_tarde):
            self.assertEqual(datos_preferencia(self.pago, vendedor=VENDEDOR), datos)


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class IniciarPagoMarketplaceTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()
        parche = mock.patch(
            "pagos.services.mp.crear_preferencia", return_value=("123-abc", INIT_POINT)
        )
        self.crear = parche.start()
        self.addCleanup(parche.stop)

    def test_usa_el_token_del_profesional_y_guarda_el_collector(self):
        Pago.objects.filter(pk=self.pago.pk).update(comision=Decimal("500.00"))
        self.pago.refresh_from_db()
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        datos, clave = self.crear.call_args.args
        self.assertEqual(self.crear.call_args.kwargs, {"access_token": TOKEN_QUE_SE_NOTA})
        self.assertEqual(clave, f"pref-{self.pago.pk}-{VENDEDOR}")
        self.assertEqual(datos["marketplace_fee"], 500.0)
        self.assertIn(f"vendedor={VENDEDOR}", datos["notification_url"])
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.mp_collector_id, VENDEDOR)
        self.assertEqual(self.pago.comision, Decimal("500.00"))

    def _assert_no_iniciable_sin_cambios(self):
        with self.assertLogs("pagos", "WARNING") as logs:
            with self.assertRaises(PagoNoIniciable) as ctx:
                iniciar_pago(self.pago)
        self.assertEqual(str(ctx.exception), MENSAJE_PROFESIONAL_SIN_COBRO)
        self.assertNotIn(TOKEN_QUE_SE_NOTA, "\n".join(logs.output))
        self.crear.assert_not_called()
        self.pago.refresh_from_db()
        self.turno.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual((self.pago.mp_preference_id, self.pago.mp_collector_id), ("", ""))
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertFalse(EventoPago.objects.exists())

    def test_cuenta_que_requiere_volver_a_vincular(self):
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(requiere_revincular=True)
        self._assert_no_iniciable_sin_cambios()

    def test_sin_cuenta(self):
        self.cuenta_mp.delete()
        self._assert_no_iniciable_sin_cambios()

    @override_settings(MP_MARKETPLACE_CONFIGURADO=True, MP_CLIENT_ID="1", MP_CLIENT_SECRET="s")
    def test_renovacion_rechazada_al_pagar(self):
        # Vence pronto: hay que renovar y MP dice invalid_grant.
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(
            vence_en=timezone.now() + timedelta(days=2)
        )
        error = mp.ErrorMPPermanente("x", status=400, codigo=mp.CODIGO_INVALID_GRANT)
        with mock.patch("pagos.mp.renovar_token", side_effect=error), \
                self.captureOnCommitCallbacks(execute=True):
            self._assert_no_iniciable_sin_cambios()
        self.cuenta_mp.refresh_from_db()
        self.assertTrue(self.cuenta_mp.requiere_revincular)

    def test_motivos_del_pago_antes_que_la_cuenta(self):
        self.cuenta_mp.delete()
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_APROBADO)
        with self.assertRaises(PagoNoIniciable) as ctx:
            iniciar_pago(self.pago)
        self.assertEqual(str(ctx.exception), MENSAJE_PAGO_APROBADO)

    def test_preferencia_de_otra_cuenta_no_se_reutiliza(self):
        Pago.objects.filter(pk=self.pago.pk).update(
            mp_preference_id="vieja", mp_init_point=INIT_POINT + "-vieja",
            mp_collector_id=OTRO_VENDEDOR,
        )
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.crear.assert_called_once()
        self.pago.refresh_from_db()
        self.assertEqual(
            (self.pago.mp_preference_id, self.pago.mp_collector_id), ("123-abc", VENDEDOR)
        )

    def test_preferencia_de_la_misma_cuenta_se_reutiliza(self):
        Pago.objects.filter(pk=self.pago.pk).update(
            mp_preference_id="ya", mp_init_point=INIT_POINT, mp_collector_id=VENDEDOR,
        )
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.crear.assert_not_called()

    def test_clave_de_idempotencia_incluye_la_cuenta(self):
        self.assertEqual(
            pagos_services.clave_idempotencia_preferencia(self.pago, VENDEDOR),
            f"pref-{self.pago.pk}-{VENDEDOR}",
        )
        self.assertNotEqual(
            pagos_services.clave_idempotencia_preferencia(self.pago, VENDEDOR),
            pagos_services.clave_idempotencia_preferencia(self.pago, OTRO_VENDEDOR),
        )
        largo = pagos_services.clave_idempotencia_preferencia(self.pago, "9" * 32)
        self.assertLessEqual(len(largo), 64)

    def _assert_no_guarda_la_preferencia(self):
        with self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(PagoNoIniciable) as ctx:
                iniciar_pago(self.pago)
        self.assertEqual(str(ctx.exception), MENSAJE_PROFESIONAL_SIN_COBRO)
        self.crear.assert_called_once()
        self.pago.refresh_from_db()
        self.assertEqual(
            (self.pago.mp_preference_id, self.pago.mp_init_point, self.pago.mp_collector_id),
            ("", "", ""),
        )
        self.assertFalse(EventoPago.objects.exists())

    def test_cuenta_cambiada_mientras_se_creaba_la_preferencia_no_se_guarda(self):
        def cambiar_de_cuenta(*args, **kwargs):
            CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(
                mp_user_id=OTRO_VENDEDOR
            )
            return ("123-abc", INIT_POINT)

        self.crear.side_effect = cambiar_de_cuenta
        self._assert_no_guarda_la_preferencia()

    def test_cuenta_desvinculada_y_vuelta_a_vincular_mientras_tanto_no_se_guarda(self):
        def revincular(*args, **kwargs):
            # Misma cuenta de MP, pero otra fila: se desvinculó y se volvió a vincular.
            CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).delete()
            self._vincular_cuenta()
            return ("123-abc", INIT_POINT)

        self.crear.side_effect = revincular
        self._assert_no_guarda_la_preferencia()

    def test_cuenta_desvinculada_mientras_tanto_no_se_guarda(self):
        def desvincular(*args, **kwargs):
            CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).delete()
            return ("123-abc", INIT_POINT)

        self.crear.side_effect = desvincular
        self._assert_no_guarda_la_preferencia()

    def test_pantalla_muestra_el_aviso_sin_500(self):
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(requiere_revincular=True)
        self.client.force_login(self.paciente)
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self.client.post(
                reverse("pagos:pagar", args=[self.turno.uuid]), {"acepta_politica": "on"}
            )
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "El profesional no puede recibir pagos online")


@override_settings(
    MP_HABILITADO=True,
    MP_WEBHOOK_SECRET=SECRET_WEBHOOK,
    MP_WEBHOOK_TOLERANCIA_SEGUNDOS=300,
    SITE_URL="https://psiquito.example.com",
)
class WebhookMarketplaceTests(_NotificacionesMPMixin, TestCase):
    def setUp(self):
        self._preparar()
        parche = mock.patch("pagos.mp.obtener_pago")
        self.obtener = parche.start()
        self.addCleanup(parche.stop)
        self.cliente = self.client_class(enforce_csrf_checks=True)

    _notificar = WebhookTests._notificar

    def _otro_profesional_con_cuenta(self):
        otro = Psicologo.objects.create_user(
            username="dr_m3_otro", email="dr_m3_otro@example.com", password="ClaveSegura123!",
            dni="63000001", matricula="MN-7301",
        )
        return otro, self._vincular_cuenta(
            psicologo=otro, mp_user_id=OTRO_VENDEDOR, access_token=TOKEN_OTRO_VENDEDOR
        )

    def _estado(self):
        self.pago.refresh_from_db()
        self.turno.refresh_from_db()
        return self.pago.estado, self.turno.estado

    def test_vendedor_por_query(self):
        self.obtener.return_value = self._datos_mp()
        self.assertEqual(self._notificar().status_code, 200)
        self.obtener.assert_called_once_with("123", access_token=TOKEN_QUE_SE_NOTA)
        self.assertEqual(self._estado(), (Pago.ESTADO_APROBADO, Turno.ESTADO_CONFIRMADO))
        self.assertEqual(self.pago.mp_collector_id, VENDEDOR)

    def test_vendedor_por_el_cuerpo(self):
        self.obtener.return_value = self._datos_mp()
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": VENDEDOR})
        respuesta = self._notificar(query="?data.id=123&type=payment", cuerpo=cuerpo)
        self.assertEqual(respuesta.status_code, 200)
        self.obtener.assert_called_once_with("123", access_token=TOKEN_QUE_SE_NOTA)
        self.assertEqual(self._estado()[0], Pago.ESTADO_APROBADO)

    def test_vendedor_desconocido_o_invalido_se_ignora_con_200(self):
        for query, user_id in (
            ("?data.id=123&type=payment&vendedor=999999", "555"),
            ("?data.id=123&type=payment&vendedor=abc", None),
            ("?data.id=123&type=payment", None),
        ):
            cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": user_id})
            with self.subTest(query=query), self.assertLogs("pagos", "WARNING") as logs:
                self.assertEqual(self._notificar(query=query, cuerpo=cuerpo).status_code, 200)
            self.assertIn("sin cuenta vinculada", "\n".join(logs.output))
        self.obtener.assert_not_called()
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)

    def test_collector_distinto_se_ignora(self):
        self.obtener.return_value = self._datos_mp(collector_id=int(OTRO_VENDEDOR))
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        self.assertEqual(self._estado(), (Pago.ESTADO_PENDIENTE, Turno.ESTADO_PENDIENTE_PAGO))
        self.assertIsNone(self.pago.mp_payment_id)

    def test_sin_collector_se_ignora(self):
        datos = self._datos_mp()
        del datos["collector_id"]
        self.obtener.return_value = datos
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)

    def test_turno_de_otro_profesional_se_ignora(self):
        self._otro_profesional_con_cuenta()
        # La cuenta del otro profesional informa un pago con el uuid de ESTE turno.
        self.obtener.return_value = self._datos_mp(collector_id=int(OTRO_VENDEDOR))
        query = f"?data.id=123&type=payment&vendedor={OTRO_VENDEDOR}"
        with self.assertLogs("pagos", "ERROR") as logs:
            self.assertEqual(self._notificar(query=query).status_code, 200)
        self.obtener.assert_called_once_with("123", access_token=TOKEN_OTRO_VENDEDOR)
        self.assertIn("de otro profesional", "\n".join(logs.output))
        self.assertEqual(self._estado(), (Pago.ESTADO_PENDIENTE, Turno.ESTADO_PENDIENTE_PAGO))

    def test_cuenta_no_utilizable_es_500(self):
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(requiere_revincular=True)
        with self.assertLogs("pagos", "WARNING") as logs:
            self.assertEqual(self._notificar().status_code, 500)
        self.obtener.assert_not_called()
        self.assertNotIn(TOKEN_QUE_SE_NOTA, "\n".join(logs.output))
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)

    def test_404_con_un_vendedor_prueba_el_siguiente(self):
        self._otro_profesional_con_cuenta()
        self.obtener.side_effect = [
            mp.ErrorMPPermanente("no existe", status=404), self._datos_mp(),
        ]
        query = f"?data.id=123&type=payment&vendedor={OTRO_VENDEDOR}"
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": int(VENDEDOR)})
        self.assertEqual(self._notificar(query=query, cuerpo=cuerpo).status_code, 200)
        self.assertEqual(
            [llamada.kwargs["access_token"] for llamada in self.obtener.call_args_list],
            [TOKEN_OTRO_VENDEDOR, TOKEN_QUE_SE_NOTA],
        )
        self.assertEqual(self._estado()[0], Pago.ESTADO_APROBADO)

    def test_401_con_un_vendedor_revocado_prueba_el_siguiente(self):
        # Replay: la pista (query) apunta a una cuenta revocada delante de la real.
        _otro, cuenta_otro = self._otro_profesional_con_cuenta()
        self.obtener.side_effect = [
            mp.ErrorMPPermanente("token revocado", status=401), self._datos_mp(),
        ]
        query = f"?data.id=123&type=payment&vendedor={OTRO_VENDEDOR}"
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": int(VENDEDOR)})
        with mock.patch("pagos.mp.token_sigue_valido", return_value=False) as verificar, \
                self.assertLogs("pagos", "WARNING") as logs:
            self.assertEqual(self._notificar(query=query, cuerpo=cuerpo).status_code, 200)
        verificar.assert_called_once_with(TOKEN_OTRO_VENDEDOR)
        self.assertEqual(
            [llamada.kwargs["access_token"] for llamada in self.obtener.call_args_list],
            [TOKEN_OTRO_VENDEDOR, TOKEN_QUE_SE_NOTA],
        )
        self.assertEqual(self._estado(), (Pago.ESTADO_APROBADO, Turno.ESTADO_CONFIRMADO))
        salida = "\n".join(logs.output)
        self.assertNotIn(TOKEN_OTRO_VENDEDOR, salida)
        self.assertNotIn(TOKEN_QUE_SE_NOTA, salida)
        # MP confirmó que el token ya no vale: la cuenta revocada queda marcada.
        cuenta_otro.refresh_from_db()
        self.assertTrue(cuenta_otro.requiere_revincular)
        self.assertEqual(cuenta_otro.motivo_error, cuentas_mod.MOTIVO_DESAUTORIZADA)
        self.cuenta_mp.refresh_from_db()
        self.assertFalse(self.cuenta_mp.requiere_revincular)

    def test_403_con_token_que_sigue_valiendo_no_marca_y_prueba_el_siguiente(self):
        _otro, cuenta_otro = self._otro_profesional_con_cuenta()
        self.obtener.side_effect = [
            mp.ErrorMPPermanente("prohibido", status=403), self._datos_mp(),
        ]
        query = f"?data.id=123&type=payment&vendedor={OTRO_VENDEDOR}"
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": int(VENDEDOR)})
        with mock.patch("pagos.mp.token_sigue_valido", return_value=True), \
                self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar(query=query, cuerpo=cuerpo).status_code, 200)
        self.assertEqual(self._estado()[0], Pago.ESTADO_APROBADO)
        cuenta_otro.refresh_from_db()
        self.assertFalse(cuenta_otro.requiere_revincular)

    def test_401_con_el_unico_vendedor_es_500_y_marca_si_mp_lo_confirma(self):
        self.obtener.side_effect = mp.ErrorMPPermanente("token revocado", status=401)
        with mock.patch("pagos.mp.token_sigue_valido", return_value=False), \
                self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar().status_code, 500)
        self.obtener.assert_called_once()
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)
        self.cuenta_mp.refresh_from_db()
        self.assertTrue(self.cuenta_mp.requiere_revincular)

    def test_401_sin_verificacion_clara_no_marca(self):
        self.obtener.side_effect = mp.ErrorMPPermanente("token revocado", status=401)
        with mock.patch("pagos.mp.token_sigue_valido", return_value=None), \
                self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar().status_code, 500)
        self.cuenta_mp.refresh_from_db()
        self.assertFalse(self.cuenta_mp.requiere_revincular)

    def test_401_y_404_sin_pago_propaga_el_401(self):
        self._otro_profesional_con_cuenta()
        self.obtener.side_effect = [
            mp.ErrorMPPermanente("token revocado", status=401),
            mp.ErrorMPPermanente("no existe", status=404),
        ]
        with mock.patch("pagos.mp.token_sigue_valido", return_value=None):
            with self.assertRaises(mp.ErrorMPPermanente) as ctx:
                conciliacion.procesar_notificacion_pago("123", [OTRO_VENDEDOR, VENDEDOR])
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(self.obtener.call_count, 2)

    def test_otro_error_permanente_corta_el_bucle(self):
        self._otro_profesional_con_cuenta()
        self.obtener.side_effect = mp.ErrorMPPermanente("raro", status=422)
        with self.assertRaises(mp.ErrorMPPermanente):
            conciliacion.procesar_notificacion_pago("123", [OTRO_VENDEDOR, VENDEDOR])
        self.obtener.assert_called_once()

    def test_404_con_todos_es_200(self):
        self._otro_profesional_con_cuenta()
        self.obtener.side_effect = mp.ErrorMPPermanente("no existe", status=404)
        query = f"?data.id=123&type=payment&vendedor={OTRO_VENDEDOR}"
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": VENDEDOR})
        with self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar(query=query, cuerpo=cuerpo).status_code, 200)
        self.assertEqual(self.obtener.call_count, 2)

    def test_mismo_vendedor_en_query_y_cuerpo_se_consulta_una_vez(self):
        self.obtener.side_effect = mp.ErrorMPPermanente("no existe", status=404)
        cuerpo = json.dumps({"type": "payment", "data": {"id": "123"}, "user_id": int(VENDEDOR)})
        with self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar(cuerpo=cuerpo).status_code, 200)
        self.obtener.assert_called_once()

    def test_pago_adicional_guarda_el_collector(self):
        self.obtener.return_value = self._datos_mp(transaction_amount=1.0)
        with self.assertLogs("pagos", "ERROR"):
            self._notificar()
        adicional = Pago.objects.get(turno=self.turno, es_adicional=True)
        self.assertEqual(adicional.mp_collector_id, VENDEDOR)
        self.assertEqual(adicional.estado, Pago.ESTADO_A_DEVOLVER)

    def test_monto_distinto_de_otra_cuenta_que_la_del_principal_no_se_registra(self):
        # El principal se creó con la cuenta OTRO_VENDEDOR; el cobro llega de VENDEDOR.
        Pago.objects.filter(pk=self.pago.pk).update(mp_collector_id=OTRO_VENDEDOR)
        self.obtener.return_value = self._datos_mp(transaction_amount=1.0)
        with self.assertLogs("pagos", "ERROR") as logs:
            self.assertEqual(self._notificar().status_code, 200)
        self.assertIn("otra cuenta", "\n".join(logs.output))
        self.assertFalse(Pago.objects.filter(turno=self.turno, es_adicional=True).exists())
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)
        self.assertFalse(EventoPago.objects.exists())
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(
                self._procesar(self._datos_mp(transaction_amount=1.0)),
                conciliacion.RESULTADO_IGNORADO,
            )

    def test_monto_distinto_con_el_mismo_collector_que_el_principal_se_registra(self):
        Pago.objects.filter(pk=self.pago.pk).update(mp_collector_id=VENDEDOR)
        self.obtener.return_value = self._datos_mp(transaction_amount=1.0)
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        adicional = Pago.objects.get(turno=self.turno, es_adicional=True)
        self.assertEqual(
            (adicional.estado, adicional.mp_collector_id), (Pago.ESTADO_A_DEVOLVER, VENDEDOR)
        )

    def test_pago_con_collector_de_otra_cuenta_no_se_aplica(self):
        Pago.objects.filter(pk=self.pago.pk).update(mp_collector_id=OTRO_VENDEDOR)
        self.obtener.return_value = self._datos_mp()
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 200)
        self.assertEqual(self._estado()[0], Pago.ESTADO_PENDIENTE)

    def test_procesar_pago_mp_exige_la_cuenta(self):
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(
                self._procesar(self._datos_mp(collector_id="no-numerico")),
                conciliacion.RESULTADO_IGNORADO,
            )
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self._procesar(self._datos_mp()), conciliacion.RESULTADO_CONFIRMADO)

    # -- mp-connect ------------------------------------------------------------

    def _mp_connect(self, accion="application.deauthorized", user_id=VENDEDOR, **kwargs):
        cuerpo = json.dumps({
            "type": "mp-connect", "action": accion, "user_id": user_id,
            "data": {"id": "123"},
        })
        return self._notificar(tipo="mp-connect", cuerpo=cuerpo, **kwargs)

    def _mails_profesional(self):
        return [m for m in mail.outbox if self.psicologo.email in m.to]

    def test_desautorizacion_con_token_invalido_marca_la_cuenta(self):
        with mock.patch("pagos.mp.token_sigue_valido", return_value=False) as verificar:
            respuesta = self._mp_connect()
        self.assertEqual(respuesta.status_code, 200)
        verificar.assert_called_once_with(TOKEN_QUE_SE_NOTA)
        self.cuenta_mp.refresh_from_db()
        self.assertTrue(self.cuenta_mp.requiere_revincular)
        self.assertEqual(self.cuenta_mp.motivo_error, cuentas_mod.MOTIVO_DESAUTORIZADA)
        self.assertEqual(len(self._mails_profesional()), 1)
        # Repetida: ya está marcada, no se consulta ni se manda otro mail.
        with mock.patch("pagos.mp.token_sigue_valido") as verificar:
            self.assertEqual(self._mp_connect(request_id="req-2").status_code, 200)
        verificar.assert_not_called()
        self.assertEqual(len(self._mails_profesional()), 1)

    def test_desautorizacion_falsa_con_token_valido_no_marca(self):
        with mock.patch("pagos.mp.token_sigue_valido", return_value=True):
            self.assertEqual(self._mp_connect().status_code, 200)
        self.cuenta_mp.refresh_from_db()
        self.assertFalse(self.cuenta_mp.requiere_revincular)
        self.assertEqual(self._mails_profesional(), [])

    def test_desautorizacion_sin_respuesta_clara_es_503(self):
        with mock.patch("pagos.mp.token_sigue_valido", return_value=None):
            self.assertEqual(self._mp_connect().status_code, 503)
        self.cuenta_mp.refresh_from_db()
        self.assertFalse(self.cuenta_mp.requiere_revincular)

    def test_mp_connect_que_no_corresponde_responde_200_sin_consultar(self):
        with mock.patch("pagos.mp.token_sigue_valido") as verificar:
            self.assertEqual(self._mp_connect(accion="application.authorized").status_code, 200)
            self.assertEqual(self._mp_connect(user_id="999999").status_code, 200)
            with self.assertLogs("pagos", "WARNING"):
                self.assertEqual(self._mp_connect(user_id="no-es-id").status_code, 200)
        verificar.assert_not_called()
        self.obtener.assert_not_called()

    def test_mp_connect_exige_la_firma(self):
        with mock.patch("pagos.mp.token_sigue_valido") as verificar:
            with self.assertLogs("pagos", "WARNING"):
                self.assertEqual(self._mp_connect(secret="otro").status_code, 401)
        verificar.assert_not_called()


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class ReconciliarMarketplaceTests(_NotificacionesMPMixin, TestCase):
    def setUp(self):
        self._preparar()
        parche = mock.patch("pagos.mp.buscar_pagos", return_value=[])
        self.buscar = parche.start()
        self.addCleanup(parche.stop)

    _correr = ReconciliarPagosTests._correr

    def test_sin_cuenta_avisa_y_sigue(self):
        self.cuenta_mp.delete()
        salida, errores = self._correr()
        self.buscar.assert_not_called()
        self.assertIn("no tiene una cuenta de Mercado Pago vinculada", errores)
        self.assertIn("1 error", salida)

    def test_cuenta_no_utilizable_avisa_y_sigue(self):
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(requiere_revincular=True)
        salida, errores = self._correr()
        self.buscar.assert_not_called()
        self.assertIn("no se puede usar (requiere_revincular)", errores)
        self.assertNotIn(TOKEN_QUE_SE_NOTA, salida + errores)

    def test_con_cuenta_aplica_y_guarda_el_collector(self):
        self.buscar.return_value = [self._datos_mp()]
        self._correr()
        self.buscar.assert_called_once_with(self.turno.uuid, access_token=TOKEN_QUE_SE_NOTA)
        self.pago.refresh_from_db()
        self.assertEqual(
            (self.pago.estado, self.pago.mp_collector_id), (Pago.ESTADO_APROBADO, VENDEDOR)
        )

    def test_pago_cobrado_por_otra_cuenta_se_saltea(self):
        Pago.objects.filter(pk=self.pago.pk).update(mp_collector_id=OTRO_VENDEDOR)
        salida, errores = self._correr()
        self.buscar.assert_not_called()
        self.assertIn(f"Pago {self.pago.pk}", errores)
        self.assertIn("otra cuenta", errores)
        # Queda sin conciliar: cuenta como error en el resumen.
        self.assertIn("Revisados 0 turno(s), 1 error(es)", salida)

    def test_pago_ajeno_junto_a_uno_propio_suma_error_y_busca_igual(self):
        ajeno = Pago.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000.00"),
            moneda="ARS", mp_preference_id="pref-vieja", mp_collector_id=OTRO_VENDEDOR,
            es_adicional=True,
        )
        salida, errores = self._correr()
        self.buscar.assert_called_once()
        self.assertIn(f"Pago {ajeno.pk}", errores)
        self.assertIn("Revisados 1 turno(s), 1 error(es)", salida)

    def test_resultados_de_otra_cuenta_se_ignoran(self):
        self.buscar.return_value = [self._datos_mp(collector_id=int(OTRO_VENDEDOR))]
        with self.assertLogs("pagos", "ERROR"):
            salida, _ = self._correr()
        self.assertIn(conciliacion.RESULTADO_IGNORADO, salida)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class DevolucionMarketplaceTests(_PanelPagosMixin, TestCase):
    def setUp(self):
        self._preparar_panel()
        self.assertEqual(self.pago.mp_collector_id, VENDEDOR)
        parche = mock.patch("pagos.mp.reembolsar", return_value=dict(REEMBOLSO_OK))
        self.reembolsar = parche.start()
        self.addCleanup(parche.stop)

    def _cambiar_de_cuenta(self):
        self.cuenta_mp.delete()
        self.cuenta_mp = self._vincular_cuenta(
            mp_user_id=OTRO_VENDEDOR, access_token=TOKEN_OTRO_VENDEDOR
        )

    def test_devuelve_con_la_cuenta_que_cobro(self):
        resultado = devolver_pago(self.pago, self.psicologo)
        self.assertEqual(resultado.resultado, pagos_services.DEVOLUCION_REGISTRADA)
        self.assertEqual(self.reembolsar.call_args.kwargs["access_token"], TOKEN_QUE_SE_NOTA)

    def test_pago_sin_collector_usa_la_cuenta_actual(self):
        Pago.objects.filter(pk=self.pago.pk).update(mp_collector_id="")
        self.pago.refresh_from_db()
        devolver_pago(self.pago, self.psicologo)
        self.assertEqual(self.reembolsar.call_args.kwargs["access_token"], TOKEN_QUE_SE_NOTA)

    def _assert_no_devolvible(self):
        self.assertEqual(
            pagos_services.motivo_no_devolvible(self.pago), MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE
        )
        with self.assertRaises(DevolucionNoPermitida) as ctx:
            devolver_pago(self.pago, self.psicologo)
        self.assertEqual(str(ctx.exception), MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE)
        self.reembolsar.assert_not_called()
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)

    def test_cuenta_cambiada_no_devuelve(self):
        self._cambiar_de_cuenta()
        self._assert_no_devolvible()

    def test_cuenta_desvinculada_no_devuelve(self):
        self.cuenta_mp.delete()
        self._assert_no_devolvible()

    def test_cuenta_que_requiere_volver_a_vincular_no_devuelve(self):
        CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(requiere_revincular=True)
        self._assert_no_devolvible()

    def test_cuenta_de_otro_profesional_con_ese_user_id_no_sirve(self):
        self.cuenta_mp.delete()
        otro = Psicologo.objects.create_user(
            username="dr_m3_dev", email="dr_m3_dev@example.com", password="ClaveSegura123!",
            dni="63000002", matricula="MN-7302",
        )
        self._vincular_cuenta(psicologo=otro, mp_user_id=VENDEDOR)
        self._assert_no_devolvible()

    def test_token_no_utilizable_al_devolver(self):
        error = cuentas_mod.CuentaNoUtilizable("x", cuentas_mod.NO_UTILIZABLE_VENCIDA)
        with mock.patch("pagos.services.cuentas.token_de", side_effect=error), \
                self.assertLogs("pagos", "WARNING"):
            with self.assertRaises(DevolucionNoPermitida) as ctx:
                devolver_pago(self.pago, self.psicologo)
        self.assertEqual(str(ctx.exception), MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE)
        self.reembolsar.assert_not_called()

    def test_detalle_muestra_el_motivo_y_ofrece_marcar_devuelto(self):
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_A_DEVOLVER)
        self._cambiar_de_cuenta()
        respuesta = self.client.get(self._url_detalle())
        self.assertContains(respuesta, escape(MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE))
        self.assertNotContains(respuesta, 'action="%s"' % self._url_devolver())
        self.assertContains(respuesta, 'action="%s"' % self._url_marcar())
        respuesta = self.client.post(
            self._url_devolver(), {"confirmar": "on", "monto_devuelto_esperado": "0.00"}
        )
        self.assertIn(MENSAJE_CUENTA_QUE_COBRO_NO_DISPONIBLE, _mensajes(respuesta))
        self.reembolsar.assert_not_called()
        self.client.post(
            self._url_marcar(),
            {"detalle": "Transferencia", "confirmar": "on", "monto_devuelto_esperado": "0.00"},
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_DEVUELTO)


@override_settings(**MARKETPLACE)
class RevisionM2Tests(_CuentaMPMixin, TestCase):
    """Fixes from the M2 review (8a-8f)."""

    def setUp(self):
        self._crear_actores()
        self.url_config = reverse("pagos:configuracion_cobro")
        self.url_callback = reverse("pagos:mp_callback")

    # 8a: guardar con la cuenta desvinculada en otra pestaña.
    def test_guardar_revalida_la_cuenta_bajo_lock(self):
        self.client.force_login(self.psicologo)
        # El form la vio vinculada; al guardar ya no está.
        with mock.patch("pagos.forms.motivo_no_puede_cobrar", return_value=None):
            respuesta = self.client.post(self.url_config, {
                "modo": "sena_fija", "monto_fijo": "3000", "minutos_retencion": "20",
                "politica_cancelacion": "",
            })
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context["form"].errors["modo"], [MENSAJE_COBRO_SIN_CUENTA])
        self.assertFalse(ConfiguracionCobro.objects.exists())

    def test_guardar_bloquea_al_profesional(self):
        self._crear_cuenta()
        config = ConfiguracionCobro(
            psicologo=self.psicologo, modo="sena_fija", monto_fijo=Decimal("3000"),
        )
        with CaptureQueriesContext(connection) as consultas:
            guardar_configuracion_cobro(config)
        self.assertTrue(any("FOR UPDATE" in c["sql"] for c in consultas.captured_queries))

    # 8c: la cuenta se borra entre el error de renovación y la relectura.
    def test_token_de_con_cuenta_borrada_durante_la_renovacion(self):
        cuenta = self._crear_cuenta(vence_en_dias=2)

        def renovar(_refresh):
            CuentaMercadoPago.objects.filter(pk=cuenta.pk).delete()
            raise mp.ErrorMPTransitorio("MP no respondió")

        with mock.patch("pagos.mp.renovar_token", side_effect=renovar):
            with self.assertRaises(cuentas_mod.CuentaNoUtilizable) as ctx:
                cuentas_mod.token_de(cuenta)
        self.assertEqual(ctx.exception.codigo, cuentas_mod.NO_UTILIZABLE_DESVINCULADA)

    # 8d: ?error= solo descarta el state en curso si es el de la sesión.
    def test_error_con_otro_state_no_descarta_la_vinculacion_en_curso(self):
        self.client.force_login(self.psicologo)
        self.client.post(reverse("pagos:mp_vincular"))
        state = self.client.session[cuentas_mod.SESION_VINCULACION]["state"]
        for params in ({"error": "access_denied", "state": "otro"}, {"error": "access_denied"}):
            with self.subTest(params=params):
                self.client.get(self.url_callback, params)
                self.assertEqual(
                    self.client.session[cuentas_mod.SESION_VINCULACION]["state"], state
                )
        self.client.get(self.url_callback, {"error": "access_denied", "state": state})
        self.assertNotIn(cuentas_mod.SESION_VINCULACION, self.client.session)

    # 8e: callback sin sesión: al login sin code ni state.
    def test_callback_sin_sesion_no_lleva_code_ni_state_al_login(self):
        respuesta = self.client.get(
            self.url_callback, {"code": CODE_QUE_SE_NOTA, "state": "state-que-se-nota"}
        )
        self.assertEqual(respuesta.status_code, 302)
        destino = respuesta["Location"]
        self.assertIn(reverse("usuarios:login"), destino)
        self.assertNotIn(CODE_QUE_SE_NOTA, destino)
        self.assertNotIn("state-que-se-nota", destino)
        self.assertNotIn("code", destino)
        from urllib.parse import parse_qs, urlsplit

        self.assertEqual(parse_qs(urlsplit(destino).query), {"next": [self.url_config]})
        self.assertIn(pagos_views.MENSAJE_VINCULACION_SIN_SESION, _mensajes(respuesta))

    # 8f: template de "Cobro online".
    def test_template_id_enmascarado_y_textos(self):
        self._crear_cuenta(requiere_revincular=True)
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url_config)
        self.assertContains(
            respuesta,
            '<span class="visually-hidden">Usuario de Mercado Pago terminado en 6789</span>',
        )
        self.assertNotContains(respuesta, 'aria-label="Usuario de Mercado Pago')
        self.assertContains(respuesta, "Tocá \"Volver a vincular\"")
        with override_settings(MP_MARKETPLACE_CONFIGURADO=False):
            respuesta = self.client.get(self.url_config)
        self.assertContains(respuesta, "necesita volver a vincularse")
        self.assertNotContains(respuesta, "Tocá \"Volver a vincular\"")

    def test_checkbox_de_desvincular_sin_required(self):
        self._crear_cuenta()
        self.client.force_login(self.psicologo)
        contenido = self.client.get(self.url_config).content.decode()
        checkbox = re.search(r'<input type="checkbox" name="confirmar"[^>]*>', contenido)
        self.assertIsNotNone(checkbox)
        self.assertNotIn("required", checkbox.group(0))


# --- M5: cierre (bloqueo por pagos aprobados, recifrar tokens, NOWAIT) ---

import threading  # noqa: E402

from django.db import OperationalError  # noqa: E402
from django.test import TransactionTestCase  # noqa: E402

from .services import MENSAJE_PAGO_PREPARANDOSE, _es_lock_no_disponible  # noqa: E402


@override_settings(**MARKETPLACE)
class DesvincularConPagosAprobadosTests(_CuentaMPMixin, TestCase):
    """Approved payments of appointments not yet started block unlinking/switching."""

    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.cuenta = self._crear_cuenta(mp_user_id="123456789")
        self.url = reverse("pagos:mp_desvincular")
        self.url_config = reverse("pagos:configuracion_cobro")

    def _pago(self, estado=Pago.ESTADO_APROBADO, fecha=date(2030, 1, 7), hora=time(10, 0),
              collector="123456789", turno_estado=Turno.ESTADO_CONFIRMADO, **extra):
        turno = self._crear_turno(estado=turno_estado, fecha=fecha, hora=hora)
        return Pago.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("1000"), estado=estado,
            mp_preference_id="pref-x", mp_collector_id=collector, **extra,
        )

    def _assert_bloqueada(self):
        mensaje = cuentas.MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS
        self.assertEqual(cuentas.motivo_no_desvinculable(self.psicologo), mensaje)
        with self.assertRaises(cuentas.DesvinculacionNoPermitida) as ctx:
            cuentas.desvincular(self.psicologo, self.psicologo)
        self.assertIn(mensaje, str(ctx.exception))
        self.assertTrue(CuentaMercadoPago.objects.filter(pk=self.cuenta.pk).exists())

    def test_bloquea_con_aprobado_o_devuelto_parcial_de_turno_futuro(self):
        casos = (
            (Pago.ESTADO_APROBADO, "123456789"),
            (Pago.ESTADO_APROBADO, ""),  # anterior al marketplace
            (Pago.ESTADO_DEVUELTO_PARCIAL, "123456789"),
        )
        for estado, collector in casos:
            with self.subTest(estado=estado, collector=collector), transaction.atomic():
                self._pago(estado=estado, collector=collector, monto_devuelto=Decimal("0"))
                self._assert_bloqueada()
                transaction.set_rollback(True)

    def test_la_pantalla_muestra_el_motivo_y_no_ofrece_desvincular(self):
        self._pago()
        mensaje = cuentas.MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS
        respuesta = self.client.post(self.url, {"confirmar": "on"})
        self.assertRedirects(respuesta, self.url_config, fetch_redirect_response=False)
        self.assertTrue(any(mensaje in texto for texto in _mensajes(respuesta)))
        pagina = self.client.get(self.url_config)
        self.assertContains(pagina, 'id="desvincular-bloqueado"')
        self.assertContains(pagina, escape(mensaje))
        self.assertNotContains(pagina, f'action="{self.url}"')
        self.assertTrue(CuentaMercadoPago.objects.filter(pk=self.cuenta.pk).exists())

    def test_turno_cancelado_con_pago_aprobado_futuro_tambien_bloquea(self):
        # Puede que haya que devolverlo: solo se puede desde esta cuenta.
        self._pago(turno_estado=Turno.ESTADO_CANCELADO)
        self._assert_bloqueada()

    def test_no_bloquea_aprobado_de_turno_pasado(self):
        self._pago(fecha=date(2020, 1, 6))
        self.assertIsNone(cuentas.motivo_no_desvinculable(self.psicologo))
        self.assertTrue(cuentas.desvincular(self.psicologo, self.psicologo))

    def test_turno_de_hoy_bloquea_hasta_su_hora(self):
        self._pago(fecha=date(2030, 1, 7), hora=time(10, 0))
        mensaje = cuentas.MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS
        for hora, esperado in ((time(9, 59), mensaje), (time(10, 0), mensaje), (time(10, 1), None)):
            with self.subTest(hora=hora):
                ahora = timezone.make_aware(datetime.combine(date(2030, 1, 7), hora))
                self.assertEqual(
                    cuentas.motivo_no_desvinculable(self.psicologo, ahora=ahora), esperado
                )

    def test_devuelto_total_no_bloquea(self):
        self._pago(estado=Pago.ESTADO_DEVUELTO, monto_devuelto=Decimal("1000"))
        self.assertIsNone(cuentas.motivo_no_desvinculable(self.psicologo))

    def test_pago_cobrado_por_otra_cuenta_no_bloquea(self):
        self._pago(collector="555")
        self.assertIsNone(cuentas.motivo_no_desvinculable(self.psicologo))
        self.assertTrue(cuentas.desvincular(self.psicologo, self.psicologo))

    def test_cambio_a_otra_cuenta_tambien_bloqueado(self):
        # La cuenta actual es la 555; MP devuelve la 123456789 (_datos_token).
        CuentaMercadoPago.objects.filter(pk=self.cuenta.pk).update(mp_user_id="555")
        pago = self._pago(collector="555")
        with mock.patch("pagos.mp.intercambiar_codigo", return_value=_datos_token()):
            self.client.post(reverse("pagos:mp_vincular"))
            state = self.client.session[cuentas.SESION_VINCULACION]["state"]
            respuesta = self.client.get(
                reverse("pagos:mp_callback"), {"code": CODE_QUE_SE_NOTA, "state": state}
            )
        self.assertIn(
            cuentas.MENSAJE_CAMBIO_DE_CUENTA_BLOQUEADO.format(
                motivo=cuentas.MENSAJE_PAGOS_APROBADOS_TURNOS_FUTUROS
            ),
            _mensajes(respuesta),
        )
        self.cuenta.refresh_from_db()
        self.assertEqual(self.cuenta.mp_user_id, "555")
        self.assertEqual(self.cuenta.access_token, ACCESS_FALSO)
        # Devuelto el pago, el cambio se permite.
        Pago.objects.filter(pk=pago.pk).update(
            estado=Pago.ESTADO_DEVUELTO, monto_devuelto=Decimal("1000")
        )
        with mock.patch("pagos.mp.intercambiar_codigo", return_value=_datos_token()):
            self.client.post(reverse("pagos:mp_vincular"))
            state = self.client.session[cuentas.SESION_VINCULACION]["state"]
            self.client.get(
                reverse("pagos:mp_callback"), {"code": CODE_QUE_SE_NOTA, "state": state}
            )
        self.cuenta.refresh_from_db()
        self.assertEqual(self.cuenta.mp_user_id, "123456789")


@override_settings(MP_TOKENS_CLAVES=[CLAVE_A])
class CifradoConClavePrimariaTests(SimpleTestCase):
    def test_solo_la_primaria(self):
        con_a = cifrado.cifrar(ACCESS_FALSO)
        self.assertTrue(cifrado.cifrado_con_clave_primaria(con_a))
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B, CLAVE_A]):
            # Se descifra (con la vieja), pero no está con la primaria.
            self.assertEqual(cifrado.descifrar(con_a), ACCESS_FALSO)
            self.assertFalse(cifrado.cifrado_con_clave_primaria(con_a))
            self.assertTrue(cifrado.cifrado_con_clave_primaria(cifrado.recifrar(con_a)))
        for basura in ("basura", "", "ñ", None):
            with self.subTest(valor=basura):
                self.assertFalse(cifrado.cifrado_con_clave_primaria(basura))

    @override_settings(MP_TOKENS_CLAVES=[])
    def test_sin_clave_es_error_de_configuracion(self):
        with self.assertRaises(ImproperlyConfigured):
            cifrado.cifrado_con_clave_primaria("x")


@override_settings(**MARKETPLACE)
class RecifrarTokensComandoTests(_CuentaMPMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_A]):
            self.vieja = self._crear_cuenta(mp_user_id="111")
            self.mixta = self._crear_cuenta(psicologo=_nuevo_psicologo(11), mp_user_id="222")
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B]):
            self.nueva = self._crear_cuenta(psicologo=_nuevo_psicologo(12), mp_user_id="333")
            # Solo el access token ya está con la clave nueva.
            CuentaMercadoPago.objects.filter(pk=self.mixta.pk).update(
                access_token_cifrado=cifrado.cifrar(ACCESS_FALSO)
            )
        self.rotando = override_settings(MP_TOKENS_CLAVES=[CLAVE_B, CLAVE_A])
        self.rotando.enable()
        self.addCleanup(self.rotando.disable)

    def _correr(self, *args):
        salida, errores = StringIO(), StringIO()
        error = None
        try:
            call_command("recifrar_tokens_mp", *args, stdout=salida, stderr=errores)
        except CommandError as exc:
            error = exc
        textos = [salida.getvalue(), errores.getvalue(), str(error or "")]
        self._assert_sin_secretos(textos, extra=(CLAVE_A, CLAVE_B))
        return salida.getvalue(), errores.getvalue(), error

    def _cifrados(self):
        return list(
            CuentaMercadoPago.objects.order_by("pk").values_list(
                "access_token_cifrado", "refresh_token_cifrado"
            )
        )

    def test_dry_run_cuenta_las_pendientes_sin_cambiar_nada(self):
        antes = self._cifrados()
        salida, errores, error = self._correr("--dry-run")
        self.assertIsNone(error)
        self.assertIn(
            f"[dry-run] 2 cuenta(s) con algún token sin cifrar con la clave primaria: "
            f"{self.vieja.pk}, {self.mixta.pk}.",
            salida,
        )
        self.assertIn("Ya con la primaria: 1.", salida)
        self.assertEqual(errores, "")
        self.assertEqual(self._cifrados(), antes)

    def test_recifra_con_la_primaria_y_despues_se_puede_sacar_la_vieja(self):
        nueva_antes = CuentaMercadoPago.objects.get(pk=self.nueva.pk).access_token_cifrado
        salida, _errores, error = self._correr()
        self.assertIsNone(error)
        self.assertIn(f"Re-cifradas: 2 ({self.vieja.pk}, {self.mixta.pk}).", salida)
        self.assertIn("Ya estaban con la clave primaria: 1.", salida)
        # La que ya estaba al día no se toca.
        self.assertEqual(
            CuentaMercadoPago.objects.get(pk=self.nueva.pk).access_token_cifrado, nueva_antes
        )
        salida, _errores, error = self._correr("--dry-run")
        self.assertIn("[dry-run] 0 cuenta(s)", salida)
        with override_settings(MP_TOKENS_CLAVES=[CLAVE_B]):
            for cuenta in CuentaMercadoPago.objects.all():
                self.assertEqual(cuenta.access_token, ACCESS_FALSO)
                self.assertEqual(cuenta.refresh_token, REFRESH_FALSO)

    def test_cuenta_ilegible_se_informa_y_sigue_con_las_demas(self):
        clave_ajena = Fernet.generate_key().decode()
        with override_settings(MP_TOKENS_CLAVES=[clave_ajena]):
            ilegible = self._crear_cuenta(psicologo=_nuevo_psicologo(13), mp_user_id="444")
        with self.assertLogs("pagos", "ERROR") as logs:
            salida, errores, error = self._correr()
        self.assertIsInstance(error, CommandError)
        self.assertIn(f"Ilegibles (ninguna clave configurada las descifra): 1 ({ilegible.pk})",
                      errores)
        self.assertIn("Re-cifradas: 2", salida)
        self.assertIn(str(ilegible.pk), "\n".join(logs.output))
        self._assert_sin_secretos(logs.output, extra=(CLAVE_A, CLAVE_B, clave_ajena))
        # El dry-run también la informa y sale con error, pero no la cuenta como pendiente.
        salida, errores, error = self._correr("--dry-run")
        self.assertIsInstance(error, CommandError)
        self.assertIn("[dry-run] 0 cuenta(s)", salida)
        self.assertIn(str(ilegible.pk), errores)

    @override_settings(MP_TOKENS_CLAVES=[])
    def test_sin_clave_es_error(self):
        self.rotando.disable()
        self.addCleanup(self.rotando.enable)
        with self.assertRaises(CommandError):
            call_command("recifrar_tokens_mp", stdout=StringIO(), stderr=StringIO())


class LockNoDisponibleTests(SimpleTestCase):
    def test_reconoce_solo_el_sqlstate_del_nowait(self):
        def error(sqlstate):
            causa = Exception("x")
            causa.sqlstate = sqlstate
            exc = OperationalError("x")
            exc.__cause__ = causa
            return exc

        self.assertTrue(_es_lock_no_disponible(error("55P03")))
        self.assertFalse(_es_lock_no_disponible(error("08006")))  # conexión caída
        self.assertFalse(_es_lock_no_disponible(OperationalError("sin causa")))


@override_settings(MP_HABILITADO=True, SITE_URL="https://psiquito.example.com")
class IniciarPagoCuentaBloqueadaTests(_PagoPendienteMixin, TransactionTestCase):
    """Step 3 of ``iniciar_pago`` with the account row really locked (PostgreSQL).

    TransactionTestCase: the lock is held from another connection (thread),
    which only sees committed rows.
    """

    def setUp(self):
        self._crear_reserva_pendiente()
        self.bloqueada = threading.Event()
        self.liberar = threading.Event()
        self.hilo = None
        parche = mock.patch(
            "pagos.services.mp.crear_preferencia", side_effect=self._bloquear_la_cuenta
        )
        self.crear = parche.start()
        self.addCleanup(parche.stop)
        self.addCleanup(self._soltar)

    def _sostener_lock(self):
        from django.db import connection as conexion_del_hilo

        try:
            with transaction.atomic():
                CuentaMercadoPago.objects.select_for_update().get(pk=self.cuenta_mp.pk)
                self.bloqueada.set()
                self.liberar.wait(10)
        finally:
            conexion_del_hilo.close()

    def _bloquear_la_cuenta(self, *args, **kwargs):
        # Mientras se creaba la preferencia, empezó una renovación del token.
        self.hilo = threading.Thread(target=self._sostener_lock)
        self.hilo.start()
        self.assertTrue(self.bloqueada.wait(10))
        return ("123-abc", INIT_POINT)

    def _soltar(self):
        self.liberar.set()
        if self.hilo is not None:
            self.hilo.join(10)

    def test_cuenta_bloqueada_no_espera_ni_guarda(self):
        with self.assertRaises(PagoNoIniciable) as ctx:
            iniciar_pago(self.pago)
        self.assertEqual(str(ctx.exception), MENSAJE_PAGO_PREPARANDOSE)
        self._soltar()
        self.pago.refresh_from_db()
        self.assertEqual(
            (self.pago.mp_preference_id, self.pago.mp_init_point, self.pago.mp_collector_id),
            ("", "", ""),
        )
        self.assertFalse(EventoPago.objects.exists())
        # Liberada la cuenta, el siguiente intento guarda la preferencia.
        self.crear.side_effect = None
        self.crear.return_value = ("123-abc", INIT_POINT)
        self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.pago.refresh_from_db()
        self.assertEqual(self.pago.mp_collector_id, VENDEDOR)


# --- "Cobrar para confirmar": turnos que agenda el profesional ---

from turnos import services as turnos_services  # noqa: E402


@override_settings(
    MP_HABILITADO=True,
    SITE_URL="https://psiquito.example.com",
    MP_STATEMENT_DESCRIPTOR="PSIQUITO",
)
class CobrarParaConfirmarPagosTests(_NotificacionesMPMixin, TestCase):
    """A staff "pendiente" appointment with ``cobro_para_confirmar`` (5000 deposit)."""

    def setUp(self):
        self._crear_actores()
        self.cuenta_mp = self._vincular_cuenta()
        self.config = ConfiguracionCobro.objects.create(
            psicologo=self.psicologo, modo=ConfiguracionCobro.MODO_SENA_FIJA,
            monto_fijo=Decimal("5000"),
        )
        self.turno = self._crear_turno(cobro_para_confirmar=True)
        self.pago = turnos_services.preparar_pago_para_confirmar(self.turno)
        self.instante_mp = timezone.now()

    def _refrescar(self):
        self.turno.refresh_from_db()
        self.pago.refresh_from_db()

    def _procesar_con_mails(self, datos):
        with self.captureOnCommitCallbacks(execute=True):
            return self._procesar(datos)

    def test_campos_nuevos_por_defecto_apagados(self):
        otro = self._crear_turno(hora=time(12, 0))
        self.assertFalse(otro.cobro_para_confirmar)
        config = ConfiguracionCobro(psicologo=self.psicologo)
        self.assertFalse(config.cobrar_turnos_del_profesional)

    def test_el_pago_se_crea_al_ir_a_pagar_con_el_monto_de_la_configuracion(self):
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(self.pago.monto, Decimal("5000.00"))
        self.assertEqual(self.pago.psicologo_id, self.psicologo.pk)
        self._refrescar()
        # Sigue siendo un turno "Sin confirmar", sin retención.
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertIsNone(self.turno.retenido_hasta)
        # Otro intento reutiliza el mismo pago aunque cambie la configuración.
        self.config.monto_fijo = Decimal("8000")
        self.config.save()
        otra_vez = turnos_services.preparar_pago_para_confirmar(self.turno)
        self.assertEqual(otra_vez.pk, self.pago.pk)
        self.assertEqual(Pago.objects.count(), 1)

    def test_turno_ya_pagado_o_sin_cobro_no_prepara_pago(self):
        Pago.objects.filter(pk=self.pago.pk).update(estado=Pago.ESTADO_APROBADO)
        with self.assertRaises(turnos_services.CobroParaConfirmarNoDisponible):
            turnos_services.preparar_pago_para_confirmar(self.turno)
        sin_cobro = self._crear_turno(hora=time(12, 0))
        with self.assertRaises(turnos_services.CobroParaConfirmarNoDisponible):
            turnos_services.preparar_pago_para_confirmar(sin_cobro)

    def test_profesional_sin_cuenta_no_prepara_pago(self):
        otro = self._crear_turno(hora=time(12, 0), cobro_para_confirmar=True)
        self.cuenta_mp.delete()
        with self.assertRaises(turnos_services.CobroParaConfirmarNoDisponible) as ctx:
            turnos_services.preparar_pago_para_confirmar(otro)
        self.assertIn("no puede recibir pagos online", str(ctx.exception))

    def test_preferencia_vence_al_empezar_el_turno(self):
        datos = datos_preferencia(self.pago, self.turno, vendedor=VENDEDOR)
        inicio = timezone.make_aware(datetime.combine(self.turno.fecha, self.turno.hora))
        self.assertEqual(datos["expiration_date_to"], inicio.isoformat(timespec="milliseconds"))
        self.assertTrue(datos["expires"])
        self.assertIn(f"vendedor={VENDEDOR}", datos["notification_url"])
        clave = pagos_services.clave_idempotencia_preferencia(self.pago, VENDEDOR, self.turno)
        self.assertTrue(clave.endswith("-203001071000"))

    def test_iniciar_pago_crea_la_preferencia_con_el_token_del_profesional(self):
        with mock.patch(
            "pagos.services.mp.crear_preferencia", return_value=("123-abc", INIT_POINT)
        ) as crear:
            self.assertEqual(iniciar_pago(self.pago), INIT_POINT)
        self.assertEqual(crear.call_args.kwargs["access_token"], TOKEN_QUE_SE_NOTA)
        self._refrescar()
        self.assertEqual(self.pago.mp_collector_id, VENDEDOR)
        self.assertEqual(
            self.pago.comision,
            pagos_services.calcular_comision(
                Decimal("5000"), settings.PLAN_GRATIS_COMISION_PORCENTAJE
            ),
        )

    def test_turno_que_ya_empezo_no_se_puede_pagar(self):
        ahora = timezone.make_aware(datetime.combine(self.turno.fecha, self.turno.hora))
        self.assertEqual(
            pagos_services.motivo_no_pagable(self.turno, self.pago, ahora),
            pagos_services.MENSAJE_TURNO_YA_EMPEZO,
        )

    def test_aprobado_confirma_el_turno_y_avisa(self):
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        resultado = self._procesar_con_mails(self._datos_mp())
        self.assertEqual(resultado, conciliacion.RESULTADO_CONFIRMADO)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        asuntos = [m.subject for m in mail.outbox]
        self.assertEqual(len(asuntos), 2)
        (al_profesional,) = [m for m in mail.outbox if self.psicologo.email in m.to]
        self.assertIn("pagó su turno", al_profesional.subject)
        self.assertIn("quedó confirmado", al_profesional.subject)
        self.assertNotIn("agenda online", al_profesional.body)
        (al_paciente,) = self._mails_paciente()
        self.assertIn("quedó confirmado", al_paciente.subject)
        self.assertIn("Tu pago se acreditó", al_paciente.body)
        # Repetida: idempotente, sin otro mail.
        self.assertEqual(
            self._procesar_con_mails(self._datos_mp()), conciliacion.RESULTADO_SIN_CAMBIOS
        )
        self.assertEqual(len(mail.outbox), 2)

    def test_rechazado_sigue_sin_confirmar_y_se_puede_reintentar(self):
        self.assertEqual(
            self._procesar(self._datos_mp("rejected")), conciliacion.RESULTADO_ACTUALIZADO
        )
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_RECHAZADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertIsNone(pagos_services.motivo_no_pagable(self.turno, self.pago))
        self.assertEqual(
            turnos_services.preparar_pago_para_confirmar(self.turno).pk, self.pago.pk
        )

    def test_cancelado_en_mp_queda_reintentable(self):
        self._procesar(self._datos_mp("cancelled"))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_CANCELADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertIsNone(pagos_services.motivo_no_pagable(self.turno, self.pago))

    def test_turno_cancelado_y_pago_aprobado_queda_a_devolver(self):
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CANCELADO)
        with self.assertLogs("pagos", "WARNING"):
            resultado = self._procesar_con_mails(self._datos_mp())
        self.assertEqual(resultado, conciliacion.RESULTADO_A_DEVOLVER)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_A_DEVOLVER)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(mail.outbox, [])

    def test_reconciliar_confirma_igual_que_el_webhook(self):
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        with mock.patch("pagos.mp.buscar_pagos", return_value=[self._datos_mp()]):
            with self.captureOnCommitCallbacks(execute=True):
                call_command("reconciliar_pagos", stdout=StringIO(), stderr=StringIO())
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)

    def test_limpiar_retenciones_no_toca_estos_turnos(self):
        call_command("limpiar_retenciones", stdout=StringIO())
        self._refrescar()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(self.turno.retencion_liberada)
        self.assertEqual(self.pago.estado, Pago.ESTADO_PENDIENTE)

    def test_regresion_turno_comun_pendiente_sigue_ya_confirmado(self):
        comun = self._crear_turno(hora=time(12, 0))
        resultado, _turno = turnos_services.confirmar_turno_pagado(comun)
        self.assertEqual(resultado, turnos_services.PAGO_TURNO_YA_CONFIRMADO)
        comun.refresh_from_db()
        self.assertEqual(comun.estado, Turno.ESTADO_PENDIENTE)

    def test_reprogramar_descarta_la_preferencia_guardada(self):
        Pago.objects.filter(pk=self.pago.pk).update(
            mp_preference_id="pref-1", mp_init_point=INIT_POINT
        )
        turnos_services.guardar_turno_con_paciente(
            self.psicologo,
            {
                "fecha": date(2030, 1, 8), "hora": time(10, 0),
                "modalidad": Turno.MODALIDAD_VIRTUAL, "estado": Turno.ESTADO_PENDIENTE,
                "precio": Decimal("20000"), "cobro_para_confirmar": True,
            },
            instancia=self.turno,
        )
        self._refrescar()
        self.assertEqual((self.pago.mp_preference_id, self.pago.mp_init_point), ("", ""))
        self.assertTrue(
            self._eventos(detalle=pagos_services.DETALLE_PREFERENCIA_DESCARTADA).exists()
        )

    def _guardar_sin_cobro(self, estado=Turno.ESTADO_PENDIENTE):
        return turnos_services.guardar_turno_con_paciente(
            self.psicologo,
            {
                "fecha": self.turno.fecha, "hora": self.turno.hora,
                "modalidad": Turno.MODALIDAD_VIRTUAL, "estado": estado,
                "precio": Decimal("20000"), "cobro_para_confirmar": False,
            },
            instancia=self.turno,
        )

    def test_no_se_quita_el_cobro_con_un_link_de_pago_vivo(self):
        for estado_pago in (Pago.ESTADO_PENDIENTE, Pago.ESTADO_RECHAZADO, Pago.ESTADO_CANCELADO):
            with self.subTest(estado_pago=estado_pago):
                Pago.objects.filter(pk=self.pago.pk).update(
                    estado=estado_pago, mp_preference_id="pref-1", mp_init_point=INIT_POINT
                )
                with self.assertRaisesMessage(
                    turnos_services.CobroParaConfirmarNoDisponible, "link de pago"
                ):
                    self._guardar_sin_cobro()
                self._refrescar()
                self.assertTrue(self.turno.cobro_para_confirmar)

    def test_link_vivo_permite_cancelar_o_confirmar_a_mano(self):
        Pago.objects.filter(pk=self.pago.pk).update(mp_preference_id="pref-1")
        for estado in (Turno.ESTADO_CONFIRMADO, Turno.ESTADO_CANCELADO):
            with self.subTest(estado=estado), transaction.atomic():
                turno = self._guardar_sin_cobro(estado)
                self.assertEqual(turno.estado, estado)
                self.assertFalse(turno.cobro_para_confirmar)
                transaction.set_rollback(True)

    def test_sin_preferencia_o_turno_pasado_se_puede_quitar_el_cobro(self):
        # El pago existe pero nunca se creó la preferencia: no hay link vivo.
        turno = self._guardar_sin_cobro()
        self.assertFalse(turno.cobro_para_confirmar)
        # Con preferencia, pero el turno ya empezó (la preferencia venció).
        Turno.objects.filter(pk=self.turno.pk).update(cobro_para_confirmar=True)
        Pago.objects.filter(pk=self.pago.pk).update(mp_preference_id="pref-1")
        self.turno.refresh_from_db()
        inicio = timezone.make_aware(datetime.combine(self.turno.fecha, self.turno.hora))
        self.assertFalse(turnos_services.tiene_link_de_pago_activo(self.turno, inicio))
        self.assertTrue(
            turnos_services.tiene_link_de_pago_activo(self.turno, inicio - timedelta(minutes=1))
        )

    def test_defensa_pago_aprobado_de_un_turno_al_que_le_quitaron_el_cobro(self):
        # Llegó a pasar (p. ej. un link descartado al mover el turno): se
        # confirma igual, vuelve a "cobrar para confirmar" y se avisa.
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        Turno.objects.filter(pk=self.turno.pk).update(cobro_para_confirmar=False)
        with self.assertLogs("pagos", "WARNING"):
            resultado = self._procesar_con_mails(self._datos_mp())
        self.assertEqual(resultado, conciliacion.RESULTADO_CONFIRMADO)
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertTrue(self.turno.cobro_para_confirmar)
        (al_profesional,) = [m for m in mail.outbox if self.psicologo.email in m.to]
        self.assertIn("pagó su turno", al_profesional.subject)

    def test_pago_sobre_turno_confirmado_a_mano_avisa_al_profesional_una_vez(self):
        self.pago.mp_preference_id = "pref-1"
        self.pago.save(update_fields=["mp_preference_id"])
        # El profesional lo confirmó a mano (y quitó el cobro) con el link vivo.
        turno = self._guardar_sin_cobro(Turno.ESTADO_CONFIRMADO)
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)
        with self.assertLogs("pagos", "INFO") as logs:
            resultado = self._procesar_con_mails(self._datos_mp())
        self.assertEqual(resultado, conciliacion.RESULTADO_ACTUALIZADO)
        self.assertTrue(any("ya estaba confirmado" in linea for linea in logs.output))
        self._refrescar()
        self.assertEqual(self.pago.estado, Pago.ESTADO_APROBADO)
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)
        (aviso,) = mail.outbox
        self.assertEqual(aviso.to, [self.psicologo.email])
        self.assertRegex(aviso.subject, r"Entró un pago de \$\s5\.000 por Mercado Pago")
        self.assertIn(f"del {self.turno.fecha:%d/%m} de {self.paciente}", aviso.subject)
        self.assertIn("ya estaba confirmado", aviso.subject)
        # Reintento del webhook: sin otro mail.
        self._procesar_con_mails(self._datos_mp())
        self.assertEqual(len(mail.outbox), 1)

    def test_defensa_no_aplica_a_pagos_adicionales_ni_sin_pago(self):
        Turno.objects.filter(pk=self.turno.pk).update(cobro_para_confirmar=False)
        Pago.objects.filter(pk=self.pago.pk).update(es_adicional=True)
        resultado, turno = turnos_services.confirmar_turno_pagado(self.turno, self.pago)
        self.assertEqual(resultado, turnos_services.PAGO_TURNO_YA_CONFIRMADO)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)


@override_settings(MP_HABILITADO=True)
class BotonMercadoPagoTests(_PagoPendienteMixin, TestCase):
    def setUp(self):
        self._crear_reserva_pendiente()
        self.client.force_login(self.paciente)

    def test_pantalla_de_pago_usa_el_boton_de_mercado_pago(self):
        respuesta = self.client.get(reverse("pagos:pagar", args=[self.turno.uuid]))
        contenido = respuesta.content.decode()
        self.assertIn('<button type="submit" class="btn-mp">', contenido)
        self.assertRegex(contenido, r"Pagar \$\s5\.000 con Mercado Pago")
        self.assertIn("el turno del 07/01/2030 a las 10:00 hs", contenido)
        self.assertIn("Vas a ir al sitio seguro de Mercado Pago para pagar.", contenido)
        # El logo es decorativo y no rompe nada si falta el archivo.
        self.assertIn('alt=""', contenido)
        self.assertIn("pagos/img/mercadopago.svg", contenido)
        self.assertIn('onerror="this.hidden=true"', contenido)

    def test_mis_turnos_muestra_el_boton_como_link(self):
        respuesta = self.client.get(reverse("turnos:agenda"))
        url = reverse("pagos:pagar", args=[self.turno.uuid])
        self.assertContains(respuesta, f'<a href="{url}" class="btn-mp">')
        self.assertContains(respuesta, "con Mercado Pago")


class ConfiguracionCobrarTurnosDelProfesionalTests(_ActoresMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("pagos:configuracion_cobro")

    def test_radio_accesible_y_se_guarda(self):
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "<legend>Turnos que creás vos</legend>", html=False)
        self.assertContains(respuesta, "Por defecto, sin cobrar")
        self.assertContains(respuesta, "Por defecto, cobrar para confirmar")
        self.client.post(self.url, {
            "modo": "sin_pago", "monto_fijo": "", "porcentaje": "",
            "minutos_retencion": "30", "politica_cancelacion": "",
            "cobrar_turnos_del_profesional": "True",
        })
        self.assertTrue(
            ConfiguracionCobro.objects.get(psicologo=self.psicologo).cobrar_turnos_del_profesional
        )
        self.client.post(self.url, {
            "modo": "sin_pago", "monto_fijo": "", "porcentaje": "",
            "minutos_retencion": "30", "politica_cancelacion": "",
            "cobrar_turnos_del_profesional": "False",
        })
        self.assertFalse(
            ConfiguracionCobro.objects.get(psicologo=self.psicologo).cobrar_turnos_del_profesional
        )
