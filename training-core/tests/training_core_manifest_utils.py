"""Helpers for reading training-core manifests in tests.

The business definitions for training-core are declared with Python Hook
decorators. Tests that need routes/models/events must therefore use the same
effective manifest produced by the real plugin loader, not the slim YAML file.
"""

from __future__ import annotations

import copy
import warnings
from functools import lru_cache
from pathlib import Path

import yaml


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def raw_manifest() -> dict:
    return yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _cached_effective_manifest() -> dict:
    from src.apps.plugin.core.loader import PluginLoader
    from src.plugin_sdk.hook_registry import HookDefinitions, HookRegistry

    loader = PluginLoader()
    manifest = loader.load_manifest(str(PLUGIN_ROOT))
    plugin_id = manifest.get("id") or "training-core"
    loaded = loader.get_loaded_plugin(plugin_id)
    if loaded is not None:
        return copy.deepcopy(loaded["manifest"])
    plugin_class = loader._find_plugin_class(
        plugin_id,
        str(PLUGIN_ROOT / "backend"),
        manifest,
        sandbox_disabled=True,
        permissions=None,
    )
    hook_defs = getattr(plugin_class, "_hook_definitions", HookDefinitions())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return HookRegistry.merge_with_yaml(hook_defs, manifest, plugin_id)


def effective_manifest() -> dict:
    return copy.deepcopy(_cached_effective_manifest())
