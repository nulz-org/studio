"""Safe JEP-compatible scaling expression evaluator, storage helpers, and ``ScalingDef``."""

from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, cast

from nulz import jep as _jep
from nulz.jep import (
    MAX_JEP_AST_NODES,
    MAX_JEP_EXPR_LEN,
    SAFE_CONSTANTS,
    compile_safe_jep_lambda,
    parse_and_rewrite_jep,
    preprocess_jep_expr,
)

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_SCALING_EXPR_LEN = MAX_JEP_EXPR_LEN
MAX_SCALING_AST_NODES = MAX_JEP_AST_NODES
MAX_POW_EXPONENT = _jep.MAX_POW_EXPONENT
MAX_BIT_SHIFT = _jep.MAX_BIT_SHIFT

STORAGE_WIDTHS: dict[str, int] = {
    "uint8": 1,
    "int8": 1,
    "uint16": 2,
    "int16": 2,
    "uint32": 4,
    "int32": 4,
    "float": 4,
    "bloblist": 1,
    "hex": 1,
}

STORAGE_TYPE_ALIASES: dict[str, str] = {
    "uint8": "uint8",
    "ubyte": "uint8",
    "int8": "int8",
    "byte": "int8",
    "sbyte": "int8",
    "uint16": "uint16",
    "ushort": "uint16",
    "int16": "int16",
    "short": "int16",
    "uint32": "uint32",
    "ulong": "uint32",
    "int32": "int32",
    "long": "int32",
    "float": "float",
    "float32": "float",
    "ieee754": "float",
    "bloblist": "bloblist",
    "hex": "hex",
}


def normalize_storage_type(raw: str) -> str:
    """Normalize a ROM storage type (including RomRaider aliases) to a canonical key."""
    key = str(raw).strip().lower()
    mapped = STORAGE_TYPE_ALIASES.get(key)
    if mapped is None:
        raise ValueError(f"unsupported storage_type: {raw!r}")
    return mapped


def normalize_endian(raw: str | None, *, default: str = "big") -> str:
    """Normalize endianness names to ``'big'`` or ``'little'``."""
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    if text in ("big", "be", "big-endian"):
        return "big"
    if text in ("little", "le", "little-endian"):
        return "little"
    raise ValueError(f"unsupported endian: {raw!r}")


def parse_hex_bytes(raw: str, *, strict_single_token: bool = False) -> bytes:
    """Parse space-separated or contiguous hex byte strings (optional ``0x`` prefixes)."""
    tokens = raw.strip().split()
    if not tokens:
        return b""
    cleaned: list[str] = []
    for raw_tok in tokens:
        tok = raw_tok[2:] if raw_tok.lower().startswith("0x") else raw_tok
        if not tok:
            raise ValueError(f"empty hex token in {raw!r}")
        if len(tok) % 2 == 1:
            if strict_single_token and len(tokens) == 1 and len(tok) > 1:
                raise ValueError(f"odd-length hex string: {raw!r}")
            tok = "0" + tok
        cleaned.append(tok)
    return bytes.fromhex("".join(cleaned))


def _preprocess_jep_expr(expr: str) -> str:
    """Normalize a RomRaider JEP expression string before AST parsing."""
    return preprocess_jep_expr(
        expr,
        default_expr="x",
        max_len=MAX_SCALING_EXPR_LEN,
        kind="scaling expression",
    )


@lru_cache(maxsize=512)
def _compile_expr(expr: str) -> ast.Expression:
    text = _preprocess_jep_expr(expr)

    def _resolve_name(ident: str) -> ast.expr:
        if ident.startswith("_"):
            raise ValueError(f"disallowed identifier {ident!r} in scaling expression {expr!r}")
        low = ident.lower()
        if low == "x":
            return ast.Name(id="x", ctx=ast.Load())
        if low in SAFE_CONSTANTS:
            return ast.Constant(value=SAFE_CONSTANTS[low])
        raise ValueError(f"unsupported identifier {ident!r} in scaling expression {expr!r}")

    return parse_and_rewrite_jep(
        text,
        expr,
        _resolve_name,
        max_nodes=MAX_SCALING_AST_NODES,
        kind="scaling expression",
    )


@lru_cache(maxsize=512)
def _compile_callable(expr: str) -> Callable[[float], float]:
    """Validate and compile a JEP-compatible scaling expression into a fast callable."""
    rewritten = _compile_expr(expr)
    return cast(
        "Callable[[float], float]",
        compile_safe_jep_lambda(rewritten.body, "x", filename="<scaling_expr>"),
    )


def eval_scaling_expr(expr: str, x: float) -> float:
    """Safely evaluate a JEP-compatible scaling expression ``expr`` at variable ``x``."""
    fx = float(x)
    if expr == "x" or not expr:
        return fx
    return float(_compile_callable(expr)(fx))


_DECIMAL_FRAC_RE = re.compile(r"[0#,]*\.([0#]+)")
_PRINTF_FLOAT_RE = re.compile(r"^%[#0\-+ ]*\d*(?:\.(\d+))?[fFgGeE](%%?)?$")
_PRINTF_HEX_RE = re.compile(r"^(?:0[xX])?%[#0\-+ ]*(\d*)(?:\.(\d+))?([xX])$")
_PREFIX_HEX_RE = re.compile(r"^0[xX]([0#]+)$")
MAX_FORMAT_DECIMALS = 15
MAX_FORMAT_HEX_WIDTH = 32


def _format_hex_value(fmt: str, value: float) -> str | None:
    low = fmt.lower()
    if low in ("hex", "0x"):
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):02X}"
    m_phex = _PREFIX_HEX_RE.match(fmt)
    if m_phex is not None:
        width = max(1, min(MAX_FORMAT_HEX_WIDTH, len(m_phex.group(1))))
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):0{width}X}"
    m_chex = _PRINTF_HEX_RE.match(fmt)
    if m_chex is not None:
        w1 = int(m_chex.group(1)) if m_chex.group(1) else 0
        w2 = int(m_chex.group(2)) if m_chex.group(2) else 0
        width = max(1, min(MAX_FORMAT_HEX_WIDTH, max(w1, w2) or 2))
        spec = m_chex.group(3)
        iv = round(value)
        sign = "-" if iv < 0 else ""
        return f"{sign}0x{abs(iv):0{width}{spec}}"
    return None


@dataclass(frozen=True)
class ScalingDef:
    units: str = "raw"
    expression: str = "x"
    to_raw: str = "x"
    format: str = "0"
    fine: float | None = None
    coarse: float | None = None
    name: str = ""
    to_raw_defined: bool = True

    @property
    def is_writable(self) -> bool:
        return self.to_raw_defined or (self.expression or "").strip().lower() in ("", "x")

    def raw_to_eng(self, raw: float) -> float:
        return eval_scaling_expr(self.expression, float(raw))

    def eng_to_raw(self, eng: float) -> float:
        if not self.is_writable:
            raise ValueError(
                f"scaling {self.units!r} ({self.expression!r}) has no inverse "
                f"expression (to_byte/to_raw) and is read-only"
            )
        return eval_scaling_expr(self.to_raw, float(eng))

    def is_hex_format(self) -> bool:
        fmt = (self.format or "0").strip()
        low = fmt.lower()
        if low in ("hex", "0x"):
            return True
        return bool(_PREFIX_HEX_RE.match(fmt) or _PRINTF_HEX_RE.match(fmt))

    def _is_percent_format(self) -> bool:
        fmt = (self.format or "0").strip()
        if not fmt or fmt.startswith("%"):
            return False
        pos_fmt = fmt.split(";", 1)[0].rstrip()
        return pos_fmt.endswith("%")

    @property
    def is_percent_scaled(self) -> bool:
        """True when display multiplies by 100 and appends ``%`` (Java DecimalFormat ``0.0%``)."""
        return self._is_percent_format()

    def _has_literal_percent_suffix(self) -> bool:
        fmt = (self.format or "0").strip()
        m_printf = _PRINTF_FLOAT_RE.match(fmt)
        return bool(m_printf is not None and m_printf.group(2))

    @property
    def has_percent_suffix(self) -> bool:
        """True when formatted values end with ``%`` (DecimalFormat or literal printf ``%%``)."""
        return self._is_percent_format() or self._has_literal_percent_suffix()

    def parse_display_value(self, text: str) -> float:
        """Parse a user-facing formatted value back into engineering units."""
        raw = str(text).strip()
        if not raw:
            raise ValueError("empty numeric value")
        if raw.endswith("%"):
            if not self.has_percent_suffix:
                raise ValueError(f"unexpected '%' suffix in numeric value {text!r}")
            raw = raw[:-1].strip()
            if not raw:
                raise ValueError(f"empty numeric value in {text!r}")
        low = raw.lower()
        val = float(int(low, 16)) if low.startswith(("0x", "+0x", "-0x")) else float(raw)
        if not math.isfinite(val):
            raise ValueError(f"non-finite numeric value: {text!r}")
        if self.is_percent_scaled:
            val = val / 100.0
        return val

    def format_edit_value(self, value: float | None) -> str:
        """Format an engineering value for numeric/PCLink editors without ``%`` suffixes."""
        if value is None or not math.isfinite(value):
            return ""
        if self.is_hex_format():
            return self.format_value(value)
        dec = self.decimals()
        if self.is_percent_scaled:
            dec = min(MAX_FORMAT_DECIMALS, dec + 2)
        if dec <= 0:
            rounded = round(value)
            return "0" if rounded == 0 else f"{rounded:.0f}"
        rounded_f = round(value, dec)
        if rounded_f == 0.0:
            rounded_f = 0.0
        return f"{rounded_f:.{dec}f}"

    def decimals(self) -> int:
        fmt = (self.format or "0").strip()
        m_printf = _PRINTF_FLOAT_RE.match(fmt)
        if m_printf is not None:
            prec = int(m_printf.group(1)) if m_printf.group(1) is not None else 6
            return max(0, min(MAX_FORMAT_DECIMALS, prec))
        if self.is_hex_format():
            return 0
        pos_fmt = fmt.split(";", 1)[0]
        match = _DECIMAL_FRAC_RE.search(pos_fmt)
        if match is not None:
            return max(0, min(MAX_FORMAT_DECIMALS, len(match.group(1))))
        return 0

    def format_value(self, value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "--"
        fmt = (self.format or "0").strip()
        hex_out = _format_hex_value(fmt, value)
        if hex_out is not None:
            return hex_out
        is_pct = self._is_percent_format()
        literal_pct = self._has_literal_percent_suffix()
        display_val = value * 100.0 if is_pct else value
        if not math.isfinite(display_val):
            return "--"
        suffix = "%" if (is_pct or literal_pct) else ""
        dec = self.decimals()
        if dec <= 0:
            rounded = round(display_val)
            return f"0{suffix}" if rounded == 0 else f"{rounded:.0f}{suffix}"
        rounded_f = round(display_val, dec)
        if rounded_f == 0.0:
            rounded_f = 0.0
        return f"{rounded_f:.{dec}f}{suffix}"

    def fine_step(self) -> float:
        if self.fine is not None and math.isfinite(self.fine) and self.fine > 0:
            return float(self.fine)
        # Estimate one LSB step from expression(1) - expression(0), guarding 1/x formulas.
        for a, b in ((1.0, 0.0), (2.0, 1.0)):
            try:
                step = abs(self.raw_to_eng(a) - self.raw_to_eng(b))
                if math.isfinite(step) and step > 0:
                    return step
            except (ZeroDivisionError, ValueError, OverflowError):
                continue
        return 1.0

    def coarse_step(self) -> float:
        if self.coarse is not None and math.isfinite(self.coarse) and self.coarse > 0:
            return float(self.coarse)
        fine = self.fine_step()
        coarse = fine * 5.0
        return coarse if math.isfinite(coarse) and coarse > 0 else fine
