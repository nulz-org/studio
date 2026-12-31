"""Atomic persistent storage and portable .tar.gz export/import for agent chat sessions."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import tarfile
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from nulz import PRODUCT_SLUG, __version__
from nulz.agent.types import (
    ChatMessage,
    SessionMetadata,
    UiAttachment,
    new_agent_id,
)
from nulz.mcp.grants import default_config_dir

MAX_ARCHIVE_UNPACK_BYTES = 200 * 1024 * 1024  # 200 MiB safety ceiling
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")


def default_sessions_dir() -> Path:
    return default_config_dir() / "agent_sessions"


def _atomic_write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        tmp_path.replace(path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return path


def _validate_session_id(session_id: str) -> str:
    cleaned = session_id.strip()
    if not _SESSION_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid session_id: {session_id!r}")
    return cleaned


def _portable_message_dict(msg: ChatMessage) -> dict[str, Any]:
    doc = msg.to_dict()
    cleaned_atts = []
    for att in doc.get("attachments", ()):
        att_copy = dict(att)
        payload = dict(att_copy.get("payload") or {})
        for key in ("path", "file_path", "rom_path", "replay_path"):
            if key in payload and isinstance(payload[key], str):
                payload[key] = Path(payload[key]).name
        att_copy["payload"] = payload
        cleaned_atts.append(att_copy)
    doc["attachments"] = cleaned_atts
    return doc


def _validate_tar_members(
    tar: tarfile.TarFile,
    max_bytes: int,
) -> list[tarfile.TarInfo]:
    total_size = 0
    valid_members: list[tarfile.TarInfo] = []
    for member in tar.getmembers():
        if member.issym() or member.islnk() or member.isdev():
            raise ValueError(f"Unsafe archive entry type: {member.name!r}")
        rel = Path(member.name)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Path traversal rejected in archive: {member.name!r}")
        if member.size < 0:
            raise ValueError(f"Negative member size in archive: {member.name!r}")
        total_size += member.size
        if total_size > max_bytes:
            raise ValueError(f"Archive unpacked size exceeds safety limit ({max_bytes} bytes).")
        if member.isfile():
            valid_members.append(member)
    return valid_members


def _read_session_archive(
    archive: Path,
    max_bytes: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[tuple[str, bytes]]]:
    session_doc: dict[str, Any] | None = None
    chat_doc: dict[str, Any] | None = None
    assets_payloads: list[tuple[str, bytes]] = []
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in _validate_tar_members(tar, max_bytes):
            fh = tar.extractfile(member)
            if fh is None:
                continue
            data = fh.read()
            norm = member.name.lstrip("./")
            if norm == "session.json":
                session_doc = json.loads(data.decode("utf-8"))
            elif norm == "chat.json":
                chat_doc = json.loads(data.decode("utf-8"))
            elif norm.startswith("assets/"):
                fname = Path(norm).name
                if fname:
                    assets_payloads.append((fname, data))
    return session_doc, chat_doc, assets_payloads


class SessionStore:
    """Thread-safe disk store for global dashboard chat sessions."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else default_sessions_dir()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def session_dir(self, session_id: str) -> Path:
        return self.root_dir / _validate_session_id(session_id)

    def assets_dir(self, session_id: str) -> Path:
        path = self.session_dir(session_id) / "assets"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def list_sessions(self) -> list[SessionMetadata]:
        with self._lock:
            items: list[SessionMetadata] = []
            if not self.root_dir.is_dir():
                return items
            for child in self.root_dir.iterdir():
                if not child.is_dir():
                    continue
                meta_file = child / "session.json"
                if not meta_file.is_file():
                    continue
                try:
                    doc = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(doc, dict):
                        items.append(SessionMetadata.from_dict(doc))
                except (OSError, ValueError):
                    continue
            items.sort(key=lambda m: m.updated_at, reverse=True)
            return items

    def create_session(
        self,
        *,
        title: str = "New Session",
        engine: str = "",
        model: str = "",
        effort: str = "",
        session_id: str | None = None,
    ) -> SessionMetadata:
        sid = (
            _validate_session_id(session_id)
            if (session_id is not None and session_id)
            else new_agent_id("sess")
        )
        now = time.time()
        meta = SessionMetadata(
            id=sid,
            title=title.strip() or "New Session",
            engine=engine,
            model=model,
            effort=effort,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            sdir = self.session_dir(sid)
            (sdir / "assets").mkdir(parents=True, exist_ok=True)
            _atomic_write_json(sdir / "session.json", meta.to_dict())
            _atomic_write_json(sdir / "chat.json", {"version": 1, "messages": []})
        return meta

    def load_metadata(self, session_id: str) -> SessionMetadata:
        with self._lock:
            meta_file = self.session_dir(session_id) / "session.json"
            if not meta_file.is_file():
                raise FileNotFoundError(f"Session not found: {session_id}")
            doc = json.loads(meta_file.read_text(encoding="utf-8"))
            return SessionMetadata.from_dict(doc)

    def save_metadata(self, meta: SessionMetadata) -> SessionMetadata:
        meta.updated_at = time.time()
        with self._lock:
            sdir = self.session_dir(meta.id)
            sdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(sdir / "session.json", meta.to_dict())
        return meta

    def update_metadata(
        self,
        session_id: str,
        mutator: Callable[[SessionMetadata], bool | None],
    ) -> SessionMetadata:
        """Atomically load, mutate, and persist session metadata under ``self._lock``.

        ``mutator`` must not re-enter ``SessionStore`` methods (``self._lock`` is non-reentrant).
        Returning ``False`` skips writing and returns the unmodified metadata.
        """
        with self._lock:
            meta_file = self.session_dir(session_id) / "session.json"
            if not meta_file.is_file():
                raise FileNotFoundError(f"Session not found: {session_id}")
            meta = SessionMetadata.from_dict(json.loads(meta_file.read_text(encoding="utf-8")))
            if mutator(meta) is False:
                return meta
            meta.updated_at = time.time()
            _atomic_write_json(meta_file, meta.to_dict())
            return meta

    def load_messages(self, session_id: str) -> list[ChatMessage]:
        with self._lock:
            chat_file = self.session_dir(session_id) / "chat.json"
            if not chat_file.is_file():
                return []
            doc = json.loads(chat_file.read_text(encoding="utf-8"))
            raw_msgs = doc.get("messages") if isinstance(doc, dict) else []
            return [ChatMessage.from_dict(item) for item in raw_msgs if isinstance(item, dict)]

    def save_messages(self, session_id: str, messages: list[ChatMessage]) -> None:
        with self._lock:
            sdir = self.session_dir(session_id)
            sdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(
                sdir / "chat.json",
                {"version": 1, "messages": [m.to_dict() for m in messages]},
            )

    def append_message(self, session_id: str, message: ChatMessage) -> list[ChatMessage]:
        with self._lock:
            sdir = self.session_dir(session_id)
            meta_file = sdir / "session.json"
            if not meta_file.is_file():
                raise FileNotFoundError(f"Session not found: {session_id}")
            chat_file = sdir / "chat.json"
            messages: list[ChatMessage] = []
            if chat_file.is_file():
                try:
                    doc = json.loads(chat_file.read_text(encoding="utf-8"))
                    messages = [
                        ChatMessage.from_dict(item)
                        for item in (doc.get("messages") or ())
                        if isinstance(item, dict)
                    ]
                except (OSError, ValueError):
                    messages = []
            messages.append(message)
            _atomic_write_json(
                chat_file,
                {"version": 1, "messages": [m.to_dict() for m in messages]},
            )
            with suppress(OSError, ValueError):
                meta = SessionMetadata.from_dict(json.loads(meta_file.read_text(encoding="utf-8")))
                meta.updated_at = time.time()
                _atomic_write_json(meta_file, meta.to_dict())
            return messages

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            sdir = self.session_dir(session_id)
            if not sdir.is_dir():
                return False
            shutil.rmtree(sdir)
            return True

    def store_asset_bytes(
        self,
        session_id: str,
        data: bytes,
        *,
        filename: str = "attachment.bin",
        mime_type: str = "",
    ) -> tuple[str, Path, str, int]:
        """Persist raw bytes inside the session's ``assets/`` directory."""
        suffix = Path(filename).suffix.lower()
        if not _SAFE_EXT_RE.fullmatch(suffix):
            suffix = mimetypes.guess_extension(mime_type or "") or ".bin"
            if not _SAFE_EXT_RE.fullmatch(suffix):
                suffix = ".bin"
        digest = hashlib.sha256(data).hexdigest()[:12]
        asset_id = f"asset-{digest}-{new_agent_id('a')[-6:]}{suffix}"
        resolved_mime = mime_type or (
            mimetypes.guess_type(filename)[0] or "application/octet-stream"
        )
        with self._lock:
            dst = self.assets_dir(session_id) / asset_id
            fd, tmp_name = tempfile.mkstemp(prefix=".asset.", dir=dst.parent)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                tmp_path.replace(dst)
            except BaseException:
                with suppress(OSError):
                    tmp_path.unlink()
                raise
        return asset_id, dst, resolved_mime, len(data)

    def store_asset_file(
        self,
        session_id: str,
        src_path: Path,
        *,
        mime_type: str = "",
    ) -> tuple[str, Path, str, int]:
        path = Path(src_path).expanduser().resolve()
        data = path.read_bytes()
        return self.store_asset_bytes(session_id, data, filename=path.name, mime_type=mime_type)

    def resolve_asset_path(self, session_id: str, asset_id: str) -> Path | None:
        cleaned = Path(asset_id).name
        if cleaned != asset_id or not cleaned:
            return None
        candidate = (self.session_dir(session_id) / "assets" / cleaned).resolve()
        assets_root = (self.session_dir(session_id) / "assets").resolve()
        try:
            candidate.relative_to(assets_root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def find_attachment(self, session_id: str, attachment_id: str) -> UiAttachment | None:
        for msg in reversed(self.load_messages(session_id)):
            for att in msg.attachments:
                if attachment_id in {att.id, att.asset_id}:
                    return att
        return None

    def export_session_archive(self, session_id: str, dest_path: Path) -> Path:
        """Export a portable ``.tar.gz`` archive stripped of thread IDs, tokens, and host paths."""
        meta = self.load_metadata(session_id)
        messages = self.load_messages(session_id)
        assets_root = self.session_dir(session_id) / "assets"

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "format_version": 1,
            "product": PRODUCT_SLUG,
            "app_version": __version__,
            "exported_at": time.time(),
            "session_title": meta.title,
        }
        session_bytes = (
            json.dumps(meta.to_dict(portable=True), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        chat_bytes = (
            json.dumps(
                {"version": 1, "messages": [_portable_message_dict(m) for m in messages]},
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        def _add_bytes(tar: tarfile.TarFile, arcname: str, payload: bytes) -> None:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(payload))

        with self._lock:
            fd, tmp_name = tempfile.mkstemp(prefix=".export.", suffix=".tar.gz", dir=dest.parent)
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                with tarfile.open(tmp_path, mode="w:gz") as tar:
                    _add_bytes(tar, "manifest.json", manifest_bytes)
                    _add_bytes(tar, "session.json", session_bytes)
                    _add_bytes(tar, "chat.json", chat_bytes)
                    if assets_root.is_dir():
                        for asset in sorted(assets_root.iterdir()):
                            if asset.is_file() and not asset.is_symlink():
                                tar.add(asset, arcname=f"assets/{asset.name}", recursive=False)
                tmp_path.replace(dest)
            except BaseException:
                with suppress(OSError):
                    tmp_path.unlink()
                raise
        return dest

    def import_session_archive(
        self,
        archive_path: Path,
        *,
        max_bytes: int = MAX_ARCHIVE_UNPACK_BYTES,
    ) -> SessionMetadata:
        """Import a portable ``.tar.gz`` session archive with strict traversal and size guards."""
        archive = Path(archive_path).expanduser().resolve()
        if not archive.is_file():
            raise FileNotFoundError(f"Archive not found: {archive}")

        new_sid = new_agent_id("sess")
        session_doc, chat_doc, assets_payloads = _read_session_archive(archive, max_bytes)
        if not isinstance(session_doc, dict):
            raise ValueError("Archive is missing a valid session.json.")
        meta = SessionMetadata.from_dict(session_doc)
        meta.id = new_sid
        meta.thread_id = None
        meta.updated_at = time.time()

        messages = [
            ChatMessage.from_dict(item)
            for item in ((chat_doc or {}).get("messages") or ())
            if isinstance(item, dict)
        ]
        with self._lock:
            sdir = self.session_dir(new_sid)
            adir = sdir / "assets"
            adir.mkdir(parents=True, exist_ok=True)
            for fname, payload in assets_payloads:
                (adir / fname).write_bytes(payload)
            _atomic_write_json(sdir / "session.json", meta.to_dict())
            _atomic_write_json(
                sdir / "chat.json",
                {"version": 1, "messages": [m.to_dict() for m in messages]},
            )
        return meta
