"""ISO 14229-1 UDS constants, DID parameter descriptors, and helper functions."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nulz_studio_sdk.protocols import ProtocolError, ProtocolParameter

if TYPE_CHECKING:
    from collections.abc import Callable

UDS_DEFAULT_TX_ID = 0x7E0
UDS_DEFAULT_RX_ID = 0x7E8

UDS_SESSION_DEFAULT = 0x01
UDS_SESSION_PROGRAMMING = 0x02
UDS_SESSION_EXTENDED = 0x03

UDS_DDDI_DEFAULT_ID = 0xF200


@dataclass(frozen=True)
class UdsDidSpec:
    """Descriptor for a UDS DID (0x22) or memory-backed parameter (0x2C/0x23)."""

    key: str
    label: str
    group: str = "UDS"
    unit: str = ""
    digits: int = 2
    did: int | None = None
    ram_address: int | None = None
    length: int = 1
    signed: bool = False
    endian: str = "big"
    scale: float = 1.0
    offset: float = 0.0
    decoder: Callable[[bytes], float] | None = None
    logparam: str | None = None
    description: str = ""

    def decode(self, raw: bytes) -> float:
        if len(raw) < self.length:
            raise ProtocolError(
                f"parameter {self.key!r} expected {self.length} bytes, got {len(raw)}"
            )
        chunk = raw[: self.length]
        if self.decoder is not None:
            return float(self.decoder(chunk))
        if self.length == 1:
            val = struct.unpack(">b" if self.signed else ">B", chunk)[0]
        elif self.length == 2:
            fmt = (">" if self.endian == "big" else "<") + ("h" if self.signed else "H")
            val = struct.unpack(fmt, chunk)[0]
        elif self.length == 4:
            fmt = (">" if self.endian == "big" else "<") + ("i" if self.signed else "I")
            val = struct.unpack(fmt, chunk)[0]
        else:
            val = int.from_bytes(
                chunk,
                byteorder="big" if self.endian == "big" else "little",
                signed=self.signed,
            )
        return float(val) * self.scale + self.offset

    def to_parameter(self, prefix: str = "uds") -> ProtocolParameter:
        param_id = (
            f"22_{self.did:04X}"
            if self.did is not None
            else (f"RAM_{self.ram_address:08X}" if self.ram_address is not None else self.key)
        )
        return ProtocolParameter(
            key=f"{prefix}:{self.key}" if not self.key.startswith(f"{prefix}:") else self.key,
            param_id=param_id,
            label=self.label,
            group=self.group,
            unit=self.unit,
            digits=self.digits,
            numeric=True,
            description=self.description or f"UDS {param_id}",
            logparam=self.logparam,
            address=self.ram_address if self.ram_address is not None else self.did,
            length=self.length,
            endian=self.endian,
        )


UDS_STANDARD_INFO_DIDS: dict[str, int] = {
    "vin": 0xF190,
    "ecu_hw_number": 0xF191,
    "ecu_sw_number": 0xF195,
    "part_number": 0xF187,
    "cal_id": 0xF181,
}


def _decode_dtc_status_label(status_byte: int) -> str:
    if status_byte & 0x08:
        return "confirmed"
    if status_byte & 0x04:
        return "pending"
    if status_byte & 0x01:
        return "active"
    return "stored"


def _clean_ascii(raw: bytes) -> str:
    return bytes(b for b in raw if 0x20 <= b <= 0x7E).decode("ascii", errors="ignore").strip()


__all__ = [
    "UDS_DDDI_DEFAULT_ID",
    "UDS_DEFAULT_RX_ID",
    "UDS_DEFAULT_TX_ID",
    "UDS_SESSION_DEFAULT",
    "UDS_SESSION_EXTENDED",
    "UDS_SESSION_PROGRAMMING",
    "UDS_STANDARD_INFO_DIDS",
    "UdsDidSpec",
    "_clean_ascii",
    "_decode_dtc_status_label",
]
