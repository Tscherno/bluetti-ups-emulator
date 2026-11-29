# Changelog

## 0.2.3

- Fix the Dockerfile of 0.2.2, which did not build.
- The example config is now `config-example.yaml`; the Supervisor tried to read `config.example.yaml` as an
  add-on config and logged a warning on every store refresh.

## 0.2.2 (build broken, use 0.2.3)

- Health check via Docker HEALTHCHECK on the status page (replaces the obsolete watchdog setting).
- Removed options that only repeated the defaults.

## 0.2.1

- Watchdog checks the status page instead of the MQTT port (each probe opened a needless cloud connection).

## 0.2.0

- First release as Home Assistant add-on (status page in the sidebar via Ingress).
- Configuration through the add-on UI or `/addon_configs/<slug>/config.yaml`.
