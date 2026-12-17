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

from collections.abc import Iterator
from contextlib import contextmanager
import gc
import logging
import math
import time
from typing import Any
from unittest.mock import MagicMock

import aiohttp
from aiohttp import RequestInfo
from google.api import metric_pb2
from google.api_core import exceptions as gapi_exceptions
from google.auth.exceptions import GoogleAuthError
import grpc
import pytest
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


class _FakeMonitoringClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.requests: list[Any] = []
        self.error = error
        self.closed = False

    def common_project_path(self, project: str) -> str:
        return f"projects/{project}"

    def create_service_time_series(self, request: Any, timeout: float | None = None) -> None:
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        self.closed = True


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
        assert not client.closed  # Shared client is never closed by provider.shutdown()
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
        assert "monitoring.googleapis.com" in hint_disabled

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
        assert exporter._backoff_s == 0.0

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

    def test_gc_finalizer_fires_once(self) -> None:
        raw = MagicMock()
        closed_calls = 0

        def on_close() -> None:
            nonlocal closed_calls
            closed_calls += 1

        sock = InstrumentedSocket(raw, on_close)
        del sock
        gc.collect()
        assert closed_calls == 1
