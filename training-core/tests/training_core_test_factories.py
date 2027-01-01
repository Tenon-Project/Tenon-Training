"""Shared fixture builders for service tests."""
from __future__ import annotations

import hashlib
import tempfile
import uuid
from decimal import Decimal
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# 哨兵：区分「端口原本不存在」与「端口原本指向某个客户端」。无宿主分支构造
# 的 SimpleNamespace 只有 plugin_id/data/has_permission，没有 users 端口。
_MISSING_PORT = object()


class _WorkspaceAdapter:
    def tempdir(self, *, prefix: str = "workspace-", suffix: str = "", dir: str = ""):
        return tempfile.TemporaryDirectory(prefix=prefix, suffix=suffix, dir=dir or None)

    def tempfile(
        self,
        *,
        prefix: str = "workspace-",
        suffix: str = "",
        dir: str = "",
        delete: bool = False,
        **kwargs,
    ):
        return tempfile.NamedTemporaryFile(
            prefix=prefix,
            suffix=suffix,
            dir=dir or None,
            delete=delete,
            **kwargs,
        )


class _TempStorageAdapter:
    def tempdir(self, *, prefix: str = "sm-wheelhouse-"):
        return tempfile.TemporaryDirectory(prefix=prefix)


class _ObjectStorageAdapter:
    def __init__(self, plugin):
        self._plugin = plugin

    def _objects(self):
        return getattr(self._plugin, "objects", None)

    def _normalize_key(self, key: str) -> str:
        return str(key)

    def read(self, key: str, *, max_bytes: int | None = None) -> bytes:
        if hasattr(self._plugin, "host_storage_read"):
            return self._plugin.host_storage_read(key, max_bytes=max_bytes)
        objects = self._objects()
        if objects is not None:
            data = objects[self._normalize_key(key)]
            if max_bytes is not None and len(data) > max_bytes:
                raise ValueError("too large")
            return data
        raise AttributeError("host_storage_read not available")

    def write(self, key: str, data: bytes, *, content_type: str):
        if hasattr(self._plugin, "host_storage_write"):
            return self._plugin.host_storage_write(key, data, content_type=content_type)
        objects = self._objects()
        if objects is not None:
            objects[self._normalize_key(key)] = bytes(data)
            return SimpleNamespace(key=str(key), size_bytes=len(data), content_type=content_type)
        raise AttributeError("host_storage_write not available")

    def head(self, key: str):
        if hasattr(self._plugin, "host_storage_head"):
            return self._plugin.host_storage_head(key)
        objects = self._objects()
        if objects is None:
            raise AttributeError("host_storage_head not available")
        normalized = self._normalize_key(key)
        if normalized not in objects:
            return None
        data = objects[normalized]
        return SimpleNamespace(
            key=str(key),
            size_bytes=len(data),
            content_type="application/octet-stream",
            etag="",
            last_modified=0,
        )

    def presigned_put(self, key: str, *, expires_seconds: int, content_type: str, max_size_bytes: int):
        if hasattr(self._plugin, "host_storage_presigned_put"):
            return self._plugin.host_storage_presigned_put(
                key=key,
                expires_seconds=expires_seconds,
                content_type=content_type,
                max_size_bytes=max_size_bytes,
            )
        return SimpleNamespace(
            url=f"https://s3.test/{key}?exp={expires_seconds}",
            headers=(("Content-Type", content_type),),
            fields=(),
            expires_at=expires_seconds,
            object_key=str(key),
            max_size_bytes=max_size_bytes,
            content_type=content_type,
        )

    def presigned_put_many(self, specifications, *, expires_seconds: int):
        return tuple(self.presigned_put(**item, expires_seconds=expires_seconds) for item in specifications)

    def temporary_credentials(
        self,
        prefix: str,
        *,
        expires_seconds: int,
        content_type: str,
        max_size_bytes: int,
        actions=(),
    ):
        if hasattr(self._plugin, "host_storage_temporary_credentials"):
            return self._plugin.host_storage_temporary_credentials(
                prefix,
                expires_seconds=expires_seconds,
                content_type=content_type,
                max_size_bytes=max_size_bytes,
                actions=tuple(actions or ()),
            )
        full_prefix = str(prefix or "").strip().lstrip("/")
        if not full_prefix.startswith("plugin/training-core/"):
            full_prefix = f"plugin/training-core/{full_prefix}"
        if not full_prefix.endswith("/"):
            full_prefix = f"{full_prefix}/"
        return SimpleNamespace(
            endpoint="http://localhost:9000",
            bucket="file-distribution",
            prefix=full_prefix,
            access_key="test-access-key",
            secret_key="test-secret-key",
            session_token="test-session-token",
            expiration="2030-01-01T00:00:00+00:00",
            expires_at=expires_seconds,
            actions=tuple(actions or ()),
        )

    def presigned_get(self, key: str, *, expires_seconds: int, absolute: bool = False):
        if hasattr(self._plugin, "host_storage_presigned_get"):
            options = {"absolute": True} if absolute else {}
            return self._plugin.host_storage_presigned_get(key, expires_seconds=expires_seconds, **options)
        return f"https://s3.test/{key}?exp={expires_seconds}"

    def compose(self, destination_key: str, sources, *, content_type: str):
        if hasattr(self._plugin, "host_storage_compose"):
            return self._plugin.host_storage_compose(destination_key, sources, content_type=content_type)
        objects = self._objects()
        if objects is None:
            raise AttributeError("host_storage_compose not available")
        objects[self._normalize_key(destination_key)] = b"".join(
            objects[self._normalize_key(source['key'])] for source in sources
        )
        return SimpleNamespace(key=str(destination_key), content_type=content_type)

    def sha256(self, key: str):
        if hasattr(self._plugin, "host_storage_sha256"):
            return self._plugin.host_storage_sha256(key)
        data = self.read(key)
        return hashlib.sha256(bytes(data)).hexdigest()

    def delete(self, key: str) -> None:
        if hasattr(self._plugin, "host_storage_delete"):
            return self._plugin.host_storage_delete(key)
        objects = self._objects()
        if objects is not None:
            objects.pop(self._normalize_key(key), None)
            return None
        raise AttributeError("host_storage_delete not available")

    def list(self, prefix: str = ""):
        if hasattr(self._plugin, "host_storage_list"):
            return self._plugin.host_storage_list(prefix)
        objects = self._objects()
        if objects is None:
            raise AttributeError("host_storage_list not available")
        return [key for key in objects if str(key).startswith(prefix)]

    def upload_file(self, path: str, key: str, *, content_type: str):
        data = Path(path).read_bytes()
        return self.write(key, data, content_type=content_type)

    def download_to_tempfile(
        self,
        key: str,
        *,
        expires_seconds: int = 900,
        prefix: str = "object-",
        suffix: str = "",
        dir: str = "",
        timeout_seconds: int = 60,
    ) -> str:
        _ = expires_seconds, timeout_seconds
        data = self.read(key)
        tmp = tempfile.NamedTemporaryFile(
            prefix=prefix,
            suffix=suffix,
            dir=dir or None,
            delete=False,
            mode="w+b",
        )
        try:
            tmp.write(bytes(data))
            tmp.flush()
            return tmp.name
        finally:
            tmp.close()


@contextmanager
def sdk_call_context(
    *,
    caller_plugin_id: str,
    target_plugin_id: str = 'training-core',
    capability: str = 'plugin.api',
    callable_name: str = 'test',
    plugin_id: str = 'training-core',
    actor_user_id: int | None = None,
    project_ids: tuple[str, ...] | None = None,
    delegation_id: str = '',
    current_user_profile: object | None = None,
):
    """Bind an SDK runtime context with a trusted cross-plugin call payload.

    Args:
        current_user_profile: 可选的宿主用户资料覆盖。``_trusted_actor`` 会经
            ``ctx.users.get_current_profile()`` 复核最终用户身份，而真实加载的
            PluginContext 在测试里查不到夹具用户；传入该值即可让身份校验通过。
            该覆盖写的是宿主共享上下文，**不是线程安全的**：带该参数的上下文
            不得在工作线程或并发任务中同时使用。
    """
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from src.plugin_sdk.context import PluginContext
    from src.plugin_sdk.runtime import bind_context

    runtime_context = None
    try:
        from src.apps.plugin.core.manager import plugin_manager

        adapter = plugin_manager.registry.get_plugin(plugin_id)
        bound = adapter._bound_sdk_context() if adapter is not None else None
        if isinstance(bound, PluginContext):
            # 优先绑定宿主真实加载的 PluginContext：gateway 支撑的 API 面
            # （data/workers/events/has_permission 等）与生产一致，避免最小
            # 替身缺属性触发 SDK fail-closed 拒绝宿主路径。
            runtime_context = bound
    except Exception:
        runtime_context = None

    if runtime_context is None:
        runtime_values = {"plugin_id": plugin_id}
        try:
            import backend

            plugin = backend._get_plugin()
            data = plugin.ctx.data
        except (AttributeError, RuntimeError):
            data = None
        if data is not None:
            runtime_values["data"] = data
        # 无宿主实例时（纯单元测试）建模生产契约的最小替身：has_permission
        # 以插件 manifest 声明权限为准（含通配匹配），保持 fail-closed 语义。
        declared = _declared_permissions(plugin_id)

        def _has_permission(permission: str) -> bool:
            values = [str(item) for item in declared]
            if "*" in values or permission in values:
                return True
            return any(
                item.endswith(".*") and permission.startswith(item[:-1])
                for item in values
            )

        runtime_values["has_permission"] = _has_permission
        runtime_context = SimpleNamespace(**runtime_values)

    # 宿主真实 PluginContext 是进程级共享对象：覆盖 users 端口后必须还原，
    # 否则后续走 host_get_user_summaries 的宿主路径会读到只剩
    # get_current_profile 的替身（AttributeError → HTTP 500）。无宿主分支构造
    # 的 SimpleNamespace 本来没有 users 端口，用哨兵区分「原本不存在」与
    # 「原本是某个客户端」，避免把端口凭空建成 None。
    replaced_users = current_user_profile is not None
    original_users: object = _MISSING_PORT
    try:
        if replaced_users:
            try:
                original_users = runtime_context.users
            except AttributeError:
                original_users = _MISSING_PORT
            runtime_context.users = SimpleNamespace(
                get_current_profile=lambda *, identity_only=False: current_user_profile
            )
        invocation = create_invocation_context(
            caller_plugin_id=caller_plugin_id,
            target_plugin_id=target_plugin_id,
            capability=capability,
            callable_name=callable_name,
            actor_user_id=actor_user_id,
            project_ids=project_ids,
            delegation_id=delegation_id,
        )
        with bind_context(runtime_context):
            with InvocationContextManager(invocation):
                yield runtime_context
    finally:
        if replaced_users and original_users is not _MISSING_PORT:
            runtime_context.users = original_users


def _declared_permissions(plugin_id: str) -> frozenset[str]:
    """按插件 manifest 声明的权限集合，与宿主真实授权口径保持一致。"""
    if plugin_id == 'training-core':
        from training_core_manifest_utils import effective_manifest

        manifest = effective_manifest()
    else:
        manifest = None
    if manifest is None:
        return frozenset()
    return frozenset(
        str(item.get("permission")) for item in manifest.get("permissions", [])
        if item.get("permission")
    )


def bind_sdk_context(plugin):
    def current_profile(*, identity_only=False):
        """经真实宿主用户端口读取测试调用上下文中的最终用户。"""
        from src.apps.plugin.core.manager import plugin_manager

        adapter = plugin_manager.registry.get_plugin('training-core')
        return adapter._bound_sdk_context().users.get_current_profile(identity_only=identity_only)

    ctx = SimpleNamespace(
        object_storage=_ObjectStorageAdapter(plugin),
        workspace=_WorkspaceAdapter(),
        temp_storage=_TempStorageAdapter(),
        users=SimpleNamespace(get_current_profile=current_profile),
    )
    if hasattr(plugin, "enqueue_historical_metrics"):
        ctx.telemetry = SimpleNamespace(enqueue_metrics=plugin.enqueue_historical_metrics)
    plugin.ctx = ctx
    plugin.context = ctx
    return plugin


def bind_declared_data_context(plugin, *, final_user_id=1):
    """Bind the effective API-v2 grants through the real Host data gateway."""
    from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
    from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
    from src.apps.plugin.core.plugin_data import PluginDataGateway
    from src.plugin_sdk.data import DataClient
    from training_core_manifest_utils import effective_manifest

    manifest = effective_manifest()
    contract = normalize_api_v2_data_contract({
        "api_version": 2,
        "database_models": manifest["database_models"],
    })
    gateway = PluginDataGateway(
        plugin_id="training-core",
        identity=PluginInvocationIdentity(
            caller_plugin_id="training-core",
            final_user_id=final_user_id,
            project_ids=(),
            invocation_id=str(uuid.uuid4()),
            source="worker",
        ),
        grants=contract.plugin_models,
    )

    class _Gateway:
        def call_data(self, repository, operation, request):
            return gateway.call(repository, operation, request)

    context = getattr(plugin, "ctx", None)
    if context is None:
        context = SimpleNamespace()
        plugin.ctx = context
        plugin.context = context
    context.data = DataClient(_Gateway())
    return plugin


class DeclaredWorkerPlugin:
    """Minimal real-Host worker facade for declared-data integration tests."""

    def __init__(self) -> None:
        self.enqueued_tasks: list[tuple[str, str, dict[str, object], str]] = []
        self._secrets: dict[tuple[str, str], dict[str, object]] = {}
        self._local_services: set[str] = set()
        self.enqueued_history: list[tuple[str, tuple[object, ...], str]] = []

    def enqueue_historical_metrics(self, stream, samples, *, project_id):
        self.enqueued_history.append((stream, tuple(samples), str(project_id)))
        return len(samples)

    def host_enqueue_task(self, queue, task_type, payload, *, idempotency_key):
        self.enqueued_tasks.append((
            str(queue), str(task_type), dict(payload), str(idempotency_key),
        ))
        return {"task_id": f"task-{len(self.enqueued_tasks)}"}

    def host_resolve_runner(self, _kind: str):
        return None

    def host_claim_secret(self, namespace, key, value, claim_token, **_kwargs):
        identity = (str(namespace), str(key))
        current = self._secrets.get(identity)
        created = current is None
        if current is None:
            current = {
                "value": str(value), "claim_token": str(claim_token),
                "claim_id": str(uuid.uuid4()), "claim_generation": 1,
            }
            self._secrets[identity] = current
        return {
            "reference": {
                "secret_ref": f"plugin-secret://training-core/{namespace}/{key}",
                "masked_value": "***",
            },
            "claim_token": current["claim_token"],
            "claim_id": current["claim_id"],
            "claim_generation": current["claim_generation"],
            "created": created,
        }

    def host_delete_claimed_secret(self, namespace, key, *_identity):
        self._secrets.pop((str(namespace), str(key)), None)
        return True

    def host_delete_secret(self, namespace, key):
        self._secrets.pop((str(namespace), str(key)), None)
        return True

    def host_resolve_secret(self, namespace, key):
        return SimpleNamespace(value=self._secrets[(str(namespace), str(key))]["value"])

    def write_audit(self, *_args, **_kwargs):
        return None

    def call_plugin_api(self, target_plugin_id, api_name, *args, **kwargs):
        from src.apps.plugin.core.manager import plugin_manager

        return plugin_manager.registry.call_plugin_api(
            "training-core", target_plugin_id, api_name, *args, **kwargs,
        )

    def host_get_user_summary(self, user_id):
        return {"id": int(user_id), "username": f"user-{user_id}", "is_active": True}

    def host_get_user_summaries(self, user_ids, *, presentation_only=False):
        return {
            int(user_id): self.host_get_user_summary(int(user_id))
            for user_id in user_ids
            if int(user_id) > 0
        }

    def host_get_user_account_status(self, user_id):
        return {"user_id": int(user_id), "is_active": True, "email": ""}

    def host_stop_local_service(self, service_id):
        self._local_services.discard(str(service_id))
        return True

    def host_get_local_service_status(self, service_id):
        return SimpleNamespace(
            service_id=str(service_id), port=0, pid=0,
            running=str(service_id) in self._local_services,
        )


def bind_declared_worker_plugin(monkeypatch):
    """Bind a worker-shaped plugin to the real PluginDataGateway."""
    import backend

    plugin = bind_declared_data_context(bind_sdk_context(DeclaredWorkerPlugin()))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    return plugin


class TensorBoardLiveTestFacade:
    """Exercise the live V3 TensorBoard adapters with legacy-shaped test calls."""

    def __init__(self, plugin_provider=None):
        self._plugin_provider = plugin_provider

    def _get_plugin(self):
        if self._plugin_provider is not None:
            return self._plugin_provider()
        import backend

        return backend._get_plugin()

    def _plugin(self):
        plugin = self._get_plugin()
        if not hasattr(plugin, "ctx") or not hasattr(plugin.ctx, "data"):
            plugin = bind_declared_data_context(bind_sdk_context(plugin))
        return plugin

    def _service(self):
        from backend.services.tensorboard_http_live_v3 import service

        return service(self._plugin())

    def get_user_summary(self, user_id):
        return self._plugin().host_get_user_summary(user_id)

    def create_session(
        self, actor, *, project_id, run_id=None, job_id=None,
        logdir_object_prefix, expires_seconds=4 * 3600, idempotency_key=None,
    ):
        return self._service().create(
            actor, project_id=project_id, run_id=run_id, job_id=job_id,
            logdir_object_prefix=logdir_object_prefix,
            expires_seconds=expires_seconds,
            idempotency_key=idempotency_key or str(uuid.uuid4()),
        )

    def list_sessions(self, actor, *, project_id, run_id=None, job_id=None, status=None, limit=100):
        return self._service().list(
            actor, project_id=project_id, run_id=run_id, job_id=job_id,
            status=status, limit=limit,
        )["items"]

    def get_session(self, actor, session_id):
        return self._service().get(actor, session_id)

    def get_session_proxy_info(self, actor, session_id):
        return self._service().proxy_info(actor, session_id)

    def issue_proxy_ticket(self, actor, session_id):
        return self._service().issue_proxy_ticket(actor, session_id)

    def proxy_tensorboard_request(
        self, *, session_id, raw_token, method, proxy_path,
        query_string="", headers=(), body=b"",
    ):
        from backend.services.tensorboard_http_live_v3 import proxy_request

        return proxy_request(
            self._plugin(), session_id=session_id, raw_token=raw_token,
            method=method, proxy_path=proxy_path, query_string=query_string,
            headers=tuple(headers), body=body,
        )

    def prepare_tensorboard_session(self, payload):
        from backend.services.workers_live_v3 import tensorboard_session_prepare_handler_v3

        return tensorboard_session_prepare_handler_v3(self._plugin(), payload)

    def touch_session(self, actor, session_id):
        return self._service().touch(actor, session_id)

    def stop_session(self, actor, session_id):
        return self._service().stop(actor, session_id)

    def extend_session(self, actor, session_id, *, expires_seconds):
        return self._service().extend(actor, session_id, expires_seconds=expires_seconds)

    def sweep_expired_sessions(self, payload):
        from backend.services.workers_live_v3 import tensorboard_session_sweep_handler_v3

        return tensorboard_session_sweep_handler_v3(self._plugin(), payload)


def get_model(name: str):
    """由 Host 测试基础设施读取已注册的动态模型。"""
    from src.apps.plugin.core.database import PluginModelRegistry
    return PluginModelRegistry.get('training-core', name)


def make_user_pool(*, user_id: int, total=None, reserved='0', used='0'):
    UserResourcePool = get_model('UserResourcePool')
    UserResourcePool.objects.filter(user_id=user_id).delete()
    return UserResourcePool.objects.create(
        user_id=user_id,
        total_gpu_hours_per_month=(Decimal(total) if total is not None else None),
        used_this_cycle=Decimal(used),
        reserved_this_cycle=Decimal(reserved),
    )


def make_project(
    *,
    owner_user_id: int,
    pool_total='100',
    pool_used='0',
    pool_reserved='0',
    over_committed=False,
    archived=False,
    threshold=None,
):
    Project = get_model('Project')
    ProjectMember = get_model('ProjectMember')
    project = Project.objects.create(
        id=uuid.uuid4(),
        name=f'proj-{uuid.uuid4().hex[:8]}',
        slug=f'p-{uuid.uuid4().hex[:8]}',
        owner_user_id=owner_user_id,
        budget_source_user_id=owner_user_id,
        pool_total_gpu_hours=Decimal(pool_total),
        pool_used_gpu_hours=Decimal(pool_used),
        pool_reserved_gpu_hours=Decimal(pool_reserved),
        agent_auto_approve_threshold_gpu_hours=(Decimal(threshold) if threshold is not None else None),
        archived=archived,
        over_committed=over_committed,
        created_by_id=owner_user_id,
    )
    ProjectMember.objects.create(project_id=project.id, user_id=owner_user_id, role='owner')
    return project


def add_member(project_id, user_id: int, role: str = 'developer'):
    ProjectMember = get_model('ProjectMember')
    ProjectMember.objects.update_or_create(
        project_id=project_id, user_id=user_id, defaults={'role': role},
    )


def make_experiment(*, project_id, created_by_id: int = 1, name: str = ''):
    Experiment = get_model('Experiment')
    return Experiment.objects.create(
        id=uuid.uuid4(),
        project_id=project_id,
        name=name or f'exp-{uuid.uuid4().hex[:6]}',
        description='',
        created_by_id=created_by_id,
    )


def make_env_preset_version(*, project_id, created_by_id: int = 1, kind: str = 'docker', spec=None):
    EnvPreset = get_model('EnvPreset')
    EnvPresetVersion = get_model('EnvPresetVersion')
    preset = EnvPreset.objects.create(
        id=uuid.uuid4(),
        project_id=project_id,
        name=f'preset-{uuid.uuid4().hex[:6]}',
    )
    return EnvPresetVersion.objects.create(
        id=uuid.uuid4(),
        preset_id=preset.id,
        project_id=project_id,
        version=1,
        kind=kind,
        spec_json=spec or {'image_digest': 'sha256:abcd' + '0' * 60},
        created_by_id=created_by_id,
    )


def make_hpo_job_template(*, project_id: object, created_by_id: int = 2001, environment_id: str | None = None) -> dict[str, object]:
    """为HPO状态与提交契约测试创建同项目环境和Ready快照引用。"""
    environment_id = environment_id or str(make_env_preset_version(project_id=project_id, created_by_id=created_by_id).id)
    snapshot = get_model('CodeSnapshot').objects.create(
        id=uuid.uuid4(), project_id=project_id, created_by_id=created_by_id,
        source_kind='upload', status='ready', content_hash='a' * 64,
        object_key='tests/hpo-code.tgz', size_bytes=1,
    )
    return {'entrypoint': 'train.py', 'env_preset_version_id': environment_id, 'code_snapshot_id': str(snapshot.id)}


def make_dispatch_ready_project(
    owner_user_id: int, *, pool_total: str = '1000', pool_user_total: str | None = '1000',
) -> tuple[object, object, object]:
    """创建流水线触发-派发链路所需的最小就绪资源集。

    返回 (project, experiment, env_preset_version)：
    - 项目属主即预算来源用户，并带项目池额度与属主成员记录；
    - 属主用户池默认充足（pool_user_total=None 表示不限量，跳过用户级校验）；
    - 实验与环境版本同项目，供触发时 experiment_id 校验与步骤
      job_spec_json 的 env_preset_version_id 使用。
    """
    if pool_user_total is not None:
        make_user_pool(user_id=owner_user_id, total=pool_user_total)
    project = make_project(owner_user_id=owner_user_id, pool_total=pool_total)
    experiment = make_experiment(project_id=project.id, created_by_id=owner_user_id)
    env = make_env_preset_version(project_id=project.id, created_by_id=owner_user_id)
    return project, experiment, env


def make_dataset_version(*, project_id, created_by_id: int = 1, content_hash=None, version: str = 'v1'):
    Dataset = get_model('Dataset')
    DatasetVersion = get_model('DatasetVersion')
    ds = Dataset.objects.create(
        id=uuid.uuid4(),
        project_id=project_id,
        name=f'ds-{uuid.uuid4().hex[:6]}',
    )
    ch = content_hash or ('a' * 64)
    return DatasetVersion.objects.create(
        id=uuid.uuid4(),
        dataset_id=ds.id,
        project_id=project_id,
        version=version,
        content_hash=ch,
        manifest_object_key=f'plugin/training-core/dataset/{ds.id}/{version}',
        total_size_bytes=1024,
        source_uri=None,
        created_by_id=created_by_id,
    )


def make_job_spec(
    *,
    project_id,
    experiment_id,
    env_version_id,
    dataset_version_ids=(),
    gpu_count=1,
    runtime_seconds=3600,
    submitted_via='human',
    idempotency_key=None,
    agent_session_id=None,
    auto_retry_enabled=False,
    auto_retry_max_attempts=0,
    auto_retry_backoff_seconds=300,
    auto_retry_failure_types=("infrastructure",),
):
    from backend.services.submission import JobSpec
    return JobSpec(
        project_id=str(project_id),
        experiment_id=str(experiment_id),
        env_preset_version_id=str(env_version_id),
        dataset_version_ids=tuple(str(x) for x in dataset_version_ids),
        entrypoint='train.py',
        args=(),
        env_vars={},
        secret_refs=(),
        working_dir='/workspace',
        gpu_request={'count': gpu_count, 'kind': 'gpu'},
        node_constraint={},
        priority=0,
        timeout_seconds=0,
        max_runtime_seconds=runtime_seconds,
        repro_bundle_input={'git_commit_sha': 'a' * 40, 'image_digest': 'sha256:cafebabe' + '0' * 56, 'seed': 42},
        idempotency_key=idempotency_key or str(uuid.uuid4()),
        submitted_via=submitted_via,
        agent_session_id=agent_session_id,
        auto_retry_enabled=auto_retry_enabled,
        auto_retry_max_attempts=auto_retry_max_attempts,
        auto_retry_backoff_seconds=auto_retry_backoff_seconds,
        auto_retry_failure_types=tuple(auto_retry_failure_types),
    )


def make_completed_cache_source(project):
    """Persist a real completed source task for pipeline cache ownership tests."""
    owner = int(project.owner_user_id)
    experiment = make_experiment(project_id=project.id, created_by_id=owner)
    env = make_env_preset_version(project_id=project.id, created_by_id=owner)
    return get_model('TrainingJob').objects.create(
        id=uuid.uuid4(), project_id=project.id, experiment_id=experiment.id,
        submitted_by_user_id=owner, state='completed', runner_kind='venv',
        env_preset_version_id=env.id, gpu_request_json={'count': 0, 'kind': 'cpu'},
        estimated_gpu_hours=Decimal(0), reserved_gpu_hours=Decimal(0), actual_gpu_hours=Decimal(0),
        max_runtime_seconds=3600, entrypoint='train.py', idempotency_key=f'cache-source-{uuid.uuid4()}',
    )


def make_artifact(*, job, artifact_type='checkpoint', object_key=None, created_by_user_id=1, metadata=None):
    TrainingArtifact = get_model('TrainingArtifact')
    key = object_key or f'checkpoints/{job.id}/step-1.pt'
    return TrainingArtifact.objects.create(
        id=uuid.uuid4(),
        project_id=job.project_id,
        experiment_id=job.experiment_id,
        job_id=job.id,
        artifact_type=artifact_type,
        name=Path(key).name,
        object_key=key,
        size_bytes=128,
        sha256='a' * 64,
        content_type='application/octet-stream',
        source='runner',
        metadata_json=dict(metadata or {}),
        created_by_user_id=created_by_user_id,
        created_by_plugin='training-runner-docker',
        deleted=False,
    )


def make_checkpoint(*, artifact, step=1, is_latest=False, is_best=False, retention_policy='keep'):
    Checkpoint = get_model('Checkpoint')
    return Checkpoint.objects.create(
        id=uuid.uuid4(),
        artifact_id=artifact.id,
        project_id=artifact.project_id,
        experiment_id=artifact.experiment_id,
        job_id=artifact.job_id,
        step=step,
        metric_name='loss',
        metric_value=Decimal('0.1'),
        is_latest=is_latest,
        is_best=is_best,
        retention_policy=retention_policy,
    )


def actor(user_id: int, *, username: str = '', is_superuser: bool = False):
    from backend.dtos import ActorContext
    return ActorContext(user_id=user_id, username=username or f'user{user_id}', is_superuser=is_superuser)


def make_host_actor_user(user_id: int) -> None:
    """在测试库建立被可信调用上下文引用的真实宿主用户。

    ``User.passwordSalt`` 是必填且全局唯一的列，且没有模型默认值。夹具必须
    为每个用户写入独立盐值，否则同一进程内的第二个用户会因空串重复而
    触发 ``UNIQUE constraint failed: users.passwordSalt``。
    """
    from src.apps.user_manager.models import User

    User.objects.get_or_create(
        id=user_id,
        defaults={
            'userName': f'training-core-fixture-{user_id}',
            'realName': f'Training Core fixture {user_id}',
            'password': '',
            'passwordSalt': f'training-core-fixture-salt-{user_id}',
            'disable': False,
        },
    )
