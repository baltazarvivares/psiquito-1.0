# Privacidad y datos personales (Ley 25.326)

Qué hace Psiquito con los datos personales, cómo funcionan el consentimiento,
"Descargar mis datos" y la baja de cuentas, y cómo responder un pedido que
llega por mail.

> **Los textos de `/privacidad/` y `/terminos/` son BORRADORES** escritos
> para que los revise un abogado antes de publicar el sitio. Ver el
> checklist de [DESPLIEGUE.md](DESPLIEGUE.md#16-checklist-final). El aviso
> de borrador está solo en un comentario de las plantillas
> (`usuarios/templates/usuarios/privacidad.html` y `terminos.html`), no en
> la página pública.

Código: app `usuarios` (`legal.py`, `middleware.py`, `exportacion.py`,
`bajas.py`, `models.py`, `config.py`); notas clínicas, app `historia` (ver
[sección 6](#6-notas-clínicas-app-historia)).

---

## 1. Datos del responsable y versiones de los textos

Los datos del responsable de la base de datos **no están en el código**:
vienen del `.env` (ver `.env.example`).

| Variable | Qué es |
|---|---|
| `LEGAL_RESPONSABLE_NOMBRE` | Nombre y apellido o razón social. |
| `LEGAL_RESPONSABLE_CUIT` | CUIT (11 dígitos, con o sin guiones; se muestra `XX-XXXXXXXX-X`). Uno mal formado no deja arrancar. |
| `LEGAL_RESPONSABLE_DOMICILIO` | Domicilio legal. |
| `LEGAL_CONTACTO_EMAIL` | Mail donde se ejercen los derechos de acceso, rectificación y supresión. Uno inválido no deja arrancar. |

Si falta alguno, las páginas muestran `[completar]` y, en producción
(`DEBUG=false`), al arrancar se emite un warning
(`DatosLegalesIncompletosWarning`) con los **nombres** de las variables que
faltan. No impide arrancar.

Cada texto tiene una versión y una fecha de vigencia en
`psiquito/settings.py` (no son variables de entorno: cambian junto con el
texto, en el mismo commit):

```python
LEGAL_VERSION_PRIVACIDAD = "1.0"
LEGAL_VIGENCIA_PRIVACIDAD = "2026-12-18"
LEGAL_VERSION_TERMINOS = "1.0"
LEGAL_VIGENCIA_TERMINOS = "2026-12-18"
```

**Al cambiar un texto**: subí su versión y su fecha. Desde el deploy, cada
usuario que entre va a tener que aceptar la versión nueva (ver 2.2).

Los términos leen de settings la comisión de cada plan
(`PLAN_GRATIS_COMISION_PORCENTAJE`, `PLAN_PRO_COMISION_PORCENTAJE`), el
máximo de pacientes del plan Gratis y el precio del Pro: si cambian esos
valores, los términos cambian solos; evaluá si eso amerita subir la versión.

---

## 2. Consentimiento

### 2.1 Dónde se pide

Casilla obligatoria, **nunca premarcada**, con links a los dos textos (se
abren en otra pestaña), en cada flujo que crea una cuenta:

| Flujo | Dónde | Origen registrado |
|---|---|---|
| Registro de profesional | `/register/` | `registro` |
| Reserva online sin sesión | Paso 3 ("Confirmá tu turno"); la cuenta se crea después, al confirmar desde el mail | `reserva_publica` |
| Paciente creado por el profesional ("Agregar paciente", turno o serie con paciente nuevo) | Al crear la contraseña desde el link de la invitación (solo si la cuenta no tiene contraseña usable y no aceptó la versión vigente) | `invitacion` |
| Versión nueva de los textos | `/aceptar-condiciones/` (middleware) | `reaceptacion` |

En la reserva sin sesión la casilla se pide en el paso 3 para todos los
mails (con o sin cuenta: la pantalla nunca revela si un mail tiene cuenta).
Las versiones aceptadas quedan en la retención
(`Turno.reserva_version_privacidad` / `reserva_version_terminos`) y, si al
confirmar se crea la cuenta, pasan a ser su primera `AceptacionLegal` con la
fecha de la reserva. Se vacían al confirmar, como el resto de los datos de
la reserva. Un paciente que reserva con su sesión iniciada no ve la casilla.

### 2.2 Historial y versiones nuevas

`usuarios.AceptacionLegal`: una fila por aceptación (cuenta, versión de cada
texto, fecha, origen). Es historial: nunca se pisa.

`usuarios.middleware.AceptacionLegalMiddleware`: a quien inició sesión y no
aceptó las versiones vigentes (una cuenta anterior a los textos, o los
textos cambiaron) lo manda a `/aceptar-condiciones/`, **sin ejecutar** lo
que pidió. En GET/HEAD, con `?next=` a esa URL; en un POST (u otro método),
sin `next` a la URL del POST (no se repite por GET): a lo sumo `next` al
Referer, si es del propio sitio. La versión aceptada se recuerda en la
sesión (no consulta la base en cada request). Compara por nombre de vista
(`process_view`), sin `reverse()` por request.
**No se aplica** a: logout, `/privacidad/`, `/terminos/`, la página de
aceptación, "Descargar mis datos" y la baja (los derechos de acceso y
supresión no dependen de aceptar textos nuevos), la página de "cuenta dada
de baja", los estáticos, el webhook de Mercado Pago, el callback OAuth de la
vinculación con Mercado Pago (`pagos:mp_callback`: el `code` es de un solo
uso), `/admin/` y `/panel-admin/`. Los links de los mails (verificar una
reserva, responder un turno, pagar) no están exentos: son GET, así que con
sesión y sin aceptar pasan por la aceptación y vuelven al mismo link.

`LEGAL_PEDIR_ACEPTACION` (settings) lo apaga **solo al correr los tests**
(los usuarios de prueba no tienen aceptaciones); los tests del middleware
lo prenden con `override_settings`.

**Al deployar esta versión por primera vez**, todas las cuentas existentes
van a tener que aceptar los textos al entrar.

---

## 3. Descargar mis datos (derecho de acceso, art. 14)

En **Mi cuenta** (`/mi-cuenta/`, link en el pie de todas las páginas, en
"Mi perfil" y en "Mis turnos"): botón "Descargar mis datos" (POST) que
devuelve un JSON (`mis-datos-psiquito-AAAAMMDD.json`) con:

- la cuenta: mail, nombre, apellido, DNI, género, teléfono, alta, último
  ingreso;
- las aceptaciones legales;
- paciente: fecha de nacimiento, sus profesionales, la obra social que le
  asignó cada uno, sus turnos y sus pagos (monto, estado, fechas y número de
  operación de MP, que figura en su comprobante);
- profesional: matrícula, link de la agenda, duración y precio, horarios,
  días bloqueados (con su motivo), obras sociales, series, configuración de
  cobro, cuenta de MP (solo si está vinculada, desde cuándo y los últimos 4
  dígitos), suscripciones Pro, sus turnos y sus pagos (con la comisión).

**Nunca** incluye: contraseña (ni su hash), tokens de Mercado Pago, ids de
preferencia, links de pago, la cuenta cobradora, ni datos de otras cuentas.

**Notas clínicas**: nunca su texto. El paciente recibe, por cada profesional
que le escribió notas, solo la cantidad y el aviso "Tu profesional (X)
registró N notas clínicas. Para pedir una copia, contactalo/a." (la copia
de la historia clínica la entrega el profesional, que es el responsable).
El profesional recibe solo cuántas notas escribió y de cuántos pacientes, y
la indicación de usar "Notas clínicas → Descargar todas las notas": son
datos de salud de sus pacientes, no datos de su cuenta.

**Decisión sobre los pacientes en la exportación del profesional**: sus
turnos van con el **nombre y apellido** del paciente, porque son registros
de su propia agenda (ya los ve en su panel y en el CSV de "Análisis") y sin
el nombre el registro no sirve. **No** van el mail, el DNI ni el teléfono de
los pacientes: son datos de ellos, no del profesional, y no hacen falta para
entender el registro (minimización).

Límite: una exportación por cuenta cada 10 minutos
(`usuarios.exportacion.INTERVALO_EXPORTACION`, filas `ExportacionDatos`).

Rectificación: el profesional corrige sus datos en "Mi perfil". El paciente
no tiene pantalla propia para eso: se lo pide a su profesional o escribe al
`LEGAL_CONTACTO_EMAIL` (ver 5).

---

## 4. Baja de cuenta (derecho de supresión, art. 16)

Desde **Mi cuenta → Dar de baja mi cuenta** (`/mi-cuenta/baja/`): la
página explica qué pasa, lista lo que impide la baja (si hay algo) y pide
**la contraseña** y una **casilla de confirmación** ("es definitiva"). Al
terminar: logout y `/cuenta-dada-de-baja/`. Con 5 contraseñas incorrectas
en una hora (`usuarios.IntentoBajaFallido`, `bajas.MAX_INTENTOS_BAJA`) ya ni
se prueba la contraseña hasta que pase la hora (status 429).

La cuenta **no se borra**: se **anonimiza**. Sus turnos y pagos son también
registros del profesional y de la contabilidad (y `Pago` y `Suscripcion`
son `PROTECT`), así que se conservan sin datos que identifiquen a la
persona. Código: `usuarios.bajas.dar_de_baja`.

### 4.1 Cuándo no se puede (`motivos_baja`)

Paciente:

- turnos próximos pendientes o confirmados (los cancelados no cuentan) o una
  serie activa;
- una reserva esperando el pago con la retención vigente;
- pagos de MP pendientes (con preferencia creada) o en proceso;
- pagos "A devolver".

Profesional:

- turnos próximos pendientes o confirmados, o series activas;
- reservas en curso (por verificar o esperando el pago, vigentes);
- pagos en curso o "A devolver";
- una cuenta de MP que todavía no se puede desvincular
  (`pagos.cuentas.motivo_no_desvinculable`: por ejemplo, pagos aprobados de
  turnos que no pasaron, que solo esa cuenta puede devolver).

Además: una cuenta ya dada de baja, o la del administrador (staff,
superusuario o `ADMIN_EMAIL`), no se pueden dar de baja.

La **suscripción Pro** vigente no impide la baja: se cancela **antes** con
`planes.services.cancelar_suscripcion` (llama a Mercado Pago, fuera de
cualquier transacción). Si MP no la puede cancelar, no hay baja y se avisa.
Solo se llama a MP si no hay ningún otro impedimento. Si se canceló y
después la revisión bajo el lock rechaza la baja (algo cambió en el medio),
el primer mensaje dice que la suscripción **ya fue cancelada** (no se
deshace) y siguen los motivos.

### 4.2 Qué se anonimiza y qué se conserva

Todo en una transacción, con el lock del profesional (el mismo que toman las
reservas, así no entra un turno nuevo en el medio) y el de la fila de
`Persona`; un paciente, solo el de su fila. Bajo el lock se revisan otra vez
las reglas.

Carrera reserva/baja de un paciente: todo camino que le da a una cuenta
**existente** un turno, una serie, una retención o le mueve un turno
(`guardar_turno_con_paciente`, `crear_serie`, la reserva online con sesión,
`reservar_turno_publico` y `confirmar_retencion` cuando el mail ya tiene
cuenta, `reprogramar_turno_paciente`, reactivar un turno futuro) toma el lock
de esa `Persona` (`turnos.services.bloquear_paciente_activo`) **después** del
del profesional y **antes** de las filas de turnos, y rechaza la cuenta dada
de baja o inactiva. Orden único: profesional → persona → turnos/series/pagos.
La baja del paciente toma solo su persona (y después sus turnos), así que no
hay ciclo: o la baja espera y ve el turno nuevo al revisar las reglas, o la
reserva espera y ve la cuenta anonimizada. (Un ciclo solo sería posible si
dos profesionales se agendan turnos **el uno al otro como pacientes** en el
mismo instante; PostgreSQL lo detecta y aborta uno.) Confirmar un turno ya
existente, cobrarlo o pagarlo no lo necesita: un turno futuro activo ya
impide la baja (`motivos_baja`).

| Modelo | Qué pasa | Por qué |
|---|---|---|
| `Persona` | `first_name`, `last_name`, `genero`, `telefono` vacíos; `dni` NULL; `email` = `baja-<id>@invalid` (único; `invalid` sin punto no pasa la validación de los formularios, así nadie puede registrarlo); `username` = `baja.<id>` (con punto: el generador de usernames nunca lo produce); contraseña inutilizable; `is_active`, `is_staff`, `is_superuser` en False; `last_login` NULL; grupos y permisos vacíos; `dado_de_baja_en` = ahora. | Datos personales y acceso. El mail original queda **libre** para registrarse de nuevo. |
| `Paciente` | `fechaNacimiento`, `obraSocial` y `aporte` NULL. | Datos personales. |
| `FichaPaciente` del paciente | Las **sin notas clínicas** se borran (la obra social que le puso cada profesional). Las **con notas** se conservan: antes de anonimizar se copian en la ficha `baja_nombre`, `baja_apellido`, `baja_dni`, `baja_fecha_nacimiento` y `paciente_dado_de_baja_en`, y se vacían su obra social y la fecha de invitación (`historia.services.conservar_historias_del_paciente`). | La historia clínica se conserva 10 años (Ley 26.529, art. 18); el resto no tiene valor para los registros. |
| `FichaPaciente` del profesional, `NotaClinica`, `AgregadoNota` | Se borran **todas**, también las fichas conservadas de pacientes dados de baja: primero las notas, explícitamente (los agregados caen por CASCADE), y después las fichas (`NotaClinica.ficha` es PROTECT). Si la baja la pide el profesional y tiene notas, la página lo avisa ("se borran todas tus notas clínicas (N notas de M pacientes)"), ofrece la descarga completa (no obligatoria) y exige la casilla "Entiendo que se borran todas mis notas clínicas" (`confirmo_borrar_notas`), que se revisa junto a `motivos_baja` **antes** de cancelar la suscripción Pro en Mercado Pago y otra vez bajo el lock. Desde el panel del administrador se borran igual, sin casilla, y el `AccionAdmin` guarda cuántas notas y de cuántos pacientes (solo los números). | Decisión del usuario: la historia la lleva el profesional; sin cuenta, nadie puede verla. |
| `DescargaNotas` | **Se conservan** (profesional, fecha y si fue completa; la ficha queda NULL si se borró). | Auditoría sin contenido. |
| Cartera (`Psicologo.pacientes`) | El paciente sale de todas; el profesional se queda sin pacientes. Las **cuentas de los pacientes** de un profesional dado de baja **se conservan**. | No contar para límites, no ofrecer acciones sobre una cuenta anonimizada. |
| `Serie` | Quedan inactivas (no generan más turnos). | — |
| `Turno` | **Se conservan** (fecha, hora, estado, precio, profesional y paciente). Se vacían los `reserva_*` (mail, nombre, apellido, teléfono, IP, versiones). Las reservas "por verificar" del paciente (con su cuenta o su mail) y las vencidas del profesional se borran. | Registro del profesional y contable. |
| `Pago`, `EventoPago` | **Se conservan** (estados, montos, origen, fechas). Del `EventoPago.detalle` se borra el **texto libre** que escribió el profesional (después de "Devuelto por fuera de Mercado Pago:" o "Revisado por el profesional."): queda el prefijo + "[texto eliminado por baja]" (`pagos.services.borrar_textos_libres_de_eventos`), en la baja del paciente (eventos de sus pagos) y en la del profesional (todos los suyos). Los textos del sistema (p. ej. el id del reembolso de MP) quedan. | Contable; `PROTECT`. El texto libre puede nombrar al paciente. |
| `Psicologo` | `matricula` vacía; `matricula_clave` = `BAJA-<id>` (no choca con ninguna real); `slug` nuevo aleatorio. La agenda pública da 404 (cuenta inactiva). | Datos personales y agenda. |
| `Horario`, `Bloqueo`, `ObraSocialProfesional`, `AltaPaciente`, `ReenvioInvitacion` | Se borran (el motivo de un bloqueo es texto libre). | Sin valor después de la baja. |
| `CuentaMercadoPago` | Se borra con `pagos.cuentas.desvincular` (sus reglas; la configuración de cobro pasa a "sin pago"). | Tokens. |
| `ConfiguracionCobro`, `AjustePlan`, `Suscripcion`, `EventoSuscripcion` | **Se conservan** (la política de cancelación es la que rigió los pagos pasados; la suscripción es historial de cobro, `PROTECT`). | Contable / disputas. |
| `EnvioVerificacionReserva` | Se borran los del mail de la cuenta. | Dato personal (mail). |
| `ExportacionDatos` | Se borran. | — |
| `AceptacionLegal` | **Se conserva**. | Prueba del consentimiento; no tiene datos personales (apunta a la cuenta anonimizada). |
| `IntentoBajaFallido` | Se borran. | — |
| `AccionAdmin` | **Se conservan** sin cambios: su `detalle` lo arma siempre el sistema (fechas, porcentajes, límites), nunca es texto libre. | Historial del panel. |
| Sesiones | **No se borran filas**: dejan de servir al instante (la cuenta queda inactiva y con otro hash de contraseña, y `ModelBackend.get_user` las rechaza en el próximo request). La sesión desde la que se hizo la baja se cierra (logout). Las filas de `django_session` las borra `manage.py clearsessions` cuando vencen (cron diario, `deploy/cron/psiquito` y DESPLIEGUE.md paso 12). | Cerrar el acceso sin recorrer todas las sesiones del sitio. |

Se registra un `usuarios.BajaCuenta` (cuenta, tipo, origen, admin, fecha;
sin datos personales) y, si la hizo el administrador sobre un profesional,
un `AccionAdmin` "Dar de baja la cuenta" en su historial.

**Aviso por mail**: después del commit se le manda un mail al **mail
original** de la cuenta (guardado antes de anonimizar) avisando la baja. Si
falla, se loguea solo el tipo de error (sin el mail ni el traceback) y nunca
da error en la respuesta: la baja ya quedó hecha.

**Ningún mail a cuentas dadas de baja**: todos los puntos de envío
(`turnos.notificaciones._enviar`, que usan también pagos;
`planes.notificaciones._enviar`; el aviso de baja; "Olvidé mi contraseña")
saltean los destinatarios `...@invalid` (`turnos.models.es_email_de_baja`).

Cómo se ve después: en el panel del profesional, "Paciente dado de baja"
(sin mail, DNI ni teléfono) en sus turnos, pagos, pacientes y series; para
los pacientes de un profesional dado de baja, "Profesional dado de baja" en
sus turnos pasados; en el panel del administrador, "Profesional dado de
baja" con un aviso en la ficha y sin las acciones del plan.

**Copias de seguridad**: la baja no toca los backups. La cuenta desaparece
de ellos cuando vencen las copias anteriores a la baja (ciclo de vida del
bucket, DESPLIEGUE.md sección 3.1). Si restaurás un backup, revisá
`usuarios.BajaCuenta` posteriores a la copia y repetí esas bajas.

---

## 5. Pedidos por mail (`LEGAL_CONTACTO_EMAIL`)

Plazos de la Ley 25.326: **acceso**, 10 días corridos (art. 14); **rectificación
y supresión**, 5 días hábiles (art. 16). El acceso es gratuito cada 6 meses
salvo interés legítimo.

Antes de actuar, verificá que el pedido venga **del mail de la cuenta** (o
pedí que acredite su identidad). No confirmes ni niegues a un tercero si un
mail tiene cuenta o es paciente de alguien.

- **Acceso**: pedile que use "Descargar mis datos" desde su cuenta. Si no
  puede entrar, que pida una contraseña nueva desde "¿Olvidaste tu
  contraseña?" (le llega al mail de la cuenta). Como último recurso, generá
  el archivo desde un shell del servidor:
  `python manage.py shell -c "import json; from django.core.serializers.json import DjangoJSONEncoder; from turnos.models import Persona; from usuarios.exportacion import datos_de; print(json.dumps(datos_de(Persona.objects.get(email__iexact='MAIL')), cls=DjangoJSONEncoder, ensure_ascii=False, indent=2))" > datos.json`
  y mandáselo **solo** al mail de la cuenta.
- **Rectificación**: profesionales, desde "Mi perfil". Pacientes: que se lo
  pidan a su profesional, o corregilo desde `/admin/` (Django admin) dejando
  constancia en tu casilla.
- **Supresión (baja)**: que la haga desde Mi cuenta. Si no puede entrar,
  hacela desde el **panel del administrador**:
  - `/panel-admin/bajas/` ("Bajas de cuentas", link arriba de la lista):
    mail de la cuenta + casilla de confirmación. Sirve para **pacientes y
    profesionales**.
  - O, para un profesional, desde su ficha: acción "Dar de baja la cuenta".

  Son las **mismas reglas** que desde la cuenta (si hay turnos próximos o
  pagos en curso, el panel muestra los motivos y no hace nada: pedile que
  los resuelva o resolvelos con el profesional). Queda un `BajaCuenta` con
  origen "Desde el panel de administración" y tu usuario (y, para un
  profesional, un `AccionAdmin`); la persona recibe el mail de aviso.

---

## 6. Notas clínicas (app `historia`)

Cada profesional (plan Gratis y Pro) puede escribir notas de las sesiones
de cada paciente: **datos de salud, dato sensible** (Ley 25.326, arts. 2 y
7) que forman la **historia clínica** (Ley 26.529). Psiquito actúa como
**encargado del tratamiento** (art. 25): el responsable de la historia es
el profesional. Modelos: `historia.NotaClinica` (ficha, turno opcional,
fecha de la sesión, texto cifrado, `creada_en`, `editada_en`),
`historia.AgregadoNota` (nota, texto cifrado, `creado_en`) y
`historia.DescargaNotas` (auditoría de descargas, sin contenido). Las notas
cuelgan de la `FichaPaciente` del profesional.

Decisiones (tomadas con el dueño del producto):

1. **Visibilidad**: solo el profesional de la ficha. Ni el paciente (no las
   ve en la web; "Descargar mis datos" solo trae la cantidad), ni otros
   profesionales, ni el panel `/panel-admin/`, ni el admin de Django (los
   modelos no están registrados). Una historia ajena o inexistente da 404,
   no 403, para no revelar si existe. El profesional puede descargar las
   notas de un paciente (.txt) para entregarle una copia (art. 14 de la Ley
   26.529), o todas (.zip). Cada descarga queda en `DescargaNotas`.
2. **Edición**: una nota se edita o se borra durante
   `NOTAS_EDICION_HORAS` (default 24, variable opcional del .env, entre 1 y
   72) desde que se creó; editar no reinicia el plazo. Después queda fija:
   solo admite **agregados**, con fecha y hora, que nunca se editan ni se
   borran. El plazo se valida en `historia.services` bajo lock (profesional
   → fila de `Persona` del paciente con `of=("self",)`, la misma que toma
   la baja → nota), no solo en la pantalla. Mientras una
   nota es editable no admite agregados (se corrige directamente), así que
   borrar una nota nunca borra agregados. La hora contra la que se compara
   el plazo se toma **después** de obtener los locks: si un pedido esperó un
   lock y mientras tanto venció el plazo, se rechaza. Los saltos de línea
   (`\r\n` del navegador) se guardan como `\n` y el límite de 20.000
   caracteres se cuenta así.
3. **Baja del paciente**: la ficha con notas se conserva con la copia de
   sus datos identificatorios (ver 4.2) y aparece en "Notas clínicas →
   Pacientes dados de baja con notas clínicas", solo lectura (ver y
   descargar; sin notas ni agregados nuevos). El paciente igual sale de la
   cartera.
4. **Baja del profesional**: se borran todas sus notas (ver 4.2). La
   descarga no es obligatoria; la página de baja lo avisa y pide la casilla.
5. **Quitar un paciente de la cartera** (`turnos.services.quitar_paciente`)
   nunca borró la `FichaPaciente`, así que no toca las notas: el paciente
   sale de la cartera y sus notas siguen en "Notas clínicas" (puede seguir
   escribiéndole notas). Una ficha fuera de la cartera **no cuenta** para el
   límite de pacientes del plan Gratis (se cuenta la cartera,
   `planes.services.pacientes_que_cuentan`). Ningún otro flujo borra
   fichas: solo las bajas (arriba). Además `NotaClinica.ficha` es
   **PROTECT**: borrar una ficha, un `Paciente` o un `Psicologo` con notas
   (shell, admin, código nuevo) falla con `ProtectedError` en vez de
   llevárselas en silencio. Borrar un turno deja la nota sin turno
   (`SET_NULL`).

**Cifrado**: Fernet/MultiFernet con la clave **NOTAS_CLAVE** (variable de
entorno; en settings queda como `NOTAS_FERNET_KEYS`, un nombre que Django
enmascara en los reportes de error), distinta de `MP_TOKENS_CLAVE` (el
arranque falla si repite una). Obligatoria con
`DEBUG=false`; en desarrollo puede faltar y las pantallas avisan que las
notas no están configuradas. Rotación: clave nueva adelante
(`nueva,vieja`), `python manage.py recifrar_notas_clinicas --dry-run`, sin
`--dry-run`, y sacar la vieja con 0 pendientes. Si un texto no se puede
descifrar, la página muestra "[No se pudo descifrar esta nota]" y se loguea
solo el modelo y el id. **Si se pierde la clave se pierden las notas**: se
respalda aparte de los backups de la base (DESPLIEGUE.md).

**Reportes de error**: las vistas que reciben el texto llevan
`sensitive_post_parameters("texto")` y los servicios
`sensitive_variables("texto")`; además el mail de 500
(`psiquito/reporte_errores.py`) nunca lleva valores del POST ni la versión
HTML con variables locales. El texto no se loguea nunca. Las páginas de
notas y las descargas van con `Cache-Control: no-store`.

---

## 7. Pendientes legales

En el checklist final de [DESPLIEGUE.md](DESPLIEGUE.md#16-checklist-final):
**inscribir la base en el Registro Nacional de Bases de Datos de la AAIP
(art. 21)**, que ahora es obligatorio porque se guardan notas clínicas
(datos de salud), con la consulta al abogado; además, si los turnos (quién
se atiende con un psicólogo y con qué frecuencia) cuentan como dato
sensible, el rol de encargado de tratamiento para las notas clínicas, y
hacer revisar los textos de `/privacidad/` y `/terminos/`. Conviene sumar a esa
consulta la transferencia internacional (el servidor está en San Pablo,
Brasil, región `sa-east-1`; la política lo informa en su sección de
transferencias, art. 12).
