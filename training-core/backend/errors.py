"""训练领域用户可见错误文案的业务化与脱敏工具。

提交链、派发链等底层异常的完整细节（含堆栈）已由调用方写入服务端
日志；该模块负责把异常收敛为可展示给用户的安全文案：业务化前缀 +
脱敏短线索（URL / IPv4 / 长令牌串替换为占位符），并控制长度，避免
内部异常原文（如 ``badly formed hexadecimal UUID string``）或敏感
值直接暴露到前端。
"""
from __future__ import annotations

import re

# 用户可见步骤错误线索的最大长度：超出部分截断并补省略号。
STEP_ERROR_MAX_CHARS = 160

# 脱敏规则按序应用：先 URL（避免 URL 内嵌 IP 被二次替换），再裸 IPv4，
# 最后 base64 形态的长令牌：单段 48+ 或 48+ 连续前段 + 点分尾段（尾段可短，
# padding 锚定最后一段；点分规则在前、单段规则的后随前瞻排除「后接点分段」
# 交由点分规则整体吞掉，两条规则互斥不重复匹配；前瞻同时保证多段短尾与
# 紧邻 padding 不漏出）。padding 置于词边界之后以便紧邻吞入。
SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'https?://[^\s]+'), '[链接]'),
    (re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b'), '[地址]'),
    (re.compile(r'\b[A-Za-z0-9+/]{48,}(?:\.[A-Za-z0-9+/]{1,})+\b={0,2}'), '[令牌]'),
    (re.compile(r'\b[A-Za-z0-9+/]{48,}(?!\.[A-Za-z0-9+/]{1,})\b={0,2}'), '[令牌]'),
)


def human_step_error(prefix: str, exc: BaseException) -> str:
    """把底层异常收敛为用户可见的业务化步骤错误文案。

    完整异常与堆栈应由调用方另行写入服务端日志；本函数只返回业务化
    前缀与脱敏、截断后的短错误线索，空线索时仅返回前缀。
    """
    detail = str(exc)
    for pattern, replacement in SENSITIVE_PATTERNS:
        detail = pattern.sub(replacement, detail)
    detail = detail.strip()
    if len(detail) > STEP_ERROR_MAX_CHARS:
        detail = detail[:STEP_ERROR_MAX_CHARS] + '…'
    return f'{prefix}（{detail}）' if detail else prefix
