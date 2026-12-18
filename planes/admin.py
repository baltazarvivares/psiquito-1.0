from django.contrib import admin

from .models import (
    AccionAdmin,
    AjustePlan,
    ConfiguracionAltas,
    CotizacionDolar,
    EventoSuscripcion,
    Suscripcion,
)


class SoloLecturaAdmin(admin.ModelAdmin):
    """Written only by the subscription flow and the commands: read-only here."""

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EventoSuscripcionInline(admin.TabularInline):
    """Read-only audit trail inside the subscription page."""

    model = EventoSuscripcion
    extra = 0
    can_delete = False
    fields = ("creado_en", "estado_anterior", "estado_nuevo", "origen", "detalle")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Suscripcion)
class SuscripcionAdmin(SoloLecturaAdmin):
    list_display = (
        "pk", "psicologo", "estado", "monto_ars", "con_prueba_gratis",
        "proximo_cobro", "ultimo_cobro_estado", "creada_en",
    )
    # ``Psicologo.__str__`` usa nombre y apellido (de Persona, que el join trae).
    list_select_related = ("psicologo",)
    list_filter = ("estado", "con_prueba_gratis", "ultimo_cobro_estado")
    search_fields = ("mp_preapproval_id",)
    inlines = (EventoSuscripcionInline,)


@admin.register(EventoSuscripcion)
class EventoSuscripcionAdmin(SoloLecturaAdmin):
    """Audit events: append-only, never edited or deleted."""

    list_display = ("suscripcion", "estado_anterior", "estado_nuevo", "origen", "creado_en")
    list_select_related = ("suscripcion__psicologo",)
    list_filter = ("origen", "estado_nuevo")


@admin.register(CotizacionDolar)
class CotizacionDolarAdmin(SoloLecturaAdmin):
    list_display = ("fecha", "casa", "valor_venta", "fuente", "obtenida_en")
    list_filter = ("casa",)
    date_hierarchy = "fecha"


@admin.register(AjustePlan)
class AjustePlanAdmin(SoloLecturaAdmin):
    """Written only from the administrator panel (with its audit trail)."""

    list_display = (
        "psicologo", "prueba_extendida_hasta", "pro_regalado_hasta",
        "comision_porcentaje", "max_altas_pacientes", "actualizado_en",
    )
    list_select_related = ("psicologo",)


@admin.register(AccionAdmin)
class AccionAdminAdmin(SoloLecturaAdmin):
    """Administrator actions: append-only, never edited or deleted."""

    list_display = ("psicologo", "accion", "admin", "detalle", "creado_en")
    list_select_related = ("psicologo", "admin")
    list_filter = ("accion",)


@admin.register(ConfiguracionAltas)
class ConfiguracionAltasAdmin(SoloLecturaAdmin):
    """Written only from the administrator panel (with its audit trail)."""

    list_display = ("max_altas", "horas_ventana", "actualizado_en")
