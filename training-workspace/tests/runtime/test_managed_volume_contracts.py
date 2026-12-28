"""校验托管卷契约的类型化约束：路径派生、几何上限、记录往返与身份一致性。

覆盖 ``ManagedVolumeLayout`` 的根目录安全性、``ManagedVolumeGeometry`` 的
冻结与上限校验、``ManagedVolumeRecord`` 的字段白名单与状态机校验，以及
helper 请求/结果往返与 ``require_matches`` 的身份、几何与设备一致性核对。
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest


WORKSPACE_ID = "123e4567-e89b-12d3-a456-426614174000"
VOLUME_ID = "123e4567-e89b-12d3-a456-426614174001"
MAINTENANCE_ID = "123e4567-e89b-12d3-a456-426614174002"


def _layout(tmp_path: Path):
    """基于给定临时目录派生一份托管卷目录布局。"""
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeLayout

    return ManagedVolumeLayout.from_data_root(tmp_path / "runtime")


def _record_json() -> dict[str, object]:
    """返回一条字段完整且合法的托管卷记录 JSON，供各用例按需篡改。"""
    return {
        "schema_version": 2,
        "format_version": "managed-volume.v1",
        "workspace_id": WORKSPACE_ID,
        "volume_id": VOLUME_ID,
        "image_name": f"{VOLUME_ID}.img",
        "mount_name": WORKSPACE_ID,
        "bytes_logical_limit": 64 * 1024**2,
        "inodes_logical_limit": 4096,
        "uid": 1000,
        "gid": 1000,
        "writer_epoch": 7,
        "loop_device": "/dev/loop7",
        "read_only": False,
        "state": "ready",
        "updated_at": 1_789_000_000,
    }


def _request_json(tmp_path: Path, *, action: str = "attach") -> dict[str, object]:
    """构造一条路径全部落在布局内的 helper 请求 JSON，可指定动作。"""
    layout = _layout(tmp_path)
    return {
        "schema_version": 2,
        "action": action,
        "maintenance_id": MAINTENANCE_ID,
        "data_root": str(layout.data_root),
        "workspace_id": WORKSPACE_ID,
        "volume_id": VOLUME_ID,
        "image_path": str(layout.image_root / f"{VOLUME_ID}.img"),
        "mount_path": str(layout.mount_root / WORKSPACE_ID),
        "bytes_logical_limit": 64 * 1024**2,
        "inodes_logical_limit": 4096,
        "uid": 1000,
        "gid": 1000,
        "loop_device": "",
        "read_only": False,
    }


def _result_json(tmp_path: Path, *, action: str = "attach") -> dict[str, object]:
    """构造与同参数请求身份一致的 helper 结果 JSON。"""
    request = _request_json(tmp_path, action=action)
    return {
        "schema_version": 2,
        "action": action,
        "maintenance_id": MAINTENANCE_ID,
        "workspace_id": WORKSPACE_ID,
        "volume_id": VOLUME_ID,
        "format_version": "managed-volume.v1",
        "image_path": request["image_path"],
        "mount_path": request["mount_path"],
        "bytes_logical_limit": request["bytes_logical_limit"],
        "inodes_logical_limit": request["inodes_logical_limit"],
        "loop_device": "/dev/loop7",
        "filesystem_uuid": VOLUME_ID,
        "state": "mounted",
    }


def test_layout_derives_every_runtime_path_from_one_root(tmp_path):
    """验证布局的全部子目录与各类路径派生方法都由单一数据根推导。"""
    layout = _layout(tmp_path)

    assert layout.image_root == tmp_path / "runtime" / "volume-images"
    assert layout.mount_root == tmp_path / "runtime" / "workspaces"
    assert layout.state_root == tmp_path / "runtime" / "state"
    assert layout.control_root == tmp_path / "runtime" / "control"
    assert layout.maintenance_root == tmp_path / "runtime" / "maintenance"
    assert layout.image_path(VOLUME_ID) == layout.image_root / f"{VOLUME_ID}.img"
    assert layout.mount_path(WORKSPACE_ID) == layout.mount_root / WORKSPACE_ID
    assert layout.state_path(WORKSPACE_ID) == layout.state_root / WORKSPACE_ID
    assert layout.maintenance_path(MAINTENANCE_ID) == (
        layout.maintenance_root / MAINTENANCE_ID
    )


def test_layout_rejects_relative_reserved_and_symlink_roots(tmp_path):
    """验证相对路径、系统保留根目录与符号链接根目录均被拒绝。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeLayout,
    )

    for root in (Path("relative"), Path("/"), Path("/srv"), Path("/var")):
        with pytest.raises(ManagedVolumeContractError, match="root"):
            ManagedVolumeLayout.from_data_root(root)

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ManagedVolumeContractError, match="symlink"):
        ManagedVolumeLayout.from_data_root(link)


def test_geometry_is_frozen_and_rejects_boolean_or_unbounded_limits():
    """验证几何对象不可变，且布尔值、零值与超上限的配额均被拒绝。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeGeometry,
    )

    geometry = ManagedVolumeGeometry(
        bytes_logical_limit=64 * 1024**2,
        inodes_logical_limit=4096,
    )
    with pytest.raises(FrozenInstanceError):
        geometry.bytes_logical_limit = 128 * 1024**2  # type: ignore[misc]

    for bytes_limit, inode_limit in (
        (True, 4096),
        (0, 4096),
        (64 * 1024**2 + 1, 4096),
        (64 * 1024**2, False),
        (64 * 1024**2, 0),
        (11 * 1024**4, 4096),
        (64 * 1024**2, 1_000_000_001),
    ):
        with pytest.raises(ManagedVolumeContractError, match="limit"):
            ManagedVolumeGeometry(
                bytes_logical_limit=bytes_limit,  # type: ignore[arg-type]
                inodes_logical_limit=inode_limit,  # type: ignore[arg-type]
            )


def test_record_round_trip_is_exact_and_rejects_unknown_fields():
    """验证记录序列化往返完全一致，且未知字段被拒绝。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeRecord,
    )

    value = _record_json()
    record = ManagedVolumeRecord.from_json(value)

    assert record.to_json() == value
    assert record.geometry.bytes_logical_limit == 64 * 1024**2
    assert record.geometry.inodes_logical_limit == 4096

    value["quota_backend"] = "xfs"
    with pytest.raises(ManagedVolumeContractError, match="unknown field"):
        ManagedVolumeRecord.from_json(value)


def test_record_rejects_the_retired_v1_hard_limit_schema():
    """验证已废弃的 schema_version 1 记录被拒绝，不再兼容旧硬上限格式。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeRecord,
    )

    value = _record_json()
    value["schema_version"] = 1

    with pytest.raises(ManagedVolumeContractError, match="schema_version"):
        ManagedVolumeRecord.from_json(value)


def test_ready_record_allows_docker_managed_volume_without_a_loop_device():
    """验证 ready 状态下 Docker 托管卷允许 loop 设备为空字符串。"""
    from workspace_runtime_agent.managed_volume_contracts import ManagedVolumeRecord

    value = _record_json()
    value["loop_device"] = ""

    record = ManagedVolumeRecord.from_json(value)

    assert record.state == "ready"
    assert record.writer_epoch == 7
    assert record.loop_device == ""


@pytest.mark.parametrize(
    ("field", "value", "message"),
    (
        ("workspace_id", "123E4567-E89B-12D3-A456-426614174000", "workspace_id"),
        ("volume_id", "not-a-uuid", "volume_id"),
        ("image_name", "../escape.img", "image_name"),
        ("mount_name", VOLUME_ID, "mount_name"),
        ("writer_epoch", -1, "writer_epoch"),
        ("loop_device", "/dev/sda", "loop_device"),
        ("state", "unknown", "state"),
        ("updated_at", True, "updated_at"),
    ),
)
def test_record_rejects_invalid_identity_state_and_device(field, value, message):
    """验证大写 UUID、非 UUID、路径穿越、挂载名不符、负纪元、非 loop 设备与未知状态均被拒绝。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeRecord,
    )

    payload = _record_json()
    payload[field] = value
    with pytest.raises(ManagedVolumeContractError, match=message):
        ManagedVolumeRecord.from_json(payload)


def test_helper_request_round_trip_rejects_path_escape_and_unknown_action(tmp_path):
    """验证 helper 请求往返一致，且镜像路径逃逸、未知动作与未知字段均被拒绝。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeHelperRequest,
    )

    payload = _request_json(tmp_path)
    request = ManagedVolumeHelperRequest.from_json(payload)
    assert request.to_json() == payload

    escaped = dict(payload, image_path=str(tmp_path / "escape.img"))
    with pytest.raises(ManagedVolumeContractError, match="image_path"):
        ManagedVolumeHelperRequest.from_json(escaped)

    invalid_action = dict(payload, action="resize")
    with pytest.raises(ManagedVolumeContractError, match="action"):
        ManagedVolumeHelperRequest.from_json(invalid_action)

    unknown = dict(payload, quota_backend="xfs")
    with pytest.raises(ManagedVolumeContractError, match="unknown field"):
        ManagedVolumeHelperRequest.from_json(unknown)


def test_helper_result_must_match_request_identity_and_geometry(tmp_path):
    """验证 helper 结果必须与请求的身份、几何及 loop 设备一致，否则核对失败。"""
    from workspace_runtime_agent.managed_volume_contracts import (
        ManagedVolumeContractError,
        ManagedVolumeHelperRequest,
        ManagedVolumeHelperResult,
    )

    request = ManagedVolumeHelperRequest.from_json(_request_json(tmp_path))
    payload = _result_json(tmp_path)
    result = ManagedVolumeHelperResult.from_json(payload)

    result.require_matches(request)
    assert result.to_json() == payload

    wrong_geometry = dict(payload, bytes_logical_limit=128 * 1024**2)
    with pytest.raises(ManagedVolumeContractError, match="geometry"):
        ManagedVolumeHelperResult.from_json(wrong_geometry).require_matches(request)

    wrong_maintenance = dict(payload, maintenance_id=VOLUME_ID)
    with pytest.raises(ManagedVolumeContractError, match="identity"):
        ManagedVolumeHelperResult.from_json(wrong_maintenance).require_matches(request)

    verify_request = ManagedVolumeHelperRequest.from_json(
        dict(_request_json(tmp_path), action="verify", loop_device="/dev/loop6")
    )
    verify_result = ManagedVolumeHelperResult.from_json(
        dict(
            _result_json(tmp_path),
            action="verify",
            state="verified",
            loop_device="/dev/loop7",
        )
    )
    with pytest.raises(ManagedVolumeContractError, match="loop"):
        verify_result.require_matches(verify_request)
