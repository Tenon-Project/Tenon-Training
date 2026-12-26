"""Venv Runner 由 Panel 插件交付的节点运行时实现。"""
from __future__ import annotations

import hashlib
import re
import shlex
import time
from collections.abc import Mapping

from utils.plugin_manager import NodePluginBase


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
    """把 payload 转换为字符串键对象。"""
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} payload must be an object")
    return {str(key): value for key, value in payload.items()}


def _reject_unknown(data: Mapping[str, object], allowed: frozenset[str], label: str) -> None:
    """拒绝未声明字段。"""
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"unknown {label} fields: {', '.join(sorted(unknown))}")


def _required_text(data: Mapping[str, object], key: str) -> str:
    """读取必填文本。"""
    value = str(data.get(key) or "").strip()
    if not value or "\x00" in value:
        raise ValueError(f"{key} is required")
    return value


def _token(data: Mapping[str, object], key: str) -> str:
    """读取安全 token。"""
    value = _required_text(data, key)
    if not _TOKEN_RE.fullmatch(value) or value in {".", ".."} or ".." in value:
        raise ValueError(f"{key} is invalid")
    return value


def _optional_url(data: Mapping[str, object], key: str) -> str:
    """读取可选 HTTP(S) URL。"""
    value = str(data.get(key) or "").strip()
    if value and not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError(f"{key} must be HTTP(S)")
    return value


def _optional_hash(data: Mapping[str, object], key: str, *, required: bool = False) -> str:
    """读取可选 SHA256。"""
    value = str(data.get(key) or "").strip().lower()
    if required and not value:
        raise ValueError(f"{key} is required")
    if value and not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{key} is invalid")
    return value


def _relative_path(value: object, field: str) -> str:
    """校验插件业务相对路径。"""
    text = str(value or "").strip()
    parts = text.split("/") if text else []
    if not text or "\x00" in text or "\\" in text or text.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"{field} must be a safe relative path")
    return text


def _parse_code_ref(value: object) -> dict[str, str]:
    """解析可选代码快照引用。"""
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
    token = str(data.get("progress_token") or "")
    if token and re.fullmatch(r"[0-9a-f]{32}", token) is None:
        raise ValueError("progress_token is invalid")
    return token


def _attempt_binding(data: Mapping[str, object]) -> dict[str, object]:
    if "attempt_id" not in data and "attempt_generation" not in data:
        return {}
    attempt = data.get("attempt_id")
    generation = data.get("attempt_generation")
    if not isinstance(attempt, str) or re.fullmatch(r"dispatch-[0-9a-f]{64}", attempt) is None:
        raise ValueError("attempt_id is invalid")
    if isinstance(generation, bool) or not isinstance(generation, int) or not 1 <= generation <= 2**63 - 1:
        raise ValueError("attempt_generation is invalid")
    return {"attempt_id": attempt, "attempt_generation": generation}


def parse_prepare_payload(payload: object) -> dict[str, object]:
    """严格解析 prepare payload。"""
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
    if requirements_url and not wheelhouse_url and not archive_url:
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
        "venv_archive_url": archive_url,
        "venv_archive_sha256": archive_hash,
        "cache_key": _token(data, "cache_key"),
        "code_repo_ref": _parse_code_ref(data.get("code_repo_ref")),
        "dataset_version_refs": _parse_dataset_refs(data.get("dataset_version_refs")),
        "input_file_refs": data.get("input_file_refs", []),
    }


def parse_launch_payload(payload: object) -> dict[str, object]:
    """严格解析 launch payload。"""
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
    """解析 pid 或 pid:<number>。"""
    text = str(value or "").strip()
    if text.startswith("pid:"):
        text = text[4:]
    if not text.isdigit() or int(text) < 1:
        raise ValueError("pid is invalid")
    return int(text)


def _expand_workspace_args(args, workspace_root: str) -> tuple[str, ...]:
    """只展开本插件定义的 workspace 占位符，不读取任意宿主环境变量。"""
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



_DATASET_BOUND_RE = re.compile(
    r"([A-Za-z0-9_.-]+=)?\{@d:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\}(.*)"
)


def _resolve_dataset_argument(token: str, allowed_ids, resolve_path) -> str:
    """Resolve a dispatcher-bound dataset reference in a single argv element."""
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
        token = str(data.get("progress_token") or "")
        if not token:
            # Compatibility with missing progress proof: never request raw
            # arbitrary preparation subprocess output.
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
        """准备代码工作区和 Python 环境。"""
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
                    # Fail closed: keep the lease if cleanup cannot safely remove it.
                    pass
            if failure is not None:
                try:
                    if cache_id:
                        preparation_logs_incomplete = self._read_preparation_log_receipt(job_id, request_id, cache_id)
                    await self._send_state(request_id, job_id, "failed", "prepare", error=str(failure),
                                           preparation_logs_incomplete=preparation_logs_incomplete)
                except Exception:
                    # The original action failure remains authoritative even
                    # if the advisory asynchronous state update is unavailable.
                    pass

    async def handle_launch(self, payload: dict[str, object]) -> dict[str, object]:
        """启动训练进程。"""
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
                # Signed managed-cache launch requires a private systemd mount
                # namespace (PrivateTmp=yes); native/shared fallback is denied.
                # Keep AF_UNIX paths short for multiprocessing.resource_sharer.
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
        """幂等释放平台用户引用，成功后移除恢复记录。"""
        await self.runtime.release_temporary_user(user_identity, ref=job_id)
        self.runtime.remove("retained", job_id, _USER_REFERENCE_FILE)

    async def handle_signal(self, payload: dict[str, object]) -> dict[str, object]:
        """向插件拥有的训练进程发送信号。"""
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
        """探测插件拥有的训练进程。"""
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
        raise RuntimeError("node host reliable output fast lane unavailable")

    async def handle_cancel_prepare(self, payload: dict[str, object]) -> dict[str, object]:
        # New nodes intercept this signed action in the host supervision port,
        # outside the serial plugin worker. An older runtime must not fake proof.
        raise RuntimeError("node host cancellation fast lane unavailable")

    async def handle_cleanup(self, payload: dict[str, object]) -> dict[str, object] | None:
        """清理插件工作负载。"""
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
                # Only the host supervisor can seal the exact durable cleanup
                # proof. Never send an earlier independent completion event.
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
        """优先从清理恢复记录读取本任务的平台用户身份。"""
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
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_stage_input_chunk(self, payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_stage_input_finish(self, payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("host guarded input staging port unavailable")

    async def handle_collect_manifest(self, payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("host guarded artifact manifest port unavailable")

    async def handle_collect_chunk(self, payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("host guarded artifact chunk port unavailable")

    async def _prepare_code(self, job_id: str, raw_code_ref: object, *, data: Mapping[str, object]) -> None:
        """把可选代码快照交付到插件工作区。"""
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
        """把短期预签名文件物化到插件拥有的任务工作区。"""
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
        """Verify trusted raw tar volumes in private staging before exposing a dataset."""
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
            # Receipt first, then atomic move; staged data is never a completed dataset.
            self.runtime.write_json("workload", job_id, receipt, identity)
            self.runtime.move("workload", job_id, staging, "workload", job_id, root)
            published = True
        finally:
            if not published and not self.runtime.exists("workload", job_id, root):
                self.runtime.remove("workload", job_id, base)

    def _resolve_dataset_args(self, job_id: str, args, dataset_version_ids) -> tuple[str, ...]:
        def resolve_path(version_id: str, suffix: str) -> str:
            root = f"workspace/datasets/{version_id}"
            relative = root + suffix
            if not self.runtime.exists("workload", job_id, root):
                raise ValueError("prepared dataset directory is unavailable")
            # The present Runtime Port resolves symlinks and confines the plugin
            # root, so also require an exact lexical job-local dataset path.
            # This rejects links to another workload or a sibling dataset.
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
        if not self.runtime.exists("workload", job_id, _PREPARATION_LOG_RECEIPT):
            return False
        value = self.runtime.read_json("workload", job_id, _PREPARATION_LOG_RECEIPT)
        return (isinstance(value, Mapping) and value.get("job_id") == job_id
                and value.get("request_id") == request_id and value.get("cache_id") == cache_id
                and value.get("preparation_logs_incomplete") is True)

    def _record_preparation_log_receipt(self, job_id: str, request_id: str, cache_id: str,
                                        incomplete: bool) -> bool:
        # A retry of the same prepare must not clear an earlier proven loss.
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
        # Atomic replacement in cache scope preserves the destination lease.
        self.runtime.move("cache", temporary_id, source_relative, "cache", cache_id, "")
        # An archive is input only; the plugin exclusively publishes readiness after proof.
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
            # Never fall back after dependency / integrity failure.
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
