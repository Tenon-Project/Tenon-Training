"""定向金丝雀与阻塞发布回滚安全，使用声明的仓库契约"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from test_v3_image_rollout import _admin, _host, _release, _template_row


def _scenario():
    """构建定向金丝雀回滚的测试场景"""
    from backend.repositories import WorkspaceImageRolloutRepository
    from backend.services.image_rollout import WorkspaceImageRolloutService

    host = _host()
    models = host.gateway.declared_v3_models
    old = str(uuid4())
    compatible, incompatible = str(uuid4()), str(uuid4())
    models["WorkspaceRuntimeTemplateVersion"].rows.append(_template_row(template_id=old, version=1, state="active"))
    workspace_ids = [str(uuid4()) for _ in range(4)]
    for index, workspace_id in enumerate(workspace_ids):
        models["Workspace"].rows.append({
            "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": index + 10,
            "name": f"workspace-{index}", "state": "running" if index == 2 else "stopped",
            "desired_state": "running" if index == 2 else "stopped",
            "runtime_template_version_id": old, "runtime_pool_id": incompatible if index == 3 else compatible,
            "resource_class": "cpu-small", "idle_timeout_seconds": 1800, "max_runtime_seconds": 43200,
            "volume_ref": f"workspace-volume://{workspace_id}", "storage_logical_bytes": 0, "deleted_at": None,
            "version": 1, "idempotency_key": f"targeted:{index}",
        })
        models["WorkspaceImageBinding"].rows.append({
            "id": str(uuid4()), "workspace_id": workspace_id, "current_template_id": old,
            "target_template_id": None, "state": "current", "current_config_schema_version": 1,
            "current_volume_schema_version": 1, "target_assigned_at": None, "upgrade_deadline": None,
            "last_error_code": "", "version": 1, "idempotency_key": f"targeted-binding:{index}",
        })

    def pools(_actor):
        return [
            {"id": pool, "name": "fixture", "target_kind": "dedicated_hosts", "storage_mode": "node_local",
             "architectures": [arch], "health": "healthy", "draining": False, "available": True}
            for pool, arch in ((compatible, "amd64"), (incompatible, "arm64"))
        ]

    service = WorkspaceImageRolloutService(
        WorkspaceImageRolloutRepository(host.context().data),
        verify_release=lambda _: _release(), list_runtime_pools=pools,
        now=lambda: datetime(2026, 7, 17, 1, tzinfo=timezone.utc),
    )
    draft = service.create_draft(_admin(), {"attestation": "signed"})["id"]
    return host, models, service, old, draft, workspace_ids


def _canary(service, old, draft, ids):
    """执行金丝雀转换的测试辅助函数"""
    return service.transition(_admin(), template_id=draft, target_state="canary", canary_percent=0,
                              rollback_target_id=old, block_reason="", workspace_ids=ids)


def test_exact_targeted_canary_cas_noop_replay_and_no_other_assignments():
    """验证精确定向金丝雀 CAS 无操作重放且无其他分配"""
    _, models, service, old, draft, ids = _scenario()
    rows = models["Workspace"].rows
    bindings = models["WorkspaceImageBinding"].rows
    before = deepcopy((rows, bindings))
    assert _canary(service, old, draft, [ids[0]])["rollout_state"] == "canary"
    assert bindings[0]["target_template_id"] == draft
    assert rows[0]["version"] == before[0][0]["version"] + 1
    assert rows[1:] == before[0][1:] and bindings[1:] == before[1][1:]
    after = deepcopy((rows, bindings))
    assert _canary(service, old, draft, [ids[0]])["rollout_state"] == "canary"
    assert (rows, bindings) == after


@pytest.mark.parametrize("bad", ["duplicate", "active", "wrong_arch", "missing"])
def test_invalid_explicit_cohort_is_atomic(bad):
    """验证无效显式队列是原子的"""
    from backend.exceptions import TrainingWorkspaceError
    host, models, service, old, draft, ids = _scenario()
    snapshot = deepcopy({key: models[key].rows for key in ("Workspace", "WorkspaceImageBinding", "WorkspaceRuntimeTemplateVersion")})
    selected = {"duplicate": [ids[0], ids[0]], "active": [ids[0], ids[2]],
                "wrong_arch": [ids[0], ids[3]], "missing": [ids[0], str(uuid4())]}[bad]
    with pytest.raises(TrainingWorkspaceError):
        _canary(service, old, draft, selected)
    assert {key: host.gateway.declared_v3_models[key].rows for key in snapshot} == snapshot


def test_stale_workspace_cas_rolls_back_release_and_prior_cohort_assignment(monkeypatch):
    """验证过期工作区 CAS 回滚发布和先前队列分配"""
    from backend.repositories import image_rollout
    from backend.exceptions import TrainingWorkspaceError

    host, models, service, old, draft, ids = _scenario()
    snapshot = deepcopy({key: models[key].rows for key in ("Workspace", "WorkspaceImageBinding", "WorkspaceRuntimeTemplateVersion")})
    normal_version = image_rollout._version
    second = sorted(ids[:2])[1]

    def stale_version(value, field):
        version = normal_version(value, field)
        return version + 1 if field == "workspace" and str(value.key.id) == second else version

    monkeypatch.setattr(image_rollout, "_version", stale_version)
    with pytest.raises(TrainingWorkspaceError):
        _canary(service, old, draft, ids[:2])
    assert {key: host.gateway.declared_v3_models[key].rows for key in snapshot} == snapshot


def test_block_clears_pending_current_stays_and_active_recovers_no_volume_mutation():
    """验证阻塞清除待处理、当前保持且活动恢复无卷变更"""
    _, models, service, old, draft, ids = _scenario()
    _canary(service, old, draft, [ids[0], ids[1]])
    service.resolve_for_start(ids[0])
    service.transition(_admin(), template_id=draft, target_state="active", canary_percent=0,
                       rollback_target_id=old, block_reason="")
    rows = models["Workspace"].rows
    rows[0]["state"] = "running"
    rows[0]["desired_state"] = "running"
    volumes = [row["volume_ref"] for row in rows]
    assert service.transition(_admin(), template_id=draft, target_state="blocked", canary_percent=0,
                              rollback_target_id=old, block_reason="security rollback")["rollout_state"] == "blocked"
    by_id = {row["id"]: row for row in models["WorkspaceRuntimeTemplateVersion"].rows}
    bindings = models["WorkspaceImageBinding"].rows
    assert by_id[old]["rollout_state"] == "active"
    assert rows[0]["state"] == "running" and rows[0]["runtime_template_version_id"] == draft
    assert bindings[0]["current_template_id"] == draft and bindings[0]["target_template_id"] == old
    assert bindings[1]["current_template_id"] == old and bindings[1]["target_template_id"] is None
    assert bindings[1]["state"] == "current"
    assert [row["volume_ref"] for row in rows] == volumes
    rows[0]["state"] = rows[0]["desired_state"] = "stopped"
    assert service.resolve_for_start(ids[0])["id"] == old
    assert rows[0]["runtime_template_version_id"] == old
    assert service.transition(_admin(), template_id=draft, target_state="blocked", canary_percent=0,
                              rollback_target_id=old, block_reason="security rollback")["rollout_state"] == "blocked"
