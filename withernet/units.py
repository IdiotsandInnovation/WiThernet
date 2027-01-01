"""Human-readable rates and sizes in the unit the user picked.

Three styles, chosen in the GUI (and `withernet status --unit`):

* ``Mbps``  - megabits per second, what ISPs and speed tests advertise
* ``MB/s``  - megabytes per second (10^6), what Steam shows
* ``MiB/s`` - mebibytes per second (2^20), what many Linux tools show
"""

from __future__ import annotations

import json
import os

UNITS = ("Mbps", "MB/s", "MiB/s")
DEFAULT_UNIT = "Mbps"
UNIT_LABELS = {
    "Mbps": "Megabits per second (Mbps)",
    "MB/s": "Megabytes per second (MB/s)",
    "MiB/s": "Mebibytes per second (MiB/s)",
}


def _settings_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "withernet", "settings.json")


def load_unit() -> str:
    """The current user's preferred unit (a per-user display setting)."""
    try:
        with open(_settings_path(), encoding="utf-8") as fh:
            unit = json.load(fh).get("unit")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_UNIT
    return unit if unit in UNITS else DEFAULT_UNIT


def save_unit(unit: str) -> None:
    if unit not in UNITS:
        raise ValueError(f"unknown unit {unit!r}")
    path = _settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        pass
    data["unit"] = unit
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def _num(value: float) -> str:
    if value >= 100:
        return f"{value:.0f}"
    if value >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}" if value > 0 else "0"


def format_rate(bytes_per_s: float, unit: str = DEFAULT_UNIT) -> str:
    b = max(0.0, float(bytes_per_s))
    if unit == "MB/s":
        if b < 1e6:
            return f"{_num(b / 1e3)} kB/s"
        return f"{_num(b / 1e6)} MB/s"
    if unit == "MiB/s":
        if b < 1048576:
            return f"{_num(b / 1024)} KiB/s"
        return f"{_num(b / 1048576)} MiB/s"
    bits = b * 8
    if bits >= 1e9:
        return f"{_num(bits / 1e9)} Gbps"
    if bits < 1e6:
        return f"{_num(bits / 1e3)} kbps"
    return f"{_num(bits / 1e6)} Mbps"


def format_size(n: float, unit: str = DEFAULT_UNIT) -> str:
    """Totals: decimal prefixes for Mbps/MB/s, binary ones for MiB/s."""
    n = max(0.0, float(n))
    if unit == "MiB/s":
        steps, base = ("B", "KiB", "MiB", "GiB", "TiB"), 1024.0
    else:
        steps, base = ("B", "kB", "MB", "GB", "TB"), 1000.0
    for i, name in enumerate(steps):
        if n < base or i == len(steps) - 1:
            return f"{n:.0f} {name}" if i == 0 else f"{_num(n)} {name}"
        n /= base
    return f"{n:.1f} {steps[-1]}"
