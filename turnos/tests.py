import re
from urllib.parse import urlsplit

from django.core import mail
from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse
from .models import Paciente, Persona, Psicologo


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
            reverse("turnos:login"),
            {"username": "usuario", "password": "ClaveSegura123!"},
        )

        self.assertRedirects(response, reverse("turnos:agenda"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_agenda_requires_login(self):
        response = self.client.get(reverse("turnos:agenda"))

        self.assertRedirects(
            response,
            f"{reverse('turnos:login')}?next={reverse('turnos:agenda')}",
        )

    def test_logout_ends_session(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse("turnos:logout"))

        self.assertRedirects(response, reverse("turnos:login"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertRedirects(
            self.client.get(reverse("turnos:agenda")),
            f"{reverse('turnos:login')}?next={reverse('turnos:agenda')}",
        )

    def test_registration_creates_persona_and_logs_in(self):
        response = self.client.post(
            reverse("turnos:register"),
            {
                "username": "nueva",
                "email": "nueva@example.com",
                "dni": "87654321",
                "genero": "femenino",
                "telefono": "1199887766",
                "tipo_usuario": "paciente",
                "fechaNacimiento": "2000-01-02",
                "password1": "UnaClaveSegura123!",
                "password2": "UnaClaveSegura123!",
            },
        )

        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        paciente = Paciente.objects.get(username="nueva")
        self.assertEqual(paciente.email, "nueva@example.com")
        self.assertEqual(paciente.genero, "femenino")
        self.assertIn("_auth_user_id", self.client.session)
        agenda_response = self.client.get(reverse("turnos:agenda"))
        self.assertEqual(
            agenda_response.status_code,
            200,
            f"Agenda redirigió a {agenda_response.headers.get('Location')}",
        )
        self.assertContains(agenda_response, "Mis turnos paciente")
        self.assertContains(agenda_response, "Cerrar sesión")

    def test_registration_creates_psychologist_account(self):
        response = self.client.post(
            reverse("turnos:register"),
            {
                "username": "psicologa",
                "email": "psicologa@example.com",
                "dni": "76543210",
                "genero": "otro",
                "telefono": "1199887766",
                "tipo_usuario": "psicologo",
                "matricula": "MN-12345",
                "password1": "OtraClaveSegura123!",
                "password2": "OtraClaveSegura123!",
            },
        )

        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        psicologo = Psicologo.objects.get(username="psicologa")
        self.assertEqual(psicologo.email, "psicologa@example.com")
        self.assertEqual(psicologo.matricula, "MN-12345")
        agenda_response = self.client.get(reverse("turnos:agenda"))
        self.assertContains(agenda_response, "Mi agenda")
        self.assertContains(agenda_response, "Cerrar sesión")

    def test_password_errors_use_browser_language(self):
        response = self.client.post(
            reverse("turnos:register"),
            {
                "username": "nueva",
                "email": "nueva@example.com",
                "dni": "87654321",
                "genero": "masculino",
                "telefono": "1199887766",
                "tipo_usuario": "paciente",
                "fechaNacimiento": "2000-01-02",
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
            reverse("turnos:register"),
            {
                "username": "newuser",
                "email": "newuser@example.com",
                "dni": "65432109",
                "genero": "masculino",
                "telefono": "1199887766",
                "tipo_usuario": "paciente",
                "fechaNacimiento": "2000-01-02",
                "password1": "newuser",
                "password2": "newuser",
            },
            HTTP_ACCEPT_LANGUAGE="en",
        )
        english_errors = str(english_response.context["form"].errors)
        self.assertIn("This password", english_errors)

    def test_registration_validates_email_format_and_uniqueness(self):
        registration_data = {
            "username": "nuevo",
            "email": "correo-invalido",
            "dni": "65432108",
            "genero": "masculino",
            "telefono": "1199887766",
            "tipo_usuario": "paciente",
            "fechaNacimiento": "2000-01-02",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
        }

        invalid_email_response = self.client.post(
            reverse("turnos:register"), registration_data
        )
        self.assertTrue(invalid_email_response.context["form"].has_error("email"))

        registration_data["email"] = self.user.email
        duplicate_email_response = self.client.post(
            reverse("turnos:register"), registration_data
        )
        self.assertTrue(duplicate_email_response.context["form"].has_error("email"))

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_password_reset_email_link_changes_password(self):
        response = self.client.post(
            reverse("turnos:password_reset"),
            {"email": self.user.email},
        )

        self.assertRedirects(response, reverse("turnos:password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Restablecimiento de contraseña", mail.outbox[0].subject)
        link_match = re.search(r"http://testserver\S+", mail.outbox[0].body)
        self.assertIsNotNone(link_match)

        reset_path = urlsplit(link_match.group()).path
        confirm_response = self.client.get(reset_path, follow=True)
        self.assertContains(confirm_response, "Nueva contraseña")
        confirm_path = confirm_response.request["PATH_INFO"]
        response = self.client.post(
            confirm_path,
            {
                "new_password1": "NuevaClaveSegura123!",
                "new_password2": "NuevaClaveSegura123!",
            },
        )

        self.assertRedirects(
            response, reverse("turnos:password_reset_complete")
        )
        self.assertTrue(
            self.client.login(
                username="usuario",
                password="NuevaClaveSegura123!",
            )
        )
