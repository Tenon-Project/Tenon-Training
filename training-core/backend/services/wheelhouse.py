"""通过中央 PyPI 仓库预热、锁定并分发 venv 依赖。"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import Mapping, Optional

from ..dtos import ActorContext
from ..exceptions import IDORError, NotFound, ValidationError
from ..repositories.project_access import ProjectAccessRepository
from ..repositories.wheelhouses import WheelhouseBuildRecord, WheelhouseRepository
from .wheelhouse_log import WheelhouseBuildLogSink


WHEELHOUSE_TASK_TYPE = 'training_core.build_wheelhouse'
WHEELHOUSE_STATUS_PENDING = 'pending'
WHEELHOUSE_STATUS_BUILDING = 'building'
WHEELHOUSE_STATUS_READY = 'ready'
WHEELHOUSE_STATUS_FAILED = 'failed'
WHEELHOUSE_STATUSES = frozenset({
    WHEELHOUSE_STATUS_PENDING,
    WHEELHOUSE_STATUS_BUILDING,
    WHEELHOUSE_STATUS_READY,
    WHEELHOUSE_STATUS_FAILED,
})

_SHA256_RE = re.compile(r'^[a-fA-F0-9]{64}$')
_PYTHON_RE = re.compile(r'^3(?:\.\d{1,2}){0,2}$')
_DIM_RE = re.compile(r'^[A-Za-z0-9_.+-]{0,80}$')
_MAX_REQUIREMENTS_BYTES = 2 * 1024 * 1024


def _data():
    """取当前插件实例的 DataClient（插件不可用时抛异常）。"""
    from .. import _get_plugin

    return _get_plugin().ctx.data


def _repository() -> WheelhouseRepository:
    """构造 Wheelhouse 仓储实例。"""
    return WheelhouseRepository(_data())


def _require_member(actor: ActorContext, project_id: str) -> None:
    """要求操作者为项目成员（超管与服务调用方放行）。"""
    if actor.is_superuser or actor.is_service_actor:
        return
    try:
        ProjectAccessRepository(_data()).require_member(project_id, user_id=actor.user_id)
    except PermissionError as exc:
        raise IDORError('不是项目成员') from exc


def _storage(plugin):
    ctx = plugin.ctx or plugin.context
    return ctx.object_storage if ctx is not None else None


def maybe_prepare_wheelhouse_for_version(actor: ActorContext, version) -> Optional[dict]:
    """为 venv 类型的 EnvPresetVersion 惰性创建/复用 wheel 缓存构建记录。

    不适用的版本（非 venv、旧式整包分发、缺 requirements）直接返回 None；
    入队失败只记告警不阻断调用方。
    """
    if version.kind != 'venv':
        return None
    spec = _spec_dict(version.spec_json or {})
    if _has_legacy_venv_archive(spec):
        return None
    requirements_text = str(spec.get('requirements_text') or '').strip()
    requirements_object_key = str(
        spec.get('requirements_object_key') or spec.get('requirements_key') or ''
    ).strip()
    if not (requirements_text or requirements_object_key):
        return None
    try:
        build = ensure_wheelhouse_build(
            actor,
            env_preset_version_id=str(version.id),
            force=False,
        )
        return build_to_response(build, include_presigned=False)
    except Exception as exc:
        from src.plugin_sdk import Log
        Log.warning(f'[training-core/wheelhouse] enqueue failed for env_version={version.id}: {exc}')
        return None


def ensure_wheelhouse_build(
    actor: ActorContext,
    *,
    env_preset_version_id: str,
    preset_id: str = '',
    force: bool = False,
) -> WheelhouseBuildRecord:
    """确保指定 venv 版本存在 wheel 缓存构建，必要时入队构建任务。

    Args:
        actor: 操作者上下文，须为版本所属项目的成员。
        env_preset_version_id: EnvPreset 版本 ID。
        preset_id: 可选的预设 ID，用于交叉校验版本归属。
        force: 是否强制重建（忽略近期重复请求）。

    Returns:
        最新状态的构建记录。

    Raises:
        IDORError: 未授权或非项目成员。
        NotFound: 版本不存在。
        ValidationError: 非 venv 版本、旧式整包分发、远程 requirements 或未声明架构。
    """
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')

    repository = _repository()
    version = repository.env_version(env_preset_version_id)
    if version is None:
        raise NotFound('EnvPreset 版本不存在')

    if preset_id and version.preset_id != str(preset_id):
        raise NotFound('EnvPreset 版本不存在')
    _require_member(actor, version.project_id)
    if version.kind != 'venv':
        raise ValidationError('只有 venv 环境版本支持 wheel 缓存构建')

    spec = normalize_venv_spec(version.spec or {})
    if _has_legacy_venv_archive(spec):
        raise ValidationError('venv_archive_url 是旧式整包分发；wheel 缓存模式请使用 requirements')
    if str(spec.get('requirements_url') or '').strip():
        raise ValidationError('requirements_url 不能用于服务端 wheel 缓存；请上传/粘贴 requirements 内容')
    if str(spec.get('architecture') or '').strip().lower() in {'', 'any'}:
        raise ValidationError('请填写 venv 目标节点架构，例如 x86_64 或 aarch64')

    requirements_text, requirements_key, requirements_sha = _materialize_requirements(actor, version, spec)
    cache_key = build_cache_key(
        requirements_sha=requirements_sha,
        python_version=spec['python_version'],
        platform=spec['platform'],
        architecture=spec['architecture'],
        cuda_version=spec['cuda_version'],
    )

    requested = repository.request(
        version, cache_key=cache_key, requirements_key=requirements_key,
        requirements_sha=requirements_sha, python_version=spec['python_version'],
        platform=spec['platform'], architecture=spec['architecture'],
        cuda_version=spec['cuda_version'], actor_user_id=actor.user_id, force=bool(force),
        now=datetime.now().astimezone() - timedelta(minutes=30),
    )
    return _enqueue_if_needed(requested.build, request_event_id=requested.event_id)


def normalize_venv_spec(spec_json: Mapping) -> dict:
    """规范化 venv 环境 spec：校验 python_version 并归一各维度字段。

    Raises:
        ValidationError: python_version 缺失/格式非法，或维度字段含非法字符。
    """
    spec = _spec_dict(spec_json)
    python_version = str(spec.get('python_version') or spec.get('python') or '').strip()
    if not python_version:
        raise ValidationError('python_version 必填')
    if not _PYTHON_RE.fullmatch(python_version):
        raise ValidationError(f'python_version 格式非法: {python_version!r}')
    platform = _normalize_dim(spec.get('platform') or 'linux', 'platform')
    architecture = _normalize_dim(spec.get('architecture') or spec.get('arch') or '', 'architecture')
    cuda_version = _normalize_dim(spec.get('cuda_version') or '', 'cuda_version')
    return {
        **spec,
        'python_version': python_version,
        'platform': platform,
        'architecture': architecture,
        'cuda_version': cuda_version,
    }


def build_cache_key(
    *,
    requirements_sha: str,
    python_version: str,
    platform: str,
    architecture: str,
    cuda_version: str,
) -> str:
    """由依赖哈希与解释器/平台/架构/CUDA 维度派生稳定缓存键。"""
    dims = {
        'requirements_sha256': _normalize_sha(requirements_sha, 'requirements_sha256'),
        'python_version': python_version,
        'platform': platform or 'linux',
        'architecture': architecture or 'any',
        'cuda_version': cuda_version or 'none',
    }
    canonical = '|'.join(f'{k}={dims[k]}' for k in sorted(dims))
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return f"wheelhouse-py{python_version}-{(architecture or 'any')}-{digest[:24]}"


def build_to_response(build: WheelhouseBuildRecord, *, include_presigned: bool = False) -> dict:
    """把构建记录序列化为响应字典；include_presigned 时附带预签名 URL。"""
    data = {
        'id': build.id,
        'env_preset_version_id': build.env_preset_version_id,
        'preset_id': build.preset_id,
        'project_id': build.project_id,
        'status': build.status,
        'cache_key': build.cache_key,
        'python_version': build.python_version,
        'platform': build.platform,
        'architecture': build.architecture,
        'cuda_version': build.cuda_version,
        'requirements_object_key': build.requirements_object_key,
        'requirements_sha256': build.requirements_sha256,
        'wheelhouse_object_key': build.wheelhouse_object_key,
        'wheelhouse_sha256': build.wheelhouse_sha256,
        'wheel_count': int(build.wheel_count or 0),
        'size_bytes': int(build.size_bytes or 0),
        'build_task_id': build.build_task_id,
        'error_message': build.error_message,
        'created_by_id': int(build.created_by_id or 0),
        'created_at': build.created_at.isoformat() if build.created_at else None,
        'updated_at': build.updated_at.isoformat() if build.updated_at else None,
    }
    if include_presigned:
        urls = presign_wheelhouse(build)
        data.update(urls)
    return data


def get_wheelhouse_for_version(
    actor: ActorContext,
    env_preset_version_id: str,
    *,
    preset_id: str = '',
) -> Optional[object]:
    """取指定版本最新一份 wheel 缓存记录（任意状态）；无记录返回 None。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    repository = _repository()
    version = repository.env_version(env_preset_version_id)
    if version is None:
        raise NotFound('EnvPreset 版本不存在')
    if preset_id and version.preset_id != str(preset_id):
        raise NotFound('EnvPreset 版本不存在')
    _require_member(actor, version.project_id)
    rows = repository.list_for_version(version.id)
    return rows[0] if rows else None


def list_wheelhouses_for_version(
    actor: ActorContext,
    env_preset_version_id: str,
    *,
    preset_id: str = '',
):
    """列出指定版本的全部 wheel 缓存记录（项目成员可见）。"""
    if not isinstance(actor, ActorContext) or actor.is_anonymous:
        raise IDORError('未授权')
    repository = _repository()
    version = repository.env_version(env_preset_version_id)
    if version is None:
        raise NotFound('EnvPreset 版本不存在')
    if preset_id and version.preset_id != str(preset_id):
        raise NotFound('EnvPreset 版本不存在')
    _require_member(actor, version.project_id)
    return repository.list_for_version(version.id)


def latest_ready_wheelhouse_for_version(version) -> Optional[WheelhouseBuildRecord]:
    """返回最新一份已就绪的 wheel 缓存。

    优先选择声明了具体架构的缓存：早期构建没有声明架构，产物实际属于构建
    主机（通常是面板）。多架构集群下把这类缓存当成通用产物下发给异构节点
    会直接安装失败，因此它们只能在没有其它候选时兜底。
    """

    rows = _repository().list_for_version(
        str(version.id), status=WHEELHOUSE_STATUS_READY, newest_field='updated_at',
    )
    for row in rows:
        if str(row.architecture or '').strip():
            return row
    return rows[0] if rows else None


def ready_wheelhouse_for_architecture(
    version,
    architecture: str,
) -> Optional[WheelhouseBuildRecord]:
    """按目标节点架构挑选已就绪的 wheel 缓存。

    依赖包里的二进制 wheel 与 CPU 架构强绑定（aarch64 的 torch wheel 装不进
    x86_64 节点）。原实现只取「最新一份 ready」缓存，多架构集群下会把面板
    架构构建的缓存下发给异构节点，prepare 必然以 ``package install failed``
    失败。这里只接受架构完全一致的缓存；``any`` 视为未声明，不放行。
    """

    target = str(architecture or '').strip().lower()
    if not target:
        return None
    rows = _repository().list_for_version(
        str(version.id), status=WHEELHOUSE_STATUS_READY, newest_field='updated_at',
    )
    for row in rows:
        if str(row.architecture or '').strip().lower() == target:
            return row
    return None


def latest_requirements_build_for_version(version) -> Optional[WheelhouseBuildRecord]:
    """取最新一份带 requirements 存储键的构建记录（可能未就绪）。"""
    rows = _repository().list_for_version(str(version.id), newest_field='updated_at')
    return next((row for row in rows if row.requirements_object_key), None)


def require_ready_dependencies(env_preset_version_id: str, env_spec: Mapping) -> None:
    """提交 venv 任务前确认依赖分发物已就绪。

    venv 运行时不提供直连网络安装能力（节点侧明确拒绝「只有 requirements
    地址、没有 wheel 缓存或归档」的请求）。若允许提交，任务会在派发阶段以
    ``package install failed`` 失败，并可能留下泄漏的 GPU 预留。这里提前
    阻塞并给出可行动提示，把失败暴露在提交时而不是几分钟后的队列里。
    """

    from src.plugin_sdk.errors import PluginValidationError

    spec = _spec_dict(env_spec)
    if str(spec.get('venv_archive_url') or spec.get('venv_archive_object_key') or '').strip():
        return
    if not str(spec.get('requirements_text') or spec.get('requirements_object_key') or '').strip():
        raise PluginValidationError('venv 环境缺少依赖声明，请先在环境预设中补充 requirements')
    target = str(spec.get('architecture') or spec.get('arch') or '').strip().lower()
    if target in {'', 'any'}:
        raise PluginValidationError('请在 venv 环境预设中指定目标节点架构并重新构建依赖缓存')
    rows = _repository().list_for_version(str(env_preset_version_id))
    if any(
        str(row.status or '') == WHEELHOUSE_STATUS_READY
        and str(row.architecture or '').strip().lower() == target
        and str(row.requirements_object_key or '').strip()
        for row in rows
    ):
        return
    raise PluginValidationError(
        f'venv 依赖缓存尚未就绪，请先为目标架构 {target} 构建 wheel 缓存再提交',
    )


def enrich_spec_for_runner(
    version,
    spec_json: Mapping,
    *,
    architecture: str = '',
) -> dict:
    """为 venv 环境补齐依赖分发地址。

    给出 ``architecture`` 时只使用同架构的 wheel 缓存，避免把面板架构构建的
    二进制包下发给异构节点。
    """

    spec = _spec_dict(spec_json)
    spec.pop('wheel_files', None)
    if version.kind != 'venv' or _has_legacy_venv_archive(spec) or spec.get('venv_archive_object_key'):
        return spec
    architecture = str(architecture or spec.get('architecture') or spec.get('arch') or '').strip().lower()
    ready = (
        ready_wheelhouse_for_architecture(version, architecture)
        if architecture
        else latest_ready_wheelhouse_for_version(version)
    )
    requirements_source = ready or latest_requirements_build_for_version(version)
    if architecture and requirements_source and str(requirements_source.architecture).strip().lower() != architecture:
        raise ValidationError(f'没有适用于 {architecture} 的 venv 依赖缓存')
    if requirements_source is None:
        return spec
    urls = presign_wheelhouse(requirements_source, absolute=True)
    enriched = {
        **spec,
        'requirements_url': urls.get('requirements_url') or spec.get('requirements_url', ''),
        'requirements_presigned_url': urls.get('requirements_url') or spec.get('requirements_presigned_url', ''),
        'requirements_object_key': requirements_source.requirements_object_key,
        'requirements_sha256': requirements_source.requirements_sha256,
        'platform': requirements_source.platform,
        'architecture': requirements_source.architecture,
        'cuda_version': requirements_source.cuda_version,
    }
    if ready is None:
        return enriched
    return {
        **enriched,
        **({'wheel_files': urls['wheel_files']} if 'wheel_files' in urls else {}),
        'wheelhouse_url': urls.get('wheelhouse_url', ''),
        'wheelhouse_presigned_url': urls.get('wheelhouse_url', ''),
        'wheelhouse_object_key': ready.wheelhouse_object_key,
        'wheelhouse_sha256': ready.wheelhouse_sha256,
        'wheelhouse_cache_key': ready.cache_key,
    }


def presign_wheelhouse(build: WheelhouseBuildRecord, *, absolute: bool = False) -> dict:
    """签发依赖包地址，供 Runner 使用时返回完整地址。"""
    plugin = _resolve_plugin()
    urls = {'requirements_url': '', 'wheelhouse_url': ''}
    if plugin is None:
        return urls
    storage = _storage(plugin)
    if storage is None:
        return urls
    address_options = {'absolute': True} if absolute else {}
    if build.requirements_object_key:
        try:
            urls['requirements_url'] = storage.presigned_get(
                build.requirements_object_key,
                expires_seconds=3600,
                **address_options,
            )
        except Exception:
            urls['requirements_url'] = ''
    if build.status == WHEELHOUSE_STATUS_READY and build.wheelhouse_object_key.startswith('preheat:'):
        if absolute:
            manifest = plugin.ctx.packages.preheat_files(build.wheelhouse_object_key[8:], operation='sign')
            if manifest.get('status') == 'restoring':
                raise ValidationError('中央仓库正在恢复缺失的依赖文件，请稍后重试')
            if not urls['requirements_url'] or manifest['sha256'] != build.wheelhouse_sha256:
                raise ValidationError('中央依赖清单或安装文件不可用')
            urls['wheel_files'] = manifest['files']
        return urls
    if build.status == WHEELHOUSE_STATUS_READY and build.wheelhouse_object_key:
        try:
            urls['wheelhouse_url'] = storage.presigned_get(
                build.wheelhouse_object_key,
                expires_seconds=3600,
                **address_options,
            )
        except Exception:
            urls['wheelhouse_url'] = ''
    return urls


def build_wheelhouse_handler(payload: Mapping[str, object]) -> dict:
    """worker 任务入口：校验 payload 后执行构建。"""
    if not isinstance(payload, Mapping):
        return {'built': False, 'reason': 'invalid_payload'}
    build_id = str(payload.get('build_id') or '')
    if not build_id:
        return {'built': False, 'reason': 'missing_build_id'}
    if set(payload) == {'build_id'}:
        return run_wheelhouse_build(build_id)
    if (set(payload) != {'build_id', 'version', 'poll'} or type(payload['version']) is not int
            or type(payload['poll']) is not int or not 1 <= payload['poll'] <= 720):
        raise ValidationError('预热查询参数无效')
    build = _repository().get(build_id)
    if not build or build.version != payload['version'] or build.status != 'building':
        return {'reason': 'superseded'}
    return _sync_preheat(_resolve_plugin(), build, payload['poll'])


def run_wheelhouse_build(build_id: str) -> dict:
    repository = _repository()
    build = repository.get(build_id)
    if build is None:
        return {'built': False, 'reason': 'build_not_found', 'build_id': str(build_id)}

    if build.status == WHEELHOUSE_STATUS_READY and build.wheelhouse_object_key:
        return build_to_response(build)

    plugin = _resolve_plugin()
    if plugin is None:
        _mark_failed(build, 'training-core plugin instance not available')
        # 订阅者可能已按 pending/building 建立实时流，必须推终态避免一直等待。
        _push_failed_terminal(plugin, build, 'training-core plugin instance not available')
        return {'built': False, 'reason': 'plugin_unavailable', 'build_id': str(build_id)}

    if build.status == 'building' and build.wheelhouse_object_key.startswith('preheat:'):
        return _sync_preheat(plugin, build, 1)
    claim = repository.claim(
        build.id, stale_before=datetime.now().astimezone() - timedelta(minutes=30),
    )
    build = claim.build
    if build is None:
        return {'built': False, 'reason': 'build_not_found', 'build_id': str(build_id)}
    if not claim.claimed:
        return {
            'built': build.status == WHEELHOUSE_STATUS_READY,
            'reason': 'already_ready' if build.status == WHEELHOUSE_STATUS_READY else 'build_busy',
            'build_id': build.id,
        }

    try:
        storage = _storage(plugin)
        raw = bytes(storage.read(build.requirements_object_key, max_bytes=_MAX_REQUIREMENTS_BYTES))
        if hashlib.sha256(raw).hexdigest() != build.requirements_sha256:
            raise ValidationError('依赖文件摘要不匹配')
        job = plugin.ctx.packages.preheat(
            requirements_text=raw.decode('utf-8-sig'),
            idempotency_key=f'env:{build.id}:{build.version}',
            target={'python_version': build.python_version, 'platform': build.platform,
                    'architecture': build.architecture, 'accelerator': build.cuda_version},
        )
        build = repository.bind_preheat(build, 'preheat:' + job['job_id'])
    except Exception as exc:
        message = f'依赖预热提交失败（{type(exc).__name__}）'
        _mark_failed(build, message)
        _push_failed_terminal(plugin, build, message)
        return {'built': False, 'reason': 'build_failed', 'error': message}
    return _sync_preheat(plugin, build, 0)


_STAGES = {
    'resolve_requirements': '解析依赖', 'resolver': '选择软件源', 'resolve_index': '查询版本',
    'fetch_file': '下载', 'read_cache': '读取中央缓存', 'verify_file': '校验文件',
    'capacity_check': '检查容量', 'publish_file': '写入中央仓库',
}


def _sync_preheat(plugin, build, poll):
    try:
        return _advance_preheat(plugin, build, poll)
    except Exception as exc:
        current = _repository().get(build.id)
        if not current or current.version != build.version or current.status != 'building':
            return {'reason': 'superseded'}
        message = f'读取中央预热任务或锁定依赖失败（{type(exc).__name__}）'
        _mark_failed(current, message)
        _push_failed_terminal(plugin, current, message)
        return {'built': False, 'reason': 'build_failed', 'error': message}


def _format_transfer_bytes(value: int | float) -> str:
    """使用二进制大小单位显示下载量或每秒速率。"""
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024 or unit == 'TiB':
            return f'{value:.0f} {unit}' if unit == 'B' else f'{value:.2f} {unit}'
        value /= 1024


def _preheat_progress_line(progress: Mapping[str, object]) -> str:
    stage = _STAGES.get(progress.get('stage'), '等待中央仓库预热')
    name = progress.get('filename') or progress.get('package') or ''
    line = f'{stage} {name}'.strip()
    total = progress.get('total_bytes')
    received = progress.get('received_bytes', progress.get('downloaded_bytes', 0))
    if type(received) is not int or received < 0:
        received = 0
    if type(total) is int and total > 0:
        received = min(received, total)
        line += f' {_format_transfer_bytes(received)} / {_format_transfer_bytes(total)} ({received / total:.1%})'
        if progress.get('stage') == 'fetch_file':
            filled = received * 24 // total
            line += ' [' + '█' * filled + '░' * (24 - filled) + ']'
    elif received > 0:
        line += f' {_format_transfer_bytes(received)}'
    if progress.get('stage') == 'fetch_file':
        speed = progress.get('download_bps')
        if type(speed) in (int, float) and 0 <= speed < 2**40:
            line += f'  {_format_transfer_bytes(speed)}/s'
    return line + '\n'


def _advance_preheat(plugin, build, poll):
    packages = plugin.ctx.packages
    job_id = build.wheelhouse_object_key.removeprefix('preheat:')
    sink = WheelhouseBuildLogSink(plugin, build)
    if poll:
        sink.resume()
    state = packages.preheat_status(job_id)
    status = state.get('status')
    progress = state.get('progress', {})
    if status in {'queued', 'resolving', 'downloading', 'cancel_requested'} and poll < 720:
        line = _preheat_progress_line(progress)
        if not sink.text.endswith(line):
            sink.feed('stdout', line)
            sink.flush_push()
        plugin.host_enqueue_task(
            'default', WHEELHOUSE_TASK_TYPE,
            {'build_id': build.id, 'version': build.version, 'poll': poll + 1},
            delay_seconds=5, idempotency_key=f'preheat:{build.id}:{build.version}:{poll+1}',
        )
        return {'build_id': build.id, 'status': 'building'}
    if status == 'succeeded':
        manifest = packages.preheat_files(job_id, operation='lock')
        if manifest.get('status') == 'restoring':
            if poll >= 720:
                raise ValidationError('依赖恢复超时')
            plugin.host_enqueue_task('default', WHEELHOUSE_TASK_TYPE,
                {'build_id': build.id, 'version': build.version, 'poll': poll + 1},
                delay_seconds=5, idempotency_key=f'preheat:{build.id}:{build.version}:{poll+1}')
            return {'build_id': build.id, 'status': 'building'}
        try:
            updated = _repository().complete(
                build, object_key=build.wheelhouse_object_key, digest=manifest['sha256'],
                wheel_count=len(manifest['files']), size_bytes=manifest['size_bytes'],
            )
        except Exception:
            current = _repository().get(build.id)
            if current and current.status == 'ready' and current.wheelhouse_object_key == build.wheelhouse_object_key:
                return build_to_response(current)
            if not current or current.wheelhouse_object_key != build.wheelhouse_object_key:
                packages.preheat_files(job_id, operation='release')
            raise
        sink.feed('stdout', ''.join(
            ('复用 ' if item['result'] == 'skipped' else '已预热 ') + item['filename'] + '\n'
            for item in state['items']
        ))
        sink.finish(status='ready')
        return build_to_response(updated)
    reason = state.get('failure_code') or ('timeout' if poll >= 720 else status or 'missing')
    message = {
        'capacity': '中央仓库可用空间不足',
        'dependency_conflict': '依赖版本冲突',
        'missing_distribution': '没有适用于目标环境的安装包',
        'dependency_resolution': '无法解析目标环境依赖',
        'source_unavailable': '软件源不可用',
        'storage_unavailable': '中央仓库存储不可用',
        'timeout': '依赖预热超时',
        'cancelled': '预热已取消',
    }.get(state.get('failure_kind') or reason, f'中央仓库预热失败（{reason}）')
    details = [message, state.get('failure_detail', '')]
    details.extend(f"{item['filename']} {item['failure_code']}" for item in state.get('items', ())
                   if item.get('failure_code'))
    sink.feed('stderr', '\n'.join(filter(None, details)) + '\n')
    _mark_failed(build, message)
    sink.finish(status='failed', error_message=message)
    return {'built': False, 'reason': 'build_failed', 'error': message}


def _materialize_requirements(actor: ActorContext, version, spec: dict) -> tuple[str, str, str]:
    """把 requirements 声明落为对象存储内容，返回 (文本, 对象键, SHA-256)。

    优先使用内联文本（≤2MiB，按内容哈希写键）；其次复用已声明的对象键。
    远程 requirements_url 被拒绝：服务端构建不允许拉取任意外部地址。

    Raises:
        ValidationError: 文本超限、哈希非法、仅远程地址或完全缺失声明。
        RuntimeError: 插件实例或对象存储不可用。
    """
    text = str(spec.get('requirements_text') or '')
    key = str(spec.get('requirements_object_key') or spec.get('requirements_key') or '').strip()
    declared_hash = str(spec.get('requirements_sha256') or spec.get('requirements_hash') or '').strip()
    if text.strip():
        data = text.encode('utf-8')
        if len(data) > _MAX_REQUIREMENTS_BYTES:
            raise ValidationError('requirements_text 不能超过 2MiB')
        digest = hashlib.sha256(data).hexdigest()
        object_key = (
            f"env-requirements/{version.project_id}/"
            f"{version.id}/{digest}.txt"
        )
        plugin = _resolve_plugin()
        if plugin is None:
            raise RuntimeError('training-core plugin instance not available')
        storage = _storage(plugin)
        if storage is None:
            raise RuntimeError('training-core plugin context missing object_storage')
        storage.write(object_key, data, content_type='text/plain')
        return text, object_key, digest

    if key:
        digest = _normalize_sha(declared_hash, 'requirements_sha256')
        return '', key, digest

    url = str(spec.get('requirements_url') or '').strip()
    if url:
        raise ValidationError('requirements_url 不能用于服务端 wheel 缓存；请上传/粘贴 requirements 内容')

    raise ValidationError('venv 环境必须提供 requirements_text 或 requirements_object_key')


def _enqueue_if_needed(
    build: WheelhouseBuildRecord, *, request_event_id: str = '',
) -> WheelhouseBuildRecord:
    """按需入队构建任务；幂等键绑定构建、缓存键与请求事件，防重复派发。"""
    if build.status == WHEELHOUSE_STATUS_READY:
        return build
    plugin = _resolve_plugin()
    if plugin is None:
        return build
    if not request_event_id:
        request_event_id = _repository().latest_request_event_id(build.id)
    task_id = plugin.host_enqueue_task(
        'default',
        WHEELHOUSE_TASK_TYPE,
        {'build_id': build.id},
        idempotency_key=(
            f'wheelhouse:{build.id}:{build.cache_key}:{request_event_id}'
        ),
    )
    if task_id and task_id != (build.build_task_id or '') and build.status == 'pending':
        build = _repository().set_task_id(build, str(task_id))
    return build


def _mark_failed(build: WheelhouseBuildRecord, message: str) -> None:
    """把构建记录标记为失败并记录原因。"""
    _repository().fail(build.id, message=message, expected_version=build.version)


def _push_failed_terminal(plugin, build: WheelhouseBuildRecord, message: str) -> None:
    """构建无法启动时推送失败终态。

    正常路径由 ``WheelhouseBuildLogSink.finish`` 推送；此处覆盖「插件实例
    不可用」等提前返回的分支，否则已订阅的浏览器会永久等待。
    推送失败静默：数据库状态已是 failed，前端重新读取列表即可恢复。
    """
    sink = WheelhouseBuildLogSink(plugin, build)
    sink.finish(status=WHEELHOUSE_STATUS_FAILED, error_message=message)


def resolve_runtime_plugin():
    """返回承载本模块运行时能力的插件实例；不可用时抛 503。

    供 API 层使用，避免跨层调用下划线私有函数。
    """
    plugin = _resolve_plugin()
    if plugin is None:
        from ..exceptions import UpstreamUnavailable
        raise UpstreamUnavailable('training-core 插件实例不可用')
    return plugin


def _resolve_plugin():
    """尽力获取 training-core 插件实例；任何异常都吞掉返回 None。"""
    try:
        from .. import _get_plugin
        return _get_plugin()
    except Exception:
        return None


def _spec_dict(value: Mapping) -> dict:
    """把 spec 映射安全转为可变字典；非 dict 返回空字典。"""
    if isinstance(value, dict):
        return dict(value)
    return {}


def _normalize_sha(value: str, field_name: str) -> str:
    """规范化并校验 SHA-256 哈希串（64 位十六进制，转小写）。"""
    text = str(value or '').strip().lower()
    if not _SHA256_RE.fullmatch(text):
        raise ValidationError(f'{field_name} 必须是 64 位 sha256')
    return text


def _normalize_dim(value, field_name: str) -> str:
    """规范化并校验维度/标签串（长度上限与字符白名单）。"""
    text = str(value or '').strip()
    if len(text) > 80 or not _DIM_RE.fullmatch(text):
        raise ValidationError(f'{field_name} 包含非法字符')
    return text


def _has_legacy_venv_archive(spec: Mapping) -> bool:
    """判断 spec 是否携带旧式整包分发字段（与 wheel 缓存模式互斥）。"""
    return bool(
        spec.get('venv_archive_url')
        or spec.get('venv_package_url')
        or spec.get('venv_url')
        or spec.get('venv_archive_presigned_url')
    )


__all__ = (
    'WHEELHOUSE_TASK_TYPE',
    'WHEELHOUSE_STATUS_PENDING',
    'WHEELHOUSE_STATUS_BUILDING',
    'WHEELHOUSE_STATUS_READY',
    'WHEELHOUSE_STATUS_FAILED',
    'maybe_prepare_wheelhouse_for_version',
    'ensure_wheelhouse_build',
    'build_to_response',
    'get_wheelhouse_for_version',
    'list_wheelhouses_for_version',
    'latest_ready_wheelhouse_for_version',
    'latest_requirements_build_for_version',
    'enrich_spec_for_runner',
    'presign_wheelhouse',
    'resolve_runtime_plugin',
    'build_wheelhouse_handler',
    'run_wheelhouse_build',
    'normalize_venv_spec',
    'build_cache_key',
)
