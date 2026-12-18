"""Reconcile recent payments with Mercado Pago (rescue for lost notifications).

Para los pagos con preferencia creada en las últimas ``--horas`` (48 por
defecto) que todavía no están resueltos (pendiente, en proceso, rechazado,
vencido o cancelado), busca en Mercado Pago los pagos de su turno
(``external_reference`` = uuid del turno) y aplica cada uno con la MISMA
lógica que el webhook (``pagos.conciliacion.procesar_pago_mp``, origen
"sistema"). Cubre las notificaciones que se perdieron (incluidas las que
llegaron cuando el webhook todavía era provisorio y respondía 503, y las
que respondió 500 porque la cuenta del profesional necesitaba volver a
vincularse).

Marketplace: cada turno se busca con el token de la cuenta de Mercado Pago
vinculada de su profesional (``pagos.cuentas.token_de``). Sin cuenta, o con
una que no se puede usar (hay que volver a vincularla), avisa por stderr y
sigue con el resto. Un pago local cuya preferencia se creó con OTRA cuenta
(``mp_collector_id`` distinto del de la cuenta actual) se saltea con aviso
y cuenta como error en el resumen (queda sin conciliar): esa cuenta ya no
está vinculada.

Relación con ``limpiar_retenciones`` (``liberar_pagos_vencidos``): el barrido
no libera turnos con un pago "en proceso" o "aprobado", pero si se perdió la
notificación el pago local sigue "pendiente" y la reserva se libera al
vencer. Por eso conviene correr este comando ANTES que
``limpiar_retenciones`` (p. ej. a los minutos 10 y 15 de cada hora, o este
cada 10 minutos): si MP ya aprobó el pago, el turno se confirma antes de que
el barrido lo libere. Si igual se liberó, el pago tardío queda
"a_devolver" (visible en el admin) y nunca se pierde.

Uso:
    python manage.py reconciliar_pagos              # aplica
    python manage.py reconciliar_pagos --dry-run    # solo muestra qué encontró
    python manage.py reconciliar_pagos --horas 24

``--dry-run`` igual consulta a Mercado Pago (solo lectura) pero no escribe
nada en la base.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from pagos import cuentas, mp
from pagos.conciliacion import procesar_pago_mp
from pagos.models import CuentaMercadoPago, EventoPago, Pago

ESTADOS_A_RECONCILIAR = (
    Pago.ESTADO_PENDIENTE,
    Pago.ESTADO_EN_PROCESO,
    Pago.ESTADO_RECHAZADO,
    Pago.ESTADO_VENCIDO,
    Pago.ESTADO_CANCELADO,
)
HORAS_POR_DEFECTO = 48


def pagos_a_reconciliar(horas, ahora=None):
    """Recent payments with a preference that are not settled yet."""
    ahora = ahora or timezone.now()
    return (
        Pago.objects.filter(
            estado__in=ESTADOS_A_RECONCILIAR,
            creado_en__gte=ahora - timedelta(hours=horas),
        )
        .exclude(mp_preference_id="")
        .select_related("turno")
        .order_by("creado_en", "pk")
    )


def _clave_orden(datos):
    # Del más viejo al más nuevo: el último estado aplicado es el más reciente.
    return (str(datos.get("date_last_updated") or ""), str(datos.get("id") or ""))


class Command(BaseCommand):
    help = (
        "Busca en Mercado Pago los pagos de las reservas recientes sin resolver y "
        "aplica su estado (rescate de notificaciones perdidas)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Solo muestra lo que encontró en Mercado Pago, sin cambiar nada.",
        )
        parser.add_argument(
            "--horas",
            type=int,
            default=HORAS_POR_DEFECTO,
            help=f"Antigüedad máxima del pago, en horas (default {HORAS_POR_DEFECTO}).",
        )

    def handle(self, *args, dry_run=False, horas=HORAS_POR_DEFECTO, **options):
        if horas <= 0:
            raise CommandError("--horas tiene que ser mayor que 0.")
        if not settings.MP_HABILITADO:
            raise CommandError("Los cobros con Mercado Pago están deshabilitados.")

        # Varios pagos locales pueden ser del mismo turno: se busca una vez.
        turnos = {}
        pagos_por_turno = {}
        for pago in pagos_a_reconciliar(horas):
            turnos.setdefault(pago.turno_id, pago.turno)
            pagos_por_turno.setdefault(pago.turno_id, []).append(pago)

        revisados = errores = 0
        resultados = {}
        for turno in turnos.values():
            cuenta = CuentaMercadoPago.objects.filter(psicologo_id=turno.psicologo_id).first()
            if cuenta is None:
                errores += 1
                self.stderr.write(
                    f"Turno {turno.pk}: su profesional no tiene una cuenta de Mercado Pago "
                    "vinculada; no se busca."
                )
                continue
            ajenos = [
                pago for pago in pagos_por_turno[turno.pk]
                if pago.mp_collector_id and pago.mp_collector_id != cuenta.mp_user_id
            ]
            # Quedan sin conciliar: cuentan como errores en el resumen.
            errores += len(ajenos)
            for pago in ajenos:
                self.stderr.write(
                    f"Pago {pago.pk} (turno {turno.pk}): se cobró con otra cuenta de Mercado "
                    "Pago que la vinculada ahora; se saltea."
                )
            if len(ajenos) == len(pagos_por_turno[turno.pk]):
                continue
            try:
                access_token = cuentas.token_de(cuenta)
            except cuentas.CuentaNoUtilizable as exc:
                errores += 1
                self.stderr.write(
                    f"Turno {turno.pk}: la cuenta de Mercado Pago de su profesional no se "
                    f"puede usar ({exc.codigo}); no se busca."
                )
                continue
            try:
                pagos_mp = mp.buscar_pagos(turno.uuid, access_token=access_token)
            except mp.ErrorMP:
                # Ya logueado en ``mp`` (sin datos sensibles); sigue con el resto.
                errores += 1
                self.stderr.write(f"No se pudieron buscar los pagos del turno {turno.pk}.")
                continue
            revisados += 1
            for datos in sorted(pagos_mp, key=_clave_orden):
                if dry_run:
                    self.stdout.write(
                        f"[dry-run] Turno {turno.pk}: pago {datos.get('id')} de MP "
                        f"en estado {datos.get('status')!r}."
                    )
                    continue
                resultado = procesar_pago_mp(datos, cuenta, EventoPago.ORIGEN_SISTEMA)
                resultados[resultado] = resultados.get(resultado, 0) + 1
                self.stdout.write(
                    f"Turno {turno.pk}: pago {datos.get('id')} de MP -> {resultado}."
                )

        resumen = ", ".join(f"{clave}: {valor}" for clave, valor in sorted(resultados.items()))
        if dry_run:
            self.stdout.write(
                f"[dry-run] Revisados {revisados} turno(s), {errores} error(es) "
                "(no se cambió nada)."
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Revisados {revisados} turno(s), {errores} error(es). "
                    f"Resultados: {resumen or 'ninguno'}."
                )
            )
