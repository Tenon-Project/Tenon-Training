"""失败归因分类契约。

``classify_failure`` 决定用户看到的建议方向：``infrastructure`` 提示换节点/
换镜像，``user_code`` 提示改训练脚本。归因错的代价是用户在南辕北辙的地方
排查（实测把「镜像 CUDA 编译目标不含该卡算力」报成用户代码问题）。

纯函数，无需数据库。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


def _classify(**kwargs):
    """按给定的任务状态与失败信息调用失败归因分类。

    Args:
        **kwargs: 传给 classify_failure 的关键字参数。

    Returns:
        str: 归因分类结果，取值为 infrastructure 或 user_code。
    """
    from backend.services.auto_retry import classify_failure

    return classify_failure(**kwargs)


@pytest.mark.parametrize(
    "reason",
    (
        # 真实 P4 上跑 cu132 镜像时的原始报错。CC 6.1 < 镜像最低 7.5。
        "torch.AcceleratorError: CUDA error: no kernel image is available "
        "for execution on the device",
        "cudaErrorNoKernelImageForDevice",
        # TensorFlow 对同一问题的报错形态不同，不含 no kernel image。
        "Ignoring visible gpu device (device: 0) with Cuda compute capability 6.1. "
        "The minimum required Cuda capability is 7.5.",
        "RuntimeError: CUDA driver version is insufficient for CUDA runtime version",
        "OSError: libcuda.so.1: cannot open shared object file",
        "nvcc fatal: Unsupported gpu architecture 'compute_61'",
    ),
)
def test_cuda_runtime_mismatch_is_infrastructure(reason: str) -> None:
    """CUDA 编译目标/驱动不匹配必须归为基础设施问题，而非用户代码。"""
    assert _classify(state="failed", failure_reason=reason, exit_code=1) == "infrastructure"


def test_traceback_without_cuda_marker_is_still_user_code() -> None:
    """回归：普通 traceback 不能被新的基础设施 marker 误伤。"""
    reason = (
        "Traceback (most recent call last):\n"
        '  File "train.py", line 12, in <module>\n'
        "NameError: name 'foo' is not defined"
    )
    assert _classify(state="failed", failure_reason=reason, exit_code=1) == "user_code"


def test_exit_code_only_is_user_code() -> None:
    """没有可用原因时按退出码兜底，保持原有行为。"""
    assert _classify(state="failed", failure_reason="", exit_code=1) == "user_code"


def test_node_offline_still_infrastructure() -> None:
    """回归：既有基础设施 marker 不受影响。"""
    assert _classify(state="failed", failure_reason="node offline") == "infrastructure"


@pytest.mark.parametrize(
    "reason",
    (
        "torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB",
        "ValueError: batch size 4096 is too large; CUDA out of memory",
    ),
)
def test_cuda_oom_is_user_code_not_infrastructure(reason: str) -> None:
    """显存耗尽归用户代码，不能判基础设施。

    CUDA OOM 绝大多数是 batch size / 模型规模的选择问题。判成
    infrastructure 会触发自动重试换节点——同样的任务在新节点上照样 OOM，
    形成重试风暴，并给出「换镜像/换节点」这种无效建议。
    """
    assert _classify(state="failed", failure_reason=reason, exit_code=1) == "user_code"
