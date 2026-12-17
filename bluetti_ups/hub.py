"""Central registry: maps incoming device sessions to configured UPS devices."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field

from .bluetti import (ADDR_BYTES, DecodeError, DeviceState, decode_event, decode_read_response, decode_report,
                      parse_topic)
from .config import Config, DeviceConfig
from .ups import UpsSnapshot, UpsTracker, build_snapshot

log = logging.getLogger(__name__)


@dataclass
class Entry:
    config: DeviceConfig | None
    state: DeviceState
    tracker: UpsTracker = field(default_factory=UpsTracker)
    warnings: list[str] = field(default_factory=list)


class Hub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.entries: list[Entry] = []
        for dev in cfg.devices:
            self.entries.append(Entry(dev, DeviceState(key=dev.name, model=dev.model, serial=dev.serial,
                                                       peer_ip=dev.ip)))
        self._capture = open(cfg.capture_file, "a", encoding="utf-8") if cfg.capture_file else None
        self._last_save = 0.0
        self._load_state()

    # ----------------------------------------------------------------- persistence
    def _load_state(self) -> None:
        if not self.cfg.state_file or not os.path.exists(self.cfg.state_file):
            return
        try:
            with open(self.cfg.state_file, encoding="utf-8") as fh:
                data = json.load(fh)
            for e in self.entries:
                if e.config and e.config.name in data:
                    e.tracker.load_dict(data[e.config.name])
                    lg = e.tracker.last_good
                    if lg:
                        log.info("%s: restored last state from %s (%s, %s %%)", e.config.name,
                                 time.strftime("%H:%M:%S", time.localtime(e.tracker.last_good_time)),
                                 "on battery" if lg.on_battery else "online", lg.charge)
        except Exception as exc:  # noqa: BLE001 - a broken state file must never stop the service
            log.warning("could not read state file %s: %s", self.cfg.state_file, exc)

    def _save_state(self, now: float) -> None:
        if not self.cfg.state_file or now - self._last_save < 15:
            return
        self._last_save = now
        data = {e.config.name: e.tracker.to_dict() for e in self.entries if e.config}
        tmp = self.cfg.state_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.cfg.state_file)
        except OSError as exc:
            log.warning("could not write state file: %s", exc)

    # ----------------------------------------------------------------- lookup
    def resolve(self, serial: str | None, ip: str | None, model: str | None) -> Entry:
        # 1. configured by serial, 2. configured by ip, 3. already-known unconfigured device
        for e in self.entries:
            if e.config and e.config.serial and serial and e.config.matches(serial, None, model):
                return e
        for e in self.entries:
            if e.config and e.config.ip and ip and e.config.ip == ip and not (
                    e.config.serial and serial and not e.config.matches(serial, None, model)):
                return e
        for e in self.entries:
            if e.config is None and ((serial and e.state.serial == serial) or (not serial and e.state.peer_ip == ip)):
                return e
        key = serial or ip or "unknown"
        log.warning("unconfigured device %s (model=%s ip=%s) - add it to the config to expose it as UPS",
                    key, model, ip)
        e = Entry(None, DeviceState(key=key, model=model, serial=serial, peer_ip=ip))
        self.entries.append(e)
        return e

    def by_name(self, name: str) -> Entry | None:
        for e in self.entries:
            if e.config and e.config.name == name:
                return e
        return None

    # ----------------------------------------------------------------- data in
    def on_publish(self, entry: Entry | None, peer_ip: str, topic: str, payload: bytes,
                   direction: str = "up") -> Entry | None:
        """Handle one MQTT PUBLISH seen on a device session. Returns the (possibly re-resolved) entry."""
        t = parse_topic(topic)
        if t and direction == "up":
            _, model, serial = t
            if entry is None or (entry.state.serial and entry.state.serial != serial):
                entry = self.resolve(serial, peer_ip, model)
            entry.state.model = model
            entry.state.serial = serial
            entry.state.peer_ip = peer_ip
        self._write_capture(entry, peer_ip, direction, topic, payload)
        if direction != "up" or entry is None:
            return entry
        self._decode(entry, topic, payload)
        if entry.config:
            snap = self.snapshot(entry)  # updates transfer tracking / logs right away
            if not snap.stale and snap.warnings != entry.warnings:
                for w in snap.warnings:
                    if w not in entry.warnings:
                        log.warning("%s: check settings: %s", self.label(entry), w)
                for w in entry.warnings:
                    if w not in snap.warnings:
                        log.info("%s: resolved: %s", self.label(entry), w)
                entry.warnings = list(snap.warnings)
        return entry

    def _decode(self, entry: Entry, topic: str, payload: bytes) -> None:
        # modbus address byte varies by model/sub-unit (Elite 0x01, FP 0x00/0x29); events use 0x01
        kind = payload[11] if len(payload) > 11 and payload[10] in ADDR_BYTES else None
        try:
            if kind == 0x49:
                fields = decode_event(payload)
                old = entry.state.event("grid_sw")
                entry.state.apply_event(fields)
                if ("grid_sw" in fields and (old is None or old[0] != fields["grid_sw"]) and entry.config
                        and self.cfg.setting(entry.config, "use_events")):
                    log.warning("%s: event grid_sw=%s (%s)", self.label(entry), fields["grid_sw"],
                                "grid lost" if fields["grid_sw"] == "0" else "grid present")
                return
            if kind == 0x03:
                if payload[10] == 0x00:
                    # FP-style read response: the start register is not echoed, so the block cannot be
                    # placed safely; the periodic write blocks (function 0x10) carry the same registers.
                    entry.state.polls += 1
                    return
                entry.state.apply(decode_read_response(payload), poll=True)
                return
            block = decode_report(payload)
        except DecodeError as exc:
            entry.state.decode_errors += 1
            entry.state.last_error = str(exc)
            log.debug("%s: undecodable payload on %s: %s (%s)", entry.state.key, topic, exc, payload[:40].hex())
            return
        first = entry.state.reports == 0
        entry.state.apply(block)
        if first:
            log.info("%s: first report (model %s, serial %s, registers %d..%d)", self.label(entry),
                     entry.state.model, entry.state.serial, block.start, block.start + len(block.values) - 1)

    def _write_capture(self, entry, peer_ip, direction, topic, payload) -> None:
        if not self._capture:
            return
        rec = {"t": round(time.time(), 3), "ip": peer_ip, "dev": entry.state.key if entry else None,
               "dir": direction, "topic": topic, "hex": payload.hex()}
        self._capture.write(json.dumps(rec) + "\n")
        self._capture.flush()

    # ----------------------------------------------------------------- data out
    def snapshot(self, entry: Entry) -> UpsSnapshot:
        assert entry.config is not None
        snap = build_snapshot(self.cfg, entry.config, entry.state, entry.tracker)
        if not snap.stale:
            self._save_state(time.time())
        return snap

    def label(self, entry: Entry) -> str:
        return entry.config.name if entry.config else f"[unconfigured {entry.state.key}]"
