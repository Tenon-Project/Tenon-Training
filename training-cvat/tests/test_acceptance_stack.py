"""临时 CVAT 栈的资源归属及源码完整性。"""
import importlib.util
from pathlib import Path
import subprocess
import sys
import json

import pytest

_path = Path(__file__).parent / 'e2e/acceptance_stack.py'
_spec = importlib.util.spec_from_file_location('cvat_acceptance_stack', _path)
stack_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = stack_module
_spec.loader.exec_module(stack_module)


def test_source_validation_rejects_untracked_changes(tmp_path, monkeypatch):
    """验证源码出现未提交改动时校验失败，干净源码可通过。"""
    for arguments in (['init'], ['-c', 'user.name=Acceptance', '-c', 'user.email=acceptance@example.test', 'commit', '--allow-empty', '-m', 'fixture']):
        subprocess.run(['git', '-C', str(tmp_path), *arguments], check=True, capture_output=True)
    commit = subprocess.run(['git', '-C', str(tmp_path), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(stack_module, '_EXPECTED_SOURCE', commit)
    stack = stack_module.CvatStack('training-cvat-audit-123456abcdef', tmp_path, 18480, 'db', 'clickhouse')
    stack.validate()
    (tmp_path / 'docker-compose.yml').write_text('services: {}')
    with pytest.raises(ValueError, match='未提交或未跟踪'):
        stack.validate()


def test_cleanup_does_not_depend_on_source_and_filters_exact_project(tmp_path, monkeypatch):
    """验证清理不依赖源码存在，且 docker 过滤条件精确匹配本项目标识。"""
    calls = []
    def run(command, **kwargs):
        """记录命令调用并按需返回容器列表。"""
        calls.append(command)
        output = 'owned-container\n' if command[1:3] == ['ps', '-aq'] else ''
        return subprocess.CompletedProcess(command, 0, stdout=output)
    monkeypatch.setattr(stack_module.subprocess, 'run', run)
    stack = stack_module.CvatStack('training-cvat-audit-123456abcdef', tmp_path / 'gone', 18480, 'db', 'clickhouse')
    stack.cleanup()
    queries = [call for call in calls if '--filter' in call]
    assert len(queries) == 3
    assert all(call[-1] == 'label=com.docker.compose.project=training-cvat-audit-123456abcdef' for call in queries)
    assert ['docker', 'rm', '--force', 'owned-container'] in calls


def test_foreign_resource_identity_cannot_be_cleaned(tmp_path):
    """验证非本项目资源标识被拒绝清理，避免误删他人栈。"""
    stack = stack_module.CvatStack('production', tmp_path, 18480, 'db', 'clickhouse')
    with pytest.raises(ValueError, match='资源标识'):
        stack.cleanup()


def test_account_response_loss_preserves_same_private_creation_intent(tmp_path, monkeypatch):
    """验证响应丢失后重试沿用同一口令与待建意图，且权限文件不落世界可读。"""
    stack = stack_module.CvatStack('training-cvat-audit-123456abcdef', tmp_path, 18480, 'db', 'clickhouse')
    monkeypatch.setattr(stack_module.CvatStack, 'validate', lambda _self: None)
    passwords = []
    def run(command, **kwargs):
        """模拟 inspect 返回项目名，并让首次 exec 超时以复现响应丢失。"""
        if command[1] == 'inspect':
            return subprocess.CompletedProcess(command, 0, stdout=stack.project)
        assert command[1] == 'exec'
        password = kwargs['env']['DJANGO_SUPERUSER_PASSWORD']
        assert password not in repr(command)
        passwords.append(password)
        if len(passwords) == 1:
            raise subprocess.TimeoutExpired(command, 60)
        return subprocess.CompletedProcess(command, 0, stdout='')
    monkeypatch.setattr(stack_module.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='未确认'):
        stack.create_account(tmp_path / 'state.json')
    assert (tmp_path / 'account.new').stat().st_mode & 0o077 == 0
    assert not (tmp_path / 'account.json').exists()
    stack.create_account(tmp_path / 'state.json')
    account = json.loads((tmp_path / 'account.json').read_text())
    assert passwords == [account['password'], account['password']]
    assert account['project'] == stack.project and not (tmp_path / 'account.new').exists()
    with pytest.raises(RuntimeError, match='禁止覆盖'):
        stack.create_account(tmp_path / 'state.json')


def test_account_rejects_foreign_pending_intent_without_execution(tmp_path, monkeypatch):
    """验证归属他人的待建意图被拒绝，且不执行任何创建命令。"""
    stack = stack_module.CvatStack('training-cvat-audit-123456abcdef', tmp_path, 18480, 'db', 'clickhouse')
    monkeypatch.setattr(stack_module.CvatStack, 'validate', lambda _self: None)
    pending = tmp_path / 'account.new'
    pending.write_text(json.dumps({'project': 'other', 'username': 'training_acceptance', 'password': 'a' * 43}))
    pending.chmod(0o600)
    calls = []
    def run(command, **kwargs):
        """记录全部命令调用，用于断言只发生了 inspect 探测。"""
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=stack.project)
    monkeypatch.setattr(stack_module.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='不属于'):
        stack.create_account(tmp_path / 'state.json')
    assert all(command[1] == 'inspect' for command in calls)
