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

import ctypes
import os
import socket
import stat
import struct
import subprocess
import sys
import threading
import types
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from google.cloud.sql.connector.postgres_connection import build_postgres_startup_packet
from google.cloud.sql.connector.postgres_connection import PostgresConnection
from google.cloud.sql.connector.psycopg import _PsycopgProxy
from google.cloud.sql.connector.psycopg import connect


def _connect_from_foreign_pid(host: str, port: int, payload: bytes) -> bytes:
    """Connect to (host, port) from a separate OS process (PID != os.getpid())."""
    script = (
        "import socket, sys\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.settimeout(5.0)\n"
        "try:\n"
        "    s.connect((sys.argv[1], int(sys.argv[2])))\n"
        "    s.sendall(sys.argv[3].encode('latin1'))\n"
        "    try:\n"
        "        data = s.recv(1024)\n"
        "    except OSError:\n"
        "        data = b''\n"
        "    if data:\n"
        "        sys.stdout.buffer.write(data)\n"
        "finally:\n"
        "    s.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, host, str(port), payload.decode("latin1")],
        capture_output=True,
        check=False,
        timeout=5.0,
    )
    return proc.stdout


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required for Unix socket check"
)
def test_windows_psycopg_proxy_prefers_owner_only_unix_socket() -> None:
    """Verify Windows connect() prefers an owner-only AF_UNIX listener when available."""
    remote_client, remote_server = socket.socketpair()
    recorded_principals: list[tuple[str, str]] = []
    wrapped_remote = PostgresConnection(
        remote_client,
        on_startup=lambda u, d: recorded_principals.append((u, d)),
    )

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            req = remote_server.recv(1024)
            if req:
                remote_server.sendall(b"AUTHENTICATED_SESSION_DATA")
        finally:
            remote_server.close()

    backend_thread = threading.Thread(target=backend_worker, daemon=True)
    backend_thread.start()

    observed_host = ""
    observed_mode: int | None = None

    def fake_psycopg_connect(**kwargs: Any) -> object:
        nonlocal observed_host, observed_mode
        host = str(kwargs["host"])
        observed_host = host
        assert host != "127.0.0.1"
        observed_mode = stat.S_IMODE(os.stat(host).st_mode)
        unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            unix_sock.settimeout(5.0)
            unix_sock.connect(os.path.join(host, ".s.PGSQL.5432"))
            unix_sock.sendall(
                build_postgres_startup_packet("app-sa@example.iam", "app_db")
            )
            assert unix_sock.recv(1024) == b"AUTHENTICATED_SESSION_DATA"
        finally:
            unix_sock.close()
        return object()

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = fake_psycopg_connect  # type: ignore[attr-defined]

    try:
        with (
            patch(
                "google.cloud.sql.connector.psycopg.platform.system",
                return_value="Windows",
            ),
            patch.dict(sys.modules, {"psycopg": fake_psycopg}),
        ):
            connect(
                "10.0.0.1",
                wrapped_remote,  # type: ignore[arg-type]
                user="app-sa@example.iam",
                db="app_db",
            )
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()

    assert observed_host != "127.0.0.1"
    assert observed_mode == 0o700
    assert not os.path.exists(observed_host)
    assert recorded_principals == [("app-sa@example.iam", "app_db")]


@pytest.mark.skipif(
    not os.path.exists("/proc/net/tcp"),
    reason="Requires /proc/net/tcp for foreign PID loopback test",
)
def test_windows_psycopg_tcp_fallback_rejects_foreign_pid_and_serves_own_pid() -> None:
    """Verify TCP loopback fallback rejects foreign PIDs and preserves listener for own PID."""
    remote_client, remote_server = socket.socketpair()
    real_socket = socket.socket

    def no_af_unix_socket(
        family: int = socket.AF_INET,
        sock_type: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        if hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX:
            raise OSError("AF_UNIX unavailable")
        if fileno is not None:
            return real_socket(family, sock_type, proto, fileno)
        return real_socket(family, sock_type, proto)

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            query = remote_server.recv(1024)
            if query:
                remote_server.sendall(b"BACKEND_BANNER:" + query)
        finally:
            remote_server.close()

    backend_thread = threading.Thread(target=backend_worker, daemon=True)
    backend_thread.start()

    try:
        with (
            patch(
                "google.cloud.sql.connector.psycopg.platform.system",
                return_value="Windows",
            ),
            patch(
                "google.cloud.sql.connector.psycopg.socket.socket",
                side_effect=no_af_unix_socket,
            ),
            _PsycopgProxy("10.0.0.1", remote_client) as proxy,  # type: ignore[arg-type]
        ):
            assert proxy.host == "127.0.0.1"
            foreign_leaked = _connect_from_foreign_pid(
                proxy.host, proxy.port, b"UNAUTHORIZED_QUERY"
            )

            legit_error: Exception | None = None
            legit_reply = b""
            try:
                legit = real_socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    legit.settimeout(5.0)
                    legit.connect((proxy.host, proxy.port))
                    legit.sendall(b"SELECT 1;")
                    legit_reply = legit.recv(1024)
                finally:
                    legit.close()
            except OSError as exc:
                legit_error = exc

            assert foreign_leaked == b"" and legit_error is None, (
                f"Foreign PID leaked {foreign_leaked!r} over 127.0.0.1:{proxy.port} "
                f"and own-PID client got error={legit_error!r}"
            )
            assert legit_reply == b"BACKEND_BANNER:SELECT 1;"
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()


def test_windows_iphlpapi_tcp_table_rejects_foreign_pid() -> None:
    """Verify Win32 GetExtendedTcpTable MIB_TCPTABLE_OWNER_PID check rejects foreign PIDs."""
    remote_client, remote_server = socket.socketpair()
    real_socket = socket.socket
    pid_by_client_port: dict[int, int] = {}
    exclusive_opt_calls: list[tuple[int, int, int]] = []
    fake_exclusive_opt = 0xFFFE
    force_resize_once = [True]

    class TrackingInetSocket(socket.socket):
        def setsockopt(
            self, level: int, optname: int, value: Any, *args: Any
        ) -> None:
            if optname == fake_exclusive_opt:
                exclusive_opt_calls.append((level, optname, int(value)))
                return
            super().setsockopt(level, optname, value, *args)

    def no_af_unix_socket(
        family: int = socket.AF_INET,
        sock_type: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        if hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX:
            raise OSError("AF_UNIX unavailable")
        if family == socket.AF_INET and fileno is None:
            return TrackingInetSocket(family, sock_type, proto)
        if fileno is not None:
            return real_socket(family, sock_type, proto, fileno)
        return real_socket(family, sock_type, proto)

    listener_port_box: list[int] = []

    def fake_get_extended_tcp_table(
        buf_ptr: Any,
        size_ptr: Any,
        order: int,
        af: int,
        table_class: int,
        reserved: int,
    ) -> int:
        assert af == socket.AF_INET
        assert table_class == 4
        assert reserved == 0
        rows = bytearray()
        loopback_bytes = socket.inet_aton("127.0.0.1")
        srv_port = listener_port_box[0] if listener_port_box else 0
        for cli_port, owning_pid in list(pid_by_client_port.items()):
            # Populate non-zero upper 16 bits in port DWORDs per Win32 MIB_TCPROW_OWNER_PID behavior.
            local_port_dword = int.from_bytes(
                cli_port.to_bytes(2, "big") + b"\xaa\x55", "little"
            )
            remote_port_dword = int.from_bytes(
                srv_port.to_bytes(2, "big") + b"\x55\xaa", "little"
            )
            rows += (
                struct.pack("<I", 5)
                + loopback_bytes
                + struct.pack("<I", local_port_dword)
                + loopback_bytes
                + struct.pack("<I", remote_port_dword)
                + struct.pack("<I", owning_pid)
            )
        payload = struct.pack("<I", len(pid_by_client_port)) + bytes(rows)
        size_obj = ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_ulong)).contents
        if force_resize_once[0]:
            force_resize_once[0] = False
            size_obj.value = len(payload) + 128
            return 122  # ERROR_INSUFFICIENT_BUFFER
        if buf_ptr is None or size_obj.value < len(payload):
            size_obj.value = len(payload)
            return 122  # ERROR_INSUFFICIENT_BUFFER
        ctypes.memmove(buf_ptr, payload, len(payload))
        size_obj.value = len(payload)
        return 0

    fake_windll = types.SimpleNamespace(
        iphlpapi=types.SimpleNamespace(
            GetExtendedTcpTable=fake_get_extended_tcp_table
        )
    )

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            msg = remote_server.recv(1024)
            if msg:
                remote_server.sendall(b"WIN32_FRAME:" + msg)
        finally:
            remote_server.close()

    backend_thread = threading.Thread(target=backend_worker, daemon=True)
    backend_thread.start()

    try:
        with (
            patch(
                "google.cloud.sql.connector.psycopg.platform.system",
                return_value="Windows",
            ),
            patch(
                "google.cloud.sql.connector.psycopg.socket.socket",
                side_effect=no_af_unix_socket,
            ),
            patch.object(
                socket, "SO_EXCLUSIVEADDRUSE", fake_exclusive_opt, create=True
            ),
            patch.object(ctypes, "windll", fake_windll, create=True),
            _PsycopgProxy("10.0.0.1", remote_client) as proxy,  # type: ignore[arg-type]
        ):
            listener_port_box.append(proxy.port)

            foreign_sock = real_socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                foreign_sock.settimeout(5.0)
                foreign_sock.bind(("127.0.0.1", 0))
                foreign_port = foreign_sock.getsockname()[1]
                pid_by_client_port[foreign_port] = os.getpid() + 4242
                foreign_sock.connect((proxy.host, proxy.port))
                foreign_sock.sendall(b"STEAL")
                try:
                    leaked = foreign_sock.recv(1024)
                except OSError:
                    leaked = b""
            finally:
                foreign_sock.close()

            own_error: Exception | None = None
            own_reply = b""
            own_sock = real_socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                own_sock.settimeout(5.0)
                own_sock.bind(("127.0.0.1", 0))
                own_port = own_sock.getsockname()[1]
                pid_by_client_port[own_port] = os.getpid()
                own_sock.connect((proxy.host, proxy.port))
                own_sock.sendall(b"PING")
                own_reply = own_sock.recv(1024)
            except OSError as exc:
                own_error = exc
            finally:
                own_sock.close()

            assert leaked == b"" and own_error is None, (
                f"Win32 foreign PID leaked {leaked!r} and own PID failed with {own_error!r}"
            )
            assert exclusive_opt_calls == [
                (socket.SOL_SOCKET, fake_exclusive_opt, 1)
            ]
            assert own_reply == b"WIN32_FRAME:PING"
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()


def test_non_windows_without_af_unix_raises_not_implemented() -> None:
    """Verify non-Windows platforms without AF_UNIX fail closed instead of binding TCP."""
    mock_remote_sock = MagicMock()
    with (
        patch(
            "google.cloud.sql.connector.psycopg.platform.system",
            return_value="Linux",
        ),
        patch(
            "google.cloud.sql.connector.psycopg.hasattr",
            side_effect=lambda obj, name: (
                False if name == "AF_UNIX" else hasattr(obj, name)
            ),
        ),
        pytest.raises(
            NotImplementedError,
            match="Unix domain sockets \\(AF_UNIX\\) are not supported on this platform",
        ),
        _PsycopgProxy("10.0.0.1", mock_remote_sock),
    ):
        pass


def test_windows_tcp_fallback_closes_socket_on_bind_error() -> None:
    """Verify Windows TCP loopback socket is closed cleanly if bind() raises OSError."""
    mock_remote_sock = MagicMock()
    mock_inet_sock = MagicMock()
    mock_inet_sock.bind.side_effect = OSError("bind failed")

    def socket_side_effect(family: int, sock_type: int, proto: int = 0) -> Any:
        if hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX:
            raise OSError("AF_UNIX unavailable")
        return mock_inet_sock

    with (
        patch(
            "google.cloud.sql.connector.psycopg.platform.system",
            return_value="Windows",
        ),
        patch(
            "google.cloud.sql.connector.psycopg.socket.socket",
            side_effect=socket_side_effect,
        ),
        pytest.raises(OSError, match="bind failed"),
        _PsycopgProxy("10.0.0.1", mock_remote_sock),
    ):
        pass

    mock_inet_sock.close.assert_called_once()
