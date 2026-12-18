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
import errno
import io
import logging
import queue
import socket
import threading
import time
from typing import Any
import weakref

from google.api_core.client_options import ClientOptions
from google.api_core.exceptions import FailedPrecondition
from google.api_core.exceptions import ResourceExhausted
from google.auth.credentials import Credentials
import grpc

from google.cloud import sqladmin_v1beta4  # type: ignore[attr-defined]
from google.cloud.sql.connector.enums import IPTypes
from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError
from google.cloud.sql.connector.telemetry import enqueue_gc_close_callback
from google.cloud.sql.connector.telemetry import UNKNOWN_VALUE

SERVER_PROXY_PORT = 3307
_EOF_SENTINEL = object()
_STREAM_EOF = object()

logger = logging.getLogger(__name__)


def _is_grpc_status_error(
    err: Exception,
    exc_cls: type[Exception],
    status_code: grpc.StatusCode,
) -> bool:
    """Checks whether an exception or its cause matches the given gRPC status."""
    if isinstance(err, exc_cls):
        return True
    if isinstance(err, grpc.RpcError):
        try:
            return err.code() == status_code
        except Exception:  # noqa: BLE001, S110
            pass
    if hasattr(err, "code") and callable(err.code):
        try:
            return err.code() == status_code
        except Exception:  # noqa: BLE001, S110
            pass
    cause = getattr(err, "__cause__", None) or getattr(err, "__context__", None)
    if isinstance(cause, Exception) and cause is not err:
        return _is_grpc_status_error(cause, exc_cls, status_code)
    return False


def is_resource_exhausted_error(err: Exception) -> bool:
    """Checks whether an exception represents a RESOURCE_EXHAUSTED error."""
    return _is_grpc_status_error(
        err, ResourceExhausted, grpc.StatusCode.RESOURCE_EXHAUSTED
    )


def is_failed_precondition_error(err: Exception) -> bool:
    """Checks whether an exception represents a FAILED_PRECONDITION error."""
    return _is_grpc_status_error(
        err, FailedPrecondition, grpc.StatusCode.FAILED_PRECONDITION
    )



class _RequestQueue:
    """Thread-safe queue iterator feeding requests to synchronous gRPC stream."""

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue(maxsize=1024)
        self._closed = False
        self._lock = threading.Lock()

    def put(self, item: Any) -> None:
        with self._lock:
            if self._closed:
                raise BrokenPipeError(errno.EPIPE, "Stream request queue is closed")
            self._queue.put(item)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.put(_STREAM_EOF)

    def __iter__(self) -> _RequestQueue:
        return self

    def __next__(self) -> Any:
        item = self._queue.get()
        if item is _STREAM_EOF:
            raise StopIteration
        return item


class SqlDataRawIO(io.RawIOBase):
    """RawIO wrapper around SqlDataSocket to support makefile()."""

    def __init__(self, sock: SqlDataSocket) -> None:
        self._sock = sock

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def readinto(self, b: Any) -> int:
        return self._sock.recv_into(b)

    def write(self, b: Any) -> int:
        self._sock.sendall(b)
        return len(b)

    def close(self) -> None:
        if not self.closed:
            super().close()
            self._sock.close()


def _finalize_sqldata_socket(
    request_queue: _RequestQueue,
    response_stream: Any,
    on_initial_error: Callable[[Exception], None] | None,
    on_close: Callable[[], None] | None,
    lifecycle_state: dict[str, Any],
    state_lock: threading.Lock,
) -> None:
    """Clean up resources on GC and defer metric callbacks outside cyclic GC."""
    try:
        request_queue.close()
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        if hasattr(response_stream, "cancel"):
            response_stream.cancel()
    except Exception:  # noqa: BLE001, S110
        pass

    def _deferred_callbacks() -> None:
        initial_err: Exception | None = None
        with state_lock:
            if (
                not lifecycle_state["first_read_done"]
                and lifecycle_state["error"] is not None
                and not lifecycle_state["initial_error_reported"]
                and on_initial_error is not None
            ):
                lifecycle_state["initial_error_reported"] = True
                initial_err = lifecycle_state["error"]
        if initial_err is not None and on_initial_error is not None:
            try:
                on_initial_error(initial_err)
            except Exception:  # noqa: BLE001, S110
                pass
        if on_close is not None:
            try:
                on_close()
            except Exception:  # noqa: BLE001, S110
                pass

    enqueue_gc_close_callback(_deferred_callbacks)


class SqlDataSocket(socket.socket):
    """Direct in-process socket adapter connected to a synchronous gRPC SqlData stream.

    Provides full socket interface compatibility for synchronous database drivers
    (pg8000, pymysql, pytds) while avoiding local TCP loopback and asyncio scheduling.
    """

    def __init__(
        self,
        request_queue: _RequestQueue,
        response_stream: Any,
        grpc_client: sqladmin_v1beta4.SqlDataServiceClient | None = None,
        timeout: float | None = None,
        on_close: Callable[[], None] | None = None,
        on_success: Callable[[], None] | None = None,
        on_resource_exhausted: Callable[[Exception], None] | None = None,
        on_initial_error: Callable[[Exception], None] | None = None,
        on_fallback_error: Callable[[Exception], None] | None = None,
        fallback_fn: Callable[[], socket.socket] | None = None,
    ) -> None:
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self._request_queue = request_queue
        self._response_stream = response_stream
        self._grpc_client = grpc_client
        self._timeout = timeout
        self._on_close = on_close
        self._on_success = on_success
        self._on_resource_exhausted = on_resource_exhausted
        self._on_initial_error = on_initial_error
        self._on_fallback_error = on_fallback_error
        self._fallback_fn = fallback_fn

        self._read_queue: queue.Queue = queue.Queue(maxsize=1024)
        self._read_buf = b""
        self._read_offset = 0
        self._closed = False
        self._server_terminated = False
        self._lifecycle_state: dict[str, Any] = {
            "first_read_done": False,
            "error": None,
            "initial_error_reported": False,
        }
        self._write_buffer = bytearray()
        self._direct_sock: socket.socket | None = None
        self._close_lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self,
            _finalize_sqldata_socket,
            request_queue,
            response_stream,
            on_initial_error,
            on_close,
            self._lifecycle_state,
            self._close_lock,
        )

        # Start background stream consumer thread
        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="sqldata-reader"
        )
        self._reader_thread.start()

    @property
    def _first_read_done(self) -> bool:
        with self._close_lock:
            return bool(self._lifecycle_state["first_read_done"])

    @_first_read_done.setter
    def _first_read_done(self, value: bool) -> None:
        with self._close_lock:
            self._lifecycle_state["first_read_done"] = value

    @property
    def _error(self) -> Exception | None:
        with self._close_lock:
            return self._lifecycle_state["error"]

    @_error.setter
    def _error(self, value: Exception | None) -> None:
        with self._close_lock:
            self._lifecycle_state["error"] = value

    def _reader_loop(self) -> None:
        try:
            for resp in self._response_stream:
                if self._closed:
                    break
                raw_pb = (
                    sqladmin_v1beta4.StreamSqlDataResponse.pb(resp)
                    if hasattr(sqladmin_v1beta4.StreamSqlDataResponse, "pb")
                    and isinstance(resp, sqladmin_v1beta4.StreamSqlDataResponse)
                    else resp
                )
                which = (
                    raw_pb.WhichOneof("message")
                    if hasattr(raw_pb, "WhichOneof")
                    else None
                )
                if which == "terminate_session" or (
                    which is None
                    and hasattr(resp, "terminate_session")
                    and resp.terminate_session
                ):
                    logger.debug("Received TerminateSession from server")
                    self._server_terminated = True
                    break
                if not self._first_read_done:
                    self._first_read_done = True
                    if self._on_success:
                        self._on_success()
                if which == "data" or (which is None and hasattr(resp, "data") and resp.data):
                    data = resp.data.data
                    if data:
                        self._read_queue.put(data)
                elif which == "session_metadata" or (
                    which is None and hasattr(resp, "session_metadata") and resp.session_metadata
                ):
                    logger.debug("Received SessionMetadata")
        except Exception as e:  # noqa: BLE001
            if not self._closed:
                logger.debug(f"gRPC sync stream reader encountered: {e}")
                self._error = e
                if is_resource_exhausted_error(e) and self._on_resource_exhausted:
                    self._on_resource_exhausted(e)
                should_report_initial = False
                with self._close_lock:
                    will_fallback = (
                        not self._lifecycle_state["first_read_done"]
                        and self._fallback_fn is not None
                        and is_failed_precondition_error(e)
                    )
                    if (
                        not self._lifecycle_state["first_read_done"]
                        and not will_fallback
                        and not self._lifecycle_state["initial_error_reported"]
                        and self._on_initial_error is not None
                    ):
                        self._lifecycle_state["initial_error_reported"] = True
                        should_report_initial = True
                if should_report_initial and self._on_initial_error is not None:
                    self._on_initial_error(e)
        finally:
            self._read_queue.put(_EOF_SENTINEL)

    def sendall(  # type: ignore[override]
        self, data: Any, flags: int = 0
    ) -> None:
        if self._direct_sock is not None:
            self._direct_sock.sendall(data, flags)
            return
        if self._closed or self._server_terminated:
            raise BrokenPipeError(errno.EPIPE, "Socket is closed")
        if not data:
            return
        data_bytes = bytes(data) if not isinstance(data, bytes) else data
        if not self._first_read_done:
            self._write_buffer.extend(data_bytes)
        packet = sqladmin_v1beta4.DataPacket(data=data_bytes)
        req = sqladmin_v1beta4.StreamSqlDataRequest(data=packet)
        self._request_queue.put(req)


    def send(  # type: ignore[override]
        self, data: Any, flags: int = 0
    ) -> int:
        if self._direct_sock is not None:
            return self._direct_sock.send(data, flags)
        self.sendall(data, flags)
        return len(data)

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        if self._direct_sock is not None:
            return self._direct_sock.recv(bufsize, flags)

        if bufsize <= 0:
            return b""

        # Return from buffered chunk if available
        if self._read_offset < len(self._read_buf):
            remaining = len(self._read_buf) - self._read_offset
            to_copy = min(bufsize, remaining)
            chunk = self._read_buf[self._read_offset : self._read_offset + to_copy]
            self._read_offset += to_copy
            if self._read_offset >= len(self._read_buf):
                self._read_buf = b""
                self._read_offset = 0
            return chunk

        # Pull from incoming queue
        try:
            item = self._read_queue.get(block=True, timeout=self._timeout)
        except queue.Empty:
            if self._closed or self._server_terminated:
                return b""
            raise TimeoutError("timed out")

        if item is _EOF_SENTINEL:
            if self._error is not None:
                if (
                    not self._first_read_done
                    and self._fallback_fn is not None
                    and is_failed_precondition_error(self._error)
                ):
                    logger.info(
                        f"SQL Data Service returned error before first read: {self._error}. "
                        "Triggering transparent fallback to direct TLS."
                    )
                    try:
                        if self._on_fallback_error is not None:
                            self._on_fallback_error(self._error)
                        self._direct_sock = self._fallback_fn()
                        self._direct_sock.settimeout(self._timeout)
                        if self._write_buffer:
                            self._direct_sock.sendall(bytes(self._write_buffer))
                        self._first_read_done = True
                        self._write_buffer.clear()
                        return self._direct_sock.recv(bufsize, flags)
                    except Exception as fallback_err:
                        raise fallback_err from self._error

                raise OSError(
                    errno.ECONNRESET, f"Connection error: {self._error}"
                ) from self._error
            return b""

        self._first_read_done = True
        self._write_buffer.clear()
        if len(item) <= bufsize:
            return item

        self._read_buf = item
        self._read_offset = bufsize
        return item[:bufsize]

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        if self._direct_sock is not None:
            return self._direct_sock.recv_into(buffer, nbytes, flags)
        target_len = len(buffer) if nbytes == 0 else min(nbytes, len(buffer))
        if target_len <= 0:
            return 0
        data = self.recv(target_len, flags)
        n = len(data)
        buffer[:n] = data
        return n

    def makefile(  # type: ignore[override]
        self,
        mode: str = "r",
        buffering: int = -1,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> Any:
        if self._direct_sock is not None:
            return self._direct_sock.makefile(  # type: ignore[call-overload]
                mode=mode,
                buffering=buffering,
                encoding=encoding,
                errors=errors,
                newline=newline,
            )
        raw = SqlDataRawIO(self)
        if buffering == 0:
            return raw

        reading = "r" in mode or "+" in mode
        writing = "w" in mode or "a" in mode or "+" in mode
        binary = "b" in mode

        buf: Any
        if reading and writing:
            buf = io.BufferedRWPair(raw, raw)
        elif reading:
            buffer_size = io.DEFAULT_BUFFER_SIZE if buffering <= 0 else buffering
            buf = io.BufferedReader(raw, buffer_size=buffer_size)
        elif writing:
            buffer_size = io.DEFAULT_BUFFER_SIZE if buffering <= 0 else buffering
            buf = io.BufferedWriter(raw, buffer_size=buffer_size)
        else:
            buffer_size = io.DEFAULT_BUFFER_SIZE if buffering <= 0 else buffering
            buf = io.BufferedReader(raw, buffer_size=buffer_size)

        if binary:
            return buf
        return io.TextIOWrapper(
            buf, encoding=encoding, errors=errors, newline=newline
        )

    def settimeout(self, value: float | None) -> None:
        if value is not None and value < 0:
            raise ValueError("Timeout value must be non-negative")
        self._timeout = value
        if self._direct_sock is not None:
            self._direct_sock.settimeout(value)

    def gettimeout(self) -> float | None:
        if self._direct_sock is not None:
            return self._direct_sock.gettimeout()
        return self._timeout

    def setblocking(self, flag: bool) -> None:
        self._timeout = None if flag else 0.0
        if self._direct_sock is not None:
            self._direct_sock.setblocking(flag)

    def connect(self, *args: Any, **kwargs: Any) -> None:
        # Already connected, no-op for driver compatibility (e.g. pymysql)
        pass

    def connect_ex(self, *args: Any, **kwargs: Any) -> int:
        return 0

    def setsockopt(self, *args: Any, **kwargs: Any) -> None:
        if self._direct_sock is not None:
            self._direct_sock.setsockopt(*args, **kwargs)

    def getsockopt(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        if self._direct_sock is not None:
            return self._direct_sock.getsockopt(*args, **kwargs)
        return 0

    def getsockname(self) -> tuple[str, int]:
        if self._direct_sock is not None:
            return self._direct_sock.getsockname()
        return ("127.0.0.1", SERVER_PROXY_PORT)

    def getpeername(self) -> tuple[str, int]:
        if self._direct_sock is not None:
            return self._direct_sock.getpeername()
        return ("127.0.0.1", SERVER_PROXY_PORT)

    def shutdown(self, how: int = socket.SHUT_RDWR) -> None:
        self.close()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._finalizer.detach()

        if self._direct_sock is not None:
            try:
                self._direct_sock.close()
            except Exception:  # noqa: BLE001, S110
                pass

        self._request_queue.close()
        self._read_queue.put(_EOF_SENTINEL)
        try:
            if hasattr(self._response_stream, "cancel"):
                self._response_stream.cancel()
        except Exception:  # noqa: BLE001, S110
            pass
        try:
            if (
                self._grpc_client is not None
                and hasattr(self._grpc_client, "transport")
                and hasattr(self._grpc_client.transport, "close")
            ):
                self._grpc_client.transport.close()
        except Exception:  # noqa: BLE001, S110
            pass
        try:
            super().close()
        except Exception:  # noqa: BLE001, S110
            pass

        initial_err: Exception | None = None
        with self._close_lock:
            if (
                not self._lifecycle_state["first_read_done"]
                and self._lifecycle_state["error"] is not None
                and not self._lifecycle_state["initial_error_reported"]
                and self._on_initial_error is not None
            ):
                self._lifecycle_state["initial_error_reported"] = True
                initial_err = self._lifecycle_state["error"]
        if initial_err is not None and self._on_initial_error is not None:
            try:
                self._on_initial_error(initial_err)
            except Exception:  # noqa: BLE001, S110
                pass

        if self._on_close:
            try:
                self._on_close()
            except Exception:  # noqa: BLE001, S110
                pass


class SqlDataClient:
    """Client that establishes direct synchronous gRPC SqlDataService connections."""

    def __init__(
        self,
        endpoint: str,
        credentials: Credentials,
        quota_project: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._credentials = credentials
        self._quota_project = quota_project
        self._timeout = timeout
        self._grpc_client: sqladmin_v1beta4.SqlDataServiceClient | None = None
        self._active_sockets: weakref.WeakSet[SqlDataSocket] = weakref.WeakSet()
        self._on_close_callbacks: list[Callable[[], None]] = []

    async def connect(
        self,
        instance_connection_name: str,
        region: str,
        project: str,
        get_conn_info: Callable[[], Any],
        enable_iam_auth: bool,
        on_fallback: Callable[[str], None],
        is_fallback_cached: Callable[[str], bool],
        on_resource_exhausted: Callable[[Exception], None] | None = None,
        on_success: Callable[[], None] | None = None,
        connect_timeout: float = 30.0,
        on_cn_fallback: Callable[[str, str], None] | None = None,
        on_initial_error: Callable[[Exception], None] | None = None,
        on_socket_close: Callable[[], None] | None = None,
        on_fallback_error: Callable[[Exception], None] | None = None,
        on_direct_socket: Callable[[socket.socket, IPTypes, str, float], socket.socket]
        | None = None,
        on_direct_error: Callable[[Exception, IPTypes | str, str, float, bool], None]
        | None = None,
    ) -> socket.socket:
        """Connects via synchronous gRPC and returns a SqlDataSocket or direct TLS fallback socket."""
        use_fallback = is_fallback_cached(instance_connection_name)

        async def get_direct_socket_sync_factory(
            direct_start: float,
            reported_flag: list[bool] | None = None,
        ) -> Callable[[], socket.socket]:
            def _emit_direct_error(
                err: Exception,
                resolved_type: IPTypes | str,
                db_version: str,
                *,
                is_refresh: bool = False,
            ) -> None:
                if reported_flag is not None:
                    reported_flag[0] = True
                if on_direct_error is not None:
                    on_direct_error(
                        err, resolved_type, db_version, direct_start, is_refresh
                    )

            try:
                conn_info = await get_conn_info()
            except Exception as err:
                _emit_direct_error(err, UNKNOWN_VALUE, "", is_refresh=True)
                raise

            db_version = getattr(conn_info, "database_version", "") or ""
            target_pairs: list[tuple[str, IPTypes]] = []
            for t in [IPTypes.PRIVATE, IPTypes.PSC, IPTypes.PUBLIC]:
                try:
                    for ip in conn_info.get_preferred_ips(t):
                        target_pairs.append((ip, t))
                except CloudSQLIPTypeError as e:
                    logger.debug(f"IP type {t} not available: {e}")
                    continue
            if not target_pairs:
                no_ip_err = ValueError(
                    "Cannot fallback to direct connection: no IP address available."
                )
                _emit_direct_error(no_ip_err, UNKNOWN_VALUE, db_version)
                raise no_ip_err
            try:
                ssl_context = (
                    await conn_info.create_ssl_context(
                        enable_iam_auth, on_cn_fallback=on_cn_fallback
                    )
                    if on_cn_fallback is not None
                    else await conn_info.create_ssl_context(enable_iam_auth)
                )
            except Exception as err:
                _emit_direct_error(err, target_pairs[0][1], db_version)
                raise

            def create_direct_sock() -> socket.socket:
                last_ex: Exception | None = None
                last_ip_type = target_pairs[0][1]
                for target_ip, resolved_type in target_pairs:
                    last_ip_type = resolved_type
                    logger.debug(f"Direct TLS connecting to {target_ip}:{SERVER_PROXY_PORT}")
                    try:
                        raw_sock = socket.create_connection(
                            (target_ip, SERVER_PROXY_PORT), timeout=connect_timeout
                        )
                        try:
                            ssl_sock = ssl_context.wrap_socket(
                                raw_sock,
                                server_hostname=conn_info.tls_server_hostname(
                                    target_ip
                                ),
                            )
                        except Exception:
                            raw_sock.close()
                            raise
                        ssl_sock.settimeout(None)
                        if on_direct_socket is not None:
                            return on_direct_socket(
                                ssl_sock, resolved_type, db_version, direct_start
                            )
                        return ssl_sock
                    except Exception as e:  # noqa: BLE001
                        logger.debug(f"Direct TLS connection to {target_ip} failed: {e}")
                        last_ex = e
                assert last_ex is not None
                _emit_direct_error(last_ex, last_ip_type, db_version)
                raise last_ex

            return create_direct_sock

        if use_fallback:
            logger.debug("Using cached fallback direct TLS connection")
            direct_start = time.monotonic()
            create_direct = await get_direct_socket_sync_factory(direct_start)
            return create_direct()

        # Connect synchronous gRPC stream via shared GAPIC client
        if self._grpc_client is None:
            endpoint = self._endpoint.removeprefix("https://").removeprefix("http://")
            client_options = ClientOptions(
                api_endpoint=endpoint,
                quota_project_id=self._quota_project,
            )
            self._grpc_client = sqladmin_v1beta4.SqlDataServiceClient(
                credentials=self._credentials,
                client_options=client_options,
            )
        grpc_client = self._grpc_client

        instance_id = (
            f"projects/{project}/instances/{instance_connection_name.split(':')[-1]}"
        )
        location_id = f"locations/{region}"

        metadata = [
            (
                "x-goog-request-params",
                f"instance_id={instance_id}&location_id={location_id}",
            )
        ]

        loop = asyncio.get_running_loop()

        def fallback_fn() -> socket.socket:
            on_fallback(instance_connection_name)
            direct_start = time.monotonic()
            reported_flag = [False]
            try:
                create_direct_sock_fn = asyncio.run_coroutine_threadsafe(
                    get_direct_socket_sync_factory(direct_start, reported_flag), loop
                ).result(timeout=connect_timeout)
            except Exception as e:
                logger.debug(f"Could not prepare direct fallback factory: {e}")
                if not reported_flag[0] and on_direct_error is not None:
                    on_direct_error(e, UNKNOWN_VALUE, "", direct_start, False)
                raise ValueError(
                    "No direct fallback connection factory available."
                ) from e
            return create_direct_sock_fn()

        try:
            request_queue = _RequestQueue()
            start_session = sqladmin_v1beta4.StartSession(
                instance_id=instance_id, location_id=location_id
            )
            req = sqladmin_v1beta4.StreamSqlDataRequest(
                start_session=start_session
            )
            request_queue.put(req)

            response_stream: Any
            if hasattr(grpc_client, "transport") and hasattr(
                grpc_client.transport, "stream_sql_data"
            ):
                response_stream = grpc_client.transport.stream_sql_data(  # type: ignore[call-arg]
                    request_queue,  # type: ignore[arg-type]
                    metadata=metadata,
                    timeout=self._timeout,
                )
            else:
                response_stream = grpc_client.stream_sql_data(  # type: ignore[arg-type]
                    requests=request_queue, metadata=metadata, timeout=self._timeout
                )

            sock_ref_box: list[weakref.ref[SqlDataSocket] | None] = [None]
            active_sockets = self._active_sockets

            def _handle_sock_close() -> None:
                ref = sock_ref_box[0]
                if ref is not None:
                    live_sock = ref()
                    if live_sock is not None:
                        active_sockets.discard(live_sock)
                if on_socket_close is not None:
                    on_socket_close()

            sock = SqlDataSocket(
                request_queue=request_queue,
                response_stream=response_stream,
                grpc_client=None,
                timeout=connect_timeout,
                on_close=_handle_sock_close,
                on_success=on_success,
                on_resource_exhausted=on_resource_exhausted,
                on_initial_error=on_initial_error,
                on_fallback_error=on_fallback_error,
                fallback_fn=fallback_fn,
            )
            sock_ref_box[0] = weakref.ref(sock)
            self._active_sockets.add(sock)
            return sock

        except Exception as e:
            logger.debug(f"Sync gRPC connection attempt failed: {e}")
            if is_resource_exhausted_error(e):
                if on_resource_exhausted:
                    on_resource_exhausted(e)
                raise

            if not is_failed_precondition_error(e):
                raise

            # Fallback to direct TLS on FAILED_PRECONDITION
            logger.info(
                f"SQL Data Service connection failed for {instance_connection_name}. "
                "Falling back to direct TLS connection."
            )
            on_fallback(instance_connection_name)
            if on_fallback_error is not None:
                on_fallback_error(e)
            direct_start = time.monotonic()
            create_direct = await get_direct_socket_sync_factory(direct_start)
            return create_direct()

    async def close(self) -> None:
        """Closes all active sockets created by this client."""
        for sock in list(self._active_sockets):
            try:
                sock.close()
            except Exception:  # noqa: BLE001, S110
                pass
        self._active_sockets.clear()
        if self._grpc_client is not None:
            try:
                if hasattr(self._grpc_client, "transport") and hasattr(
                    self._grpc_client.transport, "close"
                ):
                    self._grpc_client.transport.close()
            except Exception:  # noqa: BLE001, S110
                pass
            self._grpc_client = None
        for cb in self._on_close_callbacks:
            try:
                cb()
            except Exception:  # noqa: BLE001, S110
                pass
