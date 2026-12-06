"""Shared fixtures and sys.path setup for training-agent-optimizer tests."""
import sys
from pathlib import Path

# Plugin dirs use hyphens, so they aren't importable as `plugins.training-agent-optimizer`.
# Inject the plugin root onto sys.path so `from backend.definitions import ...` works.
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
plugin_root_str = str(PLUGIN_ROOT)
if plugin_root_str not in sys.path:
    sys.path.insert(0, plugin_root_str)
