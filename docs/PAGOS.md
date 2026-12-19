# Cobros con Mercado Pago

Cómo funcionan los cobros online de las reservas, cómo se configuran, cómo
probarlos en sandbox y cómo operarlos en producción. Todo lo que dice este
documento sale del código de la app `pagos/` y de `turnos/services.py`; si
cambiás el código, actualizalo.

Historial de la funcionalidad (rama `feature/mercadopago`):

```
2d0bf9e Pagos: configuración de Mercado Pago y modelos de cobro
41fa381 Pagos: reserva con pago, retención del horario y vencimiento
86603f3 Pagos: preferencia de Checkout Pro, pantalla de pago y retorno
5203204 Pagos: webhook de Mercado Pago y reconciliación
4fac201 Pagos: panel del profesional, devolución manual y configuración de cobro
9ab78b2 Pagos: un turno pagado queda confirmado
dd50519 Pagos marketplace (M1): cuenta de MP por profesional, cifrado y comisión
5f92341 Pagos marketplace (M2): vincular, renovar y desvincular la cuenta de MP
51c391f Base de datos: PostgreSQL obligatorio
233cc76 Pagos marketplace (M3): cada cobro usa la cuenta del profesional
bf406b9 Pagos marketplace (M4): guía de cobros y arreglos de la revisión de M3
8380ae7 Pagos marketplace (M5): cierre (bloqueos de desvincular, recifrar tokens, NOWAIT)
```

Contenido:

1. [Cómo funciona](#1-cómo-funciona)
2. [Configuración](#2-configuración)
3. [Probar en sandbox](#3-probar-en-sandbox)
4. [Operación](#4-operación)
5. [Seguridad y privacidad](#5-seguridad-y-privacidad)
6. [Riesgos conocidos](#6-riesgos-conocidos)
7. [Pasaje a producción](#7-pasaje-a-producción)
8. [Problemas frecuentes](#8-problemas-frecuentes)

---

## 1. Cómo funciona

### Modelo: marketplace

- **Cada profesional cobra en su propia cuenta de Mercado Pago (MP)**.
  Psiquito es una *aplicación marketplace* de MP: cada profesional la
  autoriza desde **Cobro online** (OAuth) y desde ese momento las
  preferencias de sus reservas se crean con **su** token. Lo que pagan sus
  pacientes entra directo a su cuenta, y las devoluciones salen de ahí.
  Psiquito nunca tiene la plata de los profesionales.
- **Checkout Pro con Preferences**: por cada reserva que hay que cobrar se
  crea una *preferencia* y se manda al paciente al `init_point` (el checkout
  de MP). Psiquito nunca ve datos de tarjeta.
- **Comisión de Psiquito**: depende del **plan del profesional** en el
  momento de crear el pago (app `planes`): plan Gratis
  `PLAN_GRATIS_COMISION_PORCENTAJE` (3% por defecto) y plan Pro
  `PLAN_PRO_COMISION_PORCENTAJE` (0% por defecto); cada una de 0 a 50 (hasta
  2 decimales). Si el administrador le fijó una **comisión personalizada**
  (también de 0 a 50) desde el panel, se usa esa en lugar de la del plan
  (ver [ADMIN.md](ADMIN.md)). Se calcula sobre el monto del pago (redondeo a centavos) y
  se manda como `marketplace_fee` **solo si es mayor que 0**. MP primero
  descuenta su propia comisión al profesional y después transfiere la de
  Psiquito a la cuenta dueña de la aplicación. Queda **guardada en cada
  pago** (`Pago.comision`) al crearlo: cambiar las variables o el plan
  después no afecta a las reservas ya creadas. Los pagos adicionales
  (`crear_pago_adicional`) nunca llevan comisión.
- **Solo las reservas online de pacientes** (desde la agenda pública) se
  cobran. Los turnos que carga el profesional nunca piden pago.
- Qué se cobra lo decide cada profesional en **Cobro online**
  (`/pagos/configuracion/`): sin pago, seña fija, seña en porcentaje o pago
  total (ver [2.5](#25-cobro-por-profesional)). Para elegir algo distinto de
  "Sin pago" tiene que tener la cuenta de MP vinculada y utilizable.
- **Sin cuenta utilizable no hay cobro**: si los cobros están deshabilitados
  en el sitio (`MP_HABILITADO` apagado) o el profesional no tiene una cuenta
  vinculada utilizable (nunca la vinculó, la desvinculó, o hay que volver a
  vincularla), sus reservas siguen **sin pago** (queda un warning en el log
  `pagos` con el id del profesional: "... la reserva sigue sin pago.").

### Flujo

```
Paciente en la agenda pública
   │ elige horario y deja sus datos
   ▼
Turno "por_verificar" (retiene el horario 30 min) ──► mail con link de verificación
   │ el paciente abre el link y confirma (POST)
   ▼
¿El profesional cobra y tiene cuenta de MP utilizable? ── no ──► Turno "pendiente" (sin pago)
   │ sí
   ▼
Turno "pendiente_pago" + Pago "pendiente" (con la comisión fijada)
   retenido_hasta = ahora + minutos de retención (15 a 60, default 20)
   (si la cuenta se creó recién: mail "Creá tu contraseña", sin datos del turno)
   │
   ▼
Pantalla de pago /pagos/pagar/<uuid>/[<token>/]
   muestra turno, monto, vencimiento y la política de cancelación;
   hay que tildar "Leí y acepto la política de cancelación"
   │ POST "Pagar $X con Mercado Pago"
   ▼
Se crea la preferencia CON EL TOKEN DEL PROFESIONAL
   (una sola vez por pago y cuenta; se reutiliza en los reintentos)
   │ redirect al init_point (solo si es https y de un dominio de MP)
   ▼
Checkout de Mercado Pago ──► el paciente paga (la plata va a la cuenta del profesional)
   │                                  │
   │ back_urls (solo informativas)    │ webhook POST /pagos/webhook/ (firmado)
   ▼                                  ▼
/pagos/retorno/exito|fallo|pendiente/   se valida la firma, se elige la cuenta del
  muestra un mensaje; no escribe nada   vendedor (pistas), se CONSULTA el pago a MP con
  ni consulta a MP                      su token y se aplica:
                                         aprobado ─► Pago "aprobado"
                                                     Turno "confirmado"
                                                     mails al profesional y al paciente
                                         rechazado ─► Pago "rechazado" (puede reintentar)
                                         ...
```

Si el paciente no paga a tiempo, al vencer `retenido_hasta` el horario
vuelve a contar como libre, y el comando `limpiar_retenciones` (o la
siguiente reserva a ese mismo profesional) cancela el turno y pasa el pago a
"vencido".

Detalles de la preferencia (`pagos/services.py`, `datos_preferencia`):

| Campo | Valor |
|---|---|
| Cuenta | Se crea con el access token de la cuenta vinculada del profesional del turno. La cuenta usada queda en `Pago.mp_collector_id`. |
| Ítem | Uno solo, título genérico "Seña de turno" o "Pago de turno". Nunca nombres ni nada clínico. |
| `external_reference` | El `uuid` del turno (nunca el id correlativo). |
| `back_urls` | `SITE_URL + /pagos/retorno/exito/`, `/fallo/`, `/pendiente/`. |
| `auto_return` | `"approved"`, **solo si `SITE_URL` es https** (MP rechaza `auto_return` con back_urls http). |
| `notification_url` | `SITE_URL + /pagos/webhook/?source_news=webhooks&vendedor=<user id de MP del profesional>`, **solo si `SITE_URL` es https**. Con http se loguea un warning y la preferencia va sin `notification_url` ni `auto_return`. El `vendedor` es solo una pista para el webhook (ver [5](#5-seguridad-y-privacidad)). |
| `marketplace_fee` | La comisión guardada en el pago, solo si es mayor que 0. |
| Vencimiento | `expires: true`, desde la creación del pago (menos 1 minuto de margen) hasta `retenido_hasta`: el link de MP vence junto con la retención. |
| `binary_mode` | `true`: MP aprueba o rechaza al instante, sin dejar el pago pendiente de revisión. |
| Medios excluidos | `ticket` (Rapipago, Pago Fácil) y `atm` (cajeros): se acreditan días después. |
| Cuotas | Máximo 1 (sin financiación). |
| `statement_descriptor` | `MP_STATEMENT_DESCRIPTOR`. |
| Payer / metadata | Sin payer. Metadata solo con `pago_id` (id interno). |
| Idempotencia | Clave `pref-<id del pago>-<user id de MP del profesional>` (hasta 64 caracteres); el cuerpo es determinístico para el mismo pago y la misma cuenta. Otra cuenta nunca reutiliza la clave. |

Antes de guardar la preferencia se vuelve a leer, con lock, la cuenta del
profesional: si mientras se creaba la desvinculó o la cambió por otra, la
preferencia no se guarda y el paciente ve "El profesional no puede recibir
pagos online en este momento...". Una preferencia creada con otra cuenta
nunca se reutiliza. Ese lock de la cuenta es **sin espera** (`NOWAIT`): si
justo se está renovando su token (la renovación tiene tomada la fila
mientras habla con MP), no se guarda nada y el paciente ve "Estamos
terminando de preparar el pago. Probá de nuevo en unos segundos."; al
reintentar, la preferencia ya creada se reutiliza (misma clave de
idempotencia).

### Tope de pacientes del plan Gratis

Con el plan Gratis el profesional puede tener hasta
`PLAN_GRATIS_MAX_PACIENTES` (15) pacientes. Lo que cuenta
(`planes.services.pacientes_que_cuentan`) es:

- su **cartera** (`Psicologo.pacientes`), más
- cada paciente **fuera de la cartera** con una **reserva online pagada
  pendiente** con ese profesional: turno `pendiente_pago` con la retención
  vigente, o vencida pero con un pago "en proceso" o "aprobado" (la misma
  regla que retiene el horario).

Esas reservas cuentan porque el paciente entra a la cartera cuando se
aprueba el pago, y eso **nunca se bloquea** (`confirmar_turno_pagado`: la
plata ya entró). Si no se contaran, varias reservas pagadas simultáneas
podrían pasar el tope. El paciente que está reservando no se cuenta a sí
mismo (una segunda reserva suya no ocupa otro lugar), y quien ya está en la
cartera nunca cuenta como nuevo. El chequeo se hace bajo el lock del
profesional en todos los caminos que agregan pacientes: turno manual y
serie, reserva con sesión iniciada (`guardar_turno_con_paciente`), reserva
pública (`reservar_turno_publico`) y su confirmación por mail
(`estado_verificacion` / `confirmar_retencion`). Al vencer una reserva
pagada sin pago en curso, su lugar se libera.

### Plan Pro: suscripción con Mercado Pago

App `planes` (`planes/mp.py`, `planes/services.py`, `planes/cotizacion.py`).

- **Se cobra en la cuenta de MP de Psiquito**, no en la del profesional:
  todas las llamadas usan `MP_PSIQUITO_ACCESS_TOKEN` o, si falta, un token
  de `client_credentials` de la aplicación. Solo disponible con
  `MP_HABILITADO`.
- **Precio**: `PLAN_PRO_PRECIO_USD` x la cotización de venta vigente
  (`CotizacionDolar`, una por día), **redondeado hacia arriba a pesos
  enteros** (`ROUND_CEILING`: nunca se cobra menos que el precio en
  dólares y el monto no tiene centavos; p. ej. 10 x 1234,56 = 12345,60 ->
  $ 12346). Sin una cotización de los últimos `PLAN_COTIZACION_MAX_DIAS`
  días (3) no se puede suscribir ni se ajustan montos.
- **Alta** (`iniciar_suscripcion`, desde la pantalla **Plan**): se crea la
  `Suscripcion` "pendiente" y el preapproval **sin plan** (`POST /preapproval`,
  `status: pending`, `reason` "Psíquito Pro", `external_reference`
  `suscripcion-<id>`, `payer_email` del profesional, `back_url` a la
  pantalla de planes, `auto_recurring` mensual en ARS y
  `free_trial` de 1 mes **solo si nunca tuvo una suscripción autorizada**).
  El profesional autoriza en el `init_point`. **No se tiene ningún lock
  mientras se habla con MP**: la fila local se crea en una transacción
  corta y la restricción única `suscripcion_vigente_unica` (una vigente
  por profesional) hace de mutex (un segundo pedido simultáneo recibe "Ya
  hay una suscripción en curso. Probá de nuevo en unos segundos."); el
  `POST` va fuera de toda transacción y otra transacción corta guarda el
  id y el `init_point`. Si MP falla, la fila local se borra.
  Antes de reutilizar o reemplazar una pendiente o pausada, **se relee de
  MP** (`GET /preapproval`): si ya está `authorized`, queda Pro acá ("Ya
  tenés el plan Pro", sin cancelarla ni darle otra prueba gratis). Un nuevo
  clic reutiliza la pendiente si tiene menos de 24 h, el mismo monto y MP
  la conoce; si no, la cancela (en MP y acá) y crea otra.
- **Estado** (webhook `subscription_preapproval` y la red de seguridad de
  `ajustar_suscripciones`): siempre se relee `GET /preapproval/{id}`;
  `authorized` = Pro (también durante la prueba gratis), `paused` /
  `cancelled` = vuelve a Gratis **sin quitar pacientes**. Una notificación
  con `last_modified` anterior a la última aplicada se ignora. Mails al
  profesional: Pro activado, Pro terminado.
- **Cobros mensuales** (webhook `subscription_authorized_payment`):
  `GET /authorized_payments/{id}`; se guarda el resultado del último cobro
  (estado y `status_detail`, nunca datos de la tarjeta). Un cobro
  programado sin pago todavía (`scheduled`) no pisa el resultado del
  anterior. Un rechazo manda un mail ("MP lo reintenta; revisá tu medio de
  pago") **una vez por cobro** (MP reintenta el mismo `authorized_payment`
  varias veces: se guarda el último id avisado) y solo si la suscripción
  sigue autorizada; **no** pasa a Gratis: eso lo decide el estado del
  preapproval cuando MP lo pausa o cancela. Una devolución o contracargo
  (`refunded` / `charged_back`) queda "Devuelto o contracargo", sin mail de
  rechazo.
- **Monto mensual**: `ajustar_suscripciones` primero relee cada
  suscripción de MP y después actualiza el monto antes de cada cobro
  (`PUT /preapproval/{id}` con `auto_recurring.transaction_amount`).
- **Pantalla Plan** (`/planes/`, link "Plan" en la navegación del panel):
  plan actual, pacientes (N de 15 o ilimitados), comisión vigente, estado
  de la suscripción (activa, en prueba gratis hasta..., pendiente de
  confirmar en MP, pausada, cancelada), próximo cobro con fecha y monto y
  el resultado del último cobro. Compara Gratis y Pro con el precio en
  pesos del día y la fecha de la cotización. "Pasarme a Pro" (o "Continuar
  en Mercado Pago" si hay una pendiente) lleva al `init_point`; "Cancelar
  Pro" pide confirmación. Es también la `back_url` de MP: al volver, si la
  suscripción sigue pendiente, se relee de MP (sin bloquear la pantalla si
  falla) y se muestra "Estamos esperando la confirmación de Mercado Pago".
  Sin `MP_HABILITADO` (o sin cotización reciente) se muestran los planes
  con el botón deshabilitado y la explicación. Avisos en el panel: en
  **Pacientes**, con el plan Gratis desde 13 de 15 ("Tenés 15 de 15
  pacientes del plan Gratis..."); en el **Inicio**, si el último cobro de
  Pro fue rechazado.
- **El 3% se cobra a todos desde el deploy**: todo profesional sin
  suscripción autorizada es Gratis, así que desde que se despliega esta
  versión **todos los cobros online nuevos** llevan la comisión del plan
  Gratis (`PLAN_GRATIS_COMISION_PORCENTAJE`), incluidos los de quienes
  antes pagaban `MP_COMISION_PORCENTAJE` (que ya no se usa). Los pagos ya
  creados conservan su `Pago.comision`. Avisales a los profesionales
  **antes** del deploy (y del tope de 15 pacientes: quienes ya tengan más
  los conservan, pero no pueden sumar nuevos).
- **Webhook**: mismas reglas de firma; data.id inválido -> 400; procesado,
  viejo o desconocido -> 200; error transitorio de MP -> 503; otro error de
  MP (p. ej. token de Psiquito rechazado) -> 500, para que MP reintente.


| Estado | Significado |
|---|---|
| `por_verificar` | Retención de la reserva pública esperando la verificación por mail (30 min). No es un turno todavía. |
| `pendiente_pago` | Email verificado, esperando el pago. Ocupa el horario hasta `retenido_hasta`, o más allá si hay un pago "en proceso" o "aprobado" (decide MP). No es un turno real: no aparece en las listas del profesional. |
| `confirmado` | El pago se aprobó (`confirmar_turno_pagado`). Como ya pagó, no recibe el pedido de reconfirmación del día anterior (ese pedido solo va a los "pendiente"). El paciente se suma a la lista del profesional. |
| `cancelado` + `retencion_liberada` | La reserva venció sin pago o la canceló el paciente antes de pagar. Libera el horario; no se borra porque tiene pagos (auditoría), pero queda fuera de las listas, el resumen y "Mis turnos". |

Un pago aprobado con la retención **ya vencida** igual confirma el turno si
el horario sigue libre (no hay otro turno, retención vigente ni bloqueo, y no
está en el pasado) y el turno no fue liberado todavía. Si no, el pago queda
"a devolver".

### Estados del pago (`Pago.estado`)

| Estado | Etiqueta | Significado |
|---|---|---|
| `pendiente` | Pendiente | Creado al verificar el email; todavía no hay pago en MP. |
| `en_proceso` | En proceso | MP lo está procesando (`in_process`, `pending`, `authorized`). Retiene el horario aunque venza la retención. |
| `aprobado` | Aprobado | MP lo aprobó y el turno quedó confirmado. |
| `rechazado` | Rechazado | MP lo rechazó. Se puede reintentar (misma preferencia) mientras dure la retención. |
| `cancelado` | Cancelado | MP canceló el intento con la retención vigente, o el paciente canceló la reserva antes de pagar. |
| `vencido` | Vencido | La retención venció sin pago acreditado. |
| `a_devolver` | A devolver | Hay plata cobrada que no corresponde: hay que devolverla a mano desde el panel. |
| `devuelto_parcial` | Devuelto en parte | Se devolvió una parte (desde el panel o desde MP, o un contracargo parcial). |
| `devuelto` | Devuelto | Se devolvió todo (por MP, por fuera de MP, o contracargo total). Terminal. |

Transiciones permitidas (`TRANSICIONES_PAGO` en `pagos/services.py`):

```
pendiente  ─► en_proceso | aprobado | rechazado | cancelado | vencido
en_proceso ─► aprobado | rechazado | cancelado | vencido
rechazado  ─► aprobado | en_proceso                     (reintento)
cancelado  ─► aprobado | a_devolver | en_proceso | rechazado
vencido    ─► aprobado | a_devolver                     (pago tardío)
aprobado   ─► devuelto | devuelto_parcial | a_devolver
a_devolver ─► devuelto | devuelto_parcial
devuelto_parcial ─► devuelto_parcial | devuelto
devuelto   ─► (nada)
```

Cada cambio deja un `EventoPago` (estado anterior y nuevo, origen, actor si
fue a mano, detalle corto): es el "Historial del pago" del panel.

### "A devolver" y pagos adicionales

Un pago queda **a devolver** cuando MP cobró pero el turno no se puede dar:

- **Pago tardío**: MP aprobó el pago, pero el turno ya fue liberado
  (cancelado por vencimiento) o la retención venció y el horario lo tomó
  otro. Si el pago local estaba "vencido" o "cancelado" pasa directo a "a
  devolver"; si estaba "pendiente", "en proceso" o "rechazado", el historial
  muestra dos eventos: "aprobado" (lo que pasó en MP) y después "a
  devolver".
- **Doble pago**: el turno ya tenía un pago aprobado y llega otro pago
  aprobado de MP para la misma reserva (p. ej. pagó la misma preferencia en
  dos pestañas). Ese segundo cobro se registra como un **pago adicional**
  (`Pago.es_adicional = True`) del mismo turno y queda "a devolver".
- **Monto o moneda distintos**: un pago de MP con dinero por otro monto u
  otra moneda que el esperado. El pago principal **no se toca** (sigue
  "pendiente" y el paciente puede pagar bien dentro de la retención); el
  cobro raro se registra como pago adicional creado directamente "a
  devolver" con el monto y la moneda de MP. Nunca se aprueba un pago por
  otro monto. Si ese cobro es de **otra cuenta de MP** que la que creó la
  preferencia del pago principal, no se registra: se ignora con un error en
  el log (solo ids).

Las devoluciones **nunca son automáticas**: el profesional las hace desde el
panel ([4.2](#42-panel-de-pagos-del-profesional)). Devolver tampoco cancela
el turno: son acciones separadas.

### Mails

| Momento | A quién | Qué |
|---|---|---|
| Reserva pública | Email ingresado | Link de verificación (como siempre). |
| Verificación con pago, cuenta recién creada | Paciente | Solo "Creá tu contraseña de Psiquito" (todavía no hay turno). |
| Verificación con pago, paciente existente | — | Ninguno: ve la pantalla con el botón "Pagar $X con Mercado Pago". |
| Pago aprobado y turno confirmado | Profesional | "Turno pagado y confirmado: ..." con el monto. |
| Pago aprobado y turno confirmado | Paciente | "Tu turno con ... quedó confirmado" (con el link para crear contraseña si la cuenta todavía no tiene). |
| La cuenta de MP pasa a "requiere volver a vincular" | Profesional | "Tu cuenta de Mercado Pago necesita volver a vincularse", con el link a Cobro online. **Una sola vez** por cada vez que se marca (no se repite aunque la cuenta siga marcada). |

No se mandan mails por rechazo, vencimiento ni "a devolver". Un error al
programar los mails se loguea y no rompe el webhook.

El paciente llega a la pantalla de pago desde la página que ve al verificar
(o al reservar logueado) y desde "Mis turnos" ("Pagar $X con Mercado Pago").
Quien no tiene sesión usa el link firmado `/pagos/pagar/<uuid>/<token>/`.

### Cobrar para confirmar (turnos del profesional)

Además de las reservas online, el profesional puede pedir el pago de un
turno que agenda él ("Nuevo turno" / "Editar turno", campo **Cobro**: "Sin
cobrar" / "Cobrar para confirmar ($X)"). Las reservas públicas no cambian:
siguen dependiendo solo de "Qué se cobra al reservar online".

Flujo:

1. El profesional agenda el turno con "Cobrar para confirmar"
   (`Turno.cobro_para_confirmar`). El turno queda **"Sin confirmar"
   (`pendiente`)**, como cualquier turno: ocupa su horario, **no** pasa a
   `pendiente_pago`, no tiene `retenido_hasta` y nunca se libera por falta
   de pago. No se crea ningún `Pago` todavía.
2. El paciente recibe un mail "Tenés un turno el dd/mm a las hh:mm con X.
   Pagá $X para confirmarlo" con el botón **"Pagar para confirmar"** y "No
   puedo ir". Si el paciente es nuevo, el pedido de pago va **dentro** del mail
   de bienvenida (con el link para crear la contraseña): un solo mail, no dos.
   Al editar un turno y activar el cobro, se manda el mail de pago (una vez,
   al activarlo); también si se mueve de día u horario un turno que cobra y
   no está pagado (el link viejo deja de servir).
3. El link es el de "Confirmo" de `turnos:responder_turno` (firmado, sin
   login). En estos turnos, en vez de confirmar, muestra profesional, día,
   hora, modalidad, el **monto** y "Al aprobarse el pago tu turno queda
   confirmado", la política de cancelación (hay que aceptarla) y el botón
   "Pagar $X con Mercado Pago"; abajo, "No puedo ir" (cancela). Los links
   de un turno que cobra (el de pagar y su "No puedo ir") firman la fecha del
   turno y sirven **hasta ese día** aunque pasen más de 60 días (los links de
   turnos sin cobro mantienen el tope de 60 días); dejan de servir al empezar
   el turno o si se reprograma, y si al turno le quitaron el cobro vuelven al
   tope de 60 días. En "Mis turnos" el paciente tiene el mismo botón.
4. Al tocar pagar (POST), `turnos.services.preparar_pago_para_confirmar`
   crea el `Pago` "pendiente" (o reutiliza el principal si está pendiente,
   rechazado o cancelado) con el **monto de la configuración vigente** (la
   seña o el total de "Qué se cobra al reservar online": no se elige por
   turno) y sigue el flujo de siempre: `iniciar_pago` (preferencia con el
   token del profesional, comisión, idempotencia y `notification_url` con
   `vendedor`). La preferencia vence cuando empieza el turno, y su clave de
   idempotencia incluye fecha y hora (si el turno se mueve, se descarta la
   preferencia guardada y se crea otra).
5. Webhook (y `reconciliar_pagos`, que funciona igual): pago **aprobado** ->
   `confirmar_turno_pagado` pasa el turno de `pendiente` a **`confirmado`**
   y se mandan "X pagó su turno: quedó confirmado" al profesional y "Tu
   turno quedó confirmado" al paciente. El paciente no se vuelve a agregar a
   la cartera (ya estaba al agendarlo; si el profesional lo sacó, se
   respeta). **Rechazado o cancelado en MP**: el turno sigue "Sin
   confirmar" y el paciente puede reintentar (un "cancelado" de MP antes de
   que empiece el turno deja el pago "cancelado", reintentable). **En
   proceso**: sigue sin confirmar, sin botón, hasta que MP lo resuelva.
   Si el turno se **canceló** antes de que llegara el pago aprobado, el pago
   queda **"a devolver"**, como en las reservas.

Decisiones:

- **Disponible** solo si `MP_HABILITADO`, el profesional tiene una cuenta de
  MP utilizable y la configuración da un monto para ese precio
  (`turnos.services.cobro_para_confirmar`). Si no, la opción se ve
  deshabilitada con el motivo (sin cuenta vinculada, cobro en "Sin pago",
  configuración incompleta: seña sin monto o sin porcentaje -> "Completá la
  configuración de cobro").
  Un precio inicial de $ 0 **no** la deshabilita: decide el precio que se
  envía (con $ 0 es un error de validación). Cuando el monto depende del
  precio (porcentaje, total, o una seña fija mayor que el precio) la
  etiqueta dice "según el precio del turno" y, con JS, se recalcula al
  cambiar el precio (y se anuncia a lectores de pantalla). Si el paciente ya
  abrió el link, el monto del pago creado queda fijo: la etiqueta muestra ese
  monto y no se recalcula. Un precio inválido o fuera de rango es un error
  del campo, nunca un 500. Se valida en el formulario y otra vez bajo el
  lock al guardar.
- Solo con estado **"Sin confirmar"**: elegir otro estado con cobro es un
  error de validación (un turno que ya cobraba sí se puede cancelar). Si el
  estado inicial o enviado es otro, "Cobrar" no es la opción por defecto y
  se ve "El cobro para confirmar solo aplica a turnos Sin confirmar"; con JS,
  cambiar el estado pasa el campo a "Sin cobrar".
- Con un pago **aprobado o en proceso**, el cobro ya no se puede cambiar: en
  "Editar turno" se ve "Pagado" (o "Pago en proceso") como texto.
- **Link de pago vivo**: si el paciente ya abrió el link (hay un `Pago`
  pendiente, rechazado o cancelado con preferencia de MP) y el turno no
  empezó, el cobro no se puede quitar dejando el turno "Sin confirmar" en el
  mismo día y horario (si pagara, quedaría pagado y sin confirmar). Sí se
  puede confirmar, cancelar o mover el turno a la vez (al moverlo se
  descarta el link guardado). Un pago que llegue después sobre un turno ya
  confirmado queda aprobado y el profesional recibe **un** mail "Entró un
  pago de $X por Mercado Pago para el turno del dd/mm de Paciente, que ya
  estaba confirmado" (solo para el pago principal, no los adicionales; un
  reintento del webhook no lo repite); si el turno está cancelado queda "a
  devolver". Defensa: si igual llega un pago aprobado (no
  adicional) de un turno "Sin confirmar" sin cobro (p. ej. un link
  descartado al moverlo, que en MP sigue vivo hasta el horario viejo), el
  turno se confirma, vuelve a "cobrar para confirmar" y se mandan los mails
  de "pagó su turno" (warning en el log `pagos`).
- **Series**: no aplica en esta versión. El campo se oculta al elegir
  "Repetir" (sin JS, se ignora) y las sesiones de una serie nunca cobran.
- **Sin retención**: un turno impago no se cancela solo; `limpiar_retenciones`
  no lo toca (solo mira `por_verificar` y `pendiente_pago`). El
  recordatorio del día anterior le cambia "Confirmo" por "Pagar para
  confirmar" (mismo link); "No puedo ir" se mantiene. Con el pago **en
  proceso** dice "Tu pago se está procesando..." (sin "Confirmo" ni
  "Pagar").
- Si el profesional después no puede cobrar (desvinculó la cuenta, pasó a
  "Sin pago"), el link muestra "El profesional no puede recibir pagos
  online en este momento" y el turno sigue sin confirmar; el profesional lo
  confirma a mano si quiere.
- **Cancelación por el profesional de un turno pagado**: igual que con las
  reservas pagadas, cancelar el turno **no devuelve** el pago: el pago
  queda "aprobado" y la devolución es manual desde el panel de pagos.
- Etiquetas en la lista y el calendario del profesional: "$ Pago pendiente"
  / "$✓ Pagado" (ícono + texto).
- Valor inicial del campo: "Turnos que creás vos" en **Cobro online**
  (`ConfiguracionCobro.cobrar_turnos_del_profesional`).

### Botón "Pagar con Mercado Pago"

`pagos/templates/pagos/_boton_mercadopago.html` (en la pantalla de pago, el
aviso de reserva pendiente de pago, "Mis turnos" y el link de "cobrar para
confirmar"): azul de Mercado Pago (`--mp-azul` #3483FA, hover/active
`--mp-azul-hover` #2968C8), texto blanco en negrita de 20px ("Pagar $X con
Mercado Pago", con el día y la hora como texto oculto), alto mínimo 56px,
ancho completo en celular, foco de 3px con `--mp-foco` y borde visible en
alto contraste (`forced-colors`). Debajo: "Vas a ir al sitio seguro de
Mercado Pago para pagar."

**Logo**: el botón usa `pagos/static/pagos/img/mercadopago.svg`, que **no
está en el repositorio**: hay que poner el logo **oficial**, bajado de los
recursos de marca de Mercado Pago (Mercado Pago Developers, "Recursos de
marca" / brand assets), con ese nombre. Es decorativo (`alt=""`). Mientras
no esté, la imagen se oculta sola y el botón se ve bien igual.

---

## 2. Configuración

### 2.1 Base de datos (PostgreSQL)

**PostgreSQL es obligatorio**: sin `DB_NAME` y `DB_USER` el sitio no arranca
("Faltan DB_NAME y/o DB_USER: la base de datos es PostgreSQL"). No hay
vuelta a SQLite. El motivo son los locks: los pagos, las reservas y la
renovación de tokens dependen de `select_for_update`, que en SQLite no
bloquea nada (por ejemplo, dos renovaciones simultáneas del token de un
profesional lo dejarían con un refresh token inválido y tendría que volver a
vincular la cuenta).

Variables (en `.env`):

| Variable | Default | Notas |
|---|---|---|
| `DB_NAME` | — | Obligatoria. |
| `DB_USER` | — | Obligatoria. Necesita `CREATEDB` para que `manage.py test` cree la base de tests (`test_<DB_NAME>`). |
| `DB_PASSWORD` | vacía | |
| `DB_HOST` | `127.0.0.1` | |
| `DB_PORT` | `5432` | |
| `DB_CONN_MAX_AGE` | `60` | Segundos que se reutiliza una conexión; `0` = una por request. Entero, 0 o más. |

Crear el rol y la base (con `psql` como superusuario `postgres`):

```sql
CREATE ROLE psiquito LOGIN CREATEDB PASSWORD '<contraseña>';
CREATE DATABASE psiquito OWNER psiquito;
```

Después `venv\Scripts\python.exe manage.py migrate`.

**Backup antes de migrar** (siempre, y sobre todo en producción):

```powershell
pg_dump -h 127.0.0.1 -U psiquito -F c -f psiquito-AAAAMMDD.dump psiquito
# restaurar: pg_restore -h 127.0.0.1 -U psiquito -d psiquito --clean psiquito-AAAAMMDD.dump
```

El backup tiene los tokens de MP **cifrados** (ver
[2.3](#23-variables-de-entorno), `MP_TOKENS_CLAVE`): sin la clave no sirven,
pero igual guardalo como un dato sensible.

### 2.2 Aplicación de Psiquito en Mercado Pago

La configura **una vez** el dueño de Psiquito, con la cuenta de MP que va a
recibir la comisión.

> Los nombres de menús del panel de MP **pueden cambiar**: verificalos en
> <https://www.mercadopago.com.ar/developers> antes de configurar.

1. <https://www.mercadopago.com.ar/developers> → **Tus integraciones** →
   **Crear aplicación** (pagos online / Checkout Pro, modelo
   **marketplace**).
2. En **Credenciales** copiá el **Client ID** (`MP_CLIENT_ID`) y el
   **Client Secret** (`MP_CLIENT_SECRET`). El access token de la aplicación
   **no se usa**: cada cobro usa el token del profesional.
3. **Redirect URI** (en la configuración de OAuth / "URLs de redireccionamiento"
   de la aplicación): registrá **exactamente**
   `SITE_URL + /pagos/mercadopago/callback/`, por ejemplo
   `https://psiquito.com.ar/pagos/mercadopago/callback/`. Tiene que coincidir
   carácter por carácter (esquema, host, barra final) con la que arma el
   código, que siempre sale de `SITE_URL` (nunca del host de la request).
   **Con el túnel del sandbox la URL cambia en cada sesión**: actualizala en
   MP cada vez que cambie `SITE_URL`, si no la vinculación falla en MP.
4. Habilitá el permiso **offline_access** (o "refresh token" / acceso sin
   conexión): sin él MP no devuelve refresh token, la vinculación se rechaza
   ("Mercado Pago no otorgó el permiso para mantener la cuenta vinculada...")
   y el token no se podría renovar.
5. **Webhooks** de la aplicación → **Configurar notificaciones**:
   - URL: `SITE_URL + /pagos/webhook/` (p. ej. `https://psiquito.com.ar/pagos/webhook/`).
   - Eventos: **Pagos** (`payment`) y **Vinculación de aplicaciones**
     (`mp-connect`, avisa cuando un profesional revoca el permiso). Los
     demás tipos se responden 200 y se ignoran.
   - Guardá y copiá la **clave secreta** que genera MP a `MP_WEBHOOK_SECRET`.
     Es una sola para toda la aplicación (sirve para las notificaciones de
     todos los profesionales). Modo de prueba y productivo tienen claves
     distintas.

### 2.3 Variables de entorno

Van en `.env` (ver `.env.example`). Todas se validan al arrancar
(`psiquito/settings.py` + `pagos/config.py`); un valor inválido corta el
arranque con `ImproperlyConfigured`, y ningún mensaje muestra un secreto ni
una clave: solo el nombre de la variable.

| Variable | Ejemplo | ¿Obligatoria? | Qué valida el arranque |
|---|---|---|---|
| `MP_ENTORNO` | `prueba` | No (default `prueba`) | `prueba` o `produccion`. Con `prueba` el canje del código pide credenciales de prueba (`test_token=true`) y solo se aceptan cuentas de prueba; con `produccion`, solo cuentas reales. El tipo de cuenta sale de `live_mode` y, cuando falta o es `true`, de `GET /users/me` (ver 3.1). |
| `MP_CLIENT_ID` | (Client ID de la aplicación) | Obligatoria con `produccion` | — |
| `MP_CLIENT_SECRET` | (Client Secret de la aplicación) | Obligatoria con `produccion` | — |
| `MP_WEBHOOK_SECRET` | (clave secreta de webhooks) | Obligatoria con `produccion` | — |
| `MP_TOKENS_CLAVE` | `nueva,vieja` | Obligatoria con `produccion` | Una o más claves Fernet separadas por coma; cada una tiene que ser válida (el error dice la posición, nunca el valor). |
| `PLAN_GRATIS_COMISION_PORCENTAJE` | `3` / `7.5` | No (default `3`; vacío = default) | Comisión del plan Gratis. Número entre 0 y 50, hasta 2 decimales. |
| `PLAN_PRO_COMISION_PORCENTAJE` | `0` | No (default `0`; vacío = default) | Comisión del plan Pro. Número entre 0 y 50, hasta 2 decimales. |
| `PLAN_GRATIS_MAX_PACIENTES` | `15` | No (default `15`) | Entero, 1 o más. Máximo de pacientes con el plan Gratis (cartera + reservas pagadas pendientes, ver [Tope de pacientes](#tope-de-pacientes-del-plan-gratis)). |
| `PLAN_PRO_PRECIO_USD` | `10` | No (default `10`) | Mayor que 0 y hasta 1000, hasta 2 decimales. Precio mensual del plan Pro en dólares. |
| `PLAN_PRO_DOLAR_CASA` | `oficial` | No (default `oficial`) | Solo letras (`oficial`, `blue`, ...). Cotización de dolarapi.com que se usa. |
| `PLAN_DOLAR_API_URL` | `https://dolarapi.com/v1/dolares/{casa}` | No (ese default) | https y con `{casa}` una vez. |
| `PLAN_COTIZACION_MAX_DIAS` | `3` | No (default `3`) | Entero, 1 o más. Antigüedad máxima de la última cotización guardada para cobrar el plan Pro: más vieja (la API viene fallando hace días), no se crean suscripciones ("No pudimos obtener la cotización del dólar...") ni se ajustan montos, y se loguea un error. |
| `MP_PSIQUITO_ACCESS_TOKEN` | (access token de la cuenta de Psiquito) | No | Sin espacios. Cobra las suscripciones Pro. Vacío: se pide uno con `client_credentials` (`MP_CLIENT_ID`/`MP_CLIENT_SECRET`) y se guarda en memoria hasta 10 minutos antes de vencer. |
| `MP_STATEMENT_DESCRIPTOR` | `PSIQUITO` | No (default `PSIQUITO`) | No vacío, hasta 22 caracteres. Es lo que ve el paciente en el resumen de la tarjeta. |
| `MP_WEBHOOK_TOLERANCIA_SEGUNDOS` | `300` | No (default `300`) | Entero, 1 o más. Antigüedad máxima (hacia atrás o adelante) del `ts` de la firma. |
| `PAGO_RETENCION_MINUTOS_DEFAULT` | `20` | No (default `20`) | Entero entre 15 y 60. Default de los minutos de retención para las configuraciones de cobro **nuevas** (las ya guardadas conservan su valor). |
| `SITE_URL` | `https://psiquito.com.ar` | Obligatoria con `DEBUG=false` (con `DEBUG=true` el default es `http://127.0.0.1:8000`) | Sin barra final. Tiene que empezar con `https://` si `DEBUG=false` o si `MP_ENTORNO=produccion`. Es la base de la redirect URI, las `back_urls`, la `notification_url` y los links de los mails. |
| `ALLOWED_HOSTS` | `127.0.0.1,localhost,.trycloudflare.com` | Sí en producción | Lista separada por comas. Tiene que incluir el host de `SITE_URL` (en sandbox, el del túnel). |
| `DEBUG` | `true` | No (default `false`) | `true`/`false`. |
| `CSRF_TRUSTED_ORIGINS` | `https://www.psiquito.com.ar` | No | Orígenes extra, separados por coma y **con esquema** (sin esquema o con `*` no arranca). El origen de `SITE_URL` ya se agrega solo si es https. |

Más las `DB_*` de [2.1](#21-base-de-datos-postgresql).

`MP_HABILITADO` no es una variable: se calcula como "están las cuatro"
(`MP_CLIENT_ID`, `MP_CLIENT_SECRET`, `MP_WEBHOOK_SECRET` y
`MP_TOKENS_CLAVE`). Con `MP_ENTORNO=prueba` y alguna a medias (cualquiera
de las cuatro, también `MP_WEBHOOK_SECRET` sola), el sitio arranca igual con
los cobros apagados y avisa con un warning que nombra las que faltan (nunca
los valores). Sin ninguna de las cuatro, arranca sin aviso. Con los cobros deshabilitados:

- las reservas de profesionales que cobran siguen **sin pago**;
- no se puede vincular una cuenta ("La vinculación con Mercado Pago todavía
  no está disponible en este sitio.");
- `/pagos/webhook/` responde 503;
- no se puede devolver por MP desde el panel;
- `reconciliar_pagos` y `renovar_tokens_mp` terminan con error;
- la pantalla de Cobro online y el panel de pagos lo avisan.

**`MP_TOKENS_CLAVE`** cifra (Fernet) el access token y el refresh token de
cada profesional en la base:

- Generala con
  `venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
- **Rotarla**: poné la nueva adelante, separada por coma
  (`MP_TOKENS_CLAVE=nueva,vieja`) y reiniciá. La primera (la primaria)
  cifra y todas descifran. Después:
  1. `python manage.py recifrar_tokens_mp --dry-run`: informa cuántas
     cuentas tienen algún token que todavía no está cifrado con la nueva
     (no cambia nada).
  2. `python manage.py recifrar_tokens_mp`: los vuelve a cifrar con la
     nueva, cada cuenta en su transacción y con el lock de su fila (el
     mismo que la renovación, así no pisa una renovación en curso).
  3. Volvé a correr `--dry-run` y **recién cuando informa 0** sacá la vieja
     (`MP_TOKENS_CLAVE=nueva`) y reiniciá.

  Las cuentas **ilegibles** (ninguna clave configurada descifra sus
  tokens) se informan por id, el comando sigue con las demás y termina con
  error: revisá que no falte una clave; si no, esos profesionales tienen que
  volver a vincular. Sin el comando, los tokens también se re-cifran solos
  al renovarse (cuando faltan menos de 30 días para el vencimiento) o al
  volver a vincular, pero las cuentas marcadas "Requiere volver a vincular"
  **no se renuevan**: no hay que esperar a eso para sacar la vieja, usá el
  comando.
- **Si se pierde, todos los profesionales tienen que volver a vincular su
  cuenta**: los tokens guardados quedan ilegibles ("No se pudo usar la
  cuenta de Mercado Pago vinculada. Avisale al soporte de Psiquito.").
  Guardala en un gestor de secretos, aparte del backup de la base.

`CSRF_TRUSTED_ORIGINS` incluye automáticamente el origen de `SITE_URL`
cuando es https: así funcionan los formularios navegando por el túnel del
sandbox o detrás de un proxy (ver [3.2](#32-túnel-https)).

Logging: el logger `pagos` escribe a consola (nivel INFO; en los tests solo
WARNING) y no propaga. Todos los handlers (los de `pagos`, el raíz y los de
`django`, incluidos los mails a admins) pasan por el filtro
`pagos.logging_filters.OcultarSecretosMP`, que reemplaza por `[oculto]`
`MP_WEBHOOK_SECRET`, `MP_CLIENT_SECRET`, las claves de `MP_TOKENS_CLAVE` y
cualquier cosa con forma de credencial de MP (`TEST-...` / `APP_USR-...` /
`TG-...` largos: los tokens de cada profesional). No hay archivo de log: si
lo querés, redirigí la salida (ver [4.1](#41-tareas-programadas)).

### 2.4 Cuenta de Mercado Pago de cada profesional

Desde **Cobro online** (`/pagos/configuracion/`), recuadro "Tu cuenta de
Mercado Pago":

**Vincular**

1. "Vincular Mercado Pago" lleva a MP (OAuth con PKCE S256 y un `state` de un
   solo uso, válido 10 minutos y atado al usuario logueado).
2. El profesional inicia sesión en MP con **su** cuenta y acepta los
   permisos.
3. MP vuelve a `/pagos/mercadopago/callback/`; Psiquito canjea el código,
   verifica que haya refresh token, que el tipo de cuenta (prueba o real)
   coincida con `MP_ENTORNO` (regla en 3.1) y que esa cuenta de MP no esté
   vinculada a **otro** profesional, y guarda los tokens cifrados. Mensaje:
   "Listo: vinculaste tu cuenta de Mercado Pago. Ya podés elegir qué cobrar
   al reservar."

Después ve el estado ("Vinculada" / "Requiere volver a vincular"), la cuenta
enmascarada (`•••1234`, los últimos 4 dígitos del user id de MP) y la fecha
de vinculación. Recién ahí puede elegir un modo de cobro distinto de "Sin
pago".

Mensajes de error de la vinculación (en la misma pantalla):

| Mensaje | Causa |
|---|---|
| "No pudimos validar la respuesta de Mercado Pago (el pedido venció o ya se usó)..." | Pasaron más de 10 minutos, se recargó el callback, se usó otra pestaña u otro usuario. |
| "Cancelaste la vinculación..." | El profesional canceló en MP. |
| "Mercado Pago no aceptó la vinculación..." | MP rechazó el canje (código inválido, redirect URI distinta de la registrada, credenciales de la aplicación equivocadas). |
| "Mercado Pago no otorgó el permiso para mantener la cuenta vinculada..." | La aplicación no tiene `offline_access` (no vino refresh token). |
| "Este sitio está en modo de prueba: vinculá una cuenta de prueba..." / "Esa es una cuenta de prueba de Mercado Pago: para cobrar tenés que vincular tu cuenta real." | El tipo de cuenta (por `live_mode` o, si hace falta, por `GET /users/me`) no coincide con `MP_ENTORNO`. |
| "No pudimos verificar el tipo de cuenta de Mercado Pago..." | Hacía falta consultar `GET /users/me` y MP respondió con error, o devolvió otro usuario que el del canje. |
| "Mercado Pago no respondió y la cuenta no se vinculó..." | MP no respondió (timeout, 429, 5xx) al canje o a `GET /users/me`. |
| "Esa cuenta de Mercado Pago ya está vinculada a otro profesional de Psiquito..." | Una cuenta de MP sirve para un solo profesional. |
| "Tu sesión se había cerrado antes de terminar la vinculación..." | Volvió de MP sin sesión iniciada. |

**Renovación y "volver a vincular"**

El access token dura 180 días. `renovar_tokens_mp` (diario, ver
[4.1](#41-tareas-programadas)) lo renueva cuando le quedan menos de 30; si
hace falta, también se renueva al usarlo. MP **rota** el refresh token en
cada renovación. La cuenta queda **"Requiere volver a vincular"** (y el
profesional recibe **un** mail) cuando:

- MP responde `invalid_grant` al renovar (refresh vencido, revocado o ya
  usado);
- llega un aviso de desvinculación (`mp-connect`) y MP **confirma** que el
  token ya no vale (`GET /users/me` con 401/403);
- MP rechaza el token (401/403) al consultar un pago del webhook y MP lo
  **confirma** de la misma forma.

Nunca se marca por lo que dice el cuerpo de una notificación. Mientras está
marcada, sus reservas siguen sin pago, el webhook responde 500 a sus
notificaciones (MP reintenta) y no se puede devolver por MP. El botón
"Volver a vincular" repite el flujo de vincular; con la misma cuenta de MP
siempre se puede. `reconciliar_pagos` rescata después los pagos que no se
pudieron aplicar.

**Desvincular**

"Desvincular mi cuenta de Mercado Pago" (con confirmación) borra la cuenta
y sus tokens cifrados y pasa el cobro a "Sin pago" (conserva montos y
política). Está **bloqueado** ("No podés desvincular la cuenta todavía: ...")
mientras pueda moverse plata por esa cuenta:

- reservas "pendiente de pago" con la retención vigente;
- pagos "pendiente" con preferencia creada, o "en proceso";
- pagos "A devolver" (devolverlos necesita la cuenta);
- pagos "Aprobado" o "Devuelto en parte" **cobrados por esa cuenta** (o
  anteriores al marketplace, sin cuenta registrada) cuyo turno todavía no
  pasó (fecha y hora del turno iguales o posteriores a ahora, aunque el
  turno esté cancelado): "tenés pagos aprobados de turnos que todavía no
  pasaron: si hubiera que devolverlos, solo se puede desde esta cuenta...".
  Se libera cuando esos turnos pasan o los pagos se devuelven del todo.
  Los cobrados por otra cuenta (una anterior) no bloquean.

Las mismas reglas bloquean **cambiar a otra cuenta de MP** al volver a
vincular ("No podés cambiar a otra cuenta de Mercado Pago todavía: ...").

MP no tiene una API para revocar el token desde la aplicación: el
profesional puede (y conviene que lo haga) **revocar el permiso de
Psiquito desde su cuenta de Mercado Pago** (Seguridad / aplicaciones
conectadas). Si lo revoca sin desvincular en Psiquito, llega el aviso
`mp-connect` y la cuenta queda "Requiere volver a vincular".

**Pagos viejos y cambio de cuenta**

Cada pago recuerda la cuenta que lo cobró (`mp_collector_id`). Si el
profesional desvincula o cambia de cuenta:

- las devoluciones por MP de esos pagos se hacen **solo con la cuenta que
  cobró**; si ya no está vinculada (o hay que volver a vincularla), el panel
  lo explica ("La cuenta de Mercado Pago que cobró este pago ya no está
  vinculada...") y queda **devolver por fuera de MP**: transferencia, o
  desde el sitio de MP con esa cuenta, y "Marcar como devuelto" si el pago
  está "A devolver";
- `reconciliar_pagos` saltea los pagos cobrados con otra cuenta (y los
  cuenta como error en el resumen);
- una notificación de esa cuenta vieja se ignora (ya no hay token para
  consultarla).

### 2.5 Cobro por profesional

Cada profesional lo configura en **Cobro online** (pestaña del panel,
`/pagos/configuracion/`), debajo de su cuenta de MP. Un profesional sin
configuración guardada no cobra ("Sin pago"). Sin cuenta vinculada
utilizable solo puede guardar "Sin pago".

| Campo | Notas |
|---|---|
| Qué se cobra al reservar online | Sin pago · Seña de monto fijo · Seña en porcentaje · Pago total. |
| Monto de la seña ($) | Solo para seña fija; mayor que cero. Si supera el precio del turno, se cobra el precio. |
| Porcentaje del precio del turno (%) | Solo para seña en porcentaje, de 1 a 100. Se redondea a centavos. |
| Minutos para pagar antes de liberar el horario | Entre 15 y 60. Default: `PAGO_RETENCION_MINUTOS_DEFAULT`. |
| Política de cancelación y devoluciones | La ve el paciente antes de pagar y tiene que aceptarla. Vacía: se muestra un texto genérico. |
| Turnos que creás vos | "Por defecto, sin cobrar" / "Por defecto, cobrar para confirmar": opción inicial de "Cobro" al agendar un turno a mano (ver [Cobrar para confirmar](#cobrar-para-confirmar-turnos-del-profesional)). No afecta a las reservas online. |

Moneda: solo pesos argentinos (`ARS`). El monto, la moneda y la comisión
quedan fijos en el `Pago` al verificar el email: cambiar la configuración
después no afecta a las reservas ya creadas. Si el resultado es 0 o menos
(p. ej. "Pago total" o porcentaje con un turno de precio 0), esa reserva no
se cobra.

El staff con el permiso `pagos.ver_pagos` ve todos los pagos en el admin de
Django, en solo lectura (las cuentas de MP también, sin tokens).

---

## 3. Probar en sandbox

> Los nombres de menús del panel de MP, los datos de las tarjetas de prueba y
> los nombres de titular para forzar resultados son de la documentación de
> Mercado Pago y **pueden cambiar**: verificalos en
> <https://www.mercadopago.com.ar/developers/es/docs/checkout-pro/integration-test>
> antes de probar.

### 3.1 Aplicación y usuarios de prueba

Hacen falta:

- **La aplicación de Psiquito** ([2.2](#22-aplicación-de-psiquito-en-mercado-pago)),
  creada con tu cuenta real (es la que recibe la comisión).
- **Vendedor de prueba**: hace de **profesional**; es la cuenta que se
  vincula a la aplicación desde Cobro online. Lo que paguen "sus pacientes"
  entra ahí.
- **Comprador de prueba**: con el que se paga en el checkout.

Por qué: en Checkout Pro no podés pagarte a vos mismo, y si una de las partes
es de prueba la otra también tiene que serlo (si no, MP corta el pago con un
error del estilo "una de las partes es de prueba"). El código abre siempre el
`init_point` (nunca `sandbox_init_point`): la doc actual de MP prueba el
flujo abriendo el `init_point` logueado como comprador de prueba.

Pasos:

1. En la aplicación, sección **Cuentas de prueba**: creá una cuenta
   **Vendedor** y una **Comprador** (país Argentina; al comprador cargale
   saldo ficticio). Anotá usuario y contraseña de cada una. Si MP pide un
   código de verificación al loguear un usuario de prueba, la doc de MP
   indica usar los últimos 6 dígitos del User ID de la cuenta de prueba
   (verificalo).
2. En `.env`:

   ```
   MP_ENTORNO=prueba
   MP_CLIENT_ID=...          # de la aplicación de Psiquito
   MP_CLIENT_SECRET=...
   MP_WEBHOOK_SECRET=...     # ver 3.5
   MP_TOKENS_CLAVE=...       # generada (ver 2.3)
   PLAN_GRATIS_COMISION_PORCENTAJE=3  # comisión (marketplace_fee) del plan Gratis
   ```

   Con `MP_ENTORNO=prueba` el canje del código manda `test_token=true`.
   Para decidir si la cuenta vinculada es de prueba o real:

   | `MP_ENTORNO` | `live_mode` del canje | Resultado |
   |---|---|---|
   | `prueba` | `false` | Se acepta (sin más llamadas). |
   | `prueba` | `true` o ausente | `GET /users/me`: se acepta solo si tiene la etiqueta `test_user`. |
   | `produccion` | `false` | Se rechaza ("Esa es una cuenta de prueba..."). |
   | `produccion` | `true` o ausente | `GET /users/me`: se rechaza si tiene la etiqueta `test_user`. |

   Con el esquema de prueba actual de MP (la aplicación pertenece a un
   usuario de prueba y usa sus credenciales "de producción"), el canje
   puede venir **sin** `live_mode`: por eso existe el respaldo. La etiqueta
   `test_user` de `/users/me` **no está documentada por MP**: se usa solo
   cuando `live_mode` falta o es `true`. Además el `id` de `/users/me` tiene
   que ser el `user_id` del canje, y si la consulta falla la vinculación se
   rechaza. Cuando se consultó el perfil, se guarda **siempre** el
   `live_mode` deducido de él (`false` para una cuenta de prueba, `true`
   para una real), no el valor crudo del canje (que pudo venir `true` en una
   cuenta de prueba). El refresh token se verifica **antes** de consultar
   `/users/me`. Cada rechazo por tipo de cuenta deja **un** warning en el log
   `pagos` con el id del profesional, `MP_ENTORNO`, `live_mode`, si tenía
   `test_user` (`sin consultar`, `error` o `id distinto` cuando el perfil es
   de otro usuario) y el tipo de token solo por prefijo (`TEST`, `APP_USR` u
   `otro`), nunca el token.

### 3.2 Túnel https

MP solo notifica a https, y la redirect URI y el webhook se registran con
la URL pública. Con el `runserver` en `127.0.0.1:8000`, en otra terminal de
Windows:

**cloudflared** (no pide cuenta; la URL cambia cada vez que lo levantás):

```powershell
winget install --id Cloudflare.cloudflared
cloudflared tunnel --url http://127.0.0.1:8000
# imprime algo como https://palabras-al-azar.trycloudflare.com
```

**ngrok** (pide cuenta gratuita y authtoken):

```powershell
winget install ngrok.ngrok
ngrok config add-authtoken <tu-authtoken>
ngrok http 8000
# muestra el "Forwarding" https://xxxx.ngrok-free.app
```

En `.env` (y reiniciá el `runserver`, que lee el `.env` al arrancar):

```
DEBUG=true
SITE_URL=https://palabras-al-azar.trycloudflare.com
ALLOWED_HOSTS=127.0.0.1,localhost,.trycloudflare.com
# con ngrok: ALLOWED_HOSTS=127.0.0.1,localhost,.ngrok-free.app
```

- `ALLOWED_HOSTS` tiene que incluir el host del túnel (si no, Django responde
  400 "DisallowedHost", también al webhook y al callback) **y**
  `127.0.0.1`/`localhost`: con la lista no vacía, Django deja de aceptar esos
  hosts por defecto.
- **Navegá por la URL del túnel** (la misma de `SITE_URL`): los links de los
  mails, el callback de la vinculación y la vuelta desde MP llevan a ese
  host, y la sesión es por host (si iniciás sesión en `127.0.0.1` y volvés de
  MP al túnel, el callback no te encuentra logueado). Los formularios
  funcionan porque el origen https de `SITE_URL` se agrega solo a
  `CSRF_TRUSTED_ORIGINS`.
- **Cada vez que cambia la URL del túnel** (cloudflared rápido cambia en cada
  arranque): actualizá `SITE_URL`, `ALLOWED_HOSTS` (si no usás el comodín),
  la **redirect URI** y la **URL de webhooks** en la aplicación de MP, y
  reiniciá el `runserver`.
- ngrok gratuito puede mostrar una página de aviso a los navegadores antes de
  la tuya; no afecta las notificaciones de MP.

### 3.3 Datos de prueba en Psiquito

1. Un profesional con agenda pública activa y precio de turno mayor que 0.
2. Como ese profesional, navegando por el túnel, en **Cobro online** →
   "Vincular Mercado Pago". En MP iniciá sesión como el **vendedor de
   prueba** (en una ventana de incógnito, para no mezclar con tu cuenta real)
   y aceptá. Tiene que volver con "Listo: vinculaste tu cuenta...".
3. En la misma pantalla elegí "Seña de monto fijo" (por ejemplo $1000) o
   "Pago total" y guardá. Si arriba aparece "Los cobros con Mercado Pago
   están deshabilitados", falta alguna de las cuatro variables.
4. Un email de paciente al que puedas leer el mail. Con `EMAIL_BACKEND` de
   consola los mails salen en la terminal del `runserver`.

### 3.4 Por qué hace falta https

`SITE_URL` en `http://` funciona para navegar, pero la preferencia sale
**sin `notification_url` ni `auto_return`** (MP solo notifica a https y
rechaza `auto_return` con back_urls http), y la redirect URI tiene que ser
la registrada en MP. Sin webhook el turno no se confirma solo: queda
"pendiente_pago" hasta que corras `reconciliar_pagos`. Para probar el flujo
completo, usá el túnel.

### 3.5 Webhooks en Mercado Pago

En la aplicación de Psiquito ([2.2](#22-aplicación-de-psiquito-en-mercado-pago),
paso 5), en modo de prueba:

1. **Webhooks** → **Configurar notificaciones**.
2. URL: `https://<tu-túnel>/pagos/webhook/`.
3. Eventos: **Pagos**, **Vinculación de aplicaciones** (`mp-connect`) y,
   para el plan Pro, **Planes y suscripciones** (`subscription_preapproval`
   y `subscription_authorized_payment`). Las de suscripciones se consultan
   siempre con el token de la cuenta de Psiquito, nunca con el de un
   profesional.
4. Guardá y copiá la **clave secreta** a `MP_WEBHOOK_SECRET`. Reiniciá el
   `runserver`.

Con `SITE_URL` https, cada preferencia además lleva su propia
`notification_url` (`.../pagos/webhook/?source_news=webhooks&vendedor=<id>`).
Cuál de las dos URLs usa MP para los pagos de los vendedores está
[pendiente de confirmar](#38-pendiente-de-confirmar-en-la-primera-prueba-real).

Prueba rápida de la firma (PowerShell, con `curl.exe`):

```powershell
curl.exe -i -X POST "https://<tu-túnel>/pagos/webhook/?data.id=1&type=payment" -H "Content-Type: application/json" -d "{}"
# Esperado: 401 (sin firma). Si da 503, los cobros están deshabilitados.
```

Y desde el panel de MP, **Simular notificación** de tipo Pagos: con el
secreto correcto responde 200 (el pago simulado no es de ninguna cuenta
vinculada y se ignora: en la consola aparece "... de un vendedor sin cuenta
vinculada" o "Mercado Pago no conoce el pago ...").

### 3.6 Tarjetas de prueba y resultados

Pagá **logueado como el comprador de prueba**. Tarjetas de prueba de
Argentina según la doc de MP al momento de escribir esto (verificalas):

| Tarjeta | Número | CVV | Vencimiento |
|---|---|---|---|
| Mastercard crédito | 5031 7557 3453 0604 | 123 | 11/30 |
| Visa crédito | 4509 9535 6623 3704 | 123 | 11/30 |
| American Express | 3711 803032 57522 | 1234 | 11/30 |

El resultado se fuerza con el **nombre del titular** (DNI de prueba, p. ej.
12345678):

| Titular | Resultado en MP |
|---|---|
| `APRO` | Aprobado |
| `OTHE` | Rechazado por error general |
| `CONT` | Pendiente de pago |
| `CALL` | Rechazado, requiere autorización |
| `FUND` | Rechazado por monto insuficiente |
| `SECU` | Rechazado por código de seguridad |
| `EXPI` | Rechazado por vencimiento |
| `FORM` | Rechazado por error en el formulario |

Ojo: la preferencia va con `binary_mode: true`, así que MP no debería dejar
pagos pendientes: `CONT` probablemente termine **rechazado**. El estado
"en proceso" lo cubren los tests de `pagos`.

### 3.7 Checklist de escenarios

Para cada uno, mirá la consola del `runserver` (logger `pagos`), el
**panel de Pagos** del profesional y "Mis turnos" del paciente.

- [ ] **Vincular** el vendedor de prueba (ver [3.3](#33-datos-de-prueba-en-psiquito)):
      "Vinculada", cuenta `•••1234`. Con una cuenta real, en `prueba`, tiene
      que rechazarse.
- [ ] **Aprobado** (`APRO`): vuelve a `/pagos/retorno/exito/` (automático,
      por `auto_return`); el webhook deja el pago "Aprobado", el turno
      **Confirmado** y salen los dos mails. El historial dice "Aprobado en
      Mercado Pago.". La plata aparece en la cuenta del **vendedor de
      prueba** (y, con comisión, la `marketplace_fee` en la cuenta de la
      aplicación).
- [ ] **Rechazado y reintento** (`OTHE`, después `APRO`): el pago queda
      "Rechazado"; desde la pantalla de pago (dentro de la retención) se
      vuelve a pagar con la **misma** preferencia y queda aprobado.
- [ ] **Pendiente** (`CONT`): verificá qué hace MP con `binary_mode`; si
      quedara pendiente, el pago pasa a "En proceso", el turno no se libera
      aunque venza la retención y "Mis turnos" dice que MP lo está
      procesando.
- [ ] **Retención vencida**: reservá y no pagues. Pasados los minutos de
      retención (mínimo 15), la pantalla de pago dice "La reserva venció y el
      horario se liberó..." y el horario vuelve a estar libre en la agenda.
      `manage.py limpiar_retenciones` deja el turno cancelado (liberado) y el
      pago "Vencido".
- [ ] **Pago tardío → a devolver** (la preferencia vence con la retención, así
      que se fuerza perdiendo el webhook):
      1. cortá el túnel (o poné una URL de webhooks inválida) y pagá con
         `APRO` antes de que venza la retención;
      2. esperá a que venza y corré `manage.py limpiar_retenciones` (turno
         liberado, pago "Vencido");
      3. levantá el túnel y corré `manage.py reconciliar_pagos`: el pago pasa
         de "Vencido" a "A devolver" ("Aprobado en Mercado Pago, pero el
         turno ya no se pudo confirmar: devolver. (reconciliación)").
         Aparece en el filtro "A devolver o revisar" y en el aviso de la
         agenda.
      Si en el paso 2 no corrés `limpiar_retenciones` (y nadie reserva con
      ese profesional, porque una reserva nueva también libera sus
      retenciones vencidas) y el horario sigue libre, `reconciliar_pagos`
      **confirma** el turno igual: pago tardío con horario libre.
- [ ] **Doble pago → a devolver**: abrí la pantalla de pago en dos pestañas,
      llegá al checkout de MP en las dos y pagá en ambas con `APRO`. El
      primero confirma el turno; el segundo queda como pago adicional "A
      devolver" ("... el turno ya estaba pagado con otro pago: devolver.").
- [ ] **Devolución parcial**: en el detalle de un pago aprobado, "Devolver el
      pago" con un monto menor al saldo, tildá la confirmación →
      "Devuelto en parte". El turno sigue vigente (aparece el aviso y la
      opción "Cancelar el turno", que es aparte).
- [ ] **Devolución total**: monto vacío = todo lo que queda → "Devuelto".
      Cuando llega la notificación del reembolso de MP no se suma dos veces.
- [ ] **Devuelto por fuera de MP**: sobre un pago "A devolver", "Marcar como
      devuelto" con un detalle (p. ej. "Transferencia del 10/12") → "Devuelto"
      sin llamar a MP; el detalle queda en el historial.
- [ ] **Desvincular bloqueado**: con una reserva esperando el pago, la
      pantalla dice "No podés desvincular la cuenta todavía: ...". Sin nada
      en curso, desvincular deja el cobro en "Sin pago". Con un pago
      aprobado de un turno que todavía no pasó, también se bloquea ("tenés
      pagos aprobados de turnos que todavía no pasaron...").
- [ ] **Revocar desde MP**: con el vendedor de prueba, revocá el permiso de
      la aplicación desde su cuenta de MP. Llega `mp-connect`, la cuenta
      queda "Requiere volver a vincular" y sale el mail. "Volver a vincular"
      la deja otra vez "Vinculada".
- [ ] **`renovar_tokens_mp --dry-run`**: lista las cuentas que vencen en
      menos de 30 días (con una recién vinculada, ninguna).
- [ ] **`reconciliar_pagos --dry-run`**: lista `[dry-run] Turno N: pago X de
      MP en estado '...'` sin cambiar nada; sin `--dry-run` aplica y resume
      los resultados.
- [ ] **Firma inválida**: el `curl.exe` de [3.5](#35-webhooks-en-mercado-pago)
      da 401 y en la consola "Notificación de Mercado Pago rechazada:
      sin_firma.".

### 3.8 Pendiente de confirmar en la primera prueba real

El código está escrito según la documentación de MP, pero estas cosas **no
se pudieron verificar** sin una prueba real con la aplicación marketplace.
Anotá qué pasa en la primera prueba y, si difiere, ajustá el código y este
documento:

- [ ] **A dónde llegan las notificaciones de pagos de los vendedores**: a la
      URL configurada en el panel de la aplicación, a la `notification_url`
      de la preferencia (con `&vendedor=`), o a las dos. Y **si llegan
      firmadas** con la clave de la aplicación (`MP_WEBHOOK_SECRET`): si una
      llega sin firma o con otra, el webhook la rechaza con 401 y el pago
      solo se aplica con `reconciliar_pagos`.
- [ ] **Formato real de `mp-connect`**: el código espera `action` con
      "deauthoriz..." (p. ej. `application.deauthorized`), el `user_id` del
      vendedor en el cuerpo y `data.id` en la query (para la firma). Si
      viene distinto, la desvinculación desde MP no se detecta (igual se
      detecta al renovar, por `invalid_grant`, o al consultar un pago).
- [ ] **`live_mode` en la respuesta del token**: en sandbox (app de un
      usuario de prueba) vino **sin** `live_mode`; la vinculación cae al
      respaldo `GET /users/me` + etiqueta `test_user` (no documentada por
      MP). Si MP dejara de mandar esa etiqueta, en `prueba` toda vinculación
      sin `live_mode` se rechazaría ("Este sitio está en modo de prueba...")
      y en `produccion` una cuenta de prueba sin `live_mode` pasaría como
      real.
- [ ] **`binary_mode`** hace difícil probar "pendiente" (`CONT`): el estado
      "en proceso" probablemente no se vea en sandbox.
- [ ] **`collector_id` en la respuesta de `obtener_pago`** (y de la
      búsqueda): sin él, **todo pago se ignora** ("... de otra cuenta que la
      consultada") porque no se puede comprobar que sea del profesional.

### 3.9 Probar el plan Pro (suscripciones)

Las suscripciones se cobran en la **cuenta de Psiquito** (la dueña de la
aplicación), no en la de un profesional.

1. **Credenciales**. En prueba, `MP_PSIQUITO_ACCESS_TOKEN` con el access
   token **de prueba** de la cuenta vendedora de prueba dueña de la
   aplicación (Tus integraciones → la aplicación → Credenciales de prueba).
   Si lo dejás vacío se pide uno con `client_credentials`
   (`MP_CLIENT_ID`/`MP_CLIENT_SECRET`); si MP lo rechaza al crear la
   suscripción, cargá el token explícito. Reiniciá el `runserver`.
2. **Webhook**: en la aplicación, activá el evento **Planes y
   suscripciones** ([3.5](#35-webhooks-en-mercado-pago), paso 3). Sin él no
   llegan `subscription_preapproval` ni `subscription_authorized_payment`
   (la red de seguridad de `ajustar_suscripciones` igual relee una vez por
   día las que no tuvieron novedades).
3. **Cotización**: `python manage.py actualizar_cotizacion_dolar` (tiene que
   decir "Plan Pro: $ ... por mes"). Sin cotización de los últimos
   `PLAN_COTIZACION_MAX_DIAS` días el botón queda deshabilitado.
4. **Alta**: con `SITE_URL` en el túnel https, entrá como un profesional
   (cuyo mail sea el de un **comprador de prueba** de MP: `payer_email`
   tiene que ser de la misma clase de cuenta que el vendedor) → **Plan** →
   **Pasarme a Pro**. En MP, iniciá sesión con ese comprador de prueba y
   autorizá con una tarjeta de prueba ([3.6](#36-tarjetas-de-prueba-y-resultados)).
5. **Vuelta**: MP vuelve a `/planes/?preapproval_id=...`. Si el webhook
   todavía no llegó, la pantalla relee la suscripción y muestra "Estamos
   esperando la confirmación de Mercado Pago"; al recargar con la
   suscripción `authorized`, dice "Tu plan actual: Pro", con "En prueba
   gratis hasta ..." si era la primera vez, y llega el mail "Ya tenés el
   plan Pro de Psiquito". En el admin, `Suscripciones` muestra los eventos.
6. **Comisión**: con Pro, una reserva con cobro crea el pago con
   `Pago.comision` 0 (sin `marketplace_fee`).
7. **Cancelar**: **Plan** → **Cancelar mi plan Pro** → marcar la casilla →
   **Cancelar Pro**. Vuelve a Gratis al instante, con el mail "Tu plan Pro
   terminó" y los pacientes intactos.
8. **Cobro rechazado** (difícil de forzar en sandbox: el primer cobro es
   después del mes de prueba). Para probarlo, suscribite con un profesional
   que ya haya usado la prueba (cobra al autorizar) usando la tarjeta de
   prueba con el nombre de titular `OTHE`: llega `subscription_authorized_payment`
   rechazado, el mail "No pudimos cobrar tu plan Pro" y el aviso en Plan y
   en el Inicio. Pendiente de confirmar en la primera prueba real: si MP
   manda el estado del cobro dentro de `payment.status` como espera el
   código.
9. **Ajuste del monto**: con una suscripción autorizada, en el shell
   cambiá `proximo_cobro` a mañana y la cotización de hoy, y corré
   `python manage.py ajustar_suscripciones`: tiene que decir "Monto
   ajustado: 1" y en MP la suscripción tiene el monto nuevo (si la
   re-sincronización trae de MP otra fecha de próximo cobro, se usa esa:
   probalo con una suscripción cuyo próximo cobro real esté a 3 días o
   menos).

---

## 4. Operación

### 4.1 Tareas programadas

| Comando | Cuándo | Qué hace |
|---|---|---|
| `renovar_tokens_mp` | Una vez por día (p. ej. 4:00) | Renueva los tokens de las cuentas que vencen en menos de 30 días. Las que reciben `invalid_grant` quedan "Requiere volver a vincular" (con mail). Imprime contadores e ids de cuenta, nunca tokens. `--dry-run` solo lista. |
| `reconciliar_pagos` | Cada 10 minutos, **antes** de `limpiar_retenciones` | Rescate de notificaciones perdidas (abajo). |
| `limpiar_retenciones` | Cada 10 minutos, después de `reconciliar_pagos` | Libera las reservas vencidas y borra los datos de las retenciones (privacidad). |
| `actualizar_cotizacion_dolar` | Una vez por día (p. ej. 3:00) | Guarda la cotización de venta del dólar del día (`PLAN_PRO_DOLAR_CASA`) para el precio en pesos del plan Pro. Si la API falla (o devuelve un valor fuera de rango o con un salto de más de 3 veces respecto del último), se sigue usando la última guardada y el comando termina con error. Un salto de más de 3 veces que **se repite** en la corrida siguiente se acepta (ver abajo). |
| `ajustar_suscripciones` | Una vez por día, después de `actualizar_cotizacion_dolar` (p. ej. 3:30) | Primero re-consulta en MP las suscripciones a ajustar y las vigentes sin novedades en 24 h (por si se perdió un webhook). Después, para cada suscripción Pro autorizada que se cobra en 3 días o menos y no se ajustó para ese cobro, recalcula el monto en pesos y, si cambió, lo modifica en MP. Imprime contadores e ids; termina con error si alguna falló, si MP no encuentra alguna ("no las encuentra": revisala en el admin y en MP) o si no hay cotización de los últimos `PLAN_COTIZACION_MAX_DIAS` días. |

Manual (no se programa): `recifrar_tokens_mp`, solo al rotar
`MP_TOKENS_CLAVE` ([2.3](#23-variables-de-entorno)). `--dry-run` informa
cuántas cuentas faltan re-cifrar; sin `--dry-run` las re-cifra. Imprime
contadores e ids de cuenta, nunca tokens ni claves; termina con error si
alguna cuenta es ilegible.

`reconciliar_pagos`: para los pagos con preferencia de las últimas 48 horas
(`--horas N` para cambiarlo) que no están resueltos (pendiente, en proceso,
rechazado, vencido o cancelado), busca en MP los pagos del turno
(`external_reference`) **con el token de la cuenta del profesional** y los
aplica con la **misma lógica que el webhook** (eventos con origen "sistema"
y el sufijo "(reconciliación)"). Rescata también lo que el webhook respondió
500 porque la cuenta necesitaba volver a vincularse, una vez que se vuelve a
vincular.

```
python manage.py reconciliar_pagos              # aplica
python manage.py reconciliar_pagos --dry-run    # consulta MP, no escribe nada
python manage.py reconciliar_pagos --horas 24
```

Cuentan como **error** en el resumen ("Revisados N turno(s), M error(es)"),
con el detalle en stderr: profesional sin cuenta vinculada, cuenta que no se
puede usar, error de MP al buscar, y cada pago cobrado con **otra** cuenta
que la vinculada ahora (se saltea: queda sin conciliar).

**Correlo antes que `limpiar_retenciones`**: el barrido no libera turnos con
un pago "en proceso" o "aprobado", pero si se perdió la notificación el pago
local sigue "pendiente" y la reserva se libera al vencer. Corriendo primero
la reconciliación, un pago que MP ya aprobó confirma el turno antes del
barrido. Si igual se liberó, el pago tardío queda "a devolver": nunca se
pierde. `reconciliar_pagos` termina con error si MP está deshabilitado; por
eso `limpiar_retenciones` va igual después.

**Windows (Programador de tareas)**. Un `.bat` fuera del repo, por ejemplo
`C:\psiquito-tareas\tareas_pagos.bat` (ajustá las rutas):

```bat
@echo off
cd /d C:\ruta\psiquito-1.0
venv\Scripts\python.exe manage.py reconciliar_pagos >> C:\psiquito-tareas\tareas.log 2>&1
venv\Scripts\python.exe manage.py limpiar_retenciones >> C:\psiquito-tareas\tareas.log 2>&1
```

Y otro para la renovación diaria, `C:\psiquito-tareas\renovar_tokens.bat`:

```bat
@echo off
cd /d C:\ruta\psiquito-1.0
venv\Scripts\python.exe manage.py renovar_tokens_mp >> C:\psiquito-tareas\tareas.log 2>&1
```

```bat
schtasks /Create /SC MINUTE /MO 10 /TN "Psiquito pagos y retenciones" /TR "C:\psiquito-tareas\tareas_pagos.bat"
schtasks /Create /SC DAILY /ST 04:00 /TN "Psiquito renovar tokens MP" /TR "C:\psiquito-tareas\renovar_tokens.bat"
```

Y uno diario para el plan Pro, `C:\psiquito-tareas\planes.bat` (la
cotización primero, el ajuste después):

```bat
@echo off
cd /d C:\ruta\psiquito-1.0
venv\Scripts\python.exe manage.py actualizar_cotizacion_dolar >> C:\psiquito-tareas\tareas.log 2>&1
venv\Scripts\python.exe manage.py ajustar_suscripciones >> C:\psiquito-tareas\tareas.log 2>&1
```

```bat
schtasks /Create /SC DAILY /ST 03:00 /TN "Psiquito plan Pro" /TR "C:\psiquito-tareas\planes.bat"
```

`ajustar_suscripciones` corre aunque falle la cotización: con la de ayer
(dentro de `PLAN_COTIZACION_MAX_DIAS`) ajusta igual y además re-sincroniza.

Si preferís tareas separadas para reconciliar y limpiar, dejá la
reconciliación cada 10 minutos y la limpieza en otro horario (p. ej. cada
hora empezando a las `00:15`, con `/SC HOURLY /ST 00:15`), así a los :10
corre la reconciliación y a los :15 la limpieza. El `.env` se lee desde la
carpeta del proyecto, sin importar el directorio de trabajo.

**Linux/macOS (cron)**:

```cron
*/10 * * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py reconciliar_pagos >> logs/tareas.log 2>&1; venv/bin/python manage.py limpiar_retenciones >> logs/tareas.log 2>&1
0 4 * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py renovar_tokens_mp >> logs/tareas.log 2>&1
0 3 * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py actualizar_cotizacion_dolar >> logs/tareas.log 2>&1; venv/bin/python manage.py ajustar_suscripciones >> logs/tareas.log 2>&1
```

En el servidor de producción (EC2 con Ubuntu), el crontab completo, con
locks, tiempos máximos y un log por comando, es
[`deploy/cron/psiquito`](../deploy/cron/psiquito): ver
[DESPLIEGUE.md, paso 12](DESPLIEGUE.md#12-tareas-programadas-cron).

**Corregir una cotización mala.** Si se guardó un valor equivocado (por
ejemplo, la API devolvió dos días seguidos un valor con la coma corrida y
se aceptó por repetirse), corregilo en el shell antes de que se use para
ajustar montos; las cotizaciones no se editan desde el admin (solo
lectura):

```
python manage.py shell
>>> from planes.models import CotizacionDolar
>>> CotizacionDolar.objects.filter(casa="oficial").order_by("-fecha")[:5].values("pk", "fecha", "valor_venta", "salto_rechazado")
>>> CotizacionDolar.objects.filter(pk=<id>).update(valor_venta="1234.50", salto_rechazado=None)
```

(o borrá la fila con `.delete()`: se usa la anterior). Si con el valor malo
ya se ajustó el monto de alguna suscripción (evento "Monto ajustado de ...
a ..." en el admin), poné `ajustada_para` en vacío en esas suscripciones y
volvé a correr `ajustar_suscripciones` para que lo corrija en MP antes del
cobro. `salto_rechazado` es el valor que se rechazó en la última corrida
por saltar más de 3 veces: si la próxima corrida da lo mismo (±5%), se
acepta; borralo para que no se acepte.

### 4.2 Panel de pagos del profesional

Pestaña **Pagos** (`/pagos/panel/`): cada profesional ve solo sus pagos
(un pago de otro da 404; una cuenta sin perfil de profesional, 403). Filtros
por estado y por fecha del turno; 25 por página.

**"A devolver o revisar"** (filtro, contador en la pestaña y aviso en la
agenda "Tenés N pagos para devolver o revisar") junta todo lo que requiere
acción:

| Caso | Cómo se resuelve |
|---|---|
| Pago "A devolver" (tardío, doble pago, otro monto) | "Devolver por Mercado Pago" (total o parcial) o, si lo devolviste por otro medio, "Marcar como devuelto" con el detalle. |
| Aprobado o devuelto en parte con una **disputa (mediación)** abierta en MP | Respondela en Mercado Pago. Si MP la cierra a favor del vendedor, se cierra sola ("Disputa (mediación) cerrada..."); si no, "Marcar como revisado". |
| Devuelto en parte por un **contracargo parcial** | Revisalo en MP y "Marcar como revisado". |
| **Contracargo sobre un pago ya devuelto** | Quien pagó puede haber recibido la plata dos veces: revisalo en MP y "Marcar como revisado". |

"Marcar como revisado" agrega un evento sin cambiar el estado y saca el pago
del filtro hasta que llegue una disputa o un contracargo nuevos. No aplica a
los "A devolver": esos se devuelven o se marcan como devueltos.

Cómo se reflejan los estados de MP:

- `in_mediation` → evento "En disputa (mediación) en Mercado Pago.", mismo
  estado. Una sola vez por disputa.
- `charged_back` (contracargo) → "Devuelto" (o "Devuelto en parte" si es
  parcial), con detalle de contracargo.
- `refunded` o reembolsos parciales hechos desde el sitio de MP → "Devuelto"
  / "Devuelto en parte"; se ven igual que los hechos desde el panel.

Las disputas y contracargos se gestionan en la cuenta de Mercado Pago del
profesional; Psiquito solo los registra y avisa.

Devoluciones desde el panel:

- Se puede devolver un pago "Aprobado", "A devolver" o "Devuelto en parte"
  que tenga un pago de MP asociado, hasta el saldo (monto menos lo ya
  devuelto). Monto vacío = todo el saldo.
- Se hacen con la **cuenta de MP que cobró** ese pago. Si ya no está
  vinculada o hay que volver a vincularla, el panel lo explica y queda
  devolver por fuera de MP ([2.4](#24-cuenta-de-mercado-pago-de-cada-profesional)).
- Si MP no responde no se devuelve nada ("Probá de nuevo en unos minutos").
  Si MP la deja en proceso, el panel se actualiza con su notificación.
- Un doble envío del formulario no devuelve dos veces (clave de idempotencia
  por pago, monto ya devuelto y monto, y control del monto devuelto que se
  vio en pantalla).

---

## 5. Seguridad y privacidad

- **Credenciales solo en el entorno**: `MP_CLIENT_SECRET`,
  `MP_WEBHOOK_SECRET` y `MP_TOKENS_CLAVE` vienen del `.env` (que no se
  versiona). Los mensajes de error de configuración nunca los muestran, y el
  filtro de logging los tapa en todos los handlers. El único módulo que toca
  el SDK es `pagos/mp.py` (timeout de 10 s; 1 reintento en las consultas,
  ninguno en el canje y la renovación, porque el código y el refresh token
  son de un solo uso).
- **Tokens de los profesionales cifrados**: access y refresh token se
  guardan cifrados con Fernet (`MP_TOKENS_CLAVE`), nunca en texto plano, y
  **nunca van a los logs**, a los mensajes de error, a las pantallas ni al
  admin (en pantalla solo la cuenta enmascarada). Los errores de MP se
  loguean solo con el código HTTP y un texto corto (con el token de la
  llamada tapado), sin headers ni body. El `code`, el `state` y el
  `code_verifier` de la vinculación tampoco se loguean.
- **Vinculación**: PKCE S256; `state` aleatorio de un solo uso, guardado en
  la sesión con el usuario y vencimiento de 10 minutos, comparado en tiempo
  constante; la redirect URI sale siempre de `SITE_URL`. Un `?error=`
  falsificado no cancela una vinculación en curso de otra pestaña.
- **Firma del webhook** (`pagos/firma.py`): HMAC-SHA256 con
  `MP_WEBHOOK_SECRET` (uno solo, de la aplicación) del manifest
  `id:<data.id>;request-id:<x-request-id>;ts:<ts>;` (`data.id` de la query
  string, en minúsculas; las partes ausentes se omiten), comparado en tiempo
  constante contra el `v1` del header `x-signature`. El `ts` (en segundos o
  milisegundos) tiene que estar a no más de `MP_WEBHOOK_TOLERANCIA_SEGUNDOS`
  de la hora del servidor, en cualquier dirección: evita reenvíos de
  notificaciones capturadas. Sin firma válida → 401 y no se lee nada más.
- **El cuerpo de una notificación no es confiable**: del cuerpo solo se
  toman el tipo y, como **pista**, el `user_id` del vendedor (junto con el
  `vendedor` de la query, que ponemos nosotros en la `notification_url`).
  Las pistas solo eligen con qué cuenta vinculada consultar; el estado del
  pago **siempre se consulta a MP** con el token de esa cuenta antes de
  tomar locks, y se aplica solo si MP devuelve el mismo id, el
  `collector_id` es esa cuenta y el turno (`external_reference`, el `uuid`)
  es de ese profesional. Si la consulta da 404/400 (no es de esa cuenta) o
  401/403 (token rechazado), se prueba con la siguiente pista; un 401/403
  solo marca la cuenta si MP lo confirma aparte. Se exige que monto y moneda
  coincidan con el `Pago`. Las notificaciones repetidas o viejas
  (`date_last_updated` anterior) no cambian nada. Un `mp-connect` tampoco
  marca nada por sí solo: se verifica el token con MP.
- **Las back_urls no deciden nada**: `/pagos/retorno/...` solo muestra un
  mensaje que no afirma nada del pago; ignora a propósito los parámetros que
  agrega MP (se pueden falsificar). Lo que vale es el webhook.
- **Redirect seguro**: solo se redirige al `init_point` si es https y de
  `mercadopago.com.ar`, `mercadopago.com` o `mercadolibre.com` (o
  subdominios).
- **Qué se guarda**: ids de MP (preferencia, pago, cuenta que cobró), el
  `init_point`, estado, `status_detail`, montos, comisión, moneda, fechas y
  el historial de eventos (sin datos personales ni de tarjeta). **No** se
  guarda el payload de MP, ni el email, nombre o datos de tarjeta de quien
  paga. A MP no se le manda payer ni nada clínico: título genérico y
  `metadata` con el id interno del pago.
- **Link de pago con token**: `/pagos/pagar/<uuid>/<token>/` lleva un token
  firmado (Django `signing`, con `SECRET_KEY`) del id y el uuid del turno,
  válido **3 días**. Viaja en la URL, así que queda en el historial del
  navegador y en los logs de acceso (la consola del `runserver`, un proxy,
  el túnel). Solo da acceso a la pantalla de pago de ese turno (si se puede
  pagar lo decide el estado real). La `Referrer-Policy` es `same-origin`
  (default de Django y explícita con `DEBUG=false`): la URL con el token no
  se manda como Referer a MP ni a otros sitios. Cambiar `SECRET_KEY`
  invalida todos los links.
- **Concurrencia** (por eso PostgreSQL): todo lo que toca turnos con pagos
  toma locks en el mismo orden: **psicólogo → persona del paciente → turno
  → pago(s) → cuenta de MP** (iniciar un pago, paso 3: guardar la
  preferencia; el nivel "persona" lo toman los caminos que le dan un turno a
  una cuenta existente, para no cruzarse con su baja: ver
  `turnos.services.bloquear_paciente_activo` y `usuarios/bajas.py`). Nunca
  tomes un turno, serie o pago y después una persona. Ojo: `Psicologo`
  hereda de `Persona`, así que `Psicologo.objects.select_for_update()` (sin
  `of=`) también bloquea la fila `Persona` del profesional; por eso dos
  profesionales que se agendan mutuamente como pacientes en el mismo
  instante pueden cruzarse: PostgreSQL detecta ese deadlock y aborta una de
  las dos transacciones (el usuario reintenta; no queda nada inconsistente).
  Y **psicólogo →
  cuenta de MP** al vincular, cambiar de cuenta y desvincular. La
  renovación del token y `recifrar_tokens_mp` toman **solo** la fila de la
  cuenta (un único lock: no pueden cruzarse con los demás). Nunca se llama a
  MP con locks tomados, salvo la renovación del token, que llama **dentro**
  del lock de la fila de esa cuenta a propósito (el refresh rota: dos
  renovaciones a la vez dejarían la cuenta inutilizable). Para no quedarse
  esperando esa llamada con el psicólogo, el turno y el pago bloqueados, el
  paso 3 de iniciar un pago toma la cuenta con `NOWAIT`: si está ocupada,
  el pago no se guarda y el paciente reintenta (ver
  [Flujo](#flujo)). `mp_payment_id` es único: un pago de MP no se
  procesa dos veces.

---

## 6. Riesgos conocidos

- **Respuesta perdida de una renovación**: si MP renueva el token pero la
  respuesta no llega (timeout, corte de red), MP ya rotó el refresh token y
  el que tenemos guardado deja de valer. La próxima renovación recibe
  `invalid_grant` y la cuenta queda "Requiere volver a vincular" (con el
  mail al profesional): desde ese momento sus reservas van sin pago hasta
  que toque "Volver a vincular". No se reintenta a ciegas justamente para no
  empeorar esto (un reintento mandaría el refresh viejo). Si el timeout fue
  antes de que MP procesara el pedido, el refresh sigue valiendo y la
  próxima corrida renueva normalmente.
- **Pérdida de `MP_TOKENS_CLAVE`**: todos los profesionales tienen que
  volver a vincular ([2.3](#23-variables-de-entorno)).
- **Notificaciones**: dependen de lo que quede confirmado en
  [3.8](#38-pendiente-de-confirmar-en-la-primera-prueba-real). Mientras
  tanto, `reconciliar_pagos` cada 10 minutos es la red de seguridad.
- **Un solo secreto de webhook** para todos los profesionales: si se filtra,
  alguien podría mandar notificaciones firmadas, pero igual no puede
  inventar pagos (todo se consulta a MP con el token de la cuenta y se
  verifica el `collector_id`); lo peor es hacer que consultemos a MP de más.
  Regeneralo en MP y actualizá `MP_WEBHOOK_SECRET`.
- **Devoluciones después de cambiar de cuenta**: desvincular (o cambiar de
  cuenta) se bloquea mientras haya pagos "Aprobado" o "Devuelto en parte"
  cobrados por esa cuenta con el turno todavía por venir
  ([2.4](#24-cuenta-de-mercado-pago-de-cada-profesional)). Queda el caso
  de un pago de un turno que **ya pasó** (p. ej. un reclamo posterior o un
  contracargo): si la cuenta que lo cobró ya no está vinculada, la
  devolución es por fuera de MP o desde el sitio de MP con esa cuenta, y el
  panel no se entera solo.

---

## 7. Pasaje a producción

- [ ] PostgreSQL de producción, con backup (`pg_dump`) programado y uno
      **antes de cada `migrate`** ([2.1](#21-base-de-datos-postgresql)).
- [ ] Aplicación de producción en MP ([2.2](#22-aplicación-de-psiquito-en-mercado-pago)):
      redirect URI `https://<dominio>/pagos/mercadopago/callback/`,
      `offline_access`, webhooks en modo productivo con
      `https://<dominio>/pagos/webhook/` (Pagos y Vinculación de
      aplicaciones) y su clave secreta en `MP_WEBHOOK_SECRET` (es distinta
      de la de prueba).
- [ ] `MP_ENTORNO=produccion` con `MP_CLIENT_ID`, `MP_CLIENT_SECRET`,
      `MP_WEBHOOK_SECRET` y `MP_TOKENS_CLAVE` (el arranque las exige todas y
      exige `SITE_URL` https). `MP_TOKENS_CLAVE` **nueva** (no la de prueba)
      y guardada en un gestor de secretos.
- [ ] `PLAN_GRATIS_COMISION_PORCENTAJE` / `PLAN_PRO_COMISION_PORCENTAJE` con
      las comisiones acordadas (por defecto 3 y 0).
- [ ] `DEBUG=false`, `SITE_URL=https://<dominio>` y el dominio en
      `ALLOWED_HOSTS`. Detrás de un proxy que termina TLS,
      `SECURE_PROXY_SSL_HEADER_HTTP_X_FORWARDED_PROTO=true` solo si el proxy
      siempre sobrescribe `X-Forwarded-Proto`.
- [ ] `MP_STATEMENT_DESCRIPTOR` con el texto que querés en el resumen (hasta
      22 caracteres).
- [ ] Programar `reconciliar_pagos` + `limpiar_retenciones` cada 10 minutos,
      `renovar_tokens_mp` una vez por día y `actualizar_cotizacion_dolar` +
      `ajustar_suscripciones` una vez por día ([4.1](#41-tareas-programadas)),
      y revisar que el log se escriba. Correr `actualizar_cotizacion_dolar`
      una vez a mano antes de abrir el plan Pro.
- [ ] Plan Pro: evento **Planes y suscripciones** activado en el webhook de
      la aplicación productiva y `MP_PSIQUITO_ACCESS_TOKEN` con el access
      token **productivo** de la cuenta de Psiquito (o vacío para usar
      `client_credentials`). Probar una suscripción real y cancelarla.
- [ ] Avisar a los profesionales **antes del deploy** que desde ese momento
      todos están en el plan Gratis: comisión del
      `PLAN_GRATIS_COMISION_PORCENTAJE` en cada cobro online nuevo y tope de
      15 pacientes para sumar nuevos (ver [Plan Pro](#plan-pro-suscripción-con-mercado-pago)).
- [ ] `python manage.py check --deploy` sin advertencias nuevas.
- [ ] Probar el webhook sin firma (`curl.exe` de [3.5](#35-webhooks-en-mercado-pago)):
      tiene que dar 401.
- [ ] Completar lo de [3.8](#38-pendiente-de-confirmar-en-la-primera-prueba-real).
- [ ] Un **pago real chico**: un profesional de prueba vincula una cuenta
      real, configura una seña baja; verificar que el turno quede Confirmado,
      lleguen los mails, la plata entre a **su** cuenta (y la comisión a la
      de la aplicación) y **devolverlo** desde el panel. Después volvé la
      configuración a la normal.
- [ ] Avisarles a los profesionales que vinculen su cuenta de MP en **Cobro
      online**, configuren qué cobrar y su política de cancelación.

---

## 8. Problemas frecuentes

Solo los que produce este código. Los mensajes entre comillas son los que
aparecen en la consola o en pantalla.

**El sitio no arranca (`ImproperlyConfigured`)**

| Mensaje | Causa |
|---|---|
| `Faltan DB_NAME y/o DB_USER: la base de datos es PostgreSQL (ver .env.example).` | Falta configurar la base ([2.1](#21-base-de-datos-postgresql)). |
| `DB_CONN_MAX_AGE debe ser un número entero.` / `... debe ser 0 o más.` | Valor inválido. |
| `MP_ENTORNO debe ser "prueba" o "produccion".` | Valor mal escrito (sin tilde: `produccion`). |
| `Con MP_ENTORNO="produccion" hay que definir: MP_CLIENT_ID, ...` | Falta alguna de las cuatro (el mensaje lista cuáles). |
| `MP_TOKENS_CLAVE: la clave número N no es una clave Fernet válida...` | Clave mal copiada o inventada: generala como dice [2.3](#23-variables-de-entorno). |
| `PLAN_GRATIS_COMISION_PORCENTAJE debe ser un número (por ejemplo 5 o 7.5).` / `... debe estar entre 0 y 50.` / `... puede tener hasta 2 decimales.` (o lo mismo con `PLAN_PRO_COMISION_PORCENTAJE`) | Comisión inválida. |
| `PLAN_GRATIS_MAX_PACIENTES debe ser 1 o más.` (o `un número entero`) | Límite de pacientes inválido. |
| `Con MP_ENTORNO="produccion", SITE_URL tiene que empezar con https://.` / `Con DEBUG desactivado, SITE_URL tiene que empezar con https://.` | `SITE_URL` http. |
| `MP_STATEMENT_DESCRIPTOR puede tener hasta 22 caracteres.` / `... no puede estar vacío.` | Texto del resumen inválido. |
| `PAGO_RETENCION_MINUTOS_DEFAULT debe ser 15 o más.` (o `60 o menos`, o `un número entero`) | Fuera de rango. |
| `MP_WEBHOOK_TOLERANCIA_SEGUNDOS debe ser 1 o más.` | Tolerancia inválida. |
| `Cada origen de CSRF_TRUSTED_ORIGINS tiene que incluir el esquema...` / `CSRF_TRUSTED_ORIGINS no admite comodines (*)...` | Origen extra mal escrito. |

Con `MP_ENTORNO=prueba` y la configuración de MP a medias **no** corta: el
warning "La vinculación de cuentas de Mercado Pago (marketplace) queda
apagada: falta definir ..." y los cobros quedan deshabilitados.

**Las reservas no piden pago**

- Cobros deshabilitados: en la consola, "El psicólogo N cobra las reservas
  online pero Mercado Pago no está habilitado: la reserva sigue sin pago.".
- El profesional no tiene cuenta utilizable: "El psicólogo N cobra las
  reservas online pero no tiene una cuenta de Mercado Pago utilizable: la
  reserva sigue sin pago." Que la vincule (o la vuelva a vincular) en Cobro
  online.
- El profesional está en "Sin pago", o el monto da 0 (precio del turno 0 con
  "Pago total" o porcentaje).
- Turnos cargados por el profesional: nunca piden pago.

**"El profesional no puede recibir pagos online en este momento..."** (pantalla de pago)

La cuenta del profesional no está, hay que volver a vincularla, o cambió
mientras se creaba la preferencia. En la consola: "El pago N no se puede
iniciar: la cuenta de MP del profesional M no se puede usar (<motivo>).".
La retención vence sola.

**"No pudimos iniciar el pago con Mercado Pago..." / "Mercado Pago no responde, probá en unos minutos."**

- El primero: MP rechazó la preferencia (4xx). En la consola: "Mercado Pago
  respondió 4xx al crear la preferencia (...)". También aparece si el link
  devuelto no es de un dominio de MP ("El link de pago del pago N no es de
  Mercado Pago: no se redirige.").
- El segundo: timeout, error de red, 429 o 5xx de MP.

**La vinculación falla**

Ver la tabla de mensajes de [2.4](#24-cuenta-de-mercado-pago-de-cada-profesional).
Lo más común en sandbox: la **redirect URI** registrada en MP no es la del
túnel actual (MP muestra su propio error antes de volver), o navegaste por
`127.0.0.1` en vez del túnel (vuelve sin sesión).

**La cuenta quedó "Requiere volver a vincular"**

Mirá la consola: "La cuenta de MP N del profesional M requiere volver a
vincularse (<motivo>)." — `invalid_grant` (renovación rechazada, ver
[6](#6-riesgos-conocidos)) o `desautorizada` (MP confirmó que el token ya
no vale: revocado desde MP). El profesional toca "Volver a vincular".

**El pago se aprobó pero el turno sigue "pendiente de pago"** (el webhook no llegó o no se pudo aplicar)

- `SITE_URL` es http: en la consola, "SITE_URL no es https: la preferencia
  del pago N va sin notification_url ni auto_return.". Usá un túnel
  ([3.2](#32-túnel-https)) y creá una reserva nueva (la preferencia de un
  pago ya creado se reutiliza tal cual).
- El túnel se cayó o cambió de URL y `SITE_URL` / la URL del panel de MP
  apuntan a la vieja.
- El host del túnel no está en `ALLOWED_HOSTS`: Django responde 400
  (DisallowedHost) y en la consola aparece "Invalid HTTP_HOST header".
- La cuenta del profesional necesita volver a vincularse (el webhook
  respondió 500).
- En todos los casos: `python manage.py reconciliar_pagos` lo rescata
  (dentro de las 48 horas por defecto).
- Sin `auto_return` (SITE_URL http) MP no vuelve solo al sitio: el comprador
  tiene que tocar "Volver al sitio". Con https lo hace solo cuando se aprueba.

**401 en el webhook** — en la consola, "Notificación de Mercado Pago rechazada: <motivo>.":

| Motivo | Causa probable |
|---|---|
| `sin_secret` | No debería verse (sin secreto el webhook responde 503 antes). |
| `sin_firma` | La request no trae `x-signature`: no la mandó MP (un `curl`, un escaneo) o la notificación no viene firmada (ver [3.8](#38-pendiente-de-confirmar-en-la-primera-prueba-real)). |
| `firma_mal_formada` | `x-signature` sin `ts` o `v1` válidos. |
| `firma_no_coincide` | `MP_WEBHOOK_SECRET` equivocado (de otra aplicación, del modo de prueba vs. productivo, regenerado en MP, o te olvidaste de reiniciar el servidor). |
| `fuera_de_tolerancia` | El reloj del servidor está desfasado más de `MP_WEBHOOK_TOLERANCIA_SEGUNDOS` (sincronizá la hora de Windows), o es una notificación reenviada vieja. |

**Otras respuestas del webhook**

| Respuesta | Causa |
|---|---|
| 503 | Cobros deshabilitados, MP no respondió al consultar el pago, o (en `mp-connect`) MP no pudo confirmar si el token sigue valiendo. MP reintenta. |
| 400 | Cuerpo que no es JSON, o `data.id` ausente o no numérico en un aviso de pago. |
| 500 | Ninguna cuenta candidata tuvo el pago y alguna no se pudo usar ("... la cuenta de MP del profesional no se puede usar") o MP rechazó su token (401/403), u otro error de MP que no sea 400/404 ("No se pudo consultar el pago N a Mercado Pago."). MP reintenta; `reconciliar_pagos` lo rescata cuando la cuenta se vuelve a vincular. |
| 200 | Procesado, repetido, viejo, de otro tipo, de un vendedor sin cuenta vinculada ("... de un vendedor sin cuenta vinculada"), pago que MP no conoce ("Mercado Pago no conoce el pago N: notificación ignorada."), o pago de otra cuenta / de otro profesional (error en el log con ids). |
| 405 | Request que no es POST. |

**403 CSRF ("Origin checking failed") navegando por el túnel**

El host por el que navegás no coincide con `SITE_URL` (p. ej. la URL del
túnel cambió y `SITE_URL` quedó vieja, o entrás por otro dominio). Actualizá
`SITE_URL` y reiniciá, o agregá ese origen (con `https://`) a
`CSRF_TRUSTED_ORIGINS` ([3.2](#32-túnel-https)).

**Devoluciones**

- "Los cobros con Mercado Pago están deshabilitados en este sitio, así que no
  se puede devolver por Mercado Pago.": falta alguna variable de MP.
- "La cuenta de Mercado Pago que cobró este pago ya no está vinculada (o
  necesita volver a vincularse)...": volvé a vincular esa cuenta o devolvé
  por fuera de MP ([2.4](#24-cuenta-de-mercado-pago-de-cada-profesional)).
- "Mercado Pago rechazó la devolución y no se devolvió nada...": MP respondió
  4xx o no aprobó el reembolso (p. ej. saldo insuficiente en la cuenta del
  profesional). Revisalo en MP; si hace falta, devolvé por otro medio y usá
  "Marcar como devuelto" (solo para pagos "A devolver").
- "El pago cambió mientras tanto...": otra devolución o una notificación de
  MP llegó entre que abriste la página y enviaste; recargá y revisá.
- "Este pago no tiene un cobro de Mercado Pago asociado...": el pago nunca
  tuvo un pago de MP (p. ej. "Pendiente" o "Vencido" sin pagar).

**`reconciliar_pagos`**

- `CommandError: Los cobros con Mercado Pago están deshabilitados.`
- "Turno N: su profesional no tiene una cuenta de Mercado Pago vinculada; no
  se busca." / "Turno N: la cuenta de Mercado Pago de su profesional no se
  puede usar (<motivo>); no se busca.": que la vincule; se reintenta en la
  próxima corrida (dentro de las `--horas`).
- "Pago N (turno M): se cobró con otra cuenta de Mercado Pago que la
  vinculada ahora; se saltea.": ver "Pagos viejos y cambio de cuenta" en
  [2.4](#24-cuenta-de-mercado-pago-de-cada-profesional).
- "No se pudieron buscar los pagos del turno N.": error de MP para ese turno;
  sigue con el resto y lo reintenta en la próxima corrida.

**`renovar_tokens_mp`**

- `CommandError: La vinculación de cuentas de Mercado Pago no está configurada ...`
- "Requieren volver a vincular: N (ids)": MP respondió `invalid_grant`; los
  profesionales ya recibieron el mail.
- "Con error (se reintenta en la próxima corrida): N (ids)": MP no respondió
  o el token guardado no se pudo descifrar (revisá `MP_TOKENS_CLAVE`).

**`recifrar_tokens_mp`**

- `CommandError: Falta MP_TOKENS_CLAVE ...`: no hay ninguna clave.
- "Ilegibles (ninguna clave configurada las descifra): N (ids)" y
  `CommandError`: falta una clave vieja en `MP_TOKENS_CLAVE` (¿se sacó
  antes de tiempo?); si se perdió, esos profesionales tienen que volver a
  vincular. Las demás cuentas se re-cifraron igual.

**La pantalla de pago da 404**

El link firmado tiene más de 3 días o está cortado, o el paciente logueado
no es el dueño del turno. Para no revelar si el turno existe, todos esos
casos son 404.

**"El auto_return con back_urls http"**

MP rechaza una preferencia con `auto_return` y back_urls http; el código no
la produce: con `SITE_URL` http no manda `auto_return`.
