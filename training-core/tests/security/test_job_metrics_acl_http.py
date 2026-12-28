"""Real HTTP dual-permission and project membership checks for job metrics."""
from decimal import Decimal
import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def test_job_metrics_real_http_requires_both_permissions_membership_and_bounded_fields():
    from backend.services.submission import SubmissionService
    owner, owner_token = bootstrap_super_admin("metrics-owner")
    both, both_token = bootstrap_plain_user("metrics-member")
    job_only, job_token = bootstrap_plain_user("metrics-job-only")
    tracking_only, tracking_token = bootstrap_plain_user("metrics-tracking-only")
    outsider, outsider_token = bootstrap_plain_user("metrics-outsider")
    grants = ("plugin.training-core.job.read", "plugin.training-core.tracking.read")
    for user in (both, outsider):
        grant_permissions(user, grants)
    grant_permissions(job_only, grants[:1])
    grant_permissions(tracking_only, grants[1:])
    project = F.make_project(owner_user_id=owner.id, pool_total="100")
    exp = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    for user in (both, job_only, tracking_only):
        F.get_model("ProjectMember").objects.create(project_id=project.id, user_id=user.id, role="viewer")
    result = SubmissionService.submit(F.actor(owner.id), F.make_job_spec(project_id=project.id,
        experiment_id=exp.id, env_version_id=env.id))
    job_id = result.job_id
    metric = F.get_model("TrainingJobMetric")
    for step, value in enumerate(("0.75", "0.50", "0.25"), 1):
        metric.objects.create(job_id=job_id, project_id=project.id, step=step, name="loss", value=Decimal(value))
    metric.objects.create(job_id=job_id, project_id=project.id, step=3, name="accuracy", value=Decimal("0.9"))
    before = metric.objects.filter(job_id=job_id).count()
    url = f"/api/plugins/training-core/jobs/{job_id}/metrics"
    for token in (job_token, tracking_token, outsider_token):
        assert get_with_token(Client(), url, token=token).status_code == 403
    for token in (owner_token, both_token):
        response = get_with_token(Client(), url+"?metric_name=loss&limit=2", token=token)
        assert response.status_code == 200, response.content
        body = response.json()["data"]
        assert body["limit"] == 2 and body["truncated"] is True
        assert [(row["step"], row["name"], Decimal(row["value"])) for row in body["list"]] == [
            (2, "loss", Decimal("0.50")), (3, "loss", Decimal("0.25"))]
        for invalid in ("?limit=0", "?limit=20001", "?metric_name="+"x"*101, "?unknown=true"):
            assert get_with_token(Client(), url+invalid, token=token).status_code == 400
    assert metric.objects.filter(job_id=job_id).count() == before
