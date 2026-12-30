"""由 RunnerPort DTO 构造节点侧 venv 启动载荷的规格构建层。

集中承载 Python 版本、依赖来源、缓存键、环境变量白名单与隔离参数的解析与校验，
把上层任务模型翻译成节点可直接执行的冻结规格对象。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Mapping, Tuple
from src.plugin_sdk import Log


ENV_JOB_ID_KEY = "SM_TRAINING_JOB_ID"
ENV_WORKLOAD_ID_KEY = "SM_WORKLOAD_ID"
ENV_COMPAT_JOB_ID_KEY = "SM_JOB_ID"
ENV_PROJECT_ID_KEY = "SM_PROJECT_ID"
ENV_TRACKING_URI_KEY = "SM_TRACKING_URI"
ENV_RUN_ID_KEY = "SM_RUN_ID"
ENV_ATTEMPT_ID_KEY = "SM_ATTEMPT_ID"
ENV_TRACKING_TOKEN_KEY = "SM_TRACKING_TOKEN"
# 调参试验的超参数由平台控制器按该前缀经任务环境变量下发，属于任务参数而非
# 系统变量，不参与 SM_ 保留前缀的覆盖防护。
ENV_HPO_PARAM_PREFIX = "SM_HPO_PARAM_"
INTERNAL_SYSTEM_ENV_VARS_KEY = "_tenon_system_env_vars"
INTERNAL_SYSTEM_ENV_KEYS = frozenset({
    ENV_TRACKING_URI_KEY,
    ENV_RUN_ID_KEY,
    ENV_ATTEMPT_ID_KEY,
    ENV_TRACKING_TOKEN_KEY,
})
MANDATORY_ENV_ALLOWLIST = (
    "PATH",
    "PYTHONPATH",
    "HOME",
    "TMPDIR",
    "CUDA_VISIBLE_DEVICES",
    "CUDA_DEVICE_ORDER",
    ENV_JOB_ID_KEY,
    ENV_WORKLOAD_ID_KEY,
    ENV_COMPAT_JOB_ID_KEY,
    ENV_PROJECT_ID_KEY,
    ENV_TRACKING_URI_KEY,
    ENV_RUN_ID_KEY,
    ENV_ATTEMPT_ID_KEY,
    ENV_TRACKING_TOKEN_KEY,
)
# 节点侧标签取值，用于把节点资源归位到本插件。
LABEL_PLUGIN_VALUE = "training-runner-venv"

# Python 版本、任务标识、摘要与审批 ID 的取值约束正则。
_PYTHON_VERSION_RE = re.compile(r"^3(?:\.\d{1,2}){0,2}$")
_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_CACHE_HASH_RE = re.compile(r"^[A-Fa-f0-9]{64}$")
_FALLBACK_APPROVAL_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")


@dataclass(frozen=True)
class VenvIsolationSpec:
    """venv 任务的节点侧隔离规格，描述资源上限与环境变量白名单。"""

    mode: str
    #: deprecated：节点侧从未使用该值（实际任务用户由 workload_id 派生），
    #: 下个版本移除。保留字段以维持 payload 兼容。
    run_as_user: str
    cpu_limit_percent: int
    memory_limit_mb: int
    pids_limit: int
    disk_limit_mb: int
    env_allowlist: Tuple[str, ...]
    cleanup_policy: str
    job_id: str  # per-job user isolation needs job_id
    allow_insecure_fallback: bool = False

    def to_node_payload(self) -> dict:
        """序列化为节点 launch 载荷中的 isolation 段。"""
        return {
            "mode": self.mode,
            "run_as_user": self.run_as_user,
            "cpu_limit_percent": self.cpu_limit_percent,
            "memory_limit_mb": self.memory_limit_mb,
            "pids_limit": self.pids_limit,
            "disk_limit_mb": self.disk_limit_mb,
            "env_allowlist": list(self.env_allowlist),
            "cleanup_policy": self.cleanup_policy,
            "job_id": self.job_id,
            "allow_insecure_fallback": self.allow_insecure_fallback,
        }


@dataclass(frozen=True)
class VenvRunSpec:
    """节点侧 venv 执行的完整规格，覆盖依赖来源、入口、资源与隔离配置。"""

    job_id: str
    project_id: str
    node_uuid: str
    python_version: str
    requirements_url: str
    requirements_sha256: str
    wheelhouse_url: str
    wheelhouse_sha256: str
    venv_archive_url: str
    venv_archive_sha256: str
    cache_key: str
    entrypoint: str
    args: Tuple[str, ...]
    env: Tuple[Tuple[str, str], ...]
    working_dir: str
    gpu_indices: Tuple[int, ...]
    timeout_seconds: int
    isolation: VenvIsolationSpec
    dataset_version_refs: Tuple[Mapping[str, object], ...]
    input_file_refs: tuple = ()
    wheel_files: tuple = ()
    collect_artifacts: bool = False
    #: 节点侧持久用户身份（``panel-user-<uid>-<hash8>``）。空表示回退到旧的
    #: per-job HOME 行为（旧调度器未携带提交人、或 EnvPreset 显式关闭）。
    user_identity: str = ""
    code_repo_ref: Mapping[str, str] | None = None

    def to_node_payload(self) -> dict:
        """序列化为节点 launch 载荷，仅在有值时附带可选字段以兼容旧节点。"""
        return {
            "job_id": self.job_id,
            "project_id": self.project_id,
            "python_version": self.python_version,
            "requirements_url": self.requirements_url,
            "requirements_sha256": self.requirements_sha256,
            "wheelhouse_url": self.wheelhouse_url,
            "wheelhouse_sha256": self.wheelhouse_sha256,
            **({"wheel_files": [dict(item) for item in self.wheel_files]} if self.wheel_files else {}),
            "venv_archive_url": self.venv_archive_url,
            "venv_archive_sha256": self.venv_archive_sha256,
            "cache_key": self.cache_key,
            "entrypoint": self.entrypoint,
            "args": list(self.args),
            "env": [{"key": k, "value": v} for k, v in self.env],
            "working_dir": self.working_dir,
            "gpu_indices": list(self.gpu_indices),
            "timeout_seconds": self.timeout_seconds,
            "isolation": self.isolation.to_node_payload(),
            "dataset_version_refs": [dict(item) for item in self.dataset_version_refs],
            # 只有非空才输出：节点侧 launch payload 校验拒绝未知字段，而
            # 旧节点不认识 user_identity——同窗口发布前保持载荷最小。
            **({"user_identity": self.user_identity} if self.user_identity else {}),
            **({"input_file_refs": list(self.input_file_refs)} if self.input_file_refs else {}),
            **({"collect_artifacts": True} if self.collect_artifacts else {}),
            **({"code_repo_ref": dict(self.code_repo_ref)} if self.code_repo_ref else {}),
        }


def build_venv_run_spec(job, allocation, *, requirements_url: str | None = None) -> VenvRunSpec:
    """把任务与资源分配对象合成为节点侧 venv 运行规格。

    Args:
        job: 训练任务模型，提供入口、参数、环境变量与数据集引用。
        allocation: Gang 调度分配结果，必须恰好含一个单节点分配。
        requirements_url: 显式指定的依赖清单预签名 URL，优先于环境预设。

    Returns:
        冻结的 VenvRunSpec，可直接序列化为节点 launch 载荷。

    Raises:
        ValueError: 非单节点分配、含 rendezvous 多机 DDP，或任一依赖字段
            缺失、格式非法时抛出。
    """
    if len(allocation.assignments) != 1:
        raise ValueError(f"当前仅支持单节点 (assignments={len(allocation.assignments)})")
    assignment = allocation.assignments[0]
    if assignment.rendezvous is not None:
        raise ValueError("当前不支持 rendezvous (multi-node DDP)")

    env_spec = job.env_preset_version_spec or {}
    python_version = _resolve_python_version(env_spec)
    req_url = _resolve_requirements_url(env_spec, requirements_url)
    req_hash = _resolve_requirements_sha256(env_spec, job, has_requirements_url=bool(req_url))
    wheelhouse_url = _resolve_wheelhouse_url(env_spec)
    wheelhouse_hash = _resolve_wheelhouse_sha256(env_spec)
    archive_url = _resolve_venv_archive_url(env_spec)
    archive_hash = _resolve_venv_archive_sha256(env_spec)
    files = env_spec.get("wheel_files", ())
    if (not isinstance(files, (tuple, list)) or len(files) > 512
            or any(not isinstance(item, Mapping) for item in files)
            or files and (not req_url or not wheelhouse_hash or archive_url or wheelhouse_url)):
        raise ValueError("中央依赖清单无效")
    cache_hash = wheelhouse_hash or archive_hash or req_hash

    return VenvRunSpec(
        job_id=job.job_id,
        project_id=job.project_id,
        node_uuid=assignment.node_uuid,
        python_version=python_version,
        requirements_url=req_url,
        requirements_sha256=req_hash,
        wheelhouse_url=wheelhouse_url,
        wheelhouse_sha256=wheelhouse_hash,
        wheel_files=tuple(dict(item) for item in files),
        venv_archive_url=archive_url,
        venv_archive_sha256=archive_hash,
        cache_key=_cache_key(python_version, cache_hash),
        entrypoint=str(job.entrypoint),
        args=tuple(str(arg) for arg in job.args),
        env=_build_env(job),
        working_dir=_safe_working_dir(job.job_id, job.working_dir),
        gpu_indices=tuple(assignment.gpu_indices),
        timeout_seconds=int(job.timeout_seconds),
        isolation=_build_isolation(job),
        dataset_version_refs=tuple(dict(item) for item in (job.dataset_version_refs or ())),
        input_file_refs=tuple((job.repro_bundle or {}).get("input_file_refs") or ()),
        collect_artifacts=bool((job.repro_bundle or {}).get("artifact_outputs")),
        code_repo_ref=job.code_repo_ref if (job.code_repo_ref or {}).get("presigned_url") else None,
        user_identity=_derive_user_identity(job, env_spec),
    )


def _derive_user_identity(job, env_spec: Mapping) -> str:
    """由提交人派生稳定的节点侧持久用户标识。

    同一用户在同一项目内跨任务恒定（hash 输入是 project_id + uid，与 job_id
    无关），因此第二次任务能命中同一平台用户与缓存目录。不同用户之间即使
    同项目也不可命中同一身份——这是 venv 场景用户间缓存隔离的根。

    空串语义：``submitted_by_user_id == 0``（旧调度器 / 系统任务）或
    EnvPreset 显式关闭 ``venv_persistent_home`` 时回退旧行为，不建平台用户。
    """
    if _strict_bool_falsy_ok(env_spec.get("venv_persistent_home"), True) is False:
        return ""
    uid = int(job.submitted_by_user_id or 0)
    if uid <= 0:
        return ""
    digest = hashlib.sha256(f"{job.project_id}:{uid}".encode("utf-8")).hexdigest()[:8]
    return f"panel-user-{uid}-{digest}"


def _strict_bool_falsy_ok(value: object, default: bool) -> bool:
    """EnvPreset 开关解析：未提供用默认值，非布尔按默认处理。"""
    if isinstance(value, bool):
        return value
    return default


def _resolve_python_version(env_spec: Mapping) -> str:
    """从环境预设解析 Python 版本，兼容 python 旧键名并校验格式。"""
    value = str(env_spec.get("python_version") or env_spec.get("python") or "").strip()
    if not value:
        raise ValueError("env_preset_version_spec.python_version 缺失")
    if not _PYTHON_VERSION_RE.fullmatch(value):
        raise ValueError(f"python_version 格式非法: {value!r}")
    return value


def _resolve_requirements_url(env_spec: Mapping, explicit_url: str | None) -> str:
    """解析依赖清单下载 URL，无包可装时允许留空。

    Args:
        env_spec: 环境预设版本规格。
        explicit_url: 显式传入的预签名 URL，优先级最高。

    Returns:
        HTTP(S) 形式的依赖清单 URL；确认无需安装依赖时返回空串。

    Raises:
        ValueError: 需要下载依赖却缺少 URL，或 URL 不是 HTTP(S) 形式时抛出。
    """
    value = str(
        explicit_url
        or env_spec.get("requirements_url")
        or env_spec.get("requirements_presigned_url")
        or ""
    ).strip()
    if not value and (_has_venv_archive(env_spec) or _has_wheelhouse(env_spec)):
        return ""
    if not value:
        # 没有 pip 包需要安装时（空 requirements），允许跳过 URL
        pip_pkgs = env_spec.get("pip_packages") or []
        if not pip_pkgs and not env_spec.get("requirements_text"):
            return ""
        raise ValueError("requirements_url 缺失；需要 training-core 预签名 URL")
    if not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError("requirements_url 必须是 HTTP(S) URL")
    return value


def _resolve_requirements_sha256(env_spec: Mapping, job, *, has_requirements_url: bool = True) -> str:
    """按预设、任务复现包、内联文本逐级解析依赖清单摘要。

    Args:
        env_spec: 环境预设版本规格。
        job: 训练任务模型，用于回退读取复现包内的摘要。
        has_requirements_url: 是否确实存在依赖清单 URL。

    Returns:
        小写十六进制摘要；内联文本时按文本实时计算；确认无依赖时返回空串。

    Raises:
        ValueError: 摘要格式非法，或需要校验却缺失摘要时抛出。
    """
    candidates = (
        env_spec.get("requirements_sha256"),
        env_spec.get("requirements_hash"),
        (job.repro_bundle or {}).get("requirements_sha256"),
    )
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            if not _CACHE_HASH_RE.fullmatch(value):
                raise ValueError(f"requirements_sha256 格式非法: {value!r}")
            return value.lower()
    inline = str(env_spec.get("requirements_text") or "").strip()
    if inline:
        return hashlib.sha256(inline.encode("utf-8")).hexdigest()
    if _has_venv_archive(env_spec):
        return ""
    # 没有 requirements URL 且没有 pip 包时，允许跳过 sha256
    if not has_requirements_url:
        pip_pkgs = env_spec.get("pip_packages") or []
        if not pip_pkgs and not env_spec.get("requirements_text"):
            return ""
    raise ValueError("requirements_sha256 缺失")


def _resolve_wheelhouse_url(env_spec: Mapping) -> str:
    """解析离线 wheel 仓库 URL，未配置时返回空串。"""
    value = str(
        env_spec.get("wheelhouse_url")
        or env_spec.get("wheelhouse_presigned_url")
        or ""
    ).strip()
    if not value:
        return ""
    if not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError("wheelhouse_url 必须是 HTTP(S) URL")
    return value


def _resolve_wheelhouse_sha256(env_spec: Mapping) -> str:
    """解析离线 wheel 仓库摘要，配置了 URL 却缺摘要时报错。"""
    value = str(env_spec.get("wheelhouse_sha256") or "").strip()
    if value:
        if not _CACHE_HASH_RE.fullmatch(value):
            raise ValueError(f"wheelhouse_sha256 格式非法: {value!r}")
        return value.lower()
    if _resolve_wheelhouse_url(env_spec):
        raise ValueError("wheelhouse_sha256 缺失")
    return ""


def _resolve_venv_archive_url(env_spec: Mapping) -> str:
    """解析预置 venv 归档 URL，兼容多个历史键名，未配置时返回空串。"""
    value = str(
        env_spec.get("venv_archive_url")
        or env_spec.get("venv_package_url")
        or env_spec.get("venv_url")
        or env_spec.get("venv_archive_presigned_url")
        or ""
    ).strip()
    if not value:
        return ""
    if not (value.startswith("https://") or value.startswith("http://")):
        raise ValueError("venv_archive_url 必须是 HTTP(S) URL")
    return value


def _resolve_venv_archive_sha256(env_spec: Mapping) -> str:
    """按多个候选键解析预置 venv 归档摘要，配置了 URL 却缺摘要时报错。"""
    candidates = (
        env_spec.get("venv_archive_sha256"),
        env_spec.get("venv_package_sha256"),
        env_spec.get("venv_sha256"),
    )
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            if not _CACHE_HASH_RE.fullmatch(value):
                raise ValueError(f"venv_archive_sha256 格式非法: {value!r}")
            return value.lower()
    if _resolve_venv_archive_url(env_spec):
        raise ValueError("venv_archive_sha256 缺失")
    return ""


def _has_venv_archive(env_spec: Mapping) -> bool:
    """判断环境预设是否配置了预置 venv 归档。"""
    return bool(
        env_spec.get("venv_archive_url")
        or env_spec.get("venv_package_url")
        or env_spec.get("venv_url")
        or env_spec.get("venv_archive_presigned_url")
    )


def _has_wheelhouse(env_spec: Mapping) -> bool:
    """判断环境预设是否配置了离线 wheel 仓库。"""
    return bool(env_spec.get("wheelhouse_url") or env_spec.get("wheelhouse_presigned_url"))


def _cache_key(python_version: str, requirements_sha256: str) -> str:
    """由 Python 版本与依赖摘要派生可复用的 venv 缓存键。"""
    digest = hashlib.sha256(f"{python_version}:{requirements_sha256}".encode("utf-8")).hexdigest()
    return f"venv-{python_version}-{digest[:24]}"


def _build_env(job) -> Tuple[Tuple[str, str], ...]:
    """组装任务环境变量，屏蔽对 SM_ 保留前缀系统变量的覆盖。

    Args:
        job: 训练任务模型，提供任务标识与用户自定义环境变量。

    Returns:
        按写入顺序去重后的环境变量键值对元组。
    """
    out: list[tuple[str, str]] = [
        (ENV_JOB_ID_KEY, job.job_id),
        (ENV_WORKLOAD_ID_KEY, job.job_id),
        (ENV_COMPAT_JOB_ID_KEY, job.job_id),
        (ENV_PROJECT_ID_KEY, job.project_id),
    ]
    seen = {
        ENV_JOB_ID_KEY,
        ENV_WORKLOAD_ID_KEY,
        ENV_COMPAT_JOB_ID_KEY,
        ENV_PROJECT_ID_KEY,
    }
    for key, value in _internal_system_env_vars(job):
        if key in seen:
            continue
        out.append((key, value))
        seen.add(key)
    for key, value in job.env_vars:
        key_s = str(key)
        if key_s.startswith("SM_") and not key_s.startswith(ENV_HPO_PARAM_PREFIX):
            Log.warning(
                f"[training-runner-venv] job {job.job_id} env_vars 试图覆盖系统变量 {key_s}; 忽略"
            )
            continue
        if key_s in seen:
            continue
        out.append((key_s, str(value)))
        seen.add(key_s)
    return tuple(out)


def _internal_system_env_vars(job) -> Tuple[Tuple[str, str], ...]:
    """读取事件层注入的内部系统环境变量。"""
    env_spec = job.env_preset_version_spec or {}
    raw_items = env_spec.get(INTERNAL_SYSTEM_ENV_VARS_KEY) or ()
    out: list[tuple[str, str]] = []
    for item in raw_items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        key = str(item[0])
        value = str(item[1])
        if key not in INTERNAL_SYSTEM_ENV_KEYS or value == "":
            continue
        out.append((key, value))
    return tuple(out)


def _build_isolation(job) -> VenvIsolationSpec:
    """从环境预设构造隔离规格，校验模式并按任务补齐超参数白名单。

    Args:
        job: 训练任务模型，提供任务标识与环境预设。

    Returns:
        冻结的 VenvIsolationSpec，资源上限均已落到合法区间内。

    Raises:
        ValueError: 隔离模式不是 restricted、开关类型非法、弱隔离缺少审批、
            资源参数越界或环境变量白名单含非法变量名时抛出。
    """
    env_spec = job.env_preset_version_spec or {}
    raw = env_spec.get("isolation") if isinstance(env_spec.get("isolation"), Mapping) else {}
    mode = str(raw.get("mode") or "restricted").strip().lower()
    if mode != "restricted":
        raise ValueError("venv runner 仅允许 restricted 隔离模式")
    allow_insecure_fallback = _strict_bool(
        raw.get("allow_insecure_fallback"),
        "isolation.allow_insecure_fallback",
    )
    if allow_insecure_fallback:
        _require_insecure_fallback_approval(raw, str(job.job_id))
    # 超参数按任务动态产生，预设无法逐个声明，这里按任务实际携带的名字放行。
    allowlist = _env_allowlist(raw.get("env_allowlist"))
    hpo_names = tuple(
        name for name in _hpo_param_env_names(job) if name not in allowlist
    )
    return VenvIsolationSpec(
        mode=mode,
        run_as_user=str(raw.get("run_as_user") or "tenon-training").strip(),
        cpu_limit_percent=_bounded_int(raw.get("cpu_limit_percent"), 400, minimum=1, maximum=3200),
        memory_limit_mb=_bounded_int(raw.get("memory_limit_mb"), 8192, minimum=128, maximum=1048576),
        pids_limit=_bounded_int(raw.get("pids_limit"), 512, minimum=16, maximum=131072),
        disk_limit_mb=_bounded_int(raw.get("disk_limit_mb"), 10240, minimum=128, maximum=10485760),
        env_allowlist=allowlist + hpo_names,
        cleanup_policy=str(raw.get("cleanup_policy") or "remove_workdir").strip() or "remove_workdir",
        job_id=str(job.job_id),
        allow_insecure_fallback=allow_insecure_fallback,
    )


def _hpo_param_env_names(job) -> Tuple[str, ...]:
    """取出任务环境变量里由调参控制器注入的超参数名。

    Args:
        job: 待构造运行规格的任务。

    Returns:
        以 ``ENV_HPO_PARAM_PREFIX`` 开头的环境变量名，按名称排序且去重。
    """
    return tuple(sorted({
        str(key) for key, _value in job.env_vars
        if str(key).startswith(ENV_HPO_PARAM_PREFIX)
    }))


def _require_insecure_fallback_approval(raw: Mapping, job_id: str) -> None:
    """校验 venv 弱隔离 fallback 的显式审批标记。

    Panel 端默认不允许普通任务把 ``allow_insecure_fallback`` 直接下发给
    Node。只有审批流程把审批 ID 与审批管理员用户 ID 写入隔离配置时，才允许
    继续构造 payload；具体 systemd/setpriv 可用性仍由 Node 端 fail-closed 校验。
    """
    approval_id = str(
        raw.get("allow_insecure_fallback_approval_id")
        or raw.get("fallback_approval_id")
        or ""
    ).strip()
    if not approval_id or not _FALLBACK_APPROVAL_ID_RE.fullmatch(approval_id):
        raise ValueError("isolation.allow_insecure_fallback 需要合法的管理员审批 ID")
    approved_by = _positive_int(
        raw.get("allow_insecure_fallback_approved_by_user_id")
        or raw.get("fallback_approved_by_user_id"),
        "isolation.allow_insecure_fallback_approved_by_user_id",
    )
    Log.warning(
        "[training-runner-venv] allow_insecure_fallback 已通过审批下发 "
        f"job={job_id} approval_id={approval_id} approved_by={approved_by}"
    )


def _positive_int(value: object, field_name: str) -> int:
    """解析并校验审批操作者 ID。"""
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须是正整数") from exc
    if result <= 0:
        raise ValueError(f"{field_name} 必须是正整数")
    return result


def _bounded_int(value, default: int, *, minimum: int, maximum: int) -> int:
    """把隔离资源参数解析为整数并夹到指定闭区间内。"""
    if value in (None, ""):
        result = default
    else:
        try:
            result = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"隔离参数必须是整数: {value!r}") from exc
    if result < minimum or result > maximum:
        raise ValueError(f"隔离参数超出范围 {minimum}..{maximum}: {result}")
    return result


def _strict_bool(value, field_name: str, *, default: bool = False) -> bool:
    """严格布尔解析：仅接受布尔值，缺省用默认值，其他类型直接报错。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field_name} 必须是布尔值: {value!r}")


def _env_allowlist(value) -> Tuple[str, ...]:
    """解析环境变量白名单，校验变量名形状并强制补入必备项。

    Args:
        value: 预设声明的变量名数组，为空时使用必备白名单。

    Returns:
        去重后的变量名元组，末尾保证含全部必备项。

    Raises:
        ValueError: 入参不是数组，或含空名与不合法规则的变量名时抛出。
    """
    if value in (None, ""):
        return MANDATORY_ENV_ALLOWLIST
    if not isinstance(value, (list, tuple)):
        raise ValueError("isolation.env_allowlist 必须是字符串数组")
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
            raise ValueError(f"isolation.env_allowlist 含非法变量名: {item!r}")
        if text not in out:
            out.append(text)
    for text in MANDATORY_ENV_ALLOWLIST:
        if text not in out:
            out.append(text)
    return tuple(out)


def _safe_working_dir(job_id: str, requested: str) -> str:
    """把插件工作目录限制为节点受控任务目录内的相对路径。"""
    if not _SAFE_JOB_ID_RE.fullmatch(str(job_id)):
        raise ValueError(f"job_id 含路径不安全字符: {job_id!r}")
    value = str(requested or "").strip()
    if not value or value in {"/", "/workspace"}:
        return "workspace"
    if value.startswith("/workspace/"):
        value = value[1:]
    if (
        "\x00" in value
        or "\\" in value
        or value.startswith("/")
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError(f"working_dir 含不安全路径片段: {requested!r}")
    return value


__all__ = [
    "VenvRunSpec",
    "VenvIsolationSpec",
    "build_venv_run_spec",
    "ENV_JOB_ID_KEY",
    "ENV_WORKLOAD_ID_KEY",
    "ENV_COMPAT_JOB_ID_KEY",
    "ENV_PROJECT_ID_KEY",
    "ENV_TRACKING_URI_KEY",
    "ENV_RUN_ID_KEY",
    "ENV_ATTEMPT_ID_KEY",
    "ENV_TRACKING_TOKEN_KEY",
    "INTERNAL_SYSTEM_ENV_VARS_KEY",
    "LABEL_PLUGIN_VALUE",
]
