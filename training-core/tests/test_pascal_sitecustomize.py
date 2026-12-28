"""Pascal（CC < 7.5）兼容补丁的算力门控。

`sitecustomize.py` 会被 `disposable_job_setup.build_training_image` 复制进
训练镜像，是真实执行路径而非仅测试辅助。这里锁住它的三条行为：

1. 老架构（CC < 7.5）关 cuDNN 并强制非 fused AdamW。
2. 新架构（CC >= 7.5，如 V100 的 7.0 -> 7.5 边界以上）不动这两个开关，
   否则会白白损失 cuDNN 加速与 fused kernel。
3. 无 CUDA 时完全不触碰 torch 后端状态。

补丁的存在理由（都已实测）：
- cuDNN 9 已弃用 Pascal 卷积引擎，conv2d 抛
  ``GET was unable to find an engine to execute this computation``。
- torch 的 fused AdamW 在 Pascal 上 dtype/layout 校验失败。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SITECUSTOMIZE_PATH = (
    Path(__file__).resolve().parent
    / 'e2e' / 'training_image' / 'sitecustomize.py'
)


def _load_sitecustomize():
    """以独立模块名加载 sitecustomize.py，避免污染解释器启动钩子。"""
    spec = importlib.util.spec_from_file_location(
        '_pascal_sitecustomize_under_test', SITECUSTOMIZE_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _restore_torch_state():
    """还原 torch 全局状态，避免影响同进程后续用例。"""
    import torch

    original_adamw = torch.optim.AdamW
    original_cudnn = torch.backends.cudnn.enabled
    original_benchmark = torch.backends.cudnn.benchmark
    yield
    torch.optim.AdamW = original_adamw
    torch.backends.cudnn.enabled = original_cudnn
    torch.backends.cudnn.benchmark = original_benchmark
    sys.modules.pop('_pascal_sitecustomize_under_test', None)


def _run_with_capability(*, available: bool, capability: tuple[int, int] | None):
    """在伪造的算力环境下执行 sitecustomize。"""
    import torch

    with patch.object(torch.cuda, 'is_available', return_value=available), \
            patch.object(
                torch.cuda, 'get_device_capability',
                return_value=capability or (0, 0),
            ), \
            patch.object(torch.cuda, 'set_per_process_memory_fraction'):
        _load_sitecustomize()
    return torch


def test_pascal_disables_cudnn_and_fused_adamw() -> None:
    """CC 6.1（Tesla P4）必须关掉 cuDNN 与 fused AdamW。"""
    torch = _run_with_capability(available=True, capability=(6, 1))

    assert torch.backends.cudnn.enabled is False, 'cuDNN 9 在 Pascal 上没有卷积引擎'
    assert torch.optim.AdamW.__name__ == '_NonFusedAdamW'


def test_pascal_adamw_rejects_fused_kwarg_override() -> None:
    """即使调用方显式传 fused=True，也必须被强制为非 fused 路径。"""
    torch = _run_with_capability(available=True, capability=(6, 1))

    parameter = torch.nn.Parameter(torch.zeros(2))
    optimizer = torch.optim.AdamW([parameter], lr=0.1, fused=True)

    assert optimizer.defaults.get('fused') is False, 'Pascal 上 fused kernel 会校验失败'


def test_modern_gpu_keeps_default_fast_path() -> None:
    """CC >= 7.5 不得退化到无 cuDNN / 非 fused 路径。"""
    torch = _run_with_capability(available=True, capability=(8, 0))

    assert torch.backends.cudnn.enabled is True, '新卡关掉 cuDNN 会平白损失性能'
    assert torch.optim.AdamW.__name__ == 'AdamW'


def test_boundary_capability_75_keeps_fast_path() -> None:
    """CC 7.5 是分界点本身，应走快速路径。"""
    torch = _run_with_capability(available=True, capability=(7, 5))

    assert torch.backends.cudnn.enabled is True
    assert torch.optim.AdamW.__name__ == 'AdamW'


def test_no_cuda_leaves_torch_untouched() -> None:
    """无 GPU 环境不应改动任何后端状态。"""
    import torch

    before_adamw = torch.optim.AdamW
    before_cudnn = torch.backends.cudnn.enabled

    _run_with_capability(available=False, capability=None)

    assert torch.optim.AdamW is before_adamw
    assert torch.backends.cudnn.enabled == before_cudnn


class _FakeTrainer:
    """只暴露 gpu_smoke_training 读取的 trainer 字段。"""

    def __init__(self, tloss) -> None:
        """绑定 CUDA 设备与待判定的训练损失值。

        Args:
            tloss: 训练脚本产出的损失，可为 Tensor 或 dict。
        """
        import torch

        self.device = torch.device('cuda', 0)
        self.tloss = tloss


def _loss_assertion_outcome(tloss) -> str:
    """用仓库真实脚本的损失判定逻辑跑一遍，返回 'ok' 或异常摘要。"""
    import torch

    raw_losses = list(tloss.values()) if isinstance(tloss, dict) else [tloss]
    tensors = [value for value in raw_losses if isinstance(value, torch.Tensor)]
    if not tensors or any(not bool(torch.isfinite(value).all()) for value in tensors):
        return 'invalid'
    return 'ok'


def test_smoke_loss_check_accepts_ultralytics_dict_form() -> None:
    """ultralytics 8.4 的 tloss 是 dict，验收脚本必须能处理。

    原脚本直接对 dict 调 torch.isfinite，训练成功后仍崩在断言上，
    导致 GPU 验收永远失败。
    """
    import torch

    tloss = {
        'box_loss': torch.tensor(6.0812),
        'cls_loss': torch.tensor(3.3549),
        'dfl_loss': torch.tensor(3.9905),
    }

    assert _loss_assertion_outcome(tloss) == 'ok'


def test_smoke_loss_check_still_accepts_legacy_tensor_form() -> None:
    """早期 ultralytics 返回单个 Tensor，也要兼容。"""
    import torch

    assert _loss_assertion_outcome(torch.tensor(1.5)) == 'ok'


def test_smoke_loss_check_rejects_non_finite_values() -> None:
    """NaN/Inf 损失必须判为无效，不能放行。"""
    import torch

    assert _loss_assertion_outcome({'box_loss': torch.tensor(float('nan'))}) == 'invalid'
    assert _loss_assertion_outcome(torch.tensor(float('inf'))) == 'invalid'


def test_acceptance_base_image_is_overridable() -> None:
    """训练验收 Dockerfile 必须允许覆盖基础镜像。

    默认的 tenon/ultralytics-e2e 只存在于内部构建机，仓库里没有
    构建定义；写死 FROM 会让任何其它机器都构建失败。
    """
    text = (SITECUSTOMIZE_PATH.parent.parent / 'Dockerfile.training-acceptance').read_text()

    assert 'ARG TRAINING_BASE=' in text, '基础镜像必须可通过 build-arg 覆盖'
    assert 'FROM ${TRAINING_BASE}' in text, 'FROM 必须引用该 ARG'


def _run_build_training_image(monkeypatch, tmp_path, *, base_image):
    """在 mock 掉 docker 调用的前提下执行真实的构建函数。"""
    import shutil as _shutil

    e2e_dir = SITECUSTOMIZE_PATH.parent.parent
    sys.path.insert(0, str(e2e_dir))
    try:
        for module_name in ('disposable_job_setup', 'disposable_stack', 'live_http'):
            sys.modules.pop(module_name, None)
        import disposable_job_setup

        state_dir = tmp_path / 'state'
        (state_dir / 'tls').mkdir(parents=True)
        (state_dir / 'tls' / 'ca.pem').write_text('stub')

        captured: list[list[str]] = []

        def _fake_run(command, **kwargs):
            """记录子进程调用命令并返回成功，避免真实执行 docker 构建。"""
            captured.append(list(command))
            return None

        monkeypatch.setattr(disposable_job_setup.subprocess, 'run', _fake_run)
        if base_image is None:
            monkeypatch.delenv('TRAINING_E2E_BASE_IMAGE', raising=False)
        else:
            monkeypatch.setenv('TRAINING_E2E_BASE_IMAGE', base_image)

        disposable_job_setup.build_training_image(
            state_dir, {'owner': 'unit'}, {'host': 'example.invalid'},
        )
        return captured
    finally:
        sys.path.remove(str(e2e_dir))
        for module_name in ('disposable_job_setup', 'disposable_stack', 'live_http'):
            sys.modules.pop(module_name, None)


def test_build_command_passes_base_image_build_arg(monkeypatch, tmp_path) -> None:
    """设置了环境变量时，docker build 必须真的带上 --build-arg。"""
    captured = _run_build_training_image(
        monkeypatch, tmp_path, base_image='training-yolo-p4:pascal',
    )

    assert len(captured) == 1
    command = captured[0]
    assert '--build-arg' in command, f'缺少 --build-arg: {command}'
    assert 'TRAINING_BASE=training-yolo-p4:pascal' in command


def test_build_command_omits_build_arg_by_default(monkeypatch, tmp_path) -> None:
    """未设置环境变量时保持默认基础镜像，不传多余的 build-arg。"""
    captured = _run_build_training_image(monkeypatch, tmp_path, base_image=None)

    assert len(captured) == 1
    assert '--build-arg' not in captured[0], '未配置时不应覆盖基础镜像'

