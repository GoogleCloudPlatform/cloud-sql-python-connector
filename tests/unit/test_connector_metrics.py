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
import threading
import time
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from google.auth.credentials import Credentials
import grpc
import pytest

from google.cloud import sqladmin_v1beta4
from google.cloud.sql.connector import ComputePlatform
from google.cloud.sql.connector import Connector
from google.cloud.sql.connector import create_async_connector
from google.cloud.sql.connector import IPTypes
from google.cloud.sql.connector import telemetry
from google.cloud.sql.connector.client import CloudSQLClient
from google.cloud.sql.connector.exceptions import ClosedConnectorError
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.exceptions import ResourceExhaustedError
from google.cloud.sql.connector.postgres_connection import PostgresConnection
from google.cloud.sql.connector.sqldata_client import SqlDataSocket
from google.cloud.sql.connector.telemetry import InstrumentedSocket
from google.cloud.sql.connector.telemetry import MetricAttributes
from google.cloud.sql.connector.telemetry import STATUS_API_CALL_FAILED
from google.cloud.sql.connector.telemetry import STATUS_REFRESH_FAILED_ERROR
from google.cloud.sql.connector.telemetry import STATUS_RESOURCE_EXHAUSTED
from google.cloud.sql.connector.telemetry import STATUS_USER_ERROR
from google.cloud.sql.connector.telemetry import UNKNOWN_VALUE


class _CountingRecorder:
    def __init__(
        self,
        engine: str = "unknown",
        _shared: dict[str, Any] | None = None,
    ) -> None:
        self._engine = engine
        self._shared: dict[str, Any] = (
            _shared
            if _shared is not None
            else {
                "latest_engine": engine,
                "open_connections": 0,
                "open_count": [],
                "closed_count": [],
                "latencies": [],
                "durations": [],
            }
        )

    @property
    def engine(self) -> str:
        return str(self._shared["latest_engine"])

    @property
    def database_engine(self) -> str:
        return self._engine

    @property
    def open_connections(self) -> int:
        return int(self._shared["open_connections"])

    @property
    def open_count(self) -> list[MetricAttributes]:
        return self._shared["open_count"]

    @property
    def closed_count(self) -> list[MetricAttributes]:
        return self._shared["closed_count"]

    @property
    def latencies(self) -> list[tuple[MetricAttributes, float]]:
        return self._shared["latencies"]

    @property
    def durations(self) -> list[tuple[MetricAttributes, float]]:
        return self._shared["durations"]

    def with_database_engine(self, engine: str) -> _CountingRecorder:
        if not engine or engine == "unknown" or engine == self._engine:
            return self
        self._shared["latest_engine"] = engine
        return _CountingRecorder(engine=engine, _shared=self._shared)

    def record_open_connection(self, attrs: MetricAttributes) -> None:
        self._shared["open_connections"] += 1

    def record_closed_connection(self, attrs: MetricAttributes) -> None:
        self._shared["open_connections"] -= 1

    def record_closed_connection_count(self, attrs: MetricAttributes) -> None:
        self._shared["closed_count"].append(attrs)

    def record_connect_latencies(
        self, attrs: MetricAttributes, latency_ms: float
    ) -> None:
        self._shared["latencies"].append((attrs, latency_ms))

    def record_connection_duration(
        self, attrs: MetricAttributes, duration_s: float
    ) -> None:
        self._shared["durations"].append((attrs, duration_s))

    def record_open_connection_count(self, attrs: MetricAttributes) -> None:
        self._shared["open_count"].append(attrs)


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

    # Custom googleapis.com endpoint -> still enabled by default.
    c_gapi = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://us-central1-sqladmin.googleapis.com",
    )
    assert c_gapi._enable_builtin_metrics is True
    c_gapi.close()

    # Custom non-googleapis.com sql_data_endpoint -> off by default.
    c_sd_custom = Connector(
        credentials=fake_credentials,
        sql_data_endpoint="custom-sqldata.internal.example",
    )
    assert c_sd_custom._enable_builtin_metrics is False
    c_sd_custom.close()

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


def test_invalid_compute_platform_does_not_leak_thread(
    fake_credentials: Credentials,
) -> None:
    with (
        patch("google.cloud.sql.connector.connector.Thread") as mock_thread,
        pytest.raises(ValueError, match="Incorrect value for compute_platform"),
    ):
        Connector(credentials=fake_credentials, compute_platform="invalid_platform")
    mock_thread.assert_not_called()


@pytest.mark.asyncio
async def test_connect_async_offloads_telemetry_init_and_handles_close_race(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    loop_thread_id = threading.get_ident()
    init_thread_ids: list[int] = []

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        def _fake_start() -> None:
            init_thread_ids.append(threading.get_ident())
            connector._telemetry_started = True
            connector._closed = True

        connector._ensure_telemetry_started = _fake_start  # type: ignore[method-assign]
        with pytest.raises(ClosedConnectorError):
            await connector.connect_async(
                "test-project:test-region:test-instance", "pg8000"
            )
    assert len(init_thread_ids) == 1
    assert init_thread_ids[0] != loop_thread_id


@pytest.mark.asyncio
async def test_iam_username_formatting_errors_recorded_direct_and_sqldata(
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
        # Direct IP path: missing 'user' kwarg raises KeyError and records user_error
        with pytest.raises(KeyError):
            await connector.connect_async(
                connect_string, "pg8000", enable_iam_auth=True
            )
        assert len(rec.open_count) == 1
        assert rec.open_count[0].attempt_status == STATUS_USER_ERROR
        assert rec.open_count[0].ip_type == IPTypes.PUBLIC

        # SQL Data path: missing 'user' kwarg raises KeyError and records user_error
        with pytest.raises(KeyError):
            await connector.connect_async(
                connect_string,
                "pg8000",
                ip_type=IPTypes.SQL_DATA,
                enable_iam_auth=True,
            )
        assert len(rec.open_count) == 2
        assert rec.open_count[1].attempt_status == STATUS_USER_ERROR
        assert rec.open_count[1].ip_type == IPTypes.SQL_DATA


@pytest.mark.asyncio
async def test_sync_driver_early_close_and_connect_failure_metrics(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()

    def _close_during_connect(_ip: str, sock: Any, **_kw: Any) -> Any:
        # Simulate socket closing BEFORE connector() returns to the event loop
        sock.close()
        sock.close()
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
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=_close_during_connect,
            ),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx

            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
            # Early close must be recorded immediately once open is recorded -> 0 open
            assert rec.open_connections == 0
            assert len(rec.open_count) == 1
            assert len(rec.closed_count) == 1
            assert len(rec.durations) == 1

        # Now simulate driver connect failing -> closes sock without recording open/close
        rec2 = _CountingRecorder()
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec2  # type: ignore[assignment]
        )
        with (
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=RuntimeError("auth failed"),
            ),
            pytest.raises(RuntimeError, match="auth failed"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx

            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert rec2.open_connections == 0
        assert len(rec2.closed_count) == 0
        assert len(rec2.open_count) == 1
        assert rec2.open_count[0].dial_status == "error"


def test_asyncpg_close_hook_already_closed_and_missing_listener() -> None:
    rec = _CountingRecorder()
    attrs = MetricAttributes(ip_type=IPTypes.PUBLIC)

    class _AlreadyClosedConn:
        def add_termination_listener(self, cb: Callable[[Any], None]) -> None:
            self._cb = cb

        def is_closed(self) -> bool:
            return True

    conn = _AlreadyClosedConn()
    rec.record_open_connection(attrs)
    Connector._attach_asyncpg_close_hook(conn, rec, attrs, time.monotonic())  # type: ignore[arg-type]
    assert rec.open_connections == 0
    assert len(rec.closed_count) == 1
    # Calling the registered callback afterwards is a no-op
    conn._cb(conn)
    assert rec.open_connections == 0
    assert len(rec.closed_count) == 1

    # Connection without add_termination_listener is a safe no-op
    Connector._attach_asyncpg_close_hook(object(), rec, attrs, time.monotonic())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sql_data_success_and_terminate_session_metrics(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()

    def _ok_then_terminate_stream() -> Any:
        yield sqladmin_v1beta4.StreamSqlDataResponse(
            data=sqladmin_v1beta4.DataPacket(data=b"hello")
        )
        yield sqladmin_v1beta4.StreamSqlDataResponse(
            terminate_session=sqladmin_v1beta4.TerminateSession()
        )

    captured_socks: list[Any] = []

    def _fake_driver_read(_ip: str, sock: Any, **_kw: Any) -> Any:
        captured_socks.append(sock)
        assert sock.recv(5) == b"hello"
        return MagicMock(sock=sock)

    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = (
            lambda *_a, **_kw: _ok_then_terminate_stream()
        )
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=_fake_driver_read,
            ),
        ):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        await asyncio.sleep(0.05)
        assert rec.open_connections == 1
        captured_socks[0].close()
        assert rec.open_connections == 0
        assert len(rec.closed_count) == 1
        assert len(rec.durations) == 1


@pytest.mark.asyncio
async def test_sql_data_immediate_fallback_direct_tls_metrics(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec_fb = _CountingRecorder()
    fb_socks: list[Any] = []
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec_fb  # type: ignore[assignment]
        )
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = _FakeRpcError(
            grpc.StatusCode.FAILED_PRECONDITION, "not enabled"
        )
        fake_raw = MagicMock()
        fake_ssl = MagicMock()
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=lambda _ip, s, **_kw: (fb_socks.append(s), MagicMock())[1],
            ),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert isinstance(fb_socks[0], InstrumentedSocket)
        assert rec_fb.engine == "postgresql"
        assert rec_fb.open_connections == 1
        assert len(rec_fb.open_count) == 2  # SQL Data failure + direct success
        assert rec_fb.open_count[0].ip_type == IPTypes.SQL_DATA
        assert rec_fb.open_count[0].attempt_status == STATUS_API_CALL_FAILED
        assert rec_fb.open_count[1].ip_type == IPTypes.PUBLIC
        assert rec_fb.open_count[1].attempt_status == "success"
        fb_socks[0].close()
        assert rec_fb.open_connections == 0
        assert len(rec_fb.closed_count) == 1


@pytest.mark.asyncio
async def test_sql_data_fallback_skips_instrumented_socket_when_disabled(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    fb_disabled_socks: list[Any] = []
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
        enable_builtin_metrics=False,
    ) as connector:
        connector._client = fake_client
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = _FakeRpcError(
            grpc.StatusCode.FAILED_PRECONDITION, "not enabled"
        )
        fake_raw = MagicMock()
        fake_ssl = MagicMock()
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=lambda _ip, s, **_kw: (
                    fb_disabled_socks.append(s),
                    MagicMock(),
                )[1],
            ),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert fb_disabled_socks[0] is fake_ssl


@pytest.mark.asyncio
async def test_sql_data_cached_fallback_refresh_and_connect_errors(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    # 1. Cached fallback get_conn_info() failure -> recorded ONCE as refresh_failed_error + unknown IP
    rec_err = _CountingRecorder()
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec_err  # type: ignore[assignment]
        )
        connector._sql_data_fallback_cache.add(connect_string)
        fake_cache = MagicMock()
        fake_cache.connect_info = AsyncMock(side_effect=RuntimeError("admin down"))
        fake_cache.force_refresh = AsyncMock()
        fake_cache.close = AsyncMock()
        with (
            patch.object(connector, "_get_or_create_cache", return_value=fake_cache),
            pytest.raises(RuntimeError, match="admin down"),
        ):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert len(rec_err.open_count) == 1
        assert rec_err.open_count[0].ip_type == UNKNOWN_VALUE
        assert rec_err.open_count[0].attempt_status == STATUS_REFRESH_FAILED_ERROR


@pytest.mark.asyncio
async def test_sql_data_non_fallback_connect_error_and_driver_failure(
    fake_credentials: Credentials,
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec_err2 = _CountingRecorder()
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec_err2  # type: ignore[assignment]
        )
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = _FakeRpcError(
            grpc.StatusCode.UNAVAILABLE, "unavailable"
        )
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            pytest.raises(_FakeRpcError),
        ):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert len(rec_err2.open_count) == 1
        assert rec_err2.open_count[0].ip_type == IPTypes.SQL_DATA
        assert rec_err2.open_count[0].attempt_status == STATUS_API_CALL_FAILED

        # Driver connect error after SqlDataSocket opens -> records SQL Data failure
        fake_grpc_client.transport.stream_sql_data.side_effect = lambda *_a, **_kw: iter(
            []
        )
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=RuntimeError("driver boom"),
            ),
            pytest.raises(RuntimeError, match="driver boom"),
        ):
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="p", db="d"
            )
        assert len(rec_err2.open_count) == 2
        assert rec_err2.open_count[1].ip_type == IPTypes.SQL_DATA


@pytest.mark.asyncio
async def test_close_async_shuts_down_telemetry_after_caches_and_sqldata(
    fake_credentials: Credentials,
) -> None:
    events: list[str] = []
    connector = Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    )
    fake_cache = MagicMock()

    async def _cache_close() -> None:
        events.append("cache")

    fake_cache.close = _cache_close
    connector._cache[("p:r:i", False)] = fake_cache

    fake_sqldata = MagicMock()

    async def _sqldata_close() -> None:
        events.append("sqldata")

    fake_sqldata.close = _sqldata_close
    connector._sqldata_clients.add(fake_sqldata)

    async def _telemetry_close() -> None:
        events.append("telemetry")

    connector._shutdown_telemetry = _telemetry_close  # type: ignore[method-assign]
    await connector.close_async()
    assert events[-1] == "telemetry"
    assert set(events[:-1]) == {"cache", "sqldata"}


@pytest.mark.asyncio
async def test_concurrent_connect_async_coalesces_telemetry_start(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    start_calls = 0
    started_event = threading.Event()
    release_event = threading.Event()

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        def _slow_start() -> None:
            nonlocal start_calls
            start_calls += 1
            started_event.set()
            release_event.wait(timeout=2.0)
            connector._telemetry_started = True

        connector._ensure_telemetry_started = _slow_start  # type: ignore[method-assign]

        async def _attempt() -> None:
            with pytest.raises(KeyError):
                await connector.connect_async(
                    "test-project:test-region:test-instance", "unsupported"
                )

        tasks = [asyncio.create_task(_attempt()) for _ in range(5)]
        await asyncio.to_thread(started_event.wait, 2.0)
        await asyncio.sleep(0.05)
        release_event.set()
        await asyncio.gather(*tasks)

    assert start_calls == 1


@pytest.mark.asyncio
async def test_sql_data_direct_fallback_driver_login_failure_and_early_close(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    connect_string = "test-project:test-region:test-instance"
    rec = _CountingRecorder()
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec  # type: ignore[assignment]
        )
        fake_grpc_client = MagicMock()
        fake_grpc_client.transport.stream_sql_data.side_effect = _FakeRpcError(
            grpc.StatusCode.FAILED_PRECONDITION, "not enabled"
        )
        fake_raw = MagicMock()
        fake_ssl = MagicMock()

        # 1. Driver login fails on direct fallback -> records dial failure, NO bogus open+close!
        with (
            patch(
                "google.cloud.sql.connector.sqldata_client.sqladmin_v1beta4.SqlDataServiceClient",
                return_value=fake_grpc_client,
            ),
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=RuntimeError("password rejected"),
            ),
            pytest.raises(RuntimeError, match="password rejected"),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="bad", db="d"
            )

        assert rec.open_connections == 0
        assert len(rec.closed_count) == 0
        assert len(rec.durations) == 0
        assert len(rec.open_count) == 2  # SQL Data failure + direct login failure
        assert rec.open_count[0].ip_type == IPTypes.SQL_DATA
        assert rec.open_count[0].dial_status == "error"
        assert rec.open_count[1].ip_type == IPTypes.PUBLIC
        assert rec.open_count[1].dial_status == "error"

        # 2. Cached fallback where socket closes early during driver connect -> open + close both recorded
        rec2 = _CountingRecorder()
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec2  # type: ignore[assignment]
        )

        def _close_early(_ip: str, s: Any, **_kw: Any) -> Any:
            s.close()
            s.close()
            return MagicMock(sock=s)

        with (
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=_close_early,
            ),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx
            await connector.connect_async(
                connect_string, "pg8000", user="u", password="ok", db="d"
            )

        assert rec2.open_connections == 0
        assert len(rec2.open_count) == 1
        assert rec2.open_count[0].dial_status == "success"
        assert len(rec2.closed_count) == 1
        assert len(rec2.durations) == 1


@pytest.mark.asyncio
async def test_connect_async_telemetry_init_timeout_fails_open(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify slow telemetry initialization does not block connect_async past timeout."""
    release = threading.Event()
    monkeypatch.setattr(telemetry, "TELEMETRY_INIT_WAIT_TIMEOUT_S", 0.05)

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        def _stalled_start() -> None:
            with connector._telemetry_lock:
                connector._telemetry_starting = True
            release.wait(timeout=2.0)
            with connector._telemetry_lock:
                connector._telemetry_starting = False
                connector._telemetry_started = True

        connector._ensure_telemetry_started = _stalled_start  # type: ignore[method-assign]
        t0 = time.monotonic()
        with pytest.raises(KeyError):
            await connector.connect_async(
                "test-project:test-region:test-instance", "unsupported"
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        release.set()


@pytest.mark.asyncio
async def test_pymysql_pytds_and_postgres_connection_instrumented_socket(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Verify pymysql, pytds, and PostgresConnection(InstrumentedSocket) record open/close."""
    # 1. PostgresConnection wrapping InstrumentedSocket (Auto-IAM Postgres path)
    pg_conn_str = "test-project:test-region:test-instance"
    rec_pg = _CountingRecorder()
    pg_socks: list[Any] = []
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        connector._metric_recorders[("test-project", "test-region", "test-instance")] = (
            rec_pg  # type: ignore[assignment]
        )
        fake_raw = MagicMock()
        fake_ssl = MagicMock()
        with (
            patch("socket.create_connection", return_value=fake_raw),
            patch(
                "google.cloud.sql.connector.connection_info.ConnectionInfo.create_ssl_context"
            ) as mock_ctx_fn,
            patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=lambda _ip, s, **_kw: (pg_socks.append(s), MagicMock())[1],
            ),
        ):
            mock_ctx = MagicMock()
            mock_ctx.wrap_socket.return_value = fake_ssl
            mock_ctx_fn.return_value = mock_ctx
            await connector.connect_async(
                pg_conn_str,
                "pg8000",
                enable_iam_auth=True,
                user="sa@test-project.iam",
                db="postgres",
            )
        assert isinstance(pg_socks[0], PostgresConnection)
        assert isinstance(pg_socks[0]._sock, InstrumentedSocket)
        assert rec_pg.open_connections == 1
        pg_socks[0].close()
        assert rec_pg.open_connections == 0
        assert len(rec_pg.closed_count) == 1

    # 2. pytds on SQL Server instance
    mssql_conn_str = "test-project:test-region:sqlserver-instance"
    rec_tds = _CountingRecorder()
    tds_socks: list[Any] = []
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        fake_cache = MagicMock()
        fake_conn_info = MagicMock()
        fake_conn_info.database_version = "SQLSERVER_2019_STANDARD"
        fake_conn_info.conn_name = MagicMock(domain_name=None)
        fake_conn_info.get_preferred_ips.return_value = ["127.0.0.1"]
        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = MagicMock()
        fake_conn_info.create_ssl_context = AsyncMock(return_value=fake_ctx)
        fake_cache.connect_info = AsyncMock(return_value=fake_conn_info)
        fake_cache.close = AsyncMock()
        connector._metric_recorders[
            ("test-project", "test-region", "sqlserver-instance")
        ] = rec_tds  # type: ignore[assignment]
        with (
            patch.object(connector, "_get_or_create_cache", return_value=fake_cache),
            patch("socket.create_connection", return_value=MagicMock()),
            patch(
                "google.cloud.sql.connector.pytds.connect",
                side_effect=lambda _ip, s, **_kw: (tds_socks.append(s), MagicMock())[1],
            ),
        ):
            await connector.connect_async(
                mssql_conn_str, "pytds", user="sa", password="p", db="d"
            )
        assert isinstance(tds_socks[0], InstrumentedSocket)
        assert rec_tds.engine == "sqlserver"
        assert rec_tds.open_connections == 1
        tds_socks[0].close()
        assert rec_tds.open_connections == 0
        assert len(rec_tds.closed_count) == 1

    # 3. pymysql on MySQL instance
    mysql_conn_str = "test-project:test-region:mysql-instance"
    rec_mysql = _CountingRecorder()
    mysql_socks: list[Any] = []
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        fake_cache = MagicMock()
        fake_conn_info = MagicMock()
        fake_conn_info.database_version = "MYSQL_8_0"
        fake_conn_info.conn_name = MagicMock(domain_name=None)
        fake_conn_info.get_preferred_ips.return_value = ["127.0.0.1"]
        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = MagicMock()
        fake_conn_info.create_ssl_context = AsyncMock(return_value=fake_ctx)
        fake_cache.connect_info = AsyncMock(return_value=fake_conn_info)
        fake_cache.close = AsyncMock()
        connector._metric_recorders[
            ("test-project", "test-region", "mysql-instance")
        ] = rec_mysql  # type: ignore[assignment]
        with (
            patch.object(connector, "_get_or_create_cache", return_value=fake_cache),
            patch("socket.create_connection", return_value=MagicMock()),
            patch(
                "google.cloud.sql.connector.pymysql.connect",
                side_effect=lambda _ip, s, **_kw: (mysql_socks.append(s), MagicMock())[
                    1
                ],
            ),
        ):
            await connector.connect_async(
                mysql_conn_str, "pymysql", user="u", password="p", db="d"
            )
        assert isinstance(mysql_socks[0], InstrumentedSocket)
        assert rec_mysql.engine == "mysql"
        assert rec_mysql.open_connections == 1
        mysql_socks[0].close()
        assert rec_mysql.open_connections == 0
        assert len(rec_mysql.closed_count) == 1
