"""Command-line interface: `withernet <command>`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from . import __version__, config, ipc, units


STATE_TEXT = {
    "active": "Active - routed traffic uses Wi-Fi",
    "fallback": "Wi-Fi down - routed traffic temporarily uses Ethernet",
    "blocked": "Wi-Fi down - routed traffic is paused (fallback disabled)",
    "disabled": "Disabled",
    "starting": "Starting",
    "error": "Error",
}


def cmd_status(args) -> int:
    st = ipc.request("status")
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print(f"State:     {STATE_TEXT.get(st['state'], st['state'])}")
    if st.get("error"):
        print(f"Error:     {st['error']}")
    u = args.unit or units.load_unit()
    rate = lambda v: units.format_rate(v, u)  # noqa: E731
    ifs = st.get("interfaces") or {}

    def link(key: str) -> str:
        s = ifs.get(key) or {}
        if not s:
            return ""
        return f"  down {rate(s.get('rx_rate', 0)):>10}  up {rate(s.get('tx_rate', 0)):>10}"

    ps = st.get("wifi_power_save")
    print(f"Wi-Fi:     {st.get('wifi_interface') or '-':<10}{link('wifi')}"
          + ("" if ps is None else "   power saving " + ("ON (slower)" if ps else "off")))
    print(f"           gateway {st.get('wifi_gateway') or '-'}"
          + (f" / {st['wifi_gateway6']}" if st.get("wifi_gateway6") else ""))
    print(f"Ethernet:  {st.get('ethernet_interface') or '-':<10}{link('ethernet')}")
    print(f"Routed:    down {units.format_size(st['rx_bytes'], u)} ({rate(st['rx_rate'])}), "
          f"up {units.format_size(st['tx_bytes'], u)} ({rate(st['tx_rate'])}) via Wi-Fi")
    games = st.get("games", [])
    print("Gaming:    " + (", ".join(sorted({g["name"] for g in games})) + " (kept on Ethernet)"
                           if games else "no game detected"))
    for a in st.get("auto", []):
        print(f"Smart:     {a['name']} (pid {a['pid']}) auto-routed, {a['reason']}")
    if st.get("learned"):
        print(f"Learned:   {', '.join(st['learned'][:8])}"
              + (" …" if len(st["learned"]) > 8 else ""))
    routed = st.get("routed", [])
    print(f"Routed processes ({len(routed)}):")
    for p in routed:
        print(f"  {p['pid']:>7}  {p['name']:<16} {p['reason']}")
    if args.connections:
        print("Connections (busiest first):")
        for c in st.get("connections", [])[:20]:
            print(f"  {c['name'][:16]:<16} {c['proto']} {c['peer']}:{c['pport']:<6} "
                  f"{rate(c['rx_rate']):>11}  {c['path']:<8} {c['cls']}")
    return 0


def cmd_run(args) -> int:
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if not args.command:
        print("usage: withernet run COMMAND [ARGS...]", file=sys.stderr)
        return 2
    ipc.request("attach", pid=os.getpid())
    exe = shutil.which(args.command[0]) or args.command[0]
    os.execv(exe, args.command)
    return 127  # not reached


def _edit_config(mutator) -> int:
    cfg = ipc.request("get_config")
    mutator(cfg)
    ipc.request("set_config", config=cfg)
    return 0


def cmd_enable(args, value: bool) -> int:
    ipc.request("set_enabled", enabled=value)
    print("WiThernet " + ("enabled" if value else "disabled"))
    return 0


def _list_cmd(key: str, add: bool):
    def handler(args) -> int:
        def mutate(cfg):
            for item in args.items:
                if add and item not in cfg[key]:
                    cfg[key].append(item)
                elif not add and item in cfg[key]:
                    cfg[key].remove(item)
        rc = _edit_config(mutate)
        print(f"{key}: {', '.join(ipc.request('get_config')[key]) or '(none)'}")
        return rc
    return handler


def cmd_unit(args) -> int:
    if args.unit:
        units.save_unit(args.unit)
    print(units.load_unit())
    return 0


def cmd_config(args) -> int:
    print(json.dumps(ipc.request("get_config"), indent=2))
    return 0


def cmd_import_config(args) -> int:
    """Root-only: write a config file directly (used by the GUI via pkexec)."""
    if os.geteuid() != 0:
        print("import-config must run as root", file=sys.stderr)
        return 1
    with open(args.file, encoding="utf-8") as fh:
        cfg = config.validate(json.load(fh))
    if args.allow_uid is not None and args.allow_uid not in cfg["allowed_users"]:
        cfg["allowed_users"].append(args.allow_uid)
    config.save(cfg)
    try:
        ipc.request("reload")
    except ipc.DaemonUnavailable:
        pass
    print(f"saved {config.CONFIG_PATH}")
    return 0


def cmd_cleanup(args) -> int:
    """Remove every rule WiThernet may have left behind (e.g. after a crash)."""
    from . import procs, rules
    if os.geteuid() != 0:
        print("cleanup must run as root", file=sys.stderr)
        return 1
    try:
        cfg = config.load()
    except config.ConfigError:
        cfg = dict(config.DEFAULTS)
    rules.nft_remove()
    rules.remove_ip_rule(cfg)
    rules.flush_route_table(cfg)
    cg = procs.CgroupManager(rules.CGROUP_NAME)
    if cg.exists():
        for pid in cg.members():
            cg.move(pid, "/")
        cg.remove()
    print("cleaned up")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="withernet",
        description="Send big downloads over Wi-Fi so Ethernet stays free for gaming.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")

    p = sub.add_parser("status", help="show what is being routed")
    p.add_argument("--json", action="store_true")
    p.add_argument("-c", "--connections", action="store_true",
                   help="also list live connections and how they're classified")
    p.add_argument("-u", "--unit", choices=units.UNITS,
                   help="speed unit for this call (default: your saved choice)")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("run", help="run a command with its traffic routed over Wi-Fi")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_run)

    sub.add_parser("enable", help="turn routing on").set_defaults(
        func=lambda a: cmd_enable(a, True))
    sub.add_parser("disable", help="turn routing off").set_defaults(
        func=lambda a: cmd_enable(a, False))

    for key, noun in (("processes", "app"), ("game_launchers", "launcher"),
                      ("destinations", "destination")):
        for add in (True, False):
            verb = "add" if add else "remove"
            p = sub.add_parser(f"{verb}-{noun}", help=f"{verb} {noun}(s) ({key})")
            p.add_argument("items", nargs="+")
            p.set_defaults(func=_list_cmd(key, add))

    sub.add_parser("config", help="print the active configuration").set_defaults(func=cmd_config)

    p = sub.add_parser("unit", help="show or set your preferred speed unit (Mbps, MB/s, MiB/s)")
    p.add_argument("unit", nargs="?", choices=units.UNITS)
    p.set_defaults(func=cmd_unit)

    p = sub.add_parser("import-config", help="(root) install a config file; used by the GUI")
    p.add_argument("file")
    p.add_argument("--allow-uid", type=int)
    p.set_defaults(func=cmd_import_config)

    sub.add_parser("cleanup", help="remove leftover rules (root)").set_defaults(func=cmd_cleanup)

    sub.add_parser("daemon", help="run the root daemon (normally started by systemd)")
    sub.add_parser("gui", help="open the settings window")

    args = parser.parse_args(argv)
    if args.cmd is None:
        parser.print_help()
        return 0
    if args.cmd == "daemon":
        from .daemon import main as daemon_main
        return daemon_main()
    if args.cmd == "gui":
        from .gui import main as gui_main
        return gui_main()
    try:
        return args.func(args)
    except ipc.DaemonUnavailable as exc:
        print(f"error: {exc}. Start it with: sudo systemctl start withernet", file=sys.stderr)
    except ipc.RequestFailed as exc:
        hint = " (run with sudo, or add yourself via the GUI)" if exc.code == "permission" else ""
        print(f"error: {exc}{hint}", file=sys.stderr)
    except (config.ConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    return 1
