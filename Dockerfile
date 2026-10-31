FROM node:22-alpine@sha256:0a7108bf6c7bf5de370ffb1a3ed6be93d405b43ff159f681a8d18c0e2bc2e402 AS assets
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

FROM ghcr.io/astral-sh/uv:0.8@sha256:1d31be550ff927957472b2a491dc3de1ea9b5c2d319a9cea5b6a48021e2990a6 AS uv

FROM python:3.13.15-slim-trixie@sha256:9d2e5553305c7c7b0097999bb17187c69b921ccd6bc9d40e4bb5ebe652c00285 AS python

FROM python AS expat-build
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential debhelper docbook-to-man docbook2x \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/build-runtime-expat.sh /build-runtime-expat.sh
RUN sh /build-runtime-expat.sh

FROM python AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
COPY --from=expat-build /out/libexpat1_*.deb /tmp/expat/
RUN apt-get update \
    && apt-get upgrade --no-install-recommends -y \
    && apt-get install --no-install-recommends -y /tmp/expat/*.deb ca-certificates fonts-dejavu-core libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /tmp/expat \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /usr/local/lib/python3.13/ensurepip \
        /usr/local/lib/python3.13/site-packages/pip \
        /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13 \
    && groupadd --system govtic \
    && useradd --system --gid govtic --home-dir /app govtic
COPY --from=expat-build /out/python/ /usr/local/
RUN python -c 'import pyexpat; assert pyexpat.version_info >= (2, 8, 4), pyexpat.EXPAT_VERSION'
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
RUN .venv/bin/django-admin compilemessages --ignore=.venv --verbosity=0
RUN chmod +x deploy/start-web.sh deploy/acceptance/init.sh deploy/acceptance/start-web.sh deploy/acceptance/start-worker.sh \
    && find locale -name '*.po' -delete \
    && mkdir -p /app/staticfiles /app/private-media \
    && chown govtic:govtic /app /app/staticfiles /app/private-media

FROM base AS runtime
COPY --from=build --chown=govtic:govtic /app /app
# These administrative tools are not used by the application. Keep required
# shared libraries, but remove the affected CLI paths and all set-ID privileges.
RUN rm -f /usr/bin/infocmp /usr/bin/mount /usr/bin/umount /usr/bin/nsenter /usr/bin/unshare \
    && find /usr -xdev -type f -perm /6000 -exec chmod a-s {} +
USER govtic
EXPOSE 8000
CMD ["./deploy/start-web.sh"]
