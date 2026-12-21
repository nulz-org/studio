"""Layer 0: Canonical ChannelDef, semantic tags, bit extraction, and ValueCodec.

Strictly toolkit-free pure Python with zero third-party dependencies so it can
be reused identically across GUI live decoding, headless CLI, log replay, and
offline platform tooling.
"""

from __future__ import annotations

import ast
from bisect import bisect_right
from dataclasses import dataclass, field
import math
import operator
from typing import Any, Callable, Literal, Mapping, Sequence

from nulz.channels import ChannelSpec, sanitize_alias

ChannelKind = Literal["numeric", "enum", "bitmask", "packed", "text"]
ByteOrder = Literal["big", "little"]
BitNumbering = Literal["msb0", "lsb0", "dbc_motorola"]

STANDARD_SEMANTICS: frozenset[str] = frozenset({
    # Core engine & vehicle kinematics
    "engine_speed",
    "vehicle_speed",
    "throttle_pos",
    "accel_pedal_pos",
    "engine_load",
    "coolant_temp",
    "intake_air_temp",
    "oil_temp",
    "battery_voltage",
    "manifold_pressure",
    "baro_pressure",
    "maf_total",
    "ignition_timing",
    # Fueling & knock
    "afr_b1",
    "afr_b2",
    "lambda_b1",
    "lambda_b2",
    "target_afr",
    "stft_b1",
    "stft_b2",
    "ltft_b1",
    "ltft_b2",
    "total_fuel_trim_b1",
    "total_fuel_trim_b2",
    "knock_retard",
    "knock_count",
    # Drivetrain & vehicle dynamics
    "gear_current",
    "gear_target",
    "selector_position",
    "brake_switch",
    "steering_angle",
    "lateral_g",
    "longitudinal_g",
    "yaw_rate",
    "wheel_speed_fl",
    "wheel_speed_fr",
    "wheel_speed_rl",
    "wheel_speed_rr",
    # Runtime calibration & feature context
    "active_map_slot",
    "fuel_blend_pct",
    "launch_control_phase",
    "rotational_idle_phase",
})


def _sign_extend(raw: int, bit_length: int) -> int:
    sign_bit = 1 << (bit_length - 1)
    if raw & sign_bit:
        return raw - (1 << bit_length)
    return raw


def extract_bits(
    data: bytes | bytearray | memoryview,
    *,
    offset: int | None = None,
    width: int | None = None,
    bit_offset: int | None = None,
    bit_length: int | None = None,
    byte_order: ByteOrder = "big",
    bit_numbering: BitNumbering = "msb0",
    signed: bool = False,
) -> int | None:
    """Extract a signed or unsigned integer from a payload byte buffer.

    Supports both byte-aligned descriptors (``offset`` + ``width``) and
    bit-level descriptors (``bit_offset`` + ``bit_length``) under three
    bit-numbering conventions:

    - ``"msb0"``: bit 0 is MSB (bit 7) of byte 0; bit ``8*B + (7 - b)`` is
      bit ``b`` of byte ``B``. Ideal for big-endian packed CAN words/nibbles.
    - ``"lsb0"``: Intel little-endian bit index (bit 0 is LSB of byte 0).
    - ``"dbc_motorola"``: Vector CANdb++ Motorola sawtooth ``@0`` where
      ``bit_offset`` is the MSB position in ``byte*8 + bit_in_byte`` form.
    """
    nbytes = len(data)
    if byte_order not in ("big", "little"):
        raise ValueError(f"unsupported byte_order: {byte_order!r}")
    has_byte = offset is not None or width is not None
    has_bit = bit_offset is not None or bit_length is not None
    if has_byte and has_bit:
        raise ValueError("specify either (offset, width) or (bit_offset, bit_length), not both")
    if has_byte:
        if offset is None or width is None:
            raise ValueError("both offset and width are required for byte-aligned extraction")
        if offset < 0 or width <= 0 or offset + width > nbytes:
            return None
        return int.from_bytes(
            data[offset : offset + width],
            "little" if byte_order == "little" else "big",
            signed=signed,
        )

    if bit_offset is None or bit_length is None:
        raise ValueError("either (offset, width) or (bit_offset, bit_length) is required")
    if bit_numbering == "msb0" and byte_order != "big":
        raise ValueError("bit_numbering='msb0' requires byte_order='big'")
    if bit_numbering == "lsb0" and byte_order != "little":
        raise ValueError("bit_numbering='lsb0' requires byte_order='little'")
    if bit_numbering == "dbc_motorola" and byte_order != "big":
        raise ValueError("bit_numbering='dbc_motorola' requires byte_order='big'")
    if bit_length <= 0 or bit_length > 64 or bit_offset < 0:
        return None

    # Fast byte-aligned path when bit_offset and bit_length align cleanly.
    if bit_length in (8, 16, 24, 32, 64) and (
        (bit_numbering == "msb0" and bit_offset % 8 == 0 and byte_order == "big")
        or (bit_numbering == "lsb0" and bit_offset % 8 == 0 and byte_order == "little")
    ):
        byte_off = bit_offset // 8
        byte_w = bit_length // 8
        if byte_off + byte_w > nbytes:
            return None
        return int.from_bytes(
            data[byte_off : byte_off + byte_w],
            "little" if byte_order == "little" else "big",
            signed=signed,
        )

    if bit_numbering == "lsb0":
        end_bit = bit_offset + bit_length
        if (end_bit + 7) // 8 > nbytes:
            return None
        raw = 0
        for i in range(bit_length):
            pos = bit_offset + i
            bit = (data[pos >> 3] >> (pos & 7)) & 1
            raw |= bit << i
        return _sign_extend(raw, bit_length) if signed else raw

    if bit_numbering == "msb0":
        end_bit = bit_offset + bit_length
        if (end_bit + 7) // 8 > nbytes:
            return None
        raw = 0
        for i in range(bit_length):
            pos = bit_offset + i
            byte_idx = pos >> 3
            bit_in_byte = 7 - (pos & 7)
            bit = (data[byte_idx] >> bit_in_byte) & 1
            raw = (raw << 1) | bit
        return _sign_extend(raw, bit_length) if signed else raw

    if bit_numbering == "dbc_motorola":
        byte_idx = bit_offset // 8
        bit_in_byte = bit_offset % 8
        if byte_idx >= nbytes:
            return None
        raw = 0
        for _ in range(bit_length):
            if byte_idx >= nbytes:
                return None
            bit = (data[byte_idx] >> bit_in_byte) & 1
            raw = (raw << 1) | bit
            if bit_in_byte == 0:
                byte_idx += 1
                bit_in_byte = 7
            else:
                bit_in_byte -= 1
        return _sign_extend(raw, bit_length) if signed else raw

    raise ValueError(f"unsupported bit_numbering: {bit_numbering!r}")


# ---------------------------------------------------------------------------
# ChannelDef
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelDef:
    """Canonical declarative channel descriptor shared across all telemetry sources."""

    key: str
    label: str
    group: str = "Telemetry"
    unit: str = ""
    digits: int = 1
    kind: ChannelKind = "numeric"
    alias: str = ""
    semantics: tuple[str, ...] = ()
    semantic_priority: int = 100
    description: str = ""
    hexadecimal: bool = False
    logparam: str | None = None
    unit_choices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError("ChannelDef.key must be a non-empty string")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"ChannelDef({self.key!r}): label must be non-empty")
        if self.kind not in ("numeric", "enum", "bitmask", "packed", "text"):
            raise ValueError(f"ChannelDef({self.key!r}): invalid kind {self.kind!r}")

    @property
    def effective_alias(self) -> str:
        return sanitize_alias(self.alias or self.key)

    @property
    def is_numeric(self) -> bool:
        return self.kind == "numeric"

    def to_channel_spec(self, *, source: str = "telemetry", raw_name: str = "") -> ChannelSpec:
        return ChannelSpec(
            key=self.key,
            label=self.label,
            group=self.group,
            unit=self.unit,
            digits=self.digits,
            alias=self.effective_alias,
            numeric=self.is_numeric,
            hexadecimal=self.hexadecimal,
            description=self.description,
            source=source,
            raw_name=raw_name or self.key,
            semantics=self.semantics,
            semantic_priority=self.semantic_priority,
            base_unit=self.unit,
            logparam=self.logparam,
            unit_choices=self.unit_choices,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "group": self.group,
            "unit": self.unit,
            "digits": self.digits,
            "kind": self.kind,
        }
        if self.alias:
            out["alias"] = self.alias
        if self.semantics:
            out["semantics"] = list(self.semantics)
        if self.semantic_priority != 100:
            out["semantic_priority"] = self.semantic_priority
        if self.description:
            out["description"] = self.description
        if self.hexadecimal:
            out["hexadecimal"] = True
        if self.logparam:
            out["logparam"] = self.logparam
        if self.unit_choices:
            out["unit_choices"] = list(self.unit_choices)
        return out


def channel_def_from_dict(data: Mapping[str, Any], *, key: str | None = None) -> ChannelDef:
    resolved_key = str(key if key is not None else data.get("key", "")).strip()
    label = str(data.get("label") or resolved_key.replace("_", " ").capitalize()).strip()
    raw_sem = data.get("semantics") or ()
    if isinstance(raw_sem, str):
        semantics = (raw_sem.strip(),) if raw_sem.strip() else ()
    else:
        semantics = tuple(str(s).strip() for s in raw_sem if str(s).strip())
    raw_units = data.get("unit_choices") or ()
    unit_choices = tuple(str(u).strip() for u in raw_units if str(u).strip())
    kind_val = str(data.get("kind", "numeric")).strip().lower()
    return ChannelDef(
        key=resolved_key,
        label=label,
        group=str(data.get("group") or "Telemetry").strip(),
        unit=str(data.get("unit") or "").strip(),
        digits=int(data.get("digits", 1)),
        kind=kind_val,  # type: ignore[arg-type]
        alias=str(data.get("alias") or "").strip(),
        semantics=semantics,
        semantic_priority=int(data.get("semantic_priority", 100)),
        description=str(data.get("description") or "").strip(),
        hexadecimal=bool(data.get("hexadecimal", False)),
        logparam=str(data["logparam"]).strip() if data.get("logparam") else None,
        unit_choices=unit_choices,
    )


# ---------------------------------------------------------------------------
# ValueCodec family
# ---------------------------------------------------------------------------

_EXPR_BINOPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}
_EXPR_UNARYOPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_EXPR_FUNCS: dict[str, tuple[int, int, Callable[[list[float]], float | None]]] = {
    "abs": (1, 1, lambda a: abs(a[0])),
    "min": (2, 16, lambda a: min(a)),
    "max": (2, 16, lambda a: max(a)),
    "clamp": (3, 3, lambda a: min(a[2], max(a[1], a[0]))),
    "sqrt": (1, 1, lambda a: None if a[0] < 0.0 else math.sqrt(a[0])),
    "round": (1, 2, lambda a: round(a[0], 0 if len(a) == 1 else int(max(0, min(6, round(a[1])))))),
}


def _compile_raw_expr(expr: str) -> Callable[[float], float | None]:
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("ExprCodec.expr must be a non-empty string")
    if len(expr) > 256:
        raise ValueError("ExprCodec.expr exceeds maximum length (256)")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError(f"invalid codec expression {expr!r}: {exc}") from exc

    node_count = 0

    def _compile(node: ast.AST, depth: int = 0) -> Callable[[float], float | None]:
        nonlocal node_count
        node_count += 1
        if node_count > 128:
            raise ValueError(f"codec expression {expr!r} exceeds AST node limit")
        if depth > 32:
            raise ValueError(f"codec expression {expr!r} exceeds AST depth limit")
        if isinstance(node, ast.Expression):
            return _compile(node.body, depth + 1)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError(f"unsupported constant {node.value!r} in codec expression")
            cval = float(node.value)
            if not math.isfinite(cval):
                raise ValueError("non-finite constant in codec expression")
            return lambda _r, _c=cval: _c
        if isinstance(node, ast.Name):
            if node.id in ("raw", "x"):
                return lambda r: r
            raise ValueError(f"unknown identifier {node.id!r} in codec expression (use 'raw')")
        if isinstance(node, ast.UnaryOp):
            op = _EXPR_UNARYOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported unary op in codec expression {expr!r}")
            sub = _compile(node.operand, depth + 1)
            return lambda r, _s=sub, _op=op: None if (v := _s(r)) is None else _op(v)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Pow):
                lf = _compile(node.left, depth + 1)
                rf = _compile(node.right, depth + 1)
                def _pow(r: float, _l=lf, _r=rf) -> float | None:
                    a = _l(r)
                    b = _r(r)
                    if a is None or b is None or abs(b) > 100.0:
                        return None
                    if a == 0.0 and b < 0.0:
                        return None
                    if a < 0.0 and b != math.trunc(b):
                        return None
                    try:
                        out = math.pow(a, b)
                    except (OverflowError, ValueError):
                        return None
                    return out if math.isfinite(out) else None
                return _pow
            op = _EXPR_BINOPS.get(type(node.op))
            if op is None:
                raise ValueError(f"unsupported binary op in codec expression {expr!r}")
            lf = _compile(node.left, depth + 1)
            rf = _compile(node.right, depth + 1)
            is_div_mod = isinstance(node.op, (ast.Div, ast.Mod))
            def _bin(r: float, _l=lf, _r=rf, _op=op, _dm=is_div_mod) -> float | None:
                a = _l(r)
                b = _r(r)
                if a is None or b is None or (_dm and b == 0.0):
                    return None
                out = _op(a, b)
                return out if math.isfinite(out) else None
            return _bin
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError(f"unsupported function call in codec expression {expr!r}")
            spec = _EXPR_FUNCS.get(node.func.id.lower())
            if spec is None:
                raise ValueError(f"unsupported function {node.func.id!r} in codec expression")
            min_a, max_a, impl = spec
            if not (min_a <= len(node.args) <= max_a):
                raise ValueError(f"function {node.func.id!r} arity mismatch in codec expression")
            arg_fns = tuple(_compile(a, depth + 1) for a in node.args)
            def _call(r: float, _af=arg_fns, _impl=impl) -> float | None:
                vals: list[float] = []
                for fn in _af:
                    v = fn(r)
                    if v is None:
                        return None
                    vals.append(v)
                out = _impl(vals)
                return float(out) if (out is not None and math.isfinite(out)) else None
            return _call
        raise ValueError(f"unsupported syntax {type(node).__name__} in codec expression {expr!r}")

    return _compile(tree)


def _check_raw_guards(
    raw: int,
    invalid_raw: frozenset[int],
    valid_range: tuple[int, int] | None,
) -> bool:
    if raw in invalid_raw:
        return False
    if valid_range is not None and not (valid_range[0] <= raw <= valid_range[1]):
        return False
    return True


@dataclass(frozen=True)
class LinearCodec:
    """Fast affine codec: ``float(raw) * factor + offset``."""

    factor: float = 1.0
    offset: float = 0.0
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    valid_range: tuple[int, int] | None = None
    kind: Literal["linear"] = "linear"

    def __post_init__(self) -> None:
        if not (math.isfinite(self.factor) and math.isfinite(self.offset)):
            raise ValueError("LinearCodec factor and offset must be finite")
        if self.valid_range is not None and self.valid_range[0] > self.valid_range[1]:
            raise ValueError("LinearCodec valid_range min must be <= max")

    def decode(self, raw: int) -> float | None:
        if not _check_raw_guards(raw, self.invalid_raw, self.valid_range):
            return None
        val = float(raw) * self.factor + self.offset
        return val if math.isfinite(val) else None


@dataclass(frozen=True)
class ExprCodec:
    """Safe AST expression codec over ``raw``."""

    expr: str
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    valid_range: tuple[int, int] | None = None
    kind: Literal["expr"] = "expr"
    _compiled: Callable[[float], float | None] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_compiled", _compile_raw_expr(self.expr))
        if self.valid_range is not None and self.valid_range[0] > self.valid_range[1]:
            raise ValueError("ExprCodec valid_range min must be <= max")

    def decode(self, raw: int) -> float | None:
        if not _check_raw_guards(raw, self.invalid_raw, self.valid_range):
            return None
        return self._compiled(float(raw))


@dataclass(frozen=True)
class Lut1DCodec:
    """1D piecewise-linear lookup table codec (thermistors, nonlinear sensors)."""

    points: tuple[tuple[float, float], ...]
    clamp: bool = True
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    valid_range: tuple[int, int] | None = None
    kind: Literal["lut_1d"] = "lut_1d"
    _xs: tuple[float, ...] = field(init=False, repr=False, compare=False)
    _ys: tuple[float, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if len(self.points) < 2:
            raise ValueError("Lut1DCodec requires at least 2 (raw, value) points")
        xs: list[float] = []
        ys: list[float] = []
        for rx, ry in self.points:
            fx, fy = float(rx), float(ry)
            if not (math.isfinite(fx) and math.isfinite(fy)):
                raise ValueError("Lut1DCodec points must be finite")
            if xs and fx <= xs[-1]:
                raise ValueError("Lut1DCodec x points must be strictly increasing")
            xs.append(fx)
            ys.append(fy)
        object.__setattr__(self, "_xs", tuple(xs))
        object.__setattr__(self, "_ys", tuple(ys))

    def decode(self, raw: int) -> float | None:
        if not _check_raw_guards(raw, self.invalid_raw, self.valid_range):
            return None
        x = float(raw)
        xs, ys = self._xs, self._ys
        if x <= xs[0]:
            if self.clamp or x == xs[0]:
                return ys[0]
            slope = (ys[1] - ys[0]) / (xs[1] - xs[0])
            return ys[0] + slope * (x - xs[0])
        if x >= xs[-1]:
            if self.clamp or x == xs[-1]:
                return ys[-1]
            slope = (ys[-1] - ys[-2]) / (xs[-1] - xs[-2])
            return ys[-1] + slope * (x - xs[-1])
        idx = bisect_right(xs, x) - 1
        x0, x1 = xs[idx], xs[idx + 1]
        y0, y1 = ys[idx], ys[idx + 1]
        t = (x - x0) / (x1 - x0)
        return y0 + t * (y1 - y0)


@dataclass(frozen=True)
class EnumCodec:
    """Discrete integer-to-label enumeration codec."""

    values: tuple[tuple[int, str], ...]
    default: str | None = None
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    kind: Literal["enum"] = "enum"
    _map: Mapping[int, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_map", {int(k): str(v) for k, v in self.values})

    def decode(self, raw: int) -> str | int | None:
        if raw in self.invalid_raw:
            return None
        hit = self._map.get(raw)
        if hit is not None:
            return hit
        if self.default is not None:
            if "{raw" in self.default:
                try:
                    return self.default.format(raw=raw)
                except Exception:
                    return self.default
            return self.default
        return raw


@dataclass(frozen=True)
class BitmaskCodec:
    """Bitflag codec formatting active bits into a joined string."""

    bits: tuple[tuple[int, str], ...]
    zero_label: str = "NONE"
    all_mask: int | None = None
    all_label: str | None = None
    separator: str = " | "
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    kind: Literal["bitmask"] = "bitmask"

    def __post_init__(self) -> None:
        ordered = tuple(sorted(((int(b), str(lbl)) for b, lbl in self.bits), key=lambda kv: kv[0]))
        for bit, _ in ordered:
            if not (0 <= bit < 64):
                raise ValueError(f"BitmaskCodec bit index {bit} out of range 0..63")
        object.__setattr__(self, "bits", ordered)

    def decode(self, raw: int) -> str | None:
        if raw in self.invalid_raw:
            return None
        if raw == 0:
            return self.zero_label
        if self.all_mask is not None and self.all_label is not None and (raw & self.all_mask) == self.all_mask:
            return self.all_label
        active = [label for bit, label in self.bits if raw & (1 << bit)]
        return self.separator.join(active) if active else self.zero_label


@dataclass(frozen=True)
class PackedCodec:
    """Combined bitfield (``low..high`` decoded via sub-codec) plus independent flag bits."""

    low: int
    high: int
    field_codec: ValueCodec
    bits: tuple[tuple[int, str], ...] = ()
    separator: str = " | "
    invalid_raw: frozenset[int] = field(default_factory=frozenset)
    kind: Literal["packed"] = "packed"

    def __post_init__(self) -> None:
        if not (0 <= self.low <= self.high < 64):
            raise ValueError(f"PackedCodec invalid bit range {self.low}..{self.high}")
        ordered = tuple(sorted(((int(b), str(lbl)) for b, lbl in self.bits), key=lambda kv: kv[0]))
        for bit, _ in ordered:
            if not (0 <= bit < 64):
                raise ValueError(f"PackedCodec bit index {bit} out of range 0..63")
            if self.low <= bit <= self.high:
                raise ValueError(f"PackedCodec bit {bit} overlaps field {self.low}..{self.high}")
        object.__setattr__(self, "bits", ordered)

    def decode(self, raw: int) -> str | None:
        if raw in self.invalid_raw:
            return None
        width = self.high - self.low + 1
        sub_raw = (raw >> self.low) & ((1 << width) - 1)
        sub_val = self.field_codec.decode(sub_raw)
        if sub_val is None:
            head = ""
        elif isinstance(sub_val, float) and sub_val.is_integer():
            head = str(int(sub_val))
        else:
            head = str(sub_val)
        flags = [label for bit, label in self.bits if raw & (1 << bit)]
        parts = [p for p in (head, *flags) if p]
        return self.separator.join(parts) if parts else None


ValueCodec = LinearCodec | ExprCodec | Lut1DCodec | EnumCodec | BitmaskCodec | PackedCodec


def _parse_int_set(raw: Any) -> frozenset[int]:
    if not raw:
        return frozenset()
    out: list[int] = []
    for item in raw:
        out.append(int(item, 0) if isinstance(item, str) else int(item))
    return frozenset(out)


def _parse_valid_range(raw: Any) -> tuple[int, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or len(raw) != 2:
        raise ValueError("valid_range must be a 2-element [min, max] sequence")
    lo = int(raw[0], 0) if isinstance(raw[0], str) else int(raw[0])
    hi = int(raw[1], 0) if isinstance(raw[1], str) else int(raw[1])
    return (lo, hi)


def _parse_int_label_pairs(raw: Any, *, key_field: str) -> tuple[tuple[int, str], ...]:
    """Accept both mapping ``{"8": "P"}`` and list-of-dicts ``[{"value": 8, "name": "P"}]``."""
    pairs: list[tuple[int, str]] = []
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            pairs.append((int(k, 0) if isinstance(k, str) else int(k), str(v)))
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                raise ValueError(f"expected mapping item in {key_field} list")
            num = item[key_field]
            pairs.append((int(num, 0) if isinstance(num, str) else int(num), str(item["name"])))
    else:
        raise ValueError(f"unsupported {key_field} table representation: {type(raw).__name__}")
    return tuple(sorted(pairs, key=lambda kv: kv[0]))


def codec_from_dict(data: Mapping[str, Any] | None) -> ValueCodec:
    """Build a ``ValueCodec`` from a JSON/TOML dictionary."""
    if not data:
        return LinearCodec()
    kind = str(data.get("kind") or "linear").strip().lower()
    invalid_raw = _parse_int_set(data.get("invalid_raw"))
    valid_range = _parse_valid_range(data.get("valid_range"))

    if kind == "linear":
        return LinearCodec(
            factor=float(data.get("factor", 1.0)),
            offset=float(data.get("offset", 0.0)),
            invalid_raw=invalid_raw,
            valid_range=valid_range,
        )
    if kind == "expr":
        return ExprCodec(
            expr=str(data["expr"]),
            invalid_raw=invalid_raw,
            valid_range=valid_range,
        )
    if kind == "lut_1d":
        raw_pts = data.get("points")
        if not isinstance(raw_pts, Sequence):
            raise ValueError("Lut1DCodec requires 'points' sequence")
        pts = tuple((float(p[0]), float(p[1])) for p in raw_pts)
        return Lut1DCodec(
            points=pts,
            clamp=bool(data.get("clamp", True)),
            invalid_raw=invalid_raw,
            valid_range=valid_range,
        )
    if kind == "enum":
        pairs = _parse_int_label_pairs(data.get("values", {}), key_field="value")
        default = data.get("default")
        return EnumCodec(
            values=pairs,
            default=None if default is None else str(default),
            invalid_raw=invalid_raw,
        )
    if kind == "bitmask":
        pairs = _parse_int_label_pairs(data.get("bits", {}), key_field="bit")
        all_mask_raw = data.get("all_mask")
        all_mask = (
            None
            if all_mask_raw is None
            else (int(all_mask_raw, 0) if isinstance(all_mask_raw, str) else int(all_mask_raw))
        )
        all_label = data.get("all_label")
        return BitmaskCodec(
            bits=pairs,
            zero_label=str(data.get("zero_label", "NONE")),
            all_mask=all_mask,
            all_label=None if all_label is None else str(all_label),
            separator=str(data.get("separator", " | ")),
            invalid_raw=invalid_raw,
        )
    if kind == "packed":
        fld = data.get("field")
        if not isinstance(fld, Mapping):
            raise ValueError("PackedCodec requires 'field' mapping")
        sub_codec = codec_from_dict(fld.get("codec"))
        bits = _parse_int_label_pairs(data.get("bits", ()), key_field="bit")
        return PackedCodec(
            low=int(fld["low"]),
            high=int(fld["high"]),
            field_codec=sub_codec,
            bits=bits,
            separator=str(data.get("separator", " | ")),
            invalid_raw=invalid_raw,
        )
    raise ValueError(f"unsupported ValueCodec kind: {kind!r}")


def codec_to_dict(codec: ValueCodec) -> dict[str, Any]:
    """Serialize a ``ValueCodec`` back to a JSON/TOML-compatible dictionary."""
    out: dict[str, Any] = {"kind": codec.kind}
    if isinstance(codec, LinearCodec):
        out["factor"] = codec.factor
        out["offset"] = codec.offset
        if codec.valid_range is not None:
            out["valid_range"] = [codec.valid_range[0], codec.valid_range[1]]
    elif isinstance(codec, ExprCodec):
        out["expr"] = codec.expr
        if codec.valid_range is not None:
            out["valid_range"] = [codec.valid_range[0], codec.valid_range[1]]
    elif isinstance(codec, Lut1DCodec):
        out["points"] = [[x, y] for x, y in codec.points]
        if not codec.clamp:
            out["clamp"] = False
        if codec.valid_range is not None:
            out["valid_range"] = [codec.valid_range[0], codec.valid_range[1]]
    elif isinstance(codec, EnumCodec):
        out["values"] = {str(k): v for k, v in codec.values}
        if codec.default is not None:
            out["default"] = codec.default
    elif isinstance(codec, BitmaskCodec):
        out["bits"] = {str(b): lbl for b, lbl in codec.bits}
        if codec.zero_label != "NONE":
            out["zero_label"] = codec.zero_label
        if codec.all_mask is not None:
            out["all_mask"] = codec.all_mask
        if codec.all_label is not None:
            out["all_label"] = codec.all_label
        if codec.separator != " | ":
            out["separator"] = codec.separator
    elif isinstance(codec, PackedCodec):
        out["field"] = {
            "low": codec.low,
            "high": codec.high,
            "codec": codec_to_dict(codec.field_codec),
        }
        out["bits"] = {str(b): lbl for b, lbl in codec.bits}
        if codec.separator != " | ":
            out["separator"] = codec.separator
    if codec.invalid_raw:
        out["invalid_raw"] = sorted(codec.invalid_raw)
    return out


__all__ = [
    "BitNumbering",
    "BitmaskCodec",
    "ByteOrder",
    "ChannelDef",
    "ChannelKind",
    "EnumCodec",
    "ExprCodec",
    "LinearCodec",
    "Lut1DCodec",
    "PackedCodec",
    "STANDARD_SEMANTICS",
    "ValueCodec",
    "channel_def_from_dict",
    "codec_from_dict",
    "codec_to_dict",
    "extract_bits",
]
