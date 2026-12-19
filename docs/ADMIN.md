# Panel del administrador

## Qué es

Pantalla interna (`/panel-admin/`) para el **único administrador** del
sitio: ver las cuentas de profesionales con su plan y su actividad, darles
beneficios (prueba extendida, Pro sin cargo), fijarles una comisión
personalizada y manejar el límite de altas de pacientes nuevos (global y
por profesional). No muestra datos de pacientes.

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
| Fijar un límite de altas propio | 1–500 pacientes nuevos | Reemplaza el máximo global para este profesional (la ventana de horas sigue siendo la global). |
| Quitar el límite de altas propio | Solo si tiene uno | Vuelve al máximo global. |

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

## Límite de altas de pacientes

Cuántos pacientes nuevos puede crear cada profesional, **con cualquier
plan**: frena que una cuenta cree muchas cuentas y mande muchos mails de
invitación. Cuenta en **todos** los caminos que crean una cuenta de
paciente desde el profesional: "Agregar paciente" (pestaña Pacientes), un
turno con paciente nuevo y una serie con paciente nuevo (con un paciente
que ya existe no cuenta; la reserva pública del paciente es otro flujo y
no cuenta). Es aparte del
máximo de pacientes del plan Gratis (los dos se chequean).

- **Global**: `/panel-admin/configuracion/` (botón "Límite de altas de
  pacientes" de la lista). Máximo (1–500) y horas de la ventana (1–720);
  por defecto **20 cada 24 horas**. Se guarda en `ConfiguracionAltas` (una
  sola fila; mientras no exista valen los valores por defecto). Pide
  confirmación, queda en `AccionAdmin` **sin profesional** ("Cambiar el
  límite global de altas", con el valor anterior) y la página muestra ese
  historial. Si los valores no cambian, no se registra nada.
- **Propio**: desde la ficha ("Fijar un límite de altas propio" / "Quitar
  el límite de altas propio"), en `AjustePlan.max_altas_pacientes` (vacío =
  el global). La ficha muestra el límite vigente, si es propio o el global y
  cuántas altas hizo en la ventana actual (solo la cantidad).
- **Cómo cuenta**: ventana móvil; cada alta queda en `turnos.AltaPaciente`
  (profesional y fecha, sin el paciente) y **cuenta aunque después se quite
  al paciente**. Corregir el mail de un paciente (manda la invitación a otra
  dirección) también cuenta; reenviar la invitación no. Los registros de más
  de 720 horas se borran solos. Si el turno o la serie fallan después de
  crear la cuenta (por ejemplo, el horario se ocupó), se revierte todo y el
  alta no cuenta.
- **Al llegar al máximo** el alta se rechaza sin crear nada ni mandar mail:
  "Llegaste al máximo de 20 pacientes nuevos en 24 horas. Vas a poder
  agregar más en 5 horas." (horas redondeadas hacia arriba; con menos de una
  hora, "en menos de una hora"). Si se bajó el máximo, espera a que salgan
  de la ventana las altas necesarias. El panel del profesional muestra el
  aviso dentro de "Agregar paciente" antes de completar el formulario; en
  el alta de turno o de serie aparece como error del formulario.
- **Con el límite agotado no se revela si un mail tiene cuenta**: el límite
  se chequea antes de buscar el mail (en los formularios de "Agregar
  paciente" y de turno, y al corregir el mail), así que el mensaje es el
  del límite y no "ese mail ya tiene una cuenta".
- El chequeo corre bajo el lock del profesional (el mismo del cupo del
  plan), así dos altas simultáneas no pasan el máximo.
- Los cambios valen desde ahora: las altas ya hechas siguen contando.

**Reenvíos de la invitación** ("Reenviar invitación", pestaña Pacientes):
aparte de la espera de 10 minutos por paciente, cada profesional puede
reenviar **como mucho 30 en una hora móvil** (a cualquier paciente;
constantes `MAX_REENVIOS_INVITACION` y `VENTANA_REENVIOS_INVITACION` en
`turnos/services.py`, no se configuran desde el panel). Cada reenvío queda
en `turnos.ReenvioInvitacion` (profesional y fecha, sin el paciente) y no
cuenta para el límite de altas; los de más de una hora se borran solos. Al
superarlo: "Llegaste al máximo de 30 reenvíos de invitación por hora. Vas
a poder reenviar otra en N minutos." y no se manda nada.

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
18/01/2027", "Comisión 1,50%" o "Máximo propio 5 (era el global)"). Los
cambios del límite global de altas quedan sin profesional y se ven en
`/panel-admin/configuracion/`. Se ve en la ficha ("Historial de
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

Límite de altas (`turnos.0027_altas_pacientes_e_invitacion` y
`planes.0005_limite_altas_pacientes`): backup antes de migrar
(`pg_dump -Fc -f psiquito-antes-limite-altas.dump <base>`) y
`python manage.py migrate`. Crean `AltaPaciente`, `ReenvioInvitacion` y
`ConfiguracionAltas`, agregan `FichaPaciente.invitacion_enviada_en` y
`AjustePlan.max_altas_pacientes`, y hacen opcional `AccionAdmin.psicologo`.
Revertir `planes.0005` borra las `AccionAdmin` sin profesional (el
historial de cambios del límite global) antes de volver a hacer
obligatorio `AccionAdmin.psicologo`.
No hace falta ninguna variable nueva: los valores por defecto (20 cada 24
horas) valen hasta que se cambien desde el panel.

## Qué no incluye

- **Matrícula profesional para auditoría**: verificar o mostrar la
  matrícula de cada profesional queda para más adelante.
- Acciones sobre Mercado Pago (cancelar, pausar o cambiar suscripciones).
