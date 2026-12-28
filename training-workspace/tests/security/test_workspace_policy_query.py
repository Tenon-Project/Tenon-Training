"""校验工作区策略更新接口在进入服务层前拒绝未知查询参数。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory


@pytest.mark.parametrize("query", ["unexpected=1", "expected_version=1", "unexpected=1&unexpected=2"])
def test_policy_unknown_queries_are_rejected_before_service(monkeypatch, query):
    """验证单个或重复的未知查询参数在到达策略服务前就返回校验错误。"""
    from backend.api import _helpers as helpers
    from backend.api.workspaces import update_workspace_policy

    monkeypatch.setattr(helpers, "access_service", lambda: pytest.fail("unknown query reached policy service"))
    request = RequestFactory().post(
        "/policy?" + query,
        json.dumps({
            "expected_version": 1, "idempotency_key": "policy-query-security",
            "idle_timeout_minutes": 90, "max_runtime_minutes": 720,
            "reason": "训练数据准备需要增加连续编辑时间。",
        }),
        content_type="application/json",
    )
    request.context = SimpleNamespace(principal=None)
    request.jwt_payload = SimpleNamespace(user_id=7, username="policy-user", is_superuser=False)
    response = update_workspace_policy(request, uuid4(), uuid4())
    assert response.status_code == 400
    assert json.loads(response.content)["status"] == 0
    assert json.loads(response.content)["code"] == "training_workspace.validation_error"
