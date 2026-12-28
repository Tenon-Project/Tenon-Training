"""TensorBoard 扫描任务仓储：运行中任务读取与外部上传预留登记。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Mapping

from src.plugin_sdk import Log
from src.plugin_sdk.data import DataClient, DataFilter, DataQuery, DataSort, PageDTO, RecordDTO


def _uuid(value: object, field: str) -> str:
    """校验值是合法 UUID 并原样返回。

    宿主节点与任务 id 的存储惯例是 32 位无连字符 hex，而 API 形态可能是
    带连字符的规范形；两者都是合法 UUID，这里只校验可解析，不强制改写
    （返回值直接用于节点派发，必须保留宿主侧的原生存储形态）。
    """
    if type(value) is not str:
        raise ValueError(f"{field} must be a UUID")
    try:
        uuid.UUID(value)
    except ValueError as error:
        raise ValueError(f"{field} must be a UUID") from error
    return value


@dataclass(frozen=True, slots=True)
class TensorBoardScanJob:
    """TensorBoard 扫描任务记录：运行中任务的派发节点与 Runner 信息。"""

    id: str
    submitted_by_user_id: int
    assigned_node_uuids: tuple[str, ...]
    project_id: str
    runner_kind: str
    runner_exec_handle: str

    @classmethod
    def from_dto(cls, value: RecordDTO) -> "TensorBoardScanJob":
        """从 Host 返回的 RecordDTO 构造扫描任务；字段、状态与节点合法性严格校验。"""
        if type(value) is not RecordDTO or value.relations:
            raise ValueError("TensorBoard scan job response is invalid")
        fields: Mapping[str, object] = value.fields
        if set(fields) != {
            "state", "submitted_by_user_id", "assigned_node_uuids_json", "project_id", "runner_kind", "runner_exec_handle",
        } or fields["state"] != "running":
            raise ValueError("TensorBoard scan job fields are invalid")
        user_id = fields["submitted_by_user_id"]
        if type(user_id) is not int or user_id < 1:
            raise ValueError("TensorBoard scan submitter is invalid")
        nodes = fields["assigned_node_uuids_json"]
        if type(nodes) is not list or len(nodes) > 256:
            raise ValueError("TensorBoard scan nodes are invalid")
        normalized_nodes = tuple(_uuid(item, "node_uuid") for item in nodes)
        if len(set(normalized_nodes)) != len(normalized_nodes):
            raise ValueError("TensorBoard scan nodes contain duplicates")
        return cls(
            id=_uuid(str(value.key.id), "job_id"),
            submitted_by_user_id=user_id,
            assigned_node_uuids=normalized_nodes,
            project_id=_uuid(str(fields["project_id"]), "project_id"),
            runner_kind=str(fields["runner_kind"] or ""),
            runner_exec_handle=str(fields["runner_exec_handle"] or ""),
        )


class TensorBoardScanRepository:
    """TensorBoard 扫描仓储：运行中任务查询与外部上传预占登记。"""

    __slots__ = ("__data",)

    def __init__(self, data: DataClient) -> None:
        """要求传入精确类型的 DataClient，防止误用鸭子类型对象。"""
        if type(data) is not DataClient:
            raise TypeError("data must be exact DataClient")
        self.__data = data

    def start_upload(self, job: TensorBoardScanJob, key: str) -> str:
        """预留外部 TensorBoard 上传写入并返回登记标识。"""
        from ..services.job_deletion import reserve_external_write, begin_external_write
        identifier = reserve_external_write(self.__data, job_id=job.id, project_id=job.project_id,
                                            object_key=key, kind='tensorboard_presign')
        begin_external_write(self.__data, identifier, job_id=job.id, project_id=job.project_id)
        return identifier

    def record_upload_url(self, job: TensorBoardScanJob, identifier: str) -> None:
        """把上传预占登记标记为已签发预签名 URL。"""
        from ..services.job_deletion import close_external_write
        with self.__data.transaction() as transaction:
            close_external_write(transaction, identifier, job_id=job.id, project_id=job.project_id, issued=True)

    def list_running(self, *, limit: int = 500) -> tuple[TensorBoardScanJob, ...]:
        """读取运行中任务（至多 limit 条）；单条脏数据跳过并告警，不中断整轮扫描。"""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("TensorBoard scan limit must be between 1 and 500")
        page = self.__data.repository("TrainingJob").list(DataQuery(
            filters=(DataFilter("state", "eq", "running"),),
            ordering=(DataSort("id"),),
            page=1,
            page_size=limit,
            select=("state", "submitted_by_user_id", "assigned_node_uuids_json", "project_id", "runner_kind", "runner_exec_handle"),
        ))
        if type(page) is not PageDTO or page.total != len(page.records) or page.total > limit:
            raise ValueError("TensorBoard running job scan exceeds hard limit")
        # 单条脏数据（如历史行里非规范 node_uuid）只跳过该任务并告警，
        # 不让整个周期扫描永久失败——否则任务反复入队/进死信，无法自愈。
        jobs: list[TensorBoardScanJob] = []
        for item in page.records:
            try:
                jobs.append(TensorBoardScanJob.from_dto(item))
            except (TypeError, ValueError) as error:
                Log.warning(
                    "[training-core/tb-scan] skip malformed running job "
                    f"id={item.key.id}: {error}"
                )
        return tuple(jobs)


__all__ = ["TensorBoardScanJob", "TensorBoardScanRepository"]
