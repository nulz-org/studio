"""Pure-stdlib GFM Markdown -> Qt rich-text HTML renderer with rom:// and replay:// deeplinks."""

from __future__ import annotations

import html
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, quote, unquote, urlparse

from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px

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


def encode_deeplink_href(raw_href: str) -> str:
    """Encode ``rom://`` and ``replay://`` hrefs without URI authority so QUrl never parses hex IDs as IPv4."""
    cleaned = raw_href.strip()
    if cleaned.startswith("rom://"):
        raw_id = unquote(cleaned[len("rom://") :]).strip("/")
        return f"rom:?id={quote(raw_id, safe='')}"
    if cleaned.startswith("replay://"):
        raw_t = unquote(cleaned[len("replay://") :]).strip("/")
        return f"replay:?t={quote(raw_t, safe='')}"
    return cleaned


def decode_deeplink_target(url_str: str) -> tuple[str, str]:
    """Decode a clicked QUrl string (``rom:?id=...``, legacy ``rom://...``, ``replay:?t=...``, ``note-task:<idx>``)."""
    parsed = urlparse(url_str)
    scheme = (parsed.scheme or "").lower()
    if scheme == "rom":
        qs = parse_qs(parsed.query, keep_blank_values=False)
        if "id" in qs and qs["id"]:
            return "rom", unquote(qs["id"][0])
        legacy = unquote((parsed.netloc + parsed.path).strip("/"))
        return "rom", legacy
    if scheme == "replay":
        qs = parse_qs(parsed.query, keep_blank_values=False)
        if "t" in qs and qs["t"]:
            return "replay", unquote(qs["t"][0])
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
_BOLD_ITALIC_STAR_RE = re.compile(r"\*\*\*([^\*\n]+)\*\*\*")
_BOLD_ITALIC_UNDER_RE = re.compile(r"(?<!\w)___([^_\n]+)___(?!\w)")
_BOLD_STAR_RE = re.compile(r"\*\*([^\*\n]+)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^_\n]+)__(?!\w)")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")


def _split_table_row(line: str) -> list[str]:
    """Split a GFM table row into cell strings, respecting escaped ``\\|`` and inline code."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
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
    return (
        low.startswith("note-img://")
        or low.startswith("data:image/")
        or low.startswith("file://")
    )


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
            if image_widths and raw_src in image_widths and image_widths[raw_src] > 0:
                width_attr = f' width="{int(image_widths[raw_src])}"'
            return _stash(f'<img src="{safe_src}" alt="{alt}"{width_attr}/>')
        label = alt or raw_src
        return _stash(f'<span style="color:{theme.muted};">[image: {html.escape(label, quote=True)}]</span>')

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


def _parse_markdown_blocks(markdown: str) -> list[tuple[str, Any]]:
    """Parse GFM Markdown into an ordered list of typed block tuples."""
    cleaned = markdown.strip() if markdown else ""
    if not cleaned:
        return []

    lines = cleaned.splitlines()
    blocks: list[tuple[str, Any]] = []
    para_lines: list[str] = []
    quote_lines: list[str] = []
    list_kind: str | None = None  # "ul" | "ol" | "task"
    list_items: list[tuple[int, str, bool]] = []  # (indent_level, text, checked)

    def _flush_para() -> None:
        if para_lines:
            blocks.append(("p", list(para_lines)))
            para_lines.clear()

    def _flush_quote() -> None:
        if quote_lines:
            blocks.append(("blockquote", list(quote_lines)))
            quote_lines.clear()

    def _flush_list() -> None:
        nonlocal list_kind
        if list_kind is not None and list_items:
            blocks.append((list_kind, list(list_items)))
        list_kind = None
        list_items.clear()

    def _flush_all() -> None:
        _flush_para()
        _flush_quote()
        _flush_list()

    i = 0
    n = len(lines)
    while i < n:
        raw_line = lines[i]
        stripped = raw_line.strip()

        # Fenced code block (``` or ~~~), also resilient to unclosed streaming fences.
        fence_m = _FENCE_OPEN_RE.match(raw_line)
        if fence_m is not None:
            _flush_all()
            fence_char = fence_m.group(2)[0]
            fence_len = len(fence_m.group(2))
            lang = fence_m.group(3).strip()
            code_lines: list[str] = []
            i += 1
            while i < n:
                close_s = lines[i].strip()
                if close_s and all(c == fence_char for c in close_s) and len(close_s) >= fence_len:
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            blocks.append(("pre", (lang, "\n".join(code_lines))))
            continue

        if not stripped:
            _flush_all()
            i += 1
            continue

        # GFM table: header row containing '|' followed by valid separator row.
        if "|" in raw_line and (i + 1) < n:
            aligns = _parse_table_separator(lines[i + 1])
            if aligns is not None:
                _flush_all()
                headers = _split_table_row(raw_line)
                col_count = max(len(headers), len(aligns))
                while len(headers) < col_count:
                    headers.append("")
                while len(aligns) < col_count:
                    aligns.append("left")
                rows: list[list[str]] = []
                i += 2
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
                blocks.append(("table", (headers[:col_count], aligns[:col_count], rows)))
                continue

        # Horizontal rule (---, ***, ___)
        if _HR_RE.match(raw_line) is not None:
            _flush_all()
            blocks.append(("hr", None))
            i += 1
            continue

        # Headings h1..h6
        hm = _HEADING_RE.match(stripped)
        if hm is not None:
            _flush_all()
            level = len(hm.group(1))
            blocks.append((f"h{level}", hm.group(2).strip()))
            i += 1
            continue

        # Blockquote
        bm = _BLOCKQUOTE_RE.match(raw_line)
        if bm is not None:
            _flush_para()
            _flush_list()
            quote_lines.append(bm.group(1))
            i += 1
            continue
        _flush_quote()

        # Task list item (- [ ] / - [x])
        tm = _TASK_RE.match(raw_line)
        if tm is not None:
            _flush_para()
            if list_kind != "task":
                _flush_list()
                list_kind = "task"
            list_items.append((_indent_level(tm.group(1)), tm.group(3), tm.group(2).lower() == "x"))
            i += 1
            continue

        # Unordered list item
        ul_m = _UL_RE.match(raw_line)
        if ul_m is not None:
            _flush_para()
            if list_kind != "ul":
                _flush_list()
                list_kind = "ul"
            list_items.append((_indent_level(ul_m.group(1)), ul_m.group(2), False))
            i += 1
            continue

        # Ordered list item
        ol_m = _OL_RE.match(raw_line)
        if ol_m is not None:
            _flush_para()
            if list_kind != "ol":
                _flush_list()
                list_kind = "ol"
            list_items.append((_indent_level(ol_m.group(1)), ol_m.group(3), False))
            i += 1
            continue

        _flush_list()
        para_lines.append(stripped)
        i += 1

    _flush_all()
    return blocks


def _is_wide_table(headers: list[str], rows: list[list[str]]) -> bool:
    """Return True if a GFM table is wide enough to need horizontal scrolling instead of squeezing cells."""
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


def _render_blocks_html(
    blocks: list[tuple[str, Any]],
    theme: ThemeTokens = DARK_THEME,
    *,
    allow_images: bool = False,
    image_widths: Mapping[str, int] | None = None,
    interactive_tasks: bool = False,
    task_offset: int = 0,
    scrollable_table: bool = False,
) -> tuple[str, int]:
    if not blocks:
        return "", task_offset

    pre_bg = "#101318" if theme.is_dark else "#eef1f5"
    tbl_border = "#2d333d" if theme.is_dark else "#cfd5de"
    th_bg = "#1a1f27" if theme.is_dark else "#e6eaf0"
    td_alt = "#171a20" if theme.is_dark else "#f7f8fa"
    quote_bg = "#161a20" if theme.is_dark else "#eef1f5"

    def _inl(txt: str) -> str:
        return _render_inline(
            txt, theme, allow_images=allow_images, image_widths=image_widths
        )

    out: list[str] = []
    last_idx = len(blocks) - 1
    task_counter = task_offset
    for idx, (kind, payload) in enumerate(blocks):
        is_first = idx == 0
        is_last = idx == last_idx
        mb = "0px" if is_last else "5px"

        if kind == "pre":
            lang, raw_code = payload
            mt = "0px" if is_first else "4px"
            body = html.escape(raw_code, quote=False)
            lang_hdr = (
                f'<div style="font-family:{MONO_CSS};font-size:9px;color:{theme.muted};'
                f'margin-bottom:2px;">{html.escape(lang)}</div>'
                if lang
                else ""
            )
            out.append(
                f'<div style="background:{pre_bg};border:1px solid {theme.thin};'
                f'border-radius:6px;padding:5px 7px;margin-top:{mt};margin-bottom:{mb};">'
                f'{lang_hdr}<pre style="font-family:{MONO_CSS};font-size:11px;'
                f'color:{theme.text};margin:0px;white-space:pre-wrap;">{body}</pre></div>'
            )
        elif kind == "table":
            headers, aligns, rows = payload
            mt = "0px" if (is_first or scrollable_table) else "4px"
            tbl_mb = "0px" if scrollable_table else mb
            use_mono = scrollable_table and len(headers) >= 6
            font_css = f"font-family:{MONO_CSS};" if use_mono else ""
            th_cells = "".join(
                f'<th align="{aligns[ci]}" style="background:{th_bg};color:{theme.text};'
                f'font-weight:700;padding:4px 7px;border:1px solid {tbl_border};'
                f'text-align:{aligns[ci]};'
                f'{"white-space:nowrap;" if scrollable_table else ""}">{_inl(h)}</th>'
                for ci, h in enumerate(headers)
            )
            tr_rows: list[str] = [f"<tr>{th_cells}</tr>"]
            for ri, row in enumerate(rows):
                bg_css = f"background:{td_alt};" if (ri % 2 == 1) else ""
                td_cells = "".join(
                    f'<td align="{aligns[ci]}" style="{bg_css}color:{theme.text};'
                    f'padding:3px 7px;border:1px solid {tbl_border};'
                    f'text-align:{aligns[ci]};'
                    f'{"white-space:nowrap;" if (scrollable_table and len(cell.strip()) <= 44) else ""}">'
                    f'{_inl(cell)}</td>'
                    for ci, cell in enumerate(row)
                )
                tr_rows.append(f"<tr>{td_cells}</tr>")
            width_attr = "" if scrollable_table else ' width="100%"'
            out.append(
                f'<table{width_attr} cellspacing="0" cellpadding="0" '
                f'style="border-collapse:collapse;border:1px solid {tbl_border};'
                f'{font_css}font-size:11px;margin-top:{mt};margin-bottom:{tbl_mb};">'
                f'{"".join(tr_rows)}</table>'
            )
        elif kind == "hr":
            mt = "2px" if is_first else "6px"
            out.append(
                f'<hr style="height:1px;border:none;background-color:{theme.line};'
                f'margin-top:{mt};margin-bottom:{mb};"/>'
            )
        elif kind == "blockquote":
            mt = "0px" if is_first else "4px"
            inner = "<br/>".join(_inl(ln) if ln.strip() else "" for ln in payload)
            out.append(
                f'<table width="100%" cellspacing="0" cellpadding="0" '
                f'style="border-collapse:collapse;margin-top:{mt};margin-bottom:{mb};">'
                f'<tr>'
                f'<td width="3" style="background:{theme.muted};padding:0px;"></td>'
                f'<td style="background:{quote_bg};color:{theme.soft};padding:4px 8px;">'
                f'{inner}</td>'
                f'</tr></table>'
            )
        elif kind in ("h1", "h2", "h3", "h4", "h5", "h6"):
            mt = (
                "0px"
                if is_first
                else {
                    "h1": "14px",
                    "h2": "13px",
                    "h3": "12px",
                    "h4": "10px",
                    "h5": "10px",
                    "h6": "9px",
                }[kind]
            )
            fs = {
                "h1": "15px",
                "h2": "14px",
                "h3": "13px",
                "h4": "12px",
                "h5": "12px",
                "h6": "11px",
            }[kind]
            h_mb = "0px" if is_last else "4px"
            out.append(
                f'<p style="font-size:{fs};font-weight:700;color:{theme.text};'
                f'margin-top:{mt};margin-bottom:{h_mb};">'
                f'{_inl(payload)}</p>'
            )
        elif kind == "task":
            rows_html: list[str] = []
            for item_i, (lvl, item_text, checked) in enumerate(payload):
                row_mt = ("0px" if is_first else "2px") if item_i == 0 else "0px"
                row_mb = mb if item_i == len(payload) - 1 else "2px"
                pad_l = max(0, (lvl - 1) * 14)
                box = "&#9745;" if checked else "&#9744;"
                box_col = theme.green if checked else theme.muted
                txt_col = theme.soft if checked else theme.text
                if interactive_tasks:
                    box_html = (
                        f'<a href="note-task:{task_counter}" '
                        f'style="color:{box_col};font-size:14px;font-weight:700;'
                        f'text-decoration:none;">{box}</a>'
                    )
                else:
                    box_html = f'<span style="color:{box_col};font-weight:700;">{box}</span>'
                task_counter += 1
                rows_html.append(
                    f'<p style="margin-left:{pad_l}px;margin-top:{row_mt};'
                    f'margin-bottom:{row_mb};color:{txt_col};">'
                    f'{box_html} {_inl(item_text)}</p>'
                )
            out.append("".join(rows_html))
        elif kind in ("ul", "ol"):
            mt = "0px" if is_first else "2px"
            # Group consecutive items by nesting level so Qt renders nested indents cleanly.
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
                    items_html.append(
                        f'<li style="margin-top:0px;margin-bottom:{item_mb};">'
                        f'{_inl(item_text)}</li>'
                    )
                chunks.append(
                    f'<{kind} style="margin-top:{g_mt};margin-bottom:{g_mb};margin-left:0px;'
                    f'padding-left:0px;-qt-list-indent:{lvl};">{"".join(items_html)}</{kind}>'
                )
            out.append("".join(chunks))
        else:
            joined = "<br/>".join(_inl(line) for line in payload)
            out.append(
                f'<p style="margin-top:0px;margin-bottom:{mb};">{joined}</p>'
            )

    body = "".join(out)
    wrap_css = (
        "white-space:nowrap;"
        if scrollable_table
        else "word-wrap:break-word;overflow-wrap:anywhere;"
    )
    return (
        f'<div style="color:{theme.text};font-size:{scaled_px(12)}px;{wrap_css}">{body}</div>',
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
    """Convert GFM Markdown text into compact Qt rich-text HTML preserving rom:// and replay:// links."""
    blocks = _parse_markdown_blocks(markdown)
    if not blocks:
        return ""
    html_text, _ = _render_blocks_html(
        blocks,
        theme,
        allow_images=allow_images,
        image_widths=image_widths,
        interactive_tasks=interactive_tasks,
    )
    return html_text


def render_markdown_segments(
    markdown: str,
    theme: ThemeTokens = DARK_THEME,
    *,
    allow_images: bool = False,
    image_widths: Mapping[str, int] | None = None,
    interactive_tasks: bool = False,
) -> list[tuple[str, str]]:
    """Split GFM Markdown into normal wrapped HTML chunks and horizontally scrollable wide-table chunks."""
    blocks = _parse_markdown_blocks(markdown)
    if not blocks:
        return []
    segments: list[tuple[str, str]] = []
    pending: list[tuple[str, Any]] = []
    task_counter = 0

    def _flush_pending() -> None:
        nonlocal task_counter
        if not pending:
            return
        chunk, task_counter = _render_blocks_html(
            pending,
            theme,
            allow_images=allow_images,
            image_widths=image_widths,
            interactive_tasks=interactive_tasks,
            task_offset=task_counter,
            scrollable_table=False,
        )
        if chunk:
            segments.append(("html", chunk))
        pending.clear()

    for block in blocks:
        kind, payload = block
        if kind == "table" and _is_wide_table(payload[0], payload[2]):
            _flush_pending()
            tbl_html, task_counter = _render_blocks_html(
                [block],
                theme,
                allow_images=allow_images,
                image_widths=image_widths,
                interactive_tasks=interactive_tasks,
                task_offset=task_counter,
                scrollable_table=True,
            )
            if tbl_html:
                segments.append(("wide_table", tbl_html))
        else:
            pending.append(block)
    _flush_pending()
    return segments
