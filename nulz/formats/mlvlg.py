"""Minimal MLVLG v2 writer and structural validator.

The wire format follows "Binary MLG Logging (MLVLG) file format specification"
Rev. 0.94 by Philip Tobin. All integers and floating point values are stored in
big-endian byte order. A data block holds a 16-bit timestamp at 10 us per bit,
a rolling record counter, and a CRC that is the unsigned byte sum of the record
payload. The specification writes that counter as ``Counter % 255``; it rolls
over an unsigned byte here, as in the rusEFI reference writer whose logs
MegaLogViewer reads.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

MLG_FORMAT_VERSION = 2
MLG_HEADER_SIZE = 24
MLG_FIELD_SIZE = 89
MLG_FIELD_NAME_SIZE = 34
MLG_FIELD_UNITS_SIZE = 10
MLG_FIELD_CATEGORY_SIZE = 34
MLG_MARKER_MESSAGE_SIZE = 50

MLG_U08 = 0
MLG_S08 = 1
MLG_U16 = 2
MLG_S16 = 3
MLG_U32 = 4
MLG_S32 = 5
MLG_S64 = 6
MLG_F32 = 7

MLG_FLOAT = 0
MLG_HEX = 1
MLG_BITS = 2
MLG_DATE = 3
MLG_ON_OFF = 4
MLG_YES_NO = 5
MLG_HIGH_LOW = 6
MLG_ACTIVE_INACTIVE = 7
MLG_TRUE_FALSE = 8

TIMESTAMP_TICKS_PER_SECOND = 100_000
BLOCK_COUNTER_MODULUS = 256

FIELD_STRUCTS = {
    MLG_U08: ">B",
    MLG_S08: ">b",
    MLG_U16: ">H",
    MLG_S16: ">h",
    MLG_U32: ">I",
    MLG_S32: ">i",
    MLG_S64: ">q",
    MLG_F32: ">f",
}
_DATA_BLOCK_HDR_STRUCT = struct.Struct(">BBH")


class MlvlgError(ValueError):
    """Raised when an MLVLG file cannot be encoded or validated safely."""


@dataclass(frozen=True)
class FieldSpec:
    """One scalar MLVLG field descriptor."""

    name: str
    units: str = ""
    category: str = ""
    field_type: int = MLG_F32
    display_style: int = MLG_FLOAT
    scale: float = 1.0
    transform: float = 0.0
    digits: int = 3

    @property
    def data_size(self) -> int:
        try:
            return struct.calcsize(FIELD_STRUCTS[self.field_type])
        except KeyError as error:
            raise MlvlgError(f"unsupported MLVLG field type {self.field_type}") from error


@dataclass(frozen=True)
class ValidationSummary:
    fields: int
    record_length: int
    data_records: int
    marker_records: int

    @property
    def records(self) -> int:
        return self.data_records + self.marker_records


@dataclass(frozen=True)
class PrefixSummary:
    """Validated bytes before the first damaged block of an unfinished file."""

    validation: ValidationSummary
    valid_bytes: int
    tail_error: str | None


def _ascii_text(value: str) -> str:
    replacements = {
        "\u00b0": "deg",
        "\u2103": "degC",
        "\u2013": "-",
        "\u2014": "-",
        "\u2192": "->",
        "\u2190": "<-",
    }
    for source, replacement in replacements.items():
        value = value.replace(source, replacement)
    value = value.replace("\x00", "")
    return value.encode("ascii", "replace").decode("ascii")


def encode_text(value: str, size: int) -> bytes:
    encoded = _ascii_text(value).encode("ascii")
    if len(encoded) >= size:
        raise MlvlgError(f"MLVLG text field exceeds {size - 1} bytes: {value!r}")
    return encoded + bytes(size - len(encoded))


def encode_field(field: FieldSpec) -> bytes:
    if not -128 <= field.digits <= 127:
        raise MlvlgError(f"digits is outside signed-byte range: {field.digits}")
    _ = field.data_size
    result = b"".join(
        (
            struct.pack(">B", field.field_type),
            encode_text(field.name, MLG_FIELD_NAME_SIZE),
            encode_text(field.units, MLG_FIELD_UNITS_SIZE),
            struct.pack(
                ">Bffb",
                field.display_style,
                field.scale,
                field.transform,
                field.digits,
            ),
            encode_text(field.category, MLG_FIELD_CATEGORY_SIZE),
        )
    )
    if len(result) != MLG_FIELD_SIZE:
        raise AssertionError(f"encoded MLVLG field is {len(result)} bytes")
    return result


def decode_text(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace")


def decode_field(descriptor: bytes) -> FieldSpec:
    if len(descriptor) != MLG_FIELD_SIZE:
        raise MlvlgError(f"MLVLG field descriptor must be {MLG_FIELD_SIZE} bytes")
    field_type = descriptor[0]
    if field_type not in FIELD_STRUCTS:
        raise MlvlgError(f"unsupported MLVLG field type {field_type}")
    name_end = 1 + MLG_FIELD_NAME_SIZE
    units_end = name_end + MLG_FIELD_UNITS_SIZE
    scaling_end = units_end + struct.calcsize(">Bffb")
    display_style, scale, transform, digits = struct.unpack(
        ">Bffb", descriptor[units_end:scaling_end]
    )
    return FieldSpec(
        name=decode_text(descriptor[1:name_end]),
        units=decode_text(descriptor[name_end:units_end]),
        category=decode_text(descriptor[scaling_end:MLG_FIELD_SIZE]),
        field_type=field_type,
        display_style=display_style,
        scale=scale,
        transform=transform,
        digits=digits,
    )


def parse_header_and_fields(
    path: Path, data: bytes | memoryview
) -> tuple[int, int, tuple[FieldSpec, ...]]:
    """Validate an MLVLG v2 header and decode its field descriptors from memory."""
    mv = memoryview(data)
    if len(mv) < MLG_HEADER_SIZE:
        raise MlvlgError(f"{path}: truncated MLVLG header")
    (
        file_format,
        version,
        _timestamp,
        info_data_start,
        data_begin,
        declared_record_length,
        field_count,
    ) = struct.unpack_from(">6sHIIIHH", mv, 0)
    if file_format != b"MLVLG\x00":
        raise MlvlgError(f"{path}: invalid MLVLG signature")
    if version != MLG_FORMAT_VERSION:
        raise MlvlgError(f"{path}: unsupported MLVLG version {version}")
    if info_data_start != 0:
        raise MlvlgError(f"{path}: unexpected MLVLG info-data section")
    expected_data_begin = MLG_HEADER_SIZE + field_count * MLG_FIELD_SIZE
    if data_begin != expected_data_begin:
        raise MlvlgError(f"{path}: data begins at {data_begin}, expected {expected_data_begin}")
    if len(mv) < expected_data_begin:
        raise MlvlgError(f"{path}: truncated MLVLG field descriptors")
    descriptors = bytes(mv[MLG_HEADER_SIZE:expected_data_begin])
    fields = tuple(
        decode_field(descriptors[index * MLG_FIELD_SIZE : (index + 1) * MLG_FIELD_SIZE])
        for index in range(field_count)
    )
    actual_record_length = record_length(fields)
    if declared_record_length != actual_record_length:
        raise MlvlgError(
            f"{path}: record length is {declared_record_length}, "
            f"descriptors require {actual_record_length}"
        )
    return data_begin, declared_record_length, fields


def read_fields(path: Path) -> tuple[FieldSpec, ...]:
    """Return the field descriptors declared by an MLVLG header."""

    with Path(path).open("rb") as stream:
        header = stream.read(MLG_HEADER_SIZE)
        if len(header) < MLG_HEADER_SIZE:
            raise MlvlgError(f"{path}: truncated MLVLG header")
        field_count = struct.unpack(">H", header[22:MLG_HEADER_SIZE])[0]
        desc_len = field_count * MLG_FIELD_SIZE
        descriptors = stream.read(desc_len)
    if len(descriptors) < desc_len:
        raise MlvlgError(f"{path}: truncated MLVLG field descriptors")
    return tuple(
        decode_field(descriptors[index * MLG_FIELD_SIZE : (index + 1) * MLG_FIELD_SIZE])
        for index in range(field_count)
    )


def record_length(fields: Iterable[FieldSpec]) -> int:
    return sum(field.data_size for field in fields)


def encode_header(fields: Sequence[FieldSpec], start_timestamp: int) -> bytes:
    if not 0 <= start_timestamp <= 0xFFFFFFFF:
        raise MlvlgError(f"Unix timestamp is outside the MLVLG U32 range: {start_timestamp}")
    if len(fields) > 0xFFFF:
        raise MlvlgError(f"too many MLVLG fields: {len(fields)}")
    data_size = record_length(fields)
    if data_size > 0xFFFF:
        raise MlvlgError(f"MLVLG record is too large: {data_size} bytes")
    data_begin = MLG_HEADER_SIZE + len(fields) * MLG_FIELD_SIZE
    return struct.pack(
        ">6sHIIIHH",
        b"MLVLG",
        MLG_FORMAT_VERSION,
        start_timestamp,
        0,
        data_begin,
        data_size,
        len(fields),
    )


def encode_value(field: FieldSpec, value: float) -> bytes:
    format_string = FIELD_STRUCTS.get(field.field_type)
    if format_string is None:
        raise MlvlgError(f"unsupported MLVLG field type {field.field_type}")
    numeric: int | float
    if field.field_type == MLG_F32:
        try:
            numeric = float(value)
        except (TypeError, ValueError) as error:
            raise MlvlgError(f"field {field.name!r} is not numeric: {value!r}") from error
    elif isinstance(value, bool):
        numeric = int(value)
    elif isinstance(value, int):
        numeric = value
    elif isinstance(value, float) and value.is_integer():
        numeric = int(value)
    else:
        raise MlvlgError(f"integer field {field.name!r} has non-integer value {value!r}")
    try:
        return struct.pack(format_string, numeric)
    except (OverflowError, struct.error) as error:
        raise MlvlgError(
            f"field {field.name!r} value is outside its wire range: {value!r}"
        ) from error


def encode_record_data(fields: Sequence[FieldSpec], values: Sequence[float]) -> bytes:
    if len(values) != len(fields):
        raise MlvlgError(f"record has {len(values)} values for {len(fields)} fields")
    return b"".join(encode_value(field, value) for field, value in zip(fields, values, strict=True))


def encode_data_block(
    fields: Sequence[FieldSpec],
    values: Sequence[float],
    counter: int,
    elapsed_seconds: float,
) -> bytes:
    data = encode_record_data(fields, values)
    return encode_payload_block(data, counter, elapsed_seconds)


def encode_payload_block(data: bytes, counter: int, elapsed_seconds: float) -> bytes:
    """Encode one data block from an already packed record payload."""

    if not math.isfinite(elapsed_seconds) or elapsed_seconds < 0:
        raise MlvlgError(f"elapsed time must be finite and nonnegative: {elapsed_seconds!r}")
    timestamp = round(elapsed_seconds * TIMESTAMP_TICKS_PER_SECOND) & 0xFFFF
    return (
        _DATA_BLOCK_HDR_STRUCT.pack(0, counter % BLOCK_COUNTER_MODULUS, timestamp)
        + data
        + bytes((sum(data) & 0xFF,))
    )


def encode_marker_block(message: str, counter: int, elapsed_seconds: float) -> bytes:
    """Encode one MLVLG v2 type-1 marker block (4-byte header + 50-byte ASCII message).

    Marker blocks have no trailing CRC byte. Text is sanitized to printable
    ASCII, truncated to 49 bytes so at least one NUL terminator remains, and
    NUL-padded to ``MLG_MARKER_MESSAGE_SIZE`` (50 bytes).
    """

    if not math.isfinite(elapsed_seconds) or elapsed_seconds < 0:
        raise MlvlgError(f"elapsed time must be finite and nonnegative: {elapsed_seconds!r}")
    cleaned = _ascii_text(str(message)).replace("\r", " ").replace("\n", " ")
    encoded = cleaned.encode("ascii")[: MLG_MARKER_MESSAGE_SIZE - 1]
    padded = encoded + bytes(MLG_MARKER_MESSAGE_SIZE - len(encoded))
    timestamp = round(elapsed_seconds * TIMESTAMP_TICKS_PER_SECOND) & 0xFFFF
    return (
        b"\x01" + bytes((counter % BLOCK_COUNTER_MODULUS,)) + struct.pack(">H", timestamp) + padded
    )


def decode_marker_block(block: bytes) -> tuple[int, int, str]:
    """Decode a 54-byte MLVLG v2 marker block into ``(counter, timestamp_ticks, message)``."""

    expected_size = 4 + MLG_MARKER_MESSAGE_SIZE
    if len(block) != expected_size:
        raise MlvlgError(f"MLVLG marker block must be {expected_size} bytes, got {len(block)}")
    if block[0] != 1:
        raise MlvlgError(f"expected MLVLG marker block type 1, got {block[0]}")
    counter = block[1]
    timestamp_ticks = struct.unpack_from(">H", block, 2)[0]
    message = decode_text(block[4:])
    return counter, timestamp_ticks, message


class StreamWriter:
    """Write a fixed-schema MLVLG stream without owning the destination."""

    def __init__(
        self,
        destination: BinaryIO,
        fields: Sequence[FieldSpec],
        start_timestamp: int,
    ) -> None:
        self.destination = destination
        self.fields = tuple(fields)
        self.record_length = record_length(self.fields)
        self.data_records = 0
        self.marker_records = 0
        self._counter = 0
        self._last_elapsed: float | None = None
        destination.write(encode_header(self.fields, start_timestamp))
        destination.writelines(encode_field(field) for field in self.fields)
        self._field_count = len(self.fields)
        self._row_struct = struct.Struct(
            ">" + "".join(FIELD_STRUCTS[field.field_type][1:] for field in self.fields)
        )

    def _pack_record_data(self, values: Sequence[float]) -> bytes:
        if len(values) != self._field_count:
            return encode_record_data(self.fields, values)
        try:
            return self._row_struct.pack(*values)
        except (struct.error, TypeError, OverflowError):
            return encode_record_data(self.fields, values)

    def write(self, values: Sequence[float], elapsed_seconds: float) -> None:
        if self._last_elapsed is not None and elapsed_seconds < self._last_elapsed:
            raise MlvlgError(
                f"elapsed time decreased from {self._last_elapsed} to {elapsed_seconds}"
            )
        payload = self._pack_record_data(values)
        self.destination.write(
            encode_payload_block(
                payload,
                self._counter,
                elapsed_seconds,
            )
        )
        self._counter = (self._counter + 1) % BLOCK_COUNTER_MODULUS
        self._last_elapsed = elapsed_seconds
        self.data_records += 1

    def write_marker(self, message: str, elapsed_seconds: float) -> None:
        if self._last_elapsed is not None and elapsed_seconds < self._last_elapsed:
            raise MlvlgError(
                f"elapsed time decreased from {self._last_elapsed} to {elapsed_seconds}"
            )
        self.destination.write(encode_marker_block(message, self._counter, elapsed_seconds))
        self._counter = (self._counter + 1) % BLOCK_COUNTER_MODULUS
        self._last_elapsed = elapsed_seconds
        self.marker_records += 1

    def flush(self) -> None:
        self.destination.flush()


def _descriptor_record_length(descriptors: bytes, field_count: int) -> int:
    total = 0
    for index in range(field_count):
        field_type = descriptors[index * MLG_FIELD_SIZE]
        format_string = FIELD_STRUCTS.get(field_type)
        if format_string is None:
            raise MlvlgError(f"unsupported MLVLG field type {field_type} at index {index}")
        total += struct.calcsize(format_string)
    return total


def _read_mlg_header(path: Path, stream: BinaryIO) -> tuple[int, int, int]:
    header = stream.read(MLG_HEADER_SIZE)
    if len(header) != MLG_HEADER_SIZE:
        raise MlvlgError(f"{path}: truncated MLVLG header")
    (
        file_format,
        version,
        _timestamp,
        info_data_start,
        data_begin,
        declared_record_length,
        field_count,
    ) = struct.unpack(">6sHIIIHH", header)
    if file_format != b"MLVLG\x00":
        raise MlvlgError(f"{path}: invalid MLVLG signature")
    if version != MLG_FORMAT_VERSION:
        raise MlvlgError(f"{path}: unsupported MLVLG version {version}")
    if info_data_start != 0:
        raise MlvlgError(f"{path}: unexpected MLVLG info-data section")
    expected_data_begin = MLG_HEADER_SIZE + field_count * MLG_FIELD_SIZE
    if data_begin != expected_data_begin:
        raise MlvlgError(f"{path}: data begins at {data_begin}, expected {expected_data_begin}")
    descriptors = stream.read(field_count * MLG_FIELD_SIZE)
    if len(descriptors) != field_count * MLG_FIELD_SIZE:
        raise MlvlgError(f"{path}: truncated MLVLG field descriptors")
    actual_record_length = _descriptor_record_length(descriptors, field_count)
    if declared_record_length != actual_record_length:
        raise MlvlgError(
            f"{path}: record length is {declared_record_length}, "
            f"descriptors require {actual_record_length}"
        )
    return data_begin, declared_record_length, field_count


def _read_mlg_block(
    path: Path,
    stream: BinaryIO,
    declared_record_length: int,
    block_counter: int,
    data_records: int,
) -> tuple[int, int] | None:
    prefix = stream.read(4)
    if not prefix:
        return None
    if len(prefix) != 4:
        raise MlvlgError(f"{path}: truncated MLVLG block header")
    block_type, counter = prefix[0], prefix[1]
    if counter != block_counter % BLOCK_COUNTER_MODULUS:
        raise MlvlgError(f"{path}: invalid block counter at block {block_counter}")
    if block_type == 0:
        data = stream.read(declared_record_length)
        crc = stream.read(1)
        if len(data) != declared_record_length or len(crc) != 1:
            raise MlvlgError(f"{path}: truncated MLVLG data block")
        if sum(data) & 0xFF != crc[0]:
            raise MlvlgError(f"{path}: CRC mismatch at data record {data_records}")
        return 0, 4 + declared_record_length + 1
    if block_type == 1:
        message = stream.read(MLG_MARKER_MESSAGE_SIZE)
        if len(message) != MLG_MARKER_MESSAGE_SIZE:
            raise MlvlgError(f"{path}: truncated MLVLG marker block")
        return 1, 4 + MLG_MARKER_MESSAGE_SIZE
    raise MlvlgError(f"{path}: unsupported MLVLG block type {block_type}")


def _scan_mlg(path: Path, *, require_data: bool, allow_tail: bool) -> PrefixSummary:
    path = Path(path)
    with path.open("rb") as stream:
        data_begin, declared_record_length, field_count = _read_mlg_header(path, stream)
        data_records = 0
        marker_records = 0
        block_counter = 0
        valid_bytes = data_begin
        tail_error: str | None = None
        while True:
            try:
                parsed = _read_mlg_block(
                    path, stream, declared_record_length, block_counter, data_records
                )
            except MlvlgError as error:
                if not allow_tail:
                    raise
                tail_error = str(error)
                break
            if parsed is None:
                break
            block_type, block_size = parsed
            if block_type == 0:
                data_records += 1
            else:
                marker_records += 1
            block_counter += 1
            valid_bytes += block_size

    if require_data and data_records == 0:
        raise MlvlgError(f"{path}: MLVLG contains no data records")
    return PrefixSummary(
        validation=ValidationSummary(
            fields=field_count,
            record_length=declared_record_length,
            data_records=data_records,
            marker_records=marker_records,
        ),
        valid_bytes=valid_bytes,
        tail_error=tail_error,
    )


def validate_mlg(path: Path, *, require_data: bool = True) -> ValidationSummary:
    return _scan_mlg(path, require_data=require_data, allow_tail=False).validation


def scan_mlg_prefix(path: Path, *, require_data: bool = True) -> PrefixSummary:
    """Inspect a retained prefix without modifying the source or skipping bad blocks."""
    return _scan_mlg(path, require_data=require_data, allow_tail=True)
