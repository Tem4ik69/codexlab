#!/bin/bash
#
# Выкладка версии на машину Codex Lab (UzCloud): запустить образ, дождаться
# здоровья; не поднялась — вернуть прежнюю версию и выйти с ошибкой.
#
#   WEB_IP=… ADMIN_IP=… SITE_DOMAIN=… release.sh web|admin <версия>
#
# Запускает кнопка релиза (.github/workflows/release.yml) от пользователя
# deploy, сначала на машине админки, потом на машине сайта (README рядом,
# «Релиз»). Образ codexlab:<версия> к этому времени уже загружен на машину,
# файлы выкладки этой версии — в /opt/codexlab/releases/<версия> (скрипт
# запускается оттуда), настройки сайта — в /opt/codexlab/env/app.env.
#
# Файлы выкладки у каждой версии свои: откат возвращает и образ, и
# compose-файлы прежней версии. /opt/codexlab/deploy — ссылка на каталог
# работающей версии (по ней ходит расписание копий), переключается только
# после удачной выкладки.
#
# Caddyfile (машина сайта) живёт в /opt/codexlab/caddy: новый сначала
# проверяется (caddy validate), прежний остаётся рядом — Caddyfile.prev.
# Не принят — возвращается прежний: битый файл на диске не дал бы сайту
# подняться после перезагрузки машины.
#
# Машина админки до запуска базы сверяет версию PostgreSQL образа с
# версией данных на диске: другая основная версия подняла бы пустую базу.
#
# Пароли базы создаются на машине админки при первой выкладке (env/db.env):
# владельца базы (POSTGRES_PASSWORD) — остаётся только на ней; роли
# машины сайта codexlab_web (WEB_DB_PASSWORD, права — migrations/0004) —
# машина админки задаёт его роли и кладёт в env/web-db.env, оттуда его
# переносит на машину сайта кнопка релиза (в её env/db.env), не показывая
# в журнале.
#
# Машина админки ещё ставит в расписание копии базы (backup.sh).
set -euo pipefail

ROLE=${1:?роль: web или admin}
TAG=${2:?версия образа}
APP_HOME=${CODEXLAB_HOME:-/opt/codexlab}
# Файлы этой версии — каталог, откуда запущен скрипт
DEPLOY=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RELEASES=$APP_HOME/releases
CURRENT=$APP_HOME/deploy
CADDY_DIR=$APP_HOME/caddy
ENV_DIR=$APP_HOME/env
: "${WEB_IP:?частный адрес машины сайта}" "${ADMIN_IP:?частный адрес машины админки}"
SITE_DOMAIN=${SITE_DOMAIN:-new.codexlab.uz}
LIVE_DOMAIN=codexlab.uz
IMAGE=codexlab
WAIT=240                 # секунд на здоровье: машина сайта ждёт схему базы до 2 минут

case "$ROLE" in
    web) services=(web caddy) ;;
    admin) services=(db admin) ;;
    *) echo "Роль — web или admin, а не «$ROLE»" >&2; exit 1 ;;
esac
if ! [[ "$TAG" =~ ^[0-9a-f]{7,40}$ ]]; then
    echo "Версия — начало хеша коммита, а не «$TAG»" >&2
    exit 1
fi

umask 077
mkdir -p "$ENV_DIR"
# compose <каталог файлов выкладки> <команда…>
compose() {
    local dir=$1
    shift
    docker compose --progress quiet -p codexlab -f "$dir/compose.$ROLE.yml" --env-file "$ENV_DIR/compose.env" "$@"
}
COMPOSE=(compose "$DEPLOY")

if [ ! -s "$ENV_DIR/app.env" ]; then
    echo "ОШИБКА: нет $ENV_DIR/app.env — его пишет кнопка релиза из секретов GitHub." >&2
    exit 1
fi
if ! docker image inspect "$IMAGE:$TAG" > /dev/null 2>&1; then
    echo "ОШИБКА: на машине нет образа $IMAGE:$TAG — его загружает кнопка релиза." >&2
    exit 1
fi

# Частный адрес этой машины: на нём слушают база и сайт админки, с него
# машина сайта ходит в базу
MY_IP=$(ip -4 route get 1.1.1.1 | awk '{for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit }}')
want=$WEB_IP
if [ "$ROLE" = admin ]; then
    want=$ADMIN_IP
fi
if [ "$MY_IP" != "$want" ]; then
    echo "ОШИБКА: у машины ($ROLE) частный адрес $MY_IP, а в GitHub — $want (переменные PROD_WEB_IP и PROD_ADMIN_IP)." >&2
    exit 1
fi

# ── Пароли базы ────────────────────────────────────────────────────
if [ ! -s "$ENV_DIR/db.env" ]; then
    if [ "$ROLE" = web ]; then
        echo "ОШИБКА: нет $ENV_DIR/db.env — его переносит кнопка релиза с машины админки." >&2
        exit 1
    fi
    # Только буквы и цифры: пароль стоит в адресе базы
    printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > "$ENV_DIR/db.env"
    echo "── Пароль базы создан ($ENV_DIR/db.env)"
fi
if [ "$ROLE" = admin ] && ! grep -q '^WEB_DB_PASSWORD=.' "$ENV_DIR/db.env"; then
    # Машины, выложенные до роли codexlab_web: пароль роли — дописать
    printf 'WEB_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> "$ENV_DIR/db.env"
    echo "── Пароль роли машины сайта создан ($ENV_DIR/db.env)"
fi
POSTGRES_PASSWORD=""
WEB_DB_PASSWORD=""
# shellcheck disable=SC1091
. "$ENV_DIR/db.env"
if [ "$ROLE" = admin ]; then
    : "${POSTGRES_PASSWORD:?нет пароля владельца базы в db.env}" "${WEB_DB_PASSWORD:?нет пароля роли сайта в db.env}"
elif [ -z "$WEB_DB_PASSWORD" ]; then
    echo "ОШИБКА: в $ENV_DIR/db.env нет WEB_DB_PASSWORD — его переносит кнопка релиза с машины админки (env/web-db.env)." >&2
    exit 1
fi

if [ "$ROLE" = web ] && ! timeout 5 bash -c "exec 3<>/dev/tcp/$ADMIN_IP/5432" 2>/dev/null; then
    echo "ОШИБКА: база на машине админки ($ADMIN_IP:5432) не отвечает — сначала выкладывается машина админки." >&2
    exit 1
fi

# ── Настройки compose ──────────────────────────────────────────────
previous=$(sed -n 's/^TAG=//p' "$ENV_DIR/compose.env" 2>/dev/null || true)
# Файлы прежней версии: её каталог, а у выложенной до каталогов версий —
# прежний /opt/codexlab/deploy (обычная папка, а не ссылка)
previous_dir=""
if [ -n "$previous" ] && [ -f "$RELEASES/$previous/compose.$ROLE.yml" ]; then
    previous_dir=$RELEASES/$previous
elif [ -n "$previous" ] && [ -f "$CURRENT/compose.$ROLE.yml" ]; then
    previous_dir=$(cd "$CURRENT" && pwd -P)
fi
hosts=$SITE_DOMAIN
robots="-X-Robots-Tag"
if [ "$SITE_DOMAIN" = "$LIVE_DOMAIN" ]; then
    hosts="$LIVE_DOMAIN, www.$LIVE_DOMAIN"
else
    # Репетиция (new.codexlab.uz): поисковики сайт не берут, иначе в
    # выдаче появился бы второй codexlab
    robots='X-Robots-Tag "noindex, nofollow"'
fi

write_env() {
    {
        echo "# Пишет release.sh при каждой выкладке ($ROLE, $(date -Iseconds))"
        echo "CODEXLAB_HOME=$APP_HOME"
        echo "IMAGE=$IMAGE"
        echo "TAG=$1"
        echo "WEB_IP=$WEB_IP"
        echo "ADMIN_IP=$ADMIN_IP"
        echo "SITE_HOSTS=$hosts"
        echo "ROBOTS_HEADER=$robots"
        # Машине сайта — только пароль своей роли: пароль владельца базы
        # остаётся на машине админки
        if [ "$ROLE" = admin ]; then
            echo "POSTGRES_PASSWORD=$POSTGRES_PASSWORD"
        else
            echo "WEB_DB_PASSWORD=$WEB_DB_PASSWORD"
        fi
    } > "$ENV_DIR/compose.env.new"
    mv "$ENV_DIR/compose.env.new" "$ENV_DIR/compose.env"
}

# state <служба> — healthy, unhealthy, starting; у службы без проверки
# здоровья (Caddy прежних версий) — running, exited…; нет контейнера — missing
state() {
    local id
    id=$("${COMPOSE[@]}" ps -q "$1" 2>/dev/null || true)
    docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id" 2>/dev/null || echo missing
}

# healthy <секунд> — все службы роли здоровы (без проверки здоровья — запущены)
healthy() {
    local deadline=$(( $(date +%s) + $1 )) service ok
    while :; do
        ok=1
        for service in "${services[@]}"; do
            case "$(state "$service")" in
                healthy|running) ;;
                *) ok=0 ;;
            esac
        done
        if [ "$ok" = 1 ]; then
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            return 1
        fi
        sleep 5
    done
}

# Последние строки журнала службы, которая не поднялась, — в журнал релиза.
# Журналы Actions публичные: адреса и почты вычеркнуты
tail_logs() {
    local service now
    for service in "${services[@]}"; do
        now=$(state "$service")
        case "$now" in
            healthy|running) continue ;;
        esac
        echo "── Журнал $service ($now, последние строки):" >&2
        "${COMPOSE[@]}" logs --no-color --tail 25 "$service" 2>&1 \
            | sed -E 's/([0-9]{1,3}\.){3}[0-9]{1,3}/[адрес]/g; s/[[:alnum:]._%+-]+@[[:alnum:].-]+\.[[:alpha:]]{2,}/[почта]/g' >&2 || true
    done
}

# ── Версия PostgreSQL (машина админки) ─────────────────────────────
# Образ держит данные в pg/<основная версия>/docker: у образа другой
# основной версии там пусто, и он молча поднял бы новую пустую базу —
# сайт работал бы без заявок, а проверка копий сравнивала бы с пустотой
if [ "$ROLE" = admin ]; then
    pg_major=$(sed -nE 's#^ *image: .*/postgres:([0-9]+)[.@:].*#\1#p' "$DEPLOY/compose.admin.yml" | head -n 1)
    if [ -z "$pg_major" ]; then
        echo "ОШИБКА: в compose.admin.yml не найдена версия образа PostgreSQL." >&2
        exit 1
    fi
    found=""
    for version_file in "$APP_HOME"/pg/*/docker/PG_VERSION; do
        [ -f "$version_file" ] || continue
        found="${found:+$found }$(tr -d '[:space:]' < "$version_file")"
    done
    if [ -n "$found" ] && ! grep -qw -- "$pg_major" <<< "$found"; then
        echo "ОШИБКА: данные базы на диске — PostgreSQL $found, а образ — $pg_major. Новая версия подняла бы пустую базу: сначала перенос данных (pg_upgrade или копия и восстановление), README рядом." >&2
        exit 1
    fi
fi

# ── Сертификат базы (машина админки) ───────────────────────────────
# Машина сайта ходит в базу только шифрованным соединением
# (sslmode=require). Сертификат свой, на 10 лет; создаётся один раз
if [ "$ROLE" = admin ] && [ ! -s "$APP_HOME/pg-ssl/server.key" ]; then
    mkdir -p "$APP_HOME/pg-ssl"
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=codexlab-db" \
        -keyout "$APP_HOME/pg-ssl/server.key.new" -out "$APP_HOME/pg-ssl/server.crt" 2> /dev/null
    mv "$APP_HOME/pg-ssl/server.key.new" "$APP_HOME/pg-ssl/server.key"
    echo "── Сертификат базы создан ($APP_HOME/pg-ssl)"
fi

# ── Caddyfile (машина сайта) ───────────────────────────────────────
# Новый — сначала проверка тем же образом Caddy, с теми же адресами;
# не проходит — релиз останавливается, на машине ничего не тронуто
if [ "$ROLE" = web ]; then
    caddy_image=$(sed -nE 's#^ *image: *([^ ]*/caddy:[^ ]*).*#\1#p' "$DEPLOY/compose.web.yml" | head -n 1)
    if ! out=$(docker run --rm --network none \
        -e SITE_HOSTS="$hosts" -e ADMIN_UPSTREAM="$ADMIN_IP:8080" -e ROBOTS_HEADER="$robots" \
        -v "$DEPLOY/caddy:/etc/caddy:ro" "$caddy_image" \
        caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1); then
        printf '%s\n' "$out" | tail -n 5 >&2
        echo "ОШИБКА: новый Caddyfile не прошёл проверку (caddy validate) — релиз остановлен, сайт не тронут." >&2
        exit 1
    fi
fi

# install_caddyfile — новый Caddyfile на место, прежний — Caddyfile.prev
install_caddyfile() {
    mkdir -p "$CADDY_DIR"
    if [ -s "$CADDY_DIR/Caddyfile" ]; then
        cp "$CADDY_DIR/Caddyfile" "$CADDY_DIR/Caddyfile.prev"
    elif [ -n "$previous_dir" ] && [ -s "$previous_dir/caddy/Caddyfile" ]; then
        # Первая выкладка с папкой caddy: прежний — из файлов прежней версии
        cp "$previous_dir/caddy/Caddyfile" "$CADDY_DIR/Caddyfile.prev"
    fi
    cp "$DEPLOY/caddy/Caddyfile" "$CADDY_DIR/Caddyfile.new"
    chmod 644 "$CADDY_DIR/Caddyfile.new"
    mv "$CADDY_DIR/Caddyfile.new" "$CADDY_DIR/Caddyfile"
}

# restore_caddyfile — вернуть прежний Caddyfile (если он есть)
restore_caddyfile() {
    if [ -s "$CADDY_DIR/Caddyfile.prev" ]; then
        cp "$CADDY_DIR/Caddyfile.prev" "$CADDY_DIR/Caddyfile.new"
        mv "$CADDY_DIR/Caddyfile.new" "$CADDY_DIR/Caddyfile"
        echo "Caddyfile — прежний ($CADDY_DIR/Caddyfile.prev)." >&2
    fi
}

reload_caddy() {
    "${COMPOSE[@]}" exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1
}

echo "── $ROLE: версия $TAG${previous:+ (была $previous)}"
if [ "$ROLE" = web ]; then
    install_caddyfile
fi
write_env "$TAG"
"${COMPOSE[@]}" up -d --remove-orphans
if ! healthy "$WAIT"; then
    tail_logs
    if [ "$ROLE" = web ]; then
        restore_caddyfile
    fi
    if [ -n "$previous" ] && [ "$previous" != "$TAG" ] && [ -n "$previous_dir" ] \
        && docker image inspect "$IMAGE:$previous" > /dev/null 2>&1; then
        echo "ОШИБКА: версия $TAG не поднялась за $WAIT с — возвращаю $previous (образ и файлы выкладки)." >&2
        write_env "$previous"
        COMPOSE=(compose "$previous_dir")
        "${COMPOSE[@]}" up -d --remove-orphans
        if healthy "$WAIT"; then
            echo "Прежняя версия $previous снова работает." >&2
        else
            echo "ОШИБКА: и прежняя версия $previous не поднялась." >&2
        fi
    else
        echo "ОШИБКА: версия $TAG не поднялась за $WAIT с, вернуть нечего." >&2
    fi
    exit 1
fi

if [ "$ROLE" = web ]; then
    # Caddyfile мог измениться, а контейнер Caddy compose пересоздаёт, только
    # если поменялись его настройки — перечитать файл без обрыва соединений
    if ! out=$(reload_caddy); then
        echo "$out" >&2
        restore_caddyfile
        reload_caddy > /dev/null || true
        echo "ОШИБКА: Caddy не принял новый Caddyfile — на диске и в работе прежний." >&2
        exit 1
    fi
fi

# ── Роль машины сайта (машина админки) ─────────────────────────────
# Схема уже обновлена (админка здорова), роль codexlab_web есть
# (migrations/0004): вход и пароль — из db.env. SQL — через stdin: в
# списке процессов пароля не видно. Пароль для машины сайта — в
# web-db.env, его переносит кнопка релиза
if [ "$ROLE" = admin ]; then
    if ! printf "ALTER ROLE codexlab_web LOGIN PASSWORD '%s';\n" "$WEB_DB_PASSWORD" \
        | "${COMPOSE[@]}" exec -T db psql -q -v ON_ERROR_STOP=1 -U codexlab -d codexlab > /dev/null; then
        echo "ОШИБКА: пароль роли машины сайта (codexlab_web) не задан — машина сайта не войдёт в базу." >&2
        exit 1
    fi
    printf 'WEB_DB_PASSWORD=%s\n' "$WEB_DB_PASSWORD" > "$ENV_DIR/web-db.env.new"
    mv "$ENV_DIR/web-db.env.new" "$ENV_DIR/web-db.env"
fi

# ── Удачная выкладка: /opt/codexlab/deploy — на эту версию ─────────
# Выложенная до каталогов версий папка deploy уходит в releases
if [ -d "$CURRENT" ] && [ ! -L "$CURRENT" ]; then
    mkdir -p "$RELEASES"
    mv "$CURRENT" "$RELEASES/before-$(date +%Y%m%d-%H%M%S)"
fi
ln -sfn "$DEPLOY" "$CURRENT.new"
mv -Tf "$CURRENT.new" "$CURRENT"

if [ "$ROLE" = admin ]; then
    echo "── Копии базы — в расписание"
    # Время — по часам машины (Ташкент, bootstrap.sh). Строки Codex Lab в
    # crontab заменяются целиком, чужие не трогаются
    log=$APP_HOME/backup/backup.log
    mkdir -p "$APP_HOME/backup"
    {
        crontab -l 2>/dev/null | grep -v '# codexlab-backup' || true
        echo "40 3 * * * bash $CURRENT/backup.sh db >> $log 2>&1 # codexlab-backup"
        # После ночной копии: поднимается ли она
        echo "10 5 * * * bash $CURRENT/backup.sh check >> $log 2>&1 # codexlab-backup"
    } | crontab -
    if [ ! -s "$ENV_DIR/backup.env" ]; then
        echo "ВНИМАНИЕ: нет $ENV_DIR/backup.env — копии в хранилище не пойдут (секреты S3_* и BACKUP_PASSPHRASE в GitHub)." >&2
    fi
fi

# Старые образы: на машине остаются эта версия и две предыдущие — для отката
docker image ls "$IMAGE" --format '{{.Tag}}' | grep -vxF "$TAG" | grep -vxF "${previous:-}" \
    | tail -n +2 | while read -r old; do
        docker image rm "$IMAGE:$old" > /dev/null 2>&1 || true
    done || true

echo "── Присмотр за машиной — в расписание (watch.sh, раз в 5 минут)"
if command -v crontab > /dev/null; then
    {
        crontab -l 2>/dev/null | grep -v '# codexlab-watch' || true
        echo "*/5 * * * * bash $CURRENT/watch.sh $ROLE > $APP_HOME/watch.log 2>&1 # codexlab-watch"
    } | crontab -
    if [ ! -s "$ENV_DIR/watch.env" ]; then
        echo "ВНИМАНИЕ: нет $ENV_DIR/watch.env — о сбое машины никто не узнает (секрет HC_PING_$(tr '[:lower:]' '[:upper:]' <<< "$ROLE") в GitHub)." >&2
    fi
else
    echo "ВНИМАНИЕ: на машине нет cron — присмотр не работает. Подготовьте машину заново (галочка «подготовить машины»)." >&2
fi

# Слои без имени (прежние сборки того же тега) — не копятся на диске
docker image prune -f > /dev/null 2>&1 || true

# Каталоги версий: остаются те, чьи образы ещё на машине (откат), и эта
if [ -d "$RELEASES" ]; then
    for dir in "$RELEASES"/*/; do
        name=$(basename "$dir")
        case "$name" in
            "$TAG"|"${previous:-}"|before-*) continue ;;
        esac
        if ! docker image inspect "$IMAGE:$name" > /dev/null 2>&1; then
            rm -rf "$dir"
        fi
    done
fi

echo "── Готово: $ROLE на версии $TAG"
