#!/bin/bash
#
# Присмотр за машиной Codex Lab: раз в 5 минут (cron пользователя deploy,
# ставит release.sh) — жива ли машина, и итог в Healthchecks.io.
#
#   watch.sh web|admin
#
# Машина сайта (web):
# - сайт отвечает на /api/health с ролью web;
# - Caddy жив (служебный адрес 127.0.0.1:2019);
# - машина админки отвечает по частной сети (/api/health, роль admin) —
#   её видно и отсюда: если машина админки легла целиком, её собственный
#   сигнал просто не придёт, а этот скажет, что именно не так;
# Машина админки (admin):
# - админка отвечает на /api/health с ролью admin;
# - бот включён, если в настройках есть BOT_TOKEN («bot»: true в ответе);
# - база принимает соединения (pg_isready);
# Обе:
# - диск заполнен не больше чем на WATCH_DISK_MAX % (80).
#
# Сигнал — HC_PING_WATCH из /opt/codexlab/env/watch.env (кладёт кнопка
# релиза из секретов HC_PING_WEB и HC_PING_ADMIN; в коде и журнале адресов
# нет). Всё в порядке — сигнал с короткой сводкой, что-то не так —
# /fail с причинами. Машина выключена или cron не сработал — сигнал не
# приходит вовремя, тревогу поднимает сам Healthchecks. Без адреса —
# только строка в /opt/codexlab/watch.log и код выхода.
#
# Итог — без данных из базы: только состояния и проценты.
set -uo pipefail

ROLE=${1:?роль: web или admin}
APP_HOME=${CODEXLAB_HOME:-/opt/codexlab}
ENV_DIR=$APP_HOME/env
PORT=${WATCH_PORT:-8080}                 # сайт и админка (compose.*.yml)
CADDY_ADMIN=${WATCH_CADDY_ADMIN:-http://127.0.0.1:2019/config/}
DISK_MAX=${WATCH_DISK_MAX:-80}

case "$ROLE" in
    web|admin) ;;
    *) echo "Роль — web или admin, а не «$ROLE»" >&2; exit 1 ;;
esac

# Частные адреса — из настроек последней выкладки
ADMIN_IP=$(sed -n 's/^ADMIN_IP=//p' "$ENV_DIR/compose.env" 2>/dev/null || true)
hc_url=""
if [ -s "$ENV_DIR/watch.env" ]; then
    hc_url=$(sed -n 's/^HC_PING_WATCH=//p' "$ENV_DIR/watch.env")
fi

problems=()
notes=()

# health <адрес> <роль> — отвечает и роль та; ответ — в body, иначе причина
# в problems. Не через $(…): в подоболочке problems пропали бы
body=""
health() {
    if ! body=$(curl -fsS -m 10 "$1" 2> /dev/null); then
        problems+=("$2 не отвечает на /api/health")
        return 1
    fi
    if ! grep -Eq "\"role\": *\"$2\"" <<< "$body"; then
        problems+=("$2: /api/health отвечает не той ролью")
        return 1
    fi
}

if [ "$ROLE" = web ]; then
    health "http://127.0.0.1:$PORT/api/health" web && notes+=("сайт — да")
    if curl -fsS -m 5 -o /dev/null "$CADDY_ADMIN" 2> /dev/null; then
        notes+=("Caddy — да")
    else
        problems+=("Caddy не отвечает")
    fi
    if [ -n "$ADMIN_IP" ]; then
        health "http://$ADMIN_IP:$PORT/api/health" admin && notes+=("админка по частной сети — да")
    fi
else
    if health "http://${ADMIN_IP:-127.0.0.1}:$PORT/api/health" admin; then
        notes+=("админка — да")
        if grep -q '^BOT_TOKEN=.' "$ENV_DIR/app.env" 2> /dev/null; then
            if grep -Eq '"bot": *true' <<< "$body"; then
                notes+=("бот — да")
            else
                problems+=("бот выключен, хотя BOT_TOKEN задан")
            fi
        fi
    fi
    db=$(docker ps -q --filter label=com.docker.compose.project=codexlab --filter label=com.docker.compose.service=db 2> /dev/null | head -n 1)
    if [ -n "$db" ] && docker exec "$db" pg_isready -q -h 127.0.0.1 -U codexlab -d codexlab 2> /dev/null; then
        notes+=("база — да")
    else
        problems+=("база не принимает соединения")
    fi
fi

# Диск: тот, где /opt/codexlab (база, копии, образы — на нём же)
used=$(df --output=pcent "$APP_HOME" 2> /dev/null | tail -n 1 | tr -dc '0-9')
if [ -z "$used" ]; then
    problems+=("заполнение диска не узнать")
elif [ "$used" -gt "$DISK_MAX" ]; then
    problems+=("диск заполнен на $used% (порог $DISK_MAX%)")
else
    notes+=("диск $used%")
fi

stamp=$(date -Iseconds)
if [ "${#problems[@]}" -eq 0 ]; then
    joined=$(printf '%s, ' "${notes[@]}")
    summary="$stamp $ROLE: всё в порядке — ${joined%, }"
    path=""
    rc=0
else
    joined=$(printf '%s; ' "${problems[@]}")
    summary="$stamp ОШИБКА $ROLE: ${joined%; }"
    path="/fail"
    rc=1
fi
echo "$summary"
if [ -n "$hc_url" ]; then
    # Сигнал не ушёл — строка в watch.log, без адреса (он секрет); код выхода — о машине, не о сигнале.
    # На чужой или удалённый адрес Healthchecks отвечает 200 и «OK (not found)»
    code=0
    answer=$(curl -fsS -m 10 --retry 3 --data-raw "$summary" "$hc_url$path" 2> /dev/null) || code=$?
    if [ "$code" -ne 0 ]; then
        echo "$stamp ВНИМАНИЕ: сигнал в Healthchecks не ушёл (curl: код $code)" >&2
    elif [[ "$answer" == *"not found"* ]]; then
        echo "$stamp ВНИМАНИЕ: сигнал в Healthchecks не ушёл — проверки с таким адресом нет" >&2
    fi
fi
exit "$rc"
