"""Pure-stdlib GFM Markdown -> Qt rich-text HTML renderer with rom:// and replay:// deeplinks."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px

if TYPE_CHECKING:
    from collections.abc import Mapping

_FENCE_OPEN_RE = re.compile(r"^(\s*)(`{3,}|~{3,})([A-Za-z0-9_+-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)(?:\s+#+\s*)?$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_TASK_RE = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
_TASK_TOGGLE_RE = re.compile(r"^(\s*[-*+]\s+\[)([ xX])(\]\s+.*)$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")

# Inline regexes (applied after html.escape and code-span protection).
_DOUBLE_CODE_RE = re.compile(r"``([^`\n]+?)``")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)")
# Support both standard [label](url) (including one level of balanced parens in rom:// IDs)
# and CommonMark angle-bracketed [label](<url>) (escaped to &lt;url&gt; before inline pass).
_LINK_RE = re.compile(
    r"\[([^\]]+)\]\("
    r"(?:"
    r"&lt;((?:rom|replay)://[^\n]+?|https?://[^\s]+?)&gt;"
    r"|((?:rom|replay)://(?:[^()\n]|\([^()\n]*\))+|https?://[^)\s]+)"
    r")\)"
)
_BOLD_ITALIC_STAR_RE = re.compile(r"\*\*\*([^\*\n]+)\*\*\*")
_BOLD_ITALIC_UNDER_RE = re.compile(r"(?<!\w)___([^_\n]+)___(?!\w)")
_BOLD_STAR_RE = re.compile(r"\*\*([^\*\n]+)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_\n]+)__(?!\w)")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")

_HEADING_MT = {
    "h1": "14px",
    "h2": "13px",
    "h3": "12px",
    "h4": "10px",
    "h5": "10px",
    "h6": "9px",
}
_HEADING_FS = {
    "h1": "15px",
    "h2": "14px",
    "h3": "13px",
    "h4": "12px",
    "h5": "12px",
    "h6": "11px",
}


def encode_deeplink_href(raw_href: str) -> str:
    """Encode ``rom://`` and ``replay://`` hrefs without URI authority."""
    cleaned = raw_href.strip()
    if cleaned.startswith("rom://"):
        raw_id = unquote(cleaned[len("rom://") :]).strip("/")
        return f"rom:?id={quote(raw_id, safe='')}"
    if cleaned.startswith("replay://"):
        raw_t = unquote(cleaned[len("replay://") :]).strip("/")
        return f"replay:?t={quote(raw_t, safe='')}"
    return cleaned


def decode_deeplink_target(url_str: str) -> tuple[str, str]:
    """Decode a clicked QUrl string (``rom:?id=...``, legacy ``rom://...``, ``replay:?t=...``)."""
    parsed = urlparse(url_str)
    scheme = (parsed.scheme or "").lower()
    if scheme == "rom":
        qs = parse_qs(parsed.query, keep_blank_values=False)
        id_vals = qs.get("id")
        if id_vals is not None and len(id_vals) > 0:
            return "rom", unquote(id_vals[0])
        legacy = unquote((parsed.netloc + parsed.path).strip("/"))
        return "rom", legacy
    if scheme == "replay":
        qs = parse_qs(parsed.query, keep_blank_values=False)
        t_vals = qs.get("t")
        if t_vals is not None and len(t_vals) > 0:
            return "replay", unquote(t_vals[0])
        legacy = unquote((parsed.netloc + parsed.path).strip("/"))
        return "replay", legacy
    if scheme == "note-task":
        raw_idx = (parsed.path or parsed.netloc or "").strip("/")
        return "note-task", raw_idx
    return scheme, url_str


def toggle_markdown_task(markdown: str, task_index: int) -> str:
    """Toggle the ``task_index``-th GFM task checkbox outside fenced code blocks."""
    if task_index < 0 or not markdown:
        return markdown
    lines = markdown.splitlines(keepends=True)
    in_fence = False
    fence_char = ""
    fence_len = 0
    seen = 0
    for idx, raw_line in enumerate(lines):
        stripped_nl = raw_line.rstrip("\r\n")
        newline = raw_line[len(stripped_nl) :]
        if not in_fence:
            fm = _FENCE_OPEN_RE.match(stripped_nl)
            if fm is not None:
                in_fence = True
                fence_char = fm.group(2)[0]
                fence_len = len(fm.group(2))
                continue
        else:
            cs = stripped_nl.strip()
            if cs and all(c == fence_char for c in cs) and len(cs) >= fence_len:
                in_fence = False
            continue
        tm = _TASK_TOGGLE_RE.match(stripped_nl)
        if tm is None:
            continue
        if seen == task_index:
            next_mark = " " if tm.group(2).lower() == "x" else "x"
            lines[idx] = f"{tm.group(1)}{next_mark}{tm.group(3)}{newline}"
            return "".join(lines)
        seen += 1
    return markdown


def _split_table_row(line: str) -> list[str]:
    """Split a GFM table row into cell strings, respecting escaped ``\\|`` and inline code."""
    s = line.strip().removeprefix("|")
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    in_code = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            cur.append(ch)
            i += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(cur).strip())
            cur.clear()
            i += 1
            continue
        cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _parse_table_separator(line: str) -> list[str] | None:
    """Return column alignments ('left'|'center'|'right') if ``line`` is a GFM separator row."""
    if "|" not in line and "-" not in line:
        return None
    cells = _split_table_row(line)
    if not cells:
        return None
    aligns: list[str] = []
    for cell in cells:
        token = cell.replace(" ", "")
        if not token or _TABLE_SEP_CELL_RE.match(token) is None:
            return None
        if token.startswith(":") and token.endswith(":"):
            aligns.append("center")
        elif token.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _is_safe_image_src(src: str) -> bool:
    low = src.strip().lower()
    return low.startswith(("note-img://", "data:image/", "file://"))


def _render_inline(
    text: str,
    theme: ThemeTokens,
    *,
    allow_images: bool = False,
    image_widths: Mapping[str, int] | None = None,
) -> str:
    escaped = html.escape(text, quote=True)
    tokens: list[str] = []
    code_bg = "#1e232c" if theme.is_dark else "#e6eaef"

    def _stash(snippet: str) -> str:
        idx = len(tokens)
        tokens.append(snippet)
        return f"\x00TOK{idx}\x00"

    def _code_sub(match: re.Match[str]) -> str:
        return _stash(
            f'<code style="font-family:{MONO_CSS};font-size:11px;background:{code_bg};'
            f'color:{theme.cyan};">{match.group(1)}</code>'
        )

    escaped = _DOUBLE_CODE_RE.sub(_code_sub, escaped)
    escaped = _INLINE_CODE_RE.sub(_code_sub, escaped)

    def _image_sub(match: re.Match[str]) -> str:
        alt = match.group(1).strip()
        raw_src = html.unescape(match.group(2).strip())
        if allow_images and _is_safe_image_src(raw_src):
            safe_src = html.escape(raw_src, quote=True)
            width_attr = ""
            if image_widths is not None and raw_src in image_widths and image_widths[raw_src] > 0:
                width_attr = f' width="{int(image_widths[raw_src])}"'
            return _stash(f'<img src="{safe_src}" alt="{alt}"{width_attr}/>')
        label = alt or raw_src
        esc_lbl = html.escape(label, quote=True)
        return _stash(f'<span style="color:{theme.muted};">[image: {esc_lbl}]</span>')

    escaped = _IMAGE_RE.sub(_image_sub, escaped)

    def _link_sub(match: re.Match[str]) -> str:
        label = match.group(1)
        raw_target = match.group(2) if match.group(2) is not None else match.group(3)
        raw_href = html.unescape((raw_target or "").strip())
        safe_href = encode_deeplink_href(raw_href)
        href_attr = html.escape(safe_href, quote=True)
        color = theme.amber if raw_href.startswith("replay://") else theme.cyan
        return _stash(
            f'<a href="{href_attr}" style="color:{color};text-decoration:underline;'
            f'font-weight:600;">{label}</a>'
        )

    escaped = _LINK_RE.sub(_link_sub, escaped)
    escaped = _STRIKE_RE.sub(r"<s>\1</s>", escaped)
    escaped = _BOLD_ITALIC_STAR_RE.sub(r"<b><i>\1</i></b>", escaped)
    escaped = _BOLD_ITALIC_UNDER_RE.sub(r"<b><i>\1</i></b>", escaped)
    escaped = _BOLD_STAR_RE.sub(r"<b>\1</b>", escaped)
    escaped = _BOLD_UNDER_RE.sub(r"<b>\1</b>", escaped)
    escaped = _ITALIC_STAR_RE.sub(r"<i>\1</i>", escaped)
    escaped = _ITALIC_UNDER_RE.sub(r"<i>\1</i>", escaped)

    for idx, snippet in enumerate(tokens):
        escaped = escaped.replace(f"\x00TOK{idx}\x00", snippet)
    return escaped


def _indent_level(leading_ws: str) -> int:
    spaces = len(leading_ws.replace("\t", "    "))
    return max(1, min(4, 1 + (spaces // 2)))


def _consume_fenced_code(
    lines: list[str], start: int, fence_m: re.Match[str]
) -> tuple[tuple[str, Any], int]:
    fence_char = fence_m.group(2)[0]
    fence_len = len(fence_m.group(2))
    lang = fence_m.group(3).strip()
    code_lines: list[str] = []
    i = start + 1
    n = len(lines)
    while i < n:
        close_s = lines[i].strip()
        if close_s and all(c == fence_char for c in close_s) and len(close_s) >= fence_len:
            i += 1
            break
        code_lines.append(lines[i])
        i += 1
    return ("pre", (lang, "\n".join(code_lines))), i


def _consume_gfm_table(
    lines: list[str], start: int, aligns: list[str]
) -> tuple[tuple[str, Any], int]:
    headers = _split_table_row(lines[start])
    col_count = max(len(headers), len(aligns))
    while len(headers) < col_count:
        headers.append("")
    while len(aligns) < col_count:
        aligns.append("left")
    rows: list[list[str]] = []
    i = start + 2
    n = len(lines)
    while i < n:
        row_line = lines[i]
        if not row_line.strip() or "|" not in row_line:
            break
        if _FENCE_OPEN_RE.match(row_line) or _HEADING_RE.match(row_line.strip()):
            break
        cells = _split_table_row(row_line)
        while len(cells) < col_count:
            cells.append("")
        rows.append(cells[:col_count])
        i += 1
    return ("table", (headers[:col_count], aligns[:col_count], rows)), i


def _match_list_line(raw_line: str) -> tuple[str, int, str, bool] | None:
    tm = _TASK_RE.match(raw_line)
    if tm is not None:
        return (
            "task",
            _indent_level(str(tm.group(1))),
            str(tm.group(3)),
            str(tm.group(2)).lower() == "x",
        )
    ul_m = _UL_RE.match(raw_line)
    if ul_m is not None:
        return ("ul", _indent_level(str(ul_m.group(1))), str(ul_m.group(2)), False)
    ol_m = _OL_RE.match(raw_line)
    if ol_m is not None:
        return ("ol", _indent_level(str(ol_m.group(1))), str(ol_m.group(3)), False)
    return None


class _BlockAccumulator:
    def __init__(self) -> None:
        self.blocks: list[tuple[str, Any]] = []
        self._para: list[str] = []
        self._quote: list[str] = []
        self._list_kind: str | None = None
        self._list_items: list[tuple[int, str, bool]] = []

    def flush_para(self) -> None:
        if self._para:
            self.blocks.append(("p", list(self._para)))
            self._para.clear()

    def flush_quote(self) -> None:
        if self._quote:
            self.blocks.append(("blockquote", list(self._quote)))
            self._quote.clear()

    def flush_list(self) -> None:
        if self._list_kind is not None and self._list_items:
            self.blocks.append((self._list_kind, list(self._list_items)))
        self._list_kind = None
        self._list_items.clear()

    def flush_all(self) -> None:
        self.flush_para()
        self.flush_quote()
        self.flush_list()

    def push_quote(self, text: str) -> None:
        self.flush_para()
        self.flush_list()
        self._quote.append(text)

    def push_list_item(self, item: tuple[str, int, str, bool]) -> None:
        kind, lvl, text, checked = item
        self.flush_para()
        if self._list_kind != kind:
            self.flush_list()
            self._list_kind = kind
        self._list_items.append((lvl, text, checked))

    def push_para(self, text: str) -> None:
        self.flush_list()
        self._para.append(text)


def _try_standalone_block(lines: list[str], idx: int, acc: _BlockAccumulator) -> int | None:
    raw_line = lines[idx]
    stripped = raw_line.strip()
    fence_m = _FENCE_OPEN_RE.match(raw_line)
    if fence_m is not None:
        acc.flush_all()
        block, next_idx = _consume_fenced_code(lines, idx, fence_m)
        acc.blocks.append(block)
        return next_idx
    if not stripped:
        acc.flush_all()
        return idx + 1
    if "|" in raw_line and (idx + 1) < len(lines):
        aligns = _parse_table_separator(lines[idx + 1])
        if aligns is not None:
            acc.flush_all()
            block, next_idx = _consume_gfm_table(lines, idx, aligns)
            acc.blocks.append(block)
            return next_idx
    if _HR_RE.match(raw_line) is not None:
        acc.flush_all()
        acc.blocks.append(("hr", None))
        return idx + 1
    hm = _HEADING_RE.match(stripped)
    if hm is not None:
        acc.flush_all()
        acc.blocks.append((f"h{len(hm.group(1))}", hm.group(2).strip()))
        return idx + 1
    return None


def _parse_markdown_blocks(markdown: str) -> list[tuple[str, Any]]:
    """Parse GFM Markdown into an ordered list of typed block tuples."""
    cleaned = markdown.strip() if markdown else ""
    if not cleaned:
        return []
    lines = cleaned.splitlines()
    acc = _BlockAccumulator()
    i = 0
    n = len(lines)
    while i < n:
        advanced = _try_standalone_block(lines, i, acc)
        if advanced is not None:
            i = advanced
            continue
        raw_line = lines[i]
        bm = _BLOCKQUOTE_RE.match(raw_line)
        if bm is not None:
            acc.push_quote(bm.group(1))
            i += 1
            continue
        acc.flush_quote()
        lm = _match_list_line(raw_line)
        if lm is not None:
            acc.push_list_item(lm)
        else:
            acc.push_para(raw_line.strip())
        i += 1
    acc.flush_all()
    return acc.blocks


def _is_wide_table(headers: list[str], rows: list[list[str]]) -> bool:
    """Return True if a GFM table needs horizontal scrolling instead of squeezing cells."""
    col_count = len(headers)
    if col_count >= 5:
        return True
    if col_count >= 3:
        max_col_chars = 0
        for ci in range(col_count):
            col_max = len(headers[ci].strip())
            for row in rows[:24]:
                if ci < len(row):
                    col_max = max(col_max, min(28, len(row[ci].strip())))
            max_col_chars += max(4, col_max)
        if max_col_chars >= 48:
            return True
    return False


@dataclass(frozen=True)
class _RenderOpts:
    theme: ThemeTokens = DARK_THEME
    allow_images: bool = False
    image_widths: Mapping[str, int] | None = None
    interactive_tasks: bool = False
    scrollable_table: bool = False


def _render_table_block(
    payload: tuple[list[str], list[str], list[list[str]]],
    opts: _RenderOpts,
    *,
    is_first: bool,
    mb: str,
) -> str:
    headers, aligns, rows = payload
    t = opts.theme
    tbl_border = "#2d333d" if t.is_dark else "#cfd5de"
    th_bg = "#1a1f27" if t.is_dark else "#e6eaf0"
    td_alt = "#171a20" if t.is_dark else "#f7f8fa"
    mt = "0px" if (is_first or opts.scrollable_table) else "4px"
    tbl_mb = "0px" if opts.scrollable_table else mb
    use_mono = opts.scrollable_table and len(headers) >= 6
    font_css = f"font-family:{MONO_CSS};" if use_mono else ""

    def _inl(txt: str) -> str:
        return _render_inline(
            txt, t, allow_images=opts.allow_images, image_widths=opts.image_widths
        )

    th_cells = "".join(
        f'<th align="{aligns[ci]}" style="background:{th_bg};color:{t.text};'
        f"font-weight:700;padding:4px 7px;border:1px solid {tbl_border};"
        f"text-align:{aligns[ci]};"
        f'{"white-space:nowrap;" if opts.scrollable_table else ""}">{_inl(h)}</th>'
        for ci, h in enumerate(headers)
    )
    tr_rows: list[str] = [f"<tr>{th_cells}</tr>"]
    for ri, row in enumerate(rows):
        bg_css = f"background:{td_alt};" if (ri % 2 == 1) else ""
        td_parts: list[str] = []
        for ci, cell in enumerate(row):
            nw = (
                "white-space:nowrap;" if (opts.scrollable_table and len(cell.strip()) <= 44) else ""
            )
            td_parts.append(
                f'<td align="{aligns[ci]}" style="{bg_css}color:{t.text};'
                f"padding:3px 7px;border:1px solid {tbl_border};"
                f'text-align:{aligns[ci]};{nw}">{_inl(cell)}</td>'
            )
        tr_rows.append(f"<tr>{''.join(td_parts)}</tr>")
    width_attr = "" if opts.scrollable_table else ' width="100%"'
    return (
        f'<table{width_attr} cellspacing="0" cellpadding="0" '
        f'style="border-collapse:collapse;border:1px solid {tbl_border};'
        f'{font_css}font-size:11px;margin-top:{mt};margin-bottom:{tbl_mb};">'
        f"{''.join(tr_rows)}</table>"
    )


def _render_task_block(
    payload: list[tuple[int, str, bool]],
    opts: _RenderOpts,
    *,
    is_first: bool,
    mb: str,
    task_counter: int,
) -> tuple[str, int]:
    t = opts.theme
    rows_html: list[str] = []
    for item_i, (lvl, item_text, checked) in enumerate(payload):
        row_mt = ("0px" if is_first else "2px") if item_i == 0 else "0px"
        row_mb = mb if item_i == len(payload) - 1 else "2px"
        pad_l = max(0, (lvl - 1) * 14)
        box = "&#9745;" if checked else "&#9744;"
        box_col = t.green if checked else t.muted
        txt_col = t.soft if checked else t.text
        if opts.interactive_tasks:
            box_html = (
                f'<a href="note-task:{task_counter}" '
                f'style="color:{box_col};font-size:14px;font-weight:700;'
                f'text-decoration:none;">{box}</a>'
            )
        else:
            box_html = f'<span style="color:{box_col};font-weight:700;">{box}</span>'
        task_counter += 1
        inl = _render_inline(
            item_text, t, allow_images=opts.allow_images, image_widths=opts.image_widths
        )
        rows_html.append(
            f'<p style="margin-left:{pad_l}px;margin-top:{row_mt};'
            f'margin-bottom:{row_mb};color:{txt_col};">{box_html} {inl}</p>'
        )
    return "".join(rows_html), task_counter


def _render_list_block(
    kind: str,
    payload: list[tuple[int, str, bool]],
    opts: _RenderOpts,
    *,
    is_first: bool,
    mb: str,
) -> str:
    t = opts.theme
    mt = "0px" if is_first else "2px"
    chunks: list[str] = []
    gi = 0
    while gi < len(payload):
        lvl = payload[gi][0]
        grp: list[str] = []
        while gi < len(payload) and payload[gi][0] == lvl:
            grp.append(payload[gi][1])
            gi += 1
        is_last_grp = gi >= len(payload)
        g_mt = mt if not chunks else "2px"
        g_mb = mb if is_last_grp else "2px"
        items_html: list[str] = []
        for item_i, item_text in enumerate(grp):
            item_mb = "0px" if item_i == len(grp) - 1 else "2px"
            inl = _render_inline(
                item_text, t, allow_images=opts.allow_images, image_widths=opts.image_widths
            )
            items_html.append(f'<li style="margin-top:0px;margin-bottom:{item_mb};">{inl}</li>')
        chunks.append(
            f'<{kind} style="margin-top:{g_mt};margin-bottom:{g_mb};margin-left:0px;'
            f'padding-left:0px;-qt-list-indent:{lvl};">{"".join(items_html)}</{kind}>'
        )
    return "".join(chunks)


def _render_single_block(
    block: tuple[str, Any],
    opts: _RenderOpts,
    *,
    pos: tuple[bool, bool],
    task_counter: int,
) -> tuple[str, int]:
    kind, payload = block
    is_first, is_last = pos
    mb = "0px" if is_last else "5px"
    t = opts.theme
    pre_bg = "#101318" if t.is_dark else "#eef1f5"
    quote_bg = "#161a20" if t.is_dark else "#eef1f5"

    def _inl(txt: str) -> str:
        return _render_inline(
            txt, t, allow_images=opts.allow_images, image_widths=opts.image_widths
        )

    if kind == "task":
        return _render_task_block(
            payload, opts, is_first=is_first, mb=mb, task_counter=task_counter
        )

    chunk: str
    if kind == "pre":
        lang, raw_code = payload
        mt = "0px" if is_first else "4px"
        body = html.escape(raw_code, quote=False)
        lang_hdr = (
            f'<div style="font-family:{MONO_CSS};font-size:9px;color:{t.muted};'
            f'margin-bottom:2px;">{html.escape(lang)}</div>'
            if lang
            else ""
        )
        chunk = (
            f'<div style="background:{pre_bg};border:1px solid {t.thin};'
            f'border-radius:6px;padding:5px 7px;margin-top:{mt};margin-bottom:{mb};">'
            f'{lang_hdr}<pre style="font-family:{MONO_CSS};font-size:11px;'
            f'color:{t.text};margin:0px;white-space:pre-wrap;">{body}</pre></div>'
        )
    elif kind == "table":
        chunk = _render_table_block(payload, opts, is_first=is_first, mb=mb)
    elif kind == "hr":
        mt = "2px" if is_first else "6px"
        chunk = (
            f'<hr style="height:1px;border:none;background-color:{t.line};'
            f'margin-top:{mt};margin-bottom:{mb};"/>'
        )
    elif kind == "blockquote":
        mt = "0px" if is_first else "4px"
        inner = "<br/>".join(_inl(ln) if ln.strip() else "" for ln in payload)
        chunk = (
            '<table width="100%" cellspacing="0" cellpadding="0" '
            f'style="border-collapse:collapse;margin-top:{mt};margin-bottom:{mb};">'
            f'<tr><td width="3" style="background:{t.muted};padding:0px;"></td>'
            f'<td style="background:{quote_bg};color:{t.soft};padding:4px 8px;">'
            f"{inner}</td></tr></table>"
        )
    elif kind in _HEADING_FS:
        mt = "0px" if is_first else _HEADING_MT[kind]
        h_mb = "0px" if is_last else "4px"
        chunk = (
            f'<p style="font-size:{_HEADING_FS[kind]};font-weight:700;color:{t.text};'
            f'margin-top:{mt};margin-bottom:{h_mb};">{_inl(payload)}</p>'
        )
    elif kind in ("ul", "ol"):
        chunk = _render_list_block(kind, payload, opts, is_first=is_first, mb=mb)
    else:
        joined = "<br/>".join(_inl(line) for line in payload)
        chunk = f'<p style="margin-top:0px;margin-bottom:{mb};">{joined}</p>'
    return chunk, task_counter


def _render_blocks_html(
    blocks: list[tuple[str, Any]],
    opts: _RenderOpts,
    *,
    task_offset: int = 0,
) -> tuple[str, int]:
    if not blocks:
        return "", task_offset
    out: list[str] = []
    last_idx = len(blocks) - 1
    task_counter = task_offset
    for idx, block in enumerate(blocks):
        chunk, task_counter = _render_single_block(
            block,
            opts,
            pos=(idx == 0, idx == last_idx),
            task_counter=task_counter,
        )
        out.append(chunk)
    body = "".join(out)
    wrap_css = (
        "white-space:nowrap;"
        if opts.scrollable_table
        else "word-wrap:break-word;overflow-wrap:anywhere;"
    )
    return (
        f'<div style="color:{opts.theme.text};font-size:{scaled_px(12)}px;{wrap_css}">{body}</div>',
        task_counter,
    )


def render_markdown_html(
    markdown: str,
    theme: ThemeTokens = DARK_THEME,
    *,
    allow_images: bool = False,
    image_widths: Mapping[str, int] | None = None,
    interactive_tasks: bool = False,
) -> str:
    """Convert GFM Markdown into Qt rich-text HTML preserving rom:// and replay:// links."""
    blocks = _parse_markdown_blocks(markdown)
    if not blocks:
        return ""
    opts = _RenderOpts(
        theme=theme,
        allow_images=allow_images,
        image_widths=image_widths,
        interactive_tasks=interactive_tasks,
    )
    html_text, _ = _render_blocks_html(blocks, opts)
    return html_text


def render_markdown_segments(
    markdown: str,
    theme: ThemeTokens = DARK_THEME,
    *,
    allow_images: bool = False,
    image_widths: Mapping[str, int] | None = None,
    interactive_tasks: bool = False,
) -> list[tuple[str, str]]:
    """Split GFM Markdown into normal wrapped HTML and horizontally scrollable wide-table chunks."""
    blocks = _parse_markdown_blocks(markdown)
    if not blocks:
        return []
    base_opts = _RenderOpts(
        theme=theme,
        allow_images=allow_images,
        image_widths=image_widths,
        interactive_tasks=interactive_tasks,
        scrollable_table=False,
    )
    table_opts = _RenderOpts(
        theme=theme,
        allow_images=allow_images,
        image_widths=image_widths,
        interactive_tasks=interactive_tasks,
        scrollable_table=True,
    )
    segments: list[tuple[str, str]] = []
    pending: list[tuple[str, Any]] = []
    task_counter = 0

    def _flush_pending() -> None:
        nonlocal task_counter
        if not pending:
            return
        chunk, task_counter = _render_blocks_html(pending, base_opts, task_offset=task_counter)
        if chunk:
            segments.append(("html", chunk))
        pending.clear()

    for block in blocks:
        kind, payload = block
        if kind == "table" and _is_wide_table(payload[0], payload[2]):
            _flush_pending()
            tbl_html, task_counter = _render_blocks_html(
                [block], table_opts, task_offset=task_counter
            )
            if tbl_html:
                segments.append(("wide_table", tbl_html))
        else:
            pending.append(block)
    _flush_pending()
    return segments
