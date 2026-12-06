"""Tenon Tracking SDK 客户端。"""

from __future__ import annotations

import json
import hashlib
import contextvars
import http.client
import mimetypes
import os
import tempfile
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping, TextIO

try:
    from fcntl import LOCK_EX, LOCK_UN, flock
except ImportError:  # pragma: no cover - Windows SDK fallback
    LOCK_EX = 0
    LOCK_UN = 0

    def flock(handle: TextIO, operation: int) -> None:
        """在不支持 fcntl 的平台上保持单进程兼容。"""
        del handle, operation


JsonObject = Mapping[str, object]
Transport = Callable[[str, Mapping[str, str], JsonObject], JsonObject]
UploadTransport = Callable[[str, Mapping[str, str], Path], None]
DEFAULT_CONTEXT_PATH = Path.home() / '.tenon' / 'training' / 'context.json'
DEFAULT_OFFLINE_MAX_BYTES = 1024 * 1024 * 1024


def _default_offline_dir() -> Path:
    """选择当前进程可写且按用户隔离的默认离线缓存目录。"""
    home = Path.home()
    if home.is_dir() and os.access(home, os.W_OK | os.X_OK):
        return home / '.tenon' / 'training' / 'offline'
    try:
        identity = str(os.getuid())
    except AttributeError:  # pragma: no cover - Windows 无 getuid
        raw_identity = os.environ.get('USERNAME') or os.environ.get('USER') or 'user'
        identity = ''.join(char if char.isalnum() else '-' for char in raw_identity) or 'user'
    return Path(tempfile.gettempdir()) / f'tenon-training-{identity}' / 'offline'


class TrackingError(RuntimeError):
    """Tracking SDK 错误。"""


class TrackingClient:
    """Tenon TrackingRun 客户端。

    客户端默认读取 Runner 注入的 `SM_TRACKING_URI`、`SM_RUN_ID`、
    `SM_PROJECT_ID`、`SM_TRACKING_TOKEN`。写入失败时，批次会落到本地
    JSONL 离线缓存，后续 `flush_offline()` 可重放。
    """

    def __init__(
        self,
        *,
        tracking_uri: str | None = None,
        run_id: str | None = None,
        project_id: str | None = None,
        experiment_id: str | None = None,
        tracking_token: str | None = None,
        auth_token: str | None = None,
        offline_dir: str | None = None,
        offline_max_bytes: int | None = None,
        transport: Transport | None = None,
        upload_transport: UploadTransport | None = None,
    ) -> None:
        """初始化 Tracking 客户端。"""
        context = self._load_context()
        self.tracking_uri = tracking_uri or os.environ.get('SM_TRACKING_URI', '') or str(context.get('tracking_uri') or '')
        self.run_id = run_id or os.environ.get('SM_RUN_ID', '') or str(context.get('run_id') or '')
        self.project_id = project_id or os.environ.get('SM_PROJECT_ID', '') or str(context.get('project_id') or '')
        self.experiment_id = experiment_id or os.environ.get('SM_EXPERIMENT_ID', '') or str(context.get('experiment_id') or '')
        self.tracking_token = tracking_token or os.environ.get('SM_TRACKING_TOKEN', '') or str(context.get('tracking_token') or '')
        self.auth_token = auth_token or os.environ.get('SM_AUTH_TOKEN', '')
        self.offline_dir = Path(
            offline_dir
            or os.environ.get('SM_TRACKING_OFFLINE_DIR', '')
            or str(_default_offline_dir())
        )
        self.offline_max_bytes = self._resolve_offline_max_bytes(offline_max_bytes)
        self._transport = transport
        self._upload_transport = upload_transport
        self._pending_params: dict[str, object] = {}
        self._pending_tags: dict[str, object] = {}
        self._pending_metrics: list[dict[str, object]] = []
        self._pending_input_datasets: list[dict[str, object]] = []
        self._pending_artifact_refs: list[dict[str, object]] = []

    def _context_path(self, path: str | os.PathLike[str] | None = None) -> Path:
        """返回 SDK 上下文文件路径。"""
        if path is not None:
            return Path(path)
        configured = os.environ.get('SM_TRACKING_CONTEXT', '')
        return Path(configured) if configured else DEFAULT_CONTEXT_PATH

    @staticmethod
    def _resolve_offline_max_bytes(value: int | None) -> int:
        """解析离线缓存容量上限，默认限制为 1 GiB。"""
        if value is not None:
            resolved = value
        else:
            raw_value = os.environ.get('SM_TRACKING_OFFLINE_MAX_BYTES', '').strip()
            if not raw_value:
                return DEFAULT_OFFLINE_MAX_BYTES
            try:
                resolved = int(raw_value)
            except ValueError as exc:
                raise TrackingError('SM_TRACKING_OFFLINE_MAX_BYTES 必须是正整数') from exc
        if isinstance(resolved, bool) or resolved <= 0:
            raise TrackingError('离线缓存容量上限必须是正整数')
        return resolved

    def _load_context(self) -> dict[str, object]:
        """读取本地 SDK 上下文；解析失败时忽略。"""
        path = self._context_path()
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return {}
        return dict(payload) if isinstance(payload, dict) else {}

    def export_context(self) -> dict[str, object]:
        """导出可持久化的短期 tracking 上下文。"""
        return {
            'tracking_uri': self.tracking_uri,
            'run_id': self.run_id,
            'project_id': self.project_id,
            'experiment_id': self.experiment_id,
            'tracking_token': self.tracking_token,
        }

    def save_context(self, path: str | os.PathLike[str] | None = None) -> Path:
        """保存短期 tracking 上下文，并限制文件权限。"""
        target = self._context_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.export_context(), ensure_ascii=False, sort_keys=True), encoding='utf-8')
        try:
            target.chmod(0o600)
        except OSError:
            pass
        return target

    def clear_context(self, path: str | os.PathLike[str] | None = None) -> bool:
        """删除本地 SDK 上下文文件。"""
        target = self._context_path(path)
        if not target.exists():
            return False
        target.unlink()
        return True

    def _base_url(self) -> str:
        """返回 training-core API base URL。"""
        base = str(self.tracking_uri or '').rstrip('/')
        if not base:
            raise TrackingError('SM_TRACKING_URI 未设置')
        if not base.endswith('/api/plugins/training-core'):
            base = f'{base}/api/plugins/training-core'
        return base

    def _offline_path(self) -> Path:
        """返回当前 run 的离线缓存路径。"""
        run_key = self.run_id or self.project_id or 'unbound'
        safe_key = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in run_key)
        return self.offline_dir / f'{safe_key}.jsonl'

    def _artifact_offline_path(self) -> Path:
        """返回当前 run 的 artifact 离线缓存路径。"""
        run_key = self.run_id or self.project_id or 'unbound'
        safe_key = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in run_key)
        return self.offline_dir / f'{safe_key}.artifacts.jsonl'

    def _offline_dead_letter_path(self) -> Path:
        """返回当前 run 的离线缓存死信队列路径。"""
        run_key = self.run_id or self.project_id or 'unbound'
        safe_key = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in run_key)
        return self.offline_dir / f'{safe_key}.dead-letter.jsonl'

    def _offline_lock_path(self) -> Path:
        """返回当前 run 离线缓存的跨进程锁文件路径。"""
        run_key = self.run_id or self.project_id or 'unbound'
        safe_key = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in run_key)
        return self.offline_dir / f'.{safe_key}.offline.lock'

    @contextmanager
    def _offline_lock(self) -> Iterator[TextIO]:
        """取得当前 run 的离线缓存互斥锁。"""
        self.offline_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.offline_dir.chmod(0o700)
        except OSError:
            pass
        lock_path = self._offline_lock_path()
        with lock_path.open('a+', encoding='utf-8') as handle:
            try:
                lock_path.chmod(0o600)
            except OSError:
                pass
            flock(handle, LOCK_EX)
            try:
                yield handle
            finally:
                flock(handle, LOCK_UN)

    def _offline_spool_bytes(self) -> int:
        """返回当前 run 可重放离线缓存占用的总字节数。"""
        total = 0
        for path in (self._offline_path(), self._artifact_offline_path()):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                continue
        return total

    def _append_offline_record_locked(self, path: Path, record: Mapping[str, object]) -> None:
        """在已持锁时持久化一条离线记录并检查容量。"""
        try:
            encoded = (json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
        except (TypeError, ValueError) as exc:
            raise TrackingError('离线缓存记录无法序列化') from exc
        if self._offline_spool_bytes() + len(encoded) > self.offline_max_bytes:
            raise TrackingError(f'离线缓存已达到容量上限 {self.offline_max_bytes} 字节')
        with path.open('ab') as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def _write_dead_letter_locked(self, *, source: str, reason: str, record: Mapping[str, object]) -> None:
        """在已持锁时写入不可自动重放的离线记录。"""
        payload = {
            'created_at': int(time.time()),
            'source': source,
            'reason': reason,
            'record': dict(record),
        }
        target = self._offline_dead_letter_path()
        encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
        with target.open('ab') as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            target.chmod(0o600)
        except OSError:
            pass

    def _rewrite_offline_spool_locked(self, path: Path, lines: Iterable[str]) -> None:
        """在已持锁时原子替换离线缓存，避免中断产生半行。"""
        normalized = [line for line in lines if line.strip()]
        if not normalized:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        temp_path = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
        try:
            with temp_path.open('w', encoding='utf-8') as handle:
                handle.write('\n'.join(normalized))
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            temp_path.chmod(0o600)
            os.replace(temp_path, path)
        finally:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    def _headers(self, *, use_tracking_token: bool) -> dict[str, str]:
        """构造 HTTP header。"""
        headers = {'Content-Type': 'application/json'}
        if use_tracking_token:
            return headers
        if self.auth_token:
            headers['Authorization'] = f'Bearer {self.auth_token}'
        return headers

    def _request_json(self, path: str, payload: JsonObject, *, use_tracking_token: bool = True) -> dict[str, object]:
        """发送 JSON 请求并返回 data。"""
        url = f'{self._base_url()}/{path.lstrip("/")}'
        headers = self._headers(use_tracking_token=use_tracking_token)
        if self._transport is not None:
            response = dict(self._transport(url, headers, payload))
        else:
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')
            request = urllib.request.Request(url, data=body, headers=headers, method='POST')
            try:
                with urllib.request.urlopen(request, timeout=30) as resp:
                    response = json.loads(resp.read().decode('utf-8') or '{}')
            except urllib.error.HTTPError as exc:
                message = exc.read().decode('utf-8', errors='replace')
                raise TrackingError(f'HTTP {exc.code}: {message}') from exc
            except OSError as exc:
                raise TrackingError(str(exc)) from exc
        if int(response.get('status', 1)) == 0:
            raise TrackingError(str(response.get('message') or response.get('code') or 'tracking error'))
        data = response.get('data', response)
        if not isinstance(data, dict):
            raise TrackingError('tracking response data 必须是对象')
        return data

    def _put_file(self, url: str, headers: Mapping[str, str], path: Path) -> None:
        """通过预签名 URL 流式上传本地文件。"""
        upload_headers = {str(key): str(value) for key, value in dict(headers or {}).items()}
        upload_headers.setdefault('Content-Length', str(path.stat().st_size))
        if self._upload_transport is not None:
            self._upload_transport(url, upload_headers, path)
            return
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
            raise TrackingError('presigned PUT URL 非法')
        target = parsed.path or '/'
        if parsed.query:
            target = f'{target}?{parsed.query}'
        connection_cls = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
        connection = connection_cls(parsed.netloc, timeout=300)
        try:
            with path.open('rb') as handle:
                connection.request('PUT', target, body=handle, headers=upload_headers)
            response = connection.getresponse()
            response_body = response.read().decode('utf-8', errors='replace')
            if response.status < 200 or response.status >= 300:
                raise TrackingError(f'artifact upload failed: HTTP {response.status}: {response_body}')
        except OSError as exc:
            raise TrackingError(str(exc)) from exc
        finally:
            connection.close()

    def _sha256_file(self, path: Path) -> str:
        """计算本地文件 sha256。"""
        digest = hashlib.sha256()
        with path.open('rb') as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def _artifact_type(self, kind: str) -> str:
        """把 SDK kind 映射到后端 artifact_type。"""
        normalized = str(kind or 'other')
        if normalized in {'checkpoint', 'model', 'metric', 'log', 'tensorboard', 'archive', 'table', 'image', 'other'}:
            return normalized
        return 'other'

    def _write_offline(self, payload: JsonObject) -> None:
        """将失败批次写入离线 JSONL。"""
        record = {'created_at': int(time.time()), 'payload': dict(payload)}
        with self._offline_lock():
            self._append_offline_record_locked(self._offline_path(), record)

    def _write_offline_artifact(self, payload: Mapping[str, object]) -> dict[str, object]:
        """将失败 artifact 上传写入离线 JSONL。"""
        record = {'created_at': int(time.time()), 'payload': dict(payload)}
        with self._offline_lock():
            self._append_offline_record_locked(self._artifact_offline_path(), record)
        return {'offline': True, 'artifact_pending': dict(payload)}

    def _upload_artifact_file(
        self,
        path: Path,
        *,
        kind: str,
        logical_path: str,
        artifact_path: str,
        content_type: str,
        metadata: Mapping[str, object] | None,
    ) -> dict[str, object]:
        """上传单个本地 artifact 文件并完成服务端登记。"""
        if not self.run_id:
            raise TrackingError('SM_RUN_ID 未设置，请先 start_run')
        if not self.tracking_token:
            raise TrackingError('SM_TRACKING_TOKEN 未设置')
        resolved_content_type = content_type or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        resolved_logical_path = artifact_path or logical_path or path.name
        prepare_payload = {
            'token': self.tracking_token,
            'run_id': self.run_id,
            'file_name': path.name,
            'artifact_type': self._artifact_type(kind),
            'content_type': resolved_content_type,
            'size_bytes': path.stat().st_size,
            'logical_path': resolved_logical_path,
            'metadata': dict(metadata or {}),
        }
        prepared = self._request_json('tracking/artifacts/prepare-upload', prepare_payload, use_tracking_token=True)
        upload_url = str(prepared.get('presigned_put_url') or '')
        upload_headers = prepared.get('headers') or {}
        if not isinstance(upload_headers, dict):
            raise TrackingError('artifact upload headers 必须是对象')
        self._put_file(upload_url, {str(k): str(v) for k, v in upload_headers.items()}, path)
        complete_payload = {
            'token': self.tracking_token,
            'run_id': self.run_id,
            'object_key': str(prepared.get('object_key') or ''),
            'artifact_type': self._artifact_type(kind),
            'name': path.name,
            'size_bytes': path.stat().st_size,
            'sha256': self._sha256_file(path),
            'content_type': resolved_content_type,
            'logical_path': resolved_logical_path,
            'metadata': {'sdk_kind': str(kind), **dict(metadata or {})},
        }
        return self._request_json('tracking/artifacts/complete-upload', complete_payload, use_tracking_token=True)

    def start_run(
        self,
        *,
        project_id: str | None = None,
        experiment_id: str | None = None,
        name: str = '',
        framework: str = '',
        tags: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
        offline_resume_key: str | None = None,
        issue_token: bool = True,
        save_context: bool = False,
    ) -> 'TrackingRunContext':
        """创建 TrackingRun；Runner 已注入 run 时直接返回当前上下文。"""
        if self.run_id and self.tracking_token:
            if save_context:
                self.save_context()
            return TrackingRunContext({'id': self.run_id, 'project_id': self.project_id, 'existing': True}, self)
        self.project_id = project_id or self.project_id
        self.experiment_id = experiment_id or self.experiment_id
        if not self.project_id or not self.experiment_id:
            raise TrackingError('project_id 和 experiment_id 必填')
        payload: dict[str, object] = {
            'experiment_id': self.experiment_id,
            'name': name,
            'framework': framework,
            'source': 'sdk',
            'tags': dict(tags or {}),
            'params': dict(params or {}),
            'offline_resume_key': offline_resume_key or '',
            'issue_token': bool(issue_token),
        }
        data = self._request_json(
            f'projects/{self.project_id}/tracking/runs/start',
            payload,
            use_tracking_token=False,
        )
        self.run_id = str(data.get('id') or '')
        token_payload = data.get('tracking_token')
        if isinstance(token_payload, dict):
            self.tracking_token = str(token_payload.get('token') or '')
        if save_context:
            self.save_context()
        return TrackingRunContext(data, self)

    def log_param(self, key: str, value: object) -> None:
        """缓存一个参数。"""
        self._pending_params[str(key)] = value

    def log_params(self, params: Mapping[str, object]) -> None:
        """缓存多个参数。"""
        for key, value in dict(params).items():
            self.log_param(str(key), value)

    def set_tag(self, key: str, value: object) -> None:
        """缓存一个标签。"""
        self._pending_tags[str(key)] = value

    def set_tags(self, tags: Mapping[str, object]) -> None:
        """缓存多个标签。"""
        for key, value in dict(tags).items():
            self.set_tag(str(key), value)

    def log_metric(
        self,
        name: str,
        value: int | float | str,
        *,
        step: int = 0,
        rank: int = 0,
        source: str = 'sdk',
        idempotency_key: str | None = None,
    ) -> None:
        """缓存一个指标样本。"""
        self._pending_metrics.append({
            'name': str(name),
            'value': value,
            'step': int(step),
            'rank': int(rank),
            'source': str(source),
            'idempotency_key': idempotency_key or f'{name}:{step}:{source}:{rank}',
        })

    def log_metrics(
        self,
        metrics: Mapping[str, int | float | str],
        *,
        step: int = 0,
        rank: int = 0,
        source: str = 'sdk',
    ) -> None:
        """缓存多个指标样本。"""
        for name, value in dict(metrics).items():
            self.log_metric(str(name), value, step=step, rank=rank, source=source)

    def log_input_dataset(
        self,
        dataset_version_id: str,
        *,
        role: str = 'train',
        schema_hash: str = '',
        slice_ref: str = '',
    ) -> None:
        """缓存输入数据 lineage。"""
        self._pending_input_datasets.append({
            'dataset_version_id': str(dataset_version_id),
            'role': str(role),
            'schema_hash': str(schema_hash),
            'slice_ref': str(slice_ref),
        })

    def log_artifact(
        self,
        artifact_id: str | os.PathLike[str],
        *,
        kind: str = 'artifact',
        logical_path: str = '',
        artifact_path: str = '',
        content_type: str = '',
        metadata: Mapping[str, object] | None = None,
        offline_on_error: bool = True,
    ) -> dict[str, object] | None:
        """上传本地 artifact 或缓存已登记 artifact 引用。"""
        path = Path(artifact_id)
        if path.exists():
            if not path.is_file():
                raise TrackingError('log_artifact 当前仅支持单文件上传')
            try:
                return self._upload_artifact_file(
                    path,
                    kind=kind,
                    logical_path=logical_path,
                    artifact_path=artifact_path,
                    content_type=content_type,
                    metadata=metadata,
                )
            except TrackingError as exc:
                if not offline_on_error:
                    raise
                resolved_content_type = content_type or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
                resolved_logical_path = artifact_path or logical_path or path.name
                pending = {
                    'path': str(path),
                    'kind': str(kind),
                    'logical_path': resolved_logical_path,
                    'artifact_path': str(artifact_path or ''),
                    'content_type': resolved_content_type,
                    'metadata': dict(metadata or {}),
                    'size_bytes': path.stat().st_size,
                    'sha256': self._sha256_file(path),
                    'error': str(exc),
                }
                return self._write_offline_artifact(pending)
        self._pending_artifact_refs.append({
            'artifact_id': str(artifact_id),
            'kind': str(kind),
            'logical_path': str(logical_path),
        })
        return None

    def log_artifacts(self, artifact_ids: Iterable[str]) -> None:
        """缓存多个已登记 artifact 引用。"""
        for artifact_id in artifact_ids:
            self.log_artifact(str(artifact_id))

    def log_model(self, artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
        """上传或缓存模型 artifact 引用。"""
        return self.log_artifact(artifact_id, kind='model', logical_path=logical_path)

    def log_table(self, artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
        """上传或缓存表格 artifact 引用。"""
        return self.log_artifact(artifact_id, kind='table', logical_path=logical_path)

    def log_image(self, artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
        """上传或缓存图片 artifact 引用。"""
        return self.log_artifact(artifact_id, kind='image', logical_path=logical_path)

    def _pending_payload(self, *, batch_id: str, end_status: str | None = None) -> dict[str, object]:
        """构造待发送批次。"""
        return {
            'token': self.tracking_token,
            'run_id': self.run_id,
            'batch_id': batch_id,
            'params': dict(self._pending_params),
            'tags': dict(self._pending_tags),
            'metrics': list(self._pending_metrics),
            'input_datasets': list(self._pending_input_datasets),
            'artifact_refs': list(self._pending_artifact_refs),
            'end_status': end_status or '',
        }

    def _clear_pending(self) -> None:
        """清空内存待发送批次。"""
        self._pending_params.clear()
        self._pending_tags.clear()
        self._pending_metrics.clear()
        self._pending_input_datasets.clear()
        self._pending_artifact_refs.clear()

    def flush(self, *, batch_id: str | None = None, end_status: str | None = None, offline_on_error: bool = True) -> dict[str, object]:
        """发送当前批次；失败时可写入离线缓存。"""
        if not self.run_id:
            raise TrackingError('SM_RUN_ID 未设置，请先 start_run')
        if not self.tracking_token:
            raise TrackingError('SM_TRACKING_TOKEN 未设置')
        resolved_batch_id = batch_id or f'sdk-{uuid.uuid4()}'
        payload = self._pending_payload(batch_id=resolved_batch_id, end_status=end_status)
        try:
            data = self._request_json('tracking/ingest', payload, use_tracking_token=True)
        except TrackingError:
            if offline_on_error:
                self._write_offline(payload)
                self._clear_pending()
            raise
        self._clear_pending()
        return data

    def flush_offline(self) -> int:
        """重放离线缓存，返回成功重放条数。"""
        with self._offline_lock():
            replayed = self._flush_offline_artifacts_locked()
            replayed += self._flush_offline_metrics_locked()
        return replayed

    def _flush_offline_metrics_locked(self) -> int:
        """在已持锁时重放指标离线缓存。"""
        path = self._offline_path()
        if not path.exists():
            return 0
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        replayed = 0
        remaining: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                self._write_dead_letter_locked(
                    source='tracking_ingest',
                    reason='invalid_json',
                    record={'raw_line': line},
                )
                continue
            if not isinstance(record, dict):
                self._write_dead_letter_locked(
                    source='tracking_ingest',
                    reason='invalid_record',
                    record={'raw_line': line},
                )
                continue
            payload = record.get('payload')
            if not isinstance(payload, dict):
                self._write_dead_letter_locked(
                    source='tracking_ingest',
                    reason='invalid_payload',
                    record=record,
                )
                continue
            try:
                self._request_json('tracking/ingest', payload, use_tracking_token=True)
                replayed += 1
            except TrackingError:
                remaining.append(line)
        self._rewrite_offline_spool_locked(path, remaining)
        return replayed

    def _flush_offline_artifacts_locked(self) -> int:
        """在已持锁时重放 artifact 离线缓存。"""
        path = self._artifact_offline_path()
        if not path.exists():
            return 0
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        replayed = 0
        remaining: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                self._write_dead_letter_locked(
                    source='artifact_upload',
                    reason='invalid_json',
                    record={'raw_line': line},
                )
                continue
            if not isinstance(record, dict):
                self._write_dead_letter_locked(
                    source='artifact_upload',
                    reason='invalid_record',
                    record={'raw_line': line},
                )
                continue
            payload = record.get('payload')
            if not isinstance(payload, dict):
                self._write_dead_letter_locked(
                    source='artifact_upload',
                    reason='invalid_payload',
                    record=record,
                )
                continue
            artifact_path = Path(str(payload.get('path') or ''))
            if not artifact_path.exists() or not artifact_path.is_file():
                payload['error'] = 'artifact file missing'
                self._write_dead_letter_locked(
                    source='artifact_upload',
                    reason='artifact_file_missing',
                    record={'created_at': record.get('created_at'), 'payload': payload},
                )
                continue
            expected_sha = str(payload.get('sha256') or '')
            if expected_sha and self._sha256_file(artifact_path) != expected_sha:
                payload['error'] = 'artifact file sha256 changed'
                self._write_dead_letter_locked(
                    source='artifact_upload',
                    reason='artifact_file_sha256_changed',
                    record={'created_at': record.get('created_at'), 'payload': payload},
                )
                continue
            try:
                self._upload_artifact_file(
                    artifact_path,
                    kind=str(payload.get('kind') or 'artifact'),
                    logical_path=str(payload.get('logical_path') or ''),
                    artifact_path=str(payload.get('artifact_path') or ''),
                    content_type=str(payload.get('content_type') or ''),
                    metadata=dict(payload.get('metadata') or {}),
                )
                replayed += 1
            except TrackingError as exc:
                payload['error'] = str(exc)
                remaining.append(json.dumps({'created_at': record.get('created_at'), 'payload': payload}, ensure_ascii=False, sort_keys=True))
        self._rewrite_offline_spool_locked(path, remaining)
        return replayed

    def end_run(self, *, status: str = 'finished') -> dict[str, object]:
        """结束当前 run。"""
        return self.flush(end_status=status)


_ACTIVE_RUN_STACK: contextvars.ContextVar[tuple['TrackingRunContext', ...]] = contextvars.ContextVar(
    'tenon_training_active_run_stack',
    default=(),
)


class TrackingRunContext(dict[str, object]):
    """可作为 dict 使用的 TrackingRun 上下文管理器。"""

    def __init__(self, payload: Mapping[str, object], client: TrackingClient) -> None:
        """保存 run payload 和所属客户端。"""
        super().__init__(dict(payload))
        self._client = client
        self._ended = False
        self._entered = False

    @property
    def client(self) -> TrackingClient:
        """返回当前 run 使用的客户端。"""
        return self._client

    @property
    def ended(self) -> bool:
        """返回 run 是否已通过本上下文结束。"""
        return self._ended

    def __enter__(self) -> 'TrackingRunContext':
        """进入 active run 栈。"""
        if not self._entered:
            _ACTIVE_RUN_STACK.set((*_ACTIVE_RUN_STACK.get(), self))
            self._entered = True
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: object) -> bool:
        """退出上下文时按异常状态结束 run。"""
        try:
            if not self._ended:
                self.end(status='failed' if exc_type is not None else 'finished')
        except TrackingError:
            if exc_type is None:
                raise
        finally:
            self._pop_active()
        return False

    def _pop_active(self) -> None:
        """从 active run 栈移除当前上下文。"""
        stack = _ACTIVE_RUN_STACK.get()
        _ACTIVE_RUN_STACK.set(tuple(item for item in stack if item is not self))
        self._entered = False

    def end(self, *, status: str = 'finished') -> dict[str, object]:
        """显式结束 run，并防止 context exit 重复结束。"""
        result = self._client.end_run(status=status)
        self._ended = True
        run_payload = result.get('run')
        if isinstance(run_payload, Mapping):
            self.update(dict(run_payload))
        return result


def active_run() -> TrackingRunContext | None:
    """返回当前 contextvars active run。"""
    stack = _ACTIVE_RUN_STACK.get()
    return stack[-1] if stack else None


def _current_client() -> TrackingClient:
    """返回 active run client；没有 active run 时返回默认 client。"""
    current = active_run()
    return current.client if current is not None else get_default_client()


_DEFAULT_CLIENT: TrackingClient | None = None


def get_default_client() -> TrackingClient:
    """返回进程级默认 TrackingClient。"""
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = TrackingClient()
    return _DEFAULT_CLIENT


def start_run(**kwargs: object) -> TrackingRunContext:
    """使用默认客户端创建 run。"""
    return get_default_client().start_run(**kwargs)


def end_run(*, status: str = 'finished') -> dict[str, object]:
    """使用默认客户端结束 run。"""
    current = active_run()
    if current is not None:
        return current.end(status=status)
    return get_default_client().end_run(status=status)


def flush() -> dict[str, object]:
    """使用默认客户端 flush。"""
    return _current_client().flush()


def log_param(key: str, value: object) -> None:
    """使用默认客户端记录参数。"""
    _current_client().log_param(key, value)


def log_params(params: Mapping[str, object]) -> None:
    """使用默认客户端记录多个参数。"""
    _current_client().log_params(params)


def log_metric(name: str, value: int | float | str, *, step: int = 0) -> None:
    """使用默认客户端记录指标。"""
    _current_client().log_metric(name, value, step=step)


def log_metrics(metrics: Mapping[str, int | float | str], *, step: int = 0) -> None:
    """使用默认客户端记录多个指标。"""
    _current_client().log_metrics(metrics, step=step)


def set_tag(key: str, value: object) -> None:
    """使用默认客户端设置标签。"""
    _current_client().set_tag(key, value)


def set_tags(tags: Mapping[str, object]) -> None:
    """使用默认客户端设置多个标签。"""
    _current_client().set_tags(tags)


def log_input_dataset(dataset_version_id: str, *, role: str = 'train') -> None:
    """使用默认客户端记录输入数据。"""
    _current_client().log_input_dataset(dataset_version_id, role=role)


def log_artifact(
    artifact_id: str | os.PathLike[str],
    *,
    kind: str = 'artifact',
    logical_path: str = '',
    artifact_path: str = '',
    content_type: str = '',
    metadata: Mapping[str, object] | None = None,
    offline_on_error: bool = True,
) -> dict[str, object] | None:
    """使用默认客户端上传 artifact 或记录 artifact 引用。"""
    return _current_client().log_artifact(
        artifact_id,
        kind=kind,
        logical_path=logical_path,
        artifact_path=artifact_path,
        content_type=content_type,
        metadata=metadata,
        offline_on_error=offline_on_error,
    )


def log_artifacts(artifact_ids: Iterable[str]) -> None:
    """使用默认客户端记录多个 artifact 引用。"""
    _current_client().log_artifacts(artifact_ids)


def log_model(artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
    """使用默认客户端上传或记录模型 artifact。"""
    return _current_client().log_model(artifact_id, logical_path=logical_path)


def log_table(artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
    """使用默认客户端上传或记录表格 artifact。"""
    return _current_client().log_table(artifact_id, logical_path=logical_path)


def log_image(artifact_id: str | os.PathLike[str], *, logical_path: str = '') -> dict[str, object] | None:
    """使用默认客户端上传或记录图片 artifact。"""
    return _current_client().log_image(artifact_id, logical_path=logical_path)
