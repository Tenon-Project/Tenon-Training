from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


MANAGED_VOLUME_FORMAT_VERSION = "managed-volume.v1"
MANAGED_VOLUME_SCHEMA_VERSION = 2

_ACTIONS = frozenset({"create", "attach", "inspect", "verify", "sync", "detach"})
_RECORD_STATES = frozenset(
    {
        "allocating",
        "formatted",
        "attached",
        "mounted",
        "ready",
        "detaching",
        "migrating",
        "deleting",
        "quarantined",
    }
)
_RESULT_STATES = {
    "create": frozenset({"formatted"}),
    "attach": frozenset({"mounted"}),
    "inspect": frozenset({"mounted", "detached"}),
    "verify": frozenset({"verified"}),
    "sync": frozenset({"synced"}),
    "detach": frozenset({"detached"}),
}
_LOOP_DEVICE = re.compile(r"^/dev/loop(?:0|[1-9][0-9]{0,8})$")


class ManagedVolumeContractError(ValueError):
    pass


def _record(
    value: object,
    *,
    fields: frozenset[str],
    name: str,
) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ManagedVolumeContractError(f"{name} must be an object")
    unknown = sorted(set(value) - fields)
    if unknown:
        raise ManagedVolumeContractError(f"{name} has unknown field: {unknown[0]}")
    missing = sorted(fields - set(value))
    if missing:
        raise ManagedVolumeContractError(f"{name} is missing field: {missing[0]}")
    return value


def _integer(
    value: object,
    *,
    field: str,
    minimum: int,
    maximum: int,
) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ManagedVolumeContractError(f"{field} is invalid")
    return value


def _text(value: object, *, field: str, maximum: int = 4096) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > maximum
        or value != value.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ManagedVolumeContractError(f"{field} is invalid")
    return value


def _canonical_uuid(value: object, *, field: str) -> str:
    text = _text(value, field=field, maximum=36)
    try:
        normalized = str(UUID(text))
    except ValueError as error:
        raise ManagedVolumeContractError(f"{field} is invalid") from error
    if normalized != text:
        raise ManagedVolumeContractError(f"{field} is invalid")
    return normalized


def _absolute_path(value: object, *, field: str) -> Path:
    text = _text(value, field=field)
    path = Path(text)
    if (
        not path.is_absolute()
        or any(part in {".", ".."} for part in path.parts)
        or "\x00" in text
    ):
        raise ManagedVolumeContractError(f"{field} is invalid")
    return path


def _loop_device(value: object, *, field: str, allow_empty: bool) -> str:
    if allow_empty and value == "":
        return ""
    text = _text(value, field=field, maximum=32)
    if _LOOP_DEVICE.fullmatch(text) is None:
        raise ManagedVolumeContractError(f"{field} is invalid")
    return text


@dataclass(frozen=True, slots=True)
class ManagedVolumeLayout:
    data_root: Path
    image_root: Path
    mount_root: Path
    state_root: Path
    control_root: Path
    maintenance_root: Path

    @classmethod
    def from_data_root(cls, root: Path) -> ManagedVolumeLayout:
        if not isinstance(root, Path):
            raise ManagedVolumeContractError("managed volume data root is invalid")
        if (
            not root.is_absolute()
            or root in {Path("/"), Path("/srv"), Path("/var")}
            or any(part in {".", ".."} for part in root.parts)
        ):
            raise ManagedVolumeContractError("managed volume data root is invalid")
        if root.is_symlink():
            raise ManagedVolumeContractError(
                "managed volume data root cannot be a symlink"
            )
        return cls(
            data_root=root,
            image_root=root / "volume-images",
            mount_root=root / "workspaces",
            state_root=root / "state",
            control_root=root / "control",
            maintenance_root=root / "maintenance",
        )

    def image_path(self, volume_id: str) -> Path:
        normalized = _canonical_uuid(volume_id, field="volume_id")
        return self.image_root / f"{normalized}.img"

    def mount_path(self, workspace_id: str) -> Path:
        normalized = _canonical_uuid(workspace_id, field="workspace_id")
        return self.mount_root / normalized

    def state_path(self, workspace_id: str) -> Path:
        normalized = _canonical_uuid(workspace_id, field="workspace_id")
        return self.state_root / normalized

    def maintenance_path(self, maintenance_id: str) -> Path:
        normalized = _canonical_uuid(maintenance_id, field="maintenance_id")
        return self.maintenance_root / normalized


@dataclass(frozen=True, slots=True)
class ManagedVolumeGeometry:
    bytes_logical_limit: int
    inodes_logical_limit: int

    def __post_init__(self) -> None:
        _integer(
            self.bytes_logical_limit,
            field="bytes logical limit",
            minimum=16 * 1024**2,
            maximum=10 * 1024**4,
        )
        if self.bytes_logical_limit % 4096:
            raise ManagedVolumeContractError("bytes logical limit is invalid")
        _integer(
            self.inodes_logical_limit,
            field="inodes logical limit",
            minimum=128,
            maximum=1_000_000_000,
        )


_RECORD_FIELDS = frozenset(
    {
        "schema_version",
        "format_version",
        "workspace_id",
        "volume_id",
        "image_name",
        "mount_name",
        "bytes_logical_limit",
        "inodes_logical_limit",
        "uid",
        "gid",
        "writer_epoch",
        "loop_device",
        "read_only",
        "state",
        "updated_at",
    }
)


@dataclass(frozen=True, slots=True)
class ManagedVolumeRecord:
    schema_version: int
    format_version: str
    workspace_id: str
    volume_id: str
    image_name: str
    mount_name: str
    bytes_logical_limit: int
    inodes_logical_limit: int
    uid: int
    gid: int
    writer_epoch: int
    loop_device: str
    read_only: bool
    state: str
    updated_at: int
    storage_backend: str = "legacy"

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeRecord:
        fields = _RECORD_FIELDS | ({"storage_backend"} if isinstance(value, dict) and "storage_backend" in value else set())
        payload = _record(value, fields=frozenset(fields), name="managed volume record")
        storage_backend = payload.get("storage_backend", "legacy")
        if storage_backend not in {"legacy", "zfs_dataset"}:
            raise ManagedVolumeContractError("storage_backend is invalid")
        if payload["schema_version"] != MANAGED_VOLUME_SCHEMA_VERSION:
            raise ManagedVolumeContractError("schema_version is invalid")
        if payload["format_version"] != MANAGED_VOLUME_FORMAT_VERSION:
            raise ManagedVolumeContractError("format_version is invalid")
        workspace_id = _canonical_uuid(payload["workspace_id"], field="workspace_id")
        volume_id = _canonical_uuid(payload["volume_id"], field="volume_id")
        image_name = _text(payload["image_name"], field="image_name", maximum=64)
        if image_name != f"{volume_id}.img":
            raise ManagedVolumeContractError("image_name is invalid")
        mount_name = _text(payload["mount_name"], field="mount_name", maximum=36)
        if mount_name != workspace_id:
            raise ManagedVolumeContractError("mount_name is invalid")
        geometry = ManagedVolumeGeometry(
            bytes_logical_limit=payload["bytes_logical_limit"],  # type: ignore[arg-type]
            inodes_logical_limit=payload["inodes_logical_limit"],  # type: ignore[arg-type]
        )
        uid = _integer(payload["uid"], field="uid", minimum=0, maximum=2**31 - 1)
        gid = _integer(payload["gid"], field="gid", minimum=0, maximum=2**31 - 1)
        writer_epoch = _integer(
            payload["writer_epoch"],
            field="writer_epoch",
            minimum=0,
            maximum=2**63 - 1,
        )
        loop_device = _loop_device(
            payload["loop_device"], field="loop_device", allow_empty=True
        )
        read_only = payload["read_only"]
        if not isinstance(read_only, bool):
            raise ManagedVolumeContractError("read_only is invalid")
        state = _text(payload["state"], field="state", maximum=32)
        if state not in _RECORD_STATES:
            raise ManagedVolumeContractError("state is invalid")
        if state == "ready" and writer_epoch < 1:
            raise ManagedVolumeContractError("ready state binding is invalid")
        if state == "ready" and read_only:
            raise ManagedVolumeContractError("ready state mode is invalid")
        if storage_backend == "zfs_dataset" and loop_device:
            raise ManagedVolumeContractError("dataset record cannot have a loop device")
        if not loop_device and read_only and storage_backend != "zfs_dataset":
            raise ManagedVolumeContractError("detached state mode is invalid")
        updated_at = _integer(
            payload["updated_at"],
            field="updated_at",
            minimum=0,
            maximum=2**63 - 1,
        )
        return cls(
            schema_version=MANAGED_VOLUME_SCHEMA_VERSION,
            format_version=MANAGED_VOLUME_FORMAT_VERSION,
            workspace_id=workspace_id,
            volume_id=volume_id,
            image_name=image_name,
            mount_name=mount_name,
            bytes_logical_limit=geometry.bytes_logical_limit,
            inodes_logical_limit=geometry.inodes_logical_limit,
            uid=uid,
            gid=gid,
            writer_epoch=writer_epoch,
            loop_device=loop_device,
            read_only=read_only,
            state=state,
            updated_at=updated_at,
            storage_backend=storage_backend,
        )

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "format_version": self.format_version,
            "workspace_id": self.workspace_id,
            "volume_id": self.volume_id,
            "image_name": self.image_name,
            "mount_name": self.mount_name,
            "bytes_logical_limit": self.bytes_logical_limit,
            "inodes_logical_limit": self.inodes_logical_limit,
            "uid": self.uid,
            "gid": self.gid,
            "writer_epoch": self.writer_epoch,
            "loop_device": self.loop_device,
            "read_only": self.read_only,
            "state": self.state,
            "updated_at": self.updated_at,
            **({"storage_backend": self.storage_backend} if self.storage_backend != "legacy" else {}),
        }


_REQUEST_FIELDS = frozenset(
    {
        "schema_version",
        "action",
        "maintenance_id",
        "data_root",
        "workspace_id",
        "volume_id",
        "image_path",
        "mount_path",
        "bytes_logical_limit",
        "inodes_logical_limit",
        "uid",
        "gid",
        "loop_device",
        "read_only",
    }
)


@dataclass(frozen=True, slots=True)
class ManagedVolumeHelperRequest:
    schema_version: int
    action: str
    maintenance_id: str
    data_root: str
    workspace_id: str
    volume_id: str
    image_path: str
    mount_path: str
    bytes_logical_limit: int
    inodes_logical_limit: int
    uid: int
    gid: int
    loop_device: str
    read_only: bool

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeHelperRequest:
        payload = _record(value, fields=_REQUEST_FIELDS, name="managed volume request")
        if payload["schema_version"] != MANAGED_VOLUME_SCHEMA_VERSION:
            raise ManagedVolumeContractError("schema_version is invalid")
        action = _text(payload["action"], field="action", maximum=16)
        if action not in _ACTIONS:
            raise ManagedVolumeContractError("action is invalid")
        maintenance_id = _canonical_uuid(
            payload["maintenance_id"], field="maintenance_id"
        )
        data_root = _absolute_path(payload["data_root"], field="data_root")
        layout = ManagedVolumeLayout.from_data_root(data_root)
        workspace_id = _canonical_uuid(payload["workspace_id"], field="workspace_id")
        volume_id = _canonical_uuid(payload["volume_id"], field="volume_id")
        image_path = _absolute_path(payload["image_path"], field="image_path")
        if image_path != layout.image_path(volume_id):
            raise ManagedVolumeContractError("image_path is invalid")
        mount_path = _absolute_path(payload["mount_path"], field="mount_path")
        if mount_path != layout.mount_path(workspace_id):
            raise ManagedVolumeContractError("mount_path is invalid")
        geometry = ManagedVolumeGeometry(
            bytes_logical_limit=payload["bytes_logical_limit"],  # type: ignore[arg-type]
            inodes_logical_limit=payload["inodes_logical_limit"],  # type: ignore[arg-type]
        )
        uid = _integer(payload["uid"], field="uid", minimum=0, maximum=2**31 - 1)
        gid = _integer(payload["gid"], field="gid", minimum=0, maximum=2**31 - 1)
        loop_device = _loop_device(
            payload["loop_device"], field="loop_device", allow_empty=True
        )
        if action in {"verify", "sync", "detach"} and not loop_device:
            raise ManagedVolumeContractError("loop_device is required")
        read_only = payload["read_only"]
        if not isinstance(read_only, bool):
            raise ManagedVolumeContractError("read_only is invalid")
        return cls(
            schema_version=MANAGED_VOLUME_SCHEMA_VERSION,
            action=action,
            maintenance_id=maintenance_id,
            data_root=str(data_root),
            workspace_id=workspace_id,
            volume_id=volume_id,
            image_path=str(image_path),
            mount_path=str(mount_path),
            bytes_logical_limit=geometry.bytes_logical_limit,
            inodes_logical_limit=geometry.inodes_logical_limit,
            uid=uid,
            gid=gid,
            loop_device=loop_device,
            read_only=read_only,
        )

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "action": self.action,
            "maintenance_id": self.maintenance_id,
            "data_root": self.data_root,
            "workspace_id": self.workspace_id,
            "volume_id": self.volume_id,
            "image_path": self.image_path,
            "mount_path": self.mount_path,
            "bytes_logical_limit": self.bytes_logical_limit,
            "inodes_logical_limit": self.inodes_logical_limit,
            "uid": self.uid,
            "gid": self.gid,
            "loop_device": self.loop_device,
            "read_only": self.read_only,
        }


_RESULT_FIELDS = frozenset(
    {
        "schema_version",
        "action",
        "maintenance_id",
        "workspace_id",
        "volume_id",
        "format_version",
        "image_path",
        "mount_path",
        "bytes_logical_limit",
        "inodes_logical_limit",
        "loop_device",
        "filesystem_uuid",
        "state",
    }
)


@dataclass(frozen=True, slots=True)
class ManagedVolumeHelperResult:
    schema_version: int
    action: str
    maintenance_id: str
    workspace_id: str
    volume_id: str
    format_version: str
    image_path: str
    mount_path: str
    bytes_logical_limit: int
    inodes_logical_limit: int
    loop_device: str
    filesystem_uuid: str
    state: str

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeHelperResult:
        payload = _record(value, fields=_RESULT_FIELDS, name="managed volume result")
        if payload["schema_version"] != MANAGED_VOLUME_SCHEMA_VERSION:
            raise ManagedVolumeContractError("schema_version is invalid")
        action = _text(payload["action"], field="action", maximum=16)
        if action not in _ACTIONS:
            raise ManagedVolumeContractError("action is invalid")
        maintenance_id = _canonical_uuid(
            payload["maintenance_id"], field="maintenance_id"
        )
        workspace_id = _canonical_uuid(payload["workspace_id"], field="workspace_id")
        volume_id = _canonical_uuid(payload["volume_id"], field="volume_id")
        if payload["format_version"] != MANAGED_VOLUME_FORMAT_VERSION:
            raise ManagedVolumeContractError("format_version is invalid")
        image_path = _absolute_path(payload["image_path"], field="image_path")
        mount_path = _absolute_path(payload["mount_path"], field="mount_path")
        geometry = ManagedVolumeGeometry(
            bytes_logical_limit=payload["bytes_logical_limit"],  # type: ignore[arg-type]
            inodes_logical_limit=payload["inodes_logical_limit"],  # type: ignore[arg-type]
        )
        loop_device = _loop_device(
            payload["loop_device"], field="loop_device", allow_empty=True
        )
        filesystem_uuid = _canonical_uuid(
            payload["filesystem_uuid"], field="filesystem_uuid"
        )
        if filesystem_uuid != volume_id:
            raise ManagedVolumeContractError("filesystem_uuid identity is invalid")
        state = _text(payload["state"], field="state", maximum=32)
        if state not in _RESULT_STATES[action]:
            raise ManagedVolumeContractError("state is invalid for action")
        if action in {"attach", "verify", "sync"} and not loop_device:
            raise ManagedVolumeContractError("loop_device is required")
        if action == "inspect" and (state == "mounted") != bool(loop_device):
            raise ManagedVolumeContractError("inspect loop state is invalid")
        return cls(
            schema_version=MANAGED_VOLUME_SCHEMA_VERSION,
            action=action,
            maintenance_id=maintenance_id,
            workspace_id=workspace_id,
            volume_id=volume_id,
            format_version=MANAGED_VOLUME_FORMAT_VERSION,
            image_path=str(image_path),
            mount_path=str(mount_path),
            bytes_logical_limit=geometry.bytes_logical_limit,
            inodes_logical_limit=geometry.inodes_logical_limit,
            loop_device=loop_device,
            filesystem_uuid=filesystem_uuid,
            state=state,
        )

    def require_matches(self, request: ManagedVolumeHelperRequest) -> None:
        if not isinstance(request, ManagedVolumeHelperRequest):
            raise TypeError("request must be ManagedVolumeHelperRequest")
        if (
            self.action != request.action
            or self.maintenance_id != request.maintenance_id
            or self.workspace_id != request.workspace_id
            or self.volume_id != request.volume_id
            or self.filesystem_uuid != request.volume_id
        ):
            raise ManagedVolumeContractError("managed volume result identity differs")
        if self.image_path != request.image_path or self.mount_path != request.mount_path:
            raise ManagedVolumeContractError("managed volume result path differs")
        if self.geometry != request.geometry:
            raise ManagedVolumeContractError("managed volume result geometry differs")
        if request.action in {"verify", "sync"} and (
            self.loop_device != request.loop_device
        ):
            raise ManagedVolumeContractError("managed volume result loop differs")
        if (
            request.action == "inspect"
            and request.loop_device
            and self.state == "mounted"
            and self.loop_device != request.loop_device
        ):
            raise ManagedVolumeContractError("managed volume result loop differs")

    def to_json(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "action": self.action,
            "maintenance_id": self.maintenance_id,
            "workspace_id": self.workspace_id,
            "volume_id": self.volume_id,
            "format_version": self.format_version,
            "image_path": self.image_path,
            "mount_path": self.mount_path,
            "bytes_logical_limit": self.bytes_logical_limit,
            "inodes_logical_limit": self.inodes_logical_limit,
            "loop_device": self.loop_device,
            "filesystem_uuid": self.filesystem_uuid,
            "state": self.state,
        }


__all__ = [
    "MANAGED_VOLUME_FORMAT_VERSION",
    "MANAGED_VOLUME_SCHEMA_VERSION",
    "ManagedVolumeContractError",
    "ManagedVolumeGeometry",
    "ManagedVolumeHelperRequest",
    "ManagedVolumeHelperResult",
    "ManagedVolumeLayout",
    "ManagedVolumeRecord",
]
