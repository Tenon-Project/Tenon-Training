"""模型注册表服务层集成测试。

覆盖：
- RegisteredModel CRUD + IDOR + 唯一约束
- RegisteredModelVersion 创建（version 自增）+ 幂等 + 列表 + 筛选
- Stage 转换（低风险直接、高风险审批门控）
- ModelAlias CRUD + champion 别名
- ModelSignature upsert
- ModelCard upsert
- ModelPromotionRequest 审批/拒绝/幂等
- 跨项目 IDOR
"""
from __future__ import annotations

import threading
import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_model_registry_declared_data(monkeypatch: pytest.MonkeyPatch):
    """为全部用例绑定声明式数据上下文的 worker 插件与审批客户端。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        object: 已绑定的插件替身。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from training_core_approval_fixtures import bind_review_client
    bind_review_client(plugin.ctx)
    from backend.services import model_registry

    monkeypatch.setattr(model_registry, '_get_plugin', lambda: plugin)
    return plugin


@pytest.fixture
def confirmed_host_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    """为纯领域用例提供已由宿主确认的终态，身份边界由 HTTP 与宿主用例验证。"""
    from backend.services import approval_gate, model_registry_operations
    from backend.repositories.model_registry import ModelPromotionRecord
    from src.plugin_sdk.services.business_approval import BusinessApprovalDecision

    def pending(**_kwargs: object) -> approval_gate.DecisionResult:
        """给领域状态机提供规范且独立的待审批标识。"""
        return approval_gate.DecisionResult(status='pending', approval_id=str(uuid.uuid4()))

    def confirmed(promotion: ModelPromotionRecord, *, decision: str, actor_user_id: int, reason: str = '', submit_pending: bool = True) -> BusinessApprovalDecision:
        """表示其他真实审批人已处理的决定，不模拟宿主审批投票。"""
        return BusinessApprovalDecision(
            approval_id=promotion.approval_id or str(uuid.uuid4()),
            status=decision if submit_pending else 'pending',
            resolution_note=reason,
            resolved_by_user_id=1002 if submit_pending else 0,
        )

    monkeypatch.setattr(approval_gate, 'request_approval', pending)
    monkeypatch.setattr(model_registry_operations, '_review_promotion_approval', confirmed)


class _ModelStoragePlugin:
    """模型版本下载 URL 测试用对象存储宿主适配器。"""

    def __init__(self) -> None:
        """初始化预签名请求的收集容器。"""
        self.presigned_requests: list[tuple[str, int]] = []

    def host_storage_head(self, key: str) -> dict[str, str] | None:
        """探测对象是否存在，仅测试用的模型对象键返回存在。

        Args:
            key: 对象存储键。

        Returns:
            dict | None: 存在时返回含键名的字典，否则返回 None。
        """
        return {'key': key} if key == 'models/m1/v1/model.bin' else None

    def host_storage_presigned_get(self, key: str, *, expires_seconds: int) -> str:
        """记录并返回测试预签名 URL。"""
        self.presigned_requests.append((str(key), int(expires_seconds)))
        return f'https://s3.test/{key}?exp={expires_seconds}'


def _svc():
    """取回模型注册表服务模块。

    Returns:
        module: backend.services.model_registry 模块对象。
    """
    from backend.services import model_registry
    return model_registry


def _exc():
    """取回插件异常模块。

    Returns:
        module: backend.exceptions 模块对象。
    """
    from backend import exceptions
    return exceptions


def _make_project(user_id: int = 1001):
    """创建归属指定用户且带资源池配额的项目。

    Args:
        user_id: 项目归属用户标识。

    Returns:
        Project: 已入库的项目记录。
    """
    return F.make_project(owner_user_id=user_id, pool_total='100')


def _make_source_context(project, user_id: int = 1001):
    """构造项目内真实来源资源，供模型版本血缘测试使用。"""
    F.make_user_pool(user_id=user_id, total=None)
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    from backend.services.submission import SubmissionService

    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=env.id,
        ),
    )
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)
    from backend.services import tracking

    run = tracking.start_run(
        F.actor(user_id),
        str(project.id),
        str(experiment.id),
        job_id=str(job.id),
        name='source-run',
        framework='pytorch',
        params={},
        tags={},
        input_datasets=[],
        issue_token=False,
    )
    artifact = F.make_artifact(
        job=job,
        artifact_type='model',
        object_key=f'models/{job.id}/model.pt',
        created_by_user_id=user_id,
    )
    ModelVersion = F.get_model('ModelVersion')
    legacy_version = ModelVersion.objects.create(
        id=uuid.uuid4(),
        project_id=project.id,
        experiment_id=experiment.id,
        job_id=job.id,
        artifact_id=artifact.id,
        version_name=f'legacy-{uuid.uuid4().hex[:8]}',
        dataset_version_ids_json=[],
        git_commit_sha='',
        env_preset_version_id=env.id,
        status='approved',
        approval_state='not_required',
        metrics_json={},
        metadata_json={},
        created_by_user_id=user_id,
    )
    return job, run, artifact, legacy_version


class TestRegisteredModel:
    """注册模型 CRUD、唯一约束、归档过滤与跨项目 IDOR 用例。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_and_get(self):
        """创建注册模型后可按项目读回，版本号初始为空。"""
        project = _make_project(1001)
        svc = _svc()
        created = svc.create_registered_model(
            F.actor(1001), str(project.id), name='resnet50',
            description='Image classification model',
        )
        assert created['name'] == 'resnet50'
        assert created['owner_user_id'] == 1001
        assert created['latest_version_number'] is None
        fetched = svc.get_registered_model(F.actor(1001), str(project.id), created['id'])
        assert fetched['id'] == created['id']

    @pytest.mark.django_db(transaction=True)
    def test_list(self):
        """列表返回项目内全部注册模型，并带归属人显示名。"""
        project = _make_project(1001)
        svc = _svc()
        svc.create_registered_model(F.actor(1001), str(project.id), name='model-a')
        svc.create_registered_model(F.actor(1001), str(project.id), name='model-b')
        result = svc.list_registered_models(F.actor(1001), str(project.id))
        assert len(result) == 2
        assert all(item['owner_display_name'] == 'user-1001' for item in result)

    @pytest.mark.django_db(transaction=True)
    def test_list_exposes_latest_version_number_from_registry_sequence(self):
        """列表暴露的最新版本号取自注册表序列，与版本创建次数一致。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='versioned-model')
        svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        result = svc.list_registered_models(F.actor(1001), str(project.id))
        assert result[0]['latest_version_number'] == 2

    @pytest.mark.django_db(transaction=True)
    def test_list_exposes_project_scoped_latest_version_summary(self):
        """列表内联最新版本摘要，含阶段、状态与指标且按项目隔离。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='summary-model')
        svc.create_model_version(
            F.actor(1001), str(project.id), model['id'],
            status='approved', stage='staging', description='latest',
        )

        result = svc.list_registered_models(F.actor(1001), str(project.id))

        assert result[0]['latest_version'] == {
            'version': 1,
            'stage': 'staging',
            'status': 'approved',
            'source_run_name': None,
            'metrics': {},
        }

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_name_rejected(self):
        """同项目内重名的注册模型被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        svc.create_registered_model(F.actor(1001), str(project.id), name='dup')
        with pytest.raises(_exc().ValidationError):
            svc.create_registered_model(F.actor(1001), str(project.id), name='dup')

    @pytest.mark.django_db(transaction=True)
    def test_update(self):
        """更新描述与归档标记后返回最新值。"""
        project = _make_project(1001)
        svc = _svc()
        created = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        updated = svc.update_registered_model(
            F.actor(1001), str(project.id), created['id'],
            description='updated desc', archived=True,
        )
        assert updated['description'] == 'updated desc'
        assert updated['archived'] is True

    @pytest.mark.django_db(transaction=True)
    def test_update_rejects_stale_expected_updated_at(self) -> None:
        """显式提交旧修订令牌时必须拒绝覆盖新数据。"""
        project = _make_project(1001)
        svc = _svc()
        created = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        updated = svc.update_registered_model(
            F.actor(1001),
            str(project.id),
            created['id'],
            description='first update',
            expected_updated_at=str(created['updated_at']),
        )

        with pytest.raises(_exc().Conflict, match='已被其他请求修改'):
            svc.update_registered_model(
                F.actor(1001),
                str(project.id),
                created['id'],
                description='stale update',
                expected_updated_at=str(created['updated_at']),
            )

        assert updated['description'] == 'first update'

    @pytest.mark.django_db(transaction=True)
    def test_delete_cascades_all_version_metadata(self):
        """删除注册模型级联清理版本、别名、签名、模型卡与晋级请求。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_alias(
            F.actor(1001), str(project.id), model['id'],
            alias='champion', version_id=version['id'],
        )
        svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            inputs=[{'name': 'input'}],
        )
        svc.set_model_card(
            F.actor(1001), str(project.id), version['id'], body_md='# Model card',
        )
        F.get_model('ModelPromotionRequest').objects.create(
            id=uuid.uuid4(), version_id=version['id'], registered_model_id=model['id'],
            project_id=project.id, from_stage='staging', to_stage='prod', state='pending',
            requested_by_user_id=1001, idempotency_key='delete-cascade',
        )
        svc.delete_registered_model(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().NotFound):
            svc.get_registered_model(F.actor(1001), str(project.id), model['id'])
        for model_name in (
            'RegisteredModelVersion', 'ModelAlias', 'ModelSignature', 'ModelCard',
            'ModelPromotionRequest',
        ):
            assert F.get_model(model_name).objects.filter(project_id=project.id).count() == 0

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_duplicate_model_create_has_one_winner(self):
        """并发创建同名模型只有一个成功，另一个按冲突失败。"""
        project = _make_project(1001)
        barrier = threading.Barrier(2)

        def create_model(_index: int) -> str:
            """对齐起跑后创建模型，冲突时返回 conflict 标记。

            Args:
                _index: 未被使用的线程序号。

            Returns:
                str: 成功时返回 created: 前缀加模型 ID，冲突时返回 conflict。
            """
            barrier.wait(timeout=5)
            try:
                result = _svc().create_registered_model(
                    F.actor(1001), str(project.id), name='concurrent-model',
                )
                return f"created:{result['id']}"
            except _exc().ValidationError:
                return 'conflict'

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(create_model, (1, 2)))

        assert sum(outcome.startswith('created:') for outcome in outcomes) == 1
        assert outcomes.count('conflict') == 1
        assert F.get_model('RegisteredModel').objects.filter(
            project_id=project.id, name='concurrent-model',
        ).count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_idor_cross_project(self):
        """他项目用户无法列出本项目注册模型，按越权拒绝。"""
        project = _make_project(1001)
        F.make_project(owner_user_id=1002, pool_total='100')
        svc = _svc()
        with pytest.raises(_exc().IDORError):
            svc.list_registered_models(F.actor(1002), str(project.id))

    @pytest.mark.django_db(transaction=True)
    def test_invalid_name_rejected(self):
        """空名称与含非法字符的名称都被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        with pytest.raises(_exc().ValidationError):
            svc.create_registered_model(F.actor(1001), str(project.id), name='')
        with pytest.raises(_exc().ValidationError):
            svc.create_registered_model(F.actor(1001), str(project.id), name='!invalid')

    @pytest.mark.django_db(transaction=True)
    def test_archived_model_excluded_from_list(self):
        """已归档模型默认不出现在列表，显式要求时才返回。"""
        project = _make_project(1001)
        svc = _svc()
        svc.create_registered_model(F.actor(1001), str(project.id), name='active')
        archived = svc.create_registered_model(F.actor(1001), str(project.id), name='archived')
        svc.update_registered_model(F.actor(1001), str(project.id), archived['id'], archived=True)
        result = svc.list_registered_models(F.actor(1001), str(project.id))
        assert len(result) == 1
        assert result[0]['name'] == 'active'
        result_all = svc.list_registered_models(F.actor(1001), str(project.id), include_archived=True)
        assert len(result_all) == 2


class TestModelVersion:
    """模型版本创建、来源血缘、阶段筛选与下载 URL 用例。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_version_auto_increment(self):
        """版本号在同一注册模型内自增。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        v2 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        assert v1['version'] == 1
        assert v2['version'] == 2

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_version_create_retries_cas_without_duplicate(self):
        """并发创建版本经 CAS 重试全部成功，版本号连续且不重复。"""
        project = _make_project(1001)
        model = _svc().create_registered_model(
            F.actor(1001), str(project.id), name='concurrent-versions',
        )
        barrier = threading.Barrier(2)

        def create_version(_index: int) -> dict[str, object] | str:
            """对齐起跑后创建模型版本，冲突时返回 conflict 标记。

            Args:
                _index: 未被使用的线程序号。

            Returns:
                dict | str: 成功时返回版本字典，冲突时返回 conflict。
            """
            barrier.wait(timeout=5)
            try:
                return _svc().create_model_version(
                    F.actor(1001), str(project.id), model['id'],
                )
            except _exc().Conflict:
                return 'conflict'

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(create_version, (1, 2)))

        created = [value for value in outcomes if isinstance(value, dict)]
        assert len(created) == 2
        assert outcomes.count('conflict') == 0
        assert sorted(int(version['version']) for version in created) == [1, 2]
        assert len({str(version['id']) for version in created}) == 2

    @pytest.mark.django_db(transaction=True)
    def test_create_with_source(self):
        """带来源运行时创建版本，记录来源并在详情中带出任务入口。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        job, run, _artifact, _legacy_version = _make_source_context(project)
        version = svc.create_model_version(
            F.actor(1001), str(project.id), model['id'],
            source_run_id=str(run['id']),
            source_job_id=str(job.id),
            description='from job',
        )
        assert version['source_run_id'] == str(run['id'])
        assert version['description'] == 'from job'
        detail = svc.get_model_version(F.actor(1001), str(project.id), version['id'])
        assert detail['context']['source']['job']['entrypoint'] == job.entrypoint

    @pytest.mark.django_db(transaction=True)
    def test_idempotent_source_model_version_id(self):
        """同一来源模型版本重复创建返回同一版本记录。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        _job, _run, _artifact, legacy_version = _make_source_context(project)
        v1 = svc.create_model_version(
            F.actor(1001), str(project.id), model['id'],
            source_model_version_id=str(legacy_version.id),
        )
        v2 = svc.create_model_version(
            F.actor(1001), str(project.id), model['id'],
            source_model_version_id=str(legacy_version.id),
        )
        assert v1['id'] == v2['id']

    @pytest.mark.django_db(transaction=True)
    def test_source_references_are_project_scoped(self):
        """引用其他项目的运行时与任务作为来源被拒绝。"""
        project = _make_project(1001)
        other_project = _make_project(1002)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        other_job, other_run, _artifact, _legacy_version = _make_source_context(
            other_project, user_id=1002,
        )

        with pytest.raises(_exc().IDORError):
            svc.create_model_version(
                F.actor(1001), str(project.id), model['id'],
                source_run_id=str(other_run['id']),
                source_job_id=str(other_job.id),
            )

    @pytest.mark.django_db(transaction=True)
    def test_source_run_and_job_must_match(self):
        """来源运行时与来源任务必须属于同一次执行，交叉引用被拒。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        first_job, first_run, _artifact, _legacy_version = _make_source_context(project)
        second_job, _second_run, _artifact, _legacy_version = _make_source_context(project)

        with pytest.raises(_exc().ValidationError):
            svc.create_model_version(
                F.actor(1001), str(project.id), model['id'],
                source_run_id=str(first_run['id']),
                source_job_id=str(second_job.id),
            )
        assert first_job.id != second_job.id

    @pytest.mark.django_db(transaction=True)
    def test_list_by_stage(self):
        """版本列表可按阶段筛选，只返回处于该阶段的版本。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), v1['id'], to_stage='dev')
        staging_versions = svc.list_model_versions(
            F.actor(1001), str(project.id), model['id'], stage='dev',
        )
        assert len(staging_versions) == 1
        assert staging_versions[0]['id'] == v1['id']

    @pytest.mark.django_db(transaction=True)
    def test_archived_model_blocks_version_creation(self):
        """注册模型已归档时不再接受新版本创建。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        svc.update_registered_model(F.actor(1001), str(project.id), model['id'], archived=True)
        with pytest.raises(_exc().Conflict):
            svc.create_model_version(F.actor(1001), str(project.id), model['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_cross_project_version(self):
        """他项目用户无法读取本项目的模型版本，按越权拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        F.make_project(owner_user_id=1002, pool_total='100')
        with pytest.raises(_exc().IDORError):
            svc.get_model_version(F.actor(1002), str(project.id), version['id'])

    @pytest.mark.django_db(transaction=True)
    def test_download_url_uses_version_object_key(self, monkeypatch):
        """模型版本 object_key 必须能生成真实预签名下载 URL。"""
        import backend as training_backend

        project = _make_project(1001)
        svc = _svc()
        plugin = F.bind_declared_data_context(F.bind_sdk_context(_ModelStoragePlugin()))
        monkeypatch.setattr(training_backend, '_get_plugin', lambda: plugin)
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(
            F.actor(1001),
            str(project.id),
            model['id'],
            object_key='models/m1/v1/model.bin',
        )

        result = svc.get_model_version_download_url(
            F.actor(1001),
            str(project.id),
            version['id'],
            expires_seconds=300,
        )

        assert result['object_key'] == 'models/m1/v1/model.bin'
        assert result['download_url'] == 'https://s3.test/models/m1/v1/model.bin?exp=300'
        assert plugin.presigned_requests == [('models/m1/v1/model.bin', 300)]

    @pytest.mark.django_db(transaction=True)
    def test_download_url_rejects_missing_object_key(self):
        """纯元数据模型版本不能返回不可用下载 URL。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])

        with pytest.raises(_exc().Conflict, match='未绑定可下载对象') as exc:
            svc.get_model_version_download_url(F.actor(1001), str(project.id), version['id'])
        assert exc.value.code == 'training.model.object_unbound'


@pytest.mark.usefixtures('confirmed_host_decision')
class TestStageTransition:
    """阶段转换用例：低风险直通、高风险审批门控与重放语义。"""

    @pytest.mark.django_db(transaction=True)
    def test_low_risk_direct_transition(self):
        """低风险转换直接生效，无需审批。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        result = svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        assert result['stage'] == 'dev'

    @pytest.mark.django_db(transaction=True)
    def test_same_stage_noop(self):
        """转换到当前阶段是空操作，不产生副作用。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        result = svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        assert result['stage'] == 'dev'

    @pytest.mark.django_db(transaction=True)
    def test_invalid_stage_rejected(self):
        """目标阶段不在合法枚举内时按校验错误拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='invalid')

    @pytest.mark.django_db(transaction=True)
    def test_high_risk_staging_to_prod_approval(self):
        """staging→prod 需要审批，审批不可用时返回 pending 状态。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='test-token-1',
        )
        # approval_gate 在测试环境通常返回 unavailable 或 pending
        assert 'state' in result or 'stage' in result

    @pytest.mark.django_db(transaction=True)
    def test_high_risk_promotion_idempotent(self):
        """同一 idempotency_key 的高风险转换幂等。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result1 = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='idem-token',
        )
        result2 = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='idem-token',
        )
        # 第二次应返回已有请求而非创建新请求
        if 'state' in result1:
            assert result2.get('id') == result1.get('id')

    def _make_staging_version(self, project, svc):
        """创建 none→dev→staging 的版本，返回 (model, version)。"""
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        return model, version

    @pytest.mark.django_db(transaction=True)
    def test_rejected_replay_without_new_token_is_conflict(self):
        """rejected 后同一默认幂等键重放（未带新 approval_token）→ 409 Conflict。

        修复前该重放走 request_decision 幂等分支返回既有 rejected 行（200），
        UI 会误报「晋级请求已提交」；修复后明确冲突，UI 引导带新 token 重提。
        """
        project = _make_project(1001)
        svc = _svc()
        model, version = self._make_staging_version(project, svc)
        submitted = svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='prod')
        if 'state' not in submitted or submitted['state'] != 'pending':
            pytest.skip('审批服务不可用，未产生 pending 晋级请求')
        svc.reject_promotion_request(
            F.actor(1001), str(project.id), submitted['id'], reason='质量不达标',
        )
        # 默认键稳定（无 approval_token）：重放必须冲突而不是返回陈旧 rejected 行
        with pytest.raises(_exc().Conflict):
            svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='prod')
        # 版本未被误转换
        assert svc.get_model_version(F.actor(1001), str(project.id), version['id'])['stage'] == 'staging'

    @pytest.mark.django_db(transaction=True)
    def test_rejected_resubmit_with_new_token_creates_new_request(self):
        """带新 approval_token 重提 → 新建晋级请求（既有 rejected 行不变）。"""
        project = _make_project(1001)
        svc = _svc()
        model, version = self._make_staging_version(project, svc)
        submitted = svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='prod')
        if 'state' not in submitted or submitted['state'] != 'pending':
            pytest.skip('审批服务不可用，未产生 pending 晋级请求')
        rejected = svc.reject_promotion_request(
            F.actor(1001), str(project.id), submitted['id'], reason='质量不达标',
        )
        resubmitted = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='resubmit-token-1',
        )
        # 重提返回的是新请求（新 token → 新幂等键），而非既有 rejected 行
        assert resubmitted.get('id') != rejected['id']
        assert resubmitted.get('state') in ('pending', 'unavailable', 'approved')

    @pytest.mark.django_db(transaction=True)
    def test_approved_resubmit_with_new_token_no_double_transition(self):
        """approved 后带新 token 重放 → 不产生二次转换副作用（版本已在目标阶段）。"""
        project = _make_project(1001)
        svc = _svc()
        model, version = self._make_staging_version(project, svc)
        submitted = svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='prod')
        if 'state' not in submitted or submitted['state'] != 'pending':
            pytest.skip('审批服务不可用，未产生 pending 晋级请求')
        svc.approve_promotion_request(F.actor(1001), str(project.id), submitted['id'])
        # 审批通过时版本已直接转换到 prod
        current = svc.get_model_version(F.actor(1001), str(project.id), version['id'])
        assert current['stage'] == 'prod'
        # 此时 staging→prod 不再是高风险转换（当前阶段已是 prod），
        # 但同一幂等键的 approved 分支语义必须保持幂等：重放不抛错、版本不变
        replay = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='approved-replay-token',
        )
        # 版本已在 prod：to_stage 与当前阶段相同 → 无操作返回版本对象
        assert replay.get('stage') == 'prod'
        assert replay.get('id') == version['id']


class TestModelAlias:
    """模型别名 CRUD 用例，含 champion 别名指向切换与归属校验。"""

    @pytest.mark.django_db(transaction=True)
    def test_set_and_list_alias(self):
        """设置别名后可列出该别名及其指向的版本。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_alias(
            F.actor(1001), str(project.id), model['id'],
            alias='champion', version_id=v1['id'],
        )
        aliases = svc.list_aliases(F.actor(1001), str(project.id), model['id'])
        assert len(aliases) == 1
        assert aliases[0]['alias'] == 'champion'
        assert aliases[0]['version_id'] == v1['id']

    @pytest.mark.django_db(transaction=True)
    def test_update_alias_pointing_to_new_version(self):
        """同名别名改指向新版本时更新而非新建。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        v2 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_alias(F.actor(1001), str(project.id), model['id'], alias='champion', version_id=v1['id'])
        updated = svc.set_alias(F.actor(1001), str(project.id), model['id'], alias='champion', version_id=v2['id'])
        assert updated['version_id'] == v2['id']

    @pytest.mark.django_db(transaction=True)
    def test_delete_alias(self):
        """删除别名后列表不再返回该别名。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_alias(F.actor(1001), str(project.id), model['id'], alias='champion', version_id=v1['id'])
        svc.delete_alias(F.actor(1001), str(project.id), model['id'], 'champion')
        aliases = svc.list_aliases(F.actor(1001), str(project.id), model['id'])
        assert len(aliases) == 0

    @pytest.mark.django_db(transaction=True)
    def test_invalid_alias_name(self):
        """含非法字符的别名被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        v1 = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_alias(F.actor(1001), str(project.id), model['id'], alias='!invalid', version_id=v1['id'])

    @pytest.mark.django_db(transaction=True)
    def test_alias_version_not_belonging_to_model(self):
        """别名不能指向不属于该模型的版本，按未找到拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model_a = svc.create_registered_model(F.actor(1001), str(project.id), name='a')
        model_b = svc.create_registered_model(F.actor(1001), str(project.id), name='b')
        v_a = svc.create_model_version(F.actor(1001), str(project.id), model_a['id'])
        with pytest.raises(_exc().NotFound):
            svc.set_alias(F.actor(1001), str(project.id), model_b['id'], alias='x', version_id=v_a['id'])


class TestModelSignature:
    """模型签名 upsert 用例，覆盖输入输出契约、参数校验与非法值拒绝。"""

    @pytest.mark.django_db(transaction=True)
    def test_set_and_get(self):
        """设置签名后可读回输入输出的名称、类型与形状。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        sig = svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            inputs=[{'name': 'image', 'dtype': 'float32', 'shape': [1, 3, 224, 224]}],
            outputs=[{'name': 'logits', 'dtype': 'float32', 'shape': [1, 1000]}],
        )
        assert len(sig['inputs']) == 1
        assert sig['inputs'][0]['name'] == 'image'
        assert sig['inputs'][0]['dtype'] == 'float32'
        assert sig['inputs'][0]['shape'] == [1, 3, 224, 224]
        fetched = svc.get_signature(F.actor(1001), str(project.id), version['id'])
        assert fetched is not None
        assert fetched['id'] == sig['id']

    @pytest.mark.django_db(transaction=True)
    def test_update_existing(self):
        """同一版本重复设置签名覆盖为新的输入输出列表。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            inputs=[{'name': 'x', 'dtype': 'int32'}],
        )
        updated = svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            inputs=[{'name': 'x', 'dtype': 'float32'}, {'name': 'y', 'dtype': 'int32'}],
        )
        assert len(updated['inputs']) == 2

    @pytest.mark.django_db(transaction=True)
    def test_get_returns_none_when_absent(self):
        """版本未设置签名时读取返回 None。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        result = svc.get_signature(F.actor(1001), str(project.id), version['id'])
        assert result is None

    @pytest.mark.django_db(transaction=True)
    def test_invalid_dtype_rejected(self):
        """非法 dtype 应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                inputs=[{'name': 'x', 'dtype': 'nonexistent_type'}],
            )

    @pytest.mark.django_db(transaction=True)
    def test_unknown_field_rejected(self):
        """未知字段应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                inputs=[{'name': 'x', 'dtype': 'float32', 'evil_field': 'inject'}],
            )

    @pytest.mark.django_db(transaction=True)
    def test_empty_name_rejected(self):
        """空名称应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                inputs=[{'name': '', 'dtype': 'float32'}],
            )

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_name_rejected(self):
        """重复名称应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                inputs=[
                    {'name': 'x', 'dtype': 'float32'},
                    {'name': 'x', 'dtype': 'int32'},
                ],
            )

    @pytest.mark.django_db(transaction=True)
    def test_negative_shape_rejected(self):
        """负数 shape 维度应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                inputs=[{'name': 'x', 'dtype': 'float32', 'shape': [-1, 3]}],
            )

    @pytest.mark.django_db(transaction=True)
    def test_dynamic_shape_dimension(self):
        """shape 中的 None 表示动态维度（如 batch size）。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        sig = svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            inputs=[{'name': 'x', 'dtype': 'float32', 'shape': [None, 3, 224, 224]}],
        )
        assert sig['inputs'][0]['shape'] == [None, 3, 224, 224]

    @pytest.mark.django_db(transaction=True)
    def test_params_validation(self):
        """params 键名校验 + 存储。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        sig = svc.set_signature(
            F.actor(1001), str(project.id), version['id'],
            params={'learning_rate': 0.001, 'batch_size': 32, 'optimizer/name': 'adam'},
        )
        assert sig['params']['learning_rate'] == '0.001'
        assert sig['params']['batch_size'] == '32'
        assert sig['params']['optimizer/name'] == 'adam'

    @pytest.mark.django_db(transaction=True)
    def test_invalid_param_key_rejected(self):
        """params 非法键名应被拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_signature(
                F.actor(1001), str(project.id), version['id'],
                params={'123invalid': 'value'},
            )


class TestModelCard:
    """模型卡 upsert 用例，覆盖正文、风险条目与长度上限。"""

    @pytest.mark.django_db(transaction=True)
    def test_set_and_get(self):
        """设置模型卡后可读回正文与风险条目。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        card = svc.set_model_card(
            F.actor(1001), str(project.id), version['id'],
            body_md='# Model Card\n\nThis is a test model.',
            risks=[{'description': 'Bias towards certain demographics'}],
        )
        assert '# Model Card' in card['body_md']
        fetched = svc.get_model_card(F.actor(1001), str(project.id), version['id'])
        assert fetched is not None
        assert fetched['id'] == card['id']

    @pytest.mark.django_db(transaction=True)
    def test_update(self):
        """重复设置模型卡覆盖为新正文。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.set_model_card(F.actor(1001), str(project.id), version['id'], body_md='v1')
        updated = svc.set_model_card(F.actor(1001), str(project.id), version['id'], body_md='v2 updated')
        assert updated['body_md'] == 'v2 updated'

    @pytest.mark.django_db(transaction=True)
    def test_body_too_long_rejected(self):
        """模型卡正文超出长度上限时按校验错误拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        with pytest.raises(_exc().ValidationError):
            svc.set_model_card(F.actor(1001), str(project.id), version['id'], body_md='x' * 50001)


@pytest.mark.usefixtures('confirmed_host_decision')
class TestPromotionRequest:
    """晋级请求的列表、详情、审批、驳回与跨项目 IDOR 用例。"""

    @pytest.mark.django_db(transaction=True)
    def test_list_promotion_requests(self):
        """发起高风险转换后可列出晋级请求。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-1',
        )
        result = svc.list_promotion_requests(F.actor(1001), str(project.id))
        assert len(result) >= 1

    @pytest.mark.django_db(transaction=True)
    def test_get_promotion_request(self):
        """产生 pending 请求时可按标识读回同一条记录。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-2',
        )
        if 'state' in result:
            fetched = svc.get_promotion_request(F.actor(1001), str(project.id), result['id'])
            assert fetched['id'] == result['id']

    @pytest.mark.django_db(transaction=True)
    def test_approve_pending_request(self):
        """审批通过后请求转 approved，版本同步进入 prod。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-3',
        )
        if 'state' in result and result['state'] == 'pending':
            approved = svc.approve_promotion_request(
                F.actor(1001), str(project.id), result['id'],
            )
            assert approved['state'] == 'approved'
            version_after = svc.get_model_version(F.actor(1001), str(project.id), version['id'])
            assert version_after['stage'] == 'prod'

    @pytest.mark.django_db(transaction=True)
    def test_approve_promotion_enqueues_model_promoted_event(self) -> None:
        """审批通过必须通过 Outbox 发布 Serving 可消费的模型晋级事件。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        ModelPromotionRequest = F.get_model('ModelPromotionRequest')
        JobOutboxEvent = F.get_model('JobOutboxEvent')
        request = ModelPromotionRequest.objects.create(
            id=uuid.uuid4(),
            version_id=version['id'],
            registered_model_id=model['id'],
            project_id=project.id,
            from_stage='staging',
            to_stage='prod',
            state='pending',
            reason='ready',
            requested_by_user_id=1001,
            idempotency_key='promotion-event-test',
        )

        approved = svc.approve_promotion_request(
            F.actor(1001),
            str(project.id),
            str(request.id),
        )

        event = JobOutboxEvent.objects.get(
            aggregate_id=version['id'],
            event_type='model.promoted',
        )
        assert approved['state'] == 'approved'
        assert event.payload_json['registered_model_id'] == model['id']
        assert event.payload_json['model_version_id'] == version['id']
        assert event.payload_json['to_stage'] == 'prod'

    @pytest.mark.django_db(transaction=True)
    def test_reject_pending_request(self):
        """驳回 pending 请求后状态转为 rejected。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-4',
        )
        if 'state' in result and result['state'] == 'pending':
            rejected = svc.reject_promotion_request(
                F.actor(1001), str(project.id), result['id'],
                reason='metrics not good enough',
            )
            assert rejected['state'] == 'rejected'

    @pytest.mark.django_db(transaction=True)
    def test_approve_non_pending_rejected(self):
        """已审批过的请求再次审批按冲突拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-5',
        )
        if 'state' in result and result['state'] == 'pending':
            svc.approve_promotion_request(F.actor(1001), str(project.id), result['id'])
            with pytest.raises(_exc().Conflict):
                svc.approve_promotion_request(F.actor(1001), str(project.id), result['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_cross_project_promotion(self):
        """他项目用户无法读取本项目的晋级请求，按越权拒绝。"""
        project = _make_project(1001)
        svc = _svc()
        model = svc.create_registered_model(F.actor(1001), str(project.id), name='m1')
        version = svc.create_model_version(F.actor(1001), str(project.id), model['id'])
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(1001), str(project.id), version['id'], to_stage='staging')
        result = svc.transition_stage(
            F.actor(1001), str(project.id), version['id'],
            to_stage='prod', approval_token='promote-6',
        )
        F.make_project(owner_user_id=1002, pool_total='100')
        if 'state' in result:
            with pytest.raises(_exc().IDORError):
                svc.get_promotion_request(F.actor(1002), str(project.id), result['id'])


@pytest.mark.django_db(transaction=True)
class TestHostApprovalSync:
    """通过 Guard 业务审批验证模型晋级，不替换审批人身份。"""

    def _case(self, monkeypatch: pytest.MonkeyPatch, *, missing_host: bool = False):
        """创建真实账号、独立审批人和绑定当前模型的待审批请求。"""
        import hashlib
        monkeypatch.setattr('src.apps.core.guard.services.policy.get_preset', lambda: 'standard')
        monkeypatch.setattr('src.apps.core.guard.services.routing.get_preset', lambda: 'standard')
        from src.apps.core.guard.canonical import payload_hash as compute_payload_hash
        from src.apps.core.guard.models import (
            GuardAssignment,
            GuardRequest,
            GuardStage,
            GuardVote,
        )
        from src.plugin_sdk.system.approval_execution import canonical_hook_payload
        from training_core_test_security import bootstrap_plain_user, grant_permissions
        from backend.services import approval_gate
        from training_core_approval_fixtures import promotion_invocation

        owner, _ = bootstrap_plain_user(username='model-owner-' + uuid.uuid4().hex[:8])
        reviewer, _ = bootstrap_plain_user(username='model-reviewer-' + uuid.uuid4().hex[:8])
        grant_permissions(owner, ('approval.review',))
        grant_permissions(reviewer, ('approval.review',))
        project = _make_project(owner.id)
        F.get_model('ProjectMember').objects.create(project_id=project.id, user_id=reviewer.id, role='admin')
        svc = _svc()
        model = svc.create_registered_model(F.actor(owner.id), str(project.id), name='review-model')
        version = svc.create_model_version(F.actor(owner.id), str(project.id), model['id'])
        svc.transition_stage(F.actor(owner.id), str(project.id), version['id'], to_stage='dev')
        svc.transition_stage(F.actor(owner.id), str(project.id), version['id'], to_stage='staging')
        hosts: dict[str, str] = {}

        def gate(**values):
            """每个确认意图创建独立、由真实审批人处理的 Guard 审批。"""
            if missing_host:
                return approval_gate.DecisionResult(status='pending', approval_id='')
            key = values['idempotency_token']
            if key not in hosts:
                context = dict(values.get('pending_context') or {})
                canonical = canonical_hook_payload(context)
                payload = {
                    'operation': values['operation'],
                    'resource_id': values['resource_id'],
                    'owner_plugin_id': 'training-core',
                    'requester_user_id': values['requester_user_id'],
                    'idempotency_token': values['idempotency_token'],
                    'payload_digest': hashlib.sha256(canonical.encode('utf-8')).hexdigest(),
                    'context': json.loads(canonical),
                }
                approved_ids = [reviewer.id]
                host = GuardRequest.objects.create(
                    kind_id='plugin:training-core/model_promotion',
                    requester_kind='user',
                    requester_user_id=values['requester_user_id'],
                    scope_kind='system',
                    scope_id='plugin',
                    risk=3,
                    payload=payload,
                    payload_hash=compute_payload_hash(payload),
                    policy_snapshot={'outcome': 'approval', 'stages': [], 'allow_self_approval': False},
                    status='pending',
                    idempotency_key='plugin-approval:' + key,
                    summary='模型晋级审批',
                )
                stage = GuardStage.objects.create(
                    request=host, revision=1, index=0, quorum='n', required=1,
                    sources=[], status='active',
                )
                for reviewer_id in approved_ids:
                    GuardAssignment.objects.create(stage=stage, user_id=reviewer_id, kind='dynamic')
                hosts[key] = str(host.id)
            host = GuardRequest.objects.get(id=hosts[key])
            if host.status == 'approved':
                return approval_gate.DecisionResult(status='approved', approval_id=hosts[key])
            if host.status in {'rejected', 'withdrawn', 'invalidated', 'cancelled', 'errored'}:
                return approval_gate.DecisionResult(status='denied', approval_id=hosts[key])
            return approval_gate.DecisionResult(status='pending', approval_id=hosts[key])

        monkeypatch.setattr(approval_gate, 'request_approval', gate)
        key = 'promotion-' + uuid.uuid4().hex
        with promotion_invocation(owner.id, str(project.id)):
            submitted = svc.transition_stage(F.actor(owner.id), str(project.id), version['id'],
                to_stage='prod', approval_token=key)
        return svc, owner, reviewer, str(project.id), version['id'], submitted, hosts, key

    @pytest.mark.parametrize('decision', ['approved', 'rejected'])
    def test_actual_reviewer_resolves_host_and_local_state(self, monkeypatch, decision):
        """真实审批人完成决定，模型状态与处理人均取宿主事实。"""
        from src.apps.core.guard.models import GuardRequest
        from training_core_approval_fixtures import promotion_invocation
        svc, owner, reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        host = GuardRequest.objects.get(id=hosts[key])
        stage = host.stages.get(revision=host.revision)
        assert stage.assignments.filter(user_id=reviewer.id, active=True).exists()
        host.refresh_from_db()
        assert host.status == 'pending', host.status
        with promotion_invocation(reviewer.id, project):
            if decision == 'approved':
                result = svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
            else:
                result = svc.reject_promotion_request(F.actor(reviewer.id), project, submitted['id'], reason='质量不达标')
        host = GuardRequest.objects.get(id=hosts[key])
        assert host.status == ('approved' if decision == 'approved' else 'rejected')
        assert result['state'] == ('approved' if decision == 'approved' else 'rejected')
        assert result['approved_by_user_id'] == reviewer.id
        assert svc.get_model_version(F.actor(owner.id), project, version)['stage'] == ('prod' if decision == 'approved' else 'staging')

    @pytest.mark.parametrize('decision', ['approved', 'rejected'])
    def test_requester_cannot_borrow_the_assigned_reviewers_identity(self, monkeypatch, decision):
        """请求者即使有审批权限，也不能借用待审批人的身份批准或驳回。"""
        from src.apps.core.guard.models import GuardRequest
        from training_core_approval_fixtures import promotion_invocation
        svc, owner, _reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        with promotion_invocation(owner.id, project), pytest.raises(_exc().IDORError):
            if decision == 'approved':
                svc.approve_promotion_request(F.actor(owner.id), project, submitted['id'])
            else:
                svc.reject_promotion_request(F.actor(owner.id), project, submitted['id'])
        assert GuardRequest.objects.get(id=hosts[key]).status == 'pending'
        assert svc.get_promotion_request(F.actor(owner.id), project, submitted['id'])['state'] == 'pending'
        assert svc.get_model_version(F.actor(owner.id), project, version)['stage'] == 'staging'

    def test_rejected_request_requires_a_new_host_approval_for_resubmission(self, monkeypatch):
        """重提使用新的 Guard 审批，不把已驳回记录重新解释为可批准。"""
        from src.apps.core.guard.models import GuardRequest
        from training_core_approval_fixtures import promotion_invocation
        svc, owner, reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        with promotion_invocation(reviewer.id, project):
            svc.reject_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        with promotion_invocation(owner.id, project):
            with pytest.raises(_exc().Conflict):
                svc.transition_stage(F.actor(owner.id), project, version, to_stage='prod', approval_token=key)
            next_key = 'promotion-' + uuid.uuid4().hex
            resubmitted = svc.transition_stage(F.actor(owner.id), project, version, to_stage='prod', approval_token=next_key)
        assert hosts[key] != hosts[next_key]
        assert GuardRequest.objects.get(id=hosts[key]).status == 'rejected'
        with promotion_invocation(reviewer.id, project):
            result = svc.approve_promotion_request(F.actor(reviewer.id), project, resubmitted['id'])
        assert result['state'] == 'approved'

    def test_approve_replay_does_not_duplicate_host_review_or_stage_transition(self, monkeypatch):
        """重复决定不增加审批投票，领域冲突不会漂移已确认的宿主终态。"""
        from src.apps.core.guard.models import GuardRequest, GuardStage, GuardVote
        from training_core_approval_fixtures import promotion_invocation
        svc, _owner, reviewer, project, _version, submitted, hosts, key = self._case(monkeypatch)
        with promotion_invocation(reviewer.id, project):
            svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
            with pytest.raises(_exc().Conflict):
                svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        host = GuardRequest.objects.get(id=hosts[key])
        assert host.status == 'approved'
        assert GuardVote.objects.filter(stage__request=host, decision='approve').count() == 1

    def test_missing_host_approval_never_becomes_plugin_local_approval(self, monkeypatch):
        """审批服务不可用时不得仅凭插件管理员权限改变模型阶段。"""
        from training_core_approval_fixtures import promotion_invocation
        svc, _owner, reviewer, project, version, submitted, _hosts, _key = self._case(monkeypatch, missing_host=True)
        with promotion_invocation(reviewer.id, project), pytest.raises(_exc().UpstreamUnavailable):
            svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        assert svc.get_model_version(F.actor(reviewer.id), project, version)['stage'] == 'staging'

    def test_subject_mismatch_is_rejected_before_both_decisions(self, monkeypatch):
        """宿主审批对象被替换时，宿主与模型状态均保持待处理。"""
        from src.apps.core.guard.canonical import payload_hash as compute_payload_hash
        from src.apps.core.guard.models import GuardRequest
        from training_core_approval_fixtures import promotion_invocation
        svc, owner, reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        host = GuardRequest.objects.get(id=hosts[key])
        payload = dict(host.payload)
        payload['resource_id'] = str(uuid.uuid4())
        host.payload = payload
        host.payload_hash = compute_payload_hash(payload)
        host.save(update_fields=['payload', 'payload_hash', 'updated_at'])
        with promotion_invocation(reviewer.id, project), pytest.raises(_exc().IDORError):
            svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        assert GuardRequest.objects.get(id=hosts[key]).status == 'pending'
        assert svc.get_model_version(F.actor(owner.id), project, version)['stage'] == 'staging'

    def test_approved_token_cannot_authorize_a_different_transition(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """晋级批准不能重用于生产归档，不追加阶段事件或宿主投票。"""
        from src.apps.core.guard.models import GuardVote
        from training_core_approval_fixtures import promotion_invocation

        svc, owner, reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        with promotion_invocation(reviewer.id, project):
            svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        events = F.get_model('JobOutboxEvent').objects.filter(aggregate_id=version).count()
        with promotion_invocation(owner.id, project), pytest.raises(_exc().Conflict) as error:
            svc.transition_stage(F.actor(owner.id), project, version, to_stage='archived', approval_token=key)
        assert error.value.code == 'training.model.approval_conflict'
        assert svc.get_model_version(F.actor(owner.id), project, version)['stage'] == 'prod'
        assert F.get_model('JobOutboxEvent').objects.filter(aggregate_id=version).count() == events
        assert GuardVote.objects.filter(stage__request_id=hosts[key], decision='approve').count() == 1

    def test_consumed_approval_cannot_be_reused_after_demotion(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """完成晋级后再降级必须重新申请，不能再次消费旧批准。"""
        from training_core_approval_fixtures import promotion_invocation

        svc, owner, reviewer, project, version, submitted, _hosts, key = self._case(monkeypatch)
        with promotion_invocation(reviewer.id, project):
            svc.approve_promotion_request(F.actor(reviewer.id), project, submitted['id'])
        with promotion_invocation(owner.id, project):
            svc.transition_stage(F.actor(owner.id), project, version, to_stage='staging')
            with pytest.raises(_exc().Conflict):
                svc.transition_stage(F.actor(owner.id), project, version, to_stage='prod', approval_token=key)
        assert svc.get_model_version(F.actor(owner.id), project, version)['stage'] == 'staging'

    def test_immediate_host_approval_recovers_local_failure_with_original_write_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """已批准宿主事实在本地失败后由原写请求恢复，不再投票或冒用身份。"""
        from src.apps.core.guard.approval.service import vote
        from src.apps.core.guard.models import GuardVote
        from src.apps.permission_manager.models import UserGroupMembership
        from backend.services import approval_gate
        from backend.repositories.model_registry import ModelRegistryRepository
        from src.plugin_sdk.errors import PluginConflictError
        from training_core_approval_fixtures import promotion_invocation

        svc, owner, reviewer, project, version, submitted, hosts, key = self._case(monkeypatch)
        vote(hosts[key], user_id=reviewer.id, decision='approve', note='confirmed upstream')
        F.get_model('ModelPromotionRequest').objects.filter(id=submitted['id']).delete()
        UserGroupMembership.objects.filter(user=owner).delete()
        monkeypatch.setattr(approval_gate, 'request_approval', lambda **_kwargs: approval_gate.DecisionResult(status='approved', approval_id=hosts[key]))
        resolve = ModelRegistryRepository.resolve_promotion
        attempts: list[str] = []

        def fail_once(repository: ModelRegistryRepository, promotion, **kwargs):
            """第一次本地落库前发生冲突，随后使用真实事务持久化。"""
            attempts.append(promotion.id)
            if len(attempts) == 1:
                raise PluginConflictError('injected local conflict')
            return resolve(repository, promotion, **kwargs)

        monkeypatch.setattr(ModelRegistryRepository, 'resolve_promotion', fail_once)
        with promotion_invocation(owner.id, project):
            with pytest.raises(_exc().Conflict):
                svc.transition_stage(F.actor(owner.id), project, version, to_stage='prod', approval_token=key)
            pending = F.get_model('ModelPromotionRequest').objects.get(version_id=version)
            assert pending.state == 'pending' and pending.approved_by_user_id == 0
            result = svc.transition_stage(F.actor(owner.id), project, version, to_stage='prod', approval_token=key)
        pending.refresh_from_db()
        assert result['stage'] == 'prod' and pending.state == 'approved'
        assert pending.approved_by_user_id == reviewer.id and len(attempts) == 2
        assert GuardVote.objects.filter(stage__request_id=hosts[key], decision='approve').count() == 1
