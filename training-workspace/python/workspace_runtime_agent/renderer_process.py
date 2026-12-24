"""Linux kernel identity for the managed code-server HTTP listener."""
from __future__ import annotations

import os
import re
import socket
import struct
from pathlib import Path


def peer_process(writer, expected_uid: int) -> int | None:
    raw_socket = writer.get_extra_info("socket")
    option = getattr(socket, "SO_PEERCRED", None)
    if raw_socket is None or option is None:
        return None
    try:
        pid, uid, _gid = struct.unpack(
            "3i", raw_socket.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
        )
    except (OSError, ValueError, struct.error):
        return None
    return pid if pid > 0 and uid == expected_uid else None


def _stat(path: Path) -> tuple[int, int]:
    # Linux /proc/stat comm may contain spaces or parentheses.
    suffix = path.read_text(encoding="ascii").rsplit(")", 1)[1].split()
    return int(suffix[1]), int(suffix[19])


def _scope(path: Path, container_id: str | None) -> str:
    entries = [line[3:] for line in path.read_text(encoding="ascii").splitlines() if line.startswith("0::")]
    if len(entries) != 1 or (container_id is not None and container_id not in entries[0]):
        raise ValueError("process cgroup differs from managed runtime")
    return entries[0]


def _listener_inodes(path: Path, port: int) -> set[str]:
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        table = path / "net" / name
        try:
            contents = table.read_text(encoding="ascii").splitlines()[1:]
        except FileNotFoundError:
            if name == "tcp6":
                continue
            raise
        for line in contents:
            columns = line.split()
            if len(columns) < 10:
                raise ValueError("process socket table malformed")
            if columns[3] == "0A" and int(columns[1].rsplit(":", 1)[1], 16) == port:
                inode = columns[9]
                if not inode.isascii() or not inode.isdigit() or int(inode) < 1:
                    raise ValueError("process listener inode invalid")
                inodes.add(inode)
    return inodes


def verify_listener(
    *, container_id: str, init_pid: int, peer_pid: int, port: int, proc_root: Path = Path("/proc"),
    require_container_cgroup: bool = True,
) -> tuple[int, int] | None:
    if (
        re.fullmatch(r"[0-9a-f]{64}", container_id) is None
        or any(type(value) is not int or value < 1 for value in (init_pid, peer_pid, port))
        or port > 65535
    ):
        return None
    init, peer = proc_root / str(init_pid), proc_root / str(peer_pid)
    try:
        _ppid, init_started = _stat(init / "stat")
        wrapper_pid, peer_started = _stat(peer / "stat")
        if init_started < 1 or peer_started < init_started or wrapper_pid < 1 or peer_pid == init_pid:
            return None
        cgroup_identity = container_id if require_container_cgroup else None
        if _scope(init / "cgroup", cgroup_identity) != _scope(peer / "cgroup", cgroup_identity):
            return None
        if os.readlink(init / "ns" / "net") != os.readlink(peer / "ns" / "net"):
            return None
        if os.readlink(peer / "exe") != "/usr/lib/code-server/lib/node":
            return None
        # The shipped code-server wrapper forks its immutable entry module.
        # Reject another Node program (including a user terminal/extension).
        argv = (peer / "cmdline").read_bytes().split(b"\x00")
        if len(argv) < 2 or argv[1] not in {
            b"/usr/lib/code-server/out/node/entry", b"/usr/lib/code-server/out/node/entry.js",
        }:
            return None
        wrapper = proc_root / str(wrapper_pid)
        if os.readlink(wrapper / "exe") != "/usr/lib/code-server/lib/node":
            return None
        wrapper_parent, wrapper_started = _stat(wrapper / "stat")
        if not init_started <= wrapper_started <= peer_started:
            return None
        if wrapper_pid != init_pid and wrapper_parent != init_pid:
            return None
        if _scope(wrapper / "cgroup", cgroup_identity) != _scope(init / "cgroup", cgroup_identity):
            return None
        # Require every listener on the managed code-server port to belong to
        # this peer. A separate runtime process or SO_REUSEPORT listener fails.
        inodes = _listener_inodes(peer, port)
        if not inodes:
            return None
        owned = set()
        entries = tuple((peer / "fd").iterdir())
        if len(entries) > 65536:
            return None
        for fd in entries:
            try:
                link = os.readlink(fd)
            except FileNotFoundError:
                continue
            match = re.fullmatch(r"socket:\[([0-9]+)\]", link)
            if match:
                owned.add(match.group(1))
        if not inodes <= owned:
            return None
        if (_stat(peer / "stat") != (wrapper_pid, peer_started)
                or _stat(wrapper / "stat")[1] != wrapper_started
                or _stat(init / "stat")[1] != init_started):
            return None
        return peer_pid, peer_started
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


def _namespace_pid(path: Path, host_pid: int) -> int:
    rows = [line.split()[1:] for line in (path / "status").read_text(encoding="ascii").splitlines()
            if line.startswith("NSpid:")]
    if len(rows) != 1 or len(rows[0]) < 2 or int(rows[0][0]) != host_pid:
        raise ValueError("process namespace identity unavailable")
    return int(rows[0][-1])


def verify_extension_peer(
    *, server_identity: tuple[int, int], peer_pid: int,
    expected_process: tuple[int, int], proc_root: Path = Path("/proc"),
) -> bool:
    server_pid, server_start = server_identity
    expected_pid, expected_start = expected_process
    if any(type(value) is not int or value < 1 for value in (
        server_pid, server_start, peer_pid, expected_pid, expected_start
    )) or peer_pid == server_pid:
        return False
    server, peer = proc_root / str(server_pid), proc_root / str(peer_pid)
    try:
        if _stat(server / "stat")[1] != server_start:
            return False
        # The trusted HTTP process forked this actual generation directly.
        if _stat(peer / "stat") != (server_pid, expected_start):
            return False
        if _scope(peer / "cgroup", None) != _scope(server / "cgroup", None):
            return False
        if _namespace_pid(peer, peer_pid) != expected_pid:
            return False
        return (_stat(peer / "stat") == (server_pid, expected_start)
                and _stat(server / "stat")[1] == server_start)
    except (OSError, ValueError, IndexError, UnicodeError):
        return False


def namespace_identity(
    *, container_id: str, init_pid: int, peer_pid: int, proc_root: Path = Path("/proc"),
) -> tuple[int, int, int] | None:
    """Map exact host PIDs to the same container PID namespace without ptrace."""
    if re.fullmatch(r"[0-9a-f]{64}", container_id) is None or any(
        type(value) is not int or value < 1 for value in (init_pid, peer_pid)
    ):
        return None
    init, peer = proc_root / str(init_pid), proc_root / str(peer_pid)

    try:
        if _scope(init / "cgroup", container_id) != _scope(peer / "cgroup", container_id):
            return None
        init_start, peer_start = _stat(init / "stat")[1], _stat(peer / "stat")[1]
        ns_init, ns_peer = _namespace_pid(init, init_pid), _namespace_pid(peer, peer_pid)
        if ns_init != 1 or ns_peer < 1 or init_start < 1 or peer_start < init_start:
            return None
        if _stat(peer / "stat")[1] != peer_start or _stat(init / "stat")[1] != init_start:
            return None
        return ns_init, ns_peer, peer_start
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


def container_listener_source() -> str:
    # Executed with the immutable runtime interpreter as the workspace UID;
    # no added ptrace capability and no access to workspace files.
    return Path(__file__).read_text(encoding="utf-8") + """
import json, sys
cid, init_pid, peer_pid, port = sys.argv[1:]
result = verify_listener(container_id=cid, init_pid=int(init_pid),
    peer_pid=int(peer_pid), port=int(port), require_container_cgroup=False)
print(json.dumps(result))
"""
