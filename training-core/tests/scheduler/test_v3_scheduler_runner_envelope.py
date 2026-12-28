"""Scheduler V3 单条任务 Runner 信封边界回归。"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import ast
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.apps.plugin.core.sandbox import PluginSandbox
from src.apps.plugin.permissions import get_manifest_permission_names
from src.plugin_sdk.workload import (
    GpuAllocationForRunner,
    JobSpecForRunner,
    NodeGpuAssignment,
    SecretEnvBindingForRunner,
    ServiceEndpointForRunner,
)


PLUGIN_ROOT = plugin_paths_for(__file__).root
SERVICE_PATH = PLUGIN_ROOT / "backend" / "scheduler" / "services" / "scheduler_runner_envelope_v3.py"


class _StringSubclass(str):
    """字符串子类，用于验证信封层的精确类型校验。"""

    pass


class _CoercibleEnvelopeTimestamp:
    """可被隐式转换为时间戳的替身对象，用于检测强制转换调用。"""

    def __init__(self) -> None:
        """初始化转换调用计数。"""
        self.calls = 0

    def replace(self) -> datetime:
        """记录一次转换调用并返回伪造时间。"""
        self.calls += 1
        return datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def _intent(
    *,
    job_id: str = "job-1",
    project_id: str = "project-1",
    job_version: int = 7,
    entry_id: str = "entry-1",
    entry_version: int = 7,
    transitioned_at: datetime = datetime(2026, 7, 16, tzinfo=timezone.utc),
    runner_kind: str = "docker",
    runner_plugin_id: str | None = None,
    node_uuid: str = "node-1",
    allocation_ids: tuple[str, ...] = ("alloc-1", "alloc-2"),
    gpu_device_ids: tuple[str, ...] = ("gpu-a", "gpu-b"),
    mig_slice_ids: tuple[str, ...] = ("", ""),
):
    """构造单条派发意图，默认携带两张 GPU 的预留分配。"""

    from backend.scheduler.services.scheduler_tick_v3 import (
        DispatchAllocation,
        SingleEntryDispatchIntent,
    )

    plugin_id = runner_plugin_id or f"training-runner-{runner_kind}"
    allocations = tuple(
        DispatchAllocation(
            allocation_id=allocation_id,
            gpu_device_id=gpu_device_id,
            mig_slice_id=mig_slice_id,
            state="reserved",
        )
        for allocation_id, gpu_device_id, mig_slice_id in zip(
            allocation_ids,
            gpu_device_ids,
            mig_slice_ids,
            strict=True,
        )
    )
    return SingleEntryDispatchIntent(
        entry_id=entry_id,
        job_id=job_id,
        project_id=project_id,
        job_version=job_version,
        entry_version=entry_version,
        transitioned_at=transitioned_at,
        runner_kind=runner_kind,
        runner_plugin_id=plugin_id,
        node_uuid=node_uuid,
        allocations=allocations,
    )


def test_v3_runner_envelope_rejects_coercible_timestamp_before_digest() -> None:
    """可被强制转换的 transitioned_at 必须在计算摘要前被拒绝。"""

    attack = _CoercibleEnvelopeTimestamp()
    intent = _intent()
    object.__setattr__(intent, "transitioned_at", attack)

    with pytest.raises((TypeError, ValueError), match="UTC|transition|时间"):
        _build(intent=intent)

    assert attack.calls == 0


def _job_spec(
    *,
    job_id: str = "job-1",
    project_id: str = "project-1",
    runner_kind: str = "docker",
    env_preset_version_spec: dict[str, object] | None = None,
    repro_bundle: dict[str, object] | None = None,
    dataset_version_refs: tuple[dict[str, object], ...] | None = None,
    code_repo_ref: dict[str, str] | None = None,
    submitted_by_user_id: int = 42,
) -> JobSpecForRunner:
    """按 runner 形态构造作业规格，默认含密钥绑定与服务端点。"""

    env_spec = env_preset_version_spec
    if env_spec is None:
        env_spec = (
            {"kind": "docker", "image": "python:3.12", "options": {"ipc": "host"}}
            if runner_kind == "docker"
            else {"kind": "venv", "python_version": "3.12", "packages": ["torch"]}
        )
    return JobSpecForRunner(
        job_id=job_id,
        project_id=project_id,
        env_preset_version_spec=env_spec,
        entrypoint="python",
        args=("-m", "train"),
        env_vars=(("EPOCHS", "10"),),
        working_dir="/workspace",
        timeout_seconds=3600,
        repro_bundle=repro_bundle
        if repro_bundle is not None
        else {"seed": 7, "deterministic": True},
        dataset_version_refs=dataset_version_refs
        if dataset_version_refs is not None
        else ({"dataset_id": "dataset-1", "version": 3},),
        secret_refs=("secret-ref-1",),
        secret_bindings=(
            SecretEnvBindingForRunner(
                env_name="HF_TOKEN",
                secret_ref="secret-ref-1",
            ),
        ),
        code_repo_ref=code_repo_ref
        if code_repo_ref is not None
        else {"snapshot_id": "snapshot-1", "content_hash": "a" * 64},
        service_endpoints=(
            ServiceEndpointForRunner(
                name="tensorboard",
                protocol="http",
                container_port=6006,
                base_path="/tensorboard/",
            ),
        ),
        submitted_by_user_id=submitted_by_user_id,
    )


def _bindings(
    *,
    node_uuid: str = "node-1",
    allocation_ids: tuple[str, ...] = ("alloc-1", "alloc-2"),
    gpu_device_ids: tuple[str, ...] = ("gpu-a", "gpu-b"),
    mig_slice_ids: tuple[str, ...] = ("", ""),
    gpu_indices: tuple[int, ...] = (2, 5),
):
    """构造分配 ID 到节点 GPU 序号的绑定元组。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerGpuIndexBinding

    return tuple(
        RunnerGpuIndexBinding(
            allocation_id,
            gpu_device_id,
            mig_slice_id,
            node_uuid,
            gpu_index,
        )
        for allocation_id, gpu_device_id, mig_slice_id, gpu_index in zip(
            allocation_ids,
            gpu_device_ids,
            mig_slice_ids,
            gpu_indices,
            strict=True,
        )
    )


def _build(*, runner_kind: str = "docker", **overrides):
    """用意图、作业规格与绑定构造单条 Runner 信封。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import (
        build_single_entry_runner_envelope,
    )

    intent = overrides.pop("intent", _intent(runner_kind=runner_kind))
    job_spec = overrides.pop("job_spec", _job_spec(runner_kind=runner_kind))
    bindings = overrides.pop("bindings", _bindings())
    actor_user_id = overrides.pop("actor_user_id", 42)
    assert not overrides
    return build_single_entry_runner_envelope(
        intent,
        job_spec,
        bindings,
        actor_user_id,
    )


def _reconstruct_public_dtos(payload: dict[str, object]) -> tuple[JobSpecForRunner, GpuAllocationForRunner]:
    """从公开载荷反向重建 SDK DTO，校验字段形状完整。"""

    raw_job = payload["job_spec"]
    raw_allocation = payload["allocation"]
    assert type(raw_job) is dict
    assert type(raw_allocation) is dict

    job = JobSpecForRunner(
        job_id=raw_job["job_id"],
        project_id=raw_job["project_id"],
        env_preset_version_spec=raw_job["env_preset_version_spec"],
        entrypoint=raw_job["entrypoint"],
        args=tuple(raw_job["args"]),
        env_vars=tuple(tuple(item) for item in raw_job["env_vars"]),
        working_dir=raw_job["working_dir"],
        timeout_seconds=raw_job["timeout_seconds"],
        repro_bundle=raw_job["repro_bundle"],
        dataset_version_refs=tuple(raw_job["dataset_version_refs"]),
        secret_refs=tuple(raw_job["secret_refs"]),
        secret_bindings=tuple(
            SecretEnvBindingForRunner(**item) for item in raw_job["secret_bindings"]
        ),
        code_repo_ref=raw_job["code_repo_ref"],
        service_endpoints=tuple(
            ServiceEndpointForRunner(**item) for item in raw_job["service_endpoints"]
        ),
    )
    allocation = GpuAllocationForRunner(
        job_id=raw_allocation["job_id"],
        assignments=tuple(
            NodeGpuAssignment(
                node_uuid=item["node_uuid"],
                gpu_indices=tuple(item["gpu_indices"]),
                rendezvous=None,
            )
            for item in raw_allocation["assignments"]
        ),
    )
    return job, allocation


@pytest.mark.parametrize("runner_kind", ("docker", "venv"))
def test_v3_runner_envelope_builds_exact_public_payload_without_admin(
    runner_kind: str,
) -> None:
    """公开载荷字段集合精确，且不含管理员特权。"""

    envelope = _build(runner_kind=runner_kind)
    payload = envelope.to_event_payload()

    assert type(envelope.dispatch_id) is str
    assert len(envelope.dispatch_id) == 64
    assert set(envelope.dispatch_id) <= set("0123456789abcdef")
    assert set(payload) == {
        "dispatch_id",
        "queue_entry_id",
        "queue_entry_version",
        "job_id",
        "runner_kind",
        "runner_plugin_id",
        "job_spec",
        "allocation",
        "actor_context",
    }
    assert payload["queue_entry_id"] == "entry-1"
    assert payload["queue_entry_version"] == 7
    assert payload["runner_kind"] == runner_kind
    assert payload["runner_plugin_id"] == f"training-runner-{runner_kind}"
    assert payload["actor_context"] == {
        "user_id": 42,
        "is_superuser": False,
        # 派发边界身份随并入切换为 core：runner 按 training-core 校验可信调用方。
        "service_caller_plugin_id": "training-core",
    }
    job, allocation = _reconstruct_public_dtos(payload)
    assert type(job) is JobSpecForRunner
    assert type(allocation) is GpuAllocationForRunner
    assert type(job.secret_bindings[0]) is SecretEnvBindingForRunner
    assert type(job.service_endpoints[0]) is ServiceEndpointForRunner
    assert type(allocation.assignments[0]) is NodeGpuAssignment
    assert allocation.assignments[0].node_uuid == "node-1"
    assert allocation.assignments[0].gpu_indices == (2, 5)


def test_v3_runner_envelope_rebuilds_caller_values_and_returns_fresh_payloads() -> None:
    """信封重建调用方嵌套值，每次输出都是独立副本。"""

    env_spec = {"kind": "docker", "nested": {"features": ["a", "b"]}}
    repro = {"seed": 11, "flags": [True, None]}
    dataset = {"dataset_id": "dataset-1", "parts": [1, 2]}
    code = {"snapshot_id": "snapshot-1", "content_hash": "b" * 64}
    job_spec = _job_spec(
        env_preset_version_spec=env_spec,
        repro_bundle=repro,
        dataset_version_refs=(dataset,),
        code_repo_ref=code,
    )
    envelope = _build(job_spec=job_spec)

    env_spec["kind"] = "tampered"
    env_spec["nested"]["features"].append("tampered")
    repro["seed"] = 999
    dataset["parts"].append(3)
    code["snapshot_id"] = "tampered"

    first = envelope.to_event_payload()
    first["job_spec"]["env_preset_version_spec"]["nested"]["features"].append("output-tamper")
    first["allocation"]["assignments"][0]["gpu_indices"].append(99)
    first["actor_context"]["is_superuser"] = True
    second = envelope.to_event_payload()

    assert second["job_spec"]["env_preset_version_spec"] == {
        "kind": "docker",
        "nested": {"features": ["a", "b"]},
    }
    assert second["job_spec"]["repro_bundle"]["seed"] == 11
    assert second["job_spec"]["dataset_version_refs"][0]["parts"] == [1, 2]
    assert second["job_spec"]["code_repo_ref"]["snapshot_id"] == "snapshot-1"
    assert second["allocation"]["assignments"][0]["gpu_indices"] == [2, 5]
    assert second["actor_context"]["is_superuser"] is False
    assert first is not second


def test_v3_runner_envelope_dispatch_id_is_deterministic_and_mapping_order_independent() -> None:
    """映射键序不同但语义相同时派发摘要保持一致。"""

    first = _build(
        job_spec=_job_spec(
            env_preset_version_spec={
                "z": 1,
                "kind": "docker",
                "a": {"y": 2, "b": 3},
            },
        )
    )
    second = _build(
        job_spec=_job_spec(
            env_preset_version_spec={
                "a": {"b": 3, "y": 2},
                "kind": "docker",
                "z": 1,
            },
        )
    )

    assert first.dispatch_id == second.dispatch_id
    assert first.to_event_payload() == second.to_event_payload()


def test_v3_runner_envelope_dispatch_id_ignores_presigned_dataset_urls() -> None:
    """短时签名的数据集地址不得进入派发身份摘要。

    回归背景：scheduler 每个 tick 都从 training-core 重新生成带 presigned_url
    的数据集清单；若这些易变字段参与 dispatch_id 摘要，ensure 的幂等重放会持续
    与既有派发绑定冲突，任务永久卡在 allocating。
    """

    def refs(url: str, path: str = 'coco128/images/1.jpg') -> tuple[dict[str, object], ...]:
        """构造带预签名地址的数据集版本清单。"""

        return (
            {
                'version_id': 'version-1',
                'content_hash': 'b' * 64,
                'files': [
                    {
                        'path': path,
                        'sha256': 'c' * 64,
                        'size_bytes': 10,
                        'presigned_url': url,
                    },
                ],
            },
        )

    first = _build(job_spec=_job_spec(dataset_version_refs=refs('http://s3.test/a?signature=1')))
    second = _build(job_spec=_job_spec(dataset_version_refs=refs('http://s3.test/a?signature=2')))
    changed_path = _build(
        job_spec=_job_spec(
            dataset_version_refs=refs('http://s3.test/a?signature=1', 'coco128/images/2.jpg')
        )
    )

    assert first.dispatch_id == second.dispatch_id
    # 公开载荷仍携带真实签名 URL，只有幂等摘要忽略它。
    assert first.to_event_payload() != second.to_event_payload()
    assert first.dispatch_id != changed_path.dispatch_id


def test_v3_runner_envelope_dispatch_id_ignores_signed_venv_requirement_urls() -> None:
    """venv 依赖的预签名地址同样不得进入派发身份摘要。

    回归背景：venv 预设把 requirements/wheelhouse 的预签名地址注入
    ``env_preset_version_spec``，每个 tick 重新签发都会改变载荷。摘要若覆盖
    这些字段，venv 任务会像带数据集的 docker 任务一样永久卡在 allocating。
    """

    def spec(url: str, key: str = 'requirements/abc.txt') -> dict[str, object]:
        """构造注入预签名地址的 venv 预设规格。"""

        return {
            'kind': 'venv',
            'python_version': '3.11',
            'requirements_url': url,
            'requirements_presigned_url': url,
            'requirements_object_key': key,
            'requirements_sha256': 'd' * 64,
            'wheelhouse_url': url,
            'wheelhouse_presigned_url': url,
            'wheelhouse_object_key': 'wheelhouse/abc.tar.gz',
            'wheelhouse_sha256': 'e' * 64,
        }

    first = _build(
        runner_kind='venv',
        job_spec=_job_spec(runner_kind='venv', env_preset_version_spec=spec('http://s3.test/r?signature=1')),
    )
    second = _build(
        runner_kind='venv',
        job_spec=_job_spec(runner_kind='venv', env_preset_version_spec=spec('http://s3.test/r?signature=2')),
    )
    changed_key = _build(
        runner_kind='venv',
        job_spec=_job_spec(
            runner_kind='venv',
            env_preset_version_spec=spec('http://s3.test/r?signature=1', 'requirements/other.txt'),
        ),
    )

    assert first.dispatch_id == second.dispatch_id
    assert first.dispatch_id != changed_key.dispatch_id


def test_v3_runner_envelope_dispatch_id_ignores_reissued_tracking_token() -> None:
    """Runner 每 tick 重新签发的 tracking token 不得改变派发身份摘要。

    回归背景：venv Runner 在派发前把 ``SM_TRACKING_TOKEN`` 注入
    ``env_preset_version_spec._tenon_system_env_vars``，每次重试都会
    重新签发；摘要若覆盖该值，ensure 的幂等重放会持续冲突，venv 任务永久
    卡在 allocating。变量名必须仍参与摘要（承载能力差异）。
    """

    def spec(token: str, *, include: bool = True) -> dict[str, object]:
        """构造携带（或不携带）系统环境变量的 venv 预设。"""

        env_spec: dict[str, object] = {'kind': 'venv', 'python_version': '3.11'}
        if include:
            env_spec['_tenon_system_env_vars'] = [
                ['SM_TRACKING_URI', 'http://panel/api/tracking'],
                ['SM_RUN_ID', 'run-1'],
                ['SM_TRACKING_TOKEN', token],
            ]
        return env_spec

    first = _build(
        runner_kind='venv',
        job_spec=_job_spec(runner_kind='venv', env_preset_version_spec=spec('token-a')),
    )
    second = _build(
        runner_kind='venv',
        job_spec=_job_spec(runner_kind='venv', env_preset_version_spec=spec('token-b')),
    )
    without_token = _build(
        runner_kind='venv',
        job_spec=_job_spec(runner_kind='venv', env_preset_version_spec=spec('token-a', include=False)),
    )

    assert first.dispatch_id == second.dispatch_id
    # 变量集合变化属于语义差异，必须改变摘要。
    assert first.dispatch_id != without_token.dispatch_id


def test_v3_runner_envelope_dispatch_id_binds_actor_and_canonical_job_payload() -> None:
    """派发摘要同时绑定操作者与规范化后的作业载荷。"""

    baseline = _build()
    changed_actor = _build(actor_user_id=43)
    changed_job = _build(
        job_spec=_job_spec(
            repro_bundle={"seed": 8, "deterministic": True},
        )
    )

    assert changed_actor.dispatch_id != baseline.dispatch_id
    assert changed_job.dispatch_id != baseline.dispatch_id


def test_v3_runner_envelope_exposes_and_binds_authoritative_job_facts() -> None:
    """信封暴露权威项目与版本，但不把它们写进公开载荷。"""

    envelope = _build(
        intent=_intent(project_id="project-1", job_version=41),
    )

    assert envelope.project_id == "project-1"
    assert envelope.job_version == 41
    assert len(tuple(envelope)) == 10
    payload = envelope.to_event_payload()
    assert payload["job_spec"]["project_id"] == "project-1"
    assert "project_id" not in payload
    assert "job_version" not in payload


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("project_id", ""),
        ("project_id", " project-1"),
        ("project_id", "project 1"),
        ("project_id", "bad\u200bproject"),
        ("project_id", "x" * 65),
        ("project_id", 1),
        ("project_id", _StringSubclass("project-1")),
        ("job_version", True),
        ("job_version", 1.0),
        ("job_version", "1"),
        ("job_version", -1),
        ("job_version", 2**63),
    ),
)
def test_v3_dispatch_intent_rejects_invalid_authoritative_job_facts(
    field: str,
    value: object,
) -> None:
    """非法项目标识与作业版本在意图构造阶段即被拒绝。"""

    with pytest.raises((TypeError, ValueError), match="project|项目|version|版本"):
        _intent(**{field: value})


def test_v3_runner_envelope_rejects_job_spec_project_mismatch() -> None:
    """作业规格与意图项目不一致时被拒绝。"""

    with pytest.raises(ValueError, match="project|项目|身份|intent"):
        _build(job_spec=_job_spec(project_id="project-other"))


def test_v3_dispatch_digest_binds_project_and_job_version_as_distinct_fields() -> None:
    """项目与作业版本作为独立字段参与摘要，互不混同。"""

    from dataclasses import replace

    from backend.scheduler.services.scheduler_runner_envelope_v3 import _dispatch_id

    baseline = _build()
    raw = tuple(baseline)
    intent = raw[8]
    bindings = raw[7]
    frozen_job = raw[9]

    baseline_id = _dispatch_id(intent, bindings, baseline.actor_user_id, frozen_job)
    project_id = _dispatch_id(
        replace(intent, project_id="project-2"),
        bindings,
        baseline.actor_user_id,
        frozen_job,
    )
    job_version_id = _dispatch_id(
        replace(intent, job_version=intent.job_version + 1),
        bindings,
        baseline.actor_user_id,
        frozen_job,
    )

    assert baseline_id != project_id
    assert baseline_id != job_version_id
    assert project_id != job_version_id


@pytest.mark.parametrize(
    ("intent_kind", "env_kind"),
    (("docker", "venv"), ("venv", "docker")),
)
def test_v3_runner_envelope_binds_environment_kind_to_runner_kind(
    intent_kind: str,
    env_kind: str,
) -> None:
    """环境预设类型与 runner 类型不一致时被拒绝。"""

    env_spec = (
        {"kind": "docker", "image": "python:3.12"}
        if env_kind == "docker"
        else {"kind": "venv", "python_version": "3.12"}
    )

    with pytest.raises(ValueError, match="runner|kind|环境|类型"):
        _build(
            runner_kind=intent_kind,
            job_spec=_job_spec(
                runner_kind=intent_kind,
                env_preset_version_spec=env_spec,
            ),
        )


@pytest.mark.parametrize(
    "name",
    (
        "API_TOKEN",
        "PASSWORD",
        "DB_PASSWD",
        "CLIENT_SECRET",
        "AWS_SECRET_ACCESS_KEY",
        "PRIVATE_KEY",
        "SERVICE_API_KEY",
        "APIKEY",
        "ACCESSKEY",
        "CLIENTSECRET",
        "AWS_ACCESS_KEY_ID",
    ),
)
def test_v3_runner_envelope_rejects_plaintext_sensitive_environment(
    name: str,
) -> None:
    """疑似凭据的环境变量名不得以明文形式进入信封。"""

    job_spec = _job_spec()
    object.__setattr__(job_spec, "env_vars", ((name, "plaintext-secret"),))

    with pytest.raises(ValueError, match="secret|敏感|env"):
        _build(job_spec=job_spec)


def test_v3_runner_envelope_does_not_misclassify_tokenizer_configuration() -> None:
    """分词器并行开关不被误判为敏感环境变量。"""

    job_spec = _job_spec()
    object.__setattr__(
        job_spec,
        "env_vars",
        (("TOKENIZERS_PARALLELISM", "false"),),
    )

    payload = _build(job_spec=job_spec).to_event_payload()

    assert payload["job_spec"]["env_vars"] == [
        ["TOKENIZERS_PARALLELISM", "false"],
    ]


def test_v3_runner_envelope_canonicalizes_negative_float_zero() -> None:
    """负零被规范化为正零，不影响摘要且载荷符号稳定。"""

    positive = _build(
        job_spec=_job_spec(
            env_preset_version_spec={"kind": "docker", "scale": 0.0},
        )
    )
    negative = _build(
        job_spec=_job_spec(
            env_preset_version_spec={"kind": "docker", "scale": -0.0},
        )
    )

    value = negative.to_event_payload()["job_spec"]["env_preset_version_spec"]["scale"]
    assert positive.dispatch_id == negative.dispatch_id
    assert value == 0.0
    assert math.copysign(1.0, value) == 1.0


@pytest.mark.parametrize(
    "changed",
    (
        "entry_id",
        "job_id",
        "project_id",
        "job_version",
        "entry_version",
        "transitioned_at",
        "runner_kind",
        "runner_plugin_id",
        "node_uuid",
        "allocation_id",
        "gpu_device_id",
        "gpu_index",
    ),
)
def test_v3_runner_envelope_dispatch_id_binds_every_dispatch_fact(changed: str) -> None:
    """任一派发事实变化都改变摘要，且时间戳不进入公开载荷。"""

    baseline = _build()
    intent_kwargs: dict[str, object] = {}
    binding_kwargs: dict[str, object] = {}
    runner_kind = "docker"
    if changed in {
        "entry_id",
        "job_id",
        "project_id",
        "job_version",
        "entry_version",
        "transitioned_at",
        "runner_plugin_id",
        "node_uuid",
    }:
        intent_kwargs[changed] = {
            "entry_id": "entry-2",
            "job_id": "job-2",
            "project_id": "project-2",
            "job_version": 8,
            "entry_version": 8,
            "transitioned_at": datetime(2026, 7, 16, tzinfo=timezone.utc)
            + timedelta(microseconds=1),
            "runner_plugin_id": "training-runner-docker-alt",
            "node_uuid": "node-2",
        }[changed]
    elif changed == "runner_kind":
        runner_kind = "venv"
        intent_kwargs["runner_kind"] = "venv"
        intent_kwargs["runner_plugin_id"] = "training-runner-venv"
    elif changed == "allocation_id":
        intent_kwargs["allocation_ids"] = ("alloc-x", "alloc-2")
        binding_kwargs["allocation_ids"] = ("alloc-x", "alloc-2")
    elif changed == "gpu_device_id":
        intent_kwargs["gpu_device_ids"] = ("gpu-x", "gpu-b")
        binding_kwargs["gpu_device_ids"] = ("gpu-x", "gpu-b")
    else:
        binding_kwargs["gpu_indices"] = (3, 5)
    if changed == "node_uuid":
        binding_kwargs["node_uuid"] = "node-2"
    job_id = str(intent_kwargs.get("job_id", "job-1"))
    project_id = str(intent_kwargs.get("project_id", "project-1"))
    changed_envelope = _build(
        runner_kind=runner_kind,
        intent=_intent(**intent_kwargs),
        job_spec=_job_spec(
            job_id=job_id,
            project_id=project_id,
            runner_kind=runner_kind,
        ),
        bindings=_bindings(**binding_kwargs),
    )

    assert changed_envelope.dispatch_id != baseline.dispatch_id
    assert "transitioned_at" not in changed_envelope.to_event_payload()


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("intent", object()),
        ("job_spec", object()),
        ("bindings", []),
        ("actor_user_id", True),
        ("actor_user_id", 0),
        ("actor_user_id", -1),
        ("actor_user_id", 2**63),
    ),
)
def test_v3_runner_envelope_rejects_non_exact_top_level_inputs(field: str, value: object) -> None:
    """顶层入参类型或取值不精确时被拒绝。"""

    kwargs = {field: value}
    with pytest.raises((TypeError, ValueError)):
        _build(**kwargs)


def test_v3_runner_envelope_rejects_top_level_and_binding_subclasses() -> None:
    """意图、作业规格、绑定元组与整数的子类实例一律拒绝。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerGpuIndexBinding
    from backend.scheduler.services.scheduler_tick_v3 import SingleEntryDispatchIntent

    class IntentSubclass(SingleEntryDispatchIntent):
        """派发意图子类，用于验证精确类型校验。"""

        pass

    class JobSpecSubclass(JobSpecForRunner):
        """作业规格子类，用于验证精确类型校验。"""

        pass

    class TupleSubclass(tuple):
        """元组子类，用于验证绑定容器的精确类型校验。"""

        pass

    class BindingSubclass(RunnerGpuIndexBinding):
        """GPU 绑定子类，用于验证精确类型校验。"""

        pass

    class IntSubclass(int):
        """整数子类，用于验证操作者 ID 的精确类型校验。"""

        pass

    intent = _intent()
    with pytest.raises(TypeError):
        _build(intent=IntentSubclass(**intent.__dict__))
    with pytest.raises(TypeError):
        _build(job_spec=JobSpecSubclass(**_job_spec().__dict__))
    with pytest.raises(TypeError):
        _build(bindings=TupleSubclass(_bindings()))
    with pytest.raises(TypeError):
        _build(bindings=(BindingSubclass(*_bindings()[0]), _bindings()[1]))
    with pytest.raises((TypeError, ValueError)):
        _build(actor_user_id=IntSubclass(42))


@pytest.mark.parametrize("gpu_index", (True, -1, 65536, 1.0))
def test_v3_gpu_binding_rejects_invalid_indices(gpu_index: object) -> None:
    """布尔、越界与非整数 GPU 序号在绑定构造阶段被拒绝。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerGpuIndexBinding

    with pytest.raises((TypeError, ValueError), match="gpu_index|GPU index|索引"):
        RunnerGpuIndexBinding("alloc-1", "gpu-a", "", "node-1", gpu_index)


@pytest.mark.parametrize(
    "bindings",
    (
        lambda: _bindings(allocation_ids=("alloc-x", "alloc-2")),
        lambda: _bindings(gpu_device_ids=("gpu-x", "gpu-b")),
        lambda: _bindings(node_uuid="node-x"),
        lambda: _bindings(allocation_ids=("alloc-2", "alloc-1"), gpu_device_ids=("gpu-b", "gpu-a")),
        lambda: _bindings(allocation_ids=("alloc-1",), gpu_device_ids=("gpu-a",), mig_slice_ids=("",), gpu_indices=(2,)),
        lambda: _bindings(allocation_ids=("alloc-1", "alloc-2", "alloc-3"), gpu_device_ids=("gpu-a", "gpu-b", "gpu-c"), mig_slice_ids=("", "", ""), gpu_indices=(2, 5, 8)),
        lambda: _bindings(gpu_indices=(2, 2)),
    ),
)
def test_v3_runner_envelope_rejects_binding_mismatch_order_count_and_duplicate_indices(bindings) -> None:
    """绑定与意图不匹配、数量不符、顺序错位或序号重复时被拒绝。"""

    with pytest.raises((TypeError, ValueError), match="binding|绑定|GPU|allocation|node|数量|顺序|重复"):
        _build(bindings=bindings())


@pytest.mark.parametrize("runner_kind", ("docker", "venv"))
def test_v3_runner_envelope_rejects_mig_for_current_runners(runner_kind: str) -> None:
    """当前 Runner 形态不接受 MIG 切片分配。"""

    with pytest.raises(ValueError, match="MIG"):
        _build(
            runner_kind=runner_kind,
            intent=_intent(runner_kind=runner_kind, mig_slice_ids=("mig-1", "")),
            bindings=_bindings(mig_slice_ids=("mig-1", "")),
        )


def test_v3_runner_envelope_rejects_job_identity_mismatch() -> None:
    """作业规格与意图的作业标识不一致时被拒绝。"""

    with pytest.raises(ValueError, match="job|任务|身份"):
        _build(job_spec=_job_spec(job_id="job-other"))


class _DictSubclass(dict):
    """字典子类，用于验证嵌套 JSON 值的精确类型校验。"""

    pass


class _ListSubclass(list):
    """列表子类，用于验证嵌套 JSON 值的精确类型校验。"""

    pass


@pytest.mark.parametrize(
    "env_spec",
    (
        {"bad": math.nan},
        {"bad": math.inf},
        {"bad": b"bytes"},
        {"bad": {1, 2}},
        {"bad": object()},
        {"bad": _StringSubclass("value")},
        {_StringSubclass("key"): "value"},
        _DictSubclass({"kind": "docker"}),
        {"bad": _ListSubclass([1, 2])},
        {1: "non-string-key"},
    ),
)
def test_v3_runner_envelope_rejects_non_exact_or_non_json_nested_values(env_spec: object) -> None:
    """非精确类型或非 JSON 可序列化的嵌套值被拒绝。"""

    job_spec = _job_spec(env_preset_version_spec=env_spec)
    with pytest.raises((TypeError, ValueError), match="JSON|env|key|类型|精确|有限"):
        _build(job_spec=job_spec)


def test_v3_runner_envelope_accepts_exact_tuple_json_sequences() -> None:
    """精确元组序列被规范化为 JSON 数组输出。"""

    envelope = _build(
        job_spec=_job_spec(
            env_preset_version_spec={"kind": "docker", "tuple": (1, "two", False)},
        )
    )
    assert envelope.to_event_payload()["job_spec"]["env_preset_version_spec"]["tuple"] == [
        1,
        "two",
        False,
    ]


@pytest.mark.parametrize(
    "env_spec",
    (
        {"too_deep": [[[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]]]},
        {"too_large": list(range(2049))},
        {"too_long": "x" * 16385},
    ),
)
def test_v3_runner_envelope_rejects_deep_large_or_long_json(env_spec: dict[str, object]) -> None:
    """超深、超大或超长的 JSON 结构被拒绝。"""

    with pytest.raises((TypeError, ValueError), match="JSON|depth|深度|容器|字符串|过长|节点"):
        _build(job_spec=_job_spec(env_preset_version_spec=env_spec))


def test_v3_runner_envelope_rejects_malformed_sdk_nested_dtos() -> None:
    """被篡改的密钥绑定与服务端点字段在信封层被拒绝。"""

    job_spec = _job_spec()
    bad_binding = SecretEnvBindingForRunner("TOKEN", "secret-1")
    object.__setattr__(bad_binding, "env_name", _StringSubclass("TOKEN"))
    object.__setattr__(job_spec, "secret_bindings", (bad_binding,))
    with pytest.raises((TypeError, ValueError), match="secret|binding|env|精确"):
        _build(job_spec=job_spec)

    bad_endpoint_job = _job_spec()
    endpoint = ServiceEndpointForRunner("web", "http", 8080, "/")
    object.__setattr__(endpoint, "container_port", True)
    object.__setattr__(bad_endpoint_job, "service_endpoints", (endpoint,))
    with pytest.raises((TypeError, ValueError), match="service|endpoint|port|端口|精确"):
        _build(job_spec=bad_endpoint_job)


def test_v3_runner_envelope_rejects_duplicate_env_secret_and_endpoint_facts() -> None:
    """环境变量、密钥引用与服务端点名称重复时被拒绝。"""

    env_job = _job_spec()
    object.__setattr__(env_job, "env_vars", (("A", "1"), ("A", "2")))
    with pytest.raises(ValueError, match="env|重复"):
        _build(job_spec=env_job)

    secret_job = _job_spec()
    object.__setattr__(secret_job, "secret_refs", ("secret-1", "secret-1"))
    with pytest.raises(ValueError, match="secret|重复"):
        _build(job_spec=secret_job)

    endpoint_job = _job_spec()
    object.__setattr__(
        endpoint_job,
        "service_endpoints",
        (
            ServiceEndpointForRunner("a", "http", 8000, "/a/"),
            ServiceEndpointForRunner("a", "http", 8001, "/b/"),
        ),
    )
    with pytest.raises(ValueError, match="service|endpoint|重复"):
        _build(job_spec=endpoint_job)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("project_id", "project with spaces"),
        ("entrypoint", " python"),
        ("working_dir", ""),
        ("timeout_seconds", True),
        ("timeout_seconds", 2**63),
        ("args", ["train.py"]),
        ("env_vars", (("A", object()),)),
        ("dataset_version_refs", [{"dataset_id": "one"}]),
        ("secret_refs", (" secret",)),
        ("code_repo_ref", {"snapshot_id": 1}),
    ),
)
def test_v3_runner_envelope_revalidates_all_job_spec_fields(field: str, value: object) -> None:
    """作业规格逐字段重新校验，篡改值不被信任。"""

    job_spec = _job_spec()
    object.__setattr__(job_spec, field, value)
    with pytest.raises((TypeError, ValueError)):
        _build(job_spec=job_spec)


def test_v3_runner_envelope_rejects_binding_tuple_shape_forgery() -> None:
    """绕过构造器伪造元组形状（长度或元素类型）的绑定被拒绝。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerGpuIndexBinding

    valid = _bindings()[0]
    forged_extra = tuple.__new__(RunnerGpuIndexBinding, (*tuple(valid), "extra"))
    forged_short = tuple.__new__(RunnerGpuIndexBinding, tuple(valid)[:-1])
    forged_bool = tuple.__new__(RunnerGpuIndexBinding, (*tuple(valid)[:-1], True))
    for forged in (forged_extra, forged_short, forged_bool):
        with pytest.raises((TypeError, ValueError, IndexError), match="binding|绑定|shape|字段|gpu_index|索引"):
            _build(bindings=(forged, _bindings()[1]))


def test_v3_runner_envelope_revalidates_its_tuple_shape_on_every_output() -> None:
    """信封自身元组形状被伪造时，每次输出都重新校验。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerDispatchEnvelope

    valid = _build()
    values = tuple(valid)
    malformed = (
        tuple.__new__(RunnerDispatchEnvelope, values[:-1]),
        tuple.__new__(RunnerDispatchEnvelope, (*values, "extra")),
        tuple.__new__(RunnerDispatchEnvelope, (*values[:2], True, *values[3:])),
        tuple.__new__(
            RunnerDispatchEnvelope,
            (*values[:7], (tuple.__new__(type(valid.bindings[0]), (*valid.bindings[0], "x")), valid.bindings[1]), *values[8:]),
        ),
    )
    for forged in malformed:
        with pytest.raises((TypeError, ValueError, IndexError), match="envelope|信封|shape|字段|version|版本|binding|绑定"):
            forged.to_event_payload()


def test_v3_runner_envelope_rejects_job_payload_replacement_under_stored_dispatch_id() -> None:
    """在既有摘要下替换作业规格载荷被拒绝。"""

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerDispatchEnvelope

    valid = _build()
    changed = _build(
        job_spec=_job_spec(
            repro_bundle={"seed": 8, "deterministic": True},
        )
    )
    forged = tuple.__new__(
        RunnerDispatchEnvelope,
        (*tuple(valid)[:9], tuple(changed)[9]),
    )

    with pytest.raises(ValueError, match="dispatch_id|载荷|job_spec|绑定事实"):
        forged.to_event_payload()


@pytest.mark.parametrize(
    ("field", "value"),
    (("project_id", "project-other"), ("job_version", 41)),
)
def test_v3_runner_envelope_rejects_raw_authoritative_intent_replacement(
    field: str,
    value: object,
) -> None:
    """替换原始意图中的项目或版本会暴露字段但拒绝输出载荷。"""

    from dataclasses import replace

    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerDispatchEnvelope

    valid = _build()
    raw = tuple(valid)
    forged_intent = replace(raw[8], **{field: value})
    forged = tuple.__new__(
        RunnerDispatchEnvelope,
        (*raw[:8], forged_intent, raw[9]),
    )

    exposed = forged.project_id if field == "project_id" else forged.job_version
    assert exposed == value
    with pytest.raises(ValueError, match="dispatch_id|job_spec|项目|intent|载荷"):
        forged.to_event_payload()


def test_v3_runner_envelope_import_and_source_boundary() -> None:
    """信封模块只导入 SDK 与本地纯模块，不含动态属性访问。"""

    source = SERVICE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = (
        "django",
        "repositories",
        "training_core",
        "training_runner",
        "runner_dispatch",
        "scheduler_tick\"",
        "workers",
        "events",
        "cache",
        "requests",
        "urllib",
        "socket",
    )
    assert not any(token in source for token in forbidden)
    assert "object.__setattr__" not in source
    assert "getattr(" not in source
    assert "setattr(" not in source
    assert "hasattr(" not in source
    assert "eval(" not in source
    assert "exec(" not in source
    assert "pickle" not in source

    imported = {
        (node.level, node.module)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert (0, "src.plugin_sdk.workload") in imported
    assert (1, "scheduler_tick_v3") in imported
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.Import)]


def test_v3_runner_envelope_passes_real_plugin_sandbox_scan() -> None:
    """整个插件目录通过真实沙箱静态扫描，无告警。"""

    import yaml

    manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    warnings = PluginSandbox().validate_plugin_code(
        str(PLUGIN_ROOT),
        get_manifest_permission_names(manifest),
    )
    assert warnings == []


# ---------------------------------------------------------------------------
# 提交人身份（submitted_by_user_id）契约与防篡改
# ---------------------------------------------------------------------------


def test_v3_job_spec_payload_carries_submitted_by_user_id() -> None:
    """job_spec payload 必须携带提交人；Runner 依赖它派生节点侧持久用户。"""
    envelope = _build(job_spec=_job_spec(submitted_by_user_id=42), actor_user_id=42)
    payload = envelope.to_event_payload()
    assert payload["job_spec"]["submitted_by_user_id"] == 42


def test_sdk_rejects_negative_submitted_by_user_id() -> None:
    """负数提交人在 SDK __post_init__ 即拒绝，到不了信封层。"""
    from src.plugin_sdk.workload import JobSpecForRunner

    with pytest.raises(ValueError, match="submitted_by_user_id"):
        _job_spec(submitted_by_user_id=-1)


def test_sdk_rejects_bool_submitted_by_user_id() -> None:
    """bool 是 int 子类，True 会悄悄变成提交人 1，必须显式拒绝。"""
    from src.plugin_sdk.workload import JobSpecForRunner

    with pytest.raises(ValueError, match="submitted_by_user_id"):
        _job_spec(submitted_by_user_id=True)


def test_v3_strict_job_spec_rejects_tampered_submitted_by() -> None:
    """_strict_job_spec 对越界提交人（伪造绕过 SDK 校验）也要拒绝。"""
    from backend.scheduler.services.scheduler_runner_envelope_v3 import _strict_job_spec

    job = _job_spec(submitted_by_user_id=42)
    # 直接构造绕过 __post_init__ 的非法值：信封层是最后防线，不能信任上游。
    object.__setattr__(job, "submitted_by_user_id", -5)
    with pytest.raises(ValueError, match="submitted_by_user_id"):
        _strict_job_spec(
            job,
            expected_job_id=job.job_id,
            expected_project_id=job.project_id,
            expected_runner_kind="docker",
        )


def test_v3_envelope_rejects_submitted_by_tampering_under_stored_dispatch_id() -> None:
    """改 job_spec 里的提交人会让 dispatch_id 失配——信封防篡改覆盖新字段。"""
    from backend.scheduler.services.scheduler_runner_envelope_v3 import RunnerDispatchEnvelope

    valid = _build(job_spec=_job_spec(submitted_by_user_id=42), actor_user_id=42)
    changed = _build(job_spec=_job_spec(submitted_by_user_id=99), actor_user_id=42)
    forged = tuple.__new__(
        RunnerDispatchEnvelope,
        (*tuple(valid)[:9], tuple(changed)[9]),
    )
    with pytest.raises(ValueError, match="dispatch_id|载荷|job_spec"):
        forged.to_event_payload()


def test_v3_job_from_payload_requires_submitted_by_field() -> None:
    """缺字段或未知字段都必须拒绝（精确字段集合校验）。"""
    from backend.scheduler.services.scheduler_runner_envelope_v3 import _job_from_payload

    envelope = _build(job_spec=_job_spec(submitted_by_user_id=7), actor_user_id=7)
    payload = envelope.to_event_payload()["job_spec"]
    missing = {k: v for k, v in payload.items() if k != "submitted_by_user_id"}
    with pytest.raises(ValueError, match="字段集合"):
        _job_from_payload(missing, expected_job_id=payload["job_id"])
