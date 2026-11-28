"""Checks of the power station's own settings that would defeat its use as a UPS."""
from __future__ import annotations

from .bluetti import DeviceState


def settings_warnings(state: DeviceState, max_age: float | None = None) -> list[str]:
    """Return human readable (German) warnings; empty when everything is fine or nothing is known yet."""
    p = state.profile
    out: list[str] = []

    def reg(addr: int):
        return state.reg(addr, max_age=max_age)

    if reg(p.ac_on) == 0:
        out.append("AC-Ausgang ist AUS – angeschlossene Geräte werden nicht versorgt")
    if reg(p.eco_ac) == 1:
        hours, thr = reg(p.eco_ac_hours), reg(p.eco_ac_threshold_w)
        detail = f" (nach {hours} h unter {thr} W)" if hours is not None and thr is not None else ""
        out.append(f"AC-ECO ist an – AC schaltet sich bei Stromausfall und geringer Last ab{detail}")
    return out
