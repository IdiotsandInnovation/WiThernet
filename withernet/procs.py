"""Process discovery, cgroup membership and exec-event monitoring."""

from __future__ import annotations

import errno
import logging
import os
import socket
import struct

log = logging.getLogger("withernet.procs")

CGROUP_ROOT = "/sys/fs/cgroup"
COMM_LEN = 15  # kernel truncates /proc/<pid>/comm to 15 characters


# ---------------------------------------------------------------- /proc helpers

def _read(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return None


def all_pids() -> list[int]:
    return [int(d) for d in os.listdir("/proc") if d.isdigit()]


def comm(pid: int) -> str | None:
    val = _read(f"/proc/{pid}/comm")
    return val.strip() if val is not None else None


def ppid(pid: int) -> int | None:
    stat = _read(f"/proc/{pid}/stat")
    if not stat:
        return None
    # comm may contain spaces/parens; fields resume after the last ')'.
    try:
        return int(stat[stat.rindex(")") + 2:].split()[1])
    except (ValueError, IndexError):
        return None


def argv0(pid: int) -> str | None:
    cmd = _read(f"/proc/{pid}/cmdline")
    if not cmd:
        return None
    return os.path.basename(cmd.split("\x00", 1)[0]) or None


def exe_name(pid: int) -> str | None:
    try:
        return os.path.basename(os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)"))
    except OSError:
        return None


def names(pid: int, with_exe: bool = True) -> set[str]:
    out = {n for n in (comm(pid), argv0(pid)) if n}
    if with_exe:
        exe = exe_name(pid)
        if exe:
            out.add(exe)
    return out


def matches(pid_names: set[str], patterns) -> bool:
    for pat in patterns:
        if pat in pid_names:
            return True
        if len(pat) > COMM_LEN and pat[:COMM_LEN] in pid_names:
            return True
    return False


def cgroup_of(pid: int) -> str | None:
    """cgroup v2 path relative to the hierarchy root, e.g. '/user.slice/...'."""
    data = _read(f"/proc/{pid}/cgroup")
    if not data:
        return None
    for line in data.splitlines():
        if line.startswith("0::"):
            return line[3:]
    return None


def is_kernel_thread(pid: int) -> bool:
    return pid == 2 or ppid(pid) == 2


def process_table() -> list[dict]:
    """Lightweight list of user-visible processes, for the GUI picker."""
    out = []
    for pid in all_pids():
        if is_kernel_thread(pid):
            continue
        name = comm(pid)
        if not name:
            continue
        out.append({"pid": pid, "name": name, "argv0": argv0(pid) or name})
    return out


# ---------------------------------------------------------------- cgroup

class CgroupManager:
    """Owns /sys/fs/cgroup/withernet and moves processes in and out of it."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.path = os.path.join(CGROUP_ROOT, name)
        self.rel = "/" + name

    def ensure(self) -> bool:
        """Create the cgroup. Returns True if it was newly created."""
        try:
            os.mkdir(self.path, 0o755)
            return True
        except FileExistsError:
            return False

    def exists(self) -> bool:
        return os.path.isdir(self.path)

    def members(self) -> list[int]:
        data = _read(os.path.join(self.path, "cgroup.procs"))
        if not data:
            return []
        return [int(x) for x in data.split()]

    @staticmethod
    def move(pid: int, rel_dest: str) -> bool:
        dest = os.path.join(CGROUP_ROOT, rel_dest.lstrip("/"), "cgroup.procs")
        try:
            with open(dest, "w") as fh:
                fh.write(str(pid))
            return True
        except OSError as exc:
            if exc.errno not in (errno.ESRCH, errno.ENOENT):
                log.debug("moving %s to %s failed: %s", pid, rel_dest, exc)
            return False

    def remove(self) -> None:
        try:
            os.rmdir(self.path)
        except OSError as exc:
            log.debug("could not remove cgroup %s: %s", self.path, exc)


def cgroup_exists(rel: str) -> bool:
    return os.path.isdir(os.path.join(CGROUP_ROOT, rel.lstrip("/")))


# ---------------------------------------------------------------- proc connector

NETLINK_CONNECTOR = 11
CN_IDX_PROC = 1
CN_VAL_PROC = 1
PROC_CN_MCAST_LISTEN = 1
PROC_CN_MCAST_IGNORE = 2
PROC_EVENT_EXEC = 0x00000002
NLMSG_DONE = 3
_NLMSGHDR = struct.Struct("=IHHII")
_CNMSG = struct.Struct("=IIIIHH")
_EVHDR = struct.Struct("=IIQ")


class ExecMonitor:
    """Delivers exec() events instantly via the kernel process connector.

    This lets the daemon reroute a game launched from Steam within
    microseconds instead of waiting for the next /proc scan.
    """

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_CONNECTOR)
        self.sock.bind((0, CN_IDX_PROC))
        self._control(PROC_CN_MCAST_LISTEN)

    def _control(self, op: int) -> None:
        payload = struct.pack("=I", op)
        cn = _CNMSG.pack(CN_IDX_PROC, CN_VAL_PROC, 0, 0, len(payload), 0)
        hdr = _NLMSGHDR.pack(_NLMSGHDR.size + len(cn) + len(payload), NLMSG_DONE, 0, 0, 0)
        self.sock.send(hdr + cn + payload)

    def fileno(self) -> int:
        return self.sock.fileno()

    def read_exec_pids(self) -> list[int]:
        data = self.sock.recv(65536)
        pids = []
        offset = 0
        while offset + _NLMSGHDR.size <= len(data):
            length = _NLMSGHDR.unpack_from(data, offset)[0]
            if length < _NLMSGHDR.size:
                break
            ev = offset + _NLMSGHDR.size + _CNMSG.size
            if ev + _EVHDR.size + 8 <= offset + length:
                what = _EVHDR.unpack_from(data, ev)[0]
                if what == PROC_EVENT_EXEC:
                    _pid, tgid = struct.unpack_from("=ii", data, ev + _EVHDR.size)
                    pids.append(tgid)
            offset += (length + 3) & ~3
        return pids

    def close(self) -> None:
        try:
            self._control(PROC_CN_MCAST_IGNORE)
        except OSError:
            pass
        self.sock.close()
