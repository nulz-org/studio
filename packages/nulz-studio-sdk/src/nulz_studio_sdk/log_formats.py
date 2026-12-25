"""Toolkit-free log format provider ABC and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class LogFormatProvider(ABC):
    """Plugin interface for registering log recording/replay/excerpt formats."""

    format_id: str = ""
    display_name: str = ""
    extensions: tuple[str, ...] = ()
    supports_record: bool = False
    supports_replay: bool = False
    supports_excerpt: bool = False

    def matches_path(self, path: Path | str) -> bool:
        suffix = Path(path).suffix.lower()
        return suffix in self.extensions

    @abstractmethod
    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: Any = None,  # noqa: ANN401
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """Load ``path`` into a seekable ``Timeline``."""


class LogFormatRegistry:
    """Registry of ``LogFormatProvider`` plugins keyed by format_id and suffix."""

    def __init__(self) -> None:
        self._providers: dict[str, LogFormatProvider] = {}

    def register(self, provider: LogFormatProvider) -> None:
        fid = provider.format_id.strip().lower()
        if not fid:
            raise ValueError("LogFormatProvider.format_id cannot be empty")
        self._providers[fid] = provider

    def unregister(self, format_id: str) -> None:
        self._providers.pop(format_id.strip().lower(), None)

    def get(self, format_id: str) -> LogFormatProvider:
        key = format_id.strip().lower()
        if key not in self._providers:
            raise KeyError(f"unknown log format provider {format_id!r}")
        return self._providers[key]

    def for_path(self, path: Path | str) -> LogFormatProvider | None:
        p = Path(path)
        for prov in self._providers.values():
            if prov.matches_path(p):
                return prov
        return None

    def all(self) -> tuple[LogFormatProvider, ...]:
        return tuple(self._providers.values())

    def replay_extensions(self) -> tuple[str, ...]:
        exts: list[str] = []
        for prov in self._providers.values():
            if prov.supports_replay:
                for ext in prov.extensions:
                    if ext not in exts:
                        exts.append(ext)
        return tuple(exts)


__all__ = [
    "LogFormatProvider",
    "LogFormatRegistry",
]
