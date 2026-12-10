import json
import os
import socket
import subprocess
import time
import urllib.request
from uuid import uuid4

import pytest

from test_http_api import _seed_enabled_plugin, _token_with_permissions, _user


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(os.getenv('TRAINING_PLACEMENT_BROWSER') != '1', reason='需要本地 Chromium 和 Vite')
def test_cpu_and_distributed_placement_in_the_browser(request, settings):
    from src.apps.group.manager.models import NodeGroupMembership, Node_Group
    from src.apps.install.api.install_state import mark_system_installed
    from src.apps.node_manager.models import Node, Node_BaseInfo, NodeInventorySnapshot
    from src.apps.permission_manager.models import ResourceGrant
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.util.passwordUtils import encrypt_password

    settings.STATIC_URL = '/static/'
    settings.CHANNEL_LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
    live_server = request.getfixturevalue('live_server')
    _seed_enabled_plugin()
    mark_system_installed()
    username = 'placement-browser'
    password = uuid4().hex
    _token_with_permissions(username, ('node.view', *(
        f'plugin.training-core.{permission}' for permission in (
            'project.read', 'experiment.read', 'job.read', 'job.submit', 'dataset.read',
            'env.read', 'code.read', 'repo.read', 'secret.read', 'training.scheduler.capacity.read',
        )
    )))
    user = _user(username)
    user.password, user.passwordSalt = encrypt_password(password)
    user.isNewUser = False
    user.save()
    group = Node_Group.objects.create(name='Browser placement nodes')
    node = Node.objects.create(name='本机 CPU 验收节点', token_hash=uuid4().hex, token_salt=uuid4().hex)
    Node_BaseInfo.objects.create(node=node, online=True, processor_count=16, memory_total=64 * 1024**3)
    NodeInventorySnapshot.objects.create(
        node=node, request_id=uuid4(), content_sha256='a' * 64, inventory={'cpu': {'model': 'Acceptance CPU'}},
    )
    NodeGroupMembership.objects.create(node=node, group=group)
    ResourceGrant.objects.create(
        principal_type='user', principal_id=user.pk, scope_type='node_group',
        scope_id=str(group.id), effect='allow', permission_codes=['node.view'],
    )
    second = Node.objects.create(name='第二验收节点', token_hash=uuid4().hex, token_salt=uuid4().hex)
    Node_BaseInfo.objects.create(node=second, online=True, processor_count=16, memory_total=64 * 1024**3)
    NodeGroupMembership.objects.create(node=second, group=group)
    gpu_model = PluginModelRegistry.get('training-core', 'GpuDevice')
    for target, count in ((node, 1), (second, 2)):
        for index in range(count):
            gpu_model.objects.create(node_uuid=str(target.uuid), accelerator_id=f'gpu-{index}',
                                     vendor='nvidia', model='H100', accelerator_backend='cuda',
                                     state='online', total_memory_bytes=80 * 1024**3)

    def model(name):
        return PluginModelRegistry.get('training-core', name)

    project = model('Project').objects.create(
        name='训练资源验收项目', slug='browser-placement', owner_user_id=user.id,
        budget_source_user_id=user.id, created_by_id=user.id, pool_total_gpu_hours=100,
    )
    model('ProjectMember').objects.create(project_id=project.id, user_id=user.id, role='owner')
    model('UserResourcePool').objects.create(user_id=user.id, total_gpu_hours_per_month=100)
    experiment = model('Experiment').objects.create(project_id=project.id, name='CPU 规格验收', created_by_id=user.id)
    preset = model('EnvPreset').objects.create(project_id=project.id, name='Python Docker')
    model('EnvPresetVersion').objects.create(
        preset_id=preset.id, project_id=project.id, version=1, kind='docker',
        spec_json={'kind': 'docker', 'docker_image': 'python:3.13'}, created_by_id=user.id,
    )
    model('CodeSnapshot').objects.create(
        project_id=project.id, created_by_id=user.id, source_kind='upload', status='ready',
        content_hash='a' * 64, object_key='browser-placement/archive.zip', size_bytes=1,
    )
    with socket.socket() as address:
        address.bind(('127.0.0.1', 0))
        port = address.getsockname()[1]
    frontend = settings.BASE_DIR / 'web_develop'
    environment = {
        **os.environ, 'VITE_API_PROXY_TARGET': live_server.url,
        'PLACEMENT_BROWSER_FIXTURE': json.dumps({
            'username': username, 'password': password, 'experimentId': str(experiment.id),
            'nodeId': str(node.uuid), 'secondNodeId': str(second.uuid), 'base': f'http://127.0.0.1:{port}',
        }),
    }
    vite = subprocess.Popen(
        ['node', 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', str(port), '--strictPort'],
        cwd=frontend, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{port}/', timeout=1).close()
                break
            except OSError:
                assert vite.poll() is None
                time.sleep(0.25)
        else:
            pytest.fail('Vite startup timed out')
        result = subprocess.run(
            ['node', '--input-type=module', '-e', r"""
import { chromium, expect } from '@playwright/test'
import assert from 'node:assert/strict'
const fixture = JSON.parse(process.env.PLACEMENT_BROWSER_FIXTURE)
const browser = await chromium.launch()
const page = await browser.newPage({ locale: 'zh-CN', viewport: { width: 1440, height: 980 } })
page.setDefaultTimeout(60_000)
page.on('pageerror', error => console.log('pageerror', error.message))
page.on('console', message => {
  if (message.type() === 'error' || message.text().includes('[sfc-loader]')) {
    console.log('console', message.text().slice(0, 320))
  }
})
page.on('response', response => {
  if (response.request().resourceType() !== 'document' && response.status() >= 400) {
    console.log(response.status(), new URL(response.url()).pathname)
  }
})
try {
  await page.goto(fixture.base + '/login')
  await page.getByRole('textbox', { name: '账户', exact: true }).fill(fixture.username)
  await page.getByRole('textbox', { name: '密码', exact: true }).fill(fixture.password)
  const loginResponse = page.waitForResponse(response => response.url().endsWith('/api/auth/login') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  assert.equal((await loginResponse).status(), 200)
  await expect(page).not.toHaveURL(new RegExp('/login'))
  await page.goto(fixture.base + '/plugins/training-core/experiments/' + fixture.experimentId + '/jobs/submit')
  await expect(page.getByRole('heading', { name: '提交训练任务' })).toBeVisible({ timeout: 30_000 })
  await page.locator('[data-test="resource-kind-cpu"]').click({ timeout: 12000 })
  await page.getByLabel('vCPU', { exact: true }).fill('4')
  await page.getByLabel('内存', { exact: true }).fill('8')
  await page.getByText('指定节点', { exact: true }).click()
  await page.getByRole('radio', { name: '本机 CPU 验收节点' }).check()
  const summary = page.getByLabel('训练任务提交摘要')
  await expect(summary).toContainText('4 vCPU · 8 GiB')
  await expect(summary).toContainText('本机 CPU 验收节点')
  await expect(summary).not.toContainText('GPU')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('radio', { name: '本机 CPU 验收节点' })).toBeChecked()
  await page.setViewportSize({ width: 1440, height: 980 })
  const preset = page.getByLabel('环境预设', { exact: true })
  await preset.locator('xpath=ancestor::div[contains(@class,"v-field")][1]').click()
  await page.getByRole('option', { name: 'Python Docker' }).click()
  const request = page.waitForResponse(response => response.url().endsWith('/jobs/submit') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '提交任务', exact: true }).first().click()
  const response = await request
  assert.equal(response.status(), 201)
  assert.deepEqual(response.request().postDataJSON().node_constraint, {
    node_uuids: [fixture.nodeId], compute: { cpu_cores: 4, memory_gib: 8 },
  })
  await page.goto(fixture.base + '/plugins/training-core/experiments/' + fixture.experimentId + '/jobs/submit')
  await page.locator('[data-test="resource-kind-gpu"]').click()
  await page.getByText('指定节点', { exact: true }).click()
  await page.getByRole('checkbox', { name: '本机 CPU 验收节点' }).check()
  await page.getByRole('checkbox', { name: '第二验收节点' }).check()
  await page.getByLabel(/第二验收节点.*卡数/).selectOption('2')
  await preset.locator('xpath=ancestor::div[contains(@class,"v-field")][1]').click()
  await page.getByRole('option', { name: 'Python Docker' }).click()
  const gangRequest = page.waitForResponse(response => response.url().endsWith('/jobs/submit') && response.request().method() === 'POST')
  await page.getByRole('button', { name: '提交任务', exact: true }).first().click()
  const gangResponse = await gangRequest
  assert.equal(gangResponse.status(), 201)
  assert.deepEqual(gangResponse.request().postDataJSON().node_constraint.gpu_counts, {
    [fixture.nodeId]: 1, [fixture.secondNodeId]: 2,
  })
} finally {
  await browser.close()
}
"""], cwd=frontend, env=environment, capture_output=True, text=True, timeout=210,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        vite.terminate()
        vite.wait(timeout=10)
