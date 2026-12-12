from django.contrib import admin

from .models import ConfiguracionCobro, EventoPago, Pago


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

    list_display = ("pk", "turno", "psicologo", "estado", "monto", "moneda", "creado_en")
    list_filter = ("estado",)
    search_fields = ("mp_preference_id", "mp_payment_id")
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
