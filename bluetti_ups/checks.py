"""Checks of the power station's own settings that would defeat its use as a UPS."""
from __future__ import annotations

from .bluetti import DeviceState


def settings_warnings(state: DeviceState, max_age: float | None = None) -> list[str]:
    """Return human readable warnings; empty when everything is fine or nothing is known yet."""
    p = state.profile
    out: list[str] = []

    def reg(addr: int):
        return state.reg(addr, max_age=max_age)

    if reg(p.ac_on) == 0:
        out.append("AC output is OFF - connected devices are not powered")
    if reg(p.eco_ac) == 1:
        hours, thr = reg(p.eco_ac_hours), reg(p.eco_ac_threshold_w)
        detail = f" (after {hours} h below {thr} W)" if hours is not None and thr is not None else ""
        out.append(f"AC ECO is ON - AC output switches off on battery at low load{detail}")
    return out
