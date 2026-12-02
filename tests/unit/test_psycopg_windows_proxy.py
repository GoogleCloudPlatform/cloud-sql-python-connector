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
import io
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import types
from typing import Any
from unittest.mock import patch

import pytest

from google.cloud.sql.connector.postgres_connection import build_postgres_startup_packet
from google.cloud.sql.connector.postgres_connection import PostgresConnection
from google.cloud.sql.connector.psycopg import _get_windows_tcp_peer_pid
from google.cloud.sql.connector.psycopg import _is_same_process_tcp_peer
from google.cloud.sql.connector.psycopg import _procfs_owns_tcp_peer
from google.cloud.sql.connector.psycopg import _PsycopgProxy
from google.cloud.sql.connector.psycopg import connect


def _hijack_from_foreign_pid(host: str, port: int, payload: bytes) -> bytes:
    """Connect to (host, port) from a separate OS process (PID != os.getpid())."""
    script = (
        "import socket, sys\n"
        "host, port = sys.argv[1], int(sys.argv[2])\n"
        "payload = bytes.fromhex(sys.argv[3])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.settimeout(5.0)\n"
        "try:\n"
        "    sock.connect((host, port))\n"
        "    sock.sendall(payload)\n"
        "    try:\n"
        "        data = sock.recv(1024)\n"
        "    except OSError:\n"
        "        data = b''\n"
        "    sys.stdout.buffer.write(data)\n"
        "except OSError:\n"
        "    pass\n"
        "finally:\n"
        "    sock.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, host, str(port), payload.hex()],
        capture_output=True,
        check=False,
        timeout=10.0,
    )
    return proc.stdout


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required for Unix socket check"
)
def test_windows_psycopg_proxy_blocks_local_tcp_hijack() -> None:
    """Verify Windows connect() avoids unauthenticated TCP loopback when AF_UNIX exists."""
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
                remote_server.sendall(b"SENSITIVE_IAM_SESSION_DATA")
        finally:
            remote_server.close()

    backend_thread = threading.Thread(target=backend_worker, daemon=True)
    backend_thread.start()

    hijacked_data = b""
    legit_error: Exception | None = None
    observed_host = ""
    observed_dir_mode: int | None = None
    observed_sock_mode: int | None = None

    def fake_psycopg_connect(**kwargs: Any) -> object:
        nonlocal hijacked_data, legit_error, observed_host
        nonlocal observed_dir_mode, observed_sock_mode
        host = str(kwargs["host"])
        port = int(kwargs["port"])
        observed_host = host

        if host == "127.0.0.1":
            attacker_pkt = (
                build_postgres_startup_packet("attacker_iam", "prod_db")
                + b"Q\x00\x00\x00\x0fSELECT secret;\x00"
            )
            hijacked_data = _hijack_from_foreign_pid(host, port, attacker_pkt)
            try:
                legit = socket.create_connection((host, port), timeout=1.0)
                legit.close()
            except OSError as exc:
                legit_error = exc
                raise
            return object()

        observed_dir_mode = stat.S_IMODE(os.stat(host).st_mode)
        sock_path = os.path.join(host, ".s.PGSQL.5432")
        observed_sock_mode = stat.S_IMODE(os.stat(sock_path).st_mode)
        unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            unix_sock.settimeout(5.0)
            unix_sock.connect(sock_path)
            unix_sock.sendall(
                build_postgres_startup_packet("app-sa@proj.iam", "prod_db")
            )
            assert unix_sock.recv(1024) == b"SENSITIVE_IAM_SESSION_DATA"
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
            try:
                connect(
                    "10.0.0.1",
                    wrapped_remote,  # type: ignore[arg-type]
                    user="app-sa@proj.iam",
                    db="prod_db",
                )
            except OSError as exc:
                legit_error = exc
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()

    assert hijacked_data == b"" and legit_error is None, (
        f"Foreign local process hijacked Windows TCP listener {observed_host}, "
        f"stole {hijacked_data!r}, poisoned IAM principals {recorded_principals}, "
        f"and caused psycopg.connect to fail with {legit_error!r}"
    )
    assert observed_host != "127.0.0.1"
    assert observed_dir_mode == 0o700
    assert observed_sock_mode == 0o600
    assert not os.path.exists(observed_host)
    assert recorded_principals == [("app-sa@proj.iam", "prod_db")]


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required for path length check"
)
def test_windows_af_unix_long_path_falls_back_to_tcp_and_posix_raises() -> None:
    """Verify overlong AF_UNIX paths fall back on Windows but raise on POSIX."""
    with tempfile.TemporaryDirectory() as base_tmp:
        long_dir = os.path.join(base_tmp, "x" * 110)
        os.makedirs(long_dir, exist_ok=True)
        remote_client, remote_server = socket.socketpair()
        try:
            with (
                patch(
                    "google.cloud.sql.connector.psycopg.platform.system",
                    return_value="Windows",
                ),
                patch(
                    "google.cloud.sql.connector.psycopg.tempfile.mkdtemp",
                    return_value=long_dir,
                ),
                pytest.raises(RuntimeError, match="abort"),
                _PsycopgProxy("10.0.0.1", remote_client) as proxy,  # type: ignore[arg-type]
            ):
                assert proxy.host == "127.0.0.1"
                assert proxy.port > 0
                assert not os.path.exists(long_dir)
                raise RuntimeError("abort")

            os.makedirs(long_dir, exist_ok=True)
            remote_client2, remote_server2 = socket.socketpair()
            try:
                with (
                    patch(
                        "google.cloud.sql.connector.psycopg.platform.system",
                        return_value="Linux",
                    ),
                    patch(
                        "google.cloud.sql.connector.psycopg.tempfile.mkdtemp",
                        return_value=long_dir,
                    ),
                ):
                    with (
                        pytest.raises(OSError),
                        _PsycopgProxy("10.0.0.1", remote_client2),  # type: ignore[arg-type]
                    ):
                        pass
                    assert not os.path.exists(long_dir)
            finally:
                remote_client2.close()
                remote_server2.close()
        finally:
            remote_client.close()
            remote_server.close()


def test_non_windows_without_af_unix_raises_not_implemented() -> None:
    """Verify POSIX raises NotImplementedError instead of falling back to TCP."""
    remote_client, remote_server = socket.socketpair()
    try:
        with (
            patch(
                "google.cloud.sql.connector.psycopg.platform.system",
                return_value="Linux",
            ),
            patch(
                "google.cloud.sql.connector.psycopg.hasattr",
                side_effect=lambda obj, name: (
                    False
                    if (obj is socket and name == "AF_UNIX")
                    else hasattr(obj, name)
                ),
            ),
            pytest.raises(NotImplementedError, match="AF_UNIX"),
            _PsycopgProxy("10.0.0.1", remote_client),  # type: ignore[arg-type]
        ):
            pass
    finally:
        remote_client.close()
        remote_server.close()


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
            raise OSError("AF_UNIX disabled on legacy Windows host")
        if fileno is not None:
            return real_socket(family, sock_type, proto, fileno)
        return real_socket(family, sock_type, proto)

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            query = remote_server.recv(1024)
            if query:
                remote_server.sendall(b"CLOUD_SQL_BACKEND_BANNER:" + query)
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
            foreign_leaked = _hijack_from_foreign_pid(
                proxy.host, proxy.port, b"ATTACKER_QUERY"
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
            assert legit_reply == b"CLOUD_SQL_BACKEND_BANNER:SELECT 1;"
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()


def test_windows_tcp_fallback_survives_multiple_rejections_and_aborted_accept() -> None:
    """Verify repeated foreign probes and transient accept aborts do not DoS the proxy."""
    remote_client, remote_server = socket.socketpair()
    real_socket = socket.socket
    abort_once = [True]

    class TransientAbortListener(socket.socket):
        def accept(self) -> tuple[socket.socket, Any]:
            if abort_once[0]:
                abort_once[0] = False
                raise ConnectionAbortedError("peer aborted before accept")
            return super().accept()

    def no_af_unix_socket(
        family: int = socket.AF_INET,
        sock_type: int = socket.SOCK_STREAM,
        proto: int = 0,
        fileno: int | None = None,
    ) -> socket.socket:
        if hasattr(socket, "AF_UNIX") and family == socket.AF_UNIX:
            raise OSError("AF_UNIX disabled")
        if family == socket.AF_INET and fileno is None:
            return TransientAbortListener(family, sock_type, proto)
        if fileno is not None:
            return real_socket(family, sock_type, proto, fileno)
        return real_socket(family, sock_type, proto)

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            query = remote_server.recv(1024)
            if query:
                remote_server.sendall(b"OK:" + query)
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
            for idx in range(3):
                leaked = _hijack_from_foreign_pid(
                    proxy.host, proxy.port, f"PROBE_{idx}".encode("ascii")
                )
                assert leaked == b""

            legit = real_socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                legit.settimeout(5.0)
                legit.connect((proxy.host, proxy.port))
                legit.sendall(b"LEGIT")
                assert legit.recv(1024) == b"OK:LEGIT"
            finally:
                legit.close()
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

    class TrackingInetSocket(socket.socket):
        def setsockopt(self, level: int, optname: int, value: Any, *args: Any) -> None:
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
            # Populate non-zero upper 16 bits per Win32 MIB_TCPROW_OWNER_PID behavior.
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
        if buf_ptr is None or size_obj.value < len(payload):
            size_obj.value = len(payload)
            return 122  # ERROR_INSUFFICIENT_BUFFER
        ctypes.memmove(buf_ptr, payload, len(payload))
        size_obj.value = len(payload)
        return 0

    fake_windll = types.SimpleNamespace(
        iphlpapi=types.SimpleNamespace(GetExtendedTcpTable=fake_get_extended_tcp_table)
    )

    def backend_worker() -> None:
        try:
            remote_server.settimeout(5.0)
            msg = remote_server.recv(1024)
            if msg:
                remote_server.sendall(b"WIN32_SECRET_FRAME:" + msg)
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
            assert exclusive_opt_calls == [(socket.SOL_SOCKET, fake_exclusive_opt, 1)]
            assert own_reply == b"WIN32_SECRET_FRAME:PING"
    finally:
        backend_thread.join(timeout=5.0)
        remote_client.close()


def test_windows_tcp_peer_check_fails_closed_on_errors() -> None:
    """Verify _get_windows_tcp_peer_pid and _is_same_process_tcp_peer fail closed."""
    fake_fail_windll = types.SimpleNamespace(
        iphlpapi=types.SimpleNamespace(GetExtendedTcpTable=lambda *args: 5)
    )
    with patch.object(ctypes, "windll", fake_fail_windll, create=True):
        assert _get_windows_tcp_peer_pid("127.0.0.1", 5432, "127.0.0.1", 12345) is None

    # Non-loopback peer IP must be rejected before querying table.
    fake_sock = types.SimpleNamespace(
        getsockname=lambda: ("127.0.0.1", 5432),
        getpeername=lambda: ("192.168.1.5", 12345),
    )
    assert _is_same_process_tcp_peer(fake_sock) is False  # type: ignore[arg-type]

    # Socket OSError during getsockname/getpeername must return False.
    broken_sock = types.SimpleNamespace(
        getsockname=lambda: (_ for _ in ()).throw(OSError("not connected")),
        getpeername=lambda: ("127.0.0.1", 12345),
    )
    assert _is_same_process_tcp_peer(broken_sock) is False  # type: ignore[arg-type]


def test_procfs_owns_tcp_peer_skips_zero_inode_time_wait() -> None:
    """Verify _procfs_owns_tcp_peer skips zero-inode TIME_WAIT lines and matches live FD."""
    local_hex = (
        f"{int.from_bytes(socket.inet_aton('127.0.0.1'), sys.byteorder):08X}:1538"
    )
    peer_hex = (
        f"{int.from_bytes(socket.inet_aton('127.0.0.1'), sys.byteorder):08X}:3039"
    )

    s1, s2 = socket.socketpair()
    try:
        live_inode = os.stat(f"/proc/self/fd/{s1.fileno()}").st_ino
        fake_proc_net_tcp = (
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            f"   0: {peer_hex} {local_hex} 06 00000000:00000000 00:00000000 00000000     0        0 0 1 0\n"
            f"   1: {peer_hex} {local_hex} 01 00000000:00000000 00:00000000 00000000  1000        0 {live_inode} 1 0\n"
        )
        with patch(
            "builtins.open",
            return_value=io.StringIO(fake_proc_net_tcp),
        ):
            assert (
                _procfs_owns_tcp_peer("127.0.0.1", 0x1538, "127.0.0.1", 0x3039) is True
            )
    finally:
        s1.close()
        s2.close()
