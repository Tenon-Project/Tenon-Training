"""在隔离容器中执行单批次真实 CUDA 检测训练。"""
from pathlib import Path
import argparse
import os
import shutil
import tempfile
import time

from PIL import Image
import torch
from ultralytics import YOLO


def main() -> None:
    """命令行入口：执行单批次 CUDA 训练冒烟，可选恢复探针模式。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--recovery-probe', action='store_true')
    parser.add_argument('--canary-env', default='TRAINING_ACCEPTANCE_CANARY')
    arguments = parser.parse_args()
    configuration = Path(os.environ['YOLO_CONFIG_DIR'])
    configuration.mkdir(parents=True, exist_ok=True)
    shutil.copyfile('/opt/acceptance/Arial.ttf', configuration / 'Arial.ttf')
    if not torch.cuda.is_available():
        raise RuntimeError('GPU 验收不能回退到 CPU')
    torch.cuda.set_per_process_memory_fraction(0.04, 0)
    torch.backends.cudnn.benchmark = False
    if arguments.recovery_probe:
        probe = torch.ones(8, device='cuda')
        if probe.sum().item() != 8:
            raise AssertionError('CUDA 恢复探针失败')
        print('CUDA_RECOVERY_READY', flush=True)
        time.sleep(90)
        canary = os.environ[arguments.canary_env]
        boundary = len(canary) // 2
        print('CANARY_AFTER_RESTART=' + canary[:boundary], end='', flush=True)
        time.sleep(8)
        print(canary[boundary:], flush=True)
    with tempfile.TemporaryDirectory(prefix='training-cuda-') as temporary:
        directory = Path(temporary)
        (directory / 'images').mkdir()
        (directory / 'labels').mkdir()
        Image.new('RGB', (64, 64), color=(30, 110, 170)).save(directory / 'images/sample.jpg')
        (directory / 'labels/sample.txt').write_text('0 0.5 0.5 0.5 0.5\n')
        data = directory / 'data.yaml'
        data.write_text(f'path: {directory}\ntrain: images\nval: images\nnames: [target]\n')
        model = YOLO('yolov8n.yaml')
        model.train(data=str(data), epochs=1, batch=1, imgsz=64, device=0,
            workers=0, amp=False, pretrained=False, plots=False, val=False,
            project=str(directory / 'runs'), name='batch', exist_ok=True,
            cache=False, mosaic=0, mixup=0, save=False, verbose=False)
        if model.trainer.device.type != 'cuda':
            raise AssertionError('训练未使用 CUDA')
        losses = model.trainer.tloss
        # ultralytics 8.4 起 tloss 是 dict（box_loss/cls_loss/dfl_loss），
        # 早期版本是单个 Tensor；两种形态都要校验，否则验收脚本会在
        # 训练已成功之后自己崩在断言上。
        raw_losses = list(losses.values()) if isinstance(losses, dict) else [losses]
        tensors = [value for value in raw_losses if isinstance(value, torch.Tensor)]
        if not tensors or any(not bool(torch.isfinite(value).all()) for value in tensors):
            raise AssertionError('训练未产生有效损失')
        print('CUDA_TRAINING_VERIFIED', {'device': str(model.trainer.device),
            'losses': {name: float(value) for name, value in
                       (losses.items() if isinstance(losses, dict) else [('loss', losses)])},
            'peak_allocated_bytes': torch.cuda.max_memory_allocated(0)}, flush=True)


if __name__ == '__main__':
    main()
