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

FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
RUN apt-get update \
    && apt-get upgrade --no-install-recommends -y \
    && apt-get install --no-install-recommends -y ca-certificates curl libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /usr/local/lib/python3.13/ensurepip \
        /usr/local/lib/python3.13/site-packages/pip \
        /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13 \
    && groupadd --system govtic \
    && useradd --system --gid govtic --home-dir /app govtic
WORKDIR /app

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --no-install-project --no-python-downloads
RUN apt-get update \
    && apt-get install --no-install-recommends -y gettext \
    && rm -rf /var/lib/apt/lists/*
COPY manage.py LICENSE ./
COPY config ./config
COPY core ./core
COPY governance ./governance
COPY compliance ./compliance
COPY work ./work
COPY integrations ./integrations
COPY templates ./templates
COPY locale ./locale
COPY deploy ./deploy
COPY --from=assets /src/static ./static
RUN DJANGO_SETTINGS_MODULE=config.test_settings .venv/bin/python manage.py compilemessages --ignore=.venv --verbosity=0
RUN chmod +x deploy/start-web.sh deploy/acceptance/init.sh deploy/acceptance/start-web.sh deploy/acceptance/start-worker.sh \
    && find locale -name '*.po' -delete \
    && mkdir -p /app/staticfiles /app/private-media \
    && chown govtic:govtic /app /app/staticfiles /app/private-media

FROM base AS runtime
COPY --from=build --chown=govtic:govtic /app /app
USER govtic
EXPOSE 8000
CMD ["./deploy/start-web.sh"]
