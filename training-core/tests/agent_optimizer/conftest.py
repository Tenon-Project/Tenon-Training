"""Agent 优化器子包测试的共享设置（原 training-agent-optimizer 测试套件）。

目录是训练核心测试树的一部分：父级 conftest 已把插件根与 tests 根注入
``sys.path``，``from backend.agent_optimizer...`` 可直接导入。这里只把自身
目录加入 ``sys.path``，便于套件内辅助模块互相导入。
"""
from __future__ import annotations

import sys
from pathlib import Path


TEST_ROOT = Path(__file__).resolve().parent
test_root_str = str(TEST_ROOT)
if test_root_str not in sys.path:
    sys.path.insert(0, test_root_str)
