#!/usr/bin/env bash
# Corre un comando de manage.py desde cron (deploy/cron/psiquito):
#   bash /srv/psiquito/app/deploy/cron/tarea.sh <comando> [argumentos...]
# A mano, siempre como psiquito (nunca como root: el lock quedaría de root):
#   sudo -u psiquito bash /srv/psiquito/app/deploy/cron/tarea.sh <comando> [argumentos...]
#
# - Lock por comando (flock): si la corrida anterior sigue, esta se saltea.
# - Tiempo máximo (TIEMPO_MAX, default 30m, formato de `timeout`): una
#   corrida colgada (p. ej. esperando a una API) se corta y no bloquea las
#   siguientes. Los comandos son idempotentes: la próxima retoma.
# - Salida (stdout y stderr) a /var/log/psiquito/<comando>.log, con la
#   fecha y el código de salida de cada corrida.
# - Sale con el código del comando (0 = bien).
set -uo pipefail

APP_DIR="${APP_DIR:-/srv/psiquito/app}"
PYTHON="${PYTHON:-/srv/psiquito/venv/bin/python}"
LOG_DIR="${LOG_DIR:-/var/log/psiquito}"
TIEMPO_MAX="${TIEMPO_MAX:-30m}"

if [ $# -lt 1 ]; then
    echo "Uso: tarea.sh <comando de manage.py> [argumentos...]" >&2
    exit 2
fi
comando="$1"
shift
log="$LOG_DIR/$comando.log"

lock="/run/lock/psiquito-$comando.lock"
# Si no se puede abrir el lock (p. ej. lo creó root al correr la tarea con
# sudo sin -u psiquito), es un error, no "la corrida anterior sigue".
if ! { exec 9>"$lock"; } 2>/dev/null; then
    echo "=== $(date -Is) $comando: ERROR, no se puede abrir el lock $lock (¿lo creó otro usuario? revisá con ls -l y borralo). No se corrió." >> "$log"
    echo "tarea.sh: no se puede abrir el lock $lock" >&2
    exit 1
fi
if ! flock -n 9; then
    echo "=== $(date -Is) $comando: la corrida anterior sigue, se saltea esta" >> "$log"
    exit 0
fi

cd "$APP_DIR" || exit 1
{
    echo "=== $(date -Is) inicio: $comando $*"
    timeout --kill-after=1m "$TIEMPO_MAX" "$PYTHON" manage.py "$comando" "$@"
    codigo=$?
    if [ "$codigo" -eq 124 ]; then
        echo "=== $(date -Is) $comando: superó $TIEMPO_MAX y se cortó"
    fi
    echo "=== $(date -Is) fin: $comando (código $codigo)"
} >> "$log" 2>&1
exit "$codigo"
