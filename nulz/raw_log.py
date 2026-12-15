"""Compatibility re-export shim; canonical owner is tools.logs.raw_log."""

from tools.logs import raw_log as _impl
from tools.logs.raw_log import *  # noqa: F401,F403

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals().setdefault(_name, getattr(_impl, _name))
del _impl, _name
