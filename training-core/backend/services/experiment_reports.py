"""实验报告编排与 SDK V3 实时持久化门面。"""

from __future__ import annotations

from typing import Any

from src.plugin_sdk import Log
from src.plugin_sdk.errors import PluginConflictError, PluginValidationError

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.experiment_reports import ExperimentReportDraft, ExperimentReportRecord
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.run_presentation import format_run_name
from ..uuid_identifiers import canonical_uuid_text
from .v3_experiment_reports import ExperimentReportV3Service


MAX_TITLE_LENGTH = 200
MAX_REPORTS_PER_PROJECT = 500
SUPPORTED_FORMATS = frozenset({"markdown"})


def _emit_report_audit(action: str, actor: ActorContext, content: str) -> None:
    """写入实验报告操作审计日志；写入失败只记告警不阻断主流程。"""
    try:
        from .. import _get_plugin

        plugin = _get_plugin()
        if plugin is not None:
            plugin.write_audit(int(actor.user_id), action, "TrainingReports", content)
    except Exception as exc:
        Log.warning(f"[training-core/experiment_reports] 审计写入失败 action={action}: {exc}")


def _response(record: ExperimentReportRecord) -> dict[str, object]:
    """把报告持久记录序列化为 API 响应字典。"""
    return {
        "id": record.id,
        "project_id": record.project_id,
        "experiment_id": record.experiment_id or "",
        "title": record.title,
        "format": record.report_format,
        "snapshot": dict(record.snapshot),
        "object_key": record.object_key,
        "size_bytes": record.size_bytes,
        "created_by_user_id": record.created_by_user_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _raise_public(error: Exception) -> None:
    """把底层异常映射为插件公开异常类型后重抛。"""
    if isinstance(error, PermissionError):
        raise IDORError(str(error)) from error
    if isinstance(error, (TypeError, ValueError, PluginConflictError, PluginValidationError)):
        raise ValidationError(str(error)) from error
    raise error


def _format_markdown_report(
    title: str,
    experiment: dict[str, Any] | None,
    analysis: dict[str, Any] | None,
    comparison: dict[str, Any] | None,
    generated_by: int,
) -> str:
    """把实验信息与对比数据渲染为 Markdown 报告文本。"""
    lines = [
        f"# {title}",
        "",
        "_由当前项目授权用户生成_",
        "",
    ]
    if experiment:
        lines.extend((
            "## 实验信息", "",
            f"- **名称**: {experiment.get('name', '')}",
            "",
        ))
    if analysis:
        lines.extend(("## 任务摘要", ""))
        summaries = analysis.get("job_summaries", [])
        if summaries:
            lines.extend((
                "| Job | 状态 | 入口 | GPU 小时 | 退出码 |",
                "|-----|------|------|----------|--------|",
            ))
            for job in summaries:
                lines.append(
                    f"| {job.get('name') or '训练任务'} | {job.get('state', '')} | "
                    f"{job.get('entrypoint', '')} | {job.get('actual_gpu_hours', '0')} | "
                    f"{job.get('exit_code', '')} |"
                )
            lines.append("")
    if comparison:
        runs = comparison.get("runs", [])
        run_names = {
            str(run.get("id")): format_run_name(run)
            for run in runs
        }
        if runs:
            lines.extend((
                "## Run 对比", "",
                "| 名称 | 状态 | 框架 |",
                "|------|------|------|",
            ))
            for run in runs:
                lines.append(
                    f"| {format_run_name(run)} | "
                    f"{run.get('status', '')} | {run.get('framework', '')} |"
                )
            lines.append("")
        metrics = comparison.get("metrics", [])
        if metrics:
            lines.extend(("## 对比指标", ""))
            for metric in metrics:
                lines.extend((
                    f"### {metric.get('name', '')} ({metric.get('direction', '')})",
                    "",
                ))
                for item in metric.get("per_run", []):
                    points = item.get("points", [])
                    if points:
                        last = points[-1]
                        lines.append(
                            f"- {run_names.get(str(item.get('run_id')), '运行')}: 末值 "
                            f"{last.get('value', '')} (@step {last.get('step', '')}), "
                            f"原始点数 {item.get('raw_points', 0)}"
                        )
                lines.append("")
    return "\n".join(lines)


def _require_access(data, actor: ActorContext, project_id: str) -> None:
    """校验调用者可访问项目：超管只要求项目存在，其余须为成员。"""
    if actor.is_superuser:
        if not ProjectAccessRepository(data).exists(project_id):
            raise NotFound("项目不存在")
        return
    try:
        ProjectAccessRepository(data).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError("不是项目成员") from exc


def generate_experiment_report(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    idempotency_key: str,
    title: str,
    experiment_id: str | None = None,
    job_ids: list[str] | None = None,
    run_ids: list[str] | None = None,
    metric_names: list[str] | None = None,
    param_keys: list[str] | None = None,
    max_points: int | None = 200,
    object_key: str = "",
    report_format: str = "markdown",
) -> dict[str, object]:
    """按幂等键生成并持久化实验报告。

    快照记录请求事实、实验/分析/对比数据与 Markdown 文本；幂等键
    重放时核对请求事实一致才返回同一报告。

    Args:
        data: 插件数据客户端。
        actor: 调用身份，须为项目成员。
        project_id: 项目标识符。
        idempotency_key: 幂等键。
        title: 报告标题。
        experiment_id: 可选实验 ID（提供时生成实验分析）。
        job_ids: 可选对比任务 ID。
        run_ids: 可选对比 Run ID。
        metric_names: 可选指标名过滤。
        param_keys: 可选超参键过滤。
        max_points: 每序列最大采样点数。
        object_key: 可选外部对象键。
        report_format: 报告格式（目前仅 markdown）。

    Returns:
        报告响应字典。

    Raises:
        ValidationError: 幂等键被不同请求使用或参数非法。
        IDORError: 非项目成员或实验跨项目。
        NotFound: 项目不存在。
    """
    # 统一归一到 UUID 规范形式：幂等事实、授权检查、对比与落库都使用同一表示，
    # 避免同一请求以无连字符/大写形式重放时误判为“不同报告请求”。
    project_id = canonical_uuid_text(str(project_id or "").strip())
    experiment_id = (
        canonical_uuid_text(str(experiment_id).strip()) if experiment_id else None
    )
    job_ids = (
        [canonical_uuid_text(str(item).strip()) for item in job_ids] if job_ids else None
    )
    run_ids = (
        [canonical_uuid_text(str(item).strip()) for item in run_ids] if run_ids else None
    )
    _require_access(data, actor, project_id)
    request_facts = {
        "project_id": project_id,
        "title": str(title or "").strip(),
        "experiment_id": experiment_id or "",
        "job_ids": list(job_ids or ()),
        "run_ids": list(run_ids or ()),
        "metric_names": list(metric_names or ()),
        "param_keys": list(param_keys or ()),
        "max_points": max_points,
        "object_key": str(object_key or ""),
        "format": str(report_format),
        "created_by_user_id": actor.user_id,
    }
    try:
        replay = ExperimentReportV3Service(data).get_by_idempotency_key(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            idempotency_key=idempotency_key,
        )
    except Exception as error:
        _raise_public(error)
    if replay is not None:
        if replay.snapshot.get("request") != request_facts:
            raise ValidationError("Idempotency-Key 已被不同报告请求使用")
        return _response(replay)
    experiment_info: dict[str, Any] | None = None
    analysis: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None
    if experiment_id:
        from .experiment import experiment_analysis, get_experiment

        experiment = get_experiment(actor, experiment_id, data=data)
        if str(experiment.project_id) != str(project_id):
            raise IDORError("实验不属于当前项目")
        experiment_info = {
            "id": experiment.id,
            "name": experiment.name,
            "project_id": str(experiment.project_id),
        }
        analysis = experiment_analysis(
            actor,
            experiment_id,
            job_ids=job_ids,
            metric_names=metric_names,
            max_points_per_series=max_points or 200,
            data=data,
        )
    if run_ids:
        from .run_compare import compare_runs

        comparison = compare_runs(
            data,
            actor,
            project_id,
            run_ids=run_ids,
            metric_names=metric_names,
            param_keys=param_keys,
            max_points=max_points,
        )
    title_text = str(title or "").strip()
    markdown = _format_markdown_report(
        title_text, experiment_info, analysis, comparison, actor.user_id,
    )
    snapshot = {
        "request": request_facts,
        "title": title_text,
        "experiment": experiment_info,
        "analysis": analysis,
        "comparison": comparison,
        "generated_by_user_id": actor.user_id,
        "markdown": markdown,
        "size_bytes": len(markdown.encode("utf-8")),
    }
    try:
        record = ExperimentReportV3Service(data).create(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            draft=ExperimentReportDraft(
                project_id=project_id,
                experiment_id=experiment_id or "",
                title=title_text,
                snapshot=snapshot,
                created_by_user_id=actor.user_id,
                object_key=object_key,
                report_format=report_format,
            ),
            idempotency_key=idempotency_key,
        )
    except Exception as error:
        _raise_public(error)
    _emit_report_audit(
        "training.report.generated",
        actor,
        f"report_id={record.id} project_id={project_id} title={title_text[:80]}",
    )
    if record.experiment_id:
        try:
            from .view_realtime_stream import publish_experiment_update
            publish_experiment_update(str(record.experiment_id), project_id=str(project_id), kind="reports")
        except Exception:
            pass
    return _response(record)


def list_experiment_reports(
    data,
    actor: ActorContext,
    project_id: str,
    *,
    experiment_id: str | None = None,
    limit: int = 50,
    page: int = 1,
) -> list[dict[str, object]]:
    """分页列出项目的实验报告，可按实验过滤。"""
    try:
        result_page = ExperimentReportV3Service(data).list_for_project(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            experiment_id=experiment_id,
            page=page,
            page_size=limit,
        )
    except Exception as error:
        _raise_public(error)
    return [_response(record) for record in result_page.records]


def list_report_catalog(data, actor: ActorContext, project_id: str, *, experiment_id: str | None = None, limit: int = 200, page: int = 1) -> dict[str, object]:
    """分页列出报告目录（仅摘要字段，不含快照正文）。"""
    try:
        catalog = ExperimentReportV3Service(data).catalog_for_project(
            actor_user_id=actor.user_id, actor_is_superuser=actor.is_superuser,
            project_id=project_id, experiment_id=experiment_id, page=page, page_size=limit,
        )
    except Exception as error:
        _raise_public(error)
    return {
        "list": [{
            "id": record.id, "project_id": record.project_id, "experiment_id": record.experiment_id or "",
            "title": record.title, "format": record.report_format, "size_bytes": record.size_bytes,
            "created_by_user_id": record.created_by_user_id, "created_at": record.created_at, "updated_at": record.updated_at,
        } for record in catalog.records],
        "total": catalog.total, "page": catalog.page, "page_size": catalog.page_size,
    }


def get_experiment_report(
    data, actor: ActorContext, project_id: str, report_id: str,
) -> dict[str, object]:
    """按项目归属读取单个实验报告的完整内容。"""
    try:
        record = ExperimentReportV3Service(data).get_for_project(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            report_id=report_id,
        )
    except Exception as error:
        _raise_public(error)
    if record is None:
        raise NotFound("实验报告不存在")
    return _response(record)


def delete_experiment_report(
    data, actor: ActorContext, project_id: str, report_id: str,
) -> None:
    """删除实验报告并写审计；删除后推送实验报告列表刷新事件。"""
    existing_experiment_id = ""
    try:
        existing = ExperimentReportV3Service(data).get(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            report_id=report_id,
        )
        if existing is not None:
            existing_experiment_id = str(existing.experiment_id or "")
    except Exception:
        existing_experiment_id = ""
    try:
        deleted = ExperimentReportV3Service(data).delete(
            actor_user_id=actor.user_id,
            actor_is_superuser=actor.is_superuser,
            project_id=project_id,
            report_id=report_id,
        )
    except Exception as error:
        _raise_public(error)
    if not deleted:
        raise NotFound("实验报告不存在")
    _emit_report_audit(
        "training.report.deleted", actor,
        f"report_id={report_id} project_id={project_id}",
    )
    if existing_experiment_id:
        try:
            from .view_realtime_stream import publish_experiment_update
            publish_experiment_update(existing_experiment_id, project_id=str(project_id), kind="reports")
        except Exception:
            pass


__all__ = (
    "list_report_catalog",
    "delete_experiment_report",
    "generate_experiment_report",
    "get_experiment_report",
    "list_experiment_reports",
)
