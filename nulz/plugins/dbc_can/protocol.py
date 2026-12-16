"""DbcCanProtocol (ProtocolProvider) decoding standard .dbc CAN signals into ChannelCatalog."""

from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any, Iterable, Mapping, Sequence

from tools.can_dashboard.plugins.dbc_can.parser import (
    DbcDatabase,
    DbcMessage,
    DbcSignal,
    load_dbc_file,
    parse_dbc_text,
)
from tools.can_dashboard.protocols.base import (
    ProtocolCapabilities,
    ProtocolError,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from tools.can_dashboard.transport.base import TransportConnection

DBC_CAN_PROTOCOL_ID = "dbc-can"


def _signal_description(msg: DbcMessage, sig: DbcSignal) -> str:
    id_fmt = f"0x{msg.can_id:08X}" if msg.is_extended_id else f"0x{msg.can_id:03X}"
    order = "Intel" if sig.byte_order == "intel" else "Motorola"
    sign = "signed" if sig.is_signed else "unsigned"
    base = (
        f"DBC {msg.name} ({id_fmt}) · {sig.name} "
        f"[{sig.start_bit}|{sig.bit_length} {order} {sign}, scale={sig.scale:g}, offset={sig.offset:g}]"
    )
    if sig.comment:
        base = f"{sig.comment}\n{base}"
    if sig.choices:
        preview = ", ".join(f"{k}={v}" for k, v in sorted(sig.choices.items())[:8])
        base = f"{base}\nValues: {preview}"
    return base


def _build_parameters(db: DbcDatabase) -> tuple[ProtocolParameter, ...]:
    params: list[ProtocolParameter] = []
    seen: set[str] = set()
    for msg in db.messages():
        id_hex = f"0x{msg.can_id:X}"
        sig_keys = db.signal_keys_for(msg)
        for sig in msg.signals:
            key, logparam = sig_keys.get(sig.name, (msg.channel_key(sig.name), sig.name))
            if key in seen:
                continue
            seen.add(key)
            params.append(
                ProtocolParameter(
                    key=key,
                    param_id=f"{id_hex}:{sig.name}",
                    label=sig.name.replace("_", " "),
                    group=f"DBC · {msg.name}",
                    unit=sig.unit,
                    digits=sig.digits,
                    numeric=True,
                    description=_signal_description(msg, sig),
                    logparam=logparam,
                    length=max(1, (sig.bit_length + 7) // 8),
                    endian="little" if sig.byte_order == "intel" else "big",
                )
            )
    return tuple(params)


def _filter_selected(
    values: dict[str, float],
    logparams: dict[str, float],
    selected: set[str],
    params: Sequence[ProtocolParameter],
) -> tuple[dict[str, float], dict[str, float]]:
    if not selected:
        return values, logparams
    filtered_vals = {k: v for k, v in values.items() if k in selected}
    if not filtered_vals:
        return {}, {}
    allowed_lps = {p.logparam for p in params if p.key in filtered_vals and p.logparam}
    filtered_lps = {k: v for k, v in logparams.items() if k in allowed_lps}
    return filtered_vals, filtered_lps


class DbcCanSession(ProtocolSession):
    """ProtocolSession decoding live or replayed CAN frames through a ``DbcDatabase``."""

    protocol_id = DBC_CAN_PROTOCOL_ID

    def __init__(
        self,
        connection: TransportConnection,
        *,
        database: DbcDatabase,
        parameters: tuple[ProtocolParameter, ...] = (),
        provider: DbcCanProtocol | None = None,
        max_frames_per_poll: int = 64,
    ) -> None:
        super().__init__(connection)
        self._db = database
        self._provider = provider
        self._static_parameters = parameters
        self._max_frames = max(1, int(max_frames_per_poll))

    @property
    def database(self) -> DbcDatabase:
        return self._db

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        if self._provider is not None:
            return self._provider.supported_parameters()
        if self._static_parameters:
            return self._static_parameters
        return _build_parameters(self._db)

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float | None = None,
    ) -> ProtocolSample | None:
        """Decode one CAN frame into a ``ProtocolSample`` (or ``None`` if unmatched)."""
        values, logparams = self._db.decode_frame(
            can_id, data, is_extended_id=is_extended_id
        )
        if not values:
            return None
        selected = set(self.selected_parameters())
        if selected:
            values, logparams = _filter_selected(
                values, logparams, selected, self.available_parameters()
            )
            if not values:
                return None
        ts = time.monotonic() if timestamp is None else float(timestamp)
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=ts,
            values=values,
            logparam_values=logparams,
        )

    def decode_trace_frames(self, frames: Iterable[Any]) -> list[ProtocolSample]:
        """Decode a sequence of live/replayed ``FrameRecord`` objects into ``ProtocolSample``s."""
        out: list[ProtocolSample] = []
        for frame in frames:
            if getattr(frame, "is_error_frame", False) or getattr(
                frame, "is_remote_frame", False
            ):
                continue
            sample = self.decode_frame(
                int(frame.arbitration_id),
                bytes(frame.data),
                is_extended_id=bool(getattr(frame, "is_extended_id", False)),
                timestamp=float(getattr(frame, "timestamp", 0.0)),
            )
            if sample is not None:
                out.append(sample)
        return out

    def poll_once(self, *, timeout_s: float = 0.05) -> ProtocolSample:
        """Drain waiting CAN frames from the transport and merge all decoded DBC signals."""
        now = time.monotonic()
        first_timeout = min(0.05, max(0.0, float(timeout_s)))
        merged_values: dict[str, float] = {}
        merged_logparams: dict[str, float] = {}
        selected = set(self.selected_parameters())
        params_snapshot = self.available_parameters() if selected else ()
        for idx in range(self._max_frames):
            try:
                frame = self.connection.recv_frame(
                    timeout_s=first_timeout if idx == 0 else 0.0
                )
            except Exception as exc:
                raise ProtocolError(f"failed to read CAN frame for DBC decode: {exc}") from exc
            if frame is None:
                break
            if getattr(frame, "is_error_frame", False) or getattr(
                frame, "is_remote_frame", False
            ):
                continue
            vals, lps = self._db.decode_frame(
                int(frame.arbitration_id),
                bytes(frame.data),
                is_extended_id=bool(getattr(frame, "is_extended_id", False)),
            )
            if vals:
                if selected:
                    vals, lps = _filter_selected(vals, lps, selected, params_snapshot)
                if vals:
                    merged_values.update(vals)
                    merged_logparams.update(lps)
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=now,
            values=merged_values,
            logparam_values=merged_logparams,
        )


class DbcCanProtocol(ProtocolProvider):
    """Generic CAN ``ProtocolProvider`` backed by one or more standard ``.dbc`` files."""

    protocol_id = DBC_CAN_PROTOCOL_ID
    display_name = "DBC CAN Signal Decoder (.dbc)"
    capabilities = ProtocolCapabilities(
        live_polling=True,
        fast_poll=True,
        read_dtc=False,
        clear_dtc=False,
        read_ecu_info=False,
        read_memory=False,
        active_tests=False,
        work_support=False,
        supported_transports=("can",),
    )

    def __init__(self, *, dbc_paths: Sequence[Path | str] = ()) -> None:
        self._lock = threading.RLock()
        self._db = DbcDatabase()
        self._loaded_paths: list[Path] = []
        self._cached_params: tuple[ProtocolParameter, ...] | None = None
        for path in dbc_paths:
            self.load_dbc(path)

    @property
    def database(self) -> DbcDatabase:
        return self._db

    @property
    def loaded_paths(self) -> tuple[Path, ...]:
        with self._lock:
            return tuple(self._loaded_paths)

    def clear_dbc(self) -> None:
        with self._lock:
            self._db.clear()
            self._loaded_paths.clear()
            self._cached_params = None

    def load_dbc(self, path: Path | str) -> DbcDatabase:
        """Load and merge a ``.dbc`` file into this protocol provider."""
        parsed = load_dbc_file(path)
        resolved = Path(path).resolve()
        with self._lock:
            self._db.merge(parsed)
            if resolved not in self._loaded_paths:
                self._loaded_paths.append(resolved)
            self._cached_params = None
        return parsed

    def add_dbc_text(self, text: str, *, source_name: str = "<memory>") -> DbcDatabase:
        """Parse and merge in-memory ``.dbc`` text into this protocol provider."""
        parsed = parse_dbc_text(text, source_name=source_name)
        with self._lock:
            self._db.merge(parsed)
            self._cached_params = None
        return parsed

    def supported_parameters(self) -> tuple[ProtocolParameter, ...]:
        with self._lock:
            if self._cached_params is None:
                self._cached_params = _build_parameters(self._db)
            return self._cached_params

    def create_session(
        self,
        connection: TransportConnection,
        **options: Any,
    ) -> DbcCanSession:
        return DbcCanSession(
            connection,
            database=self._db,
            provider=self,
            max_frames_per_poll=int(options.get("max_frames_per_poll", 64)),
        )

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float | None = None,
    ) -> ProtocolSample | None:
        """Convenience direct frame decode without opening a transport session."""
        values, logparams = self._db.decode_frame(
            can_id, data, is_extended_id=is_extended_id
        )
        if not values:
            return None
        return ProtocolSample(
            protocol_id=self.protocol_id,
            timestamp=time.monotonic() if timestamp is None else float(timestamp),
            values=values,
            logparam_values=logparams,
        )

    def metadata(self) -> Mapping[str, Any]:
        with self._lock:
            return {
                "protocol_id": self.protocol_id,
                "loaded_files": tuple(str(p) for p in self._loaded_paths),
                "message_count": len(self._db.messages()),
                "signal_count": len(self.supported_parameters()),
            }


__all__ = [
    "DBC_CAN_PROTOCOL_ID",
    "DbcCanProtocol",
    "DbcCanSession",
]
