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


def _render_inline(text: str, theme: ThemeTokens) -> str:
    escaped = html.escape(text, quote=True)
    # Protect inline code spans first so link/bold regexes do not alter code.
    code_tokens: list[str] = []

    def _code_sub(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(
            f'<code style="font-family:{MONO_CSS};background:{theme.raised};'
            f'color:{theme.cyan};padding:1px 4px;border-radius:3px;">{match.group(1)}</code>'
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
    """Convert Markdown text into safe Qt rich-text HTML preserving rom:// and replay:// links."""
    if not markdown:
        return ""
    fenced_blocks: list[str] = []

    def _fence_sub(match: re.Match[str]) -> str:
        idx = len(fenced_blocks)
        body = html.escape(match.group(2).rstrip("\n"), quote=False)
        fenced_blocks.append(
            f'<pre style="font-family:{MONO_CSS};font-size:11px;background:{theme.raised};'
            f'color:{theme.text};border:1px solid {theme.line};border-radius:4px;'
            f'padding:6px 8px;margin:4px 0;white-space:pre-wrap;">{body}</pre>'
        )
        return f"\n\x00FENCE{idx}\x00\n"

    working = _FENCE_RE.sub(_fence_sub, markdown)
    lines = working.splitlines()
    out: list[str] = []
    in_list = False

    def _close_list() -> None:
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            _close_list()
            continue
        if stripped.startswith("\x00FENCE") and stripped.endswith("\x00"):
            _close_list()
            idx = int(stripped[len("\x00FENCE") : -1])
            out.append(fenced_blocks[idx])
            continue
        if stripped.startswith("### "):
            _close_list()
            out.append(
                f'<div style="font-size:12px;font-weight:700;color:{theme.text};margin:6px 0 3px 0;">'
                f'{_render_inline(stripped[4:], theme)}</div>'
            )
            continue
        if stripped.startswith("## "):
            _close_list()
            out.append(
                f'<div style="font-size:13px;font-weight:700;color:{theme.text};margin:7px 0 3px 0;">'
                f'{_render_inline(stripped[3:], theme)}</div>'
            )
            continue
        if stripped.startswith("# "):
            _close_list()
            out.append(
                f'<div style="font-size:14px;font-weight:700;color:{theme.text};margin:8px 0 4px 0;">'
                f'{_render_inline(stripped[2:], theme)}</div>'
            )
            continue
        if stripped.startswith("- ") or stripped.startswith("* "):
            if not in_list:
                out.append('<ul style="margin:3px 0 4px 16px;padding:0;">')
                in_list = True
            out.append(f'<li style="margin:2px 0;">{_render_inline(stripped[2:], theme)}</li>')
            continue
        _close_list()
        out.append(f'<p style="margin:3px 0;line-height:1.38;">{_render_inline(raw_line, theme)}</p>')

    _close_list()
    body = "".join(out)
    return f'<div style="word-wrap:break-word;overflow-wrap:anywhere;">{body}</div>'
