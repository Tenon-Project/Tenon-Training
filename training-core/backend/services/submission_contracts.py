"""训练任务提交入口共享的稳定输入契约（JobSpec）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from ..artifact_delivery import ArtifactOutput, ResolvedArtifactInput


@dataclass(frozen=True, slots=True)
class JobSpec:
    """训练任务提交规格：描述一次提交所需的全部字段（资源、数据集、密钥、血缘等）。"""

    project_id: str
    experiment_id: str
    env_preset_version_id: str
    dataset_version_ids: Tuple[str, ...]
    entrypoint: str
    args: Tuple[str, ...]
    env_vars: dict
    secret_refs: Tuple[str, ...]
    working_dir: str
    gpu_request: dict
    node_constraint: dict
    priority: int
    timeout_seconds: int
    max_runtime_seconds: int
    repro_bundle_input: dict
    idempotency_key: Optional[str]
    submitted_via: str
    agent_session_id: Optional[str]
    parent_job_id: Optional[str] = None
    derived_from_job_id: Optional[str] = None
    clone_source_job_id: Optional[str] = None
    # 用户可见任务名；为空时由调用方按「入口脚本 · 提交时间」生成。
    name: str = ""
    retry_attempt: int = 0
    lineage_kind: str = "original"
    auto_retry_enabled: bool = False
    auto_retry_max_attempts: int = 0
    auto_retry_backoff_seconds: int = 300
    auto_retry_failure_types: Tuple[str, ...] = ("infrastructure",)
    resume_checkpoint_id: Optional[str] = None
    code_snapshot_id: Optional[str] = None
    service_endpoints: Tuple[dict[str, object], ...] = ()
    secret_bindings: Tuple[dict[str, str], ...] = ()
    dataset_consumption_profile_id: Optional[str] = None
    source_workspace_id: Optional[str] = None
    outputs: tuple[ArtifactOutput, ...] = ()
    inputs: tuple[ResolvedArtifactInput, ...] = ()
    code_git_ref: Optional[dict[str, str]] = None


__all__ = ("JobSpec",)
