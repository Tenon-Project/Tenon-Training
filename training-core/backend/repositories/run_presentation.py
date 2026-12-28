"""从精确的项目归属关联中解析人类可读的运行标签。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from uuid import UUID

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort


def _uuid(value: object) -> str:
    """把值规范化为 UUID 字符串；无法解析时返回空串。"""
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return ""


def _name(value: object) -> str:
    """规范化名称：字符串去空白，其余返回空串。"""
    return value.strip() if isinstance(value, str) else ""


def _automatic_name(name: str, source: str) -> bool:
    """判断名称是否为 Runner 自动生成的 venv/docker 标识（形如 venv:<uuid>）。"""
    kind, separator, identifier = name.partition(":")
    return source == "runner" and bool(separator and kind in {"venv", "docker"} and _uuid(identifier))


def _scoped_rows(data, model: str, project_id: str, ids: Sequence[str], fields: tuple[str, ...]):
    """按项目作用域分批（每批 200）读取指定模型的行；返回 id 到字段的映射。"""
    result = {}
    identifiers = tuple(dict.fromkeys(identifier for value in ids if (identifier := _uuid(value))))
    if not identifiers:
        return result
    repository = data.repository(model)
    for start in range(0, len(identifiers), 200):
        batch = identifiers[start:start + 200]
        page = repository.list(DataQuery(
            filters=(DataFilter("project_id", "eq", project_id), DataFilter("id", "in", batch)),
            ordering=(DataSort("id"),), page_size=len(batch), select=fields,
        ))
        for record in page.records:
            key = _uuid(record.key.id)
            if key in batch and _uuid(record.fields.get("project_id")) == project_id:
                result[key] = record.fields
    return result


def project_run_presentations(data, rows: Sequence[Mapping[str, object]], *, include_attempts: bool = True) -> dict[str, dict[str, object]]:
    """按项目分组解析运行的展示名、任务名与重试序号。

    只解析已存储的外键关联；自动生成的名称绝不标识任务。运行名缺失时
    依次回退到任务名、实验名，最后保持为空。

    Args:
        data: DataClient 数据客户端。
        rows: 运行投影行，含 id/project_id/job_id/experiment_id/attempt_id/name/source。
        include_attempts: 是否解析重试序号。

    Returns:
        运行 id 到展示信息的映射，值为 display_name/job_name/attempt_no。
    """
    grouped = defaultdict(list)
    for row in rows:
        grouped[_uuid(row.get("project_id"))].append(row)
    result = {}
    for project, runs in grouped.items():
        jobs = _scoped_rows(data, "TrainingJob", project, [r.get("job_id", "") for r in runs],
                            ("project_id", "experiment_id", "name")) if project else {}
        unnamed_job_experiments = [
            row.get("experiment_id", "") for row in runs
            if (job := jobs.get(_uuid(row.get("job_id")))) is not None
            and _uuid(job.get("experiment_id")) == _uuid(row.get("experiment_id"))
            and not _name(job.get("name"))
        ]
        experiments = _scoped_rows(data, "Experiment", project, unnamed_job_experiments,
                                   ("project_id", "name")) if project else {}
        attempts = {}
        for row in runs:
            run_id = str(row["id"])
            job_id, experiment_id = _uuid(row.get("job_id")), _uuid(row.get("experiment_id"))
            job = jobs.get(job_id)
            if job is not None and _uuid(job.get("experiment_id")) != experiment_id:
                job = None
            job_name = _name(job.get("name")) if job is not None else ""
            attempt_id = _uuid(row.get("attempt_id"))
            attempt_no = None
            if include_attempts and job is not None and attempt_id:
                if attempt_id not in attempts:
                    page = data.repository("TrainingJobAttempt").list(DataQuery(
                        filters=(DataFilter("project_id", "eq", project), DataFilter("id", "eq", attempt_id)),
                        page_size=1, select=("project_id", "job_id", "experiment_id", "attempt_no"),
                    ))
                    attempts[attempt_id] = next((record.fields for record in page.records
                        if _uuid(record.key.id) == attempt_id), None)
                attempt = attempts[attempt_id]
                if (attempt is not None and _uuid(attempt.get("project_id")) == project
                        and _uuid(attempt.get("job_id")) == job_id
                        and _uuid(attempt.get("experiment_id")) == experiment_id
                        and type(attempt.get("attempt_no")) is int and attempt["attempt_no"] > 0):
                    attempt_no = attempt["attempt_no"]
            raw_name = _name(row.get("name"))
            source = str(row.get("source") or "")
            display_name = raw_name if raw_name and not _automatic_name(raw_name, source) else job_name
            if not display_name and job is not None:
                display_name = _name((experiments.get(experiment_id) or {}).get("name"))
            result[run_id] = {"display_name": display_name, "job_name": job_name, "attempt_no": attempt_no}
    return result


def format_run_name(row: Mapping[str, object]) -> str:
    """格式化投影后的运行名称，供中文报表与图表导出使用；无名称时用短 id 兜底。"""
    name = _name(row.get("display_name"))
    if not name:
        raw = _name(row.get("name"))
        if raw and not _automatic_name(raw, str(row.get("source") or "")):
            name = raw
    if not name:
        name = "未命名 · " + str(row["id"])[:8]
    attempt = row.get("attempt_no")
    return f"{name} · 第{attempt}次" if type(attempt) is int and attempt > 0 else name
