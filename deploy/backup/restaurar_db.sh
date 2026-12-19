#!/usr/bin/env bash
# Prueba de restauración: baja un backup de S3 y lo restaura en una base DE
# PRUEBA (nunca en la de producción). Correlo con sudo desde tu usuario de
# administración (ubuntu); /srv/psiquito/app es 750 de psiquito y ubuntu no
# puede leer el script ni el .env:
#   sudo PSIQUITO_BACKUP_BUCKET=TU-BUCKET bash /srv/psiquito/app/deploy/backup/restaurar_db.sh
#   sudo PSIQUITO_BACKUP_BUCKET=TU-BUCKET bash /srv/psiquito/app/deploy/backup/restaurar_db.sh psiquito-20270101-051500.dump
#
# Como root solo baja el archivo de S3 (con el IAM role de la instancia) y
# lee DB_NAME del .env; la base de prueba la crea y la restaura postgres
# (sudo -u postgres). No toca el código, el venv ni la base de producción.
#
# Crea (o recrea) la base psiquito_restauracion (otra con
# BASE_PRUEBA=psiquito_restauracion_algo: el nombre TIENE que empezar con
# psiquito_restauracion), restaura el dump sin dueños ni permisos y muestra
# algunos conteos para comparar con producción. Al terminar, borrala:
#   sudo -u postgres dropdb psiquito_restauracion
#
# Para restaurar sobre la base REAL (volver atrás un deploy) no uses este
# script: seguí los pasos de docs/DESPLIEGUE.md, paso 14.
set -Eeuo pipefail
umask 077

BUCKET="${PSIQUITO_BACKUP_BUCKET:?Falta PSIQUITO_BACKUP_BUCKET (nombre del bucket de S3)}"
PREFIJO="${PSIQUITO_BACKUP_PREFIJO:-psiquito/db}"
REGION="${AWS_REGION:-sa-east-1}"
BASE_PRUEBA="${BASE_PRUEBA:-psiquito_restauracion}"
ENV_PRODUCCION="${ENV_PRODUCCION:-/srv/psiquito/app/.env}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Correlo con sudo: sudo PSIQUITO_BACKUP_BUCKET=... bash $0" >&2
    exit 1
fi

# La base de prueba se borra y se recrea: solo nombres psiquito_restauracion*
# (letras minúsculas, números y _), nunca otra base del servidor.
case "$BASE_PRUEBA" in
    psiquito_restauracion|psiquito_restauracion_*) ;;
    *)
        echo "BASE_PRUEBA tiene que empezar con psiquito_restauracion (se borra y se recrea)." >&2
        exit 1
        ;;
esac
if ! [[ "$BASE_PRUEBA" =~ ^[a-z0-9_]+$ ]]; then
    echo "BASE_PRUEBA solo puede tener letras minúsculas, números y _." >&2
    exit 1
fi
# Y nunca la de producción: DB_NAME del .env (solo esa línea).
BASE_PRODUCCION="$({ sed -nE 's/^DB_NAME=[[:space:]]*//p' "$ENV_PRODUCCION" 2>/dev/null || true; } \
    | head -n 1 | tr -d "\r\"' ")"
BASE_PRODUCCION="${BASE_PRODUCCION:-psiquito}"
if [ "$BASE_PRUEBA" = "$BASE_PRODUCCION" ]; then
    echo "BASE_PRUEBA no puede ser la base de producción ($BASE_PRODUCCION)." >&2
    exit 1
fi

if [ $# -ge 1 ]; then
    nombre="$1"
else
    # El más nuevo: los nombres llevan la fecha (AAAAMMDD-HHMMSS) y se ordenan solos.
    # (aws s3 ls sale con 1 si no hay nada: se informa abajo.)
    nombre="$({ aws s3 ls "s3://$BUCKET/$PREFIJO/" --region "$REGION" || true; } \
        | awk '{print $4}' | { grep '\.dump$' || true; } | sort | tail -n 1)"
    if [ -z "$nombre" ]; then
        echo "No hay backups en s3://$BUCKET/$PREFIJO/ (o no se pudo listar: probá aws sts get-caller-identity)" >&2
        exit 1
    fi
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

echo "Bajando s3://$BUCKET/$PREFIJO/$nombre ..."
aws s3 cp "s3://$BUCKET/$PREFIJO/$nombre" "$tmp/backup.dump" --region "$REGION" --only-show-errors

echo "Recreando la base de prueba $BASE_PRUEBA ..."
sudo -u postgres dropdb --if-exists "$BASE_PRUEBA"
sudo -u postgres createdb "$BASE_PRUEBA"

echo "Restaurando ..."
# El archivo es de root (permisos 600): se le pasa a postgres por stdin.
sudo -u postgres pg_restore --no-owner --no-acl --exit-on-error \
    --dbname="$BASE_PRUEBA" < "$tmp/backup.dump"

echo "Listo. Conteos en $BASE_PRUEBA (compará con producción):"
sudo -u postgres psql --dbname="$BASE_PRUEBA" --no-psqlrc --tuples-only --command "
select 'migraciones aplicadas: ' || count(*) from django_migrations
union all select 'usuarios: ' || count(*) from turnos_persona
union all select 'turnos: ' || count(*) from turnos_turno;"
echo "Al terminar: sudo -u postgres dropdb $BASE_PRUEBA"
