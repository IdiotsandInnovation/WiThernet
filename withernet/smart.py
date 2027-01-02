"""Smart routing: watch live connections, spot bulk downloads and games.

Every tick the daemon samples all TCP/UDP sockets with `ss` and computes
per-connection throughput from the kernel's byte counters. From that it decides:

* **bulk** connections: sustained high-throughput downloads. Their process is
  moved onto Wi-Fi automatically, and (optionally) the remote host is learned
  so *any* new connection to it uses Wi-Fi.
* **realtime** connections: connected UDP to a public host on a non-web port
  (game servers, voice chat). Their process counts as a game/latency-sensitive
  app and is never auto-routed.
* **interactive**: everything else; left alone.

A TCP connection can't change interfaces mid-flight (its source address is
fixed), so a process only gets new connections over Wi-Fi once it's routed.
For apps that resume cleanly (Steam, torrent clients, package managers)
WiThernet can reset the in-flight bulk connections so they reconnect over Wi-Fi
right away.
"""

from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import dataclass, field

from .netutil import run

# Connected-UDP ports that are web/infra rather than realtime game/voice traffic.
NON_REALTIME_UDP_PORTS = {53, 67, 68, 123, 443, 853, 1900, 5353}
# Apps whose in-flight downloads would *fail* (not resume) if reset.
NEVER_RESET = {
    "firefox", "firefox-bin", "librewolf", "floorp", "zen", "chrome", "chromium",
    "chromium-browse", "brave", "brave-browser", "msedge", "vivaldi-bin", "opera",
    "epiphany", "WebKitNetworkP", "thunderbird", "Socket Process",
}
PER_FLOW_BULK_BYTES_S = 256 * 1024
ROUTED_FLOW_RESET_BYTES_S = 128 * 1024

_USERS_RE = re.compile(r'users:\(\("((?:[^"\\]|\\.)*)",pid=(\d+)')
_RX_RE = re.compile(r"\bbytes_received:(\d+)")
_TX_RE = re.compile(r"\bbytes_acked:(\d+)")


@dataclass
class Flow:
    proto: str
    local: str
    lport: int
    peer: str
    pport: int
    pid: int | None
    name: str
    rx: int = 0
    tx: int = 0
    rx_rate: float = 0.0
    tx_rate: float = 0.0
    path: str = "other"   # wifi | ethernet | local | other
    cls: str = "interactive"

    @property
    def key(self):
        return (self.proto, self.local, self.lport, self.peer, self.pport)

    def as_dict(self) -> dict:
        return {
            "proto": self.proto, "peer": self.peer, "pport": self.pport,
            "pid": self.pid, "name": self.name, "rx_rate": self.rx_rate,
            "tx_rate": self.tx_rate, "rx": self.rx, "path": self.path, "cls": self.cls,
        }


def _split_hostport(text: str) -> tuple[str, int] | None:
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        return None
    host = host.strip("[]")
    host = host.split("%", 1)[0]
    if host.startswith("::ffff:") and "." in host:
        host = host[7:]
    return host, int(port)


def parse_ss(output: str, proto: str) -> list[Flow]:
    """Parse `ss -HnOip` style one-line output (with a state filter, so no state column)."""
    flows = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        # Some ss builds still print a state column; skip it if present.
        if not parts[0].isdigit():
            parts = parts[1:]
            if len(parts) < 4:
                continue
        loc = _split_hostport(parts[2])
        rem = _split_hostport(parts[3])
        if not loc or not rem:
            continue
        m = _USERS_RE.search(line)
        flow = Flow(proto, loc[0], loc[1], rem[0], rem[1],
                    int(m.group(2)) if m else None,
                    m.group(1).encode().decode("unicode_escape") if m else "")
        rx = _RX_RE.search(line)
        tx = _TX_RE.search(line)
        flow.rx = int(rx.group(1)) if rx else 0
        flow.tx = int(tx.group(1)) if tx else 0
        flows.append(flow)
    return flows


def is_public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return ip.is_global


@dataclass
class ProcInfo:
    pid: int
    name: str
    eth_rx_rate: float = 0.0
    wifi_rx_rate: float = 0.0
    realtime: bool = False
    bulk_peers: set = field(default_factory=set)


class FlowMonitor:
    """Samples sockets and turns byte counters into rates."""

    def __init__(self) -> None:
        self.prev: dict = {}
        self.prev_time = 0.0

    @staticmethod
    def _ss(args: list[str]) -> str:
        try:
            return run(["ss", "-HnOp", *args], check=False)
        except FileNotFoundError:
            return ""

    def sample(self, wifi_addrs: set[str], eth_addrs: set[str]) -> list[Flow]:
        now = time.monotonic()
        flows = parse_ss(self._ss(["-ti", "state", "established"]), "tcp")
        flows += parse_ss(self._ss(["-u", "state", "established"]), "udp")
        dt = now - self.prev_time if self.prev_time else 0.0
        current = {}
        for f in flows:
            prev = self.prev.get(f.key)
            if prev and dt > 0:
                f.rx_rate = max(0.0, (f.rx - prev[0]) / dt)
                f.tx_rate = max(0.0, (f.tx - prev[1]) / dt)
            current[f.key] = (f.rx, f.tx)
            if f.local in wifi_addrs:
                f.path = "wifi"
            elif not is_public(f.peer):
                f.path = "local"
            elif f.local in eth_addrs:
                f.path = "ethernet"
            f.cls = classify(f)
        self.prev = current
        self.prev_time = now
        return flows


def classify(f: Flow) -> str:
    if f.proto == "udp":
        if is_public(f.peer) and f.pport not in NON_REALTIME_UDP_PORTS:
            return "realtime"
        return "interactive"
    if f.rx_rate >= PER_FLOW_BULK_BYTES_S:
        return "bulk"
    return "interactive"


def per_process(flows: list[Flow]) -> dict[int, ProcInfo]:
    out: dict[int, ProcInfo] = {}
    for f in flows:
        if f.pid is None:
            continue
        info = out.setdefault(f.pid, ProcInfo(f.pid, f.name))
        if f.cls == "realtime":
            info.realtime = True
        if f.path == "ethernet":
            info.eth_rx_rate += f.rx_rate
        elif f.path == "wifi":
            info.wifi_rx_rate += f.rx_rate
        if f.cls == "bulk" and f.path in ("ethernet", "wifi"):
            info.bulk_peers.add(f.peer)
    return out


def reset_flow(f: Flow) -> bool:
    """Ask the kernel to abort a TCP connection so the app reconnects (over Wi-Fi)."""
    if f.proto != "tcp":
        return False
    try:
        out = run(["ss", "-HK", "-tn", "state", "established",
                   "src", f.local, "sport", "=", f":{f.lport}",
                   "dst", f.peer, "dport", "=", f":{f.pport}"], check=False)
    except FileNotFoundError:
        return False
    return bool(out.strip())


@dataclass
class AutoState:
    pid: int
    name: str
    since: float
    last_active: float
    reason: str


class SmartEngine:
    """Decision state machine; the daemon supplies the process-moving primitives."""

    def __init__(self) -> None:
        self.monitor = FlowMonitor()
        self.flows: list[Flow] = []
        self.bulk_since: dict[int, float] = {}
        self.auto: dict[int, AutoState] = {}
        self.learned: dict[str, float] = {}   # peer ip -> expiry (monotonic)
        self.games: dict[int, str] = {}
        self.reset_log: list[dict] = []

    def learned_networks(self):
        now = time.monotonic()
        for ip, exp in list(self.learned.items()):
            if exp < now:
                del self.learned[ip]
        return sorted(self.learned)

    def step(self, daemon, cfg: dict, wifi_addrs: set[str], eth_addrs: set[str],
             wifi_ok: bool, wifi_v6: bool = True) -> None:
        now = time.monotonic()
        self.flows = self.monitor.sample(wifi_addrs, eth_addrs)
        procs_info = per_process(self.flows)
        threshold = cfg["smart_threshold_kbps"] * 1024
        excl_memo: dict = {}

        # Games / latency-sensitive apps.
        games = {}
        for pid, info in procs_info.items():
            if info.realtime or daemon.is_game(pid, excl_memo):
                games[pid] = info.name
        self.games = games
        game_peers = {f.peer for f in self.flows if f.pid in games}

        allow_new = cfg["smart_enabled"] and wifi_ok and (
            games or not cfg["smart_only_while_gaming"])

        # Detect sustained bulk downloads on Ethernet.
        for pid, info in procs_info.items():
            if pid in games or not cfg["smart_enabled"]:
                self.bulk_since.pop(pid, None)
                continue
            if info.eth_rx_rate >= threshold:
                start = self.bulk_since.setdefault(pid, now)
                if (allow_new and now - start >= cfg["smart_min_seconds"]
                        and not daemon.is_routed(pid) and daemon.may_auto_route(pid, info.name)):
                    if daemon.route_auto(pid):
                        self.auto[pid] = AutoState(pid, info.name, now, now,
                                                   f"{info.eth_rx_rate / 1048576:.1f} MB/s")
            else:
                self.bulk_since.pop(pid, None)
            # Learn bulk download servers (not ones a game is talking to).
            if cfg["smart_enabled"] and cfg["smart_learn_destinations"] and allow_new and (
                    pid in self.auto or daemon.is_routed(pid)):
                for peer in info.bulk_peers - game_peers:
                    if ":" in peer and not wifi_v6:
                        continue  # Wi-Fi can't carry IPv6; don't pin this host to it
                    self.learned[peer] = now + cfg["smart_cooldown_seconds"]

        # Keep auto-routed processes while active; release after the cooldown.
        for pid, st in list(self.auto.items()):
            info = procs_info.get(pid)
            if info and info.eth_rx_rate + info.wifi_rx_rate >= threshold / 4:
                st.last_active = now
            gone = not daemon.pid_alive(pid)
            idle = now - st.last_active >= cfg["smart_cooldown_seconds"]
            if gone or idle or pid in games or not cfg["smart_enabled"]:
                if not gone:
                    daemon.unroute_auto(pid, "game detected" if pid in games else "idle")
                del self.auto[pid]

        # Move in-flight bulk connections of routed apps over to Wi-Fi.
        if cfg["smart_reset_connections"] and wifi_ok:
            for f in self.flows:
                if (f.proto == "tcp" and f.path == "ethernet" and f.pid is not None
                        and f.rx_rate >= ROUTED_FLOW_RESET_BYTES_S
                        and f.pid not in games and f.name not in NEVER_RESET
                        and (daemon.is_routed(f.pid) or f.peer in self.learned)):
                    if reset_flow(f):
                        self.reset_log.append({"time": time.time(), "name": f.name,
                                               "peer": f.peer, "rate": f.rx_rate})
                        del self.reset_log[:-20]

    def status(self) -> dict:
        now = time.monotonic()
        flows = sorted(self.flows, key=lambda f: f.rx_rate + f.tx_rate, reverse=True)
        return {
            "connections": [f.as_dict() for f in flows[:40]],
            "connection_count": len(self.flows),
            "games": [{"pid": p, "name": n} for p, n in sorted(self.games.items())],
            "auto": [{"pid": s.pid, "name": s.name, "reason": s.reason,
                      "age": now - s.since, "idle": now - s.last_active}
                     for s in self.auto.values()],
            "learned": self.learned_networks(),
            "resets": self.reset_log[-5:],
        }
