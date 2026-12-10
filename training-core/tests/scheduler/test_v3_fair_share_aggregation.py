from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from src.plugin_sdk.data import CreateRecord, PageDTO, RecordDTO, RecordKey
from src.plugin_sdk.testing import FakeHost


pytestmark = pytest.mark.unit


class _PageSubclass(PageDTO):
    __slots__ = ()


class _RecordSubclass(RecordDTO):
    __slots__ = ()


class _RecordKeySubclass(RecordKey):
    __slots__ = ()


class _TextSubclass(str):
    pass


class _IntSubclass(int):
    pass


_UNSET = object()


def _raw_page(
    page: PageDTO,
    *,
    records: object = _UNSET,
    total: object = _UNSET,
    page_number: object = _UNSET,
    page_size: object = _UNSET,
    page_type: type[PageDTO] = PageDTO,
) -> PageDTO:
    return tuple.__new__(page_type, (
        page.records if records is _UNSET else records,
        page.total if total is _UNSET else total,
        page.page if page_number is _UNSET else page_number,
        page.page_size if page_size is _UNSET else page_size,
    ))


def _raw_record(
    record: RecordDTO,
    *,
    key: object = _UNSET,
    fields: object = _UNSET,
    version: object = _UNSET,
    relations: object = _UNSET,
    created: object = _UNSET,
    record_type: type[RecordDTO] = RecordDTO,
) -> RecordDTO:
    return tuple.__new__(record_type, (
        record.key if key is _UNSET else key,
        record.fields if fields is _UNSET else fields,
        record.version if version is _UNSET else version,
        record.relations if relations is _UNSET else relations,
        record.created if created is _UNSET else created,
    ))


def _frozen_fields(record: RecordDTO, values: dict[str, object]):
    return record.fields.__class__(values)


def _seed_active_jobs(host: FakeHost) -> None:
    allocations = host.context().data.repository("GpuAllocation")
    allocations.create(
        CreateRecord({"job_id": "job-a", "state": "active"}),
        idempotency_key="job-a-1",
    )
    allocations.create(
        CreateRecord({"job_id": "job-b", "state": "reserved"}),
        idempotency_key="job-b-1",
    )


def _host() -> FakeHost:
    return FakeHost(plugin_id="training-scheduler").declare_model(
        "GpuAllocation",
        fields={
            "id": "uuid",
            "job_id": "str",
            "state": "str",
            "idempotency_key": "str",
        },
        operations=("list", "create"),
        readable_fields=("job_id", "state", "idempotency_key"),
        writable_fields=("job_id", "state"),
        filters={"state": ("eq", "in")},
        ordering=("id",),
        scope="plugin",
        idempotency_field="idempotency_key",
        named_queries=(
            {
                "name": "active_allocation_counts_by_job",
                "result": "scalar",
                "filters": {"state": ("in",)},
                "aggregate": "count",
                "field": "id",
                "group_fields": ("job_id",),
                "max_groups": 500,
            },
        ),
    )


def test_v3_fair_share_aggregation_counts_only_active_allocation_states() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    allocations = host.context().data.repository("GpuAllocation")
    allocations.create(CreateRecord({"job_id": "job-a", "state": "reserved"}), idempotency_key="a-1")
    allocations.create(CreateRecord({"job_id": "job-a", "state": "active"}), idempotency_key="a-2")
    allocations.create(CreateRecord({"job_id": "job-b", "state": "active"}), idempotency_key="b-1")
    allocations.create(CreateRecord({"job_id": "job-c", "state": "released"}), idempotency_key="c-1")

    counts = SchedulerDataRepository(host.context().data).active_allocation_counts_by_job()

    assert counts == {"job-a": 2, "job-b": 1}


def test_v3_fair_share_resolves_trusted_job_ownership_outside_repository() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        JobFairShareIdentity,
        compute_fair_share,
    )

    host = _host()
    allocations = host.context().data.repository("GpuAllocation")
    allocations.create(CreateRecord({"job_id": "job-a", "state": "reserved"}), idempotency_key="a-1")
    allocations.create(CreateRecord({"job_id": "job-a", "state": "active"}), idempotency_key="a-2")
    allocations.create(CreateRecord({"job_id": "job-b", "state": "active"}), idempotency_key="b-1")
    identities = {
        "job-a": JobFairShareIdentity("job-a", 10, "project-a"),
        "job-b": JobFairShareIdentity("job-b", 20, "project-b"),
    }

    result = compute_fair_share(
        SchedulerDataRepository(host.context().data),
        resolve_job_identity=identities.get,
        config=FairShareConfig(weight=1.0, max_penalty=10),
    )

    assert result.user_penalties == ((10, 3), (20, 0))
    assert result.project_penalties == (("project-a", 3), ("project-b", 0))
    assert result.active_allocations == 3
    assert result.unresolved_job_ids == ()


def test_v3_fair_share_tracks_unresolved_jobs_without_granting_them_an_identity() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, compute_fair_share

    host = _host()
    host.context().data.repository("GpuAllocation").create(
        CreateRecord({"job_id": "job-unresolved", "state": "active"}),
        idempotency_key="unresolved-1",
    )

    result = compute_fair_share(
        SchedulerDataRepository(host.context().data),
        resolve_job_identity=lambda _job_id: None,
        config=FairShareConfig(weight=0.5, max_penalty=20),
    )

    assert result.user_penalties == ()
    assert result.project_penalties == ()
    assert result.active_allocations == 0
    assert result.unresolved_job_ids == ("job-unresolved",)


@pytest.mark.parametrize(
    "malformation",
    (
        "page_subclass",
        "records_list",
        "page_bool",
        "page_size_bool",
        "total_bool",
        "wrong_page",
        "wrong_page_size",
        "total_over_limit",
        "length_mismatch",
        "record_subclass",
        "key_subclass",
        "key_empty",
        "duplicate_record_key",
        "fields_dict",
        "relations",
        "relations_empty_dict",
        "version",
        "created_true",
        "created_zero",
        "extra_field",
        "missing_field",
        "duplicate_job_id",
        "job_subclass",
        "job_leading_space",
        "job_whitespace",
        "job_c1_control",
        "job_format_control",
        "job_surrogate",
        "job_too_long",
        "count_bool",
        "count_float",
        "count_string",
        "count_zero",
        "count_too_large",
        "count_subclass",
    ),
)
def test_v3_fair_share_repository_rejects_non_exact_grouped_envelope(
    malformation: str,
    monkeypatch,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository

    host = _host()
    _seed_active_jobs(host)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "query_named":
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = list(result.records)
        first = records[0]
        second = records[1]
        if malformation == "page_subclass":
            return _raw_page(result, page_type=_PageSubclass)
        if malformation == "records_list":
            return _raw_page(result, records=list(result.records))
        if malformation == "page_bool":
            return _raw_page(result, page_number=True)
        if malformation == "page_size_bool":
            return _raw_page(result, page_size=True)
        if malformation == "total_bool":
            return _raw_page(result, total=True)
        if malformation == "wrong_page":
            return _raw_page(result, page_number=2)
        if malformation == "wrong_page_size":
            return _raw_page(result, page_size=499)
        if malformation == "total_over_limit":
            return _raw_page(result, total=501)
        if malformation == "length_mismatch":
            return _raw_page(result, total=1)
        if malformation == "record_subclass":
            records[0] = _raw_record(first, record_type=_RecordSubclass)
        elif malformation == "key_subclass":
            records[0] = _raw_record(first, key=_RecordKeySubclass(first.key.id))
        elif malformation == "key_empty":
            records[0] = _raw_record(first, key=tuple.__new__(RecordKey, ("",)))
        elif malformation == "duplicate_record_key":
            records[1] = _raw_record(second, key=first.key)
        elif malformation == "fields_dict":
            records[0] = _raw_record(first, fields=dict(first.fields))
        elif malformation == "relations":
            records[0] = _raw_record(
                first,
                relations=first.relations.__class__({"unexpected": second}),
            )
        elif malformation == "relations_empty_dict":
            records[0] = _raw_record(first, relations={})
        elif malformation == "version":
            records[0] = _raw_record(first, version=0)
        elif malformation == "created_true":
            records[0] = _raw_record(first, created=True)
        elif malformation == "created_zero":
            records[0] = _raw_record(first, created=0)
        elif malformation == "extra_field":
            records[0] = _raw_record(
                first,
                fields=_frozen_fields(first, {**dict(first.fields), "extra": "value"}),
            )
        elif malformation == "missing_field":
            records[0] = _raw_record(
                first,
                fields=_frozen_fields(first, {"job_id": first.fields["job_id"]}),
            )
        elif malformation == "duplicate_job_id":
            records[1] = _raw_record(
                second,
                fields=_frozen_fields(
                    second,
                    {"job_id": first.fields["job_id"], "value": second.fields["value"]},
                ),
            )
        else:
            invalid_values: dict[str, object] = {
                "job_subclass": _TextSubclass("job-a"),
                "job_leading_space": " job-a",
                "job_whitespace": "job\ta",
                "job_c1_control": "job\u0085a",
                "job_format_control": "job\u200ba",
                "job_surrogate": "job-\ud800",
                "job_too_long": "j" * 129,
                "count_bool": True,
                "count_float": 1.0,
                "count_string": "1",
                "count_zero": 0,
                "count_too_large": 5_001,
                "count_subclass": _IntSubclass(1),
            }
            fields = dict(first.fields)
            if malformation.startswith("job_"):
                fields["job_id"] = invalid_values[malformation]
            else:
                fields["value"] = invalid_values[malformation]
            records[0] = _raw_record(first, fields=_frozen_fields(first, fields))
        return _raw_page(result, records=tuple(records))

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)

    with pytest.raises((TypeError, ValueError), match="聚合|job_id|任务"):
        SchedulerDataRepository(host.context().data).active_allocation_counts_by_job()


def test_v3_malformed_grouped_response_is_rejected_before_any_job_resolution(
    monkeypatch,
) -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, compute_fair_share

    host = _host()
    _seed_active_jobs(host)
    original_call_data = host.gateway.call_data

    def forged_call_data(repository_name: str, operation: str, request: object):
        result = original_call_data(repository_name, operation, request)
        if repository_name != "GpuAllocation" or operation != "query_named":
            return result
        assert type(result) is PageDTO and len(result.records) == 2
        records = list(result.records)
        second = records[1]
        records[1] = _raw_record(
            second,
            fields=_frozen_fields(
                second,
                {"job_id": second.fields["job_id"], "value": True},
            ),
        )
        return _raw_page(result, records=tuple(records))

    monkeypatch.setattr(host.gateway, "call_data", forged_call_data)
    resolved: list[str] = []

    with pytest.raises(ValueError, match="聚合"):
        compute_fair_share(
            SchedulerDataRepository(host.context().data),
            resolve_job_identity=lambda job_id: resolved.append(job_id),
            config=FairShareConfig(weight=0.5, max_penalty=20),
        )

    assert resolved == []


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("weight", True),
        ("weight", _IntSubclass(1)),
        ("weight", float("nan")),
        ("weight", float("inf")),
        ("weight", float("-inf")),
        ("weight", 10**400),
        ("weight", -0.01),
        ("weight", 1.01),
        ("max_penalty", True),
        ("max_penalty", _IntSubclass(10)),
        ("max_penalty", 10.0),
        ("max_penalty", "10"),
        ("max_penalty", -1),
        ("max_penalty", 1_001),
    ),
)
def test_v3_fair_share_config_rejects_non_exact_or_unsafe_values(
    field: str,
    value: object,
) -> None:
    from backend.scheduler.services.fair_share_v3 import FairShareConfig

    values: dict[str, object] = {"weight": 0.5, "max_penalty": 20}
    values[field] = value

    with pytest.raises(ValueError, match="公平调度"):
        FairShareConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("job_id", _TextSubclass("job-a")),
        ("job_id", "job a"),
        ("job_id", "job-\u200ba"),
        ("job_id", "job-\ud800"),
        ("job_id", "j" * 129),
        ("submitted_by_user_id", True),
        ("submitted_by_user_id", _IntSubclass(1)),
        ("submitted_by_user_id", 1.0),
        ("submitted_by_user_id", 0),
        ("project_id", _TextSubclass("project-a")),
        ("project_id", "project a"),
        ("project_id", "project-\u0085a"),
        ("project_id", "project-\ud800"),
        ("project_id", "p" * 129),
    ),
)
def test_v3_job_fair_share_identity_rejects_non_exact_or_unsafe_values(
    field: str,
    value: object,
) -> None:
    from backend.scheduler.services.fair_share_v3 import JobFairShareIdentity

    values: dict[str, object] = {
        "job_id": "job-a",
        "submitted_by_user_id": 1,
        "project_id": "project-a",
    }
    values[field] = value

    with pytest.raises(ValueError, match="任务|用户|项目"):
        JobFairShareIdentity(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("user_penalties", [(1, 0)]),
        ("user_penalties", ((2, 0), (1, 0))),
        ("user_penalties", ((1, 0), (1, 1))),
        ("user_penalties", ((_IntSubclass(1), 0),)),
        ("user_penalties", ((1, True),)),
        ("user_penalties", ((1, 1_001),)),
        ("project_penalties", (("project-b", 0), ("project-a", 0))),
        ("project_penalties", (("project-a", 0), ("project-a", 1))),
        ("project_penalties", ((_TextSubclass("project-a"), 0),)),
        ("project_penalties", (("project a", 0),)),
        ("project_penalties", (("project-a", -1),)),
        ("active_allocations", True),
        ("active_allocations", _IntSubclass(1)),
        ("active_allocations", -1),
        ("unresolved_job_ids", ["job-a"]),
        ("unresolved_job_ids", ("job-b", "job-a")),
        ("unresolved_job_ids", ("job-a", "job-a")),
        ("unresolved_job_ids", (_TextSubclass("job-a"),)),
        ("unresolved_job_ids", ("job a",)),
    ),
)
def test_v3_fair_share_result_rejects_non_exact_unsorted_or_unsafe_values(
    field: str,
    value: object,
) -> None:
    from backend.scheduler.services.fair_share_v3 import FairShareResult

    values: dict[str, object] = {
        "user_penalties": ((1, 0),),
        "project_penalties": (("project-a", 0),),
        "active_allocations": 1,
        "unresolved_job_ids": (),
    }
    values[field] = value

    with pytest.raises(ValueError, match="罚分|分配|任务"):
        FairShareResult(**values)  # type: ignore[arg-type]


def test_v3_fair_share_dtos_remain_frozen() -> None:
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        FairShareResult,
        JobFairShareIdentity,
    )

    config = FairShareConfig(weight=0.5, max_penalty=20)
    identity = JobFairShareIdentity("job-a", 1, "project-a")
    result = FairShareResult(((1, 0),), (("project-a", 0),), 1, ())

    with pytest.raises(FrozenInstanceError):
        config.weight = 1.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        identity.project_id = "project-b"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        result.active_allocations = 2  # type: ignore[misc]


def test_v3_fair_share_revalidates_tampered_config_before_repository_access() -> None:
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, compute_fair_share

    class Repository:
        calls = 0

        def active_allocation_counts_by_job(self):
            self.calls += 1
            return {"job-a": 1}

    repository = Repository()
    config = FairShareConfig(weight=0.5, max_penalty=20)
    object.__setattr__(config, "weight", float("nan"))

    with pytest.raises(ValueError, match="公平调度"):
        compute_fair_share(
            repository,  # type: ignore[arg-type]
            resolve_job_identity=lambda _job_id: None,
            config=config,
        )

    assert repository.calls == 0


def test_v3_fair_share_revalidates_tampered_resolver_identity() -> None:
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        JobFairShareIdentity,
        compute_fair_share,
    )

    class Repository:
        @staticmethod
        def active_allocation_counts_by_job():
            return {"job-a": 1}

    identity = JobFairShareIdentity("job-a", 1, "project-a")
    object.__setattr__(identity, "project_id", "project a")

    with pytest.raises(ValueError, match="项目"):
        compute_fair_share(
            Repository(),  # type: ignore[arg-type]
            resolve_job_identity=lambda _job_id: identity,
            config=FairShareConfig(weight=0.5, max_penalty=20),
        )


def test_v3_fair_share_rejects_non_exact_or_mismatched_resolver_dto() -> None:
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        JobFairShareIdentity,
        compute_fair_share,
    )

    class IdentitySubclass(JobFairShareIdentity):
        pass

    class Repository:
        @staticmethod
        def active_allocation_counts_by_job():
            return {"job-a": 1}

    config = FairShareConfig(weight=0.5, max_penalty=20)
    with pytest.raises(TypeError, match="归属|Identity|结果"):
        compute_fair_share(
            Repository(),  # type: ignore[arg-type]
            resolve_job_identity=lambda _job_id: IdentitySubclass("job-a", 1, "project-a"),
            config=config,
        )
    with pytest.raises(ValueError, match="归属|匹配|任务"):
        compute_fair_share(
            Repository(),  # type: ignore[arg-type]
            resolve_job_identity=lambda _job_id: JobFairShareIdentity("job-b", 1, "project-a"),
            config=config,
        )


def test_v3_only_retryable_resolution_error_and_none_become_unresolved() -> None:
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        JobFairShareIdentity,
        RetryableFairShareResolutionError,
        compute_fair_share,
    )

    class Repository:
        @staticmethod
        def active_allocation_counts_by_job():
            return {"job-retry": 7, "job-none": 5, "job-ok": 3}

    calls: list[str] = []

    def resolver(job_id: str):
        calls.append(job_id)
        if job_id == "job-retry":
            raise RetryableFairShareResolutionError("training-core timeout")
        if job_id == "job-none":
            return None
        return JobFairShareIdentity(job_id, 10, "project-a")

    result = compute_fair_share(
        Repository(),  # type: ignore[arg-type]
        resolve_job_identity=resolver,
        config=FairShareConfig(weight=1.0, max_penalty=10),
    )

    assert calls == ["job-none", "job-ok", "job-retry"]
    assert result.active_allocations == 3
    assert result.user_penalties == ((10, 0),)
    assert result.project_penalties == (("project-a", 0),)
    assert result.unresolved_job_ids == ("job-none", "job-retry")


def test_v3_ordinary_resolver_exception_propagates() -> None:
    from backend.scheduler.services.fair_share_v3 import FairShareConfig, compute_fair_share

    class Repository:
        @staticmethod
        def active_allocation_counts_by_job():
            return {"job-a": 1}

    def resolver(_job_id: str):
        raise RuntimeError("resolver bug")

    with pytest.raises(RuntimeError, match="resolver bug"):
        compute_fair_share(
            Repository(),  # type: ignore[arg-type]
            resolve_job_identity=resolver,
            config=FairShareConfig(weight=0.5, max_penalty=20),
        )


def test_v3_fair_share_resolves_each_unique_job_once_in_sorted_order_outside_transaction() -> None:
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.fair_share_v3 import (
        FairShareConfig,
        JobFairShareIdentity,
        compute_fair_share,
    )

    host = _host()
    allocations = host.context().data.repository("GpuAllocation")
    for key, job_id in (("z-1", "job-z"), ("a-1", "job-a"), ("z-2", "job-z")):
        allocations.create(
            CreateRecord({"job_id": job_id, "state": "active"}),
            idempotency_key=key,
        )
    calls: list[str] = []

    def resolver(job_id: str) -> JobFairShareIdentity:
        assert host.gateway.v3_transaction_snapshots == []
        calls.append(job_id)
        if job_id == "job-a":
            return JobFairShareIdentity(job_id, 10, "project-a")
        return JobFairShareIdentity(job_id, 20, "project-b")

    result = compute_fair_share(
        SchedulerDataRepository(host.context().data),
        resolve_job_identity=resolver,
        config=FairShareConfig(weight=1.0, max_penalty=10),
    )

    assert calls == ["job-a", "job-z"]
    assert result.active_allocations == 3
    assert result.user_penalties == ((10, 0), (20, 3))
    assert result.project_penalties == (("project-a", 0), ("project-b", 3))


def test_v3_fair_share_module_imports_only_repository_and_standard_library() -> None:
    from backend.scheduler.services import fair_share_v3

    source = Path(fair_share_v3.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    allowed_standard_modules = {
        "__future__",
        "collections.abc",
        "dataclasses",
        "math",
        "unicodedata",
    }
    imports: list[tuple[int, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append((node.level, node.module))

    assert all(
        (level == 2 and module == "repositories")
        or (level == 0 and module in allowed_standard_modules)
        for level, module in imports
    )
