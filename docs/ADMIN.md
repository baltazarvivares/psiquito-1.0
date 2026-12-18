# Panel del administrador

## Qué es

Pantalla interna (`/panel-admin/`) para el **único administrador** del
sitio: ver las cuentas de profesionales con su plan y su actividad, darles
beneficios (prueba extendida, Pro sin cargo) y fijarles una comisión
personalizada. No muestra datos de pacientes.

Código: `administracion/` (vistas finas, formularios, plantillas, comando),
`planes/admin_acciones.py` (las acciones) y `planes/services.py`
(`estado_admin`, el estado del plan que ve el panel).

## Cómo habilitarlo

El administrador es la cuenta **activa**, con **`is_staff`**, cuyo email es
`ADMIN_EMAIL` (sin distinguir mayúsculas). Hacen falta las tres cosas: el
registro no verifica emails, así que el email solo no alcanza.

1. En el `.env`: `ADMIN_EMAIL=email.de.la.cuenta@ejemplo.com`. Vacío =
   panel deshabilitado. Nadie puede registrarse con ese email (el registro
   lo rechaza como "ya registrado").
2. Crear la cuenta con ese email si no existe (por ejemplo
   `python manage.py createsuperuser`).
3. `python manage.py habilitar_admin_panel`: le pone `is_staff=True` a esa
   cuenta (no toca `is_superuser` ni la contraseña; se puede correr de
   nuevo). Falla con un mensaje claro si el setting está vacío o no hay
   cuenta con ese email.

## Acceso

- **Entrar**: `/panel-admin/entrar/`, login propio del panel que comparte la
  sesión con el resto del sitio. Solo deja entrar al administrador: con
  cualquier otra cuenta, aunque la contraseña sea correcta, da el mismo
  error genérico y no inicia sesión. Sin sesión, cualquier URL del panel
  lleva acá.
- **`next`**: después de entrar va a la lista, o al `next` solo si es una
  ruta del panel (ni otro sitio, ni otra parte de la app, ni `entrar/` o
  `salir/`, ni rutas con `..` que se salgan del panel).
- **Salir**: `/panel-admin/salir/`, **solo POST** (botón "Salir" de la
  barra); cierra la sesión y vuelve a `entrar/`. Ignora `next`.
- **404 para cualquier otro usuario logueado** en todo `/panel-admin/`,
  incluidos `entrar/` y `salir/`: no se revela que el panel existe.
- **404 para todos con `ADMIN_EMAIL` vacío**, incluso sin sesión.
- La app normal no tiene ningún link al panel. En el panel el logo lleva a
  la lista y no aparece la navegación del profesional.

## Estados del plan

Siempre con ícono y texto (el color acompaña, no reemplaza). Si aplican
varios, gana el primero de la tabla.

| Ícono | Estado | Cuándo aplica |
| --- | --- | --- |
| ★ | Pro | Suscripción de Mercado Pago autorizada y fuera de su período de prueba (paga). |
| ✦ | Pro manual | Pro sin cargo dado desde el panel, vigente. |
| ◷ | Prueba | Suscripción en su prueba gratis o prueba extendida vigente (muestra el fin más tardío). |
| ⏸ | Vencido/pausado | Fue Pro y ya no: suscripción pausada, o lo último que terminó fue un beneficio (prueba extendida o Pro manual). |
| ✕ | Cancelado | Fue Pro y lo último que terminó fue una suscripción cancelada. |
| ○ | Gratis | Nunca fue Pro. |

Aparte, la marca **⚠ Cobro rechazado** si tiene una suscripción autorizada
cuyo último cobro fue rechazado (también durante la prueba).

## Lista

`/panel-admin/`: profesionales, los más nuevos primero.

- **Búsqueda** por nombre, apellido o email (cada palabra tiene que
  aparecer).
- **Filtro** por estado del plan (los de la tabla de arriba).
- **Paginación** de 50 por página; los filtros se conservan al paginar.
- **Columnas**: nombre (link a la ficha; si no tiene nombre ni apellido
  cargados dice "Sin nombre cargado"), email, plan/estado (con "hasta" o
  desde cuándo venció), alta, turnos, pacientes, comisión vigente (y si es
  personalizada) y **Acciones**: el botón "Ver y modificar", que abre la
  ficha (donde están las acciones) conservando los filtros de la lista.

En el celular las tablas pasan a tarjetas.

## Ficha

`/panel-admin/<id>/`: estado del plan, hasta cuándo, fechas de la prueba
extendida y del Pro manual, comisión vigente, estado de la suscripción de
Mercado Pago y su próximo cobro, alta y cantidades. Abajo, los historiales:

- **Suscripciones** de Mercado Pago (todas, las más nuevas primero).
- **Eventos del plan**: cambios de estado de sus suscripciones (los últimos
  50).
- **Acciones del administrador** sobre la cuenta (las últimas 50, con
  fecha, detalle y quién la hizo).

"Volver a la lista" y las acciones conservan los filtros de la lista
(`?volver=`, que solo acepta la ruta de la lista con `q`, `estado` y
`pagina`).

## Acciones

| Acción | Límites | Qué hace |
| --- | --- | --- |
| Extender la prueba gratis | 1–180 días o 1–6 meses | Suma desde lo más tardío entre ahora, la prueba extendida actual y el fin de la prueba de Mercado Pago en curso. |
| Dar Pro manual | 1–24 meses | Suma meses calendario desde ahora o desde el fin del Pro manual vigente (el 31/01 + 1 mes es el último día de febrero). |
| Quitar el Pro manual | Solo si está vigente | Lo termina ahora. |
| Quitar la prueba extendida | Solo si está vigente | La termina ahora. |
| Fijar una comisión | 0–50 %, hasta 2 decimales (acepta coma) | Reemplaza la comisión del plan para los cobros nuevos. |
| Quitar la comisión personalizada | Solo si tiene una | Vuelve a la comisión del plan. |

- **Todas piden confirmación** (una casilla que nombra la cuenta) y valen
  desde ese momento.
- Cada una corre en una transacción con lock del profesional y de su
  `AjustePlan`, y queda registrada en **`AccionAdmin`**.
- Si el formulario es inválido, la ficha vuelve (status 400) con lo
  tipeado y el error junto al campo; no se hace nada. Si la acción ya no
  aplica (por ejemplo, el Pro manual venció mientras tanto), se avisa con
  un mensaje.
- Mientras tenga un beneficio vigente el profesional es Pro: pacientes
  ilimitados y la comisión del plan Pro, salvo que tenga comisión
  personalizada.

## Cuando vence el Pro manual

Vuelve a **Gratis** (o a lo que le corresponda por su suscripción) y queda
como "Vencido/pausado · Beneficio vencido". **Conserva todos sus
pacientes**, pero con 15 o más (el máximo del plan Gratis,
`PLAN_GRATIS_MAX_PACIENTES`) no puede dar de alta nuevos hasta bajar del
máximo o pasarse a Pro.

## Comisión personalizada

Se guarda en `AjustePlan.comision_porcentaje` y la usa
`planes.services.comision_porcentaje_de`. `pagos.services.crear_pago` fija
la comisión **al crear** cada cobro (`Pago.comision`): cambiarla o quitarla
no modifica los cobros ya creados. Los pagos adicionales siguen sin
comisión.

## Mercado Pago

**El panel no toca Mercado Pago**: ninguna acción llama a su API ni cambia
las suscripciones. Si el profesional tiene una suscripción vigente
(pendiente, autorizada o pausada), la ficha muestra un aviso y cada acción
lo repite: sus cobros siguen igual. Si alguien que paga recibe Pro sin
cargo y quiere dejar de pagar, cancela la suscripción desde su pantalla de
planes.

Si la suscripción se cancela o se pausa mientras tiene un beneficio
vigente, no se le manda el mail "volviste al plan Gratis" (sigue siendo
Pro).

## Privacidad

De pacientes y turnos el panel **solo hace `COUNT`**: no lee ni muestra
nombres, emails, teléfonos, notas ni fechas de turnos. Lo verifican, en
`administracion/tests.py`:

- `PrivacidadSQLTests`: revisa el SQL de la lista (con y sin filtros) y de
  la ficha; fuera de los `COUNT`, ninguna consulta toca tablas de pacientes
  ni de turnos.
- `ListaTests.test_sin_datos_de_pacientes` y
  `FichaTests.test_contenido_sin_datos_de_pacientes`: los datos de los
  pacientes no aparecen en el HTML.

El detalle de `AccionAdmin` tampoco lleva datos personales.

## Auditoría

Cada acción crea un `AccionAdmin` con el profesional, el administrador, la
acción, la fecha y un detalle corto (por ejemplo "+30 días, hasta
18/01/2027" o "Comisión 1,50%"). Se ve en la ficha ("Historial de
acciones") y en el admin de Django. Si se borra la cuenta del
administrador, el registro queda ("Cuenta borrada").

## Deploy

1. Backup antes de migrar (planes `0003` y `0004`):
   `pg_dump -Fc -f psiquito-antes-planes-0003.dump <base>`.
2. `python manage.py migrate`: `planes.0003_ajuste_plan_y_acciones_admin`
   (tablas `AjustePlan` y `AccionAdmin`) y
   `planes.0004_comision_0_50_y_quitar_pro_manual` (comisión de 0 a 50 y la
   acción "Quitar el Pro manual"; si la 0003 ya estaba aplicada, lleva a 50
   las comisiones mayores antes de agregar el constraint).
3. `ADMIN_EMAIL` en el `.env` (**antes se llamaba `PANEL_ADMIN_EMAIL`**:
   renombrala) y reiniciar la app.
4. Crear la cuenta si no existe y correr
   `python manage.py habilitar_admin_panel`.

## Qué no incluye

- **Matrícula profesional para auditoría**: verificar o mostrar la
  matrícula de cada profesional queda para más adelante.
- Acciones sobre Mercado Pago (cancelar, pausar o cambiar suscripciones).
