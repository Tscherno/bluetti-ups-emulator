FROM python:3.13-alpine

WORKDIR /app
COPY requirements.txt .
RUN apk add --no-cache tzdata && pip install --no-cache-dir -r requirements.txt
COPY bluetti_ups ./bluetti_ups

ENV BLUETTI_UPS_CONFIG=/config/config.yaml \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Berlin
VOLUME ["/config", "/data"]
EXPOSE 18760 3493 3551 8080 161/udp

CMD ["python", "-m", "bluetti_ups"]
