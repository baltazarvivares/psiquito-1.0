# Panel del administrador

Pantalla interna (`/administracion/`) para el único administrador del sitio:
ver las cuentas de profesionales con su plan y darles beneficios o fijarles
la comisión. El código está en `administracion/` (vistas, formularios,
plantillas) y `planes/admin_acciones.py` (las acciones); el estado del plan
sale de `planes/services.py` (`estado_admin`).

## Cómo habilitarlo

El administrador es la cuenta **activa**, con **`is_staff`**, cuyo email es
`PANEL_ADMIN_EMAIL` (sin distinguir mayúsculas). Hacen falta las tres cosas:
el registro no verifica emails, así que el email solo no alcanza.

1. En el `.env`: `PANEL_ADMIN_EMAIL=email.de.la.cuenta@ejemplo.com`. Vacío =
   panel deshabilitado. Nadie puede registrarse con ese email (el registro
   lo rechaza como "ya registrado").
2. Crear la cuenta con ese email si no existe (por ejemplo
   `python manage.py createsuperuser`).
3. `python manage.py habilitar_admin_panel`: le pone `is_staff=True` a esa
   cuenta (no toca `is_superuser` ni la contraseña; se puede correr de
   nuevo sin problema). Falla con un mensaje claro si el setting está vacío
   o no hay cuenta con ese email.

Cualquier otra persona logueada recibe 404 en todo `/administracion/` (no se
revela que existe); sin sesión, va al login.

## Qué muestra

- **Lista** (`/administracion/`): profesionales, los más nuevos primero, con
  búsqueda por nombre o email y 50 por página. Para cada uno: plan (Gratis,
  Prueba, Pro o Vencido; en Vencido se aclara si fue "Pro cancelado", "Pro
  pausado" o "Beneficio vencido"), hasta cuándo, si el último cobro de la
  suscripción fue rechazado, comisión efectiva (y si es personalizada),
  fecha de alta y cantidad de turnos y de pacientes.
- **Ficha** (`/administracion/<id>/`, desde el nombre en la lista): lo mismo
  más las fechas de la prueba extendida y del Pro sin cargo, el estado de la
  suscripción de Mercado Pago y su próximo cobro, los formularios de las
  acciones y el historial (las últimas 50 acciones, con fecha, detalle y
  email del administrador que la hizo).

**No muestra datos de pacientes**: de los pacientes y turnos solo se
calculan cantidades.

## Acciones

Cada una corre en una transacción con lock del profesional y de su
`AjustePlan`, y deja un registro `AccionAdmin` (quién, cuándo, qué; el
detalle no lleva datos personales). Valen **desde ese momento**.

| Acción | Qué hace |
| --- | --- |
| Extender la prueba gratis (1 a 180 días) | `prueba_extendida_hasta` = lo más tardío entre ahora, la prueba extendida actual y el fin de la prueba de Mercado Pago en curso, más N días. |
| Dar Pro sin cargo (1 a 24 meses) | `pro_regalado_hasta` = lo más tardío entre ahora y el Pro sin cargo actual, más N meses calendario (el 31/01 + 1 mes es el último día de febrero). |
| Quitar un beneficio | Pone la fecha de la prueba extendida y/o del Pro sin cargo en "ahora" (queda como beneficio vencido). Solo si está vigente. |
| Fijar una comisión (0 a 100, hasta 2 decimales, acepta coma) | Pisa la comisión del plan para los cobros que se creen desde ahora. |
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
   tablas `AjustePlan` y `AccionAdmin`).
3. Definir `PANEL_ADMIN_EMAIL` en el `.env` y reiniciar la app.
4. Crear la cuenta si no existe y correr
   `python manage.py habilitar_admin_panel`.
