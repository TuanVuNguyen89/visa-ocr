#!/usr/bin/env bash
# Chạy mỗi phút bằng cron: kéo image mới từ Docker Hub, nếu có bản mới thì khởi động lại container.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

exec 9>/tmp/visa-ocr-update.lock
flock -n 9 || exit 0            # lần chạy trước chưa xong thì bỏ qua

old=$(docker inspect --format '{{.Image}}' visa-ocr 2>/dev/null || echo none)
docker compose pull --quiet app
docker compose up -d --remove-orphans app >/dev/null 2>&1
new=$(docker inspect --format '{{.Image}}' visa-ocr 2>/dev/null || echo none)

if [ "$old" != "$new" ]; then
  echo "$(date '+%F %T') cập nhật ${old:7:12} -> ${new:7:12}"
  docker image prune -f >/dev/null
fi
