"""Stub heavy optional modules so schema and platform tests run without PIL, numpy, pymobiledevice3."""

import sys
import types
from unittest import mock

STUBBED = ("PIL", "PIL.Image", "PIL.ImageChops", "numpy", "pymobiledevice3")


class _Any(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return mock.MagicMock()


def install():
    """Install stand-ins only for modules that are genuinely missing."""
    for name in STUBBED:
        if name in sys.modules:
            continue
        try:
            __import__(name)
        except ImportError:
            sys.modules[name] = _Any(name)
