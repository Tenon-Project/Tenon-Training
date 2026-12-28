from __future__ import annotations

import json
from pathlib import Path

import pytest

from .browser_handoff import BrowserHandoff


def test_browser_phase_context_is_atomic_and_private(tmp_path):
    handoff = BrowserHandoff(tmp_path)

    context_path = handoff.publish(
        "gitea",
        {"gitea_url": "http://localhost/plugins/training/project/gitea"},
    )

    context = json.loads(context_path.read_text(encoding="utf-8"))
    assert context == {
        "phase": "gitea",
        "gitea_url": "http://localhost/plugins/training/project/gitea",
    }
    assert context_path.stat().st_mode & 0o077 == 0
    assert not (tmp_path / "context.json.tmp").exists()


def test_deletion_probe_compiles_and_reads_exact_terminal_records(tmp_path, monkeypatch, capsys):
    import json
    import sqlite3
    from .test_workspace_runtime_data_plane import _workspace_deletion_probe_command

    path = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE plugin_training_workspace_workspace (id TEXT, state TEXT);
            CREATE TABLE plugin_training_workspace_workspace_operation (id TEXT, state TEXT, error_code TEXT);
            CREATE TABLE plugin_training_core_storage_allocation (workspace_id TEXT, state TEXT);
            CREATE TABLE plugin_training_core_storage_usage_current (workspace_id TEXT, logical_bytes INTEGER, physical_bytes INTEGER, charged_logical_bytes INTEGER, allocation_id TEXT);
            INSERT INTO plugin_training_workspace_workspace VALUES ('workspaceid','deleted');
            INSERT INTO plugin_training_workspace_workspace_operation VALUES ('deleteid','succeeded','');
            INSERT INTO plugin_training_core_storage_allocation VALUES ('workspaceid','released'),('other','active');
            INSERT INTO plugin_training_core_storage_usage_current VALUES ('workspaceid',0,0,0,NULL);
        """)
    monkeypatch.setenv("SM_E2E_SQLITE_PATH", str(path))
    command = _workspace_deletion_probe_command(workspace_id="workspace-id", operation_id="delete-id")
    exec(compile(command, "<isolated-deletion-probe>", "exec"), {})
    assert json.loads(capsys.readouterr().out) == {
        "workspace": ["deleted"], "operation": ["succeeded", ""],
        "active_allocations": 0, "usage": [0, 0, 0, None],
    }


def test_stop_version_uses_persisted_usage_rows_instead_of_generation_gap() -> None:
    """未送达的测量代次不应计作数据库写入次数。"""
    from .test_workspace_runtime_data_plane import _count_workspace_usage_records

    assert _count_workspace_usage_records({'total': 1, 'generations': [5]}, first=3, last=5) == 1
    assert _count_workspace_usage_records({'total': 2, 'generations': [3, 5]}, first=3, last=5) == 2
    assert _count_workspace_usage_records({'total': 0, 'generations': []}, first=6, last=5) == 0


@pytest.mark.parametrize('usage', (
    {'total': 2, 'generations': [5]},
    {'total': 2, 'generations': [5, 5]},
    {'total': 1, 'generations': [3]},
    {'total': 1, 'generations': [True]},
    {'total': 1, 'generations': [6]},
))
def test_stop_version_rejects_invalid_usage_rows(usage: dict[str, object]) -> None:
    """拒绝缺行、重复、越界代次和布尔类型。"""
    from .test_workspace_runtime_data_plane import _count_workspace_usage_records

    with pytest.raises(RuntimeError, match='storage usage records differ'):
        _count_workspace_usage_records(usage, first=3, last=5)


def test_stop_receipt_and_persisted_facts_require_the_exact_operation() -> None:
    """受理快照和资源释放必须属于同一停止操作。"""
    from copy import deepcopy
    from .test_workspace_runtime_data_plane import _assert_stop_receipt, _assert_stop_persisted

    receipt: dict[str, object] = {'status': 1, 'data': {
        'workspace': {'id': 'workspace', 'project_id': 'project', 'state': 'stopping', 'desired_state': 'stopped', 'version': 8},
        'operation': {'id': 'stop', 'workspace_id': 'workspace', 'kind': 'stop', 'state': 'pending', 'expected_workspace_version': 7}}}
    _assert_stop_receipt(receipt, workspace_id='workspace', project_id='project', operation_id='stop', expected_version=7)
    with pytest.raises(RuntimeError, match='receipt differs'):
        _assert_stop_receipt(receipt, workspace_id='workspace', project_id='other', operation_id='stop', expected_version=7)
    with pytest.raises(RuntimeError, match='receipt differs'):
        _assert_stop_receipt(receipt, workspace_id='workspace', project_id='project', operation_id='other', expected_version=7)

    facts: dict[str, object] = {'operation': {'id': 'stop', 'workspace_id': 'workspace', 'kind': 'stop', 'state': 'succeeded',
        'expected_workspace_version': 7, 'error_code': '', 'result_json': {'runtime_absent': True, 'forced_with_unsaved_risk': False}},
        'reservation_count': 1, 'reservation_states': ['released'], 'binding_count': 1,
        'binding_states': [{'runtime_state': 'released', 'lease_id': None, 'runtime_operation_id': None}]}
    _assert_stop_persisted(facts, workspace_id='workspace', operation_id='stop', expected_version=7)
    for field, value in (('reservation_count', 0), ('reservation_states', ['active']),
                         ('binding_states', [{'runtime_state': 'released', 'lease_id': 'lease', 'runtime_operation_id': None}])):
        invalid = {**facts, field: value}
        with pytest.raises(RuntimeError, match='persisted facts differ'):
            _assert_stop_persisted(invalid, workspace_id='workspace', operation_id='stop', expected_version=7)
    for field, value in (('id', 'other'), ('state', 'running'), ('expected_workspace_version', True),
                         ('result_json', {'runtime_absent': False, 'forced_with_unsaved_risk': False})):
        invalid = deepcopy(facts)
        operation = invalid['operation']
        assert type(operation) is dict
        operation[field] = value
        with pytest.raises(RuntimeError, match='persisted facts differ'):
            _assert_stop_persisted(invalid, workspace_id='workspace', operation_id='stop', expected_version=7)


def test_browser_phase_context_rejects_unknown_phase(tmp_path):
    handoff = BrowserHandoff(tmp_path)

    with pytest.raises(ValueError, match="unsupported browser phase"):
        handoff.publish("unknown", {})


def test_browser_phase_context_supports_workspace_stop_acceptance(tmp_path):
    handoff = BrowserHandoff(tmp_path)

    context_path = handoff.publish("stopped", {"workspace_id": "workspace-1"})

    assert json.loads(context_path.read_text(encoding="utf-8")) == {
        "phase": "stopped",
        "workspace_id": "workspace-1",
    }


def test_browser_phase_context_replaces_the_previous_phase(tmp_path):
    handoff = BrowserHandoff(tmp_path)
    handoff.publish("gitea", {"project_id": "project-1"})

    context_path = handoff.publish("ide", {"workspace_id": "workspace-1"})

    assert json.loads(context_path.read_text(encoding="utf-8")) == {
        "phase": "ide",
        "workspace_id": "workspace-1",
    }


def test_browser_git_e2e_waits_for_the_remote_commit_after_the_local_marker():
    runtime_e2e = (
        Path(__file__).resolve().with_name("test_workspace_runtime_data_plane.py")
        .read_text(encoding="utf-8")
    )

    assert "def browser_commit_reaches_gitea() -> bool:" in runtime_e2e
    assert "label=\"browser Git push reaches Gitea\"" in runtime_e2e
    assert '("code-server logs", code_server_logs)' in runtime_e2e
    assert 'credential_source") == "user"' in runtime_e2e
    assert "我的 BYOK" in runtime_e2e


def test_gitea_browser_handoff_includes_the_ephemeral_panel_login_context():
    """The browser phase cannot perform no-prompt SSO without its per-run login."""
    runtime_e2e = (
        Path(__file__).resolve().with_name("test_workspace_runtime_data_plane.py")
        .read_text(encoding="utf-8")
    )

    gitea_start = runtime_e2e.index('"gitea",')
    gitea_end = runtime_e2e.index('gitea_sso_exchange_seen,', gitea_start)
    handoff = runtime_e2e[gitea_start:gitea_end]
    assert '"panel_username": panel_username' in handoff
    assert '"panel_password": panel_password' in handoff
    assert '"browser_task": (' in handoff


def test_redis_recovery_rechecks_the_stable_ingress_without_restarting_nginx():
    runtime_e2e = (
        Path(__file__).resolve().with_name("test_workspace_runtime_data_plane.py")
        .read_text(encoding="utf-8")
    )

    function_start = runtime_e2e.index("def refresh_public_panel_ingress")
    function_end = runtime_e2e.index("\n        start_agent_tunnel()", function_start)
    function_source = runtime_e2e[function_start:function_end]
    assert "_docker(\"restart\", nginx)" not in function_source
    assert "_public_status(" in function_source


def test_plugin_browser_e2e_has_no_external_playwright_entrypoint():
    """最终浏览器链只允许 Codex 内置浏览器，不保留 mock Playwright 回退。"""
    tests_root = Path(__file__).resolve().parents[1]
    forbidden = (
        tests_root / "frontend_playwright" / "playwright.config.ts",
        tests_root / "frontend_playwright" / "workspace-manager.spec.ts",
        tests_root / "e2e" / "code-server-runtime.spec.ts",
        tests_root / "e2e" / "code-server.playwright.config.ts",
        tests_root / "e2e" / "run_code_server_e2e.sh",
    )

    assert all(not path.exists() for path in forbidden)


def test_browser_git_e2e_refreshes_the_workspace_version_before_stop():
    runtime_e2e = (
        Path(__file__).resolve().with_name("test_workspace_runtime_data_plane.py")
        .read_text(encoding="utf-8")
    )

    refresh_label = "label=\"refresh Workspace version after browser Git flow\""
    assert refresh_label in runtime_e2e
    assert runtime_e2e.index(refresh_label) < runtime_e2e.index(
        'f"{workspace_path}/stop"'
    )
    assert "def _submit_workspace_stop_with_single_cas_retry(" in runtime_e2e
    assert 'f"workspace-stop-{suffix}-{attempt + 1}"' in runtime_e2e
    assert "Workspace stop exhausted its single CAS refresh retry" in runtime_e2e


def test_workspace_stop_retries_one_observed_cas_conflict_with_a_fresh_version():
    from .test_workspace_runtime_data_plane import (
        _submit_workspace_stop_with_single_cas_retry,
    )

    workspace_versions = iter((7, 8))
    requests = []

    def read_running_workspace():
        return {"version": next(workspace_versions)}

    def submit_stop(version, attempt):
        requests.append((version, attempt))
        if attempt == 0:
            return 409, {"code": "training_workspace.conflict"}
        return 202, {"data": {}}

    workspace, attempt = _submit_workspace_stop_with_single_cas_retry(
        read_running_workspace,
        submit_stop,
    )

    assert workspace == {"version": 8}
    assert attempt == 1
    assert requests == [(7, 0), (8, 1)]


def test_workspace_start_retries_one_observed_cas_conflict_with_a_fresh_version():
    from .test_workspace_runtime_data_plane import (
        _submit_workspace_start_with_single_cas_retry,
    )

    workspace_versions = iter((7, 8))
    requests = []

    def read_stopped_workspace():
        return {"version": next(workspace_versions)}

    def submit_start(version, attempt):
        requests.append((version, attempt))
        if attempt == 0:
            return 409, {"code": "training_workspace.conflict"}
        return 202, {"data": {}}

    workspace, attempt = _submit_workspace_start_with_single_cas_retry(
        read_stopped_workspace,
        submit_start,
    )

    assert workspace == {"version": 8}
    assert attempt == 1
    assert requests == [(7, 0), (8, 1)]


@pytest.mark.parametrize(
    "responses",
    [
        ((409, {"code": "training_workspace.conflict"}), (409, {"code": "training_workspace.conflict"})),
        ((500, {"code": "upstream_failed"}),),
    ],
)
def test_workspace_stop_does_not_hide_a_second_conflict_or_other_error(responses):
    from .test_workspace_runtime_data_plane import (
        _submit_workspace_stop_with_single_cas_retry,
    )

    workspace_versions = iter((7, 8))
    response_values = iter(responses)
    requests = []

    def read_running_workspace():
        return {"version": next(workspace_versions)}

    def submit_stop(version, attempt):
        requests.append((version, attempt))
        return next(response_values)

    with pytest.raises(RuntimeError, match="Workspace stop failed"):
        _submit_workspace_stop_with_single_cas_retry(
            read_running_workspace,
            submit_stop,
        )

    assert requests == ([(7, 0), (8, 1)] if len(responses) == 2 else [(7, 0)])


@pytest.mark.parametrize(
    "responses",
    [
        ((409, {"code": "training_workspace.conflict"}), (409, {"code": "training_workspace.conflict"})),
        ((500, {"code": "upstream_failed"}),),
    ],
)
def test_workspace_start_does_not_hide_a_second_conflict_or_other_error(responses):
    from .test_workspace_runtime_data_plane import (
        _submit_workspace_start_with_single_cas_retry,
    )

    workspace_versions = iter((7, 8))
    response_values = iter(responses)
    requests = []

    def read_stopped_workspace():
        return {"version": next(workspace_versions)}

    def submit_start(version, attempt):
        requests.append((version, attempt))
        return next(response_values)

    with pytest.raises(RuntimeError, match="Workspace start failed"):
        _submit_workspace_start_with_single_cas_retry(
            read_stopped_workspace,
            submit_start,
        )

    assert requests == ([(7, 0), (8, 1)] if len(responses) == 2 else [(7, 0)])


@pytest.mark.parametrize("asset_status", [200, 304])
def test_stopped_browser_accepts_validated_asset_cache(asset_status):
    from .browser_handoff import stopped_browser_requests_observed
    paths = dict(terminal="/ended", panel="/projects/p/workspaces",
                 asset="/static/WorkspaceManager.vue", listing="/admin/workspaces")
    def row(path, status=200, method="GET", referer="-"):
        return f'127.0.0.1 - - [28/Dec/2026:01:20:21 +0000] "{method} {path} HTTP/1.1" {status} 0 "{referer}" "Browser"\n'
    before = row("/earlier")
    post = row(paths["terminal"]+"?theme=dark") + row(paths["panel"]) + row(paths["asset"], asset_status) + row(paths["listing"])
    assert stopped_browser_requests_observed(before, before+post, **paths)
    assert not stopped_browser_requests_observed(before+post, before+post, **paths)
    assert not stopped_browser_requests_observed(before, post, **paths)
    for key in ("terminal", "panel", "listing"):
        invalid = "".join(row(path, 304 if name == key else 200) for name,path in paths.items())
        assert not stopped_browser_requests_observed(before, before+invalid, **paths)
    invalid = row(paths["terminal"]) + row(paths["panel"]) + row(paths["asset"], 404) + row(paths["listing"])
    assert not stopped_browser_requests_observed(before, before+invalid, **paths)
    only_referrer = row(paths["terminal"]) + row(paths["panel"]) + row("/unrelated", 200, referer=paths["asset"]) + row(paths["listing"])
    assert not stopped_browser_requests_observed(before, before+only_referrer, **paths)
    wrong_method = row(paths["terminal"]) + row(paths["panel"]) + row(paths["asset"], 200, method="POST") + row(paths["listing"])
    assert not stopped_browser_requests_observed(before, before+wrong_method, **paths)
