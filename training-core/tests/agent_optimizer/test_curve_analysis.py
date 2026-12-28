"""训练曲线分析服务的正向与反向测试。"""

from unittest.mock import MagicMock

import pytest

from backend.agent_optimizer.services.curve_analysis import (
    AnalysisResult,
    _compute_moving_average,
    _detect_diverging,
    _detect_no_convergence,
    _detect_overfitting,
    _detect_underfitting,
    _find_best_step,
    analyze_training_curves,
    configure_analysis,
    reset_analysis,
)


class TestMovingAverage:
    """移动平均计算测试。"""

    def test_short_sequence_returns_values(self):
        """验证序列长度小于窗口时原样返回。"""
        result = _compute_moving_average([1.0, 2.0], window=5)
        assert result == [1.0, 2.0]

    def test_full_window(self):
        """验证满窗口时正确计算滑动平均。"""
        result = _compute_moving_average([1.0, 2.0, 3.0, 4.0, 5.0], window=3)
        assert len(result) == 5
        # 索引 0：窗口内仅 1 个值，avg(1.0) = 1.0
        # 索引 2：满窗口 avg(1.0, 2.0, 3.0) = 2.0
        # 索引 4：avg(3.0, 4.0, 5.0) = 4.0
        assert result[2] == pytest.approx(2.0)
        assert result[4] == pytest.approx(4.0)


class TestDetectOverfitting:
    """过拟合检测测试。"""

    def test_overfitting_detected(self):
        """验证训练损失下降而验证损失上升时识别为过拟合。"""
        train = [1.0] * 10 + [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05]
        val = [1.0] * 10 + [0.9, 0.95, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7]
        assert _detect_overfitting(train, val) is True

    def test_no_overfitting_both_decreasing(self):
        """验证两者均下降时不判为过拟合。"""
        train = [1.0] * 10 + [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05]
        val = [1.0] * 10 + [0.9, 0.85, 0.8, 0.75, 0.7, 0.65, 0.6, 0.55, 0.5, 0.45]
        assert _detect_overfitting(train, val) is False

    def test_insufficient_data(self):
        """验证数据不足时不误判。"""
        assert _detect_overfitting([1.0, 2.0], [1.0, 2.0]) is False


class TestDetectUnderfitting:
    """欠拟合检测测试。"""

    def test_underfitting_detected(self):
        """验证两条损失均高位徘徊时识别为欠拟合。"""
        train = [0.9, 0.89, 0.91, 0.88, 0.9, 0.89, 0.9, 0.88, 0.89, 0.9]
        val = [0.95, 0.94, 0.96, 0.93, 0.95, 0.94, 0.95, 0.93, 0.94, 0.95]
        assert _detect_underfitting(train, val, threshold=0.5) is True

    def test_no_underfitting_losses_decreasing(self):
        """验证损失持续下降时不判为欠拟合。"""
        train = [2.0, 1.8, 1.5, 1.2, 0.8, 0.5, 0.3, 0.2, 0.1, 0.05]
        val = [2.1, 1.9, 1.6, 1.3, 0.9, 0.6, 0.4, 0.3, 0.2, 0.1]
        assert _detect_underfitting(train, val, threshold=0.5) is False

    def test_insufficient_data(self):
        """验证数据不足时不误判。"""
        assert _detect_underfitting([0.8], [0.8]) is False


class TestDetectNoConvergence:
    """不收敛检测测试。"""

    def test_oscillating_detected(self):
        """验证高方差振荡序列被识别为不收敛。"""
        values = [1.0, 5.0, 1.0, 5.0, 1.0, 5.0, 1.0, 5.0, 1.0, 5.0,
                  1.0, 5.0, 1.0, 5.0, 1.0, 5.0, 1.0, 5.0, 1.0, 5.0]
        assert _detect_no_convergence(values) is True

    def test_flat_detected(self):
        """验证近乎持平的损失曲线被识别为不收敛。"""
        values = [0.5001, 0.5002, 0.4999, 0.5000, 0.5001,
                  0.5000, 0.4999, 0.5001, 0.5000, 0.5000,
                  0.5001, 0.5000, 0.4999, 0.5000, 0.5001,
                  0.5000, 0.4999, 0.5001, 0.5000, 0.5000]
        assert _detect_no_convergence(values) is True

    def test_converging_not_detected(self):
        """验证稳定下降序列不判为不收敛。"""
        values = [float(100 - i) for i in range(20)]
        assert _detect_no_convergence(values) is False

    def test_insufficient_data(self):
        """验证数据不足时不误判。"""
        assert _detect_no_convergence([1.0, 2.0]) is False


class TestDetectDiverging:
    """发散检测测试。"""

    def test_nan_detected(self):
        """验证出现 NaN 时判定为发散。"""
        assert _detect_diverging([1.0, 2.0, 3.0, float('nan'), 5.0]) is True

    def test_inf_detected(self):
        """验证出现无穷值时判定为发散。"""
        assert _detect_diverging([1.0, 2.0, 3.0, float('inf'), 5.0]) is True

    def test_diverging_loss(self):
        """验证后期损失远大于早期时判定为发散。"""
        values = [0.1, 0.2, 0.3, 0.4, 0.5, 10.0, 20.0, 30.0, 40.0, 50.0]
        assert _detect_diverging(values) is True

    def test_not_diverging(self):
        """验证正常下降序列不判为发散。"""
        values = [1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1]
        assert _detect_diverging(values) is False

    def test_insufficient_data(self):
        """验证数据不足时不误判。"""
        assert _detect_diverging([1.0, 2.0]) is False


class TestFindBestStep:
    """最优步长查找测试。"""

    def test_loss_metric_finds_minimum(self):
        """验证 loss 指标取最小值对应的步长。"""
        steps = [1, 2, 3, 4, 5]
        values = [1.0, 0.5, 0.1, 0.3, 0.6]
        best_step, best_val = _find_best_step(values, 'loss', steps)
        assert best_step == 3
        assert best_val == pytest.approx(0.1)

    def test_accuracy_metric_finds_maximum(self):
        """验证 accuracy 指标取最大值对应的步长。"""
        steps = [1, 2, 3, 4, 5]
        values = [0.5, 0.7, 0.9, 0.85, 0.8]
        best_step, best_val = _find_best_step(values, 'accuracy', steps)
        assert best_step == 3
        assert best_val == pytest.approx(0.9)

    def test_empty_values(self):
        """验证空序列返回 None。"""
        best_step, best_val = _find_best_step([], 'loss', [])
        assert best_step is None
        assert best_val is None


def _make_metrics_response(values, steps=None):
    """构造与 training-core 返回结构一致的指标响应。"""
    if steps is None:
        steps = list(range(1, len(values) + 1))
    return {
        'metrics': [
            {'step': s, 'value': v}
            for s, v in zip(steps, values)
        ]
    }


class TestAnalyzeTrainingCurves:
    """训练曲线综合分析测试。"""

    @pytest.fixture(autouse=True)
    def _setup_seam(self):
        self._mock_call = MagicMock()
        configure_analysis(call_training_core=self._mock_call)
        yield
        reset_analysis()

    def test_missing_job_id(self):
        """验证缺少 job_id 时返回明确错误。"""
        result = analyze_training_curves({})
        assert 'error' in result
        assert result['error'] == 'job_id is required'

    def test_no_metrics_returns_insufficient_data(self):
        """验证无指标数据时返回 insufficient_data 状态。"""
        self._mock_call.return_value = {'metrics': []}
        result = analyze_training_curves({'job_id': 'j1'})
        assert result['convergence_status'] == 'insufficient_data'
        assert result['total_steps'] == 0

    def test_diverging_detected(self):
        """验证早期损失小、后期巨大的序列被识别为发散。"""
        values = [0.1, 0.2, 0.3, 0.4, 0.5, 10.0, 20.0, 30.0, 40.0, 50.0]
        self._mock_call.return_value = _make_metrics_response(values)
        # 第二次调用（验证集指标）返回空
        self._mock_call.side_effect = [
            _make_metrics_response(values),
            {'metrics': []},
        ]
        result = analyze_training_curves({'job_id': 'j1', 'metric_name': 'loss'})
        assert 'diverging' in result['issues']
        assert result['convergence_status'] == 'diverging'

    def test_overfitting_detected(self):
        """验证训练/验证曲线分离时识别为过拟合并给出结论。"""
        train_values = [1.0] * 10 + [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05]
        val_values = [1.0] * 10 + [0.9, 0.95, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7]
        self._mock_call.side_effect = [
            _make_metrics_response(train_values),
            _make_metrics_response(val_values),
        ]
        result = analyze_training_curves({'job_id': 'j1', 'metric_name': 'train_loss'})
        assert 'overfitting' in result['issues']
        assert result['convergence_status'] == 'overfitting'

    def test_converging_no_issues(self):
        """验证损失收敛到稳定低值时无问题项。"""
        values = [0.1 - i * 0.0001 for i in range(30)]
        self._mock_call.side_effect = [
            _make_metrics_response(values),
            {'metrics': []},
        ]
        result = analyze_training_curves({'job_id': 'j1', 'metric_name': 'loss'})
        assert result['convergence_status'] == 'converging'
        assert len(result['issues']) == 0

    def test_best_step_found_for_loss(self):
        """验证能定位 loss 最优步长及对应指标值。"""
        values = [1.0, 0.5, 0.1, 0.3, 0.6]
        self._mock_call.side_effect = [
            _make_metrics_response(values),
            {'metrics': []},
        ]
        result = analyze_training_curves({'job_id': 'j1', 'metric_name': 'loss'})
        assert result['best_step'] == 3
        assert result['best_metric_value'] == pytest.approx(0.1)

    def test_actor_context_forwarded_to_metric_queries(self):
        """验证 actor_context 被转发到两次指标查询。"""
        actor = {'user_id': 7, 'is_superuser': False}
        self._mock_call.side_effect = [
            _make_metrics_response([1.0, 0.5, 0.2]),
            {'metrics': []},
        ]

        analyze_training_curves({
            'job_id': 'j1',
            'metric_name': 'loss',
            'actor_context': actor,
        })

        # 身份载荷会被收敛为纯身份字段（内容相同），因此比较值而非对象引用。
        assert self._mock_call.call_args_list[0].kwargs['actor_context'] == actor
        assert self._mock_call.call_args_list[1].kwargs['actor_context'] == actor

    def test_actor_context_drops_local_policy_keys(self):
        """上游富 actor 的本地策略键必须剥离，否则下游判为非法身份。"""
        rich = {
            'user_id': 7,
            'is_superuser': False,
            'allowed_tools': ['training.analyze_curves'],
            'permission_codes': ['training.job.read'],
        }
        self._mock_call.side_effect = [
            _make_metrics_response([1.0, 0.5, 0.2]),
            {'metrics': []},
        ]

        analyze_training_curves({
            'job_id': 'j1',
            'metric_name': 'loss',
            'actor_context': rich,
        })

        for call in self._mock_call.call_args_list:
            forwarded = call.kwargs['actor_context']
            assert set(forwarded) <= {
                'user_id', 'username', 'is_superuser', 'service_caller_plugin_id',
            }
            assert forwarded['user_id'] == 7

    def test_metrics_fetch_failure(self):
        """验证指标获取失败时返回包含原因的错误。"""
        self._mock_call.side_effect = RuntimeError("core down")
        result = analyze_training_curves({'job_id': 'j1'})
        assert 'error' in result
        assert 'core down' in result['error']

    def test_configure_and_reset_seam(self):
        """验证 configure_analysis 注入接缝且 reset_analysis 可恢复默认。"""
        custom = MagicMock(return_value={'metrics': []})
        configure_analysis(call_training_core=custom)
        analyze_training_curves({'job_id': 'j1'})
        custom.assert_called_once()

        reset_analysis()
        # reset 后默认接缝被恢复；无真实 plugin_manager 时难以进一步断言，此处仅确认不崩溃
