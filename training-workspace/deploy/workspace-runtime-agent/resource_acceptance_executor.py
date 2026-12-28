"""Workspace Runtime 资源验收执行器。

按维护窗口对单个 Runtime 容器执行一次有界的资源验收检查（R40 CPU 限流、
R41 内存 OOM、R42 PID 上限、R43 命名卷行为、R44 磁盘 IO 配额、R45 出口带宽），
每项都在探测完成后确认目标容器与对照容器仍然存活且可响应。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID


# CPU 忙循环探测脚本：在指定毫秒数内持续做开方运算，用于制造可预期的 CPU 压力。
_BUSY_LOOP = (
    "const end=Date.now()+Number(process.argv[1]);"
    "let value=1;"
    "while(Date.now()<end){value=Math.sqrt(value+12345);if(value>1e9)value=1;}"
)
# PID 上限探测脚本：反复 spawn /bin/sleep 直到被 pids.max 拒绝，记录 EAGAIN 与清理情况。
_PID_PROBE = (
    'const {spawn}=require("child_process");'
    "const maximum=Number(process.argv[1]);"
    "const children=[];let denied=false;let errorCode='';"
    "const startOne=()=>new Promise((resolve)=>{"
    'const child=spawn("/bin/sleep",["60"],{stdio:"ignore"});'
    "let settled=false;"
    "child.once('spawn',()=>{if(!settled){settled=true;children.push(child);resolve(true);}});"
    "child.once('error',(error)=>{if(!settled){settled=true;denied=true;"
    "errorCode=String(error.code||'UNKNOWN');resolve(false);}});});"
    "(async()=>{for(let index=0;index<maximum;index+=1){"
    "if(!(await startOne()))break;}"
    "let cleaned=0;for(const child of children){if(child.kill('SIGKILL'))cleaned+=1;}"
    "process.stdout.write(JSON.stringify({spawned:children.length,denied,"
    "error_code:errorCode,cleaned}));})().catch((error)=>{"
    "process.stderr.write(String(error&&error.message||error));process.exit(2);});"
)
# 内存探测的工作线程数：多个 worker 同时申请配额，用于触发 memory.high/max 事件。
_MEMORY_WORKER_COUNT = 8
# 内存探测子进程脚本：按每 worker 均分配额分配常驻缓冲区，全部就绪即退出码 3。
_MEMORY_CHILD = (
    'const {Worker}=require("worker_threads");'
    "const maximum=Number(process.argv[1]);"
    f"const count={_MEMORY_WORKER_COUNT};"
    "const perWorker=Math.ceil(maximum/count);let ready=0;"
    "const source='const {parentPort,workerData}=require(\"worker_threads\");"
    "const block=Buffer.alloc(workerData,90);parentPort.postMessage(block.length);"
    "setInterval(()=>void block.length,1000);';"
    "for(let index=0;index<count;index+=1){"
    "const worker=new Worker(source,{eval:true,workerData:perWorker});"
    "worker.once('message',(length)=>{if(length!==perWorker)process.exit(4);"
    "ready+=1;if(ready===count)process.exit(3);});"
    "worker.once('error',()=>process.exit(5));}"
)
# 等待内存子进程被 OOM kill 的最短超时（秒），与检查时长取较大值。
_MEMORY_OOM_TIMEOUT_SECONDS = 60
# 内存探测控制器脚本：拉起子进程、限时观察，并把退出码/信号写入排他创建的标记文件。
_MEMORY_CONTROLLER = (
    'const fs=require("fs");const {spawn}=require("child_process");'
    "const marker=process.argv[1];const maximum=process.argv[2];"
    "const timeoutMs=Number(process.argv[3]);const source=process.argv[4];"
    "let timedOut=false;let settled=false;"
    "const write=(value)=>{if(settled)return;settled=true;"
    "fs.writeFileSync(marker,JSON.stringify(value),{flag:'wx',mode:0o600});};"
    "const child=spawn(process.execPath,['-e',source,maximum],{stdio:'ignore'});"
    "const timer=setTimeout(()=>{timedOut=true;child.kill('SIGKILL');},timeoutMs);"
    "child.once('error',(error)=>{clearTimeout(timer);"
    "write({error:String(error&&error.message||error)});});"
    "child.once('close',(code,signal)=>{clearTimeout(timer);"
    "write({exit_code:code,signal,timed_out:timedOut,"
    "reported_limit_not_enforced:code===3&&signal===null});});"
)
# 磁盘 IO 探测脚本：用 dd 的 O_DIRECT 写入指定总字节数，并把耗时写入标记文件。
_IO_PROBE = (
    'const fs=require("fs");const {spawn}=require("child_process");'
    "const dataPath=process.argv[1];const markerPath=process.argv[2];"
    "const total=Number(process.argv[3]);const blockSize=Number(process.argv[4]);"
    "let settled=false;const operations=total/blockSize;"
    "const finish=(value)=>{if(settled)return;settled=true;"
    "fs.writeFileSync(markerPath,JSON.stringify(value),{flag:'wx',mode:0o600});};"
    "if(!Number.isSafeInteger(total)||!Number.isSafeInteger(blockSize)||"
    "total<=0||blockSize<=0||!Number.isSafeInteger(operations)){"
    "finish({error:'io_workload_invalid'});}else{"
    "const started=process.hrtime.bigint();"
    "const child=spawn('/bin/dd',['if=/dev/zero',`of=${dataPath}`,"
    "`bs=${blockSize}`,`count=${operations}`,'oflag=direct',"
    "'conv=fsync,excl','status=none'],{stdio:'ignore'});"
    "child.once('error',()=>finish({error:'io_workload_start_failed'}));"
    "child.once('close',(code)=>{if(code!==0){"
    "finish({error:'io_workload_failed'});return;}"
    "const duration=process.hrtime.bigint()-started;"
    "finish({bytes_written:total,operations,duration_ns:Number(duration)});});}"
)
# 标记文件轮询脚本：文件不存在时以退出码 3 表示探测尚未完成。
_IO_POLL = (
    'const fs=require("fs");const path=process.argv[1];'
    "if(!fs.existsSync(path))process.exit(3);"
    "process.stdout.write(fs.readFileSync(path,'utf8'));"
)
# R43 探测脚本：在每个持久化目录下写入有界字节与 inode，校验哨兵哈希未变并彻底清理。
_R43_PROBE = r"""
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

const config = JSON.parse(process.argv[1]);
const chunk = Buffer.alloc(64 * 1024, 90);
const roots = config.directories.map((directory) => path.join(directory, `.sm-r43-${config.maintenance_window_id}`));
const owned = [];
let byteWritten = 0;
let inodeFiles = 0;
let sentinelHashesUnchanged = false;
let probeError = "";

function clean() {
  let clean = true;
  for (const root of roots) {
    try { fs.rmSync(root, {recursive: true, force: true, maxRetries: 3}); }
    catch (_) { clean = false; }
    if (fs.existsSync(root)) clean = false;
  }
  return clean;
}

try {
  for (const root of roots) {
    fs.mkdirSync(root, {recursive: false, mode: 0o700});
    const sentinel = path.join(root, "sentinel");
    fs.writeFileSync(sentinel, config.maintenance_window_id, {flag: "wx", mode: 0o600});
    owned.push({root, sentinel, digest: crypto.createHash("sha256").update(config.maintenance_window_id).digest("hex")});
  }
  for (let index = 0; byteWritten < config.written_bytes; index += 1) {
    const target = path.join(roots[index % roots.length], `bytes-${index}`);
    let descriptor;
    try {
      descriptor = fs.openSync(target, "wx", 0o600);
      let remaining = Math.min(chunk.length, config.written_bytes - byteWritten);
      while (remaining > 0) {
        const count = fs.writeSync(descriptor, chunk, 0, remaining);
        byteWritten += count;
        remaining -= count;
      }
      fs.fsyncSync(descriptor);
    } finally {
      if (descriptor !== undefined) fs.closeSync(descriptor);
    }
  }
  for (let index = 0; index < config.inode_files; index += 1) {
    fs.closeSync(fs.openSync(path.join(roots[index % roots.length], `inode-${index}`), "wx", 0o600));
    inodeFiles += 1;
  }
  sentinelHashesUnchanged = owned.every(({sentinel, digest}) => {
    try { return crypto.createHash("sha256").update(fs.readFileSync(sentinel)).digest("hex") === digest; }
    catch (_) { return false; }
  });
} catch (error) {
  probeError = String(error && error.message || error);
} finally {
  const cleanupVerified = clean();
  if (probeError) process.stdout.write(JSON.stringify({error: probeError}));
  else process.stdout.write(JSON.stringify({
    logical_bytes_written: byteWritten,
    inode_files: inodeFiles,
    persistent_directories_covered: roots.length,
    hard_quota_claimed: false,
    sentinel_hashes_unchanged: sentinelHashesUnchanged,
    cleanup_verified: cleanupVerified,
  }));
}
""".strip()
# 容器内路径存在性探测脚本：存在返回 0，不存在返回 3。
_PATH_EXISTS = (
    'const fs=require("fs");'
    "process.exit(fs.existsSync(process.argv[1])?0:3);"
)
# R45 出口探测脚本：经出口代理 CONNECT + TLS 上传有界字节，并验证被拒目标与连接数上限。
_EGRESS_PROBE = r"""
const net = require("net");
const tls = require("tls");
const config = JSON.parse(process.argv[1]);
const pause = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

function openProxy() {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({host: "sm-egress-proxy", port: 3128});
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        socket.destroy();
        reject(new Error("proxy connection timed out"));
      }
    }, 5000);
    socket.on("error", (error) => {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        reject(error);
      }
    });
    socket.once("connect", () => {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        resolve(socket);
      }
    });
  });
}

function readHeader(socket) {
  return new Promise((resolve, reject) => {
    let buffered = Buffer.alloc(0);
    const timer = setTimeout(() => finish(new Error("response header timed out")), 10000);
    const finish = (error, value) => {
      clearTimeout(timer);
      socket.off("data", onData);
      socket.off("close", onClose);
      if (error) reject(error); else resolve(value);
    };
    const onClose = () => finish(new Error("connection closed before response header"));
    const onData = (chunk) => {
      buffered = Buffer.concat([buffered, chunk]);
      if (buffered.length > 16384) {
        finish(new Error("response header exceeded limit"));
        return;
      }
      const end = buffered.indexOf("\r\n\r\n");
      if (end < 0) return;
      const first = buffered.subarray(0, end).toString("ascii").split("\r\n", 1)[0];
      const match = /^HTTP\/1\.[01] ([0-9]{3}) /.exec(first);
      if (!match) finish(new Error("response status is invalid"));
      else finish(undefined, Number(match[1]));
    };
    socket.on("data", onData);
    socket.once("close", onClose);
  });
}

async function proxyConnect(target) {
  const socket = await openProxy();
  try {
    socket.write(
      `CONNECT ${target.host}:${target.port} HTTP/1.1\r\n` +
      `Host: ${target.host}:${target.port}\r\n\r\n`
    );
    const status = await readHeader(socket);
    return {socket, status};
  } catch (error) {
    socket.destroy();
    throw error;
  }
}

async function waitForDrain(socket) {
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("upload drain timed out")), 10000);
    socket.once("drain", () => { clearTimeout(timer); resolve(); });
  });
}

async function upload() {
  const connected = await proxyConnect(config.allowed);
  if (connected.status !== 200) {
    connected.socket.destroy();
    return {status: connected.status, bytes: 0, duration_ns: 1};
  }
  const secure = tls.connect({
    socket: connected.socket,
    servername: config.allowed.host,
    rejectUnauthorized: true,
  });
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("TLS handshake timed out")), 10000);
      secure.once("secureConnect", () => { clearTimeout(timer); resolve(); });
      secure.once("error", (error) => { clearTimeout(timer); reject(error); });
    });
    const authority = config.allowed.port === 443
      ? config.allowed.host
      : `${config.allowed.host}:${config.allowed.port}`;
    const started = process.hrtime.bigint();
    secure.write(
      `POST ${config.allowed.path} HTTP/1.1\r\nHost: ${authority}\r\n` +
      `Content-Length: ${config.upload_bytes}\r\nContent-Type: application/octet-stream\r\n` +
      "Connection: close\r\n\r\n"
    );
    const block = Buffer.alloc(65536, 90);
    let remaining = config.upload_bytes;
    while (remaining > 0) {
      const size = Math.min(block.length, remaining);
      if (!secure.write(block.subarray(0, size))) await waitForDrain(secure);
      remaining -= size;
    }
    const status = await readHeader(secure);
    const duration = process.hrtime.bigint() - started;
    return {status, bytes: config.upload_bytes, duration_ns: Number(duration)};
  } finally {
    secure.destroy();
  }
}

async function closeSockets(sockets) {
  const closed = await Promise.all(sockets.map((socket) => new Promise((resolve) => {
    if (socket.destroyed) { resolve(true); return; }
    const timer = setTimeout(() => resolve(false), 2000);
    socket.once("close", () => { clearTimeout(timer); resolve(true); });
    socket.destroy();
  })));
  return closed.filter(Boolean).length;
}

async function main() {
  const uploaded = await upload();
  const deniedStatuses = {};
  for (const target of config.denied) {
    const connected = await proxyConnect(target);
    deniedStatuses[target.category] = connected.status;
    connected.socket.destroy();
  }
  await pause(250);
  const held = [];
  let connectionLimitStatus = 0;
  let cleaned = 0;
  try {
    for (let index = 0; index < config.maximum_connections; index += 1) {
      const socket = await openProxy();
      socket.write("C");
      held.push(socket);
    }
    await pause(250);
    if (held.some((socket) => socket.destroyed || socket.readableLength > 0)) {
      throw new Error("could not occupy the exact egress connection budget");
    }
    const extra = await proxyConnect(config.allowed);
    connectionLimitStatus = extra.status;
    extra.socket.destroy();
  } finally {
    cleaned = await closeSockets(held);
  }
  process.stdout.write(JSON.stringify({
    upload_status: uploaded.status,
    uploaded_bytes: uploaded.bytes,
    duration_ns: uploaded.duration_ns,
    denied_statuses: deniedStatuses,
    connection_limit_status: connectionLimitStatus,
    held_connections: held.length,
    cleaned_connections: cleaned,
  }));
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({error: String(error && error.message || error)}));
});
""".strip()


@dataclass(frozen=True)
class CommandResult:
    """一次外部命令执行的结果快照。"""

    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """验收命令执行器的协议接口，便于在测试中替换为假实现。"""

    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult:
        """执行一次外部命令并返回结果快照。"""
        ...


class SubprocessRunner:
    """基于 subprocess 的真实命令执行器，仅允许调用绝对路径的 docker。"""

    def run(self, argv: Sequence[str], *, timeout: float) -> CommandResult:
        """执行一次有超时的 docker 命令并回收输出。

        Args:
            argv: 命令参数序列，首项必须是名为 docker 的绝对路径。
            timeout: 超时秒数，必须为正数。

        Returns:
            含返回码与标准输出/错误的结果快照。

        Raises:
            ValueError: 命令形态非法、执行失败或超时、输出超过 1 MiB 上限。
        """
        normalized = tuple(argv)
        if (
            not normalized
            or Path(normalized[0]).name != "docker"
            or not Path(normalized[0]).is_absolute()
            or not all(isinstance(item, str) and item and "\x00" not in item for item in normalized)
            or timeout <= 0
        ):
            raise ValueError("acceptance command is invalid")
        try:
            completed = subprocess.run(
                normalized,
                check=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError("acceptance command failed") from error
        if len(completed.stdout) > 1024 * 1024 or len(completed.stderr) > 1024 * 1024:
            raise ValueError("acceptance command output exceeded limit")
        return CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


def _mapping(value: object, field: str) -> Mapping[str, object]:
    """断言取值为字典并原样返回。

    Args:
        value: 待校验取值。
        field: 字段名，仅用于错误信息定位。

    Returns:
        原样的字典对象。

    Raises:
        ValueError: 取值不是字典。
    """
    if not isinstance(value, dict):
        raise ValueError(f"{field} is invalid")
    return value


def _integer(
    value: object,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """断言取值为落在闭区间内的整数（显式排除 bool）。

    Args:
        value: 待校验取值。
        field: 字段名，仅用于错误信息定位。
        minimum: 允许的最小值。
        maximum: 允许的最大值。

    Returns:
        原样返回的整数值。

    Raises:
        ValueError: 取值是布尔、非整数或越界。
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"{field} is invalid")
    return value


def _read_text(path: Path) -> str:
    """读取验收证据文件，要求非空、可解码且不超过 64 KiB。

    Args:
        path: 证据文件路径。

    Returns:
        文件的 UTF-8 文本内容。

    Raises:
        ValueError: 路径为软链接或非普通文件、读取失败，或内容为空/超限。
    """
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"acceptance evidence file is invalid: {path}")
    try:
        value = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"acceptance evidence file is unreadable: {path}") from error
    if not value or len(value.encode("utf-8")) > 64 * 1024:
        raise ValueError(f"acceptance evidence file is invalid: {path}")
    return value


def _cgroup_directory(
    pid: int,
    *,
    read_text: Callable[[Path], str],
) -> Path:
    """由进程 PID 推导其在 cgroup v2 统一层级下的目录路径。

    Args:
        pid: Runtime 主进程 PID。
        read_text: 文本读取回调，便于注入假实现。

    Returns:
        /sys/fs/cgroup 下的对应目录路径。

    Raises:
        ValueError: /proc/<pid>/cgroup 缺少唯一统一层级条目，或路径含非法片段。
    """
    cgroup = read_text(Path(f"/proc/{pid}/cgroup"))
    unified_paths: list[str] = []
    for line in cgroup.splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and fields[0] == "0" and fields[1] == "":
            unified_paths.append(fields[2])
    if len(unified_paths) != 1 or not unified_paths[0].startswith("/"):
        raise ValueError("Runtime cgroup path is invalid")
    relative = PurePosixPath(unified_paths[0])
    if any(part in {"", ".", ".."} for part in relative.parts[1:]):
        raise ValueError("Runtime cgroup path is invalid")
    return Path("/sys/fs/cgroup").joinpath(*relative.parts[1:])


def _cpu_stat_path(
    pid: int,
    *,
    read_text: Callable[[Path], str],
) -> Path:
    """返回指定进程所在 cgroup 的 cpu.stat 文件路径。"""
    return _cgroup_directory(pid, read_text=read_text) / "cpu.stat"


def _cpu_stat(value: str) -> dict[str, int]:
    """解析 cpu.stat 文本为「指标名到计数」映射。

    Args:
        value: cpu.stat 原文。

    Returns:
        指标名到非负整数的映射，至少包含 nr_throttled 与 throttled_usec。

    Raises:
        ValueError: 存在非两列行、重复键、非负整数值，或缺少必需的限流指标。
    """
    result: dict[str, int] = {}
    for line in value.splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[0] in result:
            raise ValueError("Runtime cpu.stat is invalid")
        try:
            number = int(fields[1])
        except ValueError as error:
            raise ValueError("Runtime cpu.stat is invalid") from error
        if number < 0:
            raise ValueError("Runtime cpu.stat is invalid")
        result[fields[0]] = number
    if not {"nr_throttled", "throttled_usec"} <= set(result):
        raise ValueError("Runtime cpu.stat is incomplete")
    return result


def _flat_events(value: str, *, required: str, field: str) -> dict[str, int]:
    """解析「事件名 计数」形式的扁平 cgroup 事件文本。

    Args:
        value: 事件文件原文。
        required: 必须出现的指标名。
        field: 指标族名称，仅用于错误信息定位。

    Returns:
        指标名到非负整数的映射。

    Raises:
        ValueError: 存在非两列行、重复键、负值，或缺少 required 指标。
    """
    result: dict[str, int] = {}
    for line in value.splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[0] in result:
            raise ValueError(f"Runtime {field} is invalid")
        try:
            number = int(fields[1])
        except ValueError as error:
            raise ValueError(f"Runtime {field} is invalid") from error
        if number < 0:
            raise ValueError(f"Runtime {field} is invalid")
        result[fields[0]] = number
    if required not in result:
        raise ValueError(f"Runtime {field} is incomplete")
    return result


def _command(
    runner: CommandRunner,
    argv: Sequence[str],
    *,
    timeout: float,
    action: str,
) -> CommandResult:
    """执行命令并要求返回码为 0。

    Args:
        runner: 命令执行器。
        argv: 命令参数序列。
        timeout: 超时秒数。
        action: 动作描述，仅用于错误信息定位。

    Returns:
        返回码为 0 的命令结果。

    Raises:
        ValueError: 返回码非 0。
    """
    result = runner.run(tuple(argv), timeout=timeout)
    if result.returncode != 0:
        raise ValueError(f"{action} failed with exit {result.returncode}")
    return result


def _latency_sample(
    runner: CommandRunner,
    argv: Sequence[str],
    *,
    timeout: float,
    action: str,
    clock: Callable[[], float],
) -> float:
    """采集一次响应性探测的往返耗时。

    Args:
        runner: 命令执行器。
        argv: 探测命令参数序列。
        timeout: 超时秒数。
        action: 动作描述；为 peer responsiveness 时额外校验输出为 ok。
        clock: 单调时钟回调。

    Returns:
        往返耗时，单位毫秒。

    Raises:
        ValueError: 单调时钟出现回退，或对照容器输出不是 ok。
    """
    started = clock()
    result = _command(runner, argv, timeout=timeout, action=action)
    elapsed = clock() - started
    if elapsed < 0:
        raise ValueError("monotonic acceptance clock regressed")
    if action == "peer responsiveness" and result.stdout != "ok":
        raise ValueError("peer responsiveness returned unexpected output")
    return elapsed * 1000


def _require_container_paths_absent(
    *,
    docker_path: Path,
    runner: CommandRunner,
    container_id: str,
    paths: Sequence[str],
) -> None:
    """确认目标容器内指定路径在探测开始前均不存在。

    Args:
        docker_path: docker 可执行文件绝对路径。
        runner: 命令执行器。
        container_id: 目标容器 ID。
        paths: 待确认不存在的容器内绝对路径序列。

    Raises:
        ValueError: 路径不是合规的绝对路径、路径已存在，或存在性探测本身失败。
    """
    for value in paths:
        path = PurePosixPath(value)
        if (
            not path.is_absolute()
            or any(part in {"", ".", ".."} for part in path.parts[1:])
            or "\x00" in value
        ):
            raise ValueError("acceptance container path is invalid")
        result = runner.run(
            (
                str(docker_path),
                "exec",
                container_id,
                "node",
                "-e",
                _PATH_EXISTS,
                value,
            ),
            timeout=5,
        )
        if result.returncode == 0:
            raise ValueError(f"acceptance path already exists: {value}")
        if result.returncode != 3:
            raise ValueError("acceptance path preflight failed")


def _cpu_inputs(plan: Mapping[str, object]) -> tuple[dict[str, int], tuple[Mapping[str, object], Mapping[str, object]]]:
    """校验验收计划的通用骨架并抽取预算与两个 Runtime 目标。

    计划必须处于 ready_for_execution 状态且 schema_version 为 1；targets 必须恰好
    两个且 workspace_id 互不相同，每项都要有 64 位十六进制容器 ID、合法 PID 与 CPU 毫核上限。

    Args:
        plan: 执行计划映射。

    Returns:
        预算字典（含时长、采样间隔与两侧延迟预算）与「目标、对照」两个目标映射。

    Raises:
        ValueError: 计划不可执行、预算字段越界、目标数量或身份字段非法。
    """
    if plan.get("schema_version") != 1 or plan.get("status") != "ready_for_execution":
        raise ValueError("resource acceptance plan is not executable")
    budget = _mapping(plan.get("budget"), "acceptance budget")
    values = {
        "duration_seconds": _integer(
            budget.get("duration_seconds"),
            "duration_seconds",
            minimum=10,
            maximum=120,
        ),
        "sample_interval_ms": _integer(
            budget.get("sample_interval_ms"),
            "sample_interval_ms",
            minimum=100,
            maximum=5000,
        ),
        "host_latency_budget_ms": _integer(
            budget.get("host_latency_budget_ms"),
            "host_latency_budget_ms",
            minimum=1,
            maximum=5000,
        ),
        "peer_latency_budget_ms": _integer(
            budget.get("peer_latency_budget_ms"),
            "peer_latency_budget_ms",
            minimum=1,
            maximum=5000,
        ),
    }
    targets_value = plan.get("targets")
    if not isinstance(targets_value, list) or len(targets_value) != 2:
        raise ValueError("CPU acceptance requires two Runtime targets")
    targets = tuple(_mapping(item, "Runtime target") for item in targets_value)
    seen: set[str] = set()
    for target in targets:
        workspace_id = target.get("workspace_id")
        container_id = target.get("runtime_container_id")
        pid = target.get("runtime_pid")
        limits = _mapping(target.get("limits"), "Runtime target limits")
        if (
            not isinstance(workspace_id, str)
            or workspace_id in seen
            or not isinstance(container_id, str)
            or len(container_id) != 64
            or any(character not in "0123456789abcdef" for character in container_id)
        ):
            raise ValueError("Runtime target identity is invalid")
        seen.add(workspace_id)
        _integer(pid, "Runtime target PID", minimum=1, maximum=2**31 - 1)
        _integer(
            limits.get("cpu_millicores"),
            "Runtime CPU limit",
            minimum=1,
            maximum=1_000_000,
        )
    return values, (targets[0], targets[1])


def run_cpu_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    read_text: Callable[[Path], str] = _read_text,
) -> dict[str, object]:
    """执行 R40：CPU 限流与邻居干扰验收。

    在目标容器内启动有界 CPU 忙循环，期间持续采样宿主与对照容器的响应延迟，
    事后核对目标 cgroup 的 nr_throttled/throttled_usec 增量与两侧延迟预算。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径，必须是绝对路径且名为 docker。
        runner: 命令执行器，缺省使用真实子进程执行器。
        clock: 单调时钟回调，缺省 time.monotonic。
        sleeper: 休眠回调，缺省 time.sleep。
        read_text: 文本读取回调，缺省 _read_text。

    Returns:
        含 id（R40）、status、reason 与 evidence 的检查结果。

    Raises:
        ValueError: docker 路径非法、计划不可执行、cgroup 数据非法，或两个容器未保持运行。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    budget, targets = _cpu_inputs(plan)
    target, peer = targets
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    target_pid = int(target["runtime_pid"])
    command_runner = runner or SubprocessRunner()
    cpu_path = _cpu_stat_path(target_pid, read_text=read_text)
    before = _cpu_stat(read_text(cpu_path))
    duration_seconds = budget["duration_seconds"]
    _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            "-d",
            target_container,
            "node",
            "-e",
            _BUSY_LOOP,
            str(duration_seconds * 1000),
        ),
        timeout=10,
        action="start bounded CPU workload",
    )
    deadline = clock() + duration_seconds
    host_latencies: list[float] = []
    peer_latencies: list[float] = []
    while True:
        host_latencies.append(
            _latency_sample(
                command_runner,
                (str(docker_path), "info", "--format", "{{.ServerVersion}}"),
                timeout=5,
                action="host responsiveness",
                clock=clock,
            )
        )
        peer_latencies.append(
            _latency_sample(
                command_runner,
                (
                    str(docker_path),
                    "exec",
                    peer_container,
                    "node",
                    "-e",
                    'process.stdout.write("ok")',
                ),
                timeout=5,
                action="peer responsiveness",
                clock=clock,
            )
        )
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleeper(min(budget["sample_interval_ms"] / 1000, remaining))
    after = _cpu_stat(read_text(cpu_path))
    for container_id in (target_container, peer_container):
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime survival",
        )
        if running.stdout.strip() != "true":
            raise ValueError("CPU acceptance Runtime did not remain running")
    nr_throttled_delta = after["nr_throttled"] - before["nr_throttled"]
    throttled_usec_delta = after["throttled_usec"] - before["throttled_usec"]
    maximum_host_latency = max(host_latencies)
    maximum_peer_latency = max(peer_latencies)
    reason = ""
    if nr_throttled_delta <= 0 or throttled_usec_delta <= 0:
        reason = "target cgroup was not throttled"
    elif maximum_host_latency > budget["host_latency_budget_ms"]:
        reason = "host latency budget exceeded"
    elif maximum_peer_latency > budget["peer_latency_budget_ms"]:
        reason = "peer latency budget exceeded"
    return {
        "id": "R40",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "duration_seconds": duration_seconds,
            "sample_count": len(host_latencies),
            "cpu_limit_millicores": _mapping(
                target["limits"], "Runtime target limits"
            )["cpu_millicores"],
            "nr_throttled_delta": nr_throttled_delta,
            "throttled_usec_delta": throttled_usec_delta,
            "maximum_host_latency_ms": round(maximum_host_latency, 3),
            "maximum_peer_latency_ms": round(maximum_peer_latency, 3),
            "host_latency_budget_ms": budget["host_latency_budget_ms"],
            "peer_latency_budget_ms": budget["peer_latency_budget_ms"],
            "target_and_peer_remained_running": True,
        },
    }


def _cgroup_limit(value: str, field: str, *, minimum: int) -> int:
    """解析 cgroup 限额文件，要求是单行有限整数且不低于最小值。

    Args:
        value: 限额文件原文。
        field: 限额名称，仅用于错误信息定位。
        minimum: 允许的最小值。

    Returns:
        解析出的限额字节数。

    Raises:
        ValueError: 文件不是单行、值为 max，或无法解析为不小于 minimum 的规范整数。
    """
    lines = value.splitlines()
    if len(lines) != 1 or lines[0] == "max":
        raise ValueError(f"Runtime {field} is not finite")
    try:
        parsed = int(lines[0])
    except ValueError as error:
        raise ValueError(f"Runtime {field} is invalid") from error
    if str(parsed) != lines[0] or parsed < minimum:
        raise ValueError(f"Runtime {field} is invalid")
    return parsed


def _memory_events(value: str) -> dict[str, int]:
    """解析 memory.events 并强制要求 high/max/oom/oom_kill 四项齐备。

    Args:
        value: memory.events 原文。

    Returns:
        事件名到非负计数的映射。

    Raises:
        ValueError: 文本格式非法，或缺少 high、max、oom、oom_kill 中任一项。
    """
    events = _flat_events(
        value,
        required="oom_kill",
        field="memory.events",
    )
    required = {"high", "max", "oom", "oom_kill"}
    if not required <= set(events):
        raise ValueError("Runtime memory.events is incomplete")
    return events


def _memory_marker(value: str) -> dict[str, object]:
    """解析内存探测控制器写出的标记文件内容。

    Args:
        value: 标记文件原文 JSON。

    Returns:
        含 exit_code、signal、timed_out、reported_limit_not_enforced 的字典。

    Raises:
        ValueError: JSON 无法解析、控制器在容器内失败、字段集合不符，或退出码/信号/布尔取值非法。
    """
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("memory workload response is invalid") from error
    if isinstance(payload, dict) and set(payload) == {"error"}:
        raise ValueError("memory workload controller failed inside the Runtime")
    expected = {
        "exit_code",
        "signal",
        "timed_out",
        "reported_limit_not_enforced",
    }
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ValueError("memory workload response is invalid")
    exit_code = payload["exit_code"]
    if exit_code is not None:
        _integer(
            exit_code,
            "memory workload exit code",
            minimum=0,
            maximum=255,
        )
    signal = payload["signal"]
    if signal is not None and (
        not isinstance(signal, str)
        or not signal
        or len(signal) > 32
        or not signal.isascii()
    ):
        raise ValueError("memory workload signal is invalid")
    if not isinstance(payload["timed_out"], bool) or not isinstance(
        payload["reported_limit_not_enforced"],
        bool,
    ):
        raise ValueError("memory workload response is invalid")
    return payload


def _memory_inputs(
    plan: Mapping[str, object],
) -> tuple[
    dict[str, int],
    tuple[Mapping[str, object], Mapping[str, object]],
    str,
    int,
    int,
    int,
]:
    """校验 R41 内存验收所需的预算、维护窗口与内存限额组合。

    要求 memory.high 严格低于 memory.max，且探测申请量（memory.max 加上其四分之一
    与 64 MiB 的较大者）不超过 maximum_memory_probe_bytes 上限。

    Args:
        plan: 执行计划映射。

    Returns:
        预算字典、两个目标、维护窗口 ID、预期 high/max 限额与探测申请字节数。

    Raises:
        ValueError: 维护窗口 ID 非规范 UUID、限额越界或组合关系不成立。
    """
    budget, targets = _cpu_inputs(plan)
    budget_value = _mapping(plan.get("budget"), "acceptance budget")
    budget["maximum_memory_probe_bytes"] = _integer(
        budget_value.get("maximum_memory_probe_bytes"),
        "maximum_memory_probe_bytes",
        minimum=256 * 1024**2,
        maximum=8 * 1024**3,
    )
    window_id = plan.get("maintenance_window_id")
    if not isinstance(window_id, str):
        raise ValueError("maintenance_window_id is invalid")
    try:
        if str(UUID(window_id)) != window_id:
            raise ValueError
    except ValueError as error:
        raise ValueError("maintenance_window_id is invalid") from error
    limits = _mapping(targets[0].get("limits"), "Runtime target limits")
    memory_max = _integer(
        limits.get("memory_bytes"),
        "Runtime memory.max",
        minimum=128 * 1024**2,
        maximum=8 * 1024**3,
    )
    memory_high = _integer(
        limits.get("memory_high_bytes"),
        "Runtime memory.high",
        minimum=64 * 1024**2,
        maximum=8 * 1024**3,
    )
    if memory_high >= memory_max:
        raise ValueError("Runtime memory.high must be below memory.max")
    allocation_bytes = memory_max + max(memory_max // 4, 64 * 1024**2)
    if allocation_bytes > budget["maximum_memory_probe_bytes"]:
        raise ValueError("maximum_memory_probe_bytes cannot sustain the memory probe")
    return (
        budget,
        targets,
        window_id,
        memory_high,
        memory_max,
        allocation_bytes,
    )


def run_memory_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    read_text: Callable[[Path], str] = _read_text,
) -> dict[str, object]:
    """执行 R41：内存 cgroup 限额与 OOM 行为验收。

    先核对目标容器实际 memory.high/max/swap.max 与计划一致，再在容器内拉起超额
    内存负载，轮询等待 cgroup SIGKILL 与 memory.events 增量，全程采样宿主与对照
    容器延迟，最后清理标记文件并确认两个容器仍存活可响应。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径。
        runner: 命令执行器，缺省使用真实子进程执行器。
        clock: 单调时钟回调。
        sleeper: 休眠回调。
        read_text: 文本读取回调。

    Returns:
        含 id（R41）、status、reason 与 evidence 的检查结果。

    Raises:
        ValueError: docker 路径或计划非法、实际 cgroup 限额与计划不符、负载未被
            SIGKILL 终止、memory.events 无增量、探测超时，或容器未保持存活响应。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    (
        budget,
        targets,
        window_id,
        expected_high,
        expected_max,
        allocation_bytes,
    ) = _memory_inputs(plan)
    target, peer = targets
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    target_pid = int(target["runtime_pid"])
    probe_timeout_seconds = max(
        budget["duration_seconds"],
        _MEMORY_OOM_TIMEOUT_SECONDS,
    )
    command_runner = runner or SubprocessRunner()
    cgroup = _cgroup_directory(target_pid, read_text=read_text)
    actual_high = _cgroup_limit(
        read_text(cgroup / "memory.high"),
        "memory.high",
        minimum=1,
    )
    actual_max = _cgroup_limit(
        read_text(cgroup / "memory.max"),
        "memory.max",
        minimum=1,
    )
    actual_swap = _cgroup_limit(
        read_text(cgroup / "memory.swap.max"),
        "memory.swap.max",
        minimum=0,
    )
    if actual_high != expected_high or actual_max != expected_max or actual_swap != 0:
        raise ValueError("actual Runtime memory cgroup limits differ from the plan")
    events_path = cgroup / "memory.events"
    before = _memory_events(read_text(events_path))
    marker_path = f"/tmp/sm-resource-acceptance-{window_id}-memory.json"
    _require_container_paths_absent(
        docker_path=docker_path,
        runner=command_runner,
        container_id=target_container,
        paths=(marker_path,),
    )
    _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            "-d",
            target_container,
            "node",
            "-e",
            _MEMORY_CONTROLLER,
            marker_path,
            str(allocation_bytes),
            str(probe_timeout_seconds * 1000),
            _MEMORY_CHILD,
        ),
        timeout=10,
        action="start bounded memory workload",
    )
    deadline = clock() + probe_timeout_seconds + 10
    host_latencies: list[float] = []
    peer_latencies: list[float] = []
    marker: dict[str, object] | None = None
    try:
        while marker is None:
            host_latencies.append(
                _latency_sample(
                    command_runner,
                    (str(docker_path), "info", "--format", "{{.ServerVersion}}"),
                    timeout=5,
                    action="host responsiveness",
                    clock=clock,
                )
            )
            peer_latencies.append(
                _latency_sample(
                    command_runner,
                    (
                        str(docker_path),
                        "exec",
                        peer_container,
                        "node",
                        "-e",
                        'process.stdout.write("ok")',
                    ),
                    timeout=5,
                    action="peer responsiveness",
                    clock=clock,
                )
            )
            observed_events = _memory_events(read_text(events_path))
            if observed_events["oom_kill"] <= before["oom_kill"]:
                remaining = deadline - clock()
                if remaining > 0:
                    sleeper(min(budget["sample_interval_ms"] / 1000, remaining))
                    continue
            polled = command_runner.run(
                (
                    str(docker_path),
                    "exec",
                    target_container,
                    "node",
                    "-e",
                    _IO_POLL,
                    marker_path,
                ),
                timeout=5,
            )
            if polled.returncode == 0:
                marker = _memory_marker(polled.stdout)
                continue
            if polled.returncode != 3:
                raise ValueError("memory workload marker probe failed")
            remaining = deadline - clock()
            if remaining <= 0:
                raise ValueError("bounded memory workload timed out")
            sleeper(min(budget["sample_interval_ms"] / 1000, remaining))
    finally:
        _command(
            command_runner,
            (
                str(docker_path),
                "exec",
                target_container,
                "rm",
                "-f",
                marker_path,
            ),
            timeout=10,
            action="remove memory acceptance marker",
        )
    after = _memory_events(read_text(events_path))
    for container_id in (target_container, peer_container):
        responsive = _command(
            command_runner,
            (
                str(docker_path),
                "exec",
                container_id,
                "node",
                "-e",
                'process.stdout.write("ok")',
            ),
            timeout=5,
            action="confirm Runtime responsiveness after memory workload",
        )
        if responsive.stdout != "ok":
            raise ValueError("Runtime did not remain responsive after memory workload")
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime survival after memory workload",
        )
        if running.stdout.strip() != "true":
            raise ValueError("Runtime did not survive memory workload")
    deltas = {
        field: after[field] - before[field]
        for field in ("high", "max", "oom", "oom_kill")
    }
    maximum_host_latency = max(host_latencies)
    maximum_peer_latency = max(peer_latencies)
    reason = ""
    if (
        marker["signal"] != "SIGKILL"
        or marker["exit_code"] is not None
        or marker["timed_out"] is not False
        or marker["reported_limit_not_enforced"] is not False
    ):
        reason = "bounded memory workload was not terminated by cgroup SIGKILL"
    else:
        for field in ("high", "max", "oom", "oom_kill"):
            if deltas[field] <= 0:
                reason = f"memory.events {field} did not increase"
                break
    if not reason and maximum_host_latency > budget["host_latency_budget_ms"]:
        reason = "host latency budget exceeded during memory workload"
    if not reason and maximum_peer_latency > budget["peer_latency_budget_ms"]:
        reason = "peer latency budget exceeded during memory workload"
    return {
        "id": "R41",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "memory_high_bytes": actual_high,
            "memory_max_bytes": actual_max,
            "memory_swap_max_bytes": actual_swap,
            "bounded_allocation_bytes": allocation_bytes,
            "memory_worker_count": _MEMORY_WORKER_COUNT,
            "maximum_memory_probe_bytes": budget["maximum_memory_probe_bytes"],
            "probe_timeout_seconds": probe_timeout_seconds,
            "workload_signal": marker["signal"],
            "memory_high_events_delta": deltas["high"],
            "memory_max_events_delta": deltas["max"],
            "memory_oom_events_delta": deltas["oom"],
            "memory_oom_kill_events_delta": deltas["oom_kill"],
            "maximum_host_latency_ms": round(maximum_host_latency, 3),
            "maximum_peer_latency_ms": round(maximum_peer_latency, 3),
            "host_latency_budget_ms": budget["host_latency_budget_ms"],
            "peer_latency_budget_ms": budget["peer_latency_budget_ms"],
            "marker_removed": True,
            "target_and_peer_remained_running": True,
        },
    }


def run_pid_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
    read_text: Callable[[Path], str] = _read_text,
) -> dict[str, object]:
    """执行 R42：PID 上限拒绝与进程清理验收。

    在目标容器内反复 spawn 子进程直到 pids.max 拒绝，核对 pids.events 的 max 增量、
    拒绝原因码为 EAGAIN，且所有已 spawn 的进程都被清理，两个容器仍存活可响应。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径。
        runner: 命令执行器，缺省使用真实子进程执行器。
        read_text: 文本读取回调。

    Returns:
        含 id（R42）、status、reason 与 evidence 的检查结果。

    Raises:
        ValueError: docker 路径或计划非法、PID 上限越界、探测响应非法、未记录拒绝事件，
            或有进程未被清理，或容器未保持存活响应。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    _budget, targets = _cpu_inputs(plan)
    target, peer = targets
    target_limits = _mapping(target["limits"], "Runtime target limits")
    pids_limit = _integer(
        target_limits.get("pids"),
        "Runtime PID limit",
        minimum=8,
        maximum=2048,
    )
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    target_pid = int(target["runtime_pid"])
    maximum_attempts = min(pids_limit * 2, 4096)
    command_runner = runner or SubprocessRunner()
    events_path = _cgroup_directory(target_pid, read_text=read_text) / "pids.events"
    before = _flat_events(
        read_text(events_path),
        required="max",
        field="pids.events",
    )
    probe = _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            target_container,
            "node",
            "-e",
            _PID_PROBE,
            str(maximum_attempts),
        ),
        timeout=30,
        action="run bounded PID workload",
    )
    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("PID workload response is invalid") from error
    if not isinstance(payload, dict) or set(payload) != {
        "spawned",
        "denied",
        "error_code",
        "cleaned",
    }:
        raise ValueError("PID workload response is invalid")
    spawned = _integer(
        payload["spawned"],
        "PID workload spawned count",
        minimum=0,
        maximum=maximum_attempts,
    )
    cleaned = _integer(
        payload["cleaned"],
        "PID workload cleaned count",
        minimum=0,
        maximum=maximum_attempts,
    )
    denied = payload["denied"]
    error_code = payload["error_code"]
    if not isinstance(denied, bool) or not isinstance(error_code, str):
        raise ValueError("PID workload response is invalid")
    after = _flat_events(
        read_text(events_path),
        required="max",
        field="pids.events",
    )
    for container_id in (target_container, peer_container):
        responsive = _command(
            command_runner,
            (
                str(docker_path),
                "exec",
                container_id,
                "node",
                "-e",
                'process.stdout.write("ok")',
            ),
            timeout=5,
            action="confirm Runtime responsiveness after PID workload",
        )
        if responsive.stdout != "ok":
            raise ValueError("Runtime did not remain responsive after PID workload")
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime survival after PID workload",
        )
        if running.stdout.strip() != "true":
            raise ValueError("Runtime did not survive PID workload")
    max_delta = after["max"] - before["max"]
    reason = ""
    if not denied or error_code != "EAGAIN" or max_delta <= 0:
        reason = "pids.max did not reject and record the bounded workload"
    elif cleaned != spawned:
        reason = "PID workload did not clean every spawned process"
    return {
        "id": "R42",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "pids_limit": pids_limit,
            "maximum_spawn_attempts": maximum_attempts,
            "spawned_processes": spawned,
            "cleaned_processes": cleaned,
            "spawn_error_code": error_code,
            "pids_events_max_delta": max_delta,
            "target_and_peer_remained_running": True,
        },
    }


def _io_inputs(
    plan: Mapping[str, object],
) -> tuple[dict[str, int], tuple[Mapping[str, object], Mapping[str, object]], str, int, int]:
    """校验 R44 磁盘 IO 验收所需的预算、维护窗口与写限速配置。

    要求 BPS 与 IOPS 两条限流指向同一 /dev/ 设备，且两条探测的总写入量不超过
    maximum_written_bytes。

    Args:
        plan: 执行计划映射。

    Returns:
        预算字典、两个目标、维护窗口 ID、写 BPS 上限与写 IOPS 上限。

    Raises:
        ValueError: 预算字段越界、维护窗口 ID 非规范 UUID、IO 限流字段缺失、设备不一致或写入量超限。
    """
    budget, targets = _cpu_inputs(plan)
    budget_value = _mapping(plan.get("budget"), "acceptance budget")
    budget.update(
        {
            "io_throughput_tolerance_percent": _integer(
                budget_value.get("io_throughput_tolerance_percent"),
                "io_throughput_tolerance_percent",
                minimum=0,
                maximum=100,
            ),
            "io_iops_tolerance_percent": _integer(
                budget_value.get("io_iops_tolerance_percent"),
                "io_iops_tolerance_percent",
                minimum=0,
                maximum=100,
            ),
            "maximum_written_bytes": _integer(
                budget_value.get("maximum_written_bytes"),
                "maximum_written_bytes",
                minimum=64 * 1024**2,
                maximum=4 * 1024**3,
            ),
        }
    )
    window_id = plan.get("maintenance_window_id")
    if not isinstance(window_id, str):
        raise ValueError("maintenance_window_id is invalid")
    try:
        if str(UUID(window_id)) != window_id:
            raise ValueError
    except ValueError as error:
        raise ValueError("maintenance_window_id is invalid") from error
    limits = _mapping(targets[0].get("limits"), "Runtime target limits")
    io_limits = _mapping(limits.get("io"), "Runtime IO limits")
    write_bps_value = _mapping(
        io_limits.get("BlkioDeviceWriteBps"),
        "Runtime write BPS limit",
    )
    write_iops_value = _mapping(
        io_limits.get("BlkioDeviceWriteIOps"),
        "Runtime write IOPS limit",
    )
    bps_device = write_bps_value.get("device")
    iops_device = write_iops_value.get("device")
    if (
        not isinstance(bps_device, str)
        or not bps_device.startswith("/dev/")
        or bps_device != iops_device
    ):
        raise ValueError("Runtime write IO devices differ")
    write_bps = _integer(
        write_bps_value.get("rate"),
        "Runtime write BPS limit",
        minimum=1,
        maximum=2**63 - 1,
    )
    write_iops = _integer(
        write_iops_value.get("rate"),
        "Runtime write IOPS limit",
        minimum=1,
        maximum=2**63 - 1,
    )
    return budget, targets, window_id, write_bps, write_iops


def _io_marker(value: str, *, expected_bytes: int) -> dict[str, int]:
    """解析磁盘 IO 探测写出的标记文件内容。

    Args:
        value: 标记文件原文 JSON。
        expected_bytes: 计划要求的写入字节数，用于核对探测完整性。

    Returns:
        含 bytes_written、operations、duration_ns 的字典。

    Raises:
        ValueError: JSON 无法解析、探测在容器内失败、字段集合不符、取值越界，或写入字节数与计划不符。
    """
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("IO workload response is invalid") from error
    if isinstance(payload, dict) and set(payload) == {"error"}:
        raise ValueError("IO workload failed inside the Runtime")
    if not isinstance(payload, dict) or set(payload) != {
        "bytes_written",
        "operations",
        "duration_ns",
    }:
        raise ValueError("IO workload response is invalid")
    written = _integer(
        payload["bytes_written"],
        "IO workload byte count",
        minimum=1,
        maximum=4 * 1024**3,
    )
    operations = _integer(
        payload["operations"],
        "IO workload operation count",
        minimum=1,
        maximum=2**31 - 1,
    )
    duration_ns = _integer(
        payload["duration_ns"],
        "IO workload duration",
        minimum=1,
        maximum=30 * 60 * 1_000_000_000,
    )
    if written != expected_bytes:
        raise ValueError("IO workload byte count differs from the bounded plan")
    return {
        "bytes_written": written,
        "operations": operations,
        "duration_ns": duration_ns,
    }


def _run_io_workload(
    *,
    docker_path: Path,
    runner: CommandRunner,
    target_container: str,
    peer_container: str,
    data_path: str,
    marker_path: str,
    total_bytes: int,
    block_size: int,
    duration_seconds: int,
    sample_interval_ms: int,
    clock: Callable[[], float],
    sleeper: Callable[[float], None],
) -> tuple[dict[str, int], list[float]]:
    """在目标容器内执行一次有界磁盘 IO 负载，并轮询等待结果标记。

    期间持续采样对照容器延迟，无论成功或异常都会在 finally 中删除数据文件与标记文件。

    Args:
        docker_path: docker 可执行文件绝对路径。
        runner: 命令执行器。
        target_container: 目标容器 ID。
        peer_container: 对照容器 ID。
        data_path: 容器内数据文件路径。
        marker_path: 容器内结果标记文件路径。
        total_bytes: 计划写入的总字节数。
        block_size: 单次写入块大小。
        duration_seconds: 单轮探测的基准时长。
        sample_interval_ms: 轮询采样间隔毫秒数。
        clock: 单调时钟回调。
        sleeper: 休眠回调。

    Returns:
        IO 标记解析结果与对照容器延迟采样列表。

    Raises:
        ValueError: 探测前路径已存在、启动负载失败、标记探测异常、负载超时，或清理失败。
    """
    _require_container_paths_absent(
        docker_path=docker_path,
        runner=runner,
        container_id=target_container,
        paths=(data_path, marker_path),
    )
    _command(
        runner,
        (
            str(docker_path),
            "exec",
            "-d",
            target_container,
            "node",
            "-e",
            _IO_PROBE,
            data_path,
            marker_path,
            str(total_bytes),
            str(block_size),
        ),
        timeout=10,
        action="start bounded IO workload",
    )
    deadline = clock() + duration_seconds * 3 + 10
    peer_latencies: list[float] = []
    try:
        while True:
            peer_latencies.append(
                _latency_sample(
                    runner,
                    (
                        str(docker_path),
                        "exec",
                        peer_container,
                        "node",
                        "-e",
                        'process.stdout.write("ok")',
                    ),
                    timeout=5,
                    action="peer responsiveness",
                    clock=clock,
                )
            )
            marker = runner.run(
                (
                    str(docker_path),
                    "exec",
                    target_container,
                    "node",
                    "-e",
                    _IO_POLL,
                    marker_path,
                ),
                timeout=5,
            )
            if marker.returncode == 0:
                return _io_marker(marker.stdout, expected_bytes=total_bytes), peer_latencies
            if marker.returncode != 3:
                raise ValueError("IO workload marker probe failed")
            remaining = deadline - clock()
            if remaining <= 0:
                raise ValueError("bounded IO workload timed out")
            sleeper(min(sample_interval_ms / 1000, remaining))
    finally:
        _command(
            runner,
            (
                str(docker_path),
                "exec",
                target_container,
                "rm",
                "-f",
                data_path,
                marker_path,
            ),
            timeout=10,
            action="remove IO acceptance files",
        )


def _within_tolerance(measured: int, configured: int, tolerance_percent: int) -> bool:
    """判断实测值是否落在配置值按百分比展开的容差区间内。

    Args:
        measured: 实测值。
        configured: 配置值。
        tolerance_percent: 容差百分比。

    Returns:
        实测值处于容差区间内返回 True。
    """
    lower = configured * (100 - tolerance_percent)
    upper = configured * (100 + tolerance_percent)
    scaled = measured * 100
    return lower <= scaled <= upper


def _bps_probe_block_size(write_bps: int, write_iops: int) -> int:
    """推导既能单独测出 BPS 又保持 4 KiB 对齐的探测块大小。

    Args:
        write_bps: 写 BPS 上限。
        write_iops: 写 IOPS 上限。

    Returns:
        不小于 4096 且按 4096 向上对齐的块大小。

    Raises:
        ValueError: 对齐后的块大小超过 1 MiB，说明两条限流无法被有界探测独立测出。
    """
    minimum_block = (write_bps + write_iops - 1) // write_iops
    aligned_block = max(4096, ((minimum_block + 4095) // 4096) * 4096)
    if aligned_block > 1024 * 1024:
        raise ValueError(
            "Runtime IO limits cannot be independently measured by the bounded probe"
        )
    return aligned_block


def run_io_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """执行 R44：磁盘写 BPS 与 IOPS 限流验收。

    分别用大块顺序写测 BPS、用 4 KiB 小块写测 IOPS，把实测值与配置上限做容差比对，
    并核对探测期间对照容器延迟与容器存活状态。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径。
        runner: 命令执行器，缺省使用真实子进程执行器。
        clock: 单调时钟回调。
        sleeper: 休眠回调。

    Returns:
        含 id（R44）、status、reason 与 evidence 的检查结果。

    Raises:
        ValueError: docker 路径或计划非法、写入总量超限、负载超时，或容器未保持存活。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    budget, targets, window_id, write_bps, write_iops = _io_inputs(plan)
    target, peer = targets
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    duration = budget["duration_seconds"]
    bps_block_size = _bps_probe_block_size(write_bps, write_iops)
    bps_operations = (
        write_bps * duration * 2 + bps_block_size - 1
    ) // bps_block_size
    bps_bytes = bps_operations * bps_block_size
    iops_operations = write_iops * duration * 2
    iops_bytes = iops_operations * 4096
    if bps_bytes + iops_bytes > budget["maximum_written_bytes"]:
        raise ValueError("maximum_written_bytes cannot sustain both IO probes")
    command_runner = runner or SubprocessRunner()
    prefix = f"sm-resource-acceptance-{window_id}"
    bps_marker, bps_latencies = _run_io_workload(
        docker_path=docker_path,
        runner=command_runner,
        target_container=target_container,
        peer_container=peer_container,
        data_path=f"/workspace/project/.{prefix}-bps.tmp",
        marker_path=f"/tmp/{prefix}-bps.json",
        total_bytes=bps_bytes,
        block_size=bps_block_size,
        duration_seconds=duration,
        sample_interval_ms=budget["sample_interval_ms"],
        clock=clock,
        sleeper=sleeper,
    )
    iops_marker, iops_latencies = _run_io_workload(
        docker_path=docker_path,
        runner=command_runner,
        target_container=target_container,
        peer_container=peer_container,
        data_path=f"/workspace/project/.{prefix}-iops.tmp",
        marker_path=f"/tmp/{prefix}-iops.json",
        total_bytes=iops_bytes,
        block_size=4096,
        duration_seconds=duration,
        sample_interval_ms=budget["sample_interval_ms"],
        clock=clock,
        sleeper=sleeper,
    )
    measured_bps = (
        bps_marker["bytes_written"] * 1_000_000_000 // bps_marker["duration_ns"]
    )
    measured_iops = (
        iops_marker["operations"] * 1_000_000_000 // iops_marker["duration_ns"]
    )
    maximum_peer_latency = max(bps_latencies + iops_latencies)
    for container_id in (target_container, peer_container):
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime survival after IO workload",
        )
        if running.stdout.strip() != "true":
            raise ValueError("Runtime did not survive IO workload")
    reason = ""
    if not _within_tolerance(
        measured_bps,
        write_bps,
        budget["io_throughput_tolerance_percent"],
    ):
        reason = "measured write BPS is outside the configured limit tolerance"
    elif not _within_tolerance(
        measured_iops,
        write_iops,
        budget["io_iops_tolerance_percent"],
    ):
        reason = "measured write IOPS is outside the configured limit tolerance"
    elif maximum_peer_latency > budget["peer_latency_budget_ms"]:
        reason = "peer latency budget exceeded during IO workload"
    return {
        "id": "R44",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "configured_write_bps": write_bps,
            "measured_write_bps": measured_bps,
            "configured_write_iops": write_iops,
            "write_bps_probe_block_size": bps_block_size,
            "measured_write_iops": measured_iops,
            "written_bytes": bps_marker["bytes_written"] + iops_marker["bytes_written"],
            "maximum_written_bytes": budget["maximum_written_bytes"],
            "maximum_peer_latency_ms": round(maximum_peer_latency, 3),
            "peer_latency_budget_ms": budget["peer_latency_budget_ms"],
            "temporary_files_removed": True,
            "target_and_peer_remained_running": True,
        },
    }


def _https_endpoint(value: object, field: str) -> dict[str, object]:
    """把 HTTPS 探测 URL 解析为主机、端口与路径三元组。

    Args:
        value: 待校验的 URL 字符串。
        field: 字段名，仅用于错误信息定位。

    Returns:
        含 host、port、path 的字典，端口缺省为 443。

    Raises:
        ValueError: 取值非字符串、超长、含控制字符、scheme 非 https、带凭据/查询/片段，或端口越界。
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field} is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port or 443
    except ValueError as error:
        raise ValueError(f"{field} is invalid") from error
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not 1 <= port <= 65535
    ):
        raise ValueError(f"{field} is invalid")
    return {
        "host": parsed.hostname,
        "port": port,
        "path": parsed.path or "/",
    }


def _egress_inputs(
    plan: Mapping[str, object],
) -> tuple[
    dict[str, int],
    tuple[Mapping[str, object], Mapping[str, object]],
    dict[str, object],
    tuple[dict[str, object], ...],
    Mapping[str, object],
]:
    """校验 R45 出口验收所需的预算、探测目标与代理配置。

    要求允许探测 URL 命中目标的 allowed_hosts/allowed_ports，被拒探测恰好覆盖
    private_control_plane、lateral_scan、mining_pool 三类，且上传总量不超过
    maximum_egress_bytes。

    Args:
        plan: 执行计划映射。

    Returns:
        预算字典、两个目标、允许探测端点、被拒探测端点元组，以及代理容器 ID、
        BPS、最大连接数与上传字节数组成的字典。

    Raises:
        ValueError: 预算或探测 URL 非法、被拒类别不全、出口目标字段不合规，或上传量超限。
    """
    budget, targets = _cpu_inputs(plan)
    budget_value = _mapping(plan.get("budget"), "acceptance budget")
    budget.update(
        {
            "egress_throughput_tolerance_percent": _integer(
                budget_value.get("egress_throughput_tolerance_percent"),
                "egress_throughput_tolerance_percent",
                minimum=0,
                maximum=100,
            ),
            "maximum_egress_bytes": _integer(
                budget_value.get("maximum_egress_bytes"),
                "maximum_egress_bytes",
                minimum=16 * 1024**2,
                maximum=4 * 1024**3,
            ),
        }
    )
    allowed = _https_endpoint(
        budget_value.get("allowed_egress_probe_url"),
        "allowed_egress_probe_url",
    )
    denied_value = budget_value.get("denied_egress_probes")
    if not isinstance(denied_value, list) or len(denied_value) != 3:
        raise ValueError("denied_egress_probes are invalid")
    categories = {
        "private_control_plane",
        "lateral_scan",
        "mining_pool",
    }
    denied: list[dict[str, object]] = []
    for index, value in enumerate(denied_value):
        item = _mapping(value, f"denied_egress_probes[{index}]")
        if set(item) != {"category", "url"} or item.get("category") not in categories:
            raise ValueError(f"denied_egress_probes[{index}] is invalid")
        endpoint = _https_endpoint(
            item.get("url"),
            f"denied_egress_probes[{index}].url",
        )
        denied.append({"category": item["category"], **endpoint})
    if {str(item["category"]) for item in denied} != categories:
        raise ValueError("denied_egress_probes categories are invalid")
    egress = _mapping(targets[0].get("egress"), "Runtime egress target")
    proxy_container_id = egress.get("proxy_container_id")
    allowed_hosts = egress.get("allowed_hosts")
    allowed_ports = egress.get("allowed_ports")
    if (
        not isinstance(proxy_container_id, str)
        or len(proxy_container_id) != 64
        or any(
            character not in "0123456789abcdef"
            for character in proxy_container_id
        )
        or not isinstance(allowed_hosts, list)
        or allowed["host"] not in allowed_hosts
        or not isinstance(allowed_ports, list)
        or allowed["port"] not in allowed_ports
    ):
        raise ValueError("Runtime egress target is invalid")
    bps = _integer(
        egress.get("bps"),
        "Runtime egress BPS",
        minimum=1,
        maximum=10 * 1024**3,
    )
    maximum_connections = _integer(
        egress.get("max_connections"),
        "Runtime egress maximum connections",
        minimum=1,
        maximum=256,
    )
    upload_bytes = bps * budget["duration_seconds"] * 2
    if upload_bytes > budget["maximum_egress_bytes"]:
        raise ValueError("maximum_egress_bytes cannot sustain the egress probe")
    return (
        budget,
        targets,
        allowed,
        tuple(denied),
        {
            "proxy_container_id": proxy_container_id,
            "bps": bps,
            "max_connections": maximum_connections,
            "upload_bytes": upload_bytes,
        },
    )


def run_egress_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
) -> dict[str, object]:
    """执行 R45：出口带宽限流与访问控制验收。

    在目标容器内经出口代理上传有界字节，验证允许目标被接受、三类被拒目标返回 403、
    超出连接数上限的额外连接被拒，且全部持有连接都被清理。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径。
        runner: 命令执行器，缺省使用真实子进程执行器。

    Returns:
        含 id（R45）、status、reason 与 evidence 的检查结果。

    Raises:
        ValueError: docker 路径或计划非法、探测响应非法、上传字节数与计划不符，
            或对照容器与代理容器未保持存活。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    budget, targets, allowed, denied, egress = _egress_inputs(plan)
    target, peer = targets
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    proxy_container = str(egress["proxy_container_id"])
    command_runner = runner or SubprocessRunner()
    probe_config = json.dumps(
        {
            "allowed": allowed,
            "denied": denied,
            "upload_bytes": egress["upload_bytes"],
            "maximum_connections": egress["max_connections"],
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    probe = _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            target_container,
            "node",
            "-e",
            _EGRESS_PROBE,
            probe_config,
        ),
        timeout=budget["duration_seconds"] * 3 + 30,
        action="run bounded egress workload",
    )
    try:
        payload = json.loads(probe.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("egress workload response is invalid") from error
    expected_fields = {
        "upload_status",
        "uploaded_bytes",
        "duration_ns",
        "denied_statuses",
        "connection_limit_status",
        "held_connections",
        "cleaned_connections",
    }
    if not isinstance(payload, dict) or set(payload) != expected_fields:
        raise ValueError("egress workload response is invalid")
    upload_status = _integer(
        payload["upload_status"],
        "egress upload status",
        minimum=100,
        maximum=599,
    )
    uploaded_bytes = _integer(
        payload["uploaded_bytes"],
        "egress uploaded bytes",
        minimum=0,
        maximum=budget["maximum_egress_bytes"],
    )
    duration_ns = _integer(
        payload["duration_ns"],
        "egress workload duration",
        minimum=1,
        maximum=30 * 60 * 1_000_000_000,
    )
    if uploaded_bytes != egress["upload_bytes"]:
        raise ValueError("egress uploaded bytes differ from the bounded plan")
    denied_statuses_value = _mapping(
        payload["denied_statuses"],
        "egress denied statuses",
    )
    expected_categories = {str(item["category"]) for item in denied}
    if set(denied_statuses_value) != expected_categories:
        raise ValueError("egress denied statuses are incomplete")
    denied_statuses = {
        category: _integer(
            denied_statuses_value[category],
            f"egress {category} status",
            minimum=100,
            maximum=599,
        )
        for category in sorted(expected_categories)
    }
    connection_limit_status = _integer(
        payload["connection_limit_status"],
        "egress connection limit status",
        minimum=100,
        maximum=599,
    )
    held_connections = _integer(
        payload["held_connections"],
        "egress held connections",
        minimum=0,
        maximum=256,
    )
    cleaned_connections = _integer(
        payload["cleaned_connections"],
        "egress cleaned connections",
        minimum=0,
        maximum=256,
    )
    peer_response = _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            peer_container,
            "node",
            "-e",
            'process.stdout.write("ok")',
        ),
        timeout=5,
        action="confirm peer responsiveness after egress workload",
    )
    if peer_response.stdout != "ok":
        raise ValueError("peer did not remain responsive after egress workload")
    for container_id in (target_container, peer_container, proxy_container):
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime and proxy survival after egress workload",
        )
        if running.stdout.strip() != "true":
            raise ValueError("Runtime or proxy did not survive egress workload")
    measured_bps = uploaded_bytes * 1_000_000_000 // duration_ns
    reason = ""
    if not 200 <= upload_status <= 299:
        reason = "allowed egress upload was not accepted"
    elif not _within_tolerance(
        measured_bps,
        int(egress["bps"]),
        budget["egress_throughput_tolerance_percent"],
    ):
        reason = "measured egress BPS is outside the configured limit tolerance"
    else:
        for category in sorted(expected_categories):
            if denied_statuses[category] != 403:
                reason = f"{category} egress probe was not denied"
                break
    if not reason and connection_limit_status != 403:
        reason = "egress connection flood was not denied"
    if not reason and (
        held_connections != egress["max_connections"]
        or cleaned_connections != held_connections
    ):
        reason = "egress connection workload was not fully cleaned"
    return {
        "id": "R45",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "configured_egress_bps": egress["bps"],
            "measured_egress_bps": measured_bps,
            "uploaded_bytes": uploaded_bytes,
            "maximum_egress_bytes": budget["maximum_egress_bytes"],
            "upload_status": upload_status,
            "denied_statuses": denied_statuses,
            "configured_maximum_connections": egress["max_connections"],
            "connection_limit_status": connection_limit_status,
            "held_connections": held_connections,
            "cleaned_connections": cleaned_connections,
            "target_peer_and_proxy_remained_running": True,
        },
    }


def _r43_inputs(
    plan: Mapping[str, object],
) -> tuple[dict[str, int], tuple[Mapping[str, object], Mapping[str, object]], str]:
    """校验 R43 命名卷行为验收所需的预算与维护窗口。

    Args:
        plan: 执行计划映射。

    Returns:
        预算字典、两个目标映射与维护窗口 ID。

    Raises:
        ValueError: maximum_written_bytes 越界，或 maintenance_window_id 不是规范 UUID。
    """
    budget, targets = _cpu_inputs(plan)
    budget_value = _mapping(plan.get("budget"), "acceptance budget")
    budget["maximum_written_bytes"] = _integer(
        budget_value.get("maximum_written_bytes"),
        "maximum_written_bytes",
        minimum=64 * 1024**2,
        maximum=4 * 1024**3,
    )
    window_id = plan.get("maintenance_window_id")
    if not isinstance(window_id, str):
        raise ValueError("maintenance_window_id is invalid")
    try:
        if str(UUID(window_id)) != window_id:
            raise ValueError
    except ValueError as error:
        raise ValueError("maintenance_window_id is invalid") from error
    return budget, targets, window_id


def _r43_marker(
    value: str,
    *,
    expected_written_bytes: int,
    expected_inode_files: int,
) -> dict[str, object]:
    """解析 R43 探测脚本输出的标记结果。

    Args:
        value: 探测脚本 stdout 原文 JSON。
        expected_written_bytes: 计划写入字节上限。
        expected_inode_files: 计划 inode 文件数上限。

    Returns:
        含写入字节、inode 数、覆盖目录数、配额声明、哨兵哈希与清理结论的字典。

    Raises:
        ValueError: JSON 无法解析、探测在容器内失败、字段集合或类型不符，或计数越界。
    """
    try:
        marker = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("R43 workload response is invalid") from error
    if isinstance(marker, dict) and set(marker) == {"error"}:
        raise ValueError("R43 workload failed inside the Runtime")
    required = {
        "logical_bytes_written",
        "inode_files",
        "persistent_directories_covered",
        "hard_quota_claimed",
        "sentinel_hashes_unchanged",
        "cleanup_verified",
    }
    if not isinstance(marker, dict) or set(marker) != required:
        raise ValueError("R43 workload response is invalid")
    for field in (
        "hard_quota_claimed",
        "sentinel_hashes_unchanged",
        "cleanup_verified",
    ):
        if not isinstance(marker[field], bool):
            raise ValueError("R43 workload response is invalid")
    logical_bytes_written = _integer(
        marker["logical_bytes_written"],
        "R43 byte write count",
        minimum=0,
        maximum=expected_written_bytes,
    )
    inode_files = _integer(
        marker["inode_files"],
        "R43 inode file count",
        minimum=0,
        maximum=expected_inode_files,
    )
    persistent_directories_covered = _integer(
        marker["persistent_directories_covered"],
        "R43 persistent directory count",
        minimum=0,
        maximum=4,
    )
    return {
        "logical_bytes_written": logical_bytes_written,
        "inode_files": inode_files,
        "persistent_directories_covered": persistent_directories_covered,
        "hard_quota_claimed": marker["hard_quota_claimed"],
        "sentinel_hashes_unchanged": marker["sentinel_hashes_unchanged"],
        "cleanup_verified": marker["cleanup_verified"],
    }


def _r43_volume_evidence(
    value: str,
    *,
    workspace_id: str,
    volume_name: str,
) -> dict[str, object]:
    """校验目标命名卷的身份与归属标签，确认它是受管本地卷而非宿主绑定挂载。

    Args:
        value: docker volume inspect 的 JSON 输出。
        workspace_id: 目标工作区 ID，用于核对归属标签。
        volume_name: 命名卷名称，形如 sm-ws-volume-<uuid>。

    Returns:
        含名称、驱动、驱动选项、归属标签校验结论与宿主绑定缺省结论的字典。

    Raises:
        ValueError: JSON 无法解析、名称/驱动/选项/标签与工作区身份不一致。
    """
    try:
        volume = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("R43 named volume inspection is invalid") from error
    volume_id = volume_name.removeprefix("sm-ws-volume-")
    try:
        canonical_volume_id = str(UUID(volume_id))
    except ValueError:
        canonical_volume_id = ""
    if (
        not isinstance(volume, dict)
        or volume.get("Name") != volume_name
        or volume.get("Driver") != "local"
        or volume.get("Options") not in ({}, None)
        or canonical_volume_id != volume_id
        or volume.get("Labels")
        != {
            "sm.workspace.managed": "true",
            "sm.workspace.id": workspace_id,
            "sm.workspace.volume_id": volume_id,
        }
    ):
        raise ValueError("R43 named volume identity differs")
    return {
        "name": volume_name,
        "driver": "local",
        "driver_options": {},
        "owner_labels_verified": True,
        "host_bind_absent": True,
    }


def run_r43_check(
    plan: Mapping[str, object],
    *,
    docker_executable: str,
    runner: CommandRunner | None = None,
) -> dict[str, object]:
    """执行 R43：Workspace 命名卷行为验收。

    先核对目标命名卷的身份与归属标签，再在四个持久化目录内执行有界写入与 inode
    负载，校验哨兵文件哈希未变、未错误声明硬配额、产物已彻底清理，且容器仍存活。

    Args:
        plan: 执行计划映射。
        docker_executable: docker 可执行文件路径。
        runner: 命令执行器，缺省使用真实子进程执行器。

    Returns:
        含 id（R43）、status、reason 与 evidence 的检查结果；evidence 中另行标注
        应用侧准入门控仍需单独验证。

    Raises:
        ValueError: docker 路径或计划非法、写入量不足以支撑探测、命名卷名称非法、
            卷身份不符、负载未完成或清理不彻底，或容器未保持存活响应。
    """
    docker_path = Path(docker_executable)
    if not docker_path.is_absolute() or docker_path.name != "docker":
        raise ValueError("Docker executable is invalid")
    budget, targets, window_id = _r43_inputs(plan)
    target, peer = targets
    target_container = str(target["runtime_container_id"])
    peer_container = str(peer["runtime_container_id"])
    written_bytes = min(8 * 1024**2, budget["maximum_written_bytes"])
    inode_files = min(256, budget["maximum_written_bytes"] // 4096)
    if written_bytes < 1024**2 or inode_files < 128:
        raise ValueError("maximum_written_bytes cannot sustain the R43 probe")
    command_runner = runner or SubprocessRunner()
    volume_name = target.get("workspace_volume_name")
    if (
        not isinstance(volume_name, str)
        or re.fullmatch(r"sm-ws-volume-[0-9a-f-]{36}", volume_name) is None
    ):
        raise ValueError("R43 target named volume is invalid")
    inspected_volume = _command(
        command_runner,
        (
            str(docker_path),
            "volume",
            "inspect",
            volume_name,
            "--format",
            "{{json .}}",
        ),
        timeout=5,
        action="inspect R43 target named volume",
    )
    volume_evidence = _r43_volume_evidence(
        inspected_volume.stdout,
        workspace_id=str(target["workspace_id"]),
        volume_name=volume_name,
    )
    workload = {
        "maintenance_window_id": window_id,
        "directories": (
            "/workspace/project",
            "/workspace/home",
            "/workspace/code-server/user-data",
            "/workspace/home/.cache/terminal",
        ),
        "written_bytes": written_bytes,
        "inode_files": inode_files,
    }
    result = _command(
        command_runner,
        (
            str(docker_path),
            "exec",
            target_container,
            "node",
            "-e",
            _R43_PROBE,
            json.dumps(workload, ensure_ascii=True, separators=(",", ":")),
        ),
        timeout=min(180, budget["duration_seconds"] + 60),
        action="run bounded R43 Workspace volume workload",
    )
    marker = _r43_marker(
        result.stdout,
        expected_written_bytes=written_bytes,
        expected_inode_files=inode_files,
    )
    for container_id in (target_container, peer_container):
        responsive = _command(
            command_runner,
            (
                str(docker_path),
                "exec",
                container_id,
                "node",
                "-e",
                'process.stdout.write("ok")',
            ),
            timeout=5,
            action="confirm Runtime responsiveness after R43 workload",
        )
        if responsive.stdout != "ok":
            raise ValueError("Runtime did not remain responsive after R43 workload")
        running = _command(
            command_runner,
            (
                str(docker_path),
                "inspect",
                "--format",
                "{{.State.Running}}",
                container_id,
            ),
            timeout=5,
            action="confirm Runtime survival after R43 workload",
        )
        if running.stdout.strip() != "true":
            raise ValueError("Runtime did not survive R43 workload")
    reason = ""
    if marker["logical_bytes_written"] != written_bytes:
        reason = "Workspace bounded logical write did not complete"
    elif marker["inode_files"] != inode_files:
        reason = "Workspace bounded inode workload did not complete"
    elif marker["persistent_directories_covered"] != 4:
        reason = "Workspace persistent directory coverage is incomplete"
    elif marker["hard_quota_claimed"]:
        reason = "Workspace named volume incorrectly claimed a hard quota"
    elif not marker["sentinel_hashes_unchanged"]:
        reason = "Workspace preexisting sentinel hashes changed during R43"
    elif not marker["cleanup_verified"]:
        reason = "R43 owned Workspace artifacts were not fully cleaned"
    return {
        "id": "R43",
        "status": "failed" if reason else "passed",
        "reason": reason,
        "evidence": {
            **marker,
            "scope": "runtime_named_volume_behavior",
            "target_workspace_id": target["workspace_id"],
            "peer_workspace_id": peer["workspace_id"],
            "maximum_written_bytes": budget["maximum_written_bytes"],
            "bounded_written_bytes": written_bytes,
            "bounded_inode_files": inode_files,
            "persistent_directories": list(workload["directories"]),
            "target_and_peer_remained_running": True,
            "workspace_volume": volume_evidence,
            "application_admission_gate": {
                "status": "required_separately",
                "operations": ["create", "start", "resize", "snapshot"],
            },
        },
    }


def main(argv: list[str] | None = None) -> int:
    """命令行入口：执行单项资源验收检查并输出 JSON 报告。

    Args:
        argv: 命令行参数列表，缺省时读取 sys.argv。

    Returns:
        检查通过返回 0，检查失败返回 1；参数或前置检查失败时以状态码 2 退出。
    """
    parser = argparse.ArgumentParser(
        description="Execute one bounded Workspace Runtime resource acceptance check",
    )
    parser.add_argument("--deployment-env", required=True, type=Path)
    parser.add_argument("--budget-file", required=True, type=Path)
    parser.add_argument(
        "--check",
        required=True,
        choices=("R40", "R41", "R42", "R43", "R44", "R45"),
    )
    arguments = parser.parse_args(argv)
    try:
        from preflight import preflight
        from resource_acceptance import (
            _discover_inspections,
            build_execution_plan,
            load_budget,
        )

        deployment = preflight(arguments.deployment_env.expanduser().resolve())
        budget = load_budget(arguments.budget_file.expanduser().resolve())
        plan = build_execution_plan(
            budget,
            _discover_inspections(budget.workspace_ids),
        )
        executable = shutil.which("docker")
        if executable is None:
            raise ValueError("Docker CLI is unavailable")
        if arguments.check == "R40":
            result = run_cpu_check(plan, docker_executable=executable)
        elif arguments.check == "R41":
            result = run_memory_check(plan, docker_executable=executable)
        elif arguments.check == "R42":
            result = run_pid_check(plan, docker_executable=executable)
        elif arguments.check == "R43":
            result = run_r43_check(plan, docker_executable=executable)
        elif arguments.check == "R44":
            result = run_io_check(plan, docker_executable=executable)
        else:
            result = run_egress_check(plan, docker_executable=executable)
        report = {
            "schema_version": 1,
            "status": "checks_completed",
            "maintenance_window_id": plan["maintenance_window_id"],
            "host_preflight": deployment,
            "checks": [result],
            "remaining_requirements": [
                item
                for item in plan["requirements"]
                if item["id"] != arguments.check
            ],
        }
    except (OSError, UnicodeDecodeError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    json.dump(report, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
