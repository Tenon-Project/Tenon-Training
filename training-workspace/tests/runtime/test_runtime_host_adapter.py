from __future__ import annotations

import pytest


def test_runtime_request_translates_nested_workspace_references():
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
    from backend.runtime_host import _runtime_request

    with pytest.raises(ValueError, match="duplicate Workspace resource identity"):
        _runtime_request(
            {
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "resource_id": "00000000-0000-0000-0000-000000000001",
            }
        )
