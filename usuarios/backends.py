"""Authentication backend that identifies accounts by email."""

from asgiref.sync import sync_to_async
from django.contrib.auth import (
    check_password_with_timing_attack_mitigation,
    get_user_model,
)
from django.contrib.auth.backends import ModelBackend
from django.views.decorators.debug import sensitive_variables

from turnos.models import normalizar_email

UserModel = get_user_model()


class EmailBackend(ModelBackend):
    """Authenticate with email (case-insensitive) + password.

    Accepts the email either as ``email=`` or as ``username=`` because
    Django's admin login form always posts the credential as ``username``.
    The value is always treated as an email: logging in with the internal
    username does not work.
    """

    @sensitive_variables("password")
    def authenticate(self, request, username=None, password=None, email=None, **kwargs):
        email = email if email is not None else username
        if email is None or password is None:
            return None
        user = (
            UserModel._default_manager.filter(email__iexact=normalizar_email(email))
            .order_by("pk")
            .first()
        )
        # Runs the hasher even when the user does not exist (timing mitigation).
        if check_password_with_timing_attack_mitigation(
            user, password
        ) and self.user_can_authenticate(user):
            return user
        return None

    @sensitive_variables("password")
    async def aauthenticate(
        self, request, username=None, password=None, email=None, **kwargs
    ):
        return await sync_to_async(self.authenticate)(
            request, username=username, password=password, email=email, **kwargs
        )
