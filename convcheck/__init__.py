"""Offline configuration validator for two collector versions.

Public entry points are :func:`convcheck.spec.load_spec`,
:func:`convcheck.engine.compute` and :func:`convcheck.expected.compare_expected`.
"""

from .engine import compute
from .spec import SpecError, load_spec

__all__ = ["compute", "load_spec", "SpecError"]
__version__ = "1.0.0"
