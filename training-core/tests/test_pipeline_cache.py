"""流水线缓存测试。

测试缓存键计算、查找、保存、失效等行为。
"""
import pytest

from training_core_test_factories import actor, bind_declared_worker_plugin, get_model, make_project, make_completed_cache_source


@pytest.fixture(autouse=True)
def declared_pipeline_data(monkeypatch):
    bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPipelineCacheKey:
    """缓存键计算测试。"""

    def test_cache_key_is_deterministic(self):
        """相同输入应产生相同缓存键。"""
        from backend.services.pipeline import compute_cache_key

        key1 = compute_cache_key('train', {'entrypoint': 'train.py'}, ['s3://a', 's3://b'])
        key2 = compute_cache_key('train', {'entrypoint': 'train.py'}, ['s3://a', 's3://b'])
        assert key1 == key2

    def test_cache_key_differs_by_step_key(self):
        """不同 step_key 应产生不同缓存键。"""
        from backend.services.pipeline import compute_cache_key

        key1 = compute_cache_key('train', {'entrypoint': 'train.py'}, [])
        key2 = compute_cache_key('evaluate', {'entrypoint': 'train.py'}, [])
        assert key1 != key2

    def test_cache_key_differs_by_job_spec(self):
        """不同 job_spec 应产生不同缓存键。"""
        from backend.services.pipeline import compute_cache_key

        key1 = compute_cache_key('train', {'entrypoint': 'train.py'}, [])
        key2 = compute_cache_key('train', {'entrypoint': 'eval.py'}, [])
        assert key1 != key2

    def test_cache_key_differs_by_input_artifacts(self):
        """不同输入 artifact URI 应产生不同缓存键。"""
        from backend.services.pipeline import compute_cache_key

        key1 = compute_cache_key('train', {}, ['s3://a'])
        key2 = compute_cache_key('train', {}, ['s3://b'])
        assert key1 != key2

    def test_cache_key_input_order_invariant(self):
        """输入 artifact 顺序不影响缓存键。"""
        from backend.services.pipeline import compute_cache_key

        key1 = compute_cache_key('train', {}, ['s3://a', 's3://b'])
        key2 = compute_cache_key('train', {}, ['s3://b', 's3://a'])
        assert key1 == key2

    def test_cache_key_is_md5_length(self):
        """缓存键应为 32 字符 MD5 哈希。"""
        from backend.services.pipeline import compute_cache_key

        key = compute_cache_key('train', {}, [])
        assert len(key) == 32
        assert all(c in '0123456789abcdef' for c in key)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPipelineCacheLookupSave:
    """缓存查找与保存测试。"""

    def _setup_pipeline(self, user_id=1):
        """创建项目和流水线用于测试。"""
        from backend.services.pipeline import create_pipeline

        project = make_project(owner_user_id=user_id)
        result = create_pipeline(
            user_id,
            project_id=str(project.id),
            name='cache-test-pipeline',
            steps=[{'step_key': 'train', 'name': '训练'}],
        )
        return project, result['pipeline_id']

    def test_save_and_lookup_cache(self):
        """保存缓存后应能查找到。"""
        from backend.services.pipeline import (
            compute_cache_key, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {'ep': 'train.py'}, [])

        result = lookup_cache(pipeline_id, 'train', cache_key)
        assert result is None

        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
            artifact_uri='s3://bucket/artifact.pt',
            cache_value={'metric': 0.95},
        )

        result = lookup_cache(pipeline_id, 'train', cache_key)
        assert result is not None
        assert result['artifact_uri'] == 's3://bucket/artifact.pt'
        assert result['cache_value'] == {'metric': 0.95}

    def test_save_rejects_missing_or_foreign_source_without_writing_cache(self):
        from uuid import uuid4
        from backend.exceptions import Conflict
        from backend.services.pipeline import compute_cache_key, lookup_cache, save_cache_entry

        project, pipeline_id = self._setup_pipeline()
        foreign = make_completed_cache_source(make_project(owner_user_id=2))
        cache_key = compute_cache_key('train', {}, [])
        for job_id in (str(uuid4()), str(foreign.id)):
            with pytest.raises(Conflict, match='来源任务不存在'):
                save_cache_entry(pipeline_id=pipeline_id, project_id=str(project.id),
                                 step_key='train', cache_key=cache_key, job_id=job_id)
            assert lookup_cache(pipeline_id, 'train', cache_key) is None

    def test_lookup_cache_miss_on_wrong_key(self):
        """错误缓存键应未命中。"""
        from backend.services.pipeline import (
            compute_cache_key, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {'ep': 'train.py'}, [])
        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
        )

        wrong_key = compute_cache_key('evaluate', {'ep': 'eval.py'}, [])
        assert lookup_cache(pipeline_id, 'train', wrong_key) is None

    def test_lookup_cache_miss_on_wrong_step_key(self):
        """错误 step_key 应未命中。"""
        from backend.services.pipeline import (
            compute_cache_key, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {}, [])
        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
        )

        assert lookup_cache(pipeline_id, 'evaluate', cache_key) is None

    def test_lookup_cache_expired(self):
        """过期缓存应未命中。"""
        from backend.services.pipeline import (
            compute_cache_key, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {}, [])

        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
            expires_in_seconds=-1,  # 已过期
        )

        assert lookup_cache(pipeline_id, 'train', cache_key) is None

    def test_invalidate_cache_by_step(self):
        """按 step_key 失效缓存。"""
        from backend.services.pipeline import (
            compute_cache_key, invalidate_cache, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {}, [])
        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
        )

        result = invalidate_cache(pipeline_id=pipeline_id, step_key='train')
        assert result['invalidated_count'] == 1
        assert lookup_cache(pipeline_id, 'train', cache_key) is None

    def test_invalidate_cache_all(self):
        """失效整个流水线缓存。"""
        from backend.services.pipeline import (
            compute_cache_key, invalidate_cache, lookup_cache, save_cache_entry,
        )

        project, pipeline_id = self._setup_pipeline()
        cache_key = compute_cache_key('train', {}, [])
        save_cache_entry(
            pipeline_id=pipeline_id,
            project_id=str(project.id),
            step_key='train',
            cache_key=cache_key,
            job_id=str(make_completed_cache_source(project).id),
        )

        result = invalidate_cache(pipeline_id=pipeline_id)
        assert result['invalidated_count'] >= 1
        assert lookup_cache(pipeline_id, 'train', cache_key) is None

    def test_invalidate_cache_empty(self):
        """对无缓存的流水线失效返回 0。"""
        from backend.services.pipeline import invalidate_cache

        project, pipeline_id = self._setup_pipeline()
        result = invalidate_cache(pipeline_id=pipeline_id)
        assert result['invalidated_count'] == 0
