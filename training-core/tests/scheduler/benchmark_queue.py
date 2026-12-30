from test_http_api import _model, _user, _token_with_permissions, _get, pytestmark, Client, uuid
from test_http_api import _http_api_setup, _runtime_plugin_apis
import cProfile
import pstats
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
import requests
import math

@pytest.mark.parametrize("mode", ("pages", "http"))
def test_queue_profile(monkeypatch, settings, request, mode):
    settings.MEDIA_URL = '/media/'
    settings.STATIC_URL = '/static/'
    live_server = request.getfixturevalue('live_server')
    from decimal import Decimal
    from django.utils import timezone

    scheduler_read = 'plugin.training-core.training.scheduler.read'
    job_read = 'plugin.training-core.job.read'
    member_token = _token_with_permissions('queue-link-member', (scheduler_read, job_read))
    member = _user('queue-link-member')
    project = _model('Project').objects.create(name='queue link', slug='queue-link-test', owner_user_id=member.id,
        budget_source_user_id=member.id, created_by_id=member.id)
    _model('ProjectMember').objects.create(project_id=project.id, user_id=member.id, role='owner')
    exp = _model('Experiment').objects.create(project_id=project.id, name='queue link', created_by_id=member.id)
    env = _model('EnvPreset').objects.create(project_id=project.id, name='queue link environment')
    version = _model('EnvPresetVersion').objects.create(preset_id=env.id, project_id=project.id, version=1,
        kind='docker', spec_json={'kind':'docker','docker_image':'python:3.13'}, created_by_id=member.id)
    job = _model('TrainingJob').objects.create(id=uuid.uuid4(), experiment_id=exp.id, project_id=project.id,
        submitted_by_user_id=member.id, state='queued', gpu_request_json={'kind':'gpu','count':1,'vendor':'nvidia','model':'Tesla P4','min_memory_gb':0},
        estimated_gpu_hours=Decimal('1'), reserved_gpu_hours=Decimal('1'), max_runtime_seconds=3600,
        env_preset_version_id=version.id, dataset_version_ids_json=[], entrypoint='train.py', args_json=[], env_vars_json={},
        repro_bundle_json={}, assigned_node_uuids_json=[], assigned_gpu_alloc_ids_json=[], state_changed_at=timezone.now(),
        idempotency_key=f'queue-link-{uuid.uuid4().hex}')
    _model('QueueEntry').objects.create(job_id=job.id, state=_model('QueueEntry').STATE_WAITING, priority=7)
    client = Client()

    def add_jobs(count):
        jobs = []
        for _ in range(count):
            other = type(job)(**{f.attname: f.value_from_object(job) for f in job._meta.concrete_fields})
            other.id = uuid.uuid4()
            other.idempotency_key = str(other.id)
            jobs.append(other)
        _model('TrainingJob').objects.bulk_create(jobs)
        _model('QueueEntry').objects.bulk_create([
            _model('QueueEntry')(job_id=j.id, state='waiting', priority=7) for j in jobs
        ])

    cls = _runtime_plugin_apis().SchedulerPluginApiV3
    original = cls.list_queue
    def profile(self, *args, **kwargs):
        if pr is not None:
            return pr.runcall(original, self, *args, **kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cls, 'list_queue', profile)
    count = 1
    for size in ((10, 50, 300, 1000) if mode == "pages" else (50,)):
        add_jobs(size - count)
        count = size
        for page_size in ((20, 50) if mode == "pages" else (None,)):
            pr = cProfile.Profile()
            path = f'/api/plugins/training-core/queue?page=1&page_size={page_size}'
            if page_size is None:
                path = path.split("?")[0]
                page_size = size
            response = _get(client, path, member_token)
            data = response.json()['data']
            assert len(data['list']) == min(size, page_size)
            assert all(row['can_open_job_detail'] for row in data['list'])
            if mode == 'pages':
                assert data['total'] == size
            stats = pstats.Stats(pr).stats
            if mode == 'pages':
                assert not any(key[2] == 'api_job_get' for key in stats)
            print('PROFILE', size, page_size, [(key[2], val[1], round(val[3], 4)) for key, val in stats.items()
                  if key[2] in ('execute', 'list_queue', '_queue_job_metadata', 'api_job_get')], flush=True)

    if mode == "pages":
        return

    monkeypatch.setattr(cls, "list_queue", original)
    url = live_server.url + "/api/plugins/training-core/queue"

    def read():
        start = time.perf_counter()
        try:
            r = requests.get(url, headers={"Authorization": "Bearer " + member_token}, timeout=7)
            if r.status_code != 200:
                return r.status_code, time.perf_counter() - start
            rows = r.json()["data"]["list"]
            valid = len(rows) == 50 and all(x["can_open_job_detail"] for x in rows)
            return 200 if valid else 422, time.perf_counter() - start
        except requests.Timeout:
            return 408, time.perf_counter() - start
        except (requests.RequestException, ValueError, TypeError, KeyError):
            return 500, time.perf_counter() - start

    assert read()[0] == 200
    with ThreadPoolExecutor(max_workers=12) as executor:
        for round_no in range(3):
            start = time.perf_counter()
            tasks = []
            for n in range(60):
                time.sleep(max(0, start + n / 15 - time.perf_counter()))
                if sum(not f.done() for f in tasks) < 12:
                    tasks.append(executor.submit(read))
            results = [f.result() for f in tasks]
            times = sorted(t for _, t in results)
            print("ROUND", round_no, "offered", 60, "achieved", len(tasks), "dropped", 60-len(tasks),
                  "seconds", time.perf_counter()-start, "failed", sum(status!=200 for status,_ in results),
                  "timeouts", sum(status==408 for status,_ in results), "p95", times[math.ceil(.95*len(times))-1],
                  "p99", times[math.ceil(.99*len(times))-1], flush=True)

            assert len(tasks) == 60 and all(status == 200 for status, _ in results)
