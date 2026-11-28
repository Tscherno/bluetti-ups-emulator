"""Configuration (YAML) with sensible defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml


def _hostport(value: str, default_port: int) -> tuple[str, int]:
    value = str(value)
    if ":" in value:
        host, port = value.rsplit(":", 1)
        return host or "0.0.0.0", int(port)
    return value or "0.0.0.0", default_port


@dataclass
class BrokerConfig:
    listen_host: str = "0.0.0.0"
    listen_port: int = 18760
    mode: str = "proxy"                       # proxy | local
    upstream_host: str = "iotde.bluettipower.com"
    upstream_port: int = 18760
    upstream_fallback_ips: list[str] = field(default_factory=lambda: ["47.254.169.86"])
    dns_servers: list[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    connect_timeout: float = 5.0
    fallback_to_local: bool = True            # keep device data flowing when the cloud is unreachable
    cloud_retry_seconds: int = 300            # while in local fallback, how often to probe the cloud
    reconnect_only_when_online: bool = True   # never drop the session to go back to cloud while on battery
    passthrough_ports: list[int] = field(default_factory=list)  # e.g. [443] relayed 1:1 to upstream


@dataclass
class NutConfig:
    port: int | None = None
    ups_name: str = "ups"
    description: str = ""


@dataclass
class ApcConfig:
    port: int | None = None


@dataclass
class SnmpConfig:
    port: int | None = None          # UDP, standard is 161
    community: str = "public"


@dataclass
class DeviceConfig:
    name: str
    serial: str | None = None
    ip: str | None = None
    model: str | None = None
    capacity_wh: float | None = None
    nominal_w: float | None = None
    nut: NutConfig = field(default_factory=NutConfig)
    apcupsd: ApcConfig = field(default_factory=ApcConfig)
    snmp: SnmpConfig = field(default_factory=SnmpConfig)
    low_battery_percent: float | None = None
    low_runtime_minutes: float | None = None
    stale_seconds: float | None = None
    online_min_voltage: float | None = None
    runtime_source: str | None = None        # calculated | device
    nominal_voltage: float | None = None
    load_includes_dc: bool | None = None
    use_events: bool | None = None
    settings_check: bool | None = None
    stale_mode: str | None = None
    hold_max_minutes: float | None = None

    def matches(self, serial: str | None, ip: str | None, model: str | None) -> bool:
        if self.serial and serial:
            return self.serial.upper().endswith(serial.upper()) or serial.upper().endswith(self.serial.upper())
        if self.ip and ip:
            return self.ip == ip
        return False


@dataclass
class Defaults:
    low_battery_percent: float = 20.0
    low_runtime_minutes: float = 5.0
    stale_seconds: float = 180.0
    online_min_voltage: float = 100.0
    runtime_source: str = "calculated"
    nominal_voltage: float = 230.0
    load_includes_dc: bool = True
    use_events: bool = True          # react to instant grid_sw events instead of waiting for the 30 s report
    settings_check: bool = True      # warn when AC output is off or AC-ECO would switch it off on battery
    stale_mode: str = "hold"         # hold (extrapolate last state) | strict (stale -> shutdown if on battery)
    hold_max_minutes: float = 0      # 0 = hold as long as needed


@dataclass
class Config:
    broker: BrokerConfig = field(default_factory=BrokerConfig)
    defaults: Defaults = field(default_factory=Defaults)
    nut_bind: str = "0.0.0.0"
    nut_users: dict[str, str] = field(default_factory=lambda: {"monuser": "secret"})
    nut_require_auth: bool = False
    apc_bind: str = "0.0.0.0"
    snmp_bind: str = "0.0.0.0"
    http_host: str = "0.0.0.0"
    http_port: int | None = 8080
    capture_file: str | None = None
    state_file: str | None = None
    log_level: str = "INFO"
    hostname: str = "bluetti-ups"
    devices: list[DeviceConfig] = field(default_factory=list)

    def setting(self, dev: DeviceConfig | None, name: str) -> Any:
        if dev is not None and getattr(dev, name, None) is not None:
            return getattr(dev, name)
        return getattr(self.defaults, name)


def _sub(cls, data: dict | None):
    data = data or {}
    known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown {cls.__name__} keys: {', '.join(sorted(unknown))}")
    return cls(**known)


def load(path: str | None) -> Config:
    raw: dict = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
    elif path:
        raise FileNotFoundError(path)
    return from_dict(raw)


def from_dict(raw: dict) -> Config:
    cfg = Config()
    b = dict(raw.get("broker") or {})
    if "listen" in b:
        cfg.broker.listen_host, cfg.broker.listen_port = _hostport(b.pop("listen"), 18760)
    if "upstream" in b:
        cfg.broker.upstream_host, cfg.broker.upstream_port = _hostport(b.pop("upstream"), 18760)
    for k, v in b.items():
        if k not in BrokerConfig.__dataclass_fields__:
            raise ValueError(f"unknown broker key: {k}")
        setattr(cfg.broker, k, v)
    if cfg.broker.mode not in ("proxy", "local"):
        raise ValueError("broker.mode must be 'proxy' or 'local'")

    cfg.defaults = _sub(Defaults, raw.get("defaults"))
    if cfg.defaults.stale_mode not in ("hold", "strict"):
        raise ValueError("defaults.stale_mode must be 'hold' or 'strict'")

    nut = raw.get("nut") or {}
    cfg.nut_bind = nut.get("bind", cfg.nut_bind)
    if "users" in nut:
        cfg.nut_users = {str(k): str(v) for k, v in (nut["users"] or {}).items()}
    cfg.nut_require_auth = bool(nut.get("require_auth", cfg.nut_require_auth))
    cfg.apc_bind = (raw.get("apcupsd") or {}).get("bind", cfg.apc_bind)
    cfg.snmp_bind = (raw.get("snmp") or {}).get("bind", cfg.snmp_bind)

    http = raw.get("http", {"listen": "0.0.0.0:8080"})
    if http is False or http is None or (isinstance(http, dict) and http.get("enabled") is False):
        cfg.http_port = None
    else:
        cfg.http_host, cfg.http_port = _hostport(http.get("listen", "0.0.0.0:8080"), 8080)

    cfg.capture_file = raw.get("capture_file")
    cfg.state_file = raw.get("state_file")
    cfg.log_level = str(raw.get("log_level", cfg.log_level)).upper()
    cfg.hostname = raw.get("hostname", cfg.hostname)

    names: set[str] = set()
    apc_ports: set[int] = set()
    nut_names: dict[int, set[str]] = {}
    snmp_ports: set[int] = set()
    for i, d in enumerate(raw.get("devices") or []):
        d = dict(d)
        nut_d = d.pop("nut", None)
        apc_d = d.pop("apcupsd", None)
        snmp_d = d.pop("snmp", None)
        if "name" not in d:
            d["name"] = f"bluetti{i + 1}"
        if d.get("serial") is not None:
            d["serial"] = str(d["serial"])
        dev = _sub(DeviceConfig, d)
        if isinstance(nut_d, int):
            nut_d = {"port": nut_d}
        if isinstance(apc_d, int):
            apc_d = {"port": apc_d}
        dev.nut = _sub(NutConfig, nut_d)
        dev.apcupsd = _sub(ApcConfig, apc_d)
        if isinstance(snmp_d, int):
            snmp_d = {"port": snmp_d}
        dev.snmp = _sub(SnmpConfig, snmp_d)
        if dev.snmp.port is not None:
            if dev.snmp.port in snmp_ports:
                raise ValueError(f"SNMP port {dev.snmp.port} used twice")
            snmp_ports.add(dev.snmp.port)
        if not dev.serial and not dev.ip:
            raise ValueError(f"device {dev.name}: needs 'serial' or 'ip'")
        if dev.name in names:
            raise ValueError(f"duplicate device name {dev.name}")
        names.add(dev.name)
        if dev.apcupsd.port is not None:
            if dev.apcupsd.port in apc_ports or dev.apcupsd.port in nut_names:
                raise ValueError(f"apcupsd port {dev.apcupsd.port} used twice")
            apc_ports.add(dev.apcupsd.port)
        if dev.nut.port is not None:
            # several devices may share one NUT port as long as their ups_name differs
            if dev.nut.port in apc_ports:
                raise ValueError(f"port {dev.nut.port} used for NUT and apcupsd")
            taken = nut_names.setdefault(dev.nut.port, set())
            if dev.nut.ups_name in taken:
                raise ValueError(f"NUT port {dev.nut.port}: ups_name '{dev.nut.ups_name}' used twice")
            taken.add(dev.nut.ups_name)
        cfg.devices.append(dev)
    return cfg


# --------------------------------------------------------------------------- Home Assistant add-on
_HA_DEFAULT_KEYS = ("low_battery_percent", "low_runtime_minutes", "stale_seconds", "stale_mode", "settings_check",
                    "online_min_voltage", "use_events")


def ha_options_to_raw(opts: dict) -> dict:
    """Translate the flat add-on options (/data/options.json) into the YAML structure."""
    raw: dict = {
        "broker": {"mode": opts.get("mode", "proxy")},
        "defaults": {k: opts[k] for k in _HA_DEFAULT_KEYS if opts.get(k) is not None},
        "http": {"listen": f"0.0.0.0:{opts.get('http_port') or 8099}"},
        "state_file": "/data/state.json",
        "log_level": opts.get("log_level", "INFO"),
        "hostname": opts.get("hostname") or "homeassistant",
        "devices": [],
    }
    if opts.get("capture"):
        raw["capture_file"] = "/data/capture.jsonl"
    community = opts.get("snmp_community") or "public"
    for d in opts.get("devices") or []:
        dev = {k: d[k] for k in ("name", "ip", "serial", "model", "capacity_wh", "nominal_w") if d.get(k) not in (None, "")}
        if d.get("nut_port"):
            dev["nut"] = {"port": d["nut_port"], "ups_name": d.get("nut_ups_name") or "ups"}
        if d.get("apcupsd_port"):
            dev["apcupsd"] = {"port": d["apcupsd_port"]}
        if d.get("snmp_port"):
            dev["snmp"] = {"port": d["snmp_port"], "community": community}
        raw["devices"].append(dev)
    return raw


def load_ha_addon(options_path: str = "/data/options.json", yaml_path: str = "/config/config.yaml") -> tuple[Config, str]:
    """Add-on mode: a config.yaml in the add-on config folder wins over the UI options."""
    if os.path.exists(yaml_path):
        cfg = load(yaml_path)
        source = yaml_path
    else:
        import json
        with open(options_path, encoding="utf-8") as fh:
            cfg = from_dict(ha_options_to_raw(json.load(fh)))
        source = options_path
    if not cfg.state_file:
        cfg.state_file = "/data/state.json"
    return cfg, source
