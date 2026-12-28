"""最终用户及管理员身份必须与宿主调用上下文一致。"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from src.plugin_sdk.system.users import CurrentUserProfile

import training_core_test_factories as F


def _identity(monkeypatch: pytest.MonkeyPatch, *, user_id: int | None,
              profile_id: int = 501, superuser: bool = False, caller: str = 'training-workspace') -> None:
    """提供独立的可信调用身份和精确宿主资料DTO。"""
    import backend
    from backend.services import _auth
    from src.plugin_sdk import runtime

    profile = CurrentUserProfile(user_id=profile_id, username='trusted-user', real_name='',
        email='', avatar='', role_id=None, is_superuser=superuser)
    plugin = SimpleNamespace(ctx=SimpleNamespace(users=SimpleNamespace(get_current_profile=lambda *, identity_only: profile)))
    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(runtime, 'get_actor_user_id', lambda default=None: user_id)
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: caller)


@pytest.mark.parametrize('superuser', (False, True))
def test_actor_privilege_and_name_come_only_from_host_profile(superuser: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """不采用调用方自报的管理员标志或用户名。"""
    from backend.services._auth import _coerce_actor

    _identity(monkeypatch, user_id=501, superuser=superuser)
    actor = _coerce_actor({'user_id': 501, 'username': 'claimed-user', 'is_superuser': not superuser})
    assert actor.user_id == 501 and actor.username == 'trusted-user'
    assert actor.is_superuser is superuser


@pytest.mark.parametrize('typed', (False, True))
@pytest.mark.parametrize('trusted_user', (None, 502))
def test_human_actor_requires_the_same_trusted_final_user(typed: bool, trusted_user: int | None,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """缺失或不匹配的最终用户不能借用载荷中的所有者ID。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _identity(monkeypatch, user_id=trusted_user, superuser=True)
    payload = ActorContext(501, is_superuser=True) if typed else {'user_id': 501, 'is_superuser': False}
    with pytest.raises(IDORError):
        _coerce_actor(payload)


def test_host_profile_identity_must_also_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """最终用户正确但资料属于其他人时仍拒绝。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _identity(monkeypatch, user_id=501, profile_id=502, superuser=True)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 501})


@pytest.mark.parametrize('payload', ({'user_id': True}, {'user_id': -1}, {'user_id': '501'},
    {'user_id': 501, 'role': 'super_admin'}, {'user_id': 501, '_is_service': True}))
def test_actor_payload_rejects_loose_types_and_unknown_fields(payload: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> None:
    """布尔、负数和未知字段不能构造已认证身份。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _identity(monkeypatch, user_id=501)
    with pytest.raises(IDORError):
        _coerce_actor(payload)


def test_internal_typed_actor_does_not_keep_service_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    """内部精确DTO只保留人类身份，不继承旧服务认证结果。"""
    from backend.dtos import ActorContext
    from backend.services._auth import _coerce_actor

    _identity(monkeypatch, user_id=None, caller='')
    actor = _coerce_actor(ActorContext(501, is_superuser=True, _is_service=True))
    assert actor.user_id == 501 and actor.is_superuser is True and actor._is_service is False


def test_service_actor_requires_trusted_approved_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务身份由实际调用插件限定，不受自报管理员权限影响。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor, _assert_actor_authorized

    _identity(monkeypatch, user_id=None, caller='training-scheduler')
    actor = _coerce_actor({'user_id': 0, 'is_superuser': True, 'service_caller_plugin_id': 'training-scheduler'})
    assert actor.is_superuser is False and _assert_actor_authorized(actor) is True
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 0, 'service_caller_plugin_id': 'unapproved'})


def test_observer_cannot_fall_back_to_human_on_write_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """禁止观察者的入口不能把其服务字符串当作普通登录身份。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor, _assert_actor_authorized

    _identity(monkeypatch, user_id=None, caller='training-agent-optimizer')
    actor = _coerce_actor({'user_id': 0, 'service_caller_plugin_id': 'training-agent-optimizer'})
    with pytest.raises(IDORError):
        _assert_actor_authorized(actor, allow_observer=False)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('typed', (False, True))
def test_cross_plugin_owner_impersonation_is_rejected(typed: bool) -> None:
    """真实插件数据调用中冒充项目所有者不能通过成员校验。"""
    from backend.dtos import ActorContext
    from backend.exceptions import IDORError
    from backend.services.job_query import api_project_get

    project = F.make_project(owner_user_id=7311)
    payload = ActorContext(7311, is_superuser=True) if typed else {'user_id': 7311, 'is_superuser': False}
    with F.sdk_call_context(caller_plugin_id='training-workspace', actor_user_id=7312):
        with pytest.raises(IDORError):
            api_project_get(payload, str(project.id))


@pytest.mark.django_db(transaction=True)
def test_anonymous_job_filter_keeps_its_explicit_empty_result_contract() -> None:
    """公开可见性过滤允许严格匿名请求，但只返回空列表。"""
    from backend.services.job_query import api_filter_visible_jobs

    assert api_filter_visible_jobs(None, [str(uuid4())]) == []
    assert api_filter_visible_jobs({'user_id': 0}, [str(uuid4())]) == []


def _background_identity(monkeypatch: pytest.MonkeyPatch, *, caller: str,
                         account_active: bool = True, account_id: int = 901) -> None:
    """把宿主资料桩替换为"按 user_id 查账号状态"的后台核对形态。"""
    import backend
    from backend.services import _auth
    from src.plugin_sdk import runtime

    status = SimpleNamespace(user_id=account_id, is_active=account_active, email='')
    users = SimpleNamespace(get_account_status=lambda *, user_id: status)
    plugin = SimpleNamespace(ctx=SimpleNamespace(users=users))
    monkeypatch.setattr(backend, '_get_plugin', lambda: plugin)
    # 后台 Worker 没有最终用户。
    monkeypatch.setattr(runtime, 'get_actor_user_id', lambda default=None: None)
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: caller)


def test_background_caller_cannot_supply_a_user_without_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    """后台路径无最终用户时，自报 user_id 不得被当作已认证人类身份。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _background_identity(monkeypatch, caller='training-cvat', account_id=901)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 901, 'is_superuser': True})


def test_background_caller_rejects_disabled_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """业务用户被停用时，后台路径同样拒绝。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _background_identity(monkeypatch, caller='training-cvat', account_active=False, account_id=901)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 901, 'is_superuser': False})


def test_background_caller_rejects_mismatched_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主返回的账号与请求 user_id 不一致时拒绝。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _background_identity(monkeypatch, caller='training-cvat', account_id=902)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 901, 'is_superuser': False})


@pytest.mark.parametrize('caller', (
    'totally-untrusted', 'training-workspace', 'training-agent-optimizer',
    'training-scheduler', 'agent-ops-module',
))
def test_background_identity_rejects_non_whitelisted_callers(
    caller: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非白名单插件不得在无最终用户时冒充任意活跃用户。

    这是 IDOR / 提权的关键边界：只要能调用本插件 plugin_api 就在后台冒充
    他人，就能横向读写任意用户的项目数据。
    """
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _background_identity(monkeypatch, caller=caller, account_id=901)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 901, 'is_superuser': False})


def test_no_caller_still_requires_matching_final_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有跨插件 caller 时，缺失最终用户仍必须拒绝（外部 HTTP 路径）。"""
    from backend.exceptions import IDORError
    from backend.services._auth import _coerce_actor

    _background_identity(monkeypatch, caller='', account_id=901)
    with pytest.raises(IDORError):
        _coerce_actor({'user_id': 901, 'is_superuser': False})
