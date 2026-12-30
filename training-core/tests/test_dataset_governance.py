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


@pytest.mark.django_db(transaction=True)
def test_missing_version_cannot_leave_file_index():
    import uuid
    from backend.services import dataset

    version_id = uuid.uuid4()
    with pytest.raises(dataset.NotFound):
        dataset._batch_upsert_files(version_id, [{'path': 'removed.txt'}])
    assert not F.get_model('DatasetFile').objects.filter(version_id=version_id).exists()


@pytest.fixture(autouse=True)
def _declared_governance_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


def _gov():
    """导入并返回 dataset_governance 服务模块。"""
    from backend.services import dataset_governance
    return dataset_governance


def _exc():
    """导入并返回 backend.exceptions 模块。"""
    from backend import exceptions
    return exceptions


def _make_project(user_id: int = 3001):
    """创建带存储配额的测试项目。

    Args:
        user_id: 项目归属用户 ID。

    Returns:
        项目记录。
    """
    return F.make_project(owner_user_id=user_id, pool_total='100')


def _make_dataset_version(project_id, user_id: int = 3001):
    """在项目下创建数据集版本。

    Args:
        project_id: 项目 ID。
        user_id: 创建者用户 ID。

    Returns:
        数据集版本记录。
    """
    return F.make_dataset_version(project_id=project_id, created_by_id=user_id)


class TestProfile:
    """数据画像测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_build_profile_creates_pending(self):
        """验证构建画像创建 pending 行并返回画像 ID。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().build_profile(F.actor(3001), str(version.id))
        assert result['status'] == 'pending'
        assert result['profile_id']

    @pytest.mark.django_db(transaction=True)
    def test_profile_build_handler_completes(self):
        """验证画像构建 handler 完成后状态为 completed 且摘要含文件计数。"""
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
    def test_profile_and_diff_large_version(self):
        from uuid import uuid4
        from backend.services import dataset

        project = _make_project()
        version = _make_dataset_version(project.id)
        File = F.get_model('DatasetFile')
        File.objects.bulk_create([
            File(id=uuid4(), version_id=version.id, path=f'{n}.png', blob_hash='b' * 64,
                 size_bytes=10, mime_type='image/png') for n in range(10001)
        ], batch_size=500)
        actor = F.actor(3001)
        result = _gov().build_profile(actor, str(version.id))
        profile = _gov().dataset_profile_build_handler({
            'version_id': str(version.id), 'profile_id': result['profile_id'],
        })
        assert profile['file_count'] == 10001
        other = type(version).objects.create(id=uuid4(), version='v2', project_id=project.id,
            dataset_id=version.dataset_id, content_hash='c' * 64, created_by_id=3001)
        dataset_id = str(version.dataset_id)
        source = dataset.create_branch(actor, dataset_id, 'main', str(version.id))
        target = dataset.create_branch(actor, dataset_id, 'other', str(other.id))
        ref = F.get_model('DatasetBlobReference').objects.create(
            blob_hash='b' * 64, size_bytes=10, ref_count=10001)
        merged = dataset.merge_branch(actor, dataset_id, source['id'], target['id'], 'v3')
        assert merged['files_added'] == 10001
        ref.refresh_from_db()
        assert ref.ref_count == 20002
        diff = dataset.diff_versions(actor, str(version.dataset_id),
            from_version_id=str(version.id), to_version_id=merged['merged_version_id'])
        assert diff['summary']['unchanged'] == 10001

    @pytest.mark.django_db(transaction=True)
    def test_profile_summary_only_derives_samples_from_indexed_images(self):
        """验证画像样本数只统计已索引图像文件，并标注来源。"""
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
        """验证无画像时最新画像查询返回 None。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        profile = _gov().get_latest_profile(F.actor(3001), str(version.id))
        assert profile is None

    @pytest.mark.django_db(transaction=True)
    def test_list_profiles(self):
        """验证画像列表至少返回已构建的画像。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().build_profile(F.actor(3001), str(version.id))
        profiles = _gov().list_profiles(F.actor(3001), str(version.id))
        assert len(profiles) >= 1

    @pytest.mark.django_db(transaction=True)
    def test_get_profile_by_id(self):
        """验证按 ID 查询画像返回一致记录。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().build_profile(F.actor(3001), str(version.id))
        profile = _gov().get_profile_by_id(F.actor(3001), result['profile_id'])
        assert profile['id'] == result['profile_id']

    @pytest.mark.django_db(transaction=True)
    def test_get_profile_not_found(self):
        """验证未知画像 ID 返回 NotFound。"""
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().get_profile_by_id(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_profile_access_denied(self):
        """验证非项目成员构建画像被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        # user 3002 不是 project_a 成员
        with pytest.raises(_exc().IDORError):
            _gov().build_profile(F.actor(3002), str(version_a.id))

    @pytest.mark.django_db(transaction=True)
    def test_idor_profile_by_id_denied(self):
        """验证跨项目按 ID 读取画像被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        result = _gov().build_profile(F.actor(3001), str(version_a.id))
        with pytest.raises(_exc().IDORError):
            _gov().get_profile_by_id(F.actor(3002), result['profile_id'])

    @pytest.mark.django_db(transaction=True)
    def test_profile_build_handler_invalid_payload(self):
        """验证空载荷画像 handler 跳过且标记未完成。"""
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
        """验证手动设置 Schema 标记为人工录入且字段完整。"""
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
        """验证无 Schema 时最新查询返回 None。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        schema = _gov().get_latest_schema(F.actor(3001), str(version.id))
        assert schema is None

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_overwrites_previous(self):
        """验证重复设置 Schema 覆盖旧记录，最新版本生效。"""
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
        """验证非列表字段输入被 ValidationError 拒绝。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().set_schema(F.actor(3001), str(version.id), 'not a list')

    @pytest.mark.django_db(transaction=True)
    def test_set_schema_empty_field_name(self):
        """验证空字段名被 ValidationError 拒绝。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().set_schema(F.actor(3001), str(version.id), [
                {'name': '', 'type': 'int', 'nullable': False},
            ])

    @pytest.mark.django_db(transaction=True)
    def test_infer_schema_triggers_worker(self):
        """验证推断 Schema 触发 worker 并返回 pending 状态。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().infer_schema(F.actor(3001), str(version.id))
        assert result['status'] == 'pending'

    @pytest.mark.django_db(transaction=True)
    def test_idor_schema_denied(self):
        """验证跨项目设置 Schema 被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().set_schema(F.actor(3002), str(version_a.id), [
                {'name': 'a', 'type': 'int', 'nullable': False},
            ])

    @pytest.mark.django_db(transaction=True)
    def test_schema_infer_handler_missing_profile_ensures_build(self):
        """无任何 profile 时，推断 handler 必须创建 pending 行并延迟重排等待。

        修复前该分支是死代码（内部触发构建传空 profile_id 被跳过），
        任务直接 no_profile 结束且不重试，「自动识别结构」静默断链。
        """
        import uuid

        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().dataset_schema_infer_handler({'version_id': str(version.id)})
        assert result['deferred'] is True
        assert result['reason'] == 'profile_not_ready'
        assert result['wait_attempts'] == 1
        DatasetProfile = F.get_model('DatasetProfile')
        rows = DatasetProfile.objects.filter(dataset_version_id=version.id)
        assert rows.count() == 1
        assert rows.first().status == 'pending'

    @pytest.mark.django_db(transaction=True)
    def test_schema_infer_handler_pending_profile_defers_without_new_row(self):
        """已有 pending profile 时推断 handler 只延迟重排，不重复创建 pending 行。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        build = _gov().build_profile(F.actor(3001), str(version.id))
        result = _gov().dataset_schema_infer_handler({'version_id': str(version.id)})
        assert result['deferred'] is True
        assert result['wait_attempts'] == 1
        DatasetProfile = F.get_model('DatasetProfile')
        rows = DatasetProfile.objects.filter(dataset_version_id=version.id)
        assert rows.count() == 1
        assert str(rows.first().id) == build['profile_id']

    @pytest.mark.django_db(transaction=True)
    def test_schema_infer_handler_completed_profile_syncs_schema(self):
        """completed profile（columns 非空）存在时推断 handler 同步生成 schema。"""
        import uuid

        project = _make_project()
        version = _make_dataset_version(project.id)
        DatasetProfile = F.get_model('DatasetProfile')
        profile_row = DatasetProfile.objects.create(
            id=uuid.uuid4(), dataset_version_id=version.id, project_id=project.id,
            profile_hash='e' * 64, summary_json={}, schema_summary_json={},
            columns_json=[{'name': 'label', 'dtype': 'int64', 'nullable': False}],
            status='completed', error_message='', created_by_id=3001,
        )
        result = _gov().dataset_schema_infer_handler({'version_id': str(version.id)})
        assert result['inferred'] is True
        assert result['schema_id']
        schema = _gov().get_latest_schema(F.actor(3001), str(version.id))
        assert schema is not None
        # fields_json 经数据层归一化为 tuple，逐元素转 dict 后比对
        assert [dict(f) for f in schema['fields_json']] == [
            {'name': 'label', 'type': 'int64', 'nullable': False},
        ]
        assert schema['inferred'] is True
        assert str(schema['source_profile_id']) == str(profile_row.id)

    @pytest.mark.django_db(transaction=True)
    def test_schema_infer_handler_empty_profile_triggers_rebuild(self):
        """最新 completed 画像 columns 为空（历史降级产物）时不得同步空 schema，
        应视为未就绪：延迟重排并触发重建，让修复后的下载链路重算列统计。"""
        import uuid

        project = _make_project()
        version = _make_dataset_version(project.id)
        DatasetProfile = F.get_model('DatasetProfile')
        DatasetProfile.objects.create(
            id=uuid.uuid4(), dataset_version_id=version.id, project_id=project.id,
            profile_hash='d' * 64, summary_json={},
            schema_summary_json={'reason': "unhashable type: 'list'", 'inferred': False},
            columns_json=[], status='completed', error_message='', created_by_id=3001,
        )
        result = _gov().dataset_schema_infer_handler({'version_id': str(version.id)})
        assert result['inferred'] is False
        assert result['deferred'] is True
        assert result['reason'] == 'profile_not_ready'
        assert _gov().get_latest_schema(F.actor(3001), str(version.id)) is None
        # 空画像行仍在，且应已投递重建（worker 入队在测试内为 no-op，
        # 仅断言 handler 走向等待路径而非同步空 schema）
        assert DatasetProfile.objects.filter(
            dataset_version_id=version.id, status='completed',
        ).count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_schema_infer_handler_wait_cap_returns_no_profile(self):
        """超过有界等待上限后放弃并返回 no_profile，不再无限重排。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        result = _gov().dataset_schema_infer_handler({
            'version_id': str(version.id),
            'wait_attempts': _gov().MAX_SCHEMA_WAIT_ATTEMPTS,
        })
        assert result == {
            'inferred': False, 'reason': 'no_profile',
            'wait_attempts': _gov().MAX_SCHEMA_WAIT_ATTEMPTS,
        }


class TestCasDownload:
    """worker 侧 CAS 对象下载回归（in-process 存储网关通道）。

    历史缺陷：宿主侧自消费曾走预签名公共 URL（``S3_PUBLIC_ENDPOINT``），
    容器 hairpin NAT 下不可达，urlopen 30 秒超时把结构化列推断静默降级，
    画像 columns 永远为空。修复后走 in-process 网关 ``head`` + ``read_range``
    分块读取（内部端点 / 降级本地文件系统均可用）。
    """

    class _FakeObjectStorage:
        """head/read_range 的内存实现，模拟 in-process 网关通道。

        刻意不提供 ``ensure_dir``：生产环境的对象句柄（``_ObjectStorageApi``）
        没有该方法，临时目录必须来自文件句柄（``_StorageApi.ensure_dir``），
        取错句柄会直接 AttributeError。
        """

        def __init__(self, data: bytes, *, missing: bool = False, short_read: bool = False) -> None:
            """记录对象数据并配置缺失/短读行为。"""
            self._data = data
            self._missing = missing
            self._short_read = short_read
            self.range_calls: list[tuple[int, int]] = []

        def head(self, key):
            """返回对象大小；缺失模式返回 None。"""
            from types import SimpleNamespace

            if self._missing:
                return None
            return SimpleNamespace(size_bytes=len(self._data))

        def read_range(self, key, *, offset, length):
            """返回对象区间内容；短读模式下非首块返回空。"""
            self.range_calls.append((offset, length))
            if self._short_read and offset > 0:
                return b''
            return self._data[offset:offset + length]

    class _FakeFileStorage:
        """ensure_dir 的内存实现（插件数据目录子区）。"""

        def ensure_dir(self, dirname: str = '') -> str:
            """返回临时目录路径（模拟插件数据目录子区）。"""
            import tempfile as _tempfile

            return _tempfile.mkdtemp(prefix='fake-plugin-tmp-')

    @staticmethod
    def _bind(monkeypatch, data: bytes, *, missing: bool = False, short_read: bool = False):
        """绑定假插件与两个存储句柄，返回假对象存储实例。"""
        from types import SimpleNamespace

        import backend.services.dataset as dataset_mod
        gov = _gov()
        storage = TestCasDownload._FakeObjectStorage(data, missing=missing, short_read=short_read)
        file_storage = TestCasDownload._FakeFileStorage()
        monkeypatch.setattr(gov, '_get_plugin', lambda: SimpleNamespace(id='training-core'))
        monkeypatch.setattr(dataset_mod, '_sdk_storage', lambda plugin: storage)
        monkeypatch.setattr(dataset_mod, '_sdk_file_storage', lambda plugin: file_storage)
        return storage

    def test_download_streams_object_in_chunks(self, monkeypatch):
        """多块流式下载内容完整，块边界与声明块大小一致。"""
        gov = _gov()
        data = b'hello-cas-object-123'
        storage = self._bind(monkeypatch, data)
        monkeypatch.setattr(gov, 'CAS_DOWNLOAD_CHUNK_BYTES', 8)
        path = gov._download_file_by_blob_hash('v1', 'f' * 64, 'json')
        assert path is not None
        try:
            with open(path, 'rb') as handle:
                assert handle.read() == data
        finally:
            import os as _os

            _os.unlink(path)
        assert storage.range_calls == [(0, 8), (8, 8), (16, 4)]

    def test_download_missing_object_returns_none(self, monkeypatch):
        """CAS 对象不存在时返回 None（降级空画像），不抛异常。"""
        gov = _gov()
        self._bind(monkeypatch, b'x', missing=True)
        assert gov._download_file_by_blob_hash('v1', 'f' * 64, 'json') is None

    def test_download_short_read_returns_none_and_cleans_up(self, monkeypatch):
        """读取不完整时返回 None 并清理临时文件，不留残留。"""
        import os as _os
        import tempfile as _tempfile

        gov = _gov()
        # 4 字节块：10 字节对象需 3 次读，第 2 次（offset>0）返回空 → 短读
        self._bind(monkeypatch, b'0123456789', short_read=True)
        monkeypatch.setattr(gov, 'CAS_DOWNLOAD_CHUNK_BYTES', 4)
        created: list[str] = []
        original_mkstemp = _tempfile.mkstemp

        def _mkstemp(*args, **kwargs):
            """透传 mkstemp 并记录创建的临时文件路径。"""
            fd, path = original_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        monkeypatch.setattr(_tempfile, 'mkstemp', _mkstemp)
        assert gov._download_file_by_blob_hash('v1', 'f' * 64, 'json') is None
        assert created, '应已创建临时文件'
        for path in created:
            assert not _os.path.exists(path), f'临时文件未清理: {path}'


class TestColumnInference:
    """结构化列推断的健壮性回归。

    历史缺陷：元数据 JSON（如 dataset_info.json 的 files 数组字段）经
    ``pd.read_json(lines=True)`` 解析后含 list 值列，``nunique()`` 抛
    ``TypeError: unhashable type: 'list'``，把整版画像的列推断打断成
    空 columns + completed 假象。修复后复合值列降级为基础信息。
    """

    def test_unhashable_columns_degrade_to_basic_info(self):
        """list 值列降级为 unhashable_values，不中断其他列统计。"""
        import json as _json
        import os as _os
        import tempfile as _tempfile

        gov = _gov()
        payload = {
            'dataset': 'a21',
            'files': ['images/a.png', 'images/b.png'],
            'size': 2,
        }
        fd, path = _tempfile.mkstemp(suffix='.json')
        try:
            with open(fd, 'w') as handle:
                _json.dump(payload, handle)
            columns = gov._infer_columns_from_file(path, 'json')
        finally:
            _os.unlink(path)
        by_name = {col['name']: col for col in columns}
        assert set(by_name) == {'dataset', 'files', 'size'}
        # 复合值列：基础信息保留，统计字段缺失并显式标记
        assert by_name['files']['unhashable_values'] is True
        assert 'unique_count' not in by_name['files']
        assert 'top_values' not in by_name['files']
        # 普通列不受影响
        assert by_name['size']['unique_count'] == 1
        assert by_name['size']['min'] == 2.0
        assert by_name['size']['max'] == 2.0
        assert 'unhashable_values' not in by_name['dataset']


class TestQualityRule:
    """质量规则 CRUD 测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_rule(self):
        """验证创建质量规则默认启用且字段一致。"""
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
        """验证质量规则列表返回数据集全部规则。"""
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
        """验证同数据集重名规则被 Conflict 拒绝。"""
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
        """验证未知规则类型被 ValidationError 拒绝。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().create_quality_rule(
                F.actor(3001), dataset_id=str(version.dataset_id),
                name='bad', rule_type='unknown_type',
            )

    @pytest.mark.django_db(transaction=True)
    def test_update_rule(self):
        """验证更新规则严重级别与启用状态。"""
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
        """验证删除规则后列表为空。"""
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
        """验证删除规则时派生检查结果被原子清理。"""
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
        """验证删除未知规则返回 NotFound。"""
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().delete_quality_rule(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_delete_denied(self):
        """验证跨项目删除质量规则被 IDOR 拒绝。"""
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
        """验证质量检查 handler 依据规则生成结果。"""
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
        """验证空载荷质量检查 handler 跳过且计数为零。"""
        result = _gov().dataset_quality_check_handler({})
        assert result['checked'] == 0
        assert result['skipped'] is True

    @pytest.mark.django_db(transaction=True)
    def test_quality_check_passes(self):
        """验证满足规则的版本质量检查通过。"""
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
        """验证无法满足的规则质量检查失败。"""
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
        """验证跨项目读取质量检查结果被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().list_quality_results(F.actor(3002), str(version_a.id))


class TestSlice:
    """数据切片测试。"""

    @pytest.mark.django_db(transaction=True)
    def test_create_slice(self):
        """验证创建切片记录过滤表达式与内容哈希。"""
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
        """验证切片列表返回版本全部切片。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_slice(F.actor(3001), str(version.id), name='s1')
        _gov().create_slice(F.actor(3001), str(version.id), name='s2')
        slices = _gov().list_slices(F.actor(3001), str(version.id))
        assert len(slices) == 2

    @pytest.mark.django_db(transaction=True)
    def test_duplicate_slice_name(self):
        """验证同版本重名切片被 Conflict 拒绝。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        _gov().create_slice(F.actor(3001), str(version.id), name='dup')
        with pytest.raises(_exc().Conflict):
            _gov().create_slice(F.actor(3001), str(version.id), name='dup')

    @pytest.mark.django_db(transaction=True)
    def test_delete_slice(self):
        """验证删除切片后列表为空。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        sl = _gov().create_slice(F.actor(3001), str(version.id), name='to_del')
        result = _gov().delete_slice(F.actor(3001), str(sl['id']))
        assert result['deleted'] is True
        assert len(_gov().list_slices(F.actor(3001), str(version.id))) == 0

    @pytest.mark.django_db(transaction=True)
    def test_delete_slice_not_found(self):
        """验证删除未知切片返回 NotFound。"""
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().delete_slice(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_create_slice_empty_name(self):
        """验证空切片名被 ValidationError 拒绝。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        with pytest.raises(_exc().ValidationError):
            _gov().create_slice(F.actor(3001), str(version.id), name='')

    @pytest.mark.django_db(transaction=True)
    def test_idor_slice_denied(self):
        """验证跨项目创建切片被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        project_b = _make_project(3002)
        version_a = _make_dataset_version(project_a.id)
        with pytest.raises(_exc().IDORError):
            _gov().create_slice(F.actor(3002), str(version_a.id), name='cross')

    @pytest.mark.django_db(transaction=True)
    def test_idor_delete_slice_denied(self):
        """验证跨项目删除切片被 IDOR 拒绝。"""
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
        """验证无血缘时项目血缘图返回空节点与空边。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        # 无血缘时返回空图
        graph = _gov().get_lineage_graph(F.actor(3001), str(project.id))
        assert len(graph['nodes']) == 0
        assert len(graph['edges']) == 0

    @pytest.mark.django_db(transaction=True)
    def test_get_dataset_lineage_empty(self):
        """验证无血缘时数据集血缘仅含自身节点。"""
        project = _make_project()
        version = _make_dataset_version(project.id)
        graph = _gov().get_dataset_lineage(F.actor(3001), str(version.id))
        assert len(graph['nodes']) == 1  # 只有自身节点
        assert graph['nodes'][0]['type'] == 'dataset_version'

    @pytest.mark.django_db(transaction=True)
    def test_get_model_lineage_not_found(self):
        """验证未知模型版本血缘返回 NotFound。"""
        import uuid
        with pytest.raises(_exc().NotFound):
            _gov().get_model_lineage(F.actor(3001), str(uuid.uuid4()))

    @pytest.mark.django_db(transaction=True)
    def test_idor_lineage_graph_denied(self):
        """验证跨项目读取血缘图被 IDOR 拒绝。"""
        project_a = _make_project(3001)
        with pytest.raises(_exc().IDORError):
            _gov().get_lineage_graph(F.actor(3002), str(project_a.id))

    @pytest.mark.django_db(transaction=True)
    def test_idor_dataset_lineage_denied(self):
        """验证跨项目读取数据集血缘被 IDOR 拒绝。"""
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

    @pytest.mark.django_db(transaction=True)
    def test_get_lineage_graph_source_depth_bfs(self):
        """项目图指定源节点时按 depth 双向 BFS 展开（E41：原先只取起始点直接相邻边且 depth 被忽略）。"""
        import uuid as uuid_mod
        project = _make_project()
        version = _make_dataset_version(project.id)
        TrackingRun = F.get_model('TrackingRun')
        run = TrackingRun.objects.create(
            id=uuid_mod.uuid4(), project_id=project.id,
            experiment_id=uuid_mod.uuid4(), name='r-bfs',
            status='finished', source='sdk', framework='pytorch',
            created_by_user_id=3001, offline_resume_key=None,
        )
        TID = F.get_model('TrackingInputDataset')
        TID.objects.create(
            id=uuid_mod.uuid4(), run_id=run.id, project_id=project.id,
            experiment_id=run.experiment_id, dataset_version_id=version.id, role='train',
        )
        TrainingArtifact = F.get_model('TrainingArtifact')
        artifact = TrainingArtifact.objects.create(
            id=uuid_mod.uuid4(), version=0, project_id=project.id,
            experiment_id=run.experiment_id, job_id=uuid_mod.uuid4(),
            artifact_type='model', name='best-bfs.pt',
            object_key='plugin/training-core/artifacts/bfs/best.pt',
            size_bytes=10, sha256='c' * 64, content_type='application/octet-stream',
            source='job_output', metadata_json={}, created_by_user_id=3001,
            created_by_plugin='training-core', deleted=False,
        )
        TAR = F.get_model('TrackingArtifactRef')
        TAR.objects.create(
            id=uuid_mod.uuid4(), run_id=run.id, project_id=project.id,
            experiment_id=run.experiment_id, artifact_id=artifact.id,
            kind='model', logical_path='output/best.pt', metadata_json={},
        )
        RegisteredModel = F.get_model('RegisteredModel')
        RegisteredModelVersion = F.get_model('RegisteredModelVersion')
        rm = RegisteredModel.objects.create(
            id=uuid_mod.uuid4(), project_id=project.id, name='model-bfs',
            owner_user_id=3001, visibility='project', archived=False,
        )
        rmv = RegisteredModelVersion.objects.create(
            id=uuid_mod.uuid4(), registered_model_id=rm.id, version=1,
            project_id=project.id, source_run_id=run.id, source_artifact_id=artifact.id,
            status='approved', stage='dev', created_by_user_id=3001,
        )
        _gov().materialize_lineage_handler({'project_id': str(project.id)})
        actor = F.actor(3001)

        g1 = _gov().get_lineage_graph(
            actor, str(project.id),
            source_type='dataset_version', source_id=str(version.id), depth=1,
        )
        assert len(g1['edges']) == 1
        assert g1['edges'][0]['edge_type'] == 'consumed_by'
        assert {n['type'] for n in g1['nodes']} == {'dataset_version', 'tracking_run'}

        g10 = _gov().get_lineage_graph(
            actor, str(project.id),
            source_type='dataset_version', source_id=str(version.id), depth=10,
        )
        assert len(g10['edges']) == 4
        assert len(g10['nodes']) == 4
        assert {n['type'] for n in g10['nodes']} == {
            'dataset_version', 'tracking_run', 'training_artifact', 'registered_model_version',
        }

        g_model = _gov().get_lineage_graph(
            actor, str(project.id),
            source_type='registered_model_version', source_id=str(rmv.id), depth=1,
        )
        # 模型版本的上游邻域：run→model_version 与 artifact→model_version（registered_from）
        assert len(g_model['edges']) == 2
        assert all(e['edge_type'] == 'registered_from' for e in g_model['edges'])
        assert {n['type'] for n in g_model['nodes']} == {
            'registered_model_version', 'tracking_run', 'training_artifact',
        }

        # 无源节点时返回项目全图，depth 仅回显
        full = _gov().get_lineage_graph(actor, str(project.id), depth=1)
        assert len(full['edges']) == 4
        assert full['depth'] == 1
