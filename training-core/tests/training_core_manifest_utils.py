from functools import lru_cache
from copy import deepcopy

from src.tests.plugin_modules import plugin_paths_for


_PATHS = plugin_paths_for(__file__)
PLUGIN_ROOT = _PATHS.root


def raw_manifest() -> dict:
    return _PATHS.load_manifest()


@lru_cache(maxsize=1)
def _cached_effective_manifest() -> dict:
    return _PATHS.load_effective_manifest()


def effective_manifest() -> dict:
    return deepcopy(_cached_effective_manifest())


def declare_fake_guard(host, name: str):
    """Declare a specific runtime fence in an isolated FakeHost from the real manifest."""
    import json
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    from backend.scheduler.model_definitions import SCHEDULER_DATABASE_MODELS_BY_NAME

    assert name in {"ProjectDeletionIntent", "JobAllocationGuard"}
    model = (DATABASE_MODELS_BY_NAME if name == "ProjectDeletionIntent"
             else SCHEDULER_DATABASE_MODELS_BY_NAME)[name]
    fields = model["fields"]
    access = model["access"]
    defaults = {
        key: json.loads(value["default"]) if value["type"] == "json" and isinstance(value["default"], str)
        else value["default"]
        for key, value in fields.items() if "default" in value
    }
    for key, value in fields.items():
        if value.get("null") and key not in defaults:
            defaults[key] = None
    return host.declare_model(
        name, fields={key: value["type"] for key, value in fields.items()},
        operations=tuple(access["operations"]),
        readable_fields=tuple(access["readable_fields"]),
        writable_fields=tuple(access["writable_fields"]),
        filters={key: tuple(value) for key, value in access["filters"].items()},
        ordering=tuple(access["ordering"]),
        scope=access["scope"]["kind"],
        version_field=access["concurrency"]["version_field"],
        idempotency_field=access["concurrency"]["idempotency_field"],
        defaults=defaults,
        auto_now_fields=tuple(key for key, value in fields.items() if value.get("auto_now")),
        auto_now_add_fields=tuple(key for key, value in fields.items() if value.get("auto_now_add")),
    )
