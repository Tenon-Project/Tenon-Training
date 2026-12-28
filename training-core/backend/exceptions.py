"""training-core 领域异常层次。

每类异常携带稳定的错误码与 HTTP 状态码，供 API 层统一转换为错误信封。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional


class TrainingCoreError(Exception):
    """training-core 领域异常基类。

    Attributes:
        code: 稳定错误码。
        http_status: 对应的 HTTP 状态码。
        message: 面向用户的错误信息。
    """

    code: str = 'training.error'
    http_status: int = 400

    def __init__(self, message: str = '', *, code: str = '', http_status: int = 0):
        """保存消息，并按需覆盖错误码与 HTTP 状态。"""
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if http_status:
            self.http_status = http_status

    def to_envelope(self) -> dict:
        """转换为跨进程传递的错误信封。"""
        return {
            'code': self.code,
            'message': self.message or self.code,
        }


class NotFound(TrainingCoreError):
    """目标资源不存在。"""

    code = 'training.not_found'
    http_status = 404


class Forbidden(TrainingCoreError):
    """已认证但无权访问目标资源。"""

    code = 'training.forbidden'
    http_status = 403


class ApprovalRejected(Forbidden):
    """审批被拒绝。"""

    code = 'training.approval_rejected'


class ApprovalPending(TrainingCoreError):
    """操作已受理但仍在等待审批。"""

    code = 'training.approval_pending'
    http_status = 202

    def __init__(self, approval_id: str):
        """保存审批单 id；消息为固定文案。"""
        super().__init__('等待审批')
        self.approval_id = approval_id


class Conflict(TrainingCoreError):
    """与当前资源状态冲突。"""

    code = 'training.conflict'
    http_status = 409


class ValidationError(TrainingCoreError):
    """请求参数或领域取值校验失败。"""

    code = 'training.validation_error'
    http_status = 400


class UpstreamUnavailable(TrainingCoreError):
    """上游依赖不可用。"""

    code = 'training.upstream_unavailable'
    http_status = 503


class StorageQuotaUnconfigured(UpstreamUnavailable):
    """存储配额未配置，无法执行需要配额的写操作。"""

    code = 'training.storage_quota_unconfigured'


class RunnerDatasetIntegrityError(ValidationError):
    """数据集派发无法校验其完整版本或已物化内容。"""


class RunnerDatasetLimitError(ValidationError):
    """完整数据集超出有界的训练派发策略上限。"""


class ImportCancelled(TrainingCoreError):
    """导入被用户取消；不是失败，作业终态记为 cancelled。"""

    code = 'training.import_cancelled'
    http_status = 409


class UnknownFieldError(ValidationError):
    """请求含未声明的字段。"""

    code = 'training.unknown_fields'

    def __init__(self, fields):
        """保存排序后的未知字段列表并生成消息。"""
        self.fields = sorted(fields)
        super().__init__(f'未知字段: {", ".join(self.fields)}')


class MissingFieldError(ValidationError):
    """请求缺少必填字段。"""

    code = 'training.missing_fields'

    def __init__(self, fields):
        """保存排序后的缺失字段列表并生成消息。"""
        self.fields = sorted(fields)
        super().__init__(f'缺少必填字段: {", ".join(self.fields)}')


class InsufficientProjectQuota(Conflict):
    """项目资源池余额不足。"""

    code = 'training.insufficient_project_quota'

    def __init__(self, *, requested: Decimal, remaining: Decimal):
        """保存请求量与剩余额度并生成消息。"""
        self.requested = Decimal(requested)
        self.remaining = Decimal(remaining)
        super().__init__(f'项目池余额不足：请求 {self.requested}，剩余 {self.remaining}')


class InsufficientUserQuota(Conflict):
    """用户资源池余额不足。"""

    code = 'training.insufficient_user_quota'

    def __init__(self, *, requested: Decimal, remaining: Decimal):
        """保存请求量与剩余额度并生成消息。"""
        self.requested = Decimal(requested)
        self.remaining = Decimal(remaining)
        super().__init__(f'用户池余额不足：请求 {self.requested}，剩余 {self.remaining}')


class OverCommittedError(Conflict):
    """项目已超额提交，新任务被拒绝。"""

    code = 'training.over_committed'

    def __init__(self, project_id: str = ''):
        """保存项目 id；消息为固定文案。"""
        self.project_id = str(project_id or '')
        super().__init__('项目已超额提交，新任务被拒绝，请等待在飞任务结算')


class IdempotencyConflict(Conflict):
    """同一幂等键携带了不同的请求内容。"""

    code = 'training.idempotency_conflict'


class OptimisticLockConflict(Conflict):
    """乐观锁版本号不匹配。"""

    code = 'training.version_conflict'

    def __init__(self, *, expected: int, actual: int):
        """保存期望与实际版本号并生成消息。"""
        self.expected = int(expected)
        self.actual = int(actual)
        super().__init__(f'乐观锁冲突：期望 version={expected}，实际 version={actual}')


class InvalidStateTransition(Conflict):
    """非法的状态迁移。"""

    code = 'training.invalid_state_transition'

    def __init__(self, *, current: str, requested: str):
        """保存当前与请求状态并生成消息。"""
        self.current = str(current)
        self.requested = str(requested)
        super().__init__(f'非法状态迁移：{current} → {requested}')


class CrossPluginAuthzError(Forbidden):
    """调用方插件未被授权调用本能力。"""

    code = 'training.cross_plugin_authz'

    def __init__(self, *, caller_plugin_id: str, required: str):
        """保存调用方插件与所需权限并生成消息。"""
        self.caller_plugin_id = str(caller_plugin_id or '')
        self.required = str(required or '')
        super().__init__(f'插件 {self.caller_plugin_id} 无权调用，需 {self.required}')


class UnauthenticatedError(TrainingCoreError):
    """请求未携带有效身份。"""

    code = 'training.unauthenticated'
    http_status = 401


class IDORError(Forbidden):
    """资源不属于调用者可见范围（越权访问）。"""

    code = 'training.idor'

    def __init__(self, message: Optional[str] = None):
        """使用缺省文案或自定义消息构造越权异常。"""
        super().__init__(message or '无权访问该资源')


class HpoExecutorNotMember(IDORError):
    """HPO 执行者不是目标项目的成员。"""

    code = 'training.hpo.executor_not_member'


__all__ = (
    'TrainingCoreError',
    'NotFound',
    'Forbidden',
    'Conflict',
    'ValidationError',
    'UpstreamUnavailable',
    'UnknownFieldError',
    'MissingFieldError',
    'InsufficientProjectQuota',
    'InsufficientUserQuota',
    'OverCommittedError',
    'IdempotencyConflict',
    'OptimisticLockConflict',
    'InvalidStateTransition',
    'CrossPluginAuthzError',
    'UnauthenticatedError',
    'IDORError',
    'HpoExecutorNotMember',
)
