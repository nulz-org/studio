"""Core toolkit-free log format layers (MLVLG v2, PEAK TRC 1.1) and LogFormatProviders."""

from __future__ import annotations

from nulz.formats import mlvlg, trc

_PROVIDER_EXPORTS = frozenset({
    "CandumpLogFormatProvider",
    "MlvlgLogFormatProvider",
    "PeakTrcLogFormatProvider",
    "builtin_log_format_providers",
})


def __getattr__(name: str):
    if name in _PROVIDER_EXPORTS:
        from nulz.formats import providers

        return getattr(providers, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CandumpLogFormatProvider",
    "MlvlgLogFormatProvider",
    "PeakTrcLogFormatProvider",
    "builtin_log_format_providers",
    "mlvlg",
    "trc",
]
