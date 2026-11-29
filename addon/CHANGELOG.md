# Changelog

## 0.2.2

- Health check via Docker HEALTHCHECK on the status page (replaces the obsolete watchdog setting).
- Removed options that only repeated the defaults.

## 0.2.1

- Watchdog checks the status page instead of the MQTT port (each probe opened a needless cloud connection).

## 0.2.0

- First release as Home Assistant add-on (status page in the sidebar via Ingress).
- Configuration through the add-on UI or `/addon_configs/<slug>/config.yaml`.
