# syntax=docker/dockerfile:1

ARG PYTHON_IMAGE="docker.io/library/python:3.12-slim"

FROM ${PYTHON_IMAGE} AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM builder AS test

RUN pip install --no-cache-dir "pytest>=8.0.0" "ruff>=0.8.0"

COPY pyproject.toml ./
COPY src ./src
COPY tests ./tests

RUN ruff check src tests && pytest -v

FROM ${PYTHON_IMAGE} AS runtime

ARG VERSION="0.0.1"
ARG PROGRAM="Mova MQTT Bridge"
ARG DESCRIPTION_DE="Python-zu-MQTT-Bridge zur Anbindung von Mova-Saugrobotern über die MOVAhome Cloud API an einen lokalen MQTT-Broker für FHEM"
ARG DESCRIPTION_EN="Python-to-MQTT bridge connecting Mova robot vacuums via the MOVAhome Cloud API to a local MQTT broker for FHEM"
ARG AUTHOR="Marko Oldenburg"
ARG CONTACT="development@cooltux.net"
ARG REPOSITORY="https://git.cooltux.net/fhem/mova-mqtt-bridge"
ARG GITHUB="https://github.com/fhem/mova-mqtt-bridge"
ARG LICENSE="GNU General Public License v3.0 (GPL-3.0-or-later)"
ARG LICENSE_SPDX="GPL-3.0-or-later"

LABEL org.opencontainers.image.title="${PROGRAM}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.description="${DESCRIPTION_EN}" \
      org.opencontainers.image.authors="${AUTHOR} <${CONTACT}>" \
      org.opencontainers.image.source="${REPOSITORY}" \
      org.opencontainers.image.url="${GITHUB}" \
      org.opencontainers.image.licenses="${LICENSE_SPDX}" \
      net.cooltux.description.de="${DESCRIPTION_DE}" \
      net.cooltux.description.en="${DESCRIPTION_EN}" \
      net.cooltux.license.full="${LICENSE}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH="/app/src" \
    DATA_DIR="/data" \
    HOME="/tmp"

RUN groupadd --gid 10001 mova \
    && useradd --uid 10001 --gid 10001 --home-dir /tmp --shell /usr/sbin/nologin --no-create-home mova \
    && mkdir -p /app /data \
    && chown 10001:10001 /data \
    && chmod 0750 /data

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY src /app/src

VOLUME ["/data"]

USER 10001:10001

ENTRYPOINT ["python", "-m", "bridge"]
