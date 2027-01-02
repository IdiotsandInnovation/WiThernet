"""nftables + policy-routing plumbing.

How it works
------------
1. Packets from processes in the `withernet` cgroup (and packets to configured
   destinations) get a firewall mark in the nftables `output` route hook.
   Changing the mark there makes the kernel re-run the route lookup.
2. An `ip rule` sends marked packets to a private routing table whose default
   route points at the Wi-Fi gateway.
3. The source address was already picked for the Ethernet route, so marked
   packets leaving Wi-Fi are masqueraded to the Wi-Fi address.
4. Replies are counted via the conntrack mark so the GUI can show throughput.
"""

from __future__ import annotations

import ipaddress
import json
import os

from . import netutil
from .netutil import CommandError, run

TABLE = "withernet"
# Top-level cgroup (level 1 below the root). Overridable for the integration test.
CGROUP_NAME = os.environ.get("WITHERNET_CGROUP", "withernet")

BYPASS4 = ["127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "255.255.255.255/32"]
BYPASS6 = ["::1/128", "fe80::/10", "ff00::/8"]
LOCAL4 = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"]
LOCAL6 = ["fc00::/7"]


def _q(name: str) -> str:
    return '"' + name.replace('"', "") + '"'


def _elements(nets) -> str:
    return ", ".join(str(n) for n in nets)


def split_networks(nets) -> tuple[list, list]:
    v4, v6 = [], []
    for n in nets:
        n = ipaddress.ip_network(n, strict=False)
        (v4 if n.version == 4 else v6).append(n)
    return collapse(v4), collapse(v6)


def collapse(nets):
    return list(ipaddress.collapse_addresses(nets)) if nets else []


def build_ruleset(cfg: dict, wifi: str, dst4=(), dst6=(), auto4=(), auto6=(),
                  reject_v6: bool = False) -> str:
    """Return a complete, atomic nft script that (re)creates our table."""
    mark = f"0x{cfg['fwmark']:x}"
    bypass4 = BYPASS4 + (LOCAL4 if cfg["keep_local_traffic_direct"] else [])
    bypass6 = BYPASS6 + (LOCAL6 if cfg["keep_local_traffic_direct"] else [])
    b4, b6 = split_networks(bypass4 + bypass6)

    def set_block(name, typ, elems):
        body = f"\t\ttype {typ}\n\t\tflags interval\n\t\tauto-merge\n"
        if elems:
            body += f"\t\telements = {{ {_elements(elems)} }}\n"
        return f"\tset {name} {{\n{body}\t}}\n"

    return (
        f"table inet {TABLE} {{}}\n"
        f"delete table inet {TABLE}\n"
        f"table inet {TABLE} {{\n"
        f"\tcounter tx {{}}\n"
        f"\tcounter rx {{}}\n"
        + set_block("dst4", "ipv4_addr", dst4)
        + set_block("dst6", "ipv6_addr", dst6)
        + set_block("bypass4", "ipv4_addr", b4)
        + set_block("bypass6", "ipv6_addr", b6)
        + set_block("auto4", "ipv4_addr", auto4)
        + set_block("auto6", "ipv6_addr", auto6)
        + "\tchain output {\n"
        "\t\ttype route hook output priority mangle; policy accept;\n"
        # Don't touch traffic that already carries a mark (VPNs like Tailscale/WireGuard).
        "\t\tmeta mark != 0 return\n"
        "\t\toifname \"lo\" return\n"
        "\t\tip daddr @dst4 goto to_wifi\n"
        "\t\tip6 daddr @dst6 goto to_wifi\n"
        "\t\tip daddr @bypass4 return\n"
        "\t\tip6 daddr @bypass6 return\n"
        # Servers that smart routing learned are serving bulk downloads.
        "\t\tip daddr @auto4 goto to_wifi\n"
        "\t\tip6 daddr @auto6 goto to_wifi\n"
        f"\t\tsocket cgroupv2 level 1 {_q(CGROUP_NAME)} goto to_wifi\n"
        "\t}\n"
        "\tchain to_wifi {\n"
        + ("\t\tmeta nfproto ipv6 meta l4proto tcp reject with tcp reset\n"
           "\t\tmeta nfproto ipv6 reject with icmpv6 type admin-prohibited\n" if reject_v6 else "")
        + f"\t\tmeta mark set {mark} ct mark set {mark} counter name \"tx\"\n"
        "\t}\n"
        "\tchain input {\n"
        "\t\ttype filter hook input priority mangle; policy accept;\n"
        f"\t\tct mark {mark} counter name \"rx\"\n"
        "\t}\n"
        "\tchain postrouting {\n"
        "\t\ttype nat hook postrouting priority srcnat; policy accept;\n"
        f"\t\tmeta mark {mark} oifname {_q(wifi)} masquerade\n"
        "\t}\n"
        "}\n"
    )


def build_set_update(dst4, dst6, prefix: str = "dst") -> str:
    """Atomically replace the contents of the <prefix>4 / <prefix>6 sets."""
    script = f"flush set inet {TABLE} {prefix}4\nflush set inet {TABLE} {prefix}6\n"
    if dst4:
        script += f"add element inet {TABLE} {prefix}4 {{ {_elements(dst4)} }}\n"
    if dst6:
        script += f"add element inet {TABLE} {prefix}6 {{ {_elements(dst6)} }}\n"
    return script


def nft_apply(script: str) -> None:
    run(["nft", "-f", "-"], input_text=script)


def nft_remove() -> None:
    run(["nft", "delete", "table", "inet", TABLE], check=False)


def nft_counters() -> dict:
    """{'tx': bytes, 'rx': bytes}; zeros if the table is missing."""
    out = {"tx": 0, "rx": 0}
    try:
        data = json.loads(run(["nft", "-j", "list", "counters", "table", "inet", TABLE]))
    except (CommandError, json.JSONDecodeError, FileNotFoundError):
        return out
    for item in data.get("nftables", []):
        counter = item.get("counter")
        if counter and counter.get("name") in out:
            out[counter["name"]] = int(counter.get("bytes", 0))
    return out


def table_present() -> bool:
    try:
        run(["nft", "list", "table", "inet", TABLE])
        return True
    except (CommandError, FileNotFoundError):
        return False


# ---------------------------------------------------------------- ip rules

def _family_flag(family: int) -> str:
    return "-6" if family == 6 else "-4"


def ensure_ip_rule(cfg: dict) -> None:
    for fam in (4, 6):
        flag = _family_flag(fam)
        want = f"fwmark 0x{cfg['fwmark']:x} lookup {cfg['route_table']}"
        current = run(["ip", flag, "rule", "show", "priority", str(cfg["rule_priority"])],
                      check=False)
        if want in current and current.count("\n") <= 1:
            continue
        remove_ip_rule(cfg, families=(fam,))
        run(["ip", flag, "rule", "add", "fwmark", hex(cfg["fwmark"]), "table",
             str(cfg["route_table"]), "priority", str(cfg["rule_priority"])])


def remove_ip_rule(cfg: dict, families=(4, 6)) -> None:
    prio = str(cfg["rule_priority"])
    for fam in families:
        flag = _family_flag(fam)
        for _ in range(16):
            if not run(["ip", flag, "rule", "show", "priority", prio], check=False).strip():
                break
            run(["ip", flag, "rule", "del", "priority", prio], check=False)


def set_route_table(cfg: dict, wifi: str, gw4: str | None, gw6: str | None) -> str:
    """Program the private table. Returns a short human-readable route state."""
    table = str(cfg["route_table"])
    wifi_up = bool(gw4 or gw6)
    for fam, gw in ((4, gw4), (6, gw6)):
        flag = _family_flag(fam)
        run(["ip", flag, "route", "flush", "table", table], check=False)
        if gw:
            run(["ip", flag, "route", "replace", "default", "via", gw, "dev", wifi,
                 "table", table, "onlink"])
        elif wifi_up or not cfg["fallback_to_ethernet"]:
            # Wi-Fi is up but lacks this IP family (or the kill switch is on):
            # refuse instead of leaking the download onto Ethernet. Apps fall
            # back to the other family via happy-eyeballs.
            run(["ip", flag, "route", "replace", "unreachable", "default", "table", table])
        # else: empty table -> lookup falls through to main (Ethernet).
    if wifi_up:
        return "wifi"
    return "fallback" if cfg["fallback_to_ethernet"] else "blocked"


def flush_route_table(cfg: dict) -> None:
    for fam in (4, 6):
        run(["ip", _family_flag(fam), "route", "flush", "table", str(cfg["route_table"])],
            check=False)


# ---------------------------------------------------------------- sysctls

class SysctlGuard:
    """Applies sysctls and remembers the original values so they can be restored."""

    def __init__(self) -> None:
        self.saved: dict[str, str] = {}

    def set(self, key: str, value: str) -> None:
        cur = netutil.sysctl_get(key)
        if cur is None or cur == str(value):
            return
        self.saved.setdefault(key, cur)
        netutil.sysctl_set(key, value)

    def restore(self) -> None:
        for key, val in self.saved.items():
            try:
                netutil.sysctl_set(key, val)
            except OSError:
                pass
        self.saved.clear()


def apply_sysctls(guard: SysctlGuard, cfg: dict, wifi: str, eth: str | None) -> None:
    # Replies to masqueraded flows arrive on Wi-Fi from addresses whose route is via
    # Ethernet; strict reverse-path filtering would drop them.
    if netutil.sysctl_get(f"net/ipv4/conf/{wifi}/rp_filter") == "1":
        guard.set(f"net/ipv4/conf/{wifi}/rp_filter", "2")
    if netutil.sysctl_get("net/ipv4/conf/all/rp_filter") == "1":
        guard.set("net/ipv4/conf/all/rp_filter", "2")
    if cfg["fix_arp_flux"]:
        for dev in filter(None, (wifi, eth)):
            guard.set(f"net/ipv4/conf/{dev}/arp_ignore", "1")
            guard.set(f"net/ipv4/conf/{dev}/arp_announce", "2")
