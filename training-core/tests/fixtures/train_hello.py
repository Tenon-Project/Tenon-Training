#!/usr/bin/env python3
"""训练联调用的最小空壳程序。

这个脚本刻意做成“足够像真实训练”的形式：
- 每秒输出日志，方便验证 runner 的日志采集与刷盘
- 顺手写出一个 checkpoint 文件，方便后续恢复/产物管理联调
- 正常退出，方便验证调度派发与资源回收闭环

它不依赖任何第三方库，适合被 venv runner 直接执行。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    """按 TRAIN_DURATION 逐步打印损失日志，最后写出检查点文件并返回 0。"""
    duration = int(os.environ.get("TRAIN_DURATION", "10"))
    checkpoint_file = os.environ.get("CHECKPOINT_FILE", "checkpoints/checkpoint.json")
    job_id = os.environ.get("SM_TRAINING_JOB_ID", "")

    print(f"[train_hello] start job_id={job_id} duration={duration}s", flush=True)
    print(f"[train_hello] cwd={Path.cwd()}", flush=True)

    for step in range(1, duration + 1):
        loss = 0.5 / (step + 0.1)
        print(f"[train_hello] step={step}/{duration} loss={loss:.4f}", flush=True)
        if step % 3 == 0:
            print(f"[train_hello] warning: step={step} gradient_norm_high", file=sys.stderr, flush=True)
        time.sleep(1)

    checkpoint_path = Path(checkpoint_file)
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_payload = {
        "job_id": job_id,
        "duration": duration,
        "final_step": duration,
        "status": "completed",
    }
    checkpoint_path.write_text(json.dumps(checkpoint_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[train_hello] checkpoint_written={checkpoint_path}", flush=True)
    print("[train_hello] done", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
