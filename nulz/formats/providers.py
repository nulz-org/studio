"""Built-in core LogFormatProvider implementations for MLVLG v2, PEAK TRC 1.1, and candump."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.csv_log import CsvLogProvider, LogFormatProvider
from nulz.formats import mlvlg as core_mlvlg
from nulz.formats import trc as core_trc

if TYPE_CHECKING:
    from nulz.replay import Timeline


def _load_timeline_via_replay(
    path: Path | str,
    *,
    catalog: Any = None,  # noqa: ANN401
    can_decoders: Any = None,  # noqa: ANN401
    rule_registry: Any = None,  # noqa: ANN401
    progress: Any = None,  # noqa: ANN401
) -> Timeline:
    from nulz import replay as dashboard_replay  # noqa: PLC0415

    return dashboard_replay.load_timeline(
        path,
        catalog=catalog,
        can_decoders=can_decoders,
        rule_registry=rule_registry,
        progress=progress,
    )


class MlvlgLogFormatProvider(LogFormatProvider):
    """Built-in LogFormatProvider for MegaLogViewer Binary MLVLG v2 (``.mlg``) files."""

    format_id = "mlg"
    display_name = "MegaLogViewer Binary (.mlg)"
    extensions = (".mlg",)
    supports_record = True
    supports_replay = True
    supports_excerpt = True

    def validate(self, path: Path | str) -> core_mlvlg.ValidationSummary:
        return core_mlvlg.validate_mlg(Path(path))

    def validate_prefix(self, path: Path | str) -> core_mlvlg.PrefixSummary:
        return core_mlvlg.scan_mlg_prefix(Path(path))

    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: Any = None,  # noqa: ANN401
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
        **_kwargs: Any,  # noqa: ANN401
    ) -> Timeline:
        return _load_timeline_via_replay(
            path,
            catalog=catalog,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=progress,
        )


class PeakTrcLogFormatProvider(LogFormatProvider):
    """Built-in LogFormatProvider for PEAK PCAN-View TRC 1.1 (``.trc``) files."""

    format_id = "trc"
    display_name = "PEAK CAN Trace 1.1 (.trc)"
    extensions = (".trc",)
    supports_record = True
    supports_replay = True
    supports_excerpt = True

    def read_header(self, path: Path | str) -> core_trc.TraceHeader:
        return core_trc.read_header(path)

    def iter_records(self, path: Path | str) -> core_trc.RecordStream:
        return core_trc.iter_records(path)

    def load_trace(self, path: Path | str) -> core_trc.Trace:
        return core_trc.load_trace(path)

    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: Any = None,  # noqa: ANN401
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
        **_kwargs: Any,  # noqa: ANN401
    ) -> Timeline:
        return _load_timeline_via_replay(
            path,
            catalog=catalog,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=progress,
        )


class CandumpLogFormatProvider(LogFormatProvider):
    """Built-in LogFormatProvider for SocketCAN candump (``.log``) captures."""

    format_id = "candump"
    display_name = "SocketCAN candump (.log)"
    extensions = (".log",)
    supports_record = False
    supports_replay = True
    supports_excerpt = True

    def load_timeline(
        self,
        path: Path | str,
        *,
        catalog: Any = None,  # noqa: ANN401
        can_decoders: Any = None,  # noqa: ANN401
        rule_registry: Any = None,  # noqa: ANN401
        progress: Any = None,  # noqa: ANN401
        **_kwargs: Any,  # noqa: ANN401
    ) -> Timeline:
        return _load_timeline_via_replay(
            path,
            catalog=catalog,
            can_decoders=can_decoders,
            rule_registry=rule_registry,
            progress=progress,
        )


def builtin_log_format_providers() -> tuple[LogFormatProvider, ...]:
    """Return the built-in core log format providers."""
    return (
        MlvlgLogFormatProvider(),
        PeakTrcLogFormatProvider(),
        CsvLogProvider(),
        CandumpLogFormatProvider(),
    )
