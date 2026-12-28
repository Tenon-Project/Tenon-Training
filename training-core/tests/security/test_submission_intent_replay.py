"""终态提交重放的项目、用户及原始意图边界。"""
from copy import deepcopy

import pytest

from test_v3_submission_uow import _facts, _host, _write


@pytest.mark.parametrize('changed_scope', ('user', 'project'))
def test_terminal_submission_key_cannot_cross_owner_or_project(changed_scope):
    """验证终态提交的幂等键不能跨用户或跨项目重放（越权提交被拒绝且无副作用）。"""
    from backend.exceptions import IDORError
    from backend.repositories.submission import SubmissionUnitOfWork

    host = _host()
    project_id, _ = _facts(host)
    service = SubmissionUnitOfWork(host.context().data)
    service.submit(_write(project_id, key='owned-intent'))
    host.gateway.declared_v3_models['TrainingJob'].rows[0]['state'] = 'completed'
    before = {name: deepcopy(host.gateway.declared_v3_models[name].rows)
        for name in ('TrainingJob', 'Project', 'UserResourcePool', 'JobOutboxEvent')}
    attempted = _write(project_id, key='owned-intent', actor=8) if changed_scope == 'user' else _write(
        '00000000-0000-4000-8000-000000000099', key='owned-intent')
    with pytest.raises(IDORError):
        service.submit(attempted)
    assert all(host.gateway.declared_v3_models[name].rows == rows for name, rows in before.items())
