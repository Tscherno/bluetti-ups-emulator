"""Turn raw Bluetti registers into a UPS view (status flags, charge, runtime, load)."""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field, replace

from .bluetti import DeviceState, profile_for
from .checks import settings_warnings
from .config import Config, DeviceConfig

log = logging.getLogger(__name__)

# A real UPS cuts its output after FSD, which restarts the driver and clears the flag. A BLUETTI never does,
# so after an FSD while on line power (e.g. `upsmon -c fsd` as a test) the flag would stay until the emulator
# restarts and shut the clients down again as soon as they boot. Clear it once the device is on line power
# and no NUT client has been logged in for this long (long enough for pollers like apcupsd to see it).
FSD_IDLE_CLEAR_SECONDS = 120.0


@dataclass
class UpsSnapshot:
    name: str
    stale: bool
    online: bool = True
    on_battery: bool = False
    low_battery: bool = False
    charging: bool = False
    discharging: bool = False
    fsd: bool = False
    charge: float | None = None
    runtime_s: float | None = None
    load_pct: float | None = None
    load_w: float | None = None
    ac_out_w: float | None = None
    dc_out_w: float | None = None
    grid_in_w: float | None = None
    pv_in_w: float | None = None
    input_voltage: float | None = None
    battery_voltage: float | None = None
    battery_current: float | None = None
    output_voltage: float | None = None
    ac_output_on: bool | None = None
    nominal_w: float = 0.0
    nominal_voltage: float = 230.0
    capacity_wh: float = 0.0
    low_battery_percent: float = 20.0
    low_runtime_minutes: float = 5.0
    model: str = "Bluetti"
    serial: str = ""
    age_s: float | None = None
    transfers: int = 0
    on_battery_since: float | None = None
    cumulative_on_battery_s: float = 0.0
    last_transfer_off: float | None = None
    started: float = 0.0
    estimated: bool = False   # live data missing; values held/extrapolated from the last good snapshot
    warnings: list[str] = field(default_factory=list)  # settings of the station that defeat UPS use

    @property
    def alarm_text(self) -> str | None:
        parts = list(self.warnings)
        if self.estimated:
            parts.append(f"No data from device for {int(self.age_s or 0)} s - values estimated")
        return "; ".join(parts) or None

    @property
    def nut_status(self) -> str:
        flags = []
        if self.fsd:
            flags.append("FSD")
        flags.append("OB" if self.on_battery else "OL")
        if self.discharging:
            flags.append("DISCHRG")
        elif self.charging:
            flags.append("CHRG")
        if self.low_battery:
            flags.append("LB")
        return " ".join(flags)


@dataclass
class UpsTracker:
    """Per-device state that has to survive between snapshots (transfers, FSD)."""

    started: float = field(default_factory=time.time)
    transfers: int = 0
    on_battery_since: float | None = None
    cumulative_on_battery_s: float = 0.0
    last_transfer_off: float | None = None
    fsd: bool = False
    nut_idle_since: float | None = None  # last NUT login of this device ended (not persisted)
    last_good: UpsSnapshot | None = None
    last_good_time: float = 0.0

    def remember(self, snap: UpsSnapshot, now: float) -> None:
        self.last_good = replace(snap)
        self.last_good_time = now

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in ("transfers", "on_battery_since", "cumulative_on_battery_s",
                                           "last_transfer_off", "last_good_time")}
        d["last_good"] = asdict(self.last_good) if self.last_good else None
        return d

    def load_dict(self, d: dict) -> None:
        for k in ("transfers", "on_battery_since", "cumulative_on_battery_s", "last_transfer_off", "last_good_time"):
            if k in d:
                setattr(self, k, d[k])
        if d.get("last_good"):
            known = UpsSnapshot.__dataclass_fields__
            self.last_good = UpsSnapshot(**{k: v for k, v in d["last_good"].items() if k in known})

    def clear_stale_fsd(self, on_battery: bool, now: float, name: str = "") -> None:
        if (self.fsd and not on_battery and self.nut_idle_since is not None
                and now - self.nut_idle_since >= FSD_IDLE_CLEAR_SECONDS):
            self.fsd = False
            log.warning("%s: FSD cleared - on line power and no NUT client logged in for %d s",
                        name, now - self.nut_idle_since)

    def update(self, on_battery: bool, now: float, name: str = "") -> None:
        if on_battery and self.on_battery_since is None:
            self.on_battery_since = now
            self.transfers += 1
            log.warning("%s: power failure detected (transfer #%d)", name, self.transfers)
        elif not on_battery and self.on_battery_since is not None:
            self.cumulative_on_battery_s += now - self.on_battery_since
            self.on_battery_since = None
            self.last_transfer_off = now
            self.fsd = False
            log.warning("%s: power restored", name)


def build_snapshot(cfg: Config, dev: DeviceConfig, state: DeviceState | None, tracker: UpsTracker,
                   now: float | None = None) -> UpsSnapshot:
    now = now or time.time()
    s = cfg.setting
    model = (state.model if state and state.model else None) or dev.model or "Bluetti"
    prof = profile_for(model)
    snap = UpsSnapshot(
        name=dev.name,
        stale=True,
        model=model,
        serial=(state.serial if state and state.serial else dev.serial) or "",
        nominal_w=float(dev.nominal_w or prof.nominal_w or 0),
        capacity_wh=float(dev.capacity_wh or prof.capacity_wh or 0),
        nominal_voltage=float(s(dev, "nominal_voltage")),
        low_battery_percent=float(s(dev, "low_battery_percent")),
        low_runtime_minutes=float(s(dev, "low_runtime_minutes")),
        transfers=tracker.transfers,
        started=tracker.started,
    )
    stale_after = float(s(dev, "stale_seconds"))
    if state is None or not state.last_report:
        return _without_data(cfg, dev, snap, tracker, now)
    snap.age_s = now - state.last_report
    snap.stale = snap.age_s > stale_after

    def reg(addr: int):
        return state.reg(addr, max_age=stale_after)

    snap.charge = _f(reg(prof.soc))
    if s(dev, "settings_check"):
        snap.warnings = settings_warnings(state, stale_after)
    if snap.charge is None:  # events alone keep last_report fresh, but without SOC there is no UPS view
        snap.stale = True
    if snap.stale:
        return _without_data(cfg, dev, snap, tracker, now)
    snap.ac_out_w = _f(reg(prof.ac_out_w))
    snap.dc_out_w = _f(reg(prof.dc_out_w))
    snap.grid_in_w = _f(reg(prof.grid_in_w))
    snap.pv_in_w = _f(reg(prof.pv_in_w))
    v = reg(prof.grid_voltage)
    snap.input_voltage = v / 10.0 if v is not None else None
    ac_on = reg(prof.ac_on)
    snap.ac_output_on = bool(ac_on) if ac_on is not None else None

    bv, ba = reg(prof.battery_v), reg(prof.battery_a)
    snap.battery_voltage = bv / 100.0 if bv else None
    snap.battery_current = ba / 10.0 if ba is not None else None

    # --- line state: voltage is authoritative, grid power is the fallback; a newer grid_sw event
    # (sent instantly, registers only every 30 s) overrides both
    if snap.input_voltage is not None:
        snap.online = snap.input_voltage >= float(s(dev, "online_min_voltage"))
    elif snap.grid_in_w is not None:
        snap.online = snap.grid_in_w > 0
    ev = state.event("grid_sw") if s(dev, "use_events") else None
    if ev is not None and now - ev[1] <= stale_after:
        reg_t = state.reg_time.get(prof.grid_voltage, 0.0)
        if ev[1] > reg_t:
            snap.online = ev[0] != "0"
            if not snap.online:
                snap.input_voltage = 0.0
            elif snap.input_voltage is not None and snap.input_voltage < float(s(dev, "online_min_voltage")):
                snap.input_voltage = None  # grid is back, voltage not reported yet
                snap.grid_in_w = None
    snap.on_battery = not snap.online

    load = (snap.ac_out_w or 0) + ((snap.dc_out_w or 0) if s(dev, "load_includes_dc") else 0)
    snap.load_w = load if (snap.ac_out_w is not None or snap.dc_out_w is not None) else None
    if snap.load_w is not None and snap.nominal_w:
        snap.load_pct = min(100.0 * snap.load_w / snap.nominal_w, 200.0)
    snap.output_voltage = snap.nominal_voltage if snap.ac_output_on in (None, True) else 0.0

    # --- runtime
    runtime = None
    if s(dev, "runtime_source") == "device":
        raw = reg(prof.time_remaining)
        if raw is not None:
            runtime = raw * 167 / 10000 * 3600  # factor from ha-bluetti-local, unverified
    if runtime is None and snap.charge is not None and snap.capacity_wh:
        # usable energy / current draw; 90 % inverter efficiency, floor of 10 W so idle != infinite
        energy_wh = snap.capacity_wh * snap.charge / 100.0 * 0.9
        draw = max(snap.load_w or 0.0, 10.0)
        runtime = energy_wh / draw * 3600
    snap.runtime_s = min(runtime, 99 * 3600) if runtime is not None else None

    # --- flags
    snap.discharging = snap.on_battery
    snap.charging = (snap.online and snap.charge is not None and snap.charge < 100
                     and ((snap.grid_in_w or 0) + (snap.pv_in_w or 0)) > (snap.load_w or 0) + 5)
    low_by_charge = snap.charge is not None and snap.charge <= snap.low_battery_percent
    low_by_time = snap.runtime_s is not None and snap.runtime_s <= snap.low_runtime_minutes * 60
    snap.low_battery = snap.on_battery and (low_by_charge or low_by_time)

    tracker.update(snap.on_battery, now, dev.name)
    tracker.clear_stale_fsd(snap.on_battery, now, dev.name)
    _fill_tracker(snap, tracker, now)
    tracker.remember(snap, now)
    return snap


def _fill_tracker(snap: UpsSnapshot, tracker: UpsTracker, now: float) -> None:
    snap.transfers = tracker.transfers
    snap.on_battery_since = tracker.on_battery_since
    snap.cumulative_on_battery_s = tracker.cumulative_on_battery_s + (
        now - tracker.on_battery_since if tracker.on_battery_since else 0)
    snap.last_transfer_off = tracker.last_transfer_off
    snap.fsd = tracker.fsd


def _without_data(cfg: Config, dev: DeviceConfig, snap: UpsSnapshot, tracker: UpsTracker,
                  now: float) -> UpsSnapshot:
    """No fresh data from the device.

    hold   (default): keep the last known line state. On battery, extrapolate charge and runtime from the
                      last load, so LB / shutdown comes when the estimate says so - not at once, not never.
    strict:           online -> report stale (NUT DATA-STALE / apcupsd COMMLOST);
                      on battery -> report OB + LB so clients shut down right away.
    """
    lg = tracker.last_good
    max_hold = float(cfg.setting(dev, "hold_max_minutes")) * 60
    if lg is None or (max_hold and now - tracker.last_good_time > max_hold):
        return snap
    est = replace(lg, stale=True, estimated=True, age_s=now - tracker.last_good_time,
                  low_battery_percent=snap.low_battery_percent, low_runtime_minutes=snap.low_runtime_minutes)
    if cfg.setting(dev, "stale_mode") == "strict":
        if not lg.on_battery:
            return snap
        est.low_battery = True
    elif lg.on_battery and lg.charge is not None and est.capacity_wh:
        hours = (now - tracker.last_good_time) / 3600
        draw = max(lg.load_w or 0.0, 10.0)
        est.charge = max(0.0, lg.charge - draw * hours / 0.9 / est.capacity_wh * 100)
        est.runtime_s = est.capacity_wh * est.charge / 100 * 0.9 / draw * 3600
        est.low_battery = (est.charge <= est.low_battery_percent
                           or est.runtime_s <= est.low_runtime_minutes * 60)
    est.battery_voltage = est.battery_current = None
    _fill_tracker(est, tracker, now)
    return est


def _f(v):
    return float(v) if v is not None else None
