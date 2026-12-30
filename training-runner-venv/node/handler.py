"""Venv Runner 由 Panel 插件交付的节点运行时实现。"""
from __future__ import annotations

import hashlib
import re
import shlex
import time
from collections.abc import Mapping

from utils.plugin_manager import NodePluginBase


# 各动作的字段白名单、允许的信号集合、数据集规模上限，以及插件内部使用的占位符与文件名常量。
_BUILDING_CACHES: set[str] = set()
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PYTHON_VERSION_RE = re.compile(r"^3(?:\.\d{1,2}){0,2}$")
_SHA256_RE = re.compile(r"^[A-Fa-f0-9]{64}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PREPARE_FIELDS = frozenset({
    "request_id",
    "job_id",
    "progress_token",
    "python_version",
    "requirements_url",
    "requirements_sha256",
    "wheelhouse_url",
    "wheelhouse_sha256",
    "wheel_files",
    "venv_archive_url",
    "venv_archive_sha256",
    "cache_key",
    "code_repo_ref",
    "dataset_version_refs",
    "input_file_refs",
    "project_id",
    "attempt_id", "attempt_generation",
})
_LAUNCH_FIELDS = frozenset({
    "reliable_output", "output_envelope_key",
    "request_id",
    "job_id",
    "progress_token",
    "entrypoint",
    "args",
    "env",
    "working_dir",
    "gpu_indices",
    "timeout_seconds",
    "isolation",
    "collect_artifacts",
    "user_identity",
    "attempt_id", "attempt_generation",
})
_ISOLATION_FIELDS = frozenset({
    "mode",
    "run_as_user",
    "cpu_limit_percent",
    "memory_limit_mb",
    "pids_limit",
    "disk_limit_mb",
    "env_allowlist",
    "cleanup_policy",
    "job_id",
    "allow_insecure_fallback",
    # 平台用户私有组名：任务用户加入该组以写持久 home（节点侧校验归属）。
    "platform_group",
})
_SIGNAL_FIELDS = frozenset({"request_id", "handle_id", "job_id", "pid", "process_id", "signal"})
_PROBE_FIELDS = frozenset({
    "request_id",
    "handle_id",
    "job_id",
    "pid",
    "process_id",
    "include_logs",
    "stdout_offset",
    "stderr_offset",
})
_CLEANUP_FIELDS = frozenset({"request_id", "handle_id", "job_id", "retain_artifacts", "attempt_id", "attempt_generation"})
_CODE_REF_FIELDS = frozenset({"snapshot_id", "presigned_url", "content_hash", "archive_format", "object_key"})
_DATASET_REF_FIELDS = frozenset({"version_id", "content_hash", "files", "archive_format", "volumes"})
_DATASET_VOLUME_FIELDS = frozenset({"volume_index", "object_key_hint", "size_bytes", "sha256", "presigned_url"})
_DATASET_FILE_FIELDS = frozenset({"path", "sha256", "size_bytes", "presigned_url"})
_ALLOWED_SIGNALS = frozenset({"TERM", "KILL", "PAUSE", "RESUME"})
_MAX_DATASET_VERSIONS = 16
_MAX_DATASET_FILES = 2048
_MAX_DATASET_VOLUMES = 100
_MAX_DATASET_VOLUME_BYTES = 4 * 1024 * 1024 * 1024
_MAX_DATASET_BYTES = 100 * 1024 * 1024 * 1024
_WORKSPACE_ROOT_PLACEHOLDER = "${SM_WORKSPACE_ROOT}"
_USER_REFERENCE_FILE = "user-reference.json"
_PREPARATION_LOG_RECEIPT = "preparation-log-receipt.json"


def _object(payload: object, label: str) -> dict[str, object]:
    """把 payload 转换为字符串键对象。

    Args:
        payload: 待转换的原始载荷。
        label: 用于错误信息的载荷名。

    Returns:
        字符串键字典。

    Raises:
        ValueError: 载荷不是映射时抛出。
    """
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} payload must be an object")
    return {str(key): value for key, value in payload.items()}


def _reject_unknown(data: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    """拒绝未声明字段。

    Args:
        data: 已转换为字符串键的载荷。
        allowed: 允许的字段名集合。
        label: 用于错误信息的载荷名。

    Raises:
        ValueError: 存在白名单之外的字段时抛出。
    """
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"unknown {label} fields: {', '.join(sorted(unknown))}")


def _required_text(data: Mapping[str, object], key: str) -> str:
    """读取必填文本。

    Args:
        data: 载荷字典。
        key: 字段名。

    Returns:
        去除首尾空白后的文本。

    Raises:
        ValueError: 文本为空或含 NUL 字符时抛出。
    """
    value = str(data.get(key) or "").strip()
    if not value or "\x00" in value:
        raise ValueError(f"{key} is required")
    return value


def _token(data: Mapping[str, object], key: str) -> str:
    """读取安全 token。

    Args:
        data: 载荷字典。
        key: 字段名。

    Returns:
        通过白名单校验的 token。

    Raises:
        ValueError: token 为空、含非法字符或为路径片段时抛出。
    """
    value = _required_text(data, key)
    if not _TOKEN_RE.fullmatch(value) or value in {".", ".."} or ".." in value:
        raise ValueError(f"{key} is invalid")
    return value


def _optional_url(data: Mapping[str, object], key: str) -> str:
    """读取可选 HTTP(S) URL。

    Args:
        data: 载荷字典。
        key: 字段名。

    Returns:
        URL 字符串；未提供时为空串。

    Raises:
        ValueError: 非空值不是 HTTP(S) 协议时抛出。
    """
    value = str(data.get(key) or "").strip()
    if value and not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError(f"{key} must be HTTP(S)")
    return value


def _optional_hash(data: Mapping[str, object], key: str, *, required: bool = False) -> str:
    """读取可选 SHA256。

    Args:
        data: 载荷字典。
        key: 字段名。
        required: 是否必填。

    Returns:
        小写十六进制摘要；未提供且非必填时为空串。

    Raises:
        ValueError: 必填项缺失或格式不是 64 位十六进制时抛出。
    """
    value = str(data.get(key) or "").strip().lower()
    if required and not value:
        raise ValueError(f"{key} is required")
    if value and not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{key} is invalid")
    return value


def _relative_path(value: object, field: str) -> str:
    """校验插件业务相对路径。

    Args:
        value: 待校验的原始值。
        field: 用于错误信息的字段名。

    Returns:
        去除首尾空白后的相对路径。

    Raises:
        ValueError: 路径为空、含 NUL 或反斜杠、为绝对路径或含空段与点段时抛出。
    """
    text = str(value or "").strip()
    parts = text.split("/") if text else []
    if not text or "\x00" in text or "\\" in text or text.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"{field} must be a safe relative path")
    return text


def _parse_code_ref(value: object) -> dict[str, str]:
    """解析可选代码快照引用。

    Args:
        value: 原始引用；None 或空字典表示无代码快照。

    Returns:
        含快照标识、预签名地址、内容哈希、归档格式与对象键的字典。

    Raises:
        ValueError: 存在未声明字段或归档格式不受支持时抛出。
    """
    if value in (None, {}):
        return {}
    data = _object(value, "code_repo_ref")
    _reject_unknown(data, _CODE_REF_FIELDS, "code_repo_ref")
    archive_format = str(data.get("archive_format") or "tar.gz").strip().lower()
    if archive_format not in {"tar", "tar.gz", "tgz", "zip"}:
        raise ValueError("code_repo_ref.archive_format is invalid")
    return {
        "snapshot_id": _token(data, "snapshot_id"),
        "presigned_url": _optional_url(data, "presigned_url"),
        "content_hash": _optional_hash(data, "content_hash", required=True),
        "archive_format": archive_format,
        "object_key": str(data.get("object_key") or "").strip(),
    }


def _parse_dataset_refs(value: object) -> tuple[dict[str, object], ...]:
    """严格解析数据集版本引用，支持逐文件与分卷 tar 归档两种形态。

    逐文件形态要求每个文件都有预签名地址与摘要；分卷形态要求卷序号连续、
    卷名符合约定且总量受上限约束。两种形态都校验总字节数不超过数据集上限。

    Args:
        value: 原始引用列表；None 或空列表表示无数据集。

    Returns:
        数据集引用字典元组。

    Raises:
        ValueError: 版本数超上限、版本重复、字段缺失、路径不安全或总量越限时抛出。
    """
    if value in (None, []):
        return ()
    if not isinstance(value, list) or len(value) > _MAX_DATASET_VERSIONS:
        raise ValueError("dataset_version_refs must be a bounded array")
    refs = []
    seen_versions = set()
    total_files = 0
    total_bytes = 0
    for raw_ref in value:
        ref = _object(raw_ref, "dataset ref")
        _reject_unknown(ref, _DATASET_REF_FIELDS, "dataset ref")
        version_id = _token(ref, "version_id")
        if version_id in seen_versions:
            raise ValueError("dataset version_id must be unique")
        seen_versions.add(version_id)
        content_hash = _optional_hash(ref, "content_hash", required=True)
        raw_files = ref.get("files")
        if not isinstance(raw_files, list):
            raise ValueError("dataset files must be an array")
        if "archive_format" in ref or "volumes" in ref:
            if ref.get("archive_format") != "tar" or raw_files:
                raise ValueError("dataset archive must be tar with no individual files")
            raw_volumes = ref.get("volumes")
            if not isinstance(raw_volumes, list) or not 1 <= len(raw_volumes) <= _MAX_DATASET_VOLUMES:
                raise ValueError("dataset archive volume count is invalid")
            volumes = []
            for index, raw_volume in enumerate(raw_volumes):
                volume = _object(raw_volume, "dataset archive volume")
                _reject_unknown(volume, _DATASET_VOLUME_FIELDS, "dataset archive volume")
                number = volume.get("volume_index")
                if isinstance(number, bool) or not isinstance(number, int) or number != index:
                    raise ValueError("dataset archive volume indexes must be contiguous in order")
                hint = f"volume-{index:05d}.tar"
                if volume.get("object_key_hint") != hint:
                    raise ValueError("dataset archive volume name is invalid")
                size = volume.get("size_bytes")
                if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= _MAX_DATASET_VOLUME_BYTES:
                    raise ValueError("dataset archive volume size_bytes is invalid")
                total_bytes += size
                if total_bytes > _MAX_DATASET_BYTES:
                    raise ValueError("dataset total size exceeds limit")
                url = _optional_url(volume, "presigned_url")
                if not url:
                    raise ValueError("dataset archive presigned_url is required")
                volumes.append({
                    "volume_index": index, "object_key_hint": hint, "size_bytes": size,
                    "sha256": _optional_hash(volume, "sha256", required=True), "presigned_url": url,
                })
            refs.append({"version_id": version_id, "content_hash": content_hash,
                         "archive_format": "tar", "volumes": tuple(volumes), "files": ()})
            continue
        files = []
        seen_paths = set()
        for raw_file in raw_files:
            total_files += 1
            if total_files > _MAX_DATASET_FILES:
                raise ValueError("dataset file count exceeds limit")
            item = _object(raw_file, "dataset file")
            _reject_unknown(item, _DATASET_FILE_FIELDS, "dataset file")
            path = _relative_path(item.get("path"), "dataset file path")
            if path in seen_paths:
                raise ValueError("dataset file paths must be unique")
            seen_paths.add(path)
            size_bytes = item.get("size_bytes")
            if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
                raise ValueError("dataset file size_bytes is invalid")
            total_bytes += size_bytes
            if total_bytes > _MAX_DATASET_BYTES:
                raise ValueError("dataset total size exceeds limit")
            files.append({
                "path": path,
                "sha256": _optional_hash(item, "sha256", required=True),
                "size_bytes": size_bytes,
                "presigned_url": _optional_url(item, "presigned_url"),
            })
            if not files[-1]["presigned_url"]:
                raise ValueError("dataset file presigned_url is required")
        refs.append({
            "version_id": version_id,
            "content_hash": content_hash,
            "files": tuple(files),
        })
    return tuple(refs)


def _parse_progress_token(data: Mapping[str, object]) -> str:
    """读取可选的进度令牌，给定时必须是 32 位小写十六进制。

    Args:
        data: 载荷字典。

    Returns:
        进度令牌；未提供时为空串。

    Raises:
        ValueError: 令牌格式不是 32 位小写十六进制时抛出。
    """
    token = str(data.get("progress_token") or "")
    if token and re.fullmatch(r"[0-9a-f]{32}", token) is None:
        raise ValueError("progress_token is invalid")
    return token


def _attempt_binding(data: Mapping[str, object]) -> dict[str, object]:
    """解析可选的派发尝试绑定，要求标识与代次成对出现。

    Args:
        data: 载荷字典。

    Returns:
        含尝试标识与代次的字典；两者都缺失时为空字典。

    Raises:
        ValueError: 标识格式或代次取值不合法时抛出。
    """
    if "attempt_id" not in data and "attempt_generation" not in data:
        return {}
    attempt = data.get("attempt_id")
    generation = data.get("attempt_generation")
    if not isinstance(attempt, str) or re.fullmatch(r"dispatch-[0-9a-f]{64}", attempt) is None:
        raise ValueError("attempt_id is invalid")
    if isinstance(generation, bool) or not isinstance(generation, int) or not 1 <= generation <= 2**63 - 1:
        raise ValueError("attempt_generation is invalid")
    return {"attempt_id": attempt, "attempt_generation": generation}


def _wheel_files(value, digest):
    if not isinstance(value, list) or not 1 <= len(value) <= 512:
        raise ValueError("invalid wheel list")
    names = set()
    checksum = hashlib.sha256()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"filename", "sha256", "size", "presigned_url"}:
            raise ValueError("invalid wheel entry")
        name = item["filename"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,250}\.whl", name)
                or name.lower() in names or not isinstance(item["size"], int) or isinstance(item["size"], bool) or item["size"] <= 0
                or not isinstance(item["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", item["sha256"])
                or not isinstance(item["presigned_url"], str) or not _optional_url(item, "presigned_url")):
            raise ValueError("invalid wheel metadata")
        names.add(name.lower())
        checksum.update(f"{name}:{item['sha256']}:{item['size']}\n".encode())
    if checksum.hexdigest() != digest:
        raise ValueError("wheel manifest checksum mismatch")
    return value


def parse_prepare_payload(payload: object) -> dict[str, object]:
    """严格解析 prepare payload。

    受保护输入出现时必须同时给出精确的项目标识与派发尝试绑定；
    给出依赖清单时必须同时提供 wheelhouse 或 venv 归档，禁止直连公网装包。

    Args:
        payload: 原始载荷。

    Returns:
        规范化后的准备参数字典。

    Raises:
        ValueError: 存在未声明字段、必填项缺失、URL 与摘要不配对或约束不满足时抛出。
    """
    data = _object(payload, "prepare")
    _reject_unknown(data, _PREPARE_FIELDS, "prepare")
    input_refs = data.get("input_file_refs", [])
    if not isinstance(input_refs, list):
        raise ValueError("invalid input file references")
    guarded = any(isinstance(item, dict) and ("transfer_protocol" in item or "guarded_artifact_id" in item)
                  for item in input_refs)
    if guarded:
        project_id = data.get("project_id")
        if (not isinstance(project_id, str)
                or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", project_id)
                or not _attempt_binding(data)):
            raise ValueError("guarded input requires exact project and attempt")
    elif "project_id" in data:
        raise ValueError("project_id requires guarded inputs")
    python_version = _required_text(data, "python_version")
    if not _PYTHON_VERSION_RE.fullmatch(python_version):
        raise ValueError("python_version is invalid")
    requirements_url = _optional_url(data, "requirements_url")
    wheelhouse_url = _optional_url(data, "wheelhouse_url")
    archive_url = _optional_url(data, "venv_archive_url")
    requirements_hash = _optional_hash(data, "requirements_sha256", required=bool(requirements_url))
    wheelhouse_hash = _optional_hash(data, "wheelhouse_sha256", required=bool(wheelhouse_url))
    archive_hash = _optional_hash(data, "venv_archive_sha256", required=bool(archive_url))
    files = _wheel_files(data["wheel_files"], wheelhouse_hash) if "wheel_files" in data else []
    if files and (not requirements_url or wheelhouse_url or archive_url):
        raise ValueError("ambiguous wheel source")
    if requirements_url and not wheelhouse_url and not archive_url and not files:
        raise ValueError("direct network package installation is not allowed; wheelhouse or archive is required")
    return {
        "request_id": _token(data, "request_id"),
        "job_id": _token(data, "job_id"),
        **_attempt_binding(data),
        **({"progress_token": _parse_progress_token(data)} if data.get("progress_token") else {}),
        "python_version": python_version,
        "requirements_url": requirements_url,
        "requirements_sha256": requirements_hash,
        "wheelhouse_url": wheelhouse_url,
        "wheelhouse_sha256": wheelhouse_hash,
        **({"wheel_files": files} if files else {}),
        "venv_archive_url": archive_url,
        "venv_archive_sha256": archive_hash,
        "cache_key": _token(data, "cache_key"),
        "code_repo_ref": _parse_code_ref(data.get("code_repo_ref")),
        "dataset_version_refs": _parse_dataset_refs(data.get("dataset_version_refs")),
        "input_file_refs": data.get("input_file_refs", []),
    }


def parse_launch_payload(payload: object) -> dict[str, object]:
    """严格解析 launch payload。

    隔离模式必须为 restricted；启用可靠输出时必须给出经认证的输出信封键；
    用户身份只用作目录名与用户派生输入，校验强度与 token 相同。

    Args:
        payload: 原始载荷。

    Returns:
        规范化后的启动参数字典。

    Raises:
        ValueError: 存在未声明字段、参数类型或取值不合规时抛出。
    """
    data = _object(payload, "launch")
    _reject_unknown(data, _LAUNCH_FIELDS, "launch")
    raw_args = data.get("args") or []
    if not isinstance(raw_args, list) or any(not isinstance(item, str) or "\x00" in item for item in raw_args):
        raise ValueError("args must be a string array")
    raw_env = data.get("env") or []
    if not isinstance(raw_env, list):
        raise ValueError("env must be an array")
    environment: dict[str, str] = {}
    for item in raw_env:
        env_item = _object(item, "env item")
        _reject_unknown(env_item, frozenset({"key", "value"}), "env item")
        key = _required_text(env_item, "key")
        if not _ENV_KEY_RE.fullmatch(key):
            raise ValueError("env key is invalid")
        environment[key] = str(env_item.get("value") or "")
    raw_gpu_indices = data.get("gpu_indices") or []
    if not isinstance(raw_gpu_indices, list) or any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in raw_gpu_indices):
        raise ValueError("gpu_indices must be non-negative integers")
    isolation = _object(data.get("isolation"), "isolation")
    _reject_unknown(isolation, _ISOLATION_FIELDS, "isolation")
    if str(isolation.get("mode") or "") != "restricted":
        raise ValueError("isolation.mode must be restricted")
    timeout_seconds = data.get("timeout_seconds")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
        raise ValueError("timeout_seconds must be a positive integer")
    reliable_output = data.get("reliable_output", False)
    if not isinstance(reliable_output, bool):
        raise ValueError("reliable_output must be a boolean")
    if reliable_output and (not isinstance(data.get("output_envelope_key"),str) or
            re.fullmatch(r"[0-9a-f]{64}",data.get("output_envelope_key")) is None):
        raise ValueError("authenticated output envelope key missing")
    collect_artifacts = data.get("collect_artifacts", False)
    # 节点插件沙箱的受限 builtins 不暴露 type()，这里用 isinstance 做等价严格校验。
    if not isinstance(collect_artifacts, bool):
        raise ValueError("collect_artifacts must be a boolean")
    user_identity = str(data.get("user_identity") or "")
    if user_identity:
        # 只用作目录名与用户派生输入：与 _token 同等严格，杜绝路径片段。
        if not _TOKEN_RE.fullmatch(user_identity) or user_identity in {".", ".."} or ".." in user_identity:
            raise ValueError("user_identity is invalid")
    return {
        "request_id": _token(data, "request_id"),
        "job_id": _token(data, "job_id"),
        **_attempt_binding(data),
        **({"progress_token": _parse_progress_token(data)} if data.get("progress_token") else {}),
        "entrypoint": _relative_path(data.get("entrypoint"), "entrypoint"),
        "args": tuple(raw_args),
        "env": environment,
        "working_dir": _relative_path(data.get("working_dir"), "working_dir"),
        "gpu_indices": tuple(raw_gpu_indices),
        "timeout_seconds": timeout_seconds,
        "isolation": isolation,
        "collect_artifacts": collect_artifacts,
        "reliable_output": reliable_output,
        "user_identity": user_identity,
    }


def _parse_pid(value: object) -> int:
    """解析 pid 或 pid:<number>。

    Args:
        value: 原始标识，可带 pid: 前缀。

    Returns:
        正整数进程标识。

    Raises:
        ValueError: 不是纯数字或小于 1 时抛出。
    """
    text = str(value or "").strip()
    if text.startswith("pid:"):
        text = text[4:]
    if not text.isdigit() or int(text) < 1:
        raise ValueError("pid is invalid")
    return int(text)


def _expand_workspace_args(args, workspace_root: str) -> tuple[str, ...]:
    """只展开本插件定义的 workspace 占位符，不读取任意宿主环境变量。

    Args:
        args: 待展开的参数元组。
        workspace_root: 工作区绝对根路径。

    Returns:
        展开后的参数元组。

    Raises:
        ValueError: 工作区根不是绝对路径或含 NUL 字符时抛出。
    """
    root = str(workspace_root or "").strip().rstrip("/\\")
    absolute = root.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", root)) or root.startswith("\\\\")
    if not root or "\x00" in root or not absolute:
        raise ValueError("workspace root must be an absolute runtime path")
    expanded = []
    for arg in args:
        key, sep, value = str(arg).partition("=")
        path = value if sep else key
        if path == "/workspace" or path.startswith("/workspace/"):
            path = _WORKSPACE_ROOT_PLACEHOLDER + path[len("/workspace"):]
        expanded.append((key + sep if sep else "") + path.replace(_WORKSPACE_ROOT_PLACEHOLDER, root))
    return tuple(expanded)



# 匹配已被派发器绑定到具体数据集版本的 argv 元素：可选键名前缀、版本标识与相对路径后缀。
_DATASET_BOUND_RE = re.compile(
    r"([A-Za-z0-9_.-]+=)?\{@d:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\}(.*)"
)


def _resolve_dataset_argument(token: str, allowed_ids, resolve_path) -> str:
    """解析单个 argv 元素中由派发器绑定的数据集引用。

    Args:
        token: 单个 argv 元素。
        allowed_ids: 本任务已准备的数据集版本标识集合。
        resolve_path: 把版本标识与相对路径解析为绝对路径的回调。

    Returns:
        解析后的 argv 元素；不含绑定引用时原样返回。

    Raises:
        ValueError: 存在未绑定引用、格式非法、版本未准备或相对路径不安全时抛出。
    """
    if "{dataset" in token:
        raise ValueError("unbound dataset reference")
    if "{@d" not in token:
        return token
    match = _DATASET_BOUND_RE.fullmatch(token)
    if not match:
        raise ValueError("invalid bound dataset reference")
    prefix, version_id, suffix = match.groups()
    if version_id not in allowed_ids:
        raise ValueError("dataset version was not prepared for this job")
    if suffix and (not suffix.startswith("/") or any(
        part in ("", ".", "..") or part.endswith((" ", ".")) or any(
            ord(character) < 32 or ord(character) == 127 or character in "\\{}$:"
            for character in part
        ) for part in suffix[1:].split("/")
    )):
        raise ValueError("invalid dataset relative path")
    return (prefix or "") + resolve_path(version_id, suffix)


class TrainingRunnerVenvNodePlugin(NodePluginBase):
    """通过通用运行时 Port 实现 Venv Runner 节点动作。"""

    async def _preparation_stage(self, data: Mapping[str, object], stage: str, *, size_bytes: int | None = None) -> None:
        """向面板回送一个准备阶段进度事件；无进度令牌或回送失败时静默跳过。

        Args:
            data: 已解析的准备参数。
            stage: 阶段名。
            size_bytes: 可选的阶段产物字节数，仅在校验通过时附带。
        """
        self.runtime.assert_workload_open(str(data["job_id"]))
        token = str(data.get("progress_token") or "")
        if not token:
            return
        try:
            output = {
                "request_id": str(data["request_id"]), "job_id": str(data["job_id"]),
                "phase": "preparation.stage",
                "stream": "stderr" if stage in {"code_download_failed", "code_extract_failed"} else "stdout",
                "seq": 0,
                "stage": stage, "progress_token": token,
            }
            if stage == "code_verified" and isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and 0 <= size_bytes <= 2**40:
                output["size_bytes"] = size_bytes
            await self.send_to_server("output", output)
        except Exception:
            pass

    def _process_output_kwargs(self, request_id: str, job_id: str,
                               data: Mapping[str, object], stage: str) -> dict:
        """按阶段决定准备子进程输出的回传方式与上下文。

        缺少进度证明时只请求摘要输出，绝不请求任意准备子进程的原始输出；
        依赖安装阶段单独走 installer 流，便于面板区分装包日志与构建日志。

        Args:
            request_id: 请求标识。
            job_id: 任务标识。
            data: 已解析的准备参数。
            stage: 阶段名。

        Returns:
            传给 Runtime Port 进程调用输出的关键字参数。
        """
        token = str(data.get("progress_token") or "")
        if not token:
            # 缺少进度证明时的兼容处理：绝不请求任意准备子进程的原始输出。
            return {"output_action": "output", "output_summary": True,
                    "output_context": {"request_id": request_id, "job_id": job_id, "phase": "prepare"}}
        context = {"request_id": request_id, "job_id": job_id, "phase": "preparation.process",
                   "stage": stage, "progress_token": token}
        if stage == "pip_install":
            context["phase"] = "preparation.installer"
            return {"output_action": "output", "output_context": context,
                    "output_installer_stream": True}
        return {"output_action": "output", "output_context": context, "output_summary": True}

    async def handle_prepare(self, payload: dict[str, object]) -> dict[str, object]:
        """准备代码工作区和 Python 环境。

        依次交付代码快照、数据集与受保护输入文件，再按缓存键租用环境缓存：
        命中则复用，未命中且已有构建在进行时改租私有缓存避免互相踩踏。
        失败路径尽力回送 failed 状态，并按缓存完整性决定是否丢弃租约。

        Args:
            payload: 原始准备载荷。

        Returns:
            含成功标记、是否复用缓存与准备日志是否完整的字典。
        """
        try:
            data = parse_prepare_payload(payload)
        except Exception as exc:
            # 解析失败也必须回送 failed：否则宿主只能等 request 超时，
            # 把确定性拒绝误判成「状态不确定」，任务被永久禁止重放。
            await self._send_parse_failure(payload, "prepare", exc)
            return {"ok": False, "message": f"环境准备参数无效: {exc}"}
        request_id = str(data["request_id"])
        job_id = str(data["job_id"])
        cache_id = ""
        leased = False
        completed = False
        failure = None
        preparation_logs_incomplete = False
        try:
            self.runtime.assert_workload_open(job_id)
            await self._send_state(request_id, job_id, "preparing", "prepare")
            policy = self.runtime.cache_policy()
            self.runtime.ensure_directory("workload", job_id, "workspace")
            if data["code_repo_ref"]:
                await self._preparation_stage(data, "code")
            await self._prepare_code(job_id, data["code_repo_ref"], data=data)
            self.runtime.assert_workload_open(job_id)
            if data["dataset_version_refs"]:
                await self._preparation_stage(data, "datasets")
            await self._prepare_datasets(job_id, data["dataset_version_refs"])
            self.runtime.assert_workload_open(job_id)
            if data["input_file_refs"]:
                await self._preparation_stage(data, "inputs")
                await self.runtime.download_files(workload_id=job_id, directory="workspace/inputs",
                                                  files=data["input_file_refs"])
            self.runtime.assert_workload_open(job_id)
            cache_id = self._cache_id(data)
            if policy.get("discard_on_release") is True:
                cache_id = hashlib.sha256(f"{cache_id}:{job_id}".encode("utf-8")).hexdigest()
            other = self.runtime.lease_cache(job_id, cache_id)
            leased = True
            reused = self._cache_ready(cache_id, str(data["python_version"]))
            if not reused and (other or cache_id in _BUILDING_CACHES):
                self.runtime.release_cache(job_id, cache_id)
                leased = False
                cache_id = hashlib.sha256(f"{cache_id}:{job_id}".encode("utf-8")).hexdigest()
                other = self.runtime.lease_cache(job_id, cache_id)
                leased = True
                reused = self._cache_ready(cache_id, str(data["python_version"]))
                if other and not reused:
                    raise RuntimeError("environment build already in progress")
            if reused:
                await self._preparation_stage(data, "cache_hit")
            if not reused:
                await self._preparation_stage(data, "cache_miss")
                if cache_id in _BUILDING_CACHES:
                    raise RuntimeError("environment build already in progress")
                _BUILDING_CACHES.add(cache_id)
                try:
                    preparation_logs_incomplete = await self._build_environment(request_id, job_id, cache_id, data)
                finally:
                    _BUILDING_CACHES.discard(cache_id)
            self.runtime.assert_workload_open(job_id)
            preparation_logs_incomplete = self._record_preparation_log_receipt(
                job_id, request_id, cache_id, preparation_logs_incomplete,
            )
            self._write_workload_metadata(
                job_id, cache_id, str(data["cache_key"]),
                dataset_version_ids=tuple(str(ref["version_id"]) for ref in data["dataset_version_refs"]),
            )
            await self._send_state(request_id, job_id, "ready", "prepare", cache_reused=reused,
                                   preparation_logs_incomplete=preparation_logs_incomplete)
            completed = True
            return {"ok": True, "cache_reused": reused,
                    "preparation_logs_incomplete": preparation_logs_incomplete}
        except Exception as exc:
            failure = exc
            raise
        finally:
            if not completed and leased:
                try:
                    self.runtime.release_cache(job_id, cache_id, discard=not self._cache_ready(cache_id, str(data["python_version"])))
                except Exception:
                    # 失败关闭：清理无法安全移除租约时保留租约不动。
                    pass
            if failure is not None:
                try:
                    if cache_id:
                        preparation_logs_incomplete = self._read_preparation_log_receipt(job_id, request_id, cache_id)
                    await self._send_state(request_id, job_id, "failed", "prepare", error=str(failure),
                                           preparation_logs_incomplete=preparation_logs_incomplete)
                except Exception:
                    # 即使建议性的异步状态回传不可用，
                    # 原始动作失败仍然是权威结论。
                    pass

    async def handle_launch(self, payload: dict[str, object]) -> dict[str, object]:
        """启动训练进程。

        解析入口命令与参数、注入工作区与 GPU 环境变量、按需创建平台用户并把
        隔离规格交给 Runtime Port，最后同步回传 pid 供派发层确认进程身份。
        失败时释放平台用户引用并回送 failed 状态。

        Args:
            payload: 原始启动载荷。

        Returns:
            含成功标记与进程标识的字典。
        """
        try:
            data = parse_launch_payload(payload)
        except Exception as exc:
            await self._send_parse_failure(payload, "launch", exc)
            return {"ok": False, "message": f"训练启动参数无效: {exc}"}
        request_id = str(data["request_id"])
        job_id = str(data["job_id"])
        user_identity = str(data.get("user_identity") or "")
        platform_user: dict[str, object] | None = None
        try:
            self.runtime.assert_workload_open(job_id)
            await self._preparation_stage(data, "launch_isolation")
            metadata = self.runtime.read_json("workload", job_id, "runtime.json")
            metadata["working_dir"] = str(data["working_dir"])
            self.runtime.write_json("workload", job_id, "runtime.json", metadata)
            cache_id = str(metadata.get("cache_id") or "")
            working_dir = str(data["working_dir"])
            entrypoint = str(data["entrypoint"])
            try:
                dataset_version_ids = tuple(metadata.get("dataset_version_ids") or ())
                launch_argv = self._resolve_launch_argv(
                    job_id, cache_id, working_dir, entrypoint,
                    dataset_version_ids=dataset_version_ids,
                )
            except FileNotFoundError as exc:
                await self.runtime.cleanup_workload(job_id, ())
                raise FileNotFoundError("训练入口文件不存在或环境中未安装对应命令") from exc
            except ValueError as exc:
                await self.runtime.cleanup_workload(job_id, ())
                raise ValueError("训练启动参数无效") from exc
            workspace_root = self.runtime.resolve_path("workload", job_id, "workspace")
            launch_args = self._resolve_dataset_args(
                job_id, _expand_workspace_args(data["args"], workspace_root), dataset_version_ids,
            )
            environment = dict(data["env"])
            # 默认及时输出 Python stdout/stderr；显式用户值继续保留。
            environment.setdefault("PYTHONUNBUFFERED", "1")
            # 平台用户（temp:platform）：同一提交人的任务共享持久 home，
            # pip/HF 缓存跨任务复用。ensure 失败按任务失败处理——venv 场景下
            # 「隔离降级为共享」绝不能静默发生。
            if user_identity:
                self.runtime.write_json("retained", job_id, _USER_REFERENCE_FILE, {
                    "user_identity": user_identity,
                })
                platform_user = await self.runtime.ensure_temporary_user(
                    user_identity,
                    acquire_ref=job_id,
                    quota_bytes=int(data["isolation"].get("disk_limit_mb") or 0) * 1024 * 1024,
                )
                metadata["user_identity"] = user_identity
                self.runtime.write_json("workload", job_id, "runtime.json", metadata)
                environment["HOME"] = str(platform_user["home_path"])
                environment["XDG_CACHE_HOME"] = str(platform_user["home_path"]) + "/.cache"
                environment["PIP_CACHE_DIR"] = str(platform_user["home_path"]) + "/.cache/pip"
                environment["HF_HOME"] = str(platform_user["home_path"]) + "/.cache/huggingface"
                # 双层隔离的桥：本任务以独立任务用户（temp:job）降权运行，而
                # 持久 home 归平台用户（temp:platform）所有。把平台用户的私有组
                # 传给节点隔离层，由 Runtime Port 在创建任务用户时把任务用户
                # 加入该组——插件侧只传名字，节点侧校验组归属（防伪造提权）。
                # isolation 在下方 dict(data["isolation"]) 初始化后再写入。
                platform_group = str(platform_user["group_name"])
            else:
                # 降权工作负载的 HOME 固定在当前任务工作区。
                environment["HOME"] = workspace_root
            # 与 docker runner 保持同一契约：训练脚本用 SM_WORKSPACE_ROOT 定位
            # 可写工作区（数据集、产出、checkpoint）。venv 侧此前只注入
            # HOME/TMPDIR，缺少该变量会让按契约编写的入口退回容器内并不存在的
            # 绝对路径而失败。
            environment["SM_WORKSPACE_ROOT"] = workspace_root
            config_root = self.runtime.resolve_path("workload", job_id, working_dir)
            environment["CUDA_VISIBLE_DEVICES"] = ",".join(str(index) for index in data["gpu_indices"])
            environment["SM_WORKLOAD_ID"] = job_id
            isolation = dict(data["isolation"])
            artifact_env = {
                # 签名的受管缓存启动要求私有 systemd 挂载命名空间（PrivateTmp=yes），
                # 原生或共享回退一律拒绝。AF_UNIX 路径要保持简短，
                # 以适配 multiprocessing.resource_sharer。
                "TMPDIR": "/tmp", "TMP": "/tmp", "TEMP": "/tmp",
                "SM_WORKSPACE_ROOT": workspace_root,
                "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
                "CUDA_VISIBLE_DEVICES": environment["CUDA_VISIBLE_DEVICES"],
                "YOLO_CONFIG_DIR": config_root,
                "XDG_CONFIG_HOME": config_root + "/.config",
                "MPLCONFIGDIR": config_root + "/.matplotlib",
                "PYTHONUNBUFFERED": environment["PYTHONUNBUFFERED"],
            }
            if data["gpu_indices"]:
                artifact_env["SM_ASSIGNED_GPU_INDICES"] = environment["CUDA_VISIBLE_DEVICES"]
            else:
                environment.pop("SM_ASSIGNED_GPU_INDICES", None)
            writable = ()
            if self.runtime.exists("workload", job_id, "workspace/inputs"):
                artifact_env["SM_INPUT_DIR"] = workspace_root + "/inputs"
            if data["collect_artifacts"]:
                artifact_env["SM_OUTPUT_DIR"] = self.runtime.resolve_path("workload", job_id, working_dir) + "/outputs"
                writable = ("outputs",)
            if artifact_env:
                isolation["env_allowlist"] = [
                    *isolation.get("env_allowlist", ()),
                    *artifact_env.keys(),
                ]
                environment.update(artifact_env)
            if platform_user is not None:
                # 平台用户的环境变量也要进白名单，否则 _restricted_env 会把
                # HOME/XDG_CACHE_HOME 等全部过滤掉，持久目录等于没生效。
                isolation["env_allowlist"] = [
                    *isolation.get("env_allowlist", ()),
                    "HOME", "XDG_CACHE_HOME", "PIP_CACHE_DIR", "HF_HOME",
                ]
                isolation["platform_group"] = platform_group
            # output 必须归属「执行句柄」而非本次 launch 的 operation id：
            # Panel 侧 monitor 按 exec_handle 读取 stdout/stderr 缓冲区，若这里
            # 用带 -launch 后缀的 operation id，日志会写进另一个键，monitor
            # 永远读不到，任务完成后日志为空。
            output_request_id = (
                request_id[: -len("-launch")]
                if request_id.endswith("-launch")
                else request_id
            )
            result = await self.runtime.start_process(
                workload_id=job_id,
                argv=(*launch_argv, *launch_args),
                cwd=working_dir,
                env=environment,
                timeout_seconds=int(data["timeout_seconds"]),
                output_action="output_frame" if data["reliable_output"] else "output",
                state_action="state_changed",
                **({"reliable_output": True} if data["reliable_output"] else {}),
                event_context={
                    "request_id": output_request_id,
                    "job_id": job_id,
                    "phase": "launch",
                },
                isolation=isolation,
                **({"writable_directories": writable} if writable else {}),
            )
            await self._send_state(request_id, job_id, "running", "launch", pid=result["pid"])
            # V3 dispatch 从动作结果读取 process identity；只发异步事件会让
            # Panel 收到空结果并误判为 uncertain，永久禁止重放。
            return {"ok": True, "pid": int(result["pid"])}
        except Exception as exc:
            # launch 失败必须释放刚挂的引用，否则引用计数悬空会让 GC 永远
            # 等不到 idle；重复 release 幂等，成功路径的释放不会受影响。
            failure = exc
            if "创建系统账户失败: 需要以 root/Administrator 运行" in str(exc):
                failure = RuntimeError("节点无权创建 Venv 隔离账户，请改选支持创建隔离账户的节点，或联系管理员检查节点服务权限")
            if platform_user is not None:
                try:
                    await self._release_platform_user(user_identity, job_id)
                except Exception as cleanup_error:
                    failure = cleanup_error
            await self._send_state(request_id, job_id, "failed", "launch", error=str(failure))
            raise failure

    async def _release_platform_user(self, user_identity: str, job_id: str) -> None:
        """幂等释放平台用户引用，成功后移除恢复记录。

        Args:
            user_identity: 平台用户身份标识。
            job_id: 任务标识，作为引用计数的引用名。
        """
        await self.runtime.release_temporary_user(user_identity, ref=job_id)
        self.runtime.remove("retained", job_id, _USER_REFERENCE_FILE)

    async def handle_signal(self, payload: dict[str, object]) -> dict[str, object]:
        """向插件拥有的训练进程发送信号。

        Args:
            payload: 原始信号载荷。

        Returns:
            含成功标记、进程标识与信号名的字典。

        Raises:
            ValueError: 字段未声明、信号不受支持或进程标识非法时抛出。
        """
        data = _object(payload, "signal")
        _reject_unknown(data, _SIGNAL_FIELDS, "signal")
        request_id = _token(data, "request_id")
        job_id = _token(data, "job_id")
        signal_name = _required_text(data, "signal").upper()
        if signal_name not in _ALLOWED_SIGNALS:
            raise ValueError("signal is invalid")
        pid = _parse_pid(data.get("pid") or data.get("process_id"))
        try:
            await self.runtime.signal_process(job_id, pid, signal_name)
        except Exception as exc:
            await self._send_state(request_id, job_id, "failed", "signal", pid=pid, error=str(exc))
            raise
        await self._send_state(request_id, job_id, "signalled", "signal", pid=pid, signal=signal_name)
        return {"ok": True, "status": "signalled", "pid": pid, "signal": signal_name}

    async def handle_probe(self, payload: dict[str, object]) -> dict[str, object]:
        """探测插件拥有的训练进程。

        Args:
            payload: 原始探测载荷。

        Returns:
            含状态、退出码、结束时刻以及可选资源与可靠输出字段的字典。

        Raises:
            ValueError: 字段未声明或进程标识非法时抛出。
        """
        data = _object(payload, "probe")
        _reject_unknown(data, _PROBE_FIELDS, "probe")
        request_id = _token(data, "request_id")
        job_id = _token(data, "job_id")
        pid = _parse_pid(data.get("pid") or data.get("process_id"))
        try:
            result = await self.runtime.probe_process(job_id, pid)
            await self._send_state(
                request_id,
                job_id,
                str(result["status"]),
                "probe",
                pid=pid,
                exit_code=result.get("exit_code"),
                finished_at=result.get("finished_at"),
                # 资源用量为可选增强信息，宿主端口不可用时为空值。
                **{k: result[k] for k in ("cpu_usage_pct", "memory_used_bytes", "memory_limit_bytes", "disk_read_bytes", "disk_write_bytes", "network_rx_bytes", "network_tx_bytes", "resource_scope") if k in result},
                **{k: result[k] for k in ("reliable_output", "output_final_seq", "output_ack_seq", "logs_incomplete", "output_capture_incomplete", "workload_quiescent", "quiescence_receipt") if k in result},
            )
            # Monitor 以动作结果判定进程终态；异步 state_changed 在 gRPC
            # 节点链路上不保证送达，必须同步回传探测结果。
            return {
                "ok": True,
                "pid": pid,
                "status": str(result["status"]),
                "exit_code": result.get("exit_code"),
                "finished_at": result.get("finished_at"),
                **{k: result[k] for k in ("cpu_usage_pct", "memory_used_bytes", "memory_limit_bytes", "disk_read_bytes", "disk_write_bytes", "network_rx_bytes", "network_tx_bytes", "resource_scope") if k in result},
                **{k: result[k] for k in ("reliable_output", "output_final_seq", "output_ack_seq", "logs_incomplete", "output_capture_incomplete", "workload_quiescent", "quiescence_receipt") if k in result},
            }
        except Exception as exc:
            await self._send_state(request_id, job_id, "failed", "probe", pid=pid, error=str(exc))
            raise

    async def handle_output_ack(self, payload: dict[str, object]) -> dict[str, object]:
        """节点宿主可靠输出快车道未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该快车道不可用。
        """
        raise RuntimeError("node host reliable output fast lane unavailable")

    async def handle_cancel_prepare(self, payload: dict[str, object]) -> dict[str, object]:
        """节点宿主取消快车道未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该快车道不可用。
        """
        # 新节点在宿主监督端口内拦截该签名动作，位于串行插件 worker 之外。
        # 旧运行时不得伪造证明。
        raise RuntimeError("node host cancellation fast lane unavailable")

    async def handle_cleanup(self, payload: dict[str, object]) -> dict[str, object] | None:
        """清理插件工作负载。

        Args:
            payload: 原始清理载荷。

        Returns:
            带派发尝试绑定时返回含清理标记与尝试字段的字典；否则返回 None。

        Raises:
            ValueError: 字段未声明或保留标记类型非法时抛出。
        """
        data = _object(payload, "cleanup")
        _reject_unknown(data, _CLEANUP_FIELDS, "cleanup")
        request_id = _token(data, "request_id")
        job_id = _token(data, "job_id")
        attempt = _attempt_binding(data)
        retain_artifacts = data.get("retain_artifacts", False)
        if not isinstance(retain_artifacts, bool):
            raise ValueError("retain_artifacts must be bool")
        try:
            user_identity = self._stored_user_identity(job_id)
            if user_identity:
                self.runtime.write_json("retained", job_id, _USER_REFERENCE_FILE, {
                    "user_identity": user_identity,
                })
            retain_paths = ()
            if retain_artifacts:
                metadata = self.runtime.read_json("workload", job_id, "runtime.json") if self.runtime.exists("workload", job_id, "runtime.json") else {}
                working_dir = _relative_path(metadata.get("working_dir") or "workspace", "working_dir")
                retain_paths = ("checkpoints", "artifacts", *(f"{working_dir}/{name}" for name in ("checkpoints", "artifacts", "outputs")))
            await self.runtime.cleanup_workload(job_id, retain_paths)
            if user_identity:
                await self._release_platform_user(user_identity, job_id)
            if attempt:
                # 只有宿主监督者能出具精确的持久清理证明，
                # 因此绝不提前发送独立的完成事件。
                return {"ok": True, "cleaned": True, "job_id": job_id, **attempt}
            await self._send_state(
                request_id,
                job_id,
                "cleaned",
                "cleanup",
                retain_artifacts=retain_artifacts,
            )
        except Exception as exc:
            await self._send_state(request_id, job_id, "failed", "cleanup", error=str(exc))
            raise

    def _stored_user_identity(self, job_id: str) -> str:
        """优先从清理恢复记录读取本任务的平台用户身份。

        Args:
            job_id: 任务标识。

        Returns:
            平台用户身份标识；未记录时为空串。

        Raises:
            ValueError: 已记录的身份格式不合法时抛出。
        """
        for scope, filename in (("retained", _USER_REFERENCE_FILE), ("workload", "runtime.json")):
            if not self.runtime.exists(scope, job_id, filename):
                continue
            metadata = self.runtime.read_json(scope, job_id, filename)
            identity = str(metadata.get("user_identity") or "")
            if identity and (not _TOKEN_RE.fullmatch(identity) or ".." in identity):
                raise ValueError("stored user_identity is invalid")
            if identity:
                return identity
        return ""

    async def handle_collect(self, payload: dict[str, object]) -> dict[str, object]:
        """上传任务产物，仅允许直传 TensorBoard 事件文件。

        Args:
            payload: 原始收集载荷。

        Returns:
            含上传回执列表的字典。

        Raises:
            ValueError: 字段未声明、目录不是 tb-logs 或文件不是事件文件时抛出。
            RuntimeError: 上传失败时抛出，且失败原因不泄漏细节。
        """
        data = _object(payload, "collect")
        _reject_unknown(data, frozenset({"request_id", "job_id", "directory", "files"}), "collect")
        request_id, job_id = _token(data, "request_id"), _token(data, "job_id")
        try:
            directory = _relative_path(data.get("directory"), "directory")
            files = data["files"]
            if directory != "workspace/tb-logs" or not isinstance(files, list) or len(files)>1:
                raise ValueError("direct upload is restricted to tracking event files")
            for item in files:
                path = str(item.get("path") or "")
                if "*" in path or not path.split("/")[-1].startswith("events.out.tfevents."):
                    raise ValueError("direct upload is restricted to tracking event files")
            receipts = await self.runtime.upload_files(workload_id=job_id, directory=directory, files=files)
        except Exception as exc:
            await self._send_state(request_id, job_id, "failed", "collect", error="工作负载产物上传失败")
            raise RuntimeError("工作负载产物上传失败") from exc
        await self._send_state(request_id, job_id, "completed", "collect", receipts=receipts)
        return {"receipts": receipts}

    async def handle_stage_input_begin(self, payload: dict[str, object]) -> dict[str, object]:
        """宿主受保护输入暂存端口未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该端口不可用。
        """
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_stage_input_chunk(self, payload: dict[str, object]) -> dict[str, object]:
        """宿主受保护输入暂存端口未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该端口不可用。
        """
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_stage_input_finish(self, payload: dict[str, object]) -> dict[str, object]:
        """宿主受保护输入暂存端口未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该端口不可用。
        """
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_collect_manifest(self, payload: dict[str, object]) -> dict[str, object]:
        """宿主受保护产物清单端口未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该端口不可用。
        """
        raise RuntimeError("host guarded artifact manifest port unavailable")

    async def handle_collect_chunk(self, payload: dict[str, object]) -> dict[str, object]:
        """宿主受保护产物分块端口未实现，本插件不提供该动作。

        Args:
            payload: 原始载荷，不使用。

        Raises:
            RuntimeError: 恒定抛出，表明该端口不可用。
        """
        raise RuntimeError("host guarded artifact chunk port unavailable")

    async def _prepare_code(self, job_id: str, raw_code_ref: object, *, data: Mapping[str, object]) -> None:
        """把可选代码快照交付到插件工作区。

        Args:
            job_id: 任务标识。
            raw_code_ref: 代码快照引用；为空时直接返回。
            data: 已解析的准备参数，用于回送阶段进度。
        """
        code_ref = dict(raw_code_ref) if isinstance(raw_code_ref, Mapping) else {}
        if not code_ref:
            return
        try:
            downloaded = await self.runtime.download(
                scope="workload",
                resource_id=job_id,
                relative_path="code.archive",
                url=str(code_ref["presigned_url"]),
                sha256=str(code_ref["content_hash"]),
            )
        except Exception:
            try:
                await self._preparation_stage(data, "code_download_failed")
            except Exception:
                pass
            raise
        size = downloaded.get("size_bytes") if isinstance(downloaded, Mapping) else None
        await self._preparation_stage(data, "code_verified", size_bytes=size)
        try:
            extract = self.runtime.extract_zip if code_ref["archive_format"] == "zip" else self.runtime.extract_tar
            extract(
                source_scope="workload",
                source_id=job_id,
                source_relative="code.archive",
                target_scope="workload",
                target_id=job_id,
                target_relative="workspace",
            )
        except Exception:
            try:
                await self._preparation_stage(data, "code_extract_failed")
            except Exception:
                pass
            raise
        await self._preparation_stage(data, "code_extracted")
        self.runtime.remove("workload", job_id, "code.archive")

    async def _prepare_datasets(self, job_id: str, refs) -> None:
        """把短期预签名文件物化到插件拥有的任务工作区。

        Args:
            job_id: 任务标识。
            refs: 数据集版本引用元组。
        """
        for ref in refs or ():
            version_id = str(ref["version_id"])
            root = f"workspace/datasets/{version_id}"
            if ref.get("archive_format") == "tar":
                await self._prepare_dataset_archive(job_id, ref, root)
                continue
            self.runtime.ensure_directory("workload", job_id, root)
            for item in ref["files"]:
                await self.runtime.download(
                    scope="workload",
                    resource_id=job_id,
                    relative_path=f"{root}/{item['path']}",
                    url=str(item["presigned_url"]),
                    sha256=str(item["sha256"]),
                )

    async def _prepare_dataset_archive(self, job_id: str, ref, root: str) -> None:
        """在私有暂存区校验可信的原始 tar 分卷，校验通过后才暴露为数据集。

        Args:
            job_id: 任务标识。
            ref: 分卷形态的数据集引用。
            root: 数据集最终发布目录的相对路径。

        Raises:
            ValueError: 路径逃逸工作负载目录、目标已存在、分卷摘要或大小不符时抛出。
        """
        version_id = str(ref["version_id"])
        base = f"dataset-archives/{version_id}"
        staging = f"{base}/staging"
        receipt = f"{base}/receipt.json"
        identity = {"content_hash": ref["content_hash"], "volumes": [
            {"volume_index": volume["volume_index"], "size_bytes": volume["size_bytes"],
             "sha256": volume["sha256"]} for volume in ref["volumes"]
        ]}
        self.runtime.assert_workload_open(job_id)
        job_root = self.runtime.resolve_path("workload", job_id, "").rstrip("/")
        for relative in (root, base):
            if self.runtime.resolve_path("workload", job_id, relative) != f"{job_root}/{relative}":
                raise ValueError("dataset archive path escaped its workload directory")
        if self.runtime.exists("workload", job_id, root):
            if (self.runtime.exists("workload", job_id, receipt)
                    and not self.runtime.exists("workload", job_id, staging)
                    and self.runtime.read_json("workload", job_id, receipt) == identity):
                return
            raise ValueError("dataset archive destination already exists")
        self.runtime.remove("workload", job_id, base)
        published = False
        try:
            self.runtime.ensure_directory("workload", job_id, staging)
            for volume in ref["volumes"]:
                self.runtime.assert_workload_open(job_id)
                archive = f"{base}/{volume['object_key_hint']}"
                result = await self.runtime.download(
                    scope="workload", resource_id=job_id, relative_path=archive,
                    url=str(volume["presigned_url"]), sha256=str(volume["sha256"]),
                    max_bytes=volume["size_bytes"],
                )
                if (not isinstance(result, Mapping) or result.get("sha256") != volume["sha256"]
                        or result.get("size_bytes") != volume["size_bytes"]):
                    raise ValueError("dataset archive volume size or SHA256 does not match")
                self.runtime.assert_workload_open(job_id)
                self.runtime.extract_tar(
                    source_scope="workload", source_id=job_id, source_relative=archive,
                    target_scope="workload", target_id=job_id, target_relative=staging,
                    allow_links=False,
                )
                self.runtime.remove("workload", job_id, archive)
            self.runtime.assert_workload_open(job_id)
            if self.runtime.exists("workload", job_id, root):
                raise ValueError("dataset archive destination already exists")
            # 先写回执再原子移动；暂存数据永远不算已完成的数据集。
            self.runtime.write_json("workload", job_id, receipt, identity)
            self.runtime.move("workload", job_id, staging, "workload", job_id, root)
            published = True
        finally:
            if not published and not self.runtime.exists("workload", job_id, root):
                self.runtime.remove("workload", job_id, base)

    def _resolve_dataset_args(self, job_id: str, args, dataset_version_ids) -> tuple[str, ...]:
        """把 argv 中已绑定的数据集引用替换为工作区内的绝对路径。

        Args:
            job_id: 任务标识。
            args: 待解析的 argv 可迭代对象。
            dataset_version_ids: 本任务已准备的数据集版本标识。

        Returns:
            解析后的 argv 元组。

        Raises:
            ValueError: 数据集目录不可用或路径逃逸其已准备目录时抛出。
        """
        def resolve_path(version_id: str, suffix: str) -> str:
            """解析数据集相对路径并拒绝逃逸其已准备目录。"""
            root = f"workspace/datasets/{version_id}"
            relative = root + suffix
            if not self.runtime.exists("workload", job_id, root):
                raise ValueError("prepared dataset directory is unavailable")
            # 当前 Runtime Port 会解析符号链接并把插件限制在根目录内，
            # 因此还要要求逐词法匹配的任务内数据集路径，
            # 以拒绝指向其它工作负载或兄弟数据集的链接。
            job_root = self.runtime.resolve_path("workload", job_id, "").replace("\\", "/").rstrip("/")
            dataset_root = self.runtime.resolve_path("workload", job_id, root).replace("\\", "/")
            expected_root = job_root + "/" + root
            resolved = self.runtime.resolve_path("workload", job_id, relative)
            if dataset_root != expected_root or resolved.replace("\\", "/") != expected_root + suffix:
                raise ValueError("dataset path escaped its prepared directory")
            return resolved

        return tuple(_resolve_dataset_argument(token, dataset_version_ids, resolve_path) for token in args)

    def _resolve_launch_argv(
        self,
        job_id: str,
        cache_id: str,
        working_dir: str,
        entrypoint: str,
        *,
        dataset_version_ids=(),
    ) -> tuple[str, ...]:
        """把入口命令解析为可执行 argv 前缀。

        与 docker runner 保持同一契约：``entrypoint`` 既可以是完整启动命令
        （``python train.py --epochs 1``），也可以是工作区脚本，或 venv 内的
        console script 名。命令首项之后的部分作为前置参数保留，调用方的
        ``args`` 追加在其后。
        """
        try:
            command = tuple(shlex.split(str(entrypoint or "")))
        except ValueError as exc:
            raise ValueError(f"entrypoint 无法解析: {exc}") from exc
        if not command:
            raise ValueError("entrypoint 不能为空")
        executable, *command_args = command
        if "{dataset" in executable or "{@d" in executable:
            raise ValueError("dataset reference cannot be an executable")
        prefix = self._resolve_executable_argv(job_id, cache_id, working_dir, executable)
        args = self._absolutize_script_args(job_id, working_dir, command_args)
        root = self.runtime.resolve_path("workload", job_id, "workspace")
        return (*prefix, *self._resolve_dataset_args(
            job_id, _expand_workspace_args(args, root), dataset_version_ids,
        ))

    def _absolutize_script_args(
        self,
        job_id: str,
        working_dir: str,
        command_args: list[str],
    ) -> list[str]:
        """把紧跟解释器的相对脚本路径换成 Runtime Port 解析出的绝对路径。

        进程的工作目录由 Runtime Port 决定，不能假设它等于工作区根；先把
        脚本钉成绝对路径，``python train.py`` 与 ``python sub/train.py`` 都
        不依赖 cwd 具体取值。
        """
        if not command_args:
            return command_args
        candidate = command_args[0]
        if not candidate or candidate.startswith("-") or candidate.startswith("/"):
            return command_args
        relative = (
            candidate
            if candidate.startswith(f"{working_dir}/")
            else f"{working_dir}/{candidate}"
        )
        if not self.runtime.exists("workload", job_id, relative):
            return command_args
        return [self.runtime.resolve_path("workload", job_id, relative), *command_args[1:]]

    def _resolve_executable_argv(
        self,
        job_id: str,
        cache_id: str,
        working_dir: str,
        executable: str,
    ) -> tuple[str, ...]:
        """解析入口命令首项，返回其自身的 argv。"""
        if "/" in executable or "\\" in executable:
            # 显式路径：只允许工作区内的相对路径，交由工作区存在性校验。
            entrypoint_relative = (
                executable
                if executable.startswith(f"{working_dir}/")
                else f"{working_dir}/{executable}"
            )
            if not self.runtime.exists("workload", job_id, entrypoint_relative):
                raise FileNotFoundError(entrypoint_relative)
            return (
                self._environment_python(cache_id),
                self.runtime.resolve_path("workload", job_id, entrypoint_relative),
            )
        if not _TOKEN_RE.fullmatch(executable):
            raise FileNotFoundError(f"{working_dir}/{executable}")
        # 裸名优先按工作区脚本解析，与用户「python train.py」式写法一致。
        script_relative = f"{working_dir}/{executable}"
        if self.runtime.exists("workload", job_id, script_relative):
            return (
                self._environment_python(cache_id),
                self.runtime.resolve_path("workload", job_id, script_relative),
            )
        if executable in {"python", "python3"} or executable.startswith("python3."):
            return (self._environment_python(cache_id),)
        for candidate in (f"bin/{executable}", f"Scripts/{executable}.exe"):
            if self.runtime.exists("cache", cache_id, candidate):
                return (
                    self._environment_python(cache_id),
                    self.runtime.resolve_path("cache", cache_id, candidate),
                )
        raise FileNotFoundError(f"{working_dir}/{executable}")

    def _cache_id(self, data: Mapping[str, object]) -> str:
        """生成插件环境缓存 ID。"""
        source_hash = str(
            data.get("wheelhouse_sha256")
            or data.get("venv_archive_sha256")
            or data.get("requirements_sha256")
            or hashlib.sha256(b"empty-environment").hexdigest()
        )
        identity = f"v3:{data['python_version']}:{source_hash}:{data.get('requirements_sha256') or ''}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _cache_ready(self, cache_id: str, python_version: str) -> bool:
        """校验插件环境缓存是否完整。"""
        try:
            return (
                self.runtime.exists("cache", cache_id, "runtime.json")
                and (
                    self.runtime.exists("cache", cache_id, "bin/python")
                    or self.runtime.exists("cache", cache_id, "Scripts/python.exe")
                )
                and self.runtime.read_json("cache", cache_id, "runtime.json").get(
                    "verified_python_version"
                ) == python_version
            )
        except (OSError, PermissionError, RuntimeError, ValueError):
            return False

    def _read_preparation_log_receipt(self, job_id: str, request_id: str, cache_id: str) -> bool:
        """读取准备日志回执，判断本次准备是否已确证日志不完整。

        Args:
            job_id: 任务标识。
            request_id: 请求标识。
            cache_id: 环境缓存标识。

        Returns:
            回执与三者匹配且标记为不完整时返回 True，否则返回 False。
        """
        if not self.runtime.exists("workload", job_id, _PREPARATION_LOG_RECEIPT):
            return False
        value = self.runtime.read_json("workload", job_id, _PREPARATION_LOG_RECEIPT)
        return (isinstance(value, Mapping) and value.get("job_id") == job_id
                and value.get("request_id") == request_id and value.get("cache_id") == cache_id
                and value.get("preparation_logs_incomplete") is True)

    def _record_preparation_log_receipt(self, job_id: str, request_id: str, cache_id: str,
                                        incomplete: bool) -> bool:
        """写入准备日志回执，并保留此前已确证的日志缺失结论。

        Args:
            job_id: 任务标识。
            request_id: 请求标识。
            cache_id: 环境缓存标识。
            incomplete: 本轮是否观察到日志被截断。

        Returns:
            合并后的不完整结论。
        """
        # 同一 prepare 的重放不得清除此前已确证的日志缺失。
        incomplete = incomplete is True or self._read_preparation_log_receipt(job_id, request_id, cache_id)
        self.runtime.write_json("workload", job_id, _PREPARATION_LOG_RECEIPT, {
            "job_id": job_id, "request_id": request_id, "cache_id": cache_id,
            "preparation_logs_incomplete": incomplete,
        })
        return incomplete

    async def _build_environment(
        self,
        request_id: str,
        job_id: str,
        cache_id: str,
        data: Mapping[str, object],
    ) -> bool:
        """构建或解包插件环境缓存。"""
        data = {**data, "job_id": job_id, "request_id": request_id}
        # 临时缓存目录名必须落在 Runtime Port 的资源 ID 长度上限内（128）。
        # 直接拼接完整 request_id 会超限（dispatch-<64hex>-prepare 已占 80 字符），
        # 因此只取 request_id 的摘要前缀作为区分，既保持唯一又受控。
        request_suffix = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:16]
        temporary_id = f"{cache_id[:48]}-{request_suffix}"
        # 同一 request_id 会重放（v3 下 prepare 的 operation id 是稳定的
        # ``dispatch-<hex>-prepare``）。若每次先删后建，重放会抹掉正在使用的
        # 目录：面板超时重试时节点侧 pip 可能仍在写。改为「已存在即复用」。
        if self.runtime.lease_cache(job_id, temporary_id, counted=False, discard=True):
            self.runtime.release_cache(job_id, temporary_id)
            raise RuntimeError("temporary environment is leased by another job")
        try:
            return await self._populate_environment(
                request_id, job_id, cache_id, temporary_id, data
            )
        finally:
            self.runtime.release_cache(job_id, temporary_id, discard=True)

    async def _populate_environment(
        self,
        request_id: str,
        job_id: str,
        cache_id: str,
        temporary_id: str,
        data: Mapping[str, object],
    ) -> bool:
        """归档解压后移动；新建的 venv 必须直接使用最终路径，最后发布就绪标记。"""
        data = {**data, "job_id": job_id, "request_id": request_id}
        archive_url = str(data.get("venv_archive_url") or "")
        if archive_url:
            await self._preparation_stage(data, "archive_download")
            await self.runtime.download(
                scope="workload",
                resource_id=job_id,
                relative_path="environment.archive",
                url=archive_url,
                sha256=str(data["venv_archive_sha256"]),
            )
            await self._preparation_stage(data, "archive_extract")
            self.runtime.extract_tar(
                source_scope="workload",
                source_id=job_id,
                source_relative="environment.archive",
                target_scope="cache",
                target_id=temporary_id,
                target_relative="",
                allow_links=True,
            )
            candidates = self.runtime.find_directories_containing(
                "cache",
                temporary_id,
                "",
                ("bin/python", "Scripts/python.exe"),
            )
            if not candidates:
                raise ValueError("environment archive missing python executable")
            source_relative = candidates[0]
        else:
            source_relative = ""
        self.runtime.assert_workload_open(job_id)
        # 在 cache 作用域内做原子替换，可以保留目标目录的租约。
        self.runtime.move("cache", temporary_id, source_relative, "cache", cache_id, "")
        # 归档只是输入；就绪标记只能由插件在校验通过后独占发布。
        if self.runtime.exists("cache", cache_id, "runtime.json"):
            self.runtime.remove("cache", cache_id, "runtime.json")
        python_version = str(data["python_version"])
        if not archive_url:
            interpreter_name = "python" + ".".join(python_version.split(".")[:2])
            interpreter = self.runtime.host_executable(interpreter_name)
            cache_path = self.runtime.resolve_path("cache", cache_id)
            await self._preparation_stage(data, "venv_create")
            create_result = await self.runtime.run_process(
                workload_id=job_id,
                argv=(interpreter, "-m", "venv", "--copies", cache_path),
                cwd="workspace",
                env={},
                timeout_seconds=600,
                **self._process_output_kwargs(request_id, job_id, data, "venv_create"),
            )
            if create_result.get("output_truncated") is True:
                self._record_preparation_log_receipt(job_id, request_id, cache_id, True)
            if create_result["exit_code"] != 0:
                raise self._process_failure("environment create", create_result)
        # 不能仅把请求版本写入标记：验证实际环境（包括归档）后才安装或发布。
        version_parts = tuple(int(part) for part in python_version.split("."))
        await self._preparation_stage(data, "venv_verify")
        verification = await self.runtime.run_process(
            workload_id=job_id,
            argv=(
                self._environment_python(cache_id), "-I", "-c",
                "import sys; expected = " + repr(version_parts) +
                "; actual = tuple(sys.version_info[:len(expected)]); "
                "sys.exit(0 if actual == expected else "
                "f'Python version mismatch: requested {expected}, actual {tuple(sys.version_info[:3])}')",
            ),
            cwd="workspace",
            env={},
            timeout_seconds=30,
            **self._process_output_kwargs(request_id, job_id, data, "venv_verify"),
        )
        if verification.get("output_truncated") is True:
            self._record_preparation_log_receipt(job_id, request_id, cache_id, True)
        if verification["exit_code"] != 0:
            raise self._process_failure("environment Python version verification", verification)
        if not archive_url:
            await self._install_requirements(request_id, job_id, cache_id, data)
        preparation_logs_incomplete = self._read_preparation_log_receipt(job_id, request_id, cache_id)
        self.runtime.assert_workload_open(job_id)
        self.runtime.publish_cache_ready(job_id, cache_id, {
            "python_version": python_version,
            "verified_python_version": python_version,
            "cache_key": str(data["cache_key"]),
            "created_at": time.time(),
        })
        return preparation_logs_incomplete

    async def _install_requirements(
        self,
        request_id: str,
        job_id: str,
        temporary_id: str,
        data: Mapping[str, object],
    ) -> bool:
        """仅从签名 wheelhouse 安装 requirements。"""
        data = {**data, "job_id": job_id, "request_id": request_id}
        requirements_url = str(data.get("requirements_url") or "")
        if not requirements_url:
            return False
        await self._preparation_stage(data, "requirements")
        await self.runtime.download(
            scope="workload",
            resource_id=job_id,
            relative_path="requirements.txt",
            url=requirements_url,
            sha256=str(data["requirements_sha256"]),
        )
        await self._preparation_stage(data, "wheelhouse_download")
        if data.get("wheel_files"):
            directory = "wheelhouse/" + data["wheelhouse_sha256"]
            self.runtime.ensure_directory("workload", job_id, directory)
            for item in data["wheel_files"]:
                self.runtime.assert_workload_open(job_id)
                await self.runtime.download(
                    scope="workload", resource_id=job_id,
                    relative_path=directory + "/" + item["filename"],
                    url=item["presigned_url"], sha256=item["sha256"],
                )
        else:
            await self.runtime.download(
                scope="workload",
                resource_id=job_id,
                relative_path="wheelhouse.tar",
                url=str(data["wheelhouse_url"]),
                sha256=str(data["wheelhouse_sha256"]),
            )
            await self._preparation_stage(data, "wheelhouse_extract")
            self.runtime.extract_tar(
                source_scope="workload",
                source_id=job_id,
                source_relative="wheelhouse.tar",
                target_scope="workload",
                target_id=job_id,
                target_relative="wheelhouse",
            )
        wheel_directories = self.runtime.find_file_parent_directories(
            "workload", job_id, "wheelhouse", ".whl",
        )
        if not wheel_directories:
            raise ValueError("wheelhouse archive contains no wheel files")
        pip_path = self._environment_executable(temporary_id, "pip")
        requirements_path = self.runtime.resolve_path("workload", job_id, "requirements.txt")
        uv = str(self.runtime.cache_policy().get("uv_executable") or "")
        uv_cache_id = ""
        if uv:
            uv_cache_id = "uv-" + str(data["wheelhouse_sha256"])
            self.runtime.lease_cache(job_id, uv_cache_id, counted=False, discard=False, launchable=False)
            argv = [uv, "--offline", "--no-config", "--no-python-downloads", "--cache-dir",
                    self.runtime.resolve_path("cache", uv_cache_id), "pip", "install", "--link-mode",
                    "hardlink", "--python", self._environment_python(temporary_id),
                    "--only-binary", ":all:", "--no-index"]
        else:
            argv = [pip_path, "--isolated", "--disable-pip-version-check", "--no-cache-dir", "install", "--only-binary", ":all:", "--no-index"]
        for directory in wheel_directories:
            argv.extend(("--find-links", directory))
        argv.extend(("-r", requirements_path))
        await self._preparation_stage(data, "pip_install")
        try:
            result = await self.runtime.run_process(
                workload_id=job_id,
                argv=tuple(argv),
                cwd="workspace",
                env={},
                timeout_seconds=1800,
                **self._process_output_kwargs(request_id, job_id, data, "pip_install"),
            )
        finally:
            if uv_cache_id:
                self.runtime.release_cache(job_id, uv_cache_id)
        preparation_logs_incomplete = self._record_preparation_log_receipt(
            job_id, request_id, temporary_id, result.get("output_truncated") is True,
        )
        if result["exit_code"] != 0:
            # 依赖或完整性失败后绝不做任何回退。
            raise self._process_failure("package install", result)
        await self._preparation_stage(data, "pip_complete")
        return preparation_logs_incomplete

    def _process_failure(self, label: str, result: Mapping[str, object]) -> RuntimeError:
        """构造进程执行失败异常，携带 stderr 尾部使失败原因可定位。

        stderr 全文经 output 动作旁路回传；这里取尾部摘要直接拼入错误串，
        让 Panel 侧失败原因能定位到具体报错行（如 pip 缺包行）而非只有退出码。
        """
        message = f"{label} failed: {result['exit_code']}"
        if result.get("output_truncated") is True:
            message += "; preparation logs incomplete"
        tail = str(result.get("stderr_tail") or "").strip()
        if tail:
            message = f"{message}; stderr_tail: {tail[-2048:]}"
        return RuntimeError(message)

    def _environment_executable(self, cache_id: str, name: str) -> str:
        """解析插件环境中的可执行文件。"""
        posix_relative = f"bin/{name}"
        windows_relative = f"Scripts/{name}.exe"
        if self.runtime.exists("cache", cache_id, posix_relative):
            return self.runtime.resolve_path("cache", cache_id, posix_relative)
        if self.runtime.exists("cache", cache_id, windows_relative):
            return self.runtime.resolve_path("cache", cache_id, windows_relative)
        raise FileNotFoundError(name)

    def _environment_python(self, cache_id: str) -> str:
        """解析插件环境 Python。"""
        return self._environment_executable(cache_id, "python")

    def _write_workload_metadata(
        self,
        job_id: str,
        cache_id: str,
        cache_key: str,
        user_identity: str = "",
        *,
        dataset_version_ids=(),
    ) -> None:
        """记录工作负载与环境缓存绑定。

        ``user_identity`` 供 cleanup 时取回并释放平台用户引用（cleanup
        payload 不携带身份，避免扩协议字段）。
        """
        self.runtime.write_json("workload", job_id, "runtime.json", {
            "cache_id": cache_id,
            "cache_key": cache_key,
            "dataset_version_ids": list(dataset_version_ids),
            **({"user_identity": user_identity} if user_identity else {}),
            "updated_at": time.time(),
        })

    async def _send_state(
        self,
        request_id: str,
        job_id: str,
        status: str,
        phase: str,
        **extra: object,
    ) -> None:
        """通过插件声明的 action 回传状态。"""
        data: dict[str, object] = {
            "request_id": request_id,
            "job_id": job_id,
            "status": status,
            "phase": phase,
            "timestamp": time.time(),
        }
        data.update(extra)
        await self.send_to_server("state_changed", data)

    async def _send_parse_failure(
        self,
        payload: object,
        phase: str,
        exc: Exception,
    ) -> None:
        """payload 解析失败时回送 failed 状态。

        解析阶段拿不到可信的 job_id，只能从原始 payload 里尽力取 request_id；
        缺失时仍回送（宿主按 request_id 关联），避免宿主等超时后误判为不确定。
        """
        raw = payload if isinstance(payload, dict) else {}
        await self._send_state(
            str(raw.get("request_id") or ""),
            str(raw.get("job_id") or ""),
            "failed",
            phase,
            error=f"payload 解析失败: {exc}",
        )
