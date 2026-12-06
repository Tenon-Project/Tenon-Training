import json
import os
import secrets
from pathlib import Path

import django

STATE = Path(__file__).with_name('p12_read_scope_20261016.json.local')


def main():
    django.setup()
    from django.db import transaction
    from src.apps.user_manager.models import User
    from src.apps.permission_manager.models import PermissionGroup, PermissionCode, GroupPermissionNode, UserGroupMembership
    from src.util.passwordUtils import encrypt_password

    if STATE.exists():
        state = json.loads(STATE.read_text())
        for kind in ('reader', 'noperm'):
            assert User.objects.filter(id=state[kind]['id'], userName=state[kind]['username']).exists()
        print(json.dumps({'reader': state['reader']['id'], 'noperm': state['noperm']['id'], 'role': state['role_id']}))
        return
    mark = secrets.token_hex(3)
    state = {'project_id': 'a932d74e-9376-4aba-8e59-7d6eccf14f89', 'experiment_id': 'b2f79506-1dac-47cf-8f89-faa8c0824f5f'}
    with transaction.atomic():
        role = PermissionGroup.objects.create(key='uiux-p12-tracking-1016-' + mark, name='UI验收 P12 Tracking只读')
        tracking_permission = PermissionCode.objects.get(code='plugin.training-core.tracking.read')
        GroupPermissionNode.objects.create(group=role, node=tracking_permission.code)
        for kind in ('reader', 'noperm'):
            password = secrets.token_urlsafe(24) + 'Aa1!'
            hashed, salt = encrypt_password(password)
            user = User.objects.create(userName='uiux_p12_' + kind + '_1016_' + mark, realName='UI验收 P12 ' + kind, password=hashed, passwordSalt=salt, isNewUser=False)
            if kind == 'reader':
                UserGroupMembership.objects.create(user=user, group=role)
            state[kind] = {'id': user.id, 'username': user.userName, 'password': password}
        state['role_id'] = role.id
    with os.fdopen(os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        json.dump(state, stream, indent=2)
    print(json.dumps({'reader': state['reader']['id'], 'noperm': state['noperm']['id'], 'role': state['role_id']}))


if __name__ == '__main__':
    main()
