"""training-cvat 领域异常体系。

所有插件异常继承 TrainingCvatError，携带业务 code 与 HTTP 状态码，
可经 to_envelope 转换为统一错误响应结构。
"""

from __future__ import annotations


class TrainingCvatError(Exception):
    """training-cvat 领域异常基类。

    子类通过类属性覆盖默认 code 与 http_status；
    实例化参数可针对单次抛出覆盖两者。
    """

    code = 'training_cvat.error'
    http_status = 400

    def __init__(self, message: str = '', *, code: str = '', http_status: int = 0):
        """初始化异常。

        Args:
            message: 面向用户的错误描述。
            code: 可选，覆盖默认业务错误码。
            http_status: 可选，覆盖默认 HTTP 状态码（0 表示不覆盖）。
        """
        super().__init__(message)
        self.message = str(message or '')
        if code:
            self.code = code
        if http_status:
            self.http_status = int(http_status)

    def to_envelope(self) -> dict[str, object]:
        """构造统一错误载荷。

        Returns:
            包含业务 code 与 message 的字典。
        """
        return {'code': self.code, 'message': self.message or self.code}


class CvatValidationError(TrainingCvatError):
    """请求参数或数据校验失败。"""

    code = 'training_cvat.validation_error'


class CvatNotFound(TrainingCvatError):
    """目标资源不存在。"""

    code = 'training_cvat.not_found'
    http_status = 404


class CvatForbidden(TrainingCvatError):
    """当前用户无权执行该操作。"""

    code = 'training_cvat.forbidden'
    http_status = 403


class CvatConflict(TrainingCvatError):
    """并发冲突或版本号不匹配。"""

    code = 'training_cvat.conflict'
    http_status = 409


class CvatProtocolError(TrainingCvatError):
    """与 CVAT 服务通信的协议错误。"""

    code = 'training_cvat.protocol_error'
    http_status = 502


class CvatUpstreamUnavailable(TrainingCvatError):
    """CVAT 上游服务不可用。"""

    code = 'training_cvat.upstream_unavailable'
    http_status = 503


__all__ = (
    'CvatConflict',
    'CvatForbidden',
    'CvatNotFound',
    'CvatProtocolError',
    'CvatUpstreamUnavailable',
    'CvatValidationError',
    'TrainingCvatError',
)
