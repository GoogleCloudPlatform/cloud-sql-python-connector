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

import contextlib
import ctypes
import logging
import os
import platform
import selectors
import socket
import ssl
import stat
import struct
import sys
import tempfile
import threading
from types import TracebackType
from typing import Any, Self, TYPE_CHECKING

from google.cloud.sql.connector.sqldata_client import SqlDataSocket

if TYPE_CHECKING:
    import psycopg

logger = logging.getLogger(name=__name__)

_BUFFER_SIZE = 8192
_DEFAULT_PGSQL_PORT = 5432
_LOOPBACK_HOST = "127.0.0.1"
_UNIX_SOCKET_NAME = ".s.PGSQL.5432"
_TCP_LISTEN_BACKLOG = 32
_TCP_TABLE_OWNER_PID_CONNECTIONS = 4
_ERROR_INSUFFICIENT_BUFFER = 122
_MIB_TCP_ROW_SIZE = 24


def _get_windows_tcp_peer_pid(
    local_ip: str, local_port: int, peer_ip: str, peer_port: int
) -> int | None:
    """Resolve the owning PID of an accepted IPv4 loopback peer via iphlpapi."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    get_tcp_table = windll.iphlpapi.GetExtendedTcpTable
    size = ctypes.c_ulong(4096)
    local_bytes = socket.inet_aton(local_ip)
    peer_bytes = socket.inet_aton(peer_ip)

    for _ in range(5):
        buf = ctypes.create_string_buffer(size.value)
        rc = get_tcp_table(
            buf,
            ctypes.byref(size),
            0,
            socket.AF_INET,
            _TCP_TABLE_OWNER_PID_CONNECTIONS,
            0,
        )
        if rc == _ERROR_INSUFFICIENT_BUFFER:
            if size.value <= 0:
                return None
            continue
        if rc != 0:
            return None
        raw = buf.raw[: size.value]
        if len(raw) < 4:
            return None
        (num_entries,) = struct.unpack_from("<I", raw, 0)
        offset = 4
        for _ in range(num_entries):
            if offset + _MIB_TCP_ROW_SIZE > len(raw):
                break
            # MIB_TCPROW_OWNER_PID: dwState(4), dwLocalAddr(4), dwLocalPort(4),
            # dwRemoteAddr(4), dwRemotePort(4), dwOwningPid(4).
            # Ports live in the first 2 network-order bytes of each DWORD; the
            # upper 2 bytes may hold uninitialized data on Windows.
            row_local_ip = raw[offset + 4 : offset + 8]
            row_local_port = int.from_bytes(raw[offset + 8 : offset + 10], "big")
            row_remote_ip = raw[offset + 12 : offset + 16]
            row_remote_port = int.from_bytes(raw[offset + 16 : offset + 18], "big")
            if (
                row_local_ip == peer_bytes
                and row_local_port == peer_port
                and row_remote_ip == local_bytes
                and row_remote_port == local_port
            ):
                (owning_pid,) = struct.unpack_from("<I", raw, offset + 20)
                return int(owning_pid)
            offset += _MIB_TCP_ROW_SIZE
        return None
    return None


def _procfs_owns_tcp_peer(
    local_ip: str, local_port: int, peer_ip: str, peer_port: int
) -> bool:
    """Verify via /proc/net/tcp and /proc/self/fd that current PID owns peer socket."""
    local_hex = (
        f"{int.from_bytes(socket.inet_aton(local_ip), sys.byteorder):08X}:"
        f"{local_port:04X}"
    )
    peer_hex = (
        f"{int.from_bytes(socket.inet_aton(peer_ip), sys.byteorder):08X}:"
        f"{peer_port:04X}"
    )
    candidate_inodes: set[int] = set()
    try:
        with open("/proc/net/tcp", encoding="ascii") as tcp_file:
            next(tcp_file, None)
            for line in tcp_file:
                parts = line.split()
                if len(parts) >= 10 and parts[1] == peer_hex and parts[2] == local_hex:
                    inode = int(parts[9])
                    if inode > 0:
                        candidate_inodes.add(inode)
    except (OSError, ValueError):
        return False

    if not candidate_inodes:
        return False

    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return False

    for fd_name in fd_names:
        with contextlib.suppress(OSError):
            fd_stat = os.stat(f"/proc/self/fd/{fd_name}")
            if stat.S_ISSOCK(fd_stat.st_mode) and fd_stat.st_ino in candidate_inodes:
                return True
    return False


def _is_same_process_tcp_peer(local_conn: socket.socket) -> bool:
    """Return True only if the accepted loopback TCP peer belongs to os.getpid()."""
    try:
        local_ip, local_port = local_conn.getsockname()[:2]
        peer_ip, peer_port = local_conn.getpeername()[:2]
    except OSError:
        return False

    if local_ip != _LOOPBACK_HOST or peer_ip != _LOOPBACK_HOST:
        return False

    if getattr(ctypes, "windll", None) is not None:
        return (
            _get_windows_tcp_peer_pid(local_ip, local_port, peer_ip, peer_port)
            == os.getpid()
        )
    return _procfs_owns_tcp_peer(local_ip, local_port, peer_ip, peer_port)


def _close_socket(sock: socket.socket, *, shutdown: bool = True) -> None:
    """Safely shut down and close a socket, ignoring OSErrors."""
    if shutdown:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        sock.close()
    except OSError:
        pass


def _forward_bytes(
    src: socket.socket,
    dst: socket.socket,
    src_name: str,
    dst_name: str,
    *,
    nonblocking: bool = False,
) -> bool:
    """Read a chunk of bytes from src and send it to dst.

    Returns:
        bool: True if bytes were forwarded, False on EOF or OSError.
    """
    try:
        if nonblocking:
            src.setblocking(False)
        try:
            data = src.recv(_BUFFER_SIZE)
        finally:
            if nonblocking:
                with contextlib.suppress(OSError):
                    src.setblocking(True)
    except OSError as e:
        if nonblocking and isinstance(e, (ssl.SSLWantReadError, BlockingIOError)):
            return True
        logger.debug(f"Failed to receive from {src_name} socket: {e}")
        return False
    if not data:
        logger.debug(f"EOF reached on {src_name} socket")
        return False
    try:
        dst.sendall(data)
    except OSError as e:
        logger.debug(f"Failed to send to {dst_name} socket: {e}")
        return False
    return True


def _forward_pending(local: socket.socket, remote: "ssl.SSLSocket") -> bool:
    """Read any pending decrypted data from SSL buffer and forward it to local.

    Returns:
        bool: True if EOF was reached or error occurred (should exit).
    """
    if not hasattr(remote, "pending"):
        return False
    pending_bytes = remote.pending()
    if not isinstance(pending_bytes, int):
        return False

    while pending_bytes > 0:
        if not _forward_bytes(remote, local, "remote", "local"):
            return True
        try:
            pending_bytes = remote.pending()
        except OSError:
            break
        if not isinstance(pending_bytes, int):
            break
    return False


def _forward_local_to_remote(local: socket.socket, remote: SqlDataSocket) -> None:
    """Forward bytes from local socket to remote SqlDataSocket until EOF or error."""
    try:
        while _forward_bytes(local, remote, "local", "remote"):
            pass
    finally:
        _close_socket(remote, shutdown=False)


def _proxy_sqldata(local: socket.socket, remote: SqlDataSocket) -> None:
    """Bidirectional thread-based proxy for queue-backed SqlDataSocket."""
    remote.settimeout(None)
    threading.Thread(
        target=_forward_local_to_remote, args=(local, remote), daemon=True
    ).start()
    try:
        while _forward_bytes(remote, local, "remote", "local"):
            pass
    finally:
        _close_socket(local)
        _close_socket(remote, shutdown=False)


def _proxy(local: socket.socket, remote: "ssl.SSLSocket") -> None:
    """Single-threaded selectors-based proxy to avoid SSLSocket thread-safety issues."""
    sel = selectors.DefaultSelector()
    sel.register(local, selectors.EVENT_READ, data="local")
    sel.register(remote, selectors.EVENT_READ, data="remote")

    try:
        while True:
            # First check if there is any pending data in SSL buffer
            if _forward_pending(local, remote):
                break

            events = sel.select()

            for key, _ in events:
                if key.data == "local" and not _forward_bytes(
                    local, remote, "local", "remote"
                ):
                    return
                if key.data == "remote" and not _forward_bytes(
                    remote, local, "remote", "local", nonblocking=True
                ):
                    return
    except OSError as e:
        logger.debug(f"Selector loop error in proxy: {e}")
    finally:
        sel.close()
        _close_socket(local)
        _close_socket(remote)


class _PsycopgProxy:
    """Context manager that sets up a local listener socket and background proxy.

    Encapsulates listener creation (owner-only Unix domain socket when supported,
    falling back to a same-process-authenticated TCP loopback listener on Windows),
    background connection acceptance, and deterministic cleanup of temporary
    filesystem resources.
    """

    def __init__(
        self, ip_address: str, remote_sock: "ssl.SSLSocket | SqlDataSocket"
    ) -> None:
        self._ip_address = ip_address
        self._remote_sock = remote_sock
        self._tmpdir: str | None = None
        self._socket_path: str | None = None
        self._is_tcp_loopback: bool = False
        self._closed = threading.Event()
        self._local_sock: socket.socket
        self.host: str = ""
        self.port: int = _DEFAULT_PGSQL_PORT

    def __enter__(self) -> Self:
        self._local_sock = self._create_local_socket()
        threading.Thread(target=self._accept_and_proxy, daemon=True).start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            # psycopg never connected (or failed mid-handshake); close the server
            # socket so the proxy thread unblocks and exits cleanly.
            self._closed.set()
            _close_socket(self._local_sock, shutdown=False)
            _close_socket(self._remote_sock, shutdown=False)
        self._cleanup_socket_files()

    def _create_local_socket(self) -> socket.socket:
        """Create a bound local listener socket (owner-only AF_UNIX or hardened TCP)."""
        if hasattr(socket, "AF_UNIX"):
            local_sock: socket.socket | None = None
            try:
                self._tmpdir = tempfile.mkdtemp()
                if os.path.isdir(self._tmpdir):
                    os.chmod(self._tmpdir, 0o700)
                self._socket_path = os.path.join(self._tmpdir, _UNIX_SOCKET_NAME)
                local_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                local_sock.bind(self._socket_path)
                with contextlib.suppress(OSError):
                    os.chmod(self._socket_path, 0o600)
                local_sock.listen(1)
                self._is_tcp_loopback = False
                self.host = self._tmpdir
                self.port = _DEFAULT_PGSQL_PORT
                logger.debug(
                    f"['{self._ip_address}']: Created Unix socket at {self._socket_path}"
                )
                return local_sock
            except OSError:
                if local_sock is not None:
                    _close_socket(local_sock, shutdown=False)
                self._cleanup_socket_files()
                self._socket_path = None
                self._tmpdir = None
                if platform.system() != "Windows":
                    raise

        if platform.system() != "Windows":
            raise NotImplementedError(
                "Unix domain sockets (AF_UNIX) are not supported on this platform"
            )

        local_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            exclusive_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive_opt is not None:
                local_sock.setsockopt(socket.SOL_SOCKET, exclusive_opt, 1)
            local_sock.bind((_LOOPBACK_HOST, 0))
            local_sock.listen(_TCP_LISTEN_BACKLOG)
        except OSError:
            _close_socket(local_sock, shutdown=False)
            raise
        self._is_tcp_loopback = True
        self.host = _LOOPBACK_HOST
        self.port = local_sock.getsockname()[1]
        logger.debug(
            f"['{self._ip_address}']: Created TCP loopback listener "
            f"on {self.host}:{self.port}"
        )
        return local_sock

    def _accept_and_proxy(self) -> None:
        """Accept one authorized connection then proxy bytes until close."""
        local_conn: socket.socket | None = None
        try:
            while True:
                try:
                    local_conn, _ = self._local_sock.accept()
                except OSError as e:
                    if not self._closed.is_set() and isinstance(
                        e,
                        (
                            ConnectionAbortedError,
                            ConnectionResetError,
                            InterruptedError,
                        ),
                    ):
                        logger.debug(
                            f"['{self._ip_address}']: Transient accept error, retrying: {e}"
                        )
                        continue
                    raise
                if self._is_tcp_loopback and not _is_same_process_tcp_peer(local_conn):
                    logger.warning(
                        f"['{self._ip_address}']: Rejected local TCP connection "
                        "from unauthorized process"
                    )
                    _close_socket(local_conn)
                    local_conn = None
                    continue
                _close_socket(self._local_sock, shutdown=False)
                break
            logger.debug(
                f"['{self._ip_address}']: Accepted local connection, starting proxy"
            )
            if isinstance(self._remote_sock, SqlDataSocket):
                _proxy_sqldata(local_conn, self._remote_sock)
            else:
                _proxy(local_conn, self._remote_sock)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"['{self._ip_address}']: Error in accept/proxy thread: {e}")
            if local_conn is not None:
                _close_socket(local_conn)
            _close_socket(self._remote_sock)

    def _cleanup_socket_files(self) -> None:
        """Remove temporary Unix socket file and directory if created."""
        if self._socket_path:
            try:
                os.remove(self._socket_path)
            except OSError:
                pass
        if self._tmpdir:
            try:
                os.rmdir(self._tmpdir)
            except OSError:
                pass


def connect(
    ip_address: str,
    remote_sock: "ssl.SSLSocket | SqlDataSocket",
    **kwargs: Any,
) -> "psycopg.Connection":
    """Create a psycopg DBAPI connection object.

    Because psycopg does not accept a pre-connected socket, this function
    creates a local listener (owner-only Unix domain socket when supported,
    falling back to a same-process-authenticated TCP loopback listener on
    Windows), tells psycopg to connect there, and runs a background proxy that
    forwards bytes between that socket and the already-established Cloud SQL
    connection.

    Args:
        ip_address (str): IP address of the Cloud SQL instance.
        remote_sock (ssl.SSLSocket | SqlDataSocket): Secure socket stream
            connected to the Cloud SQL instance.

    Returns:
        psycopg.Connection: A psycopg Connection object for the Cloud SQL instance.
    """
    try:
        import psycopg
    except ImportError:
        raise ImportError(
            'Unable to import module "psycopg." Please install and try again.'
        )

    user = kwargs.pop("user")
    db = kwargs.pop("db")
    passwd = kwargs.pop("password", None)
    # SSL is already handled by the underlying SSLSocket; disable it on the
    # local socket so psycopg does not attempt a second TLS handshake.
    kwargs.pop("sslmode", None)
    timeout = kwargs.pop("timeout", None)
    if timeout is not None:
        kwargs["connect_timeout"] = int(timeout)

    with _PsycopgProxy(ip_address, remote_sock) as proxy:
        logger.debug(
            f"['{ip_address}']: Connecting as user={user} dbname={db} "
            f"to {proxy.host}:{proxy.port}"
        )
        try:
            conn = psycopg.connect(
                user=user,
                dbname=db,
                password=passwd,
                host=proxy.host,
                port=proxy.port,
                sslmode="disable",
                **kwargs,
            )
            logger.debug(f"['{ip_address}']: Connection established")
            return conn
        except Exception as e:
            logger.debug(f"['{ip_address}']: Connection failed: {e}")
            raise
