"""TrainingRunnerVenv — Python venv training runner."""
from .runner import TrainingRunnerVenv
from . import hooks as _hooks  # noqa: F401

plugin = TrainingRunnerVenv()

__all__ = ["TrainingRunnerVenv", "plugin"]
