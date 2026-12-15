"""Compatibility re-export shim; canonical owner is tools.logs.selected_map."""

from tools.logs import selected_map as _impl
from tools.logs.selected_map import *  # noqa: F401,F403

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals().setdefault(_name, getattr(_impl, _name))
del _impl, _name
