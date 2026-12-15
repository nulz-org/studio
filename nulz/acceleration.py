"""Compatibility re-export shim; canonical owner is tools.logs.acceleration."""

from tools.logs import acceleration as _impl
from tools.logs.acceleration import *  # noqa: F401,F403

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals().setdefault(_name, getattr(_impl, _name))
del _impl, _name
