#!/bin/sh
set -e

# SSH-ключ для SFTP-хранилища монтируется из docker-compose (read-only) и может
# принадлежать другому UID хоста, из-за чего appuser не может его прочитать.
# Копируем ключ в /tmp с владельцем appuser, после чего опускаем права процесса.
if [ -f /app/id_ed25519 ] && [ ! -f /tmp/id_ed25519 ]; then
    cp /app/id_ed25519 /tmp/id_ed25519
    chmod 600 /tmp/id_ed25519
    chown appuser:appuser /tmp/id_ed25519
fi

# YouTube cookie-файл монтируется из docker-compose, но принадлежит UID хоста
# и недоступен appuser на запись, а yt-dlp требует права записи (иначе падает).
# Копируем в /tmp с владельцем appuser и указываем боту на копию.
if [ -f /app/www.youtube.com_cookies.txt ]; then
    cp /app/www.youtube.com_cookies.txt /tmp/www.youtube.com_cookies.txt
    chmod 600 /tmp/www.youtube.com_cookies.txt
    chown appuser:appuser /tmp/www.youtube.com_cookies.txt
    export COOKIE_FILE=/tmp/www.youtube.com_cookies.txt
fi

exec su appuser -s /bin/sh -c 'exec "$@"' appuser "$@"