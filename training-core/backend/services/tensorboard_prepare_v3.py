"""Crash-recoverable TensorBoard local-service preparation worker."""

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
    now: Callable[[], datetime]
    storage_list: Callable[[str], Sequence[str]]
    storage_read: Callable[[str, int], bytes]
    ensure_data_dir: Callable[[str], str]
    write_file: Callable[[str, bytes], object]
    start_runtime: Callable[[str, str, str], bool]
    stop_runtime: Callable[[str], object]


def _relative_path(object_key: str, prefix: str) -> str:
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
    __slots__ = ("__dependencies", "__repository")

    def __init__(self, data: DataClient, dependencies: TensorBoardPrepareDependencies) -> None:
        if type(data) is not DataClient:
            raise TypeError("data 必须是精确 DataClient")
        if type(dependencies) is not TensorBoardPrepareDependencies:
            raise TypeError("dependencies 必须是精确 TensorBoardPrepareDependencies")
        self.__repository = TensorBoardSessionRepository(data)
        self.__dependencies = dependencies

    def prepare(self, session_id: str) -> dict[str, object]:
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
