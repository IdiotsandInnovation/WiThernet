"""The root daemon: keeps routing rules in place and sorts processes into the cgroup."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import select
import signal
import socket
import threading
import time

from . import __version__, config, netutil, procs, rules
from .ipc import peer_credentials

log = logging.getLogger("withernet")

TICK_SECONDS = 2.0
RESOLVE_SECONDS = 300.0
# Only processes living in these cgroup subtrees are ever moved. This keeps
# containers, VMs and other managers' processes untouched.
MOVABLE_PREFIXES = ("/user.slice/", "/system.slice/")


class Daemon:
    def __init__(self, config_path: str = config.CONFIG_PATH,
                 socket_path: str = config.SOCKET_PATH) -> None:
        self.config_path = config_path
        self.socket_path = socket_path
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.cfg = config.load(config_path)
        self.cgroup = procs.CgroupManager(rules.CGROUP_NAME)
        self.sysctls = rules.SysctlGuard()
        self.exec_monitor: procs.ExecMonitor | None = None

        # Routing state
        self.ruleset_key = None
        self.route_key = None
        self.dest_key = None
        self.active = False
        self.wifi = None
        self.eth = None
        self.gw4 = None
        self.gw6 = None
        self.route_state = "disabled"
        self.error: str | None = None

        # Destinations
        self.resolved: dict[str, list[str]] = {}
        self.last_resolve = 0.0

        # Process bookkeeping (all keyed by pid)
        self.roots: dict[int, str] = {}       # pid -> "match" | "attach"
        self.originals: dict[int, str] = {}   # pid -> cgroup it came from
        self.validated: set[int] = set()
        self.released: set[int] = set()       # pids we kicked out (don't re-add)

        # Counters
        self.counters = {"rx": 0, "tx": 0}
        self.rates = {"rx": 0.0, "tx": 0.0}
        self.counter_time = time.monotonic()

    # ------------------------------------------------------------ lifecycle

    def run(self) -> int:
        if os.geteuid() != 0:
            log.error("the daemon must run as root")
            return 1
        os.makedirs(os.path.dirname(self.socket_path), mode=0o755, exist_ok=True)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.stop_event.set())
        signal.signal(signal.SIGHUP, lambda *_: threading.Thread(
            target=self.reload, daemon=True).start())

        server = self._open_socket()
        threading.Thread(target=self._serve, args=(server,), daemon=True,
                         name="ipc").start()
        try:
            self.exec_monitor = procs.ExecMonitor()
            threading.Thread(target=self._watch_exec, daemon=True, name="exec").start()
        except OSError as exc:
            log.warning("process connector unavailable (%s); falling back to polling", exc)
            self.exec_monitor = None

        log.info("WiThernet %s started", __version__)
        try:
            while not self.stop_event.is_set():
                started = time.monotonic()
                try:
                    with self.lock:
                        self.tick()
                except Exception as exc:  # keep running; surface the error in status
                    log.exception("tick failed")
                    self.error = str(exc)
                self.stop_event.wait(max(0.2, TICK_SECONDS - (time.monotonic() - started)))
        finally:
            with self.lock:
                self.teardown()
            server.close()
            try:
                os.unlink(self.socket_path)
            except FileNotFoundError:
                pass
            if self.exec_monitor:
                self.exec_monitor.close()
            log.info("stopped; all routing changes reverted")
        return 0

    def reload(self) -> None:
        try:
            cfg = config.load(self.config_path)
        except config.ConfigError as exc:
            log.error("reload failed: %s", exc)
            self.error = str(exc)
            return
        self.set_config(cfg, persist=False)

    def set_config(self, cfg: dict, persist: bool = True) -> None:
        cfg = config.validate(cfg)
        with self.lock:
            if persist:
                config.save(cfg, self.config_path)
            self.cfg = cfg
            self.validated.clear()
            self.released.clear()
            self.last_resolve = 0.0
            self.ruleset_key = self.route_key = self.dest_key = None
            self.tick()
        log.info("configuration applied")

    # ------------------------------------------------------------ reconciliation

    def tick(self) -> None:
        cfg = self.cfg
        if not cfg["enabled"]:
            if self.active:
                self.teardown()
            self.route_state = "disabled"
            self.error = None
            return

        wifi, eth = netutil.resolve_interfaces(cfg)
        self.wifi, self.eth = wifi, eth
        if not netutil.interface_exists(wifi):
            # Without a Wi-Fi card there is nothing to route to; behave as if
            # Wi-Fi were down (fallback or block) but keep the plumbing ready.
            wifi = wifi or "wlan0"

        created = self.cgroup.ensure()
        cg_ino = os.stat(self.cgroup.path).st_ino

        ruleset_key = (wifi, cfg["fwmark"], cfg["keep_local_traffic_direct"], cg_ino)
        dst4, dst6 = self._destination_sets()
        if created or ruleset_key != self.ruleset_key or not rules.table_present():
            rules.nft_apply(rules.build_ruleset(cfg, wifi, dst4, dst6))
            self.ruleset_key = ruleset_key
            self.dest_key = (tuple(map(str, dst4)), tuple(map(str, dst6)))
        else:
            dest_key = (tuple(map(str, dst4)), tuple(map(str, dst6)))
            if dest_key != self.dest_key:
                rules.nft_apply(rules.build_set_update(dst4, dst6))
                self.dest_key = dest_key

        rules.ensure_ip_rule(cfg)

        gw4 = netutil.gateway_for(wifi, 4)
        gw6 = netutil.gateway_for(wifi, 6)
        route_key = (wifi, gw4, gw6, cfg["route_table"], cfg["fallback_to_ethernet"])
        if route_key != self.route_key:
            self.route_state = rules.set_route_table(cfg, wifi, gw4, gw6)
            self.route_key = route_key
            log.info("route table: wifi=%s gw4=%s gw6=%s -> %s", wifi, gw4, gw6,
                     self.route_state)
        self.gw4, self.gw6 = gw4, gw6

        if netutil.interface_exists(wifi):
            rules.apply_sysctls(self.sysctls, cfg, wifi, eth)

        self.active = True
        self.scan_processes()
        self._update_counters()
        self.error = None

    def teardown(self) -> None:
        cfg = self.cfg
        self.release_all()
        rules.nft_remove()
        rules.remove_ip_rule(cfg)
        rules.flush_route_table(cfg)
        self.sysctls.restore()
        self.cgroup.remove()
        self.active = False
        self.ruleset_key = self.route_key = self.dest_key = None
        self.rates = {"rx": 0.0, "tx": 0.0}

    # ------------------------------------------------------------ destinations

    def _destination_sets(self):
        nets = []
        hosts = []
        for entry in self.cfg["destinations"]:
            kind = config.classify_destination(entry)
            if isinstance(kind, str):
                hosts.append(kind)
            else:
                nets.append(kind)
        now = time.monotonic()
        if hosts and now - self.last_resolve > RESOLVE_SECONDS:
            self.last_resolve = now
            threading.Thread(target=self._resolve_hosts, args=(hosts,), daemon=True).start()
        for host in hosts:
            for addr in self.resolved.get(host, []):
                nets.append(ipaddress.ip_network(addr))
        return rules.split_networks(nets)

    def _resolve_hosts(self, hosts: list[str]) -> None:
        resolved = {}
        for host in hosts:
            try:
                infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
                resolved[host] = sorted({info[4][0] for info in infos})
            except OSError as exc:
                log.warning("could not resolve %s: %s", host, exc)
                resolved[host] = self.resolved.get(host, [])
        with self.lock:
            self.resolved = resolved

    # ------------------------------------------------------------ processes

    def _names(self, pid: int) -> set[str]:
        return procs.names(pid)

    def _excluded(self, pid: int, memo: dict) -> bool:
        """True if pid or any ancestor is a game launcher."""
        chain = []
        cur = pid
        result = False
        while cur and cur > 1:
            if cur in memo:
                result = memo[cur]
                break
            chain.append(cur)
            if procs.matches(self._names(cur), self.cfg["game_launchers"]):
                result = True
                break
            cur = procs.ppid(cur)
        for p in chain:
            memo[p] = result
        return result

    def _legit(self, pid: int, members: set[int], memo: dict) -> bool:
        """Should a pid currently in our cgroup stay there?"""
        if pid in memo:
            return memo[pid]
        memo[pid] = False  # guard against cycles from pid reuse
        ok = False
        if pid in self.validated:
            ok = True
        elif self.roots.get(pid) == "attach":
            ok = True
        elif procs.matches(self._names(pid), self.cfg["processes"]):
            ok = True
        else:
            parent = procs.ppid(pid)
            ok = bool(parent and parent in members and self._legit(parent, members, memo))
        memo[pid] = ok
        return ok

    def _movable(self, pid: int) -> bool:
        if pid == os.getpid() or procs.is_kernel_thread(pid):
            return False
        cg = procs.cgroup_of(pid)
        return bool(cg) and cg.startswith(MOVABLE_PREFIXES)

    def _move_in(self, pid: int, reason: str) -> None:
        orig = procs.cgroup_of(pid)
        if not orig or orig == self.cgroup.rel:
            return
        if self.cgroup.move(pid, self.cgroup.rel):
            self.originals[pid] = orig
            self.roots[pid] = reason
            self.validated.add(pid)
            log.info("routing %s (%s) over Wi-Fi [%s]", pid, procs.comm(pid), reason)

    def _original_for(self, pid: int) -> str:
        cur = pid
        for _ in range(64):
            if not cur or cur <= 1:
                break
            orig = self.originals.get(cur)
            if orig and procs.cgroup_exists(orig):
                return orig
            cur = procs.ppid(cur)
        return "/"

    def _move_out(self, pid: int, why: str) -> None:
        dest = self._original_for(pid)
        if self.cgroup.move(pid, dest):
            log.info("returning %s (%s) to Ethernet [%s] -> %s", pid, procs.comm(pid), why, dest)
        self.roots.pop(pid, None)
        self.originals.pop(pid, None)
        self.validated.discard(pid)
        self.released.add(pid)

    def scan_processes(self) -> None:
        members = set(self.cgroup.members())
        excl_memo: dict = {}
        legit_memo: dict = {}

        # Drop "match" roots that no longer match the configured list.
        for pid, reason in list(self.roots.items()):
            if reason == "match" and not procs.matches(self._names(pid), self.cfg["processes"]):
                self.roots.pop(pid, None)

        # 1. Evict anything under a game launcher, or no longer wanted.
        for pid in sorted(members):
            if self._excluded(pid, excl_memo):
                self._move_out(pid, "game launcher")
            elif not self._legit(pid, members, legit_memo):
                self._move_out(pid, "no longer configured")
            else:
                self.validated.add(pid)

        # 2. Pull in matching processes.
        patterns = self.cfg["processes"]
        if patterns:
            for pid in procs.all_pids():
                if pid in members or pid in self.released:
                    continue
                n = procs.names(pid, with_exe=False)
                if not procs.matches(n, patterns):
                    exe = procs.exe_name(pid)
                    if not exe or not procs.matches({exe}, patterns):
                        continue
                if self._movable(pid) and not self._excluded(pid, excl_memo):
                    self._move_in(pid, "match")

        # 3. Forget dead pids.
        alive = set(procs.all_pids())
        for store in (self.roots, self.originals):
            for pid in list(store):
                if pid not in alive:
                    store.pop(pid, None)
        self.validated &= alive
        self.released &= alive

    def handle_exec(self, pid: int) -> None:
        """Fast path for a single freshly exec'd process."""
        if not self.active:
            return
        cg = procs.cgroup_of(pid)
        if cg is None:
            return
        n = self._names(pid)
        if cg == self.cgroup.rel:
            if procs.matches(n, self.cfg["game_launchers"]) or self._excluded(pid, {}):
                self._move_out(pid, "game launcher")
            return
        if (pid not in self.released and procs.matches(n, self.cfg["processes"])
                and self._movable(pid) and not self._excluded(pid, {})):
            self._move_in(pid, "match")

    def attach(self, pid: int) -> None:
        if not self.active:
            raise RuntimeError("WiThernet is disabled")
        if not self._movable(pid):
            raise RuntimeError("process cannot be moved")
        self.released.discard(pid)
        self._move_in(pid, "attach")
        if procs.cgroup_of(pid) != self.cgroup.rel:
            raise RuntimeError("failed to move process into the WiThernet cgroup")

    def detach(self, pid: int) -> None:
        if procs.cgroup_of(pid) == self.cgroup.rel:
            self._move_out(pid, "detached")

    def release_all(self) -> None:
        if not self.cgroup.exists():
            return
        for pid in self.cgroup.members():
            self.cgroup.move(pid, self._original_for(pid))
        self.roots.clear()
        self.originals.clear()
        self.validated.clear()
        self.released.clear()

    def _watch_exec(self) -> None:
        mon = self.exec_monitor
        while not self.stop_event.is_set() and mon:
            try:
                ready, _, _ = select.select([mon], [], [], 1.0)
                if not ready:
                    continue
                pids = mon.read_exec_pids()
            except OSError as exc:
                log.warning("exec monitor error: %s", exc)
                time.sleep(1)
                continue
            if pids:
                with self.lock:
                    for pid in pids:
                        try:
                            self.handle_exec(pid)
                        except Exception:
                            log.exception("exec handling failed for %s", pid)

    # ------------------------------------------------------------ status

    def _update_counters(self) -> None:
        now = time.monotonic()
        counters = rules.nft_counters()
        dt = now - self.counter_time
        if dt > 0:
            for k in ("rx", "tx"):
                delta = counters[k] - self.counters[k]
                self.rates[k] = max(0.0, delta / dt) if delta >= 0 else 0.0
        self.counters = counters
        self.counter_time = now

    def status(self) -> dict:
        with self.lock:
            if not self.cfg["enabled"]:
                state = "disabled"
            elif self.error:
                state = "error"
            elif self.active:
                state = {"wifi": "active"}.get(self.route_state, self.route_state)
            else:
                state = "starting"
            routed = []
            if self.active:
                for pid in self.cgroup.members()[:500]:
                    routed.append({
                        "pid": pid,
                        "name": procs.comm(pid) or "?",
                        "reason": self.roots.get(pid, "child"),
                    })
            return {
                "version": __version__,
                "state": state,
                "enabled": self.cfg["enabled"],
                "wifi_interface": self.wifi,
                "ethernet_interface": self.eth,
                "wifi_gateway": self.gw4,
                "wifi_gateway6": self.gw6,
                "wifi_addresses": netutil.addresses(self.wifi) if self.wifi else [],
                "routed": routed,
                "rx_bytes": self.counters["rx"],
                "tx_bytes": self.counters["tx"],
                "rx_rate": self.rates["rx"],
                "tx_rate": self.rates["tx"],
                "resolved": self.resolved,
                "exec_monitor": self.exec_monitor is not None,
                "error": self.error,
            }

    # ------------------------------------------------------------ IPC

    def _open_socket(self) -> socket.socket:
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(self.socket_path)
        # Everyone may connect; each command checks the peer's credentials.
        os.chmod(self.socket_path, 0o666)
        sock.listen(16)
        return sock

    def _serve(self, server: socket.socket) -> None:
        while not self.stop_event.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10)
            try:
                peer_pid, peer_uid, _ = peer_credentials(conn)
                buf = b""
                while b"\n" not in buf and len(buf) < 1 << 20:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.split(b"\n", 1)[0] or b"{}")
                result = self._dispatch(req, peer_pid, peer_uid)
                reply = {"ok": True, "result": result}
            except PermissionError as exc:
                reply = {"ok": False, "error": str(exc), "code": "permission"}
            except (config.ConfigError, ValueError, RuntimeError) as exc:
                reply = {"ok": False, "error": str(exc), "code": "invalid"}
            except Exception as exc:
                log.exception("request failed")
                reply = {"ok": False, "error": str(exc), "code": "error"}
            try:
                conn.sendall(json.dumps(reply).encode() + b"\n")
            except OSError:
                pass

    def _authorize(self, uid: int) -> None:
        if uid != 0 and uid not in self.cfg["allowed_users"]:
            raise PermissionError("not authorized to change WiThernet settings")

    def _dispatch(self, req: dict, peer_pid: int, peer_uid: int):
        cmd = req.get("cmd")
        if cmd == "status":
            return self.status()
        if cmd == "get_config":
            with self.lock:
                return dict(self.cfg)
        if cmd == "set_config":
            self._authorize(peer_uid)
            new = req.get("config")
            # Non-root users can't grant themselves or others access.
            if peer_uid != 0 and isinstance(new, dict):
                new = dict(new)
                new["allowed_users"] = self.cfg["allowed_users"]
            self.set_config(new)
            return self.status()
        if cmd == "set_enabled":
            self._authorize(peer_uid)
            cfg = dict(self.cfg)
            cfg["enabled"] = bool(req.get("enabled"))
            self.set_config(cfg)
            return self.status()
        if cmd == "reload":
            self._authorize(peer_uid)
            self.reload()
            return self.status()
        if cmd in ("attach", "detach"):
            pid = int(req.get("pid", peer_pid))
            # A client may only (re)route itself; root may route anything.
            if peer_uid != 0 and pid != peer_pid:
                raise PermissionError("you may only attach your own process")
            with self.lock:
                (self.attach if cmd == "attach" else self.detach)(pid)
            return {"pid": pid}
        raise ValueError(f"unknown command: {cmd!r}")


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if os.environ.get("WITHERNET_DEBUG"):
        logging.getLogger().setLevel(logging.DEBUG)
    try:
        return Daemon().run()
    except config.ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return 1
