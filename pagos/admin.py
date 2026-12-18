from django.contrib import admin

from .models import ConfiguracionCobro, CuentaMercadoPago, EventoPago, Pago

# Nunca se muestran en el admin (ni siquiera cifrados).
CAMPOS_TOKENS_CIFRADOS = ("access_token_cifrado", "refresh_token_cifrado")


@admin.register(CuentaMercadoPago)
class CuentaMercadoPagoAdmin(admin.ModelAdmin):
    """Linked Mercado Pago accounts: read-only, without the encrypted tokens.

    They are created and refreshed only by the OAuth flow.
    """

    list_display = ("psicologo", "mp_user_id", "live_mode", "vence_en", "requiere_revincular", "vinculada_en")
    # ``Psicologo.__str__`` usa nombre y apellido (de Persona, que el join trae).
    list_select_related = ("psicologo",)
    list_filter = ("live_mode", "requiere_revincular")
    search_fields = ("mp_user_id",)
    exclude = CAMPOS_TOKENS_CIFRADOS

    def get_readonly_fields(self, request, obj=None):
        return [
            field.name
            for field in self.model._meta.fields
            if field.name not in CAMPOS_TOKENS_CIFRADOS
        ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ConfiguracionCobro)
class ConfiguracionCobroAdmin(admin.ModelAdmin):
    list_display = ("psicologo", "modo", "monto_fijo", "porcentaje", "minutos_retencion", "actualizado_en")
    list_filter = ("modo",)
    raw_id_fields = ("psicologo",)


class EventoPagoInline(admin.TabularInline):
    """Read-only audit trail inside the payment page."""

    model = EventoPago
    extra = 0
    can_delete = False
    fields = ("creado_en", "estado_anterior", "estado_nuevo", "origen", "actor", "detalle")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    """Payments are written only by the payment flow: read-only here."""

    list_display = ("pk", "turno", "psicologo", "estado", "monto", "comision", "moneda", "creado_en")
    list_filter = ("estado",)
    search_fields = ("mp_preference_id", "mp_payment_id", "mp_collector_id")
    inlines = (EventoPagoInline,)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EventoPago)
class EventoPagoAdmin(admin.ModelAdmin):
    """Audit events: append-only, never edited or deleted."""

    list_display = ("pago", "estado_anterior", "estado_nuevo", "origen", "actor", "creado_en")
    list_filter = ("origen", "estado_nuevo")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
