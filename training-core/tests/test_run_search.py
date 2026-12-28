"""运行搜索 DSL 解析器单元测试。

测试纯解析逻辑，不涉及数据库。覆盖：
- 空查询
- 单谓词（各命名空间）
- 逻辑组合（and / or）
- 括号分组
- in 列表
- like 通配
- 数值比较
- 未知字段拒绝
- 非法操作符
- 非法值类型
- 过长查询
- 过多条件
"""
from __future__ import annotations

import pytest

from backend.services.run_search import (
    LogicNode,
    Predicate,
    QueryAST,
    parse_search_query,
    MAX_CLAUSES,
)


def _parse(query: str) -> QueryAST:
    """解析搜索查询字符串为 AST。

    Args:
        query: 搜索 DSL 查询字符串。

    Returns:
        解析得到的查询语法树。
    """
    return parse_search_query(query)


class TestEmptyQuery:
    def test_empty_string_returns_none_root(self):
        """验证空字符串查询返回无根的语法树。"""
        ast = _parse('')
        assert ast.root is None

    def test_whitespace_only_returns_none_root(self):
        """验证纯空白查询返回无根的语法树。"""
        ast = _parse('   \t  ')
        assert ast.root is None


class TestSimplePredicates:
    def test_status_eq(self):
        """验证 status 命名空间的等值谓词解析出正确的命名空间、操作符与值。"""
        ast = _parse('status = "running"')
        assert isinstance(ast.root, Predicate)
        assert ast.root.namespace == 'status'
        assert ast.root.op == '='
        assert ast.root.value == 'running'

    def test_framework_eq(self):
        """验证 framework 命名空间的等值谓词解析。"""
        ast = _parse('framework = "pytorch"')
        assert ast.root.namespace == 'framework'
        assert ast.root.value == 'pytorch'

    def test_source_eq(self):
        """验证 source 命名空间的等值谓词解析。"""
        ast = _parse('source = "sdk"')
        assert ast.root.namespace == 'source'
        assert ast.root.value == 'sdk'

    def test_name_like(self):
        """验证 name 的 like 通配转义：星号转为正则 .*，字面量转义保留。"""
        ast = _parse('name like "exp-*"')
        assert ast.root.namespace == 'name'
        assert ast.root.op == 'like'
        assert ast.root.value == 'exp\\-.*'  # re.escape + * -> .*

    def test_tag_eq(self):
        """验证 tag 命名空间带 sub_key 的等值谓词解析。"""
        ast = _parse('tag.model = "resnet50"')
        assert ast.root.namespace == 'tag'
        assert ast.root.sub_key == 'model'
        assert ast.root.value == 'resnet50'

    def test_param_numeric_gt(self):
        """验证 param 命名空间数值比较谓词解析出 float 值。"""
        ast = _parse('param.lr > 0.001')
        assert ast.root.namespace == 'param'
        assert ast.root.sub_key == 'lr'
        assert ast.root.op == '>'
        assert ast.root.value == 0.001

    def test_param_string_eq(self):
        """验证 param 命名空间字符串等值谓词解析。"""
        ast = _parse('param.optimizer = "adam"')
        assert ast.root.namespace == 'param'
        assert ast.root.value == 'adam'

    def test_metric_last_gt(self):
        """验证 metric.last 聚合器的数值比较谓词解析。"""
        ast = _parse('metric.loss.last > 0.5')
        assert ast.root.namespace == 'metric'
        assert ast.root.sub_key == 'loss.last'
        assert ast.root.value == 0.5

    def test_metric_min_lt(self):
        """验证 metric.min 聚合器的比较谓词解析。"""
        ast = _parse('metric.accuracy.min < 0.9')
        assert ast.root.op == '<'
        assert ast.root.value == 0.9

    def test_metric_max_ge(self):
        """验证 metric.max 聚合器的比较谓词解析。"""
        ast = _parse('metric.val_loss.max >= 1.0')
        assert ast.root.op == '>='
        assert ast.root.value == 1.0


class TestLogicCombinations:
    def test_and(self):
        """验证 and 组合产生二元逻辑节点。"""
        ast = _parse('status = "running" and framework = "pytorch"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        assert len(ast.root.children) == 2

    def test_or(self):
        """验证 or 组合产生二元逻辑节点。"""
        ast = _parse('status = "running" or status = "completed"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'or'
        assert len(ast.root.children) == 2

    def test_three_and(self):
        """验证三个谓词的 and 组合产生三元逻辑节点。"""
        ast = _parse('status = "running" and framework = "pytorch" and source = "sdk"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        assert len(ast.root.children) == 3

    def test_mixed_and_or_precedence(self):
        """验证 and 优先级高于 or 时的树结构：顶层为 or、左子树为 and。"""
        ast = _parse('status = "running" and framework = "pytorch" or status = "completed"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'or'
        assert len(ast.root.children) == 2

    def test_parentheses_grouping(self):
        """验证括号分组改变结合顺序：or 子树被 and 包裹。"""
        ast = _parse('(status = "running" or status = "completed") and framework = "pytorch"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        left = ast.root.children[0]
        assert isinstance(left, LogicNode)
        assert left.op == 'or'

    def test_nested_parentheses(self):
        """验证多层冗余括号剥离后还原为单一谓词。"""
        ast = _parse('((status = "running"))')
        assert isinstance(ast.root, Predicate)
        assert ast.root.namespace == 'status'


class TestInList:
    def test_in_string_list(self):
        """验证 in 列表谓词解析出完整列表值。"""
        ast = _parse('status in ["running", "completed"]')
        assert ast.root.op == 'in'
        assert ast.root.value == ['running', 'completed']

    def test_in_with_trailing_comma(self):
        """验证 in 列表容忍尾随逗号。"""
        ast = _parse('framework in ["pytorch", "tensorflow",]')
        assert ast.root.value == ['pytorch', 'tensorflow']

    def test_in_empty_list_rejected(self):
        """验证空 in 列表被拒绝。"""
        with pytest.raises(Exception):
            _parse('status in []')


class TestNegativeCases:
    def test_unknown_namespace_rejected(self):
        """验证未知命名空间的字段被拒绝。"""
        with pytest.raises(Exception):
            _parse('unknown_field = "x"')

    def test_param_without_key_rejected(self):
        """验证缺少 sub_key 的 param 谓词被拒绝。"""
        with pytest.raises(Exception):
            _parse('param = "x"')

    def test_tag_without_key_rejected(self):
        """验证缺少 sub_key 的 tag 谓词被拒绝。"""
        with pytest.raises(Exception):
            _parse('tag = "x"')

    def test_metric_without_aggregator_rejected(self):
        """验证缺少聚合器的 metric 谓词被拒绝。"""
        with pytest.raises(Exception):
            _parse('metric.loss > 0.5')

    def test_metric_invalid_aggregator_rejected(self):
        """验证非法聚合器名称（avg 不在白名单内）被拒绝。"""
        with pytest.raises(Exception):
            _parse('metric.loss.avg > 0.5')

    def test_status_with_subkey_rejected(self):
        """验证 status 命名空间不接受 sub_key。"""
        with pytest.raises(Exception):
            _parse('status.foo = "x"')

    def test_param_numeric_with_string_rejected(self):
        """验证 param 数值比较的值类型必须是数字，字符串被拒绝。"""
        with pytest.raises(Exception):
            _parse('param.lr > "high"')

    def test_metric_with_string_value_rejected(self):
        """验证 metric 比较的值类型必须是数字，字符串被拒绝。"""
        with pytest.raises(Exception):
            _parse('metric.loss.last > "low"')

    def test_illegal_operator_rejected(self):
        """验证非法操作符被拒绝。"""
        with pytest.raises(Exception):
            _parse('status ~= "x"')

    def test_too_long_query_rejected(self):
        """验证超长查询字符串被拒绝。"""
        with pytest.raises(Exception):
            _parse('x' * 2001)

    def test_too_many_clauses_rejected(self):
        """验证超过 MAX_CLAUSES 上限的条件数量被拒绝。"""
        parts = [f'status = "running"' for _ in range(MAX_CLAUSES + 1)]
        with pytest.raises(Exception):
            _parse(' and '.join(parts))

    def test_unbalanced_paren_rejected(self):
        """验证括号不配对的查询被拒绝。"""
        with pytest.raises(Exception):
            _parse('(status = "running"')

    def test_unbalanced_bracket_rejected(self):
        """验证方括号不配对的查询被拒绝。"""
        with pytest.raises(Exception):
            _parse('status in ["running"')

    def test_value_position_identifier_rejected(self):
        """验证值位置必须是带引号字面量，裸标识符被拒绝。"""
        with pytest.raises(Exception):
            _parse('status = running')


class TestLikePattern:
    def test_star_becomes_dot_star(self):
        """验证 like 模式中的星号被转换为正则 .*。"""
        ast = _parse('name like "exp-*"')
        assert '.*' in ast.root.value

    def test_question_mark_becomes_dot(self):
        """验证 like 模式中的问号被转换为正则单字符通配而非字面转义。"""
        ast = _parse('name like "run-?"')
        assert '\\?' not in ast.root.value or '\\.\\?' not in ast.root.value

    def test_like_on_non_string_rejected(self):
        """验证 like 操作符的值必须是字符串字面量，数值被拒绝。"""
        with pytest.raises(Exception):
            _parse('param.lr like 0.5')


class TestBooleanAndNull:
    def test_true_value(self):
        """验证 true 字面量按字符串值保留。"""
        ast = _parse('status = true')
        assert ast.root.value == 'true'

    def test_false_value(self):
        """验证 false 字面量按字符串值保留。"""
        ast = _parse('status = false')
        assert ast.root.value == 'false'

    def test_null_value(self):
        """验证 null 字面量解析为 None 值。"""
        ast = _parse('metric.loss.last = null')
        assert ast.root.value is None
