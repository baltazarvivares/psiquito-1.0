# Panel del administrador

Pantalla interna (`/panel-admin/`) para el único administrador del sitio:
ver las cuentas de profesionales con su plan y darles beneficios o fijarles
la comisión. El código está en `administracion/` (vistas, formularios,
plantillas) y `planes/admin_acciones.py` (las acciones); el estado del plan
sale de `planes/services.py` (`estado_admin`).

## Cómo habilitarlo

El administrador es la cuenta **activa**, con **`is_staff`**, cuyo email es
`ADMIN_EMAIL` (sin distinguir mayúsculas). Hacen falta las tres cosas:
el registro no verifica emails, así que el email solo no alcanza.

1. En el `.env`: `ADMIN_EMAIL=email.de.la.cuenta@ejemplo.com`. Vacío =
   panel deshabilitado. Nadie puede registrarse con ese email (el registro
   lo rechaza como "ya registrado").
2. Crear la cuenta con ese email si no existe (por ejemplo
   `python manage.py createsuperuser`).
3. `python manage.py habilitar_admin_panel`: le pone `is_staff=True` a esa
   cuenta (no toca `is_superuser` ni la contraseña; se puede correr de
   nuevo sin problema). Falla con un mensaje claro si el setting está vacío
   o no hay cuenta con ese email.

El panel tiene su propio login, `/panel-admin/entrar/` (comparte la sesión
de Django con el resto del sitio): solo deja entrar al administrador; con
cualquier otra cuenta, aunque la contraseña sea correcta, da el mismo error
genérico y no inicia sesión. Después va a la lista (o al `next`, solo si es
una ruta del panel). `/panel-admin/salir/` cierra la sesión (solo POST) y
vuelve al login del panel.

Cualquier otra persona logueada recibe 404 en todo `/panel-admin/`,
incluidos `entrar/` y `salir/` (no se revela que existe); sin sesión, va a
`/panel-admin/entrar/`. Con `ADMIN_EMAIL` vacío, todo `/panel-admin/`
(también `entrar/`) da 404, incluso sin sesión. `salir/` ignora `next`.

En el panel el logo lleva a la lista, no se muestra la navegación del
profesional y el botón de la barra es "Salir". La app normal no tiene
ningún link al panel. La ficha recibe `?volver=` (solo la ruta de la lista
con `q`, `estado` y `pagina`; cualquier otra cosa se ignora) para que
"Volver a la lista" y las acciones conserven los filtros.

## Qué muestra

- **Lista** (`/panel-admin/`): profesionales, los más nuevos primero, con
  búsqueda por nombre o email, filtro por estado y 50 por página. Para cada
  uno: estado del plan con un ícono (Gratis ○, Prueba ◷, Pro ★ = suscripción
  paga, Pro manual ✦ = Pro sin cargo dado por el admin, Vencido/pausado ⏸ =
  suscripción pausada o beneficio vencido, Cancelado ✕ = lo último que
  terminó fue una suscripción cancelada), hasta cuándo, si el último cobro de la
  suscripción fue rechazado, comisión efectiva (y si es personalizada),
  fecha de alta y cantidad de turnos y de pacientes.
- **Ficha** (`/panel-admin/<id>/`, desde el nombre en la lista): lo mismo
  más las fechas de la prueba extendida y del Pro manual, el estado de la
  suscripción de Mercado Pago y su próximo cobro, los formularios de las
  acciones, el historial de suscripciones, los últimos 50 eventos del plan
  (cambios de estado de sus suscripciones) y el historial de acciones (las
  últimas 50, con fecha, detalle y email del administrador que la hizo).

**No muestra datos de pacientes**: de los pacientes y turnos solo se
calculan cantidades.

## Acciones

Todas piden marcar una casilla de confirmación. Cada una corre en una transacción con lock del profesional y de su
`AjustePlan`, y deja un registro `AccionAdmin` (quién, cuándo, qué; el
detalle no lleva datos personales). Valen **desde ese momento**.

| Acción | Qué hace |
| --- | --- |
| Extender la prueba gratis (1 a 180 días o 1 a 6 meses) | `prueba_extendida_hasta` = lo más tardío entre ahora, la prueba extendida actual y el fin de la prueba de Mercado Pago en curso, más N días o N meses calendario. |
| Dar Pro manual (1 a 24 meses) | `pro_regalado_hasta` = lo más tardío entre ahora y el Pro manual actual, más N meses calendario (el 31/01 + 1 mes es el último día de febrero). Al vencer vuelve a su plan: conserva sus pacientes, pero en Gratis no suma nuevos mientras tenga el máximo o más. |
| Quitar el Pro manual | Pone `pro_regalado_hasta` en "ahora" (queda como beneficio vencido). Solo si está vigente. |
| Quitar la prueba extendida | Pone `prueba_extendida_hasta` en "ahora". Solo si está vigente. |
| Fijar una comisión (0 a 50, hasta 2 decimales, acepta coma) | Pisa la comisión del plan para los cobros que se creen desde ahora. |
| Quitar la comisión personalizada | Vuelve a la comisión del plan. |

Mientras tenga un beneficio vigente el profesional es Pro (comisión del plan
Pro y pacientes ilimitados), salvo que tenga comisión personalizada.

La comisión de un cobro se fija al crearlo (`pagos.services.crear_pago`):
cambiarla no modifica los cobros ya creados.

## Mercado Pago

**Los beneficios no tocan Mercado Pago.** Si el profesional tiene una
suscripción (pendiente, autorizada o pausada) sus cobros siguen igual: el
panel lo avisa. Dar Pro sin cargo a alguien que paga no le suspende la
cuota; si corresponde, que cancele la suscripción desde su pantalla de
planes (sigue con Pro sin cargo hasta la fecha del beneficio).

Si la suscripción se cancela o se pausa mientras tiene un beneficio
vigente, no se le manda el mail "volviste al plan Gratis" (sigue siendo
Pro).

## Deploy

1. Backup de la base antes de migrar:
   `pg_dump -Fc -f psiquito-antes-planes-0003.dump <base>`.
2. `python manage.py migrate` (aplica `planes.0003_ajuste_plan_y_acciones_admin`:
   tablas `AjustePlan` y `AccionAdmin`; y `planes.0004_comision_0_50_y_quitar_pro_manual`:
   comisión personalizada de 0 a 50 y la acción "Quitar el Pro manual").
   Si la 0003 ya estaba aplicada, la 0004 lleva a 50 las comisiones
   personalizadas mayores a 50 antes de agregar el constraint nuevo.
3. Definir `ADMIN_EMAIL` en el `.env` (antes se llamaba `PANEL_ADMIN_EMAIL`)
   y reiniciar la app.
4. Crear la cuenta si no existe y correr
   `python manage.py habilitar_admin_panel`.
