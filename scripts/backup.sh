#!/usr/bin/env bash
# Локальная копия одного демонстрационного стенда в согласованном состоянии.
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  snapshot|full) mode=$1 ;;
  *) echo "Укажите snapshot или full" >&2; exit 2 ;;
esac
project=vkr_demo_$mode
unset POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB APP_PORT DB_PORT COMPOSE_PROJECT_NAME COMPOSE_FILE APP_IMAGE
stand_compose() {
  docker compose -p "$project" -f compose.yaml --env-file ".stands/$mode/compose.env" "$@"
}
test -n "$(stand_compose ps -q --status running api)" || { echo "Стенд не запущен" >&2; exit 1; }
umask 077
backup=.backups/$mode-$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p .backups
mkdir "$backup"
stand_compose stop -t 90 api
# При неисправности не открываем доступ до выяснения причины.
stand_compose run --rm --no-deps -T api python -m app.files.audit
stand_compose exec -T db pg_dump -U vkr_demo -d "$project" -Fc --no-owner --no-acl > "$backup/base.dump"
stand_compose run --rm --no-deps -T api tar -C /app/.storage -cf - . > "$backup/documents.tar"
tar -tf "$backup/documents.tar" >/dev/null
printf '%s\n' "$mode" > "$backup/mode"
(cd "$backup" && sha256sum base.dump documents.tar mode > SHA256SUMS)
stand_compose start --wait api
printf 'Копия сохранена в %s\n' "$backup"
