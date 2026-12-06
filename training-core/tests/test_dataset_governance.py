"""数据治理与 Lineage 服务层集成测试。

覆盖：
- DatasetProfile：build/idempotent/get/list/error/IDOR
- DatasetSchema：infer/set/get/手动覆盖/IDOR
- DatasetQualityRule：create/list/update/delete/unique/IDOR
- DatasetQualityResult：check/idempotent/passed/failed/IDOR
- DatasetSlice：create/list/delete/unique/IDOR
- TrainingLineageEdge：materialize/graph/dataset_downstream/model_upstream/IDOR
"""
from __future__ import annotations

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _declared_governance_plugin(monkeypatch):
    return F.bind_declared_worker_plugin(monkeypatch)


def _gov():
    from backend.services import dataset_governance
    return dataset_governance


def _exc():
    from backend import exceptions
    return exceptions


def _make_project(user_id: int = 3001):
    return F.make_project(owner_user_id=user_id, pool_total='100')


def _make_dataset_version(project_id, user_id: int = 3001):
    return F.make_dataset_version(project_id=project_id, created_by_id=user_id)


class TestProfile:
    """数据画像测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_build_profile_creates_pending(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().build_profile(F.actor(3001), str(version.id))
        assert result['status'] == 'pending'
        assert result['profile_id']

    @pytest.mark.django_db(transaction=True)
    def test_profile_build_handler_completes(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().build_profile(F.actor(3001), str(version.id))
        profile_id = result['profile_id']
        handler_result = _gov().dataset_profile_build_handler({
            'version_id': str(version.id),
            'profile_id': profile_id,
        })
        assert handler_result['completed'] is True
        profile = _gov().get_latest_profile(F.actor(3001), str(version.id))
        assert profile['status'] == 'completed'
        assert profile['summary_json']['file_count'] >= 0

    @pytest.mark.django_db(transaction=True)
    def test_profile_summary_only_derives_samples_from_indexed_images(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        DatasetFile = F.get_model('DatasetFile')
        DatasetFile.objects.create(
            id=__import__('uuid').uuid4(), version_id=version.id,
            path='images/cat.png', blob_hash='b' * 64, size_bytes=10,
            mime_type='image/png', is_symlink=False, link_target='',
        )
        DatasetFile.objects.create(
            id=__import__('uuid').uuid4(), version_id=version.id,
            path='labels.jsonl', blob_hash='c' * 64, size_bytes=10,
            mime_type='application/jsonl', is_symlink=False, link_target='',
        )

        result = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': result['profile_id'],
        })

        profile = _gov().get_latest_profile(F.actor(3001), str(version.id))
        assert profile['summary_json']['sample_count'] == 1
        assert profile['summary_json']['sample_count_source'] == 'indexed_image_files'

    @pytest.mark.django_db(transaction=True)
    def test_get_latest_profile_none(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        profile = _gov().get_latest_profile(F.actor(3001), str(version.id))
        assert profile is None

    @pytest.mark.django_db(transaction=True)
    def test_list_profiles(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().build_profile(F.actor(3001), str(version.id))
        profiles = _gov().list_profiles(F.actor(3001), str(version.id))
        assert len(profiles) >= 1

    @pytest.mark.django_db(transaction=True)
    def test_get_profile_by_id(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().build_profile(F.actor(3001), str(version.id))
        profile = _gov().get_profile_by_id(F.actor(3001), result['profile_id'])
        assert profile['id'] == result['profile_id']

    @pytest.mark.django_db(transaction=True)
    def test_get_profile_not_found(self):
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().get_profile_by_id(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_profile_access_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        # user 3002 不是 project_a 成员
        with pytest.raises(_exc().IDORError):
            _gov().build_profile(F.actor(3002), str(version_a.id))

    @pytest.mark.django_db(transaction=True)
    def test_idor_profile_by_id_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        result = _gov().build_profile(F.actor(3001), str(version_a.id))
        with pytest.raises(_exc().IDORError):
            _gov().get_profile_by_id(F.actor(3002), result['profile_id'])

    @pytest.mark.django_db(transaction=True)
    def test_profile_build_handler_invalid_payload(self):
        result = _gov().dataset_profile_build_handler({})
        assert result['completed'] is False
        assert result['skipped'] is True

    @pytest.mark.django_db(transaction=True)
    def test_profile_dedup(self):
        """相同 profile_hash 的 completed 画像会被去重。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        r1 = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r1['profile_id'],
        })
        # 第二次构建，应该去重
        r2 = _gov().build_profile(F.actor(3001), str(version.id))
        result = _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r2['profile_id'],
        })
        assert result['completed'] is True
        assert result.get('deduplicated') is True


class TestSchema:
    """数据 Schema 测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_manual(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        fields = [
            {'name': 'col1', 'type': 'int', 'nullable': False},
            {'name': 'col2', 'type': 'str', 'nullable': True},
        ]
        schema = _gov().set_schema(F.actor(3001), str(version.id), fields)
        assert schema['inferred'] is False
        assert len(schema['fields_json']) == 2

    @pytest.mark.django_db(transaction=True)
    def test_get_latest_schema_none(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        schema = _gov().get_latest_schema(F.actor(3001), str(version.id))
        assert schema is None

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_overwrites_previous(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().set_schema(F.actor(3001), str(version.id), [
            {'name': 'a', 'type': 'int', 'nullable': False},
        ])
        schema2 = _gov().set_schema(F.actor(3001), str(version.id), [
            {'name': 'b', 'type': 'str', 'nullable': True},
        ])
        latest = _gov().get_latest_schema(F.actor(3001), str(version.id))
        assert latest['id'] == schema2['id']
        assert latest['fields_json'][0]['name'] == 'b'

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_invalid_fields_not_list(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().set_schema(F.actor(3001), str(version.id), 'not a list')

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_empty_field_name(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().set_schema(F.actor(3001), str(version.id), [
                {'name': '', 'type': 'int', 'nullable': False},
            ])

    @pytest.mark.django_db(transaction=True)
    def test_infer_schema_triggers_worker(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().infer_schema(F.actor(3001), str(version.id))
        assert result['status'] == 'pending'

    @pytest.mark.django_db(transaction=True)
    def test_idor_schema_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().set_schema(F.actor(3002), str(version_a.id), [
                {'name': 'a', 'type': 'int', 'nullable': False},
            ])


class TestQualityRule:
    """质量规则 CRUD 测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_rule(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        rule = _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='min_files', rule_type='row_count_min',
            config_json={'min': 10}, severity='warning',
        )
        assert rule['name'] == 'min_files'
        assert rule['rule_type'] == 'row_count_min'
        assert rule['enabled'] is True

    @pytest.mark.django_db(transaction=True)
    def test_list_rules(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='rule1', rule_type='row_count_min',
        )
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='rule2', rule_type='unique_check',
        )
        rules = _gov().list_quality_rules(F.actor(3001), str(version.dataset_id))
        assert len(rules) == 2

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_name_rejected(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='dup', rule_type='row_count_min',
        )
        with pytest.raises(_exc().Conflict):
            _gov().create_quality_rule(
                F.actor(3001), dataset_id=str(version.dataset_id),
                name='dup', rule_type='row_count_max',
            )

    @pytest.mark.django_db(transaction=True)
    def test_invalid_rule_type(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().create_quality_rule(
                F.actor(3001), dataset_id=str(version.dataset_id),
                name='bad', rule_type='unknown_type',
            )

    @pytest.mark.django_db(transaction=True)
    def test_update_rule(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        rule = _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='r1', rule_type='row_count_min', severity='info',
        )
        updated = _gov().update_quality_rule(
            F.actor(3001), str(rule['id']), severity='error', enabled=False,
        )
        assert updated['severity'] == 'error'
        assert updated['enabled'] is False

    @pytest.mark.django_db(transaction=True)
    def test_delete_rule(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        rule = _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='to_delete', rule_type='row_count_min',
        )
        result = _gov().delete_quality_rule(F.actor(3001), str(rule['id']))
        assert result['deleted'] is True
        rules = _gov().list_quality_rules(F.actor(3001), str(version.dataset_id))
        assert len(rules) == 0

    @pytest.mark.django_db(transaction=True)
    def test_delete_rule_removes_derived_results_atomically(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        rule = _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='with_result', rule_type='row_count_min', config_json={'min': 0},
        )
        profile = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': profile['profile_id'],
        })
        _gov().dataset_quality_check_handler({'version_id': str(version.id)})
        assert _gov().list_quality_results(F.actor(3001), str(version.id))

        result = _gov().delete_quality_rule(F.actor(3001), str(rule['id']))

        assert result['deleted'] is True
        assert _gov().list_quality_results(F.actor(3001), str(version.id)) == []

    @pytest.mark.django_db(transaction=True)
    def test_delete_rule_not_found(self):
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().delete_quality_rule(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_delete_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        rule = _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version_a.dataset_id),
            name='r1', rule_type='row_count_min',
        )
        with pytest.raises(_exc().IDORError):
            _gov().delete_quality_rule(F.actor(3002), str(rule['id']))


class TestQualityCheck:
    """质量检查结果测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_handler_creates_results(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='min_files', rule_type='row_count_min',
            config_json={'min': 0},  # 0 个文件就通过
        )
        r = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r['profile_id'],
        })
        result = _gov().dataset_quality_check_handler({
            'version_id': str(version.id),
        })
        assert result['checked'] >= 1
        results = _gov().list_quality_results(F.actor(3001), str(version.id))
        assert len(results) >= 1

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_idempotent(self):
        """重复运行不创建重复结果。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='r1', rule_type='row_count_min', config_json={'min': 0},
        )
        r = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r['profile_id'],
        })
        _gov().dataset_quality_check_handler({'version_id': str(version.id)})
        _gov().dataset_quality_check_handler({'version_id': str(version.id)})
        results = _gov().list_quality_results(F.actor(3001), str(version.id))
        assert len(results) == 1

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_invalid_payload(self):
        result = _gov().dataset_quality_check_handler({})
        assert result['checked'] == 0
        assert result['skipped'] is True

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_passes(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='pass_rule', rule_type='row_count_min',
            config_json={'min': 0},
        )
        r = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r['profile_id'],
        })
        _gov().dataset_quality_check_handler({'version_id': str(version.id)})
        results = _gov().list_quality_results(F.actor(3001), str(version.id))
        assert len(results) >= 1
        assert results[0]['passed'] is True

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_fails(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_quality_rule(
            F.actor(3001), dataset_id=str(version.dataset_id),
            name='fail_rule', rule_type='row_count_min',
            config_json={'min': 999999},  # 不可能满足
        )
        r = _gov().build_profile(F.actor(3001), str(version.id))
        _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': r['profile_id'],
        })
        _gov().dataset_quality_check_handler({'version_id': str(version.id)})
        results = _gov().list_quality_results(F.actor(3001), str(version.id))
        assert len(results) >= 1
        assert results[0]['passed'] is False

    @pytest.mark.django_db(transaction=True)
    def test_idor_results_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().list_quality_results(F.actor(3002), str(version_a.id))


class TestSlice:
    """数据切片测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_slice(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        sl = _gov().create_slice(
            F.actor(3001), str(version.id),
            name='train_split', filter_expr='{"path_prefix": "train/"}',
            sample_count=1000,
        )
        assert sl['name'] == 'train_split'
        assert sl['sample_count'] == 1000
        assert sl['content_hash']

    @pytest.mark.django_db(transaction=True)
    def test_list_slices(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_slice(F.actor(3001), str(version.id), name='s1')
        _gov().create_slice(F.actor(3001), str(version.id), name='s2')
        slices = _gov().list_slices(F.actor(3001), str(version.id))
        assert len(slices) == 2

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_slice_name(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_slice(F.actor(3001), str(version.id), name='dup')
        with pytest.raises(_exc().Conflict):
            _gov().create_slice(F.actor(3001), str(version.id), name='dup')

    @pytest.mark.django_db(transaction=True)
    def test_delete_slice(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        sl = _gov().create_slice(F.actor(3001), str(version.id), name='to_del')
        result = _gov().delete_slice(F.actor(3001), str(sl['id']))
        assert result['deleted'] is True
        assert len(_gov().list_slices(F.actor(3001), str(version.id))) == 0

    @pytest.mark.django_db(transaction=True)
    def test_delete_slice_not_found(self):
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().delete_slice(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_create_slice_empty_name(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().create_slice(F.actor(3001), str(version.id), name='')

    @pytest.mark.django_db(transaction=True)
    def test_idor_slice_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().create_slice(F.actor(3002), str(version_a.id), name='cross')

    @pytest.mark.django_db(transaction=True)
    def test_idor_delete_slice_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        sl = _gov().create_slice(F.actor(3001), str(version_a.id), name='s1')
        with pytest.raises(_exc().IDORError):
            _gov().delete_slice(F.actor(3002), str(sl['id']))


class TestLineage:
    """血缘查询与物化测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_materialize_from_tracking_input_dataset(self):
        """物化 TrackingInputDataset → DatasetVersion→TrackingRun 边。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        # 创建 TrackingRun 和 TrackingInputDataset
        TrackingRun = F.get_model('TrackingRun')
        TrackingInputDataset = F.get_model('TrainingLineageEdge')  # 确认模型可用
        run = TrackingRun.objects.create(
            id=__import__('uuid').uuid4(),
            project_id=project.id,
            experiment_id=__import__('uuid').uuid4(),
            name='test-run',
            status='running',
            source='sdk',
            framework='pytorch',
            created_by_user_id=3001,
            offline_resume_key=None,
        )
        TrackingInputDataset2 = F.get_model('TrackingInputDataset')
        TrackingInputDataset2.objects.create(
            id=__import__('uuid').uuid4(),
            run_id=run.id,
            project_id=project.id,
            experiment_id=run.experiment_id,
            dataset_version_id=version.id,
            role='train',
        )
        result = _gov().materialize_lineage_handler({'project_id': str(project.id)})
        assert result['created'] >= 1

        graph = _gov().get_dataset_lineage(F.actor(3001), str(version.id))
        assert len(graph['edges']) >= 1
        assert any(e['edge_type'] == 'consumed_by' for e in graph['edges'])

    @pytest.mark.django_db(transaction=True)
    def test_materialize_idempotent(self):
        """重复物化不创建重复边。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        TrackingRun = F.get_model('TrackingRun')
        run = TrackingRun.objects.create(
            id=__import__('uuid').uuid4(),
            project_id=project.id,
            experiment_id=__import__('uuid').uuid4(),
            name='test-run',
            status='running',
            source='sdk',
            framework='pytorch',
            created_by_user_id=3001,
            offline_resume_key=None,
        )
        TID = F.get_model('TrackingInputDataset')
        TID.objects.create(
            id=__import__('uuid').uuid4(),
            run_id=run.id,
            project_id=project.id,
            experiment_id=run.experiment_id,
            dataset_version_id=version.id,
            role='train',
        )
        r1 = _gov().materialize_lineage_handler({'project_id': str(project.id)})
        r2 = _gov().materialize_lineage_handler({'project_id': str(project.id)})
        assert r1['created'] >= 1
        assert r2['created'] == 0  # 第二次不创建新边

    @pytest.mark.django_db(transaction=True)
    def test_get_lineage_graph(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        # 无血缘时返回空图
        graph = _gov().get_lineage_graph(F.actor(3001), str(project.id))
        assert len(graph['nodes']) == 0
        assert len(graph['edges']) == 0

    @pytest.mark.django_db(transaction=True)
    def test_get_dataset_lineage_empty(self):
        project = _make_project()
        version = _make_dataset_version(project.id)
        graph = _gov().get_dataset_lineage(F.actor(3001), str(version.id))
        assert len(graph['nodes']) == 1  # 只有自身节点
        assert graph['nodes'][0]['type'] == 'dataset_version'

    @pytest.mark.django_db(transaction=True)
    def test_get_model_lineage_not_found(self):
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().get_model_lineage(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_lineage_graph_denied(self):
        project_a = _make_project(3001)
        with pytest.raises(_exc().IDORError):
            _gov().get_lineage_graph(F.actor(3002), str(project_a.id))

    @pytest.mark.django_db(transaction=True)
    def test_idor_dataset_lineage_denied(self):
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().get_dataset_lineage(F.actor(3002), str(version_a.id))

    @pytest.mark.django_db(transaction=True)
    def test_model_lineage_upstream(self):
        """从模型版本追溯上游血缘。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        # 创建 TrackingRun → TrainingArtifactRef → RegisteredModelVersion
        import uuid as uuid_mod
        TrackingRun = F.get_model('TrackingRun')
        run = TrackingRun.objects.create(
            id=uuid_mod.uuid4(), project_id=project.id,
            experiment_id=uuid_mod.uuid4(), name='r1',
            status='finished', source='sdk', framework='pytorch',
            created_by_user_id=3001,
            offline_resume_key=None,
        )
        RegisteredModel = F.get_model('RegisteredModel')
        RegisteredModelVersion = F.get_model('RegisteredModelVersion')
        rm = RegisteredModel.objects.create(
            id=uuid_mod.uuid4(), project_id=project.id, name='model-x',
            owner_user_id=3001, visibility='project', archived=False,
        )
        rmv = RegisteredModelVersion.objects.create(
            id=uuid_mod.uuid4(), registered_model_id=rm.id, version=1,
            project_id=project.id, source_run_id=run.id, status='approved',
            stage='dev', created_by_user_id=3001,
        )
        _gov().materialize_lineage_handler({'project_id': str(project.id)})
        # 从模型版本追溯上游
        graph = _gov().get_model_lineage(F.actor(3001), str(rmv.id))
        assert len(graph['edges']) >= 1
        assert any(e['edge_type'] == 'registered_from' for e in graph['edges'])
