"""Renew the Mercado Pago tokens of the linked accounts that expire soon (daily).

El access token de cada cuenta vinculada dura 180 días; este comando renueva
los que vencen en menos de 30 (``pagos.cuentas.MARGEN_RENOVACION``) con el
refresh token, que Mercado Pago rota en cada renovación. Si MP responde
``invalid_grant`` (el profesional revocó el permiso, o el refresh venció), la
cuenta queda marcada "requiere volver a vincular" y se le avisa por mail al
profesional (una sola vez).

Correrlo una vez por día (p. ej. a las 4:00). Imprime contadores e ids de
cuenta: nunca tokens.

Uso:
    python manage.py renovar_tokens_mp            # renueva
    python manage.py renovar_tokens_mp --dry-run  # solo lista qué renovaría
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from pagos.cuentas import cuentas_por_vencer, renovar_cuentas_por_vencer


def _ids(lista):
    return ", ".join(str(cuenta_id) for cuenta_id in lista) or "ninguna"


class Command(BaseCommand):
    help = (
        "Renueva los tokens de Mercado Pago de las cuentas vinculadas que vencen en "
        "menos de 30 días."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Solo muestra qué cuentas renovaría, sin llamar a Mercado Pago.",
        )

    def handle(self, *args, dry_run=False, **options):
        if not settings.MP_MARKETPLACE_CONFIGURADO:
            raise CommandError(
                "La vinculación de cuentas de Mercado Pago no está configurada "
                "(MP_CLIENT_ID, MP_CLIENT_SECRET, MP_WEBHOOK_SECRET y MP_TOKENS_CLAVE)."
            )

        if dry_run:
            ids = list(cuentas_por_vencer().values_list("pk", flat=True))
            self.stdout.write(
                f"[dry-run] {len(ids)} cuenta(s) por renovar: {_ids(ids)} "
                "(no se cambió nada)."
            )
            return

        resultado = renovar_cuentas_por_vencer()
        self.stdout.write(
            f"Renovadas: {len(resultado.renovadas)} ({_ids(resultado.renovadas)})."
        )
        if resultado.sin_cambios:
            self.stdout.write(
                f"Sin cambios (ya renovadas o desvinculadas): {len(resultado.sin_cambios)} "
                f"({_ids(resultado.sin_cambios)})."
            )
        if resultado.requieren_revincular:
            self.stderr.write(
                f"Requieren volver a vincular: {len(resultado.requieren_revincular)} "
                f"({_ids(resultado.requieren_revincular)})."
            )
        if resultado.errores:
            self.stderr.write(
                f"Con error (se reintenta en la próxima corrida): {len(resultado.errores)} "
                f"({_ids(resultado.errores)})."
            )
        total = (
            len(resultado.renovadas) + len(resultado.sin_cambios)
            + len(resultado.requieren_revincular) + len(resultado.errores)
        )
        self.stdout.write(self.style.SUCCESS(f"Revisadas {total} cuenta(s)."))
