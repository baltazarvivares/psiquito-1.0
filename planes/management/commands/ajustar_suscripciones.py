"""Adjust the Pro subscriptions' amount before each charge and re-sync them (daily).

Para cada suscripción autorizada cuyo próximo cobro es en 3 días o menos y
que todavía no se ajustó para ese cobro, recalcula el precio en pesos con
la cotización vigente y, si cambió, lo modifica en Mercado Pago. Además
vuelve a consultar en MP las suscripciones vigentes sin novedades en 24 h
(red de seguridad por si se perdió un webhook). Ver
``planes.services.ajustar_montos``.

Correrlo una vez por día, después de ``actualizar_cotizacion_dolar``.
Imprime contadores e ids de suscripción: nunca tokens ni datos de MP.

Uso:
    python manage.py ajustar_suscripciones
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from planes.services import ajustar_montos


def _ids(lista):
    return ", ".join(str(pk) for pk in lista) or "ninguna"


class Command(BaseCommand):
    help = (
        "Ajusta el monto en pesos de las suscripciones Pro antes de cada cobro y "
        "las re-sincroniza con Mercado Pago."
    )

    def handle(self, *args, **options):
        if not settings.MP_HABILITADO:
            raise CommandError(
                "Mercado Pago no está configurado (MP_CLIENT_ID, MP_CLIENT_SECRET, "
                "MP_WEBHOOK_SECRET y MP_TOKENS_CLAVE)."
            )
        resumen = ajustar_montos()
        self.stdout.write(f"Monto ajustado: {len(resumen.ajustadas)} ({_ids(resumen.ajustadas)}).")
        self.stdout.write(
            f"Sin cambio de monto: {len(resumen.sin_cambio)} ({_ids(resumen.sin_cambio)})."
        )
        self.stdout.write(
            f"Re-sincronizadas: {len(resumen.sincronizadas)} ({_ids(resumen.sincronizadas)})."
        )
        if resumen.sin_cotizacion:
            self.stderr.write(
                "No hay cotización del dólar guardada: no se ajustó ningún monto "
                "(corré actualizar_cotizacion_dolar)."
            )
        if resumen.errores:
            self.stderr.write(
                f"Con error (se reintenta en la próxima corrida): {len(resumen.errores)} "
                f"({_ids(resumen.errores)})."
            )
        if resumen.errores or resumen.sin_cotizacion:
            raise CommandError("Hubo errores: revisá el detalle arriba.")
        self.stdout.write(self.style.SUCCESS("Listo."))
