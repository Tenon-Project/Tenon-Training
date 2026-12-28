"""可崩溃恢复的 TensorBoard 本地服务准备 Worker。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Callable, Sequence

from src.plugin_sdk.data import DataClient

from ..exceptions import ValidationError
from ..repositories.tensorboard_sessions import TensorBoardSessionRepository


MAX_EVENT_FILES = 2048
MAX_EVENT_FILE_BYTES = 1024 * 1024 * 1024
MAX_EVENT_TOTAL_BYTES = 10 * 1024 * 1024 * 1024
PREPARE_CLAIM_TIMEOUT = timedelta(minutes=10)
TENSORBOARD_SESSION_PREPARE_TASK_TYPE = "training_core.tensorboard_session.prepare"


@dataclass(frozen=True, slots=True)
class TensorBoardPrepareDependencies:
    """TensorBoard 会话准备 Worker 的宿主依赖集合（时间、存储、运行时控制）。"""

    now: Callable[[], datetime]
    storage_list: Callable[[str], Sequence[str]]
    storage_read: Callable[[str, int], bytes]
    ensure_data_dir: Callable[[str], str]
    write_file: Callable[[str, bytes], object]
    start_runtime: Callable[[str, str, str], bool]
    stop_runtime: Callable[[str], object]


def _relative_path(object_key: str, prefix: str) -> str:
    """把对象键规范化为会话前缀下的相对路径，拒绝越界与非法路径。

    Args:
        object_key: 对象存储键。
        prefix: 会话日志目录对象前缀。

    Returns:
        前缀下的相对 POSIX 路径。

    Raises:
        ValidationError: 对象不属于会话前缀或路径非法（绝对路径、.. 穿越）时抛出。
    """
    key = str(object_key or "").replace("\\", "/").lstrip("/")
    namespace = "plugin/training-core/"
    if key.startswith(namespace):
        key = key[len(namespace):]
    normalized_prefix = str(prefix or "").replace("\\", "/").lstrip("/")
    if not key.startswith(normalized_prefix):
        raise ValidationError("TensorBoard event 对象不属于会话前缀")
    relative = key[len(normalized_prefix):].lstrip("/")
    path = PurePosixPath(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        raise ValidationError("TensorBoard event 对象路径非法")
    return path.as_posix()


class TensorBoardPrepareV3Service:
    """TensorBoard 会话准备服务：领取准备任务、拉取 event 文件并启动本地服务。"""

    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: TensorBoardPrepareDependencies) -> None:
        """初始化准备服务。

        Args:
            data: 插件 SDK 数据客户端。
            dependencies: 宿主依赖集合。

        Raises:
            TypeError: 依赖类型不满足要求时抛出。
        """
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        if type(dependencies) is not TensorBoardPrepareDependencies:
            raise TypeError("dependencies 必须是精确 TensorBoardPrepareDependencies")
        self.__repository = TensorBoardSessionRepository(data)
        self.__dependencies = dependencies

    def prepare(self, session_id: str) -> dict[str, object]:
        """执行一次会话准备：认领任务、拷贝 event 文件、启动本地服务。

        Args:
            session_id: TensorBoard 会话 id。

        Returns:
            含 session_id、status、event_files（及 size_bytes）的字典；
            未认领到任务时返回对应 disposition 状态。

        Raises:
            ValidationError: 文件数量或总大小超限、路径非法时抛出。
            RuntimeError: 本地服务未能进入运行态时抛出。
        """
        token = secrets.token_hex(24)
        now = self.__dependencies.now()
        disposition, claim = self.__repository.claim_prepare(
            session_id, token=token, now=now, timeout=PREPARE_CLAIM_TIMEOUT,
        )
        if disposition != "claimed":
            return {"session_id": claim.id, "status": disposition, "event_files": 0}

        service_id = f"tensorboard-{claim.id}"
        prepared = 0
        total_bytes = 0
        try:
            keys = tuple(self.__dependencies.storage_list(claim.logdir_object_prefix))
            if len(keys) > MAX_EVENT_FILES:
                raise ValidationError("TensorBoard event 文件数量超过限制")
            relative_root = f"tensorboard/{claim.id}"
            logdir = self.__dependencies.ensure_data_dir(f"{relative_root}/logs")
            self.__dependencies.ensure_data_dir(relative_root)
            for object_key in keys:
                relative = _relative_path(str(object_key), claim.logdir_object_prefix)
                content = bytes(self.__dependencies.storage_read(str(object_key), MAX_EVENT_FILE_BYTES))
                total_bytes += len(content)
                if total_bytes > MAX_EVENT_TOTAL_BYTES:
                    raise ValidationError("TensorBoard event 文件总大小超过限制")
                self.__dependencies.write_file(f"{relative_root}/logs/{relative}", content)
                prepared += 1
            proxy_path = f"/api/plugins/training-core/tensorboard-sessions/{claim.id}/proxy"
            if not self.__dependencies.start_runtime(service_id, logdir, proxy_path):
                raise RuntimeError("TensorBoard 本地服务未进入运行态")
            completed = self.__repository.complete_prepare(
                claim, token=token, now=self.__dependencies.now(),
            )
            return {
                "session_id": completed.id, "status": completed.status,
                "event_files": prepared, "size_bytes": total_bytes,
            }
        except Exception as exc:
            if self.__repository.fail_prepare(claim, token=token, message=str(exc)):
                self.__dependencies.stop_runtime(service_id)
            raise


__all__ = (
    "TENSORBOARD_SESSION_PREPARE_TASK_TYPE",
    "TensorBoardPrepareDependencies",
    "TensorBoardPrepareV3Service",
)
