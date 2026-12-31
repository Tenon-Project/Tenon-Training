"""Explicit, scoped contact search for already visible experiment jobs."""

from src.plugin_sdk.http import HttpRequest, JsonResponse

from . import _helpers as H
from ..exceptions import TrainingCoreError, ValidationError
from ..serializers import parse_int, parse_str, parse_uuid
from ..services import job_query
from ..services.identity import user_summary_map


def match_submitter_email(request: HttpRequest, experiment_id) -> JsonResponse:
    """Return matching job IDs only; never return or log the email search text."""
    try:
        actor = H.require_actor(request)
        body = H.parse_request_body(
            request, allowed={"project_id", "query", "page"}, required={"project_id", "query"},
        )
        project_id = parse_uuid(body["project_id"], "project_id")
        experiment_id = parse_uuid(experiment_id, "experiment_id")
        query = parse_str(body["query"], "query", max_length=254).strip().casefold()
        if not query or any(ord(char) < 32 or ord(char) == 127 for char in query):
            raise ValidationError("邮箱搜索参数无效")
        page = parse_int(body.get("page", 1), "page", minimum=1, maximum=50)
        page_size = 200
        items, total = job_query.list_jobs(
            actor, project_id=project_id, experiment_id=experiment_id,
            page=page, page_size=page_size,
        )
        # The same host authorization and sensitive-read audit as a full
        # contact summary apply. The original query is never sent to that Port.
        contacts = user_summary_map((item.submitted_by_user_id for item in items), include_contact=True)
        matched = [
            str(item.id) for item in items
            if query in str(contacts.get(item.submitted_by_user_id, {}).get("email") or "").casefold()
        ]
        payload = H.paginated_payload(matched, total=total, page=page, page_size=page_size)
        return H.json_response({
            "matched_job_ids": payload["list"],
            "maxPage": payload["maxPage"],
            "currentPage": payload["currentPage"],
        })
    except TrainingCoreError as exc:
        return H.from_exception(exc)
