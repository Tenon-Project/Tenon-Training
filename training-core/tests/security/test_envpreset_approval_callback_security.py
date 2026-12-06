"""环境预设审批回调的安全边界测试。"""
from __future__ import annotations

import uuid

import pytest


pytestmark = pytest.mark.security


def _base_request() -> dict:
    return {
        "approval_id": str(uuid.uuid4()),
        "subject_type": "training.delete.envpreset",
        "subject_id": str(uuid.uuid4()),
        "requester_id": 1001,
        "decision": "approved",
        "pending_context": {
            "project_id": str(uuid.uuid4()),
            "preset_id": "",
        },
    }


def test_callback_rejects_unknown_context_fields_before_data_access():
    from backend.services.approval_callback import _parse_request

    request = _base_request()
    request["pending_context"]["preset_id"] = request["subject_id"]
    request["pending_context"]["unexpected"] = "cross-project"
    with pytest.raises(ValueError, match="未知字段"):
        _parse_request(request)


def test_callback_rejects_subject_context_mismatch_before_delete():
    from backend.services.approval_callback import _parse_request

    request = _base_request()
    request["pending_context"]["preset_id"] = str(uuid.uuid4())
    with pytest.raises(ValueError, match="审批对象与上下文不一致"):
        _parse_request(request)
