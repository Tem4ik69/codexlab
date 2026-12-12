#!/bin/bash
#
# Подготовка чистой машины Ubuntu 24.04 в UzCloud под Codex Lab.
#
# Запускается от root из кнопки релиза (.github/workflows/release.yml,
# галочка «подготовить машины») по SSH-ключу, вписанному в машину при
# создании. Повторный запуск ничего не ломает: каждый шаг проверяет,
# сделан ли он уже.
#
#   CODEXLAB_ROLE=web|admin WEB_IP=<частный адрес машины сайта> bash bootstrap.sh
#
# - web — машина сайта: снаружи открыты HTTP и HTTPS;
# - admin — машина админки: база (5432) и сайт админки (8080) — только
#   с частного адреса машины сайта (WEB_IP).
#
# Что делает:
# - обновления: всё сейчас и дальше автоматически (исправления
#   безопасности); новое ядро — перезагрузкой ночью (машина админки — в
#   04:20, сайта — в 04:40, между копией базы и её проверкой); docker.io
#   закреплён (apt-mark hold): его обновление перезапустило бы сайт днём,
#   Docker обновляется вручную; часовой пояс — Ташкент;
# - Docker и docker compose из пакетов Ubuntu, журналы контейнеров с
#   ротацией — иначе однажды они съедят диск;
# - файрвол ufw. Контейнеры работают в сети машины (network_mode: host),
#   портов Docker не публикует, поэтому ufw закрывает и их;
# - SSH только по ключу, fail2ban банит перебор; root по SSH не входит,
#   если подготовка идёт от пользователя образа через sudo (иначе —
#   только по ключу: закрыть root, войдя им же, — потерять машину);
#   машина админки пускает SSH только с машины сайта (кнопка релиза
#   ходит туда через неё);
# - пользователь deploy (без пароля, ключи — ровно те, которыми вошли,
#   прежние стираются): под ним кнопка релиза выкладывает сайт;
# - каталог /opt/codexlab (настройки — env/, права 700);
# - подкачка 2 ГБ: у машин по 2 ГБ памяти;
# - cron — присмотр за машиной (watch.sh); машине админки — ещё gpg для
#   резервных копий базы (backup.sh).
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Нужен root: sudo bash bootstrap.sh" >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
APP_HOME=/opt/codexlab
ROLE=${CODEXLAB_ROLE:?роль машины: web или admin}

case "$ROLE" in
    web) ;;
    admin)
        if [ -z "${WEB_IP:-}" ]; then
            echo "Машине админки нужен частный адрес машины сайта: WEB_IP" >&2
            exit 1
        fi
        ;;
    *)
        echo "Неизвестная роль: $ROLE (web или admin)" >&2
        exit 1
        ;;
esac
echo "── Роль машины: $ROLE"

# cron — обеим: присмотр за машиной (watch.sh); машине админки ещё gpg для копий базы
extra_packages=(cron)
if [ "$ROLE" = admin ]; then
    extra_packages=(gnupg cron)
fi

echo "── Часовой пояс и обновления"
timedatectl set-timezone Asia/Tashkent 2>/dev/null || true
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install --no-install-recommends \
    docker.io docker-compose-v2 ufw fail2ban unattended-upgrades ca-certificates curl \
    "${extra_packages[@]}"

cat > /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
CONF

# Новое ядро и библиотеки работают только после перезагрузки: ночью, когда
# заявок почти нет. Машина админки — раньше: сайт после своей перезагрузки
# находит базу уже поднятой
reboot_time=04:40
if [ "$ROLE" = admin ]; then
    reboot_time=04:20
fi
cat > /etc/apt/apt.conf.d/52codexlab-reboot <<CONF
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-WithUsers "true";
Unattended-Upgrade::Automatic-Reboot-Time "$reboot_time";
CONF
# Docker не обновляется сам: обновление перезапускает все контейнеры
apt-mark hold docker.io > /dev/null

echo "── Docker: ротация журналов контейнеров"
mkdir -p /etc/docker
if [ ! -f /etc/docker/daemon.json ]; then
    cat > /etc/docker/daemon.json <<'JSON'
{
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "5" }
}
JSON
    systemctl restart docker
fi
systemctl enable --now docker

echo "── Подкачка"
if ! swapon --show | grep -q .; then
    [ -f /swapfile ] || fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    if swapon /swapfile; then
        grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    else
        # Без подкачки сайт работает, только запаса памяти меньше
        rm -f /swapfile
        echo "ВНИМАНИЕ: подкачка не включилась — машина работает без неё." >&2
    fi
fi

echo "── Пользователь deploy"
if ! id deploy >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash deploy
fi
usermod -aG docker deploy
passwd -l deploy >/dev/null

# Ключ — тот же, которым вошли (root или пользователь образа через sudo)
source_home=/root
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    source_home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
fi
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
if [ -s "$source_home/.ssh/authorized_keys" ]; then
    # Целиком, а не дописать: ключ, убранный у того, кем входят (ушёл
    # человек, сменили ключ кнопки релиза), уходит и у deploy
    install -m 600 -o deploy -g deploy "$source_home/.ssh/authorized_keys" \
        /home/deploy/.ssh/authorized_keys.new
    mv /home/deploy/.ssh/authorized_keys.new /home/deploy/.ssh/authorized_keys
else
    echo "ВНИМАНИЕ: у $source_home нет ключей SSH — ключи deploy не тронуты." >&2
fi

echo "── Каталог $APP_HOME"
install -d -m 755 -o deploy -g deploy "$APP_HOME" "$APP_HOME/deploy"
install -d -m 700 -o deploy -g deploy "$APP_HOME/env"
if [ "$ROLE" = admin ]; then
    # Каталог базы — 755: образ postgres входит в него ещё до смены
    # владельца, а сами данные (pg/18/docker) PostgreSQL закрывает
    # правами 700 сам
    install -d -m 755 -o root -g root "$APP_HOME/pg"
    install -d -m 700 -o deploy -g deploy "$APP_HOME/backup"
fi

echo "── SSH: только по ключу"
# root закрывается, только если вошли не им (пользователь образа и sudo):
# иначе следующая подготовка машины не смогла бы войти вовсе
root_login=prohibit-password
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    root_login=no
else
    echo "ВНИМАНИЕ: подготовка идёт от root — вход root по ключу остаётся. Закрыть: подготовить машину пользователем образа с sudo (переменная PROD_BOOTSTRAP_USER)." >&2
fi
cat > /etc/ssh/sshd_config.d/10-codexlab.conf <<CONF
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin $root_login
CONF
# Ubuntu 24.04 запускает sshd по сокету (ssh.socket): каталога /run/sshd
# может не быть, и без него `sshd -t` отказывается проверять настройки
install -d -m 755 /run/sshd
sshd -t
if systemctl is-active --quiet ssh; then
    systemctl reload ssh
elif systemctl is-active --quiet sshd; then
    systemctl reload sshd
fi

echo "── fail2ban"
systemctl enable --now fail2ban

echo "── Файрвол"
case "$ROLE" in
    web)
        ufw allow OpenSSH >/dev/null
        ufw allow 80/tcp >/dev/null
        ufw allow 443/tcp >/dev/null
        ufw allow 443/udp >/dev/null
        ;;
    admin)
        # База и сайт админки — только машине сайта: её сайту (база) и её
        # Caddy (адреса админки). SSH — тоже только с неё: кнопка релиза
        # ходит сюда через машину сайта (ProxyJump)
        ufw allow from "$WEB_IP" to any port 5432 proto tcp >/dev/null
        ufw allow from "$WEB_IP" to any port 8080 proto tcp >/dev/null
        ufw allow from "$WEB_IP" to any port 22 proto tcp >/dev/null
        # Правила прежних адресов машины сайта (её пересоздали) — прочь:
        # иначе новый хозяин старого адреса ходил бы в базу. Вывод — в
        # переменную: grep -q в конвейере под pipefail даёт ложный сбой
        added=$(ufw show added 2>/dev/null || true)
        while read -r ip port; do
            if [ -n "$ip" ] && [ "$ip" != "$WEB_IP" ]; then
                ufw delete allow from "$ip" to any port "$port" proto tcp >/dev/null
                echo "Убрано правило прежнего адреса: $port с $ip"
            fi
        done < <(sed -nE 's/^ufw allow from ([0-9.]+) to any port (5432|8080|22) proto tcp$/\1 \2/p' <<< "$added")
        # Общее «SSH всем» прежних версий — прочь, после правила для машины сайта
        if grep -qE "^ufw allow (OpenSSH|22/tcp|22)$" <<< "$added"; then
            ufw delete allow OpenSSH >/dev/null 2>&1 || true
            ufw delete allow 22/tcp >/dev/null 2>&1 || true
            ufw delete allow 22 >/dev/null 2>&1 || true
        fi
        ;;
esac
ufw default deny incoming >/dev/null
ufw --force enable >/dev/null
ufw reload >/dev/null

echo "── Готово: $(lsb_release -ds 2>/dev/null || echo Linux), $(docker --version), $(docker compose version)"
echo "Ключ этой машины (для known_hosts в GitHub):"
cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub
