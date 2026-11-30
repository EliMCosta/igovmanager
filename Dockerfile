FROM node:22-alpine@sha256:0e1754758c2df4cfa3e68d59e2e1b7374bb7fd9ea6328eaaacf15cc934af8202 AS assets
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

FROM rust:1.88-slim@sha256:38bc5a86d998772d4aec2348656ed21438d20fcdce2795b56ca434cf21430d89 AS rust

FROM python:3.13.18-slim-trixie@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS python

FROM python AS native-builder
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo /usr/local/cargo
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH="/usr/local/cargo/bin:$PATH"
RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /native
COPY native/igov_native ./igov_native
RUN mkdir -p /wheels \
    && uv tool run --from "maturin==1.8.3" maturin build --release --locked --manifest-path /native/igov_native/Cargo.toml --out /wheels --interpreter /usr/local/bin/python3

FROM python AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"
RUN apt-get update \
    && apt-get upgrade --no-install-recommends -y \
    && apt-get install --no-install-recommends -y ca-certificates fonts-dejavu-core libpango-1.0-0 libpangoft2-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /usr/local/lib/python3.13/ensurepip \
        /usr/local/lib/python3.13/site-packages/pip \
        /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13 \
    && groupadd --system --gid 101 govtic \
    && useradd --system --gid govtic --home-dir /app govtic
RUN python -c 'import pyexpat; assert pyexpat.version_info >= (2, 9, 0), pyexpat.EXPAT_VERSION'
WORKDIR /app

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_LINK_MODE=copy uv sync --frozen --no-dev --no-install-project --no-python-downloads
COPY --from=native-builder /wheels /tmp/wheels
RUN uv pip install --no-deps --python /app/.venv/bin/python /tmp/wheels/igov_native-*.whl \
    && rm -rf /tmp/wheels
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
    && chown govtic:govtic /app /app/staticfiles /app/private-media \
    && chmod 750 /app/private-media

FROM base AS runtime
COPY --from=build --chown=govtic:govtic /app /app
# These administrative tools are not used by the application. Keep required
# shared libraries, but remove the affected CLI paths and all set-ID privileges.
RUN rm -f /usr/bin/infocmp /usr/bin/mount /usr/bin/umount /usr/bin/nsenter /usr/bin/unshare \
    && find /usr -xdev -type f -perm /6000 -exec chmod a-s {} +
USER govtic
EXPOSE 8000
CMD ["./deploy/start-web.sh"]
