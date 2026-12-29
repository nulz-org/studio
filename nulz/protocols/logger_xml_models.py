"""Data models and raw byte decoding for RomRaider ``logger_*.xml`` definitions."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from typing import Literal

from nulz import units as unit_conv
from nulz.protocols.base import ConversionSpec, ProtocolParameter
from nulz.protocols.logger_xml_computed import (
    CompiledComputedExpr,
    can_resolve_ref_unit,
    compile_computed_expr,
)
from nulz.rom.defs import eval_scaling_expr, normalize_endian, normalize_storage_type

_FORMAT_DECIMALS_RE = re.compile(r"\.([0#]+)")
_INT_STORAGE_RE = re.compile(r"(u?int)(\d+)")

_STORAGE_WIDTHS: dict[str, int] = {
    "uint8": 1,
    "int8": 1,
    "uint16": 2,
    "int16": 2,
    "uint24": 3,
    "int24": 3,
    "uint32": 4,
    "int32": 4,
    "float": 4,
}

# storage_type -> (byte_width, struct_format_char_or_none_for_int_from_bytes, signed)
_SCALAR_FORMATS: dict[str, tuple[int, str | None, bool]] = {
    "float": (4, "f", True),
    "uint8": (1, "B", False),
    "int8": (1, "b", True),
    "uint16": (2, "H", False),
    "int16": (2, "h", True),
    "uint24": (3, None, False),
    "int24": (3, None, True),
    "uint32": (4, "I", False),
    "int32": (4, "i", True),
}


def _storage_type_for_length(length: int) -> str:
    n = max(1, int(length))
    return {1: "uint8", 2: "uint16", 3: "uint24", 4: "uint32"}.get(n, f"uint{n * 8}")


def _digits_from_format(fmt: str | None, default: int = 2) -> int:
    if fmt is None or not fmt:
        return default
    m = _FORMAT_DECIMALS_RE.search(fmt)
    if m:
        return min(6, len(m.group(1)))
    if fmt.strip() in ("0", "#"):
        return 0
    return default


def _normalize_logger_storage_type(raw_st: str) -> str:
    st = (raw_st or "").strip().lower()
    if not st:
        return ""
    if st in _STORAGE_WIDTHS:
        return st
    m = _INT_STORAGE_RE.fullmatch(st)
    if m is not None:
        bits = int(m.group(2))
        if bits >= 8 and bits % 8 == 0:
            return st
    return normalize_storage_type(st)


def _capability_matches(
    capability_bytes: bytes | None,
    byte_index: int | None,
    bit_index: int | None,
    *,
    allow_unfiltered: bool = False,
) -> bool:
    if byte_index is None or bit_index is None:
        return True
    if capability_bytes is None:
        return allow_unfiltered
    # RomRaider ecubyteindex indexes into ecuInitBytes (SSM ECU Init response payload[1:]
    # after 0xEA/0xFF, where bytes 0..2 are SSM ID, 3..7 are ECU ID, and 8+ are capability bytes).
    if byte_index < 0 or byte_index >= len(capability_bytes):
        return False
    if bit_index < 0 or bit_index > 7:
        return False
    return bool(capability_bytes[byte_index] & (1 << bit_index))


@dataclass(frozen=True)
class LoggerConversionDef:
    """One ``<conversion>`` child inside a RomRaider logger parameter."""

    units: str
    expr: str = "x"
    format: str = "0.00"
    storage_type: str | None = None
    endian: str = "big"
    gauge_min: float | None = None
    gauge_max: float | None = None

    @property
    def digits(self) -> int:
        return _digits_from_format(self.format, default=2)

    def resolved_storage_type(self, byte_length: int = 1) -> str:
        if self.storage_type is not None and self.storage_type:
            return self.storage_type
        return _storage_type_for_length(byte_length)

    def resolved_length(self, declared_length: int, *, length_explicit: bool = True) -> int:
        if length_explicit:
            return max(1, int(declared_length))
        if (
            self.storage_type is not None
            and self.storage_type
            and self.storage_type in _STORAGE_WIDTHS
        ):
            return _STORAGE_WIDTHS[self.storage_type]
        return max(1, int(declared_length))

    def to_spec(self, byte_length: int = 1) -> ConversionSpec:
        return ConversionSpec(
            units=self.units,
            expr=self.expr,
            digits=self.digits,
            storage_type=self.resolved_storage_type(byte_length),
            gauge_min=self.gauge_min,
            gauge_max=self.gauge_max,
        )

    def evaluate(self, raw_value: float) -> float:
        return float(eval_scaling_expr(self.expr, float(raw_value)))


def _select_conversion_from_tuple(
    conversions: tuple[LoggerConversionDef, ...],
    *,
    unit_system: str,
    preferred_unit: str | None,
    fallback_format: str,
) -> LoggerConversionDef:
    if not conversions:
        return LoggerConversionDef(units="", expr="x", format=fallback_format)
    if preferred_unit is not None and preferred_unit:
        want = unit_conv.normalize_unit_key(preferred_unit) or preferred_unit.strip().lower()
        for conv in conversions:
            ck = unit_conv.normalize_unit_key(conv.units) or conv.units.strip().lower()
            if ck == want:
                return conv
    want_imperial = unit_conv.normalize_unit_system(unit_system) == "imperial"
    for conv in conversions:
        if want_imperial and unit_conv.is_imperial_unit(conv.units):
            return conv
        if not want_imperial and unit_conv.is_metric_unit(conv.units):
            return conv
    return conversions[0]


@dataclass(frozen=True)
class LoggerParamDef:
    """Standard RomRaider ``<parameter id="P*">`` definition."""

    id: str
    name: str
    description: str = ""
    address: int | None = None
    length: int = 1
    length_explicit: bool = False
    bit: int | None = None
    ecu_byte_index: int | None = None
    ecu_bit: int | None = None
    target: int = 1
    conversions: tuple[LoggerConversionDef, ...] = ()
    depends_refs: tuple[str, ...] = ()

    def select_conversion(
        self,
        *,
        unit_system: str = "metric",
        preferred_unit: str | None = None,
    ) -> LoggerConversionDef:
        return _select_conversion_from_tuple(
            self.conversions,
            unit_system=unit_system,
            preferred_unit=preferred_unit,
            fallback_format="0",
        )

    def to_protocol_parameter(
        self,
        *,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
    ) -> ProtocolParameter:
        conv = self.select_conversion(unit_system=unit_system)
        eff_len = conv.resolved_length(self.length, length_explicit=self.length_explicit)
        eff_st = conv.resolved_storage_type(eff_len)
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Parameters",
            unit=conv.units,
            digits=conv.digits,
            numeric=True,
            description=self.description or f"{self.id}: {self.name}",
            logparam=self.id,
            address=self.address,
            length=eff_len,
            bit=self.bit,
            storage_type=eff_st,
            endian=conv.endian,
            conversions=tuple(c.to_spec(eff_len) for c in self.conversions),
            ecu_byte_index=self.ecu_byte_index,
            ecu_bit=self.ecu_bit,
        )


@dataclass(frozen=True)
class LoggerEcuAddressDef:
    """One ``<ecu id="...">`` binding inside an ``<ecuparam id="E*">``."""

    ecu_ids: tuple[str, ...]
    address: int
    length: int = 1
    length_explicit: bool = False
    bit: int | None = None


@dataclass(frozen=True)
class LoggerEcuParamDef:
    """Extended RAM ``<ecuparam id="E*">`` definition matched by ECU ID."""

    id: str
    name: str
    description: str = ""
    target: int = 1
    ecu_bindings: tuple[LoggerEcuAddressDef, ...] = ()
    conversions: tuple[LoggerConversionDef, ...] = ()

    def binding_for_ecu(self, ecu_id: str | None) -> LoggerEcuAddressDef | None:
        if ecu_id is None or not ecu_id:
            return None
        needle = ecu_id.strip().upper()
        if not needle:
            return None
        for b in self.ecu_bindings:
            if needle in b.ecu_ids:
                return b
        return None

    def select_conversion(
        self,
        *,
        unit_system: str = "metric",
        preferred_unit: str | None = None,
    ) -> LoggerConversionDef:
        return _select_conversion_from_tuple(
            self.conversions,
            unit_system=unit_system,
            preferred_unit=preferred_unit,
            fallback_format="0.00",
        )

    def to_protocol_parameter(
        self,
        ecu_id: str,
        *,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
    ) -> ProtocolParameter | None:
        binding = self.binding_for_ecu(ecu_id)
        if binding is None:
            return None
        conv = self.select_conversion(unit_system=unit_system)
        eff_len = conv.resolved_length(
            binding.length,
            length_explicit=binding.length_explicit,
        )
        eff_st = conv.resolved_storage_type(eff_len)
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Extended RAM",
            unit=conv.units,
            digits=conv.digits,
            numeric=True,
            description=self.description or f"{self.id}: {self.name} (RAM 0x{binding.address:06X})",
            logparam=self.id,
            address=binding.address,
            length=eff_len,
            bit=binding.bit,
            storage_type=eff_st,
            endian=conv.endian,
            conversions=tuple(c.to_spec(eff_len) for c in self.conversions),
        )


@dataclass(frozen=True)
class LoggerSwitchDef:
    """Binary ``<switch id="S*">`` definition."""

    id: str
    name: str
    description: str = ""
    address: int = 0
    bit: int = 0
    ecu_byte_index: int | None = None
    ecu_bit: int | None = None
    target: int = 1

    @property
    def effective_ecu_bit(self) -> int | None:
        """Resolve capability bit index, defaulting to ``bit`` when ``ecu_byte_index`` is set."""
        if self.ecu_byte_index is not None and self.ecu_bit is None:
            return self.bit
        return self.ecu_bit

    def to_protocol_parameter(self, *, protocol_prefix: str = "ssm") -> ProtocolParameter:
        return ProtocolParameter(
            key=f"{protocol_prefix}:{self.id}",
            param_id=self.id,
            label=self.name,
            group=f"{protocol_prefix.upper()} Switches",
            unit="bool",
            digits=0,
            numeric=True,
            description=self.description or f"{self.id}: {self.name}",
            logparam=self.id,
            address=self.address,
            length=1,
            bit=self.bit,
            storage_type="uint8",
            ecu_byte_index=self.ecu_byte_index,
            ecu_bit=self.effective_ecu_bit,
        )


@dataclass(frozen=True)
class LoggerDtcDef:
    """RomRaider ``<dtcode>`` entry (Subaru SSM temporary/stored bit addresses)."""

    id: str
    name: str
    description: str = ""
    tmp_addr: int | None = None
    mem_addr: int | None = None
    bit: int = 0

    @property
    def dtc_code(self) -> str:
        first = self.name.strip().split(" ", 1)[0].strip().upper()
        if (
            len(first) == 5
            and first[0] in ("P", "C", "B", "U")
            and all(ch in "0123456789ABCDEF" for ch in first[1:])
        ):
            return first
        return self.id


LoggerResolvedItem = tuple[
    ProtocolParameter,
    LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef,
]


@dataclass(frozen=True)
class LoggerXmlDefinition:
    """Parsed RomRaider ``logger_*.xml`` document for one protocol (default SSM)."""

    protocol_id: str = "SSM"
    version: str = ""
    source_path: str = ""
    parameters: tuple[LoggerParamDef, ...] = ()
    ecu_params: tuple[LoggerEcuParamDef, ...] = ()
    switches: tuple[LoggerSwitchDef, ...] = ()
    dtcodes: tuple[LoggerDtcDef, ...] = ()

    def _collect_standard_params(  # noqa: PLR0913
        self,
        *,
        capability_bytes: bytes | None,
        protocol_prefix: str,
        unit_system: str,
        target_mask: int | None,
        allow_unfiltered: bool,
        seen_keys: set[str],
    ) -> list[LoggerResolvedItem]:
        out: list[LoggerResolvedItem] = []
        for p in self.parameters:
            if target_mask is not None and not (p.target & target_mask):
                continue
            if p.address is None:
                continue
            if not _capability_matches(
                capability_bytes,
                p.ecu_byte_index,
                p.ecu_bit,
                allow_unfiltered=allow_unfiltered,
            ):
                continue
            pp = p.to_protocol_parameter(
                protocol_prefix=protocol_prefix,
                unit_system=unit_system,
            )
            if pp.key not in seen_keys:
                seen_keys.add(pp.key)
                out.append((pp, p))
        return out

    def _computed_candidates(  # noqa: PLR0913
        self,
        *,
        capability_bytes: bytes | None,
        protocol_prefix: str,
        unit_system: str,
        target_mask: int | None,
        allow_unfiltered: bool,
        seen_keys: set[str],
    ) -> list[tuple[LoggerParamDef, CompiledComputedExpr, tuple[str, ...]]]:
        candidates: list[tuple[LoggerParamDef, CompiledComputedExpr, tuple[str, ...]]] = []
        for p in self.parameters:
            if p.address is not None or not p.depends_refs:
                continue
            if target_mask is not None and not (p.target & target_mask):
                continue
            if not _capability_matches(
                capability_bytes,
                p.ecu_byte_index,
                p.ecu_bit,
                allow_unfiltered=allow_unfiltered,
            ):
                continue
            if f"{protocol_prefix}:{p.id}" in seen_keys:
                continue
            conv = p.select_conversion(unit_system=unit_system)
            try:
                compiled = compile_computed_expr(conv.expr, p.depends_refs)
            except ValueError:
                continue
            req_ids = tuple(dict.fromkeys((*p.depends_refs, *compiled.param_ids)))
            candidates.append((p, compiled, req_ids))
        return candidates

    @staticmethod
    def _computed_deps_ready(
        compiled: CompiledComputedExpr,
        req_ids: tuple[str, ...],
        by_id: dict[str, LoggerResolvedItem],
        by_id_ci: dict[str, LoggerResolvedItem],
    ) -> bool:
        if not all((dep_id in by_id or dep_id.lower() in by_id_ci) for dep_id in req_ids):
            return False
        for ref in compiled.refs:
            dep_item = by_id.get(ref.param_id) or by_id_ci.get(ref.param_id.lower())
            if dep_item is None or not can_resolve_ref_unit(
                dep_item[1], ref.unit, by_id=by_id, by_id_ci=by_id_ci
            ):
                return False
        return True

    def _collect_computed_params(  # noqa: PLR0913
        self,
        resolved_items: list[LoggerResolvedItem],
        *,
        capability_bytes: bytes | None,
        protocol_prefix: str,
        unit_system: str,
        target_mask: int | None,
        allow_unfiltered: bool,
        seen_keys: set[str],
    ) -> list[LoggerResolvedItem]:
        by_id: dict[str, LoggerResolvedItem] = {item[1].id: item for item in resolved_items}
        by_id_ci: dict[str, LoggerResolvedItem] = {
            item[1].id.lower(): item for item in resolved_items
        }
        pending = self._computed_candidates(
            capability_bytes=capability_bytes,
            protocol_prefix=protocol_prefix,
            unit_system=unit_system,
            target_mask=target_mask,
            allow_unfiltered=allow_unfiltered,
            seen_keys=seen_keys,
        )
        out: list[LoggerResolvedItem] = []
        while pending:
            next_pending: list[tuple[LoggerParamDef, CompiledComputedExpr, tuple[str, ...]]] = []
            progressed = False
            for p, compiled, req_ids in pending:
                if f"{protocol_prefix}:{p.id}" in seen_keys:
                    continue
                if self._computed_deps_ready(compiled, req_ids, by_id, by_id_ci):
                    pp = p.to_protocol_parameter(
                        protocol_prefix=protocol_prefix,
                        unit_system=unit_system,
                    )
                    seen_keys.add(pp.key)
                    item: LoggerResolvedItem = (pp, p)
                    out.append(item)
                    by_id[p.id] = item
                    by_id_ci.setdefault(p.id.lower(), item)
                    progressed = True
                else:
                    next_pending.append((p, compiled, req_ids))
            if not progressed:
                break
            pending = next_pending
        return out

    def _collect_ecu_params(
        self,
        ecu_id: str,
        *,
        protocol_prefix: str,
        unit_system: str,
        target_mask: int | None,
        seen_keys: set[str],
    ) -> list[LoggerResolvedItem]:
        out: list[LoggerResolvedItem] = []
        for ep in self.ecu_params:
            if target_mask is not None and not (ep.target & target_mask):
                continue
            resolved = ep.to_protocol_parameter(
                ecu_id,
                protocol_prefix=protocol_prefix,
                unit_system=unit_system,
            )
            if resolved is not None and resolved.key not in seen_keys:
                seen_keys.add(resolved.key)
                out.append((resolved, ep))
        return out

    def _collect_switches(
        self,
        *,
        capability_bytes: bytes | None,
        protocol_prefix: str,
        target_mask: int | None,
        allow_unfiltered: bool,
        seen_keys: set[str],
    ) -> list[LoggerResolvedItem]:
        out: list[LoggerResolvedItem] = []
        for sw in self.switches:
            if target_mask is not None and not (sw.target & target_mask):
                continue
            if not _capability_matches(
                capability_bytes,
                sw.ecu_byte_index,
                sw.effective_ecu_bit,
                allow_unfiltered=allow_unfiltered,
            ):
                continue
            sp = sw.to_protocol_parameter(protocol_prefix=protocol_prefix)
            if sp.key not in seen_keys:
                seen_keys.add(sp.key)
                out.append((sp, sw))
        return out

    def resolve_parameters_for_ecu(  # noqa: PLR0913
        self,
        *,
        ecu_id: str | None = None,
        capability_bytes: bytes | None = None,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
        include_switches: bool = True,
        target_mask: int | None = None,
        include_computed: bool = True,
        allow_unfiltered: bool = False,
    ) -> tuple[LoggerResolvedItem, ...]:
        """Resolve active ``(ProtocolParameter, defn)`` pairs matching ECU/target/capabilities."""
        seen_keys: set[str] = set()
        out = self._collect_standard_params(
            capability_bytes=capability_bytes,
            protocol_prefix=protocol_prefix,
            unit_system=unit_system,
            target_mask=target_mask,
            allow_unfiltered=allow_unfiltered,
            seen_keys=seen_keys,
        )
        if ecu_id is not None and ecu_id:
            out.extend(
                self._collect_ecu_params(
                    ecu_id,
                    protocol_prefix=protocol_prefix,
                    unit_system=unit_system,
                    target_mask=target_mask,
                    seen_keys=seen_keys,
                )
            )
        if include_switches:
            out.extend(
                self._collect_switches(
                    capability_bytes=capability_bytes,
                    protocol_prefix=protocol_prefix,
                    target_mask=target_mask,
                    allow_unfiltered=allow_unfiltered,
                    seen_keys=seen_keys,
                )
            )
        if include_computed:
            out.extend(
                self._collect_computed_params(
                    out,
                    capability_bytes=capability_bytes,
                    protocol_prefix=protocol_prefix,
                    unit_system=unit_system,
                    target_mask=target_mask,
                    allow_unfiltered=allow_unfiltered,
                    seen_keys=seen_keys,
                )
            )
        return tuple(out)

    def parameters_for_ecu(  # noqa: PLR0913
        self,
        *,
        ecu_id: str | None = None,
        capability_bytes: bytes | None = None,
        protocol_prefix: str = "ssm",
        unit_system: str = "metric",
        include_switches: bool = True,
        target_mask: int | None = None,
        include_computed: bool = True,
        allow_unfiltered: bool = False,
    ) -> tuple[ProtocolParameter, ...]:
        """Resolve active ``P*``, ECU-matched ``E*``, and ``S*`` parameters."""
        return tuple(
            pp
            for pp, _defn in self.resolve_parameters_for_ecu(
                ecu_id=ecu_id,
                capability_bytes=capability_bytes,
                protocol_prefix=protocol_prefix,
                unit_system=unit_system,
                include_switches=include_switches,
                target_mask=target_mask,
                include_computed=include_computed,
                allow_unfiltered=allow_unfiltered,
            )
        )

    def param_by_id(
        self,
        param_id: str,
        *,
        target_mask: int | None = None,
    ) -> LoggerParamDef | LoggerEcuParamDef | LoggerSwitchDef | None:
        want = param_id.strip()
        for p in self.parameters:
            if p.id == want and (target_mask is None or (p.target & target_mask)):
                return p
        for ep in self.ecu_params:
            if ep.id == want and (target_mask is None or (ep.target & target_mask)):
                return ep
        for sw in self.switches:
            if sw.id == want and (target_mask is None or (sw.target & target_mask)):
                return sw
        return None


def decode_logger_raw_bytes(
    raw: bytes,
    *,
    storage_type: str = "",
    endian: str = "big",
    bit: int | None = None,
) -> float:
    """Decode raw ECU bytes into a scalar numeric value before JEP conversion."""
    if not raw:
        raise ValueError("cannot decode empty logger raw bytes")
    be = normalize_endian(endian, default="big") == "big"
    byteorder: Literal["big", "little"] = "big" if be else "little"
    if bit is not None:
        bit_i = int(bit)
        if bit_i < 0 or bit_i >= len(raw) * 8:
            raise ValueError(f"bit index {bit_i} out of range for {len(raw)}-byte value")
        val_int = int.from_bytes(raw, byteorder=byteorder, signed=False)
        return 1.0 if (val_int & (1 << bit_i)) else 0.0
    st = (storage_type or "").strip().lower()
    st = _storage_type_for_length(len(raw)) if not st else _normalize_logger_storage_type(st)
    spec = _SCALAR_FORMATS.get(st)
    if spec is not None:
        width, fmt_char, signed = spec
        if len(raw) < width:
            raise ValueError(f"{st} storage_type requires {width} bytes, got {len(raw)}")
        if fmt_char is not None:
            prefix = ">" if (be or width == 1) else "<"
            return float(struct.unpack(prefix + fmt_char, raw[:width])[0])
        return float(int.from_bytes(raw[:width], byteorder=byteorder, signed=signed))
    m = _INT_STORAGE_RE.fullmatch(st)
    if m is not None:
        width = int(m.group(2)) // 8
        if len(raw) < width:
            raise ValueError(f"{st} storage_type requires {width} bytes, got {len(raw)}")
        return float(int.from_bytes(raw[:width], byteorder=byteorder, signed=st.startswith("int")))
    return float(int.from_bytes(raw, byteorder=byteorder, signed=st.startswith("int")))


def format_logger_xml_summary(defn: LoggerXmlDefinition) -> str:
    """Format a concise human-readable summary of a loaded RomRaider ``logger.xml``."""
    proto = defn.protocol_id or "SSM"
    header = f"{proto} v{defn.version}" if defn.version else proto
    p_cnt = len(defn.parameters)
    e_cnt = len(defn.ecu_params)
    s_cnt = len(defn.switches)
    d_cnt = len(defn.dtcodes)
    p_lbl = "param" if p_cnt == 1 else "params"
    s_lbl = "switch" if s_cnt == 1 else "switches"
    d_lbl = "DTC" if d_cnt == 1 else "DTCs"
    return f"{header} \u00b7 {p_cnt} {p_lbl}, {e_cnt} extended, {s_cnt} {s_lbl}, {d_cnt} {d_lbl}"


__all__ = [
    "LoggerConversionDef",
    "LoggerDtcDef",
    "LoggerEcuAddressDef",
    "LoggerEcuParamDef",
    "LoggerParamDef",
    "LoggerResolvedItem",
    "LoggerSwitchDef",
    "LoggerXmlDefinition",
    "decode_logger_raw_bytes",
    "format_logger_xml_summary",
]
