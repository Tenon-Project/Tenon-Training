"""校验插件与宿主运行时控制面之间的身份与引用双向翻译。

请求方向把 workspace 身份与引用 host 化为 resource 形式，响应方向还原回
workspace 形式；重复身份被拒绝，往返翻译保持对称。
"""

from __future__ import annotations

import pytest


def test_runtime_request_translates_nested_workspace_references():
    """验证请求方向把嵌套的 workspace 身份、卷引用与密钥引用统一 host 化。"""
    from backend.runtime_host import _runtime_request

    request = _runtime_request(
        {
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "pool_id": "00000000-0000-0000-0000-000000000002",
            "spec": {
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "volume": {
                    "volume_ref": (
                        "workspace-volume://00000000-0000-0000-0000-000000000001"
                    ),
                },
                "secret_files": [
                    {
                        "secret_ref": (
                            "workspace-secret://capability/00000000-0000-0000-0000-000000000001"
                        )
                    }
                ],
            },
        }
    )

    assert request["resource_id"] == "00000000-0000-0000-0000-000000000001"
    assert "workspace_id" not in request
    assert request["spec"]["resource_id"] == request["resource_id"]
    assert request["spec"]["volume"]["volume_ref"].startswith(
        "resource-volume://"
    )
    assert request["spec"]["secret_files"][0]["secret_ref"].startswith(
        "plugin-secret://training-workspace/"
    )


def test_runtime_request_rejects_duplicate_identity():
    """验证同时给出 workspace_id 与 resource_id 的重复身份请求被拒绝。"""
    from backend.runtime_host import _runtime_request

    with pytest.raises(ValueError, match="duplicate Workspace resource identity"):
        _runtime_request(
            {
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "resource_id": "00000000-0000-0000-0000-000000000001",
            }
        )


def test_workspace_result_translates_host_references_back():
    """host 返回的 resource_* 身份应还原为插件侧 workspace_* 身份。

    验证 resource_id 被改写为 workspace_id，卷与恢复引用换回 workspace 前缀，
    其余业务字段（如 deleted）原样保留。
    """
    from backend.runtime_host import _workspace_result

    result = _workspace_result(
        {
            "resource_id": "00000000-0000-0000-0000-000000000001",
            "volume_ref": "resource-volume://00000000-0000-0000-0000-000000000001",
            "recovery_ref": (
                "resource-recovery://00000000-0000-0000-0000-000000000001/upgrade-v2"
            ),
            "deleted": True,
        }
    )

    assert result["workspace_id"] == "00000000-0000-0000-0000-000000000001"
    assert "resource_id" not in result
    assert result["volume_ref"].startswith("workspace-volume://")
    assert result["recovery_ref"].startswith("workspace-recovery://")
    assert result["deleted"] is True


def test_runtime_identity_round_trip_is_symmetric():
    """请求方向 host 化后再响应方向 workspace 化应还原原值。

    验证两个方向的翻译函数互为逆运算，四类引用字段全部无损往返。
    """
    from backend.runtime_identity import (
        to_host_runtime_identity,
        to_workspace_runtime_identity,
    )

    original = {
        "workspace_id": "00000000-0000-0000-0000-000000000001",
        "volume_ref": "workspace-volume://00000000-0000-0000-0000-000000000001",
        "recovery_ref": (
            "workspace-recovery://00000000-0000-0000-0000-000000000001/upgrade-v2"
        ),
        "secret_ref": "workspace-secret://capability/00000000-0000-0000-0000-000000000002",
    }

    host_form = to_host_runtime_identity(original)
    assert host_form["resource_id"] == original["workspace_id"]
    assert host_form["volume_ref"].startswith("resource-volume://")

    back = to_workspace_runtime_identity(host_form)
    assert back == original
