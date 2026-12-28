"""运行搜索查询 DSL 解析器。

将用户提交的搜索字符串解析为 typed AST，供 ``run_search`` 服务编译为
Django ORM 查询。**不使用 MLflow 的 SQL 子集 DSL**，改用更受限、
更类型安全的表达式语法。

支持的语法（BNF）::

    query        := clause (LOGIC clause)*
    clause       := predicate | '(' query ')'
    predicate    := field op value
    field        := IDENT ('.' IDENT)*
    op           := '=' | '!=' | '<' | '<=' | '>' | '>=' | 'like' | 'in'
    value        := STRING | NUMBER | 'true' | 'false' | 'null'
                  | '[' value (',' value)* ']'
    LOGIC        := 'and' | 'or'

支持的字段命名空间：
- ``status`` — TrackingRun.status（str）
- ``framework`` — TrackingRun.framework（str）
- ``source`` — TrackingRun.source（str）
- ``name`` — TrackingRun.name（str，支持 like）
- ``tag.<key>`` — TrackingTag.value_text（str）
- ``param.<key>`` — TrackingParam.value_text（str，数值类参数自动按数值比较）
- ``metric.<name>.min`` / ``metric.<name>.max`` / ``metric.<name>.last``
  — TrackingMetricSample 聚合值（数值）

安全要点：
- 未知字段默认拒绝（default reject unknown）。
- ``like`` 值使用受限通配（``*`` → ``.*``，``?`` → ``.``），禁止完整正则。
- 数值比较时若 param 值不可解析为数值则视为不匹配。
- 最大条件数、最大 IN 列表长度、字段名长度有上限。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from ..exceptions import ValidationError


MAX_CLAUSES = 32
MAX_IN_VALUES = 50
MAX_FIELD_LENGTH = 160
MAX_STRING_VALUE_LENGTH = 500

_LOGIC_OPS = frozenset({'and', 'or'})
_COMPARISON_OPS = frozenset({'=', '!=', '<', '<=', '>', '>=', 'like', 'in'})
_STR_OPS = frozenset({'=', '!=', 'like'})
_NUM_FIELDS = frozenset({'metric'})  # metric.* 走数值比较
_TAG_PREFIX = 'tag.'
_PARAM_PREFIX = 'param.'
_METRIC_PREFIX = 'metric.'

_TOKEN_RE = re.compile(
    r'\s*('
    r'(?P<lparen>\()|'
    r'(?P<rparen>\))|'
    r'(?P<comma>,)|'
    r'(?P<bracket_open>\[)|'
    r'(?P<bracket_close>\])|'
    r'(?P<op><=|>=|!=|=|<|>|(?P<like_kw>like)|(?P<in_kw>in))|'
    r'(?P<logic>\band\b|\bor\b)|'
    r'(?P<number>-?\d+(?:\.\d+)?)|'
    r'(?P<string>"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')|'
    r'(?P<bool_kw>true|false)|'
    r'(?P<null_kw>null)|'
    r'(?P<ident>[A-Za-z_][A-Za-z0-9_.\-]*)'
    r')\s*'
)


@dataclass(frozen=True)
class Predicate:
    """单个比较谓词。"""

    field: str
    op: str
    value: Any
    namespace: str  # status | framework | source | name | tag | param | metric
    sub_key: str = ''  # tag/param 的 key 或 metric 的 name.aggregator


@dataclass
class LogicNode:
    """逻辑组合节点。"""

    op: str  # and | or
    children: list[Any] = field(default_factory=list)


@dataclass
class QueryAST:
    """解析后的查询 AST。"""

    root: Any  # Predicate | LogicNode | None


def _tokenize(text: str) -> list[tuple[str, str]]:
    """词法分析，返回 (kind, value) 列表。"""
    tokens: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        match = _TOKEN_RE.match(text, pos)
        if not match or match.end() == pos:
            remaining = text[pos:].strip()
            if remaining:
                raise ValidationError(f'搜索 DSL 词法错误，无法识别: {remaining[:40]!r}')
            break
        pos = match.end()
        for name, value in match.groupdict().items():
            if value is None:
                continue
            if name == 'like_kw':
                tokens.append(('op', 'like'))
            elif name == 'in_kw':
                tokens.append(('op', 'in'))
            elif name == 'logic':
                tokens.append(('logic', value.lower()))
            elif name in ('number', 'string', 'ident', 'op', 'lparen', 'rparen',
                          'comma', 'bracket_open', 'bracket_close', 'bool_kw', 'null_kw'):
                if name == 'string':
                    value = value[1:-1].encode('utf-8').decode('unicode_escape')
                tokens.append((name, value))
            break
    return tokens


def _parse_field(field_str: str) -> tuple[str, str, str]:
    """解析字段名，返回 (namespace, sub_key, field_path)。"""
    if not field_str or len(field_str) > MAX_FIELD_LENGTH:
        raise ValidationError(f'字段名非法: {field_str!r}')
    parts = field_str.split('.')
    namespace = parts[0]
    if namespace not in ('status', 'framework', 'source', 'name', 'tag', 'param', 'metric'):
        raise ValidationError(f'未知字段命名空间: {namespace!r}')
    if namespace in ('tag', 'param'):
        if len(parts) < 2:
            raise ValidationError(f'{namespace} 字段需指定 key，如 {namespace}.lr')
        sub_key = '.'.join(parts[1:])
        if not sub_key or len(sub_key) > MAX_FIELD_LENGTH:
            raise ValidationError(f'{namespace} 子键非法')
        return namespace, sub_key, field_str
    if namespace == 'metric':
        if len(parts) < 3:
            raise ValidationError('metric 字段需指定 name.aggregator，如 metric.loss.last')
        name = parts[1]
        aggregator = parts[2]
        if aggregator not in ('min', 'max', 'last'):
            raise ValidationError(f'metric 聚合器非法: {aggregator!r}，支持 min/max/last')
        return namespace, f'{name}.{aggregator}', field_str
    if len(parts) > 1:
        raise ValidationError(f'{namespace} 字段不接受子键')
    return namespace, '', field_str


def _coerce_value(value: Any, namespace: str, op: str) -> Any:
    """根据字段命名空间和操作符校验值类型。"""
    if op == 'in':
        if not isinstance(value, list):
            raise ValidationError('in 操作符需要列表值')
        if not value:
            raise ValidationError('in 列表不能为空')
        if len(value) > MAX_IN_VALUES:
            raise ValidationError(f'in 列表长度不能超过 {MAX_IN_VALUES}')
        return [_coerce_value(v, namespace, '=') for v in value]
    if op == 'like':
        if not isinstance(value, str):
            raise ValidationError('like 操作符需要字符串值')
        if len(value) > MAX_STRING_VALUE_LENGTH:
            raise ValidationError(f'like 值长度不能超过 {MAX_STRING_VALUE_LENGTH}')
        return wildcard_to_regex(value)
    if op in ('<', '<=', '>', '>='):
        if not isinstance(value, (int, float)):
            raise ValidationError(f'{op} 操作符需要数值')
        return value
    if isinstance(value, bool):
        if namespace not in ('status',):
            raise ValidationError(f'{namespace} 字段不接受布尔值')
        return str(value).lower()
    if isinstance(value, (int, float)):
        if namespace in ('status', 'framework', 'source', 'name', 'tag'):
            raise ValidationError(f'{namespace} 字段不接受数值')
        return value
    if isinstance(value, str):
        if len(value) > MAX_STRING_VALUE_LENGTH:
            raise ValidationError(f'字符串值长度不能超过 {MAX_STRING_VALUE_LENGTH}')
        return value
    if value is None:
        if namespace in ('metric',):
            return None
        return None
    return value


def wildcard_to_regex(pattern: str) -> str:
    """将受限通配符转为正则（``*`` → ``.*``，``?`` → ``.``）。"""
    escaped = re.escape(pattern)
    escaped = escaped.replace(r'\*', '.*').replace(r'\?', '.')
    return escaped


class _Parser:
    """递归下降解析器。"""

    def __init__(self, tokens: list[tuple[str, str]]):
        """保存 token 流并初始化游标。"""
        self._tokens = tokens
        self._pos = 0

    def _peek(self) -> tuple[str, str] | None:
        """查看当前 token；流耗尽时返回 None。"""
        if self._pos < len(self._tokens):
            return self._tokens[self._pos]
        return None

    def _next(self) -> tuple[str, str]:
        """消费并返回当前 token；流耗尽时报错。"""
        if self._pos >= len(self._tokens):
            raise ValidationError('搜索 DSL 意外结束')
        token = self._tokens[self._pos]
        self._pos += 1
        return token

    def parse(self) -> QueryAST:
        """解析完整 token 流为 QueryAST；末尾残留 token 时报错。"""
        if not self._tokens:
            return QueryAST(root=None)
        root = self._parse_query()
        if self._pos < len(self._tokens):
            raise ValidationError(f'搜索 DSL 末尾有未消费 token: {self._tokens[self._pos:]!r}')
        return QueryAST(root=root)

    def _parse_query(self) -> Any:
        """解析子句序列并按 and/or 左结合组装逻辑节点。"""
        node = self._parse_clause()
        while True:
            peek = self._peek()
            if peek is None or peek[0] != 'logic':
                break
            op = self._next()[1]
            right = self._parse_clause()
            if isinstance(node, LogicNode) and node.op == op:
                node.children.append(right)
            else:
                node = LogicNode(op=op, children=[node, right])
        return node

    def _parse_clause(self) -> Any:
        """解析单个子句：括号分组或谓词。"""
        peek = self._peek()
        if peek is None:
            raise ValidationError('搜索 DSL 意外结束')
        if peek[0] == 'lparen':
            self._next()
            node = self._parse_query()
            close = self._next()
            if close[0] != 'rparen':
                raise ValidationError('缺少右括号 )')
            return node
        return self._parse_predicate()

    def _parse_predicate(self) -> Predicate:
        """解析「字段 操作符 值」谓词并校验值类型。"""
        field_token = self._next()
        if field_token[0] != 'ident':
            raise ValidationError(f'谓词应以字段名开头，实际: {field_token!r}')
        namespace, sub_key, field_path = _parse_field(field_token[1])

        op_token = self._next()
        if op_token[0] != 'op':
            raise ValidationError(f'谓词缺少操作符，实际: {op_token!r}')
        op = op_token[1]
        if op not in _COMPARISON_OPS:
            raise ValidationError(f'非法操作符: {op!r}')

        value = self._parse_value()
        coerced = _coerce_value(value, namespace, op)
        return Predicate(field=field_path, op=op, value=coerced,
                         namespace=namespace, sub_key=sub_key)

    def _parse_value(self) -> Any:
        """解析值：列表、字符串、数字、布尔、null；标识符拒绝。"""
        token = self._next()
        if token[0] == 'bracket_open':
            items: list[Any] = []
            while True:
                peek = self._peek()
                if peek is None:
                    raise ValidationError('in 列表缺少右括号 ]')
                if peek[0] == 'bracket_close':
                    self._next()
                    break
                items.append(self._parse_value())
                peek = self._peek()
                if peek is not None and peek[0] == 'comma':
                    self._next()
            return items
        if token[0] == 'string':
            return token[1]
        if token[0] == 'number':
            text = token[1]
            return float(text) if '.' in text else int(text)
        if token[0] == 'bool_kw':
            return token[1] == 'true'
        if token[0] == 'null_kw':
            return None
        if token[0] == 'ident':
            raise ValidationError(f'值位置不接受标识符: {token[1]!r}，需用引号包裹字符串')
        raise ValidationError(f'值非法: {token!r}')


def _count_predicates(node: Any) -> int:
    """统计 AST 中谓词数量。"""
    if node is None:
        return 0
    if isinstance(node, Predicate):
        return 1
    if isinstance(node, LogicNode):
        return sum(_count_predicates(c) for c in node.children)
    return 0


def parse_search_query(query: str) -> QueryAST:
    """解析搜索查询字符串，返回 typed AST。

    Args:
        query: 搜索表达式，如 ``status = "completed" and param.lr > 0.001``。

    Returns:
        QueryAST，root 为 Predicate / LogicNode / None。

    Raises:
        ValidationError: 语法错误、未知字段、非法操作符或值类型不匹配。
    """
    if not query or not query.strip():
        return QueryAST(root=None)
    if len(query) > 2000:
        raise ValidationError('搜索查询过长（上限 2000 字符）')
    tokens = _tokenize(query)
    parser = _Parser(tokens)
    ast = parser.parse()
    count = _count_predicates(ast.root)
    if count > MAX_CLAUSES:
        raise ValidationError(f'搜索条件数不能超过 {MAX_CLAUSES}')
    return ast


__all__ = [
    'Predicate',
    'LogicNode',
    'QueryAST',
    'parse_search_query',
    'MAX_CLAUSES',
    'MAX_IN_VALUES',
]
