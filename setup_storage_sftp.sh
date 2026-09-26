#!/usr/bin/env bash
#
# Настройка SFTP-аккаунта хранилища для бота ( запускать от root на сервере хранилища ).
#
# Что делает:
#   - создаёт непривилегированного пользователя без пароля и без шелла;
#   - запирает его в chroot /srv/sftp, оставляя единственную writable-директорию
#     /srv/sftp/downloads (вне веб-роута, поэтому аккаунт не может ничего положить
#     в /var/www/html и не может вылезти наружу);
#   - разрешает только вход по ключу бота и только SFTP: без шелла, без проброса
#     портов, без агента, без X11, без TTY;
#   - отдаёт nginx тот же путь /var/www/html/downloads через bind-mount,
#     поэтому конфиг nginx менять не нужно;
#   - НЕ трогает глобальные настройки sshd: всё в Match-блоке для одного пользователя.
#
# Запуск:
#   sudo ./setup_storage_sftp.sh 'ssh-ed25519 AAAA... bot'
#   sudo ./setup_storage_sftp.sh --user user1 'ssh-ed25519 AAAA... bot'
#   sudo ./setup_storage_sftp.sh --verify
#
# ВАЖНО, про ключ: нужен отдельный ed25519-ключ БЕЗ passphrase
#   ssh-keygen -t ed25519 -N '' -C 'bot->storage sftp' -f ~/.ssh/bot_storage_ed25519
# asyncssh не умеет подписывать зашифрованный ключ неинтерактивно, поэтому
# ключ с passphrase бот не сможет использовать (ошибка KeyImportError).
# Сгенерированный ключ клади в ~/.ssh, путь к нему — SSH_KEY_HOST_PATH в .env бота.
#
# ВАЖНО, связка с ботом: из-за chroot бот кладёт файл по пути ВНУТРИ chroot,
# поэтому в .env бота должно быть:
#   STORAGE_PATH="/downloads"                 <- путь внутри chroot, не путь на хосте
#   STORAGE_PUBLIC_URL_PREFIX="http://<ip>/downloads/"   <- это уже http-путь, его не трогаем
#   STORAGE_USER="storage"                    <- имя созданного здесь пользователя
#
# Скрипт идемпотентен: можно запускать повторно.

set -euo pipefail

SFTP_USER=storage
SFTP_HOME=/srv/sftp
UPLOAD_DIR="$SFTP_HOME/downloads"
# Путь к каталогу загрузок, видимый ВНУТРИ chroot. Из него формируется
# ForceCommand, и именно его бот указывает в STORAGE_PATH.
CHROOT_UPLOADS="/downloads"
# Путь, который бот подставит в публичную ссылку. Меняется, если у storage
# появится домен:  PUBLIC_URL=https://files.example.com/downloads/
PUBLIC_URL=${PUBLIC_URL:-http://45.197.133.108/downloads/}
# Подсказка в финальном отчёте: путь к приватному ключу бота на его хосте.
# Тильда экранирована, иначе bash развернёт её в $HOME того хоста, где запущен
# скрипт, а нужен путь на хосте бота.
KEY_HINT=${KEY_HINT:-\~/.ssh/bot_storage_ed25519}
WEBROOT=/var/www/html/downloads
SSHD_DROPIN=/etc/ssh/sshd_config.d/60-storage-sftp.conf
SSHD_CONFIG=/etc/ssh/sshd_config
# Ключи лежат ВНЕ chroot и принадлежат root: sshd читает authorized_keys, снижая
# привилегии до uid пользователя, поэтому файл должен быть читаемым, но
# неперезаписываемым аккаунтом. Внутри chroot у аккаунта нет writable-места,
# куда он мог бы дописать свой ключ.
KEYSTORE_DIR=/etc/ssh/storage_authorized_keys
AUTH_KEYS="$KEYSTORE_DIR/$SFTP_USER"
BOT_PUBKEY=""
MODE=setup

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mВНИМАНИЕ:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mОШИБКА:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

# True, если $WEBROOT уже смонтирован именно из $UPLOAD_DIR.
# Источник bind-mount findmnt печатает как "overlay[/srv/sftp/downloads]",
# поэтому сравниваем путь, а не строку целиком.
is_upload_bind_mount() {
    [ -d "$WEBROOT" ] || return 1
    mountpoint -q "$WEBROOT" || return 1
    local src
    src=$(findmnt -n -o SOURCE --target "$WEBROOT" 2>/dev/null || true)
    src=${src##*[}
    src=${src%%]*}
    [ "$src" = "$UPLOAD_DIR" ]
}

while [ $# -gt 0 ]; do
    case "$1" in
        --user)   SFTP_USER="$2"; shift 2 ;;
        --verify) MODE=verify; shift ;;
        -h|--help) usage ;;
        -*) die "неизвестный флаг: $1" ;;
        *)  BOT_PUBKEY="$1"; shift ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "запускать от root: sudo $0 '<публичный ключ бота>'"
command -v sshd >/dev/null || die "sshd не найден"

if [ "$MODE" = verify ]; then
    log "Проверка окружения"
    id "$SFTP_USER" 2>/dev/null || die "пользователя $SFTP_USER нет"
    stat -c '%A %U:%G %n' "$SFTP_HOME" "$UPLOAD_DIR" 2>/dev/null
    if sshd -t; then
        log "sshd -t: конфиг валиден"
    else
        die "sshd -t упал"
    fi
    findmnt -T "$WEBROOT" -o TARGET,SOURCE,FSTYPE,OPTIONS 2>/dev/null || true
    log "Готово"
    exit 0
fi

case "$BOT_PUBKEY" in
    ssh-ed25519\ *|ssh-rsa\ *|ecdsa-sha2-*) ;;
    *) die "нужен публичный ключ бота, например: $0 'ssh-ed25519 AAAA... bot'" ;;
esac

# ---------------------------------------------------------------- preflight --
log "Проверки перед изменением"
# Если sshd не читает каталог drop-in, настройки просто не применятся.
# Предупреждаем заранее: проверка effective-конфига ниже падает уже после
# всех изменений, и без этого предупреждения причина неочевидна.
if [ -f "$SSHD_CONFIG" ] \
   && ! grep -Eq '^[[:space:]]*Include[[:space:]]+"?/etc/ssh/sshd_config\.d/' "$SSHD_CONFIG"; then
    warn "$SSHD_CONFIG не содержит Include для /etc/ssh/sshd_config.d/
    Если проверка конфигурации не пройдёт, добавь в начало файла:
      Include /etc/ssh/sshd_config.d/*.conf"
fi

NOLOGIN=$(command -v nologin || echo /usr/sbin/nologin)

if id "$SFTP_USER" >/dev/null 2>&1; then
    UIDS=$(id -u "$SFTP_USER")
    [ "$UIDS" -ne 0 ] || die "пользователь $SFTP_USER имеет uid 0 — переименуй его"
    log "пользователь $SFTP_USER уже есть (uid $UIDS), настройки обновляются"
else
    UIDS=""
fi

if [ -d "$WEBROOT" ] && ! is_upload_bind_mount \
   && find "$WEBROOT" -mindepth 1 -print -quit 2>/dev/null | grep -q .; then
    COUNT=$(find "$WEBROOT" -mindepth 1 | wc -l)
    die "$WEBROOT не пуст ($COUNT файлов). Его содержимое будет скрыто bind-mount'ом.
    Перенеси файлы в $UPLOAD_DIR и повтори:
      mv $WEBROOT/* $UPLOAD_DIR/ 2>/dev/null || true
    Скрипт ничего не удаляет."
fi

if [ -e "$SFTP_HOME" ] && [ ! -d "$SFTP_HOME" ]; then
    die "$SFTP_HOME существует и не является директорией"
fi

if ! grep -qsE '^\s*Include\s+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config; then
    die "в /etc/ssh/sshd_config нет Include /etc/ssh/sshd_config.d/*.conf
    Без него drop-in $SSHD_DROPIN не применится. Добавь строку Include в начало файла и повтори."
fi

# ------------------------------------------------------------------- user ---
if [ -z "$UIDS" ]; then
    log "Создаю пользователя $SFTP_USER (без пароля, шелл $NOLOGIN)"
    # --user-group несовместим с уже существующей группой, а -g требует её наличия.
    if getent group "$SFTP_USER" >/dev/null; then
        GROUP_ARGS=(-g "$SFTP_USER")
    else
        GROUP_ARGS=(--user-group)
    fi
    useradd \
        --home-dir "$SFTP_HOME" \
        --shell "$NOLOGIN" \
        --no-create-home \
        "${GROUP_ARGS[@]}" \
        --comment "SFTP uploads for the youtube downloader bot" \
        "$SFTP_USER"
else
    log "Обновляю пользователя $SFTP_USER"
    usermod --home "$SFTP_HOME" --shell "$NOLOGIN" "$SFTP_USER"
fi

# Заблокировать пароль: вход по ключу останется, по паролю — нет.
passwd -l "$SFTP_USER" >/dev/null
chage -E -1 -M -1 "$SFTP_USER"

# Группы не меняем молча — только предупреждаем, если аккаунт уже в чём-то состоит.
PRIMARY_G=$(id -gn "$SFTP_USER")
EXTRA_G=$(id -Gn "$SFTP_USER" | tr ' ' '\n' | grep -vxF "$PRIMARY_G" || true)
if [ -n "$EXTRA_G" ]; then
    warn "у $SFTP_USER есть дополнительные группы ($(echo "$EXTRA_G" | tr '\n' ' ')) — среди них не должно быть sudo или www-data"
fi

# ------------------------------------------------------------ directories ---
log "Директории"
# Chroot-каталог — только root: пользователь не может выйти из chroot через права.
install -d -o root -g root -m 0755 "$SFTP_HOME"
# Единственная директория, куда можно писать. Вне веб-роута.
install -d -o "$SFTP_USER" -g "$SFTP_USER" -m 0755 "$UPLOAD_DIR"

# Старые версии скрипта клали ключ внутрь chroot — убираем, чтобы у аккаунта
# не осталось места, куда он мог бы дописать свой ключ.
if [ -e "$SFTP_HOME/.ssh/authorized_keys" ]; then
    mv "$SFTP_HOME/.ssh/authorized_keys" "$SFTP_HOME/.ssh/authorized_keys.moved-by-script"
    rmdir "$SFTP_HOME/.ssh" 2>/dev/null || true
    warn "ключ из прежней версии скрипта вынесен из chroot в $SFTP_HOME/.ssh/authorized_keys.moved-by-script"
fi

# --------------------------------------------------------- authorized_keys ---
log "authorized_keys"
install -d -o root -g root -m 0755 "$KEYSTORE_DIR"
if [ -s "$AUTH_KEYS" ] && ! grep -qF "$BOT_PUBKEY" "$AUTH_KEYS"; then
    cp -a "$AUTH_KEYS" "$AUTH_KEYS.bak.$(date +%Y%m%d-%H%M%S)"
    warn "в $AUTH_KEYS были другие ключи — бэкап рядом, записан только ключ бота"
fi
# restrict = запрет port/agent/X11/pty forwarding на уровне ключа.
printf '%s\n' "restrict $BOT_PUBKEY" > "$AUTH_KEYS"
chown root:root "$AUTH_KEYS"
chmod 0644 "$AUTH_KEYS"
log "записан ключ бота с префиксом restrict: $(cut -c1-24 "$AUTH_KEYS")..."

# ------------------------------------------------------------------ sshd ----
log "sshd: drop-in $SSHD_DROPIN (только для пользователя $SFTP_USER)"
if [ -f "$SSHD_DROPIN" ]; then
    cp -a "$SSHD_DROPIN" "$SSHD_DROPIN.bak.$(date +%Y%m%d-%H%M%S)"
fi
cat > "$SSHD_DROPIN" <<EOF
# Генерируется setup_storage_sftp.sh. Правила действуют только для пользователя
# $SFTP_USER, глобальные настройки sshd не изменяются.

Match User $SFTP_USER
    ChrootDirectory $SFTP_HOME
    ForceCommand internal-sftp -d $CHROOT_UPLOADS
    AuthorizedKeysFile "$AUTH_KEYS"
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowTcpForwarding no
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    X11Forwarding no
    PermitTTY no
    PermitTunnel no
    PermitUserRC no
    GatewayPorts no
    MaxSessions 2
    ClientAliveInterval 30
    ClientAliveCountMax 3
EOF
chmod 0600 "$SSHD_DROPIN"

# Каталог privilege separation. Обычно его создаёт юнит sshd, но если sshd
# установлен вручную, sshd -t падает с "Missing privilege separation directory".
install -d -o root -g root -m 0755 /run/sshd

sshd -t || die "sshd -t не прошёл, drop-in не применён. Проверь: cat $SSHD_DROPIN"

# Демон может быть не запущен (свежий хост, ручная установка openssh).
# Reload неработающего демона ничего не делает и при этом "успешен", поэтому
# сначала проверяем процесс, а не только код возврата.
sshd_running() {
    pgrep -x sshd >/dev/null 2>&1
}

if ! sshd_running; then
    if systemctl start ssh 2>/dev/null || systemctl start sshd 2>/dev/null \
       || service ssh start 2>/dev/null || service sshd start 2>/dev/null; then
        log "sshd был не запущен, запущен через systemctl/service"
    elif /usr/sbin/sshd; then
        log "sshd был не запущен, запущен напрямую"
    else
        die "sshd не запущен и не даётся запустить.
    Запусти его руками и повтори:
      /usr/sbin/sshd -t && /usr/sbin/sshd"
    fi
    sleep 1
    sshd_running || die "sshd не появился в списке процессов после запуска"
elif systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null \
     || service ssh reload 2>/dev/null || service sshd reload 2>/dev/null; then
    log "sshd перечитан (reload)"
else
    die "не удалось перечитать конфиг sshd.
    Перезагрузи вручную и только потом закрывай текущую сессию:
      sshd -t && systemctl reload ssh"
fi

# Проверяем конфиг, который sshd видит НА САМОМ ДЕЛЕ для пользователя storage.
# Без этой проверки опечатка в имени drop-in, отсутствие Include в
# sshd_config или неверный Match User остались бы незамеченными до первой
# неудачной загрузки файла ботом.
EFFECTIVE=$(sshd -T -C user="$SFTP_USER",host=localhost,addr=127.0.0.1 2>/dev/null || true)
[ -n "$EFFECTIVE" ] || die "sshd -T не отдал конфигурацию для пользователя $SFTP_USER"

expect_cfg() {
    # Значение может содержать пробелы (ForceCommand internal-sftp -d /downloads),
    # поэтому берём остаток строки целиком и снимаем возможные кавычки.
    got=$(printf '%s\n' "$EFFECTIVE" \
        | grep -i "^[[:space:]]*$1[[:space:]]" \
        | head -1 | sed 's/^[[:space:]]*[^[:space:]]*[[:space:]]*//; s/^"//; s/"$//')
    [ "$got" = "$2" ] || die "sshd не применил конфиг: $1 = '${got:-<пусто>}', ожидалось '$2'.
    Проверь, что $SSHD_CONFIG подключает каталог drop-in, и посмотри сам drop-in:
      grep -i include $SSHD_CONFIG
      cat $SSHD_DROPIN"
}

expect_cfg chrootdirectory "$SFTP_HOME"
expect_cfg authorizedkeysfile "$AUTH_KEYS"
expect_cfg forcecommand "internal-sftp -d $CHROOT_UPLOADS"
log "sshd видит верный конфиг для $SFTP_USER (chroot $SFTP_HOME, только sftp)"

# ----------------------------------------------------------------- nginx ----
log "Публикация каталога для nginx"
# ВАЖНО: после bind-mount пути $WEBROOT и $UPLOAD_DIR — один и тот же inode.
# Поэтому точку монтирования создаём без chown, а права задаём у источника,
# иначе root-владелец на точке монтирования отберёт право записи у аккаунта.
if [ ! -d "$WEBROOT" ]; then
    install -d -m 0755 "$WEBROOT"
fi
if mountpoint -q "$WEBROOT"; then
    # Для bind-mount findmnt печатает источник как "overlay[/srv/sftp/downloads]",
    # поэтому сравниваем путь, а не строку целиком.
    SRC=$(findmnt -n -o SOURCE --target "$WEBROOT" 2>/dev/null || true)
    SRC=${SRC##*[}
    SRC=${SRC%%]*}
    [ "$SRC" = "$UPLOAD_DIR" ] || die "$WEBROOT уже смонтирован из '$SRC', а не из $UPLOAD_DIR"
    log "$WEBROOT уже bind-mount на $UPLOAD_DIR"
else
    mount --bind "$UPLOAD_DIR" "$WEBROOT"
    if ! grep -qF "$UPLOAD_DIR $WEBROOT" /etc/fstab; then
        printf '%s %s none bind 0 0\n' "$UPLOAD_DIR" "$WEBROOT" >> /etc/fstab
        log "строка bind-mount добавлена в /etc/fstab (переживёт перезагрузку)"
    fi
    log "$WEBROOT <- $UPLOAD_DIR"
fi

# Последнее слово о владельце каталога загрузок — после всех операций с точками
# монтирования, потому что это один и тот же inode.
chown "$SFTP_USER:$SFTP_USER" "$UPLOAD_DIR"
chmod 0755 "$UPLOAD_DIR"

# Аккаунт обязан мочь писать: без этого SFTP вернёт Permission denied на загрузке.
if ! su -s /bin/sh -c "touch '$UPLOAD_DIR/.write-probe' && rm -f '$UPLOAD_DIR/.write-probe'" "$SFTP_USER" >/dev/null 2>&1; then
    die "аккаунт $SFTP_USER не может писать в $UPLOAD_DIR — загрузка не заработает.
    Проверь: stat -c '%A %U:%G' $UPLOAD_DIR"
fi

# ---------------------------------------------------------------- verify ----
log "Проверка"
sshd -t || die "sshd -t упал после reload"
id "$SFTP_USER"
stat -c '%A %U:%G %n' "$SFTP_HOME" "$KEYSTORE_DIR" "$AUTH_KEYS" "$UPLOAD_DIR" "$WEBROOT"

if id www-data >/dev/null 2>&1 && command -v su >/dev/null; then
    if su -s /bin/sh -c "ls '$WEBROOT'" www-data >/dev/null 2>&1; then
        log "nginx (www-data) читает $WEBROOT"
    else
        warn "www-data не может прочитать $WEBROOT — проверь права"
    fi
fi

if command -v nginx >/dev/null; then
    if nginx -t; then
        log "nginx -t: ок"
    else
        warn "nginx -t упал"
    fi
fi

cat <<EOF

Готово. Аккаунт $SFTP_USER:
  домашний/chroot каталог : $SFTP_HOME   (root:root, изменить нельзя)
  единственная запись     : $UPLOAD_DIR
  шелл                    : $NOLOGIN
  пароль                  : заблокирован
  вход                    : только по ключу бота, только SFTP
  веб                     : $WEBROOT (bind-mount на $UPLOAD_DIR)

Проверка с хоста бота (сначала проверь, что sshd пережил reload, НЕ закрывая текущую сессию):
  sftp -P 22 -i $KEY_HINT $SFTP_USER@45.197.133.108 <<< 'ls /'
  ssh -i $KEY_HINT $SFTP_USER@45.197.133.108 id      # ожидается: permission denied на шелл

В .env бота должно быть ровно это (иначе загрузка упадёт: путь ищется внутри chroot):
  STORAGE_USER="$SFTP_USER"
  STORAGE_PATH="$CHROOT_UPLOADS"
  STORAGE_PUBLIC_URL_PREFIX="$PUBLIC_URL"

После успешной проверки: systemctl reload nginx, затем в .env бота
STORAGE_UPLOAD_ENABLED=true и перезапуск бота.
EOF
