"""TrainingRunnerVenv service modules.

This package intentionally does not import the concrete service modules at
package import time. Several modules define frozen dataclasses and must follow
the same sandbox-deferred-import pattern as ``training-runner-docker``: the
plugin runner imports them inside methods, after the plugin sandbox has finished
its dataclass interception phase.
"""

__all__ = []
