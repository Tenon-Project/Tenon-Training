"""项目密钥列表查询参数的解析契约。"""
from dataclasses import dataclass

from src.plugin_sdk.http import HttpRequest

from ..exceptions import UnknownFieldError, ValidationError


@dataclass(frozen=True, slots=True)
class ProjectSecretListQuery:
    """项目密钥列表的查询条件。"""

    include_revoked: bool = False

    @classmethod
    def parse(cls, request: HttpRequest) -> 'ProjectSecretListQuery':
        """从 HTTP 请求的查询串解析密钥列表条件。

        Args:
            request: 插件 SDK 的 HTTP 请求对象，只读取其 GET 查询参数。

        Returns:
            解析后的查询实例；未提供 include_revoked 时返回默认实例。

        Raises:
            UnknownFieldError: 出现 include_revoked 之外的未知参数。
            ValidationError: include_revoked 重复出现或不是可识别的布尔字面量。
        """
        unknown = set(request.GET.keys()) - {'include_revoked'}
        if unknown:
            raise UnknownFieldError(unknown)
        values = request.GET.getlist('include_revoked')
        if len(values) > 1:
            raise ValidationError('include_revoked 只能提供一次')
        if not values:
            return cls()
        value = values[0].strip().lower()
        if value not in {'1', 'true', 'yes', '0', 'false', 'no'}:
            raise ValidationError('include_revoked 必须是布尔值')
        return cls(include_revoked=value in {'1', 'true', 'yes'})
