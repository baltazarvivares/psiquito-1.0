# Psiquito

Turnos online para psicólogos y psicólogas de Argentina. Cada profesional
arma su agenda (horarios, bloqueos, series semanales), comparte un link
público para que sus pacientes reserven, cobra las sesiones con su propia
cuenta de Mercado Pago y lleva las notas clínicas de cada paciente, cifradas.
Hay un plan Gratis (con tope de pacientes y comisión por cobro) y un plan Pro
(suscripción mensual en pesos, precio fijado en dólares).

Hecho con Django 6.1 y PostgreSQL 18.

## Apps

| App | Qué hace |
| --- | --- |
| `turnos/` | El corazón: modelo de usuario (`Persona`), agenda del profesional, turnos, series semanales, horarios y bloqueos, cartera de pacientes y obras sociales, agenda pública con reserva en 3 pasos (con verificación por mail), reconfirmación de turnos y análisis con exportación. |
| `usuarios/` | Ingreso por email, registro, cambio y recuperación de contraseña, "Mi cuenta", textos legales (`/privacidad/`, `/terminos/`) y su aceptación, "Descargar mis datos" y baja de cuenta. |
| `pagos/` | Cobros con Mercado Pago como marketplace: cada profesional vincula su cuenta por OAuth, Checkout Pro, webhook, conciliación, devoluciones, tokens cifrados y su renovación. Ver [docs/PAGOS.md](docs/PAGOS.md). |
| `planes/` | Planes Gratis y Pro: tope de pacientes, comisión de Psiquito por plan, suscripción Pro con Mercado Pago y cotización diaria del dólar. |
| `administracion/` | Panel del único administrador del sitio (`/panel-admin/`): profesionales, planes, beneficios y comisiones. Ver [docs/ADMIN.md](docs/ADMIN.md). |
| `historia/` | Notas clínicas: cifradas con su propia clave, editables solo por un rato y después fijas con agregados, descargas, y conservación en la baja. Ver [docs/PRIVACIDAD.md](docs/PRIVACIDAD.md). |

`psiquito/` tiene los settings, las URLs y el reporte de errores; `templates/`
las plantillas comunes (`base_panel.html`, páginas de error) y `deploy/` los
archivos del servidor (nginx, systemd, cron, backups, `deploy.sh`).

## Documentación

- [docs/DESPLIEGUE.md](docs/DESPLIEGUE.md): puesta en producción en AWS
  (EC2 con Ubuntu 24.04), paso a paso, y cómo actualizar y volver atrás.
- [docs/PAGOS.md](docs/PAGOS.md): cobros con Mercado Pago, configuración,
  pruebas en sandbox y tareas programadas.
- [docs/ADMIN.md](docs/ADMIN.md): panel del administrador.
- [docs/PRIVACIDAD.md](docs/PRIVACIDAD.md): datos personales (Ley 25.326),
  consentimiento, exportación, baja y notas clínicas.
- [.env.example](.env.example): todas las variables de entorno, comentadas.

## Requisitos

- **Python 3.12 o más nuevo.** En el servidor se usa 3.12 (el de Ubuntu
  24.04) y en desarrollo 3.14; la CI prueba los dos.
- **PostgreSQL 18.** Es obligatorio: no hay SQLite de respaldo (los pagos
  dependen de `select_for_update`). Sin `DB_NAME` y `DB_USER`, la app no
  arranca.
- Git.

Mercado Pago, el SMTP y la clave de las notas son opcionales en desarrollo:
sin ellos la app anda, con los cobros apagados, los mails impresos en la
consola y las pantallas de notas avisando que falta configurarlas.

## Puesta en marcha local

### 1. Código y entorno virtual

Windows (PowerShell):

```powershell
git clone <url-del-repo> psiquito
cd psiquito
py -3.14 -m venv venv
venv\Scripts\python.exe -m pip install --upgrade pip
venv\Scripts\python.exe -m pip install -r requirements.txt
```

Linux:

```bash
git clone <url-del-repo> psiquito
cd psiquito
python3 -m venv venv
venv/bin/python -m pip install --upgrade pip
venv/bin/python -m pip install -r requirements.txt
```

En los pasos siguientes, `python` es el del entorno virtual
(`venv\Scripts\python.exe` en Windows, `venv/bin/python` en Linux).

### 2. Base de datos

Instalá PostgreSQL 18 (en Windows, el instalador de postgresql.org; en
Linux, el repositorio oficial de PostgreSQL, como en
[docs/DESPLIEGUE.md](docs/DESPLIEGUE.md)). Después creá el rol y la base,
como superusuario (`psql -U postgres` en Windows, `sudo -u postgres psql` en
Linux):

```sql
CREATE ROLE psiquito LOGIN CREATEDB PASSWORD 'una-contraseña-local';
CREATE DATABASE psiquito OWNER psiquito;
```

`CREATEDB` hace falta para que `manage.py test` pueda crear la base de tests.

### 3. Archivo `.env`

Copiá `.env.example` como `.env` (en la raíz del proyecto, al lado de
`manage.py`) y completá por lo menos esto:

| Variable | De dónde sale |
| --- | --- |
| `SECRET_KEY` | Generala: `python -c "from django.core.management.utils import get_random_secret_key as g; print(g())"` |
| `DEBUG` | `true` en desarrollo (sin eso exige https y la clave de las notas). |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD` | El rol y la base del paso 2. `DB_HOST` y `DB_PORT` ya vienen con `127.0.0.1` y `5432`. |
| `ALLOWED_HOSTS`, `SITE_URL` | Ya vienen bien para `runserver` (`127.0.0.1`, `localhost`, `http://127.0.0.1:8000`). |

Opcionales, según lo que quieras probar:

| Variable | Para qué | De dónde sale |
| --- | --- | --- |
| `NOTAS_CLAVE` | Notas clínicas | Generala: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Tiene que ser distinta de `MP_TOKENS_CLAVE`. |
| `MP_CLIENT_ID`, `MP_CLIENT_SECRET`, `MP_WEBHOOK_SECRET` | Cobros con Mercado Pago (sandbox) | De la aplicación de Psiquito en el panel de desarrolladores de Mercado Pago: [docs/PAGOS.md](docs/PAGOS.md), sección 2.2 y 3. |
| `MP_TOKENS_CLAVE` | Cifrar los tokens de MP de cada profesional | Generala igual que `NOTAS_CLAVE` (otra distinta). |
| `EMAIL_*`, `DEFAULT_FROM_EMAIL` | Mandar mails de verdad | De tu proveedor SMTP. Sin `EMAIL_HOST_PASSWORD`, los mails se imprimen en la consola. |
| `ADMIN_EMAIL` | Panel del administrador | Tu mail; ver [docs/ADMIN.md](docs/ADMIN.md). |
| `LEGAL_*` | Datos del responsable en `/privacidad/` y `/terminos/` | Ver [docs/PRIVACIDAD.md](docs/PRIVACIDAD.md). |

Nunca subas el `.env` (está en `.gitignore`) ni pegues sus valores en un
issue, un log o un chat. El resto de las variables tiene un valor por
defecto razonable y está explicado en `.env.example`.

### 4. Migraciones, usuario y servidor

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Entrá a http://127.0.0.1:8000/. El ingreso es con email y contraseña
(también en `/admin/`). Si ya tenés datos que te importan, hacé un backup
antes de cada `migrate`:
`pg_dump -U psiquito -F c -f psiquito.dump psiquito`.

## Tests

```bash
python manage.py test                 # todo (~25 minutos)
python manage.py test pagos           # una app
python manage.py test turnos.tests.AlgunaClase.test_algo   # un test
```

- **En serie.** No uses `--parallel`: falla (necesitaría `tblib`).
- **Una sola corrida a la vez por base de tests.** Todas usan la misma base
  (`test_<DB_NAME>`) y dos corridas simultáneas se la pisan. Si necesitás
  correr dos (por ejemplo desde dos copias del proyecto), dale a cada una su
  base con `DB_TEST_NAME`:

  ```powershell
  # Windows (PowerShell)
  $env:DB_TEST_NAME = "test_psiquito_otra"; venv\Scripts\python.exe manage.py test
  ```

  ```bash
  # Linux
  DB_TEST_NAME=test_psiquito_otra venv/bin/python manage.py test
  ```

- Los tests nunca llaman a Mercado Pago ni a la API del dólar: están
  mockeados. No necesitan `SITE_URL` ni `NOTAS_CLAVE`.
- Antes de proponer un cambio, corré también
  `python manage.py check` y `python manage.py makemigrations --check --dry-run`.

### Integración continua

[.github/workflows/ci.yml](.github/workflows/ci.yml) corre en cada push y
pull request a `main`, con Python 3.12 y 3.14 contra PostgreSQL 18: instala
`requirements.txt`, corre `check`, `check --deploy` (como `deploy.sh`),
`makemigrations --check` y la suite completa. No usa ningún secreto: la
`SECRET_KEY` y la clave de las notas se generan en cada corrida y Mercado
Pago queda apagado.

## Comandos de management

Además de los de Django, la app trae estos. Casi todos aceptan `--dry-run`
para ver qué harían sin cambiar nada. En el servidor corren solos con cron
(`deploy/cron/psiquito`, horarios entre paréntesis); en desarrollo, a mano
cuando haga falta.

| Comando | Qué hace |
| --- | --- |
| `enviar_reconfirmaciones` | Manda el pedido de reconfirmación ("Confirmo" / "No puedo ir") a los pacientes con turno pendiente mañana. Los links usan `SITE_URL`. (Cada hora.) |
| `extender_series` | Genera las sesiones de las series semanales activas hasta 6 meses adelante. (Diario.) |
| `limpiar_retenciones` | Borra las retenciones vencidas de la reserva pública (con los datos de quien reservó), libera las reservas pendientes de pago vencidas y borra los registros de mails de verificación de más de 1 hora. (Cada 10 minutos.) |
| `reconciliar_pagos` | Busca en Mercado Pago los pagos de las reservas recientes sin resolver y aplica su estado (rescata notificaciones perdidas). `--horas N` cambia la antigüedad máxima. (Cada 10 minutos.) |
| `renovar_tokens_mp` | Renueva los tokens de Mercado Pago de las cuentas vinculadas que vencen en menos de 30 días. (Diario.) |
| `recifrar_tokens_mp` | Re-cifra los tokens de MP con la primera clave de `MP_TOKENS_CLAVE`, después de rotarla. (A mano.) |
| `actualizar_cotizacion_dolar` | Guarda la cotización del dólar del día para el precio en pesos del plan Pro. (Diario.) |
| `ajustar_suscripciones` | Ajusta el monto en pesos de las suscripciones Pro antes de cada cobro y las re-sincroniza con Mercado Pago. (Diario, después de la cotización.) |
| `recifrar_notas_clinicas` | Re-cifra las notas clínicas y sus agregados con la primera clave de `NOTAS_CLAVE`, después de rotarla. (A mano.) |
| `clearsessions` (de Django) | Borra las sesiones vencidas. (Diario.) |
| `habilitar_admin_panel` | Le da `is_staff` a la cuenta de `ADMIN_EMAIL` para que pueda entrar al panel del administrador. (A mano, una vez.) |

Ejemplo: `python manage.py limpiar_retenciones --dry-run`. Con
`python manage.py <comando> --help` ves todas las opciones. Más detalle de
las tareas de pagos y planes en [docs/PAGOS.md](docs/PAGOS.md), sección 4.1.

## Dependencias

- `requirements.in`: las dependencias **directas**, con los rangos que
  aceptamos. Es la referencia de qué se pidió a propósito.
- `requirements.txt`: **todas** las versiones fijas (`==`), incluidas las
  indirectas. Es lo único que se instala, en desarrollo, en la CI y en el
  servidor (`deploy/deploy.sh` lo usa tal cual).

`gunicorn` solo se instala fuera de Windows (no corre ahí); `psycopg[binary]`
trae el driver compilado, así que no hace falta `libpq` ni compilar nada.

Para actualizar:

1. Cambiá el rango en `requirements.in` si hace falta (por ejemplo, para
   pasar a Django 6.2).
2. En un entorno virtual nuevo y vacío, instalá desde `requirements.in` y
   mirá qué quedó:

   ```bash
   python -m venv /tmp/venv-nuevo
   /tmp/venv-nuevo/bin/python -m pip install -r requirements.in
   /tmp/venv-nuevo/bin/python -m pip freeze
   ```

   (En Windows gunicorn no aparece: tomá su versión de
   `pip index versions gunicorn`, dentro del rango de `requirements.in`, y
   revisá sus dependencias en PyPI.)
3. Pasá las versiones a `requirements.txt`, respetando las secciones
   (directas e indirectas) y el marcador de gunicorn. Si apareció o
   desapareció una dependencia indirecta, agregala o sacala.
4. Instalá `requirements.txt` en tu venv, corré `check`,
   `makemigrations --check --dry-run` y la suite completa. Leé las notas de
   versión de Django, mercadopago, cryptography y psycopg si cambió la
   versión menor o mayor.
5. La CI vuelve a probar todo con Python 3.12 y 3.14 en el pull request.
   Después, `deploy/deploy.sh` instala las versiones nuevas en el servidor.

Actualizá seguido las de seguridad (Django, cryptography, requests,
urllib3, certifi): las fijas no se actualizan solas.
