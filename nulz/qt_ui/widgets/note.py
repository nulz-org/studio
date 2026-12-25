"""Markdown & image Note widget card with inline editor, paste, and drag-and-drop."""

from __future__ import annotations

import base64
import binascii
import contextlib
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QUrl, Signal
from PySide6.QtGui import (
    QDesktopServices,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QImage,
    QImageWriter,
    QKeyEvent,
    QMouseEvent,
    QResizeEvent,
    QTextDocument,
    QTextOption,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QStackedWidget,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.agent.markdown_view import (
    decode_deeplink_target,
    render_markdown_html,
    toggle_markdown_task,
)
from nulz.qt_ui.card_base import WidgetCardBase, WidgetRenderContext
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.widgets._common import clipboard_image, opt_scrollbar

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.services import DialogService
    from nulz.workspace import WidgetSpec

MAX_NOTE_IMAGE_EDGE = 1600
MAX_NOTE_IMAGES = 24
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"})
_TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
_NOTE_IMG_REF_RE = re.compile(r"note-img://([A-Za-z0-9_-]+)")


def encode_qimage_to_note_entry(
    image: QImage, *, name: str = "image.png", max_edge: int = MAX_NOTE_IMAGE_EDGE
) -> dict[str, str] | None:
    """Downscale if needed and encode a QImage into a portable Note image dict."""
    if image.isNull():
        return None
    scaled = image
    if max(image.width(), image.height()) > max_edge:
        scaled = image.scaled(
            max_edge,
            max_edge,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    ok = QImageWriter(buf, QByteArray(b"PNG")).write(scaled)
    buf.close()
    if not ok or ba.isEmpty():
        return None
    img_id = f"img-{uuid.uuid4().hex[:8]}"
    return {
        "id": img_id,
        "name": name or f"{img_id}.png",
        "mime": "image/png",
        "data_b64": base64.b64encode(bytes(ba.data())).decode("ascii"),
    }


def encode_image_file_to_note_entry(path: Path) -> dict[str, str] | None:
    """Load an image file from disk into a portable Note image dict."""
    if not path.is_file():
        return None
    img = QImage(str(path))
    if img.isNull():
        return None
    return encode_qimage_to_note_entry(img, name=path.name)


class _NoteBrowser(QTextBrowser):
    """Scrollable Markdown viewer with double-click edit trigger, paste, and file drop."""

    double_clicked = Signal()
    image_pasted = Signal(object)  # QImage
    files_dropped = Signal(list)  # list[Path]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("NoteMarkdownView")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAcceptDrops(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.document().setDocumentMargin(2.0)
        self.document().setIndentWidth(16.0)
        opt = self.document().defaultTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultTextOption(opt)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            # Rapidly toggling checkboxes or clicking links should not open raw Markdown edit mode.
            anchor = self.anchorAt(event.position().toPoint())
            if anchor:
                event.accept()
                return
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_V and (
            event.modifiers()
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        ):
            img = clipboard_image()
            if img is not None:
                self.image_pasted.emit(img)
                event.accept()
                return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [
                Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()
            ]
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


class _NoteEditor(QPlainTextEdit):
    """Inline Markdown editor with Ctrl+Enter/Esc finish, image paste, and file drop."""

    finish_requested = Signal()
    image_pasted = Signal(object)  # QImage
    files_dropped = Signal(list)  # list[Path]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("NoteMarkdownEditor")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAcceptDrops(True)
        self.setPlaceholderText(
            "Write Markdown here...\n"
            "Paste screenshots (Cmd/Ctrl+V) or drop images / .md files.\n"
            "Press Cmd/Ctrl+Enter or Esc to view."
        )

    def keyPressEvent(self, event: QKeyEvent) -> None:
        mods = event.modifiers()
        if event.key() == Qt.Key.Key_Escape:
            self.finish_requested.emit()
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        ):
            self.finish_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_V and (
            mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        ):
            img = clipboard_image()
            if img is not None:
                self.image_pasted.emit(img)
                event.accept()
                return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [
                Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()
            ]
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


class NoteWidgetCard(WidgetCardBase):
    """Dashboard Note card rendering arbitrary GFM Markdown and embedded/dropped images."""

    def __init__(
        self,
        spec: WidgetSpec,
        parent: QWidget | None = None,
        *,
        dialogs_provider: Callable[[], DialogService] | None = None,
    ) -> None:
        super().__init__(spec, parent)
        self._dialogs_provider = dialogs_provider
        self._editing = False
        self._decoded_images: dict[str, QImage] = {}
        self._last_render_sig: tuple[Any, ...] | None = None

        # Add compact header buttons (Insert Image + Edit/Done toggle) before the '...' menu button.
        hdr_layout = self._header.layout()
        if isinstance(hdr_layout, QHBoxLayout):
            menu_idx = hdr_layout.indexOf(self._menu_btn)
            insert_at = menu_idx if menu_idx >= 0 else hdr_layout.count()

            self._img_btn = QToolButton(self._header)
            self._img_btn.setObjectName("WidgetMenuBtn")
            self._img_btn.setFixedSize(20, 18)
            self._img_btn.setIconSize(QSize(13, 13))
            self._img_btn.setCursor(Qt.CursorShape.ArrowCursor)
            self._img_btn.setToolTip("Insert image into note")
            self._img_btn.clicked.connect(self._prompt_insert_image)
            hdr_layout.insertWidget(insert_at, self._img_btn, 0, Qt.AlignmentFlag.AlignVCenter)

            self._edit_btn = QToolButton(self._header)
            self._edit_btn.setObjectName("WidgetMenuBtn")
            self._edit_btn.setFixedSize(20, 18)
            self._edit_btn.setIconSize(QSize(13, 13))
            self._edit_btn.setCursor(Qt.CursorShape.ArrowCursor)
            self._edit_btn.setToolTip("Edit Markdown (double-click body)")
            self._edit_btn.clicked.connect(self.toggle_edit_mode)
            hdr_layout.insertWidget(insert_at + 1, self._edit_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self._img_btn = QToolButton(self._header)
            self._edit_btn = QToolButton(self._header)

        body_lay = QVBoxLayout(self.body)
        body_lay.setContentsMargins(6, 5, 6, 5)
        body_lay.setSpacing(0)

        self._stack = QStackedWidget(self.body)
        body_lay.addWidget(self._stack, 1)

        self.viewer = _NoteBrowser(self._stack)
        self.viewer.anchorClicked.connect(self._on_link_clicked)
        self.viewer.double_clicked.connect(lambda: self.set_edit_mode(True))
        self.viewer.image_pasted.connect(self._on_image_pasted)
        self.viewer.files_dropped.connect(self._on_files_dropped)
        self._stack.addWidget(self.viewer)

        self.editor = _NoteEditor(self._stack)
        self.editor.finish_requested.connect(lambda: self.set_edit_mode(False))
        self.editor.image_pasted.connect(self._on_image_pasted)
        self.editor.files_dropped.connect(self._on_files_dropped)
        self._stack.addWidget(self.editor)

        self._sync_header_icons()
        self._sync_theme_styles()
        self._rebuild_decoded_images()
        self._render_preview()

    # --- Public helpers ---

    @property
    def is_editing(self) -> bool:
        return self._editing

    def set_edit_mode(self, editing: bool) -> None:  # noqa: FBT001
        if editing == self._editing:
            return
        self._editing = bool(editing)
        if self._editing:
            self.editor.setPlainText(str(self.spec.options.get("markdown", "")))
            self._stack.setCurrentWidget(self.editor)
            self.editor.setFocus()
        else:
            self._commit_editor_text()
            self._stack.setCurrentWidget(self.viewer)
            self._render_preview(force=True)
        self._sync_header_icons()

    def toggle_edit_mode(self) -> None:
        self.set_edit_mode(not self._editing)

    def set_theme(self, theme: ThemeTokens) -> None:
        super().set_theme(theme)
        self._sync_theme_styles()
        self._sync_header_icons()
        if not self._editing:
            self._render_preview(force=True)

    def _sync_header_icons(self) -> None:
        t = self._theme
        ico_s = scaled_px(13)
        self._img_btn.setIcon(render_icon("image", t.muted, ico_s))
        if self._editing:
            self._edit_btn.setIcon(render_icon("check", t.cyan, ico_s))
            self._edit_btn.setToolTip("Finish editing (Cmd/Ctrl+Enter)")
        else:
            self._edit_btn.setIcon(render_icon("pencil", t.muted, ico_s))
            self._edit_btn.setToolTip("Edit Markdown (double-click body)")

    def _sync_theme_styles(self) -> None:
        t = self._theme
        self.viewer.setStyleSheet(
            f"QTextBrowser#NoteMarkdownView {{ background: transparent; border: none; "
            f"color: {t.text}; padding: 0px; }}"
        )
        self.editor.setStyleSheet(
            f"QPlainTextEdit#NoteMarkdownEditor {{ background: {t.bg}; color: {t.text}; "
            f"border: 1px solid {t.thin}; border-radius: 3px; padding: 4px 6px; "
            f"font-family: {MONO_CSS}; font-size: {scaled_px(11)}px; }}"
        )

    def _current_images(self) -> list[dict[str, str]]:
        raw = self.spec.options.get("images")
        if not isinstance(raw, list):
            return []
        return [
            dict(item)
            for item in raw
            if isinstance(item, dict) and item.get("id") and item.get("data_b64")
        ]

    def _rebuild_decoded_images(self) -> None:
        self._decoded_images.clear()
        doc = self.viewer.document()
        for entry in self._current_images():
            img_id = str(entry.get("id", ""))
            b64 = str(entry.get("data_b64", ""))
            if not img_id or not b64:
                continue
            try:
                raw_bytes = base64.b64decode(b64)
            except (binascii.Error, ValueError):
                raw_bytes = b""
            if not raw_bytes:
                continue
            qimg = QImage.fromData(raw_bytes)
            if not qimg.isNull():
                self._decoded_images[img_id] = qimg
                doc.addResource(
                    QTextDocument.ResourceType.ImageResource,
                    QUrl(f"note-img://{img_id}"),
                    qimg,
                )

    def _commit_options(self, markdown: str, images: list[dict[str, str]]) -> None:
        opts = dict(self.spec.options)
        opts["markdown"] = markdown
        opts["images"] = images[:MAX_NOTE_IMAGES]
        self.spec = replace(self.spec, options=opts)
        self._rebuild_decoded_images()
        self.options_updated.emit(self.spec.id, opts)

    def _commit_editor_text(self) -> None:
        new_md = self.editor.toPlainText()
        old_md = str(self.spec.options.get("markdown", ""))
        if new_md != old_md:
            self._commit_options(new_md, self._current_images())

    def _append_image_entries(self, entries: list[dict[str, str]]) -> None:
        if not entries:
            return
        images = self._current_images()
        md = (
            self.editor.toPlainText()
            if self._editing
            else str(self.spec.options.get("markdown", ""))
        )
        added_refs: list[str] = []
        for entry in entries:
            if len(images) >= MAX_NOTE_IMAGES:
                break
            images.append(entry)
            added_refs.append(f"![{entry['name']}](note-img://{entry['id']})")
        if not added_refs:
            return
        snippet = "\n".join(added_refs)
        if self._editing:
            cursor = self.editor.textCursor()
            prefix = "\n" if (md and not md.endswith("\n")) else ""
            cursor.insertText(f"{prefix}{snippet}\n")
            md = self.editor.toPlainText()
        else:
            md = f"{md.rstrip()}\n\n{snippet}" if md.strip() else snippet
        self._commit_options(md, images)
        self._render_preview(force=True)

    def _prompt_insert_image(self) -> None:
        dialogs = (
            self._dialogs_provider()
            if self._dialogs_provider is not None
            else resolve_dialog_service(self)
        )
        files, _ = dialogs.open_files(
            self,
            "Insert Image into Note",
            "",
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
        )
        if not files:
            return
        entries = [e for f in files if (e := encode_image_file_to_note_entry(Path(f))) is not None]
        self._append_image_entries(entries)

    def _on_image_pasted(self, image: QImage) -> None:
        entry = encode_qimage_to_note_entry(image, name="pasted-image.png")
        if entry is not None:
            self._append_image_entries([entry])

    def _collect_dropped_content(self, paths: list[Path]) -> tuple[list[dict[str, str]], list[str]]:
        img_entries: list[dict[str, str]] = []
        md_chunks: list[str] = []
        for p in paths:
            if not p.is_file():
                continue
            suf = p.suffix.lower()
            if suf in _IMAGE_SUFFIXES:
                entry = encode_image_file_to_note_entry(p)
                if entry is not None:
                    img_entries.append(entry)
            elif suf in _TEXT_SUFFIXES:
                with contextlib.suppress(OSError):
                    md_chunks.append(p.read_text(encoding="utf-8", errors="replace"))
        return img_entries, md_chunks

    def _on_files_dropped(self, paths: list[Path]) -> None:
        img_entries, md_chunks = self._collect_dropped_content(paths)
        if md_chunks:
            cur_md = (
                self.editor.toPlainText()
                if self._editing
                else str(self.spec.options.get("markdown", ""))
            )
            joined = "\n\n".join(chunk.strip() for chunk in md_chunks if chunk.strip())
            if joined:
                next_md = f"{cur_md.rstrip()}\n\n{joined}" if cur_md.strip() else joined
                if self._editing:
                    self.editor.setPlainText(next_md)
                self._commit_options(next_md, self._current_images())
                self._render_preview(force=True)
        if img_entries:
            self._append_image_entries(img_entries)

    def _render_preview(self, *, force: bool = False) -> None:
        md = str(self.spec.options.get("markdown", ""))
        images = self._current_images()
        vw = max(120, self.viewer.viewport().width() - 10)
        sig = (md, tuple(e["id"] for e in images), self._theme.name, vw // 8)
        if not force and sig == self._last_render_sig:
            return
        self._last_render_sig = sig

        # Append any embedded images not explicitly referenced in markdown so nothing is hidden.
        referenced = set(_NOTE_IMG_REF_RE.findall(md))
        extra_lines = [
            f"![{e.get('name', e['id'])}](note-img://{e['id']})"
            for e in images
            if e["id"] not in referenced
        ]
        effective_md = md
        if extra_lines:
            extra_block = "\n\n".join(extra_lines)
            effective_md = f"{md.rstrip()}\n\n{extra_block}" if md.strip() else extra_block

        if not effective_md.strip():
            self.viewer.setHtml(
                f'<div style="color:{self._theme.muted};font-size:11px;padding:6px 2px;">'
                "Double-click to write Markdown, or drop / paste images here.</div>"
            )
            return

        image_widths: dict[str, int] = {}
        for img_id, qimg in self._decoded_images.items():
            image_widths[f"note-img://{img_id}"] = min(qimg.width(), vw)

        html_out = render_markdown_html(
            effective_md,
            self._theme,
            allow_images=True,
            image_widths=image_widths,
            interactive_tasks=True,
        )
        vbar = opt_scrollbar(self.viewer.verticalScrollBar())
        prev_scroll = vbar.value() if vbar is not None else 0
        self.viewer.setHtml(html_out)
        if vbar is not None:
            vbar.setValue(min(prev_scroll, vbar.maximum()))

    def _toggle_task_link(self, target: str) -> None:
        try:
            task_idx = int(target)
        except ValueError:
            return
        cur_md = str(self.spec.options.get("markdown", ""))
        next_md = toggle_markdown_task(cur_md, task_idx)
        if next_md != cur_md:
            self._commit_options(next_md, self._current_images())
            self._render_preview(force=True)

    def _open_rom_deeplink(self, target: str) -> None:
        win = self.window()
        rom_plugin = getattr(win, "rom_plugin", None)
        if rom_plugin is None:
            return
        try:
            rom_plugin.open_table_widget(target)
        except (KeyError, LookupError, RuntimeError, ValueError) as error:
            toasts = getattr(win, "toasts", None)
            if toasts is not None:
                toasts.push(f"Cannot open ROM table {target}: {error}")

    def _on_link_clicked(self, url: QUrl) -> None:
        scheme, target = decode_deeplink_target(url.toString())
        if scheme == "note-task" and target:
            self._toggle_task_link(target)
            return
        if scheme == "rom" and target:
            self._open_rom_deeplink(target)
        elif scheme == "replay" and target:
            ctrl = getattr(self.window(), "controller", None)
            if ctrl is not None and ctrl.player is not None:
                with contextlib.suppress(ValueError):
                    ctrl.replay_seek(float(target), keep_recording=True)
        elif scheme in ("http", "https"):
            QDesktopServices.openUrl(url)

    # --- WidgetCardBase overrides ---

    def update_spec(self, spec: WidgetSpec) -> None:
        super().update_spec(spec)
        self._rebuild_decoded_images()
        if not self._editing:
            self._render_preview(force=True)

    def apply_theme(self, theme: ThemeTokens) -> None:
        self.set_theme(theme)

    def render_data(self, ctx: WidgetRenderContext) -> None:
        if ctx.theme.name != self._theme.name:
            self.set_theme(ctx.theme)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if not self._editing:
            self._render_preview()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [
                Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()
            ]
            if paths:
                self._on_files_dropped(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)
