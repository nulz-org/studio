"""Pure-stdlib Markdown -> HTML renderer with clickable rom:// and replay:// deeplinks."""

from __future__ import annotations

import html
import re

from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens

_FENCE_RE = re.compile(r"```([A-Za-z0-9_+-]*)\n(.*?)```", re.DOTALL)
_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:rom|replay|https?)://[^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^\*\n]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^\*\n]+)\*(?!\*)")
_OL_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_UL_RE = re.compile(r"^[-*]\s+(.*)$")


def _render_inline(text: str, theme: ThemeTokens) -> str:
    escaped = html.escape(text, quote=True)
    # Protect inline code spans first so link/bold regexes do not alter code.
    code_tokens: list[str] = []
    code_bg = "#1e232c" if theme.is_dark else "#e6eaef"

    def _code_sub(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(
            f'<code style="font-family:{MONO_CSS};font-size:11px;background:{code_bg};'
            f'color:{theme.cyan};">{match.group(1)}</code>'
        )
        return f"\x00CODE{idx}\x00"

    escaped = _INLINE_CODE_RE.sub(_code_sub, escaped)

    def _link_sub(match: re.Match[str]) -> str:
        label = match.group(1)
        href = match.group(2)
        color = theme.amber if href.startswith("replay://") else theme.cyan
        return (
            f'<a href="{href}" style="color:{color};text-decoration:underline;'
            f'font-weight:600;">{label}</a>'
        )

    escaped = _LINK_RE.sub(_link_sub, escaped)
    escaped = _BOLD_RE.sub(r"<b>\1</b>", escaped)
    escaped = _ITALIC_RE.sub(r"<i>\1</i>", escaped)

    for idx, snippet in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", snippet)
    return escaped


def render_markdown_html(markdown: str, theme: ThemeTokens = DARK_THEME) -> str:
    """Convert Markdown text into compact Qt rich-text HTML preserving rom:// and replay:// links."""
    cleaned = markdown.strip() if markdown else ""
    if not cleaned:
        return ""

    fenced_blocks: list[str] = []
    pre_bg = "#101318" if theme.is_dark else "#eef1f5"

    def _fence_sub(match: re.Match[str]) -> str:
        idx = len(fenced_blocks)
        body = html.escape(match.group(2).rstrip("\n"), quote=False)
        fenced_blocks.append(body)
        return f"\n\x00FENCE{idx}\x00\n"

    working = _FENCE_RE.sub(_fence_sub, cleaned)
    lines = working.splitlines()

    # Collect structured blocks first so we can strip bottom margin on the final block.
    blocks: list[tuple[str, Any]] = []
    para_lines: list[str] = []
    list_kind: str | None = None  # "ul" | "ol"
    list_items: list[str] = []

    def _flush_para() -> None:
        if para_lines:
            blocks.append(("p", list(para_lines)))
            para_lines.clear()

    def _flush_list() -> None:
        nonlocal list_kind
        if list_kind is not None and list_items:
            blocks.append((list_kind, list(list_items)))
        list_kind = None
        list_items.clear()

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            _flush_para()
            _flush_list()
            continue
        if stripped.startswith("\x00FENCE") and stripped.endswith("\x00"):
            _flush_para()
            _flush_list()
            idx = int(stripped[len("\x00FENCE") : -1])
            blocks.append(("pre", fenced_blocks[idx]))
            continue
        if stripped.startswith("### "):
            _flush_para()
            _flush_list()
            blocks.append(("h3", stripped[4:]))
            continue
        if stripped.startswith("## "):
            _flush_para()
            _flush_list()
            blocks.append(("h2", stripped[3:]))
            continue
        if stripped.startswith("# "):
            _flush_para()
            _flush_list()
            blocks.append(("h1", stripped[2:]))
            continue
        ul_m = _UL_RE.match(stripped)
        if ul_m is not None:
            _flush_para()
            if list_kind != "ul":
                _flush_list()
                list_kind = "ul"
            list_items.append(ul_m.group(1))
            continue
        ol_m = _OL_RE.match(stripped)
        if ol_m is not None:
            _flush_para()
            if list_kind != "ol":
                _flush_list()
                list_kind = "ol"
            list_items.append(ol_m.group(2))
            continue
        _flush_list()
        para_lines.append(stripped)

    _flush_para()
    _flush_list()

    out: list[str] = []
    last_idx = len(blocks) - 1
    for idx, (kind, payload) in enumerate(blocks):
        is_first = idx == 0
        is_last = idx == last_idx
        mb = "0px" if is_last else "5px"

        if kind == "pre":
            mt = "0px" if is_first else "4px"
            out.append(
                f'<pre style="font-family:{MONO_CSS};font-size:11px;background:{pre_bg};'
                f'color:{theme.text};border:1px solid {theme.thin};border-radius:6px;'
                f'padding:5px 7px;margin-top:{mt};margin-bottom:{mb};white-space:pre-wrap;">'
                f'{payload}</pre>'
            )
        elif kind in ("h1", "h2", "h3"):
            mt = "0px" if is_first else "6px"
            fs = {"h1": "13px", "h2": "12px", "h3": "12px"}[kind]
            out.append(
                f'<div style="font-size:{fs};font-weight:700;color:{theme.text};'
                f'margin-top:{mt};margin-bottom:{"0px" if is_last else "3px"};">'
                f'{_render_inline(payload, theme)}</div>'
            )
        elif kind in ("ul", "ol"):
            mt = "0px" if is_first else "2px"
            items_html: list[str] = []
            for item_i, item_text in enumerate(payload):
                item_mb = "0px" if item_i == len(payload) - 1 else "2px"
                items_html.append(
                    f'<li style="margin-top:0px;margin-bottom:{item_mb};line-height:126%;">'
                    f'{_render_inline(item_text, theme)}</li>'
                )
            out.append(
                f'<{kind} style="margin-top:{mt};margin-bottom:{mb};margin-left:0px;'
                f'padding-left:0px;-qt-list-indent:1;">{"".join(items_html)}</{kind}>'
            )
        else:
            joined = "<br/>".join(_render_inline(line, theme) for line in payload)
            out.append(
                f'<p style="margin-top:0px;margin-bottom:{mb};line-height:126%;">{joined}</p>'
            )

    body = "".join(out)
    return (
        f'<div style="color:{theme.text};font-size:12px;'
        f'word-wrap:break-word;overflow-wrap:anywhere;">{body}</div>'
    )


# Local import alias kept for type clarity without runtime overhead
Any = object
