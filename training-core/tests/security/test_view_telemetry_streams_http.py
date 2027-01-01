"""实验详情 / 项目详情 / 项目列表 SSE 实时流安全边界、ACL 复核与 Outbox 扇出测试。"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.apps.plugin.core.realtime_stream_policy import compile_effective_stream_policies

pytestmark = pytest.mark.unit

_TRAINING_CORE_ROOT = Path(__file__).resolve().parents[2]
if str(_TRAINING_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_TRAINING_CORE_ROOT))

_API_HELPERS = importlib.import_module("backend.api._helpers")
_API_EXPERIMENTS = importlib.import_module("backend.api.experiments")
_API_PROJECTS = importlib.import_module("backend.api.projects")
_DTOS = importlib.import_module("backend.dtos")
_VIEW_STREAM = importlib.import_module("backend.services.view_realtime_stream")


@pytest.fixture(autouse=True)
def _current_backend_modules():
    """与 conftest 保持同一运行时模块命名空间。"""
    global _API_HELPERS, _API_EXPERIMENTS, _API_PROJECTS, _DTOS, _VIEW_STREAM
    _API_HELPERS = importlib.import_module("backend.api._helpers")
    _API_EXPERIMENTS = importlib.import_module("backend.api.experiments")
    _API_PROJECTS = importlib.import_module("backend.api.projects")
    _VIEW_STREAM = importlib.import_module("backend.services.view_realtime_stream")
    _DTOS = SimpleNamespace(ActorContext=_VIEW_STREAM._assert_actor_authorized.__globals__["ActorContext"])
    yield

EXP_ID = "eaf33119-b775-4617-b4de-9a2e939059db"
PROJ_ID = "23631d4c-9a31-4891-ae51-71f553b22afa"


def _make_request(*, data=None, query=None):
    return SimpleNamespace(
        GET=dict(query or {}),
        data=data if data is not None else {},
        body=json.dumps(data).encode("utf-8") if data else b"",
        headers={},
    )


def test_host_matches_all_training_core_view_telemetry_streams():
    import yaml
    manifest = yaml.safe_load((_TRAINING_CORE_ROOT / "plugin.yaml").read_text())
    names = {rule["api"] for rule in manifest["stream_authorization"]}
    manifest["plugin_apis"] = [{"name": name} for name in names]
    policy = compile_effective_stream_policies("training-core", manifest,
        effective_permissions=frozenset({"plugin.realtime.publish", "plugin.api", "plugin.api:training-workspace.workspace.quota.snapshot"}),
        registered_api_names=frozenset(names))
    def match(path):
        result = policy.resolve(path)
        return None if result is None else (result.api_name, dict(result.api_kwargs))
    assert match(f"experiments/{EXP_ID}/telemetry") == (
        "training.experiment.telemetry.authorized",
        {"experiment_id": EXP_ID},
    )
    assert match(f"projects/{PROJ_ID}/telemetry") == (
        "training.project.telemetry.authorized",
        {"project_id": PROJ_ID},
    )
    assert match("users/42/projects-telemetry") == (
        "training.projects.telemetry.authorized",
        {"user_id": 42},
    )
    assert match("users/0/projects-telemetry") is None
    assert match("projects/not-a-uuid/telemetry") is None


def test_ticket_endpoints_reject_unknown_query_and_body_fields():
    actor = _DTOS.ActorContext(user_id=7, username="dev", is_superuser=False)

    for handler, args in (
        (_API_EXPERIMENTS.get_experiment_telemetry_stream_ticket, (EXP_ID,)),
        (_API_PROJECTS.get_project_telemetry_stream_ticket, (PROJ_ID,)),
        (_API_PROJECTS.get_projects_list_telemetry_stream_ticket, ()),
    ):
        with patch.object(_API_HELPERS, "require_actor", return_value=actor):
            resp_q = handler(_make_request(query={"extra": "1"}), *args)
            resp_b = handler(_make_request(data={"extra": 1}), *args)
        assert resp_q.status_code == 400
        assert resp_b.status_code == 400


def test_experiment_and_project_tickets_enforce_project_membership_idor():
    outsider = _DTOS.ActorContext(user_id=99, username="outsider", is_superuser=False)

    class FakeExpRepo:
        def __init__(self, _data):
            pass

        def get(self, _exp_id):
            return SimpleNamespace(id=EXP_ID, project_id=PROJ_ID, created_by_id=1)

    class FakeAccessRepo:
        def __init__(self, _data):
            pass

        def exists(self, _pid):
            return True

        def require_member(self, _pid, *, user_id):
            raise PermissionError("not a member")

    fake_plugin = SimpleNamespace(ctx=SimpleNamespace(data=object()))

    with (
        patch.object(_VIEW_STREAM, "_plugin", return_value=fake_plugin),
        patch.object(_VIEW_STREAM, "ExperimentRepository", FakeExpRepo),
        patch.object(_VIEW_STREAM, "ProjectAccessRepository", FakeAccessRepo),
        patch.object(_API_HELPERS, "require_actor", return_value=outsider),
    ):
        resp_exp = _API_EXPERIMENTS.get_experiment_telemetry_stream_ticket(_make_request(), EXP_ID)
        resp_proj = _API_PROJECTS.get_project_telemetry_stream_ticket(_make_request(), PROJ_ID)

    assert resp_exp.status_code == 403
    assert resp_proj.status_code == 403


def test_projects_list_live_acl_rejects_cross_user_subscription_and_non_system_caller():
    with patch.object(_VIEW_STREAM, "_current_caller_plugin_id", return_value="training-core"):
        assert _VIEW_STREAM.authorize_projects_list_telemetry_subscription(7) == {"allowed": False}
        assert _VIEW_STREAM.authorize_experiment_telemetry_subscription(EXP_ID) == {"allowed": False}
        assert _VIEW_STREAM.authorize_project_telemetry_subscription(PROJ_ID) == {"allowed": False}

    with (
        patch.object(_VIEW_STREAM, "_current_caller_plugin_id", return_value="system"),
        patch("src.plugin_sdk.runtime.get_actor_user_id", return_value=8),
    ):
        assert _VIEW_STREAM.authorize_projects_list_telemetry_subscription(7) == {"allowed": False}


@pytest.mark.parametrize("admin", [True, False])
def test_live_acl_uses_one_permission_read_and_rechecks_membership(admin):
    from unittest.mock import Mock
    from src.plugin_sdk.system.users import UserPermissionCheckResponse

    check = Mock(return_value=UserPermissionCheckResponse(True, admin))
    plugin = SimpleNamespace(ctx=SimpleNamespace(users=SimpleNamespace(check_permission=check), data=None))
    repo = Mock()
    repo.exists.return_value = True
    repo.require_member.side_effect = PermissionError
    with (
        patch.object(_VIEW_STREAM, "_current_caller_plugin_id", return_value="system"),
        patch("src.plugin_sdk.runtime.get_actor_user_id", return_value=7),
        patch.object(_VIEW_STREAM, "_plugin", return_value=plugin),
        patch.object(_VIEW_STREAM, "ProjectAccessRepository", return_value=repo),
        patch.object(_VIEW_STREAM, "_register_list_subscriber") as register,
    ):
        assert _VIEW_STREAM.authorize_projects_list_telemetry_subscription(7) == {"allowed": True}
        register.assert_called_once_with(7, is_superuser=admin)
        check.assert_called_once_with(user_id=7, permissions=("plugin.training-core.project.read",))
        assert _VIEW_STREAM.authorize_project_telemetry_subscription(PROJ_ID) == {"allowed": admin}
        assert repo.require_member.call_count == int(not admin)
        check.return_value = UserPermissionCheckResponse(False)
        assert _VIEW_STREAM.authorize_projects_list_telemetry_subscription(7) == {"allowed": False}
        assert register.call_count == 1


def test_outbox_view_fanout_isolates_non_member_project_list_subscribers():
    pushed: list[tuple[str, str, dict[str, object]]] = []
    shared_store: dict[str, object] = {}

    class FakeNamespace:
        def get(self, *, key):
            return shared_store.get(key.fields["scope"])

        def set(self, *, key, value, ttl_seconds=600):
            shared_store[key.fields["scope"]] = value

    class FakeCache:
        def namespace(self, _name):
            return FakeNamespace()

    class FakePlugin:
        ctx = SimpleNamespace(data=object(), cache=FakeCache())

        def host_push_realtime_event(self, stream_id, event_type, data):
            pushed.append((stream_id, event_type, dict(data)))

    class FakeAccessRepo:
        def __init__(self, _data):
            pass

        def member_ids(self, _pid, user_ids):
            return {10}.intersection(user_ids)

    _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()

    try:
        with (
            patch.object(_VIEW_STREAM, "_plugin", return_value=FakePlugin()),
            patch.object(_VIEW_STREAM, "ProjectAccessRepository", FakeAccessRepo),
        ):
            # 模拟 Web 进程注册订阅者到共享 Redis 缓存
            _VIEW_STREAM._register_list_subscriber(10, is_superuser=False)
            _VIEW_STREAM._register_list_subscriber(20, is_superuser=False)
            _VIEW_STREAM._register_list_subscriber(1, is_superuser=True)
            # 清空本地内存，模拟独立 run_worker 进程消费 Outbox
            _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()

            _VIEW_STREAM.publish_outbox_view_updates(
                "training.job.state_changed",
                {"job_id": "11111111-1111-4111-8111-111111111111", "experiment_id": EXP_ID, "project_id": PROJ_ID},
                project_id=PROJ_ID,
            )
            _VIEW_STREAM.publish_outbox_view_updates(
                "training.envpreset.version.created",
                {"project_id": PROJ_ID},
                project_id=PROJ_ID,
            )
            for event in ("requested", "ready", "failed"):
                _VIEW_STREAM.publish_outbox_view_updates(
                    f"training.env.wheelhouse.{event}", {"project_id": PROJ_ID},
                    project_id=PROJ_ID,
                )
            _VIEW_STREAM.publish_outbox_view_updates(
                "training.project.member.added",
                {"project_id": PROJ_ID},
                project_id=PROJ_ID,
            )
    finally:
        _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()

    stream_ids = [item[0] for item in pushed]
    assert f"experiments/{EXP_ID}/telemetry" in stream_ids
    assert f"projects/{PROJ_ID}/telemetry" in stream_ids
    assert "users/10/projects-telemetry" in stream_ids
    assert "users/1/projects-telemetry" in stream_ids
    assert "users/20/projects-telemetry" not in stream_ids
    project_kinds = [item[2]["kind"] for item in pushed if item[0] == f"projects/{PROJ_ID}/telemetry"]
    assert "jobs" in project_kinds
    assert project_kinds.count("env_presets") == 4
    assert "members" in project_kinds


def test_member_removed_outbox_still_notifies_removed_user_list_stream():
    pushed: list[tuple[str, str, dict[str, object]]] = []
    shared_store: dict[str, object] = {}

    class FakeNamespace:
        def get(self, *, key):
            return shared_store.get(key.fields["scope"])

        def set(self, *, key, value, ttl_seconds=600):
            shared_store[key.fields["scope"]] = value

    class FakeCache:
        def namespace(self, _name):
            return FakeNamespace()

    class FakePlugin:
        ctx = SimpleNamespace(data=object(), cache=FakeCache())

        def host_push_realtime_event(self, stream_id, event_type, data):
            pushed.append((stream_id, event_type, dict(data)))

    class FakeAccessRepo:
        def __init__(self, _data):
            pass

        def member_ids(self, _pid, user_ids):
            return {10}.intersection(user_ids)

    _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()
    try:
        with (
            patch.object(_VIEW_STREAM, "_plugin", return_value=FakePlugin()),
            patch.object(_VIEW_STREAM, "ProjectAccessRepository", FakeAccessRepo),
        ):
            _VIEW_STREAM._register_list_subscriber(10, is_superuser=False)
            _VIEW_STREAM._register_list_subscriber(20, is_superuser=False)
            _VIEW_STREAM._register_list_subscriber(30, is_superuser=False)
            _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()

            _VIEW_STREAM.publish_outbox_view_updates(
                "training.project.member.removed",
                {"project_id": PROJ_ID, "member_user_id": 20},
                project_id=PROJ_ID,
            )
    finally:
        _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()

    stream_ids = [item[0] for item in pushed]
    assert f"projects/{PROJ_ID}/telemetry" in stream_ids
    assert "users/10/projects-telemetry" in stream_ids
    assert "users/20/projects-telemetry" in stream_ids
    assert "users/30/projects-telemetry" not in stream_ids


def test_repopulate_on_sse_subscribe_after_shared_cache_loss():
    shared_store = {}
    writes = []
    class Namespace:
        def get(self, *, key):
            return shared_store.get(key.fields["scope"])
        def set(self, *, key, value, ttl_seconds):
            assert 0 < ttl_seconds <= 1800
            writes.append(key)
            shared_store[key.fields["scope"]] = value

    plugin = SimpleNamespace(ctx=SimpleNamespace(cache=SimpleNamespace(namespace=lambda name: Namespace())))
    _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()
    try:
        with patch.object(_VIEW_STREAM, "_plugin", return_value=plugin):
            _VIEW_STREAM._register_list_subscriber(10, is_superuser=True)
            _VIEW_STREAM._register_list_subscriber(20, is_superuser=False)
            assert set(_VIEW_STREAM._active_list_subscribers()) == {(10, True), (20, False)}
            for _ in range(10):
                _VIEW_STREAM._register_list_subscriber(10, is_superuser=True)
            assert len(writes) == 2
            _VIEW_STREAM._register_list_subscriber(10, is_superuser=False)
            assert len(writes) == 3
            assert set(_VIEW_STREAM._active_list_subscribers()) == {(10, False), (20, False)}
            shared_store.clear()
            assert _VIEW_STREAM._active_list_subscribers() == []
            # A subsequent subscription repopulates only its current identity.
            _VIEW_STREAM._register_list_subscriber(10, is_superuser=False)
            assert _VIEW_STREAM._active_list_subscribers() == [(10, False)]
    finally:
        _VIEW_STREAM._LOCAL_PROJECT_LIST_SUBSCRIBERS.clear()
