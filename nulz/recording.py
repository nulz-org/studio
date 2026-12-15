"""Compatibility re-export shim; canonical owner is tools.logs.telemetry_recording."""

from tools.logs import telemetry_recording as _impl
from tools.logs.telemetry_recording import *  # noqa: F401,F403

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals().setdefault(_name, getattr(_impl, _name))
del _impl, _name
