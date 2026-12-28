"""限制临时训练进程使用的 CUDA 缓存。"""
import os
from pathlib import Path
import shutil

font = Path('/opt/acceptance/Arial.ttf')
if font.is_file():
    configuration = Path(os.environ.get('YOLO_CONFIG_DIR', '/tmp/yolo'))
    configuration.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(font, configuration / 'Arial.ttf')

import torch

if torch.cuda.is_available():
    torch.cuda.set_per_process_memory_fraction(0.04, 0)
    torch.backends.cudnn.benchmark = False
    # cuDNN 9 已弃用 Pascal（CC 6.1）的卷积引擎，conv2d 会抛
    # "GET was unable to find an engine to execute this computation"；
    # 同时 torch 的 fused AdamW 在该卡上 dtype/layout 校验失败。
    # 两者都按算力门控，CC >= 7.5 的卡保持默认快速路径。
    if torch.cuda.get_device_capability(0) < (7, 5):
        torch.backends.cudnn.enabled = False
        _OriginalAdamW = torch.optim.AdamW

        class _NonFusedAdamW(_OriginalAdamW):
            """强制非 fused 路径的 AdamW，规避老架构上的 kernel 校验失败。"""

            def __init__(self, *args, **kwargs):
                """强制 fused=False 后委托原始 AdamW 构造。"""

                kwargs['fused'] = False
                super().__init__(*args, **kwargs)

        torch.optim.AdamW = _NonFusedAdamW
