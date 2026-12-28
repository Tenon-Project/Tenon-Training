"""在全新验收数据库中建立专属账户、节点和沙箱插件。"""
from __future__ import annotations
from src.tests.plugin_modules import resolve_plugin_dir

import json
import os
from pathlib import Path
import secrets
import re

from disposable_stack import docker, private_write, read_state, network_for


def require_quiescent_stack() -> None:
    """确认当前为独立验收环境且 Panel/Worker/Scheduler 均已停止。

    Raises:
        RuntimeError: 环境不符、缺少状态目录、数据库归属不一致或
            本轮核心服务仍在运行时。
    """
    if (os.environ.get('TRAINING_E2E_DISPOSABLE') != '1'
            or os.environ.get('DJANGO_SETTINGS_MODULE') != 'disposable_settings'):
        raise RuntimeError('插件授权同步仅允许独立验收环境')
    directory = os.environ.get('TRAINING_E2E_STATE_DIRECTORY')
    if not directory:
        raise RuntimeError('缺少独立验收状态目录')
    state = read_state(Path(directory) / 'state.json')
    owner = state['owner']
    if docker('inspect', '--format', '{{index .Config.Labels "tenon.training.acceptance"}}',
            owner + '-postgres') != owner:
        raise RuntimeError('验收数据库归属不一致')
    running = docker('ps', '--filter', 'label=tenon.training.acceptance=' + owner,
        '--format', '{{.Names}}').splitlines()
    if set(running) & {owner + '-' + role for role in ('panel', 'worker', 'scheduler')}:
        raise RuntimeError('请先停止本轮 Panel、Worker 和 Scheduler，再同步插件授权')


def enable_plugin(plugin_id: str) -> None:
    """在静默栈前提下同步清单到数据库并加载启用指定插件。

    Args:
        plugin_id: 待启用的插件 ID。

    Raises:
        RuntimeError: 前置条件不满足或插件最终未加载时。
    """
    require_quiescent_stack()
    from src.apps.plugin.core.manager import PermissionNotApprovedError, plugin_manager
    from src.apps.plugin.permissions import get_manifest_approval_ids

    directory = resolve_plugin_dir(plugin_id)
    manifest = plugin_manager._loader.load_manifest(str(directory))
    record = plugin_manager._sync_manifest_to_db(manifest, plugin_id, sandbox_disabled=False)
    record.approved_permissions = get_manifest_approval_ids(manifest)
    record.status = 'enabled'
    record.sandbox_confirmed = True
    record.save(update_fields=['approved_permissions', 'status', 'sandbox_confirmed', 'updated_at'])
    try:
        result = plugin_manager.load_plugin(plugin_id)
    except PermissionNotApprovedError as error:
        record.refresh_from_db()
        approvals = get_manifest_approval_ids(record.manifest)
        if not set(error.unapproved).issubset(approvals):
            raise
        record.approved_permissions = approvals
        record.status = 'enabled'
        record.save(update_fields=['approved_permissions', 'status', 'updated_at'])
        result = plugin_manager.load_plugin(plugin_id)
    if result is None:
        raise RuntimeError('验收插件未加载：' + plugin_id)


def finish_http_accounts(directory: Path, accounts: dict[str, object]) -> None:
    """校验待完成回执，允许写入后响应丢失时原子恢复。"""
    completed = directory / 'http-accounts.complete'
    if completed.exists() or completed.is_symlink():
        if (completed.is_symlink() or not completed.is_file() or completed.stat().st_mode & 0o077
                or json.loads(completed.read_text()) != accounts):
            raise RuntimeError('HTTP 完成回执与本轮账号不一致')
    else:
        private_write(completed, json.dumps(accounts))
    completed.replace(directory / 'http-accounts.json')


def prepare_http_accounts() -> None:
    """为独立栈增加异人审批账号与只读成员，不重置已有身份。"""
    if os.environ.get('TRAINING_E2E_DISPOSABLE') != '1':
        raise RuntimeError('拒绝对非临时数据库建立 HTTP 验收身份')
    import django
    django.setup()
    from django.conf import settings
    network = network_for(Path(os.environ['TRAINING_E2E_STATE_DIRECTORY']) / 'state.json')
    if (settings.SETTINGS_MODULE != 'disposable_settings'
            or settings.DATABASES['default']['NAME'] != 'training_acceptance'
            or settings.DATABASES['default']['HOST'] != network.bind_host
            or int(settings.DATABASES['default']['PORT']) != network.database_port):
        raise RuntimeError('HTTP 身份只能建立在独立验收数据库')
    from django.db import transaction
    from src.apps.install.services.seed import seed_admin_user
    from src.apps.permission_manager.models import PermissionCode, PermissionGroup, GroupPermissionNode, UserGroupMembership
    from src.apps.user_manager.models import User
    from src.util.passwordUtils import verify_password
    directory = Path(os.environ['TRAINING_E2E_STATE_DIRECTORY'])
    state = read_state(directory / 'state.json')
    receipt, pending = directory / 'http-accounts.json', directory / 'http-accounts.new'
    if receipt.exists():
        raise RuntimeError('HTTP 验收身份已经建立，禁止覆盖')
    base_path = directory / 'accounts.json'
    if base_path.is_symlink() or base_path.stat().st_mode & 0o077:
        raise RuntimeError('验收账号必须为私有文件')
    base = json.loads(base_path.read_text())
    prefix = 'ta-' + state['owner'].rsplit('-', 1)[1] + '-'
    if set(base) != {'admin', 'member', 'noperm'} or any(base[role]['username'] != prefix + role for role in base):
        raise RuntimeError('原有账号不属于本轮验收')
    if pending.exists() or pending.is_symlink():
        if pending.is_symlink() or not pending.is_file() or pending.stat().st_mode & 0o077:
            raise RuntimeError('HTTP 待确认账号必须为私有文件')
        intent = json.loads(pending.read_text())
        if (type(intent) is not dict or intent.get('owner') != state['owner']
                or type(intent.get('accounts')) is not dict or set(intent['accounts']) != {*base, 'apiadmin'}
                or any(intent['accounts'][role] != base[role] for role in base)):
            raise RuntimeError('HTTP 待确认账号与本轮意图不符')
    else:
        intent = {'owner': state['owner'], 'accounts': {**base,
            'apiadmin': {'username': prefix + 'apiadmin', 'password': secrets.token_urlsafe(32)}}}
        private_write(pending, json.dumps(intent))
    accounts = intent['accounts']
    admin = accounts['apiadmin']
    if (type(admin) is not dict or set(admin) != {'username', 'password'} or admin['username'] != prefix + 'apiadmin'
            or type(admin['password']) is not str or re.fullmatch(r'[A-Za-z0-9_-]{43}', admin['password']) is None):
        raise RuntimeError('HTTP 管理员意图无效')
    with transaction.atomic():
        existing = User.objects.filter(userName=admin['username']).first()
        if existing is not None and not verify_password(existing.password, admin['password'], existing.passwordSalt):
            raise RuntimeError('既有 HTTP 管理员与本轮意图不符')
        user = seed_admin_user(username=admin['username'], raw_password=admin['password'],
            real_name='HTTP独立验收管理员', email=admin['username'] + '@example.test',
            is_new_user=False, sync_permissions=True).user
        member = User.objects.get(pk=base['member']['id'], userName=base['member']['username'])
        role, _created = PermissionGroup.objects.get_or_create(key=state['owner'] + '-http-read',
            defaults={'name': state['owner'] + '-HTTP只读', 'disable': False})
        permission = PermissionCode.objects.get(code='plugin.training-core.project.read', active=True)
        GroupPermissionNode.objects.get_or_create(
            group=role,
            node=permission.code,
            defaults={'value': True},
        )
        UserGroupMembership.objects.get_or_create(user=member, group=role)
    accounts['apiadmin'] = {**admin, 'id': user.id}
    finish_http_accounts(directory, accounts)
    pending.unlink()
    print('独立 HTTP 四身份已建立，原有账户未更改')


def main() -> None:
    """命令行入口：在全新验收库建立账户、证书绑定节点、存储账户与插件。"""
    if os.environ.get('TRAINING_E2E_DISPOSABLE') != '1':
        raise RuntimeError('拒绝对非临时数据库写入验收数据')
    directory = Path(os.environ['TRAINING_E2E_STATE_DIRECTORY'])
    state = read_state(directory / 'state.json')
    if (directory / 'accounts.json').exists() or (directory / 'node.json').exists():
        raise RuntimeError('验收身份已经建立，禁止覆盖')
    import django
    django.setup()
    from django.db import transaction
    from src.apps.install.api.install_state import mark_system_installed
    from src.apps.install.services.seed import seed_admin_user
    from src.apps.install.services.system_sync import sync_system_state
    from src.apps.node_manager.models import Node
    from src.apps.node_manager.services.node_lifecycle import (
        CreateNodeCommand,
        NodeLifecycleService,
        UpdateNodeCommand,
    )
    from src.apps.setting.models import Settings
    from src.apps.user_manager.models import User
    from src.util.passwordUtils import encrypt_password

    if (User.objects.exclude(userName='migration_system').exclude(userName='admin', isNewUser=True).exists()
            or Node.objects.exists()):
        raise RuntimeError('验收初始化要求全新数据库')
    sync_system_state()
    accounts = {}
    with transaction.atomic():
        User.objects.all().update(disable=True)
        for role in ('admin', 'member', 'noperm'):
            username = 'ta-' + state['owner'].rsplit('-', 1)[1] + '-' + role
            password = secrets.token_urlsafe(24)
            if role == 'admin':
                user = seed_admin_user(username=username, raw_password=password, real_name='训练验收管理员',
                    email=username + '@example.test', is_new_user=False, sync_permissions=True).user
            else:
                hashed, salt = encrypt_password(password)
                user = User.objects.create(userName=username, realName='训练验收-' + role,
                    email=username + '@example.test', password=hashed, passwordSalt=salt, isNewUser=False)
            accounts[role] = {'id': user.id, 'username': username, 'password': password}
        Settings.objects.update_or_create(key='plugin.hot_reload_enabled', defaults={'value': 'False'})
    mark_system_installed()
    administrator = User.objects.get(pk=accounts['admin']['id'])
    node = NodeLifecycleService.create_node(CreateNodeCommand(name=state['owner'], description='临时训练验收',
        tags=[], group_id=None, auth_enable=False, auth_method=None, auth_value=None,
        tls_client_cert_sha256=state['node_fingerprint']), creator=administrator,
        server_host=f'https://{state["address"]}:{network_for(directory / "state.json").node_tls_port}')
    from disposable_node import ensure_spiffe_node_certificate
    node_fingerprint = ensure_spiffe_node_certificate(directory / 'tls', node.node_uuid)
    if node_fingerprint != state['node_fingerprint']:
        NodeLifecycleService.update_node(UpdateNodeCommand(
            node_uuid=node.node_uuid,
            name=None,
            description=None,
            group_id=None,
            group_provided=False,
            tags=None,
            auth_enable=None,
            auth_method=None,
            auth_value=None,
            tls_client_cert_sha256=node_fingerprint,
        ), actor_id=administrator.id)
    private_write(directory / 'accounts.json', json.dumps(accounts))
    private_write(directory / 'node.json', json.dumps({'uuid': node.node_uuid, 'name': node.node_name, 'token': node.token}))

    storage_environment = os.environ.copy()
    storage_environment.update({
        'RUSTFS_URL': f'http://{network_for(directory / "state.json").container_host}:{network_for(directory / "state.json").storage_port}',
        'RUSTFS_ACCESS_KEY': state['s3_root_user'],
        'RUSTFS_SECRET_KEY': state['s3_root_password'],
        'TRAINING_ACCESS_KEY': state['s3_user'],
        'TRAINING_SECRET_KEY': state['s3_password'],
    })
    storage_script = '''
rc alias set training "$RUSTFS_URL" "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY" >/dev/null
if ! rc admin user info training "$TRAINING_ACCESS_KEY" >/dev/null 2>&1; then
    rc admin user add training "$TRAINING_ACCESS_KEY" "$TRAINING_SECRET_KEY" >/dev/null
fi
rc admin policy attach training readwrite --user "$TRAINING_ACCESS_KEY" >/dev/null
rc bucket create --ignore-existing training/training-acceptance >/dev/null
'''
    docker(
        'run', '--rm', '--pull=never',
        '--env', 'RUSTFS_URL', '--env', 'RUSTFS_ACCESS_KEY', '--env', 'RUSTFS_SECRET_KEY',
        '--env', 'TRAINING_ACCESS_KEY', '--env', 'TRAINING_SECRET_KEY',
        '--entrypoint', '/bin/sh', state['images']['mc'], '-ec', storage_script,
        environment=storage_environment,
    )
    for plugin_id in ('training-core', 'training-scheduler', 'training-runner-docker', 'training-runner-venv', 'training-cvat'):
        enable_plugin(plugin_id)
    print('独立验收身份、证书绑定节点、存储账户及五个沙箱插件已建立')


if __name__ == '__main__':
    main()
