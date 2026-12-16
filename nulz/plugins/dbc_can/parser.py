"""Pure-Python Vector CANdb++ (.dbc) parser and Intel/Motorola signal decoder.

Supports standard 11-bit and extended 29-bit (``0x80000000`` flag) CAN IDs,
Intel little-endian (``@1``) and Motorola big-endian sawtooth (``@0``) bit
layouts, signed (``-``) and unsigned (``+``) integers, multiplexed signals
(``M`` / ``m<N>``), signal comments (``CM_ SG_``), and value tables (``VAL_``).
Strictly toolkit-free with zero third-party dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Literal, Mapping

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
    r'CM_\s+SG_\s+(?P<can_id>\d+)\s+(?P<sig>[A-Za-z_][A-Za-z0-9_]*)\s+'
    r'"(?P<text>(?:[^"\\]|\\.)*)"\s*;',
    re.DOTALL,
)
_VAL_RE = re.compile(
    r"VAL_\s+(?P<can_id>\d+)\s+(?P<sig>[A-Za-z_][A-Za-z0-9_]*)\s+(?P<body>.+?)\s*;",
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
    if val == 0.0 or val >= 1.0 and abs(val - round(val)) < 1e-9:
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
        for sig in self.signals:
            if sig.is_multiplexer:
                mux_val = extract_dbc_signal_raw(
                    data,
                    start_bit=sig.start_bit,
                    bit_length=sig.bit_length,
                    byte_order=sig.byte_order,
                    is_signed=sig.is_signed,
                )
                break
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

    Returns ``None`` if the signal extends beyond ``len(data)`` bytes.
    """
    if bit_length <= 0 or bit_length > 64 or start_bit < 0:
        return None
    nbytes = len(data)
    raw = 0
    if byte_order == "intel":
        last_byte = (start_bit + bit_length - 1) // 8
        if last_byte >= nbytes:
            return None
        for i in range(bit_length):
            gbit = start_bit + i
            byte_idx = gbit >> 3
            bit_in_byte = gbit & 7
            if (data[byte_idx] >> bit_in_byte) & 1:
                raw |= 1 << i
    elif byte_order == "motorola":
        byte_idx = start_bit >> 3
        bit_in_byte = start_bit & 7
        for _ in range(bit_length):
            if byte_idx >= nbytes:
                return None
            bit_val = (data[byte_idx] >> bit_in_byte) & 1
            raw = (raw << 1) | bit_val
            if bit_in_byte == 0:
                byte_idx += 1
                bit_in_byte = 7
            else:
                bit_in_byte -= 1
    else:
        raise ValueError(f"unsupported DBC byte_order: {byte_order!r}")

    if is_signed and (raw & (1 << (bit_length - 1))):
        raw -= 1 << bit_length
    return raw


class DbcDatabase:
    """Collection of parsed DBC CAN messages indexed by ``(can_id, is_extended_id)``."""

    def __init__(
        self,
        messages: tuple[DbcMessage, ...] = (),
        *,
        source_name: str = "",
    ) -> None:
        self.source_name = source_name
        self._messages: dict[tuple[int, bool], DbcMessage] = {}
        self._order: list[tuple[int, bool]] = []
        for msg in messages:
            self.add_message(msg)

    def add_message(self, message: DbcMessage) -> None:
        key = message.frame_key
        if key not in self._messages:
            self._order.append(key)
        self._messages[key] = message

    def merge(self, other: DbcDatabase) -> None:
        for msg in other.messages():
            self.add_message(msg)

    def messages(self) -> tuple[DbcMessage, ...]:
        return tuple(self._messages[k] for k in self._order)

    def get_message(
        self, can_id: int, *, is_extended_id: bool = False
    ) -> DbcMessage | None:
        return self._messages.get((int(can_id), bool(is_extended_id)))

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Decode one CAN frame into ``(channel_key_values, signal_name_values)``."""
        msg = self.get_message(can_id, is_extended_id=is_extended_id)
        if msg is None:
            return {}, {}
        by_name = msg.decode(data)
        if not by_name:
            return {}, {}
        by_key = {msg.channel_key(name): val for name, val in by_name.items()}
        return by_key, by_name


def parse_dbc_text(text: str, *, source_name: str = "") -> DbcDatabase:
    """Parse standard CANdb++ ``.dbc`` text into a ``DbcDatabase``."""
    comments: dict[tuple[int, str], str] = {}
    for m in _CM_SG_RE.finditer(text):
        raw_id = int(m.group("can_id"))
        comments[(raw_id, m.group("sig"))] = _unescape_dbc_str(m.group("text")).strip()

    val_tables: dict[tuple[int, str], dict[int, str]] = {}
    for m in _VAL_RE.finditer(text):
        raw_id = int(m.group("can_id"))
        sig_name = m.group("sig")
        entries: dict[int, str] = {}
        for em in _VAL_ENTRY_RE.finditer(m.group("body")):
            entries[int(em.group(1))] = _unescape_dbc_str(em.group(2))
        if entries:
            val_tables[(raw_id, sig_name)] = entries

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
            # Vector pseudo-message VECTOR__INDEPENDENT_SIG_MSG uses 0xC0000000
            if bo.group("name") == "VECTOR__INDEPENDENT_SIG_MSG":
                continue
            cur_header = (
                raw_id,
                can_id,
                bo.group("name"),
                int(bo.group("dlc")),
                is_ext,
                bo.group("tx"),
            )
            continue

        if cur_header is not None:
            sg = _SG_RE.match(line)
            if sg is not None:
                raw_id = cur_header[0]
                sig_name = sg.group("name")
                mux_token = (sg.group("mux") or "").strip()
                is_mux = mux_token == "M" or mux_token.endswith("M")
                mux_id: int | None = None
                if mux_token.startswith("m"):
                    digits_part = mux_token[1:].rstrip("M")
                    if digits_part.isdigit():
                        mux_id = int(digits_part)
                start_bit = int(sg.group("start"))
                bit_length = int(sg.group("length"))
                if bit_length <= 0 or bit_length > 64:
                    raise ValueError(
                        f"DBC signal {cur_header[2]}.{sig_name}: invalid bit length {bit_length}"
                    )
                byte_order: ByteOrder = "intel" if sg.group("order") == "1" else "motorola"
                is_signed = sg.group("sign") == "-"
                scale = float(sg.group("scale"))
                offset = float(sg.group("offset"))
                minimum = float(sg.group("min"))
                maximum = float(sg.group("max"))
                if not (math.isfinite(scale) and math.isfinite(offset)):
                    raise ValueError(
                        f"DBC signal {cur_header[2]}.{sig_name}: non-finite scale/offset"
                    )
                unit = _unescape_dbc_str(sg.group("unit"))
                cur_signals.append(
                    DbcSignal(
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
                )
            elif line.strip() and not line.startswith((" ", "\t")):
                _flush()

    _flush()
    return DbcDatabase(tuple(messages), source_name=source_name)


def load_dbc_file(path: Path | str) -> DbcDatabase:
    """Load and parse a ``.dbc`` file from disk (UTF-8 with Latin-1 fallback)."""
    target = Path(path).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"DBC file does not exist: {target}")
    size = target.stat().st_size
    if size > MAX_DBC_BYTES:
        raise ValueError(f"DBC file exceeds maximum size ({MAX_DBC_BYTES} bytes): {target}")
    raw = target.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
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
