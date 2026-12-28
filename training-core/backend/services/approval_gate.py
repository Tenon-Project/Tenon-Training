"""删除类操作的审批门控。

以熔断方式包装宿主审批服务：审批服务不可用或抛错时，门控返回
status='unavailable' 的 DecisionResult，让调用方落库 pending_approval_unavailable
状态，而不是让整个请求崩溃。

底层使用 Guard 支撑的 ``business_approval`` SDK 桥。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from src.util.logger import Log


STATUS_APPROVED = 'approved'
STATUS_DENIED = 'denied'
STATUS_PENDING = 'pending'
STATUS_EXPIRED = 'expired'
STATUS_UNAVAILABLE = 'unavailable'

_TERMINAL_STATUSES = frozenset({STATUS_APPROVED, STATUS_DENIED, STATUS_EXPIRED})

_KIND_BY_OPERATION = {
    'training.modify.envpreset': 'envpreset_modify',
    'training.delete.envpreset': 'envpreset_delete',
    'training.delete.envpreset_version': 'envpreset_delete',
    'training.delete.dataset': 'dataset_delete',
    'training.delete.dataset_version': 'dataset_delete',
    'training.delete.dataset_tag': 'dataset_delete',
    'training.delete.dataset_branch': 'dataset_delete',
    'training.delete.project': 'project_delete',
    'training.delete.project_assets': 'project_delete',
    'training.delete.project_assets_workspaces': 'project_delete',
    'training.delete.project_assets_repositories': 'project_delete',
    'training.delete.project_assets_resume': 'project_delete',
    'training.delete.experiment': 'experiment_delete',
    'training.delete.job': 'job_delete',
    'training.transfer_budget_source': 'project_budget_transfer',
    'training.runner.cleanup.replay': 'runner_cleanup_replay',
    'training.artifacts.discard_unpublished': 'artifact_discard_unpublished',
    'training.hpo.study.start': 'hpo_study_start',
}


def _kind_for_operation(operation: str) -> str:
    """把业务操作映射到插件声明的 Guard 短名。"""
    normalized = str(operation or '').strip()
    if normalized.startswith('training.model.promote:'):
        return 'model_promotion'
    kind = _KIND_BY_OPERATION.get(normalized)
    if not kind:
        raise ValueError(f'未声明 Guard 类型的业务操作: {normalized}')
    return kind


def _log():
    """惰性取用插件 SDK 日志器，避免模块导入期依赖运行时上下文。"""
    from src.plugin_sdk.logger import Log
    return Log


@dataclass(frozen=True)
class DecisionResult:
    """审批门控返回的决策结论。"""

    status: str
    approval_id: str
    reason: str = ''
    raw: Optional[object] = None

    @property
    def approved(self) -> bool:
        """是否已批准。"""
        return self.status == STATUS_APPROVED

    @property
    def denied(self) -> bool:
        """是否已拒绝。"""
        return self.status == STATUS_DENIED

    @property
    def pending(self) -> bool:
        """是否仍在等待审批。"""
        return self.status == STATUS_PENDING

    @property
    def unavailable(self) -> bool:
        """审批服务是否不可用（熔断）。"""
        return self.status == STATUS_UNAVAILABLE


def _normalize_status(value: str) -> str:
    """把审批服务返回的多种状态字面量归一为门控内部状态。

    Args:
        value: 原始状态字符串。

    Returns:
        归一后的状态；无法识别时按 pending 处理。
    """
    if not value:
        return STATUS_PENDING
    v = str(value).lower()
    if v in ('approved', 'granted', 'allow', 'allowed'):
        return STATUS_APPROVED
    if v in ('denied', 'rejected', 'deny', 'reject'):
        return STATUS_DENIED
    if v == 'expired':
        return STATUS_EXPIRED
    if v == 'unavailable':
        return STATUS_UNAVAILABLE
    return STATUS_PENDING


def _risk_for_urgency(urgency: str) -> str:
    """把历史 urgency 参数映射为 Guard 风险等级。"""
    normalized = str(urgency or '').strip().lower()
    if normalized in {'critical', 'high'}:
        return normalized
    return 'medium'


def request_approval(
    *,
    operation: str,
    resource_id: str,
    requester_user_id: int,
    reason: str = '',
    urgency: str = 'normal',
    timeout_seconds: float = 0.0,
    poll_interval_seconds: float = 0.5,
    idempotency_token: str = '',
    pending_context: Optional[dict] = None,
) -> DecisionResult:
    """通过 Guard 业务审批桥请求决定，并保留不可用熔断。

    审批桥抛错时返回 unavailable；拿到非终态结论后在 timeout_seconds 内
    轮询，轮询期间的不可用只跳过本轮不中断等待，超时仍返回 pending。

    Args:
        operation: 业务操作全名，用于映射 Guard kind。
        resource_id: 受影响资源 ID。
        requester_user_id: 发起人用户 ID。
        reason: 审批理由，缺省用操作名。
        urgency: 历史紧急度参数，映射为 Guard 风险等级。
        timeout_seconds: 轮询等待上限，非正数表示不等待。
        poll_interval_seconds: 轮询间隔，下限 0.05 秒。
        idempotency_token: 幂等键，避免重复建单。
        pending_context: 待审批上下文，供审批人查看影响范围。

    Returns:
        审批决策结论；审批服务异常时为 unavailable。

    Raises:
        ValueError: operation 未声明对应的 Guard 类型。
    """
    Log = _log()
    try:
        from src.plugin_sdk.services.business_approval import (
            BusinessApprovalRequest,
            request as request_business_approval,
        )
        raw = request_business_approval(
            BusinessApprovalRequest(
                kind=_kind_for_operation(operation),
                operation=operation,
                resource_id=resource_id,
                requester_user_id=int(requester_user_id),
                reason=reason or operation,
                idempotency_token=idempotency_token or '',
                pending_context=pending_context or {},
                risk=_risk_for_urgency(urgency),
            )
        )
    except Exception as exc:
        Log.warning(f'[training-core] approval_gate: request raised: {exc}')
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id='', reason=str(exc))

    approval_id = str(raw.approval_id or '')
    status = (
        STATUS_EXPIRED
        if (raw.source_status in {'expired', 'cancelled'} and operation.startswith('training.delete.'))
        or (operation in {'training.delete.project_assets', 'training.delete.project_assets_workspaces', 'training.delete.project_assets_repositories', 'training.delete.project_assets_resume'} and raw.source_status in {'failed', 'errored'})
        else _normalize_status(raw.status)
    )

    if status in _TERMINAL_STATUSES:
        return DecisionResult(status=status, approval_id=approval_id, reason=raw.resolution_note or raw.reason, raw=None)

    if timeout_seconds <= 0 or not approval_id:
        return DecisionResult(status=status, approval_id=approval_id, raw=raw)

    deadline = time.monotonic() + float(timeout_seconds)
    sleep_for = max(float(poll_interval_seconds), 0.05)
    while time.monotonic() < deadline:
        try:
            polled = get_decision(approval_id)
        except Exception as exc:
            Log.warning(f'[training-core] approval_gate: get_decision raised: {exc}')
            return DecisionResult(status=STATUS_UNAVAILABLE, approval_id=approval_id, reason=str(exc))
        if polled.unavailable:
            time.sleep(sleep_for)
            continue
        if polled.status in _TERMINAL_STATUSES:
            return polled
        time.sleep(sleep_for)

    return DecisionResult(status=STATUS_PENDING, approval_id=approval_id, raw=raw)


def get_decision(approval_id: str) -> DecisionResult:
    """查询 Guard 业务审批状态。

    Args:
        approval_id: 审批单 ID。

    Returns:
        当前审批决策结论；ID 缺失或审批服务异常时为 unavailable。
    """
    if not approval_id:
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id='', reason='approval_id required')
    try:
        from src.plugin_sdk.services.business_approval import status as approval_status
        raw = approval_status(str(approval_id))
    except Exception as exc:
        Log.warning(f'[training-core] approval_gate: get_decision raised approval_id={approval_id}: {exc}')
        return DecisionResult(status=STATUS_UNAVAILABLE, approval_id=str(approval_id), reason=str(exc))
    status = _normalize_status(raw.status)
    return DecisionResult(status=status, approval_id=str(approval_id), reason=raw.resolution_note or raw.reason, raw=raw)


__all__ = (
    'DecisionResult',
    'request_approval',
    'get_decision',
    'STATUS_APPROVED',
    'STATUS_DENIED',
    'STATUS_PENDING',
    'STATUS_EXPIRED',
    'STATUS_UNAVAILABLE',
)
