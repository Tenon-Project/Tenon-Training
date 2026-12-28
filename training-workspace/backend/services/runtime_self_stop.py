"""Runtime 原生停止通道：IDE 侧停止意图签发、核销与状态查询。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from uuid import UUID
import re

from src.plugin_sdk.time import parse_datetime_value
from src.plugin_sdk.errors import PluginError

from ..exceptions import WorkspaceStopIntentStale, WorkspaceConflictError, WorkspaceForbidden, WorkspaceValidationError
from ..repositories.runtime_events import WorkspaceRuntimeEventRepository
from ..repositories.lifecycle import _stop_hash
from .lifecycle import WorkspaceLifecycleService, WorkspaceConflict
from .stop_intent import WorkspaceStopIntentService

NATIVE_STOP_ACTIONS = frozenset({'workspace_stop_intent', 'workspace_stop_request', 'workspace_stop_status'})
_INPUT_FIELDS = {'workspace_stop_intent': set(), 'workspace_stop_request': {'expected_version','operation_id','idempotency_key','stop_intent'},
                 'workspace_stop_status': {'operation_id'}}
_DOCUMENT_PROOF_FIELDS = frozenset({'version','workspace_id','lease_id','fencing_epoch','checked_at',
    'unsaved_file_count','dirty_documents_truncated','document_collection_failed','save_all_succeeded','git_summary_state'})
_PROOF_LIFETIME = timedelta(seconds=15)
_FUTURE_SKEW = timedelta(seconds=5)
_UTC_TIMESTAMP = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$')
_STATUS_FIELDS = ('name','state','version','dirty_state','unsaved_file_count','git_change_count','active_terminal_count','active_task_count','debug_active')


def _uuid(value: object) -> str:
    """校验值为规范 UUID 字符串并返回；非法时抛 WorkspaceValidationError。"""
    try:
        canonical = str(UUID(str(value)))
    except (TypeError, ValueError):
        raise WorkspaceValidationError('stop operation identity invalid') from None
    if type(value) is not str or canonical != value:
        raise WorkspaceValidationError('stop operation identity invalid')
    return canonical


class WorkspaceNativeStopService:
    """处理来自 Runtime 的原生停止 action（意图/请求/状态）。"""

    def __init__(self, repository: WorkspaceRuntimeEventRepository, *, lifecycle: WorkspaceLifecycleService,
                 intents: WorkspaceStopIntentService, require_code_access, now=lambda: datetime.now(timezone.utc)) -> None:
        """保存仓储、生命周期服务、意图服务与代码访问校验回调。"""
        self._repository = repository
        self._lifecycle = lifecycle
        self._intents = intents
        self._require_code_access = require_code_access
        self._now = now

    def _saved(self, context: Mapping[str, object]) -> bool:
        """判断运行时状态快照是否表明文档已全部保存。"""
        observed = parse_datetime_value(context.get('runtime_status_at'))
        return (type(context.get('unsaved_file_count')) is int and context['unsaved_file_count'] == 0
                and context.get('dirty_state') in {'clean','dirty'} and observed is not None
                and self._now() - timedelta(seconds=45) <= observed <= self._now() + timedelta(seconds=5))

    def _document_proof(self, event: Mapping[str, object], context: Mapping[str, object], value: object) -> dict[str, object] | None:
        """仅在 Git 状态未知时认可新鲜、来自已认证 runtime 的文档检查证明。

        IDE 不能赋予额外权限：当前 IPC 事件、所有者与活跃租约已确立
        作用域，最终的 prepare_stop 保存检查仍由 Host Agent 执行。
        """
        if (not isinstance(value, Mapping) or set(value) != _DOCUMENT_PROOF_FIELDS
                or type(value.get('version')) is not int or value['version'] != 1
                or type(value.get('fencing_epoch')) is not int or value['fencing_epoch'] != event['fencing_epoch']
                or value.get('workspace_id') != context['workspace_id'] or value.get('workspace_id') != event['workspace_id']
                or value.get('lease_id') != event['lease_id']
                or type(value.get('unsaved_file_count')) is not int or value['unsaved_file_count'] != 0
                or value.get('dirty_documents_truncated') is not False or value.get('document_collection_failed') is not False
                or value.get('save_all_succeeded') is not True or value.get('git_summary_state') != 'unknown'
                or type(value.get('checked_at')) is not str or not _UTC_TIMESTAMP.fullmatch(value['checked_at'])):
            return None
        checked = parse_datetime_value(value['checked_at'])
        observed = parse_datetime_value(context.get('runtime_status_at'))
        now = self._now()
        if (checked is None or observed is None or not now - _PROOF_LIFETIME <= checked <= now + _FUTURE_SKEW
                or not now - _PROOF_LIFETIME <= observed <= now + _FUTURE_SKEW
                or checked < observed - _FUTURE_SKEW or context.get('dirty_state') != 'unknown'
                or type(context.get('unsaved_file_count')) is not int or context['unsaved_file_count'] != 0
                or type(context.get('git_change_count')) is not int or context['git_change_count'] != 0):
            return None
        stable = {key: value[key] for key in _DOCUMENT_PROOF_FIELDS if key != 'checked_at'}
        # Include the authoritative placement version, which is not supplied by the editor.
        return {'fingerprint': _stop_hash([stable, event['placement_version']]), 'checked_at_ms': int(checked.timestamp() * 1000)}

    def handle(self, event: Mapping[str, object], name: str, value: Mapping[str, object]) -> dict[str, object]:
        """分发原生停止 action：校验字段、核销意图并请求停止。"""
        if (name not in NATIVE_STOP_ACTIONS or not isinstance(value, Mapping)
                or (set(value) != _INPUT_FIELDS[name] and (name == 'workspace_stop_status'
                    or set(value) not in (_INPUT_FIELDS[name] | {'document_proof'}, _INPUT_FIELDS[name] | {'allow_unsaved'})))):
            raise WorkspaceValidationError('native stop action fields invalid')
        allow_unsaved = value.get('allow_unsaved', False)
        if type(allow_unsaved) is not bool:
            raise WorkspaceValidationError('native stop confirmation invalid')
        save_required = False
        try:
            context = self._repository.native_stop_context(event=event)
            if not self._require_code_access(context['project_id'], context['owner_user_id']):
                raise WorkspaceForbidden('project code access unavailable')
            if name == 'workspace_stop_status':
                return {'ok': True, **self._repository.native_stop_status(event=event, context=context, operation_id=_uuid(value['operation_id']))}
            running = context['state'] in {'running','idle'} and context['desired_state'] == 'running'
            document_proof = self._document_proof(event, context, value['document_proof']) if 'document_proof' in value else None
            saved = document_proof is not None if 'document_proof' in value else self._saved(context)
            if name == 'workspace_stop_intent':
                if not running:
                    return {'ok': False, 'error_code': 'workspace_stop_unavailable'}
                if not saved and not allow_unsaved:
                    return {'ok': False, 'error_code': 'workspace_stop_save_required'}
                confirmation = self._intents.issue(workspace_id=context['workspace_id'], project_id=context['project_id'],
                    actor_user_id=context['owner_user_id'], allow_project_admin=False, expected_version=context['version'], channel='runtime',
                    document_proof=document_proof, **({'allow_unsaved': True} if allow_unsaved else {}))
                if confirmation is None:
                    return {'ok': False, 'error_code': 'stop_intent_stale'}
                return {'ok': True, 'workspace': {key: context[key] for key in _STATUS_FIELDS}, 'stop_intent': confirmation}
            save_required = running and not saved and not allow_unsaved
            if type(value['expected_version']) is not int or value['expected_version'] < 1 or type(value['idempotency_key']) is not str:
                raise WorkspaceValidationError('native stop request invalid')
            proof = self._intents.proof(token=value['stop_intent'], workspace_id=context['workspace_id'], project_id=context['project_id'],
                actor_user_id=context['owner_user_id'], expected_version=value['expected_version'], channel='runtime', document_proof=document_proof,
                **({'allow_unsaved': True} if allow_unsaved else {}))
            authority = _stop_hash([event['lease_id'], event['fencing_epoch'], event['placement_version']])
            if proof.get('authority_hash') is not None and proof['authority_hash'] != authority:
                raise WorkspaceStopIntentStale()
            if save_required:
                # Permit an exact committed replay but never create a new stop after documents changed.
                proof = {**proof, 'proof': None, 'authority_hash': None}
            accepted = self._lifecycle.request_stop(workspace_id=context['workspace_id'], project_id=context['project_id'],
                actor_user_id=context['owner_user_id'], expected_version=value['expected_version'], operation_id=_uuid(value['operation_id']),
                idempotency_key=value['idempotency_key'], allow_project_admin=False, stop_intent=proof)
            operation = accepted['operation']
            return {'ok': True, 'accepted': True, 'operation_id': operation['id'], 'state': operation['state']}
        except WorkspaceStopIntentStale:
            return {'ok': False, 'error_code': 'workspace_stop_save_required' if save_required else 'stop_intent_stale'}
        except (WorkspaceForbidden, WorkspaceConflict, WorkspaceConflictError, PluginError, LookupError):
            return {'ok': False, 'error_code': 'workspace_stop_unavailable'}
