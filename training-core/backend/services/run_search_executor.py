"""在不可变声明式数据事实上求值有界的运行搜索 AST。"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from ..dtos import ActorContext
from ..exceptions import IDORError, ValidationError
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.run_search import SearchRunPresentation, RunSearchRepository, SearchRunRecord
from ..schemas.run_search import ComparisonFilter, RunStructuredSearch
from ..uuid_identifiers import canonical_uuid_text
from ._auth import _assert_actor_authorized
from .run_search import LogicNode, Predicate, wildcard_to_regex


MAX_SEARCH_LIMIT = 200
DEFAULT_SEARCH_LIMIT = 50
MAX_SEARCH_TEXT = 200
_SORT_FIELDS = frozenset({'created_at', 'started_at', 'name', 'status'})
_DIRECT_FIELDS = frozenset({'status', 'framework', 'source', 'name'})
_NUMERIC_VALUE_TYPES = frozenset({'int', 'float', 'decimal'})
_STRUCTURED_OPERATOR_MAP = {
    'eq': '=', 'ne': '!=', 'lt': '<', 'lte': '<=', 'gt': '>', 'gte': '>=',
    'in': 'in', 'like': 'like',
}


def _data(value=None):
    """返回传入的数据客户端；缺省时取当前插件实例的数据客户端。"""
    if value is not None:
        return value
    from .. import _get_plugin
    return _get_plugin().ctx.data


def _authorize_project(data, actor: ActorContext, project_id: str) -> None:
    """校验操作者对项目的访问权：服务调用或超管放行，其余须为项目成员。

    Args:
        data: 插件 SDK 数据客户端。
        actor: 操作者上下文。
        project_id: 项目 id。

    Raises:
        IDORError: 非项目成员时抛出。
    """
    is_service = _assert_actor_authorized(actor)
    if is_service or actor.is_superuser:
        return
    try:
        ProjectAccessRepository(data).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError('不是项目成员') from exc


def _response(
    row: SearchRunRecord, presentation: SearchRunPresentation | None = None,
) -> dict[str, object]:
    """把搜索命中行序列化为前端响应字典（可选附展示投影）。"""
    result: dict[str, object] = {
        'id': row.id, 'project_id': row.project_id, 'experiment_id': row.experiment_id,
        'job_id': row.job_id, 'name': row.name, 'status': row.status,
        'display_name': row.display_name, 'job_name': row.job_name,
        'attempt_id': row.attempt_id, 'attempt_no': presentation.attempt_no if presentation is not None else None,
        'source': row.source, 'framework': row.framework,
        'created_by_user_id': row.created_by_user_id, 'tags': dict(row.tags),
        'started_at': row.started_at.isoformat() if row.started_at else None,
        'ended_at': row.ended_at.isoformat() if row.ended_at else None,
        'created_at': row.created_at.isoformat() if row.created_at else None,
    }
    if presentation is not None:
        result['presentation'] = {
            'experiment_name': presentation.experiment_name,
            'datasets': [
                {'name': name, 'version': version}
                for name, version in presentation.datasets
            ],
            'environment': (
                {'name': presentation.environment[0], 'version': presentation.environment[1]}
                if presentation.environment is not None else None
            ),
            'latest_metric': (
                {'name': presentation.latest_metric[0], 'value': str(presentation.latest_metric[1])}
                if presentation.latest_metric is not None else None
            ),
        }
    return result


def _validate_search_text(value: object) -> str:
    """校验列表页使用的全文筛选词；仅在已授权项目事实内匹配。"""
    if value in (None, ''):
        return ''
    if not isinstance(value, str):
        raise ValidationError('text 必须是字符串')
    normalized = value.strip()
    if len(normalized) > MAX_SEARCH_TEXT:
        raise ValidationError(f'text 长度不能超过 {MAX_SEARCH_TEXT}')
    return normalized.casefold()


def _matches_search_text(row: SearchRunRecord, text: str) -> bool:
    """匹配 Run 名称、框架、来源及标签键值，不暴露内部 ID 搜索语义。"""
    if not text:
        return True
    searchable = [row.display_name, row.framework, row.source]
    for key, value in row.tags.items():
        searchable.extend((str(key), str(value)))
    return text in ' '.join(searchable).casefold()


def _run_field(row: SearchRunRecord, field: str):
    """按字段名读取运行记录的对应取值；未知字段拒绝。"""
    if field == 'status':
        return row.status
    if field == 'framework':
        return row.framework
    if field == 'source':
        return row.source
    if field == 'name':
        return row.display_name
    if field == 'created_at':
        return row.created_at
    if field == 'started_at':
        return row.started_at
    raise ValidationError(f'运行字段非法: {field}')


def _decimal(value: object) -> Decimal | None:
    """把值转换为 Decimal；无法转换时返回 None。"""
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _matches(value: object, op: str, expected: object) -> bool:
    """按操作符判定单个值是否匹配（支持 in/like/数值比较/等值）。"""
    if op == 'in':
        return value in expected
    if op == 'like':
        return isinstance(value, str) and re.search(str(expected), value) is not None
    if op in ('<', '<=', '>', '>='):
        left, right = _decimal(value), _decimal(expected)
        if left is None or right is None:
            return False
        return {'<': left < right, '<=': left <= right, '>': left > right, '>=': left >= right}[op]
    return value != expected if op == '!=' else value == expected


class _Facts:
    """搜索求值的事实集：缓存项目内运行、参数、标签与指标数据。"""

    def __init__(self, repository: RunSearchRepository, project_id: str, runs: tuple[SearchRunRecord, ...]):
        """初始化事实集。

        Args:
            repository: 运行搜索仓储。
            project_id: 项目 id。
            runs: 项目内全部运行记录。
        """
        self.repository = repository
        self.project_id = project_id
        self.runs = runs
        self.by_id = {row.id: row for row in runs}
        self.all_ids = set(self.by_id)
        self._params = None
        self._tags = None
        self._metrics = None

    @staticmethod
    def _keys(predicates: Iterable[Predicate], namespace: str) -> tuple[str, ...]:
        """收集谓词中出现的命名空间子键（metric 取 name 部分），排序去重。"""
        return tuple(sorted({
            pred.sub_key.rsplit('.', 1)[0] if namespace == 'metric' else pred.sub_key
            for pred in predicates if pred.namespace == namespace
        }))

    def load(self, predicates: tuple[Predicate, ...]) -> None:
        """按谓词涉及的键批量加载参数、标签与指标样本到缓存。"""
        param_keys = self._keys(predicates, 'param')
        tag_keys = self._keys(predicates, 'tag')
        metric_names = self._keys(predicates, 'metric')
        self._params = {}
        for _, row in self.repository.params(self.project_id, param_keys):
            self._params.setdefault((str(row['run_id']), str(row['key'])), []).append(row)
        self._tags = {}
        for _, row in self.repository.tags(self.project_id, tag_keys):
            self._tags.setdefault((str(row['run_id']), str(row['key'])), []).append(row)
        self._metrics = {}
        for _, row in self.repository.metrics(self.project_id, metric_names):
            self._metrics.setdefault((str(row['run_id']), str(row['name'])), []).append(row)

    def predicate(self, pred: Predicate) -> set[str]:
        """对单个谓词求值，返回匹配的运行 id 集合。

        Args:
            pred: 待求值的谓词。

        Returns:
            匹配的运行 id 集合。

        Raises:
            ValidationError: 字段命名空间未知时抛出。
        """
        if pred.namespace in _DIRECT_FIELDS:
            return {
                row.id for row in self.runs
                if _matches(_run_field(row, pred.namespace), pred.op, pred.value)
            }
        if pred.namespace == 'tag':
            return {
                run_id for (run_id, key), rows in self._tags.items() if key == pred.sub_key
                and any(_matches(str(row['value_text']), pred.op, pred.value) for row in rows)
            }
        if pred.namespace == 'param':
            result = set()
            for (run_id, key), rows in self._params.items():
                if key != pred.sub_key:
                    continue
                for row in rows:
                    value: object = str(row['value_text'])
                    if isinstance(pred.value, (int, float)) or pred.op in ('<', '<=', '>', '>='):
                        if str(row.get('value_type') or '') not in _NUMERIC_VALUE_TYPES:
                            continue
                        value = _decimal(value)
                    expected = [str(item) for item in pred.value] if pred.op == 'in' else pred.value
                    if _matches(value, pred.op, expected):
                        result.add(run_id)
                        break
            return result
        if pred.namespace == 'metric':
            name, aggregation = pred.sub_key.rsplit('.', 1)
            result = set()
            for (run_id, metric_name), rows in self._metrics.items():
                if metric_name != name or not rows:
                    continue
                values = [Decimal(str(row['value_decimal'])) for row in rows]
                if aggregation == 'min':
                    value = min(values)
                elif aggregation == 'max':
                    value = max(values)
                else:
                    latest = max(
                        rows,
                        key=lambda row: (
                            int(row.get('step') or 0), str(row.get('created_at') or ''),
                        ),
                    )
                    value = Decimal(str(latest['value_decimal']))
                if _matches(value, pred.op, pred.value):
                    result.add(run_id)
            return result
        raise ValidationError(f'未知字段命名空间: {pred.namespace!r}')


def _predicates(node: Any) -> tuple[Predicate, ...]:
    """递归收集 AST 中的全部谓词（用于确定需要加载的事实键）。"""
    if node is None:
        return ()
    if isinstance(node, Predicate):
        return (node,)
    if isinstance(node, LogicNode):
        return tuple(item for child in node.children for item in _predicates(child))
    raise ValidationError(f'未知 AST 节点类型: {type(node)!r}')


def _evaluate(node: Any, facts: _Facts) -> set[str]:
    """递归求值 AST：叶子谓词查事实集，逻辑节点做并/交集。"""
    if node is None:
        return set(facts.all_ids)
    if isinstance(node, Predicate):
        return facts.predicate(node)
    if not isinstance(node, LogicNode) or not node.children:
        return set(facts.all_ids)
    values = [_evaluate(child, facts) for child in node.children]
    result = values[0]
    for value in values[1:]:
        result = result | value if node.op == 'or' else result & value
    return result


def _structured_predicate(namespace: str, key: str, expression: ComparisonFilter, *, aggregation: str = '') -> Predicate:
    """把结构化过滤器（ComparisonFilter）转换为内部 Predicate。

    Args:
        namespace: 字段命名空间（param/tag/metric）。
        key: 键名（metric 为指标名）。
        expression: 结构化比较过滤器。
        aggregation: metric 聚合方式（min/max/last）。

    Returns:
        内部谓词对象。

    Raises:
        ValidationError: like 操作符值非字符串时抛出。
    """
    sub_key = key if not aggregation else f'{key}.{aggregation}'
    value = expression.value
    if expression.operator == 'like':
        if not isinstance(value, str):
            raise ValidationError('like 操作符需要字符串')
        value = wildcard_to_regex(value)
    return Predicate(
        field=f'{namespace}.{sub_key}', namespace=namespace, sub_key=sub_key,
        op=_STRUCTURED_OPERATOR_MAP[expression.operator], value=value,
    )


def _sort_page(
    rows: Iterable[SearchRunRecord], *, sort_by: str, sort_desc: bool, limit: int, offset: int,
) -> tuple[list[SearchRunRecord], int]:
    """对命中行排序并分页，返回 (当前页行, 总数)。"""
    values = list(rows)
    values.sort(
        key=lambda row: (
            _run_field(row, sort_by) is not None,
            _run_field(row, sort_by) or '',
            row.id,
        ),
        reverse=sort_desc,
    )
    return values[offset:offset + limit], len(values)


def _validate_page(sort_by: str, limit: int, offset: int) -> tuple[int, int]:
    """校验排序字段与分页参数，返回规范化后的 (limit, offset)。

    Raises:
        ValidationError: 排序字段非法、limit/offset 非整数或越界时抛出。
    """
    if sort_by not in _SORT_FIELDS:
        raise ValidationError(f'排序字段非法: {sort_by!r}，支持 {sorted(_SORT_FIELDS)}')
    try:
        limit_i, offset_i = int(limit or DEFAULT_SEARCH_LIMIT), int(offset or 0)
    except (TypeError, ValueError) as exc:
        raise ValidationError('limit 和 offset 必须是整数') from exc
    if not 1 <= limit_i <= MAX_SEARCH_LIMIT:
        raise ValidationError(f'limit 必须在 1 到 {MAX_SEARCH_LIMIT} 之间')
    if offset_i < 0:
        raise ValidationError('offset 不能为负')
    return limit_i, offset_i


def search_runs(
    actor: ActorContext, project_id: str, *, query: str = '', experiment_id: str | None = None,
    sort_by: str = 'created_at', sort_desc: bool = True, limit: int = DEFAULT_SEARCH_LIMIT,
    offset: int = 0, text: str = '', data=None,
) -> dict[str, object]:
    """执行 DSL 运行搜索：解析查询、求值 AST、应用过滤并分页返回。

    Args:
        actor: 操作者上下文。
        project_id: 项目 id。
        query: 搜索 DSL 表达式。
        experiment_id: 可选的实验过滤 id。
        sort_by: 排序字段。
        sort_desc: 是否降序。
        limit: 每页条数。
        offset: 偏移量。
        text: 全文筛选词。
        data: 可选的数据客户端。

    Returns:
        含 items、total、query、limit、offset、sort_by、sort_desc、text 的字典。

    Raises:
        IDORError: 非项目成员时抛出。
        ValidationError: 查询语法、分页或排序参数非法时抛出。
    """
    client = _data(data)
    _authorize_project(client, actor, project_id)
    limit_i, offset_i = _validate_page(sort_by, limit, offset)
    text_value = _validate_search_text(text)
    from .run_search import parse_search_query
    ast = parse_search_query(query or '')
    repository = RunSearchRepository(client)
    runs = repository.runs(project_id)
    facts = _Facts(repository, project_id, runs)
    facts.load(_predicates(ast.root))
    ids = _evaluate(ast.root, facts)
    if experiment_id:
        # GET 裸参数可能带大写/无连字符变体，DTO 侧为规范形，先归一再比较
        experiment_id = canonical_uuid_text(experiment_id)
        ids &= {row.id for row in runs if row.experiment_id == experiment_id}
    if text_value:
        ids = {run_id for run_id in ids if _matches_search_text(facts.by_id[run_id], text_value)}
    rows, total = _sort_page(
        (facts.by_id[run_id] for run_id in ids), sort_by=sort_by,
        sort_desc=sort_desc, limit=limit_i, offset=offset_i,
    )
    presentation = repository.presentation(project_id, rows)
    return {
        'items': [_response(row, presentation.get(row.id)) for row in rows], 'total': total, 'query': query or '',
        'limit': limit_i, 'offset': offset_i, 'sort_by': sort_by, 'sort_desc': bool(sort_desc),
        'text': text.strip() if isinstance(text, str) else '',
    }


def search_runs_structured(
    actor: ActorContext, project_id: str, query: RunStructuredSearch, *, data=None,
) -> dict[str, object]:
    """执行结构化运行搜索：按参数、标签、指标、数据集、模型等条件求交集。

    Args:
        actor: 操作者上下文。
        project_id: 项目 id。
        query: 结构化搜索查询对象。
        data: 可选的数据客户端。

    Returns:
        含 items、total、structured_query、limit、offset、sort_by、sort_desc 的字典。

    Raises:
        IDORError: 非项目成员时抛出。
    """
    client = _data(data)
    _authorize_project(client, actor, project_id)
    repository = RunSearchRepository(client)
    runs = repository.runs(project_id)
    predicates = tuple(
        [_structured_predicate('param', key, value) for key, value in query.params.items()]
        + [_structured_predicate('tag', key, value) for key, value in query.tags.items()]
        + [
            _structured_predicate('metric', key, value, aggregation=value.aggregation)
            for key, value in query.metrics.items()
        ]
    )
    facts = _Facts(repository, project_id, runs)
    facts.load(predicates)
    ids = set(facts.all_ids)
    for pred in predicates:
        ids &= facts.predicate(pred)
    if query.experiment_id:
        ids &= {row.id for row in runs if row.experiment_id == query.experiment_id}
    for field, allowed in (
        ('status', query.statuses), ('framework', query.frameworks),
        ('source', query.sources), ('name', query.names),
    ):
        if allowed:
            ids &= {row.id for row in runs if _run_field(row, field) in allowed}
    if query.dataset is not None:
        dataset_ids = set()
        for _, item in repository.datasets(project_id):
            if query.dataset.version_ids and str(item['dataset_version_id']) not in query.dataset.version_ids:
                continue
            if query.dataset.roles and str(item['role']) not in query.dataset.roles:
                continue
            if query.dataset.slice_refs and str(item['slice_ref']) not in query.dataset.slice_refs:
                continue
            dataset_ids.add(str(item['run_id']))
        ids &= dataset_ids
    if query.model is not None:
        model_ids = set()
        legacy_jobs = {
            str(item['job_id']) for key, item in repository.legacy_models(project_id)
            if not query.model.version_ids or key in query.model.version_ids
        }
        model_ids |= {row.id for row in runs if row.job_id in legacy_jobs}
        for key, item in repository.registry_versions(project_id):
            if query.model.version_ids and key not in query.model.version_ids:
                continue
            if query.model.registered_model_ids and str(item['registered_model_id']) not in query.model.registered_model_ids:
                continue
            if query.model.stages and str(item['stage']) not in query.model.stages:
                continue
            if item.get('source_run_id'):
                model_ids.add(str(item['source_run_id']))
        ids &= model_ids
    rows, total = _sort_page(
        (facts.by_id[run_id] for run_id in ids), sort_by=query.sort_by,
        sort_desc=query.sort_desc, limit=query.limit, offset=query.offset,
    )
    presentation = repository.presentation(project_id, rows)
    return {
        'items': [_response(row, presentation.get(row.id)) for row in rows], 'total': total,
        'structured_query': query.model_dump(mode='json'), 'limit': query.limit,
        'offset': query.offset, 'sort_by': query.sort_by, 'sort_desc': query.sort_desc,
    }


def count_runs_by_query(
    actor: ActorContext, project_id: str, *, query: str = '',
    experiment_id: str | None = None, data=None,
) -> int:
    """统计满足 DSL 查询条件的运行总数（limit=1 只取 total）。"""
    return int(search_runs(
        actor, project_id, query=query, experiment_id=experiment_id,
        limit=1, offset=0, data=data,
    )['total'])


__all__ = [
    'search_runs', 'search_runs_structured', 'count_runs_by_query',
    'MAX_SEARCH_LIMIT', 'DEFAULT_SEARCH_LIMIT',
]
