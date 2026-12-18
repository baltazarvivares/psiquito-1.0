#!/usr/bin/env bash
# Actualiza Psiquito en el servidor a lo último de la rama (default main).
# Correlo con sudo desde tu usuario de administración (ubuntu):
#   sudo bash /srv/psiquito/app/deploy/deploy.sh          # rama main
#   sudo RAMA=otra-rama bash /srv/psiquito/app/deploy/deploy.sh
# (con sudo porque /srv/psiquito/app es 750 de psiquito: ubuntu no puede
# leerlo). Por dentro, todo lo que toca el código, el venv, la base y
# manage.py corre como psiquito (sudo -u psiquito); como root solo copiar la
# página de error de nginx, reiniciar gunicorn y la prueba final por el
# socket.
#
# Pasos (se puede correr de nuevo sin problema; si algo falla, se corta ahí,
# termina con error e imprime cómo volver atrás):
#   1. git fetch y pip install de los requirements NUEVOS (antes de mover el
#      código: agregar paquetes no cambia lo que corre ahora)
#   2. git merge --ff-only (nunca mezcla ni pisa cambios locales)
#   3. check --deploy (con el .env de producción)
#   4. backup de la base (pg_dump) si hay migraciones pendientes, y migrate
#   5. collectstatic
#   6. copia la página de error de nginx (deploy/nginx/50x.html), reinicio de
#      gunicorn y prueba de que responde (falla si no da 2xx/3xx)
#   7. borra los backups antes-de-migrar-*.dump de más de 14 días
# Guarda el commit anterior en /srv/psiquito/backups/deploys.log para
# volver atrás (docs/DESPLIEGUE.md, paso 14).
#
# OJO, ventana entre el paso 2 y el reinicio (normalmente segundos; más si
# migrate tarda): el sitio NO queda congelado en el código anterior. Las
# plantillas se leen del disco, así que los workers viejos ya pueden
# renderizar plantillas nuevas con código viejo, y un worker que se recicla
# (--max-requests) importa el código nuevo antes de migrate y de
# collectstatic. En ese rato puede haber algún 500 aislado (llega por mail a
# ADMINS). Si un deploy trae cambios grandes de plantillas o migraciones
# lentas, hacelo en un horario con poco uso.
#
# Todo está dentro de main() y la última línea es "main ...; exit": bash lee
# el script a medida que lo ejecuta, y el merge puede reescribir este mismo
# archivo. Así, después de main no lee nada más del archivo.
set -Eeuo pipefail

BASE=/srv/psiquito
APP="$BASE/app"
VENV="$BASE/venv"
BACKUPS="$BASE/backups"
COMO_PSIQUITO=(sudo -u psiquito -H)
MANAGE=("${COMO_PSIQUITO[@]}" "$VENV/bin/python" "$APP/manage.py")
# Commit en el que estaba el sitio antes de este deploy (para volver atrás).
ANTERIOR=""

como_volver_atras() {
    [ -n "$ANTERIOR" ] || return 0
    cat >&2 <<EOF

Para volver al código anterior ($ANTERIOR) (docs/DESPLIEGUE.md, 14.2;
si el deploy migró la base, mirá primero el 14.3):
  cd /
  sudo -u psiquito git -C $APP checkout $ANTERIOR
  sudo -u psiquito $VENV/bin/pip install -r $APP/requirements.txt
  sudo -u psiquito $VENV/bin/python $APP/manage.py collectstatic --noinput
  sudo systemctl restart gunicorn-psiquito
EOF
}

al_fallar() {
    local codigo=$? linea=$1
    trap - ERR
    echo "" >&2
    echo "ERROR: el deploy falló (línea $linea, código $codigo) y se cortó ahí." >&2
    echo "El código puede haber quedado a medias: revisá el sitio." >&2
    como_volver_atras
    exit "$codigo"
}

main() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "Correlo con sudo: sudo bash $APP/deploy/deploy.sh" >&2
        exit 1
    fi
    trap 'al_fallar $LINENO' ERR
    local rama="${RAMA:-main}"

    # Directorio neutro: el usuario psiquito no puede leer el home del admin.
    cd /
    "${COMO_PSIQUITO[@]}" mkdir -p "$BACKUPS"
    ANTERIOR="$("${COMO_PSIQUITO[@]}" git -C "$APP" rev-parse HEAD)"

    echo "==> 1/7 Descarga y dependencias (rama $rama)"
    "${COMO_PSIQUITO[@]}" git -C "$APP" fetch --prune origin
    local requirements
    requirements="$("${COMO_PSIQUITO[@]}" mktemp)"
    # Los valores van como argumentos posicionales, nunca dentro del código
    # de bash -c (una rama con comillas no puede inyectar nada).
    "${COMO_PSIQUITO[@]}" bash -c 'git -C "$1" show "origin/$2:requirements.txt" > "$3"' \
        _ "$APP" "$rama" "$requirements"
    "${COMO_PSIQUITO[@]}" "$VENV/bin/pip" install --quiet -r "$requirements"
    "${COMO_PSIQUITO[@]}" rm -f "$requirements"

    echo "==> 2/7 Código"
    "${COMO_PSIQUITO[@]}" git -C "$APP" checkout "$rama"
    "${COMO_PSIQUITO[@]}" git -C "$APP" merge --ff-only "origin/$rama"
    local nuevo
    nuevo="$("${COMO_PSIQUITO[@]}" git -C "$APP" rev-parse HEAD)"
    echo "    $ANTERIOR -> $nuevo"

    echo "==> 3/7 Chequeo de la configuración"
    "${MANAGE[@]}" check --deploy --fail-level ERROR

    echo "==> 4/7 Migraciones"
    if "${MANAGE[@]}" migrate --check > /dev/null 2>&1; then
        echo "    No hay migraciones pendientes."
    else
        "${MANAGE[@]}" showmigrations --plan | grep '^\[ \]' || true
        local dump
        dump="$BACKUPS/antes-de-migrar-$(date +%Y%m%d-%H%M%S).dump"
        local base
        base="$(nombre_base)"
        echo "    Backup de la base $base antes de migrar: $dump"
        "${COMO_PSIQUITO[@]}" bash -c 'umask 077 && pg_dump --format=custom --no-password --dbname="$1" --file="$2"' \
            _ "$base" "$dump"
        "${COMO_PSIQUITO[@]}" pg_restore --list "$dump" > /dev/null
        "${MANAGE[@]}" migrate --noinput
    fi

    echo "==> 5/7 Archivos estáticos"
    "${MANAGE[@]}" collectstatic --noinput --verbosity 0

    echo "==> 6/7 Reinicio de gunicorn"
    # Página de nginx para 502/503/504 (www-data no puede leer $APP).
    install -D -m 644 "$APP/deploy/nginx/50x.html" /var/www/psiquito-errores/50x.html
    systemctl restart gunicorn-psiquito.service
    sleep 2
    systemctl is-active --quiet gunicorn-psiquito.service
    local estado
    estado="$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 \
        --unix-socket /run/gunicorn-psiquito.sock \
        -H "X-Forwarded-Proto: https" -H "Host: $(dominio)" http://localhost/)" || true
    echo "    La app responde: HTTP $estado"
    case "$estado" in
        2??|3??) ;;
        *)
            echo "ERROR: la app no responde bien después del reinicio (HTTP $estado)." >&2
            echo "Mirá: sudo journalctl -u gunicorn-psiquito -n 50 --no-pager" >&2
            false
            ;;
    esac

    echo "==> 7/7 Limpieza de backups de antes de migrar (más de 14 días)"
    "${COMO_PSIQUITO[@]}" find "$BACKUPS" -maxdepth 1 -name 'antes-de-migrar-*.dump' \
        -mtime +14 -print -delete

    echo "$(date -Is) $ANTERIOR -> $nuevo ($rama)" | "${COMO_PSIQUITO[@]}" tee -a "$BACKUPS/deploys.log" > /dev/null
    trap - ERR
    echo "Listo."
    como_volver_atras
}

# Base de datos de producción: DB_NAME del .env (solo esa línea), leída como
# en deploy/backup/restaurar_db.sh. Sin DB_NAME falla (settings tampoco
# arranca sin ella, así que el paso 3 ya lo habría cortado).
nombre_base() {
    local base
    base="$({ sed -nE 's/^DB_NAME=[[:space:]]*//p' "$APP/.env" 2>/dev/null || true; } \
        | head -n 1 | tr -d "\r\"' ")"
    if [ -z "$base" ]; then
        echo "ERROR: no encontré DB_NAME en $APP/.env." >&2
        return 1
    fi
    echo "$base"
}

# Dominio para la prueba final: el host de SITE_URL del .env (sin leer nada más).
dominio() {
    grep -E '^SITE_URL=' "$APP/.env" | head -n 1 | sed -E 's#^SITE_URL=https?://##; s#/.*$##'
}

main "$@"; exit $?
