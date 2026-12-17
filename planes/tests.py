from datetime import time, timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.messages import get_messages
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from pagos.models import Pago
from pagos.services import crear_pago
from turnos import services as turnos_services
from turnos.models import Paciente, Serie, Turno
from turnos.tests import RE_LINK_VERIFICAR, _AgendaPublicaMixin

from . import services
from .models import EventoSuscripcion, Suscripcion
from .services import (
    MENSAJE_SIN_CUPO_PACIENTE,
    PLAN_GRATIS,
    PLAN_PRO,
    LimitePacientesAlcanzado,
    cambiar_estado_suscripcion,
    comision_porcentaje_de,
    max_pacientes_de,
    plan_de,
    puede_agregar_paciente,
    uso_prueba_gratis,
)

PLANES = {
    "PLAN_GRATIS_COMISION_PORCENTAJE": Decimal("3.00"),
    "PLAN_PRO_COMISION_PORCENTAJE": Decimal("0.00"),
    "PLAN_GRATIS_MAX_PACIENTES": 15,
}


class _PlanesMixin(_AgendaPublicaMixin):
    """Agenda lunes-viernes 09-11; self.paciente en la cartera (1 paciente)."""

    def setUp(self):
        self._configurar_agenda()
        self._numero = 0

    def _suscripcion(self, estado=Suscripcion.ESTADO_AUTORIZADA, psicologo=None, **extra):
        return Suscripcion.objects.create(
            psicologo=psicologo or self.psicologo,
            estado=estado,
            monto_ars=Decimal("15000.00"),
            precio_usd=Decimal("10.00"),
            cotizacion_usada=Decimal("1500.00"),
            **extra,
        )

    def _paciente_nuevo(self, en_cartera=True):
        self._numero += 1
        paciente = Paciente.objects.create(
            username=f"extra{self._numero}",
            email=f"extra{self._numero}@example.com",
            first_name="Extra",
            last_name=f"Numero{self._numero}",
            dni=f"7700{self._numero:04d}",
        )
        if en_cartera:
            self.psicologo.pacientes.add(paciente)
        return paciente

    def _llenar_cartera(self, hasta=15):
        while self.psicologo.pacientes.count() < hasta:
            self._paciente_nuevo()
        self.assertEqual(self.psicologo.pacientes.count(), hasta)

    def _datos_turno(self, **extra):
        return {
            "fecha": self.fecha,
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": Decimal("10000.00"),
            **extra,
        }

    def _datos_paciente_nuevo(self, email="nueva.cuenta@example.com"):
        return {"email": email, "nombre": "Nora", "apellido": "Nueva", "telefono": "1177778888"}


@override_settings(**PLANES)
class PlanDeTests(_PlanesMixin, TestCase):
    def test_sin_suscripcion_es_gratis(self):
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("3.00"))
        self.assertEqual(max_pacientes_de(self.psicologo), 15)

    def test_plan_segun_estado_de_la_suscripcion(self):
        suscripcion = self._suscripcion(Suscripcion.ESTADO_PENDIENTE)
        esperados = (
            (Suscripcion.ESTADO_PENDIENTE, PLAN_GRATIS),
            (Suscripcion.ESTADO_AUTORIZADA, PLAN_PRO),
            (Suscripcion.ESTADO_PAUSADA, PLAN_GRATIS),
            (Suscripcion.ESTADO_CANCELADA, PLAN_GRATIS),
        )
        for estado, plan in esperados:
            with self.subTest(estado=estado):
                Suscripcion.objects.filter(pk=suscripcion.pk).update(estado=estado)
                self.assertEqual(plan_de(self.psicologo), plan)

    def test_pro_comision_cero_y_sin_limite(self):
        self._suscripcion(con_prueba_gratis=True)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("0.00"))
        self.assertIsNone(max_pacientes_de(self.psicologo))

    def test_la_suscripcion_de_otro_no_cuenta(self):
        self._suscripcion(psicologo=self.otro_psicologo)
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertEqual(plan_de(self.otro_psicologo), PLAN_PRO)

    def test_una_sola_vigente_por_psicologo(self):
        self._suscripcion(Suscripcion.ESTADO_PENDIENTE)
        for estado in Suscripcion.ESTADOS_VIGENTES:
            with self.subTest(estado=estado):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self._suscripcion(estado)
        # Las canceladas quedan como historial.
        self._suscripcion(Suscripcion.ESTADO_CANCELADA)
        self._suscripcion(Suscripcion.ESTADO_CANCELADA)

    def test_estados_de_mercado_pago(self):
        self.assertEqual(
            Suscripcion.ESTADO_DESDE_MP,
            {
                "pending": "pendiente",
                "authorized": "autorizada",
                "paused": "pausada",
                "cancelled": "cancelada",
            },
        )

    def test_prueba_gratis_usada_solo_si_se_autorizo_alguna_vez(self):
        self.assertFalse(uso_prueba_gratis(self.psicologo))
        suscripcion = self._suscripcion(Suscripcion.ESTADO_PENDIENTE, con_prueba_gratis=True)
        # Checkout abandonado: no gasta la prueba.
        self.assertFalse(uso_prueba_gratis(self.psicologo))
        cambiar_estado_suscripcion(
            suscripcion, Suscripcion.ESTADO_AUTORIZADA, EventoSuscripcion.ORIGEN_WEBHOOK
        )
        self.assertIsNotNone(suscripcion.autorizada_en)
        self.assertTrue(uso_prueba_gratis(self.psicologo))
        cambiar_estado_suscripcion(
            suscripcion, Suscripcion.ESTADO_CANCELADA, EventoSuscripcion.ORIGEN_USUARIO
        )
        suscripcion.refresh_from_db()
        self.assertIsNotNone(suscripcion.cancelada_en)
        self.assertTrue(uso_prueba_gratis(self.psicologo))
        self.assertEqual(
            list(suscripcion.eventos.values_list("estado_anterior", "estado_nuevo", "origen")),
            [
                ("pendiente", "autorizada", "webhook"),
                ("autorizada", "cancelada", "usuario"),
            ],
        )

    def test_cambiar_estado_valida_estado_y_origen(self):
        suscripcion = self._suscripcion(Suscripcion.ESTADO_PENDIENTE)
        with self.assertRaises(ValueError):
            cambiar_estado_suscripcion(suscripcion, "authorized", EventoSuscripcion.ORIGEN_WEBHOOK)
        with self.assertRaises(ValueError):
            cambiar_estado_suscripcion(suscripcion, Suscripcion.ESTADO_AUTORIZADA, "otro")
        self.assertFalse(suscripcion.eventos.exists())

    def test_settings_validados(self):
        self.assertIsInstance(settings.PLAN_GRATIS_COMISION_PORCENTAJE, Decimal)
        self.assertIsInstance(settings.PLAN_PRO_COMISION_PORCENTAJE, Decimal)
        self.assertIsInstance(settings.PLAN_GRATIS_MAX_PACIENTES, int)


@override_settings(**PLANES)
class ComisionDelPlanTests(_PlanesMixin, TestCase):
    def _turno_pendiente_pago(self):
        return Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, fecha=self.fecha,
            hora=self._hora(), duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )

    def _hora(self):
        self._numero += 1
        return f"{8 + self._numero:02d}:00"

    def test_gratis_cobra_3_por_ciento(self):
        pago = crear_pago(self._turno_pendiente_pago(), Decimal("10000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("300.00"))

    def test_pro_cobra_0_por_ciento(self):
        self._suscripcion()
        pago = crear_pago(self._turno_pendiente_pago(), Decimal("10000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("0.00"))

    def test_pro_pausado_vuelve_a_3_por_ciento(self):
        self._suscripcion(Suscripcion.ESTADO_PAUSADA)
        pago = crear_pago(self._turno_pendiente_pago(), Decimal("999.99"), "ARS")
        self.assertEqual(pago.comision, Decimal("30.00"))  # 29.9997


@override_settings(**PLANES)
class LimitePacientesTests(_PlanesMixin, TestCase):
    # -- reglas -----------------------------------------------------------

    def test_puede_agregar_segun_la_cartera(self):
        self._llenar_cartera(14)
        self.assertTrue(puede_agregar_paciente(self.psicologo))
        self.assertTrue(puede_agregar_paciente(self.psicologo, self.paciente_ajeno))
        self._paciente_nuevo()
        self.assertFalse(puede_agregar_paciente(self.psicologo))
        self.assertFalse(puede_agregar_paciente(self.psicologo, self.paciente_ajeno))
        # Quien ya está en la cartera nunca cuenta como nuevo.
        self.assertTrue(puede_agregar_paciente(self.psicologo, self.paciente))

    def test_pro_sin_limite(self):
        self._llenar_cartera(20)
        self._suscripcion()
        self.assertTrue(puede_agregar_paciente(self.psicologo))
        turno = turnos_services.guardar_turno_con_paciente(
            self.psicologo, self._datos_turno(), datos_paciente=self._datos_paciente_nuevo()
        )
        self.assertEqual(self.psicologo.pacientes.count(), 21)
        self.assertTrue(self.psicologo.pacientes.filter(pk=turno.paciente_id).exists())

    def test_mensaje_para_el_profesional(self):
        mensaje = str(LimitePacientesAlcanzado())
        self.assertIn("plan Gratis permite hasta 15 pacientes", mensaje)
        self.assertIn("Pro", mensaje)
        self.assertIn("quitá", mensaje)
        self.assertNotIn("plan", MENSAJE_SIN_CUPO_PACIENTE.lower())

    # -- turno manual -------------------------------------------------------

    def _post_turno(self, **extra):
        self.client.force_login(self.psicologo)
        return self.client.post(
            reverse("turnos:crear_turno"),
            {
                "fecha": self.fecha.isoformat(),
                "hora": "09:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "10000.00",
                "next": reverse("turnos:calendario"),
                **extra,
            },
        )

    def test_turno_manual_paciente_nuevo_con_cartera_llena_da_error_en_el_form(self):
        self._llenar_cartera()
        response = self._post_turno(
            modo_paciente="nuevo", email="nora.nueva@example.com", nombre="Nora",
            apellido="Nueva", telefono="1177778888",
        )
        self.assertEqual(response.status_code, 200)
        errores = response.context["form"].non_field_errors()
        self.assertEqual(list(errores), [str(LimitePacientesAlcanzado())])
        self.assertContains(response, "plan Gratis permite hasta 15 pacientes")
        # Nada quedó creado: ni la cuenta ni el turno.
        self.assertFalse(Paciente.objects.filter(email="nora.nueva@example.com").exists())
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    def test_turno_manual_paciente_de_la_cartera_con_cartera_llena(self):
        self._llenar_cartera()
        response = self._post_turno(modo_paciente="existente", paciente=self.paciente.pk)
        self.assertRedirects(response, reverse("turnos:calendario"), fetch_redirect_response=False)
        self.assertEqual(Turno.objects.get(psicologo=self.psicologo).paciente, self.paciente)
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    def test_turno_manual_con_lugar_agrega(self):
        self._llenar_cartera(14)
        response = self._post_turno(
            modo_paciente="nuevo", email="nora.nueva@example.com", nombre="Nora",
            apellido="Nueva", telefono="1177778888",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    # -- serie --------------------------------------------------------------

    def _datos_serie(self, **extra):
        return self._datos_turno(
            hora=time(9),
            repetir=Serie.FRECUENCIA_SEMANAL, termina="sesiones", fecha_fin=None,
            sesiones=3, **extra,
        )

    def test_serie_paciente_nuevo_con_cartera_llena(self):
        self._llenar_cartera()
        with self.assertRaises(LimitePacientesAlcanzado):
            turnos_services.crear_serie(
                self.psicologo, self._datos_serie(),
                datos_paciente=self._datos_paciente_nuevo(),
            )
        with self.assertRaises(LimitePacientesAlcanzado):
            turnos_services.crear_serie(
                self.psicologo, self._datos_serie(), paciente=self.paciente_ajeno,
            )
        self.assertFalse(Serie.objects.exists())
        self.assertFalse(Paciente.objects.filter(email="nueva.cuenta@example.com").exists())
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    def test_serie_desde_el_form_muestra_el_error(self):
        self._llenar_cartera()
        fechas = [(self.lunes + timedelta(weeks=i)).isoformat() for i in range(3)]
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "nuevo",
                "email": "nora.nueva@example.com",
                "nombre": "Nora",
                "apellido": "Nueva",
                "telefono": "1177778888",
                "fecha": self.lunes.isoformat(),
                "hora": "09:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "10000.00",
                "repetir": "semanal",
                "termina": "sesiones",
                "sesiones": "3",
                "next": reverse("turnos:calendario"),
                "confirmar_serie": "1",
                "fechas": fechas,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            str(LimitePacientesAlcanzado()), list(response.context["form"].non_field_errors())
        )
        self.assertFalse(Serie.objects.exists())

    def test_serie_paciente_de_la_cartera_con_cartera_llena(self):
        self._llenar_cartera()
        resultado = turnos_services.crear_serie(
            self.psicologo, self._datos_serie(), paciente=self.paciente, paciente_de_cartera=True,
        )
        self.assertEqual(len(resultado.turnos), 3)

    # -- bajar de Pro a Gratis ----------------------------------------------

    def test_de_pro_a_gratis_conserva_pacientes_y_limita_altas(self):
        suscripcion = self._suscripcion()
        self._llenar_cartera(16)
        cambiar_estado_suscripcion(
            suscripcion, Suscripcion.ESTADO_CANCELADA, EventoSuscripcion.ORIGEN_WEBHOOK
        )
        # Conserva los 16.
        self.assertEqual(self.psicologo.pacientes.count(), 16)
        with self.assertRaises(LimitePacientesAlcanzado):
            turnos_services.guardar_turno_con_paciente(
                self.psicologo, self._datos_turno(), datos_paciente=self._datos_paciente_nuevo()
            )
        # Con menos de 15 puede agregar hasta llegar a 15.
        for paciente in list(self.psicologo.pacientes.exclude(pk=self.paciente.pk))[:2]:
            turnos_services.quitar_paciente(self.psicologo, paciente)
        self.assertEqual(self.psicologo.pacientes.count(), 14)
        turnos_services.guardar_turno_con_paciente(
            self.psicologo, self._datos_turno(), datos_paciente=self._datos_paciente_nuevo()
        )
        self.assertEqual(self.psicologo.pacientes.count(), 15)
        with self.assertRaises(LimitePacientesAlcanzado):
            turnos_services.guardar_turno_con_paciente(
                self.psicologo, self._datos_turno(hora="10:00"),
                datos_paciente=self._datos_paciente_nuevo("otra.mas@example.com"),
            )

    # -- reserva pública ----------------------------------------------------

    def test_reserva_publica_sin_cupo_misma_respuesta_y_mail_sin_link(self):
        self._llenar_cartera()
        response = self._pedir_reserva()
        # Misma pantalla que cualquier reserva: no revela nada en pantalla.
        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        self.assertEqual(len(mail.outbox), 1)
        cuerpo = mail.outbox[0].body
        self.assertIn("no está tomando pacientes nuevos", cuerpo)
        self.assertIsNone(RE_LINK_VERIFICAR.search(cuerpo))
        self.assertNotIn("plan", cuerpo.lower())
        retencion = Turno.objects.get(estado=Turno.ESTADO_POR_VERIFICAR)
        self.assertEqual(retencion.reserva_nombre, "")
        self.assertIsNone(retencion.paciente_id)
        self.assertFalse(Paciente.objects.filter(email="nueva.paciente@example.com").exists())

    def test_reserva_publica_paciente_fuera_de_cartera_sin_cupo(self):
        self._llenar_cartera()
        _retencion, tipo = turnos_services.reservar_turno_publico(
            self.psicologo,
            {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL},
            {"email": self.paciente_ajeno.email, "nombre": "Pedro", "apellido": "Ajeno"},
        )
        self.assertEqual(tipo, turnos_services.RETENCION_SIN_CUPO)

    def test_reserva_publica_paciente_de_la_cartera_con_cartera_llena(self):
        self._llenar_cartera()
        self.paciente.set_password("ClaveSegura123!")
        response = self._reservar(email=self.paciente.email)
        self.assertEqual(
            response.context["resultado"], turnos_services.VERIFICACION_CONFIRMADA
        )
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    def test_confirmacion_sin_cupo_no_confirma_y_libera(self):
        self._llenar_cartera(14)
        respuesta = self._pedir_reserva()
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertIsNotNone(RE_LINK_VERIFICAR.search(mail.outbox[-1].body))
        # La cartera se llena mientras el paciente no confirmó.
        self._paciente_nuevo()
        # El GET ya avisa (sin botón).
        link = RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1)
        get = self.client.get(link)
        self.assertEqual(get.context["resultado"], turnos_services.VERIFICACION_SIN_CUPO)
        self.assertNotContains(get, "Confirmar reserva</button>")
        response = self._confirmar_desde_el_mail()
        self.assertEqual(response.context["resultado"], turnos_services.VERIFICACION_SIN_CUPO)
        self.assertContains(response, MENSAJE_SIN_CUPO_PACIENTE)
        self.assertNotContains(response, "Elegir otro horario")
        # No se creó la cuenta, se liberó el horario y no se mandó ningún mail.
        self.assertFalse(Paciente.objects.filter(email="nueva.paciente@example.com").exists())
        self.assertFalse(Turno.objects.filter(estado=Turno.ESTADO_POR_VERIFICAR).exists())
        self.assertEqual(self.psicologo.pacientes.count(), 15)
        self.assertEqual(mail.outbox, [])

    def test_confirmacion_con_cupo_agrega(self):
        self._llenar_cartera(14)
        response = self._reservar()
        self.assertEqual(
            response.context["resultado"], turnos_services.VERIFICACION_CONFIRMADA_CUENTA_NUEVA
        )
        self.assertEqual(self.psicologo.pacientes.count(), 15)

    def test_reserva_con_sesion_iniciada_sin_cupo(self):
        self._llenar_cartera()
        with self.assertRaises(LimitePacientesAlcanzado) as ctx:
            turnos_services.guardar_turno_con_paciente(
                self.psicologo, self._datos_turno(), paciente=self.paciente_ajeno,
                validar_horario=True, reserva_online=True,
            )
        self.assertEqual(str(ctx.exception), MENSAJE_SIN_CUPO_PACIENTE)
        # Desde la agenda pública: mensaje para el paciente y sin turno.
        self.client.force_login(self.paciente_ajeno)
        self._elegir()
        response = self.client.post(self._url("reserva_confirmar"))
        self.assertRedirects(response, self._url("agenda_publica"))
        mensajes = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(mensajes, [MENSAJE_SIN_CUPO_PACIENTE])
        self.assertFalse(Turno.objects.filter(paciente=self.paciente_ajeno).exists())

    def test_reserva_pagada_se_confirma_aunque_supere_el_limite(self):
        self._llenar_cartera()
        turno = Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente_ajeno, fecha=self.fecha,
            hora=time(9), duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        pago = Pago.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=Pago.ESTADO_APROBADO,
        )
        resultado, turno = turnos_services.confirmar_turno_pagado(turno, pago)
        self.assertEqual(resultado, turnos_services.PAGO_TURNO_CONFIRMADO)
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)
        # El dinero ya entró: queda en la cartera aunque pase de 15.
        self.assertEqual(self.psicologo.pacientes.count(), 16)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())


@override_settings(**PLANES)
class QuitarPacienteTests(_PlanesMixin, TestCase):
    def _url_quitar(self, paciente=None):
        return reverse("turnos:quitar_paciente", args=[(paciente or self.paciente).pk])

    def test_quitar_ok_conserva_turnos_pasados_y_cuenta(self):
        pasado = self._turno(timezone.localdate() - timedelta(days=7), time(9))
        self.client.force_login(self.psicologo)
        response = self.client.post(self._url_quitar())
        self.assertRedirects(response, reverse("turnos:pacientes"))
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
        self.assertTrue(Turno.objects.filter(pk=pasado.pk).exists())
        self.assertTrue(Paciente.objects.filter(pk=self.paciente.pk).exists())
        mensajes = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(len(mensajes), 1)
        self.assertIn("Quitaste a", mensajes[0])
        # Sigue listado por sus turnos anteriores, sin el botón.
        pagina = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(pagina, "Ya no está en tu lista de pacientes")
        self.assertNotContains(pagina, self._url_quitar())

    def test_boton_en_la_pantalla_pacientes(self):
        self.client.force_login(self.psicologo)
        pagina = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(pagina, f'action="{self._url_quitar()}"')
        self.assertContains(pagina, "Quitar de mis pacientes")
        self.assertContains(pagina, "data-confirm=")

    def test_paciente_de_otro_psicologo_404(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(self._url_quitar(self.paciente_ajeno))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            self.otro_psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )
        # El otro psicólogo tampoco puede quitar a los míos.
        self.client.force_login(self.otro_psicologo)
        self.assertEqual(self.client.post(self._url_quitar()).status_code, 404)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_solo_post_y_con_login(self):
        self.assertEqual(self.client.post(self._url_quitar()).status_code, 302)
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self._url_quitar()).status_code, 405)
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.post(self._url_quitar()).status_code, 403)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_con_turno_futuro_no_se_quita(self):
        for estado in (Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO):
            with self.subTest(estado=estado):
                turno = self._turno(self.lunes, time(9), estado=estado)
                self.client.force_login(self.psicologo)
                response = self.client.post(self._url_quitar())
                self.assertRedirects(response, reverse("turnos:pacientes"))
                mensajes = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertEqual(mensajes, [turnos_services.mensaje_quitar_con_turnos(self.paciente)])
                self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
                turno.delete()

    def test_con_pendiente_de_pago_futuro_no_se_quita(self):
        Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, fecha=self.lunes,
            hora=time(9), duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
            retenido_hasta=timezone.now() + timedelta(minutes=20),
        )
        with self.assertRaises(turnos_services.PacienteConTurnosFuturos):
            turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_con_turno_futuro_cancelado_se_quita(self):
        self._turno(self.lunes, time(9), estado=Turno.ESTADO_CANCELADO)
        turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_con_serie_activa_no_se_quita(self):
        Serie.objects.create(
            psicologo=self.psicologo, paciente=self.paciente,
            frecuencia=Serie.FRECUENCIA_SEMANAL, fecha_inicio=self.lunes, hora=time(9),
            duracion_minutos=60, modalidad=Turno.MODALIDAD_PRESENCIAL,
            precio=Decimal("10000"), generada_hasta=self.lunes,
        )
        with self.assertRaises(turnos_services.PacienteConTurnosFuturos):
            turnos_services.quitar_paciente(self.psicologo, self.paciente)
        Serie.objects.update(activa=False)
        turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_quitar_libera_lugar_para_un_paciente_nuevo(self):
        self._llenar_cartera()
        self.assertFalse(services.puede_agregar_paciente(self.psicologo))
        turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self.assertTrue(services.puede_agregar_paciente(self.psicologo))
