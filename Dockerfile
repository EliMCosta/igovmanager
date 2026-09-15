FROM node:22-alpine AS assets
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci
COPY static ./static
COPY frontend ./frontend
COPY templates ./templates
COPY core ./core
COPY governance ./governance
COPY compliance ./compliance
COPY work ./work
COPY integrations ./integrations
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
RUN uv sync --frozen --no-dev --no-install-project \
    && rm /usr/local/bin/uv /usr/local/bin/uvx \
    && rm -rf /usr/local/lib/python3.13/ensurepip \
        /usr/local/lib/python3.13/site-packages/pip \
        /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13
COPY --chown=govtic:govtic . .
COPY --from=assets --chown=govtic:govtic /src/static/vendor ./static/vendor
COPY --from=assets --chown=govtic:govtic /src/static/css/govtic.css ./static/css/govtic.css
RUN DJANGO_SETTINGS_MODULE=config.test_settings .venv/bin/python manage.py compilemessages --ignore=.venv --verbosity=0
RUN chmod +x deploy/start-web.sh deploy/acceptance/init.sh deploy/acceptance/start-web.sh deploy/acceptance/start-worker.sh \
    && mkdir -p /app/staticfiles /app/private-media \
    && chown govtic:govtic /app /app/staticfiles /app/private-media
USER govtic
EXPOSE 8000
CMD ["./deploy/start-web.sh"]
