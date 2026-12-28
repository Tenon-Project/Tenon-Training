"""任务名自动生成的契约。

用户留空名称时先落占位名，再由 worker 用 LLM 依据代码提交与数据上下文改写；
用户手填的名称一律不被覆盖。LLM 不可用必须静默降级，不得影响任务本身。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.services.job_naming import (
    JOB_NAME_SOURCE_AUTO,
    JOB_NAME_SOURCE_USER,
    build_name_prompt,
    generate_job_name_handler,
)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件，为命名服务提供数据网关上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文的插件对象。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def test_prompt_uses_semantic_context_not_internal_ids():
    """提示词应包含提交说明/分支/数据集版本，且不泄漏内部 ID。

    ``datasets`` 内容是 :func:`collect_name_context` 产出的纯版本号串——只
    有版本号参与提示词，数据集名与内部 ID 都不外发。
    """
    prompt = build_name_prompt({
        'entrypoint': 'yolo detect train data=/datasets/v1/data.yaml',
        'args': 'epochs=100 imgsz=640',
        'commit_subject': 'fix: 修正标签映射越界',
        'branch': 'feature/label-fix',
        'datasets': 'v3',
        'job_id': '0123456789abcdef0123456789abcdef',
        'project_id': 'ffffffffffffffffffffffffffffffff',
    })
    assert 'fix: 修正标签映射越界' in prompt
    assert 'feature/label-fix' in prompt
    assert 'v3' in prompt
    assert '0123456789abcdef' not in prompt
    assert 'ffffffffffffffff' not in prompt


def test_prompt_is_empty_when_no_semantic_context():
    """没有任何语义上下文时提示词为空，调用方据此跳过生成。"""
    assert build_name_prompt({}) == ''
    assert build_name_prompt({'job_id': 'x', 'project_id': 'y'}) == ''


def test_direct_llm_call_generates_name_and_marks_source(monkeypatch):
    """LLM 可用时写回生成名；来源保持 auto 以便后续继续优化。"""
    from backend.services.job_naming import _NAME_INSTRUCTIONS  # noqa: F401

    plugin = F.bind_declared_worker_plugin(monkeypatch)
    loaded = SimpleNamespace(
        ok=True,
        text='YOLOv8 标签映射修复验证',
        error='',
    )
    llm_kwargs = {}

    def fake_text(**kwargs):
        """记录调用参数并返回预置的模型响应。

        Args:
            **kwargs: 传给 LLM 的调用参数。

        Returns:
            SimpleNamespace: 预置的 ok/text/error 响应对象。
        """
        llm_kwargs.update(kwargs)
        return loaded

    plugin.ctx.llm = SimpleNamespace(text=fake_text)

    job_id = 'a' * 32
    monkeypatch.setattr(
        'backend.services.job_naming_context.collect_name_context',
        lambda _job_id: {'commit_subject': 'fix: 标签映射'},
    )
    monkeypatch.setattr(
        'backend.services.job_naming_context.apply_generated_name',
        lambda _job_id, name: name == 'YOLOv8 标签映射修复验证',
    )
    result = generate_job_name_handler({'job_id': job_id})
    assert result['updated'] is True
    assert result['length'] == len('YOLOv8 标签映射修复验证')
    assert llm_kwargs['timeout_seconds'] == 60


@pytest.mark.parametrize('failure', [
    SimpleNamespace(ok=False, text='', error='未配置模型供应商'),
    SimpleNamespace(ok=True, text='   ', error=''),
])
def test_llm_unavailable_keeps_placeholder_without_error(monkeypatch, failure):
    """LLM 不可用或返回空内容时静默保留占位名，不报错、不重试。"""
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    plugin.ctx.llm = SimpleNamespace(text=lambda **_kwargs: failure)
    monkeypatch.setattr(
        'backend.services.job_naming_context.collect_name_context',
        lambda _job_id: {'commit_subject': 'fix: 标签映射'},
    )
    called: list[str] = []
    monkeypatch.setattr(
        'backend.services.job_naming_context.apply_generated_name',
        lambda _job_id, name: called.append(name) or True,
    )
    result = generate_job_name_handler({'job_id': 'b' * 32})
    assert result['updated'] is False
    assert result == {'updated': False, 'reason': 'generation_unavailable'}
    assert called == []


def test_missing_job_id_is_rejected_without_side_effect(monkeypatch):
    """缺少 job_id 直接返回，不触发生成。"""
    F.bind_declared_worker_plugin(monkeypatch)
    result = generate_job_name_handler({})
    assert result == {'updated': False, 'reason': 'missing_job_id'}


def test_source_constants_are_distinct():
    """来源标记必须能区分用户手填与自动生成。"""
    assert JOB_NAME_SOURCE_USER != JOB_NAME_SOURCE_AUTO
    assert {JOB_NAME_SOURCE_USER, JOB_NAME_SOURCE_AUTO} == {'user', 'auto'}


@pytest.mark.django_db(transaction=True)
def test_collect_context_reads_real_job_fields_without_stubs(monkeypatch):
    """真实仓储读到完整任务字段：入口、参数、代码快照、数据集版本。

    此前的用例把 ``collect_name_context`` 整体打桩，掩盖了「读的是窄投影
    TimelineJob、缺 5 个必需字段」的缺陷。这里不打桩，直接走真实 DB。
    """
    from backend.services.job_naming_context import collect_name_context

    F.bind_declared_worker_plugin(monkeypatch)
    user_id = 871
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    dataset = F.make_dataset_version(project_id=project.id, created_by_id=user_id)
    from backend.services.submission import SubmissionService
    from dataclasses import replace
    spec = replace(
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=env.id,
            dataset_version_ids=(dataset.id,),
        ),
        entrypoint='scripts/train_yolo.py',
        args=('epochs=3', 'imgsz=640'),
    )
    result = SubmissionService.submit(F.actor(user_id), spec)

    context = collect_name_context(result.job_id)
    assert context is not None
    assert context['entrypoint'] == 'scripts/train_yolo.py'
    assert 'epochs=3' in str(context['args'])
    assert context['datasets'], '数据集版本应出现在上下文里'


@pytest.mark.django_db(transaction=True)
def test_collect_context_limits_dataset_lookup_to_label_limit(monkeypatch):
    """数据集标签只取前 _DATASET_LABEL_LIMIT 项。

    提交期允许最多 500 个数据集版本；若逐项查询全量，命名 worker 会付数百次
    数据库往返换取一段最多 5 个版本号的提示词。
    """
    from backend.services.job_naming_context import _DATASET_LABEL_LIMIT, collect_name_context
    from backend.services.submission import SubmissionService

    F.bind_declared_worker_plugin(monkeypatch)
    user_id = 872
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    versions = [
        F.make_dataset_version(
            project_id=project.id,
            created_by_id=user_id,
            version=f'v{index}',
            content_hash=f'{index + 1:064x}',
        )
        for index in range(_DATASET_LABEL_LIMIT + 1)
    ]

    from dataclasses import replace

    result = SubmissionService.submit(
        F.actor(user_id),
        replace(
            F.make_job_spec(
                project_id=project.id,
                experiment_id=experiment.id,
                env_version_id=env.id,
                dataset_version_ids=tuple(item.id for item in versions),
            ),
            entrypoint='scripts/train_yolo.py',
        ),
    )

    context = collect_name_context(result.job_id)
    assert context is not None
    labels = str(context['datasets']).split('、')
    assert len(labels) == _DATASET_LABEL_LIMIT
    assert 'v0' in labels


@pytest.mark.django_db(transaction=True)
def test_collect_context_skips_user_named_job(monkeypatch):
    """用户手填名称后不再收集上下文，避免无谓调用模型。"""
    from backend.services.job_naming_context import collect_name_context

    F.bind_declared_worker_plugin(monkeypatch)
    user_id = 872
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    from backend.services.submission import SubmissionService
    from dataclasses import replace
    spec = replace(
        F.make_job_spec(
            project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
        ),
        name='用户手填名',
    )
    result = SubmissionService.submit(F.actor(user_id), spec)
    assert collect_name_context(result.job_id) is None


@pytest.mark.django_db(transaction=True)
def test_apply_generated_name_only_when_still_auto(monkeypatch):
    """生成期间用户改名则本次写入不生效（并发保护在数据层）。"""
    from backend.services.job_naming_context import apply_generated_name

    F.bind_declared_worker_plugin(monkeypatch)
    user_id = 873
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    from backend.services.submission import SubmissionService
    spec = F.make_job_spec(
        project_id=project.id, experiment_id=experiment.id, env_version_id=env.id,
    )
    result = SubmissionService.submit(F.actor(user_id), spec)

    assert apply_generated_name(result.job_id, 'AI 生成的名字') is True
    job = F.get_model('TrainingJob').objects.get(id=result.job_id)
    assert job.name == 'AI 生成的名字'
    from backend.services import job_naming
    from unittest.mock import Mock

    plugin = Mock()
    monkeypatch.setattr(job_naming, '_plugin', lambda: plugin)
    payload = {'job_id': str(result.job_id), 'name': '延迟名称', 'attempt': 0}
    for state in ('allocating', 'dispatching'):
        F.get_model('TrainingJob').objects.filter(id=job.id).update(state=state)
        assert job_naming.apply_job_name_handler(payload)['reason'] == 'deferred'
        payload = plugin.host_enqueue_task.call_args.args[2]
        version = job.version
        job.refresh_from_db()
        assert job.version == version and job.name == 'AI 生成的名字'
    F.get_model('TrainingJob').objects.filter(id=job.id).update(state='running')
    assert job_naming.apply_job_name_handler(payload)['updated'] is True
    job.refresh_from_db()
    assert job.name == '延迟名称'
    assert not plugin.ctx.llm.text.called

    # 模拟用户在生成期间改名：来源变成 user 后不得再被覆盖。
    F.get_model('TrainingJob').objects.filter(id=result.job_id).update(
        name='用户改名', name_source='user',
    )
    assert apply_generated_name(result.job_id, '第二次生成') is False
    job.refresh_from_db()
    assert job.name == '用户改名'
