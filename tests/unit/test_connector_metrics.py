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
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

from google.auth.credentials import Credentials
import grpc
import pytest

from google.cloud.sql.connector import ComputePlatform
from google.cloud.sql.connector import Connector
from google.cloud.sql.connector import create_async_connector
from google.cloud.sql.connector import IPTypes
from google.cloud.sql.connector.client import CloudSQLClient
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.exceptions import ResourceExhaustedError
from google.cloud.sql.connector.sqldata_client import SqlDataSocket
from google.cloud.sql.connector.telemetry import MetricAttributes
from google.cloud.sql.connector.telemetry import STATUS_API_CALL_FAILED
from google.cloud.sql.connector.telemetry import STATUS_RESOURCE_EXHAUSTED
from google.cloud.sql.connector.telemetry import STATUS_USER_ERROR


class _CountingRecorder:
    def __init__(self) -> None:
        self.engine = "unknown"
        self.open_connections = 0
        self.open_count: list[MetricAttributes] = []
        self.closed_count: list[MetricAttributes] = []
        self.latencies: list[tuple[MetricAttributes, float]] = []
        self.durations: list[tuple[MetricAttributes, float]] = []

    def set_database_engine(self, engine: str) -> None:
        self.engine = engine

    def record_open_connection(self, attrs: MetricAttributes) -> None:
        self.open_connections += 1

    def record_closed_connection(self, attrs: MetricAttributes) -> None:
        self.open_connections -= 1

    def record_closed_connection_count(self, attrs: MetricAttributes) -> None:
        self.closed_count.append(attrs)

    def record_connect_latencies(
        self, attrs: MetricAttributes, latency_ms: float
    ) -> None:
        self.latencies.append((attrs, latency_ms))

    def record_connection_duration(
        self, attrs: MetricAttributes, duration_s: float
    ) -> None:
        self.durations.append((attrs, duration_s))

    def record_open_connection_count(self, attrs: MetricAttributes) -> None:
        self.open_count.append(attrs)


class _FakeAsyncpgConn:
    def __init__(self) -> None:
        self._listeners: list[Callable[[Any], None]] = []

    def add_termination_listener(self, cb: Callable[[Any], None]) -> None:
        self._listeners.append(cb)

    def terminate(self) -> None:
        for cb in list(self._listeners):
            cb(self)


class _FakeRpcError(grpc.RpcError):
    def __init__(self, code: grpc.StatusCode, details: str = "err") -> None:
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self) -> grpc.StatusCode:
        return self._code

    def details(self) -> str:
        return self._details


def test_default_metrics_gating(fake_credentials: Credentials) -> None:
    # Default universe + default endpoint -> enabled by default.
    c_default = Connector(credentials=fake_credentials)
    assert c_default._enable_builtin_metrics is True
    c_default.close()

    # Explicit opt-out.
    c_off = Connector(credentials=fake_credentials, enable_builtin_metrics=False)
    assert c_off._enable_builtin_metrics is False
    c_off.close()

    # Custom non-googleapis.com endpoint -> off by default unless explicitly enabled.
    c_custom = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://custom.internal.example",
    )
    assert c_custom._enable_builtin_metrics is False
    c_custom.close()

    c_custom_on = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://custom.internal.example",
        enable_builtin_metrics=True,
    )
    assert c_custom_on._enable_builtin_metrics is True
    c_custom_on.close()

    # Custom googleapis.com endpoint -> still enabled by default (matches Go PR #1291).
    c_gapi = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://staging-sqladmin.sandbox.googleapis.com",
    )
    assert c_gapi._enable_builtin_metrics is True
    c_gapi.close()

    # Non-default universe -> off by default unless explicitly enabled.
    fake_credentials._universe_domain = "example-universe.com"  # type: ignore[attr-defined]
    c_tpc = Connector(
        credentials=fake_credentials,
        universe_domain="example-universe.com",
    )
    assert c_tpc._enable_builtin_metrics is False
    c_tpc.close()

    c_tpc_on = Connector(
        credentials=fake_credentials,
        universe_domain="example-universe.com",
        enable_builtin_metrics=True,
    )
    assert c_tpc_on._enable_builtin_metrics is True
    c_tpc_on.close()


def test_compute_platform_validation_and_application_name(
    fake_credentials: Credentials,
) -> None:
    c = Connector(
        credentials=fake_credentials,
        application_name="orders-svc",
        compute_platform=ComputePlatform.CLOUD_RUN,
    )
    assert c._application_name == "orders-svc"
    assert c._configured_compute_platform == "cloud_run"
    c.close()

    with pytest.raises(ValueError, match="Incorrect value for compute_platform"):
        Connector(credentials=fake_credentials, compute_platform="invalid_platform")


@pytest.mark.asyncio
async def test_asyncpg_open_and_idempotent_close_metrics(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()
    fake_conn = _FakeAsyncpgConn()
    async with await create_async_connector(
        credentials=fake_credentials,
        application_name="billing",
        compute_platform="gke",
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        with patch("google.cloud.sql.connector.asyncpg.connect") as mock_connect:
            mock_connect.return_value = fake_conn
            conn = await connector.connect_async(
                connect_string,
                "asyncpg",
                user="u",
                password="p",
                db="d",
            )
            assert conn is fake_conn
            assert rec.engine == "postgresql"
            assert rec.open_connections == 1
            assert len(rec.open_count) == 1
            assert rec.open_count[0].attempt_status == "success"
            assert rec.open_count[0].connection_part == ""
            assert len(rec.latencies) == 1

            # Trigger termination twice -> close metrics recorded once.
            fake_conn.terminate()
            fake_conn.terminate()
            assert rec.open_connections == 0
            assert len(rec.closed_count) == 1
            assert len(rec.durations) == 1


@pytest.mark.asyncio
async def test_sync_driver_wraps_socket_and_records_close(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()
    captured_sock: list[Any] = []

    def fake_pg8000_connect(ip: str, sock: Any, **kwargs: Any) -> Any:
        captured_sock.append(sock)
        return MagicMock(sock=sock)

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        fake_raw = MagicMock()
        fake_ssl = MagicMock()
        with (
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch("google.cloud.sql.connector.pg8000.connect", side_effect=fake_pg8000_connect),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx

            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
            assert rec.engine == "postgresql"
            assert rec.open_connections == 1
            assert len(rec.open_count) == 1
            assert len(captured_sock) == 1

            captured_sock[0].close()
            captured_sock[0].close()
            assert rec.open_connections == 0
            assert len(rec.closed_count) == 1
            assert len(rec.durations) == 1


@pytest.mark.asyncio
async def test_incompatible_driver_records_user_error(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        with pytest.raises(IncompatibleDriverError):
            await connector.connect_async(connect_string, "pymysql")
        assert rec.open_connections == 0
        assert len(rec.open_count) == 1
        assert rec.open_count[0].attempt_status == STATUS_USER_ERROR
        assert len(rec.latencies) == 1


@pytest.mark.asyncio
async def test_sql_data_cooldown_and_deferred_error_classification(
    fake_credentials: Credentials,
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()

    def _failing_stream() -> Any:
        raise _FakeRpcError(grpc.StatusCode.INVALID_ARGUMENT, "bad instance")
        yield  # pragma: no cover

    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        # 1. Cooldown active -> records resource_exhausted immediately.
        state = connector._sql_data_conn_state.setdefault(connect_string, MagicMock())
        state.is_cooldown_active.return_value = True
        state.cooldown_until = 9999999999.0
        state.last_err = RuntimeError("busy")
        with pytest.raises(ResourceExhaustedError):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert rec.open_connections == 0
        assert len(rec.open_count) == 1
        assert rec.open_count[0].attempt_status == STATUS_RESOURCE_EXHAUSTED
        assert rec.open_count[0].ip_type == IPTypes.SQL_DATA

        # 2. Deferred gRPC InvalidArgument on first read -> records api_call_failed, not success.
        connector._sql_data_conn_state.clear()
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = (
            lambda *_a, **_kw: _failing_stream()
        )
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=lambda _ip, sock, **_kw: sock.recv(16),
            ),
            pytest.raises(OSError),
        ):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert rec.open_connections == 0
        assert len(rec.open_count) == 2
        assert rec.open_count[1].attempt_status == STATUS_API_CALL_FAILED
        assert rec.open_count[1].ip_type == IPTypes.SQL_DATA


@pytest.mark.asyncio
async def test_sql_data_socket_keeps_type_for_psycopg() -> None:
    """Ensure SqlDataSocket remains a genuine SqlDataSocket instance (needed by psycopg.py)."""
    fake_req_q = MagicMock()
    sock = SqlDataSocket(
        request_queue=fake_req_q,
        response_stream=iter([]),
    )
    try:
        assert isinstance(sock, SqlDataSocket)
    finally:
        sock.close()
