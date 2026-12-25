"""HTTP v1/v2 sidecar helper for OpenCode (`opencode serve --hostname 127.0.0.1 --port 0`)."""

from __future__ import annotations

import json
import re
import threading
from typing import IO, TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from nulz.agent.cli_discovery import (
    build_cli_command,
    build_subprocess_env,
    spawn_cli_process,
    terminate_process_tree,
)
from nulz.agent.types import ContextUsage, ModelOption

if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost):\d+")


class OpenCodeHttpHelper:
    """Manages an optional loopback ``opencode serve`` process for models, context, and compact."""

    def __init__(self, *, base_url: str | None = None) -> None:
        self._explicit_url = base_url.rstrip("/") if (base_url is not None and base_url) else None
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._url: str | None = self._explicit_url

    @property
    def base_url(self) -> str | None:
        with self._lock:
            return self._url

    def ensure_started(
        self,
        binary: str,
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        timeout_s: float = 10.0,
    ) -> str | None:
        with self._lock:
            if self._explicit_url is not None and self._explicit_url:
                return self._explicit_url
            if (
                self._proc is not None
                and self._proc.poll() is None
                and self._url is not None
                and self._url
            ):
                return self._url
            self._close_locked()
            env = build_subprocess_env(extra_env=extra_env)
            cmd = build_cli_command(
                binary, ["serve", "--hostname", "127.0.0.1", "--port", "0"], env=env
            )
            proc = spawn_cli_process(cmd, cwd=cwd, env=env)
            found_url: list[str] = []
            ready = threading.Event()

            def _scan(stream: IO[bytes] | None) -> None:
                if stream is None:
                    return
                for raw in stream:
                    text = raw.decode("utf-8", errors="replace")
                    m = _URL_RE.search(text)
                    if m and not found_url:
                        found_url.append(m.group(0).rstrip("/"))
                        ready.set()

            threading.Thread(target=_scan, args=(proc.stdout,), daemon=True).start()
            threading.Thread(target=_scan, args=(proc.stderr,), daemon=True).start()
            if not ready.wait(timeout=timeout_s) or not found_url:
                terminate_process_tree(proc)
                return None
            self._proc = proc
            self._url = found_url[0]
            return self._url

    def _http_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> tuple[int, Any]:
        url = self.base_url
        if url is None or not url:
            return 0, None
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(f"{url}{path}", data=data, method=method, headers=headers)  # noqa: S310
        try:
            with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return resp.status, (json.loads(raw) if raw else {})
        except HTTPError as err:
            return err.code, None
        except (URLError, OSError, ValueError):
            return 0, None

    def _list_models_v2(self) -> tuple[list[ModelOption], str]:
        status, doc = self._http_json("GET", "/api/model")
        if status != 200 or not isinstance(doc, (dict, list)):
            return [], ""
        items = doc.get("models") if isinstance(doc, dict) else doc
        default_model = str(doc["default"]) if isinstance(doc, dict) and doc.get("default") else ""
        models: list[ModelOption] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                if not mid:
                    continue
                limit_tbl = item.get("limit") if isinstance(item.get("limit"), dict) else {}
                ctx = (
                    item.get("contextWindow")
                    or item.get("context_window")
                    or limit_tbl.get("context")
                )
                models.append(
                    ModelOption(
                        id=mid,
                        name=str(item.get("name") or mid),
                        context_window=(
                            int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None
                        ),
                    )
                )
        return models, default_model

    def _list_models_v1(self) -> tuple[list[ModelOption], str]:
        st_p, prov_doc = self._http_json("GET", "/provider")
        st_c, cfg_doc = self._http_json("GET", "/config")
        default_model = (
            str(cfg_doc["model"])
            if st_c == 200 and isinstance(cfg_doc, dict) and cfg_doc.get("model")
            else ""
        )
        models: list[ModelOption] = []
        if st_p != 200 or not isinstance(prov_doc, dict):
            return models, default_model
        providers = prov_doc.get("all") or prov_doc.get("providers") or []
        if not isinstance(providers, list):
            return models, default_model
        for prov in providers:
            if not isinstance(prov, dict):
                continue
            pid = str(prov.get("id") or "").strip()
            p_models = prov.get("models") or {}
            iterable = (
                p_models.values()
                if isinstance(p_models, dict)
                else (p_models if isinstance(p_models, list) else [])
            )
            for item in iterable:
                if not isinstance(item, dict):
                    continue
                raw_mid = str(item.get("id") or "").strip()
                if not raw_mid:
                    continue
                full_id = f"{pid}/{raw_mid}" if pid and "/" not in raw_mid else raw_mid
                limit_tbl = item.get("limit") if isinstance(item.get("limit"), dict) else {}
                ctx = limit_tbl.get("context") or item.get("contextWindow")
                models.append(
                    ModelOption(
                        id=full_id,
                        name=str(item.get("name") or full_id),
                        context_window=(
                            int(ctx) if isinstance(ctx, (int, float)) and ctx > 0 else None
                        ),
                    )
                )
        return models, default_model

    def list_models(self) -> tuple[list[ModelOption], str]:
        """Query v2 ``/api/model`` or v1 ``/provider`` + ``/config`` for OpenCode models."""
        models, default_model = self._list_models_v2()
        if models:
            return models, default_model or models[0].id
        models, default_model = self._list_models_v1()
        if not default_model and models:
            default_model = models[0].id
        return models, default_model

    def get_context_usage(self, session_id: str) -> ContextUsage | None:
        """Query v2 ``/api/session/:id/context`` or v1 ``/session/:id/message``."""
        base = self.base_url
        if not session_id or base is None or not base:
            return None
        st, doc = self._http_json("GET", f"/api/session/{session_id}/context")
        if st == 200 and isinstance(doc, dict):
            used = int(doc.get("usedTokens", doc.get("used", 0)) or 0)
            window = int(doc.get("contextWindow", doc.get("limit", doc.get("window", 0))) or 0)
            if used or window:
                return ContextUsage(
                    used_tokens=used,
                    window_tokens=window,
                    input_tokens=int(doc.get("inputTokens", 0) or 0),
                    output_tokens=int(doc.get("outputTokens", 0) or 0),
                    cached_tokens=int(doc.get("cachedTokens", 0) or 0),
                    source="opencode_http_v2",
                )

        st1, msgs = self._http_json("GET", f"/session/{session_id}/message")
        if st1 == 200 and isinstance(msgs, list) and msgs:
            for item in reversed(msgs):
                if not isinstance(item, dict):
                    continue
                raw_info = item.get("info")
                info: dict[str, Any] = raw_info if isinstance(raw_info, dict) else item
                tokens = info.get("tokens")
                if isinstance(tokens, dict):
                    inp = int(tokens.get("input", 0) or 0)
                    out = int(tokens.get("output", 0) or 0)
                    raw_cache = tokens.get("cache")
                    cache: dict[str, Any] = raw_cache if isinstance(raw_cache, dict) else {}
                    cached = int(cache.get("read", 0) or 0)
                    window = int(info.get("contextWindow", tokens.get("limit", 0)) or 0)
                    return ContextUsage(
                        used_tokens=inp + out + cached,
                        window_tokens=window,
                        input_tokens=inp,
                        output_tokens=out,
                        cached_tokens=cached,
                        source="opencode_http_v1",
                    )
        return None

    def compact(self, session_id: str) -> tuple[bool, str]:
        """Trigger OpenCode compaction via v2 ``/compact`` + ``/wait`` or v1 ``/summarize``."""
        base = self.base_url
        if not session_id or base is None or not base:
            return False, "OpenCode HTTP sidecar is not running."
        st2, _ = self._http_json("POST", f"/api/session/{session_id}/compact", {}, timeout_s=30.0)
        if st2 in (200, 202, 204):
            self._http_json("POST", f"/api/session/{session_id}/wait", {}, timeout_s=30.0)
            return True, "OpenCode session compacted via HTTP v2."
        st1, _ = self._http_json("POST", f"/session/{session_id}/summarize", {}, timeout_s=30.0)
        if st1 in (200, 202, 204):
            return True, "OpenCode session summarized via HTTP v1."
        return False, f"OpenCode HTTP compact endpoints returned {st2}/{st1}."

    def _close_locked(self) -> None:
        if self._proc is not None:
            terminate_process_tree(self._proc)
            self._proc = None
        if self._explicit_url is None or not self._explicit_url:
            self._url = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()
