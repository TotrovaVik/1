#!/usr/bin/env bash
# Создание нового стенда. Для показа разрешено повторное открытие без заполнения.
set -euo pipefail
cd "$(dirname "$0")/.."
case "${1:-}" in
  snapshot) db_port=55441; web_port=18081 ;;
  full)     db_port=55442; web_port=18082 ;;
  *) echo "Используйте scripts/demo.sh snapshot или scripts/demo.sh full" >&2; exit 2 ;;
esac
mode=$1
project=vkr_demo_$mode
database=$project
stand=.stands/$mode
if [[ $# == 2 && ( $2 == --show || $2 == --stop-show ) ]]; then
  # Независимо от обычных стендов и копий. Внутреннее имя БД проверяет app.demo.
  project=vkr_show_$mode
  stand=.stands/show/$mode
  db_port=$((db_port+10))
  web_port=$((web_port+10))
elif [[ $# == 3 && $2 == --restore ]]; then
  backup=$3
  # Проверяем все три составляющие, даже если список сумм обрезан.
  if ! (cd "$backup" && sha256sum base.dump documents.tar mode | cmp -s - SHA256SUMS); then
    echo "Неполная или повреждённая копия. Восстановление отменено." >&2
    exit 1
  fi
  test "$(cat "$backup/mode")" = "$mode" || { echo "Копия другого режима" >&2; exit 1; }
  project=vkr_replay_${mode}_$(date -u +%Y%m%d%H%M%S)
  database=$project
  stand=.stands/$project
  db_port=$((db_port+2))
  web_port=$((web_port+2))
elif [[ $# != 1 ]]; then
  echo "Для восстановления укажите --restore и путь к своей копии" >&2
  exit 2
fi
env_file=$stand/compose.env
unset POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB APP_PORT DB_PORT COMPOSE_PROJECT_NAME COMPOSE_FILE APP_IMAGE DEBUG APP_NAME
umask 077
stand_compose() {
  docker compose -p "$project" -f compose.yaml --env-file "$env_file" "$@"
}
if [[ ${2:-} == --stop-show ]]; then
  if [[ -f "$env_file" ]]; then
    stand_compose stop
  fi
  exit 0
fi
if [[ ${2:-} == --show ]]; then
  if ! docker compose version >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "Docker недоступен. Запустите Docker Desktop и проверьте интеграцию с Ubuntu." >&2
    exit 1
  fi
  if [[ -e "$stand" ]]; then
    if [[ ! -s "$env_file" || ! -s "$stand/accounts.tsv" || ! -f "$stand/ready" ]]; then
      echo "В папке $stand нет полного набора для запуска. Сохраните её и обратитесь к тому, кто передал проект." >&2
      exit 1
    fi
    stand_compose start --wait db
    stand_compose start --wait api
    exit 0
  fi
fi
python3 demo/check_model.py >/dev/null
containers=$(docker container ls -aq --filter "label=com.docker.compose.project=$project")
if [[ -e "$stand" || -n "$containers" ]] ||
   docker volume inspect "${project}_documents" >/dev/null 2>&1 ||
   docker volume inspect "${project}_postgres_data" >/dev/null 2>&1; then
  echo "Стенд $project уже существует. Проверьте его состояние по README. Данные не изменены." >&2
  exit 1
fi
python3 - "$db_port" "$web_port" <<'PY'
import socket
import sys

for port in sys.argv[1:]:
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", int(port)))
        except OSError:
            sys.exit(f"Порт {port} недоступен. Проверьте запущенные стенды.")
PY
image=vkr-documents:${project#vkr_demo_}
APP_IMAGE="$image" docker compose -p "$project" -f compose.yaml --env-file .env.example build api
mkdir -p "$(dirname "$stand")"
mkdir "$stand"
cat > "$env_file" <<EOF
COMPOSE_PROJECT_NAME=$project
POSTGRES_USER=vkr_demo
POSTGRES_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
POSTGRES_DB=$database
DB_PORT=$db_port
APP_PORT=$web_port
APP_IMAGE=$image
EOF
stand_compose up -d --wait db
if [[ $# == 3 ]]; then
  stand_compose exec -T db pg_restore -U vkr_demo -d "$project" --no-owner --no-acl --single-transaction < "$backup/base.dump"
  stand_compose exec -T db psql -X -v ON_ERROR_STOP=1 -U vkr_demo -d "$project" -c 'DELETE FROM user_sessions'
  stand_compose run --rm --no-deps -T api tar -C /app/.storage --no-same-owner -xf - < "$backup/documents.tar"
  stand_compose run --rm --no-deps -T api alembic upgrade head
else
  stand_compose run --rm --no-deps -T api alembic upgrade head
  loader=$project-init
  stand_compose run --name "$loader" --no-deps -T \
    -e "DEMO_MODE=$mode" -e DEMO_CREDENTIALS=/tmp/accounts.tsv \
    -v "$PWD/demo:/app/demo:ro" api uv run python -m app.demo --mode "$mode"
  docker cp "$loader:/tmp/accounts.tsv" "$stand/accounts.tsv"
  chmod 600 "$stand/accounts.tsv"
  docker container rm "$loader" >/dev/null
fi
stand_compose run --rm --no-deps -T api python -m app.files.audit
stand_compose up -d --no-build --wait api
if [[ ${2:-} == --show ]]; then
  touch "$stand/ready"
  exit 0
fi
printf 'Стенд %s доступен на http://127.0.0.1:%s/login\nФайл настроек — %s\nУчётные данные исходного стенда — .stands/%s/accounts.tsv\n' "$project" "$web_port" "$env_file" "$mode"
