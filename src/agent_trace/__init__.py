"""Passive tracing with metadata-only capture by default."""
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import Change, Event, TraceSDK

__all__ = ["TraceSDK", "Event", "Change"]


def __getattr__(name: str):
    # The isolated relay only decodes records. Avoid loading worker and reducer code.
    if name in __all__:
        from . import core
        return getattr(core, name)
    raise AttributeError(name)
