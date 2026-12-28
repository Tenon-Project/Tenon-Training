"""E60/E74/E91/E107/E120/E125/E126/E130/E131/E135/E145 后端缺口回归单元测试。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import uuid

import pytest
import training_core_test_factories as F

pytestmark = [pytest.mark.django_db(transaction=True)]


def test_e107_venv_node_cleanup_timeout_is_600():
    """验证 venv runner 节点 cleanup 动作超时为 600 秒（E107 回归）。"""
    plugin_json = (
        plugin_paths_for(__file__).root.parent
        / "training-runner-venv" / "node" / "plugin.json"
    )
    data = json.loads(plugin_json.read_text(encoding="utf-8"))
    cleanup = next(a for a in data["node_actions"] if a["name"] == "cleanup")
    assert cleanup["timeout_seconds"] == 600


def test_e60_isolation_account_unavailable_is_permanent_launch_failure():
    """验证隔离账户不可用归入永久启动失败，不再无限重试（E60 回归）。"""
    from backend.scheduler.services.scheduler_delivery_v3 import _PERMANENT_LAUNCH_FAILURES

    assert "RunnerIsolationAccountUnavailableError" in _PERMANENT_LAUNCH_FAILURES
    failure_type, reason = _PERMANENT_LAUNCH_FAILURES["RunnerIsolationAccountUnavailableError"]
    assert failure_type == "isolation_account_unavailable"
    assert "隔离账户" in reason


def test_e131_pipeline_job_spec_rejects_multiline_entrypoint():
    """验证流水线 entrypoint 拒绝多行/前后空白/制表符注入（E131 回归）。"""
    from backend.exceptions import ValidationError
    from backend.serializers import parse_pipeline_job_spec

    for bad in ("python train.py\necho done", " python train.py", "python train.py ", "python\ttrain.py"):
        with pytest.raises(ValidationError):
            parse_pipeline_job_spec({"entrypoint": bad})

    ok = parse_pipeline_job_spec({"entrypoint": "python train.py --epochs 1"})
    assert ok["entrypoint"] == "python train.py --epochs 1"


def test_e135_working_dir_roundtrip_across_adapter_and_venv_spec():
    """验证工作目录在调度器适配器与 venv 规格间往返归一且拒绝越界路径（E135 回归）。"""
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    import importlib.util
    import sys

    venv_spec_path = (
        plugin_paths_for(__file__).root.parent
        / "training-runner-venv" / "backend" / "services" / "venv_spec.py"
    )
    spec = importlib.util.spec_from_file_location("test_venv_spec_mod", venv_spec_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    job_id = str(uuid.uuid4())
    for raw, expected_venv in (
        ("", "workspace"),
        ("/", "workspace"),
        ("/workspace", "workspace"),
        ("/workspace/sub/dir", "workspace/sub/dir"),
        ("sub/dir", "workspace/sub/dir"),
        ("workspace/sub/dir", "workspace/sub/dir"),
    ):
        canonical = SchedulerHostAdapterV3._working_dir({"working_dir": raw})
        assert canonical.startswith("/")
        assert mod._safe_working_dir(job_id, canonical) == expected_venv

    for bad in ("/etc/passwd", "../secret", "/workspace/../etc"):
        with pytest.raises(ValueError):
            mod._safe_working_dir(job_id, bad)


def test_e74_e91_e60_scheduler_filters_nodes_by_venv_architecture_and_platform():
    """验证调度器按 venv 架构与平台过滤节点，不匹配时拒绝派发（E74/E91/E60 回归）。"""
    from src.plugin_sdk.system.nodes import NodeSummary
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.scheduler_host_adapter_v3 import SchedulerHostAdapterV3
    from backend.scheduler.services.scheduler_preparation_v3 import JobNotDispatchableError

    repo = SchedulerDataRepository(MagicMock())
    plugin = MagicMock()
    adapter = SchedulerHostAdapterV3(plugin, repo, call_training_core=lambda *_a, **_kw: None)
    catalog = {
        "node-x86-linux": NodeSummary("node-x86-linux", "x86", "online", architecture="amd64", os_family="Linux"),
        "node-arm-mac": NodeSummary("node-arm-mac", "mac", "online", architecture="arm64", os_family="Darwin"),
    }
    matched = adapter._filter_venv_compatible_nodes(
        ("node-x86-linux", "node-arm-mac"),
        catalog,
        {"kind": "venv", "architecture": "x86_64", "platform": "linux"},
    )
    assert matched == ("node-x86-linux",)

    with pytest.raises(JobNotDispatchableError, match="架构"):
        adapter._filter_venv_compatible_nodes(
            ("node-x86-linux",),
            catalog,
            {"kind": "venv", "architecture": "aarch64", "platform": "linux"},
        )

    with pytest.raises(JobNotDispatchableError, match="平台"):
        adapter._filter_venv_compatible_nodes(
            ("node-arm-mac",),
            catalog,
            {"kind": "venv", "architecture": "aarch64", "platform": "linux"},
        )


def test_e74_e91_wheelhouse_build_rejects_missing_or_any_architecture(monkeypatch):
    """验证 wheelhouse 构建拒绝缺失或 any 架构的环境预设（E74/E91 回归）。"""
    from backend.exceptions import ValidationError
    from backend.services import wheelhouse

    F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=9101)
    version = F.make_env_preset_version(
        project_id=project.id,
        created_by_id=9101,
        kind="venv",
        spec={"python_version": "3.11", "requirements_text": "numpy==1.26.4", "architecture": "any"},
    )
    with pytest.raises(ValidationError, match="架构"):
        wheelhouse.ensure_wheelhouse_build(F.actor(9101), env_preset_version_id=str(version.id))


def test_e125_legacy_model_migration_populates_object_key(monkeypatch):
    """验证旧版模型迁移补齐 object_key 且保留原对象路径（E125 回归）。"""
    from backend.repositories.model_version_migration import (
        LegacyModelVersionRecord,
        ModelVersionMigrationRepository,
    )

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=9102)
    experiment = F.make_experiment(project_id=project.id, created_by_id=9102)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=9102)
    job = F.get_model("TrainingJob").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        submitted_by_user_id=9102,
        env_preset_version_id=env.id,
        entrypoint="train.py",
        state="completed",
    )
    artifact = F.get_model("TrainingArtifact").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        job_id=job.id,
        name="weights/best.pt",
        artifact_type="model",
        object_key="plugin/training-core/weights/best.pt",
        size_bytes=128,
        sha256="a" * 64,
    )
    legacy = LegacyModelVersionRecord(
        id=str(uuid.uuid4()),
        project_id=str(project.id),
        job_id=str(job.id),
        artifact_id=str(artifact.id),
        version_name="v-migrated",
        metrics={},
        metadata={},
        dataset_version_ids=(),
        git_commit_sha="",
        env_preset_version_id=str(env.id),
        status="ready",
        approval_state="approved",
        created_by_user_id=9102,
    )
    repo = ModelVersionMigrationRepository(plugin.ctx.data)
    assert repo.migrate(legacy) == "migrated"
    migrated = F.get_model("RegisteredModelVersion").objects.get(source_model_version_id=legacy.id)
    assert migrated.object_key == "plugin/training-core/weights/best.pt"


def test_e126_probe_stored_object_status_and_list_artifacts(monkeypatch):
    """验证产物列表探测对象存储状态并标注 verified/missing（E126 回归）。"""
    from backend.services import artifacts

    F.bind_declared_worker_plugin(monkeypatch)
    project = F.make_project(owner_user_id=9103)
    experiment = F.make_experiment(project_id=project.id, created_by_id=9103)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=9103)
    job = F.get_model("TrainingJob").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        submitted_by_user_id=9103,
        env_preset_version_id=env.id,
        entrypoint="train.py",
        state="completed",
    )
    F.get_model("TrainingArtifact").objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=experiment.id, job_id=job.id,
        name="ok.pt", artifact_type="model", object_key="ok/key.pt", size_bytes=10, sha256="b" * 64,
    )
    F.get_model("TrainingArtifact").objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=experiment.id, job_id=job.id,
        name="gone.pt", artifact_type="model", object_key="missing/key.pt", size_bytes=10, sha256="c" * 64,
    )

    fake_storage = MagicMock()
    fake_storage.head.side_effect = lambda key: MagicMock(size_bytes=10) if key == "ok/key.pt" else None
    monkeypatch.setattr(artifacts, "_artifact_storage", lambda: fake_storage)

    listed = artifacts.list_artifacts(F.actor(9103), str(job.id))
    by_name = {item["name"]: item["object_status"] for item in listed}
    assert by_name == {"ok.pt": "verified", "gone.pt": "missing"}


def test_e145_hpo_completed_without_metric_fails_with_metric_missing_and_budget_maps_code(monkeypatch):
    """验证 HPO 无指标完成判 metric_missing、配额不足映射 budget 失败码（E145 回归）。"""
    from backend.exceptions import InsufficientProjectQuota
    from backend.services import hpo_controller
    from types import SimpleNamespace

    # 1) 无指标完成 -> failed + metric_missing（永不挂起）
    from backend.services.hpo_searchers import create_searcher

    study_id = str(uuid.uuid4())
    trial = SimpleNamespace(
        id="t-1", job_id="job-1", state="running", trial_no=1,
        params={"lr": 0.01}, rung=0,
    )
    study = SimpleNamespace(
        id=study_id, project_id="p-1", experiment_id="e-1", strategy="random",
        direction="minimize", max_trials=1, max_concurrent_trials=1,
        max_total_gpu_hours="10", search_space_json={"lr": {"type": "const", "val": 0.01}},
        job_template_json={"entrypoint": "train.py"}, asha_num_rungs=3, asha_divisor=4,
        asha_rung_interval=100, objective_metric="loss", created_by_user_id=1,
        state="running",
    )
    init_searcher = create_searcher(
        "random", max_trials=1, max_concurrent=1, num_rungs=3, divisor=4,
        rung_interval=100, direction="minimize", seed=1,
    )
    init_searcher.created_trials = 1
    updates = []

    class FakeRepo:
        def latest_snapshot(self, sid):
            return SimpleNamespace(snapshot_json=init_searcher.snapshot())
        def trials(self, sid, states=None):
            if states == ("pending",): return []
            return [trial]
        def job_state(self, jid): return "completed"
        def latest_observation(self, s, t): return None
        def update_trial(self, t, **kw):
            updates.append(kw)
            return SimpleNamespace(**{**t.__dict__, **kw})
        def budget_exceeded(self, s): return False
        def update_study(self, s, **kw): return s
        def next_trial_no(self, sid): return 2
        def create_trial(self, s, params, no):
            return SimpleNamespace(id=f"t-{no}", job_id=None, state="pending", trial_no=no, params=params, rung=0), False

    monkeypatch.setattr(hpo_controller, "repository", lambda: FakeRepo())
    hpo_controller.process_study_tick(study)
    assert any(u.get("state") == "failed" and u.get("failure_code") == "metric_missing" for u in updates)

    # 2) 项目配额不足 -> failure_code="budget"
    quota_updates = []

    class QuotaRepo:
        def trial(self, tid):
            return SimpleNamespace(id=tid, study_id=study.id, state="pending", job_id=None, params_json={}, params={})
        def update_trial(self, t, **kw):
            quota_updates.append(kw)
            return t

    fake_sub = MagicMock()
    fake_sub.prepare.side_effect = InsufficientProjectQuota(requested="10", remaining="0")
    monkeypatch.setattr(hpo_controller, "repository", lambda: QuotaRepo())
    monkeypatch.setattr(hpo_controller, "submission_service", lambda: fake_sub)
    monkeypatch.setattr(hpo_controller, "_complete_trial_gpu_request", lambda req, s: req)
    hpo_controller.submit_trial_job(
        study, SimpleNamespace(id="t-2", study_id=study.id, state="pending", job_id=None, params_json={}, params={}),
    )
    assert any(u.get("failure_code") == "budget" for u in quota_updates)


def test_e31_resubmit_import_resets_failed_job_in_place_and_enforces_state(monkeypatch):
    from backend.exceptions import Conflict, NotFound
    from backend.services import dataset_import

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    enqueued = []
    monkeypatch.setattr(plugin, "host_enqueue_task", lambda *a, **kw: enqueued.append((a, kw)))
    project = F.make_project(owner_user_id=9105)
    other_project = F.make_project(owner_user_id=9106)
    ds = F.get_model("Dataset").objects.create(
        id=uuid.uuid4(), project_id=project.id, name="custom-ds-name", archived=False,
    )
    failed_job = F.get_model("DatasetImportJob").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        dataset_id=ds.id,
        provider="hf",
        repo_id="org/original-repo",
        revision="main",
        state="failed",
        total_files=10,
        processed_files=3,
        total_bytes=100,
        error_message="network error",
        created_by_id=9105,
    )
    resubmitted = dataset_import.resubmit_import(
        F.actor(9105), project_id=str(project.id), job_id=str(failed_job.id),
    )
    assert resubmitted["id"] == str(failed_job.id)
    assert resubmitted["state"] == "queued"
    assert resubmitted["processed_files"] == 0
    assert len(enqueued) == 1
    assert enqueued[0][0][2]["dataset_name"] == "custom-ds-name"
    assert enqueued[0][0][2]["job_id"] == str(failed_job.id)

    # 正在排队且未卡死时拒绝重复重提
    with pytest.raises(Conflict):
        dataset_import.resubmit_import(
            F.actor(9105), project_id=str(project.id), job_id=str(failed_job.id),
        )
    # 跨项目 IDOR 拒绝
    with pytest.raises(NotFound):
        dataset_import.resubmit_import(
            F.actor(9106), project_id=str(other_project.id), job_id=str(failed_job.id),
        )


def test_e31_resubmit_import_http_validation_and_quota_enforcement(monkeypatch):
    import json as _json
    from django.test import RequestFactory
    from backend.api import dataset_import as import_api
    from backend.exceptions import InsufficientProjectQuota
    from backend.services import dataset as dataset_service, dataset_import

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    enqueued = []
    monkeypatch.setattr(plugin, "host_enqueue_task", lambda *a, **kw: enqueued.append((a, kw)))
    project = F.make_project(owner_user_id=9110)
    failed_job = F.get_model("DatasetImportJob").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        provider="hf",
        repo_id="org/quota-repo",
        revision="main",
        state="failed",
        total_files=5,
        processed_files=1,
        total_bytes=4096,
        error_message="boom",
        created_by_id=9110,
    )
    rf = RequestFactory()
    monkeypatch.setattr(
        import_api.H,
        "require_actor",
        lambda _req: F.actor(9110),
    )
    # 1. 未知 body 字段返回 400
    bad_body_req = rf.post(
        f"/projects/{project.id}/dataset-imports/{failed_job.id}/resubmit",
        data=_json.dumps({"dataset_name": "injected"}),
        content_type="application/json",
    )
    bad_body_req.data = {"dataset_name": "injected"}
    bad_body_resp = import_api.resubmit_import(bad_body_req, project.id, failed_job.id)
    assert bad_body_resp.status_code == 400
    # 2. 未知 query 参数返回 400
    bad_query_req = rf.post(
        f"/projects/{project.id}/dataset-imports/{failed_job.id}/resubmit?extra=1",
        data="{}",
        content_type="application/json",
    )
    bad_query_req.data = {}
    bad_query_resp = import_api.resubmit_import(bad_query_req, project.id, failed_job.id)
    assert bad_query_resp.status_code == 400
    # 3. 存储配额不足时拒绝重提且不改状态/不入队
    monkeypatch.setattr(
        dataset_service,
        "_assert_storage_quota",
        lambda *_a, **_kw: (_ for _ in ()).throw(InsufficientProjectQuota(requested=4096, remaining=0)),
    )
    with pytest.raises(InsufficientProjectQuota):
        dataset_import.resubmit_import(
            F.actor(9110), project_id=str(project.id), job_id=str(failed_job.id),
        )
    assert enqueued == []
    # 4. 放行配额后空对象 `{}` 正常 200
    monkeypatch.setattr(dataset_service, "_assert_storage_quota", lambda *_a, **_kw: None)
    ok_req = rf.post(
        f"/projects/{project.id}/dataset-imports/{failed_job.id}/resubmit",
        data="{}",
        content_type="application/json",
    )
    ok_req.data = {}
    ok_resp = import_api.resubmit_import(ok_req, project.id, failed_job.id)
    assert ok_resp.status_code == 200
    assert "resubmit_import" in import_api.__all__


def test_e146_timeline_extracts_dispatch_id_from_exec_handle_and_persists_uncertain_diagnosis(monkeypatch):
    from backend.services import timeline

    F.bind_declared_worker_plugin(monkeypatch)
    dispatch_id = "d" * 64
    project = F.make_project(owner_user_id=9112)
    exp = F.make_experiment(project_id=project.id, created_by_id=9112)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=9112)
    job = F.get_model("TrainingJob").objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=exp.id,
        env_preset_version_id=env.id,
        state="allocating",
        runner_kind="venv",
        runner_exec_handle=f"dispatch-{dispatch_id}",
        submitted_by_user_id=9112,
        gpu_request_json={"count": 1},
        entrypoint="train.py",
    )
    # 尚未发射 dispatch_committed 事件时也能从 runner_exec_handle 提取 dispatch_id
    assert timeline._latest_dispatch_id([], job=job) == dispatch_id

    timeline.record_dispatch_uncertain_diagnosis(
        job_id=str(job.id),
        project_id=str(project.id),
        dispatch_id=dispatch_id,
        reason="node rpc timeout after 30s Bearer leaked-jwt https://s3.local/x?X-Amz-Signature=deadbeef",
    )
    payload = timeline.job_timeline(F.actor(9112), str(job.id))
    assert payload["observability"]["dispatch_id"] == dispatch_id
    uncertain_diags = [d for d in payload["diagnostics"] if d["code"] == "dispatch_uncertain"]
    assert len(uncertain_diags) == 1
    assert "node rpc timeout after 30s" in uncertain_diags[0]["summary"]
    assert "leaked-jwt" not in uncertain_diags[0]["summary"]
    assert "deadbeef" not in uncertain_diags[0]["summary"]

    timeline.clear_dispatch_uncertain_diagnosis(str(job.id))
    payload_after = timeline.job_timeline(F.actor(9112), str(job.id))
    assert not any(d["code"] == "dispatch_uncertain" for d in payload_after["diagnostics"])
