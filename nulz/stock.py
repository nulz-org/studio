"""Compatibility re-export shim; canonical owner is tools.logs.stock_can."""

from tools.logs import stock_can as _impl
from tools.logs.stock_can import *  # noqa: F401,F403

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals().setdefault(_name, getattr(_impl, _name))
del _impl, _name
