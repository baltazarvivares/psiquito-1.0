# Despliegue en AWS (EC2 + Ubuntu)

Guía paso a paso para poner Psiquito en producción en una instancia EC2 con
Ubuntu 24.04 LTS en la región **sa-east-1 (São Paulo)**, con PostgreSQL en
el mismo servidor, gunicorn + nginx, HTTPS con Let's Encrypt, tareas
programadas con cron y backups de la base a S3. Está pensada para alguien
que nunca creó una instancia: cada paso tiene los comandos para copiar y
qué verificar antes de seguir.

Los archivos de configuración están en [`deploy/`](../deploy/):

| Archivo | Va en el servidor en |
|---|---|
| `deploy/systemd/gunicorn-psiquito.socket` y `.service` | `/etc/systemd/system/` |
| `deploy/nginx/psiquito.conf` | `/etc/nginx/sites-available/psiquito` |
| `deploy/cron/psiquito` | `/etc/cron.d/psiquito` |
| `deploy/cron/tarea.sh` | se usa desde el repo (lo llama el cron) |
| `deploy/logrotate/psiquito` | `/etc/logrotate.d/psiquito` |
| `deploy/backup/backup_db.sh` y `restaurar_db.sh` | se usan desde el repo |
| `deploy/deploy.sh` | se usa desde el repo (actualizar el sitio) |

Nombres que se usan en toda la guía (cambialos en todos lados si elegís
otros):

| Qué | Valor |
|---|---|
| Usuario de sistema que corre la app | `psiquito` (sin contraseña ni login) |
| Código | `/srv/psiquito/app` |
| Entorno virtual | `/srv/psiquito/venv` |
| Configuración | `/srv/psiquito/app/.env` (permisos 600) |
| Estáticos (`STATIC_ROOT`) | `/srv/psiquito/static` |
| Backups locales temporales | `/srv/psiquito/backups` |
| Logs de las tareas | `/var/log/psiquito/` |
| Base y rol de PostgreSQL | `psiquito` / `psiquito` |
| Dominio | `TU-DOMINIO` (p. ej. `psiquito.com.ar`) |
| Bucket de backups | `TU-BUCKET` (p. ej. `psiquito-backups-123456`) |

En los comandos, lo que empieza con `$` se escribe **en tu computadora** o
**en el servidor** según diga el paso; los bloques de configuración se
pegan tal cual, reemplazando lo que está en MAYÚSCULAS. En el servidor, el
dominio y el bucket se escriben una sola vez (paso 5.1) y los comandos los
usan como `$DOMINIO` y `$BUCKET`.

`/srv/psiquito/app` (código y `.env`) es solo del usuario `psiquito`
(permisos 750): tu usuario de administración (`ubuntu`) no puede leerlo.
Por eso los scripts del repo se corren con `sudo bash ...` (`deploy.sh`,
`restaurar_db.sh`) o como `psiquito` (`sudo -u psiquito bash ...`), nunca
con `bash ...` a secas.

Contenido:

1. [Preparativos](#1-preparativos)
2. [Crear la instancia](#2-crear-la-instancia)
3. [IAM role y bucket de backups](#3-iam-role-y-bucket-de-backups)
4. [DNS](#4-dns)
5. [Primer ingreso y sistema base](#5-primer-ingreso-y-sistema-base)
6. [PostgreSQL](#6-postgresql)
7. [Código y configuración](#7-código-y-configuración)
8. [gunicorn con systemd](#8-gunicorn-con-systemd)
9. [nginx y HTTPS (Let's Encrypt)](#9-nginx-y-https-lets-encrypt)
10. [Email en producción](#10-email-en-producción)
11. [Mercado Pago en producción](#11-mercado-pago-en-producción)
12. [Tareas programadas (cron)](#12-tareas-programadas-cron)
13. [Backups](#13-backups)
14. [Actualizar el sitio y volver atrás](#14-actualizar-el-sitio-y-volver-atrás)
15. [Monitoreo mínimo](#15-monitoreo-mínimo)
16. [Checklist final](#16-checklist-final)
17. [Costo mensual estimado](#17-costo-mensual-estimado)

---

## 1. Preparativos

1. **Cuenta de AWS**: creala en <https://aws.amazon.com/> con un mail que
   uses solo para esto. La cuenta con la que te registrás es el usuario
   **root**: puede todo, incluso cerrar la cuenta.
2. **MFA en root**: consola → menú de tu cuenta (arriba a la derecha) →
   **Security credentials** → **Assign MFA device** (una app de
   autenticación del celular). Guardá los códigos de recuperación.
3. **Usuario para el día a día** (no uses root): buscá **IAM Identity
   Center** → **Enable** → creá un usuario con tu mail y asignale el
   permission set **AdministratorAccess** sobre la cuenta. Entrás por el
   link del "AWS access portal" que te llega por mail. Activale MFA también.
   (Alternativa más simple: **IAM** → **Users** → **Create user** con acceso
   a la consola y la política `AdministratorAccess`, con MFA.) Desde acá,
   todo con ese usuario.
4. **Alerta de facturación**: **Billing and Cost Management** →
   **Budgets** → **Create budget** → plantilla **Monthly cost budget** con
   un monto (p. ej. US$ 50) y tu mail. Te avisa al 85 % y al 100 %.
5. **Región**: arriba a la derecha elegí **South America (São Paulo)
   sa-east-1**. Todo lo que sigue se crea ahí (si un recurso "desaparece",
   casi siempre es que la consola cambió de región).
6. **Dominio**: necesitás uno (p. ej. en NIC Argentina para `.com.ar`, o
   en Route 53). Lo vas a apuntar a la instancia en el paso 4.

**Verificá**: entrás a la consola con tu usuario (no root) y con MFA; el
presupuesto aparece en Budgets.

---

## 2. Crear la instancia

### 2.1 Par de claves SSH

**EC2** → **Key pairs** → **Create key pair**: nombre `psiquito`, tipo
**ED25519**, formato **.pem**. Se descarga `psiquito.pem` **una sola vez**:
guardalo bien (sin él no entrás al servidor). En tu computadora:

```bash
# Linux/macOS
chmod 400 ~/Descargas/psiquito.pem
```

En Windows (PowerShell) dejá el archivo en `C:\Users\<vos>\.ssh\` y sacale
permisos a otros usuarios:

```powershell
icacls "$env:USERPROFILE\.ssh\psiquito.pem" /inheritance:r /grant:r "$($env:USERNAME):(R)"
```

### 2.2 Security group (firewall de AWS)

**EC2** → **Security Groups** → **Create security group**, nombre
`psiquito-web`, VPC la default. Reglas de entrada (**Inbound rules**):

| Tipo | Puerto | Origen | Para qué |
|---|---|---|---|
| SSH | 22 | **My IP** | Solo vos. Si tu IP cambia, actualizá la regla. |
| HTTP | 80 | `0.0.0.0/0` (y `::/0`) | Let's Encrypt y redirección a https. |
| HTTPS | 443 | `0.0.0.0/0` (y `::/0`) | El sitio. |

**No** abras el 5432 (PostgreSQL) ni ningún otro: la base solo escucha en
el propio servidor. Salida: dejá la regla default (todo permitido).

> Alternativa sin puerto 22: **Systems Manager → Session Manager** permite
> abrir una consola en la instancia desde el navegador sin abrir SSH. Hace
> falta agregar la política `AmazonSSMManagedInstanceCore` al role del paso
> 3. Esta guía usa SSH porque es lo más directo.

### 2.3 Lanzar la instancia

**EC2** → **Instances** → **Launch instances**:

- **Name**: `psiquito`.
- **AMI**: **Ubuntu Server 24.04 LTS** (de Canonical, "Free tier eligible"
  o no, da igual). Elegí la arquitectura según el tipo de abajo: **64-bit
  (Arm)** para t4g, **64-bit (x86)** para t3.
- **Instance type**: recomendado **t4g.small** (2 vCPU Graviton/ARM, 2 GB
  de RAM). Alternativa: **t3.small** (2 vCPU Intel/x86, 2 GB).
  - Por qué 2 GB: PostgreSQL + 3 procesos de gunicorn + cron entran
    cómodos; con 1 GB (t4g.micro) anda pero justo, con swap.
  - t4g (ARM) cuesta alrededor de un 20 % menos que t3 por lo mismo.
    Todas las dependencias del proyecto tienen paquetes precompilados para
    ARM (`psycopg[binary]`, `cryptography`) y para x86, así que no hay que
    compilar nada en ninguno de los dos. Verificá que el tipo esté
    disponible en sa-east-1 al elegirlo (lo está al escribir esta guía).
  - Las t son "burstable": acumulan créditos de CPU cuando están ociosas.
    Para este uso alcanza de sobra; el modo por defecto de t4g/t3
    ("unlimited") cobra extra solo si la CPU queda alta por mucho tiempo
    (hay una alarma para eso en el paso 15).
- **Key pair**: `psiquito`.
- **Network settings** → **Edit** → **Select existing security group** →
  `psiquito-web`. **Auto-assign public IP**: Enable (después se reemplaza
  por la Elastic IP).
- **Configure storage**: **20 GiB**, tipo **gp3** (el default de 8 GiB
  queda corto con logs, paquetes y dumps). Dejá "Encrypted" activado si
  aparece (el cifrado de EBS no cuesta extra).
- **Advanced details**:
  - **Metadata version**: **V2 only (token required)** (IMDSv2: protege
    las credenciales del role de ataques SSRF). **Metadata response hop
    limit**: 1.
  - **IAM instance profile**: lo asociás en el paso 3 (se puede hacer con
    la instancia andando).
  - **Termination protection**: Enable (evita borrarla por error).

**Launch instance**.

### 2.4 Elastic IP

La IP pública común cambia si la instancia se detiene. **EC2** → **Elastic
IPs** → **Allocate Elastic IP address** → **Allocate**; después
**Actions** → **Associate Elastic IP address** → la instancia `psiquito`.
Anotá la IP (en la guía: `IP-ELASTICA`).

**Verificá**: la instancia figura **Running** con "2/2 checks passed" (tarda
unos minutos) y con la Elastic IP como "Public IPv4 address". Desde tu
computadora:

```bash
ssh -i ~/Descargas/psiquito.pem ubuntu@IP-ELASTICA
```

(En Windows: `ssh -i $env:USERPROFILE\.ssh\psiquito.pem ubuntu@IP-ELASTICA`.)
La primera vez pregunta si confiás en la huella: `yes`. Tenés que ver el
prompt `ubuntu@ip-...:~$`. Salí con `exit`.

---

## 3. IAM role y bucket de backups

### 3.1 Bucket S3

**S3** → **Create bucket** (región sa-east-1):

- **Bucket name**: único en todo AWS, p. ej. `psiquito-backups-<algo al
  azar>`. Es `TU-BUCKET`.
- **Block all public access**: activado (el default). Nunca lo saques.
- **Bucket Versioning**: **Enable**. Si alguien (o algo) pisa un backup,
  la versión anterior queda.
- **Default encryption**: **SSE-S3** (el default). El script además pide
  cifrado en cada subida.
- **Create bucket**.

Después, en el bucket:

1. **Management** → **Create lifecycle rule**, nombre `vencimiento-backups`,
   alcance **Limit the scope** con prefijo `psiquito/db/`:
   - **Expire current versions of objects**: a los **90 días**.
   - **Permanently delete noncurrent versions of objects**: a los **30
     días**.
   - **Delete expired object delete markers**: activado.

   Valores propuestos: 90 días de backups diarios alcanzan para volver
   atrás de casi cualquier problema y acotan cuánto tiempo sobreviven en
   los backups los datos que un profesional borró (datos de salud, Ley
   25.326). Los dumps de esta app son chicos (MB): pasarlos a Glacier no
   ahorra casi nada y agrega costo por transición. Si algún día pesan GB,
   sumá una transición a **Glacier Instant Retrieval** a los 30 días.
2. **Permissions** → **Bucket policy**: rechazar cualquier acceso que no
   sea por https (reemplazá `TU-BUCKET`):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Sid": "SoloHttps",
         "Effect": "Deny",
         "Principal": "*",
         "Action": "s3:*",
         "Resource": ["arn:aws:s3:::TU-BUCKET", "arn:aws:s3:::TU-BUCKET/*"],
         "Condition": {"Bool": {"aws:SecureTransport": "false"}}
       }
     ]
   }
   ```

### 3.2 Role de la instancia (sin access keys)

El servidor sube los backups con las credenciales temporales de un **IAM
role** asociado a la instancia: **nunca** crees access keys ni las
guardes en el servidor.

1. **IAM** → **Policies** → **Create policy** → pestaña **JSON** (reemplazá
   `TU-BUCKET`):

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Sid": "ListarBackups",
         "Effect": "Allow",
         "Action": "s3:ListBucket",
         "Resource": "arn:aws:s3:::TU-BUCKET",
         "Condition": {"StringLike": {"s3:prefix": ["psiquito/db/*"]}}
       },
       {
         "Sid": "SubirYBajarBackups",
         "Effect": "Allow",
         "Action": ["s3:PutObject", "s3:GetObject"],
         "Resource": "arn:aws:s3:::TU-BUCKET/psiquito/db/*"
       }
     ]
   }
   ```

   Nombre: `psiquito-backups-s3`. No incluye `s3:DeleteObject` a propósito:
   si alguien toma el servidor, no puede borrar los backups (y con el
   versionado, tampoco pisarlos sin que quede la versión anterior).
2. **IAM** → **Roles** → **Create role** → **AWS service** → **EC2** →
   adjuntá `psiquito-backups-s3` → nombre `psiquito-ec2`.
3. **EC2** → la instancia → **Actions** → **Security** → **Modify IAM
   role** → `psiquito-ec2` → **Update IAM role**.

**Verificá** (después de instalar la AWS CLI en el paso 13): `aws sts
get-caller-identity` en el servidor muestra un ARN con
`assumed-role/psiquito-ec2/...`.

---

## 4. DNS

En el panel de tu dominio (NIC Argentina delega a los DNS que elijas: los
de tu proveedor, Cloudflare en modo "solo DNS" o Route 53):

| Tipo | Nombre | Valor | TTL |
|---|---|---|---|
| A | `TU-DOMINIO` (o `@`) | `IP-ELASTICA` | 300 |
| A | `www` | `IP-ELASTICA` | 300 |

`www` es opcional: si no lo usás, sacalo también del `server_name` de nginx
y del certificado (paso 9). Si usás Cloudflare, dejá la nube **gris** (sin
proxy): con el proxy de Cloudflare adelante cambia la IP que ve nginx (ver
la nota del paso 9.4).

**Verificá** desde tu computadora (puede tardar de minutos a horas):

```bash
nslookup TU-DOMINIO
nslookup www.TU-DOMINIO
```

Las dos tienen que devolver `IP-ELASTICA`. No sigas con el paso 9 hasta que
respondan bien (Let's Encrypt necesita que el dominio apunte al servidor).

---

## 5. Primer ingreso y sistema base

Todo este paso es **en el servidor** (`ssh -i ... ubuntu@IP-ELASTICA`).

### 5.1 Actualizar el sistema y anotar el dominio y el bucket

```bash
sudo apt update && sudo apt full-upgrade -y
sudo reboot   # si actualizó el kernel; reconectate en un minuto
```

Tu dominio (sin `https://`) y el nombre del bucket del paso 3.1, una sola
vez: quedan en `~/.bashrc` y los comandos de la guía los usan como
`$DOMINIO` y `$BUCKET` (también en las próximas sesiones SSH).

```bash
read -rp "Dominio (sin https://): " DOMINIO
read -rp "Bucket de backups (paso 3.1): " BUCKET
printf 'export DOMINIO=%q\nexport BUCKET=%q\n' "$DOMINIO" "$BUCKET" >> ~/.bashrc
source ~/.bashrc
echo "Dominio: $DOMINIO · Bucket: $BUCKET"
```

**Verificá**: el `echo` muestra los dos bien escritos. Si te equivocaste,
corregí las dos últimas líneas de `~/.bashrc` (`nano ~/.bashrc`) y volvé a
hacer `source ~/.bashrc`.

### 5.2 Zona horaria y hora

Las tareas de cron usan la hora del servidor, y el webhook de Mercado Pago
rechaza firmas con el reloj desfasado:

```bash
sudo timedatectl set-timezone America/Argentina/Buenos_Aires
timedatectl
```

**Verificá**: `Time zone: America/Argentina/Buenos_Aires` y `System clock
synchronized: yes` (en EC2, chrony sincroniza con el servicio de hora de
Amazon).

### 5.3 Actualizaciones de seguridad automáticas

Ubuntu las trae instaladas; confirmá que estén activas:

```bash
sudo apt install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades   # elegí "Yes"
cat /etc/apt/apt.conf.d/20auto-upgrades
```

**Verificá**: las dos líneas terminan en `"1";`. No reinician solas: cuando
haga falta, al entrar por SSH vas a ver `*** System restart required ***`;
reiniciá en un horario tranquilo (`sudo reboot`).

### 5.4 Firewall (ufw)

Repite lo mismo que el security group (defensa en profundidad). **Primero**
permití SSH, si no te quedás afuera:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable        # responde "y"
sudo ufw status verbose
```

**Verificá**: `Status: active` con 22, 80 y 443 permitidos, y que desde otra
terminal todavía podés entrar por SSH.

### 5.5 fail2ban (opcional)

Bloquea por un rato las IP que prueban contraseñas por SSH (igual el SSH
solo acepta tu clave y tu IP, así que es un extra):

```bash
sudo apt install -y fail2ban
sudo systemctl enable --now fail2ban
sudo fail2ban-client status sshd
```

### 5.6 Swap

Con 2 GB de RAM, 2 GB de swap evitan que un pico (p. ej. `pip install` o un
`pg_dump` grande) mate procesos:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swappiness.conf
sudo sysctl --system > /dev/null
free -h
```

**Verificá**: `free -h` muestra `Swap: 2.0Gi`.

### 5.7 Paquetes y usuario de la app

```bash
sudo apt install -y python3 python3-venv python3-dev build-essential git \
    nginx certbot curl unzip
sudo adduser --system --group --home /srv/psiquito --shell /usr/sbin/nologin psiquito
sudo mkdir -p /srv/psiquito/static /srv/psiquito/backups /var/log/psiquito
sudo chown psiquito:psiquito /srv/psiquito /srv/psiquito/static /srv/psiquito/backups /var/log/psiquito
# nginx (www-data) puede atravesar /srv/psiquito y leer solo los estáticos.
sudo chmod 711 /srv/psiquito
sudo chmod 755 /srv/psiquito/static
sudo chmod 700 /srv/psiquito/backups
sudo chmod 750 /var/log/psiquito
python3 --version
```

**Verificá**: `id psiquito` existe; `python3 --version` da 3.12.x (el de
Ubuntu 24.04; Django 6.1 lo soporta). El usuario `psiquito` no tiene
contraseña ni shell: los comandos "como psiquito" se corren con
`sudo -u psiquito ...`.

> Python: en desarrollo se usa 3.14; Ubuntu 24.04 trae 3.12 y es el que
> recibe parches de seguridad de Canonical. Antes de salir a producción
> conviene correr la suite de tests una vez con 3.12 (en tu computadora o
> en una CI) para descartar diferencias.

---

## 6. PostgreSQL

### 6.1 Qué versión

Recomendado: **PostgreSQL 18 del repositorio oficial (PGDG)**, la misma
versión mayor que en desarrollo. Así un dump hecho en desarrollo se
restaura sin sorpresas en el servidor (y al revés), y se evitan
diferencias de comportamiento entre versiones. Tiene soporte hasta 2030.
La alternativa es la 16 que trae Ubuntu 24.04 (soporte hasta 2028; Django
6.1 la soporta): más simple, pero queda dos versiones atrás de desarrollo.

```bash
sudo apt install -y postgresql-common
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh   # Enter para confirmar
sudo apt install -y postgresql-18
sudo systemctl status postgresql --no-pager
```

**Verificá**: `pg_lsclusters` muestra `18 main 5432 online`.

### 6.2 Rol y base

```bash
# Generá una contraseña larga y anotala para el .env (paso 7):
openssl rand -base64 32 | tr -d '/+=' | cut -c1-32

sudo -u postgres psql
```

Dentro de `psql` (reemplazá la contraseña):

```sql
CREATE ROLE psiquito LOGIN PASSWORD 'LA-CONTRASEÑA-GENERADA';
CREATE DATABASE psiquito OWNER psiquito;
\q
```

En producción el rol **no** necesita `CREATEDB` (eso es solo para correr
los tests en desarrollo).

### 6.3 Solo local y con scram

Por defecto escucha solo en `localhost` y las contraseñas usan
`scram-sha-256`. Confirmalo:

```bash
sudo -u postgres psql -c "SHOW listen_addresses;" -c "SHOW password_encryption;"
sudo grep -vE '^\s*(#|$)' /etc/postgresql/18/main/pg_hba.conf
sudo ss -ltnp | grep 5432
```

**Verificá**:

- `listen_addresses` = `localhost` y `password_encryption` = `scram-sha-256`.
- En `pg_hba.conf`: `local all all peer` (el usuario de Linux `psiquito`
  entra como el rol `psiquito` sin contraseña: lo usan los backups) y
  `host all all 127.0.0.1/32 scram-sha-256` (Django entra por 127.0.0.1 con
  contraseña). Ninguna línea con `trust` ni con `0.0.0.0/0`.
- `ss` muestra el 5432 solo en `127.0.0.1` y `[::1]`.

Prueba de conexión como la va a hacer Django:

```bash
psql -h 127.0.0.1 -U psiquito -d psiquito -c "select 1;"   # pide la contraseña
```

---

## 7. Código y configuración

### 7.1 Deploy key de GitHub (solo lectura)

El servidor baja el código con una clave propia que solo puede **leer**
este repositorio:

```bash
sudo -u psiquito mkdir -p -m 700 /srv/psiquito/.ssh
sudo -u psiquito ssh-keygen -t ed25519 -N "" -C "deploy psiquito" -f /srv/psiquito/.ssh/id_ed25519
sudo cat /srv/psiquito/.ssh/id_ed25519.pub
```

En GitHub: el repositorio → **Settings** → **Deploy keys** → **Add deploy
key**, título `servidor aws`, pegá la clave pública y **dejá sin marcar
"Allow write access"**.

```bash
sudo -u psiquito ssh -T git@github.com
```

La primera vez muestra la huella del servidor: comparala con las que
publica GitHub (docs.github.com, "GitHub's SSH key fingerprints") y
respondé `yes`. **Verificá**: "Hi USUARIO/REPO! You've successfully
authenticated, but GitHub does not provide shell access."

### 7.2 Clonar e instalar

```bash
sudo -u psiquito git clone git@github.com:USUARIO/REPO.git /srv/psiquito/app
# Solo psiquito lee el código y el .env (ubuntu, con sudo).
sudo chmod 750 /srv/psiquito/app
sudo -u psiquito python3 -m venv /srv/psiquito/venv
sudo -u psiquito /srv/psiquito/venv/bin/pip install --upgrade pip
sudo -u psiquito /srv/psiquito/venv/bin/pip install -r /srv/psiquito/app/requirements.txt
```

**Verificá**: `sudo -u psiquito /srv/psiquito/venv/bin/pip list` incluye
Django, gunicorn, psycopg y cryptography sin errores de compilación.

### 7.3 El `.env` de producción

Generá los secretos **en el servidor** (no los copies de desarrollo):

```bash
# SECRET_KEY
sudo -u psiquito /srv/psiquito/venv/bin/python -c "from django.core.management.utils import get_random_secret_key as g; print(g())"
# MP_TOKENS_CLAVE (nueva para producción: NO la de prueba)
sudo -u psiquito /srv/psiquito/venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# NOTAS_CLAVE (otra distinta: cifra las notas clínicas)
sudo -u psiquito /srv/psiquito/venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Guardá `MP_TOKENS_CLAVE` también en un gestor de contraseñas: si se pierde,
todos los profesionales tienen que volver a vincular su cuenta de Mercado
Pago.

**`NOTAS_CLAVE` es todavía más crítica: si se pierde, se pierden todas las
notas clínicas** (son historia clínica que hay que conservar 10 años y no
hay forma de recuperarlas sin la clave). Respaldala **aparte de los backups
de la base**: en un gestor de contraseñas y en una segunda copia offline
(p. ej. impresa en un lugar seguro). **No** la guardes en el bucket S3 de
backups ni junto a los dumps: quien tenga un backup y la clave puede leer
las notas. Tiene que ser distinta de `MP_TOKENS_CLAVE` (si repite una, la
app no arranca). Sin ella, con `DEBUG=false`, la app no arranca. Para
rotarla: clave nueva adelante (`nueva,vieja`), reiniciar,
`recifrar_notas_clinicas --dry-run`, `recifrar_notas_clinicas` y sacar la
vieja cuando el `--dry-run` informe 0 pendientes (docs/PRIVACIDAD.md,
sección 6). Si restaurás un backup viejo, necesitás la clave (o las claves)
con que estaban cifradas las notas en ese momento: no saques una clave
vieja del gestor hasta que venzan los backups cifrados con ella.

Creá el archivo con permisos 600 y editalo:

```bash
sudo -u psiquito install -m 600 /dev/null /srv/psiquito/app/.env
sudo -u psiquito nano /srv/psiquito/app/.env    # nano -> Ctrl+O guarda, Ctrl+X sale
```

Contenido (las descripciones de cada variable están en
[`.env.example`](../.env.example); acá, los valores de producción):

```ini
# --- Django (obligatorias) ---
SECRET_KEY=LA-GENERADA
DEBUG=false
ALLOWED_HOSTS=TU-DOMINIO,www.TU-DOMINIO
SITE_URL=https://TU-DOMINIO
STATIC_ROOT=/srv/psiquito/static
ADMINS=Tu Nombre <tu-mail@ejemplo.com>

# --- Base de datos (obligatorias) ---
DB_NAME=psiquito
DB_USER=psiquito
DB_PASSWORD=LA-CONTRASEÑA-DEL-PASO-6
DB_HOST=127.0.0.1
DB_PORT=5432
DB_CONN_MAX_AGE=60

# --- Detrás de nginx (obligatorias con esta guía) ---
SECURE_PROXY_SSL_HEADER_HTTP_X_FORWARDED_PROTO=true
RESERVA_IP_HEADER=HTTP_X_FORWARDED_FOR
RESERVA_IP_PROXIES_CONFIABLES=1
SECURE_HSTS_SECONDS=31536000
SECURE_HSTS_PRELOAD=false

# --- Email (obligatorias para que salgan los mails; paso 10) ---
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=email-smtp.sa-east-1.amazonaws.com
EMAIL_PORT=587
EMAIL_USE_TLS=true
EMAIL_USE_SSL=false
EMAIL_HOST_USER=USUARIO-SMTP
EMAIL_HOST_PASSWORD=CONTRASEÑA-SMTP
DEFAULT_FROM_EMAIL=Psiquito <no-reply@TU-DOMINIO>
SERVER_EMAIL=Psiquito errores <no-reply@TU-DOMINIO>

# --- Mercado Pago (obligatorias con MP_ENTORNO=produccion; paso 11) ---
MP_ENTORNO=produccion
MP_CLIENT_ID=
MP_CLIENT_SECRET=
MP_WEBHOOK_SECRET=
MP_TOKENS_CLAVE=LA-GENERADA
MP_PSIQUITO_ACCESS_TOKEN=
MP_STATEMENT_DESCRIPTOR=PSIQUITO

# --- Notas clínicas (obligatoria; docs/PRIVACIDAD.md, sección 6) ---
# Respaldala aparte de los backups de la base (ver arriba).
NOTAS_CLAVE=LA-GENERADA
# Horas para editar o borrar una nota (opcional; default 24).
# NOTAS_EDICION_HORAS=24

# --- Planes (opcionales: estos son los defaults) ---
PLAN_GRATIS_COMISION_PORCENTAJE=3
PLAN_PRO_COMISION_PORCENTAJE=0
PLAN_GRATIS_MAX_PACIENTES=15
PLAN_PRO_PRECIO_USD=10
PLAN_PRO_DOLAR_CASA=oficial

# --- Panel del administrador (docs/ADMIN.md) ---
ADMIN_EMAIL=tu-mail-de-admin@ejemplo.com

# --- Textos legales (docs/PRIVACIDAD.md) ---
# Responsable de los datos en /privacidad/ y /terminos/. Si falta alguno,
# las páginas muestran "[completar]" y al arrancar se avisa en el log.
LEGAL_RESPONSABLE_NOMBRE=Nombre y apellido o razón social
LEGAL_RESPONSABLE_CUIT=20-12345678-9
LEGAL_RESPONSABLE_DOMICILIO=Calle 123, Ciudad, Provincia
LEGAL_CONTACTO_EMAIL=privacidad@tu-dominio.com.ar
```

Notas:

- `SECURE_PROXY_SSL_HEADER_HTTP_X_FORWARDED_PROTO=true` y
  `RESERVA_IP_HEADER` son seguras **solo** porque nginx sobrescribe esas
  cabeceras en cada pedido (ver `deploy/nginx/psiquito.conf`) y gunicorn no
  es accesible desde afuera (escucha en un socket unix). `RESERVA_IP_HEADER`
  es obligatoria acá: detrás del socket, `REMOTE_ADDR` no trae la IP del
  cliente y el límite de reservas por IP no funcionaría.
- `SECURE_HSTS_PRELOAD=false`: `check --deploy` va a avisar `W021`; es
  esperado. Ponelo en `true` solo cuando estés seguro de que el dominio y
  **todos** sus subdominios van a servir https para siempre (sacarse de la
  lista de precarga de los navegadores tarda meses).
- Sin `ADMINS`, nadie se entera de los errores 500. El mail trae el
  traceback, el tipo de error y el patrón de la URL
  (`/reserva/<int:id_turno>/verificar/<str:token>/`), pero no la ruta
  pedida (hay tokens en la ruta), ni los valores del formulario, la query
  string o las cookies, ni el `DETAIL` de los errores de la base (ni, en
  los `DataError`, el valor que escribió el usuario), ni los settings; del
  usuario, solo el id (`psiquito/reporte_errores.py`). Si armar ese mail
  falla, llega uno reducido con solo el patrón de la URL y el tipo de error.
- Qué avisa y qué no: todo error no capturado (500 con traceback) manda
  mail. Los **503 que la app devuelve a propósito, sin excepción**, no:
  el webhook de Mercado Pago con los cobros deshabilitados
  (`MP_HABILITADO=false`), con MP caído o sin poder verificar una
  desvinculación. MP reintenta cada notificación y cada reintento sería un
  mail (filtro `descartar_503_intencionales` en `settings.LOGGING`). Los
  **500 que el webhook devuelve a propósito** sí avisan, uno por reintento
  de MP: la cuenta de MP de un profesional ya no se puede usar, o MP
  rechazó un token (el de un profesional o el de Psiquito para las
  suscripciones Pro). Son problemas que alguien tiene que mirar: hasta que
  se resuelvan, esos pagos no se acreditan solos (`reconciliar_pagos` y
  `ajustar_suscripciones` los rescatan después). Los 503 descartados
  quedan igual en el log de acceso de nginx.
- Si todavía no tenés las credenciales de Mercado Pago de producción,
  podés arrancar con `MP_ENTORNO=prueba` y las de prueba (los cobros
  quedan en sandbox) y cambiarlas en el paso 11.

**Verificá**:

```bash
sudo ls -l /srv/psiquito/app/.env    # -rw------- 1 psiquito psiquito
```

### 7.4 Migrar, estáticos, administrador y chequeo

```bash
cd /
M="sudo -u psiquito /srv/psiquito/venv/bin/python /srv/psiquito/app/manage.py"
$M check --deploy
$M migrate
$M collectstatic --noinput
$M createsuperuser          # usuario, el mail de ADMIN_EMAIL y una contraseña fuerte
$M habilitar_admin_panel    # le da acceso a /panel-admin/ (docs/ADMIN.md)
$M actualizar_cotizacion_dolar   # primera cotización para el plan Pro
```

**Verificá**:

- `check --deploy` termina sin errores; el único aviso esperado es
  `security.W021` (HSTS preload, ver arriba).
- `migrate` termina con `OK` en cada migración.
- `ls /srv/psiquito/static/css/` muestra `turnos.css` y una copia con hash
  (`turnos.xxxxxxxxxxxx.css`) y existe `/srv/psiquito/static/staticfiles.json`.
  En producción hay que correr `collectstatic` en cada deploy (lo hace
  `deploy/deploy.sh`): las páginas apuntan a los nombres con hash.

---

## 8. gunicorn con systemd

```bash
sudo cp /srv/psiquito/app/deploy/systemd/gunicorn-psiquito.socket /etc/systemd/system/
sudo cp /srv/psiquito/app/deploy/systemd/gunicorn-psiquito.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gunicorn-psiquito.socket
sudo systemctl enable --now gunicorn-psiquito.service
sudo systemctl status gunicorn-psiquito --no-pager
```

**Verificá**:

```bash
# Le pide la página de ingreso a gunicorn directo (sin nginx):
sudo curl -s -o /dev/null -w '%{http_code}\n' --unix-socket /run/gunicorn-psiquito.sock \
    -H "Host: $DOMINIO" -H 'X-Forwarded-Proto: https' http://localhost/
```

Tiene que dar `200`. Si no, mirá los logs:

```bash
sudo journalctl -u gunicorn-psiquito -n 50 --no-pager
```

Errores típicos: `ImproperlyConfigured` (falta o está mal una variable del
`.env`: el mensaje dice cuál), `password authentication failed` (la
contraseña de la base), `DisallowedHost` (el dominio no está en
`ALLOWED_HOSTS`).

Para reiniciar después de cambiar el `.env`: `sudo systemctl restart
gunicorn-psiquito`.

---

## 9. nginx y HTTPS (Let's Encrypt)

El certificado se saca con `certbot --webroot`: certbot deja un archivo en
`/var/www/letsencrypt` y Let's Encrypt lo pide por http. No modifica la
configuración de nginx (la que está en el repo es la que queda).

### 9.1 Configuración temporal para sacar el certificado

La configuración final apunta a archivos del certificado que todavía no
existen, así que primero va una mínima solo para el desafío:

```bash
sudo mkdir -p /var/www/letsencrypt
sudo rm -f /etc/nginx/sites-enabled/default
sudo tee /etc/nginx/sites-available/psiquito-acme > /dev/null <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMINIO www.$DOMINIO;
    location /.well-known/acme-challenge/ { root /var/www/letsencrypt; }
    location / { return 404; }
}
EOF
sudo ln -s /etc/nginx/sites-available/psiquito-acme /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

(El `$DOMINIO` del bloque lo completa la shell: revisalo con `cat
/etc/nginx/sites-available/psiquito-acme`.)

### 9.2 Certificado

```bash
sudo certbot certonly --webroot -w /var/www/letsencrypt \
    -d "$DOMINIO" -d "www.$DOMINIO" \
    --email TU-MAIL --agree-tos --no-eff-email \
    --deploy-hook "systemctl reload nginx"
```

**Verificá**: "Successfully received certificate" y existen
`/etc/letsencrypt/live/TU-DOMINIO/fullchain.pem` y `privkey.pem`. El
`--deploy-hook` queda guardado: en cada renovación, nginx recarga el
certificado nuevo.

### 9.3 Configuración final

```bash
sudo rm /etc/nginx/sites-enabled/psiquito-acme /etc/nginx/sites-available/psiquito-acme
sudo cp /srv/psiquito/app/deploy/nginx/psiquito.conf /etc/nginx/sites-available/psiquito
sudo sed -i "s/TU-DOMINIO/$DOMINIO/g" /etc/nginx/sites-available/psiquito
# Página propia de nginx para 502/503/504 (deploy.sh la actualiza en cada deploy):
sudo install -D -m 644 /srv/psiquito/app/deploy/nginx/50x.html /var/www/psiquito-errores/50x.html
sudo ln -s /etc/nginx/sites-available/psiquito /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

Si no usás `www`, sacá `www.TU-DOMINIO` de los dos `server_name` antes del
`nginx -t`.

**Verificá** desde tu computadora:

```bash
curl -I http://TU-DOMINIO/                 # 301 a https://TU-DOMINIO/
curl -I https://www.TU-DOMINIO/            # 301 a https://TU-DOMINIO/
curl -I https://TU-DOMINIO/                # 200, con Strict-Transport-Security
curl -I https://TU-DOMINIO/static/css/turnos.css   # 200, Cache-Control corto
curl -I http://IP-ELASTICA/                # sin respuesta (444: host no válido)
```

Y en el navegador: `https://TU-DOMINIO` muestra la pantalla de ingreso con
el candado. Una URL que no existe muestra la página "No encontramos esta
página" de Psiquito. Para una nota de la configuración TLS, podés probar el
dominio en <https://www.ssllabs.com/ssltest/> (apuntá a A o A+).

### 9.4 Por qué las cabeceras están así

- `X-Forwarded-Proto $scheme`: nginx la **sobrescribe** siempre; Django la
  usa para saber que el pedido vino por https.
- `X-Forwarded-For $remote_addr`: nginx la **sobrescribe** con la IP que
  ve (no agrega a lo que mandó el cliente), y Django toma la última
  entrada. El cliente no puede falsear su IP para saltarse el límite de
  reservas.
- Si algún día ponés un CDN o un balanceador adelante (CloudFront, ALB,
  Cloudflare con proxy), `$remote_addr` pasa a ser la IP de ese proxy:
  hay que cambiar a `$proxy_add_x_forwarded_for` y
  `RESERVA_IP_PROXIES_CONFIABLES=2` (ver el comentario de settings.py), y
  aceptar conexiones solo desde ese proxy.

### 9.5 Renovación automática

El paquete `certbot` instala un timer que intenta renovar dos veces por día
(renueva cuando faltan menos de 30 días):

```bash
systemctl list-timers certbot.timer
sudo certbot renew --dry-run
```

**Verificá**: el timer aparece con su próxima corrida y el `--dry-run`
termina con "Congratulations, all simulated renewals succeeded".

---

## 10. Email en producción

Los mails (verificación de reservas, reconfirmaciones, recuperar
contraseña, avisos de pagos y los errores 500 a `ADMINS`) salen por SMTP.
El puerto **25** saliente de EC2 está restringido por AWS: usá **587**
(STARTTLS), que es lo que usa la configuración de la guía.

### Opción A: Amazon SES en sa-east-1 (recomendada)

1. **SES** (región sa-east-1) → **Identities** → **Create identity** →
   **Domain** → `TU-DOMINIO`, con **Easy DKIM** (RSA 2048). Te da 3
   registros CNAME: cargalos en tu DNS. Al rato la identidad queda
   **Verified**.
2. **SPF**: si en el paso 1 configurás un **custom MAIL FROM domain** (p.
   ej. `mail.TU-DOMINIO`), SES te indica un registro MX y uno TXT
   `v=spf1 include:amazonses.com ~all` para ese subdominio. Si ya tenés un
   SPF en el dominio (por otro proveedor de mail), no crees otro: agregá
   `include:amazonses.com` al existente (solo puede haber uno).
3. **DMARC**: un TXT en `_dmarc.TU-DOMINIO`, empezando en modo
   observación: `v=DMARC1; p=none; rua=mailto:tu-mail@ejemplo.com`. Cuando
   veas en los reportes que todo sale alineado, pasalo a `p=quarantine`.
4. **Salir del sandbox**: al principio SES solo manda a direcciones
   verificadas. **SES** → **Account dashboard** → **Request production
   access**: explicá que son mails transaccionales (turnos, verificación,
   recuperación de contraseña) a usuarios que los pidieron, sin
   marketing, y cómo manejás rebotes y quejas. Suele responder en un día.
5. **Credenciales SMTP**: **SES** → **SMTP settings** → **Create SMTP
   credentials**. Crea un usuario de IAM solo para mandar mails y te
   muestra **una vez** el usuario y la contraseña SMTP (no son las access
   keys de tu usuario). Van en `EMAIL_HOST_USER` y `EMAIL_HOST_PASSWORD`.
6. En el `.env`: `EMAIL_HOST=email-smtp.sa-east-1.amazonaws.com`,
   `EMAIL_PORT=587`, `EMAIL_USE_TLS=true` y `DEFAULT_FROM_EMAIL` con una
   dirección de `TU-DOMINIO` (**obligatorio** con SES: el usuario SMTP no
   es un mail). Reiniciá gunicorn.

### Opción B: un SMTP que ya tengas

Google Workspace, Zoho, el de tu hosting, etc.: `EMAIL_HOST`, `EMAIL_PORT`
(587 con `EMAIL_USE_TLS=true`, o 465 con `EMAIL_USE_SSL=true`),
`EMAIL_HOST_USER` (la casilla) y `EMAIL_HOST_PASSWORD` (en Gmail, una
**contraseña de aplicación**). Revisá que el proveedor tenga SPF y DKIM
para tu dominio; si no, los mails van a spam. Ojo con los límites diarios
de envío de las cuentas personales.

**Verificá** (con cualquiera de las dos):

```bash
cd /
sudo -u psiquito /srv/psiquito/venv/bin/python /srv/psiquito/app/manage.py sendtestemail tu-mail@ejemplo.com
sudo -u psiquito /srv/psiquito/venv/bin/python /srv/psiquito/app/manage.py sendtestemail --admins
```

Te tienen que llegar los dos (revisá spam). En Gmail, "Mostrar original"
tiene que decir `SPF: PASS`, `DKIM: PASS` y `DMARC: PASS`.

---

## 11. Mercado Pago en producción

Todo el detalle está en [docs/PAGOS.md](PAGOS.md); acá, solo lo que cambia
respecto del sandbox:

- **Aplicación de producción** (PAGOS.md, [2.2](PAGOS.md#22-aplicación-de-psiquito-en-mercado-pago)):
  redirect URI **exacta** `https://TU-DOMINIO/pagos/mercadopago/callback/`
  y `offline_access`.
- **Webhooks en modo productivo**: URL `https://TU-DOMINIO/pagos/webhook/`
  con los eventos **Pagos**, **Vinculación de aplicaciones** y **Planes y
  suscripciones**. Su clave secreta (distinta de la de prueba) va en
  `MP_WEBHOOK_SECRET`.
- En el `.env`: `MP_ENTORNO=produccion`, `MP_CLIENT_ID` y
  `MP_CLIENT_SECRET` **de producción**, `MP_TOKENS_CLAVE` nueva (paso 7.3)
  y `MP_PSIQUITO_ACCESS_TOKEN` productivo (o vacío). Con
  `MP_ENTORNO=produccion` la app no arranca si falta alguna o si
  `SITE_URL` no es https.
- Ya no hace falta túnel (cloudflared/ngrok): `SITE_URL` es el dominio.

**Verificá**: después de reiniciar gunicorn,

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST "https://$DOMINIO/pagos/webhook/"   # en el servidor
```

tiene que dar `401` (sin firma). `503` = los cobros están deshabilitados
(falta configuración). Seguí con la checklist de
[PAGOS.md, sección 7](PAGOS.md#7-pasaje-a-producción) (pago real chico y
devolución incluidos).

---

## 12. Tareas programadas (cron)

[`deploy/cron/psiquito`](../deploy/cron/psiquito) tiene todas las tareas,
con el motivo de cada horario. Resumen (hora del servidor, Argentina):

| Cuándo | Qué |
|---|---|
| Cada 10 min | `reconciliar_pagos` y **después** `limpiar_retenciones` (encadenados con `;`: la limpieza corre aunque la reconciliación falle) |
| Cada hora, a los 5 minutos (todo el día) | `enviar_reconfirmaciones` |
| 2:15 | `extender_series` |
| 3:00 | `actualizar_cotizacion_dolar` y después `ajustar_suscripciones` |
| 4:00 | `renovar_tokens_mp` |
| 4:30 | `clearsessions` (borra las sesiones vencidas; ver docs/PRIVACIDAD.md) |
| 5:15 | backup de la base a S3 (paso 13) |
| Manual | `recifrar_tokens_mp` (solo al rotar `MP_TOKENS_CLAVE`; está comentado) |

Cada comando corre con `deploy/cron/tarea.sh`: un lock (`flock`) para que
dos corridas del mismo comando no se pisen, un tiempo máximo para que una
corrida colgada no frene las siguientes, y un log por comando en
`/var/log/psiquito/<comando>.log` con fecha y código de salida.

Instalación (después del paso 13 si querés el backup activo desde el
principio; mientras tanto el backup falla y lo deja en su log):

```bash
sudo cp /srv/psiquito/app/deploy/cron/psiquito /etc/cron.d/psiquito
sudo sed -i "s/TU-BUCKET/$BUCKET/" /etc/cron.d/psiquito
sudo chown root:root /etc/cron.d/psiquito
sudo chmod 644 /etc/cron.d/psiquito
sudo cp /srv/psiquito/app/deploy/logrotate/psiquito /etc/logrotate.d/psiquito
sudo systemctl restart cron
```

**Verificá**:

```bash
# Que cron leyó el archivo (sin "bad line" ni "ORPHAN"):
sudo journalctl -u cron --since "-15 min" --no-pager | tail -n 20
# Pasados 10 minutos, que corrieron y con qué código:
sudo tail -n 5 /var/log/psiquito/reconciliar_pagos.log /var/log/psiquito/limpiar_retenciones.log
# La rotación de logs, en seco:
sudo logrotate --debug /etc/logrotate.d/psiquito
```

`reconciliar_pagos` termina con código 1 mientras Mercado Pago no esté
configurado: es esperado (la limpieza corre igual). Para correr una tarea a
mano, como lo haría cron:

```bash
sudo -u psiquito bash /srv/psiquito/app/deploy/cron/tarea.sh renovar_tokens_mp --dry-run
sudo tail /var/log/psiquito/renovar_tokens_mp.log
```

Siempre con `sudo -u psiquito`: si se corre como root, el lock de
`/run/lock/psiquito-<comando>.lock` queda de root y las corridas de cron
fallan (lo dicen en su log: "no se puede abrir el lock"; se arregla con
`sudo rm /run/lock/psiquito-<comando>.lock`).

Las tareas escriben solo ids y conteos (ningún nombre, mail ni horario de
pacientes). Los logs se rotan cada semana y se guardan 2 (hasta dos semanas;
ver 15.1).

---

## 13. Backups

### 13.1 AWS CLI v2

```bash
cd /tmp
# ARM (t4g):
curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip" -o awscliv2.zip
# x86 (t3), en lugar del anterior:
# curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o awscliv2.zip
unzip -q awscliv2.zip && sudo ./aws/install && rm -rf aws awscliv2.zip
aws --version
aws sts get-caller-identity
```

**Verificá**: `aws --version` da `aws-cli/2.x` y `get-caller-identity`
muestra `assumed-role/psiquito-ec2/...` (las credenciales vienen del role:
no se configura nada con `aws configure`).

### 13.2 Probar el backup a mano

```bash
sudo -u psiquito PSIQUITO_BACKUP_BUCKET="$BUCKET" bash /srv/psiquito/app/deploy/backup/backup_db.sh
aws s3 ls "s3://$BUCKET/psiquito/db/" --region sa-east-1
```

**Verificá**: el script termina con `backup_db: ok: s3://.../psiquito-AAAAMMDD-HHMMSS.dump`,
el archivo aparece en el listado (y en la consola de S3, con "Server-side
encryption: SSE-S3") y `/srv/psiquito/backups/` quedó vacía. Si el backup
falla, el script termina con error, lo escribe en el log y manda un mail a
`ADMINS`.

### 13.3 Probar una restauración (no te lo saltees)

Un backup que nunca se restauró no es un backup. Restauralo en una base de
prueba (nunca toca la de producción: el script solo acepta bases que
empiecen con `psiquito_restauracion` y distintas de `DB_NAME`):

```bash
sudo PSIQUITO_BACKUP_BUCKET="$BUCKET" bash /srv/psiquito/app/deploy/backup/restaurar_db.sh
```

**Verificá**: termina con los conteos de migraciones, usuarios y turnos;
compáralos con producción:

```bash
sudo -u psiquito psql -d psiquito -tc "select count(*) from django_migrations; select count(*) from turnos_persona; select count(*) from turnos_turno;"
```

Después borrá la base de prueba:

```bash
sudo -u postgres dropdb psiquito_restauracion
```

Repetí la prueba cada tanto (p. ej. una vez por mes) y después de cambios
grandes en la base.

---

## 14. Actualizar el sitio y volver atrás

### 14.1 Actualizar

Con los cambios ya en la rama `main` de GitHub:

```bash
sudo bash /srv/psiquito/app/deploy/deploy.sh
```

Va con `sudo` porque `ubuntu` no puede leer `/srv/psiquito/app`; por
dentro, git, pip, `manage.py` y `pg_dump` corren como `psiquito`, y como
root solo la copia de la página de error de nginx, el reinicio de gunicorn
y la prueba final.

Hace, en orden: `git fetch` y `pip install` de los `requirements.txt`
nuevos (antes de mover el código), `git merge --ff-only`, `check --deploy`,
**backup de la base si hay migraciones pendientes**
(`/srv/psiquito/backups/antes-de-migrar-*.dump`) y `migrate`,
`collectstatic`, reinicio de gunicorn (los pedidos esperan en el socket
durante el reinicio) y una prueba de que la app responde: si no da 2xx o
3xx, el deploy **falla**. Al final borra los `antes-de-migrar-*.dump` de
más de 14 días. Si un paso falla, se corta ahí, termina con error e
imprime los comandos para volver al commit anterior (14.2). Anota cada
deploy (commit anterior y nuevo) en `/srv/psiquito/backups/deploys.log`.

Ojo: desde que se mueve el código hasta el reinicio (segundos; más si
`migrate` tarda), el sitio **no** sigue entero con el código anterior: las
plantillas se leen del disco y un worker que se recicla importa el código
nuevo antes de que terminen `migrate` y `collectstatic`. Puede haber algún
500 aislado en ese rato (llega por mail). Los deploys con migraciones
lentas o muchos cambios de plantillas, hacelos en un horario tranquilo.

Antes de un deploy con migraciones, leé las notas de la rama (docs/ADMIN.md
y docs/PAGOS.md suelen indicar qué hace cada migración y si es reversible).

**Verificá**: el script termina con `La app responde: HTTP 200` (o 302) y
`Listo.`; entrá al sitio y revisá `sudo journalctl -u gunicorn-psiquito -n
30 --no-pager`.

### 14.2 Volver atrás el código (sin migraciones)

```bash
sudo tail -n 3 /srv/psiquito/backups/deploys.log     # el commit anterior
cd /
sudo -u psiquito git -C /srv/psiquito/app checkout COMMIT-ANTERIOR
sudo -u psiquito /srv/psiquito/venv/bin/pip install -r /srv/psiquito/app/requirements.txt
sudo -u psiquito /srv/psiquito/venv/bin/python /srv/psiquito/app/manage.py collectstatic --noinput
sudo systemctl restart gunicorn-psiquito
```

El próximo `deploy.sh` vuelve a la rama (`git checkout main`).

### 14.3 Volver atrás la base (si el deploy migró)

Dos caminos:

- **Revertir las migraciones** (si son reversibles; la documentación de la
  rama lo dice): **antes** de volver el código, con el código nuevo
  todavía puesto, `manage.py migrate <app> <última migración anterior>`, y
  después el 14.2.
- **Restaurar el dump de antes de migrar**: todo lo que se guardó desde el
  deploy (turnos, pagos) **se pierde**, así que es el último recurso:

  ```bash
  sudo systemctl stop gunicorn-psiquito.service gunicorn-psiquito.socket
  sudo mv /etc/cron.d/psiquito /root/psiquito.cron.pausado   # pausa las tareas
  cd /
  sudo -u psiquito pg_restore --clean --if-exists --no-owner --exit-on-error \
      --dbname=psiquito /srv/psiquito/backups/antes-de-migrar-AAAAMMDD-HHMMSS.dump
  # código anterior: los comandos del 14.2 (sin el restart)
  sudo mv /root/psiquito.cron.pausado /etc/cron.d/psiquito
  sudo systemctl start gunicorn-psiquito.socket gunicorn-psiquito.service
  # recuperar los pagos de Mercado Pago del período perdido:
  sudo -u psiquito bash /srv/psiquito/app/deploy/cron/tarea.sh reconciliar_pagos --horas 48
  ```

Para restaurar un backup diario de S3 en producción (p. ej. se rompió la
base), primero probalo con `restaurar_db.sh` y después hacé lo mismo de
arriba con ese archivo (bajalo con `aws s3 cp`).

---

## 15. Monitoreo mínimo

- **Errores 500**: llegan por mail a `ADMINS` (paso 7.3). Probalo una vez
  con `manage.py sendtestemail --admins`.
- **Logs**:

  ```bash
  sudo journalctl -u gunicorn-psiquito -f            # la app (y sus errores)
  sudo tail -f /var/log/nginx/psiquito.error.log     # nginx
  sudo tail -f /var/log/nginx/psiquito.access.log
  sudo ls -lt /var/log/psiquito/                     # tareas y backups
  sudo grep -h "código [1-9]" /var/log/psiquito/*.log | tail   # tareas que fallaron
  ```

  Qué guarda cada uno y cuánto tiempo: 15.1.

- **Alarmas de CloudWatch** (CloudWatch → **Alarms** → **Create alarm**,
  con un tema de **SNS** que te mande un mail; confirmá la suscripción):
  - `StatusCheckFailed_System` de la instancia ≥ 1 durante 2 minutos, con
    la acción **Recover this instance** (AWS la mueve a otro hardware).
  - `StatusCheckFailed_Instance` ≥ 1 durante 5 minutos, con **Reboot this
    instance**.
  - `CPUUtilization` > 80 % durante 15 minutos.
  - `CPUCreditBalance` < 30 (si se agotan, la instancia se pone lenta o
    cobra extra en modo unlimited).
  - **Disco**: EC2 no mide el disco por defecto. Instalá el **CloudWatch
    agent** (`amazon-cloudwatch-agent`, con la política
    `CloudWatchAgentServerPolicy` en el role `psiquito-ec2`) y alarmá
    `disk_used_percent` > 80 %. Mientras tanto, revisá `df -h /` de vez en
    cuando.
- **Que el sitio responda desde afuera**: un chequeo externo de
  disponibilidad (Route 53 health check con alarma, o un servicio gratuito
  de "uptime monitoring") contra `https://TU-DOMINIO/`.
- **Que los backups sigan saliendo**: además del mail de falla, mirá cada
  tanto que el último objeto de `s3://TU-BUCKET/psiquito/db/` sea de hoy.
- **Snapshots de EBS (opcional, recomendado)**: **EC2** → **Lifecycle
  Manager** → **Create lifecycle policy** → **EBS snapshot policy**, por
  tag (p. ej. `Backup=diario` en el volumen), una vez por día, retener 7.
  Sirve para recuperar el servidor entero; no reemplaza los dumps de la
  base (un snapshot con la base andando es "como si se cortara la luz":
  PostgreSQL se recupera, pero el dump es el backup confiable).

### 15.1 Qué se registra y cuánto se guarda

Los logs pueden tener datos personales (IPs, y en los errores algo de
contexto): se guarda lo mínimo y poco tiempo.

| Log | Qué guarda | Retención |
|---|---|---|
| `/var/log/nginx/psiquito.access.log` | IP, fecha, método, **ruta sin tokens** (los tramos de token de `pagos/pagar/`, `reserva/.../verificar/`, `turno/.../respuesta/` y `recuperar-contrasena/confirmar/` se reemplazan por `<token>`, `<uuid>`, `<id>`), **sin query string**, código, tamaño, duración y navegador. Sin Referer. | 14 días |
| `/var/log/nginx/psiquito.error.log` | Errores de nginx. **Puede** llevar la URL completa (p. ej. en un 502 anota el pedido). | 14 días |
| journal de `gunicorn-psiquito` | Errores de gunicorn y advertencias de la app. Sin accesos (gunicorn corre sin `--access-logfile`). | 2 semanas (`MaxRetentionSec=2week`, abajo) |
| `/var/log/psiquito/*.log` | Tareas programadas: ids, conteos, fecha y código de salida. | 2 semanas (`deploy/logrotate/psiquito`: `weekly`, `rotate 1`: la semana en curso más una) |
| Mail de errores 500 | Ver la nota de `ADMINS` en 7.3. | lo que guardes en tu casilla |

La política de privacidad dice que estos registros se guardan **hasta dos
semanas**: mantené todo en ese tope (o menos) y, si lo cambiás, cambiá
también el texto (`usuarios/templates/usuarios/privacidad.html`).

Los logs de nginx los rota el paquete de Ubuntu (`/etc/logrotate.d/nginx`:
`daily` y `rotate 14`, comprimidos = dos semanas). Confirmalo y, si querés
guardarlos menos (p. ej. 7 días):

```bash
cat /etc/logrotate.d/nginx
sudo sed -i 's/rotate 14/rotate 7/' /etc/logrotate.d/nginx
sudo logrotate --debug /etc/logrotate.d/nginx    # en seco
```

(Una actualización de nginx puede preguntar si conservás el archivo
modificado: respondé que sí.) El journal de Ubuntu se acota solo por
tamaño: acotalo también por tiempo (paso obligatorio, para cumplir las dos
semanas):

```bash
sudo sed -i 's/^#\?MaxRetentionSec=.*/MaxRetentionSec=2week/' /etc/systemd/journald.conf
grep MaxRetentionSec /etc/systemd/journald.conf   # tiene que decir 2week
sudo systemctl restart systemd-journald
sudo journalctl --disk-usage
```

---

## 16. Checklist final

Seguridad del servidor:

- [ ] Root de AWS con MFA y sin uso diario; tu usuario con MFA.
- [ ] Alerta de presupuesto creada.
- [ ] Security group: 22 solo desde tu IP; 80 y 443 abiertos; 5432 cerrado.
- [ ] IMDSv2 obligatorio; role `psiquito-ec2` con permiso solo al prefijo
      de backups; ninguna access key en el servidor.
- [ ] ufw activo; actualizaciones automáticas activas; swap configurada.
- [ ] PostgreSQL escuchando solo en localhost, scram, rol sin superusuario
      ni CREATEDB.
- [ ] `.env` con permisos 600, secretos generados en el servidor y
      `MP_TOKENS_CLAVE` guardada en un gestor de contraseñas.
- [ ] `NOTAS_CLAVE` generada en el servidor, distinta de `MP_TOKENS_CLAVE`,
      respaldada en un gestor de contraseñas **y** en una copia offline,
      **fuera** del bucket de backups (sin ella se pierden las notas
      clínicas).
- [ ] Bucket sin acceso público, con versionado, cifrado, ciclo de vida y
      política de solo https.

Aplicación:

- [ ] `check --deploy` sin avisos salvo `W021` (HSTS preload, decisión
      tuya).
- [ ] https con certificado válido; http redirige; `www` redirige; un Host
      cualquiera no responde; `certbot renew --dry-run` bien.
- [ ] Página 404 propia en una URL inexistente.
- [ ] Mails de prueba recibidos (SPF, DKIM y DMARC en PASS) y
      `sendtestemail --admins` recibido.
- [ ] Administrador creado, `habilitar_admin_panel` corrido y
      `/panel-admin/` accesible solo con esa cuenta.
- [ ] Cron instalado y los logs de `/var/log/psiquito/` escribiéndose.
- [ ] Backup en S3 y **una restauración probada**.
- [ ] Alarmas de CloudWatch creadas y suscripción de SNS confirmada.
- [ ] Toda la checklist de Mercado Pago:
      [PAGOS.md, sección 7](PAGOS.md#7-pasaje-a-producción).
- [ ] Variables `LEGAL_*` completas: `/privacidad/` y `/terminos/` sin
      `[completar]` y sin el aviso `DatosLegalesIncompletosWarning` en el log.
- [ ] **Obligatorio antes de lanzar: inscribir la base en el Registro Nacional de Bases de Datos de la AAIP** (Ley 25.326, art. 21). Ya no es "si corresponde": Psiquito guarda notas clínicas, que son datos de salud (dato sensible, arts. 2 y 7). Hacerlo con la consulta al abogado, que además revise si los turnos (quién se atiende con un psicólogo y con qué frecuencia) cuentan como dato sensible, el rol de encargado de tratamiento para las notas clínicas (art. 25) y los textos de /privacidad/ y /terminos/.

---

## 17. Costo mensual estimado

**Estimado, no exacto**: los precios cambian y sa-east-1 es más cara que
las regiones de EE. UU. Verificalos en la calculadora oficial
(<https://calculator.aws/>) eligiendo **South America (São Paulo)** antes de
decidir.

| Recurso | Orden de magnitud por mes |
|---|---|
| Instancia t4g.small encendida todo el mes (t3.small, algo más) | ~US$ 15 a 25 |
| Disco gp3 de 20 GiB | ~US$ 2 a 4 |
| IPv4 pública (Elastic IP asociada; AWS cobra toda IPv4 pública) | ~US$ 3 a 4 |
| S3 de backups (dumps chicos, 90 días) | menos de US$ 1 |
| Snapshots de EBS (si los activás) | ~US$ 1 a 3 |
| SES (US$ por cada mil mails, aprox. 0,10) | centavos a pocos dólares |
| Transferencia de datos saliente (sitio liviano) | pocos dólares |
| CloudWatch (algunas alarmas) | menos de US$ 1 |
| **Total aproximado** | **~US$ 25 a 40** |

Para bajar el costo de la instancia, una vez que el tamaño esté
confirmado, un **Savings Plan** o una **instancia reservada** a 1 año
ahorran del orden de 30 a 40 %.
