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

"""Peer TLS certificate identity verification helpers for Cloud SQL connections."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Sequence
import logging
import re
import ssl
from typing import Any

from cryptography import x509
from cryptography.x509.oid import NameOID

from google.cloud.sql.connector.connection_name import ConnectionName

logger = logging.getLogger(name=__name__)

_GOOGLE_MANAGED_INTERNAL_CA = "GOOGLE_MANAGED_INTERNAL_CA"
_CA_MODE_UNSPECIFIED = "CA_MODE_UNSPECIFIED"
# TODO: Remove this temporary pattern once ConnectSettings.dnsNames
# includes SQL Server Enterprise Plus globalPrimaryDnsName in production.
_SQL_SERVER_GLOBAL_PRIMARY_DNS_RE = re.compile(
    r"^primary\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.global\.sql-psa(?:-autopush)?\.goog$"
)
# Matches regional Google-managed Cloud SQL DNS names, capturing the project
# label (group 1) and region label (group 2).
_GOOGLE_MANAGED_REGIONAL_DNS_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.sql(?:-psa|-psc)?(?:-autopush)?\.goog$"
)
# Matches Google-managed Cloud SQL DNS suffixes across prod and staging
# environments (e.g., *.sql.goog, *.sql-psc.goog, *.global.sql-psc.goog,
# *.sql-psa.goog, *.global.sql-psa.goog, *.sql-psa-autopush.goog).
_GOOGLE_MANAGED_CLOUD_SQL_DNS_RE = re.compile(
    r"^[^.\s]+(?:\.[^.\s]+)*\.sql(?:-[a-z0-9-]+)?\.goog$"
)


def normalize_dns_name(name: str) -> str:
    """Normalize a DNS name by stripping at most one trailing dot and lowercasing.

    Returns an empty string for empty or root-only (".") inputs.
    """
    return name.removesuffix(".").lower()


def format_cn_fallback_warning(domain_name: str, connection_string: str) -> str:
    """Return the warning message for a DNS-configured Subject.CN fallback."""
    return (
        f'Insecure DNS configuration for "{domain_name}" on Cloud SQL instance '
        f'"{connection_string}": server certificate could not verify the configured '
        "hostname and fell back to Subject CN. To secure this connection, configure "
        "a custom SAN using CUSTOMER_MANAGED_CAS_CA or connect using an instance "
        "connection name or Google-managed DNS name."
    )


def log_cn_fallback_warning(domain_name: str, connection_string: str) -> None:
    """Log the default warning for a DNS-configured Subject.CN fallback."""
    logger.warning(format_cn_fallback_warning(domain_name, connection_string))


def is_google_managed_cloud_sql_domain(name: str) -> bool:
    """Return True if name is under a Google-managed Cloud SQL DNS suffix."""
    normalized = normalize_dns_name(name)
    if not normalized:
        return False
    return _GOOGLE_MANAGED_CLOUD_SQL_DNS_RE.fullmatch(normalized) is not None


def is_cas_managed_certificate(server_ca_mode: str) -> bool:
    """Return True if the server CA mode uses a shared CAS CA pool.

    Only GOOGLE_MANAGED_INTERNAL_CA, CA_MODE_UNSPECIFIED, and empty values
    are treated as legacy per-instance CAs; all other modes fail closed.
    """
    return bool(server_ca_mode) and server_ca_mode not in (
        _GOOGLE_MANAGED_INTERNAL_CA,
        _CA_MODE_UNSPECIFIED,
    )


def is_authorized_domain_name(
    domain_name: str,
    dns_names: Sequence[str],
    dns_name: str = "",
) -> bool:
    """Return True if domain_name matches an authoritative DNS name in metadata."""
    normalized_domain = normalize_dns_name(domain_name)
    if not normalized_domain:
        return False

    allowed: Sequence[str]
    if dns_names:
        allowed = dns_names
    elif dns_name:
        allowed = (dns_name,)
    else:
        allowed = ()

    for candidate in allowed:
        if not candidate:
            continue
        normalized_candidate = normalize_dns_name(candidate)
        if normalized_candidate and normalized_candidate == normalized_domain:
            return True
    return False


def is_temporary_sql_server_global_primary_exception(
    domain_name: str,
    database_version: str,
    dns_names: Sequence[str] = (),
    dns_name: str = "",
    is_cas: bool = False,
) -> bool:
    """Temporary exception for SQL Server Enterprise Plus PSA globalPrimaryDnsName.

    Scopes the exception to the target instance's project by matching label 3 of
    the global primary DNS name against label 2 of the instance's own regional
    Google-managed DNS names. When no regional DNS name is present, returns False
    for CAS-managed certificates and True for legacy internal-CA certificates.

    TODO: Remove this temporary exception once ConnectSettings.dnsNames
    includes globalPrimaryDnsName for SQL Server Enterprise Plus instances in prod.
    """
    if not database_version or not database_version.upper().startswith("SQLSERVER"):
        return False
    normalized_domain = normalize_dns_name(domain_name)
    if not normalized_domain:
        return False
    match = _SQL_SERVER_GLOBAL_PRIMARY_DNS_RE.fullmatch(normalized_domain)
    if match is None:
        return False
    project_label = match.group(1)

    has_regional_dns = False
    for candidate in (*dns_names, dns_name):
        if not candidate:
            continue
        normalized_candidate = normalize_dns_name(candidate)
        if not normalized_candidate:
            continue
        regional_match = _GOOGLE_MANAGED_REGIONAL_DNS_RE.fullmatch(
            normalized_candidate
        )
        if regional_match is None or regional_match.group(2) == "global":
            continue
        has_regional_dns = True
        if regional_match.group(1) == project_label:
            return True

    if has_regional_dns:
        return False
    return not is_cas


def _extract_san_dns_names(cert: x509.Certificate) -> list[str]:
    """Return raw dNSName SAN entries from an X.509 certificate."""
    try:
        san_ext = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        )
    except x509.ExtensionNotFound:
        return []
    return list(san_ext.value.get_values_for_type(x509.DNSName))


def _check_san(cert: x509.Certificate, expected_dns: str) -> bool:
    """Return True if any dNSName SAN matches expected_dns (normalizing single trailing dot)."""
    normalized_expected = normalize_dns_name(expected_dns)
    if not normalized_expected:
        return False
    for san in _extract_san_dns_names(cert):
        normalized_san = normalize_dns_name(san)
        if normalized_san and normalized_san == normalized_expected:
            return True
    return False


def _check_cn(cert: x509.Certificate, conn_name: ConnectionName) -> str | None:
    """Verify Subject.CN matches '<project>:<instance>'. Returns None on match or an error string."""
    expected_cn = f"{conn_name.project}:{conn_name.instance_name}"
    attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    cns = [attr.value for attr in attrs if isinstance(attr.value, str)]
    if not cns:
        return f"Server certificate missing Subject.CN, expected {expected_cn!r}"
    if len(cns) == 1 and cns[0] == expected_cn:
        return None
    if len(cns) == 1:
        return f"Server certificate had CN {cns[0]!r}, expected {expected_cn!r}"
    return f"Server certificate had multiple CNs {cns!r}, expected {expected_cn!r}"


def _verify_domain_certificate(
    cert: x509.Certificate,
    conn_name: ConnectionName,
    *,
    is_cas: bool,
    dns_name: str,
    dns_names: Sequence[str],
    database_version: str,
    on_cn_fallback: Callable[[str, str], None] | None,
) -> None:
    """Verify peer certificate identity for a domain-name connection."""
    warn_cn_fallback = (
        on_cn_fallback if on_cn_fallback is not None else log_cn_fallback_warning
    )
    authorized = is_authorized_domain_name(conn_name.domain_name, dns_names, dns_name)
    temp_sql_server_exception = (
        not authorized
        and is_temporary_sql_server_global_primary_exception(
            conn_name.domain_name,
            database_version,
            dns_names=dns_names,
            dns_name=dns_name,
            is_cas=is_cas,
        )
    )
    if not authorized and not temp_sql_server_exception:
        if is_cas or is_google_managed_cloud_sql_domain(conn_name.domain_name):
            raise ssl.SSLCertVerificationError(
                f"Configured domain name {conn_name.domain_name!r} is not listed "
                f"in the instance metadata for {conn_name.get_connection_string()}"
            )
        cn_err = _check_cn(cert, conn_name)
        if cn_err is not None:
            raise ssl.SSLCertVerificationError(cn_err)
        warn_cn_fallback(conn_name.domain_name, conn_name.get_connection_string())
        return

    if _check_san(cert, conn_name.domain_name):
        return
    # Skip Subject.CN fallback for CAS-managed certificates and for the
    # temporary SQL Server globalPrimaryDnsName exception, which requires a
    # strict SAN match.
    if (
        not is_cas
        and not temp_sql_server_exception
        and _check_cn(cert, conn_name) is None
    ):
        warn_cn_fallback(conn_name.domain_name, conn_name.get_connection_string())
        return
    raise ssl.SSLCertVerificationError(
        f"Server certificate does not contain expected name "
        f"{conn_name.domain_name!r} for {conn_name.get_connection_string()}"
    )


def _verify_instance_certificate(
    cert: x509.Certificate,
    conn_name: ConnectionName,
    *,
    is_cas: bool,
    dns_name: str,
    dns_names: Sequence[str],
) -> None:
    """Verify peer certificate identity for an instance connection name."""
    candidates: list[str] = []
    seen: set[str] = set()
    for raw_dns in (dns_name, *dns_names):
        if not raw_dns:
            continue
        normalized = normalize_dns_name(raw_dns)
        if normalized and normalized not in seen:
            seen.add(normalized)
            candidates.append(raw_dns)

    if candidates:
        for candidate in candidates:
            if _check_san(cert, candidate):
                return
        if not is_cas and _check_cn(cert, conn_name) is None:
            return
        if len(candidates) == 1:
            raise ssl.SSLCertVerificationError(
                f"Server certificate does not contain expected name "
                f"{candidates[0]!r} for {conn_name.get_connection_string()}"
            )
        raise ssl.SSLCertVerificationError(
            f"Server certificate does not contain any expected name in "
            f"{candidates!r} for {conn_name.get_connection_string()}"
        )

    if is_cas:
        raise ssl.SSLCertVerificationError(
            f"Instance metadata has no DNS name for {conn_name.get_connection_string()}"
        )
    cn_err = _check_cn(cert, conn_name)
    if cn_err is not None:
        raise ssl.SSLCertVerificationError(cn_err)


def verify_peer_certificate(
    der_cert: bytes | None,
    conn_name: ConnectionName,
    server_ca_mode: str = "",
    dns_name: str = "",
    dns_names: Sequence[str] = (),
    database_version: str = "",
    on_cn_fallback: Callable[[str, str], None] | None = None,
) -> None:
    """Verify the peer server certificate identity after OpenSSL CA chain validation.

    This handles Cloud SQL server certificate deviations from OpenSSL's built-in
    check_hostname verification:
      - Trailing dots in server certificate dNSName SAN entries (e.g. '*.sql.goog.').
      - Legacy GOOGLE_MANAGED_INTERNAL_CA certificates using Subject.CN = 'project:instance'.
      - IP-based connections (including asyncpg direct_tls) where server_hostname is an IP.

    When conn_name.domain_name is configured, it must appear in the resolved target
    instance's authoritative ConnectSettings metadata (dnsNames, legacy dnsName, or
    customSubjectAlternativeNames). CAS-managed instances never fall back to Subject.CN.
    On CAS-managed instances, or whenever the configured domain is a Google-managed
    Cloud SQL domain (*.sql*.goog), unauthorized domain names fail closed immediately;
    on legacy per-instance internal CA instances with customer custom domains, SAN
    checking is skipped and verification falls back strictly to Subject.CN. Whenever a
    configured domain falls back to Subject.CN and succeeds, on_cn_fallback (defaulting
    to log_cn_fallback_warning) is invoked.

    Raises:
        ssl.SSLCertVerificationError: If the peer certificate identity is invalid.
    """
    if not der_cert:
        raise ssl.SSLCertVerificationError("Server certificate is missing")

    try:
        cert = x509.load_der_x509_certificate(der_cert)
    except Exception as exc:
        raise ssl.SSLCertVerificationError(
            f"Failed to parse peer certificate: {exc}"
        ) from exc

    is_cas = is_cas_managed_certificate(server_ca_mode)
    if conn_name.domain_name:
        _verify_domain_certificate(
            cert,
            conn_name,
            is_cas=is_cas,
            dns_name=dns_name,
            dns_names=dns_names,
            database_version=database_version,
            on_cn_fallback=on_cn_fallback,
        )
        return

    _verify_instance_certificate(
        cert,
        conn_name,
        is_cas=is_cas,
        dns_name=dns_name,
        dns_names=dns_names,
    )


class _VerifyingSSLSocket(ssl.SSLSocket):
    """SSLSocket subclass running custom Cloud SQL peer certificate verification."""

    def do_handshake(self, *args: Any, **kwargs: Any) -> None:
        """Complete the TLS handshake and verify the peer certificate identity."""
        super().do_handshake(*args, **kwargs)
        if isinstance(self.context, _CloudSQLSSLContext):
            self.context._verify_peer_cert(self.getpeercert(binary_form=True))


class _VerifyingSSLObject(ssl.SSLObject):
    """SSLObject subclass running custom Cloud SQL peer certificate verification.

    Used by asyncio.sslproto.SSLProtocol, uvloop.sslproto.SSLProtocol, and trio
    via SSLContext.wrap_bio(), ensuring asyncpg and async probes verify peer
    certificates during the TLS handshake before any application bytes are sent.
    """

    def do_handshake(self) -> None:
        """Complete the TLS handshake and verify the peer certificate identity."""
        super().do_handshake()
        if isinstance(self.context, _CloudSQLSSLContext):
            self.context._verify_peer_cert(self.getpeercert(binary_form=True))


class _CloudSQLSSLContext(ssl.SSLContext):
    """SSLContext subclass enforcing Cloud SQL peer certificate identity checks."""

    sslsocket_class = _VerifyingSSLSocket
    sslobject_class = _VerifyingSSLObject

    _conn_name: ConnectionName | None = None
    _server_ca_mode: str = ""
    _dns_name: str = ""
    _dns_names: tuple[str, ...] = ()
    _database_version: str = ""
    _on_cn_fallback: Callable[[str, str], None] | None = None

    def configure_verification(
        self,
        conn_name: ConnectionName,
        server_ca_mode: str = "",
        dns_name: str = "",
        dns_names: Sequence[str] = (),
        database_version: str = "",
        on_cn_fallback: Callable[[str, str], None] | None = None,
    ) -> None:
        """Store instance metadata used to verify the peer certificate after handshake."""
        self._conn_name = conn_name
        self._server_ca_mode = server_ca_mode
        self._dns_name = dns_name
        self._dns_names = tuple(dns_names)
        self._database_version = database_version
        self._on_cn_fallback = on_cn_fallback

    def _verify_peer_cert(self, der_cert: bytes | None) -> None:
        """Validate the DER-encoded peer certificate against configured metadata."""
        if self._conn_name is None:
            raise ssl.SSLCertVerificationError(
                "Cloud SQL SSLContext is missing instance verification metadata"
            )
        verify_peer_certificate(
            der_cert=der_cert,
            conn_name=self._conn_name,
            server_ca_mode=self._server_ca_mode,
            dns_name=self._dns_name,
            dns_names=self._dns_names,
            database_version=self._database_version,
            on_cn_fallback=self._on_cn_fallback,
        )
