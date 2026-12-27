"""Capture v1 wire normalization and gzipped HTTPS batch submission for analytics."""

from __future__ import annotations

import contextlib
import gzip
import json
import re
import ssl
import threading
import urllib.parse
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests
from posthog.request import DatetimeSerializer
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

CAPTURE_V1_PATH = "/i/v1/analytics/events"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 3.0

_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_REDIRECTS = 5
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 299
_REDIRECT_STATUSES = frozenset({307, 308})
_SPLITTABLE_CLIENT_STATUSES = frozenset({400, 413, 422})
_LEGACY_OPTION_PROPERTIES: tuple[tuple[str, str], ...] = (
    ("$cookieless_mode", "cookieless_mode"),
    ("$ignore_sent_at", "disable_skew_correction"),
    ("$product_tour_id", "product_tour_id"),
    ("$process_person_profile", "process_person_profile"),
)
_TOPLEVEL_SENTINELS: tuple[tuple[str, str], ...] = (
    ("$session_id", "session_id"),
    ("$window_id", "window_id"),
)
_LONE_SURROGATE_ESCAPE = re.compile(
    r"\\\\|\\ud[89ab][0-9a-f]{2}\\ud[c-f][0-9a-f]{2}|\\ud[89a-f][0-9a-f]{2}"
)
_SSL_CONTEXT_LOCK = threading.Lock()
_CACHED_SSL_CONTEXT: ssl.SSLContext | None = None
_THREAD_LOCAL = threading.local()


def _posthog_sdk_info() -> str:
    try:
        from posthog.version import VERSION as PH_VERSION  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return "posthog-python/8"
    else:
        return f"posthog-python/{PH_VERSION}"


def rfc3339_utc(dt: datetime | None = None) -> str:
    """Format a UTC datetime in PostHog Capture v1 RFC 3339 form."""
    ts = datetime.now(tz=UTC) if dt is None else dt.astimezone(UTC)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_timestamp_epoch(raw: object) -> float | None:
    """Parse an RFC 3339 string or datetime into POSIX epoch seconds."""
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return dt.timestamp()
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _normalize_timestamp(raw: object) -> str:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return rfc3339_utc(dt)
    if isinstance(raw, str):
        epoch = parse_timestamp_epoch(raw)
        if epoch is not None:
            return rfc3339_utc(datetime.fromtimestamp(epoch, tz=UTC))
    return rfc3339_utc()


def canonical_uuid(value: object) -> str | None:
    """Return canonical lowercase hyphenated UUID text, or None if invalid."""
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        return None


def repair_lone_surrogate_escapes(data: str) -> str:
    """Replace unpaired JSON UTF-16 surrogate escapes with U+FFFD."""
    if "\\ud" not in data:
        return data
    return _LONE_SURROGATE_ESCAPE.sub(
        lambda match: match[0] if len(match[0]) != 6 else "\\ufffd",
        data,
    )


def serialize_v1_json(obj: object) -> str:
    """Serialize ``obj`` to Capture v1 JSON using PostHog's DatetimeSerializer."""
    raw = json.dumps(
        obj,
        cls=DatetimeSerializer,
        separators=(",", ":"),
        allow_nan=False,
    )
    return repair_lone_surrogate_escapes(raw)


def _merge_person_properties(msg: Mapping[str, Any], properties: dict[str, Any]) -> None:
    for key in ("$set", "$set_once"):
        top_val = msg.get(key)
        if top_val is None:
            continue
        existing = properties.get(key)
        if isinstance(top_val, Mapping) and isinstance(existing, Mapping):
            properties[key] = {**existing, **top_val}
        else:
            properties[key] = top_val


def _extract_event_options(
    msg: Mapping[str, Any],
    properties: dict[str, Any],
) -> dict[str, Any]:
    raw_opts = msg.get("options")
    options: dict[str, Any] = (
        {str(k): v for k, v in raw_opts.items() if v is not None}
        if isinstance(raw_opts, Mapping)
        else {}
    )
    for prop_key, option_key in _LEGACY_OPTION_PROPERTIES:
        if prop_key not in properties:
            continue
        legacy = properties.pop(prop_key)
        if legacy is not None and option_key not in options:
            options[option_key] = legacy
    options.setdefault("process_person_profile", False)
    properties["$geoip_disable"] = True
    return options


def _extract_top_level_fields(
    msg: Mapping[str, Any],
    properties: dict[str, Any],
) -> dict[str, str]:
    top_level: dict[str, str] = {}
    for prop_key, field_name in _TOPLEVEL_SENTINELS:
        if prop_key not in properties:
            continue
        val = properties.pop(prop_key)
        if isinstance(val, str) and val:
            top_level[field_name] = val
    for field_name in ("session_id", "window_id"):
        existing_top = msg.get(field_name)
        if isinstance(existing_top, str) and existing_top and field_name not in top_level:
            top_level[field_name] = existing_top
    return top_level


def to_v1_wire_event(msg: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize a scrubbed PostHog event dictionary into Capture v1 wire shape."""
    event_name = msg.get("event")
    distinct_id = msg.get("distinct_id")
    if not isinstance(event_name, str) or not event_name:
        return None
    if not isinstance(distinct_id, str) or not distinct_id:
        return None

    raw_props = msg.get("properties")
    properties: dict[str, Any] = dict(raw_props) if isinstance(raw_props, Mapping) else {}
    _merge_person_properties(msg, properties)
    options = _extract_event_options(msg, properties)
    top_level = _extract_top_level_fields(msg, properties)

    wire: dict[str, Any] = {
        "event": event_name,
        "uuid": canonical_uuid(msg.get("uuid")) or str(uuid.uuid4()),
        "distinct_id": distinct_id,
        "timestamp": _normalize_timestamp(msg.get("timestamp")),
        "options": options,
        "properties": properties,
    }
    wire.update(top_level)
    return wire


def _create_ssl_context() -> ssl.SSLContext:
    global _CACHED_SSL_CONTEXT  # noqa: PLW0603
    with _SSL_CONTEXT_LOCK:
        if _CACHED_SSL_CONTEXT is not None:
            return _CACHED_SSL_CONTEXT
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        try:
            ca_count = ctx.cert_store_stats().get("x509_ca", 0)
        except Exception:  # noqa: BLE001
            ca_count = 0
        if ca_count == 0:
            for candidate in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
                if Path(candidate).is_file():
                    ctx.load_verify_locations(cafile=candidate)
                    break
            else:
                with contextlib.suppress(Exception):
                    import certifi  # noqa: PLC0415

                    ca_file = certifi.where()
                    if ca_file and Path(ca_file).is_file():
                        ctx.load_verify_locations(cafile=ca_file)
        _CACHED_SSL_CONTEXT = ctx
        return ctx


class _SystemTrustHTTPAdapter(HTTPAdapter):
    """HTTPAdapter using the OS trust store (with certifi fallback) by default.

    Preserves explicit ``REQUESTS_CA_BUNDLE`` / ``CURL_CA_BUNDLE`` path overrides
    when ``verify`` is passed as a string path.
    """

    def build_connection_pool_key_attributes(
        self,
        request: requests.PreparedRequest,
        verify: bool | str,  # noqa: FBT001
        cert: str | tuple[str, str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request,
            verify,
            cert,
        )
        if host_params.get("scheme") == "https" and verify is True:
            pool_kwargs["ssl_context"] = _create_ssl_context()
        return host_params, pool_kwargs

    def cert_verify(
        self,
        conn: Any,  # noqa: ANN401
        url: str,
        verify: bool | str,  # noqa: FBT001
        cert: str | tuple[str, str] | None,
    ) -> None:
        if url.lower().startswith("https") and verify is True:
            if cert is not None:
                super().cert_verify(conn, url, verify=False, cert=cert)
            conn.cert_reqs = "CERT_REQUIRED"
            conn.ca_certs = None
            conn.ca_cert_dir = None
            return
        super().cert_verify(conn, url, verify, cert)

    def proxy_manager_for(
        self,
        proxy: str,
        **proxy_kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        if proxy.lower().startswith("https://") and "proxy_ssl_context" not in proxy_kwargs:
            proxy_kwargs["proxy_ssl_context"] = _create_ssl_context()
        return super().proxy_manager_for(proxy, **proxy_kwargs)


def create_capture_session() -> requests.Session:
    """Create a reusable keep-alive ``requests.Session`` honoring proxies and OS CA trust."""
    session = requests.Session()
    adapter = _SystemTrustHTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _thread_capture_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if not isinstance(session, requests.Session):
        session = create_capture_session()
        _THREAD_LOCAL.session = session
    return session


def _url_origin(url: str) -> tuple[str, str, int] | None:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname
    if scheme not in {"http", "https"} or hostname is None or hostname == "":
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, hostname.lower(), port


def _parse_retry_after(header_value: str | None) -> float | None:
    if header_value is None or header_value == "":
        return None
    try:
        return max(0.0, float(header_value))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(header_value)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        return max(0.0, (target - datetime.now(tz=UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class BatchSendOutcome:
    """Outcome of a single Capture v1 batch HTTP submission."""

    acked_uuids: frozenset[str]
    retryable_failure: bool
    retry_after_seconds: float | None = None
    split_batch: bool = False
    dropped_uuids: frozenset[str] = frozenset()


def _classify_v1_success(body_bytes: bytes, batch_uuids: list[str]) -> BatchSendOutcome:
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Non-JSON 2xx (for example a captive-portal HTML page): keep events on disk.
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)
    if not isinstance(payload, dict):
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    results = payload.get("results")
    if not isinstance(results, dict):
        # Missing or non-dict "results" is malformed Capture v1 (for example a JSON 200
        # from a captive portal or WAF): treat as retryable and retain events on disk.
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    acked: set[str] = set()
    has_retry = False
    for uid in batch_uuids:
        entry = results.get(uid)
        verdict = entry.get("result") if isinstance(entry, dict) else None
        if verdict == "retry":
            has_retry = True
        else:
            # ok / warning / drop / unknown / absent within a valid results map are terminal.
            acked.add(uid)
    return BatchSendOutcome(acked_uuids=frozenset(acked), retryable_failure=has_retry)


def _read_bounded_body(resp: requests.Response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=16 * 1024):
        if not chunk:
            continue
        remaining = _MAX_RESPONSE_BYTES - total
        if remaining <= 0:
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _post_compressed_v1(  # noqa: PLR0913
    *,
    session: requests.Session,
    url: str,
    base_origin: tuple[str, str, int],
    compressed: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, bytes, float | None] | None:
    target_url = url
    status = 0
    resp_body = b""
    retry_after: float | None = None
    timeout = (timeout_seconds, timeout_seconds)

    for _ in range(_MAX_REDIRECTS + 1):
        try:
            with session.post(
                target_url,
                data=compressed,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            ) as resp:
                status = int(resp.status_code)
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                location = resp.headers.get("Location")
                resp_body = _read_bounded_body(resp)
        except (RequestException, OSError, TimeoutError):
            return None

        if status in _REDIRECT_STATUSES and location is not None and location != "":
            resolved = urllib.parse.urljoin(target_url, location)
            if _url_origin(resolved) == base_origin:
                target_url = resolved
                continue
        break
    return status, resp_body, retry_after


def _classify_client_error(batch_size: int, batch_uuids: list[str]) -> BatchSendOutcome:
    if batch_size > 1:
        return BatchSendOutcome(
            acked_uuids=frozenset(),
            retryable_failure=False,
            split_batch=True,
        )
    return BatchSendOutcome(
        acked_uuids=frozenset(),
        retryable_failure=False,
        dropped_uuids=frozenset(batch_uuids),
    )


def _interpret_v1_response(
    response: tuple[int, bytes, float | None] | None,
    *,
    batch_size: int,
    batch_uuids: list[str],
) -> BatchSendOutcome:
    if response is None:
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)
    status, resp_body, retry_after = response
    if _HTTP_OK_MIN <= status <= _HTTP_OK_MAX:
        return _classify_v1_success(resp_body, batch_uuids)
    if status in _SPLITTABLE_CLIENT_STATUSES:
        return _classify_client_error(batch_size, batch_uuids)
    return BatchSendOutcome(
        acked_uuids=frozenset(),
        retryable_failure=True,
        retry_after_seconds=retry_after,
    )


def send_v1_batch(  # noqa: PLR0913
    host: str,
    api_key: str,
    batch: list[dict[str, Any]],
    *,
    timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    path: str = CAPTURE_V1_PATH,
    session: requests.Session | None = None,
) -> BatchSendOutcome:
    """POST ``batch`` gzip-compressed to PostHog Capture v1 and classify per-event results."""
    if not batch:
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=False)
    trimmed_host = host.strip().rstrip("/")
    base_origin = _url_origin(trimmed_host)
    if base_origin is None or not api_key:
        return BatchSendOutcome(acked_uuids=frozenset(), retryable_failure=True)

    batch_uuids = [uid for item in batch if (uid := canonical_uuid(item.get("uuid"))) is not None]
    created_at = rfc3339_utc()
    try:
        json_text = serialize_v1_json({"created_at": created_at, "batch": batch})
    except (TypeError, ValueError):
        return _classify_client_error(len(batch), batch_uuids)

    sdk_info = _posthog_sdk_info()
    headers = {
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": sdk_info,
        "PostHog-Sdk-Info": sdk_info,
        "PostHog-Attempt": "1",
        "PostHog-Request-Id": str(uuid.uuid4()),
        "PostHog-Request-Timestamp": created_at,
    }
    active_session = _thread_capture_session() if session is None else session
    response = _post_compressed_v1(
        session=active_session,
        url=trimmed_host + path,
        base_origin=base_origin,
        compressed=gzip.compress(json_text.encode("utf-8")),
        headers=headers,
        timeout_seconds=timeout_seconds,
    )
    return _interpret_v1_response(response, batch_size=len(batch), batch_uuids=batch_uuids)
