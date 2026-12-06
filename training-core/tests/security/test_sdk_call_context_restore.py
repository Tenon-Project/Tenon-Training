"""``sdk_call_context`` 对宿主共享上下文的还原契约。

``sdk_call_context`` 在传 ``current_user_profile`` 时会改写宿主进程级共享的
``PluginContext.users``。若不还原，后续任何走 ``host_get_user_summaries`` 的
宿主路径都会读到只剩 ``get_current_profile`` 的替身并以 HTTP 500 失败。

这里把四条退出路径与「无宿主分支」的边界行为固定下来，避免依赖用例执行顺序。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from src.plugin_sdk.system.users import CurrentUserProfile

pytestmark = pytest.mark.django_db(transaction=True)


def _profile() -> CurrentUserProfile:
    """构造一份最小可信用户资料。"""
    return CurrentUserProfile(
        user_id=7, username='restore-probe', real_name='', email='',
        avatar='', role_id=None, is_superuser=False,
    )


def _host_context():
    """返回宿主真实加载的 PluginContext，并断言它是共享对象。"""
    from src.apps.plugin.core.manager import plugin_manager

    adapter = plugin_manager.registry.get_plugin('training-core')
    assert adapter is not None, 'training-core 未被宿主加载'
    return adapter._bound_sdk_context()


def test_normal_exit_restores_host_users_port() -> None:
    """正常退出后宿主 users 端口回到原客户端。"""
    ctx = _host_context()
    original = ctx.users
    with F.sdk_call_context(caller_plugin_id='training-workspace', current_user_profile=_profile()):
        assert ctx.users is not original, '覆盖未生效'
    assert ctx.users is original


def test_body_exception_restores_host_users_port() -> None:
    """用例体内抛错后宿主 users 端口仍回到原客户端。"""
    ctx = _host_context()
    original = ctx.users
    with pytest.raises(RuntimeError):
        with F.sdk_call_context(caller_plugin_id='training-workspace', current_user_profile=_profile()):
            raise RuntimeError('body failure')
    assert ctx.users is original


def test_invocation_validation_failure_restores_host_users_port() -> None:
    """invocation 构造校验失败时同样不得留下残缺替身。

    这是最容易被漏掉的路径：校验发生在进入 ``with`` 之前，若替换逻辑不在
    ``try`` 内，抛错就会永久污染共享上下文。
    """
    ctx = _host_context()
    original = ctx.users
    with pytest.raises(TypeError):
        with F.sdk_call_context(
            caller_plugin_id='training-workspace',
            current_user_profile=_profile(),
            project_ids=['not-a-tuple'],
        ):
            pytest.fail('校验失败时不应进入用例体')
    assert ctx.users is original


def test_host_context_is_shared_across_calls() -> None:
    """连续两次调用都不改变宿主端口身份。"""
    ctx = _host_context()
    original = ctx.users
    for _ in range(2):
        with F.sdk_call_context(caller_plugin_id='training-workspace', current_user_profile=_profile()):
            pass
        assert ctx.users is original


def test_profile_override_without_host_context_does_not_require_existing_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """无宿主实例时，最小替身本没有 users 端口，覆盖后也不得抛 AttributeError。

    该分支的 ``SimpleNamespace`` 是每次调用新建的临时对象，不是进程级共享
    状态，退出后保留替身不影响任何后续用例；这里只保证覆盖动作本身不因
    「端口原本不存在」而失败。
    """
    import backend

    bare = SimpleNamespace(plugin_id='training-core')

    def _bare_plugin():
        return bare

    monkeypatch.setattr(backend, '_get_plugin', _bare_plugin)
    from src.apps.plugin.core.manager import plugin_manager

    monkeypatch.setattr(plugin_manager.registry, 'get_plugin', lambda _name: None)
    with F.sdk_call_context(caller_plugin_id='training-workspace', current_user_profile=_profile()) as ctx:
        assert ctx.users.get_current_profile() == _profile()
