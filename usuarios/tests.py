"""Tests for email-based login, admin login and psychologist registration."""

from django.contrib.auth import authenticate
from django.test import TestCase
from django.urls import reverse

from turnos.models import Persona, Psicologo
from usuarios.forms import MENSAJE_LOGIN_INVALIDO

CLAVE = "ClaveSegura123!"


class EmailLoginTests(TestCase):
    def setUp(self):
        self.user = Persona.objects.create_user(
            username="usuario_interno",
            email="ana@example.com",
            password=CLAVE,
            dni="12345678",
            genero="femenino",
            telefono="1122334455",
        )

    def _login(self, email, password=CLAVE, **extra):
        return self.client.post(
            reverse("usuarios:login"), {"email": email, "password": password, **extra}
        )

    def test_login_page_asks_for_email(self):
        response = self.client.get(reverse("usuarios:login"))

        self.assertContains(response, 'type="email"')
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'autocomplete="email"')
        self.assertNotContains(response, 'name="username"')

    def test_login_with_email(self):
        response = self._login("ana@example.com")

        # Account without profile: the agenda then sends it to complete it.
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_login_with_uppercase_email_and_spaces(self):
        response = self._login("  ANA@Example.COM ")

        # Account without profile: the agenda then sends it to complete it.
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )

    def test_login_with_username_fails(self):
        response = self._login("usuario_interno")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, MENSAJE_LOGIN_INVALIDO)

    def test_wrong_password_and_unknown_email_share_generic_message(self):
        wrong_password = self._login("ana@example.com", "otra-clave")
        unknown_email = self._login("nadie@example.com")

        for response in (wrong_password, unknown_email):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertEqual(
                response.context["form"].non_field_errors(), [MENSAJE_LOGIN_INVALIDO]
            )

    def test_inactive_user_cannot_log_in(self):
        self.user.is_active = False
        self.user.save()

        response = self._login("ana@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(
            response.context["form"].non_field_errors(), [MENSAJE_LOGIN_INVALIDO]
        )

    def test_next_is_kept_and_followed(self):
        destino = reverse("turnos:horarios")
        login_page = self.client.get(f"{reverse('usuarios:login')}?next={destino}")
        self.assertContains(
            login_page, f'<input type="hidden" name="next" value="{destino}">'
        )

        response = self._login("ana@example.com", next=destino)

        self.assertRedirects(response, destino, fetch_redirect_response=False)

    def test_external_next_is_ignored(self):
        response = self._login("ana@example.com", next="https://evil.example.com/")

        # Account without profile: the agenda then sends it to complete it.
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )

    def test_backend_accepts_email_kwarg_or_email_as_username(self):
        self.assertEqual(authenticate(email="Ana@example.com", password=CLAVE), self.user)
        self.assertEqual(
            authenticate(username="ana@example.com", password=CLAVE), self.user
        )
        self.assertIsNone(authenticate(username="usuario_interno", password=CLAVE))
        self.assertIsNone(authenticate(email="ana@example.com", password=None))

    def test_client_login_with_email(self):
        self.assertTrue(self.client.login(email="ana@example.com", password=CLAVE))


class AdminEmailLoginTests(TestCase):
    def setUp(self):
        self.admin = Persona.objects.create_superuser(
            username="admin_interno",
            email="admin@example.com",
            password=CLAVE,
            dni="99999999",
            genero="otro",
            telefono="1100000000",
        )

    def test_admin_login_with_email(self):
        login_page = self.client.get(reverse("admin:login"))
        self.assertContains(login_page, "Email")
        self.assertContains(login_page, 'type="email"')

        response = self.client.post(
            reverse("admin:login"),
            {
                "username": "ADMIN@example.com",
                "password": CLAVE,
                "next": reverse("admin:index"),
            },
        )

        self.assertRedirects(response, reverse("admin:index"))

    def test_admin_login_with_username_fails(self):
        response = self.client.post(
            reverse("admin:login"),
            {"username": "admin_interno", "password": CLAVE},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)


class RegisterTests(TestCase):
    def _datos(self, **extra):
        return {
            "email": "Nueva.Psico@Example.com",
            "dni": "87654321",
            "genero": "femenino",
            "telefono": "1199887766",
            "matricula": "MN-11111",
            "password1": "UnaClaveSegura123!",
            "password2": "UnaClaveSegura123!",
            "acepta_legal": "on",
            **extra,
        }

    def test_register_form_does_not_ask_for_username(self):
        response = self.client.get(reverse("usuarios:register"))

        self.assertNotContains(response, 'name="username"')
        self.assertNotIn("username", response.context["form"].fields)

    def test_register_generates_username_and_normalizes_email(self):
        Persona.objects.create_user(
            username="nuevapsico",
            email="otra@example.com",
            password=CLAVE,
            dni="11111111",
            genero="otro",
            telefono="1100000000",
        )

        response = self.client.post(reverse("usuarios:register"), self._datos())

        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        psicologo = Psicologo.objects.get(email="nueva.psico@example.com")
        self.assertEqual(psicologo.username, "nuevapsico-1")
        self.client.logout()
        self.assertTrue(
            self.client.login(email="nueva.psico@example.com", password="UnaClaveSegura123!")
        )

    def test_register_rejects_email_differing_only_in_case(self):
        Persona.objects.create_user(
            username="existente",
            email="nueva.psico@example.com",
            password=CLAVE,
            dni="11111111",
            genero="otro",
            telefono="1100000000",
        )

        response = self.client.post(
            reverse("usuarios:register"), self._datos(email="NUEVA.PSICO@EXAMPLE.COM")
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("email"))
        self.assertFalse(Psicologo.objects.exists())

    def test_register_rejects_panel_admin_email_with_the_generic_message(self):
        with self.settings(ADMIN_EMAIL="admin.sitio@example.com"):
            response = self.client.post(
                reverse("usuarios:register"), self._datos(email=" Admin.Sitio@EXAMPLE.com ")
            )
            self.assertEqual(response.status_code, 200)
            # Mismo mensaje que un email ya usado: no revela que es el del admin.
            self.assertEqual(
                response.context["form"].errors["email"], ["Ese correo ya está registrado."]
            )
            self.assertFalse(Persona.objects.exists())
            # Otro email se registra normalmente.
            response = self.client.post(reverse("usuarios:register"), self._datos())
            self.assertEqual(response.status_code, 302)
        # Sin setting no se rechaza nada por esto.
        self.client.logout()
        with self.settings(ADMIN_EMAIL=""):
            response = self.client.post(
                reverse("usuarios:register"),
                self._datos(email="admin.sitio@example.com", dni="11223344", matricula="MN-33333"),
            )
            self.assertEqual(response.status_code, 302)

    def test_register_normalizes_dni_and_matricula_and_rejects_variants(self):
        response = self.client.post(
            reverse("usuarios:register"),
            self._datos(dni="87.654-321", matricula="  mn   11111 "),
        )
        self.assertRedirects(
            response, reverse("turnos:agenda"), fetch_redirect_response=False
        )
        psicologo = Psicologo.objects.get(email="nueva.psico@example.com")
        self.assertEqual(psicologo.dni, "87654321")
        self.assertEqual(psicologo.matricula, "MN 11111")

        self.client.logout()
        response = self.client.post(
            reverse("usuarios:register"),
            self._datos(email="otra.psico@example.com", dni="87 654 321", matricula="MN-22"),
        )
        self.assertTrue(response.context["form"].has_error("dni"))
        response = self.client.post(
            reverse("usuarios:register"),
            self._datos(email="otra.psico@example.com", dni="1", matricula="Mn 11111"),
        )
        self.assertTrue(response.context["form"].has_error("matricula"))
        self.assertEqual(Psicologo.objects.count(), 1)


class PasswordResetEmailTests(TestCase):
    def test_reset_email_is_not_html_escaped(self):
        from django.core import mail

        Persona.objects.create_user(
            username="dangelo", email="dangelo@example.com", password=CLAVE,
            first_name="D'Angelo",
        )
        self.client.post(reverse("usuarios:password_reset"), {"email": "dangelo@example.com"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Hola D'Angelo,", mail.outbox[0].body)
        self.assertNotIn("&#x27;", mail.outbox[0].body)
