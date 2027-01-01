"""Interface discovery, route inspection and sysctl helpers."""

from __future__ import annotations

import json
import os
import subprocess

SYS_NET = "/sys/class/net"
_VIRTUAL_PREFIXES = ("lo", "docker", "br-", "veth", "virbr", "tailscale", "tun", "tap",
                     "wg", "zt", "vmnet", "vboxnet", "lxc", "lxd", "podman", "cni", "flannel")


class CommandError(RuntimeError):
    pass


def run(args: list[str], input_text: str | None = None, check: bool = True) -> str:
    proc = subprocess.run(args, input=input_text, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise CommandError(f"{' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def list_interfaces() -> list[dict]:
    """All physical-looking interfaces with their type and state."""
    out = []
    try:
        names = sorted(os.listdir(SYS_NET))
    except FileNotFoundError:
        return out
    for name in names:
        if name.startswith(_VIRTUAL_PREFIXES):
            continue
        base = os.path.join(SYS_NET, name)
        wireless = os.path.isdir(os.path.join(base, "wireless")) or os.path.isdir(
            os.path.join(base, "phy80211"))
        try:
            with open(os.path.join(base, "operstate")) as fh:
                state = fh.read().strip()
        except OSError:
            state = "unknown"
        out.append({"name": name, "wireless": wireless, "state": state})
    return out


def default_routes(family: int = 4) -> list[dict]:
    flag = "-6" if family == 6 else "-4"
    try:
        data = json.loads(run(["ip", "-j", flag, "route", "show", "default"]) or "[]")
    except (CommandError, json.JSONDecodeError, FileNotFoundError):
        return []
    return data


def gateway_for(dev: str, family: int = 4) -> str | None:
    """Gateway of the main-table default route leaving through `dev`."""
    for route in default_routes(family):
        if route.get("dev") == dev and route.get("gateway"):
            return route["gateway"]
        for hop in route.get("nexthops", []) or []:
            if hop.get("dev") == dev and hop.get("gateway"):
                return hop["gateway"]
    return None


def addresses(dev: str, family: int = 4) -> list[str]:
    flag = "-6" if family == 6 else "-4"
    try:
        data = json.loads(run(["ip", "-j", flag, "addr", "show", "dev", dev]) or "[]")
    except (CommandError, json.JSONDecodeError, FileNotFoundError):
        return []
    out = []
    for link in data:
        for info in link.get("addr_info", []):
            if info.get("scope") == "global":
                out.append(f"{info['local']}/{info.get('prefixlen', 32)}")
    return out


def resolve_interfaces(cfg: dict) -> tuple[str | None, str | None]:
    """Return (wifi, ethernet) honoring config, falling back to auto-detection."""
    ifaces = list_interfaces()
    routed = {r.get("dev") for r in default_routes(4)} | {r.get("dev") for r in default_routes(6)}

    def pick(wireless: bool) -> str | None:
        cands = [i["name"] for i in ifaces if i["wireless"] == wireless]
        with_route = [c for c in cands if c in routed]
        if with_route:
            return with_route[0]
        up = [i["name"] for i in ifaces if i["wireless"] == wireless and i["state"] == "up"]
        return (up or cands or [None])[0]

    wifi = cfg["wifi_interface"] if cfg["wifi_interface"] != "auto" else pick(True)
    eth = cfg["ethernet_interface"] if cfg["ethernet_interface"] != "auto" else pick(False)
    return wifi, eth


def interface_exists(dev: str | None) -> bool:
    return bool(dev) and os.path.isdir(os.path.join(SYS_NET, dev))


def sysctl_path(key: str) -> str:
    """`key` uses slashes (net/ipv4/conf/eth0.100/rp_filter) so dotted ifnames work."""
    return "/proc/sys/" + key


def sysctl_get(key: str) -> str | None:
    try:
        with open(sysctl_path(key)) as fh:
            return fh.read().strip()
    except OSError:
        return None


def sysctl_set(key: str, value: str) -> None:
    with open(sysctl_path(key), "w") as fh:
        fh.write(str(value))


class InterfaceMeter:
    """Whole-interface throughput from the kernel's per-NIC byte counters."""

    def __init__(self) -> None:
        self.prev: dict[str, tuple[float, int, int]] = {}

    @staticmethod
    def _read(dev: str, name: str) -> int | None:
        try:
            with open(os.path.join(SYS_NET, dev, "statistics", name)) as fh:
                return int(fh.read())
        except (OSError, ValueError):
            return None

    def sample(self, dev: str | None, now: float) -> dict:
        """{'rx_rate', 'tx_rate', 'rx_bytes', 'tx_bytes'} for `dev` (zeros if unknown)."""
        out = {"rx_rate": 0.0, "tx_rate": 0.0, "rx_bytes": 0, "tx_bytes": 0}
        if not dev:
            return out
        rx, tx = self._read(dev, "rx_bytes"), self._read(dev, "tx_bytes")
        if rx is None or tx is None:
            self.prev.pop(dev, None)
            return out
        out["rx_bytes"], out["tx_bytes"] = rx, tx
        prev = self.prev.get(dev)
        if prev and now > prev[0]:
            dt = now - prev[0]
            out["rx_rate"] = max(0.0, (rx - prev[1]) / dt)
            out["tx_rate"] = max(0.0, (tx - prev[2]) / dt)
        self.prev[dev] = (now, rx, tx)
        return out


def wifi_power_save(dev: str) -> bool | None:
    """True/False for the adapter's power-save state, None if unknown (no `iw`)."""
    try:
        out = run(["iw", "dev", dev, "get", "power_save"], check=False)
    except FileNotFoundError:
        return None
    if "on" in out.split(":")[-1]:
        return True
    if "off" in out.split(":")[-1]:
        return False
    return None


def set_wifi_power_save(dev: str, enabled: bool) -> bool:
    try:
        run(["iw", "dev", dev, "set", "power_save", "on" if enabled else "off"])
        return True
    except (CommandError, FileNotFoundError):
        return False
