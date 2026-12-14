# Copyright 2024 Google LLC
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

import abc
from dataclasses import dataclass
import logging
import ssl
from typing import Any, TYPE_CHECKING

from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.exceptions import CloudSQLConnectionError
from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError
from google.cloud.sql.connector.exceptions import TLSVersionError
from google.cloud.sql.connector.tls_verify import _CloudSQLSSLContext
from google.cloud.sql.connector.tls_verify import is_authorized_domain_name
from google.cloud.sql.connector.tls_verify import is_cas_managed_certificate
from google.cloud.sql.connector.tls_verify import (
    is_temporary_sql_server_global_primary_exception,
)
from google.cloud.sql.connector.utils import AsyncTemporaryDirectory
from google.cloud.sql.connector.utils import write_to_file

if TYPE_CHECKING:
    from collections.abc import Callable
    import datetime

    from google.cloud.sql.connector.enums import IPTypes

logger = logging.getLogger(name=__name__)


class ConnectionInfoCache(abc.ABC):
    """Abstract class for Connector connection info caches."""

    @abc.abstractmethod
    async def connect_info(self) -> ConnectionInfo:
        pass

    @abc.abstractmethod
    async def force_refresh(self) -> None:
        pass

    @abc.abstractmethod
    def record_principal(self, user: str, database: str) -> None:
        pass

    @abc.abstractmethod
    async def close(self) -> None:
        pass

    @property
    @abc.abstractmethod
    def closed(self) -> bool:
        pass


@dataclass
class ConnectionInfo:
    """Contains all necessary information to connect securely to the
    server-side Proxy running on a Cloud SQL instance."""

    conn_name: ConnectionName
    client_cert: str
    server_ca_cert: str | None
    private_key: bytes
    ip_addrs: dict[str, Any]
    database_version: str
    expiration: datetime.datetime
    context: ssl.SSLContext | None = None
    server_ca_mode: str = ""
    dns_name: str = ""
    dns_names: tuple[str, ...] = ()

    def tls_server_hostname(self, fallback: str | None = None) -> str | None:
        """Return the TLS SNI server_hostname, suppressing unauthorized domain names."""
        domain_name = (
            self.conn_name.domain_name
            if isinstance(self.conn_name, ConnectionName)
            else ""
        )
        if domain_name:
            if is_authorized_domain_name(
                domain_name, self.dns_names, self.dns_name
            ) or is_temporary_sql_server_global_primary_exception(
                domain_name,
                self.database_version,
                dns_names=self.dns_names,
                dns_name=self.dns_name,
                is_cas=is_cas_managed_certificate(self.server_ca_mode),
            ):
                return domain_name.removesuffix(".")
            return None
        return self.dns_name or fallback

    async def create_ssl_context(
        self,
        enable_iam_auth: bool = False,
        on_cn_fallback: Callable[[str, str], None] | None = None,
    ) -> ssl.SSLContext:
        """Constructs a SSL/TLS context for the given connection info.

        Cache the SSL context to ensure we don't read from disk repeatedly when
        configuring a secure connection.
        """
        # if SSL context is cached, use it
        if self.context is not None:
            return self.context

        if self.server_ca_cert is None:
            raise CloudSQLConnectionError(
                "Cannot create SSL context: server CA certificate is missing."
            )

        context = _CloudSQLSSLContext(ssl.PROTOCOL_TLS_CLIENT)

        # OpenSSL's built-in check_hostname rejects trailing-dot SANs, legacy
        # 'project:instance' CNs, and IP-based asyncpg direct_tls connections.
        # _CloudSQLSSLContext keeps CERT_REQUIRED CA chain verification and runs
        # custom post-handshake SAN/CN & metadata verification in do_handshake().
        context.check_hostname = False
        context.configure_verification(
            conn_name=self.conn_name,
            server_ca_mode=self.server_ca_mode,
            dns_name=self.dns_name,
            dns_names=self.dns_names,
            database_version=self.database_version,
            on_cn_fallback=on_cn_fallback,
        )

        # TODO: remove if/else when Python 3.10 is min version. PEP 644 has been
        # implemented. The ssl module requires OpenSSL 1.1.1 or newer.
        # verify OpenSSL version supports TLSv1.3
        if ssl.HAS_TLSv1_3:
            # force TLSv1.3 if supported by client
            context.minimum_version = ssl.TLSVersion.TLSv1_3
        # fallback to TLSv1.2 for older versions of OpenSSL
        else:
            if enable_iam_auth:
                raise TLSVersionError(
                    f"Your current version of OpenSSL ({ssl.OPENSSL_VERSION}) does not "
                    "support TLSv1.3, which is required to use IAM Authentication.\n"
                    "Upgrade your OpenSSL version to 1.1.1 for TLSv1.3 support."
                )
            logger.warning(
                "TLSv1.3 is not supported with your version of OpenSSL "
                f"({ssl.OPENSSL_VERSION}), falling back to TLSv1.2\n"
                "Upgrade your OpenSSL version to 1.1.1 for TLSv1.3 support."
            )
            context.minimum_version = ssl.TLSVersion.TLSv1_2

        # tmpdir and its contents are automatically deleted after the CA cert
        # and ephemeral cert are loaded into the SSLcontext. The values
        # need to be written to files in order to be loaded by the SSLContext
        async with AsyncTemporaryDirectory() as tmpdir:
            ca_filename, cert_filename, key_filename = await write_to_file(
                tmpdir, self.server_ca_cert, self.client_cert, self.private_key
            )
            context.load_cert_chain(cert_filename, keyfile=key_filename)
            context.load_verify_locations(cafile=ca_filename)
        # set class attribute to cache context for subsequent calls
        self.context = context
        return context

    def get_preferred_ip(self, ip_type: IPTypes) -> str:
        """Returns the first IP address for the instance, according to the preference
        supplied by ip_type. If no IP addressess with the given preference are found,
        an error is raised."""
        if ip_type.value in self.ip_addrs:
            return self.ip_addrs[ip_type.value][0]
        raise CloudSQLIPTypeError(
            "Cloud SQL instance does not have any IP addresses matching "
            f"preference: {ip_type.value}"
        )

    def get_preferred_ips(self, ip_type: IPTypes) -> list[str]:
        """Returns all IP addresses for the instance, according to the preference
        supplied by ip_type. If no IP addressess with the given preference are found,
        an error is raised."""
        if ip_type.value in self.ip_addrs:
            return self.ip_addrs[ip_type.value]
        raise CloudSQLIPTypeError(
            "Cloud SQL instance does not have any IP addresses matching "
            f"preference: {ip_type.value}"
        )
