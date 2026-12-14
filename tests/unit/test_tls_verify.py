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
import contextlib
import datetime
import logging
import socket
import ssl

import asyncpg
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.types import CertificatePublicKeyTypes
from cryptography.x509.oid import NameOID
import pytest

from google.cloud.sql.connector.connection_info import ConnectionInfo
from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.tls_verify import _CloudSQLSSLContext
from google.cloud.sql.connector.tls_verify import format_cn_fallback_warning
from google.cloud.sql.connector.tls_verify import is_authorized_domain_name
from google.cloud.sql.connector.tls_verify import is_cas_managed_certificate
from google.cloud.sql.connector.tls_verify import (
    is_temporary_sql_server_global_primary_exception,
)
from google.cloud.sql.connector.tls_verify import normalize_dns_name
from google.cloud.sql.connector.tls_verify import verify_peer_certificate
from google.cloud.sql.connector.utils import AsyncTemporaryDirectory
from google.cloud.sql.connector.utils import generate_keys
from google.cloud.sql.connector.utils import write_to_file


def _build_ca() -> tuple[x509.Certificate, rsa.RSAPrivateKey, str]:
    now = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)
    expires = now + datetime.timedelta(hours=2)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Google Inc"),
            x509.NameAttribute(NameOID.COMMON_NAME, "Cloud SQL Shared Test CA"),
        ]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM).decode("UTF-8")
    return ca_cert, ca_key, ca_pem


def _issue_server_cert(
    ca_cert: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    *,
    sans: list[str] | None = None,
    cns: list[str] | None = None,
) -> tuple[x509.Certificate, bytes, str, bytes]:
    now = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)
    expires = now + datetime.timedelta(hours=2)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attrs = [
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Google, Inc"),
    ]
    if cns:
        for cn in cns:
            attrs.append(x509.NameAttribute(NameOID.COMMON_NAME, cn))
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name(attrs))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    )
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName._init_without_validation(san) for san in sans]
            ),
            critical=False,
        )
    cert = builder.sign(ca_key, hashes.SHA256())
    der = cert.public_bytes(serialization.Encoding.DER)
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("UTF-8")
    key_pem = server_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return cert, der, pem, key_pem


def _issue_client_cert(
    ca_cert: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    pub_key_pem: str,
) -> str:
    now = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=5)
    expires = now + datetime.timedelta(hours=2)
    client_pub: CertificatePublicKeyTypes = serialization.load_pem_public_key(
        pub_key_pem.encode("UTF-8")
    )  # type: ignore[assignment]
    cert = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Google Inc"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "Google Cloud SQL Client"),
                ]
            )
        )
        .issuer_name(ca_cert.subject)
        .public_key(client_pub)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("UTF-8")


async def _make_server_ctx(
    ca_pem: str, server_cert_pem: str, server_key_pem: bytes
) -> ssl.SSLContext:
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    srv_ctx.verify_mode = ssl.CERT_REQUIRED
    async with AsyncTemporaryDirectory() as tmpdir:
        ca_file, cert_file, key_file = await write_to_file(
            tmpdir, ca_pem, server_cert_pem, server_key_pem
        )
        srv_ctx.load_cert_chain(cert_file, keyfile=key_file)
        srv_ctx.load_verify_locations(cafile=ca_file)
    return srv_ctx


def test_helper_functions() -> None:
    assert normalize_dns_name("DB.Example.COM.") == "db.example.com"
    assert normalize_dns_name("db.example.com..") == "db.example.com."
    assert normalize_dns_name(".") == ""
    assert normalize_dns_name("") == ""

    assert is_cas_managed_certificate("GOOGLE_MANAGED_CAS_CA") is True
    assert is_cas_managed_certificate("CUSTOMER_MANAGED_CAS_CA") is True
    assert is_cas_managed_certificate("FUTURE_SHARED_CA_MODE") is True
    assert is_cas_managed_certificate("GOOGLE_MANAGED_INTERNAL_CA") is False
    assert is_cas_managed_certificate("CA_MODE_UNSPECIFIED") is False
    assert is_cas_managed_certificate("") is False

    assert is_authorized_domain_name(
        "DB.EXAMPLE.COM.", ("abc.sql.goog", "db.example.com")
    )
    assert is_authorized_domain_name("abc.sql.goog", (), dns_name="abc.sql.goog.")
    assert not is_authorized_domain_name(".", ("abc.sql.goog",))
    assert not is_authorized_domain_name("abc.sql.goog..", ("abc.sql.goog",))
    assert not is_authorized_domain_name("evil.example.com", ("abc.sql.goog",))

    assert is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
    )
    assert is_temporary_sql_server_global_primary_exception(
        "PRIMARY.123456789.3DSAHUFQB8JG4.GLOBAL.SQL-PSA-AUTOPUSH.GOOG.",
        "SQLSERVER_2022_ENTERPRISE",
        dns_names=("abcde.3dsahufqb8jg4.us-central1.sql-psa-autopush.goog.",),
        is_cas=True,
    )
    assert is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
        dns_name="abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",
        is_cas=True,
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
        dns_names=("abcde.otherproj9999.us-central1.sql-psa.goog",),
        is_cas=True,
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
        dns_names=(),
        is_cas=True,
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
        dns_names=("abcde.3dsahufqb8jg4.global.sql-psa.goog",),
        is_cas=True,
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "POSTGRES_15",
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "MYSQL_8_0",
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "db.example-customer.com",
        "SQLSERVER_2022_ENTERPRISE",
    )
    assert not is_temporary_sql_server_global_primary_exception(
        "evil.primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
        "SQLSERVER_2022_ENTERPRISE",
    )


@pytest.mark.parametrize(
    ("desc", "conn_name", "server_ca_mode", "dns_name", "dns_names", "sans", "cns", "valid"),
    [
        (
            "authorized domain matches trailing-dot SAN on GOOGLE_MANAGED_CAS_CA",
            ConnectionName("proj", "us-central1", "inst", "abc.us-central1.sql.goog"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            None,
            True,
        ),
        (
            "authorized write endpoint matches case-insensitively with trailing dot",
            ConnectionName(
                "proj", "us-central1", "inst", "WRITE.US-CENTRAL1.SQL-PSC.GOOG."
            ),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog", "write.us-central1.sql-psc.goog"),
            ["abc.us-central1.sql.goog.", "write.us-central1.sql-psc.goog."],
            None,
            True,
        ),
        (
            "authorized custom SAN succeeds on CUSTOMER_MANAGED_CAS_CA even when dns_name empty",
            ConnectionName("proj", "us-central1", "inst", "db.example-customer.com"),
            "CUSTOMER_MANAGED_CAS_CA",
            "",
            ("db.example-customer.com",),
            ["db.example-customer.com"],
            None,
            True,
        ),
        (
            "unauthorized domain rejected on GOOGLE_MANAGED_CAS_CA even if peer cert SAN matches",
            ConnectionName(
                "proj", "us-central1", "victim", "attacker.us-central1.sql.goog"
            ),
            "GOOGLE_MANAGED_CAS_CA",
            "victim.us-central1.sql.goog",
            ("victim.us-central1.sql.goog",),
            ["attacker.us-central1.sql.goog."],
            None,
            False,
        ),
        (
            "unauthorized domain rejected on CUSTOMER_MANAGED_CAS_CA even if peer cert SAN matches",
            ConnectionName(
                "proj", "us-central1", "victim", "attacker.example-customer.com"
            ),
            "CUSTOMER_MANAGED_CAS_CA",
            "victim.us-central1.sql.goog",
            ("victim.us-central1.sql.goog", "victim.example-customer.com"),
            ["attacker.example-customer.com"],
            None,
            False,
        ),
        (
            "unauthorized domain rejected on CAS even if peer cert has matching CN (fail closed)",
            ConnectionName(
                "proj", "us-central1", "victim", "unlisted.example-customer.com"
            ),
            "CUSTOMER_MANAGED_CAS_CA",
            "victim.us-central1.sql.goog",
            ("victim.us-central1.sql.goog",),
            ["unlisted.example-customer.com"],
            ["proj:victim"],
            False,
        ),
        (
            "unauthorized domain rejected on unknown future CAS mode",
            ConnectionName("proj", "us-central1", "victim", "unlisted.example.com"),
            "FUTURE_SHARED_CA_MODE",
            "victim.us-central1.sql.goog",
            ("victim.us-central1.sql.goog",),
            ["unlisted.example.com"],
            ["proj:victim"],
            False,
        ),
        (
            "double-dot configured domain rejected on CAS",
            ConnectionName(
                "proj", "us-central1", "inst", "abc.us-central1.sql.goog.."
            ),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            None,
            False,
        ),
        (
            "double-dot cert SAN rejected against valid domain",
            ConnectionName("proj", "us-central1", "inst", "abc.us-central1.sql.goog"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog.."],
            None,
            False,
        ),
        (
            "root dot domain rejected on CAS",
            ConnectionName("proj", "us-central1", "inst", "."),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            None,
            False,
        ),
        (
            "unauthorized custom TXT domain falls back to CN on GOOGLE_MANAGED_INTERNAL_CA",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            True,
        ),
        (
            "unauthorized domain on GOOGLE_MANAGED_INTERNAL_CA ignores matching SAN when CN mismatches",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["custom-txt.example.com"],
            ["other-proj:other-inst"],
            False,
        ),
        (
            "unauthorized custom TXT domain falls back to CN on CA_MODE_UNSPECIFIED",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "CA_MODE_UNSPECIFIED",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            True,
        ),
        (
            "ICN mode matches trailing-dot SAN on CAS cert without CN",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["abc.us-central1.sql.goog."],
            None,
            True,
        ),
        (
            "ICN mode rejects mismatched SAN on CAS cert without CN",
            ConnectionName("proj", "us-central1", "victim"),
            "GOOGLE_MANAGED_CAS_CA",
            "victim.us-central1.sql.goog",
            ("victim.us-central1.sql.goog",),
            ["attacker.us-central1.sql.goog."],
            None,
            False,
        ),
        (
            "ICN mode falls back to CN when SAN missing (legacy cert)",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            None,
            ["proj:inst"],
            True,
        ),
        (
            "ICN mode with no DNS metadata verifies CN",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "",
            (),
            None,
            ["proj:inst"],
            True,
        ),
        (
            "ICN mode rejects multiple CNs even if one matches",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "",
            (),
            None,
            ["proj:inst", "evil:inst"],
            False,
        ),
        (
            "CAS domain-name SAN mismatch skips CN fallback",
            ConnectionName("proj", "us-central1", "inst", "abc.us-central1.sql.goog"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["other.us-central1.sql.goog."],
            ["proj:inst"],
            False,
        ),
        (
            "CAS ICN SAN mismatch skips CN fallback",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            ["other.us-central1.sql.goog."],
            ["proj:inst"],
            False,
        ),
        (
            "CAS ICN empty DNS names skips CN fallback",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_CAS_CA",
            "",
            (),
            None,
            ["proj:inst"],
            False,
        ),
        (
            "ICN mode matches secondary entry in dns_names when primary absent from SAN",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_CAS_CA",
            "primary.us-central1.sql.goog",
            ("primary.us-central1.sql.goog", "secondary.us-central1.sql-psc.goog"),
            ["secondary.us-central1.sql-psc.goog."],
            None,
            True,
        ),
        (
            "ICN mode matches secondary entry when dns_name is empty and skips empty/root-dot",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("", ".", "primary.us-central1.sql.goog", "secondary.us-central1.sql.goog"),
            ["secondary.us-central1.sql.goog"],
            None,
            True,
        ),
    ],
)
def test_verify_peer_certificate_matrix(
    desc: str,
    conn_name: ConnectionName,
    server_ca_mode: str,
    dns_name: str,
    dns_names: tuple[str, ...],
    sans: list[str] | None,
    cns: list[str] | None,
    valid: bool,
) -> None:
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(ca_cert, ca_key, sans=sans, cns=cns)

    if valid:
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode=server_ca_mode,
            dns_name=dns_name,
            dns_names=dns_names,
        )
    else:
        with pytest.raises(ssl.SSLCertVerificationError):
            verify_peer_certificate(
                der,
                conn_name=conn_name,
                server_ca_mode=server_ca_mode,
                dns_name=dns_name,
                dns_names=dns_names,
            )


def test_verify_peer_certificate_missing_and_invalid_der() -> None:
    conn_name = ConnectionName("proj", "us-central1", "inst")
    with pytest.raises(ssl.SSLCertVerificationError, match="missing"):
        verify_peer_certificate(None, conn_name=conn_name)
    with pytest.raises(ssl.SSLCertVerificationError, match="Failed to parse"):
        verify_peer_certificate(b"not-a-der-cert", conn_name=conn_name)

    unconfigured = _CloudSQLSSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(ssl.SSLCertVerificationError, match="missing instance"):
        unconfigured._verify_peer_cert(b"anything")


def test_verify_peer_certificate_cas_and_icn_candidate_errors() -> None:
    ca_cert, ca_key, _ = _build_ca()
    conn_icn = ConnectionName("proj", "us-central1", "inst")
    _, cn_only_der, _, _ = _issue_server_cert(ca_cert, ca_key, cns=["proj:inst"])

    with pytest.raises(
        ssl.SSLCertVerificationError,
        match="Instance metadata has no DNS name for proj:us-central1:inst",
    ):
        verify_peer_certificate(
            cn_only_der,
            conn_name=conn_icn,
            server_ca_mode="GOOGLE_MANAGED_CAS_CA",
            dns_name="",
            dns_names=(),
        )

    with pytest.raises(
        ssl.SSLCertVerificationError,
        match="Instance metadata has no DNS name for proj:us-central1:inst",
    ):
        verify_peer_certificate(
            cn_only_der,
            conn_name=conn_icn,
            server_ca_mode="CUSTOMER_MANAGED_CAS_CA",
            dns_name=".",
            dns_names=("", "."),
        )

    with pytest.raises(ssl.SSLCertVerificationError) as exc_info:
        verify_peer_certificate(
            cn_only_der,
            conn_name=conn_icn,
            server_ca_mode="GOOGLE_MANAGED_CAS_CA",
            dns_name="first.us-central1.sql.goog",
            dns_names=(
                "FIRST.US-CENTRAL1.SQL.GOOG.",
                "second.us-central1.sql-psc.goog",
            ),
        )
    err_msg = str(exc_info.value)
    assert "expected name" in err_msg
    assert "first.us-central1.sql.goog" in err_msg
    assert "second.us-central1.sql-psc.goog" in err_msg

    warnings: list[tuple[str, str]] = []
    conn_domain = ConnectionName("proj", "us-central1", "inst", "db.example.com")
    with pytest.raises(ssl.SSLCertVerificationError, match="expected name"):
        verify_peer_certificate(
            cn_only_der,
            conn_name=conn_domain,
            server_ca_mode="CUSTOMER_MANAGED_CAS_CA",
            dns_name="first.us-central1.sql.goog",
            dns_names=("first.us-central1.sql.goog", "db.example.com"),
            on_cn_fallback=lambda d, i: warnings.append((d, i)),
        )
    assert warnings == []


def test_tls_server_hostname_suppresses_unauthorized_sni() -> None:
    exp = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)

    authorized = ConnectionInfo(
        ConnectionName("proj", "us-central1", "inst", "db.example.com."),
        "cert",
        "ca",
        b"key",
        {},
        "POSTGRES_15",
        exp,
        server_ca_mode="CUSTOMER_MANAGED_CAS_CA",
        dns_name="abc.us-central1.sql.goog",
        dns_names=("abc.us-central1.sql.goog", "db.example.com"),
    )
    assert authorized.tls_server_hostname("127.0.0.1") == "db.example.com"

    unauthorized = ConnectionInfo(
        ConnectionName("proj", "us-central1", "inst", "unlisted.example.com"),
        "cert",
        "ca",
        b"key",
        {},
        "POSTGRES_15",
        exp,
        server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
        dns_name="abc.us-central1.sql.goog",
        dns_names=("abc.us-central1.sql.goog",),
    )
    assert unauthorized.tls_server_hostname("127.0.0.1") is None

    icn_only = ConnectionInfo(
        ConnectionName("proj", "us-central1", "inst"),
        "cert",
        "ca",
        b"key",
        {},
        "POSTGRES_15",
        exp,
        server_ca_mode="GOOGLE_MANAGED_CAS_CA",
        dns_name="abc.us-central1.sql.goog",
        dns_names=("abc.us-central1.sql.goog",),
    )
    assert icn_only.tls_server_hostname("127.0.0.1") == "abc.us-central1.sql.goog"

    sqlserver_global = ConnectionInfo(
        ConnectionName(
            "proj",
            "us-central1",
            "inst",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog.",
        ),
        "cert",
        "ca",
        b"key",
        {},
        "SQLSERVER_2022_ENTERPRISE",
        exp,
        server_ca_mode="GOOGLE_MANAGED_CAS_CA",
        dns_name="abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",
        dns_names=("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
    )
    assert (
        sqlserver_global.tls_server_hostname("127.0.0.1")
        == "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog"
    )

    sqlserver_global_empty_cas = ConnectionInfo(
        ConnectionName(
            "proj",
            "us-central1",
            "inst",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog.",
        ),
        "cert",
        "ca",
        b"key",
        {},
        "SQLSERVER_2022_ENTERPRISE",
        exp,
        server_ca_mode="GOOGLE_MANAGED_CAS_CA",
        dns_name="",
        dns_names=(),
    )
    assert sqlserver_global_empty_cas.tls_server_hostname("127.0.0.1") is None

    sqlserver_global_other_project = ConnectionInfo(
        ConnectionName(
            "proj",
            "us-central1",
            "inst",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog.",
        ),
        "cert",
        "ca",
        b"key",
        {},
        "SQLSERVER_2022_ENTERPRISE",
        exp,
        server_ca_mode="GOOGLE_MANAGED_CAS_CA",
        dns_name="abcde.otherproj9999.us-central1.sql-psa.goog",
        dns_names=("abcde.otherproj9999.us-central1.sql-psa.goog",),
    )
    assert sqlserver_global_other_project.tls_server_hostname("127.0.0.1") is None


@pytest.mark.parametrize(
    (
        "desc",
        "domain_name",
        "database_version",
        "server_ca_mode",
        "dns_name",
        "dns_names",
        "sans",
        "valid",
    ),
    [
        (
            "SQL Server globalPrimaryDnsName allowed with matching project label under CAS",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog.",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            True,
        ),
        (
            "SQL Server autopush globalPrimaryDnsName allowed case-insensitively with trailing dot",
            "PRIMARY.123456789.3DSAHUFQB8JG4.GLOBAL.SQL-PSA-AUTOPUSH.GOOG.",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa-autopush.goog.",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa-autopush.goog."],
            True,
        ),
        (
            "SQL Server globalPrimaryDnsName matches regional dns_name when dns_names empty",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "abcde.3dsahufqb8jg4.us-central1.sql.goog",
            (),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            True,
        ),
        (
            "SQL Server globalPrimaryDnsName rejected on mismatched project label under CAS",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.otherproj9999.us-central1.sql-psa.goog",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server globalPrimaryDnsName rejected on mismatched project label under internal CA",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_INTERNAL_CA",
            "",
            ("abcde.otherproj9999.us-central1.sql-psa.goog",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server globalPrimaryDnsName rejected with empty dnsNames under CAS",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            (),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server globalPrimaryDnsName allowed with empty dnsNames under internal CA when SAN matches",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_INTERNAL_CA",
            "",
            (),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            True,
        ),
        (
            "SQL Server globalPrimaryDnsName rejected with global-only dnsNames under CAS",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.global.sql-psa.goog",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server globalPrimaryDnsName still rejects mismatched SAN",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
            ["primary.999999999.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server custom domain not in metadata still rejected under CAS",
            "db.example-customer.com",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
            ["db.example-customer.com"],
            False,
        ),
        (
            "Postgres does not get SQL Server globalPrimaryDnsName exception",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "POSTGRES_15",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "MySQL does not get SQL Server globalPrimaryDnsName exception",
            "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "MYSQL_8_0",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
            ["primary.123456789.3dsahufqb8jg4.global.sql-psa.goog."],
            False,
        ),
        (
            "SQL Server extra subdomain prefix of globalPrimaryDnsName rejected under CAS",
            "extra.primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            "SQLSERVER_2022_ENTERPRISE",
            "GOOGLE_MANAGED_CAS_CA",
            "",
            ("abcde.3dsahufqb8jg4.us-central1.sql-psa.goog",),
            ["extra.primary.123456789.3dsahufqb8jg4.global.sql-psa.goog"],
            False,
        ),
    ],
)
def test_verify_peer_certificate_sqlserver_temporary_exception(
    desc: str,
    domain_name: str,
    database_version: str,
    server_ca_mode: str,
    dns_name: str,
    dns_names: tuple[str, ...],
    sans: list[str],
    valid: bool,
) -> None:
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(ca_cert, ca_key, sans=sans)
    conn_name = ConnectionName("proj", "us-central1", "inst", domain_name)

    if valid:
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode=server_ca_mode,
            dns_name=dns_name,
            dns_names=dns_names,
            database_version=database_version,
        )
    else:
        with pytest.raises(ssl.SSLCertVerificationError):
            verify_peer_certificate(
                der,
                conn_name=conn_name,
                server_ca_mode=server_ca_mode,
                dns_name=dns_name,
                dns_names=dns_names,
                database_version=database_version,
            )


def test_unauthorized_google_managed_domain_rejected_on_internal_ca_despite_cn() -> None:
    """CNAME poisoning to a rogue GOOGLE_MANAGED_INTERNAL_CA instance must fail closed."""
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert,
        ca_key,
        cns=["attacker-proj:rogue-inst"],
        sans=["rogue.99999.us-central1.sql.goog"],
    )
    conn_name = ConnectionName(
        "attacker-proj",
        "us-central1",
        "rogue-inst",
        "write.victim-cluster.global.sql-psc.goog",
    )
    with pytest.raises(ssl.SSLCertVerificationError, match="not listed"):
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
            dns_name="rogue.99999.us-central1.sql.goog",
            dns_names=("rogue.99999.us-central1.sql.goog",),
        )


def test_unauthorized_google_managed_regional_dns_rejected_on_unspecified_ca() -> None:
    """Unauthorized *.sql-psa.goog domain must fail closed even when serverCaMode is unspecified."""
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert,
        ca_key,
        cns=["attacker-proj:rogue-inst"],
        sans=["rogue.99999.us-central1.sql.goog"],
    )
    conn_name = ConnectionName(
        "attacker-proj",
        "us-central1",
        "rogue-inst",
        "victim.12345.us-central1.sql-psa.goog.",
    )
    with pytest.raises(ssl.SSLCertVerificationError, match="not listed"):
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode="CA_MODE_UNSPECIFIED",
            dns_name="rogue.99999.us-central1.sql.goog",
            dns_names=("rogue.99999.us-central1.sql.goog",),
        )


def test_authorized_google_managed_psa_dns_on_internal_ca_falls_back_to_cn() -> None:
    """Legitimate GOOGLE_MANAGED_INTERNAL_CA instance with authorized psaDnsName may fall back to CN."""
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert,
        ca_key,
        cns=["proj:inst"],
        sans=[],
    )
    conn_name = ConnectionName(
        "proj",
        "us-central1",
        "inst",
        "abcde.12345.us-central1.sql-psa.goog",
    )
    verify_peer_certificate(
        der,
        conn_name=conn_name,
        server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
        dns_name="abcde.12345.us-central1.sql-psa.goog",
        dns_names=("abcde.12345.us-central1.sql-psa.goog",),
    )


def test_sql_server_temp_exception_on_internal_ca_rejects_cn_fallback() -> None:
    """Temporary SQL Server globalPrimaryDnsName exception must require SAN match with no CN fallback."""
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert,
        ca_key,
        cns=["attacker-proj:rogue-sqlserver"],
        sans=[],
    )
    conn_name = ConnectionName(
        "attacker-proj",
        "us-central1",
        "rogue-sqlserver",
        "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
    )
    with pytest.raises(ssl.SSLCertVerificationError, match="expected name"):
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
            dns_name="",
            dns_names=(),
            database_version="SQLSERVER_2022_ENTERPRISE",
        )


@pytest.mark.asyncio
async def test_tls_handshake_asyncpg_and_sync_trailing_dot_and_shared_cas_attack() -> None:
    """End-to-end TLS 1.3 mTLS tests verifying:
    1. Trailing-dot SAN succeeds over both asyncpg (wrap_bio/SSLObject) and sync wrap_socket.
    2. Shared-CAS cross-instance impersonation fails during handshake with 0 app bytes sent.
    """
    ca_cert, ca_key, ca_pem = _build_ca()
    # Rogue/attacker server signed by the SAME shared CAS CA, carrying attacker's SAN with trailing dot
    _, _, attacker_cert_pem, attacker_key_pem = _issue_server_cert(
        ca_cert, ca_key, sans=["attacker.us-central1.sql.goog."]
    )
    server_ctx = await _make_server_ctx(ca_pem, attacker_cert_pem, attacker_key_pem)

    received_app_bytes: list[bytes] = []

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            with contextlib.suppress(TimeoutError, OSError):
                data = await asyncio.wait_for(reader.read(64), timeout=0.5)
                if data:
                    received_app_bytes.append(data)
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0, ssl=server_ctx)
    port = server.sockets[0].getsockname()[1]

    priv_pem, pub_pem = await generate_keys()
    client_cert = _issue_client_cert(ca_cert, ca_key, pub_pem)
    exp = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)

    try:
        # 1. Shared CAS impersonation via asyncpg direct_tls=True:
        # Client configured domain attacker.us-central1.sql.goog resolved to victim instance
        # whose authoritative metadata only contains victim.us-central1.sql.goog.
        # Server presents a valid cert from the SAME shared CA with SAN=attacker.us-central1.sql.goog.
        victim_info = ConnectionInfo(
            ConnectionName(
                "proj", "us-central1", "victim", "attacker.us-central1.sql.goog"
            ),
            client_cert,
            ca_pem,
            priv_pem,
            {"PRIMARY": ["127.0.0.1"]},
            "POSTGRES_15",
            exp,
            server_ca_mode="GOOGLE_MANAGED_CAS_CA",
            dns_name="victim.us-central1.sql.goog",
            dns_names=("victim.us-central1.sql.goog",),
        )
        victim_ctx = await victim_info.create_ssl_context()

        with pytest.raises(ssl.SSLCertVerificationError, match="not listed"):
            await asyncpg.connect(
                user="secret_user",
                password="secret_password",
                database="secret_db",
                host="127.0.0.1",
                port=port,
                ssl=victim_ctx,
                direct_tls=True,
            )
        await asyncio.sleep(0.1)
        assert received_app_bytes == [], (
            "Rogue server must receive 0 application bytes on rejected handshake"
        )

        # 2. Shared CAS impersonation via sync wrap_socket (pymysql/pg8000/pytds/psycopg path)
        def run_sync_dial(ctx: ssl.SSLContext) -> None:
            raw = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                with ctx.wrap_socket(raw, server_hostname=None) as ts:
                    ts.sendall(b"sync-payload")
            finally:
                raw.close()

        with pytest.raises(ssl.SSLCertVerificationError, match="not listed"):
            await asyncio.to_thread(run_sync_dial, victim_ctx)
        await asyncio.sleep(0.1)
        assert received_app_bytes == []

        # 3. ICN mode mismatch (victim dialing by ICN reaches attacker under shared CA)
        victim_icn_info = ConnectionInfo(
            ConnectionName("proj", "us-central1", "victim"),
            client_cert,
            ca_pem,
            priv_pem,
            {"PRIMARY": ["127.0.0.1"]},
            "POSTGRES_15",
            exp,
            server_ca_mode="GOOGLE_MANAGED_CAS_CA",
            dns_name="victim.us-central1.sql.goog",
            dns_names=("victim.us-central1.sql.goog",),
        )
        victim_icn_ctx = await victim_icn_info.create_ssl_context()

        with pytest.raises(ssl.SSLCertVerificationError, match="expected name"):
            await asyncpg.connect(
                user="secret_user",
                password="secret_password",
                database="secret_db",
                host="127.0.0.1",
                port=port,
                ssl=victim_icn_ctx,
                direct_tls=True,
            )
        await asyncio.sleep(0.1)
        assert received_app_bytes == []

        # 4. Authorized dotless domain matching trailing-dot SAN succeeds over asyncpg & sync!
        legit_info = ConnectionInfo(
            ConnectionName(
                "proj", "us-central1", "attacker", "attacker.us-central1.sql.goog"
            ),
            client_cert,
            ca_pem,
            priv_pem,
            {"PRIMARY": ["127.0.0.1"]},
            "POSTGRES_15",
            exp,
            server_ca_mode="GOOGLE_MANAGED_CAS_CA",
            dns_name="attacker.us-central1.sql.goog",
            dns_names=("attacker.us-central1.sql.goog",),
        )
        legit_ctx = await legit_info.create_ssl_context()

        # Sync wrap_socket succeeds and delivers payload
        await asyncio.to_thread(run_sync_dial, legit_ctx)
        await asyncio.sleep(0.1)
        assert b"sync-payload" in b"".join(received_app_bytes)

        # asyncpg passes TLS handshake (fails only because mock server closes instead of speaking Postgres)
        received_app_bytes.clear()
        with pytest.raises(asyncpg.exceptions.ConnectionDoesNotExistError):
            await asyncpg.connect(
                user="legit_user",
                password="pw",
                database="mydb",
                host="127.0.0.1",
                port=port,
                ssl=legit_ctx,
                direct_tls=True,
            )
        await asyncio.sleep(0.1)
        assert len(received_app_bytes) == 1
        assert b"legit_user" in received_app_bytes[0]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    (
        "desc",
        "conn_name",
        "server_ca_mode",
        "dns_name",
        "dns_names",
        "database_version",
        "sans",
        "cns",
        "expect_err",
        "expect_warn",
    ),
    [
        (
            "unauthorized custom domain on GOOGLE_MANAGED_INTERNAL_CA warns on CN fallback",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            False,
            True,
        ),
        (
            "unauthorized custom domain on CA_MODE_UNSPECIFIED warns on CN fallback",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "CA_MODE_UNSPECIFIED",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            False,
            True,
        ),
        (
            "authorized domain missing SAN falls back to CN and warns",
            ConnectionName(
                "proj", "us-central1", "inst", "abcde.12345.us-central1.sql-psa.goog"
            ),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abcde.12345.us-central1.sql-psa.goog",
            ("abcde.12345.us-central1.sql-psa.goog",),
            "POSTGRES_15",
            [],
            ["proj:inst"],
            False,
            True,
        ),
        (
            "authorized domain matching SAN does not warn",
            ConnectionName("proj", "us-central1", "inst", "abc.us-central1.sql.goog"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            False,
            False,
        ),
        (
            "plain ICN connection falling back to CN does not warn",
            ConnectionName("proj", "us-central1", "inst"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            None,
            ["proj:inst"],
            False,
            False,
        ),
        (
            "unauthorized custom domain rejected on CAS does not warn",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "GOOGLE_MANAGED_CAS_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["custom-txt.example.com"],
            ["proj:inst"],
            True,
            False,
        ),
        (
            "unauthorized google-managed domain rejected on internal CA does not warn",
            ConnectionName(
                "proj", "us-central1", "inst", "victim.12345.us-central1.sql-psa.goog"
            ),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["abc.us-central1.sql.goog."],
            ["proj:inst"],
            True,
            False,
        ),
        (
            "unauthorized custom domain with CN mismatch fails and does not warn",
            ConnectionName("proj", "us-central1", "inst", "custom-txt.example.com"),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "abc.us-central1.sql.goog",
            ("abc.us-central1.sql.goog",),
            "POSTGRES_15",
            ["abc.us-central1.sql.goog."],
            ["other:inst"],
            True,
            False,
        ),
        (
            "temporary SQL Server exception without SAN fails and does not warn",
            ConnectionName(
                "proj",
                "us-central1",
                "inst",
                "primary.123456789.3dsahufqb8jg4.global.sql-psa.goog",
            ),
            "GOOGLE_MANAGED_INTERNAL_CA",
            "",
            (),
            "SQLSERVER_2022_ENTERPRISE",
            [],
            ["proj:inst"],
            True,
            False,
        ),
    ],
)
def test_verify_peer_certificate_cn_fallback_warning(
    desc: str,
    conn_name: ConnectionName,
    server_ca_mode: str,
    dns_name: str,
    dns_names: tuple[str, ...],
    database_version: str,
    sans: list[str] | None,
    cns: list[str] | None,
    expect_err: bool,
    expect_warn: bool,
) -> None:
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(ca_cert, ca_key, sans=sans, cns=cns)
    warnings: list[tuple[str, str]] = []

    def record_warning(domain: str, instance: str) -> None:
        warnings.append((domain, instance))

    if expect_err:
        with pytest.raises(ssl.SSLCertVerificationError):
            verify_peer_certificate(
                der,
                conn_name=conn_name,
                server_ca_mode=server_ca_mode,
                dns_name=dns_name,
                dns_names=dns_names,
                database_version=database_version,
                on_cn_fallback=record_warning,
            )
    else:
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode=server_ca_mode,
            dns_name=dns_name,
            dns_names=dns_names,
            database_version=database_version,
            on_cn_fallback=record_warning,
        )

    if expect_warn:
        assert warnings == [
            (conn_name.domain_name, conn_name.get_connection_string())
        ]
    else:
        assert warnings == []


def test_verify_peer_certificate_default_cn_fallback_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ca_cert, ca_key, _ = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert, ca_key, sans=["abc.us-central1.sql.goog."], cns=["proj:inst"]
    )
    conn_name = ConnectionName("proj", "us-central1", "inst", "custom.example.com")

    with caplog.at_level(
        logging.WARNING, logger="google.cloud.sql.connector.tls_verify"
    ):
        verify_peer_certificate(
            der,
            conn_name=conn_name,
            server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
            dns_name="abc.us-central1.sql.goog",
            dns_names=("abc.us-central1.sql.goog",),
        )

    expected_msg = format_cn_fallback_warning("custom.example.com", "proj:us-central1:inst")
    warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warning_msgs == [expected_msg]


@pytest.mark.asyncio
async def test_connection_info_create_ssl_context_threads_on_cn_fallback() -> None:
    ca_cert, ca_key, ca_pem = _build_ca()
    _, der, _, _ = _issue_server_cert(
        ca_cert, ca_key, sans=["abc.us-central1.sql.goog."], cns=["proj:inst"]
    )
    priv_pem, pub_pem = await generate_keys()
    client_cert = _issue_client_cert(ca_cert, ca_key, pub_pem)
    exp = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    conn_info = ConnectionInfo(
        ConnectionName("proj", "us-central1", "inst", "custom.example.com"),
        client_cert,
        ca_pem,
        priv_pem,
        {"PRIMARY": ["127.0.0.1"]},
        "POSTGRES_15",
        exp,
        server_ca_mode="GOOGLE_MANAGED_INTERNAL_CA",
        dns_name="abc.us-central1.sql.goog",
        dns_names=("abc.us-central1.sql.goog",),
    )
    observed: list[tuple[str, str]] = []
    ctx = await conn_info.create_ssl_context(
        on_cn_fallback=lambda domain, instance: observed.append((domain, instance))
    )
    assert isinstance(ctx, _CloudSQLSSLContext)
    ctx._verify_peer_cert(der)
    assert observed == [("custom.example.com", "proj:us-central1:inst")]
