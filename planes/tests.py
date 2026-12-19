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
        response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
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


# --- S2: cupo con reservas pagadas pendientes -------------------------------

import json  # noqa: E402
import time as time_mod  # noqa: E402
from datetime import datetime  # noqa: E402
from io import StringIO  # noqa: E402
from unittest import mock  # noqa: E402

import requests  # noqa: E402
from django.core.exceptions import ImproperlyConfigured  # noqa: E402
from django.core.management import call_command  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402
from django.test import SimpleTestCase  # noqa: E402

from pagos import firma  # noqa: E402
from pagos.mp import ErrorMPPermanente, ErrorMPTransitorio  # noqa: E402
from turnos.models import Persona  # noqa: E402
from turnos.tests import _ReservaConPagoMixin  # noqa: E402

from . import config as planes_config  # noqa: E402
from . import cotizacion as cotizacion_mod  # noqa: E402
from . import mp as planes_mp  # noqa: E402
from .models import CotizacionDolar  # noqa: E402


@override_settings(MP_HABILITADO=True, **PLANES)
class CupoConReservasPagadasTests(_PlanesMixin, _ReservaConPagoMixin, TestCase):
    """The psychologist charges online bookings (5000 deposit, linked MP account)."""

    def setUp(self):
        _ReservaConPagoMixin.setUp(self)
        self._numero = 0
        self.martes = self.lunes + timedelta(days=1)

    def _reserva_online(self, paciente, fecha=None, hora="09:00"):
        return turnos_services.guardar_turno_con_paciente(
            self.psicologo,
            {
                "fecha": fecha or self.lunes,
                "hora": hora,
                "modalidad": Turno.MODALIDAD_VIRTUAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": self.psicologo.precio_turno,
            },
            paciente=paciente,
            validar_horario=True,
            reserva_online=True,
        )

    def test_reserva_confirmar_con_cobro_y_cartera_llena_da_error_sin_pago(self):
        self._llenar_cartera()
        self.client.force_login(self.paciente_ajeno)
        self._elegir()
        response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertRedirects(response, self._url("agenda_publica"))
        mensajes = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(mensajes, [MENSAJE_SIN_CUPO_PACIENTE])
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(Pago.objects.exists())

    def test_confirmar_retencion_con_cobro_y_cartera_llena_es_sin_cupo(self):
        self._llenar_cartera(14)
        respuesta = self._pedir_reserva()
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertIsNotNone(RE_LINK_VERIFICAR.search(mail.outbox[-1].body))
        self._paciente_nuevo()
        response = self._confirmar_desde_el_mail()
        self.assertEqual(response.context["resultado"], turnos_services.VERIFICACION_SIN_CUPO)
        self.assertFalse(Pago.objects.exists())
        self.assertFalse(Paciente.objects.filter(email="nueva.paciente@example.com").exists())

    def test_confirmar_retencion_sin_cupo_por_una_reserva_pagada_pendiente(self):
        self._llenar_cartera(14)
        self._pedir_reserva()
        # Otro paciente nuevo reserva con pago: ocupa el último lugar.
        otro = self._paciente_nuevo(en_cartera=False)
        turno_otro = self._reserva_online(otro, hora="10:00")
        self.assertEqual(turno_otro.estado, Turno.ESTADO_PENDIENTE_PAGO)
        response = self._confirmar_desde_el_mail()
        self.assertEqual(response.context["resultado"], turnos_services.VERIFICACION_SIN_CUPO)
        self.assertEqual(Pago.objects.count(), 1)
        self.assertEqual(Pago.objects.get().turno_id, turno_otro.pk)

    def test_reservas_pagadas_pendientes_ocupan_el_cupo(self):
        self._llenar_cartera(13)
        a = self._paciente_nuevo(en_cartera=False)
        b = self._paciente_nuevo(en_cartera=False)
        c = self._paciente_nuevo(en_cartera=False)
        d = self._paciente_nuevo(en_cartera=False)
        turno_a = self._reserva_online(a, hora="09:00")
        turno_b = self._reserva_online(b, hora="10:00")
        self.assertEqual(Pago.objects.count(), 2)
        self.assertEqual(services.pacientes_que_cuentan(self.psicologo).count(), 15)
        self.assertEqual(self.psicologo.pacientes.count(), 13)
        # La siguiente (paciente nuevo) se rechaza, sin turno ni pago.
        with self.assertRaises(LimitePacientesAlcanzado) as ctx:
            self._reserva_online(c, fecha=self.martes)
        self.assertEqual(str(ctx.exception), MENSAJE_SIN_CUPO_PACIENTE)
        self.assertEqual(Pago.objects.count(), 2)
        # Quien ya tiene una reserva pagada pendiente no cuenta dos veces.
        turno_a2 = self._reserva_online(a, fecha=self.martes, hora="10:00")
        self.assertEqual(turno_a2.estado, Turno.ESTADO_PENDIENTE_PAGO)
        # Vencidas sin pago en curso dejan de contar...
        Turno.objects.filter(pk__in=[turno_a.pk, turno_a2.pk]).update(
            retenido_hasta=timezone.now() - timedelta(minutes=1)
        )
        # ...pero una vencida con el pago en proceso sigue contando.
        Turno.objects.filter(pk=turno_b.pk).update(
            retenido_hasta=timezone.now() - timedelta(minutes=1)
        )
        Pago.objects.filter(turno=turno_b).update(estado=Pago.ESTADO_EN_PROCESO)
        self._reserva_online(c, fecha=self.martes)
        with self.assertRaises(LimitePacientesAlcanzado):
            self._reserva_online(d, fecha=self.martes, hora="10:00")

    def test_turno_manual_tambien_respeta_las_reservas_pagadas(self):
        self._llenar_cartera(14)
        self._reserva_online(self._paciente_nuevo(en_cartera=False))
        with self.assertRaises(LimitePacientesAlcanzado):
            turnos_services.guardar_turno_con_paciente(
                self.psicologo, self._datos_turno(hora="10:00"),
                datos_paciente=self._datos_paciente_nuevo(),
            )

    def test_paciente_de_cartera_quitado_con_cobro_para_confirmar(self):
        turnos_services.quitar_paciente(self.psicologo, self.paciente)
        with self.assertRaises(turnos_services.PacienteFueraDeCartera):
            turnos_services.guardar_turno_con_paciente(
                self.psicologo,
                self._datos_turno(cobro_para_confirmar=True),
                paciente=self.paciente,
                paciente_de_cartera=True,
            )
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())

    def test_paciente_quitado_que_reserva_con_cartera_llena_cuenta_como_nuevo(self):
        turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self._llenar_cartera()
        with self.assertRaises(LimitePacientesAlcanzado):
            self._reserva_online(self.paciente)
        self.assertFalse(Pago.objects.exists())


@override_settings(**PLANES)
class CupoYQuitarExtraTests(_PlanesMixin, TestCase):
    def test_reserva_anonima_de_paciente_de_la_cartera_con_cartera_llena_manda_link(self):
        self._llenar_cartera()
        self._pedir_reserva(email=self.paciente.email)
        cuerpo = mail.outbox[-1].body
        self.assertIsNotNone(RE_LINK_VERIFICAR.search(cuerpo))
        self.assertNotIn("no está tomando pacientes nuevos", cuerpo)

    def test_quitar_con_retencion_por_verificar_vigente_bloqueado(self):
        Turno.objects.create(
            psicologo=self.psicologo, paciente=self.paciente, fecha=self.lunes,
            hora=time(9), duracion_minutos=60, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_POR_VERIFICAR, precio=Decimal("10000"),
            retenido_hasta=timezone.now() + timedelta(minutes=20),
            reserva_email=self.paciente.email,
        )
        with self.assertRaises(turnos_services.PacienteConTurnosFuturos):
            turnos_services.quitar_paciente(self.psicologo, self.paciente)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_turno_de_hoy_ya_pasado_no_bloquea(self):
        hoy = timezone.localdate()
        self._turno(hoy, time(9))
        ahora = timezone.make_aware(datetime.combine(hoy, time(10, 30)))
        self.assertFalse(
            turnos_services.tiene_turnos_futuros_o_serie(self.psicologo, self.paciente, ahora)
        )
        turnos_services.quitar_paciente(self.psicologo, self.paciente, ahora=ahora)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
        # El mismo turno, mirado antes de su hora, sí bloquea.
        self.psicologo.pacientes.add(self.paciente)
        antes = timezone.make_aware(datetime.combine(hoy, time(8, 30)))
        with self.assertRaises(turnos_services.PacienteConTurnosFuturos):
            turnos_services.quitar_paciente(self.psicologo, self.paciente, ahora=antes)

    def test_no_psicologo_403_en_quitar(self):
        persona = Persona.objects.create_user(
            username="solo_persona", email="solo.persona@example.com",
            password="ClaveSegura123!", dni="51009999",
        )
        self.client.force_login(persona)
        url = reverse("turnos:quitar_paciente", args=[self.paciente.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())

    def test_doble_post_de_quitar_muestra_ya_quitado(self):
        self._turno(timezone.localdate() - timedelta(days=7), time(9))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:quitar_paciente", args=[self.paciente.pk])
        self.client.post(url, follow=True)  # la pantalla muestra "Quitaste a ..."
        response = self.client.post(url)
        self.assertRedirects(response, reverse("turnos:pacientes"))
        mensajes = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(mensajes, [turnos_services.MENSAJE_QUITAR_PACIENTE_YA_QUITADO])

    def test_doble_post_sin_turnos_es_404(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:quitar_paciente", args=[self.paciente.pk])
        self.client.post(url)
        self.assertEqual(self.client.post(url).status_code, 404)


# --- S2: cotización del dólar ------------------------------------------------

COTIZACION = {
    "PLAN_PRO_PRECIO_USD": Decimal("10.00"),
    "PLAN_PRO_DOLAR_CASA": "oficial",
    "PLAN_DOLAR_API_URL": "https://dolarapi.example/v1/dolares/{casa}",
}


class _Respuesta:
    """Minimal ``requests.Response`` stand-in."""

    def __init__(self, status=200, cuerpo=None):
        self.status_code = status
        self._cuerpo = cuerpo

    def json(self):
        if self._cuerpo is None:
            raise ValueError("sin json")
        return self._cuerpo


def _cotizacion(valor, dias_atras=0, casa="oficial"):
    return CotizacionDolar.objects.create(
        fecha=timezone.localdate() - timedelta(days=dias_atras), casa=casa,
        valor_venta=Decimal(valor), fuente="test",
    )


@override_settings(**COTIZACION)
class CotizacionTests(TestCase):
    def setUp(self):
        parche = mock.patch("planes.cotizacion.requests.get")
        self.get = parche.start()
        self.addCleanup(parche.stop)

    def test_ok_guarda_la_del_dia_y_actualiza(self):
        self.get.return_value = _Respuesta(200, {"compra": 1400, "venta": 1450.5, "casa": "oficial"})
        cotizacion = cotizacion_mod.obtener_cotizacion_del_dia()
        self.assertEqual(cotizacion.fecha, timezone.localdate())
        self.assertEqual(cotizacion.valor_venta, Decimal("1450.50"))
        self.assertEqual(cotizacion.fuente, "dolarapi")
        self.assertEqual(self.get.call_args.args[0], "https://dolarapi.example/v1/dolares/oficial")
        self.assertLessEqual(self.get.call_args.kwargs["timeout"], 10)
        # Segunda corrida del mismo día: actualiza la misma fila.
        self.get.return_value = _Respuesta(200, {"venta": "1460"})
        cotizacion_mod.obtener_cotizacion_del_dia()
        self.assertEqual(CotizacionDolar.objects.count(), 1)
        self.assertEqual(cotizacion_mod.cotizacion_vigente().valor_venta, Decimal("1460.00"))

    def test_falla_usa_la_ultima_y_no_loguea_el_body(self):
        ayer = _cotizacion("1400", dias_atras=1)
        casos = (
            requests.ConnectionError("detalle-del-error-de-red"),
            _Respuesta(500, {"message": "CUERPO-SECRETO"}),
            _Respuesta(200, None),
        )
        for caso in casos:
            with self.subTest(caso=caso):
                if isinstance(caso, Exception):
                    self.get.side_effect = caso
                else:
                    self.get.side_effect = None
                    self.get.return_value = caso
                with self.assertLogs("planes", "WARNING") as logs:
                    self.assertEqual(cotizacion_mod.obtener_cotizacion_del_dia(), ayer)
                texto = "\n".join(logs.output)
                self.assertNotIn("CUERPO-SECRETO", texto)
                self.assertNotIn("detalle-del-error-de-red", texto)
        self.assertEqual(CotizacionDolar.objects.count(), 1)

    def test_valor_invalido_no_se_guarda(self):
        for cuerpo in (
            {"venta": "abc"}, {"venta": -5}, {"venta": 0}, {"venta": None}, {"venta": True},
            {"venta": 5_000_000}, {"venta": "NaN"}, {"compra": 1400}, ["venta", 1400],
        ):
            with self.subTest(cuerpo=cuerpo):
                self.get.return_value = _Respuesta(200, cuerpo)
                with self.assertLogs("planes", "WARNING"):
                    self.assertIsNone(cotizacion_mod.obtener_cotizacion_del_dia())
        self.assertFalse(CotizacionDolar.objects.exists())

    def test_salto_demasiado_grande_se_rechaza(self):
        ayer = _cotizacion("1450", dias_atras=1)
        self.get.return_value = _Respuesta(200, {"venta": 14500})  # coma corrida
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(cotizacion_mod.obtener_cotizacion_del_dia(), ayer)
        self.get.return_value = _Respuesta(200, {"venta": 3000})  # devaluación grande: pasa
        self.assertEqual(cotizacion_mod.obtener_cotizacion_del_dia().valor_venta, Decimal("3000"))

    def test_vigente_es_la_ultima_de_la_casa(self):
        self.assertIsNone(cotizacion_mod.cotizacion_vigente())
        _cotizacion("1400", dias_atras=3)
        ultima = _cotizacion("1420", dias_atras=1)
        _cotizacion("1900", casa="blue")
        self.assertEqual(cotizacion_mod.cotizacion_vigente(), ultima)

    def test_precio_redondeado_hacia_arriba_a_pesos(self):
        casos = (
            (Decimal("1500"), Decimal("15000")),
            (Decimal("1234.56"), Decimal("12346")),
            (Decimal("1234.50"), Decimal("12345")),
            (Decimal("1234.501"), Decimal("12346")),
        )
        for venta, esperado in casos:
            with self.subTest(venta=venta):
                self.assertEqual(cotizacion_mod.precio_pro_ars(venta), esperado)
        self.assertEqual(
            cotizacion_mod.precio_pro_ars(Decimal("1000.01"), precio_usd=Decimal("9.99")),
            Decimal("9991"),
        )
        self.assertEqual(cotizacion_mod.precio_pro_ars(_cotizacion("1500")), Decimal("15000"))

    def test_comando_ok_y_con_error(self):
        self.get.return_value = _Respuesta(200, {"venta": 1500})
        salida = StringIO()
        call_command("actualizar_cotizacion_dolar", stdout=salida)
        self.assertIn("15000", salida.getvalue())
        CotizacionDolar.objects.update(fecha=timezone.localdate() - timedelta(days=1))
        self.get.return_value = _Respuesta(503, None)
        with self.assertLogs("planes", "WARNING"), self.assertRaises(CommandError):
            call_command("actualizar_cotizacion_dolar", stdout=StringIO())
        CotizacionDolar.objects.all().delete()
        with self.assertLogs("planes", "WARNING"), self.assertRaises(CommandError):
            call_command("actualizar_cotizacion_dolar", stdout=StringIO())


class ConfigPlanesTests(SimpleTestCase):
    def test_precio_usd(self):
        self.assertEqual(planes_config.validar_precio_usd("X", ""), Decimal("10.00"))
        self.assertEqual(planes_config.validar_precio_usd("X", "9.99"), Decimal("9.99"))
        for valor in ("0", "-1", "abc", "1.234", "inf", "5000"):
            with self.subTest(valor=valor), self.assertRaises(ImproperlyConfigured) as ctx:
                planes_config.validar_precio_usd("PLAN_PRO_PRECIO_USD", valor)
            self.assertIn("PLAN_PRO_PRECIO_USD", str(ctx.exception))

    def test_casa_y_url(self):
        self.assertEqual(planes_config.validar_casa_dolar("X", " Blue "), "blue")
        self.assertEqual(planes_config.validar_casa_dolar("X", ""), "oficial")
        with self.assertRaises(ImproperlyConfigured):
            planes_config.validar_casa_dolar("X", "../oficial")
        url = "https://dolarapi.com/v1/dolares/{casa}"
        self.assertEqual(planes_config.validar_url_cotizacion("X", "", url), url)
        for valor in ("http://dolarapi.com/{casa}", "https://dolarapi.com/oficial",
                      "https://dolarapi.com/{casa}/{otra}"):
            with self.subTest(valor=valor), self.assertRaises(ImproperlyConfigured):
                planes_config.validar_url_cotizacion("X", valor, url)

    def test_token_opcional(self):
        self.assertEqual(planes_config.validar_token_opcional("X", ""), "")
        self.assertEqual(planes_config.validar_token_opcional("X", " APP_USR-1 "), "APP_USR-1")
        with self.assertRaises(ImproperlyConfigured) as ctx:
            planes_config.validar_token_opcional("X", "APP USR")
        self.assertNotIn("APP USR", str(ctx.exception))

    def test_settings_validados(self):
        self.assertIsInstance(settings.PLAN_PRO_PRECIO_USD, Decimal)
        self.assertIsInstance(settings.PLAN_PRO_DOLAR_CASA, str)
        self.assertIn("{casa}", settings.PLAN_DOLAR_API_URL)


# --- S2: cliente de Mercado Pago de las suscripciones -----------------------

TOKEN_PSIQUITO = "APP_USR-1111111111111111-111111-tokendepsiquito000000000-111111111"
TOKEN_CC = "APP_USR-2222222222222222-222222-tokenclientcredentials00-222222222"
PRE_ID = "2c938084726fca480172750000000000"
MP_PLANES = {
    "MP_HABILITADO": True,
    "MP_PSIQUITO_ACCESS_TOKEN": TOKEN_PSIQUITO,
    "SITE_URL": "https://psiquito.example.com",
}


def _cuerpo_preapproval(**extra):
    return {
        "id": PRE_ID, "status": "authorized", "external_reference": "suscripcion-1",
        "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=x",
        "payer_email": "no-se-devuelve@example.com",
        "auto_recurring": {"transaction_amount": 15000, "currency_id": "ARS"},
        "next_payment_date": "2027-01-17T10:00:00.000-03:00",
        "last_modified": "2026-12-17T10:00:00.000-03:00",
        **extra,
    }


@override_settings(**MP_PLANES)
class MPPlanesTests(SimpleTestCase):
    def setUp(self):
        planes_mp.olvidar_token()
        self.addCleanup(planes_mp.olvidar_token)
        parche = mock.patch("planes.mp.requests.request")
        self.request = parche.start()
        self.addCleanup(parche.stop)

    def test_usa_el_token_de_psiquito_y_reduce_la_respuesta(self):
        self.request.return_value = _Respuesta(200, _cuerpo_preapproval())
        datos = planes_mp.obtener_preapproval(PRE_ID)
        metodo, url = self.request.call_args.args
        self.assertEqual((metodo, url), ("GET", f"https://api.mercadopago.com/preapproval/{PRE_ID}"))
        self.assertEqual(
            self.request.call_args.kwargs["headers"]["Authorization"], f"Bearer {TOKEN_PSIQUITO}"
        )
        self.assertLessEqual(self.request.call_args.kwargs["timeout"], 10)
        self.assertEqual(datos["status"], "authorized")
        self.assertEqual(datos["transaction_amount"], 15000)
        self.assertNotIn("payer_email", datos)

    def test_crear_modificar_cancelar(self):
        self.request.return_value = _Respuesta(201, _cuerpo_preapproval(status="pending"))
        creada = planes_mp.crear_preapproval({"reason": "x"}, clave_idempotencia="clave-1")
        self.assertEqual(creada["id"], PRE_ID)
        self.assertEqual(self.request.call_args.args[0], "POST")
        self.assertEqual(self.request.call_args.kwargs["headers"]["X-Idempotency-Key"], "clave-1")
        self.request.return_value = _Respuesta(200, _cuerpo_preapproval())
        planes_mp.modificar_monto(PRE_ID, Decimal("16000"))
        self.assertEqual(self.request.call_args.args[0], "PUT")
        self.assertEqual(
            self.request.call_args.kwargs["json"],
            {"auto_recurring": {"transaction_amount": 16000.0, "currency_id": "ARS"}},
        )
        planes_mp.cancelar_preapproval(PRE_ID)
        self.assertEqual(self.request.call_args.kwargs["json"], {"status": "cancelled"})

    def test_crear_sin_init_point_es_transitorio(self):
        self.request.return_value = _Respuesta(201, _cuerpo_preapproval(init_point=None))
        with self.assertRaises(ErrorMPTransitorio):
            planes_mp.crear_preapproval({}, clave_idempotencia="c")

    def test_authorized_payment_reducido(self):
        self.request.return_value = _Respuesta(200, {
            "id": 7001, "preapproval_id": PRE_ID, "status": "recycling",
            "payment": {"id": 9, "status": "rejected", "status_detail": "cc_rejected_other_reason",
                        "card": {"last_four_digits": "1234"}},
        })
        datos = planes_mp.obtener_authorized_payment("7001")
        self.assertEqual(self.request.call_args.args[1],
                         "https://api.mercadopago.com/authorized_payments/7001")
        self.assertEqual(datos["payment"], {
            "id": 9, "status": "rejected", "status_detail": "cc_rejected_other_reason",
        })
        self.assertNotIn("1234", json.dumps(datos))

    def test_errores_traducidos_y_sin_token_en_logs(self):
        casos = (
            (_Respuesta(500, {"message": f"fallo {TOKEN_PSIQUITO}"}), ErrorMPTransitorio),
            (_Respuesta(429, None), ErrorMPTransitorio),
            (_Respuesta(404, {"message": "not found"}), ErrorMPPermanente),
            (requests.Timeout("lento"), ErrorMPTransitorio),
        )
        for respuesta, clase in casos:
            with self.subTest(respuesta=respuesta):
                if isinstance(respuesta, Exception):
                    self.request.side_effect = respuesta
                else:
                    self.request.side_effect = None
                    self.request.return_value = respuesta
                with self.assertLogs("planes", "WARNING") as logs, self.assertRaises(clase) as ctx:
                    planes_mp.obtener_preapproval(PRE_ID)
                self.assertNotIn(TOKEN_PSIQUITO, "\n".join(logs.output) + str(ctx.exception))
                self.assertIsNone(ctx.exception.__cause__)

    def test_otro_id_es_permanente(self):
        self.request.return_value = _Respuesta(200, _cuerpo_preapproval(id="otro"))
        with self.assertLogs("planes", "ERROR"), self.assertRaises(ErrorMPPermanente):
            planes_mp.obtener_preapproval(PRE_ID)

    @override_settings(MP_HABILITADO=False)
    def test_deshabilitado_no_llama(self):
        with self.assertRaises(ErrorMPPermanente):
            planes_mp.obtener_preapproval(PRE_ID)
        self.request.assert_not_called()

    @override_settings(
        MP_PSIQUITO_ACCESS_TOKEN="", MP_CLIENT_ID="123456", MP_CLIENT_SECRET="secreto-de-cliente"
    )
    def test_token_por_client_credentials_cacheado(self):
        llamadas = {"oauth": 0, "api": []}

        def responder(metodo, url, **kwargs):
            if url == planes_mp.URL_OAUTH:
                llamadas["oauth"] += 1
                self.assertEqual(kwargs["json"]["grant_type"], "client_credentials")
                self.assertNotIn("headers", kwargs)
                return _Respuesta(200, {"access_token": TOKEN_CC, "expires_in": 21600})
            llamadas["api"].append(kwargs["headers"]["Authorization"])
            return _Respuesta(200, _cuerpo_preapproval())

        self.request.side_effect = responder
        planes_mp.obtener_preapproval(PRE_ID)
        planes_mp.obtener_preapproval(PRE_ID)
        self.assertEqual(llamadas["oauth"], 1)
        self.assertEqual(llamadas["api"], [f"Bearer {TOKEN_CC}"] * 2)
        # Cerca del vencimiento se pide otro.
        ahora = time_mod.monotonic()
        with mock.patch("planes.mp.time.monotonic", return_value=ahora + 21600):
            planes_mp.obtener_preapproval(PRE_ID)
        self.assertEqual(llamadas["oauth"], 2)

    @override_settings(
        MP_PSIQUITO_ACCESS_TOKEN="", MP_CLIENT_ID="123456", MP_CLIENT_SECRET="secreto-de-cliente"
    )
    def test_401_con_token_cacheado_pide_otro_una_vez(self):
        respuestas = iter([
            _Respuesta(200, {"access_token": TOKEN_CC, "expires_in": 21600}),
            _Respuesta(401, {"message": "invalid token"}),
            _Respuesta(200, {"access_token": TOKEN_CC, "expires_in": 21600}),
            _Respuesta(200, _cuerpo_preapproval()),
        ])
        self.request.side_effect = lambda *a, **k: next(respuestas)
        self.assertEqual(planes_mp.obtener_preapproval(PRE_ID)["id"], PRE_ID)
        self.assertEqual(self.request.call_count, 4)

    @override_settings(MP_PSIQUITO_ACCESS_TOKEN="", MP_CLIENT_ID="", MP_CLIENT_SECRET="")
    def test_sin_credenciales_es_permanente(self):
        with self.assertRaises(ErrorMPPermanente):
            planes_mp.obtener_preapproval(PRE_ID)
        self.request.assert_not_called()


# --- S2: servicios de la suscripción -----------------------------------------


def _fecha_iso(fecha):
    return fecha.isoformat(timespec="milliseconds")


class _SuscripcionMixin(_PlanesMixin):
    def setUp(self):
        ajuste = override_settings(**PLANES, **COTIZACION, **MP_PLANES)
        ajuste.enable()
        self.addCleanup(ajuste.disable)
        super().setUp()
        self.ahora = timezone.now().replace(microsecond=0)
        self.mocks = {}
        for nombre in (
            "crear_preapproval", "obtener_preapproval", "modificar_monto",
            "cancelar_preapproval", "obtener_authorized_payment",
        ):
            parche = mock.patch(f"planes.mp.{nombre}")
            self.mocks[nombre] = parche.start()
            self.addCleanup(parche.stop)
        self.mocks["crear_preapproval"].return_value = {
            "id": PRE_ID, "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1", "status": "pending",
            "last_modified": _fecha_iso(self.ahora),
        }

    def _datos_mp(self, status="authorized", segundos=0, suscripcion=None, **extra):
        datos = {
            "id": PRE_ID, "status": status,
            "external_reference": f"suscripcion-{suscripcion.pk}" if suscripcion else "",
            "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1",
            "next_payment_date": _fecha_iso(self.ahora + timedelta(days=30)),
            "last_modified": _fecha_iso(self.ahora + timedelta(seconds=segundos)),
            "date_created": _fecha_iso(self.ahora),
            "transaction_amount": 15000.0, "currency_id": "ARS",
        }
        datos.update(extra)
        return datos

    def _sincronizar(self, datos):
        self.mocks["obtener_preapproval"].return_value = datos
        with self.captureOnCommitCallbacks(execute=True):
            return services.sincronizar_suscripcion(PRE_ID)


class IniciarSuscripcionTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        # Antes de reutilizar o reemplazar una pendiente se relee de MP.
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")

    def test_sin_cotizacion_no_se_puede(self):
        with self.assertLogs("planes", "ERROR"), \
                self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_SIN_COTIZACION)
        self.mocks["crear_preapproval"].assert_not_called()
        self.assertFalse(Suscripcion.objects.exists())

    def test_primera_vez_con_prueba_gratis(self):
        _cotizacion("1234.56")
        suscripcion = services.iniciar_suscripcion(self.psicologo)
        datos, = self.mocks["crear_preapproval"].call_args.args
        self.assertEqual(datos["status"], "pending")
        self.assertEqual(datos["reason"], "Psíquito Pro")
        self.assertEqual(datos["payer_email"], self.psicologo.email)
        self.assertEqual(datos["external_reference"], f"suscripcion-{suscripcion.pk}")
        self.assertTrue(datos["back_url"].startswith("https://psiquito.example.com/"))
        self.assertEqual(datos["auto_recurring"], {
            "frequency": 1, "frequency_type": "months", "transaction_amount": 12346.0,
            "currency_id": "ARS", "free_trial": {"frequency": 1, "frequency_type": "months"},
        })
        self.assertIn(
            str(suscripcion.pk),
            self.mocks["crear_preapproval"].call_args.kwargs["clave_idempotencia"],
        )
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_PENDIENTE)
        self.assertEqual(suscripcion.mp_preapproval_id, PRE_ID)
        self.assertEqual(suscripcion.mp_init_point, "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1")
        self.assertTrue(suscripcion.con_prueba_gratis)
        self.assertEqual(suscripcion.monto_ars, Decimal("12346"))
        self.assertEqual(suscripcion.cotizacion_usada, Decimal("1234.56"))
        self.assertEqual(suscripcion.precio_usd, Decimal("10.00"))
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)

    def test_sin_prueba_si_ya_la_uso(self):
        _cotizacion("1500")
        self._suscripcion(
            Suscripcion.ESTADO_CANCELADA, autorizada_en=timezone.now() - timedelta(days=90),
        )
        suscripcion = services.iniciar_suscripcion(self.psicologo)
        datos, = self.mocks["crear_preapproval"].call_args.args
        self.assertNotIn("free_trial", datos["auto_recurring"])
        self.assertFalse(suscripcion.con_prueba_gratis)

    def test_reutiliza_la_pendiente_reciente(self):
        _cotizacion("1500")
        primera = services.iniciar_suscripcion(self.psicologo)
        segunda = services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(primera.pk, segunda.pk)
        self.assertEqual(self.mocks["crear_preapproval"].call_count, 1)
        self.mocks["cancelar_preapproval"].assert_not_called()

    def test_pendiente_vieja_o_con_otro_monto_se_cancela_y_se_crea_otra(self):
        cotizacion = _cotizacion("1500")
        casos = (
            ("vieja", lambda s: Suscripcion.objects.filter(pk=s.pk).update(
                creada_en=timezone.now() - timedelta(hours=25)
            )),
            ("otro monto", lambda s: CotizacionDolar.objects.filter(pk=cotizacion.pk).update(
                valor_venta=Decimal("1600")
            )),
        )
        for numero, (nombre, preparar) in enumerate(casos):
            with self.subTest(caso=nombre):
                self.mocks["crear_preapproval"].return_value = {
                    "id": f"pre-vieja-{numero}", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=v",
                }
                vieja = services.iniciar_suscripcion(self.psicologo)
                preparar(vieja)
                self.mocks["crear_preapproval"].return_value = {
                    "id": f"pre-nueva-{numero}", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=n",
                }
                nueva = services.iniciar_suscripcion(self.psicologo)
                self.assertNotEqual(vieja.pk, nueva.pk)
                # Una pendiente reemplazada se cancela solo acá (S4).
                self.mocks["cancelar_preapproval"].assert_not_called()
                vieja.refresh_from_db()
                self.assertEqual(vieja.estado, Suscripcion.ESTADO_CANCELADA)
                self.assertTrue(vieja.eventos.filter(detalle__icontains="reemplazada").exists())
                nueva.refresh_from_db()
                self.assertEqual(nueva.estado, Suscripcion.ESTADO_PENDIENTE)
                self.assertEqual(nueva.mp_preapproval_id, f"pre-nueva-{numero}")
                # Deja todo listo para el siguiente caso.
                Suscripcion.objects.filter(pk=nueva.pk).update(estado=Suscripcion.ESTADO_CANCELADA)

    def test_si_no_se_puede_cancelar_la_vieja_no_crea_otra(self):
        # Solo las pausadas se cancelan en MP al reemplazarlas.
        _cotizacion("1500")
        vieja = self._suscripcion(
            Suscripcion.ESTADO_PAUSADA, mp_preapproval_id=PRE_ID, autorizada_en=self.ahora,
        )
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("paused")
        self.mocks["cancelar_preapproval"].side_effect = ErrorMPTransitorio("x")
        with self.assertRaises(services.SuscripcionNoIniciable):
            services.iniciar_suscripcion(self.psicologo)
        vieja.refresh_from_db()
        self.assertEqual(vieja.estado, Suscripcion.ESTADO_PAUSADA)
        self.assertEqual(Suscripcion.objects.count(), 1)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_ya_pro(self):
        _cotizacion("1500")
        self._suscripcion()
        with self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_YA_ES_PRO)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_mp_falla_no_deja_suscripcion(self):
        _cotizacion("1500")
        for error, mensaje in (
            (ErrorMPTransitorio("x"), services.MENSAJE_MP_NO_RESPONDE),
            (ErrorMPPermanente("x", status=400), services.MENSAJE_MP_ERROR),
        ):
            with self.subTest(error=type(error).__name__):
                self.mocks["crear_preapproval"].side_effect = error
                with self.assertRaises(services.SuscripcionNoIniciable) as ctx:
                    if isinstance(error, ErrorMPPermanente):
                        with self.assertLogs("planes", "ERROR"):
                            services.iniciar_suscripcion(self.psicologo)
                    else:
                        services.iniciar_suscripcion(self.psicologo)
                self.assertEqual(str(ctx.exception), mensaje)
                self.assertFalse(Suscripcion.objects.exists())
                self.assertFalse(EventoSuscripcion.objects.exists())

    @override_settings(MP_HABILITADO=False)
    def test_deshabilitado(self):
        _cotizacion("1500")
        with self.assertRaises(services.SuscripcionNoIniciable):
            services.iniciar_suscripcion(self.psicologo)
        self.mocks["crear_preapproval"].assert_not_called()


class SincronizarSuscripcionTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.suscripcion = self._suscripcion(
            Suscripcion.ESTADO_PENDIENTE, mp_preapproval_id=PRE_ID, con_prueba_gratis=True,
        )

    def test_authorized_activa_pro_y_manda_mail(self):
        resultado = self._sincronizar(self._datos_mp(transaction_amount=15500))
        self.assertEqual(resultado, services.RESULTADO_ACTUALIZADA)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)
        self.assertIsNotNone(self.suscripcion.autorizada_en)
        self.assertEqual(self.suscripcion.proximo_cobro, self.ahora + timedelta(days=30))
        self.assertEqual(self.suscripcion.monto_ars, Decimal("15500.00"))
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.psicologo.email])
        self.assertIn("plan Pro", mail.outbox[0].subject)
        self.assertIn("prueba", mail.outbox[0].body)
        self.assertTrue(
            self.suscripcion.eventos.filter(
                estado_anterior="pendiente", estado_nuevo="autorizada", origen="webhook"
            ).exists()
        )
        # La misma notificación otra vez: sin cambios y sin otro mail.
        self.assertEqual(self._sincronizar(self._datos_mp()), services.RESULTADO_SIN_CAMBIOS)
        self.assertEqual(len(mail.outbox), 1)

    def test_paused_y_cancelled_vuelven_a_gratis_sin_quitar_pacientes(self):
        self._llenar_cartera(20)
        for status, estado in (("paused", "pausada"), ("cancelled", "cancelada")):
            with self.subTest(status=status):
                Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
                    estado=Suscripcion.ESTADO_AUTORIZADA, mp_fecha_ultima_actualizacion=None,
                )
                mail.outbox.clear()
                self._sincronizar(self._datos_mp(status))
                self.suscripcion.refresh_from_db()
                self.assertEqual(self.suscripcion.estado, estado)
                self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
                self.assertEqual(self.psicologo.pacientes.count(), 20)
                self.assertEqual(len(mail.outbox), 1)
                self.assertIn("plan Gratis", mail.outbox[0].subject)
                self.assertIn("conservás todos tus pacientes", mail.outbox[0].body)

    def test_notificacion_vieja_ignorada(self):
        self._sincronizar(self._datos_mp("authorized", segundos=60))
        resultado = self._sincronizar(self._datos_mp("paused", segundos=0))
        self.assertEqual(resultado, services.RESULTADO_VIEJA)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_por_external_reference_si_no_tenia_id(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(mp_preapproval_id=None)
        self._sincronizar(self._datos_mp(suscripcion=self.suscripcion))
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.mp_preapproval_id, PRE_ID)
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_desconocida_o_404_se_ignora(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(mp_preapproval_id="otra")
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(self._sincronizar(self._datos_mp()), services.RESULTADO_DESCONOCIDA)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(
                services.sincronizar_suscripcion(PRE_ID), services.RESULTADO_DESCONOCIDA
            )

    def test_estado_desconocido_no_cambia_el_nuestro(self):
        with self.assertLogs("planes", "WARNING"):
            self._sincronizar(self._datos_mp("raro"))
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_PENDIENTE)

    def test_cancelada_no_revive(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
            estado=Suscripcion.ESTADO_CANCELADA
        )
        with self.assertLogs("planes", "ERROR"):
            self._sincronizar(self._datos_mp("authorized"))
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_CANCELADA)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)

    def test_cancelar_suscripcion(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
            estado=Suscripcion.ESTADO_AUTORIZADA
        )
        # GET antes del PUT (sigue autorizada) y después (ya cancelada).
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            services.cancelar_suscripcion(self.psicologo)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_CANCELADA)
        self.assertTrue(self.suscripcion.eventos.filter(origen="usuario").exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)

    def test_cancelar_sin_suscripcion_o_con_error_de_mp(self):
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")
        self.mocks["cancelar_preapproval"].side_effect = ErrorMPTransitorio("x")
        with self.assertRaises(services.SuscripcionNoCancelable):
            services.cancelar_suscripcion(self.psicologo)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_PENDIENTE)
        with self.assertRaises(services.SuscripcionNoCancelable):
            services.cancelar_suscripcion(self.otro_psicologo)


class RegistrarCobroTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID)

    def _cobro(self, status_pago="rejected", detalle="cc_rejected_insufficient_amount",
               segundos=0, cobro_id=7001):
        return {
            "id": cobro_id, "preapproval_id": PRE_ID,
            "status": "recycling" if status_pago == "rejected" else "processed",
            "last_modified": _fecha_iso(self.ahora + timedelta(seconds=segundos)),
            "date_created": _fecha_iso(self.ahora),
            "transaction_amount": 15000,
            "payment": {"id": 99, "status": status_pago, "status_detail": detalle},
        }

    def _registrar(self, datos, cobro_id="7001"):
        self.mocks["obtener_authorized_payment"].return_value = datos
        with self.captureOnCommitCallbacks(execute=True):
            return services.registrar_cobro(cobro_id)

    def test_rechazado_avisa_una_vez_y_sigue_pro(self):
        self.assertEqual(self._registrar(self._cobro()), services.RESULTADO_ACTUALIZADA)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_RECHAZADO)
        self.assertEqual(self.suscripcion.detalle, "cc_rejected_insufficient_amount")
        self.assertEqual(self.suscripcion.ultimo_cobro_en, self.ahora)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertTrue(self.suscripcion.eventos.filter(detalle__icontains="rechazado").exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("No pudimos cobrar", mail.outbox[0].subject)
        self.assertIn("medio de pago", mail.outbox[0].body)
        # Notificación repetida: sin otro mail.
        self.assertEqual(self._registrar(self._cobro()), services.RESULTADO_SIN_CAMBIOS)
        self.assertEqual(len(mail.outbox), 1)

    def test_aprobado_no_manda_mail(self):
        self._registrar(self._cobro("approved", "accredited", segundos=10))
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_APROBADO)
        self.assertEqual(mail.outbox, [])

    def test_viejo_ignorado(self):
        self._registrar(self._cobro("approved", "accredited", segundos=60))
        self.assertEqual(self._registrar(self._cobro(segundos=0)), services.RESULTADO_VIEJA)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_APROBADO)
        self.assertEqual(mail.outbox, [])

    def test_de_otra_suscripcion_o_desconocido(self):
        datos = self._cobro()
        datos["preapproval_id"] = "otro"
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(self._registrar(datos), services.RESULTADO_DESCONOCIDA)
        self.mocks["obtener_authorized_payment"].side_effect = ErrorMPPermanente("x", status=404)
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(services.registrar_cobro("7001"), services.RESULTADO_DESCONOCIDA)
        self.assertEqual(mail.outbox, [])


class AjustarMontosTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        # MP responde lo mismo que hay en la base (estado, próximo cobro, monto).
        self.mocks["obtener_preapproval"].side_effect = self._preapproval_de_la_base

    def _preapproval_de_la_base(self, preapproval_id):
        suscripcion = Suscripcion.objects.get(mp_preapproval_id=preapproval_id)
        estado_mp = {v: k for k, v in Suscripcion.ESTADO_DESDE_MP.items()}[suscripcion.estado]
        return self._datos_mp(
            estado_mp, id=preapproval_id,
            next_payment_date=(
                _fecha_iso(suscripcion.proximo_cobro) if suscripcion.proximo_cobro else None
            ),
            transaction_amount=float(suscripcion.monto_ars),
        )

    def _autorizada(self, psicologo=None, dias=2, **extra):
        return self._suscripcion(
            psicologo=psicologo,
            mp_preapproval_id=extra.pop("mp_preapproval_id", PRE_ID),
            proximo_cobro=self.ahora + timedelta(days=dias),
            **extra,
        )

    def test_cambia_el_monto(self):
        _cotizacion("1600")
        suscripcion = self._autorizada()
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.ajustadas, [suscripcion.pk])
        self.mocks["modificar_monto"].assert_called_once_with(PRE_ID, Decimal("16000"))
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.monto_ars, Decimal("16000"))
        self.assertEqual(suscripcion.cotizacion_usada, Decimal("1600"))
        self.assertEqual(suscripcion.ajustada_para, suscripcion.proximo_cobro)
        self.assertTrue(suscripcion.eventos.filter(origen="ajuste").exists())
        # Ya ajustada para ese cobro: no se repite.
        self.mocks["modificar_monto"].reset_mock()
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual((resumen.ajustadas, resumen.sin_cambio), ([], []))
        self.mocks["modificar_monto"].assert_not_called()

    def test_no_cambia_si_el_precio_es_el_mismo(self):
        _cotizacion("1500")
        suscripcion = self._autorizada()
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.sin_cambio, [suscripcion.pk])
        self.mocks["modificar_monto"].assert_not_called()
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.ajustada_para, suscripcion.proximo_cobro)
        self.assertFalse(suscripcion.eventos.exists())

    def test_lejos_del_cobro_o_no_autorizada_no_se_toca(self):
        _cotizacion("1600")
        self._autorizada(dias=10)
        self._autorizada(psicologo=self.otro_psicologo, mp_preapproval_id="otra", dias=1,
                         estado=Suscripcion.ESTADO_PAUSADA)
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.ajustadas, [])
        self.mocks["modificar_monto"].assert_not_called()

    def test_error_en_una_no_frena_las_demas(self):
        _cotizacion("1600")
        primera = self._autorizada(mp_preapproval_id="pre-a")
        segunda = self._autorizada(psicologo=self.otro_psicologo, mp_preapproval_id="pre-b")

        def modificar(preapproval_id, monto):
            if preapproval_id == "pre-a":
                raise ErrorMPTransitorio("x")
            return {}

        self.mocks["modificar_monto"].side_effect = modificar
        with self.assertLogs("planes", "WARNING"):
            resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.errores, [primera.pk])
        self.assertEqual(resumen.ajustadas, [segunda.pk])
        primera.refresh_from_db()
        self.assertIsNone(primera.ajustada_para)
        self.assertEqual(primera.monto_ars, Decimal("15000.00"))

    def test_sin_cotizacion_no_ajusta(self):
        self._autorizada()
        with self.assertLogs("planes", "ERROR"):
            resumen = services.ajustar_montos(self.ahora)
        self.assertTrue(resumen.sin_cotizacion)
        self.mocks["modificar_monto"].assert_not_called()

    def test_red_de_seguridad_resincroniza_las_sin_novedades(self):
        self.mocks["obtener_preapproval"].side_effect = None
        self.mocks["obtener_preapproval"].return_value = self._datos_mp()
        suscripcion = self._suscripcion(Suscripcion.ESTADO_PENDIENTE, mp_preapproval_id=PRE_ID)
        Suscripcion.objects.filter(pk=suscripcion.pk).update(
            actualizada_en=self.ahora - timedelta(hours=25)
        )
        with self.captureOnCommitCallbacks(execute=True):
            resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.sincronizadas, [suscripcion.pk])
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)
        self.assertTrue(suscripcion.eventos.filter(origen="sistema").exists())

    def test_comando(self):
        _cotizacion("1600")
        self._autorizada()
        salida = StringIO()
        call_command("ajustar_suscripciones", stdout=salida)
        self.assertIn("Monto ajustado: 1", salida.getvalue())
        self.mocks["modificar_monto"].side_effect = ErrorMPTransitorio("x")
        Suscripcion.objects.update(ajustada_para=None, monto_ars=Decimal("15000"))
        with self.assertLogs("planes", "WARNING"), self.assertRaises(CommandError):
            call_command("ajustar_suscripciones", stdout=StringIO(), stderr=StringIO())


# --- S2: webhook de suscripciones ---------------------------------------------

SECRET_WEBHOOK = "secreto-webhook-de-prueba"


@override_settings(MP_WEBHOOK_SECRET=SECRET_WEBHOOK, MP_WEBHOOK_TOLERANCIA_SEGUNDOS=300)
class WebhookSuscripcionesTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.suscripcion = self._suscripcion(
            Suscripcion.ESTADO_PENDIENTE, mp_preapproval_id=PRE_ID,
        )
        self.cliente = self.client_class(enforce_csrf_checks=True)

    def _notificar(self, data_id=PRE_ID, tipo="subscription_preapproval", secret=SECRET_WEBHOOK):
        ts = int(time_mod.time())
        v1 = firma.calcular_firma(secret, data_id, "req-1", ts)
        query = f"?data.id={data_id}&type={tipo}&vendedor=555000111"
        cuerpo = json.dumps({"type": tipo, "data": {"id": data_id}, "user_id": 555000111})
        with self.captureOnCommitCallbacks(execute=True):
            return self.cliente.post(
                reverse("pagos:webhook") + query, cuerpo, content_type="application/json",
                HTTP_X_REQUEST_ID="req-1", HTTP_X_SIGNATURE=f"ts={ts},v1={v1}",
            )

    def test_preapproval_sincroniza_con_el_token_de_psiquito(self):
        self.mocks["obtener_preapproval"].return_value = self._datos_mp()
        with mock.patch("pagos.cuentas.token_de") as token_de:
            respuesta = self._notificar()
        self.assertEqual(respuesta.status_code, 200)
        token_de.assert_not_called()
        self.mocks["obtener_preapproval"].assert_called_once_with(PRE_ID)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)
        self.assertEqual(len(mail.outbox), 1)

    def test_authorized_payment_registra_el_cobro(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
            estado=Suscripcion.ESTADO_AUTORIZADA
        )
        self.mocks["obtener_authorized_payment"].return_value = {
            "id": 7001, "preapproval_id": PRE_ID, "status": "recycling",
            "last_modified": _fecha_iso(self.ahora), "date_created": _fecha_iso(self.ahora),
            "payment": {"id": 1, "status": "rejected", "status_detail": "cc_rejected_other_reason"},
        }
        respuesta = self._notificar("7001", "subscription_authorized_payment")
        self.assertEqual(respuesta.status_code, 200)
        self.mocks["obtener_authorized_payment"].assert_called_once_with("7001")
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_RECHAZADO)
        self.assertEqual(len(mail.outbox), 1)

    def test_firma_invalida_401_sin_consultar(self):
        with self.assertLogs("pagos", "WARNING"):
            respuesta = self._notificar(secret="otro-secret")
        self.assertEqual(respuesta.status_code, 401)
        self.mocks["obtener_preapproval"].assert_not_called()

    def test_data_id_invalido_400(self):
        with self.assertLogs("pagos", "WARNING"):
            self.assertEqual(
                self._notificar("abc", "subscription_authorized_payment").status_code, 400
            )
        with self.assertLogs("pagos", "WARNING"):
            self.assertEqual(self._notificar("a.b").status_code, 400)
        self.mocks["obtener_preapproval"].assert_not_called()
        self.mocks["obtener_authorized_payment"].assert_not_called()

    def test_errores_de_mp(self):
        self.mocks["obtener_preapproval"].side_effect = ErrorMPTransitorio("x")
        self.assertEqual(self._notificar().status_code, 503)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=401)
        with self.assertLogs("pagos", "ERROR"):
            self.assertEqual(self._notificar().status_code, 500)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(self._notificar().status_code, 200)


# --- S3: arreglos de la revisión de S2 -----------------------------------------

from django.db import connection  # noqa: E402


class IniciarSuscripcionS3Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")

    def test_no_hay_transaccion_abierta_durante_las_llamadas_a_mp(self):
        _cotizacion("1500")
        base = len(connection.savepoint_ids)
        profundidades = []

        def registrar(*args, **kwargs):
            profundidades.append(len(connection.savepoint_ids))
            return {"id": "pre-1", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1"}

        self.mocks["crear_preapproval"].side_effect = registrar
        vieja = services.iniciar_suscripcion(self.psicologo)
        Suscripcion.objects.filter(pk=vieja.pk).update(
            creada_en=timezone.now() - timedelta(hours=25)
        )
        self.mocks["cancelar_preapproval"].side_effect = registrar
        self.mocks["obtener_preapproval"].side_effect = lambda *a: (
            registrar() and self._datos_mp("pending", id="pre-1")
        )
        self.mocks["crear_preapproval"].side_effect = lambda *a, **k: (
            profundidades.append(len(connection.savepoint_ids))
            or {"id": "pre-2", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=2"}
        )
        nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(vieja.pk, nueva.pk)
        # crear, GET y crear (la pendiente vieja no se cancela en MP): todas
        # fuera de cualquier transacción.
        self.assertEqual(profundidades, [base] * 3)
        self.mocks["cancelar_preapproval"].assert_not_called()

    def test_cotizacion_vieja_no_se_suscribe(self):
        _cotizacion("1500", dias_atras=4)
        with self.assertLogs("planes", "ERROR") as logs, \
                self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_SIN_COTIZACION)
        self.assertIn("cotización del dólar", str(ctx.exception))
        self.assertIn("más de 3 días", "\n".join(logs.output))
        self.mocks["crear_preapproval"].assert_not_called()

    @override_settings(PLAN_COTIZACION_MAX_DIAS=5)
    def test_cotizacion_de_hace_unos_dias_sirve(self):
        _cotizacion("1500", dias_atras=4)
        self.assertEqual(
            services.iniciar_suscripcion(self.psicologo).monto_ars, Decimal("15000")
        )

    def test_pendiente_autorizada_en_mp_queda_pro_sin_cancelar(self):
        _cotizacion("1500")
        pendiente = services.iniciar_suscripcion(self.psicologo)
        self.mocks["obtener_preapproval"].return_value = self._datos_mp(
            "authorized", segundos=5
        )
        with self.captureOnCommitCallbacks(execute=True), \
                self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_YA_ES_PRO)
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_AUTORIZADA)
        self.mocks["cancelar_preapproval"].assert_not_called()
        self.assertEqual(self.mocks["crear_preapproval"].call_count, 1)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertEqual(len(mail.outbox), 1)  # "Ya tenés el plan Pro"

    def test_pausada_autorizada_en_mp_tampoco_se_reemplaza(self):
        _cotizacion("1500")
        pausada = self._suscripcion(
            Suscripcion.ESTADO_PAUSADA, mp_preapproval_id=PRE_ID,
            autorizada_en=timezone.now() - timedelta(days=40),
        )
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("authorized")
        with self.assertRaises(services.SuscripcionNoIniciable):
            services.iniciar_suscripcion(self.psicologo)
        pausada.refresh_from_db()
        self.assertEqual(pausada.estado, Suscripcion.ESTADO_AUTORIZADA)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_cancelada_en_mp_se_crea_otra_sin_volver_a_cancelar(self):
        _cotizacion("1500")
        pendiente = services.iniciar_suscripcion(self.psicologo)
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("cancelled", segundos=5)
        self.mocks["crear_preapproval"].return_value = {
            "id": "pre-nueva", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=n",
        }
        nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(nueva.pk, pendiente.pk)
        self.mocks["cancelar_preapproval"].assert_not_called()

    def test_pendiente_que_mp_no_conoce_no_se_reutiliza(self):
        _cotizacion("1500")
        pendiente = services.iniciar_suscripcion(self.psicologo)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
        self.mocks["cancelar_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
        self.mocks["crear_preapproval"].return_value = {
            "id": "pre-nueva", "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=n",
        }
        with self.assertLogs("planes", "WARNING"):
            nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(nueva.pk, pendiente.pk)
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_CANCELADA)

    def test_get_falla_no_reemplaza(self):
        _cotizacion("1500")
        pendiente = services.iniciar_suscripcion(self.psicologo)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPTransitorio("x")
        with self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_MP_NO_RESPONDE)
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_PENDIENTE)
        self.mocks["cancelar_preapproval"].assert_not_called()

    def test_creacion_en_curso_bloquea_otro_pedido(self):
        _cotizacion("1500")
        en_curso = self._suscripcion(Suscripcion.ESTADO_PENDIENTE)  # sin preapproval todavía
        with self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_EN_CURSO)
        self.mocks["crear_preapproval"].assert_not_called()
        # Colgada (más vieja que CREACION_EN_CURSO): se reemplaza.
        Suscripcion.objects.filter(pk=en_curso.pk).update(
            creada_en=timezone.now() - timedelta(minutes=10)
        )
        nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(nueva.pk, en_curso.pk)
        en_curso.refresh_from_db()
        self.assertEqual(en_curso.estado, Suscripcion.ESTADO_CANCELADA)

    def test_la_constraint_es_el_mutex(self):
        _cotizacion("1500")
        # Otro pedido creó la suya entre la lectura y el insert.
        self._suscripcion(Suscripcion.ESTADO_PENDIENTE)
        with mock.patch("planes.services._vigente_al_dia", return_value=(None, True)), \
                self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_EN_CURSO)
        self.assertEqual(Suscripcion.objects.count(), 1)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_webhook_antes_de_guardar_el_id_no_se_pisa(self):
        _cotizacion("1500")

        def crear_y_notificar(datos, clave_idempotencia):
            # El webhook llega antes de que se guarde el id (por external_reference).
            pk = int(datos["external_reference"].split("-")[1])
            Suscripcion.objects.filter(pk=pk).update(mp_preapproval_id=PRE_ID)
            return {"id": PRE_ID, "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1"}

        self.mocks["crear_preapproval"].side_effect = crear_y_notificar
        suscripcion = services.iniciar_suscripcion(self.psicologo)
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.mp_preapproval_id, PRE_ID)
        self.assertEqual(suscripcion.mp_init_point, "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1")


class RegistrarCobroS3Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID)

    def _cobro(self, status_pago="rejected", detalle="cc_rejected_insufficient_amount",
               segundos=0, cobro_id=7001, status=None):
        return {
            "id": cobro_id, "preapproval_id": PRE_ID,
            "status": status or ("recycling" if status_pago == "rejected" else "processed"),
            "last_modified": _fecha_iso(self.ahora + timedelta(seconds=segundos)),
            "date_created": _fecha_iso(self.ahora),
            "transaction_amount": 15000,
            "payment": {"id": 99, "status": status_pago, "status_detail": detalle},
        }

    def _registrar(self, datos, cobro_id="7001"):
        self.mocks["obtener_authorized_payment"].return_value = datos
        with self.captureOnCommitCallbacks(execute=True):
            return services.registrar_cobro(cobro_id)

    def test_un_mail_por_cobro_aunque_mp_reintente(self):
        self._registrar(self._cobro())
        # MP reintenta el mismo cobro (otro last_modified): sin otro mail.
        self.assertEqual(
            self._registrar(self._cobro(segundos=60, detalle="cc_rejected_other_reason")),
            services.RESULTADO_ACTUALIZADA,
        )
        self.assertEqual(len(mail.outbox), 1)
        # El cobro del mes siguiente también rechazado: otro mail.
        self._registrar(self._cobro(segundos=120, cobro_id=7002), cobro_id="7002")
        self.assertEqual(len(mail.outbox), 2)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.cobro_rechazo_avisado_id, "7002")

    def test_sin_mail_si_no_esta_autorizada(self):
        for estado in (Suscripcion.ESTADO_PAUSADA, Suscripcion.ESTADO_CANCELADA):
            with self.subTest(estado=estado):
                Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
                    estado=estado, ultimo_cobro_en=None, ultimo_cobro_estado="",
                )
                self._registrar(self._cobro())
                self.suscripcion.refresh_from_db()
                self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_RECHAZADO)
                self.assertEqual(mail.outbox, [])

    def test_devolucion_y_contracargo_no_son_rechazo(self):
        for numero, status_pago in enumerate(("refunded", "charged_back")):
            with self.subTest(status=status_pago):
                self._registrar(
                    self._cobro(status_pago, "refunded", segundos=numero * 10, status="processed")
                )
                self.suscripcion.refresh_from_db()
                self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_DEVUELTO)
                self.assertTrue(
                    self.suscripcion.eventos.filter(detalle__icontains="devuelto").exists()
                )
        self.assertEqual(mail.outbox, [])

    def test_programado_sin_pago_no_pisa_el_anterior(self):
        self._registrar(self._cobro("approved", "accredited"))
        datos = self._cobro(segundos=60, cobro_id=7002, status="scheduled")
        datos["payment"] = {"id": None, "status": None, "status_detail": None}
        self.assertEqual(self._registrar(datos, "7002"), services.RESULTADO_SIN_CAMBIOS)
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_APROBADO)
        self.assertEqual(self.suscripcion.detalle, "accredited")
        self.assertEqual(self.suscripcion.ultimo_cobro_en, self.ahora)


class AjustarMontosS3Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        _cotizacion("1600")

    def _autorizada(self, psicologo=None, dias=2, preapproval_id=PRE_ID):
        return self._suscripcion(
            psicologo=psicologo, mp_preapproval_id=preapproval_id,
            proximo_cobro=self.ahora + timedelta(days=dias),
        )

    def test_primero_sincroniza_y_despues_ajusta_con_el_dato_de_mp(self):
        suscripcion = self._autorizada(dias=2)
        # MP ya corrió el próximo cobro (se perdió el webhook): no toca ajustar.
        self.mocks["obtener_preapproval"].return_value = self._datos_mp(
            next_payment_date=_fecha_iso(self.ahora + timedelta(days=30)),
        )
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.sincronizadas, [suscripcion.pk])
        self.assertEqual(resumen.ajustadas, [])
        self.mocks["modificar_monto"].assert_not_called()

    def test_pausada_en_mp_no_se_ajusta(self):
        self._autorizada()
        self.mocks["obtener_preapproval"].return_value = self._datos_mp(
            "paused", next_payment_date=_fecha_iso(self.ahora + timedelta(days=2)),
        )
        with self.captureOnCommitCallbacks(execute=True):
            resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.ajustadas, [])
        self.mocks["modificar_monto"].assert_not_called()

    def test_no_encontrada_en_mp_va_aparte_y_no_se_ajusta(self):
        primera = self._autorizada(preapproval_id="pre-a")
        segunda = self._autorizada(psicologo=self.otro_psicologo, preapproval_id="pre-b")

        def obtener(preapproval_id):
            if preapproval_id == "pre-a":
                raise ErrorMPPermanente("x", status=404)
            return self._datos_mp(
                id=preapproval_id, next_payment_date=_fecha_iso(segunda.proximo_cobro),
            )

        self.mocks["obtener_preapproval"].side_effect = obtener
        with self.assertLogs("planes", "ERROR") as logs:
            resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.no_encontradas, [primera.pk])
        self.assertEqual(resumen.errores, [])
        self.assertEqual(resumen.ajustadas, [segunda.pk])
        self.assertTrue(resumen.con_problemas)
        self.assertIn(f"suscripción {primera.pk}", "\n".join(logs.output))
        self.mocks["modificar_monto"].assert_called_once_with("pre-b", Decimal("16000"))

    def test_cotizacion_vieja_no_ajusta(self):
        CotizacionDolar.objects.update(fecha=timezone.localdate() - timedelta(days=5))
        self._autorizada()
        self.mocks["obtener_preapproval"].return_value = self._datos_mp(
            next_payment_date=_fecha_iso(self.ahora + timedelta(days=2)),
        )
        with self.assertLogs("planes", "ERROR"):
            resumen = services.ajustar_montos(self.ahora)
        self.assertTrue(resumen.sin_cotizacion)
        self.mocks["modificar_monto"].assert_not_called()
        with self.assertLogs("planes", "ERROR"), self.assertRaises(CommandError):
            call_command("ajustar_suscripciones", stdout=StringIO(), stderr=StringIO())

    def test_comando_falla_con_no_encontradas(self):
        self._autorizada()
        self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
        errores = StringIO()
        with self.assertLogs("planes", "ERROR"), self.assertRaises(CommandError):
            call_command("ajustar_suscripciones", stdout=StringIO(), stderr=errores)
        self.assertIn("no las encuentra", errores.getvalue())


@override_settings(**COTIZACION)
class CotizacionS3Tests(TestCase):
    def setUp(self):
        parche = mock.patch("planes.cotizacion.requests.get")
        self.get = parche.start()
        self.addCleanup(parche.stop)

    def test_salto_que_se_repite_se_acepta(self):
        ayer = _cotizacion("1450", dias_atras=1)
        self.get.return_value = _Respuesta(200, {"venta": 14500})
        with self.assertLogs("planes", "WARNING"):
            self.assertEqual(cotizacion_mod.obtener_cotizacion_del_dia(), ayer)
        ayer.refresh_from_db()
        self.assertEqual(ayer.salto_rechazado, Decimal("14500"))
        # La corrida siguiente da (casi) lo mismo: se acepta y se limpia el candidato.
        self.get.return_value = _Respuesta(200, {"venta": 14600})
        with self.assertLogs("planes", "WARNING"):
            hoy = cotizacion_mod.obtener_cotizacion_del_dia()
        self.assertEqual(hoy.valor_venta, Decimal("14600"))
        self.assertEqual(hoy.fecha, timezone.localdate())
        ayer.refresh_from_db()
        self.assertIsNone(ayer.salto_rechazado)

    def test_salto_distinto_cada_vez_se_sigue_rechazando(self):
        ayer = _cotizacion("1450", dias_atras=1)
        for valor in (14500, 145000):
            self.get.return_value = _Respuesta(200, {"venta": valor})
            with self.assertLogs("planes", "WARNING"):
                self.assertEqual(cotizacion_mod.obtener_cotizacion_del_dia(), ayer)
        self.assertEqual(CotizacionDolar.objects.count(), 1)

    def test_valor_normal_limpia_el_candidato(self):
        ayer = _cotizacion("1450", dias_atras=1)
        self.get.return_value = _Respuesta(200, {"venta": 14500})
        with self.assertLogs("planes", "WARNING"):
            cotizacion_mod.obtener_cotizacion_del_dia()
        self.get.return_value = _Respuesta(200, {"venta": 1460})
        cotizacion_mod.obtener_cotizacion_del_dia()
        ayer.refresh_from_db()
        self.assertIsNone(ayer.salto_rechazado)

    def test_para_cobrar_respeta_la_antiguedad_maxima(self):
        cotizacion = _cotizacion("1450", dias_atras=3)
        self.assertEqual(cotizacion_mod.cotizacion_para_cobrar(), cotizacion)
        CotizacionDolar.objects.update(fecha=timezone.localdate() - timedelta(days=4))
        self.assertIsNone(cotizacion_mod.cotizacion_para_cobrar())
        self.assertIsNotNone(cotizacion_mod.cotizacion_vigente())


class ParidadReservaPagadaTests(_PlanesMixin, TestCase):
    """``planes._q_reserva_pagada_vigente`` == ``turnos.q_pendiente_pago_vigente``."""

    def test_misma_regla_en_todas_las_combinaciones(self):
        ahora = timezone.now()
        retenciones = {
            "vigente": ahora + timedelta(minutes=10),
            "vencida": ahora - timedelta(minutes=10),
        }
        pagos = (None, Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO, Pago.ESTADO_RECHAZADO)
        turnos = []
        hora = 0
        for nombre, retenido_hasta in retenciones.items():
            for estado_pago in pagos:
                hora += 1
                turno = Turno.objects.create(
                    psicologo=self.psicologo, paciente=self._paciente_nuevo(en_cartera=False),
                    fecha=self.fecha + timedelta(days=7), hora=time(8 + hora % 12, (hora // 12) * 30),
                    duracion_minutos=30, modalidad=Turno.MODALIDAD_VIRTUAL,
                    estado=Turno.ESTADO_PENDIENTE_PAGO, precio=Decimal("10000"),
                    retenido_hasta=retenido_hasta,
                )
                if estado_pago:
                    pago = crear_pago(turno, Decimal("5000.00"), "ARS")
                    Pago.objects.filter(pk=pago.pk).update(estado=estado_pago)
                turnos.append((nombre, estado_pago, turno))
        base = Turno.objects.filter(pk__in=[t.pk for _, _, t in turnos])
        de_turnos = set(
            base.filter(turnos_services.q_pendiente_pago_vigente(ahora)).values_list("pk", flat=True)
        )
        de_planes = set(
            base.filter(services._q_reserva_pagada_vigente(ahora)).values_list("pk", flat=True)
        )
        for nombre, estado_pago, turno in turnos:
            with self.subTest(retencion=nombre, pago=estado_pago):
                self.assertEqual(turno.pk in de_planes, turno.pk in de_turnos)
                esperado = nombre == "vigente" or estado_pago in (
                    Pago.ESTADO_EN_PROCESO, Pago.ESTADO_APROBADO
                )
                self.assertEqual(turno.pk in de_turnos, esperado)


# --- S3: pantalla de planes ----------------------------------------------------


class PantallaPlanesTests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planes:planes")
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")

    def _mensajes(self, respuesta):
        return [str(m) for m in get_messages(respuesta.wsgi_request)]

    def test_url_y_back_url(self):
        self.assertEqual(self.url, "/planes/")
        from .notificaciones import url_pantalla_planes

        self.assertEqual(url_pantalla_planes(), "https://psiquito.example.com/planes/")

    def test_anonimo_va_al_login_y_paciente_403(self):
        for url, metodo in (
            (self.url, "get"),
            (reverse("planes:pasarme_a_pro"), "post"),
            (reverse("planes:cancelar_pro"), "post"),
        ):
            with self.subTest(url=url):
                self.client.logout()
                respuesta = getattr(self.client, metodo)(url)
                self.assertEqual(respuesta.status_code, 302)
                self.assertIn(reverse("usuarios:login"), respuesta["Location"])
                self.client.force_login(self.paciente)
                self.assertEqual(getattr(self.client, metodo)(url).status_code, 403)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_solo_post_para_las_acciones(self):
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(reverse("planes:pasarme_a_pro")).status_code, 405)
        self.assertEqual(self.client.get(reverse("planes:cancelar_pro")).status_code, 405)

    def test_psicologo_gratis(self):
        _cotizacion("1234.56")
        self._llenar_cartera(4)
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Tu plan actual: Gratis")
        self.assertContains(respuesta, "4 de 15")
        self.assertContains(respuesta, "3% de cada cobro online")
        self.assertContains(respuesta, "USD 10")
        self.assertContains(respuesta, "≈ $ 12.346 por mes")
        self.assertContains(respuesta, f"actualizado el {timezone.localdate():%d/%m/%Y}")
        self.assertContains(respuesta, "1 mes de prueba gratis")
        self.assertContains(respuesta, reverse("planes:pasarme_a_pro"))
        self.assertContains(respuesta, 'aria-current="page"')
        self.assertNotContains(respuesta, reverse("planes:cancelar_pro"))
        self.assertNotContains(respuesta, "disabled")

    def test_psicologo_pro_en_prueba(self):
        _cotizacion("1500")
        self._llenar_cartera(20)
        self._suscripcion(
            mp_preapproval_id=PRE_ID, con_prueba_gratis=True,
            autorizada_en=self.ahora, proximo_cobro=self.ahora + timedelta(days=30),
        )
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Tu plan actual: Pro")
        self.assertContains(respuesta, "20 (ilimitados)")
        self.assertContains(respuesta, "0% de cada cobro online")
        proximo = timezone.localtime(self.ahora + timedelta(days=30))
        self.assertContains(respuesta, f"En prueba gratis hasta el {proximo:%d/%m/%Y}")
        self.assertContains(respuesta, f"{proximo:%d/%m/%Y} · $ 15.000")
        self.assertNotContains(respuesta, "1 mes de prueba gratis")
        self.assertContains(respuesta, reverse("planes:cancelar_pro"))
        self.assertContains(respuesta, "Conservás todos tus pacientes")
        self.assertNotContains(respuesta, f'action="{reverse("planes:pasarme_a_pro")}"')

    def test_pro_con_cobro_rechazado(self):
        _cotizacion("1500")
        self._suscripcion(
            mp_preapproval_id=PRE_ID, autorizada_en=self.ahora,
            proximo_cobro=self.ahora + timedelta(days=3),
            ultimo_cobro_estado=Suscripcion.COBRO_RECHAZADO, ultimo_cobro_en=self.ahora,
        )
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "No pudimos cobrar la última cuota")
        self.assertContains(respuesta, "Revisá tu medio de pago")
        self.assertContains(respuesta, "✓</span> Activa")
        # Aviso discreto en el inicio.
        inicio = self.client.get(reverse("turnos:agenda"))
        self.assertContains(inicio, "No pudimos cobrar la cuota de tu plan Pro")
        self.assertContains(inicio, self.url)

    def test_inicio_sin_aviso_si_el_cobro_esta_bien(self):
        self._suscripcion(mp_preapproval_id=PRE_ID)
        self.client.force_login(self.psicologo)
        self.assertNotContains(self.client.get(reverse("turnos:agenda")), "No pudimos cobrar")

    def test_pasarme_a_pro_redirige_a_mercado_pago(self):
        _cotizacion("1500")
        self.client.force_login(self.psicologo)
        cliente = self.client_class(enforce_csrf_checks=True)
        cliente.force_login(self.psicologo)
        self.assertEqual(cliente.post(reverse("planes:pasarme_a_pro")).status_code, 403)
        respuesta = self.client.post(reverse("planes:pasarme_a_pro"))
        self.assertEqual(respuesta.status_code, 302)
        self.assertEqual(respuesta["Location"], "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1")
        suscripcion = Suscripcion.objects.get()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_PENDIENTE)

    def test_pendiente_muestra_continuar_y_reutiliza(self):
        _cotizacion("1500")
        self.client.force_login(self.psicologo)
        self.client.post(reverse("planes:pasarme_a_pro"))
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Continuar en Mercado Pago")
        self.assertContains(respuesta, "Pendiente de confirmar en Mercado Pago")
        self.assertNotContains(respuesta, "Estamos esperando la confirmación")
        respuesta = self.client.post(reverse("planes:pasarme_a_pro"))
        self.assertEqual(respuesta["Location"], "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1")
        self.assertEqual(self.mocks["crear_preapproval"].call_count, 1)

    def test_errores_del_servicio_como_mensaje(self):
        self.client.force_login(self.psicologo)
        with self.assertLogs("planes", "ERROR"):
            respuesta = self.client.post(reverse("planes:pasarme_a_pro"), follow=True)
        self.assertRedirects(respuesta, self.url)
        self.assertContains(respuesta, "No pudimos obtener la cotización del dólar")
        self.assertContains(respuesta, 'role="alert"')
        _cotizacion("1500")
        self.mocks["crear_preapproval"].side_effect = ErrorMPTransitorio("x")
        respuesta = self.client.post(reverse("planes:pasarme_a_pro"), follow=True)
        self.assertContains(respuesta, services.MENSAJE_MP_NO_RESPONDE)
        self.assertFalse(Suscripcion.objects.exists())

    def test_volver_de_mp_sincroniza_y_avisa_si_sigue_pendiente(self):
        _cotizacion("1500")
        self.client.force_login(self.psicologo)
        self.client.post(reverse("planes:pasarme_a_pro"))
        self.mocks["obtener_preapproval"].reset_mock()

        def envejecer():
            Suscripcion.objects.update(actualizada_en=timezone.now() - timedelta(seconds=31))

        envejecer()
        respuesta = self.client.get(self.url, {"preapproval_id": "cualquiera"})
        self.mocks["obtener_preapproval"].assert_called_once_with(PRE_ID)
        self.assertContains(respuesta, "Estamos esperando la confirmación de Mercado Pago")
        # MP falla: la pantalla carga igual.
        envejecer()
        self.mocks["obtener_preapproval"].side_effect = ErrorMPTransitorio("x")
        with self.assertLogs("planes", "WARNING"):
            respuesta = self.client.get(self.url, {"preapproval_id": PRE_ID})
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Estamos esperando la confirmación de Mercado Pago")
        # Ya autorizó: es Pro, sin el aviso de espera.
        envejecer()
        self.mocks["obtener_preapproval"].side_effect = None
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("authorized", segundos=5)
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.get(self.url, {"preapproval_id": PRE_ID})
        self.assertContains(respuesta, "Tu plan actual: Pro")
        self.assertNotContains(respuesta, "Estamos esperando")

    def test_cancelar_pro(self):
        self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        # GET antes del PUT (autorizada) y después (cancelada).
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        self.client.force_login(self.psicologo)
        # Sin confirmar: no se cancela.
        respuesta = self.client.post(reverse("planes:cancelar_pro"), follow=True)
        self.assertContains(respuesta, "marcá la casilla")
        self.mocks["cancelar_preapproval"].assert_not_called()
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(
                reverse("planes:cancelar_pro"), {"confirmar": "on"}, follow=True
            )
        self.assertRedirects(respuesta, self.url)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertContains(respuesta, "volvió al plan Gratis")
        self.assertContains(respuesta, "Tu plan actual: Gratis")
        self.assertContains(respuesta, "Cancelada el")

    def test_cancelar_con_error_de_mp(self):
        self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("authorized")
        self.mocks["cancelar_preapproval"].side_effect = ErrorMPTransitorio("x")
        self.client.force_login(self.psicologo)
        respuesta = self.client.post(
            reverse("planes:cancelar_pro"), {"confirmar": "on"}, follow=True
        )
        self.assertContains(respuesta, services.MENSAJE_CANCELAR_MP_ERROR)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.client.force_login(self.otro_psicologo)
        respuesta = self.client.post(
            reverse("planes:cancelar_pro"), {"confirmar": "on"}, follow=True
        )
        self.assertContains(respuesta, services.MENSAJE_SIN_SUSCRIPCION)

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado(self):
        _cotizacion("1500")
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Tu plan actual: Gratis")
        self.assertContains(respuesta, "≈ $ 15.000 por mes")
        self.assertContains(respuesta, "todavía no está disponible en este sitio")
        self.assertContains(respuesta, 'disabled aria-describedby="pro-no-disponible"')
        self.assertNotContains(respuesta, f'action="{reverse("planes:pasarme_a_pro")}"')
        respuesta = self.client.post(reverse("planes:pasarme_a_pro"), follow=True)
        self.assertContains(respuesta, services.MENSAJE_PLANES_DESHABILITADOS)
        self.mocks["crear_preapproval"].assert_not_called()

    def test_sin_cotizacion_reciente_boton_deshabilitado(self):
        _cotizacion("1500", dias_atras=10)
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "El precio en pesos no está disponible")
        self.assertContains(respuesta, 'disabled aria-describedby="pro-no-disponible"')

    def test_link_plan_en_la_navegacion(self):
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(respuesta, f'href="{self.url}"')

    def test_aviso_en_pacientes_cerca_y_en_el_limite(self):
        self.client.force_login(self.psicologo)
        self._llenar_cartera(12)
        self.assertNotContains(self.client.get(reverse("turnos:pacientes")), "del plan Gratis")
        self._llenar_cartera(13)
        respuesta = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(respuesta, "Tenés 13 de 15 pacientes del plan Gratis.")
        self.assertContains(respuesta, "Cuando llegues a 15")
        self._llenar_cartera(15)
        respuesta = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(respuesta, "Tenés 15 de 15 pacientes del plan Gratis.")
        self.assertContains(respuesta, "pasate a Pro")
        self.assertContains(respuesta, f'<a href="{self.url}">Ver el plan Pro</a>', html=False)
        # Con Pro, sin aviso.
        self._suscripcion()
        self.assertNotContains(self.client.get(reverse("turnos:pacientes")), "del plan Gratis")


# --- S4: arreglos de la revisión de S3 -----------------------------------------


class ReemplazoYCancelacionS4Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        _cotizacion("1500")
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")

    def _pausada(self, **extra):
        return self._suscripcion(
            Suscripcion.ESTADO_PAUSADA, mp_preapproval_id=PRE_ID,
            autorizada_en=self.ahora - timedelta(days=40), **extra,
        )

    # 1. Reemplazo de una pendiente o pausada.

    def test_pendiente_reemplazada_solo_se_cancela_aca(self):
        pendiente = services.iniciar_suscripcion(self.psicologo)
        self.assertTrue(pendiente.con_prueba_gratis)
        Suscripcion.objects.filter(pk=pendiente.pk).update(
            creada_en=timezone.now() - timedelta(hours=25)
        )
        self.mocks["crear_preapproval"].return_value = {
            "id": "pre-nueva",
            "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=n",
        }
        nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(nueva.pk, pendiente.pk)
        self.mocks["cancelar_preapproval"].assert_not_called()
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_CANCELADA)
        self.assertIsNone(pendiente.autorizada_en)
        # La nueva conserva la prueba: la vieja nunca se autorizó.
        self.assertTrue(nueva.con_prueba_gratis)
        # Después el profesional autoriza la vieja en MP: se cancela allá, no
        # revive, y su prueba queda usada.
        with self.assertLogs("planes", "ERROR"):
            self._sincronizar(self._datos_mp("authorized", segundos=5))
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_CANCELADA)
        self.assertIsNotNone(pendiente.autorizada_en)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        self.assertTrue(uso_prueba_gratis(self.psicologo))
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)

    def test_pausada_autorizada_justo_antes_del_put_no_se_reemplaza(self):
        pausada = self._pausada()
        # El GET de ``_vigente_al_dia`` dice pausada; el de antes del PUT, autorizada.
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("paused"), self._datos_mp("authorized", segundos=5),
        ]
        with self.captureOnCommitCallbacks(execute=True), \
                self.assertRaises(services.SuscripcionNoIniciable) as ctx:
            services.iniciar_suscripcion(self.psicologo)
        self.assertEqual(str(ctx.exception), services.MENSAJE_YA_ES_PRO)
        self.mocks["cancelar_preapproval"].assert_not_called()
        self.mocks["crear_preapproval"].assert_not_called()
        pausada.refresh_from_db()
        self.assertEqual(pausada.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_pausada_se_cancela_en_mp_fuera_de_transaccion_y_se_crea_otra(self):
        pausada = self._pausada()
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("paused")
        base = len(connection.savepoint_ids)
        profundidades = []
        self.mocks["cancelar_preapproval"].side_effect = lambda *a: (
            profundidades.append(len(connection.savepoint_ids)) or {}
        )
        self.mocks["crear_preapproval"].return_value = {
            "id": "pre-nueva",
            "init_point": "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=n",
        }
        nueva = services.iniciar_suscripcion(self.psicologo)
        self.assertNotEqual(nueva.pk, pausada.pk)
        self.assertFalse(nueva.con_prueba_gratis)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        self.assertEqual(profundidades, [base])
        # Se relee de MP justo antes del PUT (además del GET inicial).
        self.assertEqual(self.mocks["obtener_preapproval"].call_count, 2)
        pausada.refresh_from_db()
        self.assertEqual(pausada.estado, Suscripcion.ESTADO_CANCELADA)

    # 2. Cancelación por el profesional y señales de autorización.

    def test_cancelar_pendiente_que_mp_ya_autorizo_gasta_la_prueba(self):
        pendiente = self._suscripcion(
            Suscripcion.ESTADO_PENDIENTE, mp_preapproval_id=PRE_ID, con_prueba_gratis=True,
        )
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            services.cancelar_suscripcion(self.psicologo)
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.estado, Suscripcion.ESTADO_CANCELADA)
        self.assertIsNotNone(pendiente.autorizada_en)
        self.assertTrue(uso_prueba_gratis(self.psicologo))

    def test_cancelar_la_que_mp_ya_cancelo_no_hace_put(self):
        suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("cancelled")
        with self.captureOnCommitCallbacks(execute=True):
            services.cancelar_suscripcion(self.psicologo)
        self.mocks["cancelar_preapproval"].assert_not_called()
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_CANCELADA)

    def test_cancelar_si_mp_no_responde_al_get_no_cambia_nada(self):
        suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        self.mocks["obtener_preapproval"].side_effect = ErrorMPTransitorio("x")
        with self.assertRaises(services.SuscripcionNoCancelable):
            services.cancelar_suscripcion(self.psicologo)
        self.mocks["cancelar_preapproval"].assert_not_called()
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)

    def test_sincronizar_a_cancelada_o_pausada_con_senales_marca_autorizada_en(self):
        suscripcion = self._suscripcion(
            Suscripcion.ESTADO_PENDIENTE, mp_preapproval_id=PRE_ID, con_prueba_gratis=True,
        )
        casos = (
            ("cobros en MP", "cancelled", {"cobros_realizados": 1}, {}),
            ("último cobro en MP", "cancelled",
             {"fecha_ultimo_cobro": _fecha_iso(self.ahora)}, {}),
            ("tarjeta cargada", "paused", {"con_medio_de_pago": True}, {}),
            ("cobro registrado acá", "cancelled", {}, {"ultimo_cobro_en": self.ahora}),
        )
        for nombre, status, extra_mp, extra_local in casos:
            with self.subTest(caso=nombre):
                Suscripcion.objects.filter(pk=suscripcion.pk).update(**{
                    "estado": Suscripcion.ESTADO_PENDIENTE, "autorizada_en": None,
                    "mp_fecha_ultima_actualizacion": None, "ultimo_cobro_en": None,
                    **extra_local,
                })
                self._sincronizar(self._datos_mp(status, **extra_mp))
                suscripcion.refresh_from_db()
                self.assertIsNotNone(suscripcion.autorizada_en)
        # Sin señales (``next_payment_date`` sola no cuenta: MP la pone en
        # las pendientes): checkout abandonado, la prueba sigue disponible.
        Suscripcion.objects.filter(pk=suscripcion.pk).update(
            estado=Suscripcion.ESTADO_PENDIENTE, autorizada_en=None,
            mp_fecha_ultima_actualizacion=None, ultimo_cobro_en=None,
        )
        self._sincronizar(self._datos_mp(
            "cancelled", cobros_realizados=0, fecha_ultimo_cobro=None, con_medio_de_pago=False,
        ))
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_CANCELADA)
        self.assertIsNone(suscripcion.autorizada_en)
        self.assertFalse(uso_prueba_gratis(self.psicologo))

    def test_prueba_usada_si_hubo_cobros_aunque_falte_autorizada_en(self):
        self._suscripcion(
            Suscripcion.ESTADO_CANCELADA, con_prueba_gratis=True,
            ultimo_cobro_estado=Suscripcion.COBRO_APROBADO,
        )
        self.assertTrue(uso_prueba_gratis(self.psicologo))

    # 3. 400/404 en el PUT cuando MP no la conoce.

    def test_cancelar_400_o_404_si_mp_no_la_conoce_cancela_solo_aca(self):
        for status in (400, 404):
            with self.subTest(status=status):
                suscripcion = self._suscripcion(
                    mp_preapproval_id=f"pre-{status}", autorizada_en=self.ahora,
                )
                self.mocks["obtener_preapproval"].side_effect = ErrorMPPermanente("x", status=404)
                self.mocks["cancelar_preapproval"].side_effect = ErrorMPPermanente(
                    "x", status=status
                )
                with self.assertLogs("planes", "WARNING"), \
                        self.captureOnCommitCallbacks(execute=True):
                    services.cancelar_suscripcion(self.psicologo)
                suscripcion.refresh_from_db()
                self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_CANCELADA)

    def test_cancelar_400_si_mp_la_conoce_es_error(self):
        suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("authorized")
        self.mocks["cancelar_preapproval"].side_effect = ErrorMPPermanente("x", status=400)
        with self.assertRaises(services.SuscripcionNoCancelable):
            services.cancelar_suscripcion(self.psicologo)
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_AUTORIZADA)


@override_settings(**MP_PLANES)
class MPPlanesS4Tests(SimpleTestCase):
    def setUp(self):
        planes_mp.olvidar_token()
        self.addCleanup(planes_mp.olvidar_token)
        parche = mock.patch("planes.mp.requests.request")
        self.request = parche.start()
        self.addCleanup(parche.stop)

    def test_senales_de_autorizacion_sin_datos_de_la_tarjeta(self):
        self.request.return_value = _Respuesta(200, _cuerpo_preapproval(
            card_id=123456789, payment_method_id="visa",
            summarized={"charged_quantity": 2, "last_charged_date": "2026-12-01T10:00:00.000-03:00",
                        "semaphore": "green"},
        ))
        datos = planes_mp.obtener_preapproval(PRE_ID)
        self.assertEqual(datos["cobros_realizados"], 2)
        self.assertEqual(datos["fecha_ultimo_cobro"], "2026-12-01T10:00:00.000-03:00")
        self.assertIs(datos["con_medio_de_pago"], True)
        self.assertNotIn("card_id", datos)
        self.assertNotIn(123456789, datos.values())
        self.request.return_value = _Respuesta(200, _cuerpo_preapproval(status="pending"))
        datos = planes_mp.obtener_preapproval(PRE_ID)
        self.assertIsNone(datos["cobros_realizados"])
        self.assertIs(datos["con_medio_de_pago"], False)


class AjustarMontosS4Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        _cotizacion("1600")
        self.suscripcion = self._suscripcion(
            mp_preapproval_id=PRE_ID, proximo_cobro=self.ahora + timedelta(days=2),
        )
        self.mocks["obtener_preapproval"].return_value = self._datos_mp(
            next_payment_date=_fecha_iso(self.suscripcion.proximo_cobro),
        )

    def test_put_fuera_de_transaccion(self):
        base = len(connection.savepoint_ids)
        profundidades = []
        self.mocks["modificar_monto"].side_effect = lambda *a: (
            profundidades.append(len(connection.savepoint_ids)) or {}
        )
        resumen = services.ajustar_montos(self.ahora)
        self.assertEqual(resumen.ajustadas, [self.suscripcion.pk])
        self.assertEqual(profundidades, [base])
        self.suscripcion.refresh_from_db()
        self.assertEqual(self.suscripcion.monto_ars, Decimal("16000"))
        self.assertEqual(self.suscripcion.ajustada_para, self.suscripcion.proximo_cobro)

    def test_si_cambia_durante_el_put_no_se_guarda(self):
        casos = (
            ("pausada", {"estado": Suscripcion.ESTADO_PAUSADA}),
            ("ya ajustada", {"ajustada_para": self.ahora + timedelta(days=2),
                             "monto_ars": Decimal("16000")}),
        )
        for nombre, cambios in casos:
            with self.subTest(caso=nombre):
                Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
                    estado=Suscripcion.ESTADO_AUTORIZADA, ajustada_para=None,
                    monto_ars=Decimal("15000"),
                )
                EventoSuscripcion.objects.all().delete()
                self.mocks["modificar_monto"].reset_mock()
                self.mocks["modificar_monto"].side_effect = lambda *a, c=cambios: (
                    Suscripcion.objects.filter(pk=self.suscripcion.pk).update(**c) and {}
                )
                with mock.patch("planes.services.sincronizar_suscripcion",
                                return_value=services.RESULTADO_SIN_CAMBIOS), \
                        self.assertLogs("planes", "INFO"):
                    resumen = services.ajustar_montos(self.ahora)
                self.mocks["modificar_monto"].assert_called_once()
                self.assertEqual((resumen.ajustadas, resumen.sin_cambio), ([], []))
                self.assertFalse(EventoSuscripcion.objects.filter(origen="ajuste").exists())


class RegistrarCobroS4Tests(_SuscripcionMixin, TestCase):
    def test_sin_fecha_no_pisa_ultimo_cobro_en(self):
        antes = self.ahora - timedelta(days=10)
        suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID, ultimo_cobro_en=antes)
        self.mocks["obtener_authorized_payment"].return_value = {
            "id": 7001, "preapproval_id": PRE_ID, "status": "processed",
            "last_modified": None, "date_created": None,
            "payment": {"id": 1, "status": "approved", "status_detail": "accredited"},
        }
        self.assertEqual(services.registrar_cobro("7001"), services.RESULTADO_ACTUALIZADA)
        suscripcion.refresh_from_db()
        self.assertEqual(suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_APROBADO)
        self.assertEqual(suscripcion.ultimo_cobro_en, antes)
        # Sin fecha previa tampoco se inventa una.
        Suscripcion.objects.filter(pk=suscripcion.pk).update(
            ultimo_cobro_en=None, ultimo_cobro_estado="", detalle="",
        )
        services.registrar_cobro("7001")
        suscripcion.refresh_from_db()
        self.assertIsNone(suscripcion.ultimo_cobro_en)
        self.assertEqual(suscripcion.ultimo_cobro_estado, Suscripcion.COBRO_APROBADO)


# MP_HABILITADO explícito: la reserva online queda "pendiente de pago" solo con
# MP habilitado, y no tiene que depender del .env de quien corre los tests.
@override_settings(MP_HABILITADO=True, **PLANES)
class AvisoLimiteConReservasS4Tests(_PlanesMixin, _ReservaConPagoMixin, TestCase):
    def setUp(self):
        _ReservaConPagoMixin.setUp(self)
        self._numero = 0

    def _reserva_online(self, paciente, hora="09:00"):
        return turnos_services.guardar_turno_con_paciente(
            self.psicologo,
            {
                "fecha": self.lunes, "hora": hora, "modalidad": Turno.MODALIDAD_VIRTUAL,
                "estado": Turno.ESTADO_PENDIENTE, "precio": self.psicologo.precio_turno,
            },
            paciente=paciente, validar_horario=True, reserva_online=True,
        )

    def test_el_aviso_cuenta_igual_que_el_limite(self):
        self._llenar_cartera(14)
        turno = self._reserva_online(self._paciente_nuevo(en_cartera=False))
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        aviso = services.aviso_limite_pacientes(self.psicologo)
        self.assertEqual(aviso, {"cantidad": 15, "maximo": 15, "lleno": True, "reservas": 1})
        self.assertFalse(puede_agregar_paciente(self.psicologo))
        self.client.force_login(self.psicologo)
        respuesta = self.client.get(reverse("turnos:pacientes"))
        self.assertContains(
            respuesta,
            "Tenés 15 de 15 lugares ocupados del plan Gratis "
            "(incluye 1 reserva con pago pendiente).",
        )
        self.assertContains(respuesta, "No podés agregar pacientes nuevos")


class PantallaPlanesS4Tests(_SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        _cotizacion("1500")
        self.url = reverse("planes:planes")
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")
        self.client.force_login(self.psicologo)

    def test_volver_de_mp_no_resincroniza_si_se_actualizo_hace_poco(self):
        self.client.post(reverse("planes:pasarme_a_pro"))
        self.mocks["obtener_preapproval"].reset_mock()
        respuesta = self.client.get(self.url, {"preapproval_id": PRE_ID})
        self.mocks["obtener_preapproval"].assert_not_called()
        self.assertContains(respuesta, "Estamos esperando la confirmación de Mercado Pago")
        Suscripcion.objects.update(actualizada_en=timezone.now() - timedelta(seconds=31))
        self.client.get(self.url, {"preapproval_id": PRE_ID})
        self.assertEqual(self.mocks["obtener_preapproval"].call_count, 1)
        # La sincronización guardó la fila: recargar enseguida no vuelve a consultar.
        self.client.get(self.url, {"preapproval_id": PRE_ID})
        self.assertEqual(self.mocks["obtener_preapproval"].call_count, 1)

    def test_init_point_valido(self):
        validos = (
            "https://www.mercadopago.com.ar/subscriptions/checkout?preapproval_id=1",
            "https://mercadopago.com.ar/x",
            "https://www.mercadopago.com/x",
            "https://WWW.MercadoPago.com.ar:443/x",
        )
        invalidos = (
            "", None, "http://www.mercadopago.com.ar/x",
            "https://mercadopago.com.ar.evil.example/x",
            "https://evilmercadopago.com.ar/x",
            "https://www.mercadopago.com.ar@evil.example/x",
            "https://user:pass@www.mercadopago.com.ar/x",
            "https://www.mercadopago.com.ar:8443/x",
            "https://www.mercadopago.com.br/x",
            "javascript:alert(1)",
            "https://[::1/x",
        )
        for url in validos:
            with self.subTest(url=url):
                self.assertTrue(services.init_point_valido(url))
        for url in invalidos:
            with self.subTest(url=url):
                self.assertFalse(services.init_point_valido(url))

    def test_init_point_de_otro_host_no_se_sigue(self):
        self.mocks["crear_preapproval"].return_value = {
            "id": PRE_ID, "init_point": "https://mercadopago.com.ar.evil.example/checkout",
        }
        with self.assertLogs("planes", "ERROR"):
            respuesta = self.client.post(reverse("planes:pasarme_a_pro"), follow=True)
        self.assertRedirects(respuesta, self.url)
        self.assertContains(respuesta, services.MENSAJE_MP_ERROR)


# --- Panel admin (A1): beneficios del administrador y comisión propia --------

from .models import AccionAdmin, AjustePlan  # noqa: E402


class _AjusteMixin:
    def _ajuste(self, psicologo=None, **campos):
        ajuste, _ = AjustePlan.objects.update_or_create(
            psicologo=psicologo or self.psicologo, defaults=campos
        )
        return ajuste

    def _fresco(self, psicologo=None):
        """Same psychologist without cached relations (``estado_admin`` caches the ajuste)."""
        from turnos.models import Psicologo

        return Psicologo.objects.get(pk=(psicologo or self.psicologo).pk)


@override_settings(**PLANES)
class BeneficioAdminTests(_AjusteMixin, _PlanesMixin, TestCase):
    """Reglas del plan con ``AjustePlan``."""

    _turno_pendiente_pago = ComisionDelPlanTests._turno_pendiente_pago
    _hora = ComisionDelPlanTests._hora

    def test_prueba_extendida_vigente_es_pro_sin_limite_y_sin_comision(self):
        hasta = timezone.now() + timedelta(days=10)
        self._ajuste(prueba_extendida_hasta=hasta)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("0.00"))
        self.assertIsNone(max_pacientes_de(self.psicologo))
        beneficio = services.beneficio_vigente(self.psicologo)
        self.assertEqual(beneficio.tipo, services.BENEFICIO_PRUEBA)
        self.assertEqual(beneficio.hasta, hasta)

    def test_pro_regalado_vigente_es_pro(self):
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=60))
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertEqual(services.beneficio_vigente(self.psicologo).tipo, services.BENEFICIO_PRO)
        self.assertIsNone(max_pacientes_de(self.psicologo))

    def test_pro_regalado_gana_sobre_la_prueba_extendida(self):
        self._ajuste(
            prueba_extendida_hasta=timezone.now() + timedelta(days=90),
            pro_regalado_hasta=timezone.now() + timedelta(days=30),
        )
        self.assertEqual(services.beneficio_vigente(self.psicologo).tipo, services.BENEFICIO_PRO)
        # Cuando termina el Pro regalado, sigue la prueba extendida.
        despues = timezone.now() + timedelta(days=31)
        beneficio = services.beneficio_vigente(self.psicologo, ahora=despues)
        self.assertEqual(beneficio.tipo, services.BENEFICIO_PRUEBA)

    def test_beneficio_vencido_es_gratis(self):
        self._ajuste(
            prueba_extendida_hasta=timezone.now() - timedelta(seconds=1),
            pro_regalado_hasta=timezone.now() - timedelta(days=1),
        )
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertIsNone(services.beneficio_vigente(self.psicologo))
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("3.00"))
        self.assertEqual(max_pacientes_de(self.psicologo), 15)

    def test_el_beneficio_de_otro_no_cuenta(self):
        self._ajuste(
            psicologo=self.otro_psicologo, pro_regalado_hasta=timezone.now() + timedelta(days=5)
        )
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertEqual(plan_de(self.otro_psicologo), PLAN_PRO)

    def test_comision_personalizada_pisa_la_del_plan(self):
        self._ajuste(comision_porcentaje=Decimal("1.50"))
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("1.50"))
        # No cambia el plan ni el límite de pacientes.
        self.assertEqual(plan_de(self.psicologo), PLAN_GRATIS)
        self.assertEqual(max_pacientes_de(self.psicologo), 15)
        # También con Pro (suscripción): la personalizada manda.
        self._suscripcion()
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("1.50"))
        # Cero es una comisión válida (no "sin comisión fija").
        self._ajuste(comision_porcentaje=Decimal("0"))
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("0"))
        self._ajuste(comision_porcentaje=None)
        self.assertEqual(comision_porcentaje_de(self.psicologo), Decimal("0.00"))  # Pro

    def test_pago_nuevo_usa_la_comision_personalizada(self):
        self._ajuste(comision_porcentaje=Decimal("5.00"))
        pago = crear_pago(self._turno_pendiente_pago(), Decimal("10000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("500.00"))

    def test_pago_nuevo_con_pro_regalado_no_cobra_comision(self):
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=30))
        pago = crear_pago(self._turno_pendiente_pago(), Decimal("10000.00"), "ARS")
        self.assertEqual(pago.comision, Decimal("0.00"))

    def test_con_beneficio_entra_el_paciente_16(self):
        self._llenar_cartera(15)
        self.assertFalse(puede_agregar_paciente(self.psicologo))
        self._ajuste(prueba_extendida_hasta=timezone.now() + timedelta(days=3))
        self.assertTrue(puede_agregar_paciente(self.psicologo))

    def test_consultas_acotadas(self):
        with self.assertNumQueries(2):  # suscripción autorizada + ajuste
            plan_de(self.psicologo)
        with self.assertNumQueries(2):  # ajuste + suscripción autorizada
            comision_porcentaje_de(self.psicologo)
        self._suscripcion()
        with self.assertNumQueries(1):  # con suscripción autorizada no busca el ajuste
            plan_de(self.psicologo)
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=3))
        with self.assertNumQueries(1):  # con beneficio no busca la suscripción
            comision_porcentaje_de(self.psicologo)

    def test_comision_fuera_de_rango_no_se_guarda(self):
        for valor in ("50.01", "100", "-1"):
            with self.subTest(valor=valor):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self._ajuste(comision_porcentaje=Decimal(valor))
        self._ajuste(comision_porcentaje=Decimal("50"))
        self._ajuste(comision_porcentaje=Decimal("0"))

    def test_validadores_de_la_comision_0_a_50(self):
        from django.core.exceptions import ValidationError

        ajuste = AjustePlan(psicologo=self.psicologo, comision_porcentaje=Decimal("50.01"))
        with self.assertRaises(ValidationError):
            ajuste.full_clean()
        ajuste.comision_porcentaje = Decimal("50")
        ajuste.full_clean()

    def test_accion_admin_protege_al_psicologo(self):
        from django.db.models.deletion import ProtectedError

        AccionAdmin.objects.create(
            psicologo=self.otro_psicologo, accion=AccionAdmin.ACCION_DAR_PRO, detalle="1 mes"
        )
        with self.assertRaises(ProtectedError):
            self.otro_psicologo.delete()


@override_settings(**PLANES)
class EstadoAdminTests(_AjusteMixin, _PlanesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.ahora = timezone.now()

    def _estado(self):
        return services.estado_admin(self._fresco(), self.ahora)

    def test_gratis(self):
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_GRATIS)
        self.assertEqual(estado.etiqueta, "Gratis")
        self.assertEqual(estado.comision, Decimal("3.00"))
        self.assertFalse(estado.comision_personalizada)
        self.assertIsNone(estado.hasta)

    def test_pendiente_nunca_autorizada_es_gratis(self):
        self._suscripcion(Suscripcion.ESTADO_PENDIENTE, con_prueba_gratis=True)
        self._suscripcion(Suscripcion.ESTADO_CANCELADA)  # abandonada sin autorizar
        self.assertEqual(self._estado().estado, services.ESTADO_ADMIN_GRATIS)

    def test_prueba_por_suscripcion_en_periodo_de_prueba(self):
        proximo = self.ahora + timedelta(days=20)
        self._suscripcion(con_prueba_gratis=True, proximo_cobro=proximo, autorizada_en=self.ahora)
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_PRUEBA)
        self.assertEqual(estado.hasta, proximo)
        self.assertFalse(estado.sin_cargo)
        self.assertEqual(estado.comision, Decimal("0.00"))

    def test_prueba_extendida(self):
        hasta = self.ahora + timedelta(days=45)
        self._ajuste(prueba_extendida_hasta=hasta)
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_PRUEBA)
        self.assertEqual(estado.hasta, hasta)
        self.assertTrue(estado.sin_cargo)

    def test_pro_por_suscripcion(self):
        self._suscripcion(
            autorizada_en=self.ahora - timedelta(days=40),
            ultimo_cobro_estado=Suscripcion.COBRO_APROBADO,
            proximo_cobro=self.ahora + timedelta(days=10),
        )
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_PRO)
        self.assertIsNone(estado.hasta)
        self.assertFalse(estado.cobro_rechazado)

    def test_pro_con_cobro_rechazado_es_un_indicador(self):
        self._suscripcion(
            autorizada_en=self.ahora - timedelta(days=40),
            ultimo_cobro_estado=Suscripcion.COBRO_RECHAZADO,
        )
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_PRO)
        self.assertTrue(estado.cobro_rechazado)

    def test_pro_manual(self):
        hasta = self.ahora + timedelta(days=90)
        self._ajuste(pro_regalado_hasta=hasta)
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_PRO_MANUAL)
        self.assertEqual(estado.etiqueta, "Pro manual")
        self.assertEqual(estado.icono, "✦")
        self.assertEqual(estado.comision, Decimal("0.00"))
        self.assertEqual(estado.hasta, hasta)
        self.assertTrue(estado.sin_cargo)

    def test_vencido_por_suscripcion_cancelada(self):
        cancelada_en = self.ahora - timedelta(days=3)
        self._suscripcion(
            Suscripcion.ESTADO_CANCELADA,
            autorizada_en=self.ahora - timedelta(days=60),
            cancelada_en=cancelada_en,
        )
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_CANCELADO)
        self.assertEqual(estado.etiqueta, "Cancelado")
        self.assertEqual(estado.icono, "✕")
        self.assertEqual(estado.vencio_en, cancelada_en)
        self.assertEqual(estado.comision, Decimal("3.00"))

    def test_pro_manual_con_suscripcion_paga_es_pro(self):
        self._ajuste(pro_regalado_hasta=self.ahora + timedelta(days=30))
        self._suscripcion(
            autorizada_en=self.ahora - timedelta(days=40),
            ultimo_cobro_estado=Suscripcion.COBRO_APROBADO,
        )
        self.assertEqual(self._estado().estado, services.ESTADO_ADMIN_PRO)

    def test_pro_manual_gana_a_la_prueba_de_mp(self):
        self._ajuste(pro_regalado_hasta=self.ahora + timedelta(days=5))
        self._suscripcion(
            con_prueba_gratis=True, autorizada_en=self.ahora,
            proximo_cobro=self.ahora + timedelta(days=20),
        )
        self.assertEqual(self._estado().estado, services.ESTADO_ADMIN_PRO_MANUAL)

    def test_etiquetas_e_iconos(self):
        self.assertEqual(
            list(services.ETIQUETAS_ESTADO_ADMIN.values()),
            ["Gratis", "Prueba", "Pro", "Pro manual", "Vencido/pausado", "Cancelado"],
        )
        self.assertEqual(
            list(services.ICONOS_ESTADO_ADMIN.values()), ["○", "◷", "★", "✦", "⏸", "✕"]
        )
        self.assertEqual(self._estado().icono, "○")

    def test_vencido_por_beneficio_vencido(self):
        fin = self.ahora - timedelta(days=1)
        self._ajuste(prueba_extendida_hasta=fin)
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_VENCIDO)
        self.assertEqual(estado.vencio_en, fin)

    def test_solo_comision_personalizada_sigue_gratis(self):
        self._ajuste(comision_porcentaje=Decimal("2.25"))
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_GRATIS)
        self.assertEqual(estado.comision, Decimal("2.25"))
        self.assertTrue(estado.comision_personalizada)

    def test_coincide_con_las_reglas_del_plan(self):
        casos = (
            {},
            {"prueba_extendida_hasta": self.ahora + timedelta(days=1)},
            {"pro_regalado_hasta": self.ahora + timedelta(days=1)},
            {"pro_regalado_hasta": self.ahora - timedelta(days=1)},
            {"comision_porcentaje": Decimal("7")},
        )
        for campos in casos:
            with self.subTest(**{k: str(v) for k, v in campos.items()}):
                AjustePlan.objects.all().delete()
                if campos:
                    self._ajuste(**campos)
                estado = self._estado()
                es_pro = estado.estado in services.ESTADOS_ADMIN_PRO
                self.assertEqual(es_pro, plan_de(self.psicologo, self.ahora) == PLAN_PRO)
                self.assertEqual(
                    estado.comision, comision_porcentaje_de(self.psicologo, self.ahora)
                )

    def test_precargado_sin_consultas(self):
        from turnos.models import Psicologo

        self._suscripcion(autorizada_en=self.ahora)
        self._ajuste(comision_porcentaje=Decimal("1"))
        psicologos = list(services.con_datos_de_plan(Psicologo.objects.all()))
        with self.assertNumQueries(0):
            estados = {p.pk: services.estado_admin(p, self.ahora) for p in psicologos}
        self.assertEqual(estados[self.psicologo.pk].estado, services.ESTADO_ADMIN_PRO)
        self.assertEqual(estados[self.otro_psicologo.pk].estado, services.ESTADO_ADMIN_GRATIS)


class PantallaPlanesBeneficioTests(_AjusteMixin, _SuscripcionMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("planes:planes")
        self.client.force_login(self.psicologo)

    def test_pro_regalado_se_ve_y_se_puede_suscribir(self):
        _cotizacion("1500")
        hasta = timezone.now() + timedelta(days=30)
        self._ajuste(pro_regalado_hasta=hasta)
        resumen = services.resumen_plan(self.psicologo)
        self.assertTrue(resumen["es_pro"])
        self.assertFalse(resumen["pro_por_suscripcion"])
        self.assertEqual(resumen["plan"], PLAN_PRO)
        self.assertIsNone(resumen["max_pacientes"])
        self.assertEqual(resumen["comision"], Decimal("0.00"))
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Tu plan actual: Pro")
        fecha = f"{timezone.localtime(hasta):%d/%m/%Y}"
        self.assertContains(respuesta, f"Tenés Pro sin cargo hasta el {fecha}")
        # Suscribirse no se bloquea.
        self.assertContains(respuesta, reverse("planes:pasarme_a_pro"))
        self.assertNotContains(respuesta, reverse("planes:cancelar_pro"))

    def test_prueba_extendida_se_ve(self):
        hasta = timezone.now() + timedelta(days=15)
        self._ajuste(prueba_extendida_hasta=hasta)
        respuesta = self.client.get(self.url)
        self.assertContains(
            respuesta,
            f"Prueba gratis extendida hasta el {timezone.localtime(hasta):%d/%m/%Y}",
        )

    def test_comision_personalizada_se_ve(self):
        self._ajuste(comision_porcentaje=Decimal("1.25"))
        resumen = services.resumen_plan(self.psicologo)
        self.assertEqual(resumen["comision"], Decimal("1.25"))
        self.assertTrue(resumen["comision_personalizada"])
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "1,25% de cada cobro online (comisión especial para tu cuenta)")
        self.assertContains(respuesta, "Tu plan actual: Gratis")

    def test_iniciar_suscripcion_con_beneficio_vigente(self):
        _cotizacion("1500")
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=30))
        suscripcion = services.iniciar_suscripcion(self.psicologo)
        self.mocks["crear_preapproval"].assert_called_once()
        self.assertEqual(suscripcion.estado, Suscripcion.ESTADO_PENDIENTE)

    def test_cancelar_suscripcion_con_beneficio_sigue_pro(self):
        self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)
        hasta = timezone.now() + timedelta(days=30)
        self._ajuste(pro_regalado_hasta=hasta)
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "seguís con Pro sin cargo hasta el")
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(
                reverse("planes:cancelar_pro"), {"confirmar": "on"}, follow=True
            )
        self.mocks["cancelar_preapproval"].assert_called_once_with(PRE_ID)
        self.assertEqual(plan_de(self.psicologo), PLAN_PRO)
        self.assertContains(
            respuesta, f"seguís con Pro sin cargo hasta el {timezone.localtime(hasta):%d/%m/%Y}"
        )
        self.assertContains(respuesta, "Tu plan actual: Pro")


class AvisoProFinalizadoConBeneficioTests(_AjusteMixin, _SuscripcionMixin, TestCase):
    """A2: sin mail "volviste al plan Gratis" si queda un beneficio vigente."""

    def setUp(self):
        super().setUp()
        self.suscripcion = self._suscripcion(mp_preapproval_id=PRE_ID, autorizada_en=self.ahora)

    def test_sincronizar_cancelada_o_pausada_con_beneficio_no_manda_mail(self):
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=30))
        for status in ("paused", "cancelled"):
            with self.subTest(status=status):
                Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
                    estado=Suscripcion.ESTADO_AUTORIZADA, mp_fecha_ultima_actualizacion=None,
                )
                mail.outbox.clear()
                self._sincronizar(self._datos_mp(status))
                self.assertEqual(mail.outbox, [])
                self.assertEqual(plan_de(self.psicologo), PLAN_PRO)

    def test_con_beneficio_vencido_si_manda_mail(self):
        self._ajuste(prueba_extendida_hasta=timezone.now() - timedelta(days=1))
        self._sincronizar(self._datos_mp("cancelled"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("plan Gratis", mail.outbox[0].subject)

    def test_cancelar_con_beneficio_no_manda_mail_y_lo_devuelve(self):
        hasta = timezone.now() + timedelta(days=15)
        self._ajuste(prueba_extendida_hasta=hasta)
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            cancelacion = services.cancelar_suscripcion(self.psicologo)
        self.assertEqual(mail.outbox, [])
        self.assertTrue(cancelacion.era_pro)
        self.assertEqual(cancelacion.beneficio.hasta, hasta)
        self.assertEqual(cancelacion.suscripcion.estado, Suscripcion.ESTADO_CANCELADA)

    def test_cancelar_sin_beneficio(self):
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("authorized"), self._datos_mp("cancelled", segundos=5),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            cancelacion = services.cancelar_suscripcion(self.psicologo)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(cancelacion.era_pro)
        self.assertIsNone(cancelacion.beneficio)

    def test_cancelar_pendiente_no_era_pro(self):
        Suscripcion.objects.filter(pk=self.suscripcion.pk).update(
            estado=Suscripcion.ESTADO_PENDIENTE, autorizada_en=None
        )
        self._ajuste(pro_regalado_hasta=timezone.now() + timedelta(days=30))
        self.mocks["obtener_preapproval"].side_effect = [
            self._datos_mp("pending"), self._datos_mp("cancelled", segundos=5),
        ]
        cancelacion = services.cancelar_suscripcion(self.psicologo)
        self.assertFalse(cancelacion.era_pro)
        self.assertIsNone(cancelacion.beneficio)


@override_settings(**PLANES)
class MotivoVencidoTests(_AjusteMixin, _PlanesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.ahora = timezone.now()

    def _estado(self):
        return services.estado_admin(self._fresco(), self.ahora)

    def test_lo_ultimo_que_termino_define_el_motivo(self):
        self._suscripcion(
            Suscripcion.ESTADO_CANCELADA, autorizada_en=self.ahora - timedelta(days=90),
            cancelada_en=self.ahora - timedelta(days=10),
        )
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_CANCELADO)
        self.assertEqual(estado.texto_vencido, "Pro cancelado")
        self._ajuste(pro_regalado_hasta=self.ahora - timedelta(days=2))
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_VENCIDO)
        self.assertEqual(estado.etiqueta, "Vencido/pausado")
        self.assertEqual(estado.motivo_vencido, services.VENCIDO_BENEFICIO)
        self.assertEqual(estado.texto_vencido, "Beneficio vencido")
        self.assertEqual(estado.vencio_en, self.ahora - timedelta(days=2))

    def test_pausada(self):
        self._suscripcion(Suscripcion.ESTADO_PAUSADA, autorizada_en=self.ahora - timedelta(days=40))
        self._ajuste(pro_regalado_hasta=self.ahora - timedelta(days=1))
        estado = self._estado()
        self.assertEqual(estado.estado, services.ESTADO_ADMIN_VENCIDO)
        self.assertEqual(estado.texto_vencido, "Pro pausado")
        self.assertEqual(estado.icono, "⏸")

    def test_beneficio_vencido_despues_de_cancelar_y_al_reves(self):
        self._suscripcion(
            Suscripcion.ESTADO_CANCELADA, autorizada_en=self.ahora - timedelta(days=90),
            cancelada_en=self.ahora - timedelta(days=1),
        )
        self._ajuste(pro_regalado_hasta=self.ahora - timedelta(days=10))
        # Lo último que terminó fue la suscripción: cancelado.
        self.assertEqual(self._estado().estado, services.ESTADO_ADMIN_CANCELADO)

    def test_no_vencido_sin_texto(self):
        self.assertEqual(self._estado().texto_vencido, "")


class BarraLateralPlanTests(_SuscripcionMixin, TestCase):
    def test_la_pantalla_de_planes_marca_plan_en_la_barra_lateral(self):
        self.mocks["obtener_preapproval"].return_value = self._datos_mp("pending")
        _cotizacion("1234.56")
        self.client.force_login(self.psicologo)
        contenido = self.client.get(reverse("planes:planes")).content.decode()
        self.assertEqual(contenido.count('aria-label="Secciones del panel"'), 1)
        self.assertLess(contenido.index("data-sidebar"), contenido.index("<main"))
        self.assertRegex(
            contenido,
            r'section-tabs__item--active" aria-current="page">.*?'
            r'<span class="sidebar__texto">Plan</span>',
        )
