"""Configuration loading, validation and persistence."""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import tempfile

CONFIG_DIR = "/etc/withernet"
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
RUN_DIR = "/run/withernet"
SOCKET_PATH = os.path.join(RUN_DIR, "withernet.sock")

DEFAULTS: dict = {
    # Master switch. When false the daemon keeps running but removes all rules.
    "enabled": True,
    # "auto" picks the first wireless / first wired interface with a default route.
    "wifi_interface": "auto",
    "ethernet_interface": "auto",
    # Processes (matched by name) whose traffic is sent over Wi-Fi.
    # Children inherit the routing, except anything under a game launcher below.
    "processes": [
        "steam",
        "qbittorrent",
        "qbittorrent-nox",
        "transmission-gtk",
        "transmission-qt",
        "transmission-daemon",
        "deluged",
        "aria2c",
        "legendary",
        "gogdl",
    ],
    # Processes that are always put back on the normal (Ethernet) route, together
    # with all their descendants. This is what keeps games launched *by* Steam
    # (or Heroic/Lutris) on Ethernet while Steam's own downloads use Wi-Fi.
    "game_launchers": [
        "reaper",
        "steam-launch-wrapper",
        "SteamLaunchWrapper",
        "pressure-vessel-wrap",
        "pressure-vessel-adverb",
        "proton",
        "wine",
        "wine64",
        "wineserver",
        "wine64-preloader",
        "gamescope",
        "gamemoderun",
        "umu-run",
    ],
    # Extra destinations (IPs, CIDRs or hostnames) that always go over Wi-Fi,
    # regardless of which program connects to them. Hostnames are re-resolved
    # every few minutes.
    "destinations": [],
    # ---- Smart routing -------------------------------------------------
    # Watch live connections; automatically move apps doing sustained bulk
    # downloads onto Wi-Fi, and never touch games / voice chat.
    "smart_enabled": True,
    # A process downloading faster than this over Ethernet ...
    "smart_threshold_kbps": 2048,
    # ... for at least this long is moved to Wi-Fi.
    "smart_min_seconds": 5,
    # Auto-routed apps return to Ethernet after being idle this long.
    "smart_cooldown_seconds": 180,
    # Remember the servers bulk downloads come from, so new connections to them
    # from any app go over Wi-Fi too.
    "smart_learn_destinations": True,
    # Reset in-flight bulk connections of routed apps so they reconnect over
    # Wi-Fi straight away (skipped for browsers, whose downloads would fail).
    "smart_reset_connections": True,
    # Only auto-route while a game / latency-sensitive app is detected.
    "smart_only_while_gaming": False,
    # Programs smart routing must never move (streaming, remote desktop, voice).
    "never_auto_route": [
        "sshd", "ssh", "Discord", "discord", "moonlight", "Moonlight", "MoonlightWeb",
        "sunshine", "parsecd", "rustdesk", "tailscaled", "NetworkManager",
        "systemd-resolve", "zoom", "teams", "obs",
    ],
    # If Wi-Fi drops: true = routed apps fall back to Ethernet,
    # false = routed apps lose connectivity (downloads pause) until Wi-Fi returns.
    "fallback_to_ethernet": True,
    # Keep LAN / VPN / container traffic (RFC1918, CGNAT, link-local) on its normal route.
    "keep_local_traffic_direct": True,
    # When both NICs are on the same subnet Linux answers ARP for the Wi-Fi IP on
    # the Ethernet port, which silently sends Wi-Fi downloads back over Ethernet.
    # This sets arp_ignore=1 / arp_announce=2 to prevent it.
    "fix_arp_flux": True,
    # Turn off the Wi-Fi adapter's power saving while WiThernet is active. Power
    # saving (on by default in NetworkManager) caps download speed badly,
    # especially on Intel cards. The previous setting is restored on stop.
    "wifi_full_speed": True,
    # Non-root UIDs allowed to change settings through the daemon socket.
    "allowed_users": [],
    # Low-level knobs. The mark deliberately avoids Tailscale's 0xff0000 mask.
    "fwmark": 0x5754,
    "route_table": 5754,
    "rule_priority": 5100,
}

_IFNAME_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,15}$")
_PROCNAME_RE = re.compile(r"^[^/\x00\n]{1,255}$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9-_]{1,63}\.)*[A-Za-z0-9-_]{1,63}\.?$")


class ConfigError(ValueError):
    pass


def _str_list(value, name, pattern=None) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{name} must be a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(f"{name} entries must be strings")
        item = item.strip()
        if not item:
            continue
        if pattern is not None and not pattern.match(item):
            raise ConfigError(f"invalid entry in {name}: {item!r}")
        if item not in out:
            out.append(item)
    return out


def classify_destination(entry: str):
    """Return an ip_network for IP/CIDR entries, or the hostname string."""
    try:
        return ipaddress.ip_network(entry, strict=False)
    except ValueError:
        pass
    if _HOST_RE.match(entry):
        return entry.rstrip(".").lower()
    raise ConfigError(f"invalid destination: {entry!r}")


def validate(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    cfg = copy.deepcopy(DEFAULTS)
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    cfg.update(raw)

    for key in ("enabled", "fallback_to_ethernet", "keep_local_traffic_direct", "fix_arp_flux",
                "wifi_full_speed", "smart_enabled", "smart_learn_destinations", "smart_reset_connections",
                "smart_only_while_gaming"):
        if not isinstance(cfg[key], bool):
            raise ConfigError(f"{key} must be true or false")
    for key in ("wifi_interface", "ethernet_interface"):
        val = cfg[key]
        if not isinstance(val, str) or not (val == "auto" or _IFNAME_RE.match(val)):
            raise ConfigError(f"{key} must be 'auto' or an interface name")
    cfg["processes"] = _str_list(cfg["processes"], "processes", _PROCNAME_RE)
    cfg["game_launchers"] = _str_list(cfg["game_launchers"], "game_launchers", _PROCNAME_RE)
    cfg["never_auto_route"] = _str_list(cfg["never_auto_route"], "never_auto_route",
                                        _PROCNAME_RE)
    cfg["destinations"] = _str_list(cfg["destinations"], "destinations")
    for d in cfg["destinations"]:
        classify_destination(d)
    if not isinstance(cfg["allowed_users"], list) or not all(
        isinstance(u, int) and u >= 0 for u in cfg["allowed_users"]
    ):
        raise ConfigError("allowed_users must be a list of numeric UIDs")
    for key, lo, hi in (
        ("fwmark", 1, 0xFFFFFFFF),
        ("route_table", 1, 0xFFFFFFFE),
        ("rule_priority", 1, 32765),
        ("smart_threshold_kbps", 64, 10_000_000),
        ("smart_min_seconds", 1, 3600),
        ("smart_cooldown_seconds", 10, 86400),
    ):
        val = cfg[key]
        if not isinstance(val, int) or isinstance(val, bool) or not lo <= val <= hi:
            raise ConfigError(f"{key} must be an integer in [{lo}, {hi}]")
    if cfg["route_table"] in (253, 254, 255):
        raise ConfigError("route_table must not be a reserved table (253-255)")
    if cfg["wifi_interface"] != "auto" and cfg["wifi_interface"] == cfg["ethernet_interface"]:
        raise ConfigError("Wi-Fi and Ethernet interfaces must differ")
    return cfg


def load(path: str = CONFIG_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return validate(raw)


def save(cfg: dict, path: str = CONFIG_PATH) -> None:
    cfg = validate(cfg)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
