"""Re-encrypt the Mercado Pago tokens of every linked account with the primary key.

Para rotar MP_TOKENS_CLAVE: agregar la clave nueva ADELANTE (``nueva,vieja``),
reiniciar, correr ``--dry-run`` (cuántas cuentas faltan), correr el comando
sin ``--dry-run`` y recién cuando ``--dry-run`` informa 0 pendientes sacar la
vieja. Cada cuenta se re-cifra en su propia transacción, bajo el lock de su
fila (``pagos.cuentas.recifrar_tokens``). Manual: no hace falta programarlo.

Las cuentas ilegibles (ninguna clave configurada descifra algún token) se
informan por id y el comando sigue con las demás; al final sale con error.
Imprime contadores e ids de cuenta: nunca tokens ni claves.

Uso:
    python manage.py recifrar_tokens_mp --dry-run  # solo informa cuántas faltan
    python manage.py recifrar_tokens_mp            # re-cifra
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from pagos.cuentas import recifrar_tokens, revisar_cifrado


def _ids(lista):
    return ", ".join(str(cuenta_id) for cuenta_id in lista) or "ninguna"


class Command(BaseCommand):
    help = (
        "Re-cifra con la clave primaria de MP_TOKENS_CLAVE los tokens de Mercado Pago "
        "de las cuentas vinculadas (rotación de la clave)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help=(
                "Solo informa cuántas cuentas tienen algún token sin cifrar con la clave "
                "primaria, sin cambiar nada."
            ),
        )

    def handle(self, *args, dry_run=False, **options):
        if not settings.MP_TOKENS_CLAVES:
            raise CommandError(
                "Falta MP_TOKENS_CLAVE: sin clave no se pueden re-cifrar los tokens."
            )

        if dry_run:
            resultado = revisar_cifrado()
            self.stdout.write(
                f"[dry-run] {len(resultado.pendientes)} cuenta(s) con algún token sin "
                f"cifrar con la clave primaria: {_ids(resultado.pendientes)}. "
                f"Ya con la primaria: {len(resultado.al_dia)}. (No se cambió nada.)"
            )
        else:
            resultado = recifrar_tokens()
            self.stdout.write(
                f"Re-cifradas: {len(resultado.pendientes)} ({_ids(resultado.pendientes)}). "
                f"Ya estaban con la clave primaria: {len(resultado.al_dia)}."
            )

        if resultado.ilegibles:
            self.stderr.write(
                f"Ilegibles (ninguna clave configurada las descifra): "
                f"{len(resultado.ilegibles)} ({_ids(resultado.ilegibles)}). "
                "Revisá que MP_TOKENS_CLAVE tenga todas las claves (¿se sacó una vieja "
                "antes de tiempo?); si no, esos profesionales tienen que volver a "
                "vincular su cuenta."
            )
            raise CommandError(
                f"{len(resultado.ilegibles)} cuenta(s) con tokens ilegibles."
            )
        if not dry_run:
            self.stdout.write(self.style.SUCCESS("Listo."))
