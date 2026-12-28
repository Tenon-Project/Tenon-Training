"""作业提交必须拒绝来自其他插件的工作区来源声明。"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from backend.exceptions import CrossPluginAuthzError
from backend.services import job_query
import training_core_test_factories as F


@pytest.mark.parametrize("with_workspace", [True, False])
def test_job_submit_rejects_workspace_provenance_from_other_plugin(
    monkeypatch: pytest.MonkeyPatch, with_workspace: bool,
) -> None:
    """验证 agent-core 调用 training.job.submit 时伪造 training-workspace 来源被 CrossPluginAuthzError 拒绝。"""
    import backend
    from src.plugin_sdk.system.users import CurrentUserProfile

    profile = CurrentUserProfile(user_id=81025, username='workspace-owner', real_name='', email='', avatar='', role_id=None, is_superuser=False)
    monkeypatch.setattr(backend, '_get_plugin', lambda: SimpleNamespace(
        ctx=SimpleNamespace(users=SimpleNamespace(get_current_profile=lambda *, identity_only=False: profile))))
    monkeypatch.setattr(
        job_query.SubmissionService,
        'submit',
        lambda _actor, _spec: pytest.fail('untrusted provenance must not submit'),
    )
    with F.sdk_call_context(
        caller_plugin_id='agent-core',
        callable_name='training.job.submit',
        actor_user_id=81025,
    ):
        with pytest.raises(CrossPluginAuthzError, match='training-workspace'):
            job_query.api_job_submit(
                {'user_id': 81025},
                project_id=str(uuid.uuid4()),
                workspace_id=str(uuid.uuid4()) if with_workspace else None,
                experiment_id=str(uuid.uuid4()),
                config={'entrypoint': 'python'} if with_workspace else {'code_snapshot_id': str(uuid.uuid4())},
            )
