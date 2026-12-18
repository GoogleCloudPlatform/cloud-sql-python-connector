# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Built-in client-side metrics for the Cloud SQL Python Connector.

Exports connection metrics to Cloud Monitoring under the
``cloudsql.googleapis.com/client/connector/*`` metric prefix using the
``cloudsql.googleapis.com/InstanceClient`` monitored resource via
``CreateServiceTimeSeries``.
"""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
import json
import logging
import math
import os
import queue
import random
import re
import socket
import threading
import time
from types import MappingProxyType
from typing import Any, Self
from urllib.parse import urlparse
import uuid
import weakref

import aiohttp
import dns.exception
import google.auth
from google.auth.credentials import with_scopes_if_required
from google.auth.exceptions import GoogleAuthError
import requests

try:
    import grpc
except ImportError:  # pragma: no cover
    grpc = None  # type: ignore[assignment]

from google.cloud.sql.connector.enums import ComputePlatform
from google.cloud.sql.connector.enums import IPTypes
from google.cloud.sql.connector.exceptions import AutoIAMAuthNotSupported
from google.cloud.sql.connector.exceptions import ClosedConnectorError
from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError
from google.cloud.sql.connector.exceptions import ConnectorLoopError
from google.cloud.sql.connector.exceptions import DnsResolutionError
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.exceptions import PlatformNotSupportedError
from google.cloud.sql.connector.exceptions import RefreshNotValidError
from google.cloud.sql.connector.exceptions import ResourceExhaustedError
from google.cloud.sql.connector.exceptions import TLSVersionError

logger = logging.getLogger(__name__)

_DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
_PYTHON_CONNECTOR = "python"

_METER_NAME = "cloudsql.googleapis.com/client/connector"
_METRIC_PREFIX = "cloudsql.googleapis.com/client/connector"
_MONITORED_RESOURCE = "cloudsql.googleapis.com/InstanceClient"

_OPEN_CONNECTION_COUNT = "open_connection_count"
_CONNECT_LATENCIES = "connect_latencies"
_OPEN_CONNECTIONS = "open_connections"
_CLOSED_CONNECTION_COUNT = "closed_connection_count"
_CONNECTION_DURATIONS = "connection_durations"

_EXPORTED_METRIC_TYPES = frozenset(
    f"{_METRIC_PREFIX}/{name}"
    for name in (
        _OPEN_CONNECTION_COUNT,
        _CONNECT_LATENCIES,
        _OPEN_CONNECTIONS,
        _CLOSED_CONNECTION_COUNT,
        _CONNECTION_DURATIONS,
    )
)

# Units in UCUM notation matching Cloud SQL metric descriptors.
_UNIT_COUNT = "1"
_UNIT_MS = "ms"
_UNIT_SECONDS = "s"

# MonitoredResource labels on cloudsql.googleapis.com/InstanceClient.
_RESOURCE_TYPE_KEY = "gcp.resource_type"
_RESOURCE_CONTAINER = "resource_container"
_RESOURCE_ID = "resource_id"
_CLIENT_UID = "client_uid"
_APPLICATION_NAME = "application_name"
_REGION = "region"
_CLIENT_REGION = "client_region"
_COMPUTE_PLATFORM = "compute_platform"
_CONNECTOR_TYPE = "connector_type"
_CONNECTOR_VERSION = "connector_version"
_DATABASE_ENGINE_TYPE = "database_engine_type"

_RESOURCE_LABEL_KEYS = frozenset(
    {
        _RESOURCE_CONTAINER,
        _RESOURCE_ID,
        _CLIENT_UID,
        _APPLICATION_NAME,
        _REGION,
        _CLIENT_REGION,
        _COMPUTE_PLATFORM,
        _CONNECTOR_TYPE,
        _CONNECTOR_VERSION,
        _DATABASE_ENGINE_TYPE,
    }
)

# Metric label keys.
_INSTANCE_AUTH_TYPE = "instance_auth_type"
_INSTANCE_IP_TYPE = "instance_ip_type"
_CONNECTION_PART = "connection_part"
_STATUS = "status"

_METRIC_LABEL_KEYS = frozenset(
    {
        _INSTANCE_AUTH_TYPE,
        _INSTANCE_IP_TYPE,
        _CONNECTION_PART,
        _STATUS,
    }
)

# Label values (all lowercase snake_case).
UNKNOWN_VALUE = "unknown"
CONNECT_SUCCESS = "success"
CONNECT_ERROR = "error"

PART_CLIENT_TO_PROXY = "client_to_proxy"

STATUS_USER_ERROR = "user_error"
STATUS_AUTH_ERROR = "auth_error"
STATUS_REFRESH_FAILED_ERROR = "refresh_failed_error"
STATUS_DNS_LOOKUP_ERROR = "dns_lookup_error"
STATUS_RESOURCE_EXHAUSTED = "resource_exhausted"
STATUS_API_CALL_FAILED = "api_call_failed"
STATUS_UNKNOWN_ERROR = "unknown_error"

PLATFORM_GKE = ComputePlatform.GKE.value
PLATFORM_CLOUD_RUN = ComputePlatform.CLOUD_RUN.value
PLATFORM_APP_ENGINE = ComputePlatform.APP_ENGINE.value
PLATFORM_CLOUD_FUNCTIONS = ComputePlatform.CLOUD_FUNCTIONS.value
PLATFORM_GCE = ComputePlatform.GCE.value

ENGINE_MYSQL = "mysql"
ENGINE_POSTGRESQL = "postgresql"
ENGINE_SQLSERVER = "sqlserver"

MONITORING_WRITE_SCOPE = "https://www.googleapis.com/auth/monitoring.write"

# Timings and backoff parameters (module-level so tests can scale them).
DEFAULT_EXPORT_INTERVAL_MS = 60_000
EXPORT_TIMEOUT_MS = 10_000
SHUTDOWN_TIMEOUT_MS = 1_500
TELEMETRY_SHUTDOWN_TIMEOUT_S = 2.0
TELEMETRY_INIT_WAIT_TIMEOUT_S = 2.5
METADATA_TIMEOUT_S = 2.0

PERMANENT_EXPORT_ERROR_INITIAL_BACKOFF_S = 600.0  # 10m
PERMANENT_EXPORT_ERROR_MAX_BACKOFF_S = 3600.0  # 1h
TRANSIENT_EXPORT_ERROR_INITIAL_BACKOFF_S = 120.0  # 2m
TRANSIENT_EXPORT_ERROR_MAX_BACKOFF_S = 960.0  # 16m
_BACKOFF_JITTER = 0.2

_MAX_BATCH_WRITE = 200
_MAX_TRACKED_PROJECTS = 64
_MAX_METADATA_BYTES = 4096
# Use link-local IP literal directly to avoid unbounded DNS lookups off-GCP.
_METADATA_ZONE_URL = "http://169.254.169.254/computeMetadata/v1/instance/zone"
_METADATA_EMAIL_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/"
    "service-accounts/default/email"
)
_METADATA_HEADERS = {
    "Metadata-Flavor": "Google",
    "Accept-Encoding": "identity",
}

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_REGION_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}\Z")

# Lock-free queue for GC-finalized close callbacks so OTel locks are never
# acquired synchronously inside cyclic garbage collection.
_GC_CLOSE_QUEUE: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()


def enqueue_gc_close_callback(fn: Callable[[], None]) -> None:
    """Enqueue a GC-finalized close callback to run outside cyclic GC."""
    _GC_CLOSE_QUEUE.put(fn)


def drain_gc_close_callbacks() -> None:
    """Drain and execute any queued GC-finalized close callbacks safely."""
    while True:
        try:
            fn = _GC_CLOSE_QUEUE.get_nowait()
        except queue.Empty:
            return
        _safe_call(fn)

# Once-per-process guard for permanent export error warnings.
_permanent_error_lock = threading.Lock()
_permanent_error_warned = False


def _reset_permanent_error_warning_for_tests() -> None:
    """Reset the process-wide permanent warning guard for unit tests."""
    global _permanent_error_warned
    with _permanent_error_lock:
        _permanent_error_warned = False


def _exponential_buckets(lo: float, hi: float, n: int) -> tuple[float, ...]:
    """Return n exponentially spaced boundaries from lo to hi inclusive."""
    if lo <= 0 or hi <= lo or n < 2:
        raise ValueError(f"invalid bucket range lo={lo} hi={hi} n={n}")
    step = math.log2(hi / lo) / float(n - 1)
    buckets = [lo * (2.0 ** (step * float(i))) for i in range(n)]
    buckets[0] = lo
    buckets[-1] = hi
    return tuple(buckets)


# 20 explicit exponential buckets from 1 ms to 5 minutes (300,000 ms).
CONNECT_LATENCY_BUCKETS_MS = _exponential_buckets(1.0, 300_000.0, 20)
# 50 explicit exponential buckets from 0.1 s to 24 hours (86,400 s).
CONNECTION_DURATION_BUCKETS_S = _exponential_buckets(0.1, 86_400.0, 50)


def _version() -> str:
    """Return the connector version lazily to avoid import cycles."""
    from google.cloud.sql.connector.version import __version__

    return __version__.strip()


def is_default_universe_endpoint(endpoint: str | None) -> bool:
    """Return True if endpoint is unset or a valid HTTPS googleapis.com host."""
    if endpoint is None or endpoint == "":
        return True
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in endpoint):
        return False
    cleaned = endpoint.strip(" ")
    if not cleaned:
        return True
    if " " in cleaned:
        return False
    try:
        if "://" in cleaned:
            parsed = urlparse(cleaned)
            if parsed.scheme.lower() != "https":
                return False
        else:
            parsed = urlparse(f"https://{cleaned}")
        if parsed.username is not None or parsed.password is not None:
            return False
        port = parsed.port
        if port is not None and port != 443:
            return False
        raw_host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    host = raw_host.removesuffix(".")
    if not host or "" in host.split("."):
        return False
    return host == _DEFAULT_UNIVERSE_DOMAIN or host.endswith(
        f".{_DEFAULT_UNIVERSE_DOMAIN}"
    )


def validate_compute_platform(
    compute_platform: str | ComputePlatform | None,
) -> str:
    """Validate and normalize an explicit compute_platform setting."""
    if compute_platform is None or compute_platform == "":
        return ""
    if isinstance(compute_platform, ComputePlatform):
        return compute_platform.value
    if isinstance(compute_platform, str):
        return ComputePlatform._from_str(compute_platform).value
    raise ValueError(
        f"Incorrect value for compute_platform, got {compute_platform!r}."
    )


def auth_type_value(iam_authn: bool) -> str:
    """Return the instance_auth_type label value."""
    return "iam" if iam_authn else "built_in"


def ip_type_value(ip_type: IPTypes | str | None) -> str:
    """Return the lowercase snake_case instance_ip_type label value."""
    if ip_type is None:
        return UNKNOWN_VALUE
    raw = ip_type.value if isinstance(ip_type, IPTypes) else str(ip_type)
    upper = raw.strip().upper()
    if upper in ("PRIMARY", "PUBLIC"):
        return "public"
    if upper == "PRIVATE":
        return "private"
    if upper == "PSC":
        return "psc"
    if upper in ("AUTO", "AUTOIP"):
        return "auto"
    if upper in ("SQL_DATA", "SQLDATA"):
        return "sql_data"
    if not upper:
        return UNKNOWN_VALUE
    return upper.lower()


def detect_database_engine_type(db_version: str | None) -> str:
    """Return the database_engine_type label from a Cloud SQL databaseVersion."""
    if not db_version:
        return UNKNOWN_VALUE
    if db_version.startswith("MYSQL"):
        return ENGINE_MYSQL
    if db_version.startswith("POSTGRES"):
        return ENGINE_POSTGRESQL
    if db_version.startswith("SQLSERVER"):
        return ENGINE_SQLSERVER
    return UNKNOWN_VALUE


def _set_response_socket_timeout(resp: Any, timeout_s: float) -> None:
    """Best-effort clamp of the underlying socket timeout on a streaming Response."""
    raw = getattr(resp, "raw", None)
    if raw is None:
        return
    fp = getattr(raw, "_fp", None)
    raw_sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    conn_sock = getattr(getattr(raw, "connection", None), "sock", None)
    for sock in (raw_sock, conn_sock):
        if sock is not None and hasattr(sock, "settimeout"):
            try:
                sock.settimeout(max(0.001, timeout_s))
            except Exception:  # noqa: BLE001, S110
                pass
            return


def _read_metadata_body(resp: Any, deadline: float) -> bytes | None:
    """Read up to _MAX_METADATA_BYTES from a streaming Response within deadline."""
    chunks = bytearray()
    raw = getattr(resp, "raw", None)
    read_fn = getattr(raw, "read1", None) or getattr(raw, "read", None)
    if callable(read_fn):
        while len(chunks) < _MAX_METADATA_BYTES:
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                return None
            _set_response_socket_timeout(resp, remaining_s)
            chunk = read_fn(_MAX_METADATA_BYTES - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk[: _MAX_METADATA_BYTES - len(chunks)])
            if time.monotonic() >= deadline and len(chunks) < _MAX_METADATA_BYTES:
                return None
        return bytes(chunks)

    for chunk in resp.iter_content(chunk_size=_MAX_METADATA_BYTES):
        if time.monotonic() >= deadline:
            return None
        if not chunk:
            continue
        remaining = _MAX_METADATA_BYTES - len(chunks)
        chunks.extend(chunk[:remaining])
        if len(chunks) >= _MAX_METADATA_BYTES:
            break
    return bytes(chunks)


def _query_metadata(url: str) -> str | None:
    """Query the GCE metadata server with a strict total deadline; return None on error."""
    deadline = time.monotonic() + METADATA_TIMEOUT_S
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(
                url,
                headers=_METADATA_HEADERS,
                timeout=(METADATA_TIMEOUT_S, METADATA_TIMEOUT_S),
                allow_redirects=False,
                stream=True,
            ) as resp:
                if (
                    resp.status_code == 200
                    and resp.headers.get("Metadata-Flavor") == "Google"
                ):
                    body = _read_metadata_body(resp, deadline)
                    if body is not None:
                        return body.decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return None


def detect_client_region(zone_text: str | None = None) -> str:
    """Detect client GCP region from GCE metadata zone, or 'unknown'."""
    try:
        raw = zone_text if zone_text is not None else _query_metadata(_METADATA_ZONE_URL)
        if not raw or "\n" in raw or "\r" in raw:
            return UNKNOWN_VALUE
        zone = raw.rsplit("/", 1)[-1]
        region = zone.rsplit("-", 1)[0].lower() if "-" in zone else zone.lower()
        if not _REGION_RE.fullmatch(region):
            return UNKNOWN_VALUE
        return region
    except Exception:  # noqa: BLE001
        return UNKNOWN_VALUE


def detect_compute_platform(on_gce: bool | None = None) -> str:
    """Detect the GCP compute platform from environment variables and metadata."""
    try:
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            return PLATFORM_GKE
        if os.environ.get("K_SERVICE"):
            return PLATFORM_CLOUD_RUN
        if os.environ.get("GAE_SERVICE"):
            return PLATFORM_APP_ENGINE
        if os.environ.get("FUNCTION_NAME"):
            return PLATFORM_CLOUD_FUNCTIONS
        is_gce = (
            on_gce
            if on_gce is not None
            else (_query_metadata(_METADATA_ZONE_URL) is not None)
        )
        if is_gce:
            return PLATFORM_GCE
        return UNKNOWN_VALUE
    except Exception:  # noqa: BLE001
        return UNKNOWN_VALUE


def detect_principal(
    credentials: Any, used_adc: bool, *, on_gce: bool = True
) -> str:
    """Best-effort detection of the authenticating principal for warning messages."""
    try:
        email = getattr(credentials, "service_account_email", None)
        if isinstance(email, str) and email and email != "default":
            return email
        if used_adc:
            creds_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
            if creds_file:
                with open(creds_file, encoding="utf-8") as f:
                    data = json.load(f)
                client_email = data.get("client_email")
                if isinstance(client_email, str) and client_email:
                    return client_email
            if on_gce:
                meta_email = _query_metadata(_METADATA_EMAIL_URL)
                if meta_email:
                    return meta_email
    except Exception:  # noqa: BLE001, S110
        pass
    return ""


def _iter_exception_chain(err: BaseException | None) -> list[BaseException]:
    """Walk __cause__, __context__, and raw_error without looping."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        nxt = getattr(cur, "raw_error", None)
        if not isinstance(nxt, BaseException):
            if cur.__cause__ is not None:
                nxt = cur.__cause__
            elif not cur.__suppress_context__:
                nxt = cur.__context__
            else:
                nxt = None
        cur = nxt
    return chain


def _extract_grpc_code(err: BaseException) -> Any:
    """Extract a grpc.StatusCode from a gRPC or google-api-core exception."""
    if grpc is None:
        return None
    for exc in _iter_exception_chain(err):
        if isinstance(exc, grpc.RpcError):
            try:
                code = exc.code()
                if isinstance(code, grpc.StatusCode):
                    return code
            except Exception:  # noqa: BLE001, S110
                pass
        if isinstance(exc, aiohttp.ClientResponseError):
            continue
        grpc_status_code = getattr(exc, "grpc_status_code", None)
        if isinstance(grpc_status_code, grpc.StatusCode):
            return grpc_status_code
        code_attr = getattr(exc, "code", None)
        if callable(code_attr):
            try:
                code = code_attr()
                if isinstance(code, grpc.StatusCode):
                    return code
            except Exception:  # noqa: BLE001, S110
                pass
    return None


_RATE_LIMIT_REASONS = (
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "quotaExceeded",
)


def _is_rate_limit_message(text: str) -> bool:
    return any(reason in text for reason in _RATE_LIMIT_REASONS)


def _has_rate_limit_reason(exc: BaseException) -> bool:
    if _is_rate_limit_message(str(exc)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and _is_rate_limit_message(reason):
        return True
    errors = getattr(exc, "errors", None)
    if isinstance(errors, (list, tuple)):
        for item in errors:
            if isinstance(item, Mapping):
                item_reason = item.get("reason")
                if isinstance(item_reason, str) and _is_rate_limit_message(item_reason):
                    return True
    resp = getattr(exc, "response", None)
    if resp is not None:
        resp_text = getattr(resp, "text", None)
        if isinstance(resp_text, str) and _is_rate_limit_message(resp_text):
            return True
    return False


def _iter_explicit_cause_chain(err: BaseException | None) -> list[BaseException]:
    """Walk only explicit __cause__ and raw_error links (excludes implicit __context__)."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        nxt = getattr(cur, "raw_error", None)
        if not isinstance(nxt, BaseException):
            nxt = cur.__cause__
        cur = nxt
    return chain


def classify_dial_error(
    err: BaseException | None, *, is_refresh: bool = False
) -> tuple[str, str]:
    """Classify a dial error into (connection_part, status) for built-in metrics."""
    if err is None:
        return "", CONNECT_SUCCESS

    chain = _iter_exception_chain(err)

    # 1. Explicit connector ResourceExhaustedError (cooldown or stream exhaustion).
    for exc in chain:
        if isinstance(exc, ResourceExhaustedError):
            return PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED

    # 2. gRPC status codes.
    grpc_code = _extract_grpc_code(err)
    if grpc_code is not None:
        if grpc_code == grpc.StatusCode.RESOURCE_EXHAUSTED:
            return PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED
        if grpc_code in (
            grpc.StatusCode.PERMISSION_DENIED,
            grpc.StatusCode.UNAUTHENTICATED,
        ):
            return PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR
        if grpc_code in (
            grpc.StatusCode.INVALID_ARGUMENT,
            grpc.StatusCode.NOT_FOUND,
            grpc.StatusCode.ALREADY_EXISTS,
            grpc.StatusCode.FAILED_PRECONDITION,
            grpc.StatusCode.ABORTED,
            grpc.StatusCode.OUT_OF_RANGE,
            grpc.StatusCode.UNIMPLEMENTED,
            grpc.StatusCode.INTERNAL,
            grpc.StatusCode.UNAVAILABLE,
            grpc.StatusCode.DATA_LOSS,
            grpc.StatusCode.DEADLINE_EXCEEDED,
        ):
            return PART_CLIENT_TO_PROXY, STATUS_API_CALL_FAILED

    # 3. HTTP / Google Auth API errors.
    for exc in chain:
        if isinstance(exc, aiohttp.ClientResponseError):
            if exc.status == 429 or _has_rate_limit_reason(exc):
                return PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED
            if exc.status in (401, 403):
                return PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            status_code = exc.response.status_code
            if status_code == 429 or _has_rate_limit_reason(exc):
                return PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED
            if status_code in (401, 403):
                return PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR
        if isinstance(exc, GoogleAuthError):
            return PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR

    # 4. Configuration / user validation errors.
    # Match connector-specific user errors across the full chain, but restrict
    # broad stdlib types (ValueError, KeyError, TypeError) to err itself and
    # explicit __cause__ links so an unrelated implicit __context__ is not
    # misclassified as a user error.
    for exc in chain:
        if isinstance(
            exc,
            (
                CloudSQLIPTypeError,
                IncompatibleDriverError,
                AutoIAMAuthNotSupported,
                TLSVersionError,
                PlatformNotSupportedError,
                ClosedConnectorError,
                ConnectorLoopError,
            ),
        ):
            return PART_CLIENT_TO_PROXY, STATUS_USER_ERROR
    for exc in _iter_explicit_cause_chain(err):
        if isinstance(exc, (ValueError, KeyError, TypeError)):
            return PART_CLIENT_TO_PROXY, STATUS_USER_ERROR

    # 5. DNS lookup errors (check before generic refresh errors so DNS resolution
    #    failures are attributed accurately).
    for exc in chain:
        if isinstance(
            exc,
            (
                DnsResolutionError,
                dns.exception.DNSException,
                socket.gaierror,
            ),
        ):
            return PART_CLIENT_TO_PROXY, STATUS_DNS_LOOKUP_ERROR

    # 6. Metadata / certificate refresh errors.
    if is_refresh:
        return PART_CLIENT_TO_PROXY, STATUS_REFRESH_FAILED_ERROR
    for exc in chain:
        if isinstance(exc, (RefreshNotValidError, aiohttp.ClientError)):
            return PART_CLIENT_TO_PROXY, STATUS_REFRESH_FAILED_ERROR

    return UNKNOWN_VALUE, STATUS_UNKNOWN_ERROR


@dataclass
class MetricAttributes:
    """Per-attempt metadata attached to built-in Cloud SQL metrics."""

    iam_authn: bool = False
    ip_type: IPTypes | str = UNKNOWN_VALUE
    dial_status: str = CONNECT_SUCCESS
    connection_part: str = ""
    attempt_status: str = CONNECT_SUCCESS


def _sanitize_log_text(value: Any) -> str:
    """Strip ANSI escape sequences and control characters for single-line logs."""
    text = _ANSI_ESCAPE_RE.sub("", str(value))
    text = _CONTROL_CHAR_RE.sub(" ", text)
    return " ".join(text.split())


def _is_canceled_export(err: BaseException) -> bool:
    for exc in _iter_exception_chain(err):
        if isinstance(exc, asyncio.CancelledError):
            return True
    return grpc is not None and _extract_grpc_code(err) == grpc.StatusCode.CANCELLED


def _is_write_too_frequent_error(err: BaseException) -> bool:
    return "written more frequently than the maximum sampling period" in str(err)


def _is_permanent_export_error(err: BaseException) -> bool:
    if grpc is None:
        return False
    code = _extract_grpc_code(err)
    return code in (
        grpc.StatusCode.PERMISSION_DENIED,
        grpc.StatusCode.UNAUTHENTICATED,
        grpc.StatusCode.NOT_FOUND,
        grpc.StatusCode.FAILED_PRECONDITION,
    )


def _extract_error_info(err: BaseException) -> tuple[str, dict[str, str]]:
    """Extract google.rpc.ErrorInfo (reason, metadata) from an exception if present."""
    for exc in _iter_exception_chain(err):
        # google-api-core exceptions expose .reason and .metadata directly.
        reason = getattr(exc, "reason", None)
        metadata = getattr(exc, "metadata", None)
        if isinstance(reason, str) and reason:
            meta_dict = (
                {str(k): str(v) for k, v in metadata.items()}
                if isinstance(metadata, Mapping)
                else {}
            )
            return reason, meta_dict
        errors = getattr(exc, "errors", None)
        if isinstance(errors, (list, tuple)):
            for item in errors:
                if isinstance(item, Mapping) and item.get("reason"):
                    return str(item["reason"]), {
                        str(k): str(v) for k, v in item.items()
                    }
    return "", {}


def _is_insufficient_scope_error(err: BaseException) -> bool:
    if grpc is None or _extract_grpc_code(err) != grpc.StatusCode.PERMISSION_DENIED:
        return False
    reason, _ = _extract_error_info(err)
    if reason == "ACCESS_TOKEN_SCOPE_INSUFFICIENT":
        return True
    return "insufficient authentication scopes" in str(err).lower()


def _is_service_disabled_error(err: BaseException) -> bool:
    reason, _ = _extract_error_info(err)
    if reason == "SERVICE_DISABLED":
        return True
    msg = str(err)
    return (
        "SERVICE_DISABLED" in msg
        or "Cloud Monitoring API has not been used" in msg
    )


def _service_disabled_project(err: BaseException, fallback: str) -> str:
    reason, meta = _extract_error_info(err)
    if reason == "SERVICE_DISABLED":
        container_info = meta.get("containerInfo")
        if container_info:
            return container_info
        consumer = meta.get("consumer", "")
        if consumer:
            return consumer.removeprefix("projects/")
    return fallback


def _is_universe_domain_error(err: BaseException) -> bool:
    return "universe domain" in str(err).lower()


def _remediation_hint(
    err: BaseException, project: str, principal: str
) -> str:
    safe_project = _sanitize_log_text(project)
    safe_principal = _sanitize_log_text(principal)
    who = (
        f"principal {safe_principal}"
        if safe_principal
        else "the identity used by the connector"
    )
    if _is_insufficient_scope_error(err):
        hint = (
            f"To fix, include the {MONITORING_WRITE_SCOPE} (or cloud-platform) "
            f"scope in the credentials passed to the connector, for {who}."
        )
    elif _is_service_disabled_error(err):
        billed_project = _sanitize_log_text(
            _service_disabled_project(err, safe_project)
        )
        hint = (
            "To fix, enable the Cloud Monitoring API (monitoring.googleapis.com) "
            f"on project {billed_project}."
        )
    elif _is_universe_domain_error(err):
        hint = (
            "To fix, make sure the credentials passed to the connector belong "
            "to the same universe domain as the Connector (see universe_domain)."
        )
    else:
        hint = (
            f"To fix, grant roles/monitoring.metricWriter on project {safe_project} "
            f"to {who}."
        )
    return f"{hint} To turn built-in metrics off, pass enable_builtin_metrics=False to Connector()."


def _next_backoff(prev: float, initial: float, max_backoff: float) -> float:
    if prev <= 0:
        return min(initial, max_backoff)
    return min(2.0 * prev, max_backoff)


def _jitter(duration_s: float) -> float:
    factor = 1.0 + _BACKOFF_JITTER * (2.0 * random.random() - 1.0)
    return duration_s * factor


class NullMetricRecorder:
    """No-op metric recorder used when built-in metrics are disabled."""

    @property
    def database_engine(self) -> str:
        return UNKNOWN_VALUE

    def with_database_engine(self, engine: str) -> NullMetricRecorder:
        return self

    def record_open_connection(self, attrs: MetricAttributes) -> None:
        pass

    def record_closed_connection(self, attrs: MetricAttributes) -> None:
        pass

    def record_closed_connection_count(self, attrs: MetricAttributes) -> None:
        pass

    def record_connect_latencies(
        self, attrs: MetricAttributes, latency_ms: float
    ) -> None:
        pass

    def record_connection_duration(
        self, attrs: MetricAttributes, duration_s: float
    ) -> None:
        pass

    def record_open_connection_count(self, attrs: MetricAttributes) -> None:
        pass


class NullTelemetryProvider:
    """No-op provider used when built-in metrics are disabled or failed to init."""

    def shutdown(self, timeout_millis: float = SHUTDOWN_TIMEOUT_MS) -> bool:
        return True

    def create_metric_recorder(
        self,
        project_id: str,
        region: str,
        instance_name: str,
        database_engine_type: str = UNKNOWN_VALUE,
    ) -> MetricRecorderType:
        return NullMetricRecorder()


@dataclass
class _ProjectExportState:
    """Per-project backoff and logging state inside _ServiceTimeSeriesExporter."""

    exported_once: bool = False
    last_err: str = ""
    backoff_s: float = 0.0
    permanent: bool = False
    suspended_until: float = 0.0


@dataclass(frozen=True)
class _Instruments:
    open_connection_count: Any
    connect_latencies: Any
    open_connections: Any
    closed_connection_count: Any
    connection_durations: Any


@lru_cache(maxsize=1)
def _system_metrics_exporter_class() -> Any:
    """Lazily build the in-house CreateServiceTimeSeries OTel MetricExporter."""
    from google.api import distribution_pb2
    from google.api import metric_pb2
    from google.api import monitored_resource_pb2
    from google.cloud.monitoring_v3 import CreateTimeSeriesRequest
    from google.cloud.monitoring_v3 import Point
    from google.cloud.monitoring_v3 import TimeInterval
    from google.cloud.monitoring_v3 import TimeSeries
    from google.cloud.monitoring_v3 import TypedValue
    from google.protobuf.timestamp_pb2 import Timestamp
    from opentelemetry.sdk.metrics.export import Histogram
    from opentelemetry.sdk.metrics.export import HistogramDataPoint
    from opentelemetry.sdk.metrics.export import MetricExporter
    from opentelemetry.sdk.metrics.export import MetricExportResult
    from opentelemetry.sdk.metrics.export import Sum

    _CUMULATIVE = metric_pb2.MetricDescriptor.MetricKind.CUMULATIVE
    _GAUGE = metric_pb2.MetricDescriptor.MetricKind.GAUGE

    def _timestamp(nanos: int) -> Timestamp:
        ts = Timestamp()
        ts.FromNanoseconds(nanos)
        return ts

    def _to_point(kind: Any, data_point: Any) -> Point:
        if isinstance(data_point, HistogramDataPoint):
            mean = data_point.sum / data_point.count if data_point.count else 0.0
            value = TypedValue(
                distribution_value=distribution_pb2.Distribution(
                    count=data_point.count,
                    mean=mean,
                    bucket_counts=data_point.bucket_counts,
                    bucket_options=distribution_pb2.Distribution.BucketOptions(
                        explicit_buckets=distribution_pb2.Distribution.BucketOptions.Explicit(
                            bounds=data_point.explicit_bounds,
                        )
                    ),
                )
            )
        elif isinstance(data_point.value, int):
            value = TypedValue(int64_value=data_point.value)
        else:
            value = TypedValue(double_value=data_point.value)
        if kind == _CUMULATIVE:
            end_ns = data_point.time_unix_nano
            start_ns = data_point.start_time_unix_nano
            if start_ns // 1_000_000 >= end_ns // 1_000_000:
                end_ns = start_ns + 1_000_000
            interval = TimeInterval(
                start_time=_timestamp(start_ns),
                end_time=_timestamp(end_ns),
            )
        else:
            interval = TimeInterval(end_time=_timestamp(data_point.time_unix_nano))
        return Point(interval=interval, value=value)

    class _ServiceTimeSeriesExporter(MetricExporter):
        """In-house OTel MetricExporter writing via CreateServiceTimeSeries.

        Strictly fail-open and quiet: groups series by resource_container
        project (bounded to _MAX_TRACKED_PROJECTS), swallows all export errors,
        enforces per-project two-tier jittered exponential backoff, emits at
        most one single-line warning per process on permanent errors, and never
        closes the shared MetricServiceClient unless deferred by shutdown.
        """

        def __init__(
            self,
            project_id: str = "",
            client: Any = None,
            principal: str = "",
            max_write_timeout_s: float = EXPORT_TIMEOUT_MS / 1000.0,
            quota_project: str | None = None,
        ) -> None:
            super().__init__()
            self.client = client
            self.project_id = project_id
            self._principal = principal
            self._quota_project = quota_project
            self._max_write_timeout_s = max_write_timeout_s
            self._lock = threading.Lock()
            self._exports_in_flight = 0
            self._project_states: dict[str, _ProjectExportState] = {}
            if project_id:
                self._project_states[project_id] = _ProjectExportState()

        def _project_path(self, project_id: str) -> str:
            if hasattr(self.client, "common_project_path"):
                return str(self.client.common_project_path(project_id))
            return f"projects/{project_id}"

        def _get_or_create_state_locked(
            self, project_id: str
        ) -> _ProjectExportState | None:
            if not project_id:
                return None
            state = self._project_states.get(project_id)
            if state is not None:
                return state
            if len(self._project_states) >= _MAX_TRACKED_PROJECTS:
                return None
            state = _ProjectExportState()
            self._project_states[project_id] = state
            return state

        @property
        def export_in_flight(self) -> bool:
            with self._lock:
                return self._exports_in_flight > 0

        def set_max_write_timeout_s(self, timeout_s: float) -> None:
            with self._lock:
                self._max_write_timeout_s = timeout_s

        def export(
            self,
            metrics_data: Any,
            timeout_millis: float = EXPORT_TIMEOUT_MS,
            **kwargs: Any,
        ) -> Any:
            drain_gc_close_callbacks()
            if metrics_data is None:
                return MetricExportResult.SUCCESS
            with self._lock:
                max_write_timeout_s = self._max_write_timeout_s
                self._exports_in_flight += 1

            budget_s = min(max(timeout_millis, 0.0) / 1000.0, max_write_timeout_s)
            deadline = time.monotonic() + budget_s
            try:
                by_project: dict[str, list[TimeSeries]] = {}
                for rm in metrics_data.resource_metrics:
                    for sm in rm.scope_metrics:
                        for metric in sm.metrics:
                            for ts in self._to_time_series(metric):
                                proj = (
                                    ts.resource.labels.get(_RESOURCE_CONTAINER)
                                    or self.project_id
                                )
                                if not proj:
                                    continue
                                by_project.setdefault(proj, []).append(ts)
                for proj, series in by_project.items():
                    if time.monotonic() >= deadline:
                        break
                    with self._lock:
                        state = self._get_or_create_state_locked(proj)
                        if state is None or time.monotonic() < state.suspended_until:
                            continue
                    try:
                        self._write(series, deadline, project_id=proj)
                    except Exception as err:  # noqa: BLE001
                        self._handle_export_error(err, deadline, project_id=proj)
                    else:
                        self._handle_export_success(project_id=proj)
                # Always return SUCCESS so OTel's PeriodicExportingMetricReader
                # never logs noisy tracebacks or invokes the global error handler.
                return MetricExportResult.SUCCESS
            except Exception as err:  # noqa: BLE001
                if self.project_id:
                    self._handle_export_error(err, deadline, project_id=self.project_id)
                else:
                    logger.debug(
                        "built-in metrics export failed: %s",
                        _sanitize_log_text(err),
                    )
                return MetricExportResult.SUCCESS
            finally:
                with self._lock:
                    self._exports_in_flight -= 1

        def _handle_export_success(self, project_id: str | None = None) -> None:
            proj = self.project_id if project_id is None else project_id
            safe_proj = _sanitize_log_text(proj)
            with self._lock:
                state = self._get_or_create_state_locked(proj)
                if state is None:
                    return
                if not state.exported_once:
                    logger.debug(
                        "[%s] built-in metrics: first export succeeded",
                        safe_proj,
                    )
                    state.exported_once = True
                if state.last_err:
                    logger.debug(
                        "[%s] built-in metrics export recovered",
                        safe_proj,
                    )
                    state.last_err = ""
                state.backoff_s = 0.0

        def _handle_export_error(
            self,
            err: BaseException,
            deadline: float,
            project_id: str | None = None,
        ) -> None:
            proj = self.project_id if project_id is None else project_id
            safe_proj = _sanitize_log_text(proj)
            safe_err = _sanitize_log_text(err)
            if _is_canceled_export(err):
                return
            if _is_write_too_frequent_error(err):
                logger.debug(
                    "[%s] built-in metrics final flush dropped by the Monitoring API: "
                    "it came within the metric's minimum write interval (30s) of the "
                    "previous export; the last partial interval is not recorded: %s",
                    safe_proj,
                    safe_err,
                )
                return

            # If the export ran out of its own deadline, do not classify as permanent
            # (e.g., slow token fetch surfacing as Unauthenticated/DeadlineExceeded).
            timed_out = (
                time.monotonic() >= deadline
                or isinstance(err, TimeoutError)
                or (
                    grpc is not None
                    and _extract_grpc_code(err) == grpc.StatusCode.DEADLINE_EXCEEDED
                )
            )
            permanent = (not timed_out) and _is_permanent_export_error(err)
            initial = (
                PERMANENT_EXPORT_ERROR_INITIAL_BACKOFF_S
                if permanent
                else TRANSIENT_EXPORT_ERROR_INITIAL_BACKOFF_S
            )
            max_backoff = (
                PERMANENT_EXPORT_ERROR_MAX_BACKOFF_S
                if permanent
                else TRANSIENT_EXPORT_ERROR_MAX_BACKOFF_S
            )

            with self._lock:
                state = self._get_or_create_state_locked(proj)
                if state is None:
                    return
                if state.permanent != permanent:
                    state.backoff_s = 0.0
                    state.permanent = permanent
                state.backoff_s = _next_backoff(state.backoff_s, initial, max_backoff)
                state.suspended_until = time.monotonic() + _jitter(state.backoff_s)
                backoff_s = state.backoff_s
                should_debug_log = safe_err != state.last_err
                if should_debug_log:
                    state.last_err = safe_err

            hint = _remediation_hint(err, proj, self._principal)
            if permanent:
                global _permanent_error_warned
                emit_warning = False
                with _permanent_error_lock:
                    if not _permanent_error_warned:
                        _permanent_error_warned = True
                        emit_warning = True
                if emit_warning:
                    logger.warning(
                        "cloud-sql-python-connector: built-in metrics export failed for "
                        "project %s: %s. %s Retries back off exponentially up to %.0fs; "
                        "further failures are reported via the debug logger only.",
                        safe_proj,
                        safe_err,
                        hint,
                        PERMANENT_EXPORT_ERROR_MAX_BACKOFF_S,
                    )
            if should_debug_log:
                if permanent:
                    logger.debug(
                        "[%s] built-in metrics export failed, suspending export "
                        "(backoff %.0fs, max %.0fs): %s. %s",
                        safe_proj,
                        backoff_s,
                        max_backoff,
                        safe_err,
                        hint,
                    )
                else:
                    logger.debug(
                        "[%s] built-in metrics export failed, retrying with backoff "
                        "(%.0fs, max %.0fs); identical errors will not be logged again: %s",
                        safe_proj,
                        backoff_s,
                        max_backoff,
                        safe_err,
                    )

        def _to_time_series(self, metric: Any) -> list[TimeSeries]:
            metric_type = f"{_METRIC_PREFIX}/{metric.name}"
            if metric_type not in _EXPORTED_METRIC_TYPES:
                return []
            data = metric.data
            if isinstance(data, Sum):
                kind = _CUMULATIVE if data.is_monotonic else _GAUGE
            elif isinstance(data, Histogram):
                kind = _CUMULATIVE
            else:
                return []
            series: list[TimeSeries] = []
            for data_point in data.data_points:
                raw_attrs = data_point.attributes or {}
                if "otel.metric.overflow" in raw_attrs:
                    continue
                resource_labels = {
                    key: str(raw_attrs[key])
                    for key in _RESOURCE_LABEL_KEYS
                    if key in raw_attrs
                }
                if not resource_labels.get(_RESOURCE_ID):
                    continue
                labels = {
                    key: str(raw_attrs[key])
                    for key in _METRIC_LABEL_KEYS
                    if key in raw_attrs
                }
                series.append(
                    TimeSeries(
                        metric=metric_pb2.Metric(type=metric_type, labels=labels),
                        resource=monitored_resource_pb2.MonitoredResource(
                            type=_MONITORED_RESOURCE, labels=resource_labels
                        ),
                        metric_kind=kind,
                        unit=metric.unit or "",
                        points=[_to_point(kind, data_point)],
                    )
                )
            return series

        def _write(
            self,
            series: list[TimeSeries],
            deadline: float,
            project_id: str | None = None,
        ) -> None:
            proj = self.project_id if project_id is None else project_id
            project_name = self._project_path(proj)
            for start in range(0, len(series), _MAX_BATCH_WRITE):
                timeout_s = deadline - time.monotonic()
                if timeout_s <= 0:
                    raise TimeoutError(
                        "ran out of time writing built-in metrics after "
                        f"{start} of {len(series)} time series"
                    )
                call_kwargs: dict[str, Any] = {"timeout": timeout_s}
                if self._quota_project:
                    call_kwargs["metadata"] = (
                        ("x-goog-user-project", self._quota_project),
                    )
                self.client.create_service_time_series(
                    CreateTimeSeriesRequest(
                        name=project_name,
                        time_series=series[start : start + _MAX_BATCH_WRITE],
                    ),
                    **call_kwargs,
                )

        def force_flush(self, timeout_millis: float = EXPORT_TIMEOUT_MS) -> bool:
            return True

        def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
            # No-op: the shared MetricServiceClient is closed by the Connector.
            pass

    return _ServiceTimeSeriesExporter


class _MetricRecorder:
    """Immutable per-instance recorder delegating to shared project instruments."""

    def __init__(
        self,
        instruments: _Instruments,
        project_id: str,
        region: str,
        instance_name: str,
        client_uid: str,
        application_name: str,
        client_region: str,
        compute_platform: str,
        connector_version: str,
        database_engine_type: str = UNKNOWN_VALUE,
    ) -> None:
        self._instruments = instruments
        self._lock = threading.Lock()
        self._panic_logged = False
        self._project_id = project_id
        self._region = region
        self._instance_name = instance_name
        self._client_uid = client_uid
        self._application_name = application_name
        self._client_region = client_region
        self._compute_platform = compute_platform
        self._connector_version = connector_version
        self._resource_labels: Mapping[str, str] = MappingProxyType(
            {
                _RESOURCE_CONTAINER: project_id,
                _RESOURCE_ID: f"{project_id}:{instance_name}",
                _CLIENT_UID: client_uid,
                _APPLICATION_NAME: application_name,
                _REGION: region,
                _CLIENT_REGION: client_region,
                _COMPUTE_PLATFORM: compute_platform,
                _CONNECTOR_TYPE: _PYTHON_CONNECTOR,
                _CONNECTOR_VERSION: connector_version,
                _DATABASE_ENGINE_TYPE: database_engine_type or UNKNOWN_VALUE,
            }
        )

    @property
    def database_engine(self) -> str:
        return self._resource_labels[_DATABASE_ENGINE_TYPE]

    def with_database_engine(self, engine: str) -> _MetricRecorder:
        if not engine or engine == UNKNOWN_VALUE or engine == self.database_engine:
            return self
        return _MetricRecorder(
            instruments=self._instruments,
            project_id=self._project_id,
            region=self._region,
            instance_name=self._instance_name,
            client_uid=self._client_uid,
            application_name=self._application_name,
            client_region=self._client_region,
            compute_platform=self._compute_platform,
            connector_version=self._connector_version,
            database_engine_type=engine,
        )

    def _log_record_error_once(self, op: str, err: Exception) -> None:
        with self._lock:
            if self._panic_logged:
                return
            self._panic_logged = True
        logger.debug("built-in metrics error in %s: %s", op, err)

    def record_open_connection(self, attrs: MetricAttributes) -> None:
        drain_gc_close_callbacks()
        try:
            self._instruments.open_connections.add(
                1,
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_open_connection", err)

    def record_closed_connection(self, attrs: MetricAttributes) -> None:
        try:
            self._instruments.open_connections.add(
                -1,
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_closed_connection", err)

    def record_closed_connection_count(self, attrs: MetricAttributes) -> None:
        try:
            self._instruments.closed_connection_count.add(
                1,
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    _STATUS: attrs.dial_status or CONNECT_SUCCESS,
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_closed_connection_count", err)

    def record_connect_latencies(
        self, attrs: MetricAttributes, latency_ms: float
    ) -> None:
        try:
            self._instruments.connect_latencies.record(
                float(latency_ms),
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_connect_latencies", err)

    def record_connection_duration(
        self, attrs: MetricAttributes, duration_s: float
    ) -> None:
        try:
            self._instruments.connection_durations.record(
                float(duration_s),
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_connection_duration", err)

    def record_open_connection_count(self, attrs: MetricAttributes) -> None:
        try:
            self._instruments.open_connection_count.add(
                1,
                {
                    _INSTANCE_AUTH_TYPE: auth_type_value(attrs.iam_authn),
                    _INSTANCE_IP_TYPE: ip_type_value(attrs.ip_type),
                    _CONNECTION_PART: attrs.connection_part,
                    _STATUS: attrs.attempt_status or CONNECT_SUCCESS,
                    **self._resource_labels,
                },
            )
        except Exception as err:  # noqa: BLE001
            self._log_record_error_once("record_open_connection_count", err)


class _TelemetryProvider:
    """Owns one OTel MeterProvider and periodic export thread per Connector."""

    def __init__(
        self,
        project_id: str = "",
        client_uid: str = "",
        application_name: str = "",
        client_region: str = UNKNOWN_VALUE,
        compute_platform: str = UNKNOWN_VALUE,
        connector_version: str = "",
        monitoring_client: Any = None,
        principal: str = "",
        export_interval_millis: float | None = None,
        quota_project: str | None = None,
    ) -> None:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation
        from opentelemetry.sdk.metrics.view import View
        from opentelemetry.sdk.resources import Resource

        self._client_uid = client_uid
        self._application_name = application_name
        self._client_region = client_region
        self._compute_platform = compute_platform
        self._connector_version = connector_version
        self._shut_down = False
        self._shutdown_lock = threading.Lock()
        self._atexit_handler: Callable[[], None] | None = None
        self._atexit_finalizer: weakref.finalize | None = None

        # Explicitly do NOT use Resource.create(), which reads OTEL_SERVICE_NAME
        # and OTEL_RESOURCE_ATTRIBUTES and can run external detectors.
        resource = Resource(attributes={_RESOURCE_TYPE_KEY: _MONITORED_RESOURCE})
        exporter = _system_metrics_exporter_class()(
            project_id=project_id,
            client=monitoring_client,
            principal=principal,
            quota_project=quota_project,
        )
        interval_ms = (
            DEFAULT_EXPORT_INTERVAL_MS
            if export_interval_millis is None
            else export_interval_millis
        )
        reader = PeriodicExportingMetricReader(
            exporter,
            export_interval_millis=interval_ms,
            export_timeout_millis=EXPORT_TIMEOUT_MS,
        )
        provider = None
        try:
            self._exporter = exporter
            views = [
                View(
                    instrument_name=_CONNECT_LATENCIES,
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=CONNECT_LATENCY_BUCKETS_MS
                    ),
                ),
                View(
                    instrument_name=_CONNECTION_DURATIONS,
                    aggregation=ExplicitBucketHistogramAggregation(
                        boundaries=CONNECTION_DURATION_BUCKETS_S
                    ),
                ),
            ]
            provider_kwargs: dict[str, Any] = {
                "resource": resource,
                "metric_readers": [reader],
                "views": views,
                "shutdown_on_exit": False,
            }
            try:
                from opentelemetry.sdk.metrics import AlwaysOffExemplarFilter

                provider_kwargs["exemplar_filter"] = AlwaysOffExemplarFilter()
            except ImportError:  # pragma: no cover
                pass
            provider = MeterProvider(**provider_kwargs)
            self._provider = provider
            meter = self._provider.get_meter(_METER_NAME, version=connector_version)
            self._instruments = _Instruments(
                open_connection_count=meter.create_counter(
                    _OPEN_CONNECTION_COUNT, unit=_UNIT_COUNT
                ),
                connect_latencies=meter.create_histogram(
                    _CONNECT_LATENCIES, unit=_UNIT_MS
                ),
                open_connections=meter.create_up_down_counter(
                    _OPEN_CONNECTIONS, unit=_UNIT_COUNT
                ),
                closed_connection_count=meter.create_counter(
                    _CLOSED_CONNECTION_COUNT, unit=_UNIT_COUNT
                ),
                connection_durations=meter.create_histogram(
                    _CONNECTION_DURATIONS, unit=_UNIT_SECONDS
                ),
            )
            self_ref = weakref.ref(self)

            def _atexit_shutdown() -> None:
                obj = self_ref()
                if obj is not None:
                    obj.shutdown()

            self._atexit_handler = _atexit_shutdown
            atexit.register(_atexit_shutdown)
            self._atexit_finalizer = weakref.finalize(
                self, atexit.unregister, _atexit_shutdown
            )
            # Do not run this finalizer during interpreter exit (it would
            # unregister _atexit_shutdown before Python flushes metrics).
            self._atexit_finalizer.atexit = False
        except BaseException:
            try:
                if provider is not None:
                    provider.shutdown()
                else:
                    reader.shutdown()
            except Exception as err:  # noqa: BLE001
                logger.debug(
                    "Built-in metrics failed to clean up: %s",
                    _sanitize_log_text(err),
                )
            raise

    def shutdown(self, timeout_millis: float = SHUTDOWN_TIMEOUT_MS) -> bool:
        """Flush and stop the periodic reader within timeout_millis."""
        with self._shutdown_lock:
            if self._shut_down:
                return not self._exporter.export_in_flight
            self._shut_down = True
            handler = self._atexit_handler
            self._atexit_handler = None
            finalizer = self._atexit_finalizer
            self._atexit_finalizer = None
        if finalizer is not None:
            finalizer.detach()
        if handler is not None:
            atexit.unregister(handler)
        drain_gc_close_callbacks()
        self._exporter.set_max_write_timeout_s(max(timeout_millis, 0.0) / 1000.0)
        try:
            self._provider.shutdown(timeout_millis=timeout_millis)
        except Exception as err:  # noqa: BLE001
            logger.debug(
                "Built-in metrics provider shutdown failed: %s",
                _sanitize_log_text(err),
            )
        return not self._exporter.export_in_flight

    def create_metric_recorder(
        self,
        project_id: str,
        region: str,
        instance_name: str,
        database_engine_type: str = UNKNOWN_VALUE,
    ) -> _MetricRecorder:
        return _MetricRecorder(
            instruments=self._instruments,
            project_id=project_id,
            region=region,
            instance_name=instance_name,
            client_uid=self._client_uid,
            application_name=self._application_name,
            client_region=self._client_region,
            compute_platform=self._compute_platform,
            connector_version=self._connector_version,
            database_engine_type=database_engine_type,
        )


MetricRecorderType = _MetricRecorder | NullMetricRecorder
TelemetryProviderType = _TelemetryProvider | NullTelemetryProvider


def new_telemetry_provider(
    enabled: bool,
    project_id: str,
    client_uid: str,
    application_name: str,
    client_region: str,
    compute_platform: str,
    connector_version: str,
    monitoring_client: Any = None,
    principal: str = "",
    export_interval_millis: float | None = None,
    quota_project: str | None = None,
) -> TelemetryProviderType:
    """Create a _TelemetryProvider, degrading to NullTelemetryProvider on error."""
    if not enabled or monitoring_client is None:
        return NullTelemetryProvider()
    try:
        return _TelemetryProvider(
            project_id=project_id,
            client_uid=client_uid,
            application_name=application_name,
            client_region=client_region,
            compute_platform=compute_platform,
            connector_version=connector_version,
            monitoring_client=monitoring_client,
            principal=principal,
            export_interval_millis=export_interval_millis,
            quota_project=quota_project,
        )
    except Exception as err:  # noqa: BLE001
        logger.debug("Built-in metrics exporter failed to initialize: %s", err)
        return NullTelemetryProvider()


class InstrumentedSocket:
    """Wraps a synchronous socket to invoke an idempotent close callback once."""

    def __init__(self, sock: Any, on_close: Callable[[], None]) -> None:
        """Wrap sock and invoke on_close once on explicit close or GC drain."""
        self._sock = sock
        self._on_close = on_close
        self._lock = threading.Lock()
        self._closed = False
        self._finalizer = weakref.finalize(self, enqueue_gc_close_callback, on_close)

    def _fire_close(self) -> None:
        """Mark the socket closed and run on_close at most once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._finalizer.detach()
        _safe_call(self._on_close)

    def close(self) -> None:
        try:
            self._sock.close()
        finally:
            self._fire_close()

    def fileno(self) -> int:
        return int(self._sock.fileno())

    def pending(self) -> int:
        if hasattr(self._sock, "pending"):
            return int(self._sock.pending())
        return 0

    @property
    def _io_refs(self) -> int:
        return int(getattr(self._sock, "_io_refs", 0))

    @_io_refs.setter
    def _io_refs(self, value: int) -> None:
        self._sock._io_refs = value

    def makefile(
        self,
        mode: str = "r",
        buffering: int | None = None,
        *,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> Any:
        # Delegate makefile onto the underlying socket so drivers (pg8000,
        # pymysql, pytds) get standard SocketIO behavior; InstrumentedSocket
        # still tracks explicit close() and GC finalization.
        return self._sock.makefile(
            mode=mode,
            buffering=buffering,
            encoding=encoding,
            errors=errors,
            newline=newline,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> Any:
        try:
            if hasattr(self._sock, "__exit__"):
                return self._sock.__exit__(*args)
            self._sock.close()
            return None
        finally:
            self._fire_close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _safe_call(fn: Callable[[], None]) -> None:
    """Invoke a callback while swallowing and debug-logging any exception."""
    try:
        fn()
    except Exception as err:  # noqa: BLE001
        logger.debug(
            "Built-in metrics close callback failed: %s", _sanitize_log_text(err)
        )


def _close_monitoring_client(client: Any) -> None:
    """Close a GAPIC MetricServiceClient via transport.close() (fallback: close())."""
    try:
        transport = getattr(client, "transport", None)
        if transport is not None and hasattr(transport, "close"):
            transport.close()
        elif hasattr(client, "close"):
            client.close()
    except Exception as err:  # noqa: BLE001
        logger.debug(
            "Monitoring client failed to close cleanly: %s", _sanitize_log_text(err)
        )


class _TelemetryMixin:
    """Built-in metrics lifecycle mixin for Cloud SQL Connector."""

    def _init_telemetry(
        self,
        enable_builtin_metrics: bool | None,
        application_name: str,
        compute_platform: str | ComputePlatform | None,
        credentials: Any,
        used_adc: bool,
        universe_domain: str,
        sqladmin_api_endpoint: str | None,
        quota_project: str | None,
        user_agent: str | None,
        sql_data_endpoint: str | None = None,
    ) -> None:
        # Validate compute_platform eagerly so invalid values fail fast.
        self._configured_compute_platform: str = validate_compute_platform(
            compute_platform
        )

        self._application_name = application_name or ""
        self._telemetry_used_adc = used_adc
        self._telemetry_caller_credentials = credentials
        self._telemetry_universe_domain = universe_domain
        self._telemetry_quota_project = quota_project
        self._telemetry_user_agent = user_agent

        if enable_builtin_metrics is not None:
            enabled = bool(enable_builtin_metrics)
        else:
            enabled = True
            if universe_domain != _DEFAULT_UNIVERSE_DOMAIN:
                logger.debug(
                    "built-in metrics are off by default in universe %r; "
                    "pass enable_builtin_metrics=True to enable them",
                    _sanitize_log_text(universe_domain),
                )
                enabled = False
            elif sqladmin_api_endpoint and not is_default_universe_endpoint(
                sqladmin_api_endpoint
            ):
                logger.debug(
                    "built-in metrics are off by default for custom admin API "
                    "endpoint %r; pass enable_builtin_metrics=True to enable them",
                    _sanitize_log_text(sqladmin_api_endpoint),
                )
                enabled = False
            elif sql_data_endpoint and not is_default_universe_endpoint(
                sql_data_endpoint
            ):
                logger.debug(
                    "built-in metrics are off by default for custom SQL Data "
                    "endpoint %r; pass enable_builtin_metrics=True to enable them",
                    _sanitize_log_text(sql_data_endpoint),
                )
                enabled = False

        self._enable_builtin_metrics = enabled
        self._telemetry_lock = threading.Lock()
        self._telemetry_closed = False
        self._telemetry_started = False
        self._telemetry_starting = False
        self._telemetry_start_event: threading.Event | None = None
        self._telemetry_start_future: asyncio.Future[None] | None = None
        self._client_uid = ""
        self._client_region = UNKNOWN_VALUE
        self._compute_platform = self._configured_compute_platform or UNKNOWN_VALUE
        self._metrics_principal = ""
        self._telemetry_provider: TelemetryProviderType | None = None
        self._metric_recorders: dict[tuple[str, str, str], MetricRecorderType] = {}
        self._monitoring_client: Any = None

    def _build_metric_credentials(self) -> Any:
        if self._telemetry_used_adc:
            creds, _ = google.auth.default(scopes=[MONITORING_WRITE_SCOPE])
            return creds
        if self._telemetry_caller_credentials is not None:
            return with_scopes_if_required(
                self._telemetry_caller_credentials,
                scopes=[MONITORING_WRITE_SCOPE],
            )
        return None

    def _ensure_telemetry_started(self) -> None:
        """Lazily initialize client_uid, environment labels, and Monitoring client.

        Deferred until first dial so forked workers (e.g. gunicorn --preload)
        each receive their own client_uid and gRPC channel. Safe to call from
        a worker thread via ``loop.run_in_executor`` without blocking asyncio.
        """
        with self._telemetry_lock:
            if self._telemetry_closed or getattr(self, "_closed", False):
                return
            if self._telemetry_started:
                return
            if self._telemetry_starting:
                wait_event: threading.Event | None = self._telemetry_start_event
            else:
                self._telemetry_starting = True
                self._telemetry_start_event = threading.Event()
                wait_event = None

        if wait_event is not None:
            wait_event.wait()
            return

        client_uid = str(uuid.uuid4())
        monitoring_client: Any = None
        client_region = UNKNOWN_VALUE
        compute_platform = self._configured_compute_platform or UNKNOWN_VALUE
        metrics_principal = ""
        completed_normally = False
        closed_during_init = False
        try:
            try:
                if self._enable_builtin_metrics:
                    from google.api_core.client_options import ClientOptions
                    from google.api_core.gapic_v1.client_info import ClientInfo
                    from google.cloud.monitoring_v3 import MetricServiceClient

                    creds = self._build_metric_credentials()
                    creds_universe = getattr(
                        creds, "universe_domain", _DEFAULT_UNIVERSE_DOMAIN
                    )
                    if (
                        isinstance(creds_universe, str)
                        and creds_universe.strip().lower()
                        != self._telemetry_universe_domain.strip().lower()
                    ):
                        logger.debug(
                            "Built-in metrics disabled: credential universe domain %r "
                            "does not match connector universe domain %r",
                            _sanitize_log_text(creds_universe),
                            _sanitize_log_text(self._telemetry_universe_domain),
                        )
                    else:
                        # Strip any pre-configured quota_project_id on local ADC
                        # credentials when Connector.quota_project is set so
                        # AuthMetadataPlugin does not emit a duplicate
                        # x-goog-user-project header alongside per-RPC metadata.
                        # Leaves WIF credentials untouched (quota_project_id is None).
                        if (
                            self._telemetry_quota_project
                            and getattr(creds, "quota_project_id", None) is not None
                            and hasattr(creds, "with_quota_project")
                        ):
                            creds = creds.with_quota_project(None)
                        # Do not pass quota_project_id in ClientOptions: GAPIC calls
                        # credentials.with_quota_project(), which attaches
                        # x-goog-user-project to STS/IAMCredentials impersonation calls
                        # for Workload Identity Federation credentials and fails with
                        # USER_PROJECT_DENIED. Pass x-goog-user-project as per-RPC gRPC
                        # metadata on CreateServiceTimeSeries instead (matching client.py).
                        client_options = ClientOptions(
                            universe_domain=self._telemetry_universe_domain,
                        )
                        base_ua = f"cloud-sql-python-connector/{_version()}"
                        ua = (
                            f"{base_ua} {self._telemetry_user_agent}"
                            if self._telemetry_user_agent
                            else base_ua
                        )
                        client_info = ClientInfo(user_agent=ua)
                        monitoring_client = MetricServiceClient(
                            credentials=creds,
                            client_options=client_options,
                            client_info=client_info,
                        )
                        # Detect environment labels once off the dial path only when
                        # the Monitoring client succeeded.
                        zone_text = _query_metadata(_METADATA_ZONE_URL)
                        on_gce = zone_text is not None
                        client_region = detect_client_region(
                            zone_text=zone_text or ""
                        )
                        if not self._configured_compute_platform:
                            compute_platform = detect_compute_platform(on_gce=on_gce)
                        metrics_principal = detect_principal(
                            creds, used_adc=self._telemetry_used_adc, on_gce=on_gce
                        )
            except Exception as err:  # noqa: BLE001
                logger.debug(
                    "Built-in metrics exporter failed to initialize: %s",
                    _sanitize_log_text(err),
                )
                if monitoring_client is not None:
                    _close_monitoring_client(monitoring_client)
                monitoring_client = None
            completed_normally = True
        finally:
            with self._telemetry_lock:
                if (
                    not completed_normally
                    or self._telemetry_closed
                    or getattr(self, "_closed", False)
                ):
                    closed_during_init = True
                    self._telemetry_starting = False
                    if completed_normally:
                        self._telemetry_started = True
                else:
                    self._client_uid = client_uid
                    self._monitoring_client = monitoring_client
                    self._client_region = client_region
                    self._compute_platform = compute_platform
                    self._metrics_principal = metrics_principal
                    self._telemetry_started = True
                    self._telemetry_starting = False
                start_event = self._telemetry_start_event
                self._telemetry_start_event = None
                if start_event is not None:
                    start_event.set()

            if closed_during_init and monitoring_client is not None:
                _close_monitoring_client(monitoring_client)

    def _get_telemetry_provider(self) -> TelemetryProviderType:
        with self._telemetry_lock:
            if self._telemetry_closed or getattr(self, "_closed", False):
                return NullTelemetryProvider()
            if self._telemetry_provider is not None:
                return self._telemetry_provider
            if self._telemetry_starting or (
                self._telemetry_start_future is not None
                and not self._telemetry_start_future.done()
            ):
                # Initialization is queued or in flight on a background executor
                # thread; fail open rather than blocking the caller.
                return NullTelemetryProvider()
            need_start = not self._telemetry_started

        if need_start:
            self._ensure_telemetry_started()

        with self._telemetry_lock:
            if self._telemetry_closed or getattr(self, "_closed", False):
                return NullTelemetryProvider()
            if self._telemetry_provider is not None:
                return self._telemetry_provider
            provider = new_telemetry_provider(
                enabled=self._enable_builtin_metrics,
                project_id="",
                client_uid=self._client_uid,
                application_name=self._application_name,
                client_region=self._client_region,
                compute_platform=self._compute_platform,
                connector_version=_version(),
                monitoring_client=self._monitoring_client,
                principal=self._metrics_principal,
                quota_project=self._telemetry_quota_project,
            )
            self._telemetry_provider = provider
            return provider

    def _metric_recorder(
        self,
        project_id: str,
        region: str,
        instance_name: str,
        database_engine_type: str = UNKNOWN_VALUE,
    ) -> MetricRecorderType:
        drain_gc_close_callbacks()
        if not self._enable_builtin_metrics:
            return NullMetricRecorder()
        key = (project_id, region, instance_name)
        with self._telemetry_lock:
            if self._telemetry_closed or getattr(self, "_closed", False):
                return NullMetricRecorder()
            recorder = self._metric_recorders.get(key)
            if recorder is not None:
                if (
                    database_engine_type
                    and database_engine_type != UNKNOWN_VALUE
                    and recorder.database_engine != database_engine_type
                ):
                    recorder = recorder.with_database_engine(database_engine_type)
                    self._metric_recorders[key] = recorder
                return recorder

        provider = self._get_telemetry_provider()
        if isinstance(provider, NullTelemetryProvider):
            return NullMetricRecorder()

        with self._telemetry_lock:
            if self._telemetry_closed or getattr(self, "_closed", False):
                return NullMetricRecorder()
            existing = self._metric_recorders.get(key)
            if existing is not None:
                if (
                    database_engine_type
                    and database_engine_type != UNKNOWN_VALUE
                    and existing.database_engine != database_engine_type
                ):
                    existing = existing.with_database_engine(database_engine_type)
                    self._metric_recorders[key] = existing
                return existing
            recorder = provider.create_metric_recorder(
                project_id=project_id,
                region=region,
                instance_name=instance_name,
                database_engine_type=database_engine_type,
            )
            self._metric_recorders[key] = recorder
            return recorder

    async def _shutdown_telemetry(self) -> None:
        drain_gc_close_callbacks()
        with self._telemetry_lock:
            self._telemetry_closed = True
            provider = self._telemetry_provider
            self._telemetry_provider = None
            self._metric_recorders.clear()
            client = self._monitoring_client
            self._monitoring_client = None

        if provider is not None:
            def _shutdown_and_close() -> bool:
                try:
                    return provider.shutdown()
                finally:
                    if client is not None:
                        _close_monitoring_client(client)

            loop = asyncio.get_running_loop()
            try:
                shutdown_fut = loop.run_in_executor(None, _shutdown_and_close)
            except Exception as err:  # noqa: BLE001
                logger.debug(
                    "Built-in metrics failed to schedule shutdown: %s",
                    _sanitize_log_text(err),
                )
                if client is not None:
                    _close_monitoring_client(client)
            else:
                def _log_background_shutdown_error(
                    fut: asyncio.Future[bool],
                ) -> None:
                    if not fut.cancelled():
                        exc = fut.exception()
                        if exc is not None:
                            logger.debug(
                                "Built-in metrics background shutdown failed: %s",
                                _sanitize_log_text(exc),
                            )

                shutdown_fut.add_done_callback(_log_background_shutdown_error)
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(shutdown_fut),
                        timeout=TELEMETRY_SHUTDOWN_TIMEOUT_S,
                    )
                except TimeoutError as err:
                    logger.debug(
                        "Built-in metrics failed to shut down cleanly: %s",
                        _sanitize_log_text(err),
                    )
                except Exception as err:  # noqa: BLE001
                    logger.debug(
                        "Built-in metrics failed to shut down cleanly: %s",
                        _sanitize_log_text(err),
                    )
                else:
                    if result is False:
                        logger.debug(
                            "Built-in metrics gave up on a write still in flight"
                        )
        elif client is not None:
            _close_monitoring_client(client)
