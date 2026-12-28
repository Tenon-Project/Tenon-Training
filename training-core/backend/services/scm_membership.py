"""项目成员与 SCM（源代码管理） membership 同步的跨插件查询服务。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort, DataTransaction, RecordKey
from src.plugin_sdk.runtime import get_invocation_project_ids

from .. import _get_plugin
from ..exceptions import Conflict, NotFound, ValidationError
from ._auth import caller_required


_DELETED_MEMBERSHIP_VERSION = 2**63 - 1


def _deleted_membership_version(transaction: DataTransaction, project_id: str) -> int:
    """核对持久删除事实并返回不可重新授权的终态成员版本。"""
    page = transaction.repository('JobOutboxEvent').list(DataQuery(
        filters=(DataFilter('project_id', 'eq', project_id), DataFilter('event_type', 'eq', 'training.project.deleted')),
        ordering=(DataSort('id'),), page_size=1, select=('payload_json',),
    ))
    if type(page.total) is not int or page.total < 0 or len(page.records) != min(1, page.total):
        raise ValidationError(code='training.repository.invalid_state')
    if not page.records:
        raise NotFound('项目不存在')
    payload = page.records[0].fields['payload_json']
    if (type(payload) is not dict or set(payload) != {'project_id', 'name', 'approval_id', 'actor_user_id'}
            or payload['project_id'] != project_id or type(payload['name']) is not str
            or type(payload['approval_id']) is not str or type(payload['actor_user_id']) is not int or payload['actor_user_id'] < 1):
        raise ValidationError(code='training.repository.invalid_state')
    return _DELETED_MEMBERSHIP_VERSION


def project_scm_policy(project_id: str, *, data=None) -> dict[str, object]:
    """读取同一项目版本下可用于原生仓库准备的完整成员策略。"""
    project_id = _project_id(project_id)
    with (data if data is not None else _get_plugin().ctx.data).transaction() as transaction:
        projects = transaction.repository('Project')
        project = projects.get(key=RecordKey(project_id), select=('name', 'archived', 'owner_user_id', 'membership_version'))
        if project is None:
            raise NotFound(code='training.repository.project_not_found')
        from .project_deletion_saga import assert_no_pending_intent
        assert_no_pending_intent(transaction, project_id)
        fields = project.fields
        if fields['archived'] is not False:
            raise Conflict(code='training.repository.project_archived')
        if type(fields['name']) is not str or not fields['name'] or type(fields['owner_user_id']) is not int or fields['owner_user_id'] < 1 or type(fields['membership_version']) is not int or not 1 <= fields['membership_version'] < _DELETED_MEMBERSHIP_VERSION:
            raise ValidationError(code='training.repository.invalid_state')
        members = {fields['owner_user_id']: 'admin'}
        seen = set()
        total = None
        page_number = 1
        while True:
            page = transaction.repository('ProjectMember').list(DataQuery(filters=(DataFilter('project_id', 'eq', project_id),),
                ordering=(DataSort('id'),), select=('user_id', 'role'), page=page_number, page_size=200))
            if type(page.total) is not int or not 0 <= page.total <= 10000 or total is not None and total != page.total:
                raise Conflict(code='training.repository.membership_changed')
            total = page.total
            if len(page.records) != min(200, max(0, total - (page_number - 1) * 200)):
                raise ValidationError(code='training.repository.invalid_state')
            for row in page.records:
                user_id, role = row.fields['user_id'], row.fields['role']
                if type(user_id) is not int or not 1 <= user_id < 2**63 or user_id in seen or type(role) is not str or role not in {'owner', 'admin', 'developer', 'viewer'}:
                    raise ValidationError(code='training.repository.invalid_state')
                seen.add(user_id)
                if user_id != fields['owner_user_id']:
                    members[user_id] = {'owner': 'admin', 'admin': 'admin', 'developer': 'write', 'viewer': 'read'}[role]
            if page_number * 200 >= total:
                break
            page_number += 1
        latest = projects.get(key=project.key, select=('membership_version', 'archived'))
        if latest is None or latest.fields['membership_version'] != fields['membership_version'] or latest.fields['archived'] is not False:
            raise Conflict(code='training.repository.membership_changed')
    return {'project_id': project_id, 'project_name': fields['name'], 'membership_version': fields['membership_version'],
        'members': [{'user_id': user_id, 'role': role} for user_id, role in sorted(members.items())]}


def _project_id(value: object) -> str:
    """校验规范项目标识及当前调用的项目范围。"""
    try:
        if type(value) is not str or str(uuid.UUID(value)) != value:
            raise ValueError
    except (TypeError, ValueError, AttributeError) as error:
        raise ValidationError('项目标识无效') from error
    scope = get_invocation_project_ids()
    if scope and value not in scope:
        from ..exceptions import IDORError
        raise IDORError('项目超出调用范围')
    return value


def _managed_repository_row(transaction: DataTransaction, project_id: str):
    """读取本项目唯一的托管仓库行；不存在返回 None。"""
    repositories = transaction.repository('CodeRepository').list(DataQuery(
        filters=(DataFilter('project_id', 'eq', project_id), DataFilter('external_id', 'is_null', False)),
        page_size=1, select=('external_id', 'project_id'),
    ))
    return repositories.records[0] if repositories.records else None


def _has_managed_repository(transaction: DataTransaction, project_id: str) -> bool:
    """项目是否已绑定托管仓库（成员同步的前置条件）。"""
    return _managed_repository_row(transaction, project_id) is not None


def _require_managed_project(transaction: DataTransaction, project_id: str) -> None:
    """确认当前项目存在规范且同属本项目的托管仓库绑定。"""
    record = _managed_repository_row(transaction, project_id)
    if record is None:
        raise NotFound('项目未绑定托管代码仓库')
    reference = record.fields
    if reference['project_id'] != project_id:
        raise ValidationError('托管仓库归属无效')
    repository_id = reference['external_id']
    try:
        if type(repository_id) is not str or str(uuid.UUID(repository_id)) != repository_id:
            raise ValueError
    except (TypeError, ValueError, AttributeError) as error:
        raise ValidationError('托管仓库标识无效') from error


@dataclass(frozen=True, slots=True)
class ScmMembershipQuery:
    """受权代码适配器读取单个项目成员策略的请求。"""

    project_id: str
    user_id: int

    @classmethod
    def parse(cls, value: object) -> "ScmMembershipQuery":
        """拒绝未知字段、非规范项目标识和无效用户标识。"""
        if type(value) is not dict or set(value) != {"project_id", "user_id"}:
            raise ValidationError("成员同步请求字段无效")
        project_id = _project_id(value["project_id"])
        user_id = value["user_id"]
        if type(user_id) is not int or not 1 <= user_id < 2**63:
            raise ValidationError("用户标识无效")
        return cls(project_id, user_id)


@caller_required('training-workspace')
def scm_membership_user_ids(payload: object) -> dict[str, object]:
    """读取稳定的成员目录；已删除项目与未绑定托管仓库的项目返回终态空目录。

    未绑定不是错误：仓库由系统自动开通，开通失败时项目会长期没有仓库。
    此时同步成员毫无意义，但调用方（Workspace 的成员同步 Worker）按错误处理
    会进入死信循环，因此这里按「无成员可同步」幂等返回。
    """
    if type(payload) is not dict or set(payload) != {'project_id'}:
        raise ValidationError('项目成员目录请求字段无效')
    project_id = _project_id(payload['project_id'])
    data = _get_plugin().ctx.data
    with data.transaction() as transaction:
        projects = transaction.repository('Project')
        project = projects.get(key=RecordKey(project_id), select=('owner_user_id', 'membership_version'))
        if project is None:
            version = _deleted_membership_version(transaction, project_id)
            return {'project_id': project_id, 'membership_version': version, 'user_ids': []}
        if not _has_managed_repository(transaction, project_id):
            version = project.fields['membership_version']
            if type(version) is not int or not 1 <= version < _DELETED_MEMBERSHIP_VERSION:
                raise ValidationError('项目成员状态无效')
            return {'project_id': project_id, 'membership_version': version, 'user_ids': []}
        version = project.fields['membership_version']
        owner = project.fields['owner_user_id']
        if type(version) is not int or not 1 <= version < _DELETED_MEMBERSHIP_VERSION or type(owner) is not int or not 1 <= owner < 2**63:
            raise ValidationError('项目成员状态无效')
        selected = {owner}
        seen = set()
        count = 0
        total = None
        page_number = 1
        while True:
            page = transaction.repository('ProjectMember').list(DataQuery(
                filters=(DataFilter('project_id', 'eq', project_id),),
                ordering=(DataSort('id'),), page=page_number, page_size=200, select=('user_id',),
            ))
            if type(page.total) is not int or not 0 <= page.total <= 10000 or total is not None and page.total != total:
                raise Conflict('项目成员目录已变化或超过读取上限')
            total = page.total
            for record in page.records:
                user_id = record.fields['user_id']
                if type(user_id) is not int or not 1 <= user_id < 2**63 or user_id in seen:
                    raise ValidationError('项目成员身份无效')
                seen.add(user_id)
                selected.add(user_id)
            count += len(page.records)
            if count == total:
                break
            if not page.records or len(page.records) > 200 or count > total:
                raise ValidationError('项目成员目录不完整')
            page_number += 1
        current = projects.get(key=RecordKey(project_id), select=('membership_version',))
        if current is None or current.fields['membership_version'] != version:
            raise Conflict('项目成员状态已变化，请重试')
    return {'project_id': project_id, 'membership_version': version, 'user_ids': sorted(selected)}


@caller_required('training-workspace')
def scm_membership_snapshot(payload: object) -> dict[str, object]:
    """向可信适配器提供用户在托管项目中的当前原生角色。"""
    query = ScmMembershipQuery.parse(payload)
    return _membership_snapshot(query, managed=True)


@caller_required('training-workspace')
def project_code_access(payload: object) -> dict[str, object]:
    """投影实际项目成员的代码写权限与对应版本。"""
    query = ScmMembershipQuery.parse(payload)
    from .project_deletion_saga import assert_no_pending_intent
    assert_no_pending_intent(_get_plugin().ctx.data, query.project_id)
    snapshot = _membership_snapshot(query, managed=False)
    return {'project_id': query.project_id, 'user_id': query.user_id,
            'can_edit': snapshot['desired_role'] in {'admin', 'write'}, 'membership_version': snapshot['membership_version']}


def _membership_snapshot(query: ScmMembershipQuery, *, managed: bool) -> dict[str, object]:
    """在事务内校验项目成员版本，删除事实只允许返回撤权。"""
    data = _get_plugin().ctx.data
    with data.transaction() as transaction:
        projects = transaction.repository('Project')
        project = projects.get(key=RecordKey(query.project_id), select=('owner_user_id', 'membership_version'))
        if project is None:
            version = _deleted_membership_version(transaction, query.project_id)
            return {'project_id': query.project_id, 'user_id': query.user_id,
                    'desired_role': 'removed', 'membership_version': version}
        if managed:
            _require_managed_project(transaction, query.project_id)
        membership_version = project.fields['membership_version']
        owner_user_id = project.fields['owner_user_id']
        if type(membership_version) is not int or not 1 <= membership_version < _DELETED_MEMBERSHIP_VERSION or type(owner_user_id) is not int or not 1 <= owner_user_id < 2**63:
            raise ValidationError('项目成员状态无效')
        members = transaction.repository('ProjectMember').list(DataQuery(
            filters=(DataFilter('project_id', 'eq', query.project_id), DataFilter('user_id', 'eq', query.user_id)),
            page_size=2, select=('role',),
        ))
        if type(members.total) is not int or members.total not in {0, 1} or len(members.records) != members.total:
            raise ValidationError('项目成员记录无效')
        role = 'removed'
        if owner_user_id == query.user_id:
            role = 'admin'
        elif members.records:
            member_role = members.records[0].fields['role']
            roles = {'owner': 'admin', 'admin': 'admin', 'developer': 'write', 'viewer': 'read'}
            if member_role not in roles:
                raise ValidationError('项目成员角色无效')
            role = roles[member_role]
        current = projects.get(key=RecordKey(query.project_id), select=('membership_version',))
        if current is None or current.fields['membership_version'] != membership_version:
            raise Conflict('项目成员状态已变化，请重试')
    return {'project_id': query.project_id, 'user_id': query.user_id, 'desired_role': role, 'membership_version': membership_version}
