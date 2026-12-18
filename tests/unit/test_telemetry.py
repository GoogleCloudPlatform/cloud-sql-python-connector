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

from __future__ import annotations

import asyncio
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
import gc
import json
import logging
import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import MagicMock
from unittest.mock import patch

import aiohttp
from aiohttp import RequestInfo
from google.api import metric_pb2
from google.api_core import exceptions as gapi_exceptions
from google.auth.exceptions import GoogleAuthError
from google.rpc import error_details_pb2
import grpc
import pytest
import requests
from yarl import URL

from google.cloud.sql.connector import ComputePlatform
from google.cloud.sql.connector import IPTypes
from google.cloud.sql.connector import telemetry
from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError
from google.cloud.sql.connector.exceptions import DnsResolutionError
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.exceptions import RefreshNotValidError
from google.cloud.sql.connector.exceptions import ResourceExhaustedError
from google.cloud.sql.connector.telemetry import _MONITORED_RESOURCE
from google.cloud.sql.connector.telemetry import (
    _reset_permanent_error_warning_for_tests,
)
from google.cloud.sql.connector.telemetry import _system_metrics_exporter_class
from google.cloud.sql.connector.telemetry import _TelemetryProvider
from google.cloud.sql.connector.telemetry import auth_type_value
from google.cloud.sql.connector.telemetry import classify_dial_error
from google.cloud.sql.connector.telemetry import CONNECT_LATENCY_BUCKETS_MS
from google.cloud.sql.connector.telemetry import CONNECT_SUCCESS
from google.cloud.sql.connector.telemetry import CONNECTION_DURATION_BUCKETS_S
from google.cloud.sql.connector.telemetry import detect_client_region
from google.cloud.sql.connector.telemetry import detect_compute_platform
from google.cloud.sql.connector.telemetry import detect_database_engine_type
from google.cloud.sql.connector.telemetry import InstrumentedSocket
from google.cloud.sql.connector.telemetry import ip_type_value
from google.cloud.sql.connector.telemetry import is_default_universe_endpoint
from google.cloud.sql.connector.telemetry import MetricAttributes
from google.cloud.sql.connector.telemetry import MONITORING_WRITE_SCOPE
from google.cloud.sql.connector.telemetry import new_telemetry_provider
from google.cloud.sql.connector.telemetry import NullMetricRecorder
from google.cloud.sql.connector.telemetry import NullTelemetryProvider
from google.cloud.sql.connector.telemetry import PART_CLIENT_TO_PROXY
from google.cloud.sql.connector.telemetry import STATUS_API_CALL_FAILED
from google.cloud.sql.connector.telemetry import STATUS_AUTH_ERROR
from google.cloud.sql.connector.telemetry import STATUS_DNS_LOOKUP_ERROR
from google.cloud.sql.connector.telemetry import STATUS_REFRESH_FAILED_ERROR
from google.cloud.sql.connector.telemetry import STATUS_RESOURCE_EXHAUSTED
from google.cloud.sql.connector.telemetry import STATUS_UNKNOWN_ERROR
from google.cloud.sql.connector.telemetry import STATUS_USER_ERROR
from google.cloud.sql.connector.telemetry import UNKNOWN_VALUE


@contextmanager
def _captured_logs(name: str) -> Iterator[list[logging.LogRecord]]:
    """Capture log records directly from a named logger (bypasses google-api-core propagation off)."""
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    log = logging.getLogger(name)
    handler = _Collector()
    prev_level = log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        log.removeHandler(handler)
        log.setLevel(prev_level)


class _FakeRpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode, details: str = "rpc error") -> None:
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return self._details

    def __str__(self) -> str:
        return self._details


class _FakeTransport:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeMonitoringClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.requests: list[Any] = []
        self.metadata_calls: list[Any] = []
        self.error = error
        self.transport = _FakeTransport()

    def common_project_path(self, project: str) -> str:
        return f"projects/{project}"

    def create_service_time_series(
        self,
        request: Any,
        timeout: float | None = None,
        metadata: Any = None,
    ) -> None:
        self.requests.append((request, timeout))
        self.metadata_calls.append(metadata)
        if self.error is not None:
            raise self.error


class TestBucketsAndHelpers:
    def test_connect_latency_buckets(self) -> None:
        assert len(CONNECT_LATENCY_BUCKETS_MS) == 20
        assert CONNECT_LATENCY_BUCKETS_MS[0] == 1.0
        assert CONNECT_LATENCY_BUCKETS_MS[-1] == 300_000.0
        ratios = [
            CONNECT_LATENCY_BUCKETS_MS[i + 1] / CONNECT_LATENCY_BUCKETS_MS[i]
            for i in range(len(CONNECT_LATENCY_BUCKETS_MS) - 1)
        ]
        for r in ratios:
            assert math.isclose(r, ratios[0], rel_tol=1e-9)

    def test_connection_duration_buckets(self) -> None:
        assert len(CONNECTION_DURATION_BUCKETS_S) == 50
        assert CONNECTION_DURATION_BUCKETS_S[0] == 0.1
        assert CONNECTION_DURATION_BUCKETS_S[-1] == 86_400.0
        ratios = [
            CONNECTION_DURATION_BUCKETS_S[i + 1] / CONNECTION_DURATION_BUCKETS_S[i]
            for i in range(len(CONNECTION_DURATION_BUCKETS_S) - 1)
        ]
        for r in ratios:
            assert math.isclose(r, ratios[0], rel_tol=1e-9)

    def test_compute_platform_enum(self) -> None:
        assert ComputePlatform._from_str("  GKE ") == ComputePlatform.GKE
        assert ComputePlatform._from_str("cloud_run") == ComputePlatform.CLOUD_RUN
        assert ComputePlatform._from_str("AI_STUDIO") == ComputePlatform.AI_STUDIO
        with pytest.raises(ValueError, match="Incorrect value for compute_platform"):
            ComputePlatform._from_str("aws_ec2")

    @pytest.mark.parametrize(
        ("endpoint", "expected"),
        [
            (None, True),
            ("", True),
            ("https://sqladmin.googleapis.com", True),
            ("https://sqladmin.googleapis.com/", True),
            ("https://googleapis.com", True),
            ("https://sqladmin.googleapis.com:443", True),
            ("https://sqladmin.example.com", False),
            ("http://127.0.0.1:8080", False),
            ("https://notgoogleapis.com", False),
        ],
    )
    def test_is_default_universe_endpoint(
        self, endpoint: str | None, expected: bool
    ) -> None:
        assert is_default_universe_endpoint(endpoint) is expected

    def test_auth_and_ip_values(self) -> None:
        assert auth_type_value(True) == "iam"
        assert auth_type_value(False) == "built_in"
        assert ip_type_value(IPTypes.PUBLIC) == "public"
        assert ip_type_value(IPTypes.PRIVATE) == "private"
        assert ip_type_value(IPTypes.PSC) == "psc"
        assert ip_type_value(IPTypes.SQL_DATA) == "sql_data"
        assert ip_type_value("AUTO") == "auto"
        assert ip_type_value(None) == UNKNOWN_VALUE

    def test_detect_database_engine_type(self) -> None:
        assert detect_database_engine_type("MYSQL_8_0") == "mysql"
        assert detect_database_engine_type("POSTGRES_16") == "postgresql"
        assert detect_database_engine_type("SQLSERVER_2022_STANDARD") == "sqlserver"
        assert detect_database_engine_type("UNKNOWN_DB") == UNKNOWN_VALUE
        assert detect_database_engine_type(None) == UNKNOWN_VALUE

    def test_detect_client_region(self) -> None:
        assert (
            detect_client_region("projects/12345/zones/us-central1-a") == "us-central1"
        )
        assert detect_client_region("EUROPE-WEST1-b") == "europe-west1"
        assert detect_client_region("") == UNKNOWN_VALUE

    def test_detect_compute_platform_priority(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for var in (
            "KUBERNETES_SERVICE_HOST",
            "K_SERVICE",
            "GAE_SERVICE",
            "FUNCTION_NAME",
        ):
            monkeypatch.delenv(var, raising=False)
        assert detect_compute_platform(on_gce=False) == UNKNOWN_VALUE
        assert detect_compute_platform(on_gce=True) == "gce"
        monkeypatch.setenv("FUNCTION_NAME", "fn")
        assert detect_compute_platform(on_gce=True) == "cloud_functions"
        monkeypatch.setenv("GAE_SERVICE", "default")
        assert detect_compute_platform(on_gce=True) == "app_engine"
        monkeypatch.setenv("K_SERVICE", "svc")
        assert detect_compute_platform(on_gce=True) == "cloud_run"
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        assert detect_compute_platform(on_gce=True) == "gke"


class TestClassifyDialError:
    def test_classification_precedence(self) -> None:
        assert classify_dial_error(None) == ("", CONNECT_SUCCESS)
        assert classify_dial_error(ResourceExhaustedError("cooldown")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )
        assert classify_dial_error(
            _FakeRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED)
        ) == (PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED)
        assert classify_dial_error(
            _FakeRpcError(grpc.StatusCode.PERMISSION_DENIED)
        ) == (PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR)
        assert classify_dial_error(
            _FakeRpcError(grpc.StatusCode.INVALID_ARGUMENT)
        ) == (PART_CLIENT_TO_PROXY, STATUS_API_CALL_FAILED)
        assert classify_dial_error(
            gapi_exceptions.ServiceUnavailable("unavailable")
        ) == (PART_CLIENT_TO_PROXY, STATUS_API_CALL_FAILED)

        req_info = RequestInfo(URL("https://sqladmin.googleapis.com"), "GET", {})  # type: ignore[arg-type]
        assert classify_dial_error(
            aiohttp.ClientResponseError(req_info, (), status=429)
        ) == (PART_CLIENT_TO_PROXY, STATUS_RESOURCE_EXHAUSTED)
        assert classify_dial_error(
            aiohttp.ClientResponseError(req_info, (), status=403)
        ) == (PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR)
        assert classify_dial_error(GoogleAuthError("bad creds")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_AUTH_ERROR,
        )
        assert classify_dial_error(CloudSQLIPTypeError("no ip")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_USER_ERROR,
        )
        assert classify_dial_error(IncompatibleDriverError("wrong driver")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_USER_ERROR,
        )
        assert classify_dial_error(DnsResolutionError("no txt")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_DNS_LOOKUP_ERROR,
        )
        assert classify_dial_error(RefreshNotValidError("refresh")) == (
            PART_CLIENT_TO_PROXY,
            STATUS_REFRESH_FAILED_ERROR,
        )
        assert classify_dial_error(RuntimeError("boom"), is_refresh=True) == (
            PART_CLIENT_TO_PROXY,
            STATUS_REFRESH_FAILED_ERROR,
        )
        assert classify_dial_error(RuntimeError("boom")) == (
            UNKNOWN_VALUE,
            STATUS_UNKNOWN_ERROR,
        )


class TestExporterAndProvider:
    def test_all_five_metrics_export_with_instance_client_resource(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ensure external OTel env vars never leak into metric labels.
        monkeypatch.setenv("OTEL_SERVICE_NAME", "leaked-service")
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "foo=bar")

        client = _FakeMonitoringClient()
        provider = _TelemetryProvider(
            project_id="my-project",
            client_uid="uid-123",
            application_name="checkout-api",
            client_region="us-central1",
            compute_platform="gke",
            connector_version="1.24.3",
            monitoring_client=client,
            export_interval_millis=60_000,
        )
        mr = provider.create_metric_recorder(
            project_id="my-project",
            region="us-east1",
            instance_name="my-instance",
            database_engine_type="postgresql",
        )
        attrs = MetricAttributes(
            iam_authn=True,
            ip_type=IPTypes.PRIVATE,
            dial_status=CONNECT_SUCCESS,
            connection_part="",
            attempt_status=CONNECT_SUCCESS,
        )
        mr.record_open_connection(attrs)
        mr.record_connect_latencies(attrs, 42.0)
        mr.record_open_connection_count(attrs)
        mr.record_closed_connection(attrs)
        mr.record_closed_connection_count(attrs)
        mr.record_connection_duration(attrs, 12.5)

        assert provider.shutdown(timeout_millis=2000) is True
        assert not client.transport.closed  # Shared client is never closed by provider.shutdown()
        assert len(client.requests) >= 1

        by_type: dict[str, Any] = {}
        for req, _timeout in client.requests:
            assert req.name == "projects/my-project"
            for ts in req.time_series:
                by_type[ts.metric.type] = ts

        expected_types = {
            "cloudsql.googleapis.com/client/connector/open_connection_count",
            "cloudsql.googleapis.com/client/connector/connect_latencies",
            "cloudsql.googleapis.com/client/connector/open_connections",
            "cloudsql.googleapis.com/client/connector/closed_connection_count",
            "cloudsql.googleapis.com/client/connector/connection_durations",
        }
        assert set(by_type.keys()) == expected_types

        for ts in by_type.values():
            assert ts.resource.type == _MONITORED_RESOURCE
            assert dict(ts.resource.labels) == {
                "resource_container": "my-project",
                "resource_id": "my-project:my-instance",
                "client_uid": "uid-123",
                "application_name": "checkout-api",
                "region": "us-east1",
                "client_region": "us-central1",
                "compute_platform": "gke",
                "connector_type": "python",
                "connector_version": "1.24.3",
                "database_engine_type": "postgresql",
            }
            assert "service.name" not in ts.metric.labels
            assert "foo" not in ts.metric.labels

        open_count = by_type[
            "cloudsql.googleapis.com/client/connector/open_connection_count"
        ]
        assert open_count.metric_kind == metric_pb2.MetricDescriptor.MetricKind.CUMULATIVE
        assert dict(open_count.metric.labels) == {
            "instance_auth_type": "iam",
            "instance_ip_type": "private",
            "connection_part": "",
            "status": "success",
        }
        assert open_count.points[0].value.int64_value == 1

        open_gauge = by_type["cloudsql.googleapis.com/client/connector/open_connections"]
        assert open_gauge.metric_kind == metric_pb2.MetricDescriptor.MetricKind.GAUGE
        assert open_gauge.points[0].value.int64_value == 0

        lat = by_type["cloudsql.googleapis.com/client/connector/connect_latencies"]
        assert list(
            lat.points[0].value.distribution_value.bucket_options.explicit_buckets.bounds
        ) == list(CONNECT_LATENCY_BUCKETS_MS)

        dur = by_type["cloudsql.googleapis.com/client/connector/connection_durations"]
        assert list(
            dur.points[0].value.distribution_value.bucket_options.explicit_buckets.bounds
        ) == list(CONNECTION_DURATION_BUCKETS_S)

    def test_permanent_error_warns_once_and_backs_off(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_permanent_error_warning_for_tests()
        monkeypatch.setattr(telemetry, "PERMANENT_EXPORT_ERROR_INITIAL_BACKOFF_S", 60.0)
        client = _FakeMonitoringClient(
            error=gapi_exceptions.PermissionDenied("missing permission")
        )
        exporter = _system_metrics_exporter_class()(
            project_id="my-project",
            client=client,
            principal="sa@my-project.iam.gserviceaccount.com",
        )
        provider = _TelemetryProvider(
            project_id="my-project",
            client_uid="uid",
            application_name="",
            client_region="unknown",
            compute_platform="unknown",
            connector_version="1.24.3",
            monitoring_client=client,
            principal="sa@my-project.iam.gserviceaccount.com",
            export_interval_millis=60_000,
        )
        mr = provider.create_metric_recorder("my-project", "us-central1", "inst")
        mr.record_open_connection_count(MetricAttributes())

        with _captured_logs("google.cloud.sql.connector.telemetry") as records:
            # First export via provider shutdown hits PermissionDenied and warns once.
            provider.shutdown(timeout_millis=1000)
            # Second exporter hitting PermissionDenied must NOT warn again.
            exporter._handle_export_error(
                gapi_exceptions.PermissionDenied("missing permission"),
                time.monotonic() + 10.0,
            )

        warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "roles/monitoring.metricWriter" in warnings[0]
        assert "sa@my-project.iam.gserviceaccount.com" in warnings[0]
        assert "enable_builtin_metrics=False" in warnings[0]
        assert "\n" not in warnings[0]

    def test_remediation_hints_for_scope_service_disabled_and_universe(self) -> None:
        scope_err = gapi_exceptions.PermissionDenied(
            "Request had insufficient authentication scopes"
        )
        hint_scope = telemetry._remediation_hint(scope_err, "p1", "sa@p1")
        assert MONITORING_WRITE_SCOPE in hint_scope

        disabled_err = gapi_exceptions.PermissionDenied(
            "Cloud Monitoring API has not been used in project 123"
        )
        hint_disabled = telemetry._remediation_hint(disabled_err, "p1", "sa@p1")
        assert hint_disabled == (
            "To fix, enable the Cloud Monitoring API (monitoring.googleapis.com) "
            "on project p1. To turn built-in metrics off, pass "
            "enable_builtin_metrics=False to Connector()."
        )

        ud_err = gapi_exceptions.Unauthenticated(
            "configured universe domain does not match"
        )
        hint_ud = telemetry._remediation_hint(ud_err, "p1", "sa@p1")
        assert "universe_domain" in hint_ud

    def test_write_too_frequent_and_canceled_do_not_warn_or_backoff(self) -> None:
        _reset_permanent_error_warning_for_tests()
        client = _FakeMonitoringClient()
        exporter = _system_metrics_exporter_class()(
            project_id="my-project", client=client
        )
        with _captured_logs("google.cloud.sql.connector.telemetry") as records:
            exporter._handle_export_error(
                gapi_exceptions.FailedPrecondition(
                    "One or more points were written more frequently than the maximum sampling period"
                ),
                time.monotonic() + 10.0,
            )
            exporter._handle_export_error(
                _FakeRpcError(grpc.StatusCode.CANCELLED),
                time.monotonic() + 10.0,
            )
        assert not [r for r in records if r.levelno == logging.WARNING]
        assert exporter._project_states["my-project"].backoff_s == 0.0

    def test_null_provider_when_disabled(self) -> None:
        p = new_telemetry_provider(
            enabled=False,
            project_id="p",
            client_uid="u",
            application_name="",
            client_region="unknown",
            compute_platform="unknown",
            connector_version="1.0",
            monitoring_client=_FakeMonitoringClient(),
        )
        assert isinstance(p, NullTelemetryProvider)
        assert isinstance(p.create_metric_recorder("p", "r", "i"), NullMetricRecorder)


class TestInstrumentedSocket:
    def test_double_close_idempotent(self) -> None:
        raw = MagicMock()
        raw.fileno.return_value = 7
        raw.pending.return_value = 0
        closed_calls = 0

        def on_close() -> None:
            nonlocal closed_calls
            closed_calls += 1

        sock = InstrumentedSocket(raw, on_close)
        assert sock.fileno() == 7
        assert sock.pending() == 0
        sock.close()
        sock.close()
        assert closed_calls == 1
        assert raw.close.call_count == 2

    def test_gc_finalizer_enqueues_and_drains_once(self) -> None:
        telemetry.drain_gc_close_callbacks()
        raw = MagicMock()
        closed_calls = 0

        def on_close() -> None:
            nonlocal closed_calls
            closed_calls += 1

        sock = InstrumentedSocket(raw, on_close)
        del sock
        gc.collect()
        # Callback must NOT execute inside cyclic GC; it is deferred to queue drain.
        assert closed_calls == 0
        telemetry.drain_gc_close_callbacks()
        assert closed_calls == 1
        # Second drain is a no-op.
        telemetry.drain_gc_close_callbacks()
        assert closed_calls == 1

    def test_delegation_context_manager_and_error_handling(self) -> None:
        class _RawWithoutExitOrPending:
            def __init__(self) -> None:
                self._io_refs = 2
                self.closed = False
                self.custom_attr = "ok"

            def makefile(self, *args: Any, **kwargs: Any) -> str:
                return "file-obj"

            def close(self) -> None:
                self.closed = True

        raw = _RawWithoutExitOrPending()
        closed = 0

        def _boom_close() -> None:
            nonlocal closed
            closed += 1
            raise RuntimeError("callback error")

        sock = InstrumentedSocket(raw, _boom_close)
        assert sock.pending() == 0
        assert sock._io_refs == 2
        sock._io_refs = 5
        assert raw._io_refs == 5
        assert sock.makefile("rb") == "file-obj"
        assert sock.custom_attr == "ok"

        with sock as entered:
            assert entered is sock
        assert raw.closed is True
        assert closed == 1

        # Raw socket WITH __exit__
        raw_ctx = MagicMock()
        raw_ctx.__exit__.return_value = False
        closed2 = 0

        def _ok_close() -> None:
            nonlocal closed2
            closed2 += 1

        with InstrumentedSocket(raw_ctx, _ok_close):
            pass
        raw_ctx.__exit__.assert_called_once()
        assert closed2 == 1


class TestTelemetryEdgeCasesAndCoverage:
    def test_buckets_and_helpers_edge_cases(self) -> None:
        with pytest.raises(ValueError, match="invalid bucket range"):
            telemetry._exponential_buckets(0.0, 10.0, 5)
        with pytest.raises(ValueError, match="invalid bucket range"):
            telemetry._exponential_buckets(10.0, 5.0, 5)
        with pytest.raises(ValueError, match="invalid bucket range"):
            telemetry._exponential_buckets(1.0, 10.0, 1)

        assert is_default_universe_endpoint("http://[::1") is False
        assert is_default_universe_endpoint("  https://sqladmin.googleapis.com  ") is True
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com.") is True
        assert is_default_universe_endpoint("   ") is True
        # Strict SEC-06 rejection cases
        assert is_default_universe_endpoint("\r\n") is False
        assert is_default_universe_endpoint("\thttps://sqladmin.googleapis.com") is False
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com foo") is False
        assert is_default_universe_endpoint("https://.googleapis.com") is False
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com..") is False
        assert is_default_universe_endpoint("https://sqladmin..googleapis.com") is False
        assert is_default_universe_endpoint("http://sqladmin.googleapis.com") is False
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com:8443") is False
        assert is_default_universe_endpoint("https://user@sqladmin.googleapis.com") is False
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com\x00") is False
        assert is_default_universe_endpoint("https://evil.com\\@sqladmin.googleapis.com") is False
        assert is_default_universe_endpoint("https://sqladmin.googleapis.com\nfoo") is False

        with pytest.raises(ValueError, match="Incorrect value for compute_platform"):
            telemetry.validate_compute_platform(123)  # type: ignore[arg-type]

        assert ip_type_value("   ") == UNKNOWN_VALUE
        assert ip_type_value("CUSTOM_TYPE") == "custom_type"
        assert detect_client_region("uscentral1") == "uscentral1"
        # SEC-08 region validation rejects malformed/oversized/trailing-newline regions
        assert telemetry._REGION_RE.match("us-central1\n") is None
        assert telemetry._REGION_RE.fullmatch("us-central1\n") is None
        assert detect_client_region("uscentral1\n") == UNKNOWN_VALUE
        assert detect_client_region("us-central1\n") == UNKNOWN_VALUE
        assert detect_client_region("123-bad-a") == UNKNOWN_VALUE
        assert detect_client_region("us-central1\nfoo-a") == UNKNOWN_VALUE
        assert detect_client_region("a" * 64 + "-a") == UNKNOWN_VALUE

        # Exception fallbacks in detect_client_region / detect_compute_platform
        assert detect_client_region(zone_text=123) == UNKNOWN_VALUE  # type: ignore[arg-type]
        with patch.object(
            telemetry.os.environ, "get", side_effect=RuntimeError("env boom")
        ):
            assert detect_compute_platform() == UNKNOWN_VALUE

    def test_query_metadata_hardening(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Undo conftest autouse monkeypatch to test real _query_metadata logic.
        monkeypatch.undo()

        captured: dict[str, Any] = {}

        class _FakeResp:
            def __init__(
                self, status_code: int, headers: dict[str, str], chunks: list[bytes]
            ) -> None:
                self.status_code = status_code
                self.headers = headers
                self._chunks = chunks

            def iter_content(self, chunk_size: int = 4096) -> Any:
                captured["chunk_size"] = chunk_size
                return iter(self._chunks)

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                pass

        class _FakeSession:
            def __init__(self, resp: Any = None, exc: Exception | None = None) -> None:
                self.trust_env = True
                self._resp = resp
                self._exc = exc

            def get(self, url: str, **kwargs: Any) -> Any:
                captured["trust_env"] = self.trust_env
                captured["kwargs"] = kwargs
                if self._exc is not None:
                    raise self._exc
                return self._resp

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                pass

        # 1. Valid 200 response with Google header, empty chunk, and size truncation
        big = b"a" * 5000
        resp_ok = _FakeResp(
            200, {"Metadata-Flavor": "Google"}, [b"", b"  prefix-", big]
        )
        with patch.object(
            telemetry.requests, "Session", return_value=_FakeSession(resp=resp_ok)
        ):
            res = telemetry._query_metadata("http://metadata.google.internal/test")
        assert captured["trust_env"] is False
        assert captured["kwargs"]["allow_redirects"] is False
        assert captured["kwargs"]["stream"] is True
        assert res is not None
        assert res.startswith("prefix-")
        assert len(res) == telemetry._MAX_METADATA_BYTES - 2  # stripped leading 2 spaces

        # 2. Non-200 / missing header -> None
        resp_bad = _FakeResp(302, {"Metadata-Flavor": "Google"}, [b"redirect"])
        with patch.object(
            telemetry.requests, "Session", return_value=_FakeSession(resp=resp_bad)
        ):
            assert telemetry._query_metadata("http://metadata.google.internal/test") is None

        # 3. Network error -> None
        with patch.object(
            telemetry.requests,
            "Session",
            return_value=_FakeSession(exc=requests.ConnectionError("offline")),
        ):
            assert telemetry._query_metadata("http://169.254.169.254/test") is None

        # 4. Slow-drip streaming response exceeding total wall-clock deadline -> None
        assert telemetry._METADATA_ZONE_URL.startswith("http://169.254.169.254/")
        assert telemetry._METADATA_EMAIL_URL.startswith("http://169.254.169.254/")

        def _slow_chunks() -> Any:
            yield b"part1"
            time.sleep(0.08)
            yield b"part2"

        class _SlowResp(_FakeResp):
            def iter_content(self, chunk_size: int = 4096) -> Any:
                return _slow_chunks()

        prev_timeout = telemetry.METADATA_TIMEOUT_S
        telemetry.METADATA_TIMEOUT_S = 0.03
        try:
            with patch.object(
                telemetry.requests,
                "Session",
                return_value=_FakeSession(
                    resp=_SlowResp(200, {"Metadata-Flavor": "Google"}, [])
                ),
            ):
                assert telemetry._query_metadata("http://169.254.169.254/test") is None
        finally:
            telemetry.METADATA_TIMEOUT_S = prev_timeout

        # 5. raw.read1() path with socket timeout clamping and slow-drip deadline cutoff
        timeouts_set: list[float] = []

        class _FakeRawSock:
            def settimeout(self, t: float) -> None:
                timeouts_set.append(t)

        class _FakeRawStream:
            def __init__(self, pieces: list[bytes], delay: float = 0.0) -> None:
                self._pieces = iter(pieces)
                self._delay = delay
                self.connection = SimpleNamespace(sock=_FakeRawSock())

            def read1(self, n: int) -> bytes:
                if self._delay:
                    time.sleep(self._delay)
                try:
                    return next(self._pieces)[:n]
                except StopIteration:
                    return b""

        class _RawResp:
            def __init__(self, raw_stream: Any) -> None:
                self.status_code = 200
                self.headers = {"Metadata-Flavor": "Google"}
                self.raw = raw_stream

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                pass

        raw_ok_resp = _RawResp(_FakeRawStream([b"projects/1/zones/", b"us-central1-a"]))
        with patch.object(
            telemetry.requests,
            "Session",
            return_value=_FakeSession(resp=raw_ok_resp),
        ):
            assert (
                telemetry._query_metadata("http://169.254.169.254/test")
                == "projects/1/zones/us-central1-a"
            )
        assert timeouts_set  # underlying socket timeout clamped before reads

        # Slow-drip on raw.read1() aborts once deadline passes
        prev_timeout = telemetry.METADATA_TIMEOUT_S
        telemetry.METADATA_TIMEOUT_S = 0.03
        try:
            raw_slow_resp = _RawResp(
                _FakeRawStream([b"a", b"b", b"c"], delay=0.04)
            )
            with patch.object(
                telemetry.requests,
                "Session",
                return_value=_FakeSession(resp=raw_slow_resp),
            ):
                assert telemetry._query_metadata("http://169.254.169.254/test") is None
        finally:
            telemetry.METADATA_TIMEOUT_S = prev_timeout

        # Defensive error handling when sock.settimeout raises and already-expired deadline
        bad_sock = MagicMock()
        bad_sock.settimeout.side_effect = OSError("closed")
        bad_raw = SimpleNamespace(
            connection=SimpleNamespace(sock=bad_sock),
            read1=lambda _n: b"x",
        )
        bad_resp = SimpleNamespace(raw=bad_raw)
        telemetry._set_response_socket_timeout(bad_resp, 1.0)
        assert telemetry._read_metadata_body(bad_resp, time.monotonic() - 1.0) is None

    def test_detect_principal_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 1. Explicit service_account_email on credentials
        creds = SimpleNamespace(service_account_email="sa@proj.iam.gserviceaccount.com")
        assert telemetry.detect_principal(creds, used_adc=False) == (
            "sa@proj.iam.gserviceaccount.com"
        )

        # 2. ADC with GOOGLE_APPLICATION_CREDENTIALS JSON file
        key_file = tmp_path / "creds.json"
        key_file.write_text(json.dumps({"client_email": "file-sa@proj.iam"}), encoding="utf-8")
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key_file))
        default_creds = SimpleNamespace(service_account_email="default")
        assert telemetry.detect_principal(default_creds, used_adc=True, on_gce=False) == (
            "file-sa@proj.iam"
        )

        # 3. ADC without key file: skips metadata email when on_gce=False, queries when on_gce=True
        monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
        queried: list[str] = []

        def _fake_meta(url: str) -> str | None:
            queried.append(url)
            return "gce-sa@proj.iam"

        monkeypatch.setattr(telemetry, "_query_metadata", _fake_meta)
        assert telemetry.detect_principal(default_creds, used_adc=True, on_gce=False) == ""
        assert queried == []
        assert telemetry.detect_principal(default_creds, used_adc=True, on_gce=True) == (
            "gce-sa@proj.iam"
        )
        assert queried == [telemetry._METADATA_EMAIL_URL]

        # 4. Corrupt/missing credentials file returns ""
        monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json"))
        assert telemetry.detect_principal(default_creds, used_adc=True, on_gce=False) == ""

    def test_exception_chain_and_error_extraction(self) -> None:
        # Explicit cause vs suppressed context
        root = ValueError("root")
        try:
            try:
                raise root
            except ValueError as e:
                raise RuntimeError("chained") from e
        except RuntimeError as chained:
            assert telemetry._iter_exception_chain(chained) == [chained, root]

        try:
            try:
                raise ValueError("hidden")
            except ValueError:
                raise RuntimeError("suppressed") from None
        except RuntimeError as suppressed:
            assert telemetry._iter_exception_chain(suppressed) == [suppressed]

        # Broken RpcError.code() and non-RpcError callable code()
        class _BrokenRpc(grpc.RpcError):
            def code(self) -> grpc.StatusCode:
                raise RuntimeError("boom")

        class _CallableCodeErr(Exception):
            def code(self) -> grpc.StatusCode:
                return grpc.StatusCode.DEADLINE_EXCEEDED

        class _BrokenCallableCodeErr(Exception):
            def code(self) -> grpc.StatusCode:
                raise RuntimeError("boom")

        assert telemetry._extract_grpc_code(_BrokenRpc()) is None
        assert (
            telemetry._extract_grpc_code(_CallableCodeErr())
            == grpc.StatusCode.DEADLINE_EXCEEDED
        )
        assert telemetry._extract_grpc_code(_BrokenCallableCodeErr()) is None

        # HTTP 403 rateLimitExceeded in message, .errors, and .reason
        req_info = RequestInfo(URL("https://sqladmin.googleapis.com"), "GET", {})  # type: ignore[arg-type]
        aio_403_msg = aiohttp.ClientResponseError(
            req_info, (), status=403, message="rateLimitExceeded"
        )
        assert classify_dial_error(aio_403_msg) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )
        aio_403_rl = aiohttp.ClientResponseError(req_info, (), status=403, message="Forbidden")
        aio_403_rl.errors = [{"reason": "rateLimitExceeded"}]  # type: ignore[attr-defined]
        assert classify_dial_error(aio_403_rl) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )

        aio_403_reason = aiohttp.ClientResponseError(req_info, (), status=403, message="Forbidden")
        aio_403_reason.reason = "quotaExceeded"  # type: ignore[attr-defined]
        assert classify_dial_error(aio_403_reason) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )

        http_429 = requests.HTTPError(
            "429", response=SimpleNamespace(status_code=429, text="")  # type: ignore[arg-type]
        )
        assert classify_dial_error(http_429) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )
        http_403_rl = requests.HTTPError(
            "403",
            response=SimpleNamespace(
                status_code=403, text='{"reason": "userRateLimitExceeded"}'
            ),  # type: ignore[arg-type]
        )
        assert classify_dial_error(http_403_rl) == (
            PART_CLIENT_TO_PROXY,
            STATUS_RESOURCE_EXHAUSTED,
        )
        http_401 = requests.HTTPError(
            "401", response=SimpleNamespace(status_code=401, text="Unauthorized")  # type: ignore[arg-type]
        )
        assert classify_dial_error(http_401) == (PART_CLIENT_TO_PROXY, STATUS_AUTH_ERROR)

        # asyncio.CancelledError counts as canceled export
        assert telemetry._is_canceled_export(asyncio.CancelledError()) is True

    def test_extract_error_info_with_real_protobuf_error_info(self) -> None:
        # Real protobuf ErrorInfo uses ScalarMapContainer (Mapping, not dict)
        ei_container = error_details_pb2.ErrorInfo(
            reason="SERVICE_DISABLED",
            domain="googleapis.com",
            metadata={"containerInfo": "billed-proj-123"},
        )
        err_container = gapi_exceptions.PermissionDenied(
            "API disabled", error_info=ei_container
        )
        reason, meta = telemetry._extract_error_info(err_container)
        assert reason == "SERVICE_DISABLED"
        assert meta == {"containerInfo": "billed-proj-123"}
        assert telemetry._is_service_disabled_error(err_container) is True
        assert (
            telemetry._service_disabled_project(err_container, "fallback-proj")
            == "billed-proj-123"
        )
        assert telemetry._remediation_hint(err_container, "fallback-proj", "sa@p") == (
            "To fix, enable the Cloud Monitoring API (monitoring.googleapis.com) "
            "on project billed-proj-123. To turn built-in metrics off, pass "
            "enable_builtin_metrics=False to Connector()."
        )

        # Consumer fallback ("projects/...") when containerInfo absent
        ei_consumer = error_details_pb2.ErrorInfo(
            reason="SERVICE_DISABLED",
            domain="googleapis.com",
            metadata={"consumer": "projects/consumer-proj-456"},
        )
        err_consumer = gapi_exceptions.PermissionDenied(
            "API disabled", error_info=ei_consumer
        )
        assert (
            telemetry._service_disabled_project(err_consumer, "fallback-proj")
            == "consumer-proj-456"
        )

        # ACCESS_TOKEN_SCOPE_INSUFFICIENT via ErrorInfo
        ei_scope = error_details_pb2.ErrorInfo(
            reason="ACCESS_TOKEN_SCOPE_INSUFFICIENT", domain="googleapis.com"
        )
        err_scope = gapi_exceptions.PermissionDenied("scope", error_info=ei_scope)
        assert telemetry._is_insufficient_scope_error(err_scope) is True

        # Fallback extraction from .errors list
        err_list = gapi_exceptions.PermissionDenied(
            "disabled",
            errors=[{"reason": "SERVICE_DISABLED", "containerInfo": "list-proj"}],
        )
        assert telemetry._extract_error_info(err_list)[0] == "SERVICE_DISABLED"
        assert (
            telemetry._service_disabled_project(err_list, "fallback-proj") == "list-proj"
        )

    def test_null_recorder_and_backoff_helpers(self) -> None:
        null_rec = NullMetricRecorder()
        assert null_rec.database_engine == UNKNOWN_VALUE
        assert null_rec.with_database_engine("postgresql") is null_rec
        attrs = MetricAttributes()
        null_rec.record_open_connection(attrs)
        null_rec.record_closed_connection(attrs)
        null_rec.record_closed_connection_count(attrs)
        null_rec.record_connect_latencies(attrs, 1.0)
        null_rec.record_connection_duration(attrs, 1.0)
        null_rec.record_open_connection_count(attrs)

        assert telemetry._next_backoff(0.0, 120.0, 960.0) == 120.0
        assert telemetry._next_backoff(120.0, 120.0, 960.0) == 240.0
        assert telemetry._next_backoff(600.0, 120.0, 960.0) == 960.0

    def test_exporter_branches_and_cumulative_interval(self) -> None:
        from opentelemetry.sdk.metrics.export import MetricExportResult
        from opentelemetry.sdk.metrics.export import NumberDataPoint
        from opentelemetry.sdk.metrics.export import Sum

        client = _FakeMonitoringClient()
        exporter = _system_metrics_exporter_class()(
            project_id="my-project", client=client
        )

        # None metrics_data -> SUCCESS, no RPC
        assert exporter.export(None) == MetricExportResult.SUCCESS
        assert client.requests == []

        # Empty resource_metrics -> SUCCESS, no RPC
        empty_data = SimpleNamespace(resource_metrics=[])
        assert exporter.export(empty_data) == MetricExportResult.SUCCESS
        assert client.requests == []

        # Cumulative same-ms point advances end_time instead of shifting start_time backwards,
        # filters otel.metric.overflow and missing resource_id, and allowlists metric labels
        now_ns = 1_700_000_000_000_500_000
        float_dp = NumberDataPoint(
            attributes={
                "resource_container": "my-project",
                "resource_id": "my-project:inst1",
                "status": "success",
                "unexpected_label": "dropped",
            },
            start_time_unix_nano=now_ns,
            time_unix_nano=now_ns,
            value=1.5,
        )
        overflow_dp = NumberDataPoint(
            attributes={
                "resource_container": "my-project",
                "resource_id": "my-project:inst1",
                "otel.metric.overflow": True,
            },
            start_time_unix_nano=now_ns,
            time_unix_nano=now_ns,
            value=1,
        )
        missing_rid_dp = NumberDataPoint(
            attributes={"resource_container": "my-project"},
            start_time_unix_nano=now_ns,
            time_unix_nano=now_ns,
            value=1,
        )
        sum_metric = SimpleNamespace(
            name="open_connection_count",
            unit="1",
            data=Sum(
                data_points=[float_dp, overflow_dp, missing_rid_dp],
                aggregation_temporality=1,
                is_monotonic=True,
            ),
        )
        unknown_metric = SimpleNamespace(
            name="unrelated_metric",
            unit="1",
            data=sum_metric.data,
        )
        unsupported_data_metric = SimpleNamespace(
            name="open_connection_count",
            unit="1",
            data=object(),
        )
        assert exporter._to_time_series(unknown_metric) == []
        assert exporter._to_time_series(unsupported_data_metric) == []

        series = exporter._to_time_series(sum_metric)
        assert len(series) == 1
        assert dict(series[0].metric.labels) == {"status": "success"}
        assert "unexpected_label" not in series[0].metric.labels
        pt = series[0].points[0]
        assert pt.value.double_value == 1.5
        pb_interval = pt._pb.interval
        start_ns = (
            pb_interval.start_time.seconds * 10**9 + pb_interval.start_time.nanos
        )
        end_ns = pb_interval.end_time.seconds * 10**9 + pb_interval.end_time.nanos
        assert start_ns == now_ns
        assert end_ns == now_ns + 1_000_000

        # Suspended project skips export while other projects still export
        exporter._project_states["my-project"].suspended_until = time.monotonic() + 60.0
        one_rm = SimpleNamespace(
            resource_metrics=[
                SimpleNamespace(scope_metrics=[SimpleNamespace(metrics=[sum_metric])])
            ]
        )
        assert exporter.export(one_rm) == MetricExportResult.SUCCESS
        assert client.requests == []
        exporter._project_states["my-project"].suspended_until = 0.0

        # Multi-project grouping + cap at _MAX_TRACKED_PROJECTS
        p2_dp = NumberDataPoint(
            attributes={
                "resource_container": "proj-2",
                "resource_id": "proj-2:inst2",
                "status": "success",
            },
            start_time_unix_nano=now_ns,
            time_unix_nano=now_ns + 2_000_000,
            value=2,
        )
        no_proj_dp = NumberDataPoint(
            attributes={"resource_id": "orphan:inst"},
            start_time_unix_nano=now_ns,
            time_unix_nano=now_ns + 2_000_000,
            value=1,
        )
        multi_exporter = _system_metrics_exporter_class()(
            project_id="", client=client
        )
        multi_metric = SimpleNamespace(
            name="open_connection_count",
            unit="1",
            data=Sum(
                data_points=[float_dp, p2_dp, no_proj_dp],
                aggregation_temporality=1,
                is_monotonic=True,
            ),
        )
        multi_data = SimpleNamespace(
            resource_metrics=[
                SimpleNamespace(scope_metrics=[SimpleNamespace(metrics=[multi_metric])])
            ]
        )
        assert multi_exporter.export(multi_data) == MetricExportResult.SUCCESS
        exported_projects = {req.name for req, _ in client.requests}
        assert exported_projects == {"projects/my-project", "projects/proj-2"}

        # Tracked projects cap drops excess projects cleanly and never tracks ""
        assert multi_exporter._get_or_create_state_locked("") is None
        assert "" not in multi_exporter._project_states
        for i in range(telemetry._MAX_TRACKED_PROJECTS):
            multi_exporter._get_or_create_state_locked(f"cap-{i}")
        assert multi_exporter._get_or_create_state_locked("over-cap") is None
        multi_exporter._handle_export_success(project_id="over-cap")
        multi_exporter._handle_export_error(
            RuntimeError("over cap"), time.monotonic() + 5.0, project_id="over-cap"
        )

        # Exhausted export deadline skips tail projects without putting them in backoff
        deadline_client = _FakeMonitoringClient()
        deadline_exporter = _system_metrics_exporter_class()(
            project_id="", client=deadline_client
        )
        assert (
            deadline_exporter.export(multi_data, timeout_millis=0.0)
            == MetricExportResult.SUCCESS
        )
        assert deadline_client.requests == []
        assert deadline_exporter._project_states == {}

        # Outer exception in export() is caught cleanly (both with and without project_id)
        bad_metrics_data = SimpleNamespace(resource_metrics=123)
        assert exporter.export(bad_metrics_data) == MetricExportResult.SUCCESS
        assert multi_exporter.export(bad_metrics_data) == MetricExportResult.SUCCESS
        assert "" not in multi_exporter._project_states

        # Expired deadline in _write raises TimeoutError
        with pytest.raises(TimeoutError, match="ran out of time"):
            exporter._write(series, time.monotonic() - 1.0)

        # Transient error backoff -> recovery clears last_err
        with _captured_logs("google.cloud.sql.connector.telemetry") as records:
            exporter._handle_export_error(
                gapi_exceptions.ServiceUnavailable("temp unavailable"),
                time.monotonic() + 10.0,
            )
            state = exporter._project_states["my-project"]
            assert state.permanent is False
            assert state.backoff_s > 0
            exporter._handle_export_success()
            assert state.last_err == ""
            assert state.backoff_s == 0.0
        assert any("recovered" in r.getMessage() for r in records)
        assert exporter.force_flush() is True

    def test_metric_recorder_immutability_and_error_resilience(self) -> None:
        client = _FakeMonitoringClient()
        provider = _TelemetryProvider(
            project_id="my-project",
            client_uid="uid-1",
            application_name="app",
            client_region="us-central1",
            compute_platform="gke",
            connector_version="1.0.0",
            monitoring_client=client,
            export_interval_millis=60_000,
        )
        rec_unknown = provider.create_metric_recorder(
            project_id="my-project",
            region="us-east1",
            instance_name="inst-1",
            database_engine_type=UNKNOWN_VALUE,
        )
        # Resource labels are immutable
        with pytest.raises(TypeError):
            rec_unknown._resource_labels["database_engine_type"] = "postgresql"  # type: ignore[index]

        assert rec_unknown.with_database_engine("") is rec_unknown
        assert rec_unknown.with_database_engine(UNKNOWN_VALUE) is rec_unknown

        rec_pg = rec_unknown.with_database_engine("postgresql")
        assert rec_pg is not rec_unknown
        assert rec_unknown.database_engine == UNKNOWN_VALUE
        assert rec_pg.database_engine == "postgresql"
        assert rec_pg.with_database_engine("postgresql") is rec_pg
        assert rec_pg._instruments is rec_unknown._instruments

        # Open on unknown, open on pg, close on unknown -> unknown=0, pg=1 (no -1!)
        attrs = MetricAttributes(ip_type=IPTypes.SQL_DATA)
        rec_unknown.record_open_connection(attrs)
        rec_pg.record_open_connection(MetricAttributes(ip_type=IPTypes.PUBLIC))
        rec_unknown.record_closed_connection(attrs)

        assert provider.shutdown(timeout_millis=2000) is True
        # Idempotent second shutdown
        assert provider.shutdown(timeout_millis=2000) is True

        open_gauge_by_engine = {}
        for req, _ in client.requests:
            for ts in req.time_series:
                if ts.metric.type.endswith("/open_connections"):
                    eng = ts.resource.labels["database_engine_type"]
                    open_gauge_by_engine[eng] = ts.points[0].value.int64_value
        assert open_gauge_by_engine == {"unknown": 0, "postgresql": 1}

        # Error resilience in all 6 record_* methods
        broken_inst = MagicMock()
        broken_inst.add.side_effect = RuntimeError("broken")
        broken_inst.record.side_effect = RuntimeError("broken")
        broken_instruments = telemetry._Instruments(
            open_connection_count=broken_inst,
            connect_latencies=broken_inst,
            open_connections=broken_inst,
            closed_connection_count=broken_inst,
            connection_durations=broken_inst,
        )
        broken_rec = telemetry._MetricRecorder(
            instruments=broken_instruments,
            project_id="p",
            region="r",
            instance_name="i",
            client_uid="u",
            application_name="",
            client_region="unknown",
            compute_platform="unknown",
            connector_version="1.0",
        )
        with _captured_logs("google.cloud.sql.connector.telemetry") as records:
            broken_rec.record_open_connection(attrs)
            broken_rec.record_closed_connection(attrs)
            broken_rec.record_closed_connection_count(attrs)
            broken_rec.record_connect_latencies(attrs, 1.0)
            broken_rec.record_connection_duration(attrs, 1.0)
            broken_rec.record_open_connection_count(attrs)
        # Only logs once per recorder
        err_logs = [r for r in records if "built-in metrics error" in r.getMessage()]
        assert len(err_logs) == 1

    def test_provider_init_failure_shutdown_error_and_atexit(self) -> None:
        # Provider init failure falls back to NullTelemetryProvider
        with patch(
            "opentelemetry.sdk.metrics.MeterProvider",
            side_effect=RuntimeError("otel broken"),
        ):
            p = new_telemetry_provider(
                enabled=True,
                project_id="p",
                client_uid="u",
                application_name="",
                client_region="unknown",
                compute_platform="unknown",
                connector_version="1.0",
                monitoring_client=_FakeMonitoringClient(),
            )
            assert isinstance(p, NullTelemetryProvider)

        # Provider init failure after MeterProvider constructed (e.g. get_meter fails)
        fake_mp = MagicMock()
        fake_mp.get_meter.side_effect = RuntimeError("meter broken")
        fake_mp.shutdown.side_effect = RuntimeError("cleanup broken")
        with (
            patch("opentelemetry.sdk.metrics.MeterProvider", return_value=fake_mp),
            pytest.raises(RuntimeError, match="meter broken"),
        ):
            _TelemetryProvider(
                project_id="p",
                client_uid="u",
                application_name="",
                client_region="unknown",
                compute_platform="unknown",
                connector_version="1.0",
                monitoring_client=_FakeMonitoringClient(),
            )
        fake_mp.shutdown.assert_called_once()

        # Provider shutdown exception is swallowed and atexit handler works
        provider = _TelemetryProvider(
            project_id="p",
            client_uid="u",
            application_name="",
            client_region="unknown",
            compute_platform="unknown",
            connector_version="1.0",
            monitoring_client=_FakeMonitoringClient(),
        )
        atexit_cb = provider._atexit_handler
        assert atexit_cb is not None
        provider._provider.shutdown = MagicMock(side_effect=RuntimeError("shutdown fail"))  # type: ignore[method-assign]
        atexit_cb()
        assert provider._shut_down is True

    def test_close_monitoring_client_variants(self) -> None:
        # 1. Closes transport.close()
        c_transport = _FakeMonitoringClient()
        telemetry._close_monitoring_client(c_transport)
        assert c_transport.transport.closed is True

        # 2. Falls back to client.close() when no transport
        class _ClientWithClose:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        c_close = _ClientWithClose()
        telemetry._close_monitoring_client(c_close)
        assert c_close.closed is True

        # 3. Swallows close error
        bad = MagicMock()
        bad.transport.close.side_effect = RuntimeError("close failed")
        telemetry._close_monitoring_client(bad)

    @pytest.mark.asyncio
    async def test_telemetry_mixin_lifecycle_races_and_shutdown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Harness(telemetry._TelemetryMixin):
            def __init__(self, **kwargs: Any) -> None:
                self._closed = False
                self._init_telemetry(**kwargs)

        created_clients: list[tuple[_FakeMonitoringClient, dict[str, Any]]] = []

        def _fake_client_ctor(**kwargs: Any) -> _FakeMonitoringClient:
            c = _FakeMonitoringClient()
            created_clients.append((c, kwargs))
            return c

        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            _fake_client_ctor,
            raising=False,
        )
        monkeypatch.setattr(
            telemetry,
            "_query_metadata",
            lambda url: (
                "projects/1/zones/us-central1-a"
                if url == telemetry._METADATA_ZONE_URL
                else "gce-sa@proj.iam"
            ),
        )
        fake_adc_creds = SimpleNamespace(service_account_email="default")
        monkeypatch.setattr(
            telemetry.google.auth,
            "default",
            lambda scopes=None: (fake_adc_creds, "adc-proj"),
        )

        # 1. Full start with ADC + custom user_agent preserving connector prefix
        h = _Harness(
            enable_builtin_metrics=True,
            application_name="orders",
            compute_platform=None,
            credentials=None,
            used_adc=True,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project="qp-1",
            user_agent="my-app/2.0",
        )
        h._ensure_telemetry_started()
        # Calling again is a no-op
        h._ensure_telemetry_started()
        assert len(created_clients) == 1
        client_obj, ctor_kwargs = created_clients[0]
        assert ctor_kwargs["client_options"].quota_project_id is None
        assert ctor_kwargs["client_info"].user_agent.startswith(
            "cloud-sql-python-connector/"
        )
        assert ctor_kwargs["client_info"].user_agent.endswith(" my-app/2.0")
        assert h._client_region == "us-central1"
        assert h._metrics_principal == "gce-sa@proj.iam"

        # 2. Recorder creation, cache hit, second instance reusing single provider, and immutable upgrade
        rec1 = h._metric_recorder("p1", "us-central1", "inst1")
        rec1_again = h._metric_recorder("p1", "us-central1", "inst1")
        assert rec1 is rec1_again
        rec_other = h._metric_recorder("p2", "us-central1", "inst2")
        assert rec_other is not rec1
        rec2 = h._metric_recorder("p1", "us-central1", "inst1", "postgresql")
        assert rec2 is not rec1
        assert rec1.database_engine == UNKNOWN_VALUE
        assert rec2.database_engine == "postgresql"
        assert h._metric_recorder("p1", "us-central1", "inst1") is rec2
        rec2.record_open_connection_count(MetricAttributes())

        # 2b. Calling _get_telemetry_provider directly before _ensure_telemetry_started
        h_lazy = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=SimpleNamespace(service_account_email="sa@x"),
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        prov_lazy = h_lazy._get_telemetry_provider()
        assert isinstance(prov_lazy, _TelemetryProvider)
        assert prov_lazy._atexit_finalizer is not None
        assert prov_lazy._atexit_finalizer.atexit is False
        await h_lazy._shutdown_telemetry()

        # 2c. Exception during metadata lookup after client created closes client cleanly
        leaked_client = _FakeMonitoringClient()
        with (
            patch(
                "google.cloud.monitoring_v3.MetricServiceClient",
                return_value=leaked_client,
            ),
            patch.object(
                telemetry, "_query_metadata", side_effect=RuntimeError("meta fail")
            ),
        ):
            h_err = _Harness(
                enable_builtin_metrics=True,
                application_name="",
                compute_platform=None,
                credentials=SimpleNamespace(service_account_email="sa@x"),
                used_adc=False,
                universe_domain="googleapis.com",
                sqladmin_api_endpoint=None,
                quota_project=None,
                user_agent=None,
            )
            h_err._ensure_telemetry_started()
            assert leaked_client.transport.closed is True
            assert h_err._monitoring_client is None

        # 3. Shutdown flushes and closes client.transport.close()
        await h._shutdown_telemetry()
        assert client_obj.transport.closed is True
        assert client_obj.metadata_calls == [(("x-goog-user-project", "qp-1"),)]

        # 4. Calls after shutdown return Null objects and never restart
        h._ensure_telemetry_started()
        assert isinstance(h._get_telemetry_provider(), NullTelemetryProvider)
        assert isinstance(h._metric_recorder("p1", "us-central1", "inst1"), NullMetricRecorder)

        # 5. Disabled harness returns NullMetricRecorder immediately
        h_off = _Harness(
            enable_builtin_metrics=False,
            application_name="",
            compute_platform=None,
            credentials=None,
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        assert isinstance(h_off._metric_recorder("p1", "r", "i"), NullMetricRecorder)
        assert h_off._build_metric_credentials() is None

        # 6. Concurrent _ensure_telemetry_started + close-during-init race
        init_entered = threading.Event()
        allow_finish = threading.Event()
        race_client = _FakeMonitoringClient()

        def _slow_ctor(**kwargs: Any) -> _FakeMonitoringClient:
            init_entered.set()
            allow_finish.wait(timeout=2.0)
            return race_client

        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            _slow_ctor,
            raising=False,
        )
        h_race = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=SimpleNamespace(service_account_email="sa@x"),
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        t1 = threading.Thread(target=h_race._ensure_telemetry_started)
        t2 = threading.Thread(target=h_race._ensure_telemetry_started)
        t1.start()
        assert init_entered.wait(timeout=2.0)
        # While initialization is in flight, _get_telemetry_provider fails open without blocking
        assert isinstance(h_race._get_telemetry_provider(), NullTelemetryProvider)
        assert isinstance(h_race._metric_recorder("p1", "r", "i"), NullMetricRecorder)
        t2.start()
        await asyncio.sleep(0.05)
        await h_race._shutdown_telemetry()
        allow_finish.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        # Client created during shutdown must be closed immediately and not leaked
        assert race_client.transport.closed is True
        assert h_race._monitoring_client is None

        # 7. _shutdown_telemetry: client closes AFTER provider.shutdown() completes,
        #    never before final flush, including on timeout, error, or no-provider paths
        h_sd = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=SimpleNamespace(service_account_email="sa@x"),
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        # In-flight False -> provider.shutdown() runs to completion, then client closes
        c_inflight = _FakeMonitoringClient()
        p_inflight = MagicMock()
        p_inflight.shutdown.return_value = False
        h_sd._monitoring_client = c_inflight
        h_sd._telemetry_provider = p_inflight
        await h_sd._shutdown_telemetry()
        p_inflight.shutdown.assert_called_once()
        assert c_inflight.transport.closed is True

        # No provider, only client -> closes client directly
        c_only = _FakeMonitoringClient()
        h_sd._telemetry_closed = False
        h_sd._monitoring_client = c_only
        h_sd._telemetry_provider = None
        await h_sd._shutdown_telemetry()
        assert c_only.transport.closed is True

        # Provider raising exception during shutdown -> still closes client
        c_err = _FakeMonitoringClient()
        p_err = MagicMock()
        p_err.shutdown.side_effect = RuntimeError("provider fail")
        h_sd._telemetry_closed = False
        h_sd._monitoring_client = c_err
        h_sd._telemetry_provider = p_err
        await h_sd._shutdown_telemetry()
        assert c_err.transport.closed is True

        # Periodic export in flight + shutdown timeout: final flush still runs on an
        # open client, and client closes ONLY AFTER provider.shutdown() returns
        periodic_started = threading.Event()
        allow_periodic_done = threading.Event()
        saw_closed_during_write: list[bool] = []

        class _OrderedFlushClient(_FakeMonitoringClient):
            def create_service_time_series(
                self, request: Any, timeout: float | None = None, metadata: Any = None
            ) -> None:
                saw_closed_during_write.append(self.transport.closed)
                if not periodic_started.is_set():
                    periodic_started.set()
                    allow_periodic_done.wait(timeout=2.0)
                super().create_service_time_series(request, timeout, metadata)

        c_timeout = _OrderedFlushClient()
        real_slow_prov = _TelemetryProvider(
            project_id="p1",
            client_uid="u",
            application_name="",
            client_region="unknown",
            compute_platform="gke",
            connector_version="1.0",
            monitoring_client=c_timeout,
            export_interval_millis=60_000,
        )
        rec_slow = real_slow_prov.create_metric_recorder("p1", "r", "i")
        rec_slow.record_open_connection_count(MetricAttributes())

        # Start an in-flight collect/export concurrently before shutdown
        periodic_thread = threading.Thread(target=real_slow_prov._provider.force_flush)
        periodic_thread.start()
        assert periodic_started.wait(timeout=2.0)
        # Record another metric that must be flushed by provider.shutdown()'s final collect
        rec_slow.record_open_connection_count(MetricAttributes())

        h_sd._telemetry_closed = False
        h_sd._monitoring_client = c_timeout
        h_sd._telemetry_provider = real_slow_prov
        monkeypatch.setattr(telemetry, "TELEMETRY_SHUTDOWN_TIMEOUT_S", 0.05)
        await h_sd._shutdown_telemetry()
        # Client must remain open while periodic export & final flush are still running
        assert c_timeout.transport.closed is False
        allow_periodic_done.set()
        periodic_thread.join(timeout=2.0)
        # Once provider.shutdown() completes, client closes automatically
        deadline = time.monotonic() + 2.0
        while not c_timeout.transport.closed and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert c_timeout.transport.closed is True
        # Both the in-flight write and final shutdown flush ran on an open client
        assert len(saw_closed_during_write) >= 2
        assert all(was_closed is False for was_closed in saw_closed_during_write)

        # 8. Double-checked lock & pending-future paths in _get_telemetry_provider / _metric_recorder
        h_dcl = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=SimpleNamespace(service_account_email="sa@x"),
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        # Queued (not-yet-started) _telemetry_start_future must NOT block on event loop
        ensure_called = False

        def _should_not_run() -> None:
            nonlocal ensure_called
            ensure_called = True

        h_dcl._ensure_telemetry_started = _should_not_run  # type: ignore[method-assign]
        pending_fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        h_dcl._telemetry_start_future = pending_fut
        assert h_dcl._telemetry_starting is False
        assert h_dcl._telemetry_started is False
        assert isinstance(h_dcl._get_telemetry_provider(), NullTelemetryProvider)
        assert isinstance(h_dcl._metric_recorder("p1", "r", "i"), NullMetricRecorder)
        assert ensure_called is False
        pending_fut.set_result(None)

        # Close happens during _ensure_telemetry_started -> NullTelemetryProvider
        h_dcl._ensure_telemetry_started = lambda: setattr(h_dcl, "_telemetry_closed", True)  # type: ignore[method-assign]
        assert isinstance(h_dcl._get_telemetry_provider(), NullTelemetryProvider)

        # Provider populated concurrently during _ensure_telemetry_started -> returns existing
        h_dcl._telemetry_closed = False
        pre_provider = NullTelemetryProvider()
        h_dcl._ensure_telemetry_started = lambda: setattr(  # type: ignore[method-assign]
            h_dcl, "_telemetry_provider", pre_provider
        )
        assert h_dcl._get_telemetry_provider() is pre_provider

        # Close happens during _get_telemetry_provider inside _metric_recorder
        real_prov = _TelemetryProvider(
            project_id="p1",
            client_uid="u",
            application_name="",
            client_region="unknown",
            compute_platform="gke",
            connector_version="1.0",
            monitoring_client=_FakeMonitoringClient(),
        )
        h_dcl._get_telemetry_provider = lambda: (  # type: ignore[method-assign]
            setattr(h_dcl, "_telemetry_closed", True) or real_prov
        )
        assert isinstance(h_dcl._metric_recorder("p1", "r", "i"), NullMetricRecorder)

        # Recorder populated concurrently with 'unknown' during _get_telemetry_provider -> upgraded
        h_dcl._telemetry_closed = False
        unknown_rec = real_prov.create_metric_recorder("p1", "r", "i", UNKNOWN_VALUE)

        def _populate_recorder() -> Any:
            h_dcl._metric_recorders[("p1", "r", "i")] = unknown_rec
            return real_prov

        h_dcl._get_telemetry_provider = _populate_recorder  # type: ignore[method-assign]
        upgraded = h_dcl._metric_recorder("p1", "r", "i", "postgresql")
        assert upgraded is not unknown_rec
        assert upgraded.database_engine == "postgresql"
        real_prov.shutdown(timeout_millis=1000)

    def test_quota_project_strips_local_adc_and_leaves_wif_untouched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Harness(telemetry._TelemetryMixin):
            def __init__(self, **kwargs: Any) -> None:
                self._closed = False
                self._init_telemetry(**kwargs)

        passed_creds: list[Any] = []

        def _fake_client_ctor(**kwargs: Any) -> _FakeMonitoringClient:
            passed_creds.append(kwargs["credentials"])
            return _FakeMonitoringClient()

        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            _fake_client_ctor,
            raising=False,
        )
        monkeypatch.setattr(telemetry, "_query_metadata", lambda _url: None)

        # 1. Local ADC creds WITH quota_project_id -> with_quota_project(None) called
        stripped_creds = SimpleNamespace(
            quota_project_id=None, service_account_email="sa@local"
        )
        local_creds = MagicMock()
        local_creds.quota_project_id = "local-adc-proj"
        local_creds.with_quota_project.return_value = stripped_creds

        monkeypatch.setattr(
            telemetry.google.auth,
            "default",
            lambda scopes=None: (local_creds, "local-adc-proj"),
        )
        h_local = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=None,
            used_adc=True,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project="explicit-qp",
            user_agent=None,
        )
        h_local._ensure_telemetry_started()
        local_creds.with_quota_project.assert_called_once_with(None)
        assert passed_creds[-1] is stripped_creds

        # 2. WIF creds with quota_project_id=None -> with_quota_project NOT called
        wif_creds = MagicMock()
        wif_creds.quota_project_id = None
        wif_creds.service_account_email = None
        monkeypatch.setattr(
            telemetry.google.auth,
            "default",
            lambda scopes=None: (wif_creds, None),
        )
        h_wif = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=None,
            used_adc=True,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project="explicit-qp",
            user_agent=None,
        )
        h_wif._ensure_telemetry_started()
        wif_creds.with_quota_project.assert_not_called()
        assert passed_creds[-1] is wif_creds

    def test_ensure_telemetry_started_unblocks_waiters_on_base_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Harness(telemetry._TelemetryMixin):
            def __init__(self, **kwargs: Any) -> None:
                self._closed = False
                self._init_telemetry(**kwargs)

        entered = threading.Event()
        release = threading.Event()
        created_client = _FakeMonitoringClient()

        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            lambda **_kw: created_client,
            raising=False,
        )

        def _boom_metadata(_url: str) -> str | None:
            entered.set()
            release.wait(timeout=2.0)
            raise KeyboardInterrupt("simulated base exception")

        monkeypatch.setattr(telemetry, "_query_metadata", _boom_metadata)
        h = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform=None,
            credentials=SimpleNamespace(service_account_email="sa@x"),
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )

        caught: list[BaseException] = []

        def _worker() -> None:
            try:
                h._ensure_telemetry_started()
            except BaseException as exc:  # noqa: BLE001
                caught.append(exc)

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=h._ensure_telemetry_started)
        t1.start()
        assert entered.wait(timeout=2.0)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not t1.is_alive()
        assert not t2.is_alive()
        assert len(caught) == 1
        assert isinstance(caught[0], KeyboardInterrupt)
        assert h._telemetry_starting is False
        assert h._telemetry_start_event is None
        assert created_client.transport.closed is True

        # Retry after BaseException allocates a fresh event and succeeds cleanly
        retry_client = _FakeMonitoringClient()
        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            lambda **_kw: retry_client,
            raising=False,
        )
        monkeypatch.setattr(telemetry, "_query_metadata", lambda _url: None)
        h._ensure_telemetry_started()
        assert h._telemetry_started is True
        assert h._monitoring_client is retry_client
        telemetry._close_monitoring_client(retry_client)

    def test_classify_dial_error_ignores_implicit_stdlib_context(self) -> None:
        # OSError raised inside an `except KeyError:` block has KeyError as
        # implicit __context__, NOT __cause__ -> must NOT be classified as user_error.
        try:
            try:
                raise KeyError("internal cache miss")
            except KeyError:
                raise OSError("network reset")
        except OSError as implicit_err:
            assert classify_dial_error(implicit_err) == (
                UNKNOWN_VALUE,
                STATUS_UNKNOWN_ERROR,
            )

        # Explicit `__cause__` (`from KeyError(...)`) IS classified as user_error.
        try:
            try:
                raise KeyError("bad config")
            except KeyError as k_err:
                raise OSError("wrapped") from k_err
        except OSError as explicit_err:
            assert classify_dial_error(explicit_err) == (
                PART_CLIENT_TO_PROXY,
                STATUS_USER_ERROR,
            )

    def test_telemetry_provider_gc_unregisters_atexit_handler(self) -> None:
        unregistered: list[Any] = []
        with patch.object(
            telemetry.atexit,
            "unregister",
            side_effect=lambda fn: unregistered.append(fn),
        ):
            provider = _TelemetryProvider(
                project_id="p-gc",
                client_uid="u-gc",
                application_name="",
                client_region="unknown",
                compute_platform="gke",
                connector_version="1.0",
                monitoring_client=_FakeMonitoringClient(),
                export_interval_millis=60_000,
            )
            handler = provider._atexit_handler
            # Shut down the OTel periodic reader thread directly so the provider
            # object itself is unpinned by its background thread, without calling
            # provider.shutdown().
            provider._provider.shutdown(timeout_millis=1000)
            del provider
            gc.collect()
        assert handler in unregistered

    def test_grpc_absent_guard_and_sec_sanitization_and_universe_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. All grpc helpers degrade cleanly when grpc is None
        with patch.object(telemetry, "grpc", None):
            assert telemetry._extract_grpc_code(RuntimeError("x")) is None
            assert telemetry._is_canceled_export(RuntimeError("x")) is False
            assert telemetry._is_permanent_export_error(RuntimeError("x")) is False
            assert telemetry._is_insufficient_scope_error(RuntimeError("x")) is False
            assert classify_dial_error(RuntimeError("x")) == (
                UNKNOWN_VALUE,
                STATUS_UNKNOWN_ERROR,
            )

        # 2. SEC-08 ANSI and CRLF sanitization in logs & remediation hints
        dirty_err = gapi_exceptions.PermissionDenied(
            "bad\r\n\x1b[31merror\x1b[0m\x07"
        )
        hint = telemetry._remediation_hint(
            dirty_err, "proj\r\n1", "sa@\x1b[32mproj\x1b[0m"
        )
        assert "\r" not in hint
        assert "\n" not in hint
        assert "\x1b" not in hint
        assert "proj 1" in hint
        assert "sa@proj" in hint

        # 3. SEC-03 unscoped caller creds scoped via with_scopes_if_required
        #    and SEC-10 credential universe mismatch refuses client creation
        class _Harness(telemetry._TelemetryMixin):
            def __init__(self, **kwargs: Any) -> None:
                self._closed = False
                self._init_telemetry(**kwargs)

        ctor_calls: list[Any] = []
        monkeypatch.setattr(
            "google.cloud.monitoring_v3.MetricServiceClient",
            lambda **kw: (ctor_calls.append(kw), _FakeMonitoringClient())[1],
            raising=False,
        )
        monkeypatch.setattr(telemetry, "_query_metadata", lambda _url: None)

        # Unscoped caller credentials -> wrapped with MONITORING_WRITE_SCOPE
        from google.auth.credentials import Scoped

        class _UnscopedCreds(Scoped):
            def __init__(self, universe_domain: str = "googleapis.com") -> None:
                super().__init__()
                self._scopes = None
                self._universe_domain = universe_domain
                self.scoped_with: Any = None

            @property
            def requires_scopes(self) -> bool:
                return True

            @property
            def universe_domain(self) -> str:
                return self._universe_domain

            def with_scopes(self, scopes: Any, default_scopes: Any = None) -> Any:
                self.scoped_with = list(scopes)
                return SimpleNamespace(
                    universe_domain=self._universe_domain,
                    service_account_email="sa@scoped",
                )

            def refresh(self, request: Any) -> None:
                pass

        unscoped = _UnscopedCreds()
        h_scoped = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=unscoped,
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        h_scoped._ensure_telemetry_started()
        assert unscoped.scoped_with == [MONITORING_WRITE_SCOPE]
        assert len(ctor_calls) == 1

        # Mismatched credential universe -> refuses MetricServiceClient creation
        mismatch_creds = SimpleNamespace(
            universe_domain="other-universe.example",
            service_account_email="sa@other",
        )
        h_mismatch = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform="gke",
            credentials=mismatch_creds,
            used_adc=False,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        h_mismatch._ensure_telemetry_started()
        assert len(ctor_calls) == 1  # No new MetricServiceClient created
        assert h_mismatch._monitoring_client is None

        # 4. Off-GCP startup probes _METADATA_ZONE_URL at most once (no second probe)
        probed_urls: list[str] = []

        def _record_probe(url: str) -> str | None:
            probed_urls.append(url)
            return None

        monkeypatch.setattr(telemetry, "_query_metadata", _record_probe)
        h_off_gcp = _Harness(
            enable_builtin_metrics=True,
            application_name="",
            compute_platform=None,
            credentials=SimpleNamespace(service_account_email="default"),
            used_adc=True,
            universe_domain="googleapis.com",
            sqladmin_api_endpoint=None,
            quota_project=None,
            user_agent=None,
        )
        monkeypatch.setattr(
            telemetry.google.auth,
            "default",
            lambda scopes=None: (
                SimpleNamespace(service_account_email="default"),
                None,
            ),
        )
        h_off_gcp._ensure_telemetry_started()
        assert probed_urls == [telemetry._METADATA_ZONE_URL]
        assert h_off_gcp._client_region == UNKNOWN_VALUE
        assert h_off_gcp._compute_platform == UNKNOWN_VALUE

    @pytest.mark.asyncio
    async def test_shutdown_telemetry_shields_executor_future_and_closes_on_schedule_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Timeout on wait_for must NOT cancel the underlying executor future
        #    so queued shutdown still finishes and closes the Monitoring client.
        loop = asyncio.get_running_loop()
        pending_fn: list[Callable[[], Any]] = []
        scheduled_futs: list[asyncio.Future[Any]] = []

        def _fake_run_in_executor(_executor: Any, fn: Callable[[], Any]) -> asyncio.Future[Any]:
            fut: asyncio.Future[Any] = loop.create_future()
            pending_fn.append(fn)
            scheduled_futs.append(fut)
            return fut

        closed_clients: list[Any] = []
        shutdown_calls: list[str] = []

        class _FakeProvider:
            def shutdown(self) -> bool:
                shutdown_calls.append("shutdown")
                return True

        fake_client = SimpleNamespace(
            transport=SimpleNamespace(close=lambda: closed_clients.append("closed"))
        )

        class _Harness(telemetry._TelemetryMixin):
            def __init__(self) -> None:
                self._telemetry_lock = threading.Lock()
                self._telemetry_closed = False
                self._telemetry_provider: Any = _FakeProvider()
                self._metric_recorders: dict[Any, Any] = {}
                self._monitoring_client: Any = fake_client

        h = _Harness()
        monkeypatch.setattr(telemetry, "TELEMETRY_SHUTDOWN_TIMEOUT_S", 0.01)
        monkeypatch.setattr(loop, "run_in_executor", _fake_run_in_executor)

        await h._shutdown_telemetry()
        assert len(scheduled_futs) == 1
        assert not scheduled_futs[0].cancelled()
        # Simulate worker picking up the shielded task after close_async timed out.
        res = pending_fn[0]()
        scheduled_futs[0].set_result(res)
        assert shutdown_calls == ["shutdown"]
        assert closed_clients == ["closed"]

        # 2. If run_in_executor itself raises, client is still closed cleanly.
        closed_on_err: list[str] = []
        h_err = _Harness()
        h_err._monitoring_client = SimpleNamespace(
            transport=SimpleNamespace(close=lambda: closed_on_err.append("closed"))
        )

        def _failing_run_in_executor(_executor: Any, _fn: Callable[[], Any]) -> Any:
            raise RuntimeError("executor already shut down")

        monkeypatch.setattr(loop, "run_in_executor", _failing_run_in_executor)
        await h_err._shutdown_telemetry()
        assert closed_on_err == ["closed"]
