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
