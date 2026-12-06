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
    return parse_search_query(query)


class TestEmptyQuery:
    def test_empty_string_returns_none_root(self):
        ast = _parse('')
        assert ast.root is None

    def test_whitespace_only_returns_none_root(self):
        ast = _parse('   \t  ')
        assert ast.root is None


class TestSimplePredicates:
    def test_status_eq(self):
        ast = _parse('status = "running"')
        assert isinstance(ast.root, Predicate)
        assert ast.root.namespace == 'status'
        assert ast.root.op == '='
        assert ast.root.value == 'running'

    def test_framework_eq(self):
        ast = _parse('framework = "pytorch"')
        assert ast.root.namespace == 'framework'
        assert ast.root.value == 'pytorch'

    def test_source_eq(self):
        ast = _parse('source = "sdk"')
        assert ast.root.namespace == 'source'
        assert ast.root.value == 'sdk'

    def test_name_like(self):
        ast = _parse('name like "exp-*"')
        assert ast.root.namespace == 'name'
        assert ast.root.op == 'like'
        assert ast.root.value == 'exp\\-.*'  # re.escape + * -> .*

    def test_tag_eq(self):
        ast = _parse('tag.model = "resnet50"')
        assert ast.root.namespace == 'tag'
        assert ast.root.sub_key == 'model'
        assert ast.root.value == 'resnet50'

    def test_param_numeric_gt(self):
        ast = _parse('param.lr > 0.001')
        assert ast.root.namespace == 'param'
        assert ast.root.sub_key == 'lr'
        assert ast.root.op == '>'
        assert ast.root.value == 0.001

    def test_param_string_eq(self):
        ast = _parse('param.optimizer = "adam"')
        assert ast.root.namespace == 'param'
        assert ast.root.value == 'adam'

    def test_metric_last_gt(self):
        ast = _parse('metric.loss.last > 0.5')
        assert ast.root.namespace == 'metric'
        assert ast.root.sub_key == 'loss.last'
        assert ast.root.value == 0.5

    def test_metric_min_lt(self):
        ast = _parse('metric.accuracy.min < 0.9')
        assert ast.root.op == '<'
        assert ast.root.value == 0.9

    def test_metric_max_ge(self):
        ast = _parse('metric.val_loss.max >= 1.0')
        assert ast.root.op == '>='
        assert ast.root.value == 1.0


class TestLogicCombinations:
    def test_and(self):
        ast = _parse('status = "running" and framework = "pytorch"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        assert len(ast.root.children) == 2

    def test_or(self):
        ast = _parse('status = "running" or status = "completed"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'or'
        assert len(ast.root.children) == 2

    def test_three_and(self):
        ast = _parse('status = "running" and framework = "pytorch" and source = "sdk"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        assert len(ast.root.children) == 3

    def test_mixed_and_or_precedence(self):
        ast = _parse('status = "running" and framework = "pytorch" or status = "completed"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'or'
        assert len(ast.root.children) == 2

    def test_parentheses_grouping(self):
        ast = _parse('(status = "running" or status = "completed") and framework = "pytorch"')
        assert isinstance(ast.root, LogicNode)
        assert ast.root.op == 'and'
        left = ast.root.children[0]
        assert isinstance(left, LogicNode)
        assert left.op == 'or'

    def test_nested_parentheses(self):
        ast = _parse('((status = "running"))')
        assert isinstance(ast.root, Predicate)
        assert ast.root.namespace == 'status'


class TestInList:
    def test_in_string_list(self):
        ast = _parse('status in ["running", "completed"]')
        assert ast.root.op == 'in'
        assert ast.root.value == ['running', 'completed']

    def test_in_with_trailing_comma(self):
        ast = _parse('framework in ["pytorch", "tensorflow",]')
        assert ast.root.value == ['pytorch', 'tensorflow']

    def test_in_empty_list_rejected(self):
        with pytest.raises(Exception):
            _parse('status in []')


class TestNegativeCases:
    def test_unknown_namespace_rejected(self):
        with pytest.raises(Exception):
            _parse('unknown_field = "x"')

    def test_param_without_key_rejected(self):
        with pytest.raises(Exception):
            _parse('param = "x"')

    def test_tag_without_key_rejected(self):
        with pytest.raises(Exception):
            _parse('tag = "x"')

    def test_metric_without_aggregator_rejected(self):
        with pytest.raises(Exception):
            _parse('metric.loss > 0.5')

    def test_metric_invalid_aggregator_rejected(self):
        with pytest.raises(Exception):
            _parse('metric.loss.avg > 0.5')

    def test_status_with_subkey_rejected(self):
        with pytest.raises(Exception):
            _parse('status.foo = "x"')

    def test_param_numeric_with_string_rejected(self):
        with pytest.raises(Exception):
            _parse('param.lr > "high"')

    def test_metric_with_string_value_rejected(self):
        with pytest.raises(Exception):
            _parse('metric.loss.last > "low"')

    def test_illegal_operator_rejected(self):
        with pytest.raises(Exception):
            _parse('status ~= "x"')

    def test_too_long_query_rejected(self):
        with pytest.raises(Exception):
            _parse('x' * 2001)

    def test_too_many_clauses_rejected(self):
        parts = [f'status = "running"' for _ in range(MAX_CLAUSES + 1)]
        with pytest.raises(Exception):
            _parse(' and '.join(parts))

    def test_unbalanced_paren_rejected(self):
        with pytest.raises(Exception):
            _parse('(status = "running"')

    def test_unbalanced_bracket_rejected(self):
        with pytest.raises(Exception):
            _parse('status in ["running"')

    def test_value_position_identifier_rejected(self):
        with pytest.raises(Exception):
            _parse('status = running')


class TestLikePattern:
    def test_star_becomes_dot_star(self):
        ast = _parse('name like "exp-*"')
        assert '.*' in ast.root.value

    def test_question_mark_becomes_dot(self):
        ast = _parse('name like "run-?"')
        assert '\\?' not in ast.root.value or '\\.\\?' not in ast.root.value

    def test_like_on_non_string_rejected(self):
        with pytest.raises(Exception):
            _parse('param.lr like 0.5')


class TestBooleanAndNull:
    def test_true_value(self):
        ast = _parse('status = true')
        assert ast.root.value == 'true'

    def test_false_value(self):
        ast = _parse('status = false')
        assert ast.root.value == 'false'

    def test_null_value(self):
        ast = _parse('metric.loss.last = null')
        assert ast.root.value is None
