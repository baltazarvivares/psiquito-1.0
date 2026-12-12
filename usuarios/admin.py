"""Admin integration: the admin site logs in with email too."""

from django.contrib import admin

from .forms import AdminEmailAuthenticationForm

admin.site.login_form = AdminEmailAuthenticationForm
