"""工作区停止确认意图：短期令牌签发与核销（缓存承载，TTL 120 秒）。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from hashlib import sha256
import re
import secrets

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.errors import PluginError

from ..exceptions import WorkspaceStopIntentStale
from ..repositories.lifecycle import WorkspaceLifecycleRepository, _stop_hash, document_proof_fresh

_TTL_SECONDS = 120
_TOKEN = re.compile(r'^[A-Za-z0-9_-]{43}$')
_PURPOSE = 'workspace-stop-confirmation-v1'


class WorkspaceStopIntentService:
    """停止确认意图服务：签发短期令牌并在核销时校验租约权威。"""

    def __init__(self, repository: WorkspaceLifecycleRepository, *, cache, resolve_lease, resolve_usage_lease,
                 now=lambda: datetime.now(timezone.utc)) -> None:
        """保存仓储、缓存与租约解析回调。"""
        self._repository = repository
        self._cache = cache
        self._resolve_lease = resolve_lease
        self._resolve_usage_lease = resolve_usage_lease
        self._now = now

    @staticmethod
    def _key(token_hash: str) -> CacheKey:
        """按 token 摘要构造缓存键。"""
        return CacheKey({'token_hash': token_hash})

    def _active_authority(self, workspace_id: str, lease_id: str, placement_version: int) -> str | None:
        """核验运行/用量双租约一致时返回停止权威哈希，否则 None。"""
        live = self._resolve_lease(workspace_id)
        if (not isinstance(live, Mapping) or live.get('workspace_id') != workspace_id
                or live.get('active') is not True or live.get('lease_id') != lease_id
                or live.get('placement_version') != placement_version
                or type(live.get('fencing_epoch')) is not int or live['fencing_epoch'] < 1):
            return None
        usage = self._resolve_usage_lease(workspace_id, lease_id)
        if (not isinstance(usage, Mapping) or usage.get('workspace_id') != workspace_id
                or usage.get('state') != 'active' or usage.get('lease_id') != lease_id
                or usage.get('placement_version') != placement_version
                or usage.get('fencing_epoch') != live['fencing_epoch']):
            return None
        return _stop_hash([lease_id, live['fencing_epoch'], placement_version])

    def issue(self, *, workspace_id: str, project_id: str, actor_user_id: int,
              allow_project_admin: bool, expected_version: int, channel: str = "manager",
              document_proof: Mapping[str, object] | None = None, allow_unsaved: bool = False) -> dict[str, object] | None:
        """签发停止确认令牌；权限/租约/文档证明不满足时返回 None。"""
        if channel not in {'manager', 'runtime'} or type(allow_unsaved) is not bool or (allow_unsaved and (channel != 'runtime' or document_proof is not None)):
            raise ValueError('invalid stop confirmation channel')
        if document_proof is not None and (channel != 'runtime' or not document_proof_fresh(document_proof, now=self._now())):
            return None
        try:
            snapshot = self._repository.read_stop_intent(workspace_id=workspace_id, project_id=project_id,
                actor_user_id=actor_user_id, allow_project_admin=allow_project_admin, expected_version=expected_version)
            if snapshot is None:
                return None
            authority = self._active_authority(workspace_id, snapshot['lease_id'], snapshot['placement_version'])
            if authority is None:
                return None
            token = secrets.token_urlsafe(32)
            digest = sha256(token.encode()).hexdigest()
            record = {**snapshot, 'purpose': _PURPOSE, 'channel': channel, 'workspace_id': workspace_id, 'project_id': project_id,
                      'actor_user_id': actor_user_id, 'authority_hash': authority,
                      'expires_at': int(self._now().timestamp()) + _TTL_SECONDS}
            if allow_unsaved:
                record['allow_unsaved'] = True
            if document_proof is not None:
                if not document_proof_fresh(document_proof, now=self._now()):
                    return None
                record['document_proof'] = dict(document_proof)
            if not self._cache.add(key=self._key(digest), value=record, ttl_seconds=_TTL_SECONDS):
                return None
            return {'workspace_version': expected_version, 'token': token}
        except (PluginError, TypeError, ValueError, LookupError):
            # A lost cache or authority read must never authorize a stale version.
            return None

    def proof(self, *, token: str, workspace_id: str, project_id: str, actor_user_id: int,
              expected_version: int, channel: str = "manager",
              document_proof: Mapping[str, object] | None = None, allow_unsaved: bool = False) -> dict[str, object]:
        """核销停止确认令牌：校验记录、通道与权威后返回证明。"""
        if channel not in {"manager", "runtime"} or type(token) is not str or not _TOKEN.fullmatch(token) or type(allow_unsaved) is not bool or (allow_unsaved and document_proof is not None):
            raise WorkspaceStopIntentStale()
        digest = sha256(token.encode()).hexdigest()
        result = {'token_hash': digest, 'proof': None, 'authority_hash': None, 'channel': channel,
                  **({'allow_unsaved': True} if allow_unsaved else {})}
        try:
            record = self._cache.get(key=self._key(digest))
            if (not isinstance(record, dict) or record.get('purpose') != _PURPOSE or record.get('channel', 'manager') != channel
                    or (channel == 'runtime' and (record.get('allow_unsaved') is True) != allow_unsaved)
                    or record.get('workspace_id') != workspace_id or record.get('project_id') != project_id
                    or record.get('actor_user_id') != actor_user_id or record.get('workspace_version') != expected_version
                    or type(record.get('expires_at')) is not int or record['expires_at'] <= int(self._now().timestamp())
                    or type(record.get('lease_id')) is not str or type(record.get('placement_version')) is not int):
                return result
            initial_document_proof = record.get('document_proof')
            if initial_document_proof is not None or document_proof is not None:
                if (channel != 'runtime' or not isinstance(initial_document_proof, Mapping)
                        or not document_proof_fresh(document_proof, now=self._now())
                        or type(initial_document_proof.get('checked_at_ms')) is not int
                        or initial_document_proof.get('fingerprint') != document_proof['fingerprint']
                        or document_proof['checked_at_ms'] < initial_document_proof['checked_at_ms']):
                    return result
            authority = self._active_authority(workspace_id, record['lease_id'], record['placement_version'])
            if authority is not None and authority == record.get('authority_hash'):
                if document_proof is not None:
                    if not document_proof_fresh(document_proof, now=self._now()):
                        return result
                    result['current_document_proof'] = dict(document_proof)
                result.update(proof=record, authority_hash=authority)
        except (PluginError, TypeError, ValueError, LookupError):
            pass
        # An expired/missing proof can still replay the exact committed operation, never initiate one.
        return result
