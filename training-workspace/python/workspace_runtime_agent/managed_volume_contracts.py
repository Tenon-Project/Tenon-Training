"""受管卷的宿主与隔离助手共享契约：目录布局、物理记录与请求/结果 DTO。

本模块只定义可被两侧同时导入的冻结数据契约与校验器，不执行任何挂载、格式化或
文件系统操作。所有入口都拒绝未知字段、非规范 UUID、越界数值与不安全路径。
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


# 落盘记录与助手消息的格式标识与 schema 版本。
MANAGED_VOLUME_FORMAT_VERSION = "managed-volume.v1"
MANAGED_VOLUME_SCHEMA_VERSION = 2

# 助手允许执行的六种动作。
_ACTIONS = frozenset({"create", "attach", "inspect", "verify", "sync", "detach"})
# 物理记录允许的全部状态。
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
# 每个动作被允许返回的结论状态集合。
_RESULT_STATES = {
    "create": frozenset({"formatted"}),
    "attach": frozenset({"mounted"}),
    "inspect": frozenset({"mounted", "detached"}),
    "verify": frozenset({"verified"}),
    "sync": frozenset({"synced"}),
    "detach": frozenset({"detached"}),
}
# 合法 loop 设备节点的形态：/dev/loop 后跟非零前导的十进制序号。
_LOOP_DEVICE = re.compile(r"^/dev/loop(?:0|[1-9][0-9]{0,8})$")


class ManagedVolumeContractError(ValueError):
    """契约校验失败时抛出的错误，错误消息只含字段名不含敏感取值。"""

    pass


def _record(
    value: object,
    *,
    fields: frozenset[str],
    name: str,
) -> Mapping[str, object]:
    """校验取值是字段集合完全吻合的对象，未知与缺失字段一律拒绝。

    Args:
        value: 待校验的原始取值。
        fields: 该对象允许出现的字段全集。
        name: 用于错误消息的对象名称。

    Returns:
        原样返回的字段映射。

    Raises:
        ManagedVolumeContractError: 取值不是对象、含未知字段或缺少必需字段。
    """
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
    """校验取值是落在闭区间内的真整数（显式排除 bool）。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        minimum: 允许的最小值。
        maximum: 允许的最大值。

    Returns:
        原样返回的整数。

    Raises:
        ManagedVolumeContractError: 取值是 bool、非整数或越界。
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ManagedVolumeContractError(f"{field} is invalid")
    return value


def _text(value: object, *, field: str, maximum: int = 4096) -> str:
    """校验取值是非空、无首尾空白、不含控制字符且不超长的字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        maximum: 允许的最大字符数。

    Returns:
        原样返回的字符串。

    Raises:
        ManagedVolumeContractError: 取值非字符串、为空、过长、含首尾空白或控制字符。
    """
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
    """校验取值是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        规范形式的小写 UUID 字符串。

    Raises:
        ManagedVolumeContractError: 取值不合规、无法解析，或不是规范写法。
    """
    text = _text(value, field=field, maximum=36)
    try:
        normalized = str(UUID(text))
    except ValueError as error:
        raise ManagedVolumeContractError(f"{field} is invalid") from error
    if normalized != text:
        raise ManagedVolumeContractError(f"{field} is invalid")
    return normalized


def _absolute_path(value: object, *, field: str) -> Path:
    """校验取值是不含 . 与 .. 路径段的绝对路径。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        解析出的 Path 对象。

    Raises:
        ManagedVolumeContractError: 取值不是文本、非绝对路径、含相对路径段或空字节。
    """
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
    """校验取值是合法 loop 设备节点，或在允许时为空串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        allow_empty: 是否允许空串表示「无 loop 设备」。

    Returns:
        原样返回的设备路径字符串。

    Raises:
        ManagedVolumeContractError: 取值不合规或形态不匹配。
    """
    if allow_empty and value == "":
        return ""
    text = _text(value, field=field, maximum=32)
    if _LOOP_DEVICE.fullmatch(text) is None:
        raise ManagedVolumeContractError(f"{field} is invalid")
    return text


@dataclass(frozen=True, slots=True)
class ManagedVolumeLayout:
    """受管卷在宿主上的固定目录布局。

    六个根目录都由 data_root 派生，命名不可配置，从而保证宿主与助手对同一条记录
    推导出完全一致的路径。
    """

    # 受管卷的总根目录，必须是非符号链接的绝对路径。
    data_root: Path
    # 存放 loop 后端镜像文件的目录。
    image_root: Path
    # 工作区挂载点的父目录。
    mount_root: Path
    # 存放每工作区状态与迁移日志的目录。
    state_root: Path
    # 存放控制器侧日志与锁的目录。
    control_root: Path
    # 存放维护任务工作目录的目录。
    maintenance_root: Path

    @classmethod
    def from_data_root(cls, root: Path) -> ManagedVolumeLayout:
        """由总根目录派生完整布局。

        Args:
            root: 受管卷总根目录。

        Returns:
            六个根目录均已确定的布局对象。

        Raises:
            ManagedVolumeContractError: 根目录不是 Path、不是绝对路径、属于系统级
                危险根、含相对路径段或本身是符号链接。
        """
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
        """返回该卷 ID 对应的 loop 镜像文件路径。

        Args:
            volume_id: 卷 UUID。

        Returns:
            <image_root>/<volume_id>.img。

        Raises:
            ManagedVolumeContractError: volume_id 不是规范 UUID。
        """
        normalized = _canonical_uuid(volume_id, field="volume_id")
        return self.image_root / f"{normalized}.img"

    def mount_path(self, workspace_id: str) -> Path:
        """返回该工作区的挂载点路径。

        Args:
            workspace_id: 工作区 UUID。

        Returns:
            <mount_root>/<workspace_id>。

        Raises:
            ManagedVolumeContractError: workspace_id 不是规范 UUID。
        """
        normalized = _canonical_uuid(workspace_id, field="workspace_id")
        return self.mount_root / normalized

    def state_path(self, workspace_id: str) -> Path:
        """返回该工作区状态目录的路径。

        Args:
            workspace_id: 工作区 UUID。

        Returns:
            <state_root>/<workspace_id>。

        Raises:
            ManagedVolumeContractError: workspace_id 不是规范 UUID。
        """
        normalized = _canonical_uuid(workspace_id, field="workspace_id")
        return self.state_root / normalized

    def maintenance_path(self, maintenance_id: str) -> Path:
        """返回该维护任务工作目录的路径。

        Args:
            maintenance_id: 维护任务 UUID。

        Returns:
            <maintenance_root>/<maintenance_id>。

        Raises:
            ManagedVolumeContractError: maintenance_id 不是规范 UUID。
        """
        normalized = _canonical_uuid(maintenance_id, field="maintenance_id")
        return self.maintenance_root / normalized


@dataclass(frozen=True, slots=True)
class ManagedVolumeGeometry:
    """卷的逻辑容量约束：字节上限与 inode 上限。

    两项都在构造时校验，因此任何已构造成功的实例都保证形态合法。
    """

    # 逻辑字节上限，必须是 4096 的整数倍。
    bytes_logical_limit: int
    # 逻辑 inode 上限。
    inodes_logical_limit: int

    def __post_init__(self) -> None:
        """校验两项上限的取值区间与对齐要求。

        Raises:
            ManagedVolumeContractError: 字节上限越界、非 4096 整数倍，或 inode
                上限越界。
        """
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


# 物理记录允许落盘的字段全集。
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
    """单个受管卷的宿主本地物理记录。

    记录由宿主写入状态目录，是「哪个工作区、用哪个后端、挂在哪儿」的唯一事实来源。
    from_json 会把全部一致性约束（命名派生关系、状态与只读/代次的互斥、后端与 loop
    设备的互斥）在解析阶段一次性校验完。
    """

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
    # 写入代次；进入 ready 状态要求它至少为 1，用于识别过期写入者。
    writer_epoch: int
    # loop 后端设备节点；ZFS dataset 后端必须为空。
    loop_device: str
    # 是否以只读方式提供服务。
    read_only: bool
    state: str
    updated_at: int
    # 物理后端标识：legacy 表示 loop ext4 镜像，zfs_dataset 表示原生 dataset。
    storage_backend: str = "legacy"

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        """返回该记录的逻辑容量约束。"""
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeRecord:
        """解析并严格校验一条物理记录。

        Args:
            value: 待解析的原始记录。

        Returns:
            字段全部通过校验的记录对象。

        Raises:
            ManagedVolumeContractError: 字段集合不符、版本或后端不识别、命名派生
                关系不成立、取值越界，或状态与只读/代次/loop 设备的组合非法。
        """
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
        """序列化为落盘用的字典；legacy 后端不写出 storage_backend 以保持向后兼容。

        Returns:
            含全部记录字段的字典。
        """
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


# 宿主传给隔离助手的请求字段全集。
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
    """宿主派发给隔离助手的单次动作请求。

    请求携带的是宿主已经算好的绝对路径；from_json 会用 data_root 重新派生布局并
    逐条比对，确保助手不会去操作请求之外的路径。
    """

    schema_version: int
    # 本次要执行的动作，必须属于 _ACTIONS。
    action: str
    # 发起本次操作的维护任务 ID，用于审计与幂等。
    maintenance_id: str
    # 受管卷总根目录，用于派生布局。
    data_root: str
    workspace_id: str
    volume_id: str
    image_path: str
    mount_path: str
    bytes_logical_limit: int
    inodes_logical_limit: int
    uid: int
    gid: int
    # 目标 loop 设备；verify/sync/detach 必须给出。
    loop_device: str
    read_only: bool

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        """返回该请求的逻辑容量约束。"""
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeHelperRequest:
        """解析并严格校验一条助手请求。

        Args:
            value: 待解析的原始请求。

        Returns:
            字段全部通过校验的请求对象。

        Raises:
            ManagedVolumeContractError: 字段集合不符、版本或动作不识别、镜像或挂载
                路径与派生布局不一致、取值越界，或缺少必需的 loop 设备。
        """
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
        """序列化为助手可读的请求字典。

        Returns:
            含全部请求字段的字典。
        """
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


# 助手回传给宿主的结果字段全集。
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
    """隔离助手回传给宿主的动作结果。

    结果必须与请求在动作、身份、路径与容量上逐项吻合才可被采信；filesystem_uuid
    强制等于 volume_id，使文件系统身份与卷身份绑定。
    """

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
    # 实际操作到的 loop 设备；attach/verify/sync 必须给出。
    loop_device: str
    # 文件系统 UUID，必须等于 volume_id。
    filesystem_uuid: str
    # 该动作被允许的结论状态，取值受 _RESULT_STATES[action] 约束。
    state: str

    @property
    def geometry(self) -> ManagedVolumeGeometry:
        """返回该结果隐含的逻辑容量约束。"""
        return ManagedVolumeGeometry(
            bytes_logical_limit=self.bytes_logical_limit,
            inodes_logical_limit=self.inodes_logical_limit,
        )

    @classmethod
    def from_json(cls, value: object) -> ManagedVolumeHelperResult:
        """解析并严格校验一条助手结果。

        Args:
            value: 待解析的原始结果。

        Returns:
            字段全部通过校验的结果对象。

        Raises:
            ManagedVolumeContractError: 字段集合不符、版本或动作不识别、文件系统
                UUID 与卷 ID 不一致、状态不被该动作允许，或 loop 设备与动作/状态
                矛盾。
        """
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
        """断言本结果与指定请求描述的是同一次操作。

        Args:
            request: 宿主侧发出的原始请求。

        Raises:
            TypeError: request 不是 ManagedVolumeHelperRequest。
            ManagedVolumeContractError: 动作、身份、路径、容量或 loop 设备任一项
                与请求不一致。
        """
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
        """序列化为宿主可读的结果字典。

        Returns:
            含全部结果字段的字典。
        """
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
