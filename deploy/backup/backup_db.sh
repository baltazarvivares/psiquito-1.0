#!/usr/bin/env bash
# Backup de la base de Psiquito a S3. Lo corre cron como el usuario psiquito
# (deploy/cron/psiquito); a mano:
#   sudo -u psiquito PSIQUITO_BACKUP_BUCKET=TU-BUCKET bash /srv/psiquito/app/deploy/backup/backup_db.sh
#
# - pg_dump en formato custom (-F c, comprimido) por el socket local con
#   autenticación peer: el usuario de Linux psiquito entra como el rol
#   psiquito sin contraseña (no lee el .env).
# - Verifica que el dump se pueda leer (pg_restore --list) antes de subirlo.
# - Lo sube a s3://$PSIQUITO_BACKUP_BUCKET/psiquito/db/ con cifrado del lado
#   del servidor (SSE-S3, AES256). Las credenciales son las del IAM role de
#   la instancia: NUNCA access keys en archivos.
# - Borra el dump local (también si algo falla).
# - Si algo falla, termina con error, lo deja en el log y, si se puede,
#   avisa por mail a ADMINS (con la configuración de mail de Django).
set -Eeuo pipefail
umask 077

BUCKET="${PSIQUITO_BACKUP_BUCKET:?Falta PSIQUITO_BACKUP_BUCKET (nombre del bucket de S3)}"
PREFIJO="${PSIQUITO_BACKUP_PREFIJO:-psiquito/db}"
DB_NAME="${DB_NAME:-psiquito}"
DIR_TMP="${PSIQUITO_BACKUP_DIR:-/srv/psiquito/backups}"
REGION="${AWS_REGION:-sa-east-1}"
APP_DIR="${APP_DIR:-/srv/psiquito/app}"
PYTHON="${PYTHON:-/srv/psiquito/venv/bin/python}"

fecha="$(date +%Y%m%d-%H%M%S)"
archivo="$DIR_TMP/$DB_NAME-$fecha.dump"
destino="s3://$BUCKET/$PREFIJO/$DB_NAME-$fecha.dump"

log() {
    echo "$(date -Is) backup_db: $*"
}

avisar_falla() {
    local codigo=$? linea=$1
    trap - ERR
    log "ERROR (línea $linea, código $codigo): el backup NO se completó"
    rm -f "$archivo"
    # Aviso a ADMINS sin datos sensibles. Si el mail también falla, queda el log.
    (cd "$APP_DIR" && "$PYTHON" manage.py shell -c "
from django.core.mail import mail_admins
mail_admins('Falló el backup de la base', 'El backup diario de la base a S3 falló el $fecha. Revisá /var/log/psiquito/backup_db.log en el servidor.')
") > /dev/null 2>&1 || log "tampoco se pudo mandar el aviso por mail"
    exit "$codigo"
}
trap 'avisar_falla $LINENO' ERR

mkdir -p "$DIR_TMP"
log "inicio: base $DB_NAME"
pg_dump --format=custom --no-password --dbname="$DB_NAME" --file="$archivo"
pg_restore --list "$archivo" > /dev/null
tamano="$(du -h "$archivo" | cut -f1)"
aws s3 cp "$archivo" "$destino" --sse AES256 --region "$REGION" --only-show-errors
rm -f "$archivo"
log "ok: $destino ($tamano)"
