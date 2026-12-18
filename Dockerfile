# Базовый образ Python
FROM python:3.12-slim-bookworm

# uv из официального образа Astral
COPY --from=ghcr.io/astral-sh/uv:0.10.4 /uv /uvx /bin/

# Настройки uv и PATH
ENV UV_PYTHON_DOWNLOADS=0 \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

# Рабочий каталог внутри контейнера
WORKDIR /app

# Сначала копируем файлы зависимостей
COPY pyproject.toml uv.lock ./

# Устанавливаем только runtime-зависимости
RUN uv sync --locked --no-dev --no-install-project

# Копируем исходный код
COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations

# Создаем непривилегированного пользователя
RUN groupadd --system appgroup \
    && useradd --system --uid 10001 --gid appgroup appuser \
    && install -d -m 0700 -o appuser -g appgroup /app/.storage

USER appuser
ENV UV_NO_SYNC=1 UV_CACHE_DIR=/tmp/uv-cache

# Документируем порт приложения
EXPOSE 8000

# Команда запуска
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
