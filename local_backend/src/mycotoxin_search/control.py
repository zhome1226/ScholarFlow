"""Cooperative local stopping, independent of scientific run configuration."""
from __future__ import annotations

from typing import Callable


StopCheck = Callable[[], bool]


class RunStopped(RuntimeError):
    """The caller requested a pause; existing artifacts remain resumable."""


def check_stopped(stop_check: StopCheck | None = None) -> None:
    """Raise at a safe boundary, never interrupt an in-flight external request.

    A callback may return True or raise RunStopped itself. Its identity and
    transient result are deliberately excluded from the workflow run signature.
    """
    if stop_check is not None and stop_check():
        raise RunStopped("Run paused by a local stop request")
