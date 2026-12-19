import re
from datetime import date, time, timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import urlsplit

from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.db import connection
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from .forms import EditarTurnoForm, TurnoForm
from .models import (
    FichaPaciente,
    Horario,
    ObraSocial,
    ObraSocialProfesional,
    Paciente,
    Persona,
    Psicologo,
    Turno,
)
from . import services as services_mod
from .services import guardar_turno_con_paciente


class LoginFlowTests(TestCase):
    def setUp(self):
        self.user = Persona.objects.create_user(
            username="usuario",
            email="usuario@example.com",
            password="ClaveSegura123!",
            dni="12345678",
            genero="masculino",
            telefono="1122334455",
        )

    def test_login_redirects_to_agenda(self):
        response = self.client.post(
            reverse("usuarios:login"),
            {"email": "usuario@example.com", "password": "ClaveSegura123!"},
        )

        # Account without profile: the agenda then asks to complete it.
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        self.assertIn("_auth_user_id", self.client.session)

    def test_agenda_requires_login(self):
        response = self.client.get(reverse("turnos:agenda"))

        self.assertRedirects(
            response,
            f"{reverse('usuarios:login')}?next={reverse('turnos:agenda')}",
        )

    def test_logout_ends_session(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse("usuarios:logout"))

        self.assertRedirects(response, reverse("usuarios:login"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertRedirects(
            self.client.get(reverse("turnos:agenda")),
            f"{reverse('usuarios:login')}?next={reverse('turnos:agenda')}",
        )

    def test_registration_creates_psychologist_and_logs_in(self):
        response = self.client.post(
            reverse("usuarios:register"),
            {
                "email": "nueva@example.com",
                "dni": "87654321",
                "genero": "femenino",
                "telefono": "1199887766",
                "matricula": "MN-11111",
                "password1": "UnaClaveSegura123!",
                "password2": "UnaClaveSegura123!",
                "acepta_legal": "on",
            },
        )

        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        psicologo = Psicologo.objects.get(email="nueva@example.com")
        self.assertEqual(psicologo.email, "nueva@example.com")
        self.assertEqual(psicologo.genero, "femenino")
        self.assertEqual(psicologo.matricula, "MN-11111")
        self.assertIn("_auth_user_id", self.client.session)
        agenda_response = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(
            agenda_response.status_code,
            200,
            f"Agenda redirigió a {agenda_response.headers.get('Location')}",
        )
        self.assertContains(agenda_response, "Mi agenda")
        self.assertContains(agenda_response, "Cerrar sesión")

    def test_registration_creates_psychologist_account(self):
        response = self.client.post(
            reverse("usuarios:register"),
            {
                "email": "psicologa@example.com",
                "dni": "76543210",
                "genero": "otro",
                "telefono": "1199887766",
                "matricula": "MN-12345",
                "password1": "OtraClaveSegura123!",
                "password2": "OtraClaveSegura123!",
                "acepta_legal": "on",
            },
        )

        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        psicologo = Psicologo.objects.get(email="psicologa@example.com")
        self.assertEqual(psicologo.email, "psicologa@example.com")
        self.assertEqual(psicologo.matricula, "MN-12345")
        agenda_response = self.client.get(reverse("turnos:agenda"))
        self.assertContains(agenda_response, "Mi agenda")
        self.assertContains(agenda_response, "Cerrar sesión")

    def test_registration_rolls_back_persona_if_psychologist_creation_fails(self):
        with mock.patch(
            "usuarios.views.Psicologo.objects.create",
            side_effect=IntegrityError("fallo simulado"),
        ):
            response = self.client.post(
                reverse("usuarios:register"),
                {
                    "email": "atomica@example.com",
                    "dni": "81818181",
                    "genero": "femenino",
                    "telefono": "1199887766",
                    "matricula": "MN-81818",
                    "password1": "UnaClaveSegura123!",
                    "password2": "UnaClaveSegura123!",
                    "acepta_legal": "on",
                },
            )

        # Form error instead of a 500, and the Persona row was rolled back.
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("__all__"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(Persona.objects.filter(email="atomica@example.com").exists())

    def test_registration_race_on_email_is_reported_on_the_email_field(self):
        datos = {
            "email": "carrera@example.com",
            "dni": "82828282",
            "genero": "femenino",
            "telefono": "1199887766",
            "matricula": "MN-82828",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
            "acepta_legal": "on",
        }
        # Another signup with the same email committed after our form
        # validated it as free: simulate it by skipping the form's checks
        # (clean_email and the model's UniqueConstraint validation).
        ganador = Persona.objects.create_user(
            username="ganador", email="carrera@example.com", password="x"
        )

        with mock.patch(
            "usuarios.forms.RegisterForm.clean_email",
            lambda form: form.cleaned_data["email"].strip().lower(),
        ), mock.patch.object(Persona, "validate_constraints", return_value=None):
            response = self.client.post(reverse("usuarios:register"), datos)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("email"))
        self.assertEqual(
            list(Persona.objects.filter(email="carrera@example.com")), [ganador]
        )
        self.assertFalse(Persona.objects.filter(dni="82828282").exists())
        self.assertFalse(Psicologo.objects.filter(matricula="MN-82828").exists())

    def test_password_errors_use_browser_language(self):
        response = self.client.post(
            reverse("usuarios:register"),
            {
                "email": "nueva@example.com",
                "dni": "87654321",
                "genero": "masculino",
                "telefono": "1199887766",
                "matricula": "MN-22222",
                "password1": "nueva",
                "password2": "nueva",
            },
            HTTP_ACCEPT_LANGUAGE="es",
        )

        errors = str(response.context["form"].errors)
        self.assertEqual(response.status_code, 200)
        self.assertIn("contraseña", errors.lower())
        self.assertIn("8", errors)
        self.assertNotIn("This password", errors)

        english_response = self.client.post(
            reverse("usuarios:register"),
            {
                "email": "newuser@example.com",
                "dni": "65432109",
                "genero": "masculino",
                "telefono": "1199887766",
                "matricula": "MN-33333",
                "password1": "newuser",
                "password2": "newuser",
            },
            HTTP_ACCEPT_LANGUAGE="en",
        )
        english_errors = str(english_response.context["form"].errors)
        self.assertIn("This password", english_errors)

    def test_registration_validates_email_format_and_uniqueness(self):
        registration_data = {
            "email": "correo-invalido",
            "dni": "65432108",
            "genero": "masculino",
            "telefono": "1199887766",
            "matricula": "MN-44444",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
            "acepta_legal": "on",
        }

        invalid_email_response = self.client.post(
            reverse("usuarios:register"), registration_data
        )
        self.assertTrue(invalid_email_response.context["form"].has_error("email"))

        registration_data["email"] = self.user.email
        duplicate_email_response = self.client.post(
            reverse("usuarios:register"), registration_data
        )
        self.assertTrue(duplicate_email_response.context["form"].has_error("email"))

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        SITE_URL="https://psiquito.example",
    )
    def test_password_reset_email_link_changes_password(self):
        response = self.client.post(
            reverse("usuarios:password_reset"),
            {"email": self.user.email},
        )

        self.assertRedirects(response, reverse("usuarios:password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Restablecimiento de contraseña", mail.outbox[0].subject)
        # Built on SITE_URL, never on the request's Host.
        link_match = re.search(r"https://psiquito\.example/\S+", mail.outbox[0].body)
        self.assertIsNotNone(link_match)

        reset_path = urlsplit(link_match.group()).path
        confirm_response = self.client.get(reset_path, follow=True)
        self.assertContains(confirm_response, "Contraseña nueva")
        confirm_path = confirm_response.request["PATH_INFO"]
        response = self.client.post(
            confirm_path,
            {
                "new_password1": "NuevaClaveSegura123!",
                "new_password2": "NuevaClaveSegura123!",
                "acepta_legal": "on",
            },
        )

        self.assertRedirects(
            response, reverse("usuarios:password_reset_complete")
        )
        self.assertTrue(
            self.client.login(
                email="usuario@example.com",
                password="NuevaClaveSegura123!",
            )
        )


class SchedulingModelTests(TestCase):
    def test_multiple_patients_can_share_an_obra_social(self):
        obra_social = ObraSocial.objects.create(
            numero="OSDE-210", nombreObraSocial="OSDE"
        )
        for username, dni in (("paciente1", "11111111"), ("paciente2", "22222222")):
            Paciente.objects.create_user(
                username=username,
                email=f"{username}@example.com",
                password="ClaveSegura123!",
                dni=dni,
                genero="otro",
                telefono="1122334455",
                fechaNacimiento=date(1990, 1, 1),
                obraSocial=obra_social,
            )

        self.assertEqual(obra_social.paciente.count(), 2)

    def test_psychologist_can_have_multiple_schedule_blocks_per_day(self):
        psicologo = Psicologo.objects.create_user(
            username="psicologo",
            email="psicologo@example.com",
            password="ClaveSegura123!",
            dni="33333333",
            genero="otro",
            telefono="1122334455",
            matricula="MN-123",
        )
        Horario.objects.create(
            dia_semana=Horario.LUNES,
            horaInicio=time(9, 0),
            horaFin=time(12, 0),
            psicologo=psicologo,
        )
        Horario.objects.create(
            dia_semana=Horario.LUNES,
            horaInicio=time(16, 0),
            horaFin=time(20, 0),
            psicologo=psicologo,
        )

        self.assertEqual(psicologo.horarios.count(), 2)

    def test_psychologist_cannot_have_two_appointments_at_same_time(self):
        psicologo = Psicologo.objects.create_user(
            username="psicologo",
            email="psicologo@example.com",
            password="ClaveSegura123!",
            dni="44444444",
            genero="otro",
            telefono="1122334455",
            matricula="MN-456",
        )
        paciente = Paciente.objects.create_user(
            username="paciente",
            email="paciente@example.com",
            password="ClaveSegura123!",
            dni="55555555",
            genero="otro",
            telefono="1122334455",
            fechaNacimiento=date(1990, 1, 1),
        )
        psicologo.pacientes.add(paciente)
        segundo_paciente = Paciente.objects.create_user(
            username="paciente2",
            email="paciente2@example.com",
            password="ClaveSegura123!",
            dni="66666666",
            genero="otro",
            telefono="1122334455",
            fechaNacimiento=date(1990, 1, 1),
        )
        psicologo.pacientes.add(segundo_paciente)
        appointment = {
            "fecha": timezone.localdate() + timedelta(days=7),
            "hora": time(10, 0),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "1000.00",
            "paciente": paciente,
            "psicologo": psicologo,
        }
        Turno.objects.create(**appointment)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Turno.objects.create(**{**appointment, "paciente": segundo_paciente})

    def test_persona_email_is_unique_case_insensitive_and_normalized(self):
        persona = Persona.objects.create_user(
            username="mixta",
            email="  Mixta@Example.COM ",
            password="ClaveSegura123!",
            dni="12121212",
            genero="otro",
            telefono="1122334455",
        )
        persona.refresh_from_db()
        self.assertEqual(persona.email, "mixta@example.com")

        otra = Persona.objects.create(
            username="otra",
            email="otra@example.com",
            dni="13131313",
            genero="otro",
            telefono="1122334455",
        )
        # update() skips save(): the DB constraint itself is case-insensitive.
        with self.assertRaises(IntegrityError), transaction.atomic():
            Persona.objects.filter(pk=otra.pk).update(email="MIXTA@example.com")

        with self.assertRaises(ValidationError):
            Persona(
                username="tercera",
                email="MIXTA@EXAMPLE.COM",
                dni="14141414",
                genero="otro",
                telefono="1122334455",
            ).full_clean(exclude=["password"])

    def test_persona_email_is_required(self):
        self.assertFalse(Persona._meta.get_field("email").blank)

    def test_turno_fields_have_restricted_choices(self):
        self.assertEqual(
            {value for value, _ in Turno._meta.get_field("modalidad").choices},
            {Turno.MODALIDAD_PRESENCIAL, Turno.MODALIDAD_VIRTUAL},
        )
        self.assertEqual(
            {value for value, _ in Turno._meta.get_field("estado").choices},
            {
                Turno.ESTADO_PENDIENTE,
                Turno.ESTADO_CONFIRMADO,
                Turno.ESTADO_CANCELADO,
                Turno.ESTADO_REALIZADO,
                Turno.ESTADO_AUSENTE,
                Turno.ESTADO_POR_VERIFICAR,
                Turno.ESTADO_PENDIENTE_PAGO,
            },
        )
        self.assertNotIn(Turno.ESTADO_POR_VERIFICAR, Turno.ESTADOS_TURNO)
        self.assertNotIn(Turno.ESTADO_PENDIENTE_PAGO, Turno.ESTADOS_TURNO)


class TurnosAgendaAndCrudTests(TestCase):
    def setUp(self):
        self.psicologo = Psicologo.objects.create_user(
            username="dra_perez",
            email="dra_perez@example.com",
            first_name="Ana",
            last_name="Pérez",
            password="ClaveSegura123!",
            dni="10101010",
            genero="femenino",
            telefono="1122334455",
            matricula="MN-1001",
        )
        self.otro_psicologo = Psicologo.objects.create_user(
            username="dr_gomez",
            email="dr_gomez@example.com",
            first_name="Luis",
            last_name="Gómez",
            password="ClaveSegura123!",
            dni="20202020",
            genero="masculino",
            telefono="1122334466",
            matricula="MN-2002",
        )
        self.paciente = Paciente.objects.create_user(
            username="paciente_uno",
            email="maria@example.com",
            first_name="María",
            last_name="López",
            password="ClaveSegura123!",
            dni="30303030",
            genero="femenino",
            telefono="1133445566",
            fechaNacimiento=date(1995, 5, 10),
        )
        self.otro_paciente = Paciente.objects.create_user(
            username="paciente_dos",
            email="carlos@example.com",
            first_name="Carlos",
            last_name="Ruiz",
            password="ClaveSegura123!",
            dni="40404040",
            genero="masculino",
            telefono="1133445577",
            fechaNacimiento=date(1992, 8, 20),
        )
        self.psicologo.pacientes.add(self.paciente)
        self.otro_psicologo.pacientes.add(self.otro_paciente)
        self.hoy = timezone.localdate()
        self.turno_pendiente = Turno.objects.create(
            fecha=self.hoy + timedelta(days=4),
            hora=time(10, 0),
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_PENDIENTE,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )
        self.turno_otro = Turno.objects.create(
            fecha=self.hoy + timedelta(days=5),
            hora=time(11, 0),
            modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_CONFIRMADO,
            precio="18000.00",
            paciente=self.otro_paciente,
            psicologo=self.otro_psicologo,
        )

    def test_turnos_url_renders_role_specific_templates(self):
        self.client.force_login(self.psicologo)
        psicologo_resp = self.client.get(reverse("turnos:turnos"))
        self.assertEqual(psicologo_resp.status_code, 200)
        self.assertTemplateUsed(psicologo_resp, "turnos/agenda.html")
        self.assertEqual(list(psicologo_resp.context["turnos"]), [self.turno_pendiente])
        self.assertContains(psicologo_resp, "María López")
        self.assertNotContains(
            psicologo_resp, f"{self.turno_otro.fecha:%d/%m/%Y}"
        )

        self.client.force_login(self.paciente)
        paciente_resp = self.client.get(reverse("turnos:turnos"))
        self.assertEqual(paciente_resp.status_code, 200)
        self.assertTemplateUsed(paciente_resp, "turnos/mis_turnos_paciente.html")
        self.assertEqual(list(paciente_resp.context["turnos"]), [self.turno_pendiente])
        self.assertContains(paciente_resp, "Ana Pérez")
        self.assertContains(paciente_resp, "Sin confirmar")
        self.assertNotContains(paciente_resp, "Luis Gómez")

    def test_patient_can_filter_own_appointments_and_cannot_access_crud(self):
        turno_confirmado = Turno.objects.create(
            fecha=self.hoy + timedelta(days=6),
            hora=time(14, 0),
            modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_CONFIRMADO,
            precio="16000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )
        self.client.force_login(self.paciente)

        filtered = self.client.get(
            reverse("turnos:turnos"), {"estado": Turno.ESTADO_CONFIRMADO}
        )
        self.assertEqual(list(filtered.context["turnos"]), [turno_confirmado])
        self.assertContains(filtered, f"{turno_confirmado.fecha:%d/%m/%Y}")

        self.assertEqual(
            self.client.post(reverse("turnos:crear_turno"), {}).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse("turnos:editar_turno", args=[self.turno_pendiente.idTurno])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse(
                    "turnos:cambiar_estado_turno",
                    args=[self.turno_pendiente.idTurno],
                ),
                {"estado": Turno.ESTADO_CONFIRMADO},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:eliminar_turno", args=[self.turno_pendiente.idTurno])
            ).status_code,
            403,
        )

    def test_psychologist_can_create_turno_and_prevent_duplicate_slot(self):
        self.client.force_login(self.psicologo)
        self.psicologo.pacientes.add(self.otro_paciente)
        fecha = timezone.localdate() + timedelta(days=10)

        response = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "existente",
                "paciente": self.otro_paciente.pk,
                "fecha": fecha.isoformat(),
                "hora": "15:30",
                "modalidad": Turno.MODALIDAD_VIRTUAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "20000.00",
            },
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        self.assertTrue(
            Turno.objects.filter(
                psicologo=self.psicologo,
                paciente=self.otro_paciente,
                fecha=fecha,
                hora=time(15, 30),
            ).exists()
        )

        duplicate_response = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "existente",
                "paciente": self.paciente.pk,
                "fecha": fecha.isoformat(),
                "hora": "15:30",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_CONFIRMADO,
                "precio": "20000.00",
            },
        )
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertContains(
            duplicate_response,
            "Ese horario se superpone con otro turno reservado.",
        )

    def test_staff_booking_creates_and_reuses_patient_without_renaming(self):
        from .services import MENSAJE_PACIENTE_YA_EN_CARTERA

        self.client.force_login(self.psicologo)
        fecha = timezone.localdate() + timedelta(days=3)
        response = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "nuevo",
                "email": "NUEVA.PACIENTE@example.com",
                "nombre": "Lucía",
                "apellido": "Sosa",
                "dni": "70991234",
                "genero": "femenino",
                "telefono": "1144556677",
                "fechaNacimiento": "1998-04-03",
                "fecha": fecha.isoformat(),
                "hora": "12:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "22000.00",
            },
        )
        self.assertRedirects(response, reverse("turnos:agenda"))

        paciente = Paciente.objects.get(email="nueva.paciente@example.com")
        self.assertEqual(paciente.first_name, "Lucía")
        self.assertEqual(paciente.last_name, "Sosa")
        self.assertFalse(paciente.has_usable_password())
        turno = Turno.objects.get(paciente=paciente)
        self.assertEqual(turno.psicologo, self.psicologo)
        self.assertEqual(turno.duracion_minutos, 60)
        self.assertTrue(self.psicologo.pacientes.filter(pk=paciente.pk).exists())

        second_fecha = fecha + timedelta(days=1)
        datos_turno = {
            "fecha": second_fecha.isoformat(),
            "hora": "12:00",
            "modalidad": Turno.MODALIDAD_VIRTUAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "22000.00",
        }
        # As "paciente nuevo" the email is no longer resolved to the existing
        # patient: the error points to "Paciente existente".
        repetido = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "nuevo",
                "email": "NUEVA.PACIENTE@EXAMPLE.COM",
                "nombre": "Lucía Elena",
                "apellido": "Sosa",
                "telefono": "1144556677",
                **datos_turno,
            },
        )
        self.assertEqual(repetido.status_code, 200)
        self.assertEqual(
            repetido.context["form"].errors["email"], [MENSAJE_PACIENTE_YA_EN_CARTERA]
        )
        self.assertEqual(Turno.objects.filter(paciente=paciente).count(), 1)

        second_response = self.client.post(
            reverse("turnos:crear_turno"),
            {
                "modo_paciente": "existente",
                "paciente": paciente.pk,
                # Ignored in "existente" mode.
                "email": "otro@example.com",
                "nombre": "Lucía Elena",
                **datos_turno,
            },
        )
        self.assertRedirects(second_response, reverse("turnos:agenda"))
        paciente.refresh_from_db()
        # Only the patient edits their personal data: a second booking with a
        # different name reuses the account without renaming it.
        self.assertEqual(paciente.first_name, "Lucía")
        self.assertEqual(paciente.last_name, "Sosa")
        self.assertEqual(paciente.email, "nueva.paciente@example.com")
        self.assertEqual(
            Paciente.objects.filter(email__iexact="nueva.paciente@example.com").count(),
            1,
        )
        self.assertEqual(Turno.objects.filter(paciente=paciente).count(), 2)

    def test_overlapping_range_is_rejected_but_adjacent_slot_is_allowed(self):
        fecha = timezone.localdate() + timedelta(days=2)
        Turno.objects.create(
            fecha=fecha,
            hora=time(10, 0),
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_CONFIRMADO,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )

        overlapping = TurnoForm(
            data={
                "modo_paciente": "existente",
                "paciente": self.paciente.pk,
                "fecha": fecha.isoformat(),
                "hora": "10:30",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "15000.00",
            },
            psicologo=self.psicologo,
        )
        self.assertFalse(overlapping.is_valid())
        self.assertIn(
            "Ese horario se superpone con otro turno reservado.",
            str(overlapping.errors),
        )

        adjacent = TurnoForm(
            data={
                "modo_paciente": "existente",
                "paciente": self.paciente.pk,
                "fecha": fecha.isoformat(),
                "hora": "11:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "15000.00",
            },
            psicologo=self.psicologo,
        )
        self.assertTrue(adjacent.is_valid(), adjacent.errors)

    def test_public_three_step_booking_creates_patient_and_uses_professional_settings(self):
        hoy = timezone.localdate()
        # Primer lunes a 8 días o más: el turno del setUp (hoy + 4 días, 10:00)
        # nunca cae en ese día, así que no ocupa el horario de las 10:00.
        base = hoy + timedelta(days=8)
        fecha = base + timedelta(days=(7 - base.weekday()) % 7)
        self.psicologo.duracion_turno_minutos = 60
        self.psicologo.precio_turno = "24500.00"
        self.psicologo.save(update_fields=("duracion_turno_minutos", "precio_turno"))
        Horario.objects.create(
            dia_semana=fecha.weekday(),
            horaInicio=time(9, 0),
            horaFin=time(11, 0),
            psicologo=self.psicologo,
        )

        slug = self.psicologo.slug
        day_and_time = self.client.get(
            reverse("turnos:agenda_publica", args=[slug]),
            {"fecha": fecha.isoformat()},
        )
        self.assertEqual(day_and_time.status_code, 200)
        self.assertContains(day_and_time, "09:00")
        self.assertContains(day_and_time, "10:00")

        selected_slot = self.client.post(
            reverse("turnos:agenda_publica", args=[slug]),
            {
                "fecha": fecha.isoformat(),
                "hora": "09:00",
                "modalidad": Turno.MODALIDAD_VIRTUAL,
            },
        )
        self.assertRedirects(selected_slot, reverse("turnos:reserva_datos", args=[slug]))

        patient_details = self.client.post(
            reverse("turnos:reserva_datos", args=[slug]),
            {
                "email": "reserva.publica@example.com",
                "nombre": "Sofía",
                "apellido": "Díaz",
                "telefono": "1144556688",
            },
        )
        self.assertRedirects(
            patient_details, reverse("turnos:reserva_confirmar", args=[slug])
        )
        confirmation = self.client.get(reverse("turnos:reserva_confirmar", args=[slug]))
        self.assertContains(confirmation, "Sofía Díaz")
        self.assertContains(confirmation, "$ 24.500")

        with self.captureOnCommitCallbacks(execute=True):
            held = self.client.post(reverse("turnos:reserva_confirmar", args=[slug]), {"acepta_legal": "on"})
        self.assertEqual(held.status_code, 200)
        self.assertTemplateUsed(held, "turnos/reserva_revisa_tu_mail.html")
        self.assertFalse(Paciente.objects.filter(email="reserva.publica@example.com").exists())

        link = RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1)
        completed = self.client.post(link)
        self.assertEqual(completed.status_code, 200)
        self.assertContains(completed, "Tu turno quedó reservado")
        paciente = Paciente.objects.get(email="reserva.publica@example.com")
        self.assertFalse(paciente.has_usable_password())
        turno = Turno.objects.get(paciente=paciente)
        self.assertEqual(turno.psicologo, self.psicologo)
        self.assertEqual(turno.duracion_minutos, 60)
        self.assertEqual(turno.precio, Decimal("24500.00"))

    def test_cancelled_turn_releases_its_exact_start_time(self):
        fecha = timezone.localdate() + timedelta(days=2)
        Turno.objects.create(
            fecha=fecha,
            hora=time(10, 0),
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_CANCELADO,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )
        form = TurnoForm(
            data={
                "modo_paciente": "existente",
                "paciente": self.paciente.pk,
                "fecha": fecha.isoformat(),
                "hora": "10:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "15000.00",
            },
            psicologo=self.psicologo,
        )

        self.assertTrue(form.is_valid(), form.errors)
        guardar_turno_con_paciente(
            self.psicologo,
            form.cleaned_data,
            paciente=form.paciente_elegido,
            paciente_de_cartera=True,
        )
        self.assertEqual(
            Turno.objects.filter(
                psicologo=self.psicologo,
                fecha=fecha,
                hora=time(10, 0),
                estado=Turno.ESTADO_PENDIENTE,
            ).count(),
            1,
        )

    def test_turno_form_rejects_past_slot_but_allows_editing_historical_details(self):
        fecha_pasada = timezone.localdate() - timedelta(days=1)
        data = {
            "modo_paciente": "existente",
            "paciente": self.paciente.pk,
            "fecha": fecha_pasada.isoformat(),
            "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "15000.00",
        }

        new_form = TurnoForm(data=data, psicologo=self.psicologo)
        self.assertFalse(new_form.is_valid())
        self.assertIn("fecha", new_form.errors)

        historical_turno = Turno.objects.create(
            fecha=fecha_pasada,
            hora=time(10, 0),
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_REALIZADO,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )
        data["estado"] = Turno.ESTADO_REALIZADO
        edit_form = EditarTurnoForm(
            data=data,
            instancia=historical_turno,
            psicologo=self.psicologo,
        )
        self.assertTrue(edit_form.is_valid(), edit_form.errors)

    def test_psychologist_can_edit_change_estado_and_delete_own_turno(self):
        self.client.force_login(self.psicologo)
        nueva_fecha = self.hoy + timedelta(days=7)

        edit_page = self.client.get(
            reverse("turnos:editar_turno", args=[self.turno_pendiente.idTurno])
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertContains(edit_page, "Editar turno")

        edit_resp = self.client.post(
            reverse("turnos:editar_turno", args=[self.turno_pendiente.idTurno]),
            {
                "email": self.paciente.email,
                "nombre": self.paciente.first_name,
                "apellido": self.paciente.last_name,
                "fecha": nueva_fecha.isoformat(),
                "hora": "12:00",
                "modalidad": Turno.MODALIDAD_VIRTUAL,
                "estado": Turno.ESTADO_CONFIRMADO,
                "precio": "19500.00",
            },
        )
        self.assertRedirects(edit_resp, reverse("turnos:agenda"))
        self.turno_pendiente.refresh_from_db()
        self.assertEqual(self.turno_pendiente.fecha, nueva_fecha)
        self.assertEqual(self.turno_pendiente.modalidad, Turno.MODALIDAD_VIRTUAL)
        self.assertEqual(self.turno_pendiente.estado, Turno.ESTADO_CONFIRMADO)

        for nuevo_estado in (
            Turno.ESTADO_CANCELADO,
            Turno.ESTADO_PENDIENTE,
            Turno.ESTADO_REALIZADO,
        ):
            status_resp = self.client.post(
                reverse(
                    "turnos:cambiar_estado_turno",
                    args=[self.turno_pendiente.idTurno],
                ),
                {"estado": nuevo_estado},
            )
            self.assertRedirects(status_resp, reverse("turnos:agenda"))
            self.turno_pendiente.refresh_from_db()
            self.assertEqual(self.turno_pendiente.estado, nuevo_estado)

        delete_resp = self.client.post(
            reverse("turnos:eliminar_turno", args=[self.turno_pendiente.idTurno])
        )
        self.assertRedirects(delete_resp, reverse("turnos:agenda"))
        self.assertFalse(
            Turno.objects.filter(idTurno=self.turno_pendiente.idTurno).exists()
        )

    def test_psychologist_cannot_modify_other_psychologist_turno(self):
        self.client.force_login(self.psicologo)

        self.assertEqual(
            self.client.get(
                reverse("turnos:editar_turno", args=[self.turno_otro.idTurno])
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse(
                    "turnos:cambiar_estado_turno",
                    args=[self.turno_otro.idTurno],
                ),
                {"estado": Turno.ESTADO_CANCELADO},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:eliminar_turno", args=[self.turno_otro.idTurno])
            ).status_code,
            404,
        )
        self.assertTrue(
            Turno.objects.filter(idTurno=self.turno_otro.idTurno).exists()
        )

    def test_create_form_starts_empty_and_renders_new_patient_fields(self):
        # El alta nace sin paciente elegido y ofrece los dos caminos; los
        # campos de paciente nuevo no llevan "required" en el HTML porque
        # pueden quedar ocultos (modo existente).
        self.client.force_login(self.psicologo)

        agenda_response = self.client.get(reverse("turnos:agenda"))
        form = agenda_response.context["form"]
        self.assertNotIn("email", form.initial)
        self.assertNotIn("paciente", form.initial)
        self.assertEqual(form.modo_paciente, "existente")
        self.assertContains(agenda_response, 'name="modo_paciente"')
        self.assertContains(agenda_response, 'name="paciente"')
        self.assertContains(agenda_response, 'name="dni"')
        self.assertNotContains(agenda_response, 'name="password"')
        self.assertContains(
            agenda_response,
            '<input type="email" name="email" maxlength="254" id="id_email">',
            html=True,
        )

    def _fecha_con_horario(self):
        """Create a Horario for next week's same weekday and return that date."""
        fecha = self.hoy + timedelta(days=7)
        Horario.objects.create(
            dia_semana=fecha.weekday(),
            horaInicio=time(9, 0),
            horaFin=time(11, 0),
            psicologo=self.psicologo,
        )
        return fecha

    def _url_reserva(self, nombre):
        return reverse(f"turnos:{nombre}", args=[self.psicologo.slug])

    def _elegir_horario_publico(self, fecha):
        return self.client.post(
            self._url_reserva("agenda_publica"),
            {
                "fecha": fecha.isoformat(),
                "hora": "09:00",
                "modalidad": Turno.MODALIDAD_VIRTUAL,
            },
        )

    def test_public_booking_with_existing_email_holds_slot_without_exposing_data(self):
        fecha = self._fecha_con_horario()
        self.assertRedirects(
            self._elegir_horario_publico(fecha), self._url_reserva("reserva_datos")
        )

        response = self.client.post(
            self._url_reserva("reserva_datos"),
            {
                "email": "  CARLOS@example.com ",
                "nombre": "Intruso",
                "apellido": "Malicioso",
                "telefono": "1100000000",
            },
        )
        # No login is asked: the booking goes on to the last step.
        self.assertRedirects(response, self._url_reserva("reserva_confirmar"))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url_reserva("reserva_confirmar"), {"acepta_legal": "on"})

        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        self.assertContains(response, "c***@example.com")
        self.assertNotContains(response, "carlos@example.com")
        for dato in (
            self.otro_paciente.first_name,
            self.otro_paciente.last_name,
            self.otro_paciente.dni,
            self.otro_paciente.telefono,
            "1992-08-20",
        ):
            self.assertNotContains(response, dato)

        retencion = Turno.objects.get(psicologo=self.psicologo, fecha=fecha)
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertEqual(retencion.paciente_id, self.otro_paciente.pk)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["carlos@example.com"])

        # The typed data never modifies the existing account.
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")
        self.assertEqual(self.otro_paciente.last_name, "Ruiz")
        self.assertEqual(self.otro_paciente.telefono, "1133445577")
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.otro_paciente.pk).exists())

    def test_public_unbound_form_does_not_prefill_existing_patient(self):
        fecha = self._fecha_con_horario()
        self._elegir_horario_publico(fecha)

        response = self.client.get(self._url_reserva("reserva_datos"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.paciente.email)
        self.assertNotContains(response, self.paciente.dni)

    def test_public_confirm_with_existing_email_in_session_only_holds(self):
        fecha = self._fecha_con_horario()
        self._elegir_horario_publico(fecha)
        session = self.client.session
        reserva = session["turnos_reserva_publica"]
        reserva["paciente"] = {
            "email": self.otro_paciente.email,
            "nombre": "Intruso",
            "apellido": "Malicioso",
            "dni": "99999999",
            "genero": "otro",
            "telefono": "1100000000",
            "fechaNacimiento": "1990-01-01",
            "password_hash": "x",
        }
        session["turnos_reserva_publica"] = reserva
        session.save()

        response = self.client.post(self._url_reserva("reserva_confirmar"), {"acepta_legal": "on"})

        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")
        self.assertEqual(self.otro_paciente.dni, "40404040")
        self.assertEqual(
            list(
                Turno.objects.filter(psicologo=self.psicologo, fecha=fecha).values_list(
                    "estado", flat=True
                )
            ),
            [Turno.ESTADO_POR_VERIFICAR],
        )
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.otro_paciente.pk).exists())

    def _inyectar_paciente_en_reserva(self, **datos):
        session = self.client.session
        reserva = session["turnos_reserva_publica"]
        reserva["paciente"] = {
            "email": "nuevo.paciente@example.com",
            "nombre": "Nuevo",
            "apellido": "Paciente",
            "dni": "77777777",
            "genero": "otro",
            "telefono": "1100000000",
            "fechaNacimiento": "1990-01-01",
            "password_hash": "x",
            **datos,
        }
        session["turnos_reserva_publica"] = reserva
        session.save()

    def test_public_confirm_ignores_dni_injected_in_session(self):
        fecha = self._fecha_con_horario()
        self._elegir_horario_publico(fecha)
        self._inyectar_paciente_en_reserva(dni=self.otro_paciente.dni)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url_reserva("reserva_confirmar"), {"acepta_legal": "on"})

        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        retencion = Turno.objects.get(reserva_email="nuevo.paciente@example.com")
        self.assertEqual(retencion.reserva_telefono, "1100000000")
        self.client.post(RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1))
        nuevo = Paciente.objects.get(email="nuevo.paciente@example.com")
        self.assertIsNone(nuevo.dni)
        self.assertIsNone(nuevo.fechaNacimiento)
        self.assertFalse(nuevo.has_usable_password())

    def test_public_hold_never_creates_accounts_so_a_race_is_harmless(self):
        fecha = self._fecha_con_horario()
        self._elegir_horario_publico(fecha)
        self._inyectar_paciente_en_reserva(email="CARLOS@Example.com")

        # The account "appears" after the lookup: the hold is still created
        # (no account is inserted, so there is no collision nor misleading
        # message); confirming resolves the email again.
        with mock.patch(
            "turnos.services.clasificar_email_reserva",
            return_value=(services_mod.RETENCION_EMAIL_NUEVO, None),
        ), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url_reserva("reserva_confirmar"), {"acepta_legal": "on"})

        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        self.assertEqual(Persona.objects.filter(email__iexact="carlos@example.com").count(), 1)
        turno = Turno.objects.get(psicologo=self.psicologo, fecha=fecha)
        self.assertEqual(turno.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertIsNone(turno.paciente_id)

        self.client.post(RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1))
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(turno.paciente_id, self.otro_paciente.pk)
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")

    def test_public_booking_login_by_email_returns_to_reserva_datos(self):
        fecha = self._fecha_con_horario()
        self._elegir_horario_publico(fecha)
        datos = self.client.get(self._url_reserva("reserva_datos"))
        self.assertNotContains(datos, "Iniciá sesión")
        login_url = (
            f"{reverse('usuarios:login')}?next={self._url_reserva('reserva_datos')}"
        )
        self.assertEqual(
            self.client.get(login_url).context["next"],
            self._url_reserva("reserva_datos"),
        )

        response = self.client.post(
            login_url,
            {
                "email": "  Carlos@EXAMPLE.com ",
                "password": "ClaveSegura123!",
                "next": self._url_reserva("reserva_datos"),
            },
        )

        self.assertRedirects(
            response,
            self._url_reserva("reserva_datos"),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            int(self.client.session["_auth_user_id"]), self.otro_paciente.pk
        )
        self.assertRedirects(
            self.client.get(self._url_reserva("reserva_datos")),
            self._url_reserva("reserva_confirmar"),
        )

    def test_staff_booking_with_non_patient_email_is_rejected(self):
        self.client.force_login(self.psicologo)
        datos = {
            "modo_paciente": "nuevo",
            "email": self.otro_psicologo.email.upper(),
            "nombre": "Mail",
            "apellido": "Ajeno",
            "dni": "88888888",
            "genero": "otro",
            "telefono": "1100000000",
            "fechaNacimiento": "1990-01-01",
            "fecha": (self.hoy + timedelta(days=9)).isoformat(),
            "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "15000.00",
        }

        response = self.client.post(reverse("turnos:crear_turno"), datos)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("email"))
        self.assertFalse(Persona.objects.filter(dni="88888888").exists())

    def test_service_translates_email_collision_for_staff(self):
        from .services import CuentaExistente

        datos = {
            "email": self.otro_psicologo.email,
            "nombre": "Mail",
            "apellido": "Ajeno",
            "dni": "88888888",
            "genero": "otro",
            "telefono": "1100000000",
            "fechaNacimiento": date(1990, 1, 1),
            "password_hash": "x",
            "fecha": self.hoy + timedelta(days=9),
            "hora": time(10, 0),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }

        with self.assertRaises(CuentaExistente):
            guardar_turno_con_paciente(self.psicologo, datos, datos)
        self.assertFalse(Persona.objects.filter(dni="88888888").exists())

    def test_logged_in_patient_books_with_own_account_and_joins_roster(self):
        fecha = self._fecha_con_horario()
        self.client.force_login(self.otro_paciente)

        self.assertRedirects(
            self._elegir_horario_publico(fecha), self._url_reserva("reserva_confirmar")
        )
        self.assertRedirects(
            self.client.get(self._url_reserva("reserva_datos")),
            self._url_reserva("reserva_confirmar"),
        )
        confirmation = self.client.get(self._url_reserva("reserva_confirmar"))
        self.assertContains(confirmation, "Carlos Ruiz")
        self.assertContains(confirmation, self.otro_paciente.email)

        completed = self.client.post(self._url_reserva("reserva_confirmar"), {"acepta_legal": "on"})

        self.assertEqual(completed.status_code, 200)
        self.assertTemplateUsed(completed, "turnos/reserva_confirmada.html")
        turno = Turno.objects.get(psicologo=self.psicologo, fecha=fecha)
        self.assertEqual(turno.paciente_id, self.otro_paciente.pk)
        self.assertTrue(
            self.psicologo.pacientes.filter(pk=self.otro_paciente.pk).exists()
        )
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")

    def test_staff_cannot_book_other_psychologists_patient_nor_see_their_data(self):
        from .services import MENSAJE_EMAIL_YA_REGISTRADO

        self.client.force_login(self.psicologo)
        fecha = self.hoy + timedelta(days=9)
        datos = {
            "modo_paciente": "nuevo",
            "email": self.otro_paciente.email,
            "nombre": "Otro",
            "apellido": "Nombre",
            "telefono": "1100000000",
            "fecha": fecha.isoformat(),
            "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "15000.00",
        }

        bound = TurnoForm(data=datos, psicologo=self.psicologo)
        self.assertNotEqual(bound["dni"].value(), self.otro_paciente.dni)
        self.assertIsNone(bound["fechaNacimiento"].value())

        response = self.client.post(reverse("turnos:crear_turno"), datos)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["email"],
            [MENSAJE_EMAIL_YA_REGISTRADO],
        )
        self.assertNotContains(response, "Carlos")
        self.assertNotContains(response, "Ruiz")
        self.assertNotContains(response, self.otro_paciente.telefono)
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")
        self.assertEqual(self.otro_paciente.last_name, "Ruiz")
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.otro_paciente.pk).exists()
        )
        self.assertFalse(
            Turno.objects.filter(
                psicologo=self.psicologo, paciente=self.otro_paciente
            ).exists()
        )

    def test_service_rejects_other_psychologists_patient_for_staff(self):
        from .services import MENSAJE_EMAIL_YA_REGISTRADO, CuentaExistente

        datos = {
            "email": self.otro_paciente.email,
            "nombre": "Otro",
            "apellido": "Nombre",
            "fecha": self.hoy + timedelta(days=9),
            "hora": time(10, 0),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }

        with self.assertRaisesMessage(
            CuentaExistente, MENSAJE_EMAIL_YA_REGISTRADO
        ):
            guardar_turno_con_paciente(self.psicologo, datos, datos)

        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.otro_paciente.pk).exists()
        )
        self.assertFalse(
            Turno.objects.filter(
                psicologo=self.psicologo, paciente=self.otro_paciente
            ).exists()
        )
        self.otro_paciente.refresh_from_db()
        self.assertEqual(self.otro_paciente.first_name, "Carlos")

    def test_staff_service_new_patient_never_reuses_patient_in_roster(self):
        from .services import MENSAJE_PACIENTE_YA_EN_CARTERA, CuentaExistente

        datos = {
            "email": "  MARIA@EXAMPLE.COM ",
            "nombre": "Otro",
            "apellido": "Nombre",
            "fecha": self.hoy + timedelta(days=9),
            "hora": time(10, 0),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }

        with self.assertRaisesMessage(CuentaExistente, MENSAJE_PACIENTE_YA_EN_CARTERA):
            guardar_turno_con_paciente(self.psicologo, datos, datos)

        self.assertFalse(Turno.objects.filter(fecha=datos["fecha"]).exists())
        self.paciente.refresh_from_db()
        self.assertEqual(self.paciente.first_name, "María")
        self.assertEqual(self.paciente.last_name, "López")
        self.assertEqual(self.paciente.email, "maria@example.com")

    def test_staff_form_rejects_line_breaks_and_control_chars_in_names(self):
        base = {
            "modo_paciente": "nuevo",
            "email": "nuevo.control@example.com",
            "nombre": "Juan",
            "apellido": "Pérez",
            "telefono": "1100000000",
            "fecha": (self.hoy + timedelta(days=9)).isoformat(),
            "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "15000.00",
        }
        for campo, valor in (
            ("nombre", "Juan\r\nBcc: x@example.com"),
            ("apellido", "Pérez\nX"),
            ("nombre", "Ju\x00an"),
            ("apellido", "Pé\u2028rez"),
        ):
            form = TurnoForm(data={**base, campo: valor}, psicologo=self.psicologo)
            self.assertFalse(form.is_valid(), (campo, valor))
            self.assertIn(campo, form.errors)
        self.assertTrue(TurnoForm(data=base, psicologo=self.psicologo).is_valid())

    def test_staff_new_patient_requires_account_fields(self):
        form = TurnoForm(
            data={
                "modo_paciente": "nuevo",
                "email": "sin.datos@example.com",
                "nombre": "Sin",
                "apellido": "Datos",
                "fecha": (self.hoy + timedelta(days=9)).isoformat(),
                "hora": "10:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE,
                "precio": "15000.00",
            },
            psicologo=self.psicologo,
        )

        self.assertFalse(form.is_valid())
        for campo in ("telefono",):
            self.assertIn(campo, form.errors)
        # DNI, género y fecha de nacimiento son opcionales.
        for campo in ("dni", "genero", "fechaNacimiento"):
            self.assertNotIn(campo, form.errors)

    def test_reactivating_cancelled_turno_with_conflict_is_rejected(self):
        self.client.force_login(self.psicologo)
        self.turno_pendiente.estado = Turno.ESTADO_CANCELADO
        self.turno_pendiente.save(update_fields=["estado"])
        Turno.objects.create(
            fecha=self.turno_pendiente.fecha,
            hora=self.turno_pendiente.hora,
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_CONFIRMADO,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )

        for nuevo_estado in (Turno.ESTADO_PENDIENTE, Turno.ESTADO_CONFIRMADO):
            response = self.client.post(
                reverse(
                    "turnos:cambiar_estado_turno",
                    args=[self.turno_pendiente.idTurno],
                ),
                {"estado": nuevo_estado},
                follow=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "No se puede reactivar el turno")
            self.turno_pendiente.refresh_from_db()
            self.assertEqual(self.turno_pendiente.estado, Turno.ESTADO_CANCELADO)

    def test_reactivating_cancelled_turno_with_partial_overlap_is_rejected(self):
        self.client.force_login(self.psicologo)
        self.turno_pendiente.estado = Turno.ESTADO_CANCELADO
        self.turno_pendiente.save(update_fields=["estado"])
        Turno.objects.create(
            fecha=self.turno_pendiente.fecha,
            hora=time(10, 30),
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_PENDIENTE,
            precio="15000.00",
            paciente=self.paciente,
            psicologo=self.psicologo,
        )

        self.client.post(
            reverse(
                "turnos:cambiar_estado_turno",
                args=[self.turno_pendiente.idTurno],
            ),
            {"estado": Turno.ESTADO_CONFIRMADO},
        )

        self.turno_pendiente.refresh_from_db()
        self.assertEqual(self.turno_pendiente.estado, Turno.ESTADO_CANCELADO)

    def test_public_pages_show_login_link_to_anonymous_users(self):
        response = self.client.get(self._url_reserva("agenda_publica"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Cerrar sesión")
        self.assertContains(response, f'href="{reverse("usuarios:login")}"')
        self.assertContains(response, "Ingresar")

    def test_patient_can_have_two_psychologists_without_sharing_their_agendas(self):
        self.otro_psicologo.pacientes.add(self.paciente)
        turno_con_otro_psicologo = Turno.objects.create(
            fecha=self.hoy + timedelta(days=11),
            hora=time(16, 0),
            modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_CONFIRMADO,
            precio="17000.00",
            paciente=self.paciente,
            psicologo=self.otro_psicologo,
        )

        self.client.force_login(self.psicologo)
        primera_agenda = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(
            list(primera_agenda.context["turnos"]),
            [self.turno_pendiente],
        )

        self.client.force_login(self.otro_psicologo)
        segunda_agenda = self.client.get(reverse("turnos:agenda"))
        self.assertIn(turno_con_otro_psicologo, segunda_agenda.context["turnos"])
        self.assertNotIn(self.turno_pendiente, segunda_agenda.context["turnos"])

        self.client.force_login(self.paciente)
        mis_turnos = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(
            set(mis_turnos.context["turnos"]),
            {self.turno_pendiente, turno_con_otro_psicologo},
        )

    def test_turno_rejects_patient_not_linked_to_psychologist(self):
        with self.assertRaises(ValidationError) as context:
            Turno.objects.create(
                fecha=self.hoy + timedelta(days=10),
                hora=time(16, 0),
                modalidad=Turno.MODALIDAD_PRESENCIAL,
                estado=Turno.ESTADO_PENDIENTE,
                precio="15000.00",
                paciente=self.otro_paciente,
                psicologo=self.psicologo,
            )
        self.assertIn(
            "El paciente no pertenece a la cartera de este psicólogo.",
            context.exception.message_dict["paciente"],
        )


class _PsicologoYPacienteMixin:
    """Shared fixtures for schedule and calendar tests."""

    def _crear_actores(self):
        self.psicologo = Psicologo.objects.create_user(
            username="dra_horarios",
            email="dra_horarios@example.com",
            first_name="Ana",
            last_name="Horarios",
            password="ClaveSegura123!",
            dni="51000001",
            genero="femenino",
            telefono="1122334455",
            matricula="MN-5001",
        )
        self.otro_psicologo = Psicologo.objects.create_user(
            username="dr_ajeno",
            email="dr_ajeno@example.com",
            first_name="Luis",
            last_name="Ajeno",
            password="ClaveSegura123!",
            dni="51000002",
            genero="masculino",
            telefono="1122334466",
            matricula="MN-5002",
        )
        self.paciente = Paciente.objects.create_user(
            username="paciente_cal",
            email="paciente.cal@example.com",
            first_name="Marta",
            last_name="Calendario",
            password="ClaveSegura123!",
            dni="51000003",
            genero="femenino",
            telefono="1133445566",
            fechaNacimiento=date(1990, 1, 1),
        )
        self.paciente_ajeno = Paciente.objects.create_user(
            username="paciente_ajeno",
            email="ajeno@example.com",
            first_name="Pedro",
            last_name="Ajeno",
            password="ClaveSegura123!",
            dni="51000004",
            genero="masculino",
            telefono="1133445577",
            fechaNacimiento=date(1991, 1, 1),
        )
        self.psicologo.pacientes.add(self.paciente)
        self.otro_psicologo.pacientes.add(self.paciente_ajeno)
        # Lunes de una semana futura: todos los turnos de prueba son futuros.
        hoy = timezone.localdate()
        self.lunes = hoy - timedelta(days=hoy.weekday()) + timedelta(days=14)

    def _turno(self, fecha, hora, estado=Turno.ESTADO_CONFIRMADO, psicologo=None,
               paciente=None, duracion=60):
        return Turno.objects.create(
            fecha=fecha,
            hora=hora,
            duracion_minutos=duracion,
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=estado,
            precio="10000.00",
            paciente=paciente or self.paciente,
            psicologo=psicologo or self.psicologo,
        )


class HorariosAtencionTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def _horario(self, dia, inicio, fin, psicologo=None):
        return Horario.objects.create(
            dia_semana=dia,
            horaInicio=inicio,
            horaFin=fin,
            psicologo=psicologo or self.psicologo,
        )

    def test_requiere_login_y_rol_psicologo(self):
        horario = self._horario(Horario.LUNES, time(9), time(12))
        url = reverse("turnos:horarios")
        self.assertRedirects(
            self.client.get(url), f"{reverse('usuarios:login')}?next={url}"
        )

        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(
            self.client.post(
                url, {"dia_semana": 1, "horaInicio": "09:00", "horaFin": "10:00"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                reverse("turnos:editar_horario", args=[horario.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:eliminar_horario", args=[horario.pk])
            ).status_code,
            403,
        )
        self.assertFalse(Horario.objects.filter(dia_semana=1).exists())
        self.assertTrue(Horario.objects.filter(pk=horario.pk).exists())

    def test_lista_rutina_semanal_con_dias_cerrados(self):
        self._horario(Horario.LUNES, time(9), time(12))
        self._horario(Horario.LUNES, time(16), time(20))
        self._horario(Horario.LUNES, time(8), time(9), psicologo=self.otro_psicologo)
        self.client.force_login(self.psicologo)

        response = self.client.get(reverse("turnos:horarios"))

        self.assertEqual(response.status_code, 200)
        rutina = response.context["rutina"]
        self.assertEqual([dia["nombre"] for dia in rutina][0], "Lunes")
        self.assertEqual(len(rutina), 7)
        self.assertEqual(
            [(h.horaInicio, h.horaFin) for h in rutina[0]["tramos"]],
            [(time(9), time(12)), (time(16), time(20))],
        )
        self.assertTrue(all(not dia["tramos"] for dia in rutina[1:]))
        self.assertContains(response, "No atendés", count=6)
        self.assertNotContains(response, "08:00 – 09:00")

    def test_crear_tramo(self):
        self.client.force_login(self.psicologo)

        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": Horario.MIERCOLES, "horaInicio": "09:00", "horaFin": "13:00"},
        )

        self.assertRedirects(response, reverse("turnos:horarios"))
        horario = Horario.objects.get(psicologo=self.psicologo)
        self.assertEqual(horario.dia_semana, Horario.MIERCOLES)
        self.assertEqual((horario.horaInicio, horario.horaFin), (time(9), time(13)))

    def test_inicio_debe_ser_anterior_al_fin(self):
        self.client.force_login(self.psicologo)
        for inicio, fin in (("12:00", "09:00"), ("10:00", "10:00")):
            response = self.client.post(
                reverse("turnos:horarios"),
                {"dia_semana": Horario.LUNES, "horaInicio": inicio, "horaFin": fin},
            )
            self.assertEqual(response.status_code, 200)
            self.assertFormError(
                response.context["form"],
                "horaFin",
                "La hora de fin debe ser posterior a la de inicio.",
            )
        self.assertFalse(Horario.objects.exists())
        with self.assertRaises(ValidationError):
            Horario(
                dia_semana=0, horaInicio=time(12), horaFin=time(9),
                psicologo=self.psicologo,
            ).full_clean()

    def test_rechaza_tramos_solapados_del_mismo_dia(self):
        self._horario(Horario.LUNES, time(9), time(12))
        self.client.force_login(self.psicologo)

        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": Horario.LUNES, "horaInicio": "11:00", "horaFin": "14:00"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("se superpone", str(response.context["form"].non_field_errors()))
        self.assertEqual(Horario.objects.filter(psicologo=self.psicologo).count(), 1)

        # Contiguo, otro día u otro psicólogo: permitido.
        for dia, inicio, fin in (
            (Horario.LUNES, "12:00", "14:00"),
            (Horario.MARTES, "10:00", "11:00"),
        ):
            self.assertRedirects(
                self.client.post(
                    reverse("turnos:horarios"),
                    {"dia_semana": dia, "horaInicio": inicio, "horaFin": fin},
                ),
                reverse("turnos:horarios"),
            )
        ajeno = Horario(
            dia_semana=Horario.LUNES, horaInicio=time(10), horaFin=time(11),
            psicologo=self.otro_psicologo,
        )
        ajeno.full_clean()

    def test_editar_tramo_propio_y_validar_solapamiento(self):
        manana = self._horario(Horario.LUNES, time(9), time(12))
        self._horario(Horario.LUNES, time(14), time(18))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_horario", args=[manana.pk])

        self.assertEqual(self.client.get(url).status_code, 200)
        # Guardarlo sin cambios no choca consigo mismo.
        self.assertRedirects(
            self.client.post(
                url, {"dia_semana": Horario.LUNES, "horaInicio": "09:00", "horaFin": "12:00"}
            ),
            reverse("turnos:horarios"),
        )
        conflicto = self.client.post(
            url, {"dia_semana": Horario.LUNES, "horaInicio": "09:00", "horaFin": "15:00"}
        )
        self.assertEqual(conflicto.status_code, 200)
        manana.refresh_from_db()
        self.assertEqual(manana.horaFin, time(12))

        self.assertRedirects(
            self.client.post(
                url, {"dia_semana": Horario.JUEVES, "horaInicio": "08:00", "horaFin": "10:30"}
            ),
            reverse("turnos:horarios"),
        )
        manana.refresh_from_db()
        self.assertEqual(
            (manana.dia_semana, manana.horaInicio, manana.horaFin),
            (Horario.JUEVES, time(8), time(10, 30)),
        )

    def test_otro_psicologo_no_puede_editar_ni_eliminar(self):
        horario = self._horario(Horario.LUNES, time(9), time(12))
        self.client.force_login(self.otro_psicologo)

        self.assertEqual(
            self.client.get(reverse("turnos:editar_horario", args=[horario.pk])).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:editar_horario", args=[horario.pk]),
                {"dia_semana": 2, "horaInicio": "09:00", "horaFin": "10:00"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:eliminar_horario", args=[horario.pk])
            ).status_code,
            404,
        )
        horario.refresh_from_db()
        self.assertEqual(horario.dia_semana, Horario.LUNES)

    def test_eliminar_tramo_propio_solo_por_post(self):
        horario = self._horario(Horario.LUNES, time(9), time(12))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:eliminar_horario", args=[horario.pk])

        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertRedirects(self.client.post(url), reverse("turnos:horarios"))
        self.assertFalse(Horario.objects.filter(pk=horario.pk).exists())

    def test_horarios_disponibles_usa_dia_semana(self):
        from .services import horarios_disponibles

        fecha = self.lunes + timedelta(days=Horario.MIERCOLES)
        self._horario(Horario.MIERCOLES, time(9), time(11))
        self._horario(Horario.JUEVES, time(15), time(17))
        self._horario(Horario.MIERCOLES, time(18), time(19), psicologo=self.otro_psicologo)

        self.assertEqual(
            horarios_disponibles(self.psicologo, fecha), [time(9), time(10)]
        )
        self.assertEqual(
            horarios_disponibles(self.psicologo, fecha + timedelta(days=1)),
            [time(15), time(16)],
        )
        self.assertEqual(horarios_disponibles(self.psicologo, self.lunes), [])

    def test_configuracion_de_turnos_desde_horarios(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:actualizar_configuracion_turnos")

        response = self.client.post(
            url, {"duracion_turno_minutos": 45, "precio_turno": "30000.00"}
        )
        self.assertRedirects(response, reverse("turnos:horarios"))
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.duracion_turno_minutos, 45)
        self.assertEqual(self.psicologo.precio_turno, Decimal("30000.00"))

        invalido = self.client.post(
            url, {"duracion_turno_minutos": 0, "precio_turno": "30000.00"}
        )
        self.assertEqual(invalido.status_code, 200)
        self.assertTemplateUsed(invalido, "turnos/horarios.html")
        self.assertTrue(invalido.context["config_form"].errors)


class CalendarioTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_semana_posiciona_turnos_en_dia_y_hora(self):
        from .calendario import construir_semana

        Horario.objects.create(
            dia_semana=Horario.LUNES, horaInicio=time(9), horaFin=time(13),
            psicologo=self.psicologo,
        )
        miercoles = self.lunes + timedelta(days=2)
        turno = self._turno(miercoles, time(10), duracion=60)
        self._turno(self.lunes + timedelta(days=7), time(10))  # semana siguiente
        self._turno(self.lunes - timedelta(days=1), time(10))  # domingo anterior
        self._turno(
            miercoles, time(11), psicologo=self.otro_psicologo,
            paciente=self.paciente_ajeno,
        )

        semana = construir_semana(self.psicologo, miercoles)

        self.assertEqual(semana["desde"], self.lunes)
        self.assertEqual(semana["hasta"], self.lunes + timedelta(days=6))
        self.assertEqual(semana["turnos"], [turno])
        self.assertEqual((semana["rango_inicio"], semana["rango_fin"]), (time(9), time(13)))
        self.assertEqual(semana["filas"], 8)  # 4 horas en franjas de 30'
        dias = semana["dias"]
        self.assertEqual([d["fecha"] for d in dias][0], self.lunes)
        self.assertEqual([len(d["turnos"]) for d in dias], [0, 0, 1, 0, 0, 0, 0])
        item = dias[2]["turnos"][0]
        self.assertEqual(item["turno"], turno)
        self.assertEqual(item["top"], "25.0000")
        self.assertEqual(item["alto"], "25.0000")
        self.assertEqual(item["hora_fin"], time(11))
        self.assertFalse(dias[0]["cerrado"])
        self.assertTrue(dias[1]["cerrado"])
        self.assertEqual(dias[0]["atencion"], [{"top": "0.0000", "alto": "100.0000"}])
        self.assertTrue(all(slot["en_atencion"] for slot in dias[0]["slots"]))
        self.assertFalse(any(slot["en_atencion"] for slot in dias[2]["slots"]))
        self.assertEqual(semana["anterior"], self.lunes - timedelta(days=7))
        self.assertEqual(semana["siguiente"], self.lunes + timedelta(days=7))

    def test_semana_rango_por_defecto_y_ampliado_por_turnos(self):
        from .calendario import construir_semana

        sin_nada = construir_semana(self.psicologo, self.lunes)
        self.assertEqual(
            (sin_nada["rango_inicio"], sin_nada["rango_fin"]), (time(8), time(20))
        )
        self.assertTrue(all(d["cerrado"] for d in sin_nada["dias"]))

        self._turno(self.lunes, time(7, 30), duracion=45)
        self._turno(self.lunes + timedelta(days=1), time(20, 30), duracion=60)
        ampliado = construir_semana(self.psicologo, self.lunes)
        self.assertEqual(
            (ampliado["rango_inicio"], ampliado["rango_fin"]), (time(7), time(22))
        )

    def test_semana_cancelados_y_turnos_superpuestos(self):
        from .calendario import construir_semana

        cancelado = self._turno(self.lunes, time(10), estado=Turno.ESTADO_CANCELADO)
        activo = self._turno(self.lunes, time(10, 30))

        con_cancelados = construir_semana(self.psicologo, self.lunes)
        items = con_cancelados["dias"][0]["turnos"]
        self.assertEqual([i["turno"] for i in items], [cancelado, activo])
        self.assertEqual([i["carriles"] for i in items], [2, 2])
        self.assertEqual([i["izquierda"] for i in items], ["0.0000", "50.0000"])

        sin_cancelados = construir_semana(
            self.psicologo, self.lunes, mostrar_cancelados=False
        )
        items = sin_cancelados["dias"][0]["turnos"]
        self.assertEqual([i["turno"] for i in items], [activo])
        self.assertEqual(items[0]["carriles"], 1)

    def test_mes_agrupa_turnos_por_dia(self):
        from .calendario import MAX_TURNOS_DIA_MES, construir_mes

        Horario.objects.create(
            dia_semana=Horario.MARTES, horaInicio=time(9), horaFin=time(18),
            psicologo=self.psicologo,
        )
        fecha = self.lunes + timedelta(days=1)  # martes
        horas = [time(9), time(10), time(11), time(12), time(13)]
        for hora in horas:
            self._turno(fecha, hora)
        self._turno(
            fecha, time(15), psicologo=self.otro_psicologo,
            paciente=self.paciente_ajeno,
        )

        mes = construir_mes(self.psicologo, fecha)

        dias = [dia for semana in mes["semanas"] for dia in semana]
        self.assertEqual(len(dias) % 7, 0)
        self.assertEqual(dias[0]["fecha"].weekday(), 0)
        self.assertEqual(dias[-1]["fecha"].weekday(), 6)
        primero = fecha.replace(day=1)
        self.assertTrue(all(d["del_mes"] == (d["fecha"].month == primero.month) for d in dias))
        celda = next(d for d in dias if d["fecha"] == fecha)
        self.assertEqual([t.hora for t in celda["turnos"]], horas[:MAX_TURNOS_DIA_MES])
        self.assertEqual(celda["mas"], len(horas) - MAX_TURNOS_DIA_MES)
        self.assertTrue(celda["atiende"])
        self.assertFalse(next(d for d in dias if d["fecha"] == self.lunes)["atiende"])
        self.assertEqual(
            sum(d["total"] for d in dias), len(horas)
        )

    def test_vista_requiere_login_y_rol_psicologo(self):
        url = reverse("turnos:calendario")
        self.assertRedirects(
            self.client.get(url), f"{reverse('usuarios:login')}?next={url}"
        )
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_vista_semana_y_mes_solo_muestran_turnos_propios(self):
        propio = self._turno(self.lunes, time(10))
        ajeno = self._turno(
            self.lunes, time(12), psicologo=self.otro_psicologo,
            paciente=self.paciente_ajeno,
        )
        url = reverse("turnos:calendario")

        self.client.force_login(self.psicologo)
        for vista in ("semana", "mes"):
            response = self.client.get(
                url, {"vista": vista, "fecha": self.lunes.isoformat()}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["cal"]["vista"], vista)
            self.assertEqual(response.context["cal"]["turnos"], [propio])
            self.assertContains(response, "Marta Calendario")
            self.assertNotContains(response, "Pedro Ajeno")
            self.assertContains(
                response,
                reverse("turnos:editar_turno", args=[propio.idTurno]) + "?next=",
            )

        self.client.force_login(self.otro_psicologo)
        response = self.client.get(url, {"fecha": self.lunes.isoformat()})
        self.assertEqual(response.context["cal"]["turnos"], [ajeno])
        self.assertNotContains(response, "Marta Calendario")

    def test_vista_parametros_invalidos_y_ocultar_cancelados(self):
        cancelado = self._turno(self.lunes, time(10), estado=Turno.ESTADO_CANCELADO)
        self.client.force_login(self.psicologo)
        url = reverse("turnos:calendario")

        invalido = self.client.get(url, {"vista": "anio", "fecha": "no-es-fecha"})
        self.assertEqual(invalido.status_code, 200)
        self.assertEqual(invalido.context["cal"]["vista"], "semana")
        self.assertEqual(invalido.context["cal"]["fecha"], timezone.localdate())
        self.assertEqual(
            self.client.get(url, {"fecha": "0001-01-01"}).context["cal"]["fecha"],
            timezone.localdate(),
        )

        visible = self.client.get(url, {"fecha": self.lunes.isoformat()})
        self.assertEqual(visible.context["cal"]["turnos"], [cancelado])
        oculto = self.client.get(
            url, {"fecha": self.lunes.isoformat(), "cancelados": "0"}
        )
        self.assertEqual(oculto.context["cal"]["turnos"], [])

    def test_link_de_franja_libre_precarga_crear_turno(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(
            reverse("turnos:calendario"), {"fecha": self.lunes.isoformat()}
        )
        self.assertContains(
            response,
            f"{reverse('turnos:crear_turno')}?fecha={self.lunes.isoformat()}&amp;hora=08:00&amp;next=",
        )

    def test_crear_turno_precarga_fecha_y_hora_validadas(self):
        url = reverse("turnos:crear_turno")
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(self.psicologo)
        volver = f"{reverse('turnos:calendario')}?vista=semana&fecha={self.lunes.isoformat()}"
        response = self.client.get(
            url, {"fecha": self.lunes.isoformat(), "hora": "10:30", "next": volver}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "turnos/crear_turno.html")
        form = response.context["form"]
        self.assertEqual(form.initial["fecha"], self.lunes)
        self.assertEqual(form.initial["hora"], time(10, 30))
        self.assertEqual(response.context["next_url"], volver)
        self.assertContains(response, f'value="{self.lunes.isoformat()}"')
        self.assertContains(response, 'value="10:30"')

        invalido = self.client.get(
            url, {"fecha": "31-12-2030", "hora": "25:99", "next": "https://evil.example/"}
        )
        self.assertEqual(invalido.status_code, 200)
        self.assertNotIn("fecha", invalido.context["form"].initial)
        self.assertNotIn("hora", invalido.context["form"].initial)
        self.assertEqual(invalido.context["next_url"], "")

    def test_crear_y_editar_turno_vuelven_al_calendario(self):
        self.client.force_login(self.psicologo)
        volver = f"{reverse('turnos:calendario')}?fecha={self.lunes.isoformat()}"
        datos = {
            "modo_paciente": "existente",
            "paciente": self.paciente.pk,
            "fecha": self.lunes.isoformat(),
            "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
        }

        creado = self.client.post(
            reverse("turnos:crear_turno"), {**datos, "next": volver}
        )
        self.assertRedirects(creado, volver)
        turno = Turno.objects.get(psicologo=self.psicologo, fecha=self.lunes)

        # Con error, se queda en la página dedicada conservando el next.
        duplicado = self.client.post(
            reverse("turnos:crear_turno"), {**datos, "next": volver}
        )
        self.assertEqual(duplicado.status_code, 200)
        self.assertTemplateUsed(duplicado, "turnos/crear_turno.html")
        self.assertEqual(duplicado.context["next_url"], volver)

        editar_url = reverse("turnos:editar_turno", args=[turno.idTurno])
        self.assertEqual(
            self.client.get(editar_url, {"next": volver}).context["next_url"], volver
        )
        editado = self.client.post(
            editar_url, {**datos, "hora": "11:00", "next": volver}
        )
        self.assertRedirects(editado, volver)
        turno.refresh_from_db()
        self.assertEqual(turno.hora, time(11))

        externo = self.client.post(
            editar_url, {**datos, "hora": "12:00", "next": "https://evil.example/"}
        )
        self.assertRedirects(externo, reverse("turnos:agenda"))


class GuardarTurnoIntegrityErrorTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_integrity_error_temprano_no_rompe_por_duracion_indefinida(self):
        datos = {
            "fecha": self.lunes,
            "hora": time(10),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }
        with mock.patch(
            "turnos.services.Psicologo.objects.select_for_update",
            side_effect=IntegrityError("fallo simulado"),
        ), self.assertRaises(IntegrityError):
            guardar_turno_con_paciente(self.psicologo, datos, paciente=self.paciente)


# ---------------------------------------------------------------------------
# Agenda pública por profesional, disponibilidad, mails y reconfirmación
# ---------------------------------------------------------------------------

from smtplib import SMTPException  # noqa: E402

from django.core.management import call_command  # noqa: E402
from django.core.mail import EmailMultiAlternatives  # noqa: E402
from io import StringIO  # noqa: E402

from .services import (  # noqa: E402
    ACCION_CANCELAR,
    ACCION_CONFIRMAR,
    disponibilidad_en_rango,
    generar_token_accion,
    horarios_disponibles,
    marcar_reconfirmacion_enviada,
)

CLAVE_PACIENTE = "Arbol-verde_942!Cuenta"


class _AgendaPublicaMixin(_PsicologoYPacienteMixin):
    """Psychologist with Monday-Friday 09-11 blocks inside the public window."""

    def _configurar_agenda(self):
        self._crear_actores()
        for dia in range(5):
            Horario.objects.create(
                dia_semana=dia,
                horaInicio=time(9),
                horaFin=time(11),
                psicologo=self.psicologo,
            )
        # self.lunes está 8-14 días adelante: dentro de la ventana pública.
        self.fecha = self.lunes

    def _url(self, nombre, psicologo=None):
        return reverse(f"turnos:{nombre}", args=[(psicologo or self.psicologo).slug])

    def _elegir(self, hora="09:00", fecha=None, **extra):
        return self.client.post(
            self._url("agenda_publica"),
            {
                "fecha": (fecha or self.fecha).isoformat(),
                "hora": hora,
                "modalidad": Turno.MODALIDAD_VIRTUAL,
                **extra,
            },
        )

    def _datos_minimos(self, **extra):
        return {
            "email": "nueva.paciente@example.com",
            "nombre": "Lucía",
            "apellido": "Fernández",
            "telefono": "1155556666",
            **extra,
        }

    def _pedir_reserva(self, hora="09:00", **datos):
        """Steps 1-3 of the public booking: ends holding the slot."""
        self.assertRedirects(self._elegir(hora), self._url("reserva_datos"))
        self.assertRedirects(
            self.client.post(self._url("reserva_datos"), self._datos_minimos(**datos)),
            self._url("reserva_confirmar"),
        )
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})

    def _confirmar_desde_el_mail(self, mensaje=None):
        """POST the verification link of the (last) email; clears the outbox."""
        mensaje = mensaje or mail.outbox[-1]
        link = RE_LINK_VERIFICAR.search(mensaje.body)
        self.assertIsNotNone(link, mensaje.body)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(link.group(1))

    def _reservar(self, hora="09:00", **datos):
        """Full public booking: request it and confirm it from the email."""
        respuesta = self._pedir_reserva(hora, **datos)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        return self._confirmar_desde_el_mail()


class SlugYLinkAgendaTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def _crear_psicologo(self, n, **extra):
        datos = {
            "username": f"psi{n}",
            "email": f"psi{n}@example.com",
            "password": "ClaveSegura123!",
            "dni": f"6100000{n}",
            "telefono": "1100000000",
            "matricula": f"MN-61{n}",
            **extra,
        }
        return Psicologo.objects.create_user(**datos)

    def test_slug_se_genera_del_nombre_con_sufijo_si_colisiona(self):
        self.assertEqual(self.psicologo.slug, "ana-horarios")
        primera = self._crear_psicologo(1, first_name="José", last_name="Núñez")
        segunda = self._crear_psicologo(2, first_name="José", last_name="Núñez")
        tercera = self._crear_psicologo(3, first_name="Jose", last_name="Nuñez")
        self.assertEqual(primera.slug, "jose-nunez")
        self.assertEqual(segunda.slug, "jose-nunez-2")
        self.assertEqual(tercera.slug, "jose-nunez-3")

    def test_slug_sin_nombre_no_expone_el_email(self):
        psicologo = self._crear_psicologo(4)
        self.assertTrue(psicologo.slug.startswith("profesional-"))
        self.assertNotIn("psi4", psicologo.slug)

    def test_registro_de_psicologo_genera_slug_y_exige_dni(self):
        datos = {
            "email": "registro.slug@example.com",
            "genero": "femenino",
            "telefono": "1199887766",
            "matricula": "MN-77777",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
            "acepta_legal": "on",
        }
        sin_dni = self.client.post(reverse("usuarios:register"), datos)
        self.assertEqual(sin_dni.status_code, 200)
        self.assertTrue(sin_dni.context["form"].has_error("dni"))

        self.client.post(reverse("usuarios:register"), {**datos, "dni": "62000000"})
        psicologo = Psicologo.objects.get(email="registro.slug@example.com")
        self.assertTrue(psicologo.slug)
        self.assertEqual(psicologo.dni, "62000000")

    @override_settings(SITE_URL="https://psiquito.example", ALLOWED_HOSTS=["evil.example"])
    def test_horarios_y_calendario_muestran_link_absoluto_con_boton_copiar(self):
        self.client.force_login(self.psicologo)
        link = f"https://psiquito.example/agenda/{self.psicologo.slug}/"
        for nombre in ("turnos:horarios", "turnos:calendario"):
            response = self.client.get(reverse(nombre), HTTP_HOST="evil.example")
            self.assertContains(response, f'value="{link}"')
            self.assertNotContains(response, "evil.example/agenda")
            self.assertContains(response, "data-copiar=")
            self.assertContains(response, "Copiar link")

    def test_psicologo_edita_su_slug_validando_formato_y_unicidad(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:actualizar_link_agenda")

        self.assertEqual(self.client.get(url).status_code, 405)
        for invalido in ("Ana Pérez", "-ana", "ana--perez", "ana_", "ab", self.otro_psicologo.slug):
            response = self.client.post(url, {"slug": invalido})
            self.assertEqual(response.status_code, 200, invalido)
            self.assertTrue(response.context["slug_form"].has_error("slug"), invalido)
            # El link mostrado sigue siendo el vigente.
            self.assertContains(response, "/agenda/ana-horarios/")
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.slug, "ana-horarios")

        response = self.client.post(url, {"slug": "  Lic-Ana-2026 "})
        self.assertRedirects(response, reverse("turnos:horarios"))
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.slug, "lic-ana-2026")
        self.assertEqual(
            self.client.get(reverse("turnos:agenda_publica", args=["ana-horarios"])).status_code,
            404,
        )
        self.assertEqual(self.client.get(self._url("agenda_publica")).status_code, 200)

    def test_paciente_no_puede_editar_slug(self):
        self.client.force_login(self.paciente)
        response = self.client.post(reverse("turnos:actualizar_link_agenda"), {"slug": "x-y-z"})
        self.assertEqual(response.status_code, 403)

    def test_slug_inexistente_o_psicologo_inactivo_da_404(self):
        self.assertEqual(
            self.client.get(reverse("turnos:agenda_publica", args=["no-existe"])).status_code,
            404,
        )
        self._elegir()
        self.psicologo.is_active = False
        self.psicologo.save(update_fields=["is_active"])
        for nombre in ("agenda_publica", "reserva_datos", "reserva_confirmar"):
            self.assertEqual(self.client.get(self._url(nombre)).status_code, 404, nombre)

    def test_no_existe_reservar_ni_listado_de_profesionales(self):
        self.assertEqual(self.client.get("/reservar/").status_code, 404)
        self.assertEqual(self.client.get("/reservar/datos/").status_code, 404)
        self.assertEqual(self.client.get("/agenda/").status_code, 404)

        response = self.client.get(self._url("agenda_publica"))
        self.assertContains(response, "Ana Horarios")
        self.assertContains(response, self.psicologo.matricula)
        self.assertNotContains(response, "Ajeno")
        self.assertNotContains(response, self.otro_psicologo.matricula)
        self.assertNotContains(response, 'name="psicologo"')

    def test_no_se_puede_cambiar_de_psicologo_por_post_ni_sesion(self):
        Horario.objects.create(
            dia_semana=self.fecha.weekday(),
            horaInicio=time(9),
            horaFin=time(11),
            psicologo=self.otro_psicologo,
        )
        # Un campo "psicologo" en el POST se ignora: manda el slug de la URL.
        self._elegir(psicologo=self.otro_psicologo.pk)
        self.assertEqual(
            self.client.session["turnos_reserva_publica"]["psicologo_id"], self.psicologo.pk
        )

        # Usar los pasos de otro profesional con esa sesión no sirve.
        self.assertRedirects(
            self.client.get(self._url("reserva_datos", self.otro_psicologo)),
            self._url("agenda_publica", self.otro_psicologo),
        )

        # Manipular la sesión para apuntar a otro profesional invalida la reserva.
        self.client.post(self._url("reserva_datos"), self._datos_minimos())
        session = self.client.session
        session["turnos_reserva_publica"]["psicologo_id"] = self.otro_psicologo.pk
        session.save()
        response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertRedirects(response, self._url("agenda_publica"))
        response = self.client.post(self._url("reserva_confirmar", self.otro_psicologo), {"acepta_legal": "on"})
        self.assertEqual(response.status_code, 200)  # confirma solo con el slug de B
        turno = Turno.objects.get()
        self.assertEqual(turno.psicologo, self.otro_psicologo)
        # ...y aun así nunca terminó en la agenda de A.
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())

    def test_paso_de_datos_no_pide_iniciar_sesion(self):
        self._elegir()
        datos = self.client.get(self._url("reserva_datos"))
        self.assertNotContains(datos, "Iniciá sesión")
        self.assertNotIn("login_url", datos.context)


class AgendaPublicaPaginaTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def test_muestra_encabezado_dias_y_horarios_libres(self):
        self._turno(self.fecha, time(9))
        response = self.client.get(
            self._url("agenda_publica"), {"fecha": self.fecha.isoformat()}
        )
        self.assertContains(response, "Mat. MN-5001")
        self.assertContains(response, "60 minutos")
        self.assertContains(response, "Presencial · Virtual")
        self.assertEqual(response.context["fecha_seleccionada"], self.fecha)
        self.assertEqual(response.context["horarios"], [time(10)])
        self.assertContains(response, 'value="10:00"')
        self.assertNotContains(response, 'value="09:00"')
        from .services import DIAS_AGENDA_PUBLICA

        dias = response.context["dias"]
        self.assertEqual(len(dias), DIAS_AGENDA_PUBLICA)
        por_fecha = {dia["fecha"]: dia["libres"] for dia in dias}
        self.assertEqual(por_fecha[self.fecha], 1)
        self.assertEqual(por_fecha[self.fecha + timedelta(days=5)], 0)  # sábado

    def test_fecha_invalida_o_fuera_de_ventana_usa_el_primer_dia_libre(self):
        for valor in ("no-es-fecha", (self.fecha + timedelta(days=60)).isoformat()):
            response = self.client.get(self._url("agenda_publica"), {"fecha": valor})
            self.assertEqual(response.status_code, 200)
            fecha = response.context["fecha_seleccionada"]
            self.assertTrue(response.context["horarios"], fecha)

    def test_post_fuera_de_ventana_o_horario_ocupado_se_rechaza(self):
        lejos = self.fecha + timedelta(days=28)
        response = self._elegir(fecha=lejos)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("fecha"))

        self._turno(self.fecha, time(9))
        response = self._elegir("09:00")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("hora"))

    def test_paciente_logueado_salta_al_paso_confirmar(self):
        self.client.force_login(self.paciente)
        self.assertRedirects(self._elegir(), self._url("reserva_confirmar"))


class DisponibilidadTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def test_rango_coincide_con_regla_de_conflicto(self):
        martes = self.fecha + timedelta(days=1)
        self._turno(self.fecha, time(9, 30), duracion=30)  # pisa 09:00-10:00
        self._turno(martes, time(10), estado=Turno.ESTADO_CANCELADO)  # libera
        self._turno(martes, time(9), psicologo=self.otro_psicologo,
                    paciente=self.paciente_ajeno)  # otro profesional: no afecta

        rango = disponibilidad_en_rango(self.psicologo, self.fecha, self.fecha + timedelta(days=6))

        self.assertEqual(rango[self.fecha], [time(10)])
        self.assertEqual(rango[martes], [time(9), time(10)])
        self.assertEqual(rango[self.fecha + timedelta(days=5)], [])
        for fecha, libres in rango.items():
            self.assertEqual(horarios_disponibles(self.psicologo, fecha), libres)

    def test_turno_adyacente_no_bloquea(self):
        self._turno(self.fecha, time(8), duracion=60)  # termina 09:00
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(9), time(10)])

    def test_rango_de_21_dias_usa_cantidad_constante_de_queries(self):
        self.psicologo.duracion_turno_minutos = 15
        self.psicologo.save(update_fields=["duracion_turno_minutos"])
        for dia in range(5):
            self._turno(self.fecha + timedelta(days=dia), time(9), duracion=15)
        hoy = timezone.localdate()

        with self.assertNumQueries(3):  # horarios + turnos + bloqueos
            rango = disponibilidad_en_rango(self.psicologo, hoy, hoy + timedelta(days=20))
        self.assertEqual(len(rango), 21)
        self.assertEqual(len(rango[self.fecha]), 7)  # 8 franjas de 15' menos 1

        with self.assertNumQueries(3):
            horarios_disponibles(self.psicologo, self.fecha)

    def test_pagina_publica_no_hace_n_mas_1(self):
        self.psicologo.duracion_turno_minutos = 15
        self.psicologo.save(update_fields=["duracion_turno_minutos"])
        url = self._url("agenda_publica")
        self.client.get(url)  # calienta sesión/caches
        with self.assertNumQueries(4):  # psicólogo + horarios + turnos + bloqueos
            self.client.get(url, {"fecha": self.fecha.isoformat()})

    def test_bloqueos_se_restan_de_la_disponibilidad(self):
        with mock.patch(
            "turnos.services.bloqueos_en_rango",
            return_value={self.fecha: [(0, 24 * 60)]},
        ):
            rango = disponibilidad_en_rango(self.psicologo, self.fecha, self.fecha + timedelta(days=1))
        self.assertEqual(rango[self.fecha], [])
        self.assertEqual(rango[self.fecha + timedelta(days=1)], [time(9), time(10)])


class ReservaPublicaDatosMinimosYMailsTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def test_formulario_publico_pide_solo_datos_minimos(self):
        self._elegir()
        response = self.client.get(self._url("reserva_datos"))
        for campo in ("email", "nombre", "apellido", "telefono"):
            self.assertContains(response, f'name="{campo}"')
        for campo in ("dni", "genero", "fechaNacimiento", "password", "password_confirmacion"):
            self.assertNotContains(response, f'name="{campo}"')

    def test_nombre_apellido_y_email_obligatorios_telefono_opcional(self):
        self._elegir()
        response = self.client.post(
            self._url("reserva_datos"),
            {"email": "", "nombre": "", "apellido": "", "telefono": ""},
        )
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        for campo in ("email", "nombre", "apellido"):
            self.assertTrue(form.has_error(campo), campo)
        self.assertFalse(form.has_error("telefono"))

        self._reservar(telefono="")
        paciente = Paciente.objects.get(email="nueva.paciente@example.com")
        self.assertEqual(paciente.telefono, "")

    def test_reserva_con_datos_minimos_crea_paciente_sin_dni(self):
        response = self._reservar()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tu turno quedó reservado")
        paciente = Paciente.objects.get(email="nueva.paciente@example.com")
        self.assertIsNone(paciente.dni)
        self.assertEqual(paciente.genero, "")
        self.assertIsNone(paciente.fechaNacimiento)
        self.assertEqual(paciente.telefono, "1155556666")
        self.assertFalse(paciente.has_usable_password())
        turno = Turno.objects.get(paciente=paciente)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(turno.modalidad, Turno.MODALIDAD_VIRTUAL)

        # Un segundo paciente sin DNI no choca con el UNIQUE (NULL).
        self.client.logout()
        self._reservar("10:00", email="otra.paciente@example.com")
        self.assertEqual(Paciente.objects.filter(dni__isnull=True).count(), 2)

    def test_dni_vacio_se_guarda_como_null(self):
        persona = Persona.objects.create_user(
            username="sin_dni", email="sin.dni@example.com", password="x", dni="  "
        )
        self.assertIsNone(persona.dni)

    def test_lista_del_psicologo_muestra_guion_si_falta_dni(self):
        self._reservar()
        self.client.force_login(self.psicologo)
        response = self.client.get(reverse("turnos:agenda"))
        self.assertContains(response, "<dt>DNI</dt><dd>—</dd>")

    @override_settings(SITE_URL="https://psiquito.example")
    def test_reserva_envia_mail_al_profesional_y_al_paciente(self):
        self._reservar()
        turno = Turno.objects.get(paciente__email="nueva.paciente@example.com")

        self.assertEqual(len(mail.outbox), 2)
        al_profesional = next(m for m in mail.outbox if m.to == [self.psicologo.email])
        al_paciente = next(m for m in mail.outbox if m.to == ["nueva.paciente@example.com"])

        self.assertIn("Lucía Fernández", al_profesional.subject)
        self.assertIn("Lucía Fernández", al_profesional.body)
        self.assertIn("09:00", al_profesional.body)
        self.assertIn(self.fecha.strftime("%Y"), al_profesional.body)
        self.assertIn("Virtual", al_profesional.body)
        self.assertIn(
            f"https://psiquito.example{reverse('turnos:editar_turno', args=[turno.pk])}?next=",
            al_profesional.body,
        )
        self.assertIn(f"fecha%3D{self.fecha.isoformat()}", al_profesional.body)

        self.assertIn("quedó reservado", al_paciente.body)
        self.assertIn("confirmes", al_paciente.body)
        self.assertIn("Ana Horarios", al_paciente.body)
        self.assertIn("09:00", al_paciente.body)

    def test_fallo_smtp_no_rompe_la_reserva(self):
        # The verification email fails: the hold is kept anyway.
        with mock.patch.object(
            EmailMultiAlternatives, "send", side_effect=SMTPException("caído")
        ), self.assertLogs("turnos.notificaciones", level="ERROR") as logs:
            response = self._pedir_reserva()
        self.assertTemplateUsed(response, "turnos/reserva_revisa_tu_mail.html")
        self.assertTrue(Turno.objects.filter(reserva_email="nueva.paciente@example.com").exists())
        self.assertEqual(len(logs.records), 1)

        # The booking emails fail: the confirmation is kept anyway.
        retencion = Turno.objects.get(reserva_email="nueva.paciente@example.com")
        link = reverse(
            "turnos:verificar_reserva",
            args=[retencion.pk, servicios.generar_token_verificacion(retencion)],
        )
        with mock.patch.object(
            EmailMultiAlternatives, "send", side_effect=SMTPException("caído")
        ), self.assertLogs("turnos.notificaciones", level="ERROR") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(link)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tu turno quedó reservado")
        self.assertTrue(Turno.objects.filter(paciente__email="nueva.paciente@example.com").exists())
        self.assertEqual(len(logs.records), 2)

    def test_alta_del_psicologo_no_envia_mails_de_reserva_publica(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("turnos:crear_turno"),
                {
                    "modo_paciente": "nuevo",
                    "email": "staff.min@example.com",
                    "nombre": "Staff",
                    "apellido": "Minimo",
                    "telefono": "1100000000",
                    "fecha": self.fecha.isoformat(),
                    "hora": "09:00",
                    "modalidad": Turno.MODALIDAD_PRESENCIAL,
                    "estado": Turno.ESTADO_PENDIENTE,
                    "precio": "1000.00",
                },
            )
        paciente = Paciente.objects.get(email="staff.min@example.com")
        self.assertIsNone(paciente.dni)
        # Only the welcome email (to define the password), never the public
        # booking notices nor anything to the professional.
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["staff.min@example.com"])
        self.assertIn("creá tu contraseña", mail.outbox[0].body)


class EnviarReconfirmacionesTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.manana = timezone.localdate() + timedelta(days=1)
        self.objetivo = self._turno(self.manana, time(10), estado=Turno.ESTADO_PENDIENTE)
        self._turno(self.manana, time(12), estado=Turno.ESTADO_CONFIRMADO)
        self._turno(self.manana, time(14), estado=Turno.ESTADO_CANCELADO)
        self._turno(self.manana + timedelta(days=1), time(10), estado=Turno.ESTADO_PENDIENTE)
        self._turno(timezone.localdate(), time(23, 59), estado=Turno.ESTADO_PENDIENTE)
        self.ya_avisado = self._turno(self.manana, time(16), estado=Turno.ESTADO_PENDIENTE)
        Turno.objects.filter(pk=self.ya_avisado.pk).update(
            reconfirmacion_enviada_en=timezone.now() - timedelta(hours=3)
        )
        # Reservados hace días: no caen en la exclusión de turnos recientes.
        Turno.objects.update(creado_en=timezone.now() - timedelta(days=3))

    def _correr(self, *args):
        salida = StringIO()
        call_command("enviar_reconfirmaciones", *args, stdout=salida, stderr=StringIO())
        return salida.getvalue()

    def test_envia_solo_a_pendientes_de_manana_sin_aviso_previo(self):
        self._correr()

        self.assertEqual(len(mail.outbox), 1)
        mensaje = mail.outbox[0]
        self.assertEqual(mensaje.to, [self.paciente.email])
        self.assertIn("/respuesta/", mensaje.body)
        self.assertIn("Confirmo asistencia", mensaje.body)
        self.assertIn("No puedo ir", mensaje.body)
        html = mensaje.alternatives[0][0]
        self.assertIn("Confirmo asistencia", html)
        self.objetivo.refresh_from_db()
        self.assertIsNotNone(self.objetivo.reconfirmacion_enviada_en)

    def test_es_idempotente(self):
        self._correr()
        self._correr()
        self.assertEqual(len(mail.outbox), 1)

    def test_no_pide_reconfirmar_turnos_reservados_hace_menos_de_12_horas(self):
        from .services import ANTIGUEDAD_MINIMA_RECONFIRMACION

        self.assertEqual(ANTIGUEDAD_MINIMA_RECONFIRMACION, timedelta(hours=12))
        reciente = self._turno(self.manana, time(18), estado=Turno.ESTADO_PENDIENTE)
        casi = self._turno(self.manana, time(19), estado=Turno.ESTADO_PENDIENTE)
        Turno.objects.filter(pk=casi.pk).update(
            creado_en=timezone.now() - timedelta(hours=11, minutes=59)
        )
        viejo = self._turno(self.manana, time(20), estado=Turno.ESTADO_PENDIENTE)
        Turno.objects.filter(pk=viejo.pk).update(
            creado_en=timezone.now() - timedelta(hours=12, minutes=1)
        )

        self._correr()

        destinatarios_ids = {
            t.pk
            for t in Turno.objects.filter(reconfirmacion_enviada_en__isnull=False)
        }
        self.assertIn(self.objetivo.pk, destinatarios_ids)
        self.assertIn(viejo.pk, destinatarios_ids)
        self.assertNotIn(reciente.pk, destinatarios_ids)
        self.assertNotIn(casi.pk, destinatarios_ids)
        self.assertEqual(len(mail.outbox), 2)

    @override_settings(SITE_URL="https://psiquito.example")
    def test_links_de_reconfirmacion_usan_site_url(self):
        self._correr()
        urls = re.findall(r"https?://\S+/respuesta/\S+/", mail.outbox[0].body)
        self.assertEqual(len(urls), 2)
        for url in urls:
            self.assertTrue(url.startswith("https://psiquito.example/"), url)

    def test_marca_condicional_solo_la_toma_una_ejecucion(self):
        ahora = timezone.now()
        self.assertTrue(marcar_reconfirmacion_enviada(self.objetivo, ahora))
        self.assertFalse(marcar_reconfirmacion_enviada(self.objetivo, ahora))

    def test_dry_run_no_envia_ni_marca(self):
        salida = self._correr("--dry-run")
        self.assertEqual(mail.outbox, [])
        self.assertIn(f"turno {self.objetivo.pk}", salida)
        self.assertIn("1 turno(s)", salida)
        # La salida va a /var/log/psiquito/: sin datos del paciente.
        self.assertNotIn(self.paciente.email, salida)
        self.assertNotIn(str(self.paciente), salida)
        self.objetivo.refresh_from_db()
        self.assertIsNone(self.objetivo.reconfirmacion_enviada_en)

    def test_si_falla_el_envio_se_desmarca_para_reintentar(self):
        with mock.patch.object(
            EmailMultiAlternatives, "send", side_effect=SMTPException("caído")
        ), self.assertLogs("turnos.management.commands.enviar_reconfirmaciones", "ERROR"):
            self._correr()
        self.objetivo.refresh_from_db()
        self.assertIsNone(self.objetivo.reconfirmacion_enviada_en)

        self._correr()
        self.assertEqual(len(mail.outbox), 1)

    def test_reprogramar_el_turno_permite_un_nuevo_aviso(self):
        self._correr()
        self.objetivo.refresh_from_db()
        datos = {
            "fecha": self.manana,
            "hora": time(11),
            "modalidad": self.objetivo.modalidad,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": self.objetivo.precio,
        }
        guardar_turno_con_paciente(
            self.psicologo, datos, paciente=self.paciente, instancia=self.objetivo
        )
        self.objetivo.refresh_from_db()
        self.assertIsNone(self.objetivo.reconfirmacion_enviada_en)

    def test_calendario_marca_pendientes_sin_reconfirmar(self):
        self._correr()
        self.client.force_login(self.psicologo)
        response = self.client.get(
            reverse("turnos:calendario"), {"fecha": self.manana.isoformat()}
        )
        self.assertContains(response, "cal-turno--sin-reconfirmar")
        self.assertContains(response, "Sin reconfirmar")
        mes = self.client.get(
            reverse("turnos:calendario"), {"fecha": self.manana.isoformat(), "vista": "mes"}
        )
        self.assertContains(mes, "cal-chip cal-turno--pendiente cal-turno--sin-reconfirmar")


class LinksDeAccionTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.fecha = timezone.localdate() + timedelta(days=1)
        self.turno = self._turno(self.fecha, time(10), estado=Turno.ESTADO_PENDIENTE)

    def _url(self, accion, turno=None, id_turno=None):
        turno = turno or self.turno
        return reverse(
            "turnos:responder_turno",
            args=[id_turno or turno.pk, generar_token_accion(turno, accion)],
        )

    def test_links_del_mail_llevan_a_la_vista_de_respuesta(self):
        Turno.objects.update(creado_en=timezone.now() - timedelta(days=3))
        call_command("enviar_reconfirmaciones", stdout=StringIO())
        urls = re.findall(r"https?://\S+/respuesta/\S+/", mail.outbox[0].body)
        self.assertEqual(len(urls), 2)
        response = self.client.get(urlsplit(urls[0]).path)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "confirmo asistencia")

    def test_get_no_cambia_estado(self):
        for accion in (ACCION_CONFIRMAR, ACCION_CANCELAR):
            response = self.client.get(self._url(accion))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'method="post"')
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)

    def test_confirmar_es_idempotente(self):
        url = self._url(ACCION_CONFIRMAR)
        response = self.client.post(url)
        self.assertContains(response, "Confirmaste tu asistencia")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CONFIRMADO)

        response = self.client.post(url)
        self.assertContains(response, "ya estaba confirmada")
        self.assertContains(self.client.get(url), "ya estaba confirmada")

    def test_cancelar_libera_horario_y_avisa_al_profesional(self):
        Horario.objects.create(
            dia_semana=self.fecha.weekday(),
            horaInicio=time(10),
            horaFin=time(11),
            psicologo=self.psicologo,
        )
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._url(ACCION_CANCELAR))

        self.assertContains(response, "Cancelaste el turno")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.psicologo.email])
        self.assertIn("Marta Calendario", mail.outbox[0].body)
        self.assertIn("canceló", mail.outbox[0].body)

        # Repetir no vuelve a avisar ni cambia nada; confirmar ya no aplica.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertContains(self.client.post(self._url(ACCION_CANCELAR)), "ya está cancelado")
            self.assertContains(self.client.post(self._url(ACCION_CONFIRMAR)), "ya está cancelado")
        self.assertEqual(len(mail.outbox), 1)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)

    def test_token_alterado_u_de_otro_turno_se_rechaza(self):
        otro = self._turno(self.fecha, time(12), estado=Turno.ESTADO_PENDIENTE)
        token = generar_token_accion(self.turno, ACCION_CONFIRMAR)
        alterado = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
        casos = (
            reverse("turnos:responder_turno", args=[self.turno.pk, alterado]),
            reverse("turnos:responder_turno", args=[otro.pk, token]),
            reverse("turnos:responder_turno", args=[self.turno.pk, "basura"]),
        )
        for url in casos:
            self.assertEqual(self.client.get(url).status_code, 400, url)
            self.assertEqual(self.client.post(url).status_code, 400, url)
        self.turno.refresh_from_db()
        otro.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(otro.estado, Turno.ESTADO_PENDIENTE)

    def test_token_vencido_o_turno_reprogramado_o_pasado(self):
        url = self._url(ACCION_CONFIRMAR)
        with mock.patch("turnos.services.MAX_EDAD_TOKEN_SEGUNDOS", -1):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "venció", status_code=400)

        with mock.patch("turnos.services.fecha_hora_esta_en_pasado", return_value=True):
            response = self.client.post(url)
        self.assertContains(response, "ya pasó")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)

        Turno.objects.filter(pk=self.turno.pk).update(hora=time(11))
        response = self.client.post(url)
        self.assertContains(response, "cambió de día u horario", status_code=400)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)


# ---------------------------------------------------------------------------
# Links de mails con SITE_URL, subjects de una línea, token vs reprogramación
# y slug concurrente
# ---------------------------------------------------------------------------

from .notificaciones import asunto_una_linea, avisar_reserva_publica  # noqa: E402
from .services import (  # noqa: E402
    TokenAccionInvalido,
    responder_reconfirmacion,
    validar_token_accion,
)


@override_settings(
    SITE_URL="https://psiquito.example",
    ALLOWED_HOSTS=["testserver", "evil.example"],
)
class LinksDeMailsUsanSiteUrlTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()
        # Host header forjado (pero aceptado por ALLOWED_HOSTS).
        self.client.defaults["HTTP_HOST"] = "evil.example"

    def test_reserva_con_host_malicioso_manda_links_a_site_url(self):
        self._pedir_reserva()
        mensajes = list(mail.outbox)
        response = self._confirmar_desde_el_mail()
        self.assertEqual(response.status_code, 200)

        self.assertEqual(len(mail.outbox), 2)
        for mensaje in mensajes + mail.outbox:
            cuerpos = [mensaje.body] + [alt[0] for alt in mensaje.alternatives]
            for cuerpo in cuerpos:
                self.assertNotIn("evil.example", cuerpo)
                self.assertIn("https://psiquito.example/", cuerpo)

    def test_cancelacion_con_host_malicioso_manda_link_a_site_url(self):
        turno = self._turno(self.fecha, time(10), estado=Turno.ESTADO_PENDIENTE)
        url = reverse(
            "turnos:responder_turno",
            args=[turno.pk, generar_token_accion(turno, ACCION_CANCELAR)],
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)

        self.assertContains(response, "Cancelaste el turno")
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("evil.example", mail.outbox[0].body)
        self.assertIn(
            f"https://psiquito.example{reverse('turnos:editar_turno', args=[turno.pk])}",
            mail.outbox[0].body,
        )


class AsuntoDeMailsTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_asunto_una_linea_colapsa_espacios_y_saltos(self):
        self.assertEqual(
            asunto_una_linea("Nuevo turno:\r\n  Ana\tPérez\nBcc: x@evil.example "),
            "Nuevo turno: Ana Pérez Bcc: x@evil.example",
        )

    def test_nombre_con_saltos_no_rompe_ni_inyecta_headers(self):
        # Data that bypassed the form (admin, shell, legacy rows).
        Paciente.objects.filter(pk=self.paciente.pk).update(
            first_name="Marta\r\nBcc: x@evil.example"
        )
        self.paciente.refresh_from_db()
        turno = self._turno(self.lunes, time(10), estado=Turno.ESTADO_PENDIENTE)
        turno.refresh_from_db()

        with self.captureOnCommitCallbacks(execute=True):
            avisar_reserva_publica(turno)

        self.assertEqual(len(mail.outbox), 2)
        al_profesional = next(m for m in mail.outbox if m.to == [self.psicologo.email])
        self.assertNotIn("\n", al_profesional.subject)
        self.assertNotIn("\r", al_profesional.subject)
        self.assertIn("Marta Bcc: x@evil.example", al_profesional.subject)
        for mensaje in mail.outbox:
            self.assertEqual(mensaje.bcc, [])
            self.assertNotIn("x@evil.example", mensaje.recipients())

    def test_reserva_publica_rechaza_saltos_en_nombre_y_apellido(self):
        from .forms import DatosPacienteForm

        base = {
            "email": "control@example.com",
            "nombre": "Ana",
            "apellido": "Pérez",
            "telefono": "1100000000",
        }
        self.assertTrue(DatosPacienteForm(data=base).is_valid())
        for campo in ("nombre", "apellido"):
            form = DatosPacienteForm(data={**base, campo: "Ana\r\nBcc: x@evil.example"})
            self.assertFalse(form.is_valid())
            self.assertIn(campo, form.errors)


class TokenVsReprogramacionTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.fecha = timezone.localdate() + timedelta(days=1)
        self.turno = self._turno(self.fecha, time(10), estado=Turno.ESTADO_PENDIENTE)

    def test_reprogramado_entre_validar_y_responder_invalida_el_link(self):
        for accion in (ACCION_CONFIRMAR, ACCION_CANCELAR):
            token = generar_token_accion(self.turno, accion)
            turno, accion_token, fecha_hora = validar_token_accion(token, self.turno.pk)
            # The professional reschedules before the answer takes the lock.
            Turno.objects.filter(pk=self.turno.pk).update(hora=time(11))

            with self.assertRaises(TokenAccionInvalido):
                responder_reconfirmacion(turno, accion_token, fecha_hora)

            self.turno.refresh_from_db()
            self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
            Turno.objects.filter(pk=self.turno.pk).update(hora=time(10))
            self.turno.refresh_from_db()

    def test_vista_responde_400_si_se_reprograma_durante_el_post(self):
        from . import views

        url = reverse(
            "turnos:responder_turno",
            args=[self.turno.pk, generar_token_accion(self.turno, ACCION_CANCELAR)],
        )
        validar_original = views.validar_token_accion

        def validar_y_reprogramar(token, id_turno):
            resultado = validar_original(token, id_turno)
            Turno.objects.filter(pk=id_turno).update(fecha=self.fecha + timedelta(days=1))
            return resultado

        with mock.patch.object(
            views, "validar_token_accion", side_effect=validar_y_reprogramar
        ), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)

        self.assertContains(response, "cambió de día u horario", status_code=400)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(mail.outbox, [])

    def test_mismo_horario_responde_normalmente(self):
        token = generar_token_accion(self.turno, ACCION_CONFIRMAR)
        turno, accion, fecha_hora = validar_token_accion(token, self.turno.pk)
        resultado, turno = responder_reconfirmacion(turno, accion, fecha_hora)
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)


class SlugConcurrenteTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()  # self.psicologo tiene slug "ana-horarios".

    def _nuevo(self, n, **extra):
        return Psicologo.objects.create_user(
            username=f"carrera{n}",
            email=f"carrera{n}@example.com",
            password="ClaveSegura123!",
            dni=f"6300000{n}",
            telefono="1100000000",
            matricula=f"MN-63{n}",
            first_name="Ana",
            last_name="Horarios",
            **extra,
        )

    def test_slug_tomado_en_paralelo_se_reintenta_con_sufijo_aleatorio(self):
        # The availability check missed the concurrent insert: the generated
        # slug collides with an existing one at INSERT time.
        with mock.patch(
            "turnos.models.generar_slug_psicologo", return_value="ana-horarios"
        ):
            psicologo = self._nuevo(1)

        self.assertRegex(psicologo.slug, r"^ana-horarios-[a-z0-9]{6}$")
        psicologo.refresh_from_db()
        self.assertRegex(psicologo.slug, r"^ana-horarios-[a-z0-9]{6}$")
        self.assertEqual(Persona.objects.filter(email="carrera1@example.com").count(), 1)

    def test_tras_tres_choques_propaga_el_error_sin_dejar_filas(self):
        self._nuevo(2, slug="ana-horarios-zzzzzz")
        with mock.patch(
            "turnos.models.generar_slug_psicologo", return_value="ana-horarios"
        ), mock.patch(
            "turnos.models.get_random_string", return_value="zzzzzz"
        ) as aleatorio, self.assertRaises(IntegrityError):
            self._nuevo(3)

        self.assertEqual(aleatorio.call_count, 2)
        self.assertFalse(Persona.objects.filter(email="carrera3@example.com").exists())

    def test_otro_integrity_error_no_se_reintenta(self):
        with mock.patch(
            "turnos.models.get_random_string", return_value="yyyyyy"
        ) as aleatorio, self.assertRaises(IntegrityError):
            # Matrícula duplicada: no es un choque de slug.
            Psicologo.objects.create_user(
                username="dup",
                email="dup@example.com",
                password="x",
                matricula=self.psicologo.matricula,
                first_name="Otro",
                last_name="Nombre",
            )
        self.assertEqual(aleatorio.call_count, 0)


# ---------------------------------------------------------------------------
# Bloqueos y feriados
# ---------------------------------------------------------------------------

from datetime import datetime  # noqa: E402

from .calendario import construir_mes, construir_semana  # noqa: E402
from .models import Bloqueo  # noqa: E402
from .services import (  # noqa: E402
    TurnoNoDisponible,
    TurnosAfectadosSinConfirmar,
    bloqueos_en_rango,
    guardar_bloqueo,
    listar_bloqueos,
)


def _dt(fecha, hora=time.min):
    """Aware local datetime (America/Argentina/Buenos_Aires in settings)."""
    return timezone.make_aware(datetime.combine(fecha, hora))


class _BloqueosMixin(_AgendaPublicaMixin):
    """Agenda lunes-viernes 09-11 (turnos de 60') y helpers de bloqueos."""

    def setUp(self):
        self._configurar_agenda()

    def _bloqueo(self, inicio, fin, motivo="", todo_el_dia=False, psicologo=None):
        return Bloqueo.objects.create(
            psicologo=psicologo or self.psicologo,
            inicio=inicio,
            fin=fin,
            motivo=motivo,
            todo_el_dia=todo_el_dia,
        )

    def _dias(self, desde, hasta=None, motivo="", psicologo=None):
        hasta = hasta or desde
        return self._bloqueo(
            _dt(desde),
            _dt(hasta + timedelta(days=1)),
            motivo,
            todo_el_dia=True,
            psicologo=psicologo,
        )

    def _post_dias(self, desde, hasta=None, url=None, **extra):
        return self.client.post(
            url or reverse("turnos:bloqueos"),
            {
                "modo": "dias",
                "fecha_desde": desde.isoformat(),
                "fecha_hasta": hasta.isoformat() if hasta else "",
                **extra,
            },
        )

    def _post_horas(self, fecha, desde, hasta, url=None, **extra):
        return self.client.post(
            url or reverse("turnos:bloqueos"),
            {
                "modo": "horas",
                "fecha": fecha.isoformat(),
                "hora_desde": desde,
                "hora_hasta": hasta,
                **extra,
            },
        )


class BloqueosCrudTests(_BloqueosMixin, TestCase):
    def test_permisos_anonimo_paciente_y_psicologo_ajeno(self):
        bloqueo = self._dias(self.fecha, motivo="Privado")
        lista = reverse("turnos:bloqueos")
        editar = reverse("turnos:editar_bloqueo", args=[bloqueo.pk])
        eliminar = reverse("turnos:eliminar_bloqueo", args=[bloqueo.pk])
        login = reverse("usuarios:login")

        for url in (lista, editar):
            self.assertRedirects(self.client.get(url), f"{login}?next={url}")
        self.assertRedirects(self.client.post(eliminar), f"{login}?next={eliminar}")

        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(lista).status_code, 403)
        self.assertEqual(self.client.get(editar).status_code, 403)
        self.assertEqual(self.client.post(eliminar).status_code, 403)

        self.client.force_login(self.otro_psicologo)
        response = self.client.get(lista)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Privado")
        self.assertEqual(self.client.get(editar).status_code, 404)
        self.assertEqual(
            self._post_horas(self.fecha, "09:00", "10:00", url=editar).status_code, 404
        )
        self.assertEqual(self.client.post(eliminar).status_code, 404)
        self.assertTrue(Bloqueo.objects.filter(pk=bloqueo.pk, motivo="Privado").exists())

    def test_alta_dias_completos_es_inclusiva_y_termina_al_dia_siguiente_local(self):
        self.client.force_login(self.psicologo)
        martes = self.fecha + timedelta(days=1)
        response = self._post_dias(self.fecha, martes, motivo="Congreso")
        self.assertRedirects(response, reverse("turnos:bloqueos"))

        bloqueo = Bloqueo.objects.get(psicologo=self.psicologo)
        self.assertEqual(bloqueo.inicio, _dt(self.fecha))
        self.assertEqual(bloqueo.fin, _dt(self.fecha + timedelta(days=2)))
        self.assertEqual(timezone.localtime(bloqueo.fin).time(), time(0))
        self.assertTrue(bloqueo.todo_el_dia)
        self.assertEqual(bloqueo.motivo, "Congreso")
        self.assertEqual(bloqueo.ultimo_dia, martes)

        # Sin "hasta": un solo día.
        self._post_dias(self.fecha + timedelta(days=7))
        uno = Bloqueo.objects.exclude(pk=bloqueo.pk).get()
        self.assertEqual(uno.fin - uno.inicio, timedelta(days=1))

        response = self.client.get(reverse("turnos:bloqueos"))
        self.assertEqual(response.context["seccion"], "bloqueos")
        self.assertEqual(response.context["proximos"], [bloqueo, uno])
        self.assertContains(response, "Congreso")
        self.assertContains(response, reverse("turnos:editar_bloqueo", args=[bloqueo.pk]))

    def test_alta_rango_horario_y_cruce_de_medianoche(self):
        self.client.force_login(self.psicologo)
        self.assertRedirects(
            self._post_horas(self.fecha, "09:30", "10:15"), reverse("turnos:bloqueos")
        )
        parcial = Bloqueo.objects.get()
        self.assertEqual(
            (parcial.inicio, parcial.fin),
            (_dt(self.fecha, time(9, 30)), _dt(self.fecha, time(10, 15))),
        )
        self.assertFalse(parcial.todo_el_dia)

        viernes = self.fecha + timedelta(days=4)
        self._post_horas(viernes, "22:00", "02:00")
        noche = Bloqueo.objects.exclude(pk=parcial.pk).get()
        self.assertEqual(noche.inicio, _dt(viernes, time(22)))
        self.assertEqual(noche.fin, _dt(viernes + timedelta(days=1), time(2)))

    def test_validaciones_del_formulario_y_del_modelo(self):
        self.client.force_login(self.psicologo)
        response = self._post_dias(self.fecha, self.fecha - timedelta(days=1))
        self.assertTrue(response.context["form"].has_error("fecha_hasta"))
        response = self._post_horas(self.fecha, "10:00", "10:00")
        self.assertTrue(response.context["form"].has_error("hora_hasta"))
        response = self.client.post(reverse("turnos:bloqueos"), {"modo": "horas"})
        form = response.context["form"]
        for campo in ("fecha", "hora_desde", "hora_hasta"):
            self.assertTrue(form.has_error(campo), campo)
        response = self.client.post(reverse("turnos:bloqueos"), {"modo": "dias"})
        self.assertTrue(response.context["form"].has_error("fecha_desde"))
        response = self.client.post(reverse("turnos:bloqueos"), {"modo": "otro"})
        self.assertTrue(response.context["form"].has_error("modo"))
        self.assertFalse(Bloqueo.objects.exists())

        invalido = Bloqueo(
            psicologo=self.psicologo,
            inicio=_dt(self.fecha, time(10)),
            fin=_dt(self.fecha, time(9)),
        )
        with self.assertRaises(ValidationError):
            invalido.full_clean()
        with self.assertRaises(ValidationError):
            guardar_bloqueo(
                self.psicologo, _dt(self.fecha, time(10)), _dt(self.fecha, time(10))
            )
        with transaction.atomic(), self.assertRaises(IntegrityError):
            invalido.save()
        self.assertFalse(Bloqueo.objects.exists())

    def test_editar_y_eliminar_incluso_bloqueos_pasados(self):
        self.client.force_login(self.psicologo)
        pasado = self._dias(timezone.localdate() - timedelta(days=10), motivo="Feriado")
        editar = reverse("turnos:editar_bloqueo", args=[pasado.pk])

        response = self.client.get(editar)
        form = response.context["form"]
        self.assertEqual(form.initial["modo"], "dias")
        self.assertEqual(form.initial["fecha_desde"], pasado.inicio_local.date())
        self.assertEqual(form.initial["fecha_hasta"], pasado.inicio_local.date())
        self.assertIn(
            pasado, self.client.get(reverse("turnos:bloqueos")).context["recientes"]
        )

        dia = timezone.localdate() - timedelta(days=9)
        self.assertRedirects(
            self._post_horas(dia, "08:00", "12:00", url=editar, motivo="Trámite"),
            reverse("turnos:bloqueos"),
        )
        pasado.refresh_from_db()
        self.assertEqual(
            (pasado.inicio, pasado.fin), (_dt(dia, time(8)), _dt(dia, time(12)))
        )
        self.assertFalse(pasado.todo_el_dia)
        self.assertEqual(pasado.motivo, "Trámite")
        form = self.client.get(editar).context["form"]
        self.assertEqual(form.initial["modo"], "horas")
        self.assertEqual(form.initial["hora_hasta"], time(12))

        eliminar = reverse("turnos:eliminar_bloqueo", args=[pasado.pk])
        self.assertEqual(self.client.get(eliminar).status_code, 405)
        self.assertRedirects(self.client.post(eliminar), reverse("turnos:bloqueos"))
        self.assertFalse(Bloqueo.objects.exists())

    def test_lista_separa_proximos_y_recientes_y_cuenta_conflictos(self):
        turno = self._turno(self.fecha, time(10))
        futuro = self._dias(self.fecha)
        reciente = self._dias(timezone.localdate() - timedelta(days=5))
        self._dias(timezone.localdate() - timedelta(days=60))  # viejo: no se lista

        with self.assertNumQueries(2):
            datos = listar_bloqueos(self.psicologo)
        self.assertEqual(datos["proximos"], [futuro])
        self.assertEqual(datos["recientes"], [reciente])
        self.assertEqual(datos["proximos"][0].turnos_en_conflicto, [turno])

        self.client.force_login(self.psicologo)
        self.assertContains(
            self.client.get(reverse("turnos:bloqueos")), "1 turno activo dentro de este bloqueo"
        )

    def test_atajo_desde_calendario_precarga_la_fecha_validada(self):
        self.client.force_login(self.psicologo)
        volver = f"{reverse('turnos:calendario')}?fecha={self.fecha.isoformat()}"
        calendario = self.client.get(
            reverse("turnos:calendario"), {"fecha": self.fecha.isoformat()}
        )
        self.assertContains(
            calendario,
            f"{reverse('turnos:bloqueos')}?fecha={self.fecha.isoformat()}&amp;next=",
        )
        self.assertContains(calendario, "Bloquear un horario")

        response = self.client.get(
            reverse("turnos:bloqueos"), {"fecha": self.fecha.isoformat(), "next": volver}
        )
        form = response.context["form"]
        self.assertEqual(form.initial["fecha_desde"], self.fecha)
        self.assertEqual(form.initial["fecha"], self.fecha)
        self.assertEqual(response.context["next_url"], volver)
        self.assertContains(response, f'value="{self.fecha.isoformat()}"')

        invalido = self.client.get(
            reverse("turnos:bloqueos"),
            {"fecha": "31/12/2030", "next": "https://evil.example/"},
        )
        self.assertNotIn("fecha_desde", invalido.context["form"].initial)
        self.assertEqual(invalido.context["next_url"], "")

        guardado = self._post_dias(self.fecha, next=volver)
        self.assertRedirects(guardado, volver)

    def test_pestania_bloqueos_en_la_navegacion(self):
        self.client.force_login(self.psicologo)
        for nombre in ("calendario", "agenda", "horarios", "bloqueos"):
            self.assertContains(
                self.client.get(reverse(f"turnos:{nombre}")),
                f'href="{reverse("turnos:bloqueos")}"',
            )


class BloqueosTurnosAfectadosTests(_BloqueosMixin, TestCase):
    def test_requiere_confirmacion_y_no_cancela_ni_avisa(self):
        afectado = self._turno(self.fecha, time(10), estado=Turno.ESTADO_PENDIENTE)
        self._turno(self.fecha, time(9), estado=Turno.ESTADO_CANCELADO)
        self._turno(self.fecha + timedelta(days=1), time(9))  # fuera del bloqueo
        self.client.force_login(self.psicologo)

        with self.captureOnCommitCallbacks(execute=True):
            response = self._post_dias(self.fecha, motivo="Vacaciones")
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(form.turnos_afectados, [afectado])
        self.assertIn("1 turno activo", form.non_field_errors()[0])
        self.assertContains(response, "Marta Calendario")
        self.assertContains(
            response, f'name="turnos_confirmados" value="{afectado.pk}"'
        )
        self.assertContains(response, 'name="confirmar_turnos_afectados"')
        self.assertFalse(Bloqueo.objects.exists())

        # Marcar la casilla sin los ids vistos no alcanza.
        response = self._post_dias(self.fecha, confirmar_turnos_afectados="on")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Bloqueo.objects.exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = self._post_dias(
                self.fecha,
                motivo="Vacaciones",
                confirmar_turnos_afectados="on",
                turnos_confirmados=str(afectado.pk),
            )
        self.assertRedirects(response, reverse("turnos:bloqueos"))
        self.assertEqual(Bloqueo.objects.count(), 1)
        afectado.refresh_from_db()
        self.assertEqual(afectado.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(mail.outbox, [])

    def test_turno_nuevo_entre_confirmaciones_vuelve_a_pedir_confirmacion(self):
        primero = self._turno(self.fecha, time(9))
        self._turno(self.fecha, time(10))  # reservado después de ver la lista
        self.client.force_login(self.psicologo)
        response = self._post_dias(
            self.fecha,
            confirmar_turnos_afectados="on",
            turnos_confirmados=str(primero.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["form"].turnos_afectados), 2)
        self.assertFalse(Bloqueo.objects.exists())

    def test_servicio_revalida_bajo_el_lock(self):
        turno = self._turno(self.fecha, time(9))
        with self.assertRaises(TurnosAfectadosSinConfirmar) as ctx:
            guardar_bloqueo(
                self.psicologo, _dt(self.fecha), _dt(self.fecha + timedelta(days=1))
            )
        self.assertEqual(ctx.exception.turnos, [turno])
        self.assertFalse(Bloqueo.objects.exists())
        bloqueo = guardar_bloqueo(
            self.psicologo,
            _dt(self.fecha),
            _dt(self.fecha + timedelta(days=1)),
            turnos_confirmados={turno.pk},
        )
        self.assertEqual(bloqueo.psicologo, self.psicologo)

    def test_vista_muestra_turno_reservado_durante_la_confirmacion(self):
        turno = self._turno(self.fecha, time(9))
        self.client.force_login(self.psicologo)
        # El form valida sin turnos y el turno aparece justo antes de guardar.
        with mock.patch(
            "turnos.forms.turnos_nuevos_afectados", return_value=[]
        ):
            response = self._post_dias(self.fecha)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].turnos_afectados, [turno])
        self.assertFalse(Bloqueo.objects.exists())

    def test_turno_que_cruza_medianoche_hacia_el_bloqueo_es_afectado(self):
        domingo = self.fecha - timedelta(days=1)
        turno = self._turno(domingo, time(23, 30), duracion=60)
        self.client.force_login(self.psicologo)
        response = self._post_dias(self.fecha)
        self.assertEqual(response.context["form"].turnos_afectados, [turno])

    def test_editar_bloqueo_tambien_pide_confirmacion(self):
        bloqueo = self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)))
        turno = self._turno(self.fecha, time(10))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_bloqueo", args=[bloqueo.pk])
        response = self._post_horas(self.fecha, "09:00", "11:00", url=url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].turnos_afectados, [turno])
        bloqueo.refresh_from_db()
        self.assertEqual(bloqueo.fin, _dt(self.fecha, time(10)))

        response = self._post_horas(
            self.fecha, "09:00", "11:00", url=url,
            confirmar_turnos_afectados="on", turnos_confirmados=str(turno.pk),
        )
        self.assertRedirects(response, reverse("turnos:bloqueos"))
        bloqueo.refresh_from_db()
        self.assertEqual(bloqueo.fin, _dt(self.fecha, time(11)))
        self.assertEqual(Bloqueo.objects.count(), 1)


class BloqueosDisponibilidadTests(_BloqueosMixin, TestCase):
    def test_bloqueo_parcial_resta_las_franjas_que_pisa(self):
        self._bloqueo(_dt(self.fecha, time(9, 30)), _dt(self.fecha, time(9, 45)))
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])

    def test_bloqueo_adyacente_no_resta(self):
        self._bloqueo(_dt(self.fecha, time(8)), _dt(self.fecha, time(9)))
        self._bloqueo(_dt(self.fecha, time(11)), _dt(self.fecha, time(12)))
        self.assertEqual(
            horarios_disponibles(self.psicologo, self.fecha), [time(9), time(10)]
        )

    def test_dia_completo_y_varios_dias(self):
        martes = self.fecha + timedelta(days=1)
        miercoles = self.fecha + timedelta(days=2)
        jueves = self.fecha + timedelta(days=3)
        self._dias(martes, miercoles)
        rango = disponibilidad_en_rango(self.psicologo, self.fecha, jueves)
        self.assertEqual(rango[self.fecha], [time(9), time(10)])
        self.assertEqual(rango[martes], [])
        self.assertEqual(rango[miercoles], [])
        self.assertEqual(rango[jueves], [time(9), time(10)])
        self.assertEqual(
            bloqueos_en_rango(self.psicologo, self.fecha, jueves),
            {martes: [(0, 1440)], miercoles: [(0, 1440)]},
        )

    def test_cruce_de_medianoche(self):
        domingo = self.fecha - timedelta(days=1)
        self._bloqueo(_dt(domingo, time(22)), _dt(self.fecha, time(9, 30)))
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])
        self.assertEqual(
            bloqueos_en_rango(self.psicologo, domingo, self.fecha),
            {domingo: [(22 * 60, 1440)], self.fecha: [(0, 9 * 60 + 30)]},
        )
        # Un bloqueo que termina justo a las 00:00 no toca el día siguiente.
        martes = self.fecha + timedelta(days=1)
        self._bloqueo(_dt(self.fecha, time(20)), _dt(martes))
        self.assertEqual(bloqueos_en_rango(self.psicologo, martes, martes), {})
        self.assertEqual(
            horarios_disponibles(self.psicologo, martes), [time(9), time(10)]
        )

    def test_bloqueos_solapados_se_unen(self):
        self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(9, 40)))
        self._bloqueo(_dt(self.fecha, time(9, 20)), _dt(self.fecha, time(10, 10)))
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [])

        martes = self.fecha + timedelta(days=1)
        self._bloqueo(_dt(martes, time(9)), _dt(martes, time(10)))
        self._bloqueo(_dt(martes, time(9, 30)), _dt(martes, time(9, 45)))
        self.assertEqual(horarios_disponibles(self.psicologo, martes), [time(10)])

    def test_bloqueos_de_otro_psicologo_no_afectan(self):
        self._dias(self.fecha, psicologo=self.otro_psicologo)
        self.assertEqual(
            horarios_disponibles(self.psicologo, self.fecha), [time(9), time(10)]
        )

    def test_queries_constantes_con_muchos_bloqueos(self):
        for dia in range(15):
            fecha = self.fecha + timedelta(days=dia % 7)
            self._bloqueo(_dt(fecha, time(10)), _dt(fecha, time(10, 30)))
        hoy = timezone.localdate()
        with self.assertNumQueries(3):  # horarios + turnos + bloqueos
            rango = disponibilidad_en_rango(self.psicologo, hoy, hoy + timedelta(days=20))
        self.assertEqual(rango[self.fecha], [time(9)])


class BloqueosAgendaPublicaYReservaTests(_BloqueosMixin, TestCase):
    def test_agenda_publica_no_muestra_franjas_ni_dias_bloqueados(self):
        martes = self.fecha + timedelta(days=1)
        self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)), "Dentista")
        self._dias(martes, motivo="Vacaciones")

        response = self.client.get(
            self._url("agenda_publica"), {"fecha": self.fecha.isoformat()}
        )
        self.assertEqual(response.context["horarios"], [time(10)])
        self.assertNotContains(response, 'value="09:00"')
        self.assertNotContains(response, "Dentista")
        self.assertNotContains(response, "Vacaciones")
        por_fecha = {dia["fecha"]: dia["libres"] for dia in response.context["dias"]}
        self.assertEqual(por_fecha[martes], 0)

        response = self.client.get(
            self._url("agenda_publica"), {"fecha": martes.isoformat()}
        )
        self.assertEqual(response.context["fecha_seleccionada"], martes)
        self.assertEqual(response.context["horarios"], [])
        self.assertNotContains(response, "Vacaciones")

    def test_elegir_horario_bloqueado_se_rechaza(self):
        self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)))
        response = self._elegir("09:00")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("hora"))
        self.assertNotIn(RESERVA_KEY, self.client.session)

    def test_bloqueo_creado_entre_el_paso_1_y_confirmar(self):
        self.assertRedirects(self._elegir("09:00"), self._url("reserva_datos"))
        self.client.post(self._url("reserva_datos"), self._datos_minimos())
        self._bloqueo(_dt(self.fecha, time(8)), _dt(self.fecha, time(12)), "Imprevisto")

        response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertRedirects(response, self._url("agenda_publica"))
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(
            Paciente.objects.filter(email="nueva.paciente@example.com").exists()
        )

    def test_paciente_logueado_tampoco_reserva_en_bloqueo(self):
        self.client.force_login(self.paciente)
        self.assertRedirects(self._elegir("10:00"), self._url("reserva_confirmar"))
        self._dias(self.fecha)
        response = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertRedirects(response, self._url("agenda_publica"))
        self.assertFalse(Turno.objects.exists())

    def test_servicio_rechaza_horario_bloqueado(self):
        self._bloqueo(_dt(self.fecha, time(10)), _dt(self.fecha, time(11)))
        datos = {
            "fecha": self.fecha,
            "hora": time(10),
            "modalidad": Turno.MODALIDAD_VIRTUAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }
        with self.assertRaises(TurnoNoDisponible):
            guardar_turno_con_paciente(
                self.psicologo, datos, paciente=self.paciente, validar_horario=True
            )
        # Sin validar_horario (alta manual del profesional) también se rechaza.
        with self.assertRaises(TurnoNoDisponible):
            guardar_turno_con_paciente(self.psicologo, datos, paciente=self.paciente)
        self.assertFalse(Turno.objects.exists())


RESERVA_KEY = "turnos_reserva_publica"


class BloqueosFormularioTurnoTests(_BloqueosMixin, TestCase):
    def _datos(self, hora="09:00", **extra):
        return {
            "modo_paciente": "existente",
            "paciente": self.paciente.pk,
            "fecha": self.fecha.isoformat(),
            "hora": hora,
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
            **extra,
        }

    def test_alta_manual_en_horario_bloqueado_se_rechaza_con_mensaje_claro(self):
        self._dias(self.fecha, motivo="Vacaciones")
        self.client.force_login(self.psicologo)
        for hora in ("09:00", "20:00"):  # en horario de atención y fuera de él
            response = self.client.post(reverse("turnos:crear_turno"), self._datos(hora))
            self.assertEqual(response.status_code, 200)
            errores = response.context["form"].errors["hora"]
            self.assertIn("bloqueado", errores[0])
            self.assertIn("Vacaciones", errores[0])
        self.assertFalse(Turno.objects.exists())

    def test_turno_que_termina_dentro_de_un_bloqueo_se_rechaza(self):
        self._bloqueo(_dt(self.fecha, time(10, 30)), _dt(self.fecha, time(11)))
        form = TurnoForm(self._datos("10:00"), psicologo=self.psicologo)
        self.assertFalse(form.is_valid())
        self.assertTrue(form.has_error("hora"))
        form = TurnoForm(self._datos("09:00"), psicologo=self.psicologo)
        self.assertTrue(form.is_valid(), form.errors)

    def test_turno_existente_en_conflicto_puede_editarse_sin_moverlo(self):
        turno = self._turno(self.fecha, time(9), estado=Turno.ESTADO_PENDIENTE)
        self._dias(self.fecha)
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_turno", args=[turno.pk])
        response = self.client.post(
            url, self._datos("09:00", estado=Turno.ESTADO_CONFIRMADO)
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)

        response = self.client.post(url, self._datos("10:00"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("hora"))
        turno.refresh_from_db()
        self.assertEqual(turno.hora, time(9))


class BloqueosCalendarioTests(_BloqueosMixin, TestCase):
    def test_semana_dibuja_bloqueo_y_no_ofrece_alta_debajo(self):
        conflicto = self._turno(self.fecha, time(10))
        libre = self._turno(self.fecha + timedelta(days=1), time(10))
        bloqueo = self._bloqueo(
            _dt(self.fecha, time(10)), _dt(self.fecha, time(11)), "Congreso"
        )

        with self.assertNumQueries(3):  # turnos + horarios + bloqueos
            semana = construir_semana(self.psicologo, self.fecha)
        lunes = semana["dias"][0]
        self.assertEqual(semana["bloqueos"], [bloqueo])
        self.assertEqual(len(lunes["bloqueos"]), 1)
        item = lunes["bloqueos"][0]
        self.assertEqual(item["bloqueo"], bloqueo)
        self.assertEqual((item["top"], item["alto"]), ("50.0000", "50.0000"))  # 09-11
        self.assertEqual((item["desde"], item["hasta"]), ("10:00", "11:00"))
        self.assertEqual(
            [s["bloqueado"] for s in lunes["slots"]], [False, False, True, True]
        )
        self.assertFalse(lunes["bloqueado_completo"])
        turnos = {t.pk: t for t in semana["turnos"]}
        self.assertTrue(turnos[conflicto.pk].en_conflicto_bloqueo)
        self.assertFalse(turnos[libre.pk].en_conflicto_bloqueo)

        self.client.force_login(self.psicologo)
        response = self.client.get(
            reverse("turnos:calendario"), {"fecha": self.fecha.isoformat()}
        )
        alta = f"{reverse('turnos:crear_turno')}?fecha={self.fecha.isoformat()}&amp;hora="
        self.assertContains(response, alta + "09:00")
        self.assertNotContains(response, alta + "10:00")
        self.assertNotContains(response, alta + "10:30")
        self.assertContains(response, "Congreso")
        self.assertContains(
            response, reverse("turnos:editar_bloqueo", args=[bloqueo.pk]) + "?next="
        )
        self.assertContains(response, "En conflicto con bloqueo", count=1)
        self.assertContains(response, "Bloqueado (sin turnos)")  # leyenda

    def test_semana_recorta_bloqueos_de_varios_dias_al_rango_visible(self):
        miercoles = self.fecha + timedelta(days=2)
        viernes = self.fecha + timedelta(days=4)
        self._bloqueo(_dt(miercoles, time(10)), _dt(viernes, time(10)))
        dias = construir_semana(self.psicologo, self.fecha)["dias"]
        posiciones = [[(i["top"], i["alto"]) for i in d["bloqueos"]] for d in dias]
        self.assertEqual(posiciones[1], [])
        self.assertEqual(posiciones[2], [("50.0000", "50.0000")])
        self.assertEqual(posiciones[3], [("0.0000", "100.0000")])
        self.assertEqual(posiciones[4], [("0.0000", "50.0000")])
        self.assertTrue(dias[3]["bloqueado_completo"])
        self.assertFalse(dias[4]["bloqueado_completo"])
        self.assertTrue(all(s["bloqueado"] for s in dias[3]["slots"]))

    def test_semana_bloqueos_solapados_en_carriles(self):
        self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)))
        self._bloqueo(_dt(self.fecha, time(9, 30)), _dt(self.fecha, time(11)))
        items = construir_semana(self.psicologo, self.fecha)["dias"][0]["bloqueos"]
        self.assertEqual([i["carriles"] for i in items], [2, 2])
        self.assertEqual([i["izquierda"] for i in items], ["0.0000", "50.0000"])

    def test_mes_marca_dias_completos_y_parciales(self):
        martes = self.fecha + timedelta(days=1)
        miercoles = self.fecha + timedelta(days=2)
        completo = self._dias(martes, motivo="Vacaciones")
        parcial = self._bloqueo(
            _dt(miercoles, time(10)), _dt(miercoles, time(12)), "Médico"
        )
        conflicto = self._turno(martes, time(9))

        with self.assertNumQueries(3):  # turnos + horarios + bloqueos
            mes = construir_mes(self.psicologo, martes)
        celdas = {d["fecha"]: d for semana in mes["semanas"] for d in semana}
        self.assertTrue(celdas[martes]["bloqueado_completo"])
        self.assertEqual(celdas[martes]["bloqueo_principal"], completo)
        self.assertFalse(celdas[miercoles]["bloqueado_completo"])
        self.assertEqual(
            celdas[miercoles]["bloqueos_parciales"],
            [{"bloqueo": parcial, "desde": "10:00", "hasta": "12:00"}],
        )
        self.assertFalse(celdas[self.fecha]["bloqueado_completo"])
        self.assertTrue(celdas[martes]["turnos"][0].en_conflicto_bloqueo)
        self.assertEqual(celdas[martes]["turnos"][0], conflicto)

        self.client.force_login(self.psicologo)
        response = self.client.get(
            reverse("turnos:calendario"), {"vista": "mes", "fecha": martes.isoformat()}
        )
        self.assertContains(response, "Bloqueado: Vacaciones")
        self.assertContains(response, "Bloqueado 10:00–12:00")
        self.assertContains(response, "cal-mes__dia--bloqueado")
        self.assertContains(response, "cal-turno--en-conflicto")
        alta = reverse("turnos:crear_turno") + "?fecha="
        self.assertNotContains(response, f"{alta}{martes.isoformat()}&amp;next=")
        self.assertContains(response, f"{alta}{miercoles.isoformat()}&amp;next=")
        self.assertContains(
            response, reverse("turnos:editar_bloqueo", args=[completo.pk])
        )

    def test_calendario_de_otro_psicologo_no_ve_bloqueos_ajenos(self):
        self._dias(self.fecha, motivo="Secreto")
        self.client.force_login(self.otro_psicologo)
        for vista in ("semana", "mes"):
            response = self.client.get(
                reverse("turnos:calendario"),
                {"vista": vista, "fecha": self.fecha.isoformat()},
            )
            self.assertNotContains(response, "Secreto")
            self.assertEqual(response.context["cal"]["bloqueos"], [])


# ---------------------------------------------------------------------------
# Alta del psicólogo: paciente existente / nuevo, edición y selector de horario
# ---------------------------------------------------------------------------

from .services import (  # noqa: E402
    MENSAJE_EMAIL_YA_REGISTRADO,
    MENSAJE_PACIENTE_YA_EN_CARTERA,
    PacienteFueraDeCartera,
)


class AltaTurnoPacienteTests(_BloqueosMixin, TestCase):
    """Agenda lunes-viernes 09-11; self.paciente en la cartera, paciente_ajeno no."""

    def _turno_post(self, **extra):
        return {
            "fecha": self.fecha.isoformat(),
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
            **extra,
        }

    def _nuevo(self, **extra):
        return self._turno_post(
            **{
                "modo_paciente": "nuevo",
                "email": "paciente.nueva@example.com",
                "nombre": "Nora",
                "apellido": "Nueva",
                "telefono": "1177778888",
                **extra,
            }
        )

    def test_select_lista_solo_pacientes_de_la_cartera_ordenados(self):
        segundo = Paciente.objects.create_user(
            username="abel", email="abel@example.com", first_name="Abel",
            last_name="Acosta", password="x", telefono="1",
        )
        self.psicologo.pacientes.add(segundo)
        self.client.force_login(self.psicologo)

        for url in (reverse("turnos:crear_turno"), reverse("turnos:agenda")):
            response = self.client.get(url)
            form = response.context["form"]
            self.assertEqual(
                list(form.fields["paciente"].queryset), [segundo, self.paciente]
            )
            self.assertFalse(form.cartera_vacia)
            self.assertEqual(form.modo_paciente, "existente")
            self.assertContains(response, "Acosta, Abel — abel@example.com")
            self.assertContains(
                response, "Calendario, Marta — paciente.cal@example.com"
            )
            self.assertNotContains(response, self.paciente_ajeno.email)
            self.assertNotContains(response, "Pedro")
            self.assertContains(response, "data-filtro-pacientes=")
            # Existente preseleccionado.
            self.assertContains(
                response,
                '<input type="radio" name="modo_paciente" value="existente" '
                'required id="id_modo_paciente_0" checked>',
                html=True,
            )

    def test_post_con_paciente_ajeno_da_error_y_no_agenda(self):
        self.client.force_login(self.psicologo)
        for extra in ({}, {"next": reverse("turnos:calendario")}):
            response = self.client.post(
                reverse("turnos:crear_turno"),
                self._turno_post(
                    modo_paciente="existente",
                    paciente=self.paciente_ajeno.pk,
                    **extra,
                ),
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.context["form"].errors["paciente"],
                ["Elegí un paciente de tu cartera."],
            )
            self.assertTemplateUsed(
                response,
                "turnos/crear_turno.html" if extra else "turnos/agenda.html",
            )
            self.assertNotContains(response, self.paciente_ajeno.email)
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )

    def test_modo_existente_sin_paciente_o_sin_modo_da_error(self):
        form = TurnoForm(self._turno_post(modo_paciente="existente"), psicologo=self.psicologo)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["paciente"], ["Elegí un paciente de tu cartera."])

        form = TurnoForm(
            self._turno_post(paciente=self.paciente.pk), psicologo=self.psicologo
        )
        self.assertFalse(form.is_valid())
        self.assertIn("modo_paciente", form.errors)

    def test_modo_existente_agenda_sin_tocar_datos_del_paciente(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:crear_turno"),
            self._turno_post(
                modo_paciente="existente",
                paciente=self.paciente.pk,
                # Campos del bloque "nuevo": se ignoran (aunque sean inválidos).
                email="no-es-un-mail",
                nombre="Otro\nNombre",
                apellido="Cambiado",
                telefono="999",
            ),
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.paciente_id, self.paciente.pk)
        self.paciente.refresh_from_db()
        self.assertEqual(
            (self.paciente.first_name, self.paciente.last_name, self.paciente.email, self.paciente.telefono),
            ("Marta", "Calendario", "paciente.cal@example.com", "1133445566"),
        )
        self.assertEqual(Paciente.objects.count(), 2)

    def test_modo_nuevo_crea_paciente_y_lo_agrega_a_la_cartera(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:crear_turno"),
            # Un paciente elegido en el select se ignora en modo nuevo.
            self._nuevo(paciente=self.paciente_ajeno.pk),
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        nueva = Paciente.objects.get(email="paciente.nueva@example.com")
        self.assertFalse(nueva.has_usable_password())
        self.assertTrue(self.psicologo.pacientes.filter(pk=nueva.pk).exists())
        self.assertEqual(Turno.objects.get(psicologo=self.psicologo).paciente, nueva)
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )

    def test_modo_nuevo_exige_datos_de_la_cuenta(self):
        form = TurnoForm(self._turno_post(modo_paciente="nuevo"), psicologo=self.psicologo)
        self.assertFalse(form.is_valid())
        for campo in ("email", "nombre", "apellido", "telefono"):
            self.assertIn(campo, form.errors)
        self.assertNotIn("paciente", form.errors)

    def test_modo_nuevo_con_mail_de_paciente_propio_sugiere_existente(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:crear_turno"),
            self._nuevo(email="PACIENTE.CAL@example.com"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["email"], [MENSAJE_PACIENTE_YA_EN_CARTERA]
        )
        self.assertContains(response, "Paciente existente")
        self.assertFalse(Turno.objects.exists())

    def test_modo_nuevo_con_mail_ajeno_da_error_vigente(self):
        self.client.force_login(self.psicologo)
        for email, mensaje in (
            (self.paciente_ajeno.email, MENSAJE_EMAIL_YA_REGISTRADO),
            (self.otro_psicologo.email, MENSAJE_EMAIL_YA_REGISTRADO),
        ):
            response = self.client.post(reverse("turnos:crear_turno"), self._nuevo(email=email))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["form"].errors["email"], [mensaje])
            self.assertNotContains(response, "Pedro")
        self.assertFalse(Turno.objects.exists())
        self.paciente_ajeno.refresh_from_db()
        self.assertEqual(self.paciente_ajeno.first_name, "Pedro")
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )

    def test_cartera_vacia_preselecciona_paciente_nuevo(self):
        sin_pacientes = Psicologo.objects.create_user(
            username="sin_cartera", email="sin.cartera@example.com",
            first_name="Sin", last_name="Cartera", password="x",
            dni="51000009", telefono="1", matricula="MN-5009",
        )
        self.client.force_login(sin_pacientes)
        response = self.client.get(reverse("turnos:crear_turno"))
        form = response.context["form"]
        self.assertTrue(form.cartera_vacia)
        self.assertEqual(form.modo_paciente, "nuevo")
        self.assertContains(response, "Todavía no tenés pacientes")
        self.assertNotContains(response, '<select name="paciente"')
        self.assertContains(
            response,
            '<input type="radio" name="modo_paciente" value="nuevo" '
            'required id="id_modo_paciente_1" checked>',
            html=True,
        )

        response = self.client.post(
            reverse("turnos:crear_turno"),
            self._turno_post(modo_paciente="existente", paciente=self.paciente.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("paciente", response.context["form"].errors)
        self.assertFalse(Turno.objects.exists())

    def test_servicio_revalida_la_cartera_bajo_el_lock(self):
        datos = {
            "fecha": self.fecha,
            "hora": time(9),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }
        with self.assertRaises(PacienteFueraDeCartera):
            guardar_turno_con_paciente(
                self.psicologo, datos, paciente=self.paciente_ajeno,
                paciente_de_cartera=True,
            )
        self.assertFalse(Turno.objects.exists())
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )

    def test_paciente_quitado_de_la_cartera_durante_el_envio(self):
        self.client.force_login(self.psicologo)
        original = TurnoForm.clean

        def quitar_de_la_cartera(form):
            datos = original(form)
            self.psicologo.pacientes.remove(self.paciente)
            return datos

        with mock.patch.object(TurnoForm, "clean", quitar_de_la_cartera):
            response = self.client.post(
                reverse("turnos:crear_turno"),
                self._turno_post(modo_paciente="existente", paciente=self.paciente.pk),
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no está en tu cartera", str(response.context["form"].non_field_errors()))
        self.assertFalse(Turno.objects.exists())

    def test_editar_muestra_paciente_fijo_e_ignora_cambios_de_paciente(self):
        turno = self._turno(self.fecha, time(9), estado=Turno.ESTADO_PENDIENTE)
        self.psicologo.pacientes.add(self.paciente_ajeno)  # otro paciente propio
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_turno", args=[turno.pk])

        response = self.client.get(url)
        self.assertContains(response, "Marta Calendario")
        self.assertContains(response, "paciente.cal@example.com")
        for campo in ("email", "nombre", "apellido", "paciente", "modo_paciente", "password"):
            self.assertNotContains(response, f'name="{campo}"')
        self.assertNotIn("email", response.context["form"].fields)

        response = self.client.post(
            url,
            self._turno_post(
                hora="10:00",
                estado=Turno.ESTADO_CONFIRMADO,
                paciente=self.paciente_ajeno.pk,
                modo_paciente="existente",
                email=self.paciente_ajeno.email,
                nombre="Cambio",
            ),
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        turno.refresh_from_db()
        self.assertEqual(turno.paciente_id, self.paciente.pk)
        self.assertEqual((turno.hora, turno.estado), (time(10), Turno.ESTADO_CONFIRMADO))
        self.paciente.refresh_from_db()
        self.assertEqual(self.paciente.first_name, "Marta")


class SelectorFechaHoraTests(_BloqueosMixin, TestCase):
    """Endpoint de disponibilidad mensual y markup del selector."""

    def _get(self, fecha, **params):
        return self.client.get(
            reverse("turnos:disponibilidad_turnos"),
            {"mes": fecha.strftime("%Y-%m"), **params},
        )

    def _dias(self, fecha, **params):
        response = self._get(fecha, **params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["dias"]

    def test_permisos(self):
        url = reverse("turnos:disponibilidad_turnos")
        response = self.client.get(url, {"mes": self.fecha.strftime("%Y-%m")})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response["Location"])

        self.client.force_login(self.paciente)
        self.assertEqual(self._get(self.fecha).status_code, 403)

        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.post(url, {"mes": "2030-01"}).status_code, 405)

    def test_cada_psicologo_ve_solo_su_disponibilidad(self):
        self._turno(self.fecha, time(9))
        Horario.objects.create(
            dia_semana=self.fecha.weekday(), horaInicio=time(14), horaFin=time(15),
            psicologo=self.otro_psicologo,
        )
        self.client.force_login(self.psicologo)
        self.assertEqual(self._dias(self.fecha)[self.fecha.isoformat()], ["10:00"])

        self.client.force_login(self.otro_psicologo)
        self.assertEqual(self._dias(self.fecha)[self.fecha.isoformat()], ["14:00"])
        # No puede excluir (ni sondear) turnos ajenos.
        ajeno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(self._get(self.fecha, excluir=ajeno.pk).status_code, 404)

    def test_parametros_invalidos_dan_400(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:disponibilidad_turnos")
        hoy = timezone.localdate()
        for params in (
            {},
            {"mes": ""},
            {"mes": "2026-13"},
            {"mes": "2026-00"},
            {"mes": "2026-1"},
            {"mes": "abcd-ef"},
            {"mes": "2026-12-01"},
            {"mes": f"{hoy.year + 3}-01"},
            {"mes": f"{hoy.year - 2}-01"},
            {"mes": hoy.strftime("%Y-%m"), "excluir": "x"},
            {"mes": hoy.strftime("%Y-%m"), "excluir": "0"},
        ):
            response = self.client.get(url, params)
            self.assertEqual(response.status_code, 400, params)
            self.assertIn("error", response.json())

    def test_devuelve_todo_el_mes_restando_turnos_y_bloqueos(self):
        martes = self.fecha + timedelta(days=1)
        miercoles = self.fecha + timedelta(days=2)
        self._turno(self.fecha, time(9))
        self._bloqueo(_dt(martes, time(10)), _dt(martes, time(11)))
        self._bloqueo(_dt(miercoles), _dt(miercoles + timedelta(days=1)), todo_el_dia=True)
        self.client.force_login(self.psicologo)

        response = self._get(self.fecha)
        datos = response.json()
        self.assertEqual(datos["mes"], self.fecha.strftime("%Y-%m"))
        self.assertEqual(datos["hoy"], timezone.localdate().isoformat())
        primero = self.fecha.replace(day=1)
        self.assertIn(primero.isoformat(), datos["dias"])
        self.assertEqual(
            len(datos["dias"]),
            ((primero + timedelta(days=32)).replace(day=1) - primero).days,
        )
        self.assertEqual(datos["dias"][self.fecha.isoformat()], ["10:00"])
        self.assertEqual(self._dias(martes)[martes.isoformat()], ["09:00"])
        self.assertEqual(self._dias(miercoles)[miercoles.isoformat()], [])
        # Sábado: sin horario de atención.
        sabado = self.fecha + timedelta(days=5)
        self.assertEqual(self._dias(sabado)[sabado.isoformat()], [])
        # Días pasados del mes actual nunca ofrecen horarios.
        hoy = timezone.localdate()
        if hoy.day > 1:
            ayer = hoy - timedelta(days=1)
            self.assertEqual(self._dias(hoy)[ayer.isoformat()], [])

    def test_en_edicion_el_propio_turno_no_cuenta_como_ocupado(self):
        turno = self._turno(self.fecha, time(9))
        self.client.force_login(self.psicologo)
        self.assertEqual(self._dias(self.fecha)[self.fecha.isoformat()], ["10:00"])
        self.assertEqual(
            self._dias(self.fecha, excluir=turno.pk)[self.fecha.isoformat()],
            ["09:00", "10:00"],
        )

    def test_cantidad_constante_de_queries(self):
        self.client.force_login(self.psicologo)
        self.psicologo.duracion_turno_minutos = 15
        self.psicologo.save(update_fields=["duracion_turno_minutos"])
        self._get(self.fecha)  # calienta sesión
        # sesión + usuario + perfil psicólogo + horarios + turnos + bloqueos
        with self.assertNumQueries(6):
            self._get(self.fecha)
        turno = None
        for dia in range(5):
            turno = self._turno(self.fecha + timedelta(days=dia), time(9), duracion=15)
            self._bloqueo(
                _dt(self.fecha + timedelta(days=dia), time(10)),
                _dt(self.fecha + timedelta(days=dia), time(10, 30)),
            )
        with self.assertNumQueries(6):
            self._get(self.fecha)
        with self.assertNumQueries(7):  # + verificar que el turno excluido es propio
            self._get(self.fecha, excluir=turno.pk)

    def test_crear_turno_renderiza_selector_con_precarga(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(
            reverse("turnos:crear_turno"),
            {"fecha": self.fecha.isoformat(), "hora": "10:00"},
        )
        self.assertContains(response, "data-selector-turno")
        self.assertContains(
            response, f'data-url="{reverse("turnos:disponibilidad_turnos")}"'
        )
        self.assertContains(response, f'data-hoy="{timezone.localdate().isoformat()}"')
        self.assertNotContains(response, "data-excluir")
        # Inputs reales (sin JS siguen funcionando) con la precarga.
        self.assertContains(
            response,
            f'<input type="date" name="fecha" value="{self.fecha.isoformat()}" '
            'required id="id_fecha">',
            html=True,
        )
        self.assertContains(
            response,
            '<input type="time" name="hora" value="10:00" required id="id_hora">',
            html=True,
        )

        agenda = self.client.get(reverse("turnos:agenda"))
        self.assertContains(agenda, "data-selector-turno")
        self.assertContains(agenda, "data-modo-paciente")

    def test_editar_turno_renderiza_selector_excluyendo_el_turno(self):
        turno = self._turno(self.fecha, time(10, 15))
        self.client.force_login(self.psicologo)
        response = self.client.get(reverse("turnos:editar_turno", args=[turno.pk]))
        self.assertContains(response, f'data-excluir="{turno.pk}"')
        self.assertContains(response, f'value="{self.fecha.isoformat()}"')
        self.assertContains(response, 'value="10:15"')


# ---------------------------------------------------------------------------
# Tanda A: contraseña por mail en el alta staff, perfil del psicólogo,
# completar perfil de cuentas sin perfil y arreglos menores.
# ---------------------------------------------------------------------------

from .services import completar_perfil_psicologo, PerfilEnConflicto  # noqa: E402

SITE_URL_TEST = "https://psiquito.example"
CLAVE_NUEVA = "Nube-clara_731!Puerta"
LINK_RE = re.compile(r"https?://\S+")


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL=SITE_URL_TEST,
    ALLOWED_HOSTS=["testserver", "evil.example.com"],
)
class AltaStaffSinContrasenaTests(_BloqueosMixin, TestCase):
    def _nuevo(self, **extra):
        return {
            "fecha": self.fecha.isoformat(),
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
            "modo_paciente": "nuevo",
            "email": "Nora.Nueva@example.com",
            "nombre": "Nora",
            "apellido": "Nueva",
            "telefono": "1177778888",
            **extra,
        }

    def _alta(self, **extra):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:crear_turno"),
                self._nuevo(**extra),
                HTTP_HOST="evil.example.com",
            )
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        return Paciente.objects.get(email="nora.nueva@example.com")

    def test_el_alta_no_ofrece_campo_contrasena(self):
        self.client.force_login(self.psicologo)
        for url in (reverse("turnos:agenda"), reverse("turnos:crear_turno")):
            response = self.client.get(url)
            self.assertNotContains(response, 'name="password"')
            self.assertContains(response, "para que cree su contraseña")
        self.assertNotIn(
            "password", TurnoForm(psicologo=self.psicologo).fields
        )

    def test_crea_cuenta_sin_contrasena_y_manda_link_que_permite_definirla(self):
        # A posted password is ignored: the field does not exist for staff.
        paciente = self._alta(password=CLAVE_NUEVA)

        self.assertFalse(paciente.has_usable_password())
        self.assertTrue(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        self.assertEqual(len(mail.outbox), 1)
        mensaje = mail.outbox[0]
        self.assertEqual(mensaje.to, ["nora.nueva@example.com"])
        self.assertNotIn("\n", mensaje.subject)
        self.assertIn(str(self.psicologo), mensaje.subject)
        self.assertIn(f"{self.fecha:%d/%m}", mensaje.subject)
        self.assertIn("09:00", mensaje.subject)
        self.assertIn(f"{self.psicologo} te agendó un turno el", mensaje.body)
        self.assertIn("creá tu contraseña", mensaje.body)
        links = LINK_RE.findall(mensaje.body)
        self.assertTrue(links)
        for link in links:
            self.assertTrue(link.startswith(SITE_URL_TEST + "/"), link)
        self.assertNotIn("evil.example.com", mensaje.body)
        link = next(l for l in links if "/confirmar/" in l)

        # The patient cannot log in yet: generic message.
        self.client.logout()
        login = self.client.post(
            reverse("usuarios:login"),
            {"email": "nora.nueva@example.com", "password": CLAVE_NUEVA},
        )
        self.assertEqual(login.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

        confirmar = self.client.get(urlsplit(link).path, follow=True)
        self.assertTrue(confirmar.context["validlink"])
        respuesta = self.client.post(
            confirmar.request["PATH_INFO"],
            {"new_password1": CLAVE_NUEVA, "new_password2": CLAVE_NUEVA, "acepta_legal": "on"},
        )
        self.assertRedirects(respuesta, reverse("usuarios:password_reset_complete"))
        self.assertTrue(
            self.client.login(email="NORA.nueva@example.com", password=CLAVE_NUEVA)
        )
        self.assertTemplateUsed(
            self.client.get(reverse("turnos:agenda")), "turnos/mis_turnos_paciente.html"
        )
        # One-use link: it stops working once the password is defined.
        self.client.logout()
        otra_vez = self.client.get(urlsplit(link).path, follow=True)
        self.assertFalse(otra_vez.context["validlink"])

    def test_fallo_smtp_no_rompe_el_alta(self):
        with mock.patch.object(
            EmailMultiAlternatives, "send", side_effect=SMTPException("caído")
        ), self.assertLogs("turnos.notificaciones", level="ERROR"):
            paciente = self._alta()
        self.assertTrue(Turno.objects.filter(paciente=paciente).exists())
        self.assertFalse(paciente.has_usable_password())

    def test_paciente_existente_no_recibe_mail_de_bienvenida(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("turnos:crear_turno"),
                {
                    **self._nuevo(),
                    "modo_paciente": "existente",
                    "paciente": self.paciente.pk,
                },
            )
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        self.assertEqual(mail.outbox, [])
        self.paciente.refresh_from_db()
        self.assertTrue(self.paciente.check_password("ClaveSegura123!"))

    def test_servicio_staff_ignora_password_hash(self):
        datos = {
            "email": "servicio@example.com",
            "nombre": "Ser",
            "apellido": "Vicio",
            "telefono": "1100000000",
            "password_hash": "pbkdf2_sha256$x",
            "fecha": self.fecha,
            "hora": time(9),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
        }
        turno = guardar_turno_con_paciente(self.psicologo, datos, datos)
        self.assertFalse(turno.paciente.has_usable_password())


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL=SITE_URL_TEST,
    ALLOWED_HOSTS=["testserver", "evil.example.com"],
)
class RecuperarContrasenaTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.sin_clave = Paciente.objects.create_user(
            username="sin_clave", email="sin.clave@example.com",
            first_name="Sin", last_name="Clave", telefono="1",
        )
        self.sin_clave.set_unusable_password()
        self.sin_clave.save()

    def _pedir(self, email):
        return self.client.post(
            reverse("usuarios:password_reset"),
            {"email": email},
            HTTP_HOST="evil.example.com",
        )

    def test_paciente_sin_contrasena_puede_pedir_link_y_definirla(self):
        response = self._pedir("SIN.CLAVE@example.com")
        self.assertRedirects(
            response,
            reverse("usuarios:password_reset_done"),
            fetch_redirect_response=False,
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["sin.clave@example.com"])
        link = LINK_RE.search(mail.outbox[0].body).group()
        self.assertTrue(link.startswith(SITE_URL_TEST + "/"), link)
        self.assertNotIn("evil.example.com", mail.outbox[0].body)

        confirmar = self.client.get(urlsplit(link).path, follow=True)
        self.client.post(
            confirmar.request["PATH_INFO"],
            {"new_password1": CLAVE_NUEVA, "new_password2": CLAVE_NUEVA, "acepta_legal": "on"},
        )
        self.assertTrue(
            self.client.login(email="sin.clave@example.com", password=CLAVE_NUEVA)
        )

    def test_cuenta_con_contrasena_usa_site_url_aunque_el_host_sea_otro(self):
        self._pedir(self.paciente.email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"{SITE_URL_TEST}/recuperar-contrasena/confirmar/", mail.outbox[0].body)
        self.assertNotIn("evil.example.com", mail.outbox[0].body)

    def test_cuenta_inactiva_o_inexistente_no_recibe_mail(self):
        self.sin_clave.is_active = False
        self.sin_clave.save()
        for email in ("sin.clave@example.com", "nadie@example.com"):
            response = self._pedir(email)
            self.assertRedirects(
                response,
                reverse("usuarios:password_reset_done"),
                fetch_redirect_response=False,
            )
        self.assertEqual(mail.outbox, [])


class CambiarContrasenaTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()

    def test_requiere_login(self):
        response = self.client.get(reverse("usuarios:password_change"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response["Location"])

    def test_cambia_la_contrasena_pidiendo_la_actual(self):
        self.client.force_login(self.psicologo)
        url = reverse("usuarios:password_change")
        self.assertContains(self.client.get(url), "Contraseña actual")

        mala = self.client.post(
            url,
            {
                "old_password": "incorrecta",
                "new_password1": CLAVE_NUEVA,
                "new_password2": CLAVE_NUEVA,
                "acepta_legal": "on",
            },
        )
        self.assertEqual(mala.status_code, 200)
        self.assertTrue(mala.context["form"].has_error("old_password"))

        response = self.client.post(
            url,
            {
                "old_password": "ClaveSegura123!",
                "new_password1": CLAVE_NUEVA,
                "new_password2": CLAVE_NUEVA,
                "acepta_legal": "on",
            },
        )
        self.assertRedirects(response, reverse("usuarios:password_change_done"))
        # The session stays valid after the change.
        self.assertContains(
            self.client.get(reverse("usuarios:password_change_done")),
            "Tu contraseña cambió",
        )
        self.psicologo.refresh_from_db()
        self.assertTrue(self.psicologo.check_password(CLAVE_NUEVA))


class PerfilPsicologoTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.url = reverse("turnos:perfil")

    def _datos(self, **extra):
        return {
            "accion": "datos",
            "nombre": "Ana María",
            "apellido": "Horarios",
            "telefono": "1199998888",
            "matricula": "MN-5001",
            "dni": "51000001",
            "genero": "femenino",
            **extra,
        }

    def test_permisos(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response["Location"])

        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self._datos()).status_code, 403)
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.first_name, "Ana")

    def test_muestra_datos_email_de_solo_lectura_y_pestania(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertContains(response, "Mi perfil")
        self.assertContains(response, 'value="dra_horarios@example.com" readonly')
        self.assertNotIn("email", response.context["form"].fields)
        self.assertContains(response, reverse("usuarios:password_change"))
        self.assertContains(response, 'value="MN-5001"')
        self.assertNotContains(response, "Completá tu matrícula")
        # The tab is in every psychologist section.
        self.assertContains(self.client.get(reverse("turnos:horarios")), self.url)

    def test_edita_sus_datos_sin_tocar_email_ni_slug(self):
        self.client.force_login(self.psicologo)
        slug = self.psicologo.slug
        response = self.client.post(
            self.url,
            self._datos(
                nombre="Beatriz", apellido="Nueva", email="otro@example.com",
                matricula=" MP-777 ", dni="", genero="",
            ),
        )
        self.assertRedirects(response, self.url)
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.first_name, "Beatriz")
        self.assertEqual(self.psicologo.last_name, "Nueva")
        self.assertEqual(self.psicologo.telefono, "1199998888")
        self.assertEqual(self.psicologo.matricula, "MP-777")
        self.assertIsNone(self.psicologo.dni)
        self.assertEqual(self.psicologo.genero, "")
        self.assertEqual(self.psicologo.email, "dra_horarios@example.com")
        self.assertEqual(self.psicologo.slug, slug)
        self.assertTrue(self.psicologo.check_password("ClaveSegura123!"))

    def test_matricula_y_dni_unicos(self):
        self.client.force_login(self.psicologo)
        for campo, valor in (
            ("matricula", self.otro_psicologo.matricula),
            ("dni", self.paciente.dni),
            ("dni", self.otro_psicologo.dni),
        ):
            response = self.client.post(self.url, self._datos(**{campo: valor}))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].has_error(campo), campo)
        for campo in ("matricula", "nombre", "apellido", "telefono"):
            response = self.client.post(self.url, self._datos(**{campo: "  "}))
            self.assertTrue(response.context["form"].has_error(campo), campo)
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.matricula, "MN-5001")
        self.assertEqual(self.psicologo.dni, "51000001")

    def test_servicio_traduce_conflicto_concurrente_de_matricula(self):
        # Taken after the form validated it: the IntegrityError is mapped.
        from .services import actualizar_perfil_psicologo

        with self.assertRaises(PerfilEnConflicto) as ctx:
            actualizar_perfil_psicologo(
                self.psicologo,
                {**self._datos(), "matricula": self.otro_psicologo.matricula},
            )
        self.assertEqual(ctx.exception.campo, "matricula")

    def test_matricula_provisoria_muestra_aviso(self):
        self.psicologo.matricula = "PROVISORIA-12"
        self.psicologo.save(update_fields=["matricula"])
        self.client.force_login(self.psicologo)
        self.assertContains(self.client.get(self.url), "Completá tu matrícula")
        self.assertContains(self.client.get(reverse("turnos:agenda")), "Completá tu matrícula")

    def test_sugerir_link_no_guarda_y_guardar_link_desde_el_perfil(self):
        self.psicologo.slug = "link-viejo"
        self.psicologo.save(update_fields=["slug"])
        Psicologo.objects.filter(pk=self.otro_psicologo.pk).update(slug="ana-horarios")
        self.client.force_login(self.psicologo)

        response = self.client.get(self.url, {"sugerir_link": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["slug_form"]["slug"].value(), "ana-horarios-2")
        self.assertContains(response, "Todavía no se guardó")
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.slug, "link-viejo")

        response = self.client.post(self.url, {"accion": "link", "slug": "ana-horarios-2"})
        self.assertRedirects(response, self.url)
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.slug, "ana-horarios-2")

        tomado = self.client.post(self.url, {"accion": "link", "slug": "ana-horarios"})
        self.assertEqual(tomado.status_code, 200)
        self.assertTrue(tomado.context["slug_form"].has_error("slug"))

    def test_horarios_sigue_permitiendo_cambiar_el_link_y_enlaza_al_perfil(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(reverse("turnos:horarios"))
        self.assertContains(response, reverse("turnos:actualizar_link_agenda"))
        self.assertContains(response, self.url)


class CompletarPerfilTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.huerfana = Persona.objects.create_user(
            username="huerfana", email="huerfana@example.com",
            password="ClaveSegura123!", telefono="",
        )
        self.url = reverse("turnos:completar_perfil")

    def _datos(self, **extra):
        return {
            "nombre": "Inés",
            "apellido": "Huérfana",
            "telefono": "1144443333",
            "matricula": "MN-9999",
            **extra,
        }

    def test_cuenta_sin_perfil_va_a_completar_y_crea_el_psicologo(self):
        self.client.force_login(self.huerfana)
        self.assertRedirects(self.client.get(reverse("turnos:agenda")), self.url)
        self.assertRedirects(self.client.get(reverse("turnos:perfil")), self.url)
        pagina = self.client.get(self.url)
        self.assertContains(pagina, "Completá tu perfil")
        self.assertContains(pagina, "huerfana@example.com")

        response = self.client.post(self.url, self._datos(email="otro@example.com"))
        self.assertRedirects(response, reverse("turnos:agenda"))
        psicologo = Psicologo.objects.get(pk=self.huerfana.pk)
        self.assertEqual(psicologo.matricula, "MN-9999")
        self.assertEqual(psicologo.slug, "ines-huerfana")
        self.assertEqual(psicologo.first_name, "Inés")
        self.assertEqual(psicologo.telefono, "1144443333")
        self.assertEqual(psicologo.email, "huerfana@example.com")
        self.assertEqual(psicologo.username, "huerfana")
        self.assertTrue(psicologo.check_password("ClaveSegura123!"))
        self.assertEqual(Persona.objects.filter(email="huerfana@example.com").count(), 1)
        # Logged in session keeps working, now as a psychologist.
        self.assertTemplateUsed(self.client.get(reverse("turnos:agenda")), "turnos/agenda.html")
        self.assertEqual(self.client.get(reverse("turnos:perfil")).status_code, 200)
        # Already completed: back to the profile.
        self.assertRedirects(self.client.get(self.url), reverse("turnos:perfil"))

    def test_matricula_obligatoria_y_unica(self):
        self.client.force_login(self.huerfana)
        for matricula in ("", self.psicologo.matricula):
            response = self.client.post(self.url, self._datos(matricula=matricula))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].has_error("matricula"))
        self.assertFalse(Psicologo.objects.filter(pk=self.huerfana.pk).exists())

    def test_paciente_y_psicologo_no_pueden_completar(self):
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, self._datos()).status_code, 403)
        self.assertFalse(Psicologo.objects.filter(pk=self.paciente.pk).exists())

        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, self._datos())
        self.assertRedirects(response, reverse("turnos:perfil"))
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.matricula, "MN-5001")

    def test_servicio_rechaza_cuenta_con_perfil(self):
        for persona in (self.paciente, self.psicologo):
            with self.assertRaises(PerfilEnConflicto):
                completar_perfil_psicologo(
                    Persona.objects.get(pk=persona.pk), self._datos(matricula="X-1")
                )
        self.assertFalse(Psicologo.objects.filter(matricula="X-1").exists())

    def test_requiere_login(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("usuarios:login"), response["Location"])


class ArreglosMenoresTandaATests(_BloqueosMixin, TestCase):
    def test_mensaje_unico_para_cualquier_mail_con_cuenta_fuera_de_cartera(self):
        huerfana = Persona.objects.create_user(
            username="huerf", email="huerf@example.com", password="x", telefono="1"
        )
        self.client.force_login(self.psicologo)
        for email in (self.paciente_ajeno.email, self.otro_psicologo.email, huerfana.email):
            form = TurnoForm(
                data={
                    "fecha": self.fecha.isoformat(), "hora": "09:00",
                    "modalidad": Turno.MODALIDAD_PRESENCIAL,
                    "estado": Turno.ESTADO_PENDIENTE, "precio": "1",
                    "modo_paciente": "nuevo", "email": email.upper(),
                    "nombre": "X", "apellido": "Y", "telefono": "1",
                },
                psicologo=self.psicologo,
            )
            self.assertFalse(form.is_valid())
            self.assertEqual(form.errors["email"], [MENSAJE_EMAIL_YA_REGISTRADO])

    def test_editar_turno_no_vuelve_a_agregar_al_paciente_a_la_cartera(self):
        turno = self._turno(self.fecha, time(9))
        self.psicologo.pacientes.remove(self.paciente)
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:editar_turno", args=[turno.pk]),
            {
                "fecha": self.fecha.isoformat(),
                "hora": "10:00",
                "modalidad": Turno.MODALIDAD_VIRTUAL,
                "estado": Turno.ESTADO_CONFIRMADO,
                "precio": "1.00",
            },
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        turno.refresh_from_db()
        self.assertEqual(turno.hora, time(10))
        self.assertEqual(turno.paciente, self.paciente)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
        # Changing its status also works without re-adding the patient.
        self.client.post(
            reverse("turnos:cambiar_estado_turno", args=[turno.pk]),
            {"estado": Turno.ESTADO_REALIZADO},
        )
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_REALIZADO)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente.pk).exists())
        # Assigning a patient outside the roster is still rejected.
        turno.paciente = self.paciente_ajeno
        with self.assertRaises(ValidationError):
            turno.save()

    def test_selector_acepta_el_mes_viejo_del_turno_editado(self):
        hoy = timezone.localdate()
        viejo = date(hoy.year - 3, hoy.month, 1)
        turno = self._turno(viejo, time(9))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:disponibilidad_turnos")
        mes = viejo.strftime("%Y-%m")
        self.assertEqual(self.client.get(url, {"mes": mes}).status_code, 400)
        self.assertEqual(
            self.client.get(url, {"mes": mes, "excluir": turno.pk}).status_code, 200
        )
        # A month far from both the range and the appointment is still rejected.
        lejano = date(hoy.year - 6, 1, 1).strftime("%Y-%m")
        self.assertEqual(
            self.client.get(url, {"mes": lejano, "excluir": turno.pk}).status_code, 400
        )
        editar = self.client.get(reverse("turnos:editar_turno", args=[turno.pk]))
        self.assertContains(editar, f'data-mes-min="{mes}"')
        alta = self.client.get(reverse("turnos:crear_turno"))
        from .services import meses_permitidos_selector

        minimo, maximo = meses_permitidos_selector()
        self.assertContains(alta, f'data-mes-min="{minimo:%Y-%m}"')
        self.assertContains(alta, f'data-mes-max="{maximo:%Y-%m}"')

    def test_bloqueo_con_fechas_extremas_da_error_y_no_500(self):
        self.client.force_login(self.psicologo)
        for campos in (
            {"modo": "dias", "fecha_desde": "0001-01-01"},
            {"modo": "dias", "fecha_desde": "9999-12-31"},
            {"modo": "dias", "fecha_desde": "2030-01-01", "fecha_hasta": "9999-12-31"},
            {"modo": "horas", "fecha": "9999-12-31", "hora_desde": "22:00", "hora_hasta": "02:00"},
        ):
            response = self.client.post(reverse("turnos:bloqueos"), campos)
            self.assertEqual(response.status_code, 200, campos)
            self.assertFalse(response.context["form"].is_valid())
        self.assertFalse(Bloqueo.objects.exists())

    def test_bloqueo_no_acepta_segundos(self):
        self.client.force_login(self.psicologo)
        response = self._post_horas(self.fecha, "09:00:30", "10:00")
        self.assertTrue(response.context["form"].has_error("hora_desde"))
        self.assertFalse(Bloqueo.objects.exists())

    def test_bloqueo_borrado_durante_la_edicion_da_404(self):
        bloqueo = self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_bloqueo", args=[bloqueo.pk])
        with mock.patch(
            "turnos.views.guardar_bloqueo", side_effect=Bloqueo.DoesNotExist
        ):
            response = self._post_horas(self.fecha, "09:00", "10:30", url=url)
        self.assertEqual(response.status_code, 404)
        # Service: the locked lookup raises DoesNotExist for a deleted block.
        Bloqueo.objects.filter(pk=bloqueo.pk).delete()
        with self.assertRaises(Bloqueo.DoesNotExist):
            guardar_bloqueo(
                self.psicologo, _dt(self.fecha, time(9)), _dt(self.fecha, time(11)),
                instancia=bloqueo,
            )

    def test_editar_bloqueo_solo_confirma_turnos_nuevos(self):
        bloqueo = self._bloqueo(_dt(self.fecha, time(9)), _dt(self.fecha, time(10)))
        ya_afectado = self._turno(self.fecha, time(9))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:editar_bloqueo", args=[bloqueo.pk])

        # Same range (only the reason changes): no confirmation needed.
        response = self._post_horas(self.fecha, "09:00", "10:00", url=url, motivo="Médico")
        self.assertRedirects(response, reverse("turnos:bloqueos"))
        bloqueo.refresh_from_db()
        self.assertEqual(bloqueo.motivo, "Médico")

        # Extending it: only the newly overlapped appointment is listed.
        nuevo = self._turno(self.fecha, time(10))
        response = self._post_horas(self.fecha, "09:00", "11:00", url=url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].turnos_afectados, [nuevo])
        self.assertNotIn(ya_afectado, response.context["form"].turnos_afectados)
        response = self._post_horas(
            self.fecha, "09:00", "11:00", url=url,
            confirmar_turnos_afectados="on", turnos_confirmados=str(nuevo.pk),
        )
        self.assertRedirects(response, reverse("turnos:bloqueos"))
        bloqueo.refresh_from_db()
        self.assertEqual(bloqueo.fin, _dt(self.fecha, time(11)))


# ---------------------------------------------------------------------------
# Reserva pública solo con email (Tanda B)
# ---------------------------------------------------------------------------

from django.contrib.auth.tokens import default_token_generator  # noqa: E402
from django.contrib.messages import get_messages  # noqa: E402
from django.utils.http import urlsafe_base64_decode  # noqa: E402

from .models import Bloqueo, EnvioVerificacionReserva  # noqa: E402
from . import services as servicios  # noqa: E402

RE_LINK_VERIFICAR = re.compile(r"https?://[^\s/]+(/reserva/(\d+)/verificar/[^\s/]+/)")
RE_LINK_CONTRASENA = re.compile(r"https?://[^\s/]+/\S*/confirmar/([^\s/]+)/([^\s/]+)/")


@override_settings(SITE_URL="https://psiquito.example")
class ReservaSoloConEmailTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()
        self.psicologo.precio_turno = Decimal("18000.00")
        self.psicologo.save(update_fields=["precio_turno"])

    # -- helpers -----------------------------------------------------------

    def _reservar_con(self, email, hora="09:00", fecha=None, cliente=None, **datos):
        cliente = cliente or self.client
        respuesta = cliente.post(
            self._url("agenda_publica"),
            {
                "fecha": (fecha or self.fecha).isoformat(),
                "hora": hora,
                "modalidad": Turno.MODALIDAD_VIRTUAL,
            },
        )
        self.assertRedirects(respuesta, self._url("reserva_datos"))
        respuesta = cliente.post(
            self._url("reserva_datos"),
            {
                "email": email,
                "nombre": datos.get("nombre", "Tipeado"),
                "apellido": datos.get("apellido", "Porotro"),
                "telefono": datos.get("telefono", "1199999999"),
            },
        )
        self.assertRedirects(respuesta, self._url("reserva_confirmar"))
        with self.captureOnCommitCallbacks(execute=True):
            return cliente.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})

    def _link_verificacion(self, mensaje=None):
        mensaje = mensaje or mail.outbox[-1]
        coincidencia = RE_LINK_VERIFICAR.search(mensaje.body)
        self.assertIsNotNone(coincidencia, mensaje.body)
        return coincidencia.group(1)

    def _retener_para_ajeno(self, hora="09:00", **kwargs):
        respuesta = self._reservar_con(self.paciente_ajeno.email, hora=hora, **kwargs)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        return Turno.objects.get(
            psicologo=self.psicologo, estado=Turno.ESTADO_POR_VERIFICAR, hora=time.fromisoformat(hora)
        )

    def _en(self, delta):
        """Move "now" ``delta`` into the future (also for auto_now_add)."""
        return mock.patch("django.utils.timezone.now", return_value=self._ahora + delta)

    @property
    def _ahora(self):
        if not hasattr(self, "_ahora_fijo"):
            self._ahora_fijo = timezone.now()
        return self._ahora_fijo

    # -- email nuevo -------------------------------------------------------

    def test_email_nuevo_retiene_sin_crear_cuenta_y_al_confirmar_crea_cuenta_y_turno(self):
        respuesta = self._reservar_con(
            "Nueva.Persona@Example.com", nombre="Nadia", apellido="Nueva", telefono=""
        )

        # Nothing is booked yet and no account exists: only a hold.
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertContains(respuesta, "n***@example.com")
        self.assertFalse(Persona.objects.filter(email="nueva.persona@example.com").exists())
        retencion = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertIsNone(retencion.paciente_id)
        self.assertEqual(retencion.reserva_email, "nueva.persona@example.com")
        self.assertEqual((retencion.reserva_nombre, retencion.reserva_apellido), ("Nadia", "Nueva"))
        self.assertEqual(retencion.reserva_ip, "127.0.0.1")
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])

        self.assertEqual(len(mail.outbox), 1)
        verificacion = mail.outbox[0]
        self.assertEqual(verificacion.to, ["nueva.persona@example.com"])
        self.assertTrue(verificacion.subject.startswith("Confirmá tu reserva"))
        # Neutral greeting: the typed name is not echoed to the address owner.
        self.assertIn("Hola,", verificacion.body)
        self.assertNotIn("Nadia", verificacion.body)
        link = self._link_verificacion()
        mail.outbox.clear()

        # GET does not create anything.
        self.assertContains(self.client.get(link), "Confirmar reserva")
        self.assertFalse(Persona.objects.filter(email="nueva.persona@example.com").exists())

        with self.captureOnCommitCallbacks(execute=True):
            confirmada = self.client.post(link)
        self.assertContains(confirmada, "Tu turno quedó reservado")
        self.assertContains(confirmada, "crear tu contraseña")
        paciente = Paciente.objects.get(email="nueva.persona@example.com")
        self.assertFalse(paciente.has_usable_password())
        self.assertEqual((paciente.first_name, paciente.last_name), ("Nadia", "Nueva"))
        turno = Turno.objects.get(paciente=paciente)
        self.assertEqual(turno.pk, retencion.pk)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertTrue(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        # The typed data and the IP are not kept once confirmed.
        self.assertEqual(
            (turno.reserva_email, turno.reserva_nombre, turno.reserva_apellido, turno.reserva_ip),
            ("", "", "", None),
        )

        self.assertEqual(len(mail.outbox), 2)
        al_profesional = next(m for m in mail.outbox if m.to == [self.psicologo.email])
        self.assertIn("Nadia Nueva", al_profesional.subject)
        al_paciente = next(m for m in mail.outbox if m.to == [paciente.email])
        self.assertNotIn("\n", al_paciente.subject)
        for dato in ("Ana Horarios", "09:00", "Virtual", "$ 18.000", "confirmes", "Mis turnos"):
            self.assertIn(dato, al_paciente.body)

        enlace = RE_LINK_CONTRASENA.search(al_paciente.body)
        self.assertIsNotNone(enlace, al_paciente.body)
        self.assertTrue(enlace.group(0).startswith("https://psiquito.example/"))
        uid = urlsafe_base64_decode(enlace.group(1)).decode()
        self.assertEqual(int(uid), paciente.pk)
        self.assertTrue(default_token_generator.check_token(paciente, enlace.group(2)))

        # Idempotent.
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertContains(self.client.post(link), "ya estaba confirmada")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(Paciente.objects.filter(email="nueva.persona@example.com").count(), 1)

    def test_email_nuevo_cuenta_de_paciente_creada_en_el_medio_se_usa_sin_tocarla(self):
        self._reservar_con("carrera@example.com", nombre="Tipeado", apellido="Porotro")
        link = self._link_verificacion()
        mail.outbox.clear()
        existente = Paciente.objects.create_user(
            username="carrera", email="carrera@example.com", password="ClaveSegura123!",
            first_name="Real", last_name="Duenia", telefono="1",
        )

        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, "Tu turno quedó reservado")
        self.assertNotContains(respuesta, "crear tu contraseña")
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.paciente_id, existente.pk)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        existente.refresh_from_db()
        self.assertEqual((existente.first_name, existente.last_name), ("Real", "Duenia"))
        self.assertTrue(existente.check_password("ClaveSegura123!"))
        self.assertEqual(Persona.objects.filter(email="carrera@example.com").count(), 1)
        al_paciente = next(m for m in mail.outbox if m.to == ["carrera@example.com"])
        self.assertIsNone(RE_LINK_CONTRASENA.search(al_paciente.body))

    def test_email_nuevo_cuenta_no_paciente_creada_en_el_medio_da_mensaje_generico(self):
        self._reservar_con("carrera@example.com")
        link = self._link_verificacion()
        mail.outbox.clear()
        Psicologo.objects.create_user(
            username="carrera", email="carrera@example.com", password="x",
            matricula="MN-CARRERA",
        )

        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, servicios.MENSAJE_EMAIL_NO_UTILIZABLE)
        self.assertContains(respuesta, "Elegir otro horario")
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(Paciente.objects.filter(email="carrera@example.com").exists())
        self.assertEqual(mail.outbox, [])

    def test_email_nuevo_alta_concurrente_durante_el_insert_se_resuelve_de_nuevo(self):
        self._reservar_con("carrera@example.com")
        link = self._link_verificacion()
        existente = Paciente.objects.create_user(
            username="carrera", email="carrera@example.com", password="x",
            first_name="Real",
        )
        # The account appears between the lookup and the insert.
        real = servicios.clasificar_email_reserva
        respuestas = iter([(servicios.RETENCION_EMAIL_NUEVO, None)])
        with mock.patch(
            "turnos.services.clasificar_email_reserva",
            side_effect=lambda email: next(respuestas, None) or real(email),
        ), self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, "Tu turno quedó reservado")
        self.assertEqual(Turno.objects.get(psicologo=self.psicologo).paciente_id, existente.pk)
        self.assertEqual(Persona.objects.filter(email="carrera@example.com").count(), 1)

    # -- email de paciente existente ---------------------------------------

    def test_email_existente_retiene_el_horario_y_manda_solo_la_verificacion(self):
        respuesta = self._reservar_con(
            "  AJENO@example.com ", nombre="Otro", apellido="Nombre", telefono="1100000000"
        )

        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertContains(respuesta, "Te enviamos un mail a")
        self.assertContains(respuesta, "a***@example.com")
        self.assertContains(respuesta, "Tenés 30 minutos")
        self.assertNotContains(respuesta, "ajeno@example.com")
        self.assertNotContains(respuesta, "Pedro")

        retencion = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertEqual(retencion.paciente_id, self.paciente_ajeno.pk)
        restante = retencion.retenido_hasta - timezone.now()
        self.assertTrue(timedelta(minutes=29) < restante <= timedelta(minutes=30))
        self.assertNotIn(RESERVA_KEY, self.client.session)

        # Only the verification email; the professional hears nothing yet.
        self.assertEqual(len(mail.outbox), 1)
        verificacion = mail.outbox[0]
        self.assertEqual(verificacion.to, ["ajeno@example.com"])
        self.assertTrue(verificacion.subject.startswith("Confirmá tu reserva"))
        self.assertNotIn("\n", verificacion.subject)
        self.assertIn("30 minutos", verificacion.body)
        self.assertIn("09:00", verificacion.body)
        self.assertTrue(self._link_verificacion().startswith(f"/reserva/{retencion.pk}/verificar/"))
        self.assertIn("https://psiquito.example/reserva/", verificacion.body)

        # The typed data never modifies the account, nor joins the roster yet.
        self.paciente_ajeno.refresh_from_db()
        self.assertEqual(
            (self.paciente_ajeno.first_name, self.paciente_ajeno.last_name, self.paciente_ajeno.telefono),
            ("Pedro", "Ajeno", "1133445577"),
        )
        self.assertTrue(self.paciente_ajeno.check_password("ClaveSegura123!"))
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())

    def test_get_del_link_no_cambia_nada_y_el_post_confirma(self):
        retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        mail.outbox.clear()

        pagina = self.client.get(link)
        self.assertEqual(pagina.status_code, 200)
        self.assertContains(pagina, "Confirmar reserva")
        self.assertContains(pagina, 'method="post"')
        retencion.refresh_from_db()
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())
        self.assertEqual(mail.outbox, [])

        with self.captureOnCommitCallbacks(execute=True):
            confirmada = self.client.post(link)
        self.assertContains(confirmada, "Tu turno quedó reservado")
        retencion.refresh_from_db()
        self.assertEqual(retencion.estado, Turno.ESTADO_PENDIENTE)
        self.assertTrue(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())
        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox),
            sorted([self.psicologo.email, "ajeno@example.com"]),
        )
        self.paciente_ajeno.refresh_from_db()
        self.assertEqual(self.paciente_ajeno.first_name, "Pedro")

        # Idempotent: a second POST changes nothing and sends nothing.
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            otra_vez = self.client.post(link)
        self.assertContains(otra_vez, "ya estaba confirmada")
        self.assertEqual(mail.outbox, [])

        # Now it is a regular appointment: in the professional's list.
        self.client.force_login(self.psicologo)
        lista = self.client.get(reverse("turnos:agenda"))
        self.assertIn(retencion, list(lista.context["turnos"]))

    def test_link_manipulado_o_de_otro_turno_se_rechaza(self):
        retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        token = link.rstrip("/").rsplit("/", 1)[1]
        otro = reverse("turnos:verificar_reserva", args=[retencion.pk + 1, token])
        for url in (link[:-3] + "xx/", otro):
            respuesta = self.client.post(url)
            self.assertEqual(respuesta.status_code, 400)
        # A reminder token (other salt) is not a verification token.
        ajeno = reverse(
            "turnos:verificar_reserva",
            args=[retencion.pk, generar_token_accion(retencion, ACCION_CONFIRMAR)],
        )
        self.assertEqual(self.client.post(ajeno).status_code, 400)
        retencion.refresh_from_db()
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)

    def test_vence_a_los_30_minutos_libera_el_horario_y_otro_lo_reserva(self):
        with self._en(timedelta(0)):
            retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])

        with self._en(timedelta(minutes=29)):
            self.assertContains(self.client.get(link), "Confirmar reserva")
            self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])

        with self._en(timedelta(minutes=31)):
            # Free again without any job, and still not changed by a GET.
            self.assertEqual(
                horarios_disponibles(self.psicologo, self.fecha), [time(9), time(10)]
            )
            vencida = self.client.get(link)
            self.assertContains(vencida, "venció")
            self.assertContains(vencida, self._url("agenda_publica"))
            self.assertTrue(Turno.objects.filter(pk=retencion.pk).exists())

            # Someone else holds the same slot (the expired hold is cleaned).
            otro = self.client_class()
            respuesta = self._reservar_con("tercera@example.com", cliente=otro)
            self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
            self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())

            tarde = self.client.post(link)
            self.assertContains(tarde, "venció")
            self.assertContains(tarde, "Elegir otro horario")

        turno = Turno.objects.get(psicologo=self.psicologo, fecha=self.fecha, hora=time(9))
        self.assertEqual(turno.reserva_email, "tercera@example.com")
        self.assertEqual(turno.estado, Turno.ESTADO_POR_VERIFICAR)
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())

    def test_post_vencido_borra_la_retencion(self):
        with self._en(timedelta(0)):
            retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        with self._en(timedelta(minutes=31)):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, "venció")
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())

    def test_horario_tomado_mientras_tanto_muestra_mensaje(self):
        retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        # The professional blocks that time meanwhile.
        inicio, fin = servicios.intervalo_turno(self.fecha, time(8), 4 * 60)
        Bloqueo.objects.create(psicologo=self.psicologo, inicio=inicio, fin=fin)

        pagina = self.client.get(link)
        self.assertContains(pagina, "ya no está disponible")
        self.assertNotContains(pagina, 'method="post"')

        respuesta = self.client.post(link)
        self.assertContains(respuesta, "ya no está disponible")
        self.assertContains(respuesta, self._url("agenda_publica"))
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())

    def test_retencion_vigente_bloquea_el_horario_para_otros_y_para_el_staff(self):
        self._retener_para_ajeno()
        respuesta = self.client_class().post(
            self._url("agenda_publica"),
            {"fecha": self.fecha.isoformat(), "hora": "09:00", "modalidad": Turno.MODALIDAD_VIRTUAL},
        )
        self.assertTrue(respuesta.context["form"].has_error("hora"))
        self.assertTrue(servicios.hay_conflicto_horario(self.psicologo, self.fecha, time(9)))
        with self.assertRaises(TurnoNoDisponible):
            guardar_turno_con_paciente(
                self.psicologo,
                {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_PRESENCIAL},
                paciente=self.paciente,
            )

    # -- otras cuentas -----------------------------------------------------

    def test_email_de_psicologo_o_cuenta_inactiva_retiene_y_avisa_sin_link(self):
        Paciente.objects.filter(pk=self.paciente.pk).update(is_active=False)
        for hora, email in (("09:00", self.otro_psicologo.email), ("10:00", self.paciente.email.upper())):
            self.client.post(
                self._url("agenda_publica"),
                {"fecha": self.fecha.isoformat(), "hora": hora, "modalidad": Turno.MODALIDAD_VIRTUAL},
            )
            # The form never looks the email up.
            self.assertRedirects(
                self.client.post(
                    self._url("reserva_datos"),
                    {"email": email, "nombre": "X", "apellido": "Y", "telefono": ""},
                ),
                self._url("reserva_confirmar"),
            )
            mail.outbox.clear()
            with self.captureOnCommitCallbacks(execute=True):
                respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
            self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
            self.assertNotContains(respuesta, "psicólogo")
            self.assertNotContains(respuesta, "Luis")

            # A neutral notice to the owner, without any confirmation link.
            self.assertEqual(len(mail.outbox), 1)
            aviso = mail.outbox[0]
            self.assertEqual(aviso.to, [email.lower()])
            self.assertIn("usando este email", aviso.body)
            self.assertIn("no se reservó nada", aviso.body)
            self.assertIsNone(RE_LINK_VERIFICAR.search(aviso.body))
            retencion = Turno.objects.get(psicologo=self.psicologo, hora=time.fromisoformat(hora))
            self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)
            self.assertIsNone(retencion.paciente_id)
            self.assertEqual((retencion.reserva_nombre, retencion.reserva_apellido), ("", ""))

        # Accounts untouched; nothing joined the roster.
        self.otro_psicologo.refresh_from_db()
        self.assertEqual(self.otro_psicologo.first_name, "Luis")
        self.assertEqual(self.psicologo.pacientes.count(), 1)

        # Even a forged confirmation of such a hold never books it.
        retencion = Turno.objects.get(psicologo=self.psicologo, hora=time(9))
        resultado, turno = servicios.confirmar_retencion(
            retencion, servicios.fecha_hora_firmada(retencion)
        )
        self.assertEqual(resultado, servicios.VERIFICACION_EMAIL_NO_UTILIZABLE)
        self.assertIsNone(turno)
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())

    def _respuesta_normalizada(self, respuesta):
        html = respuesta.content.decode()
        return re.sub(r'name="csrfmiddlewaretoken" value="[^"]*"', "", html)

    def test_respuesta_indistinguible_entre_email_nuevo_paciente_y_no_paciente(self):
        Paciente.objects.create_user(username="n_pac", email="n.paciente@example.com", password="x")
        Psicologo.objects.create_user(
            username="n_psi", email="n.psicologo@example.com", password="x", matricula="MN-N1"
        )
        # Same relative slot in each branch: 09:00, the first block of three
        # equivalent weekdays (same 09-11 hours, nothing else booked).
        dias = [self.fecha + timedelta(days=n) for n in range(3)]
        respuestas, plantillas, mails, cookies, mensajes = [], [], [], [], []
        for email, fecha in zip(
            ("n.nuevo@example.com", "n.paciente@example.com", "n.psicologo@example.com"), dias
        ):
            mail.outbox.clear()
            respuesta = self._reservar_con(email, hora="09:00", fecha=fecha, cliente=self.client_class())
            respuestas.append(respuesta)
            plantillas.append([t.name for t in respuesta.templates])
            mails.append(len(mail.outbox))
            cookies.append(sorted(respuesta.cookies.keys()))
            mensajes.append(
                [(m.level, m.message) for m in get_messages(respuesta.wsgi_request)]
            )

        self.assertEqual({r.status_code for r in respuestas}, {200})
        self.assertEqual(plantillas[0], plantillas[1])
        self.assertEqual(plantillas[0], plantillas[2])
        self.assertEqual(cookies[0], cookies[1])
        self.assertEqual(cookies[0], cookies[2])
        self.assertEqual(mensajes[0], mensajes[1])
        self.assertEqual(mensajes[0], mensajes[2])
        cuerpos = {self._respuesta_normalizada(r) for r in respuestas}
        self.assertEqual(len(cuerpos), 1)
        self.assertIn("n***@example.com", cuerpos.pop())
        # One email (after the commit) in every case, and one hold each.
        self.assertEqual(mails, [1, 1, 1])
        retenciones = Turno.objects.filter(
            psicologo=self.psicologo, estado=Turno.ESTADO_POR_VERIFICAR
        )
        self.assertEqual(
            sorted((t.fecha, t.hora) for t in retenciones), [(d, time(9)) for d in dias]
        )

    def test_profesional_inactivo_no_confirma(self):
        retencion = self._retener_para_ajeno()
        link = self._link_verificacion()
        Psicologo.objects.filter(pk=self.psicologo.pk).update(is_active=False)

        pagina = self.client.get(link)
        self.assertContains(pagina, "no está tomando reservas online")
        self.assertNotContains(pagina, 'method="post"')
        respuesta = self.client.post(link)
        self.assertContains(respuesta, "no está tomando reservas online")
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())

    # -- anti-abuso --------------------------------------------------------

    def test_no_reenvia_verificacion_al_mismo_email_antes_de_2_minutos(self):
        with self._en(timedelta(0)):
            self._retener_para_ajeno("09:00")
        with self._en(timedelta(minutes=1)):
            respuesta = self._reservar_con(self.paciente_ajeno.email, hora="10:00")
        self.assertRedirects(
            respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False
        )
        self.assertContains(
            self.client.get(self._url("reserva_confirmar")), "menos de 2 minutos"
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(Turno.objects.filter(estado=Turno.ESTADO_POR_VERIFICAR).count(), 1)

        with self._en(timedelta(minutes=3)):
            respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertEqual(Turno.objects.filter(estado=Turno.ESTADO_POR_VERIFICAR).count(), 2)

    def _retencion_directa(self, fecha, hora, paciente=None, email=None, ip=None, psicologo=None):
        paciente = paciente or self.paciente_ajeno
        turno = Turno.objects.create(
            fecha=fecha,
            hora=hora,
            modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_POR_VERIFICAR,
            precio="1.00",
            paciente=None if email else paciente,
            psicologo=psicologo or self.psicologo,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
            reserva_email=email or paciente.email,
            reserva_ip=ip,
        )
        Turno.objects.filter(pk=turno.pk).update(
            creado_en=timezone.now() - timedelta(minutes=10)
        )
        return turno

    def test_maximo_de_retenciones_vigentes_por_email_y_psicologo(self):
        martes = self.fecha + timedelta(days=1)
        self._retencion_directa(self.fecha, time(9))
        self._retencion_directa(self.fecha, time(10))
        self._retencion_directa(martes, time(9))

        respuesta = self._reservar_con(self.paciente_ajeno.email, hora="10:00", fecha=martes)
        self.assertRedirects(
            respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False
        )
        self.assertContains(
            self.client.get(self._url("reserva_confirmar")), "esperando confirmación"
        )
        self.assertEqual(Turno.objects.filter(estado=Turno.ESTADO_POR_VERIFICAR).count(), 3)
        self.assertEqual(mail.outbox, [])

        # Expired holds do not count.
        Turno.objects.filter(fecha=self.fecha, hora=time(9)).update(
            retenido_hasta=timezone.now() - timedelta(minutes=1)
        )
        respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")

    def test_maximo_de_retenciones_vigentes_por_sesion(self):
        martes = self.fecha + timedelta(days=1)
        pacientes = [
            Paciente.objects.create_user(
                username=f"ses{n}", email=f"ses{n}@example.com", password="x"
            )
            for n in range(4)
        ]
        ids = [
            self._retencion_directa(fecha, hora, paciente).pk
            for (fecha, hora), paciente in zip(
                ((self.fecha, time(9)), (self.fecha, time(10)), (martes, time(9))), pacientes
            )
        ]
        session = self.client.session
        session["turnos_retenciones"] = ids
        session.save()

        respuesta = self._reservar_con("ses3@example.com", hora="10:00", fecha=martes)
        self.assertRedirects(respuesta, self._url("reserva_confirmar"))
        self.assertFalse(Turno.objects.filter(paciente=pacientes[3]).exists())

        # Once one of them is confirmed it no longer counts.
        Turno.objects.filter(pk=ids[0]).update(estado=Turno.ESTADO_PENDIENTE)
        respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertEqual(len(self.client.session["turnos_retenciones"]), 3)

    def _agenda_de_otro_psicologo(self):
        for dia in range(5):
            Horario.objects.create(
                dia_semana=dia, horaInicio=time(9), horaFin=time(11),
                psicologo=self.otro_psicologo,
            )

    def test_espera_de_reenvio_es_por_psicologo_y_no_cuenta_las_confirmadas(self):
        self._agenda_de_otro_psicologo()
        with self._en(timedelta(0)):
            self._reservar_con("espera@example.com", hora="09:00")
            link = self._link_verificacion()
        with self._en(timedelta(seconds=30)):
            # Another psychologist: no waiting.
            otro = self.client_class()
            respuesta = otro.post(
                self._url("agenda_publica", self.otro_psicologo),
                {"fecha": self.fecha.isoformat(), "hora": "09:00", "modalidad": Turno.MODALIDAD_VIRTUAL},
            )
            otro.post(
                self._url("reserva_datos", self.otro_psicologo),
                {"email": "espera@example.com", "nombre": "E", "apellido": "S", "telefono": ""},
            )
            respuesta = otro.post(self._url("reserva_confirmar", self.otro_psicologo), {"acepta_legal": "on"})
            self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")

            # Same psychologist, unconfirmed hold: must wait.
            respuesta = self._reservar_con("espera@example.com", hora="10:00")
            self.assertRedirects(
                respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False
            )
            self.assertContains(self.client.get(self._url("reserva_confirmar")), "menos de 2 minutos")

            # Once confirmed it no longer counts: can book again right away.
            with self.captureOnCommitCallbacks(execute=True):
                self.assertContains(self.client.post(link), "Tu turno quedó reservado")
            respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
            self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")

    def test_maximo_de_retenciones_vigentes_por_ip_y_psicologo(self):
        martes = self.fecha + timedelta(days=1)
        miercoles = self.fecha + timedelta(days=2)
        huecos = [(self.fecha, time(9)), (self.fecha, time(10)), (martes, time(9)),
                  (martes, time(10)), (miercoles, time(9))]
        for n, (fecha, hora) in enumerate(huecos):
            self._retencion_directa(fecha, hora, email=f"ip{n}@example.com", ip="127.0.0.1")
        # Another IP or another psychologist do not count.
        self._agenda_de_otro_psicologo()
        self._retencion_directa(
            self.fecha, time(9), email="otro@example.com", ip="127.0.0.1",
            psicologo=self.otro_psicologo,
        )

        respuesta = self._reservar_con("ip5@example.com", hora="10:00", fecha=miercoles)
        self.assertRedirects(
            respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False
        )
        self.assertContains(
            self.client.get(self._url("reserva_confirmar")), "desde tu conexión"
        )
        self.assertEqual(mail.outbox, [])

        otra_ip = self.client_class(REMOTE_ADDR="10.1.2.3")
        respuesta = self._reservar_con("ip5@example.com", hora="10:00", fecha=miercoles, cliente=otra_ip)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertEqual(
            Turno.objects.get(fecha=miercoles, hora=time(10)).reserva_ip, "10.1.2.3"
        )

    @override_settings(RESERVA_IP_HEADER="HTTP_X_FORWARDED_FOR")
    def test_ip_desde_cabecera_de_proxy_configurable(self):
        cliente = self.client_class(HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.7")
        self._reservar_con("proxy@example.com", cliente=cliente)
        self.assertEqual(Turno.objects.get(reserva_email="proxy@example.com").reserva_ip, "203.0.113.7")
        # Missing or invalid header: REMOTE_ADDR.
        cliente = self.client_class(HTTP_X_FORWARDED_FOR="basura")
        self._reservar_con("proxy2@example.com", hora="10:00", cliente=cliente)
        self.assertEqual(Turno.objects.get(reserva_email="proxy2@example.com").reserva_ip, "127.0.0.1")
        self._reservar_con("proxy3@example.com", fecha=self.fecha + timedelta(days=1))
        self.assertEqual(Turno.objects.get(reserva_email="proxy3@example.com").reserva_ip, "127.0.0.1")

    def test_tope_de_mails_de_verificacion_por_email_por_hora(self):
        ahora = timezone.now()
        for minutos in (5, 10, 20, 30, 50):
            EnvioVerificacionReserva.objects.create(
                email="tope@example.com", creado_en=ahora - timedelta(minutes=minutos)
            )
        respuesta = self._reservar_con("TOPE@example.com")
        self.assertRedirects(
            respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False
        )
        self.assertContains(self.client.get(self._url("reserva_confirmar")), "en la última hora")
        self.assertEqual(mail.outbox, [])
        self.assertFalse(Turno.objects.exists())

        # Same response for a patient's email and a professional's email.
        for email in (self.paciente_ajeno.email, self.otro_psicologo.email):
            for _ in range(5):
                EnvioVerificacionReserva.objects.create(email=email, creado_en=ahora)
            cliente = self.client_class()
            respuesta = self._reservar_con(email, cliente=cliente)
            self.assertContains(cliente.get(self._url("reserva_confirmar")), "en la última hora")
        self.assertFalse(Turno.objects.exists())

        # One hour later the oldest falls out of the window (and is purged).
        EnvioVerificacionReserva.objects.filter(
            email="tope@example.com", creado_en__lt=ahora - timedelta(minutes=45)
        ).update(creado_en=ahora - timedelta(minutes=61))
        respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertFalse(
            EnvioVerificacionReserva.objects.filter(creado_en__lt=ahora - timedelta(minutes=60)).exists()
        )
        self.assertEqual(
            EnvioVerificacionReserva.objects.filter(email="tope@example.com").count(), 5
        )

    # -- agenda sin horarios -----------------------------------------------

    def test_agenda_sin_horarios_muestra_mensaje(self):
        mensaje = "Este profesional todavía no tiene horarios disponibles para reservar online."
        Horario.objects.filter(psicologo=self.psicologo).delete()
        respuesta = self.client.get(self._url("agenda_publica"))
        self.assertContains(respuesta, mensaje)
        self.assertNotContains(respuesta, "agenda-dias")

        # Working hours but nothing free in the window: same message.
        hoy = timezone.localdate()
        Horario.objects.create(
            dia_semana=hoy.weekday(), horaInicio=time(0), horaFin=time(0, 1),
            psicologo=self.psicologo,
        )
        respuesta = self.client.get(self._url("agenda_publica"))
        self.assertContains(respuesta, mensaje)

    # -- las retenciones no son turnos -------------------------------------

    def test_retenciones_fuera_de_lista_resumen_mis_turnos_y_reconfirmaciones(self):
        manana = timezone.localdate() + timedelta(days=1)
        retencion = self._retencion_directa(manana, time(10), paciente=self.paciente)
        Turno.objects.filter(pk=retencion.pk).update(
            creado_en=timezone.now() - timedelta(days=3)
        )

        self.client.force_login(self.psicologo)
        lista = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(list(lista.context["turnos"]), [])
        self.assertEqual(lista.context["resumen"]["total"], 0)
        filtrada = self.client.get(reverse("turnos:agenda"), {"estado": Turno.ESTADO_POR_VERIFICAR})
        self.assertEqual(list(filtrada.context["turnos"]), [])
        self.assertEqual(
            self.client.get(reverse("turnos:editar_turno", args=[retencion.pk])).status_code, 404
        )
        self.assertEqual(
            self.client.post(
                reverse("turnos:cambiar_estado_turno", args=[retencion.pk]),
                {"estado": Turno.ESTADO_CONFIRMADO},
            ).status_code,
            404,
        )

        # Week view: a faint "Retenido" block, no appointment, slot not bookable.
        semana = self.client.get(
            reverse("turnos:calendario"), {"vista": "semana", "fecha": manana.isoformat()}
        )
        dia = next(d for d in semana.context["cal"]["dias"] if d["fecha"] == manana)
        self.assertEqual(dia["turnos"], [])
        self.assertEqual(len(dia["retenidos"]), 1)
        self.assertTrue(any(slot["retenido"] for slot in dia["slots"]))
        self.assertContains(semana, "Esperando confirmación")
        self.assertNotContains(semana, "Marta Calendario")
        mes = self.client.get(reverse("turnos:calendario"), {"vista": "mes", "fecha": manana.isoformat()})
        self.assertEqual(mes.context["cal"]["turnos"], [])

        self.client.force_login(self.paciente)
        mis_turnos = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(list(mis_turnos.context["turnos"]), [])
        self.assertEqual(mis_turnos.context["resumen"]["total"], 0)

        self.assertEqual(list(servicios.turnos_para_reconfirmar(manana)), [])
        salida = StringIO()
        call_command("enviar_reconfirmaciones", stdout=salida, stderr=StringIO())
        self.assertEqual(mail.outbox, [])
        retencion.refresh_from_db()
        self.assertIsNone(retencion.reconfirmacion_enviada_en)
        self.assertEqual(retencion.estado, Turno.ESTADO_POR_VERIFICAR)

    def test_disponibilidad_vigentes_ocupadas_vencidas_libres_y_queries_constantes(self):
        self._retencion_directa(self.fecha, time(9))
        vencida = self._retencion_directa(self.fecha, time(10), paciente=self.paciente)
        Turno.objects.filter(pk=vencida.pk).update(
            retenido_hasta=timezone.now() - timedelta(seconds=1)
        )
        hoy = timezone.localdate()
        with self.assertNumQueries(3):  # horarios + turnos + bloqueos
            rango = disponibilidad_en_rango(self.psicologo, hoy, hoy + timedelta(days=20))
        self.assertEqual(rango[self.fecha], [time(10)])
        with self.assertNumQueries(3):
            self.assertEqual(horarios_disponibles(self.psicologo, self.fecha), [time(10)])

        # An expired hold does not keep the UNIQUE of the slot taken.
        turno = guardar_turno_con_paciente(
            self.psicologo,
            {"fecha": self.fecha, "hora": time(10), "modalidad": Turno.MODALIDAD_PRESENCIAL},
            paciente=self.paciente,
            validar_horario=True,
        )
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(Turno.objects.filter(pk=vencida.pk).exists())

    def test_paciente_logueado_sigue_reservando_directo(self):
        self.client.force_login(self.paciente_ajeno)
        self.assertRedirects(self._elegir(), self._url("reserva_confirmar"))
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertTemplateUsed(respuesta, "turnos/reserva_confirmada.html")
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(turno.paciente_id, self.paciente_ajeno.pk)
        self.assertIsNone(turno.retenido_hasta)
        self.assertEqual(len(mail.outbox), 2)

    def test_enmascarar_email(self):
        self.assertEqual(servicios.enmascarar_email(" Lucia@Example.com "), "l***@example.com")


import importlib  # noqa: E402

from django.apps import apps as registro_apps  # noqa: E402

from .forms import (  # noqa: E402
    CompletarPerfilPsicologoForm,
    DatosPacienteForm,
    DisponibilidadMesForm,
    PerfilPsicologoForm,
)
from .models import normalizar_dni, normalizar_matricula  # noqa: E402


class ArreglosTandaB2Tests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    # -- Turno: paciente guardado ------------------------------------------

    def _turno_de(self, paciente, hora=time(9)):
        return Turno.objects.create(
            fecha=self.fecha, hora=hora, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_PENDIENTE, precio="1.00",
            paciente=paciente, psicologo=self.psicologo,
        )

    def test_save_recuerda_el_paciente_guardado(self):
        turno = self._turno_de(self.paciente)
        self.psicologo.pacientes.remove(self.paciente)
        # Same instance, saved again: the patient did not change.
        turno.modalidad = Turno.MODALIDAD_PRESENCIAL
        turno.save()
        # Changing it to someone outside the roster is still rejected.
        turno.paciente = self.paciente_ajeno
        with self.assertRaises(ValidationError):
            turno.save()

    def test_only_y_defer_sin_paciente_no_cuentan_como_cambio(self):
        turno = self._turno_de(self.paciente)
        self.psicologo.pacientes.remove(self.paciente)
        for parcial in (
            Turno.objects.only("idTurno", "psicologo", "fecha", "estado").get(pk=turno.pk),
            Turno.objects.defer("paciente").get(pk=turno.pk),
        ):
            parcial.fecha = self.fecha + timedelta(days=1)
            with self.assertNumQueries(1):  # only the UPDATE: paciente not loaded
                parcial.save(update_fields=["fecha"])
            self.assertIn("paciente_id", parcial.get_deferred_fields())
        # Loaded lazily afterwards, it is still the stored one.
        parcial = Turno.objects.only("idTurno", "psicologo", "estado").get(pk=turno.pk)
        self.assertEqual(parcial.paciente_id, self.paciente.pk)
        parcial.save()

    def test_refresh_from_db_actualiza_el_paciente_guardado(self):
        turno = self._turno_de(self.paciente)
        Turno.objects.filter(pk=turno.pk).update(paciente=self.paciente_ajeno)
        turno.refresh_from_db()
        # paciente_ajeno is not in the roster, but it is the stored patient.
        turno.modalidad = Turno.MODALIDAD_PRESENCIAL
        turno.save()
        turno.refresh_from_db(fields=["modalidad"])
        turno.save()

    def test_turno_real_sin_paciente_se_rechaza(self):
        with self.assertRaises(ValidationError):
            Turno.objects.create(
                fecha=self.fecha, hora=time(9), modalidad=Turno.MODALIDAD_VIRTUAL,
                estado=Turno.ESTADO_PENDIENTE, precio="1.00", psicologo=self.psicologo,
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Turno.objects.bulk_create([
                Turno(
                    fecha=self.fecha, hora=time(9), modalidad=Turno.MODALIDAD_VIRTUAL,
                    estado=Turno.ESTADO_PENDIENTE, precio="1.00", psicologo=self.psicologo,
                )
            ])

    # -- selector: turno excluido ------------------------------------------

    def test_selector_no_acepta_una_retencion_como_turno_excluido(self):
        retencion = Turno.objects.create(
            fecha=self.fecha, hora=time(9), modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=Turno.ESTADO_POR_VERIFICAR, precio="1.00", psicologo=self.psicologo,
            reserva_email="x@example.com",
            retenido_hasta=timezone.now() + timedelta(minutes=10),
        )
        form = DisponibilidadMesForm(
            data={"mes": self.fecha.strftime("%Y-%m"), "excluir": retencion.pk},
            psicologo=self.psicologo,
        )
        self.assertTrue(form.is_valid())
        self.assertIsNone(form.turno_excluido)
        self.assertTrue(form.excluir_inexistente)

    # -- matrícula ---------------------------------------------------------

    def test_matricula_se_normaliza_y_es_unica_sin_importar_mayusculas(self):
        self.assertEqual(normalizar_matricula("  mn \t 12-a "), "MN 12-A")
        self.psicologo.matricula = " mp   777 "
        self.psicologo.save()
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.matricula, "MP 777")
        self.assertEqual(self.psicologo.matricula_clave, "MP777")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.otro_psicologo.matricula = "mp 777"
            self.otro_psicologo.save()

    def test_formularios_de_perfil_rechazan_matricula_en_otra_capitalizacion(self):
        form = PerfilPsicologoForm(
            data={"nombre": "Ana", "apellido": "H", "telefono": "1", "matricula": " mn-5002 "},
            persona=self.psicologo,
        )
        self.assertTrue(form.has_error("matricula"))
        form = PerfilPsicologoForm(
            data={"nombre": "Ana", "apellido": "H", "telefono": "1", "matricula": "mn-5001"},
            persona=self.psicologo,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["matricula"], "MN-5001")

        huerfana = Persona.objects.create_user(username="h", email="h@example.com", password="x")
        form = CompletarPerfilPsicologoForm(
            data={"nombre": "I", "apellido": "H", "telefono": "1", "matricula": "Mn-5001"},
            persona=huerfana,
        )
        self.assertTrue(form.has_error("matricula"))

        # Race: the service translates the collision on the normalized value.
        with self.assertRaises(PerfilEnConflicto) as ctx:
            completar_perfil_psicologo(
                huerfana, {"nombre": "I", "apellido": "H", "telefono": "1", "matricula": "mn-5002"}
            )
        self.assertEqual(ctx.exception.campo, "matricula")

    # -- DNI ---------------------------------------------------------------

    def test_dni_se_normaliza_en_todos_los_caminos(self):
        self.assertEqual(normalizar_dni(" 40.404-040 "), "40404040")
        self.assertIsNone(normalizar_dni(" .- "))
        persona = Persona.objects.create_user(
            username="dni", email="dni@example.com", password="x", dni="40.404.040"
        )
        self.assertEqual(persona.dni, "40404040")
        # Staff form: a DNI typed with dots still collides.
        form = TurnoForm(
            data={
                "modo_paciente": "nuevo",
                "email": "otro.dni@example.com",
                "nombre": "O", "apellido": "D", "telefono": "1",
                "dni": "40 404 040",
                "fecha": self.fecha.isoformat(), "hora": "09:00",
                "modalidad": Turno.MODALIDAD_PRESENCIAL,
                "estado": Turno.ESTADO_PENDIENTE, "precio": "1",
            },
            psicologo=self.psicologo,
        )
        self.assertTrue(form.has_error("dni"), form.errors)
        form = PerfilPsicologoForm(
            data={
                "nombre": "Ana", "apellido": "H", "telefono": "1",
                "matricula": "MN-5001", "dni": "40-404-040",
            },
            persona=self.psicologo,
        )
        self.assertTrue(form.has_error("dni"))

    def test_migracion_normaliza_y_falla_claro_si_duplica(self):
        migracion = importlib.import_module("turnos.migrations.0015_normalizar_dni_y_matricula")
        Persona.objects.filter(pk=self.paciente.pk).update(dni="51.000.003")
        Psicologo.objects.filter(pk=self.psicologo.pk).update(matricula="  mn  5001 ")
        migracion.normalizar(registro_apps, None)
        self.paciente.refresh_from_db()
        self.psicologo.refresh_from_db()
        self.assertEqual(self.paciente.dni, "51000003")
        self.assertEqual(self.psicologo.matricula, "MN 5001")

        # 51.000.004 would collide with paciente_ajeno's 51000004.
        Persona.objects.filter(pk=self.paciente.pk).update(dni="51.000.004")
        with self.assertRaisesMessage(RuntimeError, "DNI '51000004' quedaría repetido"):
            migracion.normalizar(registro_apps, None)
        self.paciente.refresh_from_db()
        self.assertEqual(self.paciente.dni, "51.000.004")  # nothing touched


# --- Ajustes de la revisión de la tanda B2 ---

from django.test import RequestFactory  # noqa: E402

from usuarios.forms import RegisterForm  # noqa: E402

from . import views as vistas  # noqa: E402
from .forms import MENSAJE_MATRICULA_INVALIDA  # noqa: E402
from .models import clave_matricula  # noqa: E402


@override_settings(SITE_URL="https://psiquito.example")
class RevisionB2ReservaTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()
        self._agenda_de_otro_psicologo()

    _reservar_con = ReservaSoloConEmailTests._reservar_con
    _link_verificacion = ReservaSoloConEmailTests._link_verificacion
    _agenda_de_otro_psicologo = ReservaSoloConEmailTests._agenda_de_otro_psicologo

    def _retencion(self, psicologo, hora, vence_en, **extra):
        datos = {
            "reserva_email": "tipeado@example.com",
            "reserva_nombre": "Tipeado",
            "reserva_apellido": "Porotro",
            "reserva_telefono": "1100000000",
            "reserva_ip": "203.0.113.9",
            **extra,
        }
        return Turno.objects.create(
            fecha=datos.pop("fecha", self.fecha), hora=hora, modalidad=Turno.MODALIDAD_VIRTUAL,
            estado=datos.pop("estado", Turno.ESTADO_POR_VERIFICAR), precio="1.00",
            paciente=datos.pop("paciente", None), psicologo=psicologo,
            retenido_hasta=timezone.now() + vence_en, **datos,
        )

    # -- 1. limpiar_retenciones --------------------------------------------

    def test_comando_limpiar_retenciones_borra_vencidas_de_todos_y_envios_viejos(self):
        vencida = self._retencion(self.psicologo, time(9), timedelta(minutes=-1))
        vencida_otro = self._retencion(self.otro_psicologo, time(9), timedelta(minutes=-40))
        sin_vencimiento = self._retencion(self.otro_psicologo, time(10), timedelta(0))
        Turno.objects.filter(pk=sin_vencimiento.pk).update(retenido_hasta=None)
        vigente = self._retencion(self.psicologo, time(10), timedelta(minutes=10))
        confirmada = self._retencion(
            self.psicologo, time(9), timedelta(minutes=-60),
            estado=Turno.ESTADO_PENDIENTE, paciente=self.paciente,
            fecha=self.fecha + timedelta(days=1),
            reserva_email="", reserva_nombre="", reserva_apellido="",
            reserva_telefono="", reserva_ip=None,
        )
        ahora = timezone.now()
        viejo = EnvioVerificacionReserva.objects.create(
            email="a@example.com", creado_en=ahora - timedelta(minutes=61)
        )
        reciente = EnvioVerificacionReserva.objects.create(
            email="a@example.com", creado_en=ahora - timedelta(minutes=30)
        )

        salida = StringIO()
        call_command("limpiar_retenciones", "--dry-run", stdout=salida)
        self.assertIn("Se borrarían 3 retención(es) vencida(s) y 1 registro(s)", salida.getvalue())
        self.assertEqual(Turno.objects.count(), 5)
        self.assertEqual(EnvioVerificacionReserva.objects.count(), 2)

        salida = StringIO()
        call_command("limpiar_retenciones", stdout=salida)
        self.assertIn("Borradas 3 retención(es) vencida(s) y 1 registro(s)", salida.getvalue())
        self.assertEqual(
            set(Turno.objects.values_list("pk", flat=True)), {vigente.pk, confirmada.pk}
        )
        for borrada in (vencida, vencida_otro, sin_vencimiento):
            self.assertFalse(Turno.objects.filter(pk=borrada.pk).exists())
        self.assertEqual(
            list(EnvioVerificacionReserva.objects.values_list("pk", flat=True)), [reciente.pk]
        )
        self.assertFalse(EnvioVerificacionReserva.objects.filter(pk=viejo.pk).exists())

        # Nothing left: running it again is harmless.
        salida = StringIO()
        call_command("limpiar_retenciones", stdout=salida)
        self.assertIn("Borradas 0 retención(es)", salida.getvalue())

    def test_reserva_publica_solo_borra_vencidas_del_mismo_psicologo(self):
        vencida_otro = self._retencion(self.otro_psicologo, time(9), timedelta(minutes=-1))
        vencida = self._retencion(self.psicologo, time(10), timedelta(minutes=-1))
        respuesta = self._reservar_con("nuevo@example.com")
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        self.assertFalse(Turno.objects.filter(pk=vencida.pk).exists())
        # The other agenda is left to the hourly command.
        self.assertTrue(Turno.objects.filter(pk=vencida_otro.pk).exists())

    # -- 2. IP del cliente -------------------------------------------------

    def test_clave_ip_reserva(self):
        casos = {
            "203.0.113.7": "203.0.113.7",
            " 203.0.113.7 ": "203.0.113.7",
            "2001:db8:1:2:aaaa:bbbb:cccc:dddd": "2001:db8:1:2::/64",
            "2001:DB8:1:2::1": "2001:db8:1:2::/64",
            "fe80::1%eth0": "fe80::/64",
            "::ffff:198.51.100.4": "198.51.100.4",
            "basura": None,
            "": None,
            None: None,
            "10.0.0.0/8": None,
        }
        for valor, esperado in casos.items():
            with self.subTest(valor=valor):
                self.assertEqual(servicios.clave_ip_reserva(valor), esperado)

    def _ip_de(self, remote_addr="127.0.0.1", **cabeceras):
        request = RequestFactory().get("/", REMOTE_ADDR=remote_addr, **cabeceras)
        return vistas._ip_cliente(request)

    def test_ip_cliente_sin_cabecera_configurada_ignora_la_cabecera(self):
        self.assertEqual(self._ip_de(HTTP_X_FORWARDED_FOR="203.0.113.7"), "127.0.0.1")
        self.assertEqual(self._ip_de("2001:db8::5"), "2001:db8::/64")
        self.assertIsNone(self._ip_de("basura"))

    @override_settings(RESERVA_IP_HEADER="HTTP_X_FORWARDED_FOR", RESERVA_IP_PROXIES_CONFIABLES=1)
    def test_ip_cliente_con_cabecera_cae_a_remote_addr_si_no_es_valida(self):
        self.assertEqual(self._ip_de(HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.7"), "203.0.113.7")
        self.assertEqual(
            self._ip_de(HTTP_X_FORWARDED_FOR="1.1.1.1, 2001:db8:9:9::42"), "2001:db8:9:9::/64"
        )
        # A valid first entry never wins over an invalid last one.
        self.assertEqual(self._ip_de(HTTP_X_FORWARDED_FOR="1.1.1.1, basura"), "127.0.0.1")
        self.assertEqual(self._ip_de(HTTP_X_FORWARDED_FOR=""), "127.0.0.1")
        self.assertEqual(self._ip_de(), "127.0.0.1")
        self.assertIsNone(self._ip_de("basura", HTTP_X_FORWARDED_FOR="basura"))

    @override_settings(RESERVA_IP_HEADER="HTTP_X_FORWARDED_FOR", RESERVA_IP_PROXIES_CONFIABLES=2)
    def test_ip_cliente_con_dos_proxies_toma_la_anteultima(self):
        self.assertEqual(
            self._ip_de(HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.7, 10.0.0.2"), "203.0.113.7"
        )
        # Fewer entries than trusted proxies: REMOTE_ADDR.
        self.assertEqual(self._ip_de(HTTP_X_FORWARDED_FOR="203.0.113.7"), "127.0.0.1")

    def test_limite_por_ip_cuenta_la_red_ipv6_64(self):
        martes = self.fecha + timedelta(days=1)
        miercoles = self.fecha + timedelta(days=2)
        huecos = [(self.fecha, time(9)), (self.fecha, time(10)), (martes, time(9)),
                  (martes, time(10)), (miercoles, time(9))]
        for n, (fecha, hora) in enumerate(huecos):
            primera = n == 0
            cliente = self.client_class(REMOTE_ADDR=f"2001:db8:1:2::{n + 1:x}")
            if primera:
                respuesta = self._reservar_con(
                    f"v6{n}@example.com", hora=hora.strftime("%H:%M"), fecha=fecha, cliente=cliente
                )
                self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
            else:
                Turno.objects.create(
                    fecha=fecha, hora=hora, modalidad=Turno.MODALIDAD_VIRTUAL,
                    estado=Turno.ESTADO_POR_VERIFICAR, precio="1.00",
                    psicologo=self.psicologo, reserva_email=f"v6{n}@example.com",
                    retenido_hasta=timezone.now() + timedelta(minutes=20),
                    reserva_ip="2001:db8:1:2::/64",
                )
        self.assertEqual(
            Turno.objects.get(reserva_email="v60@example.com").reserva_ip, "2001:db8:1:2::/64"
        )
        mail.outbox.clear()

        # Another address of the same /64 is limited...
        misma_red = self.client_class(REMOTE_ADDR="2001:db8:1:2:ffff::1")
        respuesta = self._reservar_con("v6x@example.com", hora="10:00", fecha=miercoles, cliente=misma_red)
        self.assertRedirects(respuesta, self._url("reserva_confirmar"), fetch_redirect_response=False)
        self.assertContains(misma_red.get(self._url("reserva_confirmar")), "desde tu conexión")
        self.assertEqual(mail.outbox, [])
        # ...one of another /64 is not.
        otra_red = self.client_class(REMOTE_ADDR="2001:db8:1:3::1")
        respuesta = self._reservar_con("v6x@example.com", hora="10:00", fecha=miercoles, cliente=otra_red)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")

    # -- 3. confirmar_retencion revalida al paciente -----------------------

    def _retener_para_ajeno(self):
        respuesta = self._reservar_con(self.paciente_ajeno.email)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        retencion = Turno.objects.get(psicologo=self.psicologo, estado=Turno.ESTADO_POR_VERIFICAR)
        self.assertEqual(retencion.paciente_id, self.paciente_ajeno.pk)
        link = self._link_verificacion()
        mail.outbox.clear()
        return retencion, link

    def _confirmar_no_utilizable(self, retencion, link):
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, servicios.MENSAJE_EMAIL_NO_UTILIZABLE)
        self.assertFalse(Turno.objects.filter(pk=retencion.pk).exists())
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())
        self.assertEqual(mail.outbox, [])

    def test_paciente_desactivado_entre_pedido_y_click_no_confirma(self):
        retencion, link = self._retener_para_ajeno()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(is_active=False)
        self._confirmar_no_utilizable(retencion, link)

    def test_email_del_paciente_cambiado_entre_pedido_y_click_no_confirma(self):
        retencion, link = self._retener_para_ajeno()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(email="nuevo.ajeno@example.com")
        self._confirmar_no_utilizable(retencion, link)

    def test_email_reusado_por_otro_paciente_no_confirma_para_ninguno(self):
        retencion, link = self._retener_para_ajeno()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(email="nuevo.ajeno@example.com")
        otro = Paciente.objects.create_user(
            username="reusa", email="ajeno@example.com", password="x", first_name="Otro"
        )
        self._confirmar_no_utilizable(retencion, link)
        self.assertFalse(Turno.objects.filter(paciente=otro).exists())

    def test_paciente_sin_cambios_confirma(self):
        retencion, link = self._retener_para_ajeno()
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(link)
        self.assertContains(respuesta, "Tu turno quedó reservado")
        retencion.refresh_from_db()
        self.assertEqual(retencion.estado, Turno.ESTADO_PENDIENTE)

    # -- 4. saludo neutro --------------------------------------------------

    def test_mail_a_email_nuevo_no_repite_el_nombre_tipeado(self):
        self._reservar_con(
            "victima@example.com", nombre="Ganaste un premio", apellido="Entra ya"
        )
        cuerpo = mail.outbox[-1].body
        self.assertTrue(cuerpo.startswith("Hola,\n"), cuerpo[:40])
        self.assertNotIn("Ganaste", cuerpo)
        self.assertNotIn("Entra ya", cuerpo)
        # An existing patient is still greeted by the account's own name.
        self._reservar_con(self.paciente_ajeno.email, hora="10:00", nombre="Falso")
        cuerpo = mail.outbox[-1].body
        self.assertTrue(cuerpo.startswith("Hola Pedro,\n"), cuerpo[:40])
        self.assertNotIn("Falso", cuerpo)


class MatriculaClaveTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.psicologo.matricula = "MN 1234"
        self.psicologo.save()

    def test_clave_ignora_mayusculas_y_separadores(self):
        for variante in ("MN 1234", "mn-1234", "MN1234", "M.N. 12/34", " mn - 1234 ", "MN\\1234"):
            with self.subTest(variante=variante):
                self.assertEqual(clave_matricula(variante), "MN1234")
        self.assertEqual(clave_matricula(" -./ "), "")
        self.psicologo.refresh_from_db()
        # The readable value keeps its separators.
        self.assertEqual(
            (self.psicologo.matricula, self.psicologo.matricula_clave), ("MN 1234", "MN1234")
        )

    def test_unicidad_en_la_base_por_clave(self):
        for variante in ("mn-1234", "MN1234", "MN.1234", "MN/1234"):
            with self.subTest(variante=variante):
                self.otro_psicologo.refresh_from_db()
                self.otro_psicologo.matricula = variante
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self.otro_psicologo.save()
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self.otro_psicologo.save(update_fields=["matricula"])

    def test_save_con_update_fields_actualiza_la_clave(self):
        self.psicologo.matricula = "mp-77"
        self.psicologo.save(update_fields=["matricula"])
        self.psicologo.refresh_from_db()
        self.assertEqual((self.psicologo.matricula, self.psicologo.matricula_clave), ("MP-77", "MP77"))

    def _datos_perfil(self, matricula):
        return {"nombre": "Luis", "apellido": "A", "telefono": "1", "matricula": matricula}

    def test_formularios_rechazan_variantes_con_otros_separadores(self):
        for variante in ("MN-1234", "mn1234", "M.N. 1234"):
            with self.subTest(variante=variante):
                form = PerfilPsicologoForm(
                    data=self._datos_perfil(variante), persona=self.otro_psicologo
                )
                self.assertTrue(form.has_error("matricula"))
                huerfana = Persona(pk=10**6)
                form = CompletarPerfilPsicologoForm(
                    data=self._datos_perfil(variante), persona=huerfana
                )
                self.assertTrue(form.has_error("matricula"))
                form = RegisterForm(data={"matricula": variante})
                self.assertTrue(form.has_error("matricula"))
                self.assertIn("Esa matrícula ya está registrada.", form.errors["matricula"])
        # Its own license, written differently, is fine.
        form = PerfilPsicologoForm(data=self._datos_perfil("mn-1234"), persona=self.psicologo)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["matricula"], "MN-1234")

    def test_formularios_rechazan_matricula_solo_con_separadores(self):
        form = PerfilPsicologoForm(data=self._datos_perfil(" - / . "), persona=self.otro_psicologo)
        self.assertIn(MENSAJE_MATRICULA_INVALIDA, form.errors["matricula"])
        form = RegisterForm(data={"matricula": "--"})
        self.assertIn(MENSAJE_MATRICULA_INVALIDA, form.errors["matricula"])

    def test_servicios_de_perfil_traducen_la_colision_por_clave(self):
        with self.assertRaises(PerfilEnConflicto) as ctx:
            servicios.actualizar_perfil_psicologo(
                self.otro_psicologo,
                {**self._datos_perfil("mn/1234"), "dni": "", "genero": ""},
            )
        self.assertEqual(ctx.exception.campo, "matricula")

        huerfana = Persona.objects.create_user(username="h2", email="h2@example.com", password="x")
        with self.assertRaises(PerfilEnConflicto) as ctx:
            completar_perfil_psicologo(huerfana, self._datos_perfil("MN.1234"))
        self.assertEqual(ctx.exception.campo, "matricula")
        # And a free one gets its key even though save() is bypassed.
        psicologo = completar_perfil_psicologo(huerfana, self._datos_perfil("mp - 9"))
        self.assertEqual(
            Psicologo.objects.filter(pk=psicologo.pk).values_list("matricula", "matricula_clave").get(),
            ("MP - 9", "MP9"),
        )

    def test_migracion_completa_la_clave_y_falla_claro_si_duplica(self):
        migracion = importlib.import_module("turnos.migrations.0018_psicologo_matricula_clave")
        Psicologo.objects.filter(pk=self.psicologo.pk).update(matricula_clave="VIEJA")
        migracion.completar_clave(registro_apps, None)
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.matricula_clave, "MN1234")

        # Only the readable column collides: the key column is still unique.
        Psicologo.objects.filter(pk=self.otro_psicologo.pk).update(matricula="MN-1234")
        with self.assertRaisesMessage(RuntimeError, "Matrícula 'MN1234' repetida"):
            migracion.completar_clave(registro_apps, None)
        self.otro_psicologo.refresh_from_db()
        self.assertEqual(self.otro_psicologo.matricula_clave, "MN5002")  # nothing touched


class MigracionRetencionesReversaTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    def test_reversa_de_0014_borra_retenciones_sin_paciente(self):
        migracion = importlib.import_module("turnos.migrations.0014_reserva_publica_siempre_verificada")
        comunes = {
            "fecha": self.fecha, "modalidad": Turno.MODALIDAD_VIRTUAL,
            "precio": "1.00", "psicologo": self.psicologo,
        }
        sin_paciente = Turno.objects.create(
            hora=time(9), estado=Turno.ESTADO_POR_VERIFICAR, reserva_email="x@example.com",
            retenido_hasta=timezone.now() + timedelta(minutes=5), **comunes,
        )
        con_paciente = Turno.objects.create(
            hora=time(10), estado=Turno.ESTADO_POR_VERIFICAR, paciente=self.paciente,
            retenido_hasta=timezone.now() + timedelta(minutes=5), **comunes,
        )
        real = Turno.objects.create(
            hora=time(9), estado=Turno.ESTADO_PENDIENTE, paciente=self.paciente,
            **{**comunes, "fecha": self.fecha + timedelta(days=1)},
        )
        migracion.borrar_retenciones_sin_paciente(registro_apps, None)
        self.assertFalse(Turno.objects.filter(pk=sin_paciente.pk).exists())
        self.assertEqual(
            set(Turno.objects.values_list("pk", flat=True)), {con_paciente.pk, real.pk}
        )
        operacion = migracion.Migration.operations[-1]
        self.assertIs(operacion.reverse_code, migracion.borrar_retenciones_sin_paciente)


# --- Series de sesiones recurrentes (tanda C) ---

from django.conf import settings as django_settings  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402

from .models import Serie  # noqa: E402
from .services import (  # noqa: E402
    HORIZONTE_SERIES,
    MAX_SESIONES_SERIE,
    SerieDemasiadoLarga,
    cancelar_serie,
    crear_serie,
    extender_series,
    fechas_de_serie,
    horizonte_series,
    planificar_serie,
    previsualizar_serie,
    sumar_meses_a_fecha,
)


class SerieFechasTests(TestCase):
    """Generación de fechas (sin base de datos)."""

    def test_semanal_y_quincenal(self):
        inicio = date(2027, 3, 2)  # martes
        self.assertEqual(
            fechas_de_serie(Serie.FRECUENCIA_SEMANAL, inicio, date(2027, 3, 23)),
            [date(2027, 3, 2), date(2027, 3, 9), date(2027, 3, 16), date(2027, 3, 23)],
        )
        self.assertEqual(
            fechas_de_serie(Serie.FRECUENCIA_QUINCENAL, inicio, date(2027, 3, 31)),
            [date(2027, 3, 2), date(2027, 3, 16), date(2027, 3, 30)],
        )

    def test_mensual_31_cae_en_el_ultimo_dia_y_no_se_corre(self):
        fechas = fechas_de_serie(Serie.FRECUENCIA_MENSUAL, date(2027, 1, 31), date(2027, 5, 31))
        self.assertEqual(
            fechas,
            [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31),
             date(2027, 4, 30), date(2027, 5, 31)],
        )
        # Año bisiesto.
        self.assertEqual(sumar_meses_a_fecha(date(2028, 1, 30), 1), date(2028, 2, 29))

    def test_cruce_de_anio(self):
        self.assertEqual(
            fechas_de_serie(Serie.FRECUENCIA_SEMANAL, date(2027, 12, 21), date(2028, 1, 4)),
            [date(2027, 12, 21), date(2027, 12, 28), date(2028, 1, 4)],
        )
        self.assertEqual(
            fechas_de_serie(Serie.FRECUENCIA_MENSUAL, date(2027, 11, 15), date(2028, 2, 15)),
            [date(2027, 11, 15), date(2027, 12, 15), date(2028, 1, 15), date(2028, 2, 15)],
        )

    def test_desde_salta_directo_y_coincide(self):
        for frecuencia in (s for s, _ in Serie.FRECUENCIA_CHOICES):
            inicio = date(2027, 1, 31)
            todas = fechas_de_serie(frecuencia, inicio, date(2029, 1, 1))
            desde = date(2028, 3, 1)
            self.assertEqual(
                fechas_de_serie(frecuencia, inicio, date(2029, 1, 1), desde=desde),
                [f for f in todas if f >= desde],
            )

    def test_termina_n_sesiones_y_en_fecha(self):
        fechas, fin, hasta = planificar_serie(
            Serie.FRECUENCIA_SEMANAL, date(2027, 3, 2), "sesiones", sesiones=4
        )
        self.assertEqual(len(fechas), 4)
        self.assertEqual(fin, date(2027, 3, 23))
        self.assertEqual(hasta, fin)
        fechas, fin, _ = planificar_serie(
            Serie.FRECUENCIA_QUINCENAL, date(2027, 3, 2), "fecha", fecha_fin=date(2027, 4, 12)
        )
        self.assertEqual(fechas, [date(2027, 3, 2), date(2027, 3, 16), date(2027, 3, 30)])
        self.assertEqual(fin, date(2027, 4, 12))

    def test_sin_fin_hasta_el_horizonte(self):
        hoy = date(2027, 3, 1)
        fechas, fin, hasta = planificar_serie(
            Serie.FRECUENCIA_SEMANAL, date(2027, 3, 2), "nunca", hoy=hoy
        )
        self.assertIsNone(fin)
        self.assertEqual(hasta, date(2027, 3 + HORIZONTE_SERIES, 1))
        self.assertEqual(fechas[-1], date(2027, 8, 31))
        self.assertTrue(all(f <= hasta for f in fechas))

    def test_limite_de_sesiones(self):
        with self.assertRaises(SerieDemasiadoLarga):
            planificar_serie(Serie.FRECUENCIA_SEMANAL, date(2027, 1, 1), "fecha",
                             fecha_fin=date(2029, 1, 1))
        with self.assertRaises(SerieDemasiadoLarga):
            planificar_serie(Serie.FRECUENCIA_SEMANAL, date(2027, 1, 1), "sesiones",
                             sesiones=MAX_SESIONES_SERIE + 1)
        fechas, _, _ = planificar_serie(Serie.FRECUENCIA_MENSUAL, date(2027, 1, 1), "sesiones",
                                        sesiones=MAX_SESIONES_SERIE)
        self.assertEqual(len(fechas), MAX_SESIONES_SERIE)

    def test_zona_horaria_argentina(self):
        self.assertEqual(django_settings.TIME_ZONE, "America/Argentina/Buenos_Aires")


class _SeriesMixin(_BloqueosMixin):
    """Agenda lunes-viernes 09-11 (60'); self.lunes 14-20 días adelante."""

    def _datos(self, **extra):
        return {
            "fecha": self.lunes,
            "hora": time(9),
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": Decimal("10000.00"),
            "repetir": Serie.FRECUENCIA_SEMANAL,
            "termina": "sesiones",
            "fecha_fin": None,
            "sesiones": 4,
            **extra,
        }

    def _crear(self, **extra):
        return crear_serie(self.psicologo, self._datos(**extra), paciente=self.paciente,
                           paciente_de_cartera=True)

    def _post(self, **extra):
        datos = {
            "modo_paciente": "existente",
            "paciente": str(self.paciente.pk),
            "fecha": self.lunes.isoformat(),
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
            "repetir": "semanal",
            "termina": "sesiones",
            "sesiones": "4",
            "next": "/mi-agenda/",
            **extra,
        }
        return {k: v for k, v in datos.items() if v is not None}


class PrevisualizacionSerieTests(_SeriesMixin, TestCase):
    def test_marca_turnos_retenciones_bloqueos_y_fuera_de_horario(self):
        fechas = [self.lunes + timedelta(weeks=i) for i in range(5)]
        self._turno(fechas[1], time(9, 30))  # otro paciente / mismo horario
        Turno.objects.create(
            fecha=fechas[2], hora=time(9), duracion_minutos=60, modalidad="virtual",
            estado=Turno.ESTADO_POR_VERIFICAR, precio=0, psicologo=self.psicologo,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
            reserva_email="x@example.com",
        )
        self._dias(fechas[3], motivo="Congreso")
        filas = previsualizar_serie(self.psicologo, fechas, time(9))
        self.assertEqual([f["conflicto"] for f in filas],
                         [None, "turno", "retencion", "bloqueo", None])
        self.assertIn("Congreso", filas[3]["detalle"])
        self.assertTrue(all(not f["fuera_de_horario"] for f in filas))
        # 18:00 está fuera del horario (09-11): se permite con advertencia.
        filas = previsualizar_serie(self.psicologo, fechas[:1], time(18))
        self.assertTrue(filas[0]["se_crea"])
        self.assertTrue(filas[0]["fuera_de_horario"])

    def test_retencion_vencida_no_choca(self):
        Turno.objects.create(
            fecha=self.lunes, hora=time(9), duracion_minutos=60, modalidad="virtual",
            estado=Turno.ESTADO_POR_VERIFICAR, precio=0, psicologo=self.psicologo,
            retenido_hasta=timezone.now() - timedelta(minutes=1),
            reserva_email="x@example.com",
        )
        self.assertTrue(previsualizar_serie(self.psicologo, [self.lunes], time(9))[0]["se_crea"])

    def test_bloqueo_que_cruza_medianoche_en_hora_local(self):
        # Sesión 23:30-00:30 y bloqueo desde las 00:00 (hora Argentina) del día siguiente.
        self._bloqueo(_dt(self.lunes + timedelta(days=1)), _dt(self.lunes + timedelta(days=1), time(2)))
        filas = previsualizar_serie(self.psicologo, [self.lunes], time(23, 30))
        self.assertEqual(filas[0]["conflicto"], "bloqueo")

    def test_consultas_constantes(self):
        pocas = [self.lunes + timedelta(weeks=i) for i in range(3)]
        muchas = [self.lunes + timedelta(weeks=i) for i in range(40)]
        self._turno(self.lunes + timedelta(weeks=5), time(9))
        self._dias(self.lunes + timedelta(weeks=7))
        with self.assertNumQueries(3):
            previsualizar_serie(self.psicologo, pocas, time(9))
        with self.assertNumQueries(3):
            previsualizar_serie(self.psicologo, muchas, time(9))

    def test_post_muestra_previsualizacion_sin_crear_nada(self):
        self._turno(self.lunes + timedelta(weeks=2), time(9))
        self.client.force_login(self.psicologo)
        respuesta = self.client.post(reverse("turnos:crear_turno"), self._post())
        self.assertTemplateUsed(respuesta, "turnos/serie_previsualizar.html")
        self.assertEqual(Serie.objects.count(), 0)
        self.assertEqual(respuesta.context["a_crear"], 3)
        self.assertEqual(respuesta.context["omitidas"], 1)
        self.assertContains(respuesta, "Se superpone con otro turno")
        self.assertContains(respuesta, 'name="confirmar_serie"')
        self.assertContains(respuesta, 'name="fechas"', count=3)
        self.assertContains(respuesta, "Salir sin agendar")

    def test_volver_y_modificar_muestra_el_formulario(self):
        self.client.force_login(self.psicologo)
        respuesta = self.client.post(reverse("turnos:crear_turno"), self._post(volver="1"))
        self.assertTemplateUsed(respuesta, "turnos/crear_turno.html")
        self.assertEqual(Turno.objects.count(), 0)

    def test_formulario_valida_fin_y_limite(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        r = self.client.post(url, self._post(sesiones=str(MAX_SESIONES_SERIE + 1)))
        self.assertTrue(r.context["form"].errors.get("sesiones"))
        r = self.client.post(url, self._post(termina="fecha", sesiones=None,
                                             fecha_fin=(self.lunes + timedelta(days=800)).isoformat()))
        self.assertIn("como máximo", str(r.context["form"].errors["fecha_fin"]))
        r = self.client.post(url, self._post(termina="fecha", fecha_fin=self.lunes.isoformat()))
        self.assertTrue(r.context["form"].errors.get("fecha_fin"))
        r = self.client.post(url, self._post(estado="realizado"))
        self.assertTrue(r.context["form"].errors.get("estado"))
        self.assertEqual(Turno.objects.count(), 0)

    def test_sin_repetir_sigue_creando_un_turno(self):
        self.client.force_login(self.psicologo)
        respuesta = self.client.post(reverse("turnos:crear_turno"), self._post(repetir="no"))
        self.assertRedirects(respuesta, "/mi-agenda/", fetch_redirect_response=False)
        self.assertEqual(Turno.objects.count(), 1)
        self.assertEqual(Serie.objects.count(), 0)


class CrearSerieTests(_SeriesMixin, TestCase):
    def test_confirmar_crea_la_serie_y_omite_conflictos(self):
        self._turno(self.lunes + timedelta(weeks=2), time(9))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        prev = self.client.post(url, self._post())
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(url, self._post(confirmar_serie="1", fechas=fechas))
        self.assertRedirects(r, "/mi-agenda/", fetch_redirect_response=False)
        serie = Serie.objects.get()
        self.assertEqual(serie.paciente, self.paciente)
        self.assertEqual(serie.fecha_fin, self.lunes + timedelta(weeks=3))
        self.assertEqual(serie.turnos.count(), 3)
        self.assertFalse(serie.turnos.filter(fecha=self.lunes + timedelta(weeks=2)).exists())
        self.assertTrue(all(t.creado_en for t in serie.turnos.all()))
        # Un solo mail resumen.
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("3 sesiones", mail.outbox[0].subject)
        self.assertIn("cada semana, lunes 09:00", mail.outbox[0].body)
        self.assertIn(django_settings.SITE_URL, mail.outbox[0].body)
        self.assertNotIn("\n", mail.outbox[0].subject)

    def test_lo_que_cambio_entre_previsualizar_y_confirmar_se_omite_y_se_informa(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        prev = self.client.post(url, self._post())
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        self.assertEqual(len(fechas), 4)
        self._turno(self.lunes + timedelta(weeks=1), time(9, 30))
        self._dias(self.lunes + timedelta(weeks=3))
        r = self.client.post(url, self._post(confirmar_serie="1", fechas=fechas), follow=True)
        serie = Serie.objects.get()
        self.assertEqual(serie.turnos.count(), 2)
        self.assertContains(r, "La agenda cambió mientras confirmabas")

    def test_fecha_omitida_en_la_previsualizacion_no_se_crea_aunque_se_libere(self):
        ocupado = self._turno(self.lunes + timedelta(weeks=1), time(9))
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        prev = self.client.post(url, self._post())
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        ocupado.delete()
        self.client.post(url, self._post(confirmar_serie="1", fechas=fechas))
        self.assertEqual(Serie.objects.get().turnos.count(), 3)

    def test_si_no_queda_ninguna_fecha_no_crea_la_serie(self):
        self._dias(self.lunes, self.lunes + timedelta(weeks=4))
        with self.assertRaises(services_mod.TurnoNoDisponible):
            self._crear()
        self.assertEqual(Serie.objects.count(), 0)

    def test_sin_fin_genera_hasta_el_horizonte(self):
        resultado = self._crear(termina="nunca", sesiones=None)
        serie = resultado.serie
        self.assertIsNone(serie.fecha_fin)
        self.assertEqual(serie.generada_hasta, horizonte_series())
        self.assertEqual(serie.turnos.order_by("-fecha").first().fecha,
                         fechas_de_serie("semanal", self.lunes, horizonte_series())[-1])

    def test_mensual_y_quincenal(self):
        r = self._crear(repetir="quincenal", sesiones=3)
        self.assertEqual(sorted(t.fecha for t in r.turnos),
                         [self.lunes, self.lunes + timedelta(weeks=2), self.lunes + timedelta(weeks=4)])
        r = self._crear(repetir="mensual", sesiones=3, hora=time(10))
        self.assertEqual(sorted(t.fecha for t in r.turnos),
                         [sumar_meses_a_fecha(self.lunes, i) for i in range(3)])

    def test_paciente_fuera_de_cartera_entre_previsualizar_y_confirmar(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        self.client.post(url, self._post())
        self.psicologo.pacientes.remove(self.paciente)
        r = self.client.post(url, self._post(confirmar_serie="1", fechas=[self.lunes.isoformat()]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Serie.objects.count(), 0)
        with self.assertRaises(services_mod.PacienteFueraDeCartera):
            self._crear()

    def test_paciente_ajeno_no_se_puede_elegir(self):
        self.client.force_login(self.psicologo)
        r = self.client.post(reverse("turnos:crear_turno"),
                             self._post(paciente=str(self.paciente_ajeno.pk)))
        self.assertTrue(r.context["form"].errors.get("paciente"))
        self.assertEqual(Serie.objects.count(), 0)

    def test_paciente_y_anonimo_no_pueden_crear(self):
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.post(reverse("turnos:crear_turno"), self._post()).status_code, 403)
        self.client.logout()
        r = self.client.post(reverse("turnos:crear_turno"), self._post())
        self.assertEqual(r.status_code, 302)
        self.assertIn("next=", r["Location"])
        self.assertEqual(Serie.objects.count(), 0)

    def test_paciente_nuevo_recibe_un_solo_mail_con_link_de_contrasena(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        datos = self._post(
            modo_paciente="nuevo", paciente=None, email="serie.nueva@example.com",
            nombre="Sara", apellido="Serie", telefono="1100000000",
        )
        prev = self.client.post(url, datos)
        self.assertTemplateUsed(prev, "turnos/serie_previsualizar.html")
        self.assertFalse(Paciente.objects.filter(email="serie.nueva@example.com").exists())
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {**datos, "confirmar_serie": "1", "fechas": fechas})
        paciente = Paciente.objects.get(email="serie.nueva@example.com")
        self.assertIn(paciente, self.psicologo.pacientes.all())
        self.assertEqual(Serie.objects.get().turnos.count(), 4)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/recuperar-contrasena/confirmar/", mail.outbox[0].body)
        self.assertIn("4 sesiones", mail.outbox[0].subject)


class GestionSerieTests(_SeriesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.serie = self._crear(sesiones=5).serie
        self.turnos = list(self.serie.turnos.order_by("fecha"))
        # Una sesión realizada y otra "pasada" (pendiente sin cerrar).
        self.realizado = self.turnos[3]
        self.realizado.estado = Turno.ESTADO_REALIZADO
        self.realizado.save()
        self.pasado = Turno.objects.create(
            fecha=timezone.localdate() - timedelta(days=7), hora=time(9),
            duracion_minutos=60, modalidad="presencial", estado=Turno.ESTADO_PENDIENTE,
            precio=1, paciente=self.paciente, psicologo=self.psicologo, serie=self.serie,
        )

    def _estados(self):
        return {t.pk: t.estado for t in Turno.objects.filter(serie=self.serie)}

    def test_editar_turno_muestra_la_serie_y_acciones(self):
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:editar_turno", args=[self.turnos[1].pk]))
        self.assertContains(r, f"Parte de una serie semanal desde el {self.lunes:%d/%m}")
        for texto in ("Cancelar solo este turno", "Cancelar este y los siguientes",
                      "Cancelar toda la serie"):
            self.assertContains(r, texto)

    def test_get_solo_confirma_y_no_cancela(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:cancelar_turnos_serie", args=[self.turnos[1].pk])
        r = self.client.get(url + "?alcance=siguientes")
        self.assertTemplateUsed(r, "turnos/cancelar_serie.html")
        self.assertEqual(len(r.context["a_cancelar"]), 3)  # 1, 2 y 4 (3 está realizado)
        self.assertFalse(Turno.objects.filter(estado=Turno.ESTADO_CANCELADO).exists())

    def test_cancelar_solo_este(self):
        self.client.force_login(self.psicologo)
        self.client.post(reverse("turnos:cancelar_turnos_serie", args=[self.turnos[1].pk]),
                         {"alcance": "solo"})
        estados = self._estados()
        self.assertEqual(estados[self.turnos[1].pk], Turno.ESTADO_CANCELADO)
        self.assertEqual(list(estados.values()).count(Turno.ESTADO_CANCELADO), 1)
        self.serie.refresh_from_db()
        self.assertTrue(self.serie.activa)

    def test_cancelar_este_y_los_siguientes(self):
        self.client.force_login(self.psicologo)
        self.client.post(reverse("turnos:cancelar_turnos_serie", args=[self.turnos[2].pk]),
                         {"alcance": "siguientes"})
        estados = self._estados()
        self.assertEqual(estados[self.turnos[0].pk], Turno.ESTADO_PENDIENTE)
        self.assertEqual(estados[self.turnos[1].pk], Turno.ESTADO_PENDIENTE)
        self.assertEqual(estados[self.turnos[2].pk], Turno.ESTADO_CANCELADO)
        self.assertEqual(estados[self.realizado.pk], Turno.ESTADO_REALIZADO)
        self.assertEqual(estados[self.turnos[4].pk], Turno.ESTADO_CANCELADO)
        self.assertEqual(estados[self.pasado.pk], Turno.ESTADO_PENDIENTE)
        self.serie.refresh_from_db()
        self.assertEqual(self.serie.fecha_fin, self.turnos[2].fecha - timedelta(days=1))
        self.assertTrue(self.serie.activa)

    def test_cancelar_toda_la_serie_no_toca_pasados_ni_realizados(self):
        self.client.force_login(self.psicologo)
        self.client.post(reverse("turnos:cancelar_turnos_serie", args=[self.turnos[3].pk]),
                         {"alcance": "toda"})
        estados = self._estados()
        self.assertEqual(estados[self.realizado.pk], Turno.ESTADO_REALIZADO)
        self.assertEqual(estados[self.pasado.pk], Turno.ESTADO_PENDIENTE)
        for turno in (self.turnos[0], self.turnos[1], self.turnos[2], self.turnos[4]):
            self.assertEqual(estados[turno.pk], Turno.ESTADO_CANCELADO)
        self.serie.refresh_from_db()
        self.assertFalse(self.serie.activa)

    def test_lista_de_series_y_cancelar_desde_ahi(self):
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:series"))
        self.assertContains(r, str(self.paciente))
        self.assertContains(r, "Cada semana")
        self.assertContains(r, self.turnos[0].fecha.strftime("%d/%m/%Y"))
        self.assertContains(r, reverse("turnos:cancelar_serie", args=[self.serie.pk]))
        self.client.post(reverse("turnos:cancelar_serie", args=[self.serie.pk]))
        self.serie.refresh_from_db()
        self.assertFalse(self.serie.activa)
        self.assertNotContains(self.client.get(reverse("turnos:series")),
                               reverse("turnos:cancelar_serie", args=[self.serie.pk]))

    def test_permisos(self):
        urls = [
            reverse("turnos:cancelar_serie", args=[self.serie.pk]),
            reverse("turnos:cancelar_turnos_serie", args=[self.turnos[0].pk]),
        ]
        self.client.force_login(self.otro_psicologo)
        for url in urls:
            self.assertEqual(self.client.post(url, {"alcance": "toda"}).status_code, 404)
        self.client.force_login(self.paciente)
        for url in urls + [reverse("turnos:series")]:
            self.assertEqual(self.client.post(url, {"alcance": "toda"}).status_code, 403)
        self.client.logout()
        for url in urls:
            self.assertEqual(self.client.post(url, {"alcance": "toda"}).status_code, 302)
        self.assertFalse(Turno.objects.filter(estado=Turno.ESTADO_CANCELADO).exists())
        self.serie.refresh_from_db()
        self.assertTrue(self.serie.activa)

    def test_turno_sin_serie_da_404(self):
        suelto = self._turno(self.lunes, time(10))
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:cancelar_turnos_serie", args=[suelto.pk]))
        self.assertEqual(r.status_code, 404)

    def test_editar_un_turno_de_la_serie_lo_cambia_solo_a_el(self):
        self.client.force_login(self.psicologo)
        turno = self.turnos[1]
        self.client.post(reverse("turnos:editar_turno", args=[turno.pk]), {
            "fecha": turno.fecha.isoformat(), "hora": "10:00", "modalidad": "virtual",
            "estado": "pendiente", "precio": "10000.00",
        })
        turno.refresh_from_db()
        self.assertEqual(turno.hora, time(10))
        self.assertEqual(turno.serie, self.serie)
        self.assertEqual(Turno.objects.filter(serie=self.serie, hora=time(9)).count(), 5)

    def test_calendario_marca_las_sesiones_de_serie(self):
        self.client.force_login(self.psicologo)
        for vista in ("semana", "mes"):
            r = self.client.get(reverse("turnos:calendario"),
                                {"vista": vista, "fecha": self.lunes.isoformat()})
            self.assertContains(r, 'class="cal-serie" aria-hidden="true">↻</span>')
            self.assertContains(r, '<span class="visually-hidden">Sesión semanal: </span>')

    def test_paciente_ve_sesion_semanal_en_mis_turnos(self):
        self.client.force_login(self.paciente)
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, "Sesión semanal")
        self.assertNotContains(r, "cancelar_turnos_serie")

    def test_bloqueo_nuevo_avisa_los_turnos_de_la_serie(self):
        self.client.force_login(self.psicologo)
        r = self._post_dias(self.turnos[0].fecha)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([t.pk for t in r.context["form"].turnos_afectados], [self.turnos[0].pk])


class ExtenderSeriesTests(_SeriesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.serie = self._crear(termina="nunca", sesiones=None).serie
        self.inicial = self.serie.turnos.count()
        self.hoy = timezone.localdate()
        self.despues = self.hoy + timedelta(days=35)  # "dentro de 5 semanas"

    def test_extiende_hasta_el_horizonte_y_es_idempotente(self):
        resumen = extender_series(hoy=self.despues)
        self.serie.refresh_from_db()
        self.assertEqual(self.serie.generada_hasta, horizonte_series(self.despues))
        esperadas = fechas_de_serie("semanal", self.lunes, horizonte_series(self.despues))
        self.assertEqual(sorted(self.serie.turnos.values_list("fecha", flat=True)), esperadas)
        self.assertEqual(resumen.creados, len(esperadas) - self.inicial)
        self.assertTrue(self.serie.turnos.filter(estado=Turno.ESTADO_PENDIENTE).count())
        segundo = extender_series(hoy=self.despues)
        self.assertEqual(segundo.creados, 0)
        self.assertEqual(self.serie.turnos.count(), len(esperadas))

    def test_respeta_bloqueos_y_no_los_reintenta(self):
        primera_nueva = fechas_de_serie(
            "semanal", self.lunes, horizonte_series(self.despues),
            desde=self.serie.generada_hasta + timedelta(days=1),
        )[0]
        self._dias(primera_nueva, motivo="Vacaciones")
        resumen = extender_series(hoy=self.despues)
        self.assertEqual([(s, f) for s, f, _ in resumen.omitidos], [(self.serie.pk, primera_nueva)])
        self.assertFalse(self.serie.turnos.filter(fecha=primera_nueva).exists())
        Bloqueo.objects.all().delete()
        extender_series(hoy=self.despues)
        self.assertFalse(self.serie.turnos.filter(fecha=primera_nueva).exists())

    def test_no_extiende_inactivos_fuera_de_cartera_ni_terminadas(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(is_active=False)
        self.assertEqual(extender_series(hoy=self.despues).creados, 0)
        Psicologo.objects.filter(pk=self.psicologo.pk).update(is_active=True)
        self.psicologo.pacientes.remove(self.paciente)
        self.assertEqual(extender_series(hoy=self.despues).creados, 0)
        self.psicologo.pacientes.add(self.paciente)
        cancelar_serie(self.serie)
        self.assertEqual(extender_series(hoy=self.despues).creados, 0)
        self.assertEqual(Turno.objects.filter(serie=self.serie).exclude(
            estado=Turno.ESTADO_CANCELADO).count(), 0)

    def test_serie_finita_no_se_extiende(self):
        finita = self._crear(sesiones=3, hora=time(10)).serie
        extender_series(hoy=self.despues)
        self.assertEqual(finita.turnos.count(), 3)

    def test_no_genera_fechas_pasadas(self):
        Serie.objects.filter(pk=self.serie.pk).update(
            generada_hasta=self.hoy - timedelta(days=60),
            fecha_inicio=self.lunes - timedelta(weeks=20),
        )
        Turno.objects.filter(serie=self.serie).delete()
        extender_series(hoy=self.hoy)
        self.assertFalse(self.serie.turnos.filter(fecha__lt=self.hoy).exists())
        self.assertTrue(self.serie.turnos.exists())

    def test_consultas_no_dependen_de_la_cantidad_de_fechas(self):
        with CaptureQueriesContext(connection) as pocas:
            extender_series(hoy=self.hoy + timedelta(days=7))
        Serie.objects.filter(pk=self.serie.pk).update(generada_hasta=self.serie.generada_hasta)
        Turno.objects.filter(serie=self.serie, fecha__gt=self.serie.generada_hasta).delete()
        with CaptureQueriesContext(connection) as muchas:
            creados = extender_series(hoy=self.hoy + timedelta(days=120)).creados
        self.assertGreater(creados, 10)
        self.assertEqual(len(pocas), len(muchas))
        self.assertLessEqual(len(muchas), 12)

    def test_comando(self):
        salida = StringIO()
        call_command("extender_series", "--dry-run", stdout=salida)
        self.assertIn("no se creó nada", salida.getvalue())
        salida = StringIO()
        call_command("extender_series", stdout=salida)
        self.assertIn("Series extendidas", salida.getvalue())
        self.assertEqual(len(mail.outbox), 0)


class FormularioRepetirTests(_SeriesMixin, TestCase):
    def test_crear_turno_y_panel_de_agenda_ofrecen_repetir(self):
        self.client.force_login(self.psicologo)
        for url in (reverse("turnos:crear_turno"), reverse("turnos:agenda")):
            r = self.client.get(url)
            self.assertContains(r, "data-serie-campos")
            self.assertContains(r, '<option value="no" selected>No se repite</option>', html=True)
            for texto in ("Cada semana", "Cada 2 semanas", "Cada mes", "Sin fin",
                          "Después de N sesiones"):
                self.assertContains(r, texto)
        self.assertContains(self.client.get(reverse("turnos:calendario")),
                            reverse("turnos:series"))


# --- Tanda D: el paciente cancela o cambia su turno; avisos del profesional ---

import calendar as calendario_mod  # noqa: E402

from .forms import ConfiguracionTurnosForm  # noqa: E402
from .services import (  # noqa: E402
    CambioNoPermitido,
    SerieInvalida,
    cancelar_turno_paciente,
    fecha_maxima_serie,
    horarios_disponibles,
    motivo_cambio_no_permitido,
    reprogramar_turno_paciente,
)


class _CambiosPacienteMixin(_SeriesMixin):
    """Turno pendiente del paciente el lunes (14-20 días) a las 09:00."""

    def setUp(self):
        super().setUp()
        self.turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        self.client.force_login(self.paciente)

    def _url_cancelar(self, turno=None):
        return reverse("turnos:cancelar_turno_paciente", args=[(turno or self.turno).pk])

    def _url_cambiar(self, turno=None):
        return reverse("turnos:reprogramar_turno_paciente", args=[(turno or self.turno).pk])

    def _cambiar(self, fecha=None, hora="10:00", modalidad=Turno.MODALIDAD_VIRTUAL, turno=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                self._url_cambiar(turno),
                {"fecha": (fecha or self.lunes).isoformat(), "hora": hora, "modalidad": modalidad},
            )

    def _cancelar(self, turno=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self._url_cancelar(turno))

    def _ahora_a(self, delta, turno=None):
        """Patch "now" to ``delta`` before the start of ``turno``."""
        turno = turno or self.turno
        return mock.patch(
            "django.utils.timezone.now", return_value=_dt(turno.fecha, turno.hora) - delta
        )


class MisTurnosLimiteDeCambiosTests(_CambiosPacienteMixin, TestCase):
    def test_con_tiempo_muestra_cancelar_y_cambiar_horario(self):
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, self._url_cancelar())
        self.assertContains(r, self._url_cambiar())
        self.assertContains(r, "Cambiar horario")
        self.assertNotContains(r, "contactá a tu profesional")

    def test_dentro_del_limite_muestra_el_contacto_del_profesional(self):
        with self._ahora_a(timedelta(hours=23)):
            self.client.force_login(self.paciente)
            r = self.client.get(reverse("turnos:agenda"))
        self.assertNotContains(r, self._url_cancelar())
        self.assertNotContains(r, self._url_cambiar())
        self.assertContains(r, "Para cambios con menos de 24 horas, contactá a tu profesional")
        self.assertContains(r, "mailto:dra_horarios@example.com")
        self.assertContains(r, "tel:1122334455")
        Persona.objects.filter(pk=self.psicologo.pk).update(telefono="")
        with self._ahora_a(timedelta(hours=23)):
            self.client.force_login(self.paciente)
            r = self.client.get(reverse("turnos:agenda"))
        self.assertNotContains(r, "tel:")
        self.assertContains(r, "mailto:dra_horarios@example.com")

    def test_turnos_cancelados_realizados_o_pasados_no_tienen_acciones(self):
        self.turno.estado = Turno.ESTADO_REALIZADO
        self.turno.save()
        cancelado = self._turno(self.lunes, time(10), estado=Turno.ESTADO_CANCELADO)
        pasado = self._turno(timezone.localdate() - timedelta(days=3), time(9))
        r = self.client.get(reverse("turnos:agenda"))
        for turno in (self.turno, cancelado, pasado):
            self.assertNotContains(r, self._url_cancelar(turno))
        self.assertNotContains(r, "contactá a tu profesional")

    def test_borde_exacto_del_limite(self):
        self.turno.psicologo = self.psicologo
        with self._ahora_a(timedelta(hours=24)):
            self.client.force_login(self.paciente)
            self.assertEqual(
                motivo_cambio_no_permitido(self.turno),
                "Para cambios con menos de 24 horas, contactá a tu profesional.",
            )
            r = self._cancelar()
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(mail.outbox, [])
        with self._ahora_a(timedelta(hours=24, seconds=1)):
            self.client.force_login(self.paciente)
            self.assertIsNone(motivo_cambio_no_permitido(self.turno))
            self._cancelar()
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)

    def test_el_servidor_valida_el_limite_aunque_la_ui_no_lo_muestre(self):
        with self._ahora_a(timedelta(hours=2)):
            self.client.force_login(self.paciente)
            r = self.client.post(
                self._url_cambiar(),
                {"fecha": self.lunes.isoformat(), "hora": "10:00", "modalidad": "virtual"},
                follow=True,
            )
            with self.assertRaises(CambioNoPermitido):
                cancelar_turno_paciente(self.turno, self.paciente)
        self.assertContains(r, "contactá a tu profesional")
        self.turno.refresh_from_db()
        self.assertEqual((self.turno.hora, self.turno.estado), (time(9), Turno.ESTADO_PENDIENTE))

    def test_limite_cero_permite_hasta_que_empieza(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(horas_limite_cambios=0)
        self.turno.refresh_from_db()
        with self._ahora_a(timedelta(minutes=1)):
            self.assertIsNone(motivo_cambio_no_permitido(self.turno))
        with self._ahora_a(timedelta(0)):
            self.assertEqual(motivo_cambio_no_permitido(self.turno), "Este turno ya pasó.")

    def test_limite_168_horas(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(horas_limite_cambios=168)
        self.turno.refresh_from_db()
        with self._ahora_a(timedelta(hours=167)):
            self.assertIsNotNone(motivo_cambio_no_permitido(self.turno))
        with self._ahora_a(timedelta(hours=169)):
            self.assertIsNone(motivo_cambio_no_permitido(self.turno))


class PacienteCancelaTurnoTests(_CambiosPacienteMixin, TestCase):
    def test_get_confirma_sin_cambiar_nada(self):
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.get(self._url_cancelar())
        self.assertTemplateUsed(r, "turnos/paciente_cancelar_turno.html")
        self.assertContains(r, "Sí, cancelar el turno")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(mail.outbox, [])

    def test_post_cancela_libera_el_horario_y_avisa(self):
        self.assertNotIn(time(9), horarios_disponibles(self.psicologo, self.lunes))
        r = self._cancelar()
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)
        self.assertIn(time(9), horarios_disponibles(self.psicologo, self.lunes))
        self.assertEqual(len(mail.outbox), 2)
        profesional, paciente = mail.outbox
        self.assertEqual(profesional.to, [self.psicologo.email])
        self.assertEqual(
            profesional.subject,
            f"Marta Calendario canceló su turno del {self.lunes:%d/%m} a las 09:00",
        )
        self.assertIn('desde "Mis turnos"', profesional.body)
        self.assertEqual(paciente.to, [self.paciente.email])
        self.assertIn("Cancelaste tu turno", paciente.subject)
        self.assertIn(django_settings.SITE_URL, paciente.body)

    def test_turno_de_serie_cancela_solo_esa_sesion(self):
        serie = self._crear(sesiones=3, hora=time(10)).serie
        turnos = list(serie.turnos.order_by("fecha"))
        self._cancelar(turnos[0])
        estados = list(serie.turnos.order_by("fecha").values_list("estado", flat=True))
        self.assertEqual(estados, [Turno.ESTADO_CANCELADO, Turno.ESTADO_PENDIENTE, Turno.ESTADO_PENDIENTE])
        serie.refresh_from_db()
        self.assertTrue(serie.activa)
        self.assertEqual(serie.fecha_fin, turnos[2].fecha)
        self.assertIn("solo se canceló esta sesión", mail.outbox[1].body)

    def test_turno_no_activo_no_se_cancela(self):
        self.turno.estado = Turno.ESTADO_REALIZADO
        self.turno.save()
        r = self.client.get(self._url_cancelar(), follow=True)
        self.assertContains(r, "ya no está pendiente ni confirmado")
        self._cancelar()
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_REALIZADO)
        self.assertEqual(mail.outbox, [])


class PacienteReprogramaTurnoTests(_CambiosPacienteMixin, TestCase):
    def test_get_muestra_el_selector_sin_cambiar_nada(self):
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.get(self._url_cambiar(), {"fecha": self.lunes.isoformat()})
        self.assertTemplateUsed(r, "turnos/paciente_reprogramar_turno.html")
        self.assertEqual(r.context["fecha_seleccionada"], self.lunes)
        # El propio turno no cuenta como ocupado.
        self.assertEqual(r.context["horarios"], [time(9), time(10)])
        self.assertContains(r, "09:00 (actual)")
        self.assertEqual(r.context["form"].initial["modalidad"], Turno.MODALIDAD_PRESENCIAL)
        self.turno.refresh_from_db()
        self.assertEqual((self.turno.hora, self.turno.estado), (time(9), Turno.ESTADO_PENDIENTE))
        self.assertEqual(mail.outbox, [])

    def test_mueve_la_misma_fila_reinicia_reconfirmacion_y_avisa(self):
        Turno.objects.filter(pk=self.turno.pk).update(
            estado=Turno.ESTADO_CONFIRMADO, reconfirmacion_enviada_en=timezone.now()
        )
        r = self._cambiar(hora="10:00")
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        self.assertEqual(Turno.objects.count(), 1)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.hora, time(10))
        self.assertEqual(self.turno.modalidad, Turno.MODALIDAD_VIRTUAL)
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertIsNone(self.turno.reconfirmacion_enviada_en)
        self.assertEqual(self.turno.precio, Decimal("10000.00"))
        self.assertIn(time(9), horarios_disponibles(self.psicologo, self.lunes))
        profesional, paciente = mail.outbox
        self.assertEqual(profesional.to, [self.psicologo.email])
        self.assertEqual(
            profesional.subject,
            f"Marta Calendario cambió su turno del {self.lunes:%d/%m} 09:00 "
            f"al {self.lunes:%d/%m} 10:00",
        )
        self.assertEqual(paciente.to, [self.paciente.email])
        self.assertIn("10:00", paciente.subject)
        self.assertIn(django_settings.SITE_URL, paciente.body)

    def test_solo_cambiar_la_modalidad_en_el_mismo_horario(self):
        self._cambiar(hora="09:00", modalidad=Turno.MODALIDAD_VIRTUAL)
        self.turno.refresh_from_db()
        self.assertEqual((self.turno.hora, self.turno.modalidad), (time(9), "virtual"))
        mail.outbox.clear()
        r = self._cambiar(hora="09:00", modalidad=Turno.MODALIDAD_VIRTUAL)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "el mismo día, horario y modalidad")
        self.assertEqual(mail.outbox, [])

    def test_rechaza_horario_ocupado_bloqueado_retenido_y_pasado(self):
        otro = self._turno(self.lunes, time(10))
        r = self._cambiar(hora="10:00")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["form"].errors)
        with self.assertRaises(services_mod.TurnoNoDisponible):
            reprogramar_turno_paciente(self.turno, self.paciente, self.lunes, time(10), "virtual")
        otro.delete()

        self._bloqueo(_dt(self.lunes, time(10)), _dt(self.lunes, time(11)), motivo="Médico")
        with self.assertRaises(services_mod.TurnoNoDisponible):
            reprogramar_turno_paciente(self.turno, self.paciente, self.lunes, time(10), "virtual")
        Bloqueo.objects.all().delete()

        Turno.objects.create(
            fecha=self.lunes, hora=time(10), duracion_minutos=60, modalidad="virtual",
            estado=Turno.ESTADO_POR_VERIFICAR, precio=0, psicologo=self.psicologo,
            retenido_hasta=timezone.now() + timedelta(minutes=20),
            reserva_email="x@example.com",
        )
        with self.assertRaises(services_mod.TurnoNoDisponible):
            reprogramar_turno_paciente(self.turno, self.paciente, self.lunes, time(10), "virtual")

        ayer = timezone.localdate() - timedelta(days=1)
        with self.assertRaises(services_mod.TurnoNoDisponible):
            reprogramar_turno_paciente(self.turno, self.paciente, ayer, time(10), "virtual")
        # Fuera del horario de atención tampoco.
        with self.assertRaises(services_mod.TurnoNoDisponible):
            reprogramar_turno_paciente(self.turno, self.paciente, self.lunes, time(18), "virtual")
        self.turno.refresh_from_db()
        self.assertEqual((self.turno.fecha, self.turno.hora), (self.lunes, time(9)))
        self.assertEqual(mail.outbox, [])

    def test_el_nuevo_horario_tambien_debe_estar_fuera_del_limite(self):
        # Turno lejano; el nuevo horario (una semana antes) queda a 23 horas.
        antes = self.lunes - timedelta(days=7)
        nuevo = _dt(antes, time(9))
        with mock.patch("django.utils.timezone.now", return_value=nuevo - timedelta(hours=23)):
            self.assertNotIn(
                time(9),
                services_mod.horarios_para_reprogramar(self.turno).get(antes, []),
            )
            with self.assertRaises(services_mod.TurnoNoDisponible):
                reprogramar_turno_paciente(self.turno, self.paciente, antes, time(9), "virtual")
        with mock.patch("django.utils.timezone.now", return_value=nuevo - timedelta(hours=25)):
            turno = reprogramar_turno_paciente(self.turno, self.paciente, antes, time(9), "virtual")
        self.assertEqual((turno.fecha, turno.hora), (antes, time(9)))
        self.assertEqual((turno.fecha_anterior, turno.hora_anterior), (self.lunes, time(9)))

    def test_turno_de_serie_queda_como_excepcion(self):
        self.turno.delete()
        serie = self._crear(sesiones=3, hora=time(10)).serie
        primero = serie.turnos.order_by("fecha").first()
        self._cambiar(hora="09:00", turno=primero)
        primero.refresh_from_db()
        self.assertEqual(primero.hora, time(9))
        self.assertEqual(primero.serie, serie)
        self.assertEqual(serie.turnos.count(), 3)
        self.assertEqual(serie.turnos.filter(hora=time(10)).count(), 2)
        serie.refresh_from_db()
        self.assertTrue(serie.activa)
        self.assertIn("solo cambió esta sesión", mail.outbox[0].body)

    def test_usa_la_duracion_del_turno(self):
        # El profesional cambió la duración por defecto: el turno conserva la suya.
        Psicologo.objects.filter(pk=self.psicologo.pk).update(duracion_turno_minutos=30)
        r = self.client.get(self._url_cambiar(), {"fecha": self.lunes.isoformat()})
        self.assertEqual(r.context["horarios"], [time(9), time(10)])


class PermisosCambiosPacienteTests(_CambiosPacienteMixin, TestCase):
    def test_otro_paciente_anonimo_y_psicologo(self):
        urls = [self._url_cancelar(), self._url_cambiar()]
        datos = {"fecha": self.lunes.isoformat(), "hora": "10:00", "modalidad": "virtual"}
        self.client.force_login(self.paciente_ajeno)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(url, datos).status_code, 404)
        self.client.force_login(self.psicologo)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, datos).status_code, 403)
        self.client.logout()
        for url in urls:
            r = self.client.post(url, datos)
            self.assertEqual(r.status_code, 302)
            self.assertIn(reverse("usuarios:login"), r["Location"])
        self.turno.refresh_from_db()
        self.assertEqual((self.turno.hora, self.turno.estado), (time(9), Turno.ESTADO_PENDIENTE))
        self.assertEqual(mail.outbox, [])

    def test_servicio_rechaza_turno_ajeno(self):
        with self.assertRaises(Turno.DoesNotExist):
            cancelar_turno_paciente(self.turno, self.paciente_ajeno)
        with self.assertRaises(Turno.DoesNotExist):
            reprogramar_turno_paciente(self.turno, self.paciente_ajeno, self.lunes, time(10), "virtual")

    def test_link_no_puedo_ir_del_mail_no_aplica_el_limite(self):
        token = services_mod.generar_token_accion(self.turno, services_mod.ACCION_CANCELAR)
        url = reverse("turnos:responder_turno", args=[self.turno.pk, token])
        self.client.logout()
        with self._ahora_a(timedelta(hours=3)):
            self.client.post(url)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)


class ConfiguracionHorasLimiteTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("turnos:actualizar_configuracion_turnos")

    def _post(self, horas):
        datos = {"duracion_turno_minutos": 50, "precio_turno": "1000.00"}
        if horas is not None:
            datos["horas_limite_cambios"] = horas
        return self.client.post(self.url, datos)

    def test_default_y_formulario_en_horarios(self):
        self.assertEqual(self.psicologo.horas_limite_cambios, 24)
        r = self.client.get(reverse("turnos:horarios"))
        self.assertContains(r, 'name="horas_limite_cambios"')
        self.assertContains(r, 'value="24"')

    def test_acepta_0_y_168(self):
        for horas in (0, 168):
            self.assertRedirects(self._post(horas), reverse("turnos:horarios"))
            self.psicologo.refresh_from_db()
            self.assertEqual(self.psicologo.horas_limite_cambios, horas)

    def test_rechaza_fuera_de_rango(self):
        for horas in (-1, 169, "x"):
            r = self._post(horas)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.context["config_form"].errors.get("horas_limite_cambios"))
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.horas_limite_cambios, 24)
        self.assertFalse(ConfiguracionTurnosForm({
            "duracion_turno_minutos": 50, "precio_turno": "1", "horas_limite_cambios": 169,
        }).is_valid())

    def test_sin_el_campo_conserva_el_valor(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(horas_limite_cambios=48)
        self.assertRedirects(self._post(None), reverse("turnos:horarios"))
        self.psicologo.refresh_from_db()
        self.assertEqual(self.psicologo.horas_limite_cambios, 48)
        self.assertEqual(self.psicologo.duracion_turno_minutos, 50)

    def test_el_modelo_valida_el_tope(self):
        self.psicologo.horas_limite_cambios = 169
        with self.assertRaises(ValidationError) as contexto:
            self.psicologo.full_clean()
        self.assertIn("horas_limite_cambios", contexto.exception.message_dict)


class AvisoCancelacionDelProfesionalTests(_SeriesMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.psicologo)

    def _avisos(self):
        return [m for m in mail.outbox if m.to == [self.paciente.email]]

    def test_cambiar_estado_a_cancelado_avisa_una_vez(self):
        turno = self._turno(self.lunes, time(9))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:cambiar_estado_turno", args=[turno.pk]),
                             {"estado": "cancelado"})
        avisos = self._avisos()
        self.assertEqual(len(avisos), 1)
        self.assertEqual(
            avisos[0].subject, f"Ana Horarios canceló tu turno del {self.lunes:%d/%m} a las 09:00"
        )
        self.assertIn(django_settings.SITE_URL, avisos[0].body)
        # Volver a "cancelar" uno cancelado no repite el mail.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:cambiar_estado_turno", args=[turno.pk]),
                             {"estado": "cancelado"})
        self.assertEqual(len(self._avisos()), 1)

    def test_no_avisa_turnos_pasados_ni_realizados(self):
        pasado = self._turno(timezone.localdate() - timedelta(days=2), time(9))
        realizado = self._turno(self.lunes, time(10), estado=Turno.ESTADO_REALIZADO)
        with self.captureOnCommitCallbacks(execute=True):
            for turno in (pasado, realizado):
                self.client.post(reverse("turnos:cambiar_estado_turno", args=[turno.pk]),
                                 {"estado": "cancelado"})
        pasado2 = self._turno(timezone.localdate() - timedelta(days=3), time(9))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:eliminar_turno", args=[pasado2.pk]))
        self.assertEqual(mail.outbox, [])

    def test_eliminar_turno_futuro_activo_avisa(self):
        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        cancelado = self._turno(self.lunes, time(10), estado=Turno.ESTADO_CANCELADO)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:eliminar_turno", args=[cancelado.pk]))
        self.assertEqual(mail.outbox, [])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:eliminar_turno", args=[turno.pk]))
        self.assertFalse(Turno.objects.filter(pk=turno.pk).exists())
        self.assertEqual(len(self._avisos()), 1)
        self.assertIn("09:00", self._avisos()[0].body)

    def test_editar_a_cancelado_avisa(self):
        turno = self._turno(self.lunes, time(9))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:editar_turno", args=[turno.pk]), {
                "fecha": self.lunes.isoformat(), "hora": "09:00", "modalidad": "presencial",
                "estado": "cancelado", "precio": "10000.00",
            })
        self.assertEqual(len(self._avisos()), 1)

    def test_serie_un_solo_mail_resumen(self):
        serie = self._crear(sesiones=4).serie
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:cancelar_serie", args=[serie.pk]))
        avisos = self._avisos()
        self.assertEqual(len(avisos), 1)
        self.assertIn("canceló 4 turnos", avisos[0].subject)
        for turno in serie.turnos.all():
            self.assertIn(f"{turno.fecha:%Y}", avisos[0].body)
        self.assertEqual(avisos[0].body.count("a las 09:00 hs"), 4)

    def test_este_y_los_siguientes_y_solo_este(self):
        serie = self._crear(sesiones=4).serie
        turnos = list(serie.turnos.order_by("fecha"))
        mail.outbox.clear()
        url = reverse("turnos:cancelar_turnos_serie", args=[turnos[2].pk])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"alcance": "siguientes"})
        self.assertEqual(len(self._avisos()), 1)
        self.assertIn("canceló 2 turnos", self._avisos()[0].subject)
        mail.outbox.clear()
        url = reverse("turnos:cancelar_turnos_serie", args=[turnos[0].pk])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"alcance": "solo"})
        self.assertEqual(len(self._avisos()), 1)
        self.assertIn("canceló tu turno", self._avisos()[0].subject)

    def test_paciente_inactivo_no_recibe_mail(self):
        Persona.objects.filter(pk=self.paciente.pk).update(is_active=False)
        turno = self._turno(self.lunes, time(9))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:cambiar_estado_turno", args=[turno.pk]),
                             {"estado": "cancelado"})
        self.assertEqual(mail.outbox, [])

    def test_pagina_de_confirmacion_dice_que_se_avisa(self):
        serie = self._crear(sesiones=2).serie
        r = self.client.get(reverse("turnos:cancelar_serie", args=[serie.pk]))
        self.assertContains(r, "Le avisamos al paciente con un solo mail")


class AjustesRevisionTandaCTests(_SeriesMixin, TestCase):
    def test_cancelar_solo_este_no_toca_realizados_ni_pasados(self):
        serie = self._crear(sesiones=3).serie
        realizado = serie.turnos.order_by("fecha").first()
        realizado.estado = Turno.ESTADO_REALIZADO
        realizado.save()
        pasado = Turno.objects.create(
            fecha=timezone.localdate() - timedelta(days=7), hora=time(9),
            duracion_minutos=60, modalidad="presencial", estado=Turno.ESTADO_PENDIENTE,
            precio=1, paciente=self.paciente, psicologo=self.psicologo, serie=serie,
        )
        self.client.force_login(self.psicologo)
        for turno in (realizado, pasado):
            with self.captureOnCommitCallbacks(execute=True):
                r = self.client.post(
                    reverse("turnos:cancelar_turnos_serie", args=[turno.pk]),
                    {"alcance": "solo"}, follow=True,
                )
            self.assertContains(r, "no se puede cancelar")
        realizado.refresh_from_db()
        pasado.refresh_from_db()
        self.assertEqual(realizado.estado, Turno.ESTADO_REALIZADO)
        self.assertEqual(pasado.estado, Turno.ESTADO_PENDIENTE)
        self.assertEqual(mail.outbox, [])

    def test_post_con_fechas_extra_no_las_crea(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        prev = self.client.post(url, self._post())
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        extras = [
            (self.lunes + timedelta(weeks=10)).isoformat(),
            (self.lunes + timedelta(days=1)).isoformat(),
            "no-es-fecha",
        ]
        self.client.post(url, self._post(confirmar_serie="1", fechas=fechas + extras))
        serie = Serie.objects.get()
        self.assertEqual(
            sorted(serie.turnos.values_list("fecha", flat=True)),
            [self.lunes + timedelta(weeks=i) for i in range(4)],
        )

    def test_extension_de_serie_mensual_dia_31(self):
        hoy = timezone.localdate()
        inicio = hoy + timedelta(days=2)
        while inicio.day != 31:
            inicio += timedelta(days=1)
        serie = self._crear(
            fecha=inicio, hora=time(18), repetir="mensual", termina="nunca", sesiones=None
        ).serie
        despues = hoy + timedelta(days=120)
        extender_series(hoy=despues)
        esperadas = fechas_de_serie("mensual", inicio, horizonte_series(despues))
        fechas = sorted(serie.turnos.values_list("fecha", flat=True))
        self.assertEqual(fechas, esperadas)
        self.assertGreater(len(fechas), 6)
        for fecha in fechas:
            ultimo = calendario_mod.monthrange(fecha.year, fecha.month)[1]
            self.assertEqual(fecha.day, min(31, ultimo))
        # Después de un mes corto vuelve al 31 (no se corre).
        self.assertTrue(any(f.day < 31 for f in fechas))
        corto = next(i for i, f in enumerate(fechas) if f.day < 31)
        self.assertTrue(any(f.day == 31 for f in fechas[corto + 1:]))

    def test_cancelar_desde_fecha_futura_y_extender_no_regenera(self):
        serie = self._crear(termina="nunca", sesiones=None).serie
        desde = serie.turnos.order_by("fecha")[2].fecha
        _serie, cancelados = cancelar_serie(serie, desde=desde)
        self.assertTrue(cancelados)
        serie.refresh_from_db()
        self.assertTrue(serie.activa)
        self.assertEqual(serie.fecha_fin, desde - timedelta(days=1))
        resumen = extender_series(hoy=timezone.localdate() + timedelta(days=35))
        self.assertEqual(resumen.creados, 0)
        self.assertFalse(
            serie.turnos.filter(fecha__gte=desde).exclude(estado=Turno.ESTADO_CANCELADO).exists()
        )
        self.assertEqual(serie.turnos.filter(fecha__lt=desde).count(), 2)

    def test_fechas_absurdas_son_error_de_formulario(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:crear_turno")
        r = self.client.post(url, self._post(termina="fecha", sesiones=None, fecha_fin="9999-12-31"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["form"].errors.get("fecha_fin"))
        r = self.client.post(url, self._post(fecha="9999-12-01", repetir="mensual"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["form"].errors.get("fecha"))
        r = self.client.post(url, self._post(fecha="9999-12-31", hora="23:30", repetir="no"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["form"].errors.get("fecha"))
        maxima = fecha_maxima_serie()
        r = self.client.post(url, self._post(
            termina="fecha", sesiones=None, fecha_fin=(maxima + timedelta(days=1)).isoformat()
        ))
        self.assertIn("como máximo 5 años", str(r.context["form"].errors["fecha_fin"]))
        self.assertEqual(Turno.objects.count(), 0)
        self.assertEqual(Serie.objects.count(), 0)

    def test_planificar_y_crear_serie_sin_overflow(self):
        with self.assertRaises(ValueError):
            planificar_serie("mensual", date(9999, 12, 1), "sesiones", sesiones=3)
        with self.assertRaises(ValueError):
            planificar_serie("semanal", self.lunes, "fecha", fecha_fin=date(9999, 12, 31))
        # Sin ninguna sesión entre las fechas.
        with self.assertRaises(ValueError):
            planificar_serie("semanal", self.lunes, "fecha", fecha_fin=self.lunes - timedelta(days=1))
        with self.assertRaises(SerieInvalida):
            self._crear(termina="fecha", sesiones=None, fecha_fin=self.lunes - timedelta(days=1))
        with self.assertRaises(SerieInvalida):
            self._crear(fecha=date(9999, 12, 1))
        self.assertEqual(Serie.objects.count(), 0)


class VerificacionGetRevalidaPacienteTests(_AgendaPublicaMixin, TestCase):
    def setUp(self):
        self._configurar_agenda()

    _reservar_con = ReservaSoloConEmailTests._reservar_con
    _link_verificacion = ReservaSoloConEmailTests._link_verificacion

    def _retener(self):
        self._reservar_con(self.paciente_ajeno.email)
        retencion = Turno.objects.get(estado=Turno.ESTADO_POR_VERIFICAR)
        return retencion, self._link_verificacion()

    def test_get_con_paciente_desactivado_muestra_el_mensaje_generico(self):
        retencion, link = self._retener()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(is_active=False)
        r = self.client.get(link)
        self.assertContains(r, servicios.MENSAJE_EMAIL_NO_UTILIZABLE)
        self.assertNotContains(r, "Confirmar reserva")
        self.assertNotContains(r, "09:00 hs con")  # sin los datos del turno
        # El GET no escribe: la retención sigue (la borra el POST o vence).
        self.assertTrue(Turno.objects.filter(pk=retencion.pk).exists())

    def test_get_con_email_cambiado_muestra_el_mensaje_generico(self):
        _retencion, link = self._retener()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(email="otro.mail@example.com")
        r = self.client.get(link)
        self.assertContains(r, servicios.MENSAJE_EMAIL_NO_UTILIZABLE)
        self.assertNotContains(r, "Confirmar reserva")

    def test_get_sin_cambios_ofrece_confirmar(self):
        _retencion, link = self._retener()
        r = self.client.get(link)
        self.assertContains(r, "Confirmar reserva")


class LinkGestionarMiTurnoEnMailsTests(_CambiosPacienteMixin, TestCase):
    def test_reconfirmacion_y_reserva_tienen_link_a_mis_turnos(self):
        from .notificaciones import avisar_reserva_publica, enviar_reconfirmacion

        url = f"{django_settings.SITE_URL}{reverse('turnos:agenda')}"
        enviar_reconfirmacion(self.turno)
        texto = mail.outbox[-1].body
        html = mail.outbox[-1].alternatives[0][0]
        self.assertIn("Gestionar mi turno", texto)
        self.assertIn(url, texto)
        self.assertIn(f'href="{url}"', html)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            avisar_reserva_publica(self.turno)
        paciente = next(m for m in mail.outbox if m.to == [self.paciente.email])
        self.assertIn("Gestionar mi turno", paciente.body)
        self.assertIn(url, paciente.body)


# --- Tanda E: ajustes de la revisión de la tanda D ---


class AjustesRevisionTandaDTests(_CambiosPacienteMixin, TestCase):
    def _datos_edicion(self, estado="cancelado"):
        return {
            "fecha": self.lunes.isoformat(), "hora": "09:00", "modalidad": "presencial",
            "estado": estado, "precio": "10000.00",
        }

    def test_editar_a_cancelado_no_avisa_si_el_paciente_ya_lo_cancelo(self):
        # El paciente cancela mientras el profesional tiene abierta la edición:
        # el estado previo se lee bajo el lock, justo antes de guardar.
        original = services_mod.guardar_turno_con_paciente

        def paciente_cancela_antes(*args, **kwargs):
            Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CANCELADO)
            return original(*args, **kwargs)

        self.client.force_login(self.psicologo)
        with mock.patch(
            "turnos.views.guardar_turno_con_paciente", side_effect=paciente_cancela_antes
        ):
            with self.captureOnCommitCallbacks(execute=True):
                r = self.client.post(
                    reverse("turnos:editar_turno", args=[self.turno.pk]),
                    self._datos_edicion(),
                )
        self.assertEqual(r.status_code, 302)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(mail.outbox, [])

    def test_editar_a_cancelado_un_turno_activo_sigue_avisando(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("turnos:editar_turno", args=[self.turno.pk]), self._datos_edicion()
            )
        self.assertEqual([m.to for m in mail.outbox], [[self.paciente.email]])

    def test_servicio_devuelve_el_estado_leido_bajo_el_lock(self):
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CONFIRMADO)
        turno = services_mod.guardar_turno_con_paciente(
            self.psicologo,
            {"fecha": self.lunes, "hora": time(9), "modalidad": "presencial",
             "estado": Turno.ESTADO_CANCELADO, "precio": Decimal("1")},
            instancia=self.turno,  # cargado como pendiente
        )
        self.assertEqual(turno.estado_anterior, Turno.ESTADO_CONFIRMADO)

    def test_reprogramar_get_con_profesional_inactivo_redirige(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(is_active=False)
        r = self.client.get(self._url_cambiar())
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        self.assertEqual(
            [m.message for m in get_messages(r.wsgi_request)],
            [services_mod.MENSAJE_PROFESIONAL_SIN_RESERVAS],
        )
        r = self._cambiar(hora="10:00")
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.hora, time(9))
        self.assertEqual(mail.outbox, [])

    def test_cancelar_sigue_permitido_con_profesional_inactivo(self):
        Psicologo.objects.filter(pk=self.psicologo.pk).update(is_active=False)
        r = self.client.get(self._url_cancelar())
        self.assertTemplateUsed(r, "turnos/paciente_cancelar_turno.html")
        self._cancelar()
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)


# ---------------------------------------------------------------------------
# Tanda F: selects de hora en los tramos y navegación del calendario sin
# recargar (regiones marcadas para el swap de calendario.js).
# ---------------------------------------------------------------------------
from .forms import FIN_DEL_DIA_HORARIO, GRILLA_HORARIO, HorarioForm  # noqa: E402


class HorarioSelectsTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)

    def _opciones(self, html, nombre):
        select = re.search(
            rf'<select name="{nombre}"[^>]*>(.*?)</select>', html, re.S
        )
        self.assertIsNotNone(select, f"no hay <select> para {nombre}")
        return re.findall(r'<option value="([^"]*)"( selected)?>([^<]*)</option>', select.group(1))

    def test_grilla_cada_30_minutos(self):
        self.assertEqual(len(GRILLA_HORARIO), 48)
        self.assertEqual(GRILLA_HORARIO[:3], ("00:00", "00:30", "01:00"))
        self.assertEqual(GRILLA_HORARIO[-1], "23:30")

    def test_alta_muestra_selects_con_valores_por_defecto(self):
        html = self.client.get(reverse("turnos:horarios")).content.decode()
        self.assertNotIn('type="time" name="horaInicio"', html)
        esperadas = {
            "horaInicio": list(GRILLA_HORARIO),
            "horaFin": [*GRILLA_HORARIO, FIN_DEL_DIA_HORARIO],
        }
        for nombre, defecto in (("horaInicio", "09:00"), ("horaFin", "13:00")):
            opciones = self._opciones(html, nombre)
            self.assertEqual([valor for valor, _, _ in opciones], esperadas[nombre])
            self.assertTrue(all(valor == texto for valor, _, texto in opciones))
            self.assertEqual([valor for valor, sel, _ in opciones if sel], [defecto])

    def test_editar_tramo_fuera_de_grilla_conserva_el_valor(self):
        horario = Horario.objects.create(
            dia_semana=Horario.LUNES, horaInicio=time(9, 15), horaFin=time(12, 45),
            psicologo=self.psicologo,
        )
        url = reverse("turnos:editar_horario", args=[horario.pk])
        html = self.client.get(url).content.decode()
        for nombre, valor, cantidad in (("horaInicio", "09:15", 49), ("horaFin", "12:45", 50)):
            opciones = self._opciones(html, nombre)
            valores = [v for v, _, _ in opciones]
            self.assertEqual(len(valores), cantidad)
            self.assertEqual(valores, sorted(valores))
            self.assertEqual([v for v, sel, _ in opciones if sel], [valor])

        # Guardar sin tocar las horas no las altera.
        self.assertRedirects(
            self.client.post(
                url, {"dia_semana": Horario.MARTES, "horaInicio": "09:15", "horaFin": "12:45"}
            ),
            reverse("turnos:horarios"),
        )
        horario.refresh_from_db()
        self.assertEqual(
            (horario.dia_semana, horario.horaInicio, horario.horaFin),
            (Horario.MARTES, time(9, 15), time(12, 45)),
        )

    def test_editar_tramo_en_grilla_no_agrega_opciones(self):
        horario = Horario.objects.create(
            dia_semana=Horario.LUNES, horaInicio=time(8, 30), horaFin=time(12),
            psicologo=self.psicologo,
        )
        form = HorarioForm(instance=horario, psicologo=self.psicologo)
        self.assertEqual(len(form.fields["horaInicio"].widget.choices), 48)
        html = str(form["horaInicio"])
        self.assertIn('<option value="08:30" selected>08:30</option>', html)
        self.assertNotIn('<option value="09:00" selected>', html)

    def test_post_valido_crea_el_tramo(self):
        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": Horario.VIERNES, "horaInicio": "14:30", "horaFin": "18:00"},
        )
        self.assertRedirects(response, reverse("turnos:horarios"))
        horario = Horario.objects.get(psicologo=self.psicologo)
        self.assertEqual((horario.horaInicio, horario.horaFin), (time(14, 30), time(18)))

    def test_servidor_sigue_validando_y_reofrece_el_valor_enviado(self):
        # Inicio posterior al fin: error del modelo, como con el input time.
        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": Horario.LUNES, "horaInicio": "13:00", "horaFin": "09:00"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFormError(
            response.context["form"], "horaFin",
            "La hora de fin debe ser posterior a la de inicio.",
        )
        # Un valor enviado fuera de la grilla (p. ej. 10:10) se acepta como
        # hora válida y, si el form vuelve con errores, sigue seleccionado.
        Horario.objects.create(
            dia_semana=Horario.LUNES, horaInicio=time(9), horaFin=time(12),
            psicologo=self.psicologo,
        )
        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": Horario.LUNES, "horaInicio": "10:10", "horaFin": "14:00"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("se superpone", str(response.context["form"].non_field_errors()))
        opciones = self._opciones(response.content.decode(), "horaInicio")
        self.assertEqual([v for v, sel, _ in opciones if sel], ["10:10"])
        self.assertEqual(Horario.objects.filter(psicologo=self.psicologo).count(), 1)

        # Hora inválida: error de campo, sin opción extra.
        form = HorarioForm(
            {"dia_semana": Horario.MARTES, "horaInicio": "nope", "horaFin": "12:00"},
            psicologo=self.psicologo,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("horaInicio", form.errors)
        self.assertEqual(len(form.fields["horaInicio"].widget.choices), 48)

    def test_hasta_ofrece_fin_del_dia_solo_en_hora_fin(self):
        form = HorarioForm(psicologo=self.psicologo)
        fin = [valor for valor, _ in form.fields["horaFin"].widget.choices]
        inicio = [valor for valor, _ in form.fields["horaInicio"].widget.choices]
        self.assertEqual(fin[-1], "23:59")
        self.assertEqual(len(fin), 49)
        self.assertNotIn("23:59", inicio)

        # Editar un tramo que ya termina a las 23:59 no duplica la opción.
        horario = Horario.objects.create(
            dia_semana=Horario.LUNES, horaInicio=time(22), horaFin=time(23, 59),
            psicologo=self.psicologo,
        )
        html = self.client.get(
            reverse("turnos:editar_horario", args=[horario.pk])
        ).content.decode()
        opciones = self._opciones(html, "horaFin")
        self.assertEqual(len(opciones), 49)
        self.assertEqual([v for v, sel, _ in opciones if sel], ["23:59"])

    def test_tramo_hasta_fin_del_dia_se_crea_y_ofrece_los_slots_que_entran(self):
        response = self.client.post(
            reverse("turnos:horarios"),
            {"dia_semana": self.lunes.weekday(), "horaInicio": "20:00", "horaFin": "23:59"},
        )
        self.assertRedirects(response, reverse("turnos:horarios"))
        horario = Horario.objects.get(psicologo=self.psicologo)
        self.assertEqual((horario.horaInicio, horario.horaFin), (time(20), time(23, 59)))

        # 60 minutos: el turno de las 23:00 terminaría a las 24:00 > 23:59.
        self.psicologo.duracion_turno_minutos = 60
        self.psicologo.save(update_fields=["duracion_turno_minutos"])
        libres = disponibilidad_en_rango(self.psicologo, self.lunes, self.lunes)[self.lunes]
        self.assertEqual(libres, [time(20), time(21), time(22)])
        # 30 minutos: el último que entra es 23:00-23:30.
        self.psicologo.duracion_turno_minutos = 30
        self.psicologo.save(update_fields=["duracion_turno_minutos"])
        libres = disponibilidad_en_rango(self.psicologo, self.lunes, self.lunes)[self.lunes]
        self.assertEqual(libres[0], time(20))
        self.assertEqual(libres[-1], time(23))
        self.assertEqual(len(libres), 7)

        # Calendario semanal: la grilla llega hasta medianoche y la última
        # media hora figura en horario de atención.
        semana = construir_semana(self.psicologo, self.lunes)
        self.assertEqual(semana["rango_inicio"], time(20))
        self.assertEqual(semana["horas"][-1], time(23, 30))
        dia = semana["dias"][self.lunes.weekday()]
        self.assertFalse(dia["cerrado"])
        self.assertTrue(all(slot["en_atencion"] for slot in dia["slots"]))
        self.assertEqual(len(dia["atencion"]), 1)
        self.assertEqual(
            self.client.get(reverse("turnos:calendario"), {"fecha": self.lunes.isoformat()}).status_code,
            200,
        )


class CalendarioNavegacionSinRecargaTests(_PsicologoYPacienteMixin, TestCase):
    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("turnos:calendario")

    def test_vista_responde_con_los_mismos_params(self):
        fecha = self.lunes.isoformat()
        for params in (
            {},
            {"vista": "semana", "fecha": fecha},
            {"vista": "mes", "fecha": fecha},
            {"vista": "mes", "fecha": fecha, "cancelados": "0"},
        ):
            response = self.client.get(self.url, params)
            self.assertEqual(response.status_code, 200, params)
            self.assertTemplateUsed(response, "turnos/calendario.html")
        response = self.client.get(self.url, {"vista": "mes", "fecha": fecha, "cancelados": "0"})
        self.assertEqual(response.context["cal"]["vista"], "mes")
        self.assertFalse(response.context["mostrar_cancelados"])

    def test_regiones_y_links_marcados_para_el_swap(self):
        fecha = self.lunes.isoformat()
        response = self.client.get(self.url, {"vista": "mes", "fecha": fecha, "cancelados": "0"})
        html = response.content.decode()
        self.assertEqual(html.count('data-cal-region="calendario"'), 1)
        self.assertEqual(html.count('data-cal-region="acciones"'), 1)
        self.assertIn('<section class="card cal" data-cal-region="calendario">', html)
        self.assertIn('id="cal-titulo" tabindex="-1"', html)
        for nav in ("anterior", "hoy", "siguiente", "semana", "mes", "cancelados", "dia"):
            self.assertIn(f'data-cal-nav="{nav}"', html, nav)
        self.assertIn("js/calendario.js", html)

        # Las acciones del header (dentro de la región) llevan la URL actual.
        acciones = re.search(
            r'data-cal-region="acciones">(.*?)</div>', html, re.S
        ).group(1)
        self.assertIn(f"fecha={fecha}", acciones)
        self.assertIn("next=", acciones)
        self.assertIn("vista%3Dmes", acciones)
        self.assertIn("cancelados%3D0", acciones)

        # Los links de navegación solo cambian query params de la misma vista.
        for href in re.findall(r'data-cal-nav="[^"]+" href="([^"]+)"', html):
            self.assertTrue(href.startswith("?vista="), href)


class ObrasSocialesProfesionalTests(_PsicologoYPacienteMixin, TestCase):
    """Obras sociales propias de cada psicólogo y etiquetas de sus pacientes."""

    def setUp(self):
        self._crear_actores()
        self.url = reverse("turnos:pacientes")
        # Paciente compartida: se atiende con los dos profesionales.
        self.compartida = Paciente.objects.create_user(
            username="compartida",
            email="compartida@example.com",
            first_name="Sara",
            last_name="Compartida",
            password="ClaveSegura123!",
            dni="51000009",
            telefono="1133445588",
        )
        self.psicologo.pacientes.add(self.compartida)
        self.otro_psicologo.pacientes.add(self.compartida)

    def _os(self, nombre, psicologo=None):
        return services_mod.crear_obra_social(psicologo or self.psicologo, nombre)

    def _etiqueta(self, paciente, psicologo=None):
        ficha = FichaPaciente.objects.filter(
            psicologo=psicologo or self.psicologo, paciente=paciente
        ).select_related("obra_social").first()
        return ficha.obra_social if ficha else None

    # --- Alta, duplicado, renombre, eliminación ---

    def test_alta_normaliza_y_rechaza_duplicado_ignorando_mayusculas_y_espacios(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, {"nombre": "  Obra   Social  Docentes "})
        self.assertRedirects(response, self.url)
        obra = ObraSocialProfesional.objects.get(psicologo=self.psicologo)
        self.assertEqual(obra.nombre, "Obra Social Docentes")

        for repetido in ("obra social docentes", "OBRA  SOCIAL DOCENTES", " Obra Social Docentes"):
            response = self.client.post(self.url, {"nombre": repetido})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Ya tenés una obra social con ese nombre.")
        with self.assertRaises(services_mod.ObraSocialInvalida):
            self._os("OBRA SOCIAL docentes")
        self.assertEqual(ObraSocialProfesional.objects.filter(psicologo=self.psicologo).count(), 1)

        response = self.client.post(self.url, {"nombre": "   "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(ObraSocialProfesional.objects.count(), 1)

    def test_unique_en_la_base_por_psicologo(self):
        self._os("OSDE")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ObraSocialProfesional.objects.create(psicologo=self.psicologo, nombre=" osde ")
        # Otro profesional puede tener una con el mismo nombre.
        self._os("OSDE", self.otro_psicologo)
        self.assertEqual(ObraSocialProfesional.objects.count(), 2)

    def test_renombrar(self):
        osde = self._os("OSDE")
        ioma = self._os("IOMA")
        self.client.force_login(self.psicologo)
        url = reverse("turnos:renombrar_obra_social", args=[osde.pk])

        response = self.client.post(url, {"nombre": " OSDE   210 ", "next": f"{self.url}?q=x"})
        self.assertRedirects(response, f"{self.url}?q=x", fetch_redirect_response=False)
        osde.refresh_from_db()
        self.assertEqual(osde.nombre, "OSDE 210")

        # Cambiar solo mayúsculas de la propia está permitido.
        self.client.post(url, {"nombre": "osde 210"})
        osde.refresh_from_db()
        self.assertEqual(osde.nombre, "osde 210")

        # Chocar con otra propia no.
        response = self.client.post(url, {"nombre": "ioma"}, follow=True)
        self.assertContains(response, "Ya tenés una obra social con ese nombre.")
        osde.refresh_from_db()
        self.assertEqual(osde.nombre, "osde 210")
        ioma.refresh_from_db()
        self.assertEqual(ioma.nombre, "IOMA")

    def test_eliminar_deja_a_los_pacientes_sin_obra_social(self):
        osde = self._os("OSDE")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        services_mod.asignar_obra_social_paciente(self.psicologo, self.compartida, osde)
        self.client.force_login(self.psicologo)

        response = self.client.post(
            reverse("turnos:eliminar_obra_social", args=[osde.pk]), follow=True
        )
        self.assertContains(response, "2 pacientes quedaron sin obra social.")
        self.assertFalse(ObraSocialProfesional.objects.filter(pk=osde.pk).exists())
        self.assertIsNone(self._etiqueta(self.paciente))
        self.assertIsNone(self._etiqueta(self.compartida))
        self.assertEqual(
            services_mod.conteo_pacientes_por_obra_social(self.psicologo)["sin_obra_social"], 2
        )

    def test_eliminar_requiere_post(self):
        osde = self._os("OSDE")
        self.client.force_login(self.psicologo)
        response = self.client.get(reverse("turnos:eliminar_obra_social", args=[osde.pk]))
        self.assertEqual(response.status_code, 405)
        self.assertTrue(ObraSocialProfesional.objects.filter(pk=osde.pk).exists())

    # --- Etiquetas ---

    def test_etiquetas_independientes_entre_psicologos(self):
        osde = self._os("OSDE")
        galeno = self._os("Galeno", self.otro_psicologo)
        services_mod.asignar_obra_social_paciente(self.psicologo, self.compartida, osde)
        services_mod.asignar_obra_social_paciente(self.otro_psicologo, self.compartida, galeno)
        self.assertEqual(self._etiqueta(self.compartida), osde)
        self.assertEqual(self._etiqueta(self.compartida, self.otro_psicologo), galeno)

        # Quitarla en uno no toca la del otro.
        self.client.force_login(self.psicologo)
        self.client.post(
            reverse("turnos:asignar_obra_social_paciente", args=[self.compartida.pk]),
            {"obra_social": ""},
        )
        self.assertIsNone(self._etiqueta(self.compartida))
        self.assertEqual(self._etiqueta(self.compartida, self.otro_psicologo), galeno)

    def test_asignar_por_post_preserva_filtros(self):
        osde = self._os("OSDE")
        self.client.force_login(self.psicologo)
        siguiente = f"{self.url}?os=sin&q=marta"
        response = self.client.post(
            reverse("turnos:asignar_obra_social_paciente", args=[self.paciente.pk]),
            {"obra_social": osde.pk, "next": siguiente},
        )
        self.assertRedirects(response, siguiente, fetch_redirect_response=False)
        self.assertEqual(self._etiqueta(self.paciente), osde)
        # Un next externo se ignora.
        response = self.client.post(
            reverse("turnos:asignar_obra_social_paciente", args=[self.paciente.pk]),
            {"obra_social": "", "next": "https://malicioso.example.com/"},
        )
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertIsNone(self._etiqueta(self.paciente))

    def test_no_puede_usar_la_obra_social_de_otro_psicologo(self):
        ajena = self._os("Galeno", self.otro_psicologo)
        with self.assertRaises(services_mod.ObraSocialNoDisponible):
            services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, ajena)
        self.assertFalse(FichaPaciente.objects.filter(obra_social=ajena).exists())

        ficha = FichaPaciente(psicologo=self.psicologo, paciente=self.paciente, obra_social=ajena)
        with self.assertRaises(ValidationError):
            ficha.clean()

        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:asignar_obra_social_paciente", args=[self.paciente.pk]),
            {"obra_social": ajena.pk},
            follow=True,
        )
        self.assertContains(response, "Esa obra social no existe o no es una de las tuyas.")
        self.assertFalse(FichaPaciente.objects.filter(obra_social=ajena).exists())

    def test_no_puede_ver_renombrar_ni_borrar_obras_sociales_ajenas(self):
        ajena = self._os("Galeno", self.otro_psicologo)
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertNotContains(response, "Galeno")
        self.assertEqual(
            self.client.post(
                reverse("turnos:renombrar_obra_social", args=[ajena.pk]), {"nombre": "X"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(reverse("turnos:eliminar_obra_social", args=[ajena.pk])).status_code,
            404,
        )
        ajena.refresh_from_db()
        self.assertEqual(ajena.nombre, "Galeno")
        # El filtro por una obra social ajena se ignora.
        response = self.client.get(self.url, {"os": ajena.pk})
        self.assertEqual(response.context["obra_social_filtro"], "")

    def test_no_puede_etiquetar_paciente_ajeno(self):
        osde = self._os("OSDE")
        with self.assertRaises(services_mod.PacienteFueraDeCartera):
            services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente_ajeno, osde)
        self.client.force_login(self.psicologo)
        response = self.client.post(
            reverse("turnos:asignar_obra_social_paciente", args=[self.paciente_ajeno.pk]),
            {"obra_social": osde.pk},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(FichaPaciente.objects.filter(paciente=self.paciente_ajeno).exists())
        self.assertNotContains(self.client.get(self.url), "ajeno@example.com")

    def test_paciente_con_turno_aunque_ya_no_este_en_cartera(self):
        self._turno(self.lunes, time(10))
        self.psicologo.pacientes.remove(self.paciente)
        self.assertTrue(
            services_mod.pacientes_del_psicologo(self.psicologo).filter(pk=self.paciente.pk).exists()
        )
        osde = self._os("OSDE")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        self.assertEqual(self._etiqueta(self.paciente), osde)

    # --- Conteos, filtro y búsqueda ---

    def test_conteos_por_obra_social_incluye_sin_obra_social(self):
        osde = self._os("OSDE")
        self._os("IOMA")
        self._os("Particular")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        services_mod.asignar_obra_social_paciente(self.psicologo, self.compartida, osde)
        tercero = Paciente.objects.create_user(
            username="tercero", email="tercero@example.com", password="x", telefono="1"
        )
        self.psicologo.pacientes.add(tercero)
        # La etiqueta que le puso el otro profesional no cuenta acá.
        galeno = self._os("Galeno", self.otro_psicologo)
        services_mod.asignar_obra_social_paciente(self.otro_psicologo, self.compartida, galeno)

        conteo = services_mod.conteo_pacientes_por_obra_social(self.psicologo)
        self.assertEqual(conteo["total"], 3)
        self.assertEqual(conteo["sin_obra_social"], 1)
        self.assertEqual(
            {o.nombre: o.cantidad for o in conteo["obras_sociales"]},
            {"OSDE": 2, "IOMA": 0, "Particular": 0},
        )

        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertEqual(response.context["conteo"]["total"], 3)
        self.assertContains(response, f'href="?os={osde.pk}"')
        self.assertContains(response, 'href="?os=sin"')

    def test_filtro_por_obra_social_y_sin_obra_social(self):
        osde = self._os("OSDE")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        self.client.force_login(self.psicologo)

        response = self.client.get(self.url, {"os": osde.pk})
        self.assertEqual(list(response.context["pacientes"]), [self.paciente])
        response = self.client.get(self.url, {"os": "sin"})
        self.assertEqual(list(response.context["pacientes"]), [self.compartida])
        response = self.client.get(self.url, {"os": "cualquiera"})
        self.assertEqual(response.context["obra_social_filtro"], "")
        self.assertEqual(len(response.context["pacientes"]), 2)

    def test_busqueda_por_nombre_apellido_email_y_dni(self):
        datos = services_mod.listar_pacientes_psicologo
        self.assertEqual(list(datos(self.psicologo, busqueda="marta")["pacientes"]), [self.paciente])
        self.assertEqual(list(datos(self.psicologo, busqueda="Compartida")["pacientes"]), [self.compartida])
        self.assertEqual(list(datos(self.psicologo, busqueda="sara compartida")["pacientes"]), [self.compartida])
        self.assertEqual(list(datos(self.psicologo, busqueda="paciente.cal@")["pacientes"]), [self.paciente])
        self.assertEqual(list(datos(self.psicologo, busqueda="51.000.003")["pacientes"]), [self.paciente])
        self.assertEqual(list(datos(self.psicologo, busqueda="Ajeno")["pacientes"]), [])

    def test_lista_de_pacientes_sin_n_mas_1(self):
        osde = self._os("OSDE")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        self.client.force_login(self.psicologo)
        base = self._consultas(self.url)
        for i in range(5):
            p = Paciente.objects.create_user(
                username=f"p{i}", email=f"p{i}@example.com", password="x", telefono="1"
            )
            self.psicologo.pacientes.add(p)
            services_mod.asignar_obra_social_paciente(self.psicologo, p, osde)
        self.assertEqual(self._consultas(self.url), base)

    # --- Permisos ---

    def test_paciente_y_anonimo_no_acceden(self):
        osde = self._os("OSDE")
        urls_post = [
            (self.url, {"nombre": "X"}),
            (reverse("turnos:asignar_obra_social_paciente", args=[self.paciente.pk]), {"obra_social": osde.pk}),
            (reverse("turnos:renombrar_obra_social", args=[osde.pk]), {"nombre": "X"}),
            (reverse("turnos:eliminar_obra_social", args=[osde.pk]), {}),
        ]
        response = self.client.get(self.url)
        self.assertRedirects(response, f"{reverse('usuarios:login')}?next={self.url}")
        for url, data in urls_post:
            self.assertEqual(self.client.post(url, data).status_code, 302)

        self.client.force_login(self.paciente)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        for url, data in urls_post:
            self.assertEqual(self.client.post(url, data).status_code, 403)
        osde.refresh_from_db()
        self.assertEqual(osde.nombre, "OSDE")
        self.assertEqual(ObraSocialProfesional.objects.count(), 1)
        self.assertFalse(FichaPaciente.objects.exists())

    def test_tab_pacientes_en_la_navegacion(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        contenido = response.content.decode()
        self.assertRegex(
            contenido,
            r'section-tabs__item--active" aria-current="page">.*?<span class="sidebar__texto">Pacientes</span>',
        )
        self.assertLess(contenido.index(">Pacientes</span>"), contenido.index(">Mi perfil</span>"))

    def test_barra_lateral_con_notas_clinicas_y_plan(self):
        self.client.force_login(self.psicologo)
        contenido = self.client.get(self.url).content.decode()
        # La barra va una sola vez, en el bloque sidebar (no repetida en el contenido).
        self.assertEqual(contenido.count('aria-label="Secciones del panel"'), 1)
        tabs = re.findall(r'href="([^"]+)" class="section-tabs__item', contenido)
        self.assertEqual(
            tabs[tabs.index(reverse("turnos:pacientes")) + 1], reverse("historia:indice")
        )
        self.assertEqual(tabs[tabs.index(reverse("historia:indice")) + 1], reverse("pagos:panel"))
        self.assertEqual(
            tabs[tabs.index(reverse("pagos:configuracion_cobro")) + 1], reverse("planes:planes")
        )
        self.assertIn('<span class="sidebar__texto">Notas clínicas</span>', contenido)
        self.assertIn('<span class="sidebar__texto">Plan</span>', contenido)

    # --- La Lista (agenda) muestra la etiqueta ---

    def test_la_lista_muestra_la_etiqueta_del_psicologo_logueado(self):
        osde = self._os("OSDE")
        galeno = self._os("Galeno", self.otro_psicologo)
        services_mod.asignar_obra_social_paciente(self.psicologo, self.compartida, osde)
        services_mod.asignar_obra_social_paciente(self.otro_psicologo, self.compartida, galeno)
        self._turno(self.lunes, time(10), paciente=self.compartida)
        self._turno(self.lunes, time(11), paciente=self.paciente)

        self.client.force_login(self.psicologo)
        response = self.client.get(reverse("turnos:agenda"))
        self.assertContains(response, '<td class="tabla-turnos__obra-social">OSDE</td>')
        self.assertNotContains(response, "Galeno")

    def test_la_lista_no_hace_una_consulta_por_turno(self):
        osde = self._os("OSDE")
        services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        self.client.force_login(self.psicologo)
        self._turno(self.lunes, time(9))
        base = self._consultas(reverse("turnos:agenda"))
        for hora in (10, 11, 12, 13):
            self._turno(self.lunes, time(hora))
        self.assertEqual(self._consultas(reverse("turnos:agenda")), base)

    def _consultas(self, url):
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx.captured_queries)


# --- Tanda I: estado "ausente" ---

from datetime import timezone as dt_timezone  # noqa: E402

from . import analisis as analisis_mod  # noqa: E402


class EstadoAusenteTests(_CambiosPacienteMixin, TestCase):
    """Ausente es un turno cerrado, igual que realizado."""

    def _marcar_ausente(self, turno=None):
        turno = turno or self.turno
        Turno.objects.filter(pk=turno.pk).update(estado=Turno.ESTADO_AUSENTE)
        turno.refresh_from_db()
        return turno

    def test_el_psicologo_marca_ausente_y_filtra(self):
        otro = self._turno(self.lunes, time(10), estado=Turno.ESTADO_REALIZADO)
        self.client.force_login(self.psicologo)
        r = self.client.post(
            reverse("turnos:cambiar_estado_turno", args=[self.turno.pk]),
            {"estado": Turno.ESTADO_AUSENTE},
            follow=True,
        )
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_AUSENTE)
        self.assertContains(r, "actualizado a &#x27;Ausente&#x27;")
        self.assertEqual(mail.outbox, [])

        r = self.client.get(reverse("turnos:agenda"), {"estado": "ausente"})
        self.assertEqual(r.context["estado_filtro"], "ausente")
        self.assertEqual([t.pk for t in r.context["turnos"]], [self.turno.pk])
        self.assertEqual(r.context["resumen"]["ausente"], 1)
        self.assertEqual(r.context["resumen"]["realizado"], 1)
        self.assertContains(r, '<option value="ausente" selected>Ausente</option>', html=True)
        self.assertNotIn(otro.pk, [t.pk for t in r.context["turnos"]])

    def test_ausente_en_formulario_y_calendario(self):
        self.assertIn(Turno.ESTADO_AUSENTE, dict(TurnoForm.base_fields["estado"].choices))
        self._marcar_ausente()
        self.client.force_login(self.psicologo)
        r = self.client.get(
            reverse("turnos:calendario"), {"vista": "semana", "fecha": self.lunes.isoformat()}
        )
        self.assertContains(r, "cal-turno--ausente")

    def test_no_se_reconfirma(self):
        self._marcar_ausente()
        Turno.objects.filter(pk=self.turno.pk).update(
            creado_en=timezone.now() - timedelta(days=3)
        )
        self.assertNotIn(self.turno, list(services_mod.turnos_para_reconfirmar(self.lunes)))
        self.assertEqual(
            services_mod.estado_respuesta_posible(self.turno, services_mod.ACCION_CONFIRMAR),
            services_mod.RESPUESTA_NO_APLICA,
        )
        self.assertEqual(
            services_mod.estado_respuesta_posible(self.turno, services_mod.ACCION_CANCELAR),
            services_mod.RESPUESTA_NO_APLICA,
        )

    def test_paciente_no_puede_cancelar_ni_cambiar(self):
        self._marcar_ausente()
        self.assertEqual(
            services_mod.motivo_cambio_no_permitido(self.turno),
            services_mod.MENSAJE_TURNO_NO_ACTIVO,
        )
        self._cancelar()
        self._cambiar()
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_AUSENTE)
        self.assertEqual(self.turno.hora, time(9))
        self.assertEqual(mail.outbox, [])

    def test_ocupa_el_horario_como_realizado(self):
        self._marcar_ausente()
        self.assertNotIn(time(9), horarios_disponibles(self.psicologo, self.lunes))
        with self.assertRaises(services_mod.TurnoNoDisponible):
            guardar_turno_con_paciente(
                self.psicologo,
                {
                    "fecha": self.lunes,
                    "hora": time(9),
                    "modalidad": Turno.MODALIDAD_PRESENCIAL,
                    "estado": Turno.ESTADO_PENDIENTE,
                    "precio": Decimal("100"),
                },
                paciente=self.paciente,
                validar_horario=True,
            )

    def test_cancelar_serie_no_toca_ausentes(self):
        serie = self._crear(sesiones=3, hora=time(10)).serie
        primero = serie.turnos.order_by("fecha").first()
        self._marcar_ausente(primero)
        _serie, cancelados = services_mod.cancelar_serie(serie)
        self.assertNotIn(primero.pk, [t.pk for t in cancelados])
        primero.refresh_from_db()
        self.assertEqual(primero.estado, Turno.ESTADO_AUSENTE)

    def test_mis_turnos_del_paciente_cuenta_ausentes(self):
        self._marcar_ausente()
        r = self.client.get(reverse("turnos:agenda"), {"estado": "ausente"})
        self.assertEqual(r.context["resumen"]["ausente"], 1)
        self.assertEqual([t.pk for t in r.context["turnos"]], [self.turno.pk])
        self.assertNotContains(r, "Cancelar turno")


class ObrasSocialesMenoresTests(_PsicologoYPacienteMixin, TestCase):
    """Tope de obras sociales y carrera al crear la ficha del paciente."""

    def setUp(self):
        self._crear_actores()
        self.url = reverse("turnos:pacientes")

    def _os(self, nombre, psicologo=None):
        return services_mod.crear_obra_social(psicologo or self.psicologo, nombre)

    def _etiqueta(self, paciente):
        ficha = FichaPaciente.objects.filter(psicologo=self.psicologo, paciente=paciente).first()
        return ficha.obra_social if ficha else None

    def test_tope_de_obras_sociales(self):
        ObraSocialProfesional.objects.bulk_create(
            ObraSocialProfesional(psicologo=self.psicologo, nombre=f"OS {i}", nombre_clave=f"os {i}")
            for i in range(services_mod.MAX_OBRAS_SOCIALES)
        )
        with self.assertRaisesMessage(services_mod.ObraSocialInvalida, "máximo de 100"):
            self._os("Una más")
        # El tope es por profesional.
        self._os("Una más", self.otro_psicologo)
        self.client.force_login(self.psicologo)
        r = self.client.post(self.url, {"nombre": "Otra"})
        self.assertContains(r, "Llegaste al máximo de 100 obras sociales.")

    def test_carrera_al_crear_la_ficha_no_da_500(self):
        osde = self._os("OSDE")
        # Otra request creó la ficha entre el SELECT y el INSERT: el INSERT
        # choca con el UNIQUE y se relee la existente.
        FichaPaciente.objects.create(psicologo=self.psicologo, paciente=self.paciente)
        with mock.patch.object(
            FichaPaciente.objects, "get_or_create", side_effect=IntegrityError("UNIQUE")
        ):
            ficha = services_mod.asignar_obra_social_paciente(self.psicologo, self.paciente, osde)
        self.assertEqual(ficha.obra_social, osde)
        self.assertEqual(self._etiqueta(self.paciente), osde)

    def test_eliminar_obra_social_ya_borrada(self):
        osde = self._os("OSDE")
        ObraSocialProfesional.objects.filter(pk=osde.pk).delete()
        self.assertEqual(services_mod.eliminar_obra_social(osde), 0)


# --- Tanda J: pestaña "Análisis" ---


class _AnalisisMixin(_PsicologoYPacienteMixin):
    """Período fijo: marzo de 2026 (2026-03-02 es lunes)."""

    DESDE = date(2026, 3, 1)
    HASTA = date(2026, 3, 31)

    def setUp(self):
        self._crear_actores()
        self._pacientes_creados = 0

    def _t(self, fecha, hora, estado=Turno.ESTADO_REALIZADO, precio="1000", paciente=None,
           psicologo=None, duracion=60):
        psicologo = psicologo or self.psicologo
        paciente = paciente or (self.paciente if psicologo == self.psicologo else self.paciente_ajeno)
        return Turno.objects.create(
            fecha=fecha,
            hora=hora if isinstance(hora, time) else time(hora),
            duracion_minutos=duracion,
            modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=estado,
            precio=Decimal(precio),
            paciente=paciente,
            psicologo=psicologo,
        )

    def _paciente(self, nombre, apellido="Prueba", psicologo=None):
        self._pacientes_creados += 1
        n = self._pacientes_creados
        paciente = Paciente.objects.create_user(
            username=f"analisis_{n}",
            email=f"analisis{n}@example.com",
            first_name=nombre,
            last_name=apellido,
            password="ClaveSegura123!",
            dni=f"6100{n:04d}",
            telefono="1100000000",
        )
        (psicologo or self.psicologo).pacientes.add(paciente)
        return paciente

    def _analisis_url(self, desde=None, hasta=None, nombre="analisis"):
        return reverse(f"turnos:{nombre}"), {
            "periodo": "rango",
            "desde": (desde or self.DESDE).isoformat(),
            "hasta": (hasta or self.HASTA).isoformat(),
        }


class AnalisisIngresosTests(_AnalisisMixin, TestCase):
    def setUp(self):
        super().setUp()
        self._t(self.DESDE, 9, precio="1000")              # primer día
        self._t(date(2026, 3, 15), 10, precio="2000")
        self._t(self.HASTA, time(23, 30), precio="1500")    # último día, 02:30 UTC del 1/4
        self._t(date(2026, 3, 10), 9, estado=Turno.ESTADO_CONFIRMADO, precio="9999")
        self._t(date(2026, 3, 11), 9, estado=Turno.ESTADO_CANCELADO, precio="9999")
        self._t(date(2026, 3, 12), 9, estado=Turno.ESTADO_AUSENTE, precio="9999")
        self._t(date(2026, 2, 28), 9, precio="700")         # día anterior
        self._t(date(2026, 4, 1), 9, precio="800")          # día posterior
        # Otro profesional, mismo período: nunca se suma.
        self._t(date(2026, 3, 15), 10, psicologo=self.otro_psicologo, precio="77777")

    def test_ingresos_y_ticket(self):
        datos = analisis_mod.ingresos(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(datos["total"], Decimal("4500"))
        self.assertEqual(datos["realizados"], 3)
        self.assertEqual(datos["ticket_promedio"], Decimal("1500"))
        self.assertEqual(analisis_mod.formato_pesos(datos["total"]), "$4.500")
        self.assertEqual(analisis_mod.formato_pesos(datos["ticket_promedio"]), "$1.500")

    def test_bordes_del_rango(self):
        un_dia = analisis_mod.ingresos(self.psicologo, self.HASTA, self.HASTA)
        self.assertEqual(un_dia["total"], Decimal("1500"))
        self.assertEqual(
            analisis_mod.ingresos(self.psicologo, date(2026, 2, 28), date(2026, 2, 28))["total"],
            Decimal("700"),
        )
        self.assertEqual(
            analisis_mod.ingresos(self.psicologo, date(2026, 2, 28), date(2026, 4, 1))["total"],
            Decimal("6000"),
        )

    def test_sin_realizados_ticket_sin_informacion(self):
        datos = analisis_mod.ingresos(self.psicologo, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(datos["total"], Decimal("0"))
        self.assertIsNone(datos["ticket_promedio"])
        self.assertEqual(analisis_mod.formato_pesos(datos["ticket_promedio"]), "sin información")

    def test_periodo_anterior_y_variacion(self):
        self.assertEqual(
            analisis_mod.periodo_anterior(self.DESDE, self.HASTA),
            (date(2026, 1, 29), date(2026, 2, 28)),
        )
        comp = analisis_mod.comparacion_ingresos(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(comp["anterior"], Decimal("700"))
        self.assertEqual(comp["diferencia"], Decimal("3800"))
        # 3800 / 700 = 542,857... %
        self.assertEqual(analisis_mod.formato_porcentaje(comp["variacion_porcentaje"]), "542,9 %")
        self.assertEqual(analisis_mod.formato_pesos(comp["diferencia"]), "$3.800")

    def test_anterior_cero_variacion_sin_informacion(self):
        # 20/2 al 28/2: el anterior (11/2 al 19/2) no tiene realizados.
        comp = analisis_mod.comparacion_ingresos(
            self.psicologo, date(2026, 2, 20), date(2026, 2, 28)
        )
        self.assertEqual(comp["anterior"], Decimal("0"))
        self.assertEqual(comp["diferencia"], Decimal("700"))
        self.assertIsNone(comp["variacion_porcentaje"])
        self.assertEqual(
            analisis_mod.formato_porcentaje(comp["variacion_porcentaje"]), "sin información"
        )

    def test_variacion_negativa(self):
        comp = analisis_mod.comparacion_ingresos(
            self.psicologo, date(2026, 4, 1), date(2026, 4, 30)
        )
        # Anterior: 2/3 al 31/3 = 2000 + 1500.
        self.assertEqual(comp["anterior"], Decimal("3500"))
        self.assertEqual(analisis_mod.formato_pesos(comp["diferencia"]), "-$2.700")
        self.assertEqual(
            analisis_mod.formato_porcentaje(comp["variacion_porcentaje"]), "-77,1 %"
        )

    def test_agrupado_por_dia_y_por_mes(self):
        por_dia = analisis_mod.ingresos_agrupados(self.psicologo, self.DESDE, self.HASTA)
        self.assertTrue(por_dia["por_dia"])
        self.assertEqual(
            [(f["desde"], f["total"], f["cantidad"]) for f in por_dia["filas"]],
            [
                (self.DESDE, Decimal("1000"), 1),
                (date(2026, 3, 15), Decimal("2000"), 1),
                (self.HASTA, Decimal("1500"), 1),
            ],
        )
        por_mes = analisis_mod.ingresos_agrupados(
            self.psicologo, date(2026, 1, 1), date(2026, 4, 30)
        )
        self.assertFalse(por_mes["por_dia"])
        self.assertEqual(
            [(f["etiqueta"], f["total"]) for f in por_mes["filas"]],
            [
                ("Enero 2026", Decimal("0")),
                ("Febrero 2026", Decimal("700")),
                ("Marzo 2026", Decimal("4500")),
                ("Abril 2026", Decimal("800")),
            ],
        )
        # 62 días todavía es por día; 63 ya es por mes.
        self.assertTrue(analisis_mod.agrupa_por_dia(date(2026, 1, 1), date(2026, 3, 3)))
        self.assertFalse(analisis_mod.agrupa_por_dia(date(2026, 1, 1), date(2026, 3, 4)))

    def test_turnos_atendidos_ordenados(self):
        atendidos = analisis_mod.turnos_atendidos(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(
            [(t.fecha, t.precio) for t in atendidos],
            [
                (self.DESDE, Decimal("1000")),
                (date(2026, 3, 15), Decimal("2000")),
                (self.HASTA, Decimal("1500")),
            ],
        )

    def test_turno_de_la_noche_del_ultimo_dia_no_se_corre_por_utc(self):
        # 31/3 23:30 en Buenos Aires es 1/4 02:30 UTC: sigue siendo de marzo.
        self.assertEqual(
            analisis_mod.ingresos(self.psicologo, date(2026, 4, 1), date(2026, 4, 30))["total"],
            Decimal("800"),
        )
        filas = analisis_mod.ingresos_agrupados(self.psicologo, self.DESDE, self.HASTA)["filas"]
        self.assertEqual(filas[-1]["desde"], self.HASTA)

    def test_retenciones_por_verificar_no_cuentan(self):
        Turno.objects.create(
            fecha=date(2026, 3, 20), hora=time(9), modalidad=Turno.MODALIDAD_PRESENCIAL,
            estado=Turno.ESTADO_POR_VERIFICAR, precio=Decimal("5000"), psicologo=self.psicologo,
            reserva_email="x@example.com",
        )
        reservas = analisis_mod.reservas_por_estado(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(reservas["total"], 6)


class AnalisisFormatoTests(TestCase):
    def test_formatos(self):
        f = analisis_mod
        self.assertEqual(f.formato_pesos(Decimal("1234567.5")), "$1.234.567,50")
        self.assertEqual(f.formato_pesos(Decimal("0")), "$0")
        self.assertEqual(f.formato_pesos(Decimal("999.999")), "$1.000")
        self.assertEqual(f.formato_pesos(None), "sin información")
        self.assertEqual(f.formato_porcentaje(Decimal("25")), "25,0 %")
        self.assertEqual(f.formato_porcentaje(Decimal("100") / 3), "33,3 %")
        self.assertEqual(f.formato_porcentaje(Decimal("1234.56")), "1.234,6 %")
        self.assertEqual(f.formato_porcentaje(None), "sin información")
        self.assertEqual(f.formato_monto_csv(Decimal("1500")), "1500,00")
        self.assertEqual(f.formato_monto_csv(Decimal("1234567.5")), "1234567,50")

    def test_celda_segura(self):
        for peligrosa in ("=1+1", "+54 11", "-2", "@SUM(A1)", "\tx", "\rx"):
            self.assertEqual(analisis_mod.celda_segura(peligrosa), f"'{peligrosa}")
        self.assertEqual(analisis_mod.celda_segura("Ana Pérez"), "Ana Pérez")


class AnalisisEstadisticasTests(_AnalisisMixin, TestCase):
    def test_ausentismo(self):
        for hora in (9, 10, 11):
            self._t(date(2026, 3, 2), hora)
        self._t(date(2026, 3, 3), 9, estado=Turno.ESTADO_AUSENTE)
        self._t(date(2026, 3, 4), 9, estado=Turno.ESTADO_CONFIRMADO)
        self._t(date(2026, 3, 4), 10, estado=Turno.ESTADO_CONFIRMADO)
        reservas = analisis_mod.reservas_por_estado(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(
            (reservas["total"], reservas["realizado"], reservas["ausente"], reservas["confirmado"]),
            (6, 3, 1, 2),
        )
        valor = analisis_mod.indice_ausentismo(reservas)
        self.assertEqual(valor, Decimal("25"))
        self.assertEqual(analisis_mod.formato_porcentaje(valor), "25,0 %")

    def test_ausentismo_sin_marcados_sin_informacion(self):
        self._t(date(2026, 3, 4), 9, estado=Turno.ESTADO_CONFIRMADO)
        self._t(date(2026, 3, 4), 10, estado=Turno.ESTADO_PENDIENTE)
        reservas = analisis_mod.reservas_por_estado(self.psicologo, self.DESDE, self.HASTA)
        self.assertIsNone(analisis_mod.indice_ausentismo(reservas))

    def test_cancelacion(self):
        estados = [Turno.ESTADO_CANCELADO] * 2 + [Turno.ESTADO_REALIZADO] * 3 + [
            Turno.ESTADO_CONFIRMADO, Turno.ESTADO_PENDIENTE, Turno.ESTADO_AUSENTE,
        ]
        for hora, estado in enumerate(estados, start=8):
            self._t(date(2026, 3, 5), hora, estado=estado)
        reservas = analisis_mod.reservas_por_estado(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(reservas["total"], 8)
        self.assertEqual(
            analisis_mod.formato_porcentaje(analisis_mod.tasa_cancelacion(reservas)), "25,0 %"
        )

    def test_cancelacion_periodo_vacio(self):
        reservas = analisis_mod.reservas_por_estado(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(reservas["total"], 0)
        self.assertIsNone(analisis_mod.tasa_cancelacion(reservas))
        self.assertIsNone(analisis_mod.indice_ausentismo(reservas))


class AnalisisOcupacionTests(_AnalisisMixin, TestCase):
    """Lunes 9-13 (240 min) en la semana del 2 al 8 de marzo (un solo lunes)."""

    LUNES = date(2026, 3, 2)
    DOMINGO = date(2026, 3, 8)

    def setUp(self):
        super().setUp()
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=0, horaInicio=time(9), horaFin=time(13)
        )

    def _ocupacion(self):
        return analisis_mod.ocupacion(self.psicologo, self.LUNES, self.DOMINGO)

    def test_dos_turnos_de_60_son_50_por_ciento(self):
        self._t(self.LUNES, 9, estado=Turno.ESTADO_CONFIRMADO)
        self._t(self.LUNES, 10, estado=Turno.ESTADO_REALIZADO)
        self._t(self.LUNES, 12, estado=Turno.ESTADO_CANCELADO)   # no cuenta
        self._t(self.LUNES, 15, estado=Turno.ESTADO_CONFIRMADO)  # fuera de horario
        self._t(self.DOMINGO, 10, estado=Turno.ESTADO_CONFIRMADO)  # día sin horario
        datos = self._ocupacion()
        self.assertEqual((datos["disponibles"], datos["reservados"]), (240, 120))
        self.assertEqual(analisis_mod.formato_porcentaje(datos["porcentaje"]), "50,0 %")

    def test_bloqueo_resta_disponibles_y_no_infla(self):
        Bloqueo.objects.create(
            psicologo=self.psicologo, inicio=_dt(self.LUNES, time(9)), fin=_dt(self.LUNES, time(11))
        )
        self._t(self.LUNES, 9, estado=Turno.ESTADO_CONFIRMADO)   # dentro del bloqueo
        self._t(self.LUNES, 10, estado=Turno.ESTADO_CONFIRMADO)  # dentro del bloqueo
        self._t(self.LUNES, 11, estado=Turno.ESTADO_CONFIRMADO)
        datos = self._ocupacion()
        self.assertEqual((datos["disponibles"], datos["reservados"]), (120, 60))
        self.assertEqual(datos["porcentaje"], Decimal("50"))

    def test_turno_que_cruza_el_borde_del_horario_cuenta_solo_lo_de_adentro(self):
        self._t(self.LUNES, time(12, 30), estado=Turno.ESTADO_CONFIRMADO)
        self._t(self.LUNES, time(8, 30), estado=Turno.ESTADO_CONFIRMADO)
        datos = self._ocupacion()
        self.assertEqual(datos["reservados"], 60)

    def test_turnos_superpuestos_no_cuentan_doble(self):
        self._t(self.LUNES, 9, estado=Turno.ESTADO_CONFIRMADO, duracion=120)
        self._t(self.LUNES, 10, estado=Turno.ESTADO_CONFIRMADO, paciente=self._paciente("Otra"))
        datos = self._ocupacion()
        self.assertEqual(datos["reservados"], 120)
        self.assertLessEqual(datos["porcentaje"], 100)

    def test_bloqueo_de_dia_completo_anula_el_dia(self):
        Bloqueo.objects.create(
            psicologo=self.psicologo, inicio=_dt(self.LUNES),
            fin=_dt(self.LUNES + timedelta(days=1)), todo_el_dia=True,
        )
        self._t(self.LUNES, 9, estado=Turno.ESTADO_CONFIRMADO)
        datos = self._ocupacion()
        self.assertEqual((datos["disponibles"], datos["reservados"]), (0, 0))
        self.assertIsNone(datos["porcentaje"])

    def test_sin_horarios_sin_informacion(self):
        Horario.objects.all().delete()
        self._t(self.LUNES, 9, estado=Turno.ESTADO_CONFIRMADO)
        datos = self._ocupacion()
        self.assertIsNone(datos["porcentaje"])
        self.assertEqual(analisis_mod.formato_porcentaje(datos["porcentaje"]), "sin información")

    def test_horario_hasta_las_23_59(self):
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=1, horaInicio=time(23), horaFin=time(23, 59)
        )
        self._t(self.LUNES + timedelta(days=1), 23, estado=Turno.ESTADO_CONFIRMADO)
        datos = self._ocupacion()
        self.assertEqual((datos["disponibles"], datos["reservados"]), (240 + 59, 59))

    def test_turno_del_ultimo_dia_que_cruza_la_medianoche_cuenta_solo_lo_del_periodo(self):
        # Domingo 22:00-23:59 (119 min, el tramo llega al minuto 1439) y
        # lunes 00:00-02:00 además del 9-13: cubre el turno en ambos días.
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=6, horaInicio=time(22), horaFin=time(23, 59)
        )
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=0, horaInicio=time(0), horaFin=time(2)
        )
        # Domingo 8/3 23:00 + 120 min: 23:00-23:59 del 8 (59 min dentro del
        # horario) y 00:00-01:00 del lunes 9/3, que ya no es del período.
        self._t(self.DOMINGO, 23, estado=Turno.ESTADO_CONFIRMADO, duracion=120)
        datos = self._ocupacion()
        # Disponibles: lunes 2/3 9-13 (240) + 0-2 (120) + domingo 8/3 (119).
        self.assertEqual((datos["disponibles"], datos["reservados"]), (240 + 120 + 119, 59))

    def test_turno_del_dia_anterior_que_entra_en_el_periodo(self):
        # Lunes 00:30-02:00 (90 min) además del 9-13.
        Horario.objects.create(
            psicologo=self.psicologo, dia_semana=0, horaInicio=time(0, 30), horaFin=time(2)
        )
        # Domingo 1/3 23:00 + 120 min: entra al lunes 2/3 de 00:00 a 01:00,
        # de lo que solo 00:30-01:00 (30 min) está dentro del horario.
        self._t(self.LUNES - timedelta(days=1), 23, estado=Turno.ESTADO_CONFIRMADO, duracion=120)
        datos = self._ocupacion()
        self.assertEqual((datos["disponibles"], datos["reservados"]), (240 + 90, 30))


class AnalisisPacientesYPedidosTests(_AnalisisMixin, TestCase):
    def test_nuevos_y_recurrentes(self):
        recurrente = self.paciente
        self._t(date(2026, 2, 10), 9, paciente=recurrente)
        self._t(date(2026, 3, 10), 9, paciente=recurrente)

        nueva = self._paciente("Nueva")
        self._t(date(2026, 3, 11), 9, paciente=nueva, estado=Turno.ESTADO_CONFIRMADO)
        self._t(date(2026, 4, 11), 9, paciente=nueva, estado=Turno.ESTADO_CONFIRMADO)

        # Antes solo tuvo un turno cancelado: su primer turno real es de marzo.
        solo_cancelado = self._paciente("Cancelo")
        self._t(date(2026, 1, 5), 9, paciente=solo_cancelado, estado=Turno.ESTADO_CANCELADO)
        self._t(date(2026, 3, 12), 9, paciente=solo_cancelado)

        # Ya se atendía con otro profesional: para este es nueva.
        compartida = self._paciente("Compartida")
        self.otro_psicologo.pacientes.add(compartida)
        self._t(date(2025, 6, 1), 9, paciente=compartida, psicologo=self.otro_psicologo)
        self._t(date(2026, 3, 13), 9, paciente=compartida)

        # En el período solo tiene un cancelado: no cuenta.
        cancelada = self._paciente("SoloCancelado")
        self._t(date(2026, 3, 14), 9, paciente=cancelada, estado=Turno.ESTADO_CANCELADO)

        datos = analisis_mod.nuevos_y_recurrentes(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(datos, {"total": 4, "nuevos": 3, "recurrentes": 1})

    def test_top_pacientes(self):
        cantidades = {"Ana": 4, "Beto": 2, "Caro": 3, "Dani": 1, "Eli": 2, "Fede": 1}
        dia = 1
        for nombre, cantidad in cantidades.items():
            paciente = self._paciente(nombre, apellido=nombre + "z")
            for _ in range(cantidad):
                self._t(date(2026, 3, dia), 9, paciente=paciente, estado=Turno.ESTADO_CONFIRMADO)
                dia += 1
        # Los cancelados no suman: Fede no pasa a Dani ni a nadie.
        fede = Paciente.objects.get(first_name="Fede")
        self._t(date(2026, 3, 20), 10, paciente=fede, estado=Turno.ESTADO_CANCELADO)
        self._t(date(2026, 3, 20), 11, paciente=fede, estado=Turno.ESTADO_CANCELADO)
        top = analisis_mod.top_pacientes(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(
            [(f["nombre"], f["cantidad"]) for f in top],
            [("Ana Anaz", 4), ("Caro Caroz", 3), ("Beto Betoz", 2), ("Eli Eliz", 2), ("Dani Daniz", 1)],
        )

    def test_dias_y_horarios_mas_pedidos(self):
        # Lunes 2/3: 9, 10; martes 3/3: 9; lunes 9/3: 9; cancelado el miércoles.
        self._t(date(2026, 3, 2), 9, estado=Turno.ESTADO_CONFIRMADO)
        self._t(date(2026, 3, 2), time(10, 30), estado=Turno.ESTADO_CONFIRMADO)
        self._t(date(2026, 3, 3), 9, estado=Turno.ESTADO_PENDIENTE)
        self._t(date(2026, 3, 9), 9, estado=Turno.ESTADO_AUSENTE)
        self._t(date(2026, 3, 4), 9, estado=Turno.ESTADO_CANCELADO)
        datos = analisis_mod.dias_y_horarios_mas_pedidos(self.psicologo, self.DESDE, self.HASTA)
        self.assertEqual(
            [(f["etiqueta"], f["cantidad"], f["barra"]) for f in datos["dias"]],
            [("Lunes", 3, 100), ("Martes", 1, 33)],
        )
        self.assertEqual(
            [(f["etiqueta"], f["cantidad"]) for f in datos["horas"]],
            [("09:00 a 10:00", 3), ("10:00 a 11:00", 1)],
        )


class AnalisisPeriodoTests(TestCase):
    HOY = date(2026, 2, 14)

    def test_por_defecto_mes_actual(self):
        p = analisis_mod.resolver_periodo({}, hoy=self.HOY)
        self.assertEqual(
            (p["periodo"], p["desde"], p["hasta"], p["error"]),
            ("mes", date(2026, 2, 1), date(2026, 2, 28), None),
        )
        # Con periodo=mes las fechas se ignoran.
        p = analisis_mod.resolver_periodo(
            {"periodo": "mes", "desde": "2020-01-01", "hasta": "2020-01-05"}, hoy=self.HOY
        )
        self.assertEqual((p["desde"], p["hasta"]), (date(2026, 2, 1), date(2026, 2, 28)))

    def test_mes_actual_usa_la_fecha_de_buenos_aires(self):
        # 1/1/2026 01:00 UTC = 31/12/2025 22:00 en Buenos Aires.
        ahora = datetime(2026, 1, 1, 1, 0, tzinfo=dt_timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=ahora):
            p = analisis_mod.resolver_periodo({})
        self.assertEqual((p["desde"], p["hasta"]), (date(2025, 12, 1), date(2025, 12, 31)))

    def test_rango_valido_inclusivo(self):
        p = analisis_mod.resolver_periodo(
            {"periodo": "rango", "desde": "2025-02-14", "hasta": "2026-02-14"}, hoy=self.HOY
        )
        self.assertEqual(
            (p["periodo"], p["desde"], p["hasta"], p["error"]),
            ("rango", date(2025, 2, 14), date(2026, 2, 14), None),
        )

    def test_limites_de_fechas_aceptados(self):
        for desde, hasta in (
            (date(2000, 1, 1), date(2000, 1, 5)),
            (date(2031, 2, 10), date(2031, 2, 14)),  # hoy + 5 años
        ):
            with self.subTest(desde=desde):
                p = analisis_mod.resolver_periodo(
                    {"periodo": "rango", "desde": desde.isoformat(), "hasta": hasta.isoformat()},
                    hoy=self.HOY,
                )
                self.assertEqual(
                    (p["periodo"], p["desde"], p["hasta"], p["error"]),
                    ("rango", desde, hasta, None),
                )
        # Desde un 29/2 el máximo es el 28/2 de cinco años después.
        self.assertEqual(
            analisis_mod.fechas_permitidas(date(2028, 2, 29)), (date(2000, 1, 1), date(2033, 2, 28))
        )

    def test_rangos_invalidos_vuelven_al_mes_actual(self):
        casos = (
            ({"desde": "2026-02-30", "hasta": "2026-03-01"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "", "hasta": "2026-03-01"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "hoy", "hasta": "mañana"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "2026-03-05", "hasta": "2026-03-04"}, analisis_mod.MENSAJE_DESDE_POSTERIOR),
            ({"desde": "2025-01-01", "hasta": "2026-01-02"}, analisis_mod.MENSAJE_RANGO_LARGO),
            # Fechas extremas: antes de 2000 o más de 5 años después de hoy.
            ({"desde": "0001-01-01", "hasta": "0001-01-10"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "9999-12-22", "hasta": "9999-12-31"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "1999-12-31", "hasta": "2000-01-05"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
            ({"desde": "2031-02-10", "hasta": "2031-02-15"}, analisis_mod.MENSAJE_FECHAS_INVALIDAS),
        )
        for params, error in casos:
            with self.subTest(params=params):
                p = analisis_mod.resolver_periodo({"periodo": "rango", **params}, hoy=self.HOY)
                self.assertEqual(
                    (p["periodo"], p["desde"], p["hasta"], p["error"]),
                    ("mes", date(2026, 2, 1), date(2026, 2, 28), error),
                )


class AnalisisVistaTests(_AnalisisMixin, TestCase):
    def setUp(self):
        super().setUp()
        self._t(date(2026, 3, 10), 9, precio="1000")
        self._t(date(2026, 3, 11), 9, estado=Turno.ESTADO_AUSENTE, precio="1000")
        self.ajeno = self._t(
            date(2026, 3, 10), 9, psicologo=self.otro_psicologo, precio="77777"
        )
        self._t(date(2026, 3, 12), 9, psicologo=self.otro_psicologo, estado=Turno.ESTADO_CANCELADO)

    def test_pestana_despues_de_pagos(self):
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:analisis"))
        self.assertEqual(r.status_code, 200)
        contenido = r.content.decode()
        tabs = re.findall(r'href="([^"]+)" class="section-tabs__item', contenido)
        posicion = tabs.index(reverse("pagos:panel"))
        self.assertEqual(tabs[posicion + 1], reverse("turnos:analisis"))
        self.assertRegex(
            contenido,
            r'section-tabs__item--active" aria-current="page">.*?<span class="sidebar__texto">Análisis</span>',
        )

    def test_mes_actual_por_defecto(self):
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:analisis"))
        desde, hasta = analisis_mod.mes_actual()
        self.assertEqual((r.context["a"]["desde"], r.context["a"]["hasta"]), (desde, hasta))
        self.assertEqual(r.context["periodo"]["periodo"], "mes")

    def test_rango_invalido_muestra_mensaje(self):
        self.client.force_login(self.psicologo)
        url, params = self._analisis_url(desde=self.HASTA, hasta=self.DESDE)
        r = self.client.get(url, params)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "es posterior a")
        self.assertEqual(r.context["a"]["desde"], analisis_mod.mes_actual()[0])

    def test_fechas_extremas_no_rompen_y_usan_el_mes_actual(self):
        self.client.force_login(self.psicologo)
        desde_mes, hasta_mes = analisis_mod.mes_actual()
        for desde, hasta in (("0001-01-01", "0001-01-10"), ("9999-12-22", "9999-12-31")):
            params = {"periodo": "rango", "desde": desde, "hasta": hasta}
            with self.subTest(desde=desde, vista="pagina"):
                r = self.client.get(reverse("turnos:analisis"), params)
                self.assertEqual(r.status_code, 200)
                self.assertContains(r, "Las fechas del rango no son válidas")
                self.assertEqual(
                    (r.context["a"]["desde"], r.context["a"]["hasta"]), (desde_mes, hasta_mes)
                )
            with self.subTest(desde=desde, vista="csv"):
                r = self.client.get(reverse("turnos:analisis_exportar"), params)
                self.assertEqual(r.status_code, 200)
                self.assertIn(
                    analisis_mod.nombre_archivo_csv(desde_mes, hasta_mes),
                    r["Content-Disposition"],
                )

    def test_psicologo_solo_ve_su_agenda(self):
        self.client.force_login(self.psicologo)
        url, params = self._analisis_url()
        r = self.client.get(url, params)
        a = r.context["a"]
        self.assertEqual(a["ingresos"]["total"], Decimal("1000"))
        self.assertEqual(a["reservas"]["total"], 2)
        self.assertEqual(a["reservas"]["cancelado"], 0)
        self.assertEqual(a["ausentismo"], Decimal("50"))
        self.assertContains(r, "$ 1.000")
        self.assertContains(r, "Marta Calendario")
        self.assertNotContains(r, "77.777")
        self.assertNotContains(r, "Pedro Ajeno")
        self.assertContains(r, "Ingresos (según turnos atendidos)")

        # Y el otro ve solo lo suyo.
        self.client.force_login(self.otro_psicologo)
        r = self.client.get(url, params)
        self.assertEqual(r.context["a"]["ingresos"]["total"], Decimal("77777"))
        self.assertEqual(r.context["a"]["reservas"]["cancelado"], 1)
        self.assertNotContains(r, "Marta Calendario")

    def test_csv(self):
        malicioso = self._paciente("=HYPERLINK(\"http://x\")", apellido="Malo")
        self._t(date(2026, 3, 20), time(18, 30), paciente=malicioso, precio="1234.5")
        self.client.force_login(self.psicologo)
        url, params = self._analisis_url(nombre="analisis_exportar")
        r = self.client.get(url, params)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn(
            'filename="turnos-atendidos_2026-03-01_a_2026-03-31.csv"', r["Content-Disposition"]
        )
        self.assertTrue(r.content.startswith(b"\xef\xbb\xbf"))
        lineas = r.content.decode("utf-8-sig").splitlines()
        self.assertEqual(
            lineas,
            [
                "Fecha;Hora;Paciente;Precio",
                "10/03/2026;09:00;Marta Calendario;1000,00",
                "20/03/2026;18:30;\"'=HYPERLINK(\"\"http://x\"\") Malo\";1234,50",
            ],
        )
        self.assertNotIn("77777", r.content.decode("utf-8-sig"))

    def test_csv_mismo_periodo_que_la_pagina(self):
        self.client.force_login(self.psicologo)
        url, params = self._analisis_url()
        r = self.client.get(url, params)
        self.assertEqual(
            r.context["url_exportar"],
            reverse("turnos:analisis_exportar") + "?periodo=rango&desde=2026-03-01&hasta=2026-03-31",
        )
        r = self.client.get(reverse("turnos:analisis"))
        self.assertEqual(r.context["url_exportar"], reverse("turnos:analisis_exportar") + "?periodo=mes")

    def test_paciente_y_cuenta_sin_perfil_403(self):
        sin_perfil = Persona.objects.create_user(
            username="sinperfil", email="sinperfil@example.com", password="ClaveSegura123!",
            dni="61999999",
        )
        for usuario in (self.paciente, sin_perfil):
            self.client.force_login(usuario)
            for nombre in ("analisis", "analisis_exportar"):
                with self.subTest(usuario=usuario.username, url=nombre):
                    self.assertEqual(self.client.get(reverse(f"turnos:{nombre}")).status_code, 403)

    def test_anonimo_va_al_login(self):
        for nombre in ("analisis", "analisis_exportar"):
            url = reverse(f"turnos:{nombre}")
            self.assertRedirects(
                self.client.get(url),
                f"{reverse('usuarios:login')}?next={url}",
                fetch_redirect_response=False,
            )

    def test_consultas_constantes(self):
        self.client.force_login(self.psicologo)
        url, params = self._analisis_url()

        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(url, params)
            return len(ctx.captured_queries)

        base = consultas()
        for dia in range(1, 8):
            self._t(date(2026, 3, dia), 15, paciente=self._paciente(f"P{dia}"))
        self.assertEqual(consultas(), base)


# --- Rediseño de la interfaz (tanda L3) ---

import html as html_mod  # noqa: E402
from urllib.parse import parse_qs  # noqa: E402

from django.template import Context, Template  # noqa: E402
from django.test import RequestFactory  # noqa: E402

from .templatetags.formato import pesos as filtro_pesos  # noqa: E402


class FormatoInterfazTests(TestCase):
    def test_pesos(self):
        self.assertEqual(filtro_pesos(Decimal("20000")), "$ 20.000")
        self.assertEqual(filtro_pesos(Decimal("20000.50")), "$ 20.000,50")
        self.assertEqual(filtro_pesos(20000.5), "$ 20.000,50")
        self.assertEqual(filtro_pesos(None), "—")

    def test_url_filtro_estado_conserva_fecha_y_busqueda(self):
        request = RequestFactory().get("/mi-agenda/", {"estado": "pendiente"})
        plantilla = Template(
            "{% load formato %}{% url_filtro_estado 'realizado' %}|{% url_filtro_estado %}"
        )
        salida = plantilla.render(Context({
            "request": request,
            "fecha_filtro": "2026-03-10",
            "busqueda": "Ana Pérez",
        }))
        con_estado, sin_estado = html_mod.unescape(salida).split("|")
        partes = urlsplit(con_estado)
        self.assertEqual(partes.path, "/mi-agenda/")
        self.assertEqual(
            parse_qs(partes.query),
            {"estado": ["realizado"], "fecha": ["2026-03-10"], "q": ["Ana Pérez"]},
        )
        # Sin estado: quita solo el filtro de estado.
        self.assertEqual(
            parse_qs(urlsplit(sin_estado).query),
            {"fecha": ["2026-03-10"], "q": ["Ana Pérez"]},
        )


class InterfazRedisenoL3Tests(_CambiosPacienteMixin, TestCase):
    def test_agenda_muestra_asistio_para_un_turno_realizado(self):
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_REALIZADO)
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(
            r,
            '<span class="badge badge--realizado"><span aria-hidden="true">●</span> Asistió</span>',
            html=True,
        )
        self.assertNotContains(r, "Realizado")

    def test_semana_no_ofrece_agendar_en_franjas_tapadas_por_un_turno(self):
        self.client.force_login(self.psicologo)
        url = reverse("turnos:calendario")
        params = {"vista": "semana", "fecha": self.lunes.isoformat()}

        def link(hora):
            return f"?fecha={self.lunes.isoformat()}&amp;hora={hora}&amp;"

        r = self.client.get(url, params)
        # Turno de 60' a las 09:00: tapa las franjas de 09:00 y 09:30.
        self.assertNotContains(r, link("09:00"))
        self.assertNotContains(r, link("09:30"))
        self.assertContains(r, link("10:00"))
        self.assertContains(r, "cal-slot--ocupado", count=2)

        # Un turno cancelado no ocupa el horario: se puede volver a agendar.
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CANCELADO)
        r = self.client.get(url, params)
        self.assertContains(r, link("09:00"))
        self.assertNotContains(r, "cal-slot--ocupado")

    def test_mis_turnos_del_paciente_con_acciones_y_estado(self):
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, "<h1>Mis turnos</h1>", html=True)
        self.assertContains(r, "Cancelar turno")
        self.assertContains(r, "Cambiar horario")
        self.assertContains(r, 'class="badge badge--pendiente"')

    def test_borrar_horario_y_quitar_bloqueo_piden_confirmacion_con_detalle(self):
        self.client.force_login(self.psicologo)
        r = self.client.get(reverse("turnos:horarios"))
        self.assertContains(r, 'data-confirm="¿Borrar el horario del lunes de 09:00 a 11:00 hs?')
        bloqueo = Bloqueo.objects.create(
            psicologo=self.psicologo,
            inicio=_dt(self.lunes + timedelta(days=1), time(0)),
            fin=_dt(self.lunes + timedelta(days=2), time(0)),
            motivo="Congreso",
        )
        r = self.client.get(reverse("turnos:bloqueos"))
        self.assertContains(r, "<h1>Días bloqueados</h1>", html=True)
        self.assertContains(
            r, f'data-confirm="¿Quitar el bloqueo {bloqueo.rango_legible} (Congreso)?'
        )


# --- Tanda P2: reserva con pago y retención del horario ----------------------

from pagos.models import ConfiguracionCobro, CuentaMercadoPago, EventoPago, Pago  # noqa: E402
from pagos.services import (  # noqa: E402
    TransicionPagoInvalida,
    cambiar_estado_pago,
    crear_pago,
)

from django.template.loader import render_to_string  # noqa: E402

from .calendario import turnos_en_rango  # noqa: E402


class _ReservaConPagoMixin(_AgendaPublicaMixin):
    """Psychologist who charges a 5000 deposit online (20' hold)."""

    def setUp(self):
        self._configurar_agenda()
        self.psicologo.precio_turno = Decimal("20000.00")
        self.psicologo.save(update_fields=["precio_turno"])
        self.config = ConfiguracionCobro.objects.create(
            psicologo=self.psicologo,
            modo=ConfiguracionCobro.MODO_SENA_FIJA,
            monto_fijo=Decimal("5000"),
            minutos_retencion=20,
        )
        # Cuenta de MP vinculada y utilizable (la reserva no descifra el token).
        self.cuenta_mp = CuentaMercadoPago.objects.create(
            psicologo=self.psicologo, mp_user_id="555000111", access_token_cifrado="-",
            refresh_token_cifrado="-", vence_en=timezone.now() + timedelta(days=150),
            live_mode=False,
        )
        self.ahora = timezone.now()

    def _en(self, delta):
        return mock.patch("django.utils.timezone.now", return_value=self.ahora + delta)

    def _reservar_con_pago(self, hora="09:00", **datos):
        """Request the booking and verify the email at ``self.ahora``."""
        respuesta = self._pedir_reserva(hora, **datos)
        self.assertTemplateUsed(respuesta, "turnos/reserva_revisa_tu_mail.html")
        with self._en(timedelta(minutes=1)):
            respuesta = self._confirmar_desde_el_mail()
        turno = Turno.objects.get(psicologo=self.psicologo, hora=time.fromisoformat(hora))
        return respuesta, turno


@override_settings(MP_HABILITADO=True)
class ReservaConPagoTests(_ReservaConPagoMixin, TestCase):
    """Public booking of a psychologist who charges a deposit online."""

    # -- creación ----------------------------------------------------------

    def test_sin_pago_el_flujo_no_cambia(self):
        self.config.modo = ConfiguracionCobro.MODO_SIN_PAGO
        self.config.save()
        respuesta = self._reservar()
        self.assertContains(respuesta, "Tu turno quedó reservado")
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertTrue(self.psicologo.pacientes.filter(pk=turno.paciente_id).exists())
        self.assertFalse(Pago.objects.exists())
        self.assertNotContains(respuesta, 'class="btn-mp"')
        self.assertEqual(len(mail.outbox), 2)
        # Sin pago, los mails siguen anunciando la reconfirmación.
        (al_paciente,) = [m for m in mail.outbox if turno.paciente.email in m.to]
        (al_profesional,) = [m for m in mail.outbox if self.psicologo.email in m.to]
        self.assertIn("quedó reservado", al_paciente.subject)
        self.assertIn("Tu turno quedó reservado:", al_paciente.body)
        self.assertIn(
            "El día anterior te vamos a enviar un mail para que confirmes tu asistencia.",
            al_paciente.body,
        )
        self.assertNotIn("Tu pago se acreditó", al_paciente.body)
        self.assertNotIn("No hace falta que confirmes", al_paciente.body)
        self.assertTrue(al_profesional.subject.startswith("Nuevo turno:"))
        self.assertIn("Queda pre-confirmado (pendiente)", al_profesional.body)
        self.assertNotIn("Mercado Pago", al_profesional.body)

    def test_sin_configuracion_el_flujo_no_cambia(self):
        self.config.delete()
        self._reservar()
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(Pago.objects.exists())

    def test_con_sena_verificar_deja_pendiente_pago_con_su_pago(self):
        respuesta, turno = self._reservar_con_pago()

        self.assertContains(respuesta, "falta el pago")
        hora_limite = timezone.localtime(self.ahora + timedelta(minutes=21)).strftime("%H:%M")
        self.assertContains(respuesta, f"Completá el pago antes de las {hora_limite}")
        self.assertNotContains(respuesta, "Elegir otro horario")
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(turno.retenido_hasta, self.ahora + timedelta(minutes=21))
        # La cuenta se crea, pero no entra en la cartera hasta que pague.
        paciente = Paciente.objects.get(email="nueva.paciente@example.com")
        self.assertEqual(turno.paciente_id, paciente.pk)
        self.assertFalse(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        self.assertEqual(
            (turno.reserva_email, turno.reserva_nombre, turno.reserva_apellido,
             turno.reserva_telefono, turno.reserva_ip),
            ("", "", "", "", None),
        )
        pago = Pago.objects.get(turno=turno)
        self.assertEqual(pago.estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(pago.monto, Decimal("5000.00"))
        self.assertEqual(pago.moneda, "ARS")
        self.assertEqual(pago.psicologo_id, self.psicologo.pk)
        # Nadie recibe "turno reservado" todavía: solo el link de contraseña
        # de la cuenta recién creada (ver test de cuenta nueva).
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("quedó reservado", mail.outbox[0].subject)

        # Cambiar la configuración después no toca este pago.
        self.config.monto_fijo = Decimal("8000")
        self.config.save()
        pago.refresh_from_db()
        self.assertEqual(pago.monto, Decimal("5000.00"))

    def test_verificar_ofrece_el_link_de_pago_con_token(self):
        respuesta, turno = self._reservar_con_pago()
        self.assertContains(respuesta, "Pagar $ 5.000 con Mercado Pago")
        base = reverse("pagos:pagar", args=[turno.uuid])
        link = re.search(r'href="(%s[^"/]+/)"' % re.escape(base), respuesta.content.decode())
        self.assertIsNotNone(link)
        # Quien reservó sin cuenta no tiene sesión: el link firmado alcanza.
        self.client.logout()
        with self._en(timedelta(minutes=2)):
            self.assertEqual(self.client.get(link.group(1)).status_code, 200)
        # Sin el token, a un anónimo no se le muestra nada.
        self.assertEqual(self.client.get(base).status_code, 404)

    def test_segundo_post_y_get_del_link_no_duplican_el_pago(self):
        self._pedir_reserva()
        link = RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(link)
            segunda = self.client.post(link)
        self.assertContains(segunda, "falta el pago")
        self.assertContains(self.client.get(link), "falta el pago")
        self.assertEqual(Pago.objects.count(), 1)
        self.assertEqual(
            Turno.objects.get(psicologo=self.psicologo).estado, Turno.ESTADO_PENDIENTE_PAGO
        )

    def test_porcentaje_calcula_el_monto_con_el_precio_del_turno(self):
        self.config.modo = ConfiguracionCobro.MODO_SENA_PORCENTAJE
        self.config.porcentaje = Decimal("30")
        self.config.save()
        _respuesta, turno = self._reservar_con_pago()
        self.assertEqual(turno.pagos.get().monto, Decimal("6000.00"))

    def test_sin_cuenta_de_mp_utilizable_sigue_sin_pago_y_avisa_en_el_log(self):
        for preparar in (
            lambda: CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(
                requiere_revincular=True
            ),
            lambda: CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).update(
                requiere_revincular=False, vence_en=timezone.now() - timedelta(minutes=1)
            ),
            lambda: CuentaMercadoPago.objects.filter(pk=self.cuenta_mp.pk).delete(),
        ):
            preparar()
            Turno.objects.filter(psicologo=self.psicologo).delete()
            with self.assertLogs("pagos", "WARNING") as logs:
                self._reservar()
            turno = Turno.objects.get(psicologo=self.psicologo)
            self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
            self.assertFalse(Pago.objects.exists())
            texto = "\n".join(logs.output)
            self.assertIn("no tiene una cuenta de Mercado Pago utilizable", texto)
            self.assertNotIn("nueva.paciente", texto)

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado_sigue_sin_pago_y_avisa_en_el_log(self):
        with self.assertLogs("pagos", "WARNING") as logs:
            self._reservar()
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(Pago.objects.exists())
        texto = "\n".join(logs.output)
        self.assertIn("Mercado Pago no está habilitado", texto)
        self.assertNotIn("nueva.paciente", texto)
        self.assertNotIn("Lucía", texto)

    def test_paciente_logueado_tambien_paga(self):
        self.client.force_login(self.paciente)
        self.assertRedirects(self._elegir("10:00"), self._url("reserva_confirmar"))
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        self.assertContains(respuesta, "Falta el pago para reservar el turno")
        turno = Turno.objects.get(psicologo=self.psicologo, hora=time(10))
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(turno.pagos.get().monto, Decimal("5000.00"))
        self.assertEqual(mail.outbox, [])

    def test_turnos_del_profesional_nunca_piden_pago(self):
        turno = guardar_turno_con_paciente(
            self.psicologo,
            {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL,
             "estado": Turno.ESTADO_PENDIENTE, "precio": Decimal("20000")},
            paciente=self.paciente,
            paciente_de_cartera=True,
        )
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(Pago.objects.exists())

    # -- ocupación del horario ---------------------------------------------

    def test_pendiente_pago_vigente_ocupa_el_horario_y_no_es_turno_del_profesional(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=5)):
            self.assertNotIn(time(9), horarios_disponibles(self.psicologo, self.fecha))
            with self.assertRaises(services_mod.TurnoNoDisponible):
                services_mod.reservar_turno_publico(
                    self.psicologo,
                    {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL},
                    {"email": "otra@example.com", "nombre": "Otra", "apellido": "Persona"},
                )
            with self.assertRaises(services_mod.TurnoNoDisponible):
                guardar_turno_con_paciente(
                    self.psicologo,
                    {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL,
                     "estado": Turno.ESTADO_PENDIENTE, "precio": Decimal("1")},
                    paciente=self.paciente,
                    paciente_de_cartera=True,
                )
            filas = services_mod.previsualizar_serie(self.psicologo, [self.fecha], time(9))
            self.assertEqual(filas[0]["conflicto"], services_mod.CONFLICTO_RETENCION)
            turnos, retenciones = turnos_en_rango(self.psicologo, self.fecha, self.fecha)
            self.assertEqual([t.pk for t in retenciones], [turno.pk])
            self.assertEqual(turnos, [])

        datos = services_mod.filtrar_turnos_psicologo(self.psicologo)
        self.assertNotIn(turno, list(datos["turnos"]))
        self.assertEqual(datos["resumen"]["total"], 0)
        self.assertNotIn(turno.paciente, services_mod.pacientes_del_psicologo(self.psicologo))
        Turno.objects.filter(pk=turno.pk).update(creado_en=self.ahora - timedelta(days=2))
        self.assertNotIn(turno, list(services_mod.turnos_para_reconfirmar(self.fecha)))
        self.client.force_login(self.psicologo)
        self.assertNotContains(self.client.get(reverse("turnos:agenda")), "Lucía")

    # -- vencimiento -------------------------------------------------------

    def test_vencido_se_libera_al_reservar_otro(self):
        _respuesta, turno = self._reservar_con_pago()
        pago = turno.pagos.get()
        with self._en(timedelta(minutes=22)):
            self.assertIn(time(9), horarios_disponibles(self.psicologo, self.fecha))
            nueva, _tipo = services_mod.reservar_turno_publico(
                self.psicologo,
                {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL},
                {"email": "otra@example.com", "nombre": "Otra", "apellido": "Persona"},
            )
        self.assertEqual(nueva.estado, Turno.ESTADO_POR_VERIFICAR)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)
        self.assertTrue(turno.retencion_liberada)
        pago.refresh_from_db()
        self.assertEqual(pago.estado, Pago.ESTADO_VENCIDO)
        evento = pago.eventos.get()
        self.assertEqual(
            (evento.estado_anterior, evento.estado_nuevo, evento.origen),
            (Pago.ESTADO_PENDIENTE, Pago.ESTADO_VENCIDO, EventoPago.ORIGEN_VENCIMIENTO),
        )
        # Nunca fue un turno: ni el profesional ni el paciente lo ven.
        self.assertNotIn(turno, list(services_mod.filtrar_turnos_psicologo(self.psicologo)["turnos"]))
        self.assertNotIn(turno.paciente, services_mod.pacientes_del_psicologo(self.psicologo))
        datos_paciente = services_mod.datos_agenda_paciente(turno.paciente)
        self.assertEqual(datos_paciente["turnos"], [])
        self.assertEqual(datos_paciente["pendientes_pago"], [])
        turnos, retenciones = turnos_en_rango(self.psicologo, self.fecha, self.fecha)
        self.assertNotIn(turno.pk, [t.pk for t in [*turnos, *retenciones]])

    def test_vencido_se_libera_al_crear_turno_el_profesional(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=22)):
            nuevo = guardar_turno_con_paciente(
                self.psicologo,
                {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL,
                 "estado": Turno.ESTADO_PENDIENTE, "precio": Decimal("1")},
                paciente=self.paciente,
                paciente_de_cartera=True,
            )
        self.assertEqual(nuevo.estado, Turno.ESTADO_PENDIENTE)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)

    def test_comando_libera_vencidos_con_y_sin_dry_run(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=22)):
            salida = StringIO()
            call_command("limpiar_retenciones", "--dry-run", stdout=salida)
            self.assertIn("se liberarían 1 reserva(s) pendiente(s) de pago", salida.getvalue())
            turno.refresh_from_db()
            self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
            self.assertEqual(turno.pagos.get().estado, Pago.ESTADO_PENDIENTE)

            salida = StringIO()
            call_command("limpiar_retenciones", stdout=salida)
            self.assertIn("Liberadas 1 reserva(s) pendiente(s) de pago", salida.getvalue())
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(turno.pagos.get().estado, Pago.ESTADO_VENCIDO)

    def test_comando_no_toca_los_vigentes(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=10)):
            salida = StringIO()
            call_command("limpiar_retenciones", stdout=salida)
            self.assertIn("Liberadas 0 reserva(s)", salida.getvalue())
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    def test_pago_en_proceso_no_se_vence_y_sigue_ocupando(self):
        _respuesta, turno = self._reservar_con_pago()
        pago = turno.pagos.get()
        cambiar_estado_pago(pago, Pago.ESTADO_EN_PROCESO, EventoPago.ORIGEN_WEBHOOK)
        with self._en(timedelta(minutes=40)):
            self.assertEqual(services_mod.liberar_pagos_vencidos(), 0)
            self.assertNotIn(time(9), horarios_disponibles(self.psicologo, self.fecha))
        turno.refresh_from_db()
        pago.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(pago.estado, Pago.ESTADO_EN_PROCESO)

    def test_pago_rechazado_vencido_libera_el_turno_y_deja_el_pago(self):
        _respuesta, turno = self._reservar_con_pago()
        pago = turno.pagos.get()
        cambiar_estado_pago(pago, Pago.ESTADO_RECHAZADO, EventoPago.ORIGEN_WEBHOOK)
        with self._en(timedelta(minutes=22)):
            self.assertEqual(services_mod.liberar_pagos_vencidos(), 1)
        turno.refresh_from_db()
        pago.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(pago.estado, Pago.ESTADO_RECHAZADO)

    # -- confirmar_turno_pagado --------------------------------------------

    def test_confirmar_turno_pagado_feliz_e_idempotente(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=5)):
            resultado, confirmado = services_mod.confirmar_turno_pagado(turno)
            self.assertEqual(resultado, services_mod.PAGO_TURNO_CONFIRMADO)
            self.assertEqual(confirmado.estado, Turno.ESTADO_CONFIRMADO)
            self.assertTrue(self.psicologo.pacientes.filter(pk=turno.paciente_id).exists())
            resultado, _turno = services_mod.confirmar_turno_pagado(turno)
            self.assertEqual(resultado, services_mod.PAGO_TURNO_YA_CONFIRMADO)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)
        self.assertIn(turno, list(services_mod.filtrar_turnos_psicologo(self.psicologo)["turnos"]))

    def test_confirmar_turno_pagado_vencido_con_el_horario_tomado(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=22)):
            services_mod.reservar_turno_publico(
                self.psicologo,
                {"fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_VIRTUAL},
                {"email": "otra@example.com", "nombre": "Otra", "apellido": "Persona"},
            )
            resultado, _turno = services_mod.confirmar_turno_pagado(turno)
        self.assertEqual(resultado, services_mod.PAGO_TURNO_NO_DISPONIBLE)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)
        self.assertFalse(self.psicologo.pacientes.filter(pk=turno.paciente_id).exists())

    def test_confirmar_turno_pagado_vencido_sin_liberar_con_superposicion(self):
        _respuesta, turno = self._reservar_con_pago()
        # Otro turno que se superpone (09:30) ocupó el horario mientras tanto.
        self._turno(self.fecha, time(9, 30), estado=Turno.ESTADO_PENDIENTE)
        with self._en(timedelta(minutes=22)):
            resultado, _turno = services_mod.confirmar_turno_pagado(turno)
        self.assertEqual(resultado, services_mod.PAGO_TURNO_NO_DISPONIBLE)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    def test_confirmar_turno_pagado_vencido_con_el_horario_libre_confirma(self):
        _respuesta, turno = self._reservar_con_pago()
        with self._en(timedelta(minutes=22)):
            resultado, _turno = services_mod.confirmar_turno_pagado(turno)
        self.assertEqual(resultado, services_mod.PAGO_TURNO_CONFIRMADO)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)

    # -- el paciente --------------------------------------------------------

    def _pendiente_del_paciente_logueado(self):
        self.client.force_login(self.paciente)
        self._elegir("10:00")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self._url("reserva_confirmar"), {"acepta_legal": "on"})
        return Turno.objects.get(psicologo=self.psicologo, hora=time(10))

    def test_paciente_ve_el_pendiente_de_pago_en_mis_turnos(self):
        turno = self._pendiente_del_paciente_logueado()
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, "Reservas pendientes de pago")
        self.assertContains(r, "Pendiente de pago")
        hora_limite = timezone.localtime(turno.retenido_hasta).strftime("%H:%M")
        self.assertContains(r, f"Completá el pago antes de las {hora_limite} o el horario se libera")
        self.assertContains(r, reverse("turnos:cancelar_turno_paciente", args=[turno.pk]))
        self.assertNotContains(r, reverse("turnos:reprogramar_turno_paciente", args=[turno.pk]))
        # Reprogramarlo no está permitido (no es un turno todavía).
        self.assertEqual(
            self.client.get(reverse("turnos:reprogramar_turno_paciente", args=[turno.pk])).status_code,
            404,
        )

    def test_paciente_con_pago_en_proceso_no_ve_cancelar(self):
        turno = self._pendiente_del_paciente_logueado()
        cambiar_estado_pago(turno.pagos.get(), Pago.ESTADO_EN_PROCESO, EventoPago.ORIGEN_WEBHOOK)
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, "Mercado Pago está procesando tu pago")
        self.assertNotContains(r, reverse("turnos:cancelar_turno_paciente", args=[turno.pk]))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("turnos:cancelar_turno_paciente", args=[turno.pk]))
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    def test_vencido_no_aparece_en_mis_turnos(self):
        self._pendiente_del_paciente_logueado()
        with self._en(timedelta(minutes=25)):
            r = self.client.get(reverse("turnos:agenda"))
        self.assertNotContains(r, "Reservas pendientes de pago")

    def test_paciente_cancela_el_pendiente_de_pago(self):
        turno = self._pendiente_del_paciente_logueado()
        url = reverse("turnos:cancelar_turno_paciente", args=[turno.pk])
        self.assertContains(self.client.get(url), "Sí, cancelar la reserva")
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(url)
        self.assertRedirects(r, reverse("turnos:agenda"), fetch_redirect_response=False)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CANCELADO)
        self.assertTrue(turno.retencion_liberada)
        pago = turno.pagos.get()
        self.assertEqual(pago.estado, Pago.ESTADO_CANCELADO)
        evento = pago.eventos.get()
        self.assertEqual(evento.origen, EventoPago.ORIGEN_SISTEMA)
        self.assertEqual(evento.actor_id, self.paciente.pk)
        self.assertIn(time(10), horarios_disponibles(self.psicologo, self.fecha))
        # El profesional nunca se enteró de la reserva: no se le avisa.
        self.assertEqual(mail.outbox, [])

    def test_otro_paciente_no_puede_cancelar_el_pendiente(self):
        turno = self._pendiente_del_paciente_logueado()
        self.client.force_login(self.paciente_ajeno)
        url = reverse("turnos:cancelar_turno_paciente", args=[turno.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    # -- borrado -------------------------------------------------------------

    def test_eliminar_turno_con_pagos_no_da_500_y_no_lo_borra(self):
        _respuesta, turno = self._reservar_con_pago()
        services_mod.confirmar_turno_pagado(turno)
        self.client.force_login(self.psicologo)
        r = self.client.post(reverse("turnos:eliminar_turno", args=[turno.pk]), follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Este turno tiene pagos registrados: cancelalo en lugar de eliminarlo")
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())

    def test_clean_no_exige_cartera_en_pendiente_pago(self):
        turno = Turno(
            psicologo=self.psicologo, paciente=self.paciente_ajeno, fecha=self.fecha,
            hora=time(9), modalidad=Turno.MODALIDAD_VIRTUAL, precio=Decimal("1"),
            estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=self.ahora + timedelta(minutes=20),
        )
        turno.full_clean()
        turno.save()


@override_settings(MP_HABILITADO=True)
class ReservaConPagoRevisionTests(_ReservaConPagoMixin, TestCase):
    """Revisión de P2: cuenta nueva, orden de locks y carreras con el Pago."""

    def _retencion_directa(self, hora, paciente=None):
        turno = Turno.objects.create(
            psicologo=self.psicologo, paciente=paciente or self.paciente,
            fecha=self.fecha, hora=hora, modalidad=Turno.MODALIDAD_VIRTUAL,
            precio=Decimal("20000"), estado=Turno.ESTADO_PENDIENTE_PAGO,
            retenido_hasta=self.ahora + timedelta(minutes=20),
        )
        crear_pago(turno, Decimal("5000"), "ARS")
        return turno

    # -- 1. cuenta nueva ----------------------------------------------------

    def test_cuenta_nueva_con_pago_recibe_solo_el_link_de_contrasena(self):
        respuesta, turno = self._reservar_con_pago()
        self.assertContains(respuesta, "crear tu contraseña")
        paciente = turno.paciente
        self.assertFalse(paciente.has_usable_password())
        self.assertEqual(len(mail.outbox), 1)
        aviso = mail.outbox[0]
        self.assertEqual(aviso.to, [paciente.email])
        self.assertEqual(aviso.subject, "Creá tu contraseña de Psiquito")
        self.assertIsNotNone(RE_LINK_CONTRASENA.search(aviso.body))
        # Sin datos del turno ni del profesional.
        for dato in ("Ana Horarios", "09:00", "quedó reservado", "$"):
            self.assertNotIn(dato, aviso.body)
        # P4 sabe que tiene que mandar el link de nuevo con el aviso post-pago.
        self.assertFalse(Paciente.objects.get(pk=paciente.pk).has_usable_password())

    def test_paciente_existente_con_pago_no_recibe_mails(self):
        self._pedir_reserva(email=self.paciente.email)
        with self._en(timedelta(minutes=1)):
            respuesta = self._confirmar_desde_el_mail()
        self.assertContains(respuesta, "falta el pago")
        self.assertNotContains(respuesta, "crear tu contraseña")
        self.assertEqual(mail.outbox, [])
        turno = Turno.objects.get(psicologo=self.psicologo, hora=time(9))
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    # -- 2. carreras con el pago -------------------------------------------

    def test_pago_aprobado_antes_del_barrido_no_se_vence(self):
        turno = self._retencion_directa(time(9))
        pago = turno.pagos.get()
        cambiar_estado_pago(pago, Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        with self._en(timedelta(minutes=30)):
            self.assertEqual(services_mod.liberar_pagos_vencidos(), 0)
        turno.refresh_from_db()
        pago.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(pago.estado, Pago.ESTADO_APROBADO)

    def test_pago_que_cambia_despues_de_elegir_candidatos_no_se_libera(self):
        # Simula la carrera: el turno ya fue elegido como vencido y, antes de
        # bloquear sus pagos, el webhook lo aprobó.
        turno = self._retencion_directa(time(9))
        cambiar_estado_pago(turno.pagos.get(), Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        with transaction.atomic():
            liberado = services_mod._liberar_pendiente_pago(
                Turno.objects.select_for_update().get(pk=turno.pk),
                Pago.ESTADO_VENCIDO, EventoPago.ORIGEN_VENCIMIENTO,
            )
        self.assertFalse(liberado)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertFalse(turno.retencion_liberada)

    def test_paciente_no_cancela_con_pago_aprobado(self):
        turno = self._retencion_directa(time(9))
        cambiar_estado_pago(turno.pagos.get(), Pago.ESTADO_APROBADO, EventoPago.ORIGEN_WEBHOOK)
        with self.assertRaises(services_mod.CambioNoPermitido):
            services_mod.cancelar_pendiente_pago_paciente(turno, self.paciente)
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)

    def _cambiar_estado_que_falla_para(self, pago_fallido):
        real = services_mod.cambiar_estado_pago

        def falso(pago, nuevo_estado, *args, **kwargs):
            if pago_fallido is None or pago.pk == pago_fallido.pk:
                raise TransicionPagoInvalida(pago.estado, nuevo_estado)
            return real(pago, nuevo_estado, *args, **kwargs)

        return mock.patch.object(services_mod, "cambiar_estado_pago", side_effect=falso)

    def test_transicion_invalida_en_un_turno_no_rompe_el_barrido(self):
        conflictivo = self._retencion_directa(time(9))
        normal = self._retencion_directa(time(10))
        with self._cambiar_estado_que_falla_para(conflictivo.pagos.get()):
            with self._en(timedelta(minutes=30)), self.assertLogs("pagos", "WARNING") as logs:
                self.assertEqual(services_mod.liberar_pagos_vencidos(), 1)
        conflictivo.refresh_from_db()
        normal.refresh_from_db()
        # El conflictivo queda como estaba (savepoint revertido), el otro se libera.
        self.assertEqual(conflictivo.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertFalse(conflictivo.retencion_liberada)
        self.assertEqual(conflictivo.pagos.get().estado, Pago.ESTADO_PENDIENTE)
        self.assertEqual(normal.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(normal.pagos.get().estado, Pago.ESTADO_VENCIDO)
        texto = "\n".join(logs.output)
        self.assertIn(f"turno {conflictivo.pk}", texto)
        self.assertNotIn(self.paciente.email, texto)

    def test_transicion_invalida_no_rompe_la_reserva_de_otra_persona(self):
        self._retencion_directa(time(9))
        with self._cambiar_estado_que_falla_para(None):
            with self._en(timedelta(minutes=30)), self.assertLogs("pagos", "WARNING"):
                nueva, _tipo = services_mod.reservar_turno_publico(
                    self.psicologo,
                    {"fecha": self.fecha, "hora": time(10), "modalidad": Turno.MODALIDAD_VIRTUAL},
                    {"email": "otra@example.com", "nombre": "Otra", "apellido": "Persona"},
                )
        self.assertEqual(nueva.estado, Turno.ESTADO_POR_VERIFICAR)

    def test_transicion_invalida_en_la_cancelacion_del_paciente_no_da_500(self):
        turno = self._retencion_directa(time(9))
        self.client.force_login(self.paciente)
        url = reverse("turnos:cancelar_turno_paciente", args=[turno.pk])
        with self._cambiar_estado_que_falla_para(None), self.assertLogs("pagos", "WARNING"):
            r = self.client.post(url, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "no pudimos cancelar la reserva")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE_PAGO)
        self.assertEqual(turno.pagos.get().estado, Pago.ESTADO_PENDIENTE)

    def test_confirmar_turno_pagado_bloquea_el_pago_del_turno(self):
        turno = self._retencion_directa(time(9))
        otro = self._retencion_directa(time(10))
        resultado, _ = services_mod.confirmar_turno_pagado(turno, pago=otro.pagos.get())
        self.assertEqual(resultado, services_mod.PAGO_TURNO_NO_DISPONIBLE)
        resultado, _ = services_mod.confirmar_turno_pagado(turno, pago=turno.pagos.get())
        self.assertEqual(resultado, services_mod.PAGO_TURNO_CONFIRMADO)

    # -- 3. aviso con el pago en proceso -------------------------------------

    def test_verificar_y_reserva_confirmada_respetan_pago_en_proceso(self):
        self._pedir_reserva()
        link = RE_LINK_VERIFICAR.search(mail.outbox[-1].body).group(1)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(link)
        turno = Turno.objects.get(psicologo=self.psicologo, hora=time(9))
        self.assertContains(self.client.get(link), "Completá el pago antes de las")
        cambiar_estado_pago(turno.pagos.get(), Pago.ESTADO_EN_PROCESO, EventoPago.ORIGEN_WEBHOOK)
        r = self.client.get(link)
        self.assertContains(r, "Mercado Pago está procesando tu pago")
        self.assertNotContains(r, "Completá el pago antes de las")

        respuesta = render_to_string(
            "turnos/reserva_confirmada.html",
            {"turno": services_mod.anotar_pago_en_proceso(turno),
             "psicologo": self.psicologo, "pendiente_pago": True},
        )
        self.assertIn("Mercado Pago está procesando tu pago", respuesta)
        self.assertNotIn("Completá el pago antes de las", respuesta)


# --- "Cobrar para confirmar": turnos que agenda el profesional ---

from pagos.models import (  # noqa: E402
    ConfiguracionCobro as ConfigCobro,
    CuentaMercadoPago as CuentaMP,
    Pago as PagoMP,
)

from .services import (  # noqa: E402
    RESPUESTA_REQUIERE_PAGO,
    responder_reconfirmacion,
)

from .templatetags.formato import formato_pesos_ui  # noqa: E402

INIT_POINT_MP = "https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=cpc-1"


class _CobroParaConfirmarMixin(_BloqueosMixin):
    """Professional charging a 5000 deposit, with a usable MP account (20000 turnos)."""

    def setUp(self):
        self._configurar_agenda()
        self.psicologo.precio_turno = Decimal("20000.00")
        self.psicologo.save(update_fields=["precio_turno"])
        self.config = ConfigCobro.objects.create(
            psicologo=self.psicologo,
            modo=ConfigCobro.MODO_SENA_FIJA,
            monto_fijo=Decimal("5000"),
        )
        self.cuenta_mp = CuentaMP.objects.create(
            psicologo=self.psicologo, mp_user_id="555000222", access_token_cifrado="-",
            refresh_token_cifrado="-", vence_en=timezone.now() + timedelta(days=150),
            live_mode=False,
        )
        self.client.force_login(self.psicologo)

    def _datos(self, **extra):
        return {
            "fecha": self.fecha.isoformat(),
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "20000.00",
            "modo_paciente": "existente",
            "paciente": str(self.paciente.pk),
            "repetir": "no",
            **extra,
        }

    def _crear(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("turnos:crear_turno"), self._datos(**extra))

    def _turno_con_cobro(self, fecha=None, hora=time(10), **extra):
        turno = self._turno(fecha or self.fecha, hora, estado=Turno.ESTADO_PENDIENTE)
        Turno.objects.filter(pk=turno.pk).update(
            cobro_para_confirmar=True, precio=Decimal("20000.00"), **extra
        )
        turno.refresh_from_db()
        return turno

    def _url_respuesta(self, turno, accion=ACCION_CONFIRMAR):
        return reverse(
            "turnos:responder_turno", args=[turno.pk, generar_token_accion(turno, accion)]
        )


@override_settings(MP_HABILITADO=True)
class CobroParaConfirmarFormularioTests(_CobroParaConfirmarMixin, TestCase):
    def test_opcion_disponible_con_el_monto_de_la_configuracion(self):
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertContains(respuesta, "<legend>Cobro</legend>")
        self.assertContains(respuesta, "Sin cobrar")
        contenido = respuesta.content.decode()
        self.assertRegex(contenido, r"Cobrar para confirmar \(\$\s5\.000\)")
        self.assertNotIn("disabled", re.search(r'<input[^>]*value="si"[^>]*>', contenido).group(0))
        # Por defecto, la opción de la configuración ("Sin cobrar").
        self.assertEqual(respuesta.context["form"].initial["cobro"], "no")
        self.config.cobrar_turnos_del_profesional = True
        self.config.save()
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertEqual(respuesta.context["form"].initial["cobro"], "si")

    def test_no_disponible_muestra_la_opcion_deshabilitada_con_el_motivo(self):
        casos = (
            ("sin cuenta", lambda: CuentaMP.objects.all().delete(), "vinculá tu cuenta de Mercado Pago"),
            ("sin pago", lambda: ConfigCobro.objects.update(modo=ConfigCobro.MODO_SIN_PAGO), "Sin pago"),
        )
        for nombre, preparar, texto in casos:
            with self.subTest(nombre), transaction.atomic():
                preparar()
                respuesta = self.client.get(reverse("turnos:crear_turno"))
                contenido = respuesta.content.decode()
                opcion = re.search(r'<input[^>]*value="si"[^>]*>', contenido).group(0)
                self.assertIn("disabled", opcion)
                self.assertIn('aria-describedby="id_cobro-motivo"', opcion)
                self.assertIn('id="id_cobro-motivo"', contenido)
                self.assertIn(texto, contenido)
                self.assertEqual(respuesta.context["form"].initial["cobro"], "no")
                transaction.set_rollback(True)

    def _opcion_si(self, respuesta):
        return re.search(r'<input[^>]*value="si"[^>]*>', respuesta.content.decode()).group(0)

    def test_precio_inicial_cero_no_deshabilita_la_opcion(self):
        ConfigCobro.objects.update(modo=ConfigCobro.MODO_TOTAL)
        Psicologo.objects.filter(pk=self.psicologo.pk).update(precio_turno=0)
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertNotIn("disabled", self._opcion_si(respuesta))
        self.assertContains(respuesta, "Cobrar para confirmar (según el precio del turno)")
        self.assertNotContains(respuesta, "No podés cobrar este turno")
        # Datos para que turnos.js recalcule el monto con el precio.
        self.assertContains(respuesta, 'data-cobro-modo="total"')
        # El servidor valida con el precio enviado.
        respuesta = self._crear(cobro="si", precio="0")
        self.assertIn("nada para cobrar", str(respuesta.context["form"].errors["cobro"]))
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(self._crear(cobro="si", precio="12000").status_code, 302)
        self.assertTrue(Turno.objects.get(psicologo=self.psicologo).cobro_para_confirmar)

    def test_porcentaje_aclara_que_depende_del_precio(self):
        ConfigCobro.objects.update(
            modo=ConfigCobro.MODO_SENA_PORCENTAJE, porcentaje=Decimal("30"), monto_fijo=None
        )
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertRegex(
            respuesta.content.decode(),
            r"Cobrar para confirmar \(\$\s6\.000, según el precio del turno\)",
        )
        self.assertContains(respuesta, 'data-cobro-porcentaje="30.00"')
        # Re-render con errores: la etiqueta usa el precio enviado.
        respuesta = self._crear(cobro="si", precio="10000", hora="25:00")
        self.assertRegex(
            respuesta.content.decode(),
            r"Cobrar para confirmar \(\$\s3\.000, según el precio del turno\)",
        )

    def test_estado_distinto_de_sin_confirmar_no_cobra_por_defecto_y_avisa(self):
        self.config.cobrar_turnos_del_profesional = True
        self.config.save()
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertEqual(respuesta.context["form"].initial["cobro"], "si")
        self.assertRegex(
            respuesta.content.decode(), r"<p[^>]*data-cobro-solo-sin-confirmar hidden>"
        )
        form = TurnoForm(initial={"estado": Turno.ESTADO_CONFIRMADO}, psicologo=self.psicologo)
        self.assertEqual(form.initial["cobro"], "no")
        self.assertTrue(form.cobro_solo_sin_confirmar)
        # Enviado con otro estado: se muestra la aclaración (sin "hidden").
        respuesta = self._crear(cobro="si", estado=Turno.ESTADO_CONFIRMADO)
        self.assertTrue(respuesta.context["form"].cobro_solo_sin_confirmar)
        self.assertRegex(
            respuesta.content.decode(), r"<p[^>]*data-cobro-solo-sin-confirmar>"
        )

    def test_editar_no_deja_quitar_el_cobro_con_un_link_de_pago_vivo(self):
        turno = self._turno_con_cobro()
        pago = PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            mp_preference_id="pref-1", mp_init_point=INIT_POINT_MP,
        )
        url = reverse("turnos:editar_turno", args=[turno.pk])
        datos = {
            "fecha": self.fecha.isoformat(), "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL, "estado": Turno.ESTADO_PENDIENTE,
            "precio": "20000.00", "cobro": "no",
        }
        respuesta = self.client.post(url, datos)
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn("link de pago", str(respuesta.context["form"].errors["cobro"]))
        turno.refresh_from_db()
        self.assertTrue(turno.cobro_para_confirmar)
        # Sin preferencia (nunca abrió el link de MP): se puede quitar.
        PagoMP.objects.filter(pk=pago.pk).update(mp_preference_id="", mp_init_point="")
        self.assertEqual(self.client.post(url, datos).status_code, 302)
        turno.refresh_from_db()
        self.assertFalse(turno.cobro_para_confirmar)

    def test_precio_gigante_o_invalido_es_error_del_form_nunca_500(self):
        ConfigCobro.objects.update(
            modo=ConfigCobro.MODO_SENA_PORCENTAJE, porcentaje=Decimal("30"), monto_fijo=None
        )
        turno = self._turno_con_cobro()
        url_editar = reverse("turnos:editar_turno", args=[turno.pk])
        for precio in ("1e30", "1e999", "abc", "9" * 30, "-5", "Infinity", "NaN"):
            with self.subTest(precio=precio):
                respuesta = self._crear(cobro="si", precio=precio)
                self.assertEqual(respuesta.status_code, 200)
                self.assertIn("precio", respuesta.context["form"].errors)
                respuesta = self.client.post(url_editar, {
                    "fecha": self.fecha.isoformat(), "hora": "10:00",
                    "modalidad": Turno.MODALIDAD_PRESENCIAL,
                    "estado": Turno.ESTADO_PENDIENTE, "precio": precio, "cobro": "si",
                })
                self.assertEqual(respuesta.status_code, 200)
                self.assertIn("precio", respuesta.context["form"].errors)
        self.assertEqual(Turno.objects.filter(psicologo=self.psicologo).count(), 1)

    def test_monto_y_formato_no_fallan_con_valores_fuera_de_rango(self):
        config = ConfigCobro(modo=ConfigCobro.MODO_SENA_PORCENTAJE, porcentaje=Decimal("30"))
        for valor in (Decimal("1e30"), Decimal("9" * 40), "1e999", "abc", Decimal("NaN")):
            with self.subTest(valor=valor):
                self.assertIsNone(config.monto_a_cobrar(valor))
                self.assertEqual(formato_pesos_ui(valor), "—")
        self.assertIsNone(config.monto_a_cobrar(Decimal("1e999")))

    def test_configuracion_incompleta_deshabilita_con_su_motivo(self):
        ConfigCobro.objects.update(modo=ConfigCobro.MODO_SENA_FIJA, monto_fijo=None)
        respuesta = self.client.get(reverse("turnos:crear_turno"))
        self.assertIn("disabled", self._opcion_si(respuesta))
        self.assertContains(respuesta, "Completá la configuración de cobro")
        self.assertNotContains(respuesta, "nada para cobrar")
        self.assertNotContains(respuesta, "según el precio del turno")

    def test_editar_con_pago_creado_muestra_su_monto_y_no_recalcula(self):
        turno = self._turno_con_cobro()
        PagoMP.objects.create(turno=turno, psicologo=self.psicologo, monto=Decimal("4000"))
        respuesta = self.client.get(reverse("turnos:editar_turno", args=[turno.pk]))
        self.assertRegex(respuesta.content.decode(), r"Cobrar para confirmar \(\$\s4\.000\)")
        self.assertNotContains(respuesta, "data-cobro-modo")
        self.assertContains(respuesta, "data-cobro-anuncio")
        self.assertContains(respuesta, 'role="status"')

    def test_mover_el_turno_permite_quitar_el_cobro_con_link_vivo(self):
        turno = self._turno_con_cobro()
        pago = PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            mp_preference_id="pref-1", mp_init_point=INIT_POINT_MP,
        )
        url = reverse("turnos:editar_turno", args=[turno.pk])
        respuesta = self.client.post(url, {
            "fecha": self.fecha.isoformat(), "hora": "11:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL, "estado": Turno.ESTADO_PENDIENTE,
            "precio": "20000.00", "cobro": "no",
        })
        self.assertEqual(respuesta.status_code, 302, getattr(respuesta, "context", None)
                         and respuesta.context["form"].errors)
        turno.refresh_from_db()
        self.assertFalse(turno.cobro_para_confirmar)
        self.assertEqual(turno.hora, time(11))
        pago.refresh_from_db()
        self.assertEqual((pago.mp_preference_id, pago.mp_init_point), ("", ""))

    @override_settings(MP_HABILITADO=False)
    def test_mp_deshabilitado_no_deja_cobrar(self):
        respuesta = self._crear(cobro="si")
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn("deshabilitados", str(respuesta.context["form"].errors["cobro"]))
        self.assertFalse(Turno.objects.filter(cobro_para_confirmar=True).exists())

    def test_validacion_en_el_servidor_sin_cuenta(self):
        self.cuenta_mp.delete()
        respuesta = self._crear(cobro="si")
        self.assertIn("cobro", respuesta.context["form"].errors)
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(mail.outbox, [])

    def test_estado_distinto_de_sin_confirmar_con_cobro_es_error(self):
        respuesta = self._crear(cobro="si", estado=Turno.ESTADO_CONFIRMADO)
        self.assertIn(
            "solo se puede usar con el estado", str(respuesta.context["form"].errors["cobro"])
        )
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())

    def test_el_servicio_revalida_bajo_el_lock(self):
        datos = {
            "fecha": self.fecha, "hora": time(9), "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_CONFIRMADO, "precio": Decimal("20000"),
            "cobro_para_confirmar": True,
        }
        with self.assertRaises(services_mod.CobroParaConfirmarNoDisponible):
            guardar_turno_con_paciente(
                self.psicologo, datos, paciente=self.paciente, paciente_de_cartera=True
            )

    def test_series_ignoran_el_cobro(self):
        form = TurnoForm(
            self._datos(
                cobro="si", estado=Turno.ESTADO_CONFIRMADO, repetir="semanal",
                termina="sesiones", sesiones="3",
            ),
            psicologo=self.psicologo,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.es_serie)
        self.assertFalse(form.cleaned_data["cobro_para_confirmar"])
        # La plantilla marca el bloque para ocultarlo al elegir "Repetir".
        self.assertContains(self.client.get(reverse("turnos:crear_turno")), "data-cobro-campos")

    def test_crear_con_cobro_paciente_existente_manda_el_mail_de_pago(self):
        respuesta = self._crear(cobro="si")
        self.assertEqual(respuesta.status_code, 302)
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertTrue(turno.cobro_para_confirmar)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertIsNone(turno.retenido_hasta)
        self.assertFalse(PagoMP.objects.exists())
        (mensaje,) = mail.outbox
        self.assertEqual(mensaje.to, [self.paciente.email])
        self.assertIn("para confirmarlo", mensaje.subject)
        self.assertIn(f"Tenés un turno el {turno.fecha:%d/%m} a las 09:00 hs", mensaje.body)
        self.assertRegex(mensaje.body, r"Pagá \$\s5\.000 para confirmarlo")
        self.assertIn(f"/turno/{turno.pk}/respuesta/", mensaje.body)
        html = mensaje.alternatives[0][0]
        self.assertIn("Pagar para confirmar", html)
        self.assertIn("No puedo ir", html)

    def test_crear_con_cobro_paciente_nuevo_manda_un_solo_mail(self):
        respuesta = self._crear(
            cobro="si", modo_paciente="nuevo", paciente="",
            email="nueva.cobro@example.com", nombre="Nora", apellido="Cobro",
            telefono="1177778888",
        )
        self.assertEqual(respuesta.status_code, 302)
        (mensaje,) = mail.outbox
        self.assertEqual(mensaje.to, ["nueva.cobro@example.com"])
        self.assertIn("pagalo para confirmarlo", mensaje.subject)
        self.assertIn("creá tu contraseña", mensaje.body)
        self.assertRegex(mensaje.body, r"Pagá \$\s5\.000 para confirmarlo")
        self.assertIn("/respuesta/", mensaje.body)

    def test_crear_sin_cobro_no_manda_mail_de_pago(self):
        self._crear(cobro="no")
        turno = Turno.objects.get(psicologo=self.psicologo)
        self.assertFalse(turno.cobro_para_confirmar)
        self.assertEqual(mail.outbox, [])

    def test_editar_y_activar_el_cobro_manda_el_mail_una_vez(self):
        turno = self._turno(self.fecha, time(10), estado=Turno.ESTADO_PENDIENTE)
        url = reverse("turnos:editar_turno", args=[turno.pk])
        datos = {
            "fecha": self.fecha.isoformat(), "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL, "estado": Turno.ESTADO_PENDIENTE,
            "precio": "20000.00", "cobro": "si",
        }
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url, datos).status_code, 302)
        turno.refresh_from_db()
        self.assertTrue(turno.cobro_para_confirmar)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("para confirmarlo", mail.outbox[0].subject)
        # Guardar otra vez sin cambiar el cobro no repite el mail.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {**datos, "modalidad": Turno.MODALIDAD_VIRTUAL})
        self.assertEqual(len(mail.outbox), 1)

    def test_editar_un_turno_pagado_muestra_pagado_y_no_deja_cambiar(self):
        turno = self._turno_con_cobro()
        PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_APROBADO,
        )
        Turno.objects.filter(pk=turno.pk).update(estado=Turno.ESTADO_CONFIRMADO)
        url = reverse("turnos:editar_turno", args=[turno.pk])
        respuesta = self.client.get(url)
        self.assertContains(respuesta, "Pagado")
        self.assertNotContains(respuesta, 'name="cobro"')
        self.client.post(url, {
            "fecha": self.fecha.isoformat(), "hora": "10:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL, "estado": Turno.ESTADO_CONFIRMADO,
            "precio": "20000.00", "cobro": "no",
        })
        turno.refresh_from_db()
        self.assertTrue(turno.cobro_para_confirmar)
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)

    def test_lista_y_calendario_muestran_pago_pendiente_y_pagado(self):
        turno = self._turno_con_cobro()
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertContains(respuesta, "Pago pendiente")
        semana = self.client.get(
            reverse("turnos:calendario"), {"vista": "semana", "fecha": self.fecha.isoformat()}
        )
        self.assertContains(semana, "Pago pendiente")
        PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_APROBADO,
        )
        Turno.objects.filter(pk=turno.pk).update(estado=Turno.ESTADO_CONFIRMADO)
        respuesta = self.client.get(reverse("turnos:agenda"))
        self.assertContains(respuesta, "Pagado")
        self.assertNotContains(respuesta, "Pago pendiente")


@override_settings(MP_HABILITADO=True)
class CobroParaConfirmarLinkTests(_CobroParaConfirmarMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.client.logout()
        self.turno = self._turno_con_cobro()
        self.url = self._url_respuesta(self.turno)

    def test_get_impago_muestra_el_pago(self):
        respuesta = self.client.get(self.url)
        self.assertEqual(respuesta.status_code, 200)
        contenido = respuesta.content.decode()
        self.assertIn("Pagá para confirmar tu turno", contenido)
        self.assertIn(str(self.psicologo), contenido)
        self.assertIn("Presencial", contenido)
        self.assertRegex(contenido, r'class="monto-a-pagar".*\$\s5\.000')
        self.assertIn("Al aprobarse el pago tu turno queda confirmado.", contenido)
        self.assertIn('<button type="submit" class="btn-mp">', contenido)
        self.assertIn("No puedo ir", contenido)
        self.assertIn(self._url_respuesta(self.turno, ACCION_CANCELAR), contenido)
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)
        self.assertFalse(PagoMP.objects.exists())

    def test_post_sin_aceptar_la_politica_no_crea_el_pago(self):
        respuesta = self.client.post(self.url)
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "tenés que aceptar la política")
        self.assertFalse(PagoMP.objects.exists())
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)

    def test_post_crea_el_pago_y_va_a_mercado_pago_sin_confirmar(self):
        with mock.patch("pagos.services.cuentas.token_de", return_value="TOKEN"), \
                mock.patch(
                    "pagos.services.mp.crear_preferencia", return_value=("cpc-1", INIT_POINT_MP)
                ) as crear:
            respuesta = self.client.post(self.url, {"acepta_politica": "on"})
            self.assertRedirects(respuesta, INIT_POINT_MP, fetch_redirect_response=False)
            # Reintento: reutiliza el pago y su preferencia.
            self.client.post(self.url, {"acepta_politica": "on"})
        crear.assert_called_once()
        pago = PagoMP.objects.get()
        self.assertEqual(pago.estado, PagoMP.ESTADO_PENDIENTE)
        self.assertEqual(pago.monto, Decimal("5000.00"))
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_PENDIENTE)

    def test_profesional_sin_cuenta_muestra_el_motivo(self):
        self.cuenta_mp.delete()
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "no puede recibir pagos online")
        self.assertNotContains(respuesta, 'class="btn-mp"')

    def test_pagado_muestra_que_esta_confirmado(self):
        PagoMP.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_APROBADO,
        )
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CONFIRMADO)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Tu pago ya se acreditó")
        self.assertNotContains(respuesta, 'class="btn-mp"')

    def test_en_proceso_no_ofrece_pagar_de_nuevo(self):
        PagoMP.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_EN_PROCESO,
        )
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "Mercado Pago está procesando tu pago")
        self.assertNotContains(respuesta, 'class="btn-mp"')

    def test_cancelado_muestra_el_estado(self):
        Turno.objects.filter(pk=self.turno.pk).update(estado=Turno.ESTADO_CANCELADO)
        respuesta = self.client.get(self.url)
        self.assertContains(respuesta, "ya está cancelado")
        self.assertNotContains(respuesta, 'class="btn-mp"')
        self.assertEqual(self.client.post(self.url, {"acepta_politica": "on"}).status_code, 200)
        self.assertFalse(PagoMP.objects.exists())

    def test_token_invalido_o_reprogramado(self):
        malo = reverse("turnos:responder_turno", args=[self.turno.pk, "basura"])
        self.assertEqual(self.client.get(malo).status_code, 400)
        Turno.objects.filter(pk=self.turno.pk).update(hora=time(9))
        self.assertContains(self.client.get(self.url), "cambió de día", status_code=400)

    def test_no_puedo_ir_sigue_cancelando(self):
        url = self._url_respuesta(self.turno, ACCION_CANCELAR)
        with self.captureOnCommitCallbacks(execute=True):
            respuesta = self.client.post(url)
        self.assertContains(respuesta, "Cancelaste el turno")
        self.turno.refresh_from_db()
        self.assertEqual(self.turno.estado, Turno.ESTADO_CANCELADO)

    def test_confirmar_sin_pagar_nunca_confirma(self):
        _token_turno, _accion, fecha_hora = services_mod.validar_token_accion(
            self.url.rstrip("/").split("/")[-1], self.turno.pk
        )
        resultado, turno = responder_reconfirmacion(self.turno, ACCION_CONFIRMAR, fecha_hora)
        self.assertEqual(resultado, RESPUESTA_REQUIERE_PAGO)
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_el_link_de_pago_sirve_hasta_el_dia_del_turno(self):
        lejano = self._turno_con_cobro(fecha=self.fecha + timedelta(days=200), hora=time(9))
        url = self._url_respuesta(lejano)
        url_cancelar = self._url_respuesta(lejano, ACCION_CANCELAR)
        comun = self._turno(self.fecha + timedelta(days=200), time(11), estado=Turno.ESTADO_PENDIENTE)
        url_comun = self._url_respuesta(comun, ACCION_CANCELAR)
        with mock.patch("turnos.services.MAX_EDAD_TOKEN_SEGUNDOS", -1):
            respuesta = self.client.get(url)
            self.assertContains(respuesta, "Pagá para confirmar tu turno")
            # "No puedo ir" del mismo mail vence junto con el de pagar.
            cancelar = self.client.get(url_cancelar)
            self.assertEqual(cancelar.status_code, 200)
            self.assertNotContains(cancelar, "venció")
            # Los links de turnos sin cobro mantienen el tope.
            self.assertContains(self.client.get(url_comun), "venció", status_code=400)
        # Pasado el día del turno, ya no.
        manana = lejano.fecha + timedelta(days=1)
        with mock.patch("turnos.services.MAX_EDAD_TOKEN_SEGUNDOS", -1), \
                mock.patch("django.utils.timezone.localdate", return_value=manana):
            self.assertContains(self.client.get(url), "venció", status_code=400)
            self.assertContains(self.client.get(url_cancelar), "venció", status_code=400)

    def test_link_extendido_vence_si_el_turno_ya_no_cobra(self):
        lejano = self._turno_con_cobro(fecha=self.fecha + timedelta(days=200), hora=time(9))
        urls = [self._url_respuesta(lejano, accion) for accion in (ACCION_CONFIRMAR, ACCION_CANCELAR)]
        Turno.objects.filter(pk=lejano.pk).update(cobro_para_confirmar=False)
        for url in urls:
            with self.subTest(url=url):
                # Dentro de la vigencia normal sigue sirviendo.
                self.assertEqual(self.client.get(url).status_code, 200)
                # Pasada la vigencia normal, la extendida ya no aplica.
                with mock.patch("turnos.services.MAX_EDAD_TOKEN_SEGUNDOS", -1):
                    self.assertContains(self.client.get(url), "venció", status_code=400)

    def test_mis_turnos_sin_consultas_por_turno_con_cobro(self):
        def consultas():
            with CaptureQueriesContext(connection) as ctx:
                datos = services_mod.datos_agenda_paciente(self.paciente)
            self.assertTrue(
                all(t.cobro_pendiente for t in datos["turnos"] if t.cobro_para_confirmar)
            )
            return len(ctx.captured_queries)

        PagoMP.objects.create(
            turno=self.turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_RECHAZADO,
        )
        una = consultas()
        for hora in (time(11), time(12), time(13)):
            turno = self._turno_con_cobro(hora=hora)
            PagoMP.objects.create(
                turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            )
        self._turno_con_cobro(hora=time(14))  # sin pago todavía
        self.assertEqual(consultas(), una)

    def test_mis_turnos_ofrece_el_boton_de_pago(self):
        self.client.force_login(self.paciente)
        respuesta = self.client.get(reverse("turnos:agenda"))
        contenido = respuesta.content.decode()
        self.assertIn("Pago pendiente", contenido)
        link = re.search(
            r'<a href="([^"]*/turno/%d/respuesta/[^"]+)" class="btn-mp">' % self.turno.pk, contenido
        )
        self.assertIsNotNone(link)
        self.assertRegex(contenido, r"Pagar \$\s5\.000 con Mercado Pago")
        self.assertContains(self.client.get(link.group(1)), "Pagá para confirmar tu turno")


@override_settings(MP_HABILITADO=True)
class CobroParaConfirmarRecordatorioTests(_CobroParaConfirmarMixin, TestCase):
    def test_el_recordatorio_pide_pagar_para_confirmar(self):
        manana = timezone.localdate() + timedelta(days=1)
        turno = self._turno_con_cobro(fecha=manana)
        comun = self._turno(manana, time(12), estado=Turno.ESTADO_PENDIENTE)
        Turno.objects.update(creado_en=timezone.now() - timedelta(days=3))
        call_command("enviar_reconfirmaciones", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(len(mail.outbox), 2)
        por_turno = {
            t.pk: m for m in mail.outbox for t in (turno, comun)
            if f"/turno/{t.pk}/respuesta/" in m.body
        }
        con_cobro, sin_cobro = por_turno[turno.pk], por_turno[comun.pk]
        self.assertIn("Pagar para confirmar", con_cobro.body)
        self.assertNotIn("Confirmo asistencia", con_cobro.body)
        self.assertIn("No puedo ir", con_cobro.body)
        self.assertRegex(con_cobro.body, r"pagá \$\s5\.000 para confirmarlo")
        self.assertIn("Pagar para confirmar", con_cobro.alternatives[0][0])
        self.assertIn("Confirmo asistencia", sin_cobro.body)
        self.assertNotIn("Pagar para confirmar", sin_cobro.body)

    def test_recordatorio_con_el_pago_en_proceso(self):
        manana = timezone.localdate() + timedelta(days=1)
        turno = self._turno_con_cobro(fecha=manana)
        PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_EN_PROCESO,
        )
        Turno.objects.update(creado_en=timezone.now() - timedelta(days=3))
        call_command("enviar_reconfirmaciones", stdout=StringIO(), stderr=StringIO())
        (mensaje,) = mail.outbox
        self.assertIn("se está procesando", mensaje.subject)
        html = mensaje.alternatives[0][0]
        for contenido in (mensaje.body, html):
            self.assertIn("Tu pago se está procesando", contenido)
            self.assertNotIn("Confirmo asistencia", contenido)
            self.assertNotIn("Pagar para confirmar", contenido)
            self.assertIn("No puedo ir", contenido)


@override_settings(MP_HABILITADO=True)
class CobroParaConfirmarReprogramacionTests(_CobroParaConfirmarMixin, TestCase):
    def test_el_paciente_mueve_un_turno_pagado_y_sigue_confirmado(self):
        turno = self._turno_con_cobro()
        PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            estado=PagoMP.ESTADO_APROBADO,
        )
        Turno.objects.filter(pk=turno.pk).update(estado=Turno.ESTADO_CONFIRMADO)
        turno.refresh_from_db()
        movido = services_mod.reprogramar_turno_paciente(
            turno, self.paciente, self.fecha, time(9), Turno.MODALIDAD_PRESENCIAL
        )
        self.assertEqual(movido.estado, Turno.ESTADO_CONFIRMADO)

    def test_el_paciente_mueve_uno_impago_y_se_descarta_su_link_de_pago(self):
        turno = self._turno_con_cobro()
        pago = PagoMP.objects.create(
            turno=turno, psicologo=self.psicologo, monto=Decimal("5000"),
            mp_preference_id="pref-1", mp_init_point=INIT_POINT_MP,
        )
        movido = services_mod.reprogramar_turno_paciente(
            turno, self.paciente, self.fecha, time(9), Turno.MODALIDAD_PRESENCIAL
        )
        self.assertEqual(movido.estado, Turno.ESTADO_PENDIENTE)
        pago.refresh_from_db()
        self.assertEqual((pago.mp_preference_id, pago.mp_init_point), ("", ""))


class BorrarVariosTurnosTests(_PsicologoYPacienteMixin, TestCase):
    """Tabla "Todos los turnos": borrar varios turnos a la vez."""

    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("turnos:eliminar_turnos_seleccionados")

    def _avisos(self, paciente):
        return [m for m in mail.outbox if m.to == [paciente.email]]

    def test_borra_los_elegidos_y_avisa_un_mail_por_paciente(self):
        t1 = self._turno(self.lunes, time(9))
        t2 = self._turno(self.lunes, time(11))
        self.psicologo.pacientes.add(self.paciente_ajeno)
        t3 = self._turno(self.lunes, time(13), paciente=self.paciente_ajeno)
        queda = self._turno(self.lunes, time(15))
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(
                self.url, {"turnos": [t1.pk, t2.pk, t3.pk]}, follow=True
            )
        self.assertContains(r, "Se borraron 3 turnos.")
        self.assertEqual(
            list(Turno.objects.filter(psicologo=self.psicologo)), [queda]
        )
        self.assertEqual(len(self._avisos(self.paciente)), 1)
        self.assertEqual(len(self._avisos(self.paciente_ajeno)), 1)

    def test_no_borra_turnos_de_otro_psicologo(self):
        ajeno = self._turno(
            self.lunes, time(9), psicologo=self.otro_psicologo, paciente=self.paciente_ajeno
        )
        propio = self._turno(self.lunes, time(10))
        r = self.client.post(self.url, {"turnos": [ajeno.pk, propio.pk]}, follow=True)
        self.assertContains(r, "Se borró 1 turno.")
        self.assertTrue(Turno.objects.filter(pk=ajeno.pk).exists())
        self.assertFalse(Turno.objects.filter(pk=propio.pk).exists())

    def test_conserva_los_que_tienen_pagos(self):
        from pagos.models import Pago

        con_pago = self._turno(self.lunes, time(9))
        Pago.objects.create(turno=con_pago, psicologo=self.psicologo, monto=Decimal("1"))
        sin_pago = self._turno(self.lunes, time(10))
        r = self.client.post(self.url, {"turnos": [con_pago.pk, sin_pago.pk]}, follow=True)
        self.assertContains(r, "Se borró 1 turno.")
        self.assertContains(r, "1 turno no se borró porque tiene pagos registrados")
        self.assertTrue(Turno.objects.filter(pk=con_pago.pk).exists())
        self.assertFalse(Turno.objects.filter(pk=sin_pago.pk).exists())

    def test_sin_elegir_ninguno_avisa(self):
        turno = self._turno(self.lunes, time(9))
        r = self.client.post(self.url, {"turnos": ["abc"]}, follow=True)
        self.assertContains(r, "No elegiste ningún turno para borrar.")
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())

    def test_mas_ids_que_el_limite_no_borra_nada(self):
        from turnos.views import MAX_TURNOS_ELEGIDOS

        turno = self._turno(self.lunes, time(9))
        ids = [turno.pk] + [999_000 + i for i in range(MAX_TURNOS_ELEGIDOS)]
        r = self.client.post(self.url, {"turnos": ids}, follow=True)
        self.assertContains(r, f"hasta {MAX_TURNOS_ELEGIDOS} por vez")
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())

    def test_ids_unicode_o_vacios_no_rompen(self):
        turno = self._turno(self.lunes, time(9))
        # "²" y "٣" pasan str.isdigit() pero no son ids válidos.
        r = self.client.post(self.url, {"turnos": ["²", "٣", "", " 1", "-1"]}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "No elegiste ningún turno para borrar.")
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())

    def test_solo_psicologos_y_solo_post(self):
        turno = self._turno(self.lunes, time(9))
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.post(self.url, {"turnos": [turno.pk]}).status_code, 403)
        self.client.logout()
        r = self.client.post(self.url, {"turnos": [turno.pk]})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Turno.objects.filter(pk=turno.pk).exists())

    def test_el_estado_de_la_fila_muestra_icono_y_texto(self):
        # WCAG 1.4.1: no solo color. Ausente y Cancelado se distinguen por texto.
        self._turno(self.lunes, time(9), estado=Turno.ESTADO_AUSENTE)
        self._turno(self.lunes, time(10), estado=Turno.ESTADO_CANCELADO)
        r = self.client.get(reverse("turnos:agenda"), {"estado": "todos"})
        html = r.content.decode()
        tabla = html[html.index('<table class="tabla-turnos">'):html.index("</table>")]
        self.assertIn('<span class="badge badge--ausente"><span aria-hidden="true">⊘</span> Ausente</span>', tabla)
        self.assertIn('<span class="badge badge--cancelado"><span aria-hidden="true">✕</span> Cancelado</span>', tabla)
        self.assertNotIn("estado-punto", html)
        self.assertNotIn("data-etiqueta", html)

    def test_la_tabla_muestra_casillas_y_detalle(self):
        turno = self._turno(self.lunes, time(9))
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, f'name="turnos" value="{turno.pk}" form="form-turnos-seleccionados"')
        self.assertContains(r, "Borrar elegidos")
        self.assertContains(r, f'id="detalle-{turno.pk}"')
        self.assertContains(r, "Obra social")


class CambiarEstadoVariosTurnosTests(_PsicologoYPacienteMixin, TestCase):
    """Tabla "Todos los turnos": cambiar el estado de varios a la vez."""

    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)
        self.url = reverse("turnos:cambiar_estado_turnos_seleccionados")

    def test_cambia_el_estado_de_los_elegidos(self):
        t1 = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        t2 = self._turno(self.lunes, time(11), estado=Turno.ESTADO_PENDIENTE)
        otro = self._turno(self.lunes, time(13), estado=Turno.ESTADO_PENDIENTE)
        r = self.client.post(
            self.url, {"turnos": [t1.pk, t2.pk], "estado": "confirmado"}, follow=True
        )
        self.assertContains(r, "Listo: 2 turnos quedaron como &#x27;Confirmado&#x27;.")
        for turno, esperado in ((t1, "confirmado"), (t2, "confirmado"), (otro, "pendiente")):
            turno.refresh_from_db()
            self.assertEqual(turno.estado, esperado)

    def test_cancelar_varios_avisa_un_mail_por_paciente(self):
        t1 = self._turno(self.lunes, time(9))
        t2 = self._turno(self.lunes, time(11))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {"turnos": [t1.pk, t2.pk], "estado": "cancelado"})
        avisos = [m for m in mail.outbox if m.to == [self.paciente.email]]
        self.assertEqual(len(avisos), 1)

    def test_estado_invalido_o_sin_turnos(self):
        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        r = self.client.post(self.url, {"turnos": [turno.pk], "estado": "por_verificar"}, follow=True)
        self.assertContains(r, "Elegí a qué estado querés pasar los turnos.")
        r = self.client.post(self.url, {"estado": "confirmado"}, follow=True)
        self.assertContains(r, "No elegiste ningún turno.")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_sin_estado_no_toca_nada(self):
        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        r = self.client.post(self.url, {"turnos": [turno.pk]}, follow=True)
        self.assertContains(r, "Elegí a qué estado querés pasar los turnos.")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_ids_vacios_unicode_o_no_numericos(self):
        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        for ids in ([""], ["²"], ["١٢"], ["abc", "1.5", "-1"], ["9" * 30]):
            with self.subTest(ids=ids):
                r = self.client.post(
                    self.url, {"turnos": ids, "estado": "confirmado"}, follow=True
                )
                self.assertEqual(r.status_code, 200)
                self.assertContains(r, "No elegiste ningún turno.")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_mas_ids_que_el_limite_no_cambia_nada(self):
        from turnos.views import MAX_TURNOS_ELEGIDOS

        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        ids = [turno.pk] + [999_000 + i for i in range(MAX_TURNOS_ELEGIDOS)]
        r = self.client.post(self.url, {"turnos": ids, "estado": "cancelado"}, follow=True)
        self.assertContains(r, f"hasta {MAX_TURNOS_ELEGIDOS} por vez")
        self.assertNotContains(r, "Listo:")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_PENDIENTE)

    def test_justo_en_el_limite_se_acepta(self):
        from turnos.views import MAX_TURNOS_ELEGIDOS

        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        ids = [turno.pk] + [999_000 + i for i in range(MAX_TURNOS_ELEGIDOS - 1)]
        r = self.client.post(self.url, {"turnos": ids, "estado": "confirmado"}, follow=True)
        self.assertContains(r, "Listo: 1 turno quedó como")
        turno.refresh_from_db()
        self.assertEqual(turno.estado, Turno.ESTADO_CONFIRMADO)

    def test_no_toca_turnos_de_otro_psicologo(self):
        ajeno = self._turno(
            self.lunes, time(9), psicologo=self.otro_psicologo, paciente=self.paciente_ajeno,
            estado=Turno.ESTADO_PENDIENTE,
        )
        self.client.post(self.url, {"turnos": [ajeno.pk], "estado": "cancelado"})
        ajeno.refresh_from_db()
        self.assertEqual(ajeno.estado, Turno.ESTADO_PENDIENTE)

    def test_reactivar_con_superposicion_informa_y_sigue_con_los_demas(self):
        cancelado = self._turno(self.lunes, time(9), estado=Turno.ESTADO_CANCELADO)
        self._turno(self.lunes, time(9))  # ocupa el horario
        libre = self._turno(self.lunes, time(12), estado=Turno.ESTADO_CANCELADO)
        r = self.client.post(
            self.url, {"turnos": [cancelado.pk, libre.pk], "estado": "confirmado"}, follow=True
        )
        self.assertContains(r, "1 turno no se pudo cambiar. No se puede reactivar el turno")
        cancelado.refresh_from_db()
        libre.refresh_from_db()
        self.assertEqual(cancelado.estado, Turno.ESTADO_CANCELADO)
        self.assertEqual(libre.estado, Turno.ESTADO_CONFIRMADO)

    def test_solo_psicologos(self):
        turno = self._turno(self.lunes, time(9), estado=Turno.ESTADO_PENDIENTE)
        self.client.force_login(self.paciente)
        r = self.client.post(self.url, {"turnos": [turno.pk], "estado": "cancelado"})
        self.assertEqual(r.status_code, 403)

    def test_no_reactiva_turnos_de_un_paciente_dado_de_baja(self):
        # Misma regla que la acción individual: la cuenta tiene que seguir activa.
        cancelado = self._turno(self.lunes, time(9), estado=Turno.ESTADO_CANCELADO)
        Paciente.objects.filter(pk=self.paciente.pk).update(dado_de_baja_en=timezone.now())
        r = self.client.post(
            self.url, {"turnos": [cancelado.pk], "estado": "confirmado"}, follow=True
        )
        self.assertContains(r, "1 turno no se pudo cambiar.")
        self.assertContains(r, "La cuenta de ese paciente ya no está activa")
        self.assertNotContains(r, "superpone")
        cancelado.refresh_from_db()
        self.assertEqual(cancelado.estado, Turno.ESTADO_CANCELADO)


class TablaTurnosPrivacidadTests(_PsicologoYPacienteMixin, TestCase):
    """"Ver más" de la tabla: sin datos de contacto de un paciente dado de baja."""

    def setUp(self):
        self._crear_actores()
        self.client.force_login(self.psicologo)

    def test_muestra_el_contacto_de_un_paciente_activo(self):
        self._turno(self.lunes, time(9))
        r = self.client.get(reverse("turnos:agenda"))
        self.assertContains(r, f'href="mailto:{self.paciente.email}"')
        self.assertContains(r, self.paciente.dni)

    def test_oculta_el_contacto_de_un_paciente_dado_de_baja(self):
        self._turno(self.lunes, time(9), estado=Turno.ESTADO_CANCELADO)
        Paciente.objects.filter(pk=self.paciente.pk).update(dado_de_baja_en=timezone.now())
        r = self.client.get(reverse("turnos:agenda"), {"estado": "cancelado"})
        self.assertContains(r, "Dio de baja su cuenta: sus datos personales se borraron.")
        # Solo la tabla: la prueba no anonimiza la cuenta como la baja real.
        html = r.content.decode()
        tabla = html[html.index('<table class="tabla-turnos">'):html.index("</table>")]
        for dato in (self.paciente.email, self.paciente.dni, self.paciente.telefono):
            self.assertNotIn(dato, tabla)


class AgregarPacienteDesdePacientesTests(_PsicologoYPacienteMixin, TestCase):
    """"Agregar paciente" de la pestaña Pacientes: alta sin agendar un turno."""

    def setUp(self):
        self._crear_actores()
        self.url = reverse("turnos:pacientes")
        self.url_pacientes = self.url

    def _datos(self, **extra):
        return {
            "paciente-email": "Nora.Nueva@Example.com",
            "paciente-nombre": "Nora",
            "paciente-apellido": "Nueva",
            "paciente-telefono": "1177778888",
            "paciente-dni": "40.404.040",
            "accion": "agregar_paciente",
            "next": self.url_pacientes,
            **extra,
        }

    def test_la_pestana_muestra_el_formulario(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url_pacientes)
        self.assertContains(response, 'name="accion" value="agregar_paciente"')
        self.assertContains(response, 'name="paciente-email"')

    def test_crea_el_paciente_en_la_cartera_y_le_manda_el_mail(self):
        obra = services_mod.crear_obra_social(self.psicologo, "OSDE")
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url, self._datos(**{"paciente-obra_social": obra.pk})
            )
        self.assertRedirects(response, self.url_pacientes)
        paciente = Paciente.objects.get(email="nora.nueva@example.com")
        self.assertEqual(paciente.dni, "40404040")
        self.assertFalse(paciente.has_usable_password())
        self.assertTrue(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        self.assertFalse(Turno.objects.filter(paciente=paciente).exists())
        ficha = FichaPaciente.objects.get(psicologo=self.psicologo, paciente=paciente)
        self.assertEqual(ficha.obra_social, obra)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["nora.nueva@example.com"])
        self.assertIn("te agregó como paciente", mail.outbox[0].subject)
        self.assertIn("/recuperar-contrasena/confirmar/", mail.outbox[0].body)

    def test_campos_obligatorios(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url, {"accion": "agregar_paciente", "paciente-email": "x@example.com"}
        )
        self.assertEqual(response.status_code, 200)
        errores = response.context["form_paciente"].errors
        for campo in ("nombre", "apellido", "telefono"):
            self.assertIn(campo, errores)
        self.assertFalse(Paciente.objects.filter(email="x@example.com").exists())

    def test_mail_de_la_cartera_o_de_otra_cuenta_se_rechaza(self):
        self.psicologo.pacientes.add(self.paciente)
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url, self._datos(**{"paciente-email": self.paciente.email})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paciente existente")
        response = self.client.post(
            self.url, self._datos(**{"paciente-email": self.paciente_ajeno.email})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ese mail ya tiene una cuenta en Psiquito")
        self.assertFalse(
            self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists()
        )

    def test_obra_social_ajena_no_es_valida(self):
        ajena = services_mod.crear_obra_social(self.otro_psicologo, "Ajena")
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url, self._datos(**{"paciente-obra_social": ajena.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("obra_social", response.context["form_paciente"].errors)
        self.assertFalse(Paciente.objects.filter(email="nora.nueva@example.com").exists())

    @override_settings(PLAN_GRATIS_MAX_PACIENTES=1)
    def test_respeta_el_limite_del_plan(self):
        self.psicologo.pacientes.add(self.paciente)
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self._datos())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "plan Gratis permite hasta 1 pacientes")
        self.assertFalse(Paciente.objects.filter(email="nora.nueva@example.com").exists())
        # Nada a medias: ni ficha, ni vínculo, ni alta registrada, ni mail.
        self.assertEqual(self.psicologo.pacientes.count(), 1)
        self.assertFalse(FichaPaciente.objects.filter(psicologo=self.psicologo).exists())
        self.assertFalse(AltaPaciente.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_solo_psicologos(self):
        self.client.force_login(self.paciente)
        response = self.client.post(self.url, self._datos())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Paciente.objects.filter(email="nora.nueva@example.com").exists())

    def test_alta_de_obra_social_sigue_funcionando(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, {"nombre": "IOMA"})
        self.assertRedirects(response, self.url)
        self.assertTrue(
            ObraSocialProfesional.objects.filter(psicologo=self.psicologo, nombre="IOMA").exists()
        )


# ---------------------------------------------------------------------------
# Cierre de "Agregar paciente": link del mail, fallas, límite de altas,
# reenvío de la invitación y corrección del mail.
# ---------------------------------------------------------------------------

from django.contrib.auth.tokens import default_token_generator  # noqa: E402

from planes.models import AjustePlan, ConfiguracionAltas  # noqa: E402
from planes import services as planes_services  # noqa: E402

from .models import AltaPaciente  # noqa: E402


class _AltaPacienteMixin(_PsicologoYPacienteMixin):
    def setUp(self):
        self._crear_actores()
        self.url = reverse("turnos:pacientes")
        self.ahora = timezone.now()

    def _datos(self, numero=0, **extra):
        return {
            "paciente-email": f"nueva{numero}@example.com",
            "paciente-nombre": "Nora",
            "paciente-apellido": f"Nueva{numero}",
            "paciente-telefono": "1177778888",
            "paciente-dni": f"4040{numero:04d}",
            "accion": "agregar_paciente",
            "next": self.url,
            **extra,
        }

    def _datos_servicio(self, numero=0):
        return {
            "email": f"nueva{numero}@example.com",
            "nombre": "Nora",
            "apellido": f"Nueva{numero}",
            "telefono": "1177778888",
            "dni": f"4040{numero:04d}",
        }

    def _altas(self, *hace, psicologo=None):
        """One ``AltaPaciente`` for each ``timedelta`` ago."""
        for delta in hace:
            AltaPaciente.objects.create(
                psicologo=psicologo or self.psicologo, creada_en=self.ahora - delta
            )

    def _agregar(self, numero=0, ahora=None):
        return services_mod.agregar_paciente_nuevo(
            self.psicologo, self._datos_servicio(numero), ahora=ahora or self.ahora
        )


@override_settings(SITE_URL=SITE_URL_TEST)
class AgregarPacienteCierreTests(_AltaPacienteMixin, TestCase):
    """Link del mail, mensajes, fallas y accesibilidad del panel."""

    def test_el_link_del_mail_define_la_contrasena_una_sola_vez(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, self._datos())
        self.assertEqual(len(mail.outbox), 1)
        cuerpo = mail.outbox[0].body
        self.assertIn("El link vale por 3 días", cuerpo)
        link = next(l for l in LINK_RE.findall(cuerpo) if "/confirmar/" in l)
        self.assertTrue(link.startswith(SITE_URL_TEST + "/"))

        self.client.logout()
        confirmar = self.client.get(urlsplit(link).path, follow=True)
        self.assertTrue(confirmar.context["validlink"])
        respuesta = self.client.post(
            confirmar.request["PATH_INFO"],
            {"new_password1": CLAVE_NUEVA, "new_password2": CLAVE_NUEVA, "acepta_legal": "on"},
        )
        self.assertRedirects(respuesta, reverse("usuarios:password_reset_complete"))
        paciente = Paciente.objects.get(email="nueva0@example.com")
        self.assertTrue(paciente.check_password(CLAVE_NUEVA))
        self.assertTrue(self.client.login(email="nueva0@example.com", password=CLAVE_NUEVA))
        self.client.logout()
        otra_vez = self.client.get(urlsplit(link).path, follow=True)
        self.assertFalse(otra_vez.context["validlink"])

    @override_settings(PASSWORD_RESET_TIMEOUT=3600)
    def test_la_vigencia_del_link_sale_del_setting(self):
        from .notificaciones import texto_vigencia_link

        self.assertEqual(texto_vigencia_link(), "1 hora")
        with override_settings(PASSWORD_RESET_TIMEOUT=86400):
            self.assertEqual(texto_vigencia_link(), "1 día")
        with override_settings(PASSWORD_RESET_TIMEOUT=7200):
            self.assertEqual(texto_vigencia_link(), "2 horas")
        with override_settings(PASSWORD_RESET_TIMEOUT=90 * 60):
            self.assertEqual(texto_vigencia_link(), "90 minutos")
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, self._datos())
        self.assertIn("El link vale por 1 hora", mail.outbox[0].body)

    def test_mensaje_de_exito_no_promete_la_entrega(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, self._datos(), follow=True)
        texto = " ".join(str(m) for m in response.context["messages"])
        self.assertIn("Si el mail nueva0@example.com es correcto, le va a llegar un link", texto)
        self.assertNotIn("Le enviamos", texto)

    def test_dni_duplicado_no_crea_nada(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url, self._datos(**{"paciente-dni": "51.000.004"})
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ya existe una cuenta con ese DNI.")
        self.assertFalse(Persona.objects.filter(email="nueva0@example.com").exists())
        self.assertFalse(AltaPaciente.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_fallo_smtp_el_alta_persiste(self):
        self.client.force_login(self.psicologo)
        with mock.patch.object(
            EmailMultiAlternatives, "send", side_effect=SMTPException("caído")
        ), self.assertLogs("turnos", level="ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url, self._datos())
        self.assertRedirects(response, self.url)
        paciente = Paciente.objects.get(email="nueva0@example.com")
        self.assertTrue(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 1)

    def test_error_de_formulario_no_manda_mail(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url, self._datos(**{"paciente-email": "no-es-un-mail"})
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("email", response.context["form_paciente"].errors)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AltaPaciente.objects.exists())

    def test_next_externo_vuelve_a_pacientes(self):
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url, self._datos(next="https://evil.example.com/robar")
        )
        self.assertRedirects(response, self.url)

    def test_carrera_integrity_error_es_cuenta_existente(self):
        """Otra request crea la cuenta entre el chequeo y el INSERT."""
        self.client.force_login(self.psicologo)
        with mock.patch.object(
            services_mod, "existe_cuenta_con_email", return_value=False
        ), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url, self._datos(**{"paciente-email": self.paciente_ajeno.email})
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ese mail ya tiene una cuenta en Psiquito")
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())
        self.assertFalse(AltaPaciente.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_carrera_en_el_servicio(self):
        with mock.patch.object(services_mod, "existe_cuenta_con_email", return_value=False):
            datos = {**self._datos_servicio(), "email": self.paciente_ajeno.email}
            with self.assertRaises(services_mod.CuentaExistente):
                services_mod.agregar_paciente_nuevo(self.psicologo, datos)

    def test_boton_y_errores_accesibles(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertContains(response, 'aria-controls="agregar-paciente"')
        self.assertNotContains(response, "agregar-paciente-bloqueo")
        # Error general (del servicio): el panel abierto y los errores como
        # lista del sistema, sin repetir el aviso previo.
        self._altas(*[timedelta(hours=19)] * 20)
        response = self.client.post(self.url, self._datos())
        self.assertContains(response, '<details class="create-panel" id="agregar-paciente" open>')
        self.assertRegex(
            response.content.decode(),
            r'<div class="form-errors" role="alert" tabindex="-1">\s*<ul>\s*<li>Llegaste al máximo',
        )
        self.assertNotContains(response, "agregar-paciente-bloqueo")

    @override_settings(PLAN_GRATIS_MAX_PACIENTES=1)
    def test_panel_avisa_el_cupo_agotado_antes_de_completar(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertContains(response, 'id="agregar-paciente-bloqueo"')
        self.assertContains(response, "plan Gratis permite hasta 1 pacientes")
        self.assertContains(response, "Ahora no podés agregar pacientes nuevos")

    def test_panel_avisa_el_limite_de_altas_antes_de_completar(self):
        self._altas(*[timedelta(hours=19)] * 20)
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertContains(response, 'id="agregar-paciente-bloqueo"')
        self.assertContains(
            response,
            "Llegaste al máximo de 20 pacientes nuevos en 24 horas. Vas a poder "
            "agregar más en 5 horas.",
        )


@override_settings(PLAN_GRATIS_MAX_PACIENTES=1000)
class LimiteAltasPacientesTests(_AltaPacienteMixin, TestCase):
    """Máximo de pacientes nuevos por profesional en una ventana móvil."""

    def test_por_defecto_20_en_24_horas(self):
        limite = planes_services.limite_altas_de(self.psicologo)
        self.assertEqual((limite.maximo, limite.horas, limite.propio), (20, 24, False))

    def test_20_entran_y_la_21_se_rechaza_sin_crear_ni_mandar_nada(self):
        self.client.force_login(self.psicologo)
        for numero in range(20):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url, self._datos(numero))
            self.assertRedirects(response, self.url)
        self.assertEqual(len(mail.outbox), 20)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self._datos(20))
        self.assertEqual(response.status_code, 200)
        # Recién creadas: la más vieja sale de la ventana en 24 horas.
        self.assertContains(
            response,
            "Llegaste al máximo de 20 pacientes nuevos en 24 horas. Vas a poder "
            "agregar más en 24 horas.",
        )
        self.assertFalse(Persona.objects.filter(email="nueva20@example.com").exists())
        self.assertEqual(len(mail.outbox), 20)
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)

    def test_horas_restantes_redondeadas_hacia_arriba(self):
        self._altas(timedelta(hours=19, minutes=30), *[timedelta(hours=1)] * 19)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado, "Vas a poder agregar más en 5 horas."
        ):
            self._agregar()
        AltaPaciente.objects.all().delete()
        self._altas(timedelta(hours=22, minutes=59), *[timedelta(hours=1)] * 19)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado, "Vas a poder agregar más en 2 horas."
        ):
            self._agregar()
        AltaPaciente.objects.all().delete()
        self._altas(timedelta(hours=23), *[timedelta(hours=1)] * 19)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado, "Vas a poder agregar más en 1 hora."
        ):
            self._agregar()
        AltaPaciente.objects.all().delete()
        self._altas(timedelta(hours=23, minutes=30), *[timedelta(hours=1)] * 19)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado,
            "Vas a poder agregar más en menos de una hora.",
        ):
            self._agregar()
        self.assertFalse(Persona.objects.filter(email="nueva0@example.com").exists())

    def test_ventana_movil(self):
        # 19 dentro de la ventana y muchas viejas: entra una más, después no.
        self._altas(*[timedelta(hours=25)] * 30, *[timedelta(hours=2)] * 19)
        self._agregar(0)
        with self.assertRaises(planes_services.LimiteAltasAlcanzado):
            self._agregar(1)
        # 23 horas después ya salieron las 19 (tenían 2 horas): hay lugar otra vez.
        self._agregar(1, ahora=self.ahora + timedelta(hours=23))

    def test_las_quitadas_de_la_cartera_siguen_contando(self):
        self._altas(*[timedelta(hours=1)] * 19)
        paciente = self._agregar(0)
        services_mod.quitar_paciente(self.psicologo, paciente)
        self.assertFalse(self.psicologo.pacientes.filter(pk=paciente.pk).exists())
        with self.assertRaises(planes_services.LimiteAltasAlcanzado):
            self._agregar(1)

    def test_limite_propio_del_profesional(self):
        AjustePlan.objects.create(psicologo=self.psicologo, max_altas_pacientes=2)
        limite = planes_services.limite_altas_de(self.psicologo)
        self.assertEqual((limite.maximo, limite.propio), (2, True))
        self._agregar(0)
        self._agregar(1)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado, "máximo de 2 pacientes nuevos en 24 horas"
        ):
            self._agregar(2)
        # El otro profesional sigue con el global.
        self.assertEqual(planes_services.limite_altas_de(self.otro_psicologo).maximo, 20)

    def test_configuracion_global(self):
        ConfiguracionAltas.objects.create(pk=1, max_altas=1, horas_ventana=48)
        self._altas(timedelta(hours=30))
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado,
            "Llegaste al máximo de 1 pacientes nuevos en 48 horas. Vas a poder agregar "
            "más en 18 horas.",
        ):
            self._agregar()

    def test_maximo_bajado_espera_a_que_salgan_las_necesarias(self):
        # 5 en la ventana y el máximo bajó a 3: tienen que salir 3 (las 3 más viejas).
        self._altas(*(timedelta(hours=h) for h in (20, 18, 10, 5, 1)))
        AjustePlan.objects.create(psicologo=self.psicologo, max_altas_pacientes=3)
        with self.assertRaisesMessage(
            planes_services.LimiteAltasAlcanzado, "Vas a poder agregar más en 14 horas."
        ):
            self._agregar()

    def test_las_altas_son_por_profesional(self):
        self._altas(*[timedelta(hours=1)] * 20, psicologo=self.otro_psicologo)
        self._agregar()

    def test_registrar_alta_borra_las_que_ya_no_pueden_contar(self):
        self._altas(timedelta(hours=721), timedelta(hours=700))
        self._altas(timedelta(hours=800), psicologo=self.otro_psicologo)
        planes_services.registrar_alta(self.psicologo, self.ahora)
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 2)
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.otro_psicologo).count(), 1)

    def test_texto_espera(self):
        texto = planes_services.texto_espera
        self.assertEqual(texto(timedelta(minutes=59, seconds=59)), "en menos de una hora")
        self.assertEqual(texto(timedelta(hours=1)), "en 1 hora")
        self.assertEqual(texto(timedelta(hours=1, seconds=1)), "en 2 horas")
        self.assertEqual(texto(timedelta(hours=24)), "en 24 horas")

    def test_el_chequeo_va_bajo_el_lock_del_psicologo(self):
        with CaptureQueriesContext(connection) as consultas:
            self._agregar()
        sql = [c["sql"] for c in consultas]
        lock = next(i for i, q in enumerate(sql) if "FOR UPDATE" in q)
        conteo = next(i for i, q in enumerate(sql) if "turnos_altapaciente" in q)
        self.assertLess(lock, conteo)


class ReenviarInvitacionTests(_AltaPacienteMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.nuevo = self._agregar(0, ahora=self.ahora - timedelta(hours=1))
        self.url_reenviar = reverse("turnos:reenviar_invitacion", args=[self.nuevo.pk])

    def test_reenvia_a_un_paciente_propio_sin_contrasena(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url_reenviar, {"next": self.url}, follow=True)
        self.assertRedirects(response, self.url)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["nueva0@example.com"])
        self.assertIn("/recuperar-contrasena/confirmar/", mail.outbox[0].body)
        texto = " ".join(str(m) for m in response.context["messages"])
        self.assertIn("Reenviamos la invitación", texto)
        # No cuenta para el límite de altas.
        self.assertEqual(AltaPaciente.objects.count(), 1)
        ficha = FichaPaciente.objects.get(psicologo=self.psicologo, paciente=self.nuevo)
        self.assertIsNotNone(ficha.invitacion_enviada_en)

    def test_espera_minima_entre_reenvios(self):
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url_reenviar)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url_reenviar, follow=True)
        self.assertEqual(len(mail.outbox), 1)
        texto = " ".join(str(m) for m in response.context["messages"])
        self.assertIn("Vas a poder reenviarla en 10 minutos", texto)
        # Pasada la espera, sí.
        FichaPaciente.objects.filter(paciente=self.nuevo).update(
            invitacion_enviada_en=timezone.now() - timedelta(minutes=11)
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url_reenviar)
        self.assertEqual(len(mail.outbox), 2)

    def test_justo_despues_del_alta_hay_que_esperar(self):
        recien = self._agregar(1, ahora=timezone.now())
        with self.assertRaisesMessage(services_mod.InvitacionNoDisponible, "reenviarla en"):
            services_mod.reenviar_invitacion_paciente(self.psicologo, recien)

    def test_con_contrasena_no_se_reenvia(self):
        self.nuevo.set_password(CLAVE_NUEVA)
        self.nuevo.save()
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url_reenviar, follow=True)
        self.assertEqual(mail.outbox, [])
        texto = " ".join(str(m) for m in response.context["messages"])
        self.assertIn("ya creó su contraseña", texto)

    def test_paciente_ajeno_404_y_no_psicologo_403(self):
        ajeno = Paciente.objects.create(
            username="sin_clave_ajeno", email="sinclave.ajeno@example.com",
            first_name="Sin", last_name="Clave",
        )
        ajeno.set_unusable_password()
        ajeno.save()
        self.otro_psicologo.pacientes.add(ajeno)
        self.client.force_login(self.psicologo)
        url = reverse("turnos:reenviar_invitacion", args=[ajeno.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        # Quitado de la cartera propia: tampoco.
        self.psicologo.pacientes.remove(self.nuevo)
        self.assertEqual(self.client.post(self.url_reenviar).status_code, 404)
        self.client.force_login(self.paciente)
        self.assertEqual(self.client.post(self.url_reenviar).status_code, 403)
        self.assertEqual(mail.outbox, [])

    def test_solo_post(self):
        self.client.force_login(self.psicologo)
        self.assertEqual(self.client.get(self.url_reenviar).status_code, 405)

    def test_la_lista_ofrece_reenviar_solo_sin_contrasena(self):
        self.client.force_login(self.psicologo)
        response = self.client.get(self.url)
        self.assertContains(response, self.url_reenviar)
        # self.paciente tiene contraseña.
        self.assertNotContains(
            response, reverse("turnos:reenviar_invitacion", args=[self.paciente.pk])
        )
        self.assertContains(response, "Todavía no creó su contraseña.")


class CorregirEmailPacienteTests(_AltaPacienteMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.nuevo = self._agregar(0, ahora=self.ahora - timedelta(hours=1))
        self.url_corregir = reverse("turnos:corregir_email_paciente", args=[self.nuevo.pk])

    def _mensajes(self, response):
        return " ".join(str(m) for m in response.context["messages"])

    def test_corrige_y_manda_la_invitacion_al_mail_nuevo(self):
        token_viejo = default_token_generator.make_token(self.nuevo)
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.url_corregir, {"email": " Nora.Bien@Example.com ", "next": self.url},
                follow=True,
            )
        self.assertRedirects(response, self.url)
        self.nuevo.refresh_from_db()
        self.assertEqual(self.nuevo.email, "nora.bien@example.com")
        # El username interno sale del mail nuevo (no queda el equivocado).
        self.assertTrue(self.nuevo.username.startswith("norabien"), self.nuevo.username)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["nora.bien@example.com"])
        self.assertIn("Corregiste el mail", self._mensajes(response))
        # El link mandado al mail equivocado ya no sirve.
        self.assertFalse(default_token_generator.check_token(self.nuevo, token_viejo))
        # Cuenta como un alta.
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 2)

    def _rechazado(self, mensaje, email="nora.bien@example.com"):
        altas = AltaPaciente.objects.count()
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url_corregir, {"email": email}, follow=True)
        self.assertIn(mensaje, self._mensajes(response))
        self.nuevo.refresh_from_db()
        self.assertEqual(self.nuevo.email, "nueva0@example.com")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(AltaPaciente.objects.count(), altas)

    def test_con_contrasena_no(self):
        self.nuevo.set_password(CLAVE_NUEVA)
        self.nuevo.save()
        self._rechazado(services_mod.MENSAJE_EMAIL_NO_CORREGIBLE)

    def test_si_ya_entro_no(self):
        Persona.objects.filter(pk=self.nuevo.pk).update(last_login=timezone.now())
        self._rechazado(services_mod.MENSAJE_EMAIL_NO_CORREGIBLE)

    def test_en_la_cartera_de_otro_no_con_el_mismo_mensaje(self):
        self.otro_psicologo.pacientes.add(self.nuevo)
        self._rechazado(services_mod.MENSAJE_EMAIL_NO_CORREGIBLE)

    def test_con_turnos_con_otro_no(self):
        self.otro_psicologo.pacientes.add(self.nuevo)
        self._turno(self.lunes, time(10), psicologo=self.otro_psicologo, paciente=self.nuevo)
        self.otro_psicologo.pacientes.remove(self.nuevo)
        self._rechazado(services_mod.MENSAJE_EMAIL_NO_CORREGIBLE)

    def test_mail_de_otra_cuenta(self):
        self._rechazado("Ese mail ya tiene una cuenta en Psiquito", self.paciente_ajeno.email)
        self._rechazado("Ese mail ya es de un paciente de tu cartera", self.paciente.email)

    def test_mismo_mail(self):
        self._rechazado(services_mod.MENSAJE_EMAIL_IGUAL, "NUEVA0@example.com")

    def test_mail_invalido(self):
        self._rechazado("Escribí un mail válido", "no-es-un-mail")

    def test_carrera_integrity_error(self):
        with mock.patch.object(services_mod, "existe_cuenta_con_email", return_value=False):
            self._rechazado("Ese mail ya tiene una cuenta en Psiquito", self.paciente_ajeno.email)

    def test_limite_de_altas(self):
        self._altas(*[timedelta(hours=2)] * 19)
        self._rechazado("corregir un mail cuenta como un paciente nuevo")

    def test_ajeno_404_y_no_psicologo_403(self):
        self.client.force_login(self.otro_psicologo)
        self.assertEqual(
            self.client.post(self.url_corregir, {"email": "x@example.com"}).status_code, 404
        )
        self.client.force_login(self.paciente)
        self.assertEqual(
            self.client.post(self.url_corregir, {"email": "x@example.com"}).status_code, 403
        )
        self.nuevo.refresh_from_db()
        self.assertEqual(self.nuevo.email, "nueva0@example.com")

    def test_la_lista_ofrece_corregir_solo_si_nunca_entro(self):
        self.client.force_login(self.psicologo)
        self.assertContains(self.client.get(self.url), self.url_corregir)
        Persona.objects.filter(pk=self.nuevo.pk).update(last_login=timezone.now())
        self.assertNotContains(self.client.get(self.url), self.url_corregir)


# ---------------------------------------------------------------------------
# Revisión de C1: el límite de altas en todos los caminos que crean un
# paciente nuevo, tope de reenvíos de invitación y orden de chequeos al
# corregir el mail.
# ---------------------------------------------------------------------------

from .models import ReenvioInvitacion  # noqa: E402

MENSAJE_LIMITE_23_HORAS = (
    "Llegaste al máximo de 20 pacientes nuevos en 24 horas. Vas a poder agregar "
    "más en 23 horas."
)


@override_settings(PLAN_GRATIS_MAX_PACIENTES=1000)
class LimiteAltasEnTurnosYSeriesTests(_SeriesMixin, TestCase):
    """Un turno o una serie con paciente nuevo cuentan para el límite de altas."""

    def setUp(self):
        super().setUp()
        self.ahora = timezone.now()
        self.url = reverse("turnos:crear_turno")

    def _altas(self, cantidad, hace=timedelta(hours=1)):
        for _ in range(cantidad):
            AltaPaciente.objects.create(psicologo=self.psicologo, creada_en=self.ahora - hace)

    def _turno_nuevo(self, email="limite.turno@example.com", **extra):
        return {
            "modo_paciente": "nuevo",
            "email": email,
            "nombre": "Nora",
            "apellido": "Nueva",
            "telefono": "1177778888",
            # Martes: la serie de _post arranca el lunes a la misma hora.
            "fecha": (self.lunes + timedelta(days=1)).isoformat(),
            "hora": "09:00",
            "modalidad": Turno.MODALIDAD_PRESENCIAL,
            "estado": Turno.ESTADO_PENDIENTE,
            "precio": "10000.00",
            **extra,
        }

    def _serie_nueva(self, email="limite.serie@example.com"):
        return self._post(
            modo_paciente="nuevo", paciente=None, email=email,
            nombre="Sara", apellido="Serie", telefono="1100000000",
        )

    def _confirmar_serie(self, datos):
        prev = self.client.post(self.url, datos)
        self.assertTemplateUsed(prev, "turnos/serie_previsualizar.html")
        fechas = [f["fecha"].isoformat() for f in prev.context["filas"] if f["se_crea"]]
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, {**datos, "confirmar_serie": "1", "fechas": fechas})

    def _datos_paciente(self, email):
        return {"email": email, "nombre": "Nora", "apellido": "Nueva", "telefono": "1177778888"}

    def test_turno_con_paciente_nuevo_y_limite_alcanzado_no_crea_nada(self):
        self._altas(20)
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self._turno_nuevo())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].non_field_errors(), [MENSAJE_LIMITE_23_HORAS])
        self.assertFalse(Persona.objects.filter(email="limite.turno@example.com").exists())
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)
        self.assertEqual(mail.outbox, [])

    def test_turno_con_limite_alcanzado_no_revela_si_el_mail_tiene_cuenta(self):
        self._altas(20)
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, self._turno_nuevo(email=self.paciente_ajeno.email))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].non_field_errors(), [MENSAJE_LIMITE_23_HORAS])
        self.assertNotContains(response, "ya tiene una cuenta")
        self.assertFalse(self.psicologo.pacientes.filter(pk=self.paciente_ajeno.pk).exists())

    def test_serie_con_paciente_nuevo_y_limite_alcanzado_no_crea_nada(self):
        self._altas(20)
        self.client.force_login(self.psicologo)
        response = self._confirmar_serie(self._serie_nueva())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].non_field_errors(), [MENSAJE_LIMITE_23_HORAS])
        self.assertFalse(Persona.objects.filter(email="limite.serie@example.com").exists())
        self.assertFalse(Serie.objects.exists())
        self.assertFalse(Turno.objects.filter(psicologo=self.psicologo).exists())
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)
        self.assertEqual(mail.outbox, [])

    def test_19_altas_mas_un_turno_con_paciente_nuevo_son_20(self):
        self._altas(19)
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url, self._turno_nuevo())
        self.assertRedirects(response, reverse("turnos:agenda"))
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)
        self.assertEqual(len(mail.outbox), 1)
        # La siguiente alta, por cualquier camino, se rechaza.
        with self.assertRaises(planes_services.LimiteAltasAlcanzado):
            services_mod.agregar_paciente_nuevo(
                self.psicologo, self._datos_paciente("otra@example.com")
            )
        with self.captureOnCommitCallbacks(execute=True):
            response = self._confirmar_serie(self._serie_nueva())
        self.assertIn("Llegaste al máximo", response.context["form"].non_field_errors()[0])
        self.assertEqual(len(mail.outbox), 1)

    def test_19_altas_mas_una_serie_con_paciente_nuevo_son_20(self):
        self._altas(19)
        self.client.force_login(self.psicologo)
        response = self._confirmar_serie(self._serie_nueva())
        self.assertRedirects(response, "/mi-agenda/", fetch_redirect_response=False)
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)
        response = self.client.post(self.url, self._turno_nuevo())
        self.assertEqual(response.context["form"].non_field_errors(), [MENSAJE_LIMITE_23_HORAS])
        self.assertFalse(Persona.objects.filter(email="limite.turno@example.com").exists())

    def test_agregar_paciente_cuenta_una_sola_vez(self):
        services_mod.agregar_paciente_nuevo(
            self.psicologo, self._datos_paciente("una@example.com")
        )
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 1)

    def test_con_paciente_existente_no_cuenta(self):
        self._altas(20)
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url,
            self._turno_nuevo(modo_paciente="existente", paciente=str(self.paciente.pk)),
        )
        self.assertRedirects(response, reverse("turnos:agenda"))
        response = self._confirmar_serie(self._post())
        self.assertRedirects(response, "/mi-agenda/", fetch_redirect_response=False)
        self.assertTrue(Serie.objects.exists())
        self.assertEqual(AltaPaciente.objects.filter(psicologo=self.psicologo).count(), 20)

    def test_turno_que_falla_despues_de_crear_la_cuenta_no_deja_el_alta(self):
        # El choque de horario se detecta después de crear la cuenta: se revierte todo.
        self._turno(self.lunes, time(9))
        with self.assertRaises(services_mod.TurnoNoDisponible):
            services_mod.guardar_turno_con_paciente(
                self.psicologo,
                {"fecha": self.lunes, "hora": time(9), "modalidad": "presencial",
                 "estado": Turno.ESTADO_PENDIENTE, "precio": Decimal("100.00")},
                datos_paciente=self._datos_paciente("choque@example.com"),
            )
        self.assertFalse(Persona.objects.filter(email="choque@example.com").exists())
        self.assertFalse(AltaPaciente.objects.exists())

    def test_servicio_de_serie_rechaza_con_el_limite(self):
        self._altas(20)
        with self.assertRaises(planes_services.LimiteAltasAlcanzado):
            crear_serie(
                self.psicologo, self._datos(),
                datos_paciente=self._datos_paciente("serie.servicio@example.com"),
            )
        self.assertFalse(Persona.objects.filter(email="serie.servicio@example.com").exists())
        self.assertFalse(Serie.objects.exists())


class TopeReenviosInvitacionTests(_AltaPacienteMixin, TestCase):
    """A lo sumo 30 reenvíos por profesional en una hora móvil."""

    def setUp(self):
        super().setUp()
        self.nuevo = self._agregar(0, ahora=self.ahora - timedelta(hours=1))
        self.url_reenviar = reverse("turnos:reenviar_invitacion", args=[self.nuevo.pk])

    def _reenvios(self, cantidad, hace, psicologo=None):
        for _ in range(cantidad):
            ReenvioInvitacion.objects.create(
                psicologo=psicologo or self.psicologo, enviado_en=self.ahora - hace
            )

    def _reenviar(self, ahora=None):
        return services_mod.reenviar_invitacion_paciente(
            self.psicologo, self.nuevo, ahora=ahora or self.ahora
        )

    def test_constantes(self):
        self.assertEqual(services_mod.MAX_REENVIOS_INVITACION, 30)
        self.assertEqual(services_mod.VENTANA_REENVIOS_INVITACION, timedelta(hours=1))

    def test_el_31_se_rechaza_con_los_minutos_que_faltan(self):
        # 29 hace media hora + 1 ahora = 30; 11 minutos después (pasó la espera
        # por paciente) se rechaza hasta que salga el más viejo.
        self._reenvios(29, timedelta(minutes=30))
        self._reenviar()
        self.assertEqual(ReenvioInvitacion.objects.filter(psicologo=self.psicologo).count(), 30)
        with self.assertRaisesMessage(
            services_mod.InvitacionNoDisponible,
            "Llegaste al máximo de 30 reenvíos de invitación por hora. Vas a poder "
            "reenviar otra en 19 minutos.",
        ):
            self._reenviar(self.ahora + timedelta(minutes=11))
        ficha = FichaPaciente.objects.get(psicologo=self.psicologo, paciente=self.nuevo)
        self.assertEqual(ficha.invitacion_enviada_en, self.ahora)
        self.assertEqual(ReenvioInvitacion.objects.filter(psicologo=self.psicologo).count(), 30)
        # Cuando el más viejo sale de la ventana, hay lugar otra vez.
        self._reenviar(self.ahora + timedelta(minutes=31))

    def test_vista_con_el_tope_no_manda_mail(self):
        self._reenvios(30, timedelta(minutes=59, seconds=30))
        self.client.force_login(self.psicologo)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.url_reenviar, follow=True)
        texto = " ".join(str(m) for m in response.context["messages"])
        self.assertIn("Vas a poder reenviar otra en 1 minuto.", texto)
        self.assertEqual(mail.outbox, [])

    def test_viejos_no_cuentan_y_se_borran(self):
        self._reenvios(30, timedelta(minutes=61))
        self._reenvios(2, timedelta(hours=3), psicologo=self.otro_psicologo)
        self._reenviar()
        self.assertEqual(ReenvioInvitacion.objects.filter(psicologo=self.psicologo).count(), 1)
        self.assertEqual(
            ReenvioInvitacion.objects.filter(psicologo=self.otro_psicologo).count(), 2
        )

    def test_es_por_profesional(self):
        self._reenvios(30, timedelta(minutes=5), psicologo=self.otro_psicologo)
        self._reenviar()

    def test_no_cuenta_para_el_limite_de_altas(self):
        self._reenviar()
        self.assertEqual(AltaPaciente.objects.count(), 1)
        self.assertEqual(ReenvioInvitacion.objects.count(), 1)

    def test_rechazos_no_se_registran(self):
        # Espera por paciente.
        with self.assertRaises(services_mod.InvitacionNoDisponible):
            self._reenviar(self.ahora - timedelta(minutes=55))
        # Ya tiene contraseña.
        self.nuevo.set_password(CLAVE_NUEVA)
        self.nuevo.save()
        with self.assertRaises(services_mod.InvitacionNoDisponible):
            self._reenviar()
        self.assertFalse(ReenvioInvitacion.objects.exists())

    def test_alta_y_correccion_no_cuentan_como_reenvio(self):
        self._agregar(1)
        services_mod.corregir_email_paciente(
            self.psicologo, self.nuevo, "corregido@example.com", ahora=self.ahora
        )
        self.assertFalse(ReenvioInvitacion.objects.exists())


class CorregirEmailLimitePrimeroTests(_AltaPacienteMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.nuevo = self._agregar(0, ahora=self.ahora - timedelta(hours=1))
        self._altas(*[timedelta(hours=2)] * 19)
        self.url_corregir = reverse("turnos:corregir_email_paciente", args=[self.nuevo.pk])

    def test_con_el_limite_agotado_no_revela_si_el_mail_tiene_cuenta(self):
        self.client.force_login(self.psicologo)
        for email in (self.paciente_ajeno.email, self.paciente.email):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url_corregir, {"email": email}, follow=True)
            texto = " ".join(str(m) for m in response.context["messages"])
            self.assertIn("corregir un mail cuenta como un paciente nuevo", texto)
            self.assertNotIn("ya tiene una cuenta", texto)
            self.assertNotIn("ya es de un paciente de tu cartera", texto)
        self.nuevo.refresh_from_db()
        self.assertEqual(self.nuevo.email, "nueva0@example.com")
        self.assertEqual(mail.outbox, [])

    def test_agregar_paciente_con_el_limite_agotado_no_revela_si_el_mail_tiene_cuenta(self):
        self.client.force_login(self.psicologo)
        for email in (self.paciente_ajeno.email, self.paciente.email):
            response = self.client.post(self.url, self._datos(5, **{"paciente-email": email}))
            self.assertEqual(response.status_code, 200)
            form = response.context["form_paciente"]
            self.assertNotIn("email", form.errors)
            self.assertIn("Llegaste al máximo", form.non_field_errors()[0])
            self.assertNotContains(response, "ya tiene una cuenta")

    def test_agregar_paciente_con_el_limite_agotado_no_revela_si_el_dni_tiene_cuenta(self):
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(dni="40409999")
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, self._datos(5, **{"paciente-dni": "40409999"}))
        self.assertEqual(response.status_code, 200)
        form = response.context["form_paciente"]
        self.assertNotIn("dni", form.errors)
        self.assertIn("Llegaste al máximo", form.non_field_errors()[0])
        self.assertNotContains(response, "Ya existe una cuenta con ese DNI")

    def test_sin_el_limite_agotado_el_form_sigue_avisando_el_dni_existente(self):
        AltaPaciente.objects.all().delete()
        Persona.objects.filter(pk=self.paciente_ajeno.pk).update(dni="40409999")
        self.client.force_login(self.psicologo)
        response = self.client.post(self.url, self._datos(5, **{"paciente-dni": "40409999"}))
        self.assertContains(response, "Ya existe una cuenta con ese DNI")

    def test_sin_el_limite_agotado_el_form_sigue_avisando_la_cuenta_existente(self):
        AltaPaciente.objects.all().delete()
        self.client.force_login(self.psicologo)
        response = self.client.post(
            self.url, self._datos(5, **{"paciente-email": self.paciente_ajeno.email})
        )
        self.assertContains(response, "Ese mail ya tiene una cuenta en Psiquito")
