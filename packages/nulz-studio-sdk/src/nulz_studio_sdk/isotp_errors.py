"""Thin ISO-TP error hierarchy without transport dependencies."""

from __future__ import annotations


class IsoTpError(ValueError):
    """Protocol, framing, or timeout error during ISO-TP exchange."""


class IsoTpTimeoutError(IsoTpError):
    """ISO-TP N_Bs / N_Cr / overall response timeout."""


__all__ = [
    "IsoTpError",
    "IsoTpTimeoutError",
]
