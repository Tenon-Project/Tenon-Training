"""服务层集成测试：搜索执行器、对比、保存视图、报告。

覆盖：
- 搜索 DSL 真实数据库查询（status/param/metric/tag）
- 排序与分页
- IDOR（跨项目搜索被拒绝）
- 运行对比（指标/参数/标签聚合）
- 保存视图 CRUD + IDOR
- 对比集 CRUD + IDOR
- 实验报告生成 + 删除 + IDOR
"""
from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from uuid import uuid4

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    """为每个用例绑定声明式数据上下文的 worker 插件。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        object: 已绑定的插件替身。
    """
    return F.bind_declared_worker_plugin(monkeypatch)


def _tracking_service():
    """取回追踪服务模块。

    Returns:
        module: backend.services.tracking 模块对象。
    """
    from backend.services import tracking
    return tracking


def _search_executor():
    """取回运行搜索执行器模块。

    Returns:
        module: backend.services.run_search_executor 模块对象。
    """
    from backend.services import run_search_executor
    return run_search_executor


def _run_compare():
    """构造绑定声明式数据网关的运行对比服务门面。

    Returns:
        SimpleNamespace: 暴露对比、平行坐标与散点图三类入口。
    """
    from backend.services import run_compare
    data = _declared_data()
    return SimpleNamespace(
        compare_runs=partial(run_compare.compare_runs, data),
        build_parallel_coordinates=partial(run_compare.build_parallel_coordinates, data),
        build_scatter_plot=partial(run_compare.build_scatter_plot, data),
    )


def _run_views():
    """构造绑定声明式数据网关的保存视图与对比集服务门面。

    Returns:
        SimpleNamespace: 暴露保存视图与对比集的增删改查入口。
    """
    from backend.services import run_views
    data = _declared_data()

    def create_saved_view(*args, **kwargs):
        """补全幂等键后创建保存视图。

        Args:
            *args: 透传给服务层的位置参数。
            **kwargs: 透传给服务层的关键字参数，未指定幂等键时自动生成。

        Returns:
            dict: 已创建的保存视图记录。
        """
        kwargs.setdefault('idempotency_key', str(uuid4()))
        return run_views.create_saved_view(data, *args, **kwargs)

    def create_comparison_set(*args, **kwargs):
        """补全幂等键后创建对比集。

        Args:
            *args: 透传给服务层的位置参数。
            **kwargs: 透传给服务层的关键字参数，未指定幂等键时自动生成。

        Returns:
            dict: 已创建的对比集记录。
        """
        kwargs.setdefault('idempotency_key', str(uuid4()))
        return run_views.create_comparison_set(data, *args, **kwargs)

    return SimpleNamespace(
        create_saved_view=create_saved_view,
        list_saved_views=partial(run_views.list_saved_views, data),
        get_saved_view=partial(run_views.get_saved_view, data),
        update_saved_view=partial(run_views.update_saved_view, data),
        delete_saved_view=partial(run_views.delete_saved_view, data),
        create_comparison_set=create_comparison_set,
        list_comparison_sets=partial(run_views.list_comparison_sets, data),
        get_comparison_set=partial(run_views.get_comparison_set, data),
        update_comparison_set=partial(run_views.update_comparison_set, data),
        delete_comparison_set=partial(run_views.delete_comparison_set, data),
    )


def _experiment_reports():
    """构造绑定声明式数据网关的实验报告服务门面。

    Returns:
        SimpleNamespace: 暴露实验报告生成、列表、详情与删除入口。
    """
    from backend.services import experiment_reports
    data = _declared_data()

    def generate_experiment_report(*args, **kwargs):
        """补全幂等键后生成实验报告。

        Args:
            *args: 透传给服务层的位置参数。
            **kwargs: 透传给服务层的关键字参数，未指定幂等键时自动生成。

        Returns:
            dict: 已生成的实验报告记录。
        """
        kwargs.setdefault('idempotency_key', str(uuid4()))
        return experiment_reports.generate_experiment_report(data, *args, **kwargs)

    return SimpleNamespace(
        generate_experiment_report=generate_experiment_report,
        list_experiment_reports=partial(experiment_reports.list_experiment_reports, data),
        get_experiment_report=partial(experiment_reports.get_experiment_report, data),
        delete_experiment_report=partial(experiment_reports.delete_experiment_report, data),
    )


def _declared_data():
    """取回当前插件的声明式数据网关上下文。

    Returns:
        object: 插件上下文中的数据网关。
    """
    from backend import _get_plugin

    return _get_plugin().ctx.data


def _exc():
    """取回插件异常模块。

    Returns:
        module: backend.exceptions 模块对象。
    """
    from backend import exceptions
    return exceptions


def _submitted_job(user_id: int = 901):
    """准备用户资源池、项目、实验与环境并提交一个训练任务。

    Args:
        user_id: 操作者用户标识。

    Returns:
        tuple: 依次为项目、实验与已提交的任务记录。
    """
    from backend.services.submission import SubmissionService
    F.make_user_pool(user_id=user_id, total=None)
    project = F.make_project(owner_user_id=user_id, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=user_id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
    result = SubmissionService.submit(
        F.actor(user_id),
        F.make_job_spec(project_id=project.id, experiment_id=exp.id, env_version_id=env.id),
    )
    TrainingJob = F.get_model('TrainingJob')
    return project, exp, TrainingJob.objects.get(id=result.job_id)


def _start_run(user_id, project, exp, job, *, name='run-x', framework='pytorch',
               params=None, tags=None, metrics=None):
    """在指定任务上启动一次追踪运行，并按需写入指标批次。

    Args:
        user_id: 操作者用户标识。
        project: 项目记录。
        exp: 实验记录。
        job: 关联的训练任务记录。
        name: 运行名称。
        framework: 训练框架名。
        params: 超参数映射，缺省用默认学习率与批大小。
        tags: 标签映射，缺省标记为 dev。
        metrics: 待写入的指标列表；为空时不写入。

    Returns:
        dict: 已启动的运行记录。
    """
    tracking = _tracking_service()
    actor = F.actor(user_id)
    started = tracking.start_run(
        actor, str(project.id), str(exp.id),
        job_id=str(job.id), name=name, framework=framework,
        params=params or {'lr': 0.01, 'batch_size': 32},
        tags=tags or {'stage': 'dev'},
    )
    if metrics:
        tracking.flush_run(actor, str(started['id']), batch_id='b1', metrics=metrics)
    return started


def _make_run_with_metrics(user_id=901, *, name='run-a', framework='pytorch',
                            lr=0.01, loss_values=(0.9, 0.5, 0.3), tag_stage='dev',
                            project=None, exp=None):
    """创建一条带 loss/acc 指标、指定参数与标签的追踪运行。

    Args:
        user_id: 操作者用户标识。
        name: 运行名称。
        framework: 训练框架名。
        lr: 学习率参数值。
        loss_values: loss 指标的逐步取值。
        tag_stage: stage 标签取值。
        project: 复用已有项目；为空时新建。
        exp: 复用已有实验；为空时新建。

    Returns:
        tuple: 依次为项目、实验与已启动的运行记录。
    """
    if project is None or exp is None:
        project, exp, job = _submitted_job(user_id)
    else:
        TrainingJob = F.get_model('TrainingJob')
        job = TrainingJob.objects.filter(project_id=project.id, experiment_id=exp.id).first()
    metrics = [
        {'name': 'loss', 'value': str(v), 'step': i + 1, 'rank': 0}
        for i, v in enumerate(loss_values)
    ] + [
        {'name': 'acc', 'value': str(0.5 + i * 0.1), 'step': i + 1, 'rank': 0}
        for i in range(len(loss_values))
    ]
    started = _start_run(user_id, project, exp, job, name=name, framework=framework,
                         params={'lr': lr, 'batch_size': 32}, tags={'stage': tag_stage},
                         metrics=metrics)
    return project, exp, started


class TestSearchRuns:
    """运行搜索用例：DSL 过滤、排序分页、计数与跨项目越权。"""

    @pytest.mark.django_db(transaction=True)
    def test_search_projects_project_scoped_lineage_and_latest_metric(self):
        """搜索结果的展示字段带项目内血缘（实验名、数据集、环境）与最新指标。"""
        from backend.services.submission import SubmissionService

        user_id = 901
        F.make_user_pool(user_id=user_id, total=None)
        project = F.make_project(owner_user_id=user_id, pool_total='100')
        experiment = F.make_experiment(
            project_id=project.id, created_by_id=user_id, name='ResNet 基线',
        )
        environment = F.make_env_preset_version(project_id=project.id, created_by_id=user_id)
        dataset = F.make_dataset_version(
            project_id=project.id, created_by_id=user_id, version='animals-v3',
        )
        submitted = SubmissionService.submit(
            F.actor(user_id),
            F.make_job_spec(
                project_id=project.id,
                experiment_id=experiment.id,
                env_version_id=environment.id,
                dataset_version_ids=(dataset.id,),
            ),
        )
        job = F.get_model('TrainingJob').objects.get(id=submitted.job_id)
        started = _start_run(
            user_id, project, experiment, job, name='lineage-run',
            metrics=[{'name': 'val_acc', 'value': '0.9123', 'step': 8, 'rank': 0}],
        )

        result = _search_executor().search_runs(F.actor(user_id), str(project.id))
        row = next(item for item in result['items'] if item['id'] == str(started['id']))

        Dataset = F.get_model('Dataset')
        EnvPreset = F.get_model('EnvPreset')
        assert row['presentation'] == {
            'experiment_name': 'ResNet 基线',
            'datasets': [{
                'name': Dataset.objects.get(id=dataset.dataset_id).name,
                'version': 'animals-v3',
            }],
            'environment': {
                'name': EnvPreset.objects.get(id=environment.preset_id).name,
                'version': 1,
            },
            'latest_metric': {'name': 'val_acc', 'value': '0.91230000'},
        }

    @pytest.mark.django_db(transaction=True)
    def test_search_by_status(self):
        """按状态过滤命中处于该状态的运行。"""
        project, _exp, started = _make_run_with_metrics(901, name='r1')
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='status = "running"')
        ids = {item['id'] for item in result['items']}
        assert str(started['id']) in ids

    @pytest.mark.django_db(transaction=True)
    def test_search_by_framework(self):
        """按训练框架过滤命中对应运行。"""
        project, _exp, started = _make_run_with_metrics(901, framework='pytorch')
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='framework = "pytorch"')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_by_text_matches_run_name_and_tags(self):
        """全文检索同时匹配运行名与标签，且不区分大小写。"""
        project, _exp, started = _make_run_with_metrics(
            901, name='text-search-baseline', tag_stage='acceptance',
        )
        executor = _search_executor()

        name_result = executor.search_runs(
            F.actor(901), str(project.id), text='BASELINE', limit=10,
        )
        tag_result = executor.search_runs(
            F.actor(901), str(project.id), text='acceptance', limit=10,
        )

        assert any(item['id'] == str(started['id']) for item in name_result['items'])
        assert any(item['id'] == str(started['id']) for item in tag_result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_text_rejects_unbounded_input(self):
        """超长检索文本被拒绝，避免无界输入进入查询。"""
        project, _exp, _started = _make_run_with_metrics(901)
        with pytest.raises(_exc().ValidationError):
            _search_executor().search_runs(F.actor(901), str(project.id), text='x' * 201)

    @pytest.mark.django_db(transaction=True)
    def test_search_by_param_numeric(self):
        """数值参数比较命中满足条件的运行。"""
        project, _exp, started = _make_run_with_metrics(901, lr=0.01)
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='param.lr > 0.005')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_by_param_numeric_no_match(self):
        """数值参数条件不满足时返回空结果。"""
        project, _exp, _started = _make_run_with_metrics(901, lr=0.01)
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='param.lr > 1.0')
        assert len(result['items']) == 0

    @pytest.mark.django_db(transaction=True)
    def test_search_by_param_string(self):
        """字符串参数按字面量等值匹配。"""
        project, _exp, started = _make_run_with_metrics(901)
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='param.batch_size = "32"')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_by_tag(self):
        """按标签等值过滤命中对应运行。"""
        project, _exp, started = _make_run_with_metrics(901, tag_stage='prod')
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='tag.stage = "prod"')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_not_equal_excludes_direct_field_match(self):
        """直接字段的 != 必须编译为排除条件。"""
        project, exp, job = _submitted_job(901)
        pytorch = _start_run(901, project, exp, job, name='torch', framework='pytorch')
        tensorflow = _start_run(
            901,
            project,
            exp,
            job,
            name='tf',
            framework='tensorflow',
        )

        result = _search_executor().search_runs(
            F.actor(901),
            str(project.id),
            query='framework != "pytorch"',
        )

        ids = {item['id'] for item in result['items']}
        assert str(tensorflow['id']) in ids
        assert str(pytorch['id']) not in ids

    @pytest.mark.django_db(transaction=True)
    def test_search_not_equal_excludes_tag_match(self):
        """标签 != 必须返回同键但值不同的运行。"""
        project, exp, job = _submitted_job(901)
        prod = _start_run(
            901,
            project,
            exp,
            job,
            name='prod-run',
            tags={'stage': 'prod'},
        )
        dev = _start_run(
            901,
            project,
            exp,
            job,
            name='dev-run',
            tags={'stage': 'dev'},
        )

        result = _search_executor().search_runs(
            F.actor(901),
            str(project.id),
            query='tag.stage != "prod"',
        )

        ids = {item['id'] for item in result['items']}
        assert str(dev['id']) in ids
        assert str(prod['id']) not in ids

    @pytest.mark.django_db(transaction=True)
    def test_search_by_metric_last(self):
        """指标 last 聚合参与比较并命中最新值满足条件的运行。"""
        project, _exp, started = _make_run_with_metrics(901, loss_values=(0.9, 0.5, 0.3))
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='metric.loss.last < 0.5')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_by_metric_min(self):
        """指标 min 聚合参与比较。"""
        project, _exp, started = _make_run_with_metrics(901, loss_values=(0.9, 0.5, 0.3))
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='metric.loss.min < 0.4')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_by_metric_max(self):
        """指标 max 聚合参与比较。"""
        project, _exp, started = _make_run_with_metrics(901, loss_values=(0.9, 0.5, 0.3))
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='metric.loss.max > 0.8')
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_combined_and(self):
        """and 组合条件要求两侧同时满足。"""
        project, _exp, started = _make_run_with_metrics(901, framework='pytorch', lr=0.01)
        executor = _search_executor()
        result = executor.search_runs(
            F.actor(901), str(project.id),
            query='framework = "pytorch" and param.lr > 0.005',
        )
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_combined_or(self):
        """or 组合条件命中任一分支即可。"""
        project, _exp, started = _make_run_with_metrics(901, framework='pytorch')
        executor = _search_executor()
        result = executor.search_runs(
            F.actor(901), str(project.id),
            query='framework = "tensorflow" or framework = "pytorch"',
        )
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_in_list(self):
        """in 列表条件命中集合内的取值。"""
        project, _exp, started = _make_run_with_metrics(901, framework='pytorch')
        executor = _search_executor()
        result = executor.search_runs(
            F.actor(901), str(project.id),
            query='framework in ["tensorflow", "pytorch"]',
        )
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_like_pattern(self):
        """like 通配符按前缀模式匹配运行名。"""
        project, _exp, started = _make_run_with_metrics(901, name='exp-run-001')
        executor = _search_executor()
        result = executor.search_runs(
            F.actor(901), str(project.id),
            query='name like "exp-*"',
        )
        assert any(item['id'] == str(started['id']) for item in result['items'])

    @pytest.mark.django_db(transaction=True)
    def test_search_pagination(self):
        """分页返回不重叠的条目且总数正确。"""
        project, exp, job = _submitted_job(901)
        for i in range(5):
            _start_run(901, project, exp, job, name=f'run-{i}')
        executor = _search_executor()
        page1 = executor.search_runs(F.actor(901), str(project.id), limit=2, offset=0)
        page2 = executor.search_runs(F.actor(901), str(project.id), limit=2, offset=2)
        assert len(page1['items']) == 2
        assert len(page2['items']) == 2
        assert page1['total'] == 5
        page1_ids = {item['id'] for item in page1['items']}
        page2_ids = {item['id'] for item in page2['items']}
        assert not (page1_ids & page2_ids)

    @pytest.mark.django_db(transaction=True)
    def test_search_sort_by_name(self):
        """按名称升序排序时结果有序。"""
        project, exp, job = _submitted_job(901)
        _start_run(901, project, exp, job, name='zebra')
        _start_run(901, project, exp, job, name='alpha')
        executor = _search_executor()
        result = executor.search_runs(
            F.actor(901), str(project.id),
            sort_by='name', sort_desc=False,
        )
        names = [item['name'] for item in result['items']]
        assert names == sorted(names)

    @pytest.mark.django_db(transaction=True)
    def test_search_empty_query_returns_all(self):
        """空查询条件返回项目内全部运行。"""
        project, _exp, _started = _make_run_with_metrics(901)
        executor = _search_executor()
        result = executor.search_runs(F.actor(901), str(project.id), query='')
        assert result['total'] >= 1

    @pytest.mark.django_db(transaction=True)
    def test_search_idor_rejected(self):
        """他项目用户搜索本项目运行被拒绝。"""
        project, _exp, _started = _make_run_with_metrics(901)
        F.make_project(owner_user_id=902, pool_total='100')
        executor = _search_executor()
        with pytest.raises(_exc().IDORError):
            executor.search_runs(F.actor(902), str(project.id))

    @pytest.mark.django_db(transaction=True)
    def test_count_runs(self):
        """无条件计数返回项目内全部运行数。"""
        project, exp, job = _submitted_job(901)
        for i in range(3):
            _start_run(901, project, exp, job, name=f'r{i}')
        executor = _search_executor()
        total = executor.count_runs_by_query(F.actor(901), str(project.id))
        assert total == 3

    @pytest.mark.django_db(transaction=True)
    def test_count_runs_with_query(self):
        """带条件的计数与同一过滤条件下的搜索一致。"""
        project, exp, job = _submitted_job(901)
        _start_run(901, project, exp, job, name='r1', framework='pytorch')
        _start_run(901, project, exp, job, name='r2', framework='tensorflow')
        executor = _search_executor()
        total = executor.count_runs_by_query(
            F.actor(901), str(project.id), query='framework = "pytorch"'
        )
        assert total == 1

    @pytest.mark.django_db(transaction=True)
    def test_structured_search_filters_params_metrics_tags_dataset_and_model(self):
        """Pydantic 结构化查询必须接通五类关联过滤。"""
        import uuid

        from backend.schemas.run_search import parse_structured_search

        project, _exp, started = _make_run_with_metrics(
            901,
            lr=0.01,
            loss_values=(0.9, 0.5, 0.3),
            tag_stage='prod',
        )
        TrackingRun = F.get_model('TrackingRun')
        TrackingInputDataset = F.get_model('TrackingInputDataset')
        ModelVersion = F.get_model('ModelVersion')
        run = TrackingRun.objects.get(id=started['id'])
        dataset_version_id = uuid.uuid4()
        model_version_id = uuid.uuid4()
        TrackingInputDataset.objects.create(
            id=uuid.uuid4(),
            run_id=run.id,
            project_id=project.id,
            experiment_id=run.experiment_id,
            dataset_version_id=dataset_version_id,
            role='train',
            schema_hash='schema-1',
            slice_ref='slice-a',
        )
        ModelVersion.objects.create(
            id=model_version_id,
            project_id=project.id,
            experiment_id=run.experiment_id,
            job_id=run.job_id,
            artifact_id=uuid.uuid4(),
            version_name=f'model-{model_version_id}',
            created_by_user_id=901,
        )
        query = parse_structured_search({
            'params': {'lr': {'operator': 'gt', 'value': 0.005}},
            'metrics': {'loss': {'operator': 'lt', 'value': 0.5, 'aggregation': 'last'}},
            'tags': {'stage': {'operator': 'eq', 'value': 'prod'}},
            'dataset': {
                'version_ids': [str(dataset_version_id)],
                'roles': ['train'],
                'slice_refs': ['slice-a'],
            },
            'model': {'version_ids': [str(model_version_id)]},
        })

        result = _search_executor().search_runs_structured(
            F.actor(901),
            str(project.id),
            query,
        )

        assert [item['id'] for item in result['items']] == [str(run.id)]
        assert result['structured_query']['metrics']['loss']['aggregation'] == 'last'

    def test_structured_search_rejects_unknown_nested_fields(self) -> None:
        """Pydantic schema 必须默认拒绝嵌套未知字段。"""
        from backend.schemas.run_search import parse_structured_search

        with pytest.raises(_exc().ValidationError, match='unexpected'):
            parse_structured_search({
                'params': {
                    'lr': {'operator': 'gt', 'value': 0.1, 'unexpected': True},
                },
            })

    @pytest.mark.parametrize(
        ('payload', 'error_fragment'),
        (
            ({'experiment_id': 'not-a-uuid'}, 'experiment_id'),
            ({'dataset': {'version_ids': ['not-a-uuid']}}, 'dataset.version_ids'),
            ({'model': {'version_ids': ['not-a-uuid']}}, 'model.version_ids'),
            ({'model': {'registered_model_ids': ['not-a-uuid']}}, 'registered_model_ids'),
        ),
    )
    def test_structured_search_rejects_invalid_uuid_filters(
        self,
        payload: dict[str, object],
        error_fragment: str,
    ) -> None:
        """关联对象 ID 必须在进入 ORM 前完成 UUID 校验。"""
        from backend.schemas.run_search import parse_structured_search

        with pytest.raises(_exc().ValidationError, match=error_fragment):
            parse_structured_search(payload)

    @pytest.mark.parametrize('field_name', ('dataset', 'model'))
    def test_structured_search_rejects_empty_relation_filter(
        self,
        field_name: str,
    ) -> None:
        """空关联过滤器不能静默退化为全量或空结果。"""
        from backend.schemas.run_search import parse_structured_search

        with pytest.raises(_exc().ValidationError, match=field_name):
            parse_structured_search({field_name: {}})

    def test_structured_search_rejects_raw_regex_operator(self) -> None:
        """结构化搜索只允许受限通配，不接受数据库原始正则。"""
        from backend.schemas.run_search import parse_structured_search

        with pytest.raises(_exc().ValidationError, match='operator'):
            parse_structured_search({
                'tags': {
                    'stage': {'operator': 'regex', 'value': '(a+)+$'},
                },
            })

    @pytest.mark.django_db(transaction=True)
    def test_structured_search_like_escapes_regex_metacharacters(self) -> None:
        """受限通配必须把正则元字符按字面量处理。"""
        from backend.schemas.run_search import parse_structured_search

        project, _exp, started = _make_run_with_metrics(
            901,
            tag_stage='prod[0]-blue',
        )
        query = parse_structured_search({
            'tags': {
                'stage': {'operator': 'like', 'value': 'prod[0]-*'},
            },
        })

        result = _search_executor().search_runs_structured(
            F.actor(901),
            str(project.id),
            query,
        )

        assert [item['id'] for item in result['items']] == [str(started['id'])]

    @pytest.mark.django_db(transaction=True)
    def test_search_runs_accepts_experiment_id_uuid_format_variants(self):
        """遗留文本搜索的裸 GET experiment_id 可能为大写/无连字符变体，结果必须与规范形等价。

        search_runs / count_runs_by_query 无 schema 入口归一，依赖 search_runs
        内部对 experiment_id 归一后再与 DTO 规范形比较；本测试同时验证变体命中
        正确实验，且过滤真实生效（不是忽略参数放行全部）。
        """
        from backend.services.submission import SubmissionService

        project, experiment_a, job_a = _submitted_job()
        started_a = _start_run(901, project, experiment_a, job_a, name='variant-a')
        experiment_b = F.make_experiment(project_id=project.id, created_by_id=901, name='variant-b')
        environment = F.make_env_preset_version(project_id=project.id, created_by_id=901)
        submitted_b = SubmissionService.submit(
            F.actor(901),
            F.make_job_spec(
                project_id=project.id,
                experiment_id=experiment_b.id,
                env_version_id=environment.id,
            ),
        )
        job_b = F.get_model('TrainingJob').objects.get(id=submitted_b.job_id)
        started_b = _start_run(901, project, experiment_b, job_b, name='variant-b')

        executor = _search_executor()
        actor = F.actor(901)
        project_id = str(project.id)
        variant_a = str(experiment_a.id).replace('-', '').upper()

        base = executor.search_runs(actor, project_id, experiment_id=str(experiment_a.id))
        variant_result = executor.search_runs(actor, project_id, experiment_id=variant_a)

        assert {item['id'] for item in base['items']} == {str(started_a['id'])}
        assert {item['id'] for item in variant_result['items']} == {str(started_a['id'])}
        assert executor.count_runs_by_query(
            actor, project_id, experiment_id=variant_a,
        ) == base['total'] == 1
        # 同项目另一实验的无连字符变体同样精确过滤，证明参数未被忽略
        other = executor.search_runs(
            actor, project_id, experiment_id=str(experiment_b.id).replace('-', ''),
        )
        assert {item['id'] for item in other['items']} == {str(started_b['id'])}


class TestCompareRuns:
    """运行对比用例：指标参数聚合、排名与入参边界。"""

    @pytest.mark.django_db(transaction=True)
    def test_compare_basic(self):
        """对比返回两条运行的指标与参数聚合明细。"""
        project, exp, started_a = _make_run_with_metrics(
            901, name='run-a', lr=0.01, loss_values=(0.9, 0.5, 0.3)
        )
        project, exp, started_b = _make_run_with_metrics(
            901, name='run-b', lr=0.001, loss_values=(0.8, 0.4, 0.2),
            project=project, exp=exp,
        )
        compare = _run_compare()
        result = compare.compare_runs(
            F.actor(901), str(project.id),
            run_ids=[str(started_a['id']), str(started_b['id'])],
        )
        assert len(result['runs']) == 2
        assert len(result['metrics']) >= 1
        loss_metric = next(m for m in result['metrics'] if m['name'] == 'loss')
        assert len(loss_metric['per_run']) == 2
        assert len(result['params']) >= 1
        lr_param = next(p for p in result['params'] if p['key'] == 'lr')
        assert len(lr_param['values']) == 2

    @pytest.mark.django_db(transaction=True)
    def test_compare_rankings(self):
        """排名按指标方向判定最优运行，loss 取最小值。"""
        project, exp, started_a = _make_run_with_metrics(
            901, name='run-a', loss_values=(0.9, 0.5, 0.3)
        )
        project, exp, started_b = _make_run_with_metrics(
            901, name='run-b', loss_values=(0.8, 0.4, 0.2),
            project=project, exp=exp,
        )
        compare = _run_compare()
        result = compare.compare_runs(
            F.actor(901), str(project.id),
            run_ids=[str(started_a['id']), str(started_b['id'])],
        )
        loss_ranking = result['rankings'].get('loss')
        assert loss_ranking is not None
        assert loss_ranking['direction'] == 'minimize'
        best_id = loss_ranking['best_run_id']
        assert best_id == str(started_b['id'])

    @pytest.mark.django_db(transaction=True)
    def test_compare_too_many_runs(self):
        """参与对比的运行数超上限时被拒绝。"""
        project, exp, job = _submitted_job(901)
        run_ids = []
        for i in range(13):
            started = _start_run(901, project, exp, job, name=f'r{i}')
            run_ids.append(str(started['id']))
        compare = _run_compare()
        with pytest.raises(_exc().ValidationError):
            compare.compare_runs(F.actor(901), str(project.id), run_ids=run_ids)

    @pytest.mark.django_db(transaction=True)
    def test_compare_cross_project_idor(self):
        """他项目用户对比本项目运行被拒绝。"""
        project, _exp, started = _make_run_with_metrics(901)
        F.make_project(owner_user_id=902, pool_total='100')
        compare = _run_compare()
        with pytest.raises(_exc().IDORError):
            compare.compare_runs(F.actor(902), str(project.id), run_ids=[str(started['id'])])

    @pytest.mark.django_db(transaction=True)
    def test_compare_empty_run_ids(self):
        """运行标识列表为空时按校验错误拒绝。"""
        project, _exp, _started = _make_run_with_metrics(901)
        compare = _run_compare()
        with pytest.raises(_exc().ValidationError):
            compare.compare_runs(F.actor(901), str(project.id), run_ids=[])


class TestSavedViews:
    """保存视图 CRUD 用例，含私有视图隔离与重名校验。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_and_get(self):
        """创建保存视图后可读回查询条件与列配置。"""
        project, _exp, _started = _make_run_with_metrics(901)
        views = _run_views()
        created = views.create_saved_view(
            F.actor(901), str(project.id),
            name='view-1',
            query_json={'query': 'status = "running"', 'sort_by': 'created_at'},
            columns_json=['name', 'status'],
        )
        fetched = views.get_saved_view(F.actor(901), str(project.id), created['id'])
        assert fetched['name'] == 'view-1'
        assert fetched['query']['query'] == 'status = "running"'
        assert fetched['columns'] == ['name', 'status']

    @pytest.mark.django_db(transaction=True)
    def test_list_only_own_and_shared(self):
        """列表返回自己的私有视图与共享视图。"""
        project, _exp, _started = _make_run_with_metrics(901)
        views = _run_views()
        views.create_saved_view(
            F.actor(901), str(project.id), name='my-private',
            query_json={'query': ''},
        )
        views.create_saved_view(
            F.actor(901), str(project.id), name='my-shared',
            query_json={'query': ''}, is_shared=True,
        )
        result = views.list_saved_views(F.actor(901), str(project.id))
        names = {item['name'] for item in result}
        assert 'my-private' in names
        assert 'my-shared' in names

    @pytest.mark.django_db(transaction=True)
    def test_update(self):
        """更新视图名称与共享标记后返回最新值。"""
        project, _exp, _started = _make_run_with_metrics(901)
        views = _run_views()
        created = views.create_saved_view(
            F.actor(901), str(project.id), name='v1', query_json={'query': ''}
        )
        updated = views.update_saved_view(
            F.actor(901), str(project.id), created['id'],
            name='v1-renamed', is_shared=True,
        )
        assert updated['name'] == 'v1-renamed'
        assert updated['is_shared'] is True

    @pytest.mark.django_db(transaction=True)
    def test_delete(self):
        """删除视图后读取该视图不再可见。"""
        project, _exp, _started = _make_run_with_metrics(901)
        views = _run_views()
        created = views.create_saved_view(
            F.actor(901), str(project.id), name='v1', query_json={'query': ''}
        )
        views.delete_saved_view(F.actor(901), str(project.id), created['id'])
        with pytest.raises(_exc().IDORError):
            views.get_saved_view(F.actor(901), str(project.id), created['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_other_user_private(self):
        """他人无法读取我的私有视图。"""
        project, _exp, _started = _make_run_with_metrics(901)
        F.add_member(project.id, 902, role='developer')
        views = _run_views()
        created = views.create_saved_view(
            F.actor(901), str(project.id), name='private-v', query_json={'query': ''}
        )
        with pytest.raises(_exc().IDORError):
            views.get_saved_view(F.actor(902), str(project.id), created['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_other_user_update(self):
        """他人无法修改我的视图。"""
        project, _exp, _started = _make_run_with_metrics(901)
        F.add_member(project.id, 902, role='developer')
        views = _run_views()
        created = views.create_saved_view(
            F.actor(901), str(project.id), name='v1', query_json={'query': ''}
        )
        with pytest.raises(_exc().IDORError):
            views.update_saved_view(
                F.actor(902), str(project.id), created['id'], name='hacked'
            )

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_name_rejected(self):
        """同一项目内重名视图被拒绝。"""
        project, _exp, _started = _make_run_with_metrics(901)
        views = _run_views()
        views.create_saved_view(
            F.actor(901), str(project.id), name='dup', query_json={'query': ''}
        )
        with pytest.raises(_exc().ValidationError):
            views.create_saved_view(
                F.actor(901), str(project.id), name='dup', query_json={'query': ''}
            )


class TestComparisonSets:
    """对比集 CRUD 用例，含跨项目运行引用拒绝与归属隔离。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_and_get(self):
        """创建对比集后可读回名称与参与运行的标识列表。"""
        project, _exp, started = _make_run_with_metrics(901)
        views = _run_views()
        created = views.create_comparison_set(
            F.actor(901), str(project.id),
            name='cmp-1',
            run_ids=[str(started['id'])],
            metric_names=['loss'],
            param_keys=['lr'],
        )
        fetched = views.get_comparison_set(F.actor(901), str(project.id), created['id'])
        assert fetched['name'] == 'cmp-1'
        assert str(started['id']) in fetched['run_ids']

    @pytest.mark.django_db(transaction=True)
    def test_update_run_ids(self):
        """更新参与运行列表后条目数随之变化。"""
        project, exp, started_a = _make_run_with_metrics(901, name='a')
        project, exp, started_b = _make_run_with_metrics(901, name='b', project=project, exp=exp)
        views = _run_views()
        created = views.create_comparison_set(
            F.actor(901), str(project.id),
            name='cmp', run_ids=[str(started_a['id'])],
        )
        updated = views.update_comparison_set(
            F.actor(901), str(project.id), created['id'],
            run_ids=[str(started_a['id']), str(started_b['id'])],
        )
        assert len(updated['run_ids']) == 2

    @pytest.mark.django_db(transaction=True)
    def test_delete(self):
        """删除对比集后读取不再可见。"""
        project, _exp, started = _make_run_with_metrics(901)
        views = _run_views()
        created = views.create_comparison_set(
            F.actor(901), str(project.id), name='cmp', run_ids=[str(started['id'])]
        )
        views.delete_comparison_set(F.actor(901), str(project.id), created['id'])
        with pytest.raises(_exc().IDORError):
            views.get_comparison_set(F.actor(901), str(project.id), created['id'])

    @pytest.mark.django_db(transaction=True)
    def test_cross_project_run_id_rejected(self):
        """引用其他项目的运行创建对比集被拒绝。"""
        project, _exp, _started = _make_run_with_metrics(901)
        other_project, _exp2, _started2 = _make_run_with_metrics(902, name='other')
        TrackingRun = F.get_model('TrackingRun')
        other_run = TrackingRun.objects.filter(project_id=other_project.id).first()
        views = _run_views()
        with pytest.raises(_exc().IDORError):
            views.create_comparison_set(
                F.actor(901), str(project.id),
                name='x', run_ids=[str(other_run.id)],
            )

    @pytest.mark.django_db(transaction=True)
    def test_idor_other_user(self):
        """他人无法读取我创建的对比集。"""
        project, _exp, started = _make_run_with_metrics(901)
        F.add_member(project.id, 902, role='developer')
        views = _run_views()
        created = views.create_comparison_set(
            F.actor(901), str(project.id), name='cmp', run_ids=[str(started['id'])]
        )
        with pytest.raises(_exc().IDORError):
            views.get_comparison_set(F.actor(902), str(project.id), created['id'])


class TestExperimentReports:
    """实验报告生成、列表、详情与删除用例，含归属隔离与入参校验。"""

    @pytest.mark.django_db(transaction=True)
    def test_generate_with_run_ids(self):
        """按运行标识生成 Markdown 报告，快照不含用户标识与运行 ID。"""
        project, _exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        created = reports.generate_experiment_report(
            F.actor(901), str(project.id),
            title='Report 1',
            run_ids=[str(started['id'])],
            metric_names=['loss'],
        )
        assert created['title'] == 'Report 1'
        assert created['format'] == 'markdown'
        assert created['size_bytes'] > 0
        snapshot = created['snapshot']
        assert 'markdown' in snapshot
        assert '## Run 对比' in snapshot['markdown']
        assert 'user_id=' not in snapshot['markdown']
        assert str(started['id']) not in snapshot['markdown']

    @pytest.mark.django_db(transaction=True)
    def test_generate_with_experiment_id(self):
        """生成报告时记录所属实验标识。"""
        project, exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        created = reports.generate_experiment_report(
            F.actor(901), str(project.id),
            title='Exp Report',
            experiment_id=str(exp.id),
            run_ids=[str(started['id'])],
        )
        assert created['experiment_id'] == str(exp.id)

    @pytest.mark.django_db(transaction=True)
    def test_list_reports(self):
        """列表返回项目内已生成的全部报告。"""
        project, _exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        for i in range(3):
            reports.generate_experiment_report(
                F.actor(901), str(project.id),
                title=f'R{i}', run_ids=[str(started['id'])],
            )
        result = reports.list_experiment_reports(F.actor(901), str(project.id))
        assert len(result) == 3

    @pytest.mark.django_db(transaction=True)
    def test_get_report(self):
        """按标识读取已生成的报告。"""
        project, _exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        created = reports.generate_experiment_report(
            F.actor(901), str(project.id), title='R1', run_ids=[str(started['id'])]
        )
        fetched = reports.get_experiment_report(F.actor(901), str(project.id), created['id'])
        assert fetched['title'] == 'R1'

    @pytest.mark.django_db(transaction=True)
    def test_delete_report_by_owner(self):
        """归属人可删除报告，删除后读取返回未找到。"""
        project, _exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        created = reports.generate_experiment_report(
            F.actor(901), str(project.id), title='R1', run_ids=[str(started['id'])]
        )
        reports.delete_experiment_report(F.actor(901), str(project.id), created['id'])
        with pytest.raises(_exc().NotFound):
            reports.get_experiment_report(F.actor(901), str(project.id), created['id'])

    @pytest.mark.django_db(transaction=True)
    def test_delete_report_by_non_owner_idor(self):
        """非归属成员删除他人报告被拒绝。"""
        project, _exp, started = _make_run_with_metrics(901)
        F.add_member(project.id, 902, role='developer')
        reports = _experiment_reports()
        created = reports.generate_experiment_report(
            F.actor(901), str(project.id), title='R1', run_ids=[str(started['id'])]
        )
        with pytest.raises(_exc().IDORError):
            reports.delete_experiment_report(F.actor(902), str(project.id), created['id'])

    @pytest.mark.django_db(transaction=True)
    def test_idor_cross_project(self):
        """他项目用户列出本项目报告被拒绝。"""
        project, _exp, started = _make_run_with_metrics(901)
        F.make_project(owner_user_id=902, pool_total='100')
        reports = _experiment_reports()
        with pytest.raises(_exc().IDORError):
            reports.list_experiment_reports(F.actor(902), str(project.id))

    @pytest.mark.django_db(transaction=True)
    def test_empty_title_rejected(self):
        """报告标题为空时按校验错误拒绝。"""
        project, _exp, _started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        with pytest.raises(_exc().ValidationError):
            reports.generate_experiment_report(
                F.actor(901), str(project.id), title='', run_ids=[]
            )

    @pytest.mark.django_db(transaction=True)
    def test_unsupported_format_rejected(self):
        """不支持的报告格式被拒绝。"""
        project, _exp, started = _make_run_with_metrics(901)
        reports = _experiment_reports()
        with pytest.raises(_exc().ValidationError):
            reports.generate_experiment_report(
                F.actor(901), str(project.id), title='R1',
                run_ids=[str(started['id'])], report_format='pdf',
            )


class TestParallelCoordinates:
    """平行坐标图用例：维度构成、聚合方式与入参边界。"""

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_basic(self):
        """平行坐标图应返回参数+指标维度和数据点。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1', lr=0.01, loss_values=(0.9, 0.5, 0.3))
        _project, _exp, started2 = _make_run_with_metrics(901, name='r2', lr=0.02, loss_values=(0.8, 0.4, 0.2), project=project, exp=exp)
        rc = _run_compare()
        result = rc.build_parallel_coordinates(
            F.actor(901), str(project.id),
            run_ids=[str(started1['id']), str(started2['id'])],
        )
        dim_names = [d['name'] for d in result['dimensions']]
        assert 'param.lr' in dim_names
        assert 'param.batch_size' in dim_names
        assert 'metric.loss' in dim_names
        assert 'metric.acc' in dim_names
        assert len(result['points']) == 2
        p1 = next(p for p in result['points'] if p['run_name'] == 'r1')
        assert p1['values']['param.lr'] == '0.01'
        assert p1['values']['metric.loss'] is not None

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_last_vs_best(self):
        """last 聚合取最后一个值，best 聚合取最小值（loss 方向为 minimize）。"""
        project, exp, started = _make_run_with_metrics(901, name='r1', loss_values=(0.9, 0.5, 0.3))
        _project, _exp, started2 = _make_run_with_metrics(901, name='r2', loss_values=(0.8, 0.4, 0.2), project=project, exp=exp)
        rc = _run_compare()
        last_result = rc.build_parallel_coordinates(
            F.actor(901), str(project.id),
            run_ids=[str(started['id']), str(started2['id'])],
            metric_aggregation='last',
        )
        best_result = rc.build_parallel_coordinates(
            F.actor(901), str(project.id),
            run_ids=[str(started['id']), str(started2['id'])],
            metric_aggregation='best',
        )
        from decimal import Decimal
        last_loss = Decimal(last_result['points'][0]['values']['metric.loss'])
        best_loss = Decimal(best_result['points'][0]['values']['metric.loss'])
        assert last_loss == Decimal('0.3')
        assert best_loss == Decimal('0.3')

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_filter_metrics(self):
        """指定 metric_names 时只包含选中的指标。"""
        project, exp, started = _make_run_with_metrics(901, name='r1')
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', project=project, exp=exp)
        rc = _run_compare()
        result = rc.build_parallel_coordinates(
            F.actor(901), str(project.id),
            run_ids=[str(started['id']), str(started2['id'])],
            metric_names=['loss'],
        )
        dim_names = [d['name'] for d in result['dimensions']]
        assert 'metric.loss' in dim_names
        assert 'metric.acc' not in dim_names

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_min_two_runs(self):
        """少于 2 个 run 应拒绝。"""
        project, _exp, started = _make_run_with_metrics(901, name='r1')
        rc = _run_compare()
        with pytest.raises(_exc().ValidationError):
            rc.build_parallel_coordinates(
                F.actor(901), str(project.id),
                run_ids=[str(started['id'])],
            )

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_cross_project_idor(self):
        """跨项目 run 应被拒绝。"""
        project, exp, started = _make_run_with_metrics(901, name='r1')
        _project, _exp, started2 = _make_run_with_metrics(
            901, name='r2', project=project, exp=exp,
        )
        rc = _run_compare()
        with pytest.raises(_exc().IDORError):
            rc.build_parallel_coordinates(
                F.actor(999), str(project.id),
                run_ids=[str(started['id']), str(started2['id'])],
            )

    @pytest.mark.django_db(transaction=True)
    def test_parallel_coords_invalid_aggregation(self):
        """非法聚合方式应拒绝。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1')
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', project=project, exp=exp)
        rc = _run_compare()
        with pytest.raises(_exc().ValidationError):
            rc.build_parallel_coordinates(
                F.actor(901), str(project.id),
                run_ids=[str(started1['id']), str(started2['id'])],
                metric_aggregation='invalid',
            )


class TestScatterPlot:
    """散点图用例：坐标轴解析、着色维度与入参边界。"""

    @pytest.mark.django_db(transaction=True)
    def test_scatter_basic(self):
        """散点图应返回 x/y 坐标点。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1', lr=0.01, loss_values=(0.9, 0.5, 0.3))
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', lr=0.02, loss_values=(0.8, 0.4, 0.2), project=project, exp=exp)
        rc = _run_compare()
        result = rc.build_scatter_plot(
            F.actor(901), str(project.id),
            run_ids=[str(started1['id']), str(started2['id'])],
            x_axis='param.lr',
            y_axis='metric.loss',
        )
        assert result['x_axis']['kind'] == 'param'
        assert result['x_axis']['key'] == 'lr'
        assert result['y_axis']['kind'] == 'metric'
        assert result['y_axis']['key'] == 'loss'
        assert len(result['points']) == 2
        p1 = next(p for p in result['points'] if p['run_name'] == 'r1')
        assert p1['x'] == '0.01'
        assert p1['y'] is not None

    @pytest.mark.django_db(transaction=True)
    def test_scatter_with_color_by(self):
        """散点图支持 color_by 维度。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1', lr=0.01)
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', lr=0.02, project=project, exp=exp)
        rc = _run_compare()
        result = rc.build_scatter_plot(
            F.actor(901), str(project.id),
            run_ids=[str(started1['id']), str(started2['id'])],
            x_axis='param.lr',
            y_axis='metric.loss',
            color_by='metric.acc',
        )
        assert result['color_by'] is not None
        assert result['color_by']['key'] == 'acc'
        for p in result['points']:
            assert p['color'] is not None

    @pytest.mark.django_db(transaction=True)
    def test_scatter_invalid_dim_format(self):
        """非法维度格式应拒绝。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1')
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', project=project, exp=exp)
        rc = _run_compare()
        with pytest.raises(_exc().ValidationError):
            rc.build_scatter_plot(
                F.actor(901), str(project.id),
                run_ids=[str(started1['id']), str(started2['id'])],
                x_axis='lr',
                y_axis='metric.loss',
            )

    @pytest.mark.django_db(transaction=True)
    def test_scatter_cross_project_idor(self):
        """跨项目 run 应被拒绝。"""
        project, exp, started1 = _make_run_with_metrics(901, name='r1')
        _p, _e, started2 = _make_run_with_metrics(901, name='r2', project=project, exp=exp)
        rc = _run_compare()
        with pytest.raises(_exc().IDORError):
            rc.build_scatter_plot(
                F.actor(999), str(project.id),
                run_ids=[str(started1['id']), str(started2['id'])],
                x_axis='param.lr',
                y_axis='metric.loss',
            )
