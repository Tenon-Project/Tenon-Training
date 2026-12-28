"""受管 code-server HTTP 监听器的 Linux 内核身份校验。"""
from __future__ import annotations

import os
import re
import socket
import struct
from pathlib import Path


def peer_process(writer, expected_uid: int) -> int | None:
    """从连接的 SO_PEERCRED 凭据取对端进程号，并校验其 UID。

    Args:
        writer: 入站连接写入流，用于取得底层 socket。
        expected_uid: 期望的对端 UID。

    Returns:
        校验通过的对端 PID；socket 或选项不可用、UID 不符时返回 None。
    """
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
    """从 /proc/<pid>/stat 取出父进程号与启动时间。

    Args:
        path: stat 文件路径。

    Returns:
        (父进程号, 启动时间 jiffy 数) 二元组。
    """
    # Linux /proc/stat 的 comm 字段可能含空格或括号，按最后一个右括号切分。
    suffix = path.read_text(encoding="ascii").rsplit(")", 1)[1].split()
    return int(suffix[1]), int(suffix[19])


def _scope(path: Path, container_id: str | None) -> str:
    """读取 cgroup v2 统一层级条目，可选地要求其中包含指定容器 ID。

    Args:
        path: cgroup 文件路径。
        container_id: 期望出现的容器 ID；为 None 时不做该约束。

    Returns:
        去掉 "0::" 前缀后的 cgroup 路径。

    Raises:
        ValueError: 统一层级条目不唯一，或未包含期望的容器 ID。
    """
    entries = [line[3:] for line in path.read_text(encoding="ascii").splitlines() if line.startswith("0::")]
    if len(entries) != 1 or (container_id is not None and container_id not in entries[0]):
        raise ValueError("process cgroup differs from managed runtime")
    return entries[0]


def _listener_inodes(path: Path, port: int) -> set[str]:
    """从 /proc/<pid>/net 的 TCP 连接表中取出该进程在指定端口上的监听 socket inode。

    Args:
        path: 进程 proc 目录。
        port: 目标端口。

    Returns:
        处于 LISTEN 状态且本地端口匹配的 inode 字符串集合。

    Raises:
        ValueError: 连接表行格式非法、列数不足，或 inode 不是正整数字符串。
    """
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
    """校验受管 code-server 监听端口的对端进程确实是本容器的可信 Node 进程。

    依次核对：容器 ID 形态、进程启动时间顺序、cgroup 归属一致、网络命名空间相同、
    exe 与 cmdline 指向随包 code-server 入口、wrapper 进程派生关系、该端口上的全部
    监听 inode 都归该进程所有，以及三次 stat 采样期间进程未被替换。

    Args:
        container_id: 64 位十六进制容器 ID。
        init_pid: 容器 init 进程的宿主 PID。
        peer_pid: 待校验对端进程的宿主 PID。
        port: 受管的 code-server 监听端口。
        proc_root: proc 挂载根目录，便于测试注入。
        require_container_cgroup: 是否要求 cgroup 路径中包含容器 ID。

    Returns:
        (对端 PID, 启动时间) 二元组；任一校验不通过或读取失败时返回 None。
    """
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
        # 随包的 code-server wrapper 会 fork 出其不可变入口模块。
        # 其它 Node 程序（含用户终端或扩展宿主进程）一律拒绝。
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
        # 要求受管 code-server 端口上的每一个监听者都属于该对端进程。
        # 存在其它运行时进程或 SO_REUSEPORT 监听者时判定失败。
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
    """从 /proc/<pid>/status 的 NSpid 行取容器命名空间内的 PID。

    Args:
        path: 进程 proc 目录。
        host_pid: 宿主侧 PID，用于核对 NSpid 层级第一段。

    Returns:
        最内层命名空间中的 PID。

    Raises:
        ValueError: NSpid 行不唯一、层级不足两级，或首段与宿主 PID 不符。
    """
    rows = [line.split()[1:] for line in (path / "status").read_text(encoding="ascii").splitlines()
            if line.startswith("NSpid:")]
    if len(rows) != 1 or len(rows[0]) < 2 or int(rows[0][0]) != host_pid:
        raise ValueError("process namespace identity unavailable")
    return int(rows[0][-1])


def verify_extension_peer(
    *, server_identity: tuple[int, int], peer_pid: int,
    expected_process: tuple[int, int], proc_root: Path = Path("/proc"),
) -> bool:
    """校验扩展宿主要连接的对端进程确由可信 HTTP 进程直接 fork 而来。

    Args:
        server_identity: 可信 code-server 进程的 (PID, 启动时间)。
        peer_pid: 待校验对端进程的宿主 PID。
        expected_process: 期望的对端 (PID, 启动时间)。
        proc_root: proc 挂载根目录，便于测试注入。

    Returns:
        全部校验通过返回 True，否则返回 False。
    """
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
        # 可信 HTTP 进程直接 fork 出这一代对端进程。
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
    """把确定的宿主 PID 映射到同一容器 PID 命名空间，且不依赖 ptrace。

    Args:
        container_id: 64 位十六进制容器 ID。
        init_pid: 容器 init 进程的宿主 PID。
        peer_pid: 待映射进程的宿主 PID。
        proc_root: proc 挂载根目录，便于测试注入。

    Returns:
        (命名空间内 init PID、命名空间内对端 PID、对端启动时间) 三元组；
        校验不通过或读取失败时返回 None。
    """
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
    """返回在容器内以工作区 UID 执行的监听校验脚本源码。

    该脚本以不可变的运行时解释器执行，不附加 ptrace 能力，也访问不到工作区文件。

    Returns:
        由本模块源码追加一段入口代码组成的完整脚本源码。
    """
    return Path(__file__).read_text(encoding="utf-8") + """
import json, sys
cid, init_pid, peer_pid, port = sys.argv[1:]
result = verify_listener(container_id=cid, init_pid=int(init_pid),
    peer_pid=int(peer_pid), port=int(port), require_container_cgroup=False)
print(json.dumps(result))
"""
