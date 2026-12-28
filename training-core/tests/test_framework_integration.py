"""框架自动追踪集成测试。

验证 PyTorch / YOLO / RLlib 框架适配器通过 SDK client 的 transport 回调
将指标真实写入后端 TrackingRun / TrackingMetricSample / TrackingParam 模型。

测试链路：
  框架适配器 callback -> SDK TrackingClient.log_metric/flush -> transport 回调
  -> backend tracking.ingest_batch_with_token -> TrackingMetricSample 行

与 test_tracking_sdk.py 的区别：
  - test_tracking_sdk.py 使用 mock transport 仅验证 payload 格式（单元测试）
  - 本文件使用真实后端 service 函数作为 transport，验证数据持久化（集成测试）
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from typing import Mapping

import pytest

# SDK 源码目录：测试需要直接导入未打包的 tenon_training 包，故显式插入模块搜索路径。
SDK_SRC = Path(__file__).resolve().parents[1] / 'sdk' / 'src'
if str(SDK_SRC) not in sys.path:
    sys.path.insert(0, str(SDK_SRC))


@pytest.fixture(autouse=True)
def _declared_submission_plugin(monkeypatch):
    """绑定已声明的 worker 插件，为提交与追踪服务提供数据网关上下文。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        已绑定 SDK 上下文的插件对象。
    """
    import training_core_test_factories as F

    return F.bind_declared_worker_plugin(monkeypatch)

@pytest.fixture
def tracking_setup():
    """创建项目、实验、环境预设并提交真实 TrainingJob。"""
    from backend.services import tracking as tracking_service
    from backend.services.submission import SubmissionService
    import training_core_test_factories as F

    F.make_user_pool(user_id=301, total='100')
    project = F.make_project(owner_user_id=301, pool_total='100')
    exp = F.make_experiment(project_id=project.id, created_by_id=301)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=301)

    spec = F.make_job_spec(
        project_id=project.id,
        experiment_id=exp.id,
        env_version_id=env.id,
    )
    result = SubmissionService.submit(F.actor(301), spec)
    TrainingJob = F.get_model('TrainingJob')
    job = TrainingJob.objects.get(id=result.job_id)

    # 创建 TrackingRun 并签发 token
    started = tracking_service.start_run(
        F.actor(301),
        str(project.id),
        str(exp.id),
        job_id=str(job.id),
        name='integration-test-run',
        framework='',
        issue_token=True,
    )

    run_id = started['id']
    raw_token = started['tracking_token']['token']

    return {
        'project': project,
        'experiment': exp,
        'job': job,
        'run_id': run_id,
        'token': raw_token,
        'actor': F.actor(301),
    }


def _make_backend_transport(token: str, run_id: str):
    """构造一个直接调用后端 ingest_batch_with_token 的 transport 函数。

    该函数模拟 SDK -> HTTP -> 后端的完整链路，但跳过 HTTP 层直接调用 service。
    """
    from backend.services import tracking as tracking_service

    def transport(url: str, headers: Mapping[str, str], payload: Mapping[str, object]) -> Mapping[str, object]:
        """调用后端 ingest_batch_with_token 并返回结果。"""
        result = tracking_service.ingest_batch_with_token(
            token,
            batch_id=str(payload.get('batch_id', '')),
            run_id=str(payload.get('run_id') or run_id) if payload.get('run_id') else run_id,
            params=payload.get('params'),
            tags=payload.get('tags'),
            metrics=payload.get('metrics', ()),
            input_datasets=payload.get('input_datasets', ()),
            artifact_refs=payload.get('artifact_refs', ()),
            end_status=payload.get('end_status'),
        )
        return {'status': 1, 'data': result}

    return transport


def _make_client(token: str, run_id: str, project_id: str):
    """构造一个 SDK TrackingClient，其 transport 直接调用后端 service。"""
    from tenon_training.client import TrackingClient

    transport = _make_backend_transport(token, run_id)
    return TrackingClient(
        tracking_uri='http://test.local',
        run_id=run_id,
        project_id=project_id,
        tracking_token=token,
        transport=transport,
    )


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestPyTorchIntegration:
    """PyTorchTrainerCallback 集成测试：验证指标真实写入后端。"""

    def test_pytorch_callback_logs_metrics_to_backend(self, tracking_setup):
        """PyTorch callback 的 on_epoch_end 指标应写入 TrackingMetricSample。"""
        from tenon_training.frameworks import PyTorchTrainerCallback
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        callback = PyTorchTrainerCallback(client=client)

        # 模拟训练开始（model 位置参数用于推断 model_name/model_class）
        class _FakeModel:
            """仅供回调推断 model_name/model_class 的占位模型对象。"""
            pass
        callback.on_train_begin(_FakeModel(), epochs=10, lr=0.001, batch_size=32)
        client.flush(batch_id='pytorch-init')

        # 模拟 2 个 epoch
        callback.on_epoch_begin(0)
        callback.on_epoch_end(0, metrics={'loss': 0.5, 'accuracy': 0.8})
        client.flush(batch_id='pytorch-epoch-1')

        callback.on_epoch_begin(1)
        callback.on_epoch_end(1, metrics={'loss': 0.3, 'accuracy': 0.9})
        client.flush(batch_id='pytorch-epoch-2')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        TrackingParam = F.get_model('TrackingParam')
        TrackingTag = F.get_model('TrackingTag')

        run_id = tracking_setup['run_id']

        # 应有 4 个 metric sample（2 epoch x 2 metrics）
        metrics = TrackingMetricSample.objects.filter(run_id=run_id).order_by('step', 'name')
        assert metrics.count() == 4

        # 验证 step 1 的指标（value_decimal 是 Decimal 类型，需转 float 比较）
        step1_metrics = {m.name: float(m.value_decimal) for m in metrics.filter(step=1)}
        assert step1_metrics['loss'] == pytest.approx(0.5)
        assert step1_metrics['accuracy'] == pytest.approx(0.8)

        step2_metrics = {m.name: float(m.value_decimal) for m in metrics.filter(step=2)}
        assert step2_metrics['loss'] == pytest.approx(0.3)
        assert step2_metrics['accuracy'] == pytest.approx(0.9)

        params = {p.key: p.value_text for p in TrackingParam.objects.filter(run_id=run_id)}
        assert 'learning_rate' in params

        tags = {t.key: t.value_text for t in TrackingTag.objects.filter(run_id=run_id)}
        assert tags.get('framework') == 'pytorch'

    def test_pytorch_callback_source_is_framework_epoch(self, tracking_setup):
        """PyTorch epoch 指标的 source 应为 'framework_epoch'。"""
        from tenon_training.frameworks import PyTorchTrainerCallback
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        callback = PyTorchTrainerCallback(client=client)
        callback.on_train_begin(epochs=1)
        client.flush(batch_id='src-init')

        callback.on_epoch_begin(0)
        callback.on_epoch_end(0, metrics={'loss': 0.1})
        client.flush(batch_id='src-epoch-1')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        metric = TrackingMetricSample.objects.filter(
            run_id=tracking_setup['run_id'], name='loss',
        ).first()
        assert metric is not None
        assert metric.source == 'framework_epoch'


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestYoloIntegration:
    """YoloCallback 集成测试：验证指标真实写入后端。"""

    def test_yolo_callback_logs_epoch_metrics(self, tracking_setup):
        """YoloCallback 的 on_fit_epoch_end 指标应写入 TrackingMetricSample。"""
        from tenon_training.frameworks import YoloCallback
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        callback = YoloCallback(client=client)

        # 模拟 Ultralytics trainer 字典（参数从 args 属性读取）
        trainer = type('Trainer', (), {})()
        trainer.args = {
            'epochs': 5,
            'batch': 16,
            'imgsz': 640,
            'lr0': 0.01,
            'lrf': 0.1,
        }
        trainer.loss = {'box': 0.5, 'cls': 0.3, 'dfl': 0.2}
        trainer.metrics = {
            'mAP50': 0.75,
            'mAP50-95': 0.65,
            'precision': 0.8,
            'recall': 0.7,
        }
        trainer.tloss = 1.0

        callback.on_pretrain_start(trainer=trainer)
        client.flush(batch_id='yolo-init')

        callback.on_train_epoch_start(trainer=trainer)
        callback.on_fit_epoch_end(trainer=trainer)
        client.flush(batch_id='yolo-epoch-1')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        TrackingParam = F.get_model('TrackingParam')
        TrackingTag = F.get_model('TrackingTag')

        run_id = tracking_setup['run_id']
        metrics = TrackingMetricSample.objects.filter(run_id=run_id)
        assert metrics.count() >= 4  # 覆盖 mAP50、mAP50-95、precision、recall

        metric_names = {m.name for m in metrics}
        assert 'mAP50' in metric_names
        assert 'precision' in metric_names

        tags = {t.key: t.value_text for t in TrackingTag.objects.filter(run_id=run_id)}
        assert tags.get('framework') == 'yolo'

        params = {p.key: p.value_text for p in TrackingParam.objects.filter(run_id=run_id)}
        assert 'epochs' in params

    def test_yolo_log_parser_writes_metrics(self, tracking_setup):
        """YoloLogParser 解析 stdout 日志行并写入指标。"""
        from tenon_training.frameworks import YoloLogParser
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        parser = YoloLogParser(client=client)

        # 模拟 YOLO 训练日志行（解析器需 name:value 或 name=value 格式）
        log_lines = [
            'Epoch 1/50 box_loss: 0.4521 cls_loss: 0.3210 dfl_loss: 0.1234',
            'Epoch 2/50 box_loss: 0.3890 cls_loss: 0.2850 dfl_loss: 0.1100',
            'Validation mAP50: 0.7500 mAP50-95: 0.6500 precision: 0.8000 recall: 0.7000',
        ]
        for line in log_lines:
            parser.feed_line(line)

        client.flush(batch_id='yolo-parser-1')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        run_id = tracking_setup['run_id']
        metrics = TrackingMetricSample.objects.filter(run_id=run_id)

        # 应有解析出的指标（box_loss, cls_loss 等）
        assert metrics.count() > 0

        # source 应为 log_parser
        sources = {m.source for m in metrics}
        assert 'log_parser' in sources


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestRLLibIntegration:
    """RLLibCallbacks 集成测试：验证指标真实写入后端。"""

    def test_rllib_callback_logs_train_result(self, tracking_setup):
        """RLLibCallbacks 的 on_train_result 指标应写入 TrackingMetricSample。"""
        from tenon_training.frameworks import RLLibCallbacks
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        callback = RLLibCallbacks(client=client)

        # 模拟 RLlib train_result
        result = {
            'training_iteration': 1,
            'timesteps_total': 10000,
            'episode_reward_mean': 150.5,
            'episode_len_mean': 200,
            'policy_reward_mean': {'default': 150.5},
            'info': {'learner': {'default_policy': {'total_loss': 0.45}}},
        }

        callback.on_train_result(algorithm=None, result=result)
        client.flush(batch_id='rllib-iter-1')

        result2 = dict(result)
        result2['training_iteration'] = 2
        result2['timesteps_total'] = 20000
        result2['episode_reward_mean'] = 180.3
        callback.on_train_result(algorithm=None, result=result2)
        client.flush(batch_id='rllib-iter-2')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        run_id = tracking_setup['run_id']
        metrics = TrackingMetricSample.objects.filter(run_id=run_id)

        # 应有 episode_reward_mean 指标，分 2 步
        reward_metrics = metrics.filter(name='episode_reward_mean').order_by('step')
        assert reward_metrics.count() == 2
        assert reward_metrics[0].value_decimal == pytest.approx(Decimal('150.5'))
        assert reward_metrics[1].value_decimal == pytest.approx(Decimal('180.3'))

        # source 应为 framework
        sources = {m.source for m in metrics}
        assert 'framework' in sources


@pytest.mark.django_db(transaction=True, reset_sequences=True)
class TestFrameworkIdempotency:
    """框架适配器重复调用同一 batch 时的幂等性。"""

    def test_duplicate_batch_does_not_create_duplicates(self, tracking_setup):
        """同一 batch_id + 相同 payload 的重复提交不应创建重复指标行。"""
        import training_core_test_factories as F

        run_id = tracking_setup['run_id']
        token = tracking_setup['token']
        transport = _make_backend_transport(token, run_id)

        # 构造同一 payload，以同一 batch_id 提交两次
        payload = {
            'batch_id': 'idempotent-batch-1',
            'run_id': run_id,
            'metrics': [{'name': 'loss', 'value': 0.5, 'step': 1, 'source': 'framework'}],
        }
        transport('', {}, dict(payload))
        result = transport('', {}, dict(payload))

        # 第二次应返回 idempotency_replay=True
        assert result['data']['idempotency_replay'] is True

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        metrics = TrackingMetricSample.objects.filter(run_id=run_id, name='loss')
        assert metrics.count() == 1  # 不重复

    def test_different_batch_same_metric_different_step(self, tracking_setup):
        """不同 batch 中同一指标不同 step 应创建多条记录。"""
        from tenon_training.frameworks import PyTorchTrainerCallback
        import training_core_test_factories as F

        client = _make_client(
            tracking_setup['token'],
            tracking_setup['run_id'],
            str(tracking_setup['project'].id),
        )
        callback = PyTorchTrainerCallback(client=client)

        callback.on_epoch_begin(0)
        callback.on_epoch_end(0, metrics={'loss': 0.5})
        client.flush(batch_id='batch-a')

        callback.on_epoch_begin(1)
        callback.on_epoch_end(1, metrics={'loss': 0.3})
        client.flush(batch_id='batch-b')

        TrackingMetricSample = F.get_model('TrackingMetricSample')
        run_id = tracking_setup['run_id']
        metrics = TrackingMetricSample.objects.filter(run_id=run_id, name='loss').order_by('step')
        assert metrics.count() == 2
        assert metrics[0].step == 1  # step 等于 epoch 加 1
        assert metrics[1].step == 2
