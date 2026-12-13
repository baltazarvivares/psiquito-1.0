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
```

Contenido:

1. [Cómo funciona](#1-cómo-funciona)
2. [Configuración](#2-configuración)
3. [Probar en sandbox](#3-probar-en-sandbox)
4. [Operación](#4-operación)
5. [Seguridad y privacidad](#5-seguridad-y-privacidad)
6. [Pasaje a producción](#6-pasaje-a-producción)
7. [Problemas frecuentes](#7-problemas-frecuentes)

---

## 1. Cómo funciona

### Modelo

- **Checkout Pro con Preferences**: por cada reserva que hay que cobrar se
  crea una *preferencia* en Mercado Pago (MP) y se manda al paciente al
  `init_point` (el checkout de MP). Psiquito nunca ve datos de tarjeta.
- **Una sola cuenta de MP para todo el sitio**: el `MP_ACCESS_TOKEN` es de
  una única cuenta. Todo lo que pagan los pacientes de **todos** los
  profesionales entra a esa cuenta, y las devoluciones salen de ahí. No hay
  split ni marketplace: liquidarle a cada profesional lo suyo queda por
  fuera del sistema.
- **Solo las reservas online de pacientes** (desde la agenda pública) se
  cobran. Los turnos que carga el profesional nunca piden pago.
- Qué se cobra lo decide cada profesional en **Cobro online**
  (`/pagos/configuracion/`): sin pago, seña fija, seña en porcentaje o pago
  total (ver [2.2](#22-cobro-por-profesional)).
- Si MP no está configurado (`MP_HABILITADO` apagado), un profesional que
  cobra igual recibe reservas, **sin pago** (queda un warning en el log
  `pagos` con el id del profesional).

### Flujo

```
Paciente en la agenda pública
   │ elige horario y deja sus datos
   ▼
Turno "por_verificar" (retiene el horario 30 min) ──► mail con link de verificación
   │ el paciente abre el link y confirma (POST)
   ▼
¿El profesional cobra? ── no ──► Turno "pendiente" (flujo de siempre, sin pago)
   │ sí
   ▼
Turno "pendiente_pago" + Pago "pendiente"
   retenido_hasta = ahora + minutos de retención (15 a 60, default 20)
   (si la cuenta se creó recién: mail "Creá tu contraseña", sin datos del turno)
   │
   ▼
Pantalla de pago /pagos/pagar/<uuid>/[<token>/]
   muestra turno, monto, vencimiento y la política de cancelación;
   hay que tildar "Leí y acepto la política de cancelación"
   │ POST "Pagar $X con Mercado Pago"
   ▼
Se crea la preferencia (una sola vez por pago; se reutiliza en los reintentos)
   │ redirect al init_point (solo si es https y de un dominio de MP)
   ▼
Checkout de Mercado Pago ──► el paciente paga
   │                                  │
   │ back_urls (solo informativas)    │ webhook POST /pagos/webhook/ (firmado)
   ▼                                  ▼
/pagos/retorno/exito|fallo|pendiente/   se valida la firma, se CONSULTA el pago a MP
  muestra un mensaje; no escribe nada   y se aplica:
  ni consulta a MP                       aprobado ─► Pago "aprobado"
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
| Ítem | Uno solo, título genérico "Seña de turno" o "Pago de turno". Nunca nombres ni nada clínico. |
| `external_reference` | El `uuid` del turno (nunca el id correlativo). |
| `back_urls` | `SITE_URL + /pagos/retorno/exito/`, `/fallo/`, `/pendiente/`. |
| `auto_return` | `"approved"`, **solo si `SITE_URL` es https** (MP rechaza `auto_return` con back_urls http). |
| `notification_url` | `SITE_URL + /pagos/webhook/?source_news=webhooks`, **solo si `SITE_URL` es https**. Con http se loguea un warning y la preferencia va sin `notification_url` ni `auto_return`. |
| Vencimiento | `expires: true`, desde la creación del pago (menos 1 minuto de margen) hasta `retenido_hasta`: el link de MP vence junto con la retención. |
| `binary_mode` | `true`: MP aprueba o rechaza al instante, sin dejar el pago pendiente de revisión. |
| Medios excluidos | `ticket` (Rapipago, Pago Fácil) y `atm` (cajeros): se acreditan días después. |
| Cuotas | Máximo 1 (sin financiación). |
| `statement_descriptor` | `MP_STATEMENT_DESCRIPTOR`. |
| Payer / metadata | Sin payer. Metadata solo con `pago_id` (id interno). |
| Idempotencia | Clave `pref-<id del pago>`; el cuerpo es determinístico para el mismo pago. |

### Estados del turno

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
  otro monto.

Las devoluciones **nunca son automáticas**: el profesional las hace desde el
panel ([4.2](#42-panel-de-pagos-del-profesional)). Devolver tampoco cancela
el turno: son acciones separadas.

### Mails

| Momento | A quién | Qué |
|---|---|---|
| Reserva pública | Email ingresado | Link de verificación (como siempre). |
| Verificación con pago, cuenta recién creada | Paciente | Solo "Creá tu contraseña de Psiquito" (todavía no hay turno). |
| Verificación con pago, paciente existente | — | Ninguno: ve la pantalla con el botón "Pagar ahora". |
| Pago aprobado y turno confirmado | Profesional | "Turno pagado y confirmado: ..." con el monto. |
| Pago aprobado y turno confirmado | Paciente | "Tu turno con ... quedó confirmado" (con el link para crear contraseña si la cuenta todavía no tiene). |

No se mandan mails por rechazo, vencimiento ni "a devolver". Un error al
programar los mails se loguea y no rompe el webhook.

El paciente llega a la pantalla de pago desde la página que ve al verificar
(o al reservar logueado) y desde "Mis turnos" ("Pagar ahora"). Quien no tiene
sesión usa el link firmado `/pagos/pagar/<uuid>/<token>/`.

---

## 2. Configuración

### 2.1 Variables de entorno

Van en `.env` (ver `.env.example`). Todas se validan al arrancar
(`psiquito/settings.py` + `pagos/config.py`); un valor inválido corta el
arranque con `ImproperlyConfigured`, y ningún mensaje muestra el token ni el
secreto.

| Variable | Ejemplo | ¿Obligatoria? | Qué valida el arranque |
|---|---|---|---|
| `MP_ENTORNO` | `prueba` | No (default `prueba`) | Tiene que ser `prueba` o `produccion`. |
| `MP_ACCESS_TOKEN` | `TEST-123...` / `APP_USR-123...` | Obligatoria con `produccion`. En `prueba`, vacía = cobros deshabilitados. | En `prueba`: tiene que empezar con `TEST-`; `APP_USR-` solo con `MP_PERMITIR_APP_USR_EN_PRUEBA=true`. En `produccion`: no puede empezar con `TEST-`. |
| `MP_WEBHOOK_SECRET` | (clave secreta de webhooks del panel de MP) | Obligatoria con `produccion`. En `prueba`, vacía = cobros deshabilitados. | En `produccion`, sin token o sin secreto no arranca. |
| `MP_PERMITIR_APP_USR_EN_PRUEBA` | `false` | No (default `false`) | `true`/`false` (también `1/0`, `yes/no`, `on/off`). Solo para las credenciales `APP_USR-` de un **usuario de prueba**: con un token real podrías cobrar de verdad desde un entorno de prueba. |
| `MP_STATEMENT_DESCRIPTOR` | `PSIQUITO` | No (default `PSIQUITO`) | No vacío, hasta 22 caracteres. Es lo que ve el paciente en el resumen de la tarjeta. |
| `MP_WEBHOOK_TOLERANCIA_SEGUNDOS` | `300` | No (default `300`) | Entero, 1 o más. Antigüedad máxima (hacia atrás o adelante) del `ts` de la firma. |
| `PAGO_RETENCION_MINUTOS_DEFAULT` | `20` | No (default `20`) | Entero entre 15 y 60. Default de los minutos de retención para las configuraciones de cobro **nuevas** (las ya guardadas conservan su valor). |
| `SITE_URL` | `https://psiquito.com.ar` | Obligatoria con `DEBUG=false` (con `DEBUG=true` el default es `http://127.0.0.1:8000`) | Sin barra final. Tiene que empezar con `https://` si `DEBUG=false` o si `MP_ENTORNO=produccion`. Es la base de las `back_urls`, la `notification_url` y los links de los mails. |
| `ALLOWED_HOSTS` | `127.0.0.1,localhost,.trycloudflare.com` | Sí en producción | Lista separada por comas. Tiene que incluir el host de `SITE_URL` (en sandbox, el del túnel). |
| `DEBUG` | `true` | No (default `false`) | `true`/`false`. |

`MP_HABILITADO` no es una variable: se calcula como "hay token **y** hay
secreto". Con los cobros deshabilitados:

- las reservas de profesionales que cobran siguen **sin pago**;
- `/pagos/webhook/` responde 503;
- no se puede devolver por MP desde el panel;
- `reconciliar_pagos` termina con error;
- la pantalla de Cobro online y el panel de pagos lo avisan.

No hay `CSRF_TRUSTED_ORIGINS` configurable por entorno (ver
[3.4](#34-túnel-https) y [7](#7-problemas-frecuentes)).

Logging: el logger `pagos` escribe a consola (nivel INFO; en los tests solo
WARNING) y no propaga. Todos los handlers (los de `pagos`, el raíz y los de
`django`, incluidos los mails a admins) pasan por el filtro
`pagos.logging_filters.OcultarSecretosMP`, que reemplaza por `[oculto]` el
token y el secreto configurados y cualquier cosa con forma de credencial de
MP (`TEST-...` / `APP_USR-...` largos). No hay archivo de log: si lo querés,
redirigí la salida (ver [4.1](#41-tareas-programadas)).

### 2.2 Cobro por profesional

Cada profesional lo configura en **Cobro online** (pestaña del panel,
`/pagos/configuracion/`). Un profesional sin configuración guardada no cobra
("Sin pago").

| Campo | Notas |
|---|---|
| Qué se cobra al reservar online | Sin pago · Seña de monto fijo · Seña en porcentaje · Pago total. |
| Monto de la seña ($) | Solo para seña fija; mayor que cero. Si supera el precio del turno, se cobra el precio. |
| Porcentaje del precio del turno (%) | Solo para seña en porcentaje, de 1 a 100. Se redondea a centavos. |
| Minutos para pagar antes de liberar el horario | Entre 15 y 60. Default: `PAGO_RETENCION_MINUTOS_DEFAULT`. |
| Política de cancelación y devoluciones | La ve el paciente antes de pagar y tiene que aceptarla. Vacía: se muestra un texto genérico. |

Moneda: solo pesos argentinos (`ARS`). El monto y la moneda quedan fijos en
el `Pago` al verificar el email: cambiar la configuración después no afecta
a las reservas ya creadas. Si el resultado es 0 o menos (p. ej. "Pago total"
o porcentaje con un turno de precio 0), esa reserva no se cobra.

El staff con el permiso `pagos.ver_pagos` ve todos los pagos en el admin de
Django, en solo lectura.

---

## 3. Probar en sandbox

> Los nombres de menús del panel de MP, los datos de las tarjetas de prueba y
> los nombres de titular para forzar resultados son de la documentación de
> Mercado Pago y **pueden cambiar**: verificalos en
> <https://www.mercadopago.com.ar/developers/es/docs/checkout-pro/integration-test>
> antes de probar.

### 3.1 Aplicación y usuarios de prueba

Hacen falta **dos usuarios de prueba**:

- **Vendedor de prueba**: dueño de las credenciales con las que Psiquito crea
  las preferencias (hace de "la cuenta del sitio").
- **Comprador de prueba**: con el que se paga en el checkout.

Por qué: en Checkout Pro no podés pagarte a vos mismo, y si una de las partes
es de prueba la otra también tiene que serlo (si no, MP corta el pago con un
error del estilo "una de las partes es de prueba"). El código abre siempre el
`init_point` (nunca `sandbox_init_point`): la doc actual de MP prueba el
flujo abriendo el `init_point` logueado como comprador de prueba.

Pasos:

1. Con tu cuenta real, entrá a <https://www.mercadopago.com.ar/developers> →
   **Tus integraciones** → **Crear aplicación** (Checkout Pro / pagos
   online).
2. En la aplicación, sección **Cuentas de prueba**: creá una cuenta
   **Vendedor** y una **Comprador** (país Argentina; al comprador cargale
   saldo ficticio). Anotá usuario y contraseña de cada una.
3. En una ventana de incógnito, iniciá sesión como el **vendedor de prueba**
   en el panel de desarrolladores, creá ahí una aplicación y copiá sus
   **credenciales de producción** (el Access Token empieza con `APP_USR-`:
   son de prueba porque el usuario es de prueba). Si MP pide un código de
   verificación al loguear un usuario de prueba, la doc de MP indica usar
   los últimos 6 dígitos del User ID de la cuenta de prueba (verificalo).
4. En `.env`:

   ```
   MP_ENTORNO=prueba
   MP_ACCESS_TOKEN=APP_USR-...        # del vendedor de prueba
   MP_PERMITIR_APP_USR_EN_PRUEBA=true # necesario por el prefijo APP_USR-
   MP_WEBHOOK_SECRET=...              # ver 3.5
   ```

   Si tu aplicación muestra **credenciales de prueba** con prefijo `TEST-`,
   también sirven (no hace falta `MP_PERMITIR_APP_USR_EN_PRUEBA`), pero el
   pago se sigue haciendo logueado como comprador de prueba.

5. **Nunca** pongas en un `.env` de prueba un `APP_USR-` de tu cuenta real
   con `MP_PERMITIR_APP_USR_EN_PRUEBA=true`: cobrarías de verdad.

### 3.2 Datos de prueba en Psiquito

1. Un profesional con agenda pública activa y precio de turno mayor que 0.
2. Como ese profesional, en **Cobro online** elegí "Seña de monto fijo" (por
   ejemplo $1000) o "Pago total" y guardá. Si arriba aparece el aviso "Los
   cobros con Mercado Pago están deshabilitados", falta token o secreto.
3. Un email de paciente al que puedas leer el mail. Con `EMAIL_BACKEND` de
   consola los mails salen en la terminal del `runserver`.

### 3.3 Por qué hace falta https

`SITE_URL` en `http://` funciona para navegar, pero la preferencia sale
**sin `notification_url` ni `auto_return`** (MP solo notifica a https y
rechaza `auto_return` con back_urls http). Sin webhook el turno no se
confirma solo: queda "pendiente_pago" hasta que corras `reconciliar_pagos`.
Para probar el flujo completo, usá un túnel https.

### 3.4 Túnel https

Con el `runserver` en `127.0.0.1:8000`, en otra terminal de Windows:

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
  400 "DisallowedHost", también al webhook) **y** `127.0.0.1`/`localhost`:
  con la lista no vacía, Django deja de aceptar esos hosts por defecto.
- **Formularios por el túnel**: los settings no tienen `CSRF_TRUSTED_ORIGINS`
  y, con `DEBUG=true`, Django no sabe que el túnel es https (la cabecera
  `X-Forwarded-Proto` solo se usa con `DEBUG=false`). Resultado: cualquier
  POST hecho desde la URL del túnel (verificar la reserva, "Pagar", login,
  panel) da **403 CSRF "Origin checking failed"**. Para probar:
  **navegá siempre por `http://127.0.0.1:8000`**. MP solo necesita el túnel
  para el webhook y las back_urls (GET, funcionan). Los links de los mails
  apuntan a `SITE_URL`: cambiá el comienzo del link por
  `http://127.0.0.1:8000` y dejá el resto igual (el token no depende del
  host). Al volver de MP a la página de retorno (en el host del túnel), seguí
  desde la pestaña de `127.0.0.1` (la sesión es por host).
- ngrok gratuito puede mostrar una página de aviso a los navegadores antes de
  la tuya; no afecta las notificaciones de MP.
- Con un túnel rápido de cloudflared la URL cambia en cada arranque:
  actualizá `SITE_URL`, `ALLOWED_HOSTS` (si no usás el comodín) y la URL de
  webhooks en MP.

### 3.5 Webhooks en Mercado Pago

En la aplicación **del vendedor de prueba** (la del token):

1. **Webhooks** → **Configurar notificaciones**.
2. URL (modo de prueba): `https://<tu-túnel>/pagos/webhook/`.
3. Evento: **Pagos** (`payment`). Los demás tipos se responden 200 y se
   ignoran.
4. Guardá y copiá la **clave secreta** que genera MP a `MP_WEBHOOK_SECRET`.
   Reiniciá el `runserver`.

Con `SITE_URL` https, cada preferencia además lleva su propia
`notification_url` (`.../pagos/webhook/?source_news=webhooks`). Configurar
la URL en el panel igual hace falta para obtener la clave secreta.

Prueba rápida de la firma (PowerShell, con `curl.exe`):

```powershell
curl.exe -i -X POST "https://<tu-túnel>/pagos/webhook/?data.id=1&type=payment" -H "Content-Type: application/json" -d "{}"
# Esperado: 401 (sin firma). Si da 503, los cobros están deshabilitados.
```

Y desde el panel de MP, **Simular notificación** de tipo Pagos: con el
secreto correcto responde 200 (el pago simulado no existe en MP y se ignora:
en la consola aparece "Mercado Pago no conoce el pago ...").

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

- [ ] **Aprobado** (`APRO`): vuelve a `/pagos/retorno/exito/` (automático,
      por `auto_return`); el webhook deja el pago "Aprobado", el turno
      **Confirmado** y salen los dos mails. El historial dice "Aprobado en
      Mercado Pago.".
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
- [ ] **`reconciliar_pagos --dry-run`**: lista `[dry-run] Turno N: pago X de
      MP en estado '...'` sin cambiar nada; sin `--dry-run` aplica y resume
      los resultados.
- [ ] **Firma inválida**: el `curl.exe` de [3.5](#35-webhooks-en-mercado-pago)
      da 401 y en la consola "Notificación de Mercado Pago rechazada:
      sin_firma.".

---

## 4. Operación

### 4.1 Tareas programadas

`reconciliar_pagos` es el rescate de notificaciones perdidas: para los pagos
con preferencia de las últimas 48 horas (`--horas N` para cambiarlo) que no
están resueltos (pendiente, en proceso, rechazado, vencido o cancelado),
busca en MP los pagos del turno (`external_reference`) y los aplica con la
**misma lógica que el webhook** (eventos con origen "sistema" y el sufijo
"(reconciliación)").

```
python manage.py reconciliar_pagos              # aplica
python manage.py reconciliar_pagos --dry-run    # consulta MP, no escribe nada
python manage.py reconciliar_pagos --horas 24
```

**Correlo antes que `limpiar_retenciones`**: el barrido no libera turnos con
un pago "en proceso" o "aprobado", pero si se perdió la notificación el pago
local sigue "pendiente" y la reserva se libera al vencer. Corriendo primero
la reconciliación, un pago que MP ya aprobó confirma el turno antes del
barrido. Si igual se liberó, el pago tardío queda "a devolver": nunca se
pierde.

Recomendado: cada 10 minutos, los dos en secuencia. `reconciliar_pagos`
termina con error si MP está deshabilitado; por eso `limpiar_retenciones` va
igual después (borra los datos de las retenciones vencidas, que es una
cuestión de privacidad).

**Windows (Programador de tareas)**. Un `.bat` fuera del repo, por ejemplo
`C:\psiquito-tareas\tareas_pagos.bat` (ajustá las rutas):

```bat
@echo off
cd /d C:\ruta\psiquito-1.0
venv\Scripts\python.exe manage.py reconciliar_pagos >> C:\psiquito-tareas\tareas.log 2>&1
venv\Scripts\python.exe manage.py limpiar_retenciones >> C:\psiquito-tareas\tareas.log 2>&1
```

```bat
schtasks /Create /SC MINUTE /MO 10 /TN "Psiquito pagos y retenciones" /TR "C:\psiquito-tareas\tareas_pagos.bat"
```

Si preferís dos tareas separadas, dejá la reconciliación cada 10 minutos y
la limpieza en otro horario (p. ej. cada hora empezando a las `00:15`, con
`/SC HOURLY /ST 00:15`), así a los :10 corre la reconciliación y a los :15 la
limpieza. El `.env` se lee desde la carpeta del proyecto, sin importar el
directorio de trabajo.

**Linux/macOS (cron)**:

```cron
*/10 * * * * cd /ruta/psiquito-1.0 && venv/bin/python manage.py reconciliar_pagos >> logs/tareas.log 2>&1; venv/bin/python manage.py limpiar_retenciones >> logs/tareas.log 2>&1
```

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

Las disputas y contracargos se gestionan en Mercado Pago; Psiquito solo los
registra y avisa.

Devoluciones desde el panel:

- Se puede devolver un pago "Aprobado", "A devolver" o "Devuelto en parte"
  que tenga un pago de MP asociado, hasta el saldo (monto menos lo ya
  devuelto). Monto vacío = todo el saldo.
- Si MP no responde no se devuelve nada ("Probá de nuevo en unos minutos").
  Si MP la deja en proceso, el panel se actualiza con su notificación.
- Un doble envío del formulario no devuelve dos veces (clave de idempotencia
  por pago, monto ya devuelto y monto, y control del monto devuelto que se
  vio en pantalla).

---

## 5. Seguridad y privacidad

- **Credenciales solo en el entorno**: `MP_ACCESS_TOKEN` y
  `MP_WEBHOOK_SECRET` vienen del `.env` (que no se versiona). Los mensajes de
  error de configuración nunca los muestran, y el filtro de logging los tapa
  en todos los handlers. Los errores de MP se loguean solo con el código
  HTTP y un texto corto, sin headers ni body. El único módulo que toca el SDK
  es `pagos/mp.py` (timeout de 10 s, 1 reintento).
- **Firma del webhook** (`pagos/firma.py`): HMAC-SHA256 con
  `MP_WEBHOOK_SECRET` del manifest `id:<data.id>;request-id:<x-request-id>;ts:<ts>;`
  (`data.id` de la query string, en minúsculas; las partes ausentes se
  omiten), comparado en tiempo constante contra el `v1` del header
  `x-signature`. El `ts` (en segundos o milisegundos) tiene que estar a no
  más de `MP_WEBHOOK_TOLERANCIA_SEGUNDOS` de la hora del servidor, en
  cualquier dirección: evita reenvíos de notificaciones capturadas. Sin
  firma válida → 401 y no se lee nada más.
- **Nunca se confía en el body**: del cuerpo solo se toma el tipo. El estado
  del pago **siempre se consulta a MP** (`GET` del pago por `data.id`) antes
  de tomar locks; se descarta si MP devuelve otro id. Se exige que monto y
  moneda coincidan con el `Pago`. El turno se encuentra por el `uuid`
  (`external_reference`), no por el id correlativo. Las notificaciones
  repetidas o viejas (`date_last_updated` anterior) no cambian nada.
- **Las back_urls no deciden nada**: `/pagos/retorno/...` solo muestra un
  mensaje que no afirma nada del pago; ignora a propósito los parámetros que
  agrega MP (se pueden falsificar). Lo que vale es el webhook.
- **Redirect seguro**: solo se redirige al `init_point` si es https y de
  `mercadopago.com.ar`, `mercadopago.com` o `mercadolibre.com` (o
  subdominios).
- **Qué se guarda**: ids de MP (preferencia, pago), el `init_point`, estado,
  `status_detail`, montos, moneda, fechas y el historial de eventos (sin
  datos personales ni de tarjeta). **No** se guarda el payload de MP, ni el
  email, nombre o datos de tarjeta de quien paga. A MP no se le manda payer
  ni nada clínico: título genérico y `metadata` con el id interno del pago.
- **Link de pago con token**: `/pagos/pagar/<uuid>/<token>/` lleva un token
  firmado (Django `signing`, con `SECRET_KEY`) del id y el uuid del turno,
  válido **3 días**. Viaja en la URL, así que queda en el historial del
  navegador y en los logs de acceso (la consola del `runserver`, un proxy,
  el túnel). Solo da acceso a la pantalla de pago de ese turno (si se puede
  pagar lo decide el estado real). La `Referrer-Policy` es `same-origin`
  (default de Django y explícita con `DEBUG=false`): la URL con el token no
  se manda como Referer a MP ni a otros sitios. Cambiar `SECRET_KEY`
  invalida todos los links.
- **Concurrencia**: todo lo que toca turnos con pagos toma locks en el mismo
  orden (psicólogo → turno → pagos) y nunca llama a MP con locks tomados.
  `mp_payment_id` es único: un pago de MP no se procesa dos veces.

---

## 6. Pasaje a producción

- [ ] Credenciales de **producción** de la cuenta real del sitio
      (`APP_USR-...`) en `MP_ACCESS_TOKEN`. `MP_PERMITIR_APP_USR_EN_PRUEBA`
      sin definir o en `false`.
- [ ] `MP_ENTORNO=produccion` (el arranque exige token y secreto, rechaza
      `TEST-` y exige `SITE_URL` https).
- [ ] `DEBUG=false`, `SITE_URL=https://<dominio>` y el dominio en
      `ALLOWED_HOSTS`. Detrás de un proxy que termina TLS,
      `SECURE_PROXY_SSL_HEADER_HTTP_X_FORWARDED_PROTO=true` solo si el proxy
      siempre sobrescribe `X-Forwarded-Proto`.
- [ ] En la aplicación de producción de MP: **Webhooks** en modo productivo
      con `https://<dominio>/pagos/webhook/`, evento **Pagos**, y su clave
      secreta en `MP_WEBHOOK_SECRET` (es distinta de la de prueba).
- [ ] `MP_STATEMENT_DESCRIPTOR` con el texto que querés en el resumen (hasta
      22 caracteres).
- [ ] Programar `reconciliar_pagos` + `limpiar_retenciones` cada 10 minutos
      ([4.1](#41-tareas-programadas)) y revisar que el log se escriba.
- [ ] `python manage.py check --deploy` sin advertencias nuevas.
- [ ] Probar el webhook sin firma (`curl.exe` de [3.5](#35-webhooks-en-mercado-pago)):
      tiene que dar 401.
- [ ] Un **pago real chico** (configurá una seña baja en un profesional de
      prueba), verificar que el turno quede Confirmado y lleguen los mails, y
      **devolverlo** desde el panel. Después volvé la configuración a la
      normal.
- [ ] Avisarle a los profesionales que configuren su **Cobro online** y su
      política de cancelación, y acordar cómo se les liquida lo cobrado
      (entra todo a la cuenta del sitio).

---

## 7. Problemas frecuentes

Solo los que produce este código. Los mensajes entre comillas son los que
aparecen en la consola o en pantalla.

**El sitio no arranca (`ImproperlyConfigured`)**

| Mensaje | Causa |
|---|---|
| `MP_ENTORNO debe ser "prueba" o "produccion".` | Valor mal escrito (sin tilde: `produccion`). |
| `Con MP_ENTORNO="prueba", MP_ACCESS_TOKEN tiene que ser una credencial de prueba (empieza con TEST-)...` | Token `APP_USR-` sin `MP_PERMITIR_APP_USR_EN_PRUEBA=true`, o token mal copiado. |
| `Con MP_ENTORNO="produccion", MP_ACCESS_TOKEN no puede ser una credencial de prueba (TEST-)...` | Quedó el token de prueba. |
| `Con MP_ENTORNO="produccion" hay que definir MP_ACCESS_TOKEN y MP_WEBHOOK_SECRET.` | Falta alguno de los dos. |
| `Con MP_ENTORNO="produccion", SITE_URL tiene que empezar con https://.` / `Con DEBUG desactivado, SITE_URL tiene que empezar con https://.` | `SITE_URL` http. |
| `MP_STATEMENT_DESCRIPTOR puede tener hasta 22 caracteres.` / `... no puede estar vacío.` | Texto del resumen inválido. |
| `PAGO_RETENCION_MINUTOS_DEFAULT debe ser 15 o más.` (o `60 o menos`, o `un número entero`) | Fuera de rango. |
| `MP_WEBHOOK_TOLERANCIA_SEGUNDOS debe ser 1 o más.` | Tolerancia inválida. |
| `MP_PERMITIR_APP_USR_EN_PRUEBA debe ser true o false.` | Valor booleano inválido. |

**Las reservas no piden pago**

- Falta `MP_ACCESS_TOKEN` o `MP_WEBHOOK_SECRET`: en la consola, "El psicólogo
  N cobra las reservas online pero Mercado Pago no está habilitado: la
  reserva sigue sin pago.".
- El profesional está en "Sin pago", o el monto da 0 (precio del turno 0 con
  "Pago total" o porcentaje).
- Turnos cargados por el profesional: nunca piden pago.

**"No pudimos iniciar el pago con Mercado Pago..." / "Mercado Pago no responde, probá en unos minutos."**

- El primero: MP rechazó la preferencia (4xx; típicamente token inválido o
  de otro entorno). En la consola: "Mercado Pago respondió 401 al crear la
  preferencia (...)". También aparece si el link devuelto no es de un dominio
  de MP ("El link de pago del pago N no es de Mercado Pago: no se
  redirige.").
- El segundo: timeout, error de red, 429 o 5xx de MP.

**El pago se aprobó pero el turno sigue "pendiente de pago"** (el webhook no llegó)

- `SITE_URL` es http: en la consola, "SITE_URL no es https: la preferencia
  del pago N va sin notification_url ni auto_return.". Usá un túnel
  ([3.4](#34-túnel-https)) y creá una reserva nueva (la preferencia de un
  pago ya creado se reutiliza tal cual).
- El túnel se cayó o cambió de URL (cloudflared rápido cambia en cada
  arranque) y `SITE_URL` / la URL del panel de MP apuntan a la vieja.
- El host del túnel no está en `ALLOWED_HOSTS`: Django responde 400
  (DisallowedHost) y en la consola aparece "Invalid HTTP_HOST header".
- En todos los casos: `python manage.py reconciliar_pagos` lo rescata
  (dentro de las 48 horas por defecto).
- Sin `auto_return` (SITE_URL http) MP no vuelve solo al sitio: el comprador
  tiene que tocar "Volver al sitio". Con https lo hace solo cuando se aprueba.

**401 en el webhook** — en la consola, "Notificación de Mercado Pago rechazada: <motivo>.":

| Motivo | Causa probable |
|---|---|
| `sin_secret` | No debería verse (sin secreto el webhook responde 503 antes). |
| `sin_firma` | La request no trae `x-signature`: no la mandó MP (un `curl`, un escaneo) o la notificación no viene firmada. Verificá que la URL esté configurada en **Webhooks** del panel de la misma aplicación del token. |
| `firma_mal_formada` | `x-signature` sin `ts` o `v1` válidos. |
| `firma_no_coincide` | `MP_WEBHOOK_SECRET` equivocado (de otra aplicación, del modo de prueba vs. productivo, regenerado en MP, o te olvidaste de reiniciar el servidor). |
| `fuera_de_tolerancia` | El reloj del servidor está desfasado más de `MP_WEBHOOK_TOLERANCIA_SEGUNDOS` (sincronizá la hora de Windows), o es una notificación reenviada vieja. |

**Otras respuestas del webhook**

| Respuesta | Causa |
|---|---|
| 503 | Cobros deshabilitados (falta token o secreto), o MP no respondió al consultar el pago (MP reintenta). |
| 400 | Cuerpo que no es JSON, o `data.id` ausente o no numérico en un aviso de pago. |
| 500 | MP rechazó la consulta del pago por otra causa que no sea 400/404 (p. ej. token revocado): "No se pudo consultar el pago N a Mercado Pago.". MP reintenta; revisá el token. |
| 200 | Procesado, repetido, viejo, de otro tipo, o pago que MP no conoce ("Mercado Pago no conoce el pago N: notificación ignorada."). |
| 405 | Request que no es POST. |

**403 CSRF ("Origin checking failed") navegando por el túnel**

Los settings no tienen `CSRF_TRUSTED_ORIGINS` y con `DEBUG=true` no confían
en `X-Forwarded-Proto`: los POST por la URL https del túnel fallan. Navegá
por `http://127.0.0.1:8000` ([3.4](#34-túnel-https)).

**Devoluciones**

- "Los cobros con Mercado Pago están deshabilitados en este sitio, así que no
  se puede devolver por Mercado Pago.": falta token o secreto.
- "Mercado Pago rechazó la devolución y no se devolvió nada...": MP respondió
  4xx o no aprobó el reembolso (p. ej. saldo insuficiente en la cuenta del
  sitio). Revisalo en MP; si hace falta, devolvé por otro medio y usá
  "Marcar como devuelto" (solo para pagos "A devolver").
- "El pago cambió mientras tanto...": otra devolución o una notificación de
  MP llegó entre que abriste la página y enviaste; recargá y revisá.
- "Este pago no tiene un cobro de Mercado Pago asociado...": el pago nunca
  tuvo un pago de MP (p. ej. "Pendiente" o "Vencido" sin pagar).

**`reconciliar_pagos`**

- `CommandError: Los cobros con Mercado Pago están deshabilitados.`
- "No se pudieron buscar los pagos del turno N.": error de MP para ese turno;
  sigue con el resto y lo reintenta en la próxima corrida.

**La pantalla de pago da 404**

El link firmado tiene más de 3 días o está cortado, o el paciente logueado
no es el dueño del turno. Para no revelar si el turno existe, todos esos
casos son 404.

**"El auto_return con back_urls http"**

MP rechaza una preferencia con `auto_return` y back_urls http; el código no
la produce: con `SITE_URL` http no manda `auto_return`.
