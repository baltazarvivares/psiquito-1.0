"""Re-encrypt every clinical note and addendum with the primary key of NOTAS_CLAVE.

Para rotar NOTAS_CLAVE: agregar la clave nueva ADELANTE (``nueva,vieja``),
reiniciar, correr ``--dry-run`` (cuántas faltan), correr el comando sin
``--dry-run`` y recién cuando ``--dry-run`` informa 0 pendientes sacar la
vieja. Cada fila se re-cifra en su propia transacción, bajo su lock. Solo
cambia el cifrado: el texto (también el de los agregados, inmutables) queda
igual. Manual: no hace falta programarlo.

Imprime contadores e ids: nunca textos ni claves.

Uso:
    python manage.py recifrar_notas_clinicas --dry-run
    python manage.py recifrar_notas_clinicas
"""

from django.core.management.base import BaseCommand, CommandError

from historia import cifrado
from historia.services import recifrar_notas, revisar_cifrado


def _ids(lista):
    return ", ".join(f"{tipo} {pk}" for tipo, pk in lista) or "ninguna"


class Command(BaseCommand):
    help = (
        "Re-cifra con la clave primaria de NOTAS_CLAVE las notas clínicas y sus "
        "agregados (rotación de la clave)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Solo informa cuántas filas no están cifradas con la clave primaria.",
        )

    def handle(self, *args, dry_run=False, **options):
        if not cifrado.configurado():
            raise CommandError("Falta NOTAS_CLAVE: sin clave no se pueden re-cifrar las notas.")

        if dry_run:
            resultado = revisar_cifrado()
            self.stdout.write(
                f"[dry-run] {len(resultado.pendientes)} fila(s) sin cifrar con la clave "
                f"primaria: {_ids(resultado.pendientes)}. Ya con la primaria: "
                f"{resultado.al_dia}. (No se cambió nada.)"
            )
        else:
            resultado = recifrar_notas()
            self.stdout.write(
                f"Re-cifradas: {len(resultado.pendientes)} ({_ids(resultado.pendientes)}). "
                f"Ya estaban con la clave primaria: {resultado.al_dia}."
            )

        if resultado.ilegibles:
            self.stderr.write(
                f"Ilegibles (ninguna clave configurada las descifra): "
                f"{len(resultado.ilegibles)} ({_ids(resultado.ilegibles)}). Revisá que "
                "NOTAS_CLAVE tenga todas las claves (¿se sacó una vieja antes de tiempo?)."
            )
            raise CommandError(f"{len(resultado.ilegibles)} fila(s) ilegibles.")
        if not dry_run:
            self.stdout.write(self.style.SUCCESS("Listo."))
