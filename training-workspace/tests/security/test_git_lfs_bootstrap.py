"""IDE 启动时不预取大型 LFS 对象，也不在活动租约生效前递归子模块。"""
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace


def test_only_initial_git_bootstrap_defers_lfs_and_recursion(monkeypatch, tmp_path):
    """验证仅首次自举注入 LFS 跳过与禁止递归的子级配置，且不污染宿主环境变量。"""
    source = Path(__file__).resolve().parents[2] / "deploy/code-server/git_bootstrap.py"
    spec = importlib.util.spec_from_file_location("git_bootstrap_lfs_test", source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    seen = []
    monkeypatch.delenv("GIT_LFS_SKIP_SMUDGE", raising=False)
    monkeypatch.setattr(module.subprocess, "run", lambda args, **kwargs: seen.append((args, kwargs)) or SimpleNamespace(returncode=0))
    config = module.GitBootstrapConfig(root=tmp_path, remote="ssh://git@git.test:2222/team/main.git", branch="main", defer_lfs=True)
    module._run(config, "checkout", "-B", "main")
    assert seen[0][1]["env"]["GIT_LFS_SKIP_SMUDGE"] == "1"
    assert "submodule.recurse=false" in seen[0][0] and "fetch.recurseSubmodules=false" in seen[0][0]
    assert "GIT_LFS_SKIP_SMUDGE" not in os.environ
    module._run(module.replace(config, defer_lfs=False), "checkout", "-B", "main")
    assert "env" not in seen[1][1]
    assert "submodule.recurse=false" not in seen[1][0]
