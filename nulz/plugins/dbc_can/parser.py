"""Pure-Python Vector CANdb++ (.dbc) parser and Intel/Motorola signal decoder.

Supports standard 11-bit and extended 29-bit (``0x80000000`` flag) CAN IDs,
Intel little-endian (``@1``) and Motorola big-endian sawtooth (``@0``) bit
layouts, signed (``-``) and unsigned (``+``) integers, multiplexed signals
(``M`` / ``m<N>``), signal comments (``CM_ SG_``), and value tables (``VAL_``).
Strictly toolkit-free with zero third-party dependencies.
"""

from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from nulz.telemetry.codecs import ChannelDef, LinearCodec, extract_bits
from nulz.telemetry.schema import (
    FrameDef,
    MuxSelectorDef,
    SignalDef,
    SignalPlacement,
    TelemetryDef,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

DBC_EXTENDED_ID_FLAG = 0x80000000
MAX_DBC_BYTES = 16 * 1024 * 1024

ByteOrder = Literal["intel", "motorola"]

_BO_RE = re.compile(
    r"^\s*BO_\s+(?P<can_id>\d+)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*"
    r"(?P<dlc>\d+)\s+(?P<tx>\S+)"
)
_SG_RE = re.compile(
    r"^\s*SG_\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?:(?P<mux>M|m\d+M?)\s*)?:\s*"
    r"(?P<start>\d+)\|(?P<length>\d+)@(?P<order>[01])(?P<sign>[+-])\s+"
    r"\(\s*(?P<scale>[^,\s]+)\s*,\s*(?P<offset>[^)\s]+)\s*\)\s+"
    r"\[\s*(?P<min>[^|\s]+)\s*\|\s*(?P<max>[^\]\s]+)\s*\]\s+"
    r'"(?P<unit>(?:[^"\\]|\\.)*)"\s*(?P<receivers>.*)$'
)
_CM_SG_RE = re.compile(
    r"CM_\s+SG_\s+(?P<can_id>\d+)\s+(?P<sig>[A-Za-z_][A-Za-z0-9_]*)\s+"
    r'"(?P<text>(?:[^"\\]|\\.)*)"\s*;',
    re.DOTALL,
)
_VAL_RE = re.compile(
    r"VAL_\s+(?P<can_id>\d+)\s+(?P<sig>[A-Za-z_][A-Za-z0-9_]*)\s+"
    r'(?P<body>(?:-?\d+\s+"(?:[^"\\]|\\.)*"\s*)+);',
    re.DOTALL,
)
_VAL_ENTRY_RE = re.compile(r'(-?\d+)\s+"((?:[^"\\]|\\.)*)"')
_SLUG_RE = re.compile(r"[^a-z0-9_]+")


def _slug(name: str) -> str:
    cleaned = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
    return cleaned or "sig"


def _unescape_dbc_str(raw: str) -> str:
    return raw.replace('\\"', '"').replace("\\\\", "\\")


def _infer_digits(scale: float) -> int:
    val = abs(float(scale))
    if val == 0.0 or (val >= 1.0 and abs(val - round(val)) < 1e-9):
        return 0
    if val >= 0.1:
        return 1
    if val >= 0.01:
        return 2
    if val >= 0.001:
        return 3
    return 4


@dataclass(frozen=True)
class DbcSignal:
    """One signal definition inside a DBC ``BO_`` CAN message."""

    name: str
    start_bit: int
    bit_length: int
    byte_order: ByteOrder
    is_signed: bool
    scale: float = 1.0
    offset: float = 0.0
    minimum: float = 0.0
    maximum: float = 0.0
    unit: str = ""
    is_multiplexer: bool = False
    multiplexer_id: int | None = None
    comment: str = ""
    choices: Mapping[int, str] = field(default_factory=dict)

    @property
    def digits(self) -> int:
        return _infer_digits(self.scale)

    def decode(self, data: bytes) -> float | None:
        raw = extract_dbc_signal_raw(
            data,
            start_bit=self.start_bit,
            bit_length=self.bit_length,
            byte_order=self.byte_order,
            is_signed=self.is_signed,
        )
        if raw is None:
            return None
        val = float(raw) * self.scale + self.offset
        return val if math.isfinite(val) else None


@dataclass(frozen=True)
class DbcMessage:
    """One CAN message (``BO_``) with its decoded signals."""

    can_id: int
    name: str
    dlc: int
    is_extended_id: bool = False
    transmitter: str = ""
    signals: tuple[DbcSignal, ...] = ()

    @property
    def frame_key(self) -> tuple[int, bool]:
        return (self.can_id, self.is_extended_id)

    def channel_key(self, signal_name: str) -> str:
        return f"dbc:{_slug(self.name)}.{_slug(signal_name)}"

    def decode(self, data: bytes) -> dict[str, float]:
        """Decode all active signals (respecting multiplexer if present) keyed by signal name."""
        if not self.signals:
            return {}
        mux_val: int | None = None
        mux_sig = next(
            (sig for sig in self.signals if sig.is_multiplexer and sig.multiplexer_id is None),
            None,
        )
        if mux_sig is None:
            mux_sig = next((sig for sig in self.signals if sig.is_multiplexer), None)
        if mux_sig is not None:
            mux_val = extract_dbc_signal_raw(
                data,
                start_bit=mux_sig.start_bit,
                bit_length=mux_sig.bit_length,
                byte_order=mux_sig.byte_order,
                is_signed=mux_sig.is_signed,
            )
        out: dict[str, float] = {}
        for sig in self.signals:
            if sig.multiplexer_id is not None and mux_val != sig.multiplexer_id:
                continue
            val = sig.decode(data)
            if val is not None:
                out[sig.name] = val
        return out


def extract_dbc_signal_raw(
    data: bytes | bytearray | memoryview,
    *,
    start_bit: int,
    bit_length: int,
    byte_order: ByteOrder,
    is_signed: bool,
) -> int | None:
    """Extract raw integer bits of a DBC signal from CAN payload ``data``.

    Delegates to ``nulz.telemetry.codecs.extract_bits`` so DBC and declarative
    ``TelemetryDef`` v1 share one verified bit-extraction implementation.
    """
    if byte_order == "intel":
        return extract_bits(
            data,
            bit_offset=start_bit,
            bit_length=bit_length,
            byte_order="little",
            bit_numbering="lsb0",
            signed=is_signed,
        )
    if byte_order == "motorola":
        return extract_bits(
            data,
            bit_offset=start_bit,
            bit_length=bit_length,
            byte_order="big",
            bit_numbering="dbc_motorola",
            signed=is_signed,
        )
    raise ValueError(f"unsupported DBC byte_order: {byte_order!r}")


class DbcDatabase:
    """Collection of parsed DBC CAN messages indexed by ``(can_id, is_extended_id)``."""

    def __init__(
        self,
        messages: tuple[DbcMessage, ...] = (),
        *,
        source_name: str = "",
    ) -> None:
        self.source_name = source_name
        self._lock = threading.RLock()
        self._messages: dict[tuple[int, bool], DbcMessage] = {}
        self._order: list[tuple[int, bool]] = []
        self._key_cache: dict[tuple[int, bool], dict[str, tuple[str, str]]] | None = None
        for msg in messages:
            self.add_message(msg)

    def clear(self) -> None:
        with self._lock:
            self._messages.clear()
            self._order.clear()
            self._key_cache = None

    def add_message(self, message: DbcMessage) -> None:
        with self._lock:
            key = message.frame_key
            if key not in self._messages:
                self._order.append(key)
            self._messages[key] = message
            self._key_cache = None

    def merge(self, other: DbcDatabase) -> None:
        other_msgs = other.messages()
        with self._lock:
            for msg in other_msgs:
                key = msg.frame_key
                if key not in self._messages:
                    self._order.append(key)
                self._messages[key] = msg
            self._key_cache = None

    def messages(self) -> tuple[DbcMessage, ...]:
        with self._lock:
            return tuple(self._messages[k] for k in self._order)

    def get_message(self, can_id: int, *, is_extended_id: bool = False) -> DbcMessage | None:
        with self._lock:
            return self._messages.get((int(can_id), bool(is_extended_id)))

    def to_telemetry_def(self, *, def_id: str | None = None) -> TelemetryDef:
        """Compile this DBC database into a canonical ``TelemetryDef`` v1."""
        frames: list[FrameDef] = []
        for msg in self.messages():
            sig_keys = self.signal_keys_for(msg)
            mux_sig = next(
                (s for s in msg.signals if s.is_multiplexer and s.multiplexer_id is None),
                None,
            )
            if mux_sig is None:
                mux_sig = next((s for s in msg.signals if s.is_multiplexer), None)
            mux_sel: MuxSelectorDef | None = None
            if mux_sig is not None:
                mux_sel = MuxSelectorDef(
                    placement=SignalPlacement(
                        bit_offset=mux_sig.start_bit,
                        bit_length=mux_sig.bit_length,
                        byte_order="little" if mux_sig.byte_order == "intel" else "big",
                        bit_numbering="lsb0" if mux_sig.byte_order == "intel" else "dbc_motorola",
                        signed=mux_sig.is_signed,
                    )
                )
            compiled_sigs: list[SignalDef] = []
            for sig in msg.signals:
                ch_key, logparam = sig_keys.get(sig.name, (msg.channel_key(sig.name), sig.name))
                placement = SignalPlacement(
                    bit_offset=sig.start_bit,
                    bit_length=sig.bit_length,
                    byte_order="little" if sig.byte_order == "intel" else "big",
                    bit_numbering="lsb0" if sig.byte_order == "intel" else "dbc_motorola",
                    signed=sig.is_signed,
                )
                codec = LinearCodec(factor=sig.scale, offset=sig.offset)
                ch = ChannelDef(
                    key=ch_key,
                    label=sig.name.replace("_", " "),
                    group=f"DBC · {msg.name}",
                    unit=sig.unit,
                    digits=sig.digits,
                    kind="numeric",
                    description=sig.comment,
                    logparam=logparam,
                )
                compiled_sigs.append(
                    SignalDef(
                        key=ch_key,
                        placement=placement,
                        codec=codec,
                        channel=ch,
                        mux_value=sig.multiplexer_id,
                        raw_name=sig.name,
                    )
                )
            frames.append(
                FrameDef(
                    frame_id=msg.name,
                    group="dbc",
                    can_id=msg.can_id,
                    is_extended_id=msg.is_extended_id,
                    dlc_min=0,
                    mux_selector=mux_sel,
                    signals=tuple(compiled_sigs),
                )
            )
        resolved_id = def_id or (
            f"dbc.{_slug(self.source_name)}" if self.source_name else "dbc.custom"
        )
        return TelemetryDef(
            def_id=resolved_id,
            display_name=self.source_name or "DBC CAN Database",
            transport="can",
            frames=tuple(frames),
        )

    def _ensure_key_cache_locked(self) -> dict[tuple[int, bool], dict[str, tuple[str, str]]]:
        if self._key_cache is not None:
            return self._key_cache
        slug_counts: dict[str, int] = {}
        for fk in self._order:
            mslug = _slug(self._messages[fk].name)
            slug_counts[mslug] = slug_counts.get(mslug, 0) + 1
        cache: dict[tuple[int, bool], dict[str, tuple[str, str]]] = {}
        used_msg_prefixes: set[str] = set()
        for fk in self._order:
            msg = self._messages[fk]
            mslug = _slug(msg.name)
            if slug_counts.get(mslug, 0) > 1 or mslug in used_msg_prefixes:
                ext_tag = "x" if msg.is_extended_id else ""
                base_prefix = f"{mslug}_{ext_tag}0x{msg.can_id:x}"
            else:
                base_prefix = mslug
            msg_prefix = base_prefix
            suffix = 2
            while msg_prefix in used_msg_prefixes:
                msg_prefix = f"{base_prefix}_{suffix}"
                suffix += 1
            used_msg_prefixes.add(msg_prefix)

            sig_map: dict[str, tuple[str, str]] = {}
            used_sslugs: set[str] = set()
            for sig in msg.signals:
                base_sslug = _slug(sig.name)
                sslug = base_sslug
                sig_suffix = 2
                while sslug in used_sslugs:
                    sslug = f"{base_sslug}_{sig_suffix}"
                    sig_suffix += 1
                used_sslugs.add(sslug)
                ch_key = f"dbc:{msg_prefix}.{sslug}"
                sig_map[sig.name] = (ch_key, ch_key)
            cache[fk] = sig_map
        self._key_cache = cache
        return cache

    def signal_keys_for(self, msg: DbcMessage) -> Mapping[str, tuple[str, str]]:
        """Return ``{signal_name: (channel_key, qualified_logparam)}`` disambiguating collisions."""
        with self._lock:
            cache = self._ensure_key_cache_locked()
            found = cache.get(msg.frame_key)
            if found is not None:
                return dict(found)
        mslug = _slug(msg.name)
        return {
            sig.name: (msg.channel_key(sig.name), f"dbc:{mslug}.{_slug(sig.name)}")
            for sig in msg.signals
        }

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Decode one CAN frame into ``(channel_key_values, qualified_logparam_values)``."""
        with self._lock:
            msg = self._messages.get((int(can_id), bool(is_extended_id)))
            if msg is None:
                return {}, {}
            sig_map = self._ensure_key_cache_locked().get(msg.frame_key, {})
        by_name = msg.decode(data)
        if not by_name:
            return {}, {}
        by_key: dict[str, float] = {}
        by_lp: dict[str, float] = {}
        mslug = _slug(msg.name)
        for name, val in by_name.items():
            pair = sig_map.get(name)
            if pair is not None:
                ch_key, lp = pair
            else:
                sslug = _slug(name)
                ch_key = f"dbc:{mslug}.{sslug}"
                lp = ch_key
            by_key[ch_key] = val
            by_lp[lp] = val
        return by_key, by_lp


def _parse_dbc_metadata(
    text: str,
) -> tuple[dict[tuple[int, str], str], dict[tuple[int, str], dict[int, str]]]:
    comments: dict[tuple[int, str], str] = {}
    for m in _CM_SG_RE.finditer(text):
        raw_id = int(m.group("can_id"))
        comments[(raw_id, str(m.group("sig")))] = _unescape_dbc_str(str(m.group("text"))).strip()

    val_tables: dict[tuple[int, str], dict[int, str]] = {}
    for m in _VAL_RE.finditer(text):
        raw_id = int(m.group("can_id"))
        sig_name = str(m.group("sig"))
        entries: dict[int, str] = {}
        for em in _VAL_ENTRY_RE.finditer(str(m.group("body"))):
            entries[int(em.group(1))] = _unescape_dbc_str(str(em.group(2)))
        if entries:
            val_tables[(raw_id, sig_name)] = entries
    return comments, val_tables


def _parse_dbc_signal(
    sg: re.Match[str],
    raw_id: int,
    msg_name: str,
    comments: Mapping[tuple[int, str], str],
    val_tables: Mapping[tuple[int, str], dict[int, str]],
) -> DbcSignal:
    sig_name = str(sg.group("name"))
    raw_mux = sg.group("mux")
    mux_spec = raw_mux.strip() if isinstance(raw_mux, str) else ""
    is_mux = mux_spec == "M" or mux_spec.endswith("M")
    mux_id: int | None = None
    if mux_spec.startswith("m"):
        digits_part = mux_spec[1:].rstrip("M")
        if digits_part.isdigit():
            mux_id = int(digits_part)
    start_bit = int(sg.group("start"))
    bit_length = int(sg.group("length"))
    if bit_length <= 0 or bit_length > 64:
        raise ValueError(f"DBC signal {msg_name}.{sig_name}: invalid bit length {bit_length}")
    byte_order: ByteOrder = "intel" if sg.group("order") == "1" else "motorola"
    is_signed = sg.group("sign") == "-"
    scale = float(sg.group("scale"))
    offset = float(sg.group("offset"))
    minimum = float(sg.group("min"))
    maximum = float(sg.group("max"))
    if not (math.isfinite(scale) and math.isfinite(offset)):
        raise ValueError(f"DBC signal {msg_name}.{sig_name}: non-finite scale/offset")
    unit = _unescape_dbc_str(str(sg.group("unit")))
    return DbcSignal(
        name=sig_name,
        start_bit=start_bit,
        bit_length=bit_length,
        byte_order=byte_order,
        is_signed=is_signed,
        scale=scale,
        offset=offset,
        minimum=minimum,
        maximum=maximum,
        unit=unit,
        is_multiplexer=is_mux,
        multiplexer_id=mux_id,
        comment=comments.get((raw_id, sig_name), ""),
        choices=val_tables.get((raw_id, sig_name), {}),
    )


def parse_dbc_text(text: str, *, source_name: str = "") -> DbcDatabase:
    """Parse standard CANdb++ ``.dbc`` text into a ``DbcDatabase``."""
    comments, val_tables = _parse_dbc_metadata(text)

    messages: list[DbcMessage] = []
    cur_header: tuple[int, int, str, int, bool, str] | None = None
    cur_signals: list[DbcSignal] = []

    def _flush() -> None:
        nonlocal cur_header, cur_signals
        if cur_header is not None:
            _raw_id, can_id, name, dlc, is_ext, tx = cur_header
            messages.append(
                DbcMessage(
                    can_id=can_id,
                    name=name,
                    dlc=dlc,
                    is_extended_id=is_ext,
                    transmitter=tx,
                    signals=tuple(cur_signals),
                )
            )
        cur_header = None
        cur_signals = []

    for line in text.splitlines():
        bo = _BO_RE.match(line)
        if bo is not None:
            _flush()
            raw_id = int(bo.group("can_id"))
            is_ext = bool(raw_id & DBC_EXTENDED_ID_FLAG)
            can_id = raw_id & 0x1FFFFFFF if is_ext else raw_id
            msg_name = str(bo.group("name"))
            # Vector pseudo-message VECTOR__INDEPENDENT_SIG_MSG uses 0xC0000000
            if msg_name == "VECTOR__INDEPENDENT_SIG_MSG":
                continue
            cur_header = (
                raw_id,
                can_id,
                msg_name,
                int(bo.group("dlc")),
                is_ext,
                str(bo.group("tx")),
            )
            continue

        if cur_header is not None:
            sg = _SG_RE.match(line)
            if sg is not None:
                cur_signals.append(
                    _parse_dbc_signal(sg, cur_header[0], cur_header[2], comments, val_tables)
                )
            elif line.strip() and not line.startswith((" ", "\t")):
                _flush()

    _flush()
    return DbcDatabase(tuple(messages), source_name=source_name)


def load_dbc_file(path: Path | str) -> DbcDatabase:
    """Load and parse a ``.dbc`` file from disk (UTF-8/BOM with CP1252 and Latin-1 fallback)."""
    target = Path(path).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"DBC file does not exist: {target}")
    size = target.stat().st_size
    if size > MAX_DBC_BYTES:
        raise ValueError(f"DBC file exceeds maximum size ({MAX_DBC_BYTES} bytes): {target}")
    raw = target.read_bytes()
    text: str | None = None
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("latin-1", errors="replace")
    return parse_dbc_text(text, source_name=target.name)


__all__ = [
    "DBC_EXTENDED_ID_FLAG",
    "ByteOrder",
    "DbcDatabase",
    "DbcMessage",
    "DbcSignal",
    "extract_dbc_signal_raw",
    "load_dbc_file",
    "parse_dbc_text",
]
