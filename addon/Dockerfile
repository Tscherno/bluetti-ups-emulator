# Built by the Home Assistant Supervisor; the source is taken from the release tag matching the add-on version.
ARG BUILD_FROM
FROM python:3.13-alpine

ARG BUILD_VERSION
RUN apk add --no-cache tzdata && pip install --no-cache-dir "PyYAML>=6"
ADD https://github.com/Tscherno/bluetti-ups-emulator/archive/refs/tags/v${BUILD_VERSION}.tar.gz /tmp/src.tar.gz
RUN mkdir -p /tmp/src /app \
    && tar -xzf /tmp/src.tar.gz -C /tmp/src --strip-components=1 \
    && mv /tmp/src/bluetti_ups /app/ \
    && rm -rf /tmp/src /tmp/src.tar.gz

WORKDIR /app
ENV PYTHONUNBUFFERED=1
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \n    CMD wget -q -O /dev/null http://127.0.0.1:8099/api/status || exit 1
CMD ["python", "-m", "bluetti_ups", "--ha-addon"]
