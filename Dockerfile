FROM node:22-alpine AS assets
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci
COPY static ./static
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.8 AS uv

FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"
RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl gettext libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system govtic \
    && useradd --system --gid govtic --home-dir /app govtic
COPY --from=uv /uv /uvx /usr/local/bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
COPY --from=assets /src/static/vendor ./static/vendor
RUN DJANGO_SETTINGS_MODULE=config.test_settings .venv/bin/python manage.py compilemessages --ignore=.venv --verbosity=0
RUN chmod +x deploy/start-web.sh deploy/acceptance/init.sh deploy/acceptance/start-web.sh deploy/acceptance/start-worker.sh \
    && mkdir -p /app/staticfiles /app/private-media \
    && chown -R govtic:govtic /app
USER govtic
EXPOSE 8000
CMD ["./deploy/start-web.sh"]
