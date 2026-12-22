"""Core toolkit-free log format layers (MLVLG v2, PEAK TRC 1.1) and LogFormatProviders."""

from __future__ import annotations

from typing import Any

from nulz.formats import mlvlg, trc

_PROVIDER_EXPORTS = frozenset(
    {
        "CandumpLogFormatProvider",
        "MlvlgLogFormatProvider",
        "PeakTrcLogFormatProvider",
        "builtin_log_format_providers",
    }
)


def __getattr__(name: str) -> Any:  # noqa: ANN401
    if name in _PROVIDER_EXPORTS:
        from nulz.formats import providers  # noqa: PLC0415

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
