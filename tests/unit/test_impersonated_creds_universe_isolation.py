# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Loopback TLS and unit regression tests for impersonated_credentials universe isolation."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import ExitStack
import datetime
import http.server
import ipaddress
import json
import os
import pathlib
import socket
import ssl
import tempfile
import threading
from typing import Any
from unittest.mock import patch

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from google.auth import impersonated_credentials
from google.oauth2 import credentials as oauth2_credentials
import pytest
import requests
import urllib3.util.connection

from google.cloud.sql.connector import Connector

SOVEREIGN_UNIVERSE = "apis-tpclp.goog"
SOVEREIGN_STS_HOST = "sts.apis-tpclp.goog"
SOVEREIGN_IAM_HOST = "iamcredentials.apis-tpclp.goog"
SOVEREIGN_MTLS_IAM_HOST = "iamcredentials.mtls.apis-tpclp.goog"
SOVEREIGN_SQLADMIN_HOST = "sqladmin.apis-tpclp.goog"
SPOOFED_IAM_HOST = "iamcredentials.googleapis.com.evil.example"
GDU_IAM_HOST = "iamcredentials.googleapis.com"
GDU_MTLS_IAM_HOST = "iamcredentials.mtls.googleapis.com"
GDU_SQLADMIN_HOST = "sqladmin.googleapis.com"
TARGET_PRINCIPAL = "tpc-target@tpc-proj.iam.gserviceaccount.com"
INTERCEPTED_HOSTS = frozenset(
    {
        SOVEREIGN_STS_HOST,
        SOVEREIGN_IAM_HOST,
        SOVEREIGN_MTLS_IAM_HOST,
        SOVEREIGN_SQLADMIN_HOST,
        SPOOFED_IAM_HOST,
        GDU_IAM_HOST,
        GDU_MTLS_IAM_HOST,
        GDU_SQLADMIN_HOST,
    }
)
SQLADMIN_SCOPES = ["https://www.googleapis.com/auth/sqlservice.admin"]


def _generate_loopback_tls_bundle(
    cert_dir: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Generates a self-signed Root CA and multi-SAN leaf cert for loopback HTTPS."""
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Loopback Test Root CA")]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, GDU_SQLADMIN_HOST)]
    )
    sans: list[x509.GeneralName] = [
        x509.DNSName(host) for host in sorted(INTERCEPTED_HOSTS)
    ]
    sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = cert_dir / "ca.pem"
    server_cert_pem = cert_dir / "server.pem"
    server_key_pem = cert_dir / "server.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server_cert_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    server_key_pem.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_pem, server_cert_pem, server_key_pem


class _LoopbackTlsServer:
    """Real loopback HTTPS server acting as sovereign STS/IAM and GDU IAM/SQLAdmin."""

    def __init__(self, temp_dir: pathlib.Path) -> None:
        self.ca_pem, server_cert_pem, server_key_pem = _generate_loopback_tls_bundle(
            temp_dir
        )
        self._lock = threading.Lock()
        self.sovereign_sts_hits = 0
        self.sovereign_iam_requests: list[dict[str, str]] = []
        self.spoofed_iam_hits = 0
        self.gdu_iam_requests: list[dict[str, str]] = []
        self.gdu_sqladmin_requests: list[dict[str, str]] = []
        self.sovereign_sqladmin_requests: list[dict[str, str]] = []

        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                del fmt, args

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length) if length > 0 else b""
                host = self.headers.get("Host", "").split(":", 1)[0].lower()
                auth_header = (
                    self.headers.get("Authorization")
                    or self.headers.get("authorization")
                    or ""
                )
                with outer._lock:
                    if host == SOVEREIGN_STS_HOST and self.path == "/v1/oauth/token":
                        outer.sovereign_sts_hits += 1
                        tok = f"fake-tpc-sts-token-{outer.sovereign_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host in (
                        SOVEREIGN_IAM_HOST,
                        SOVEREIGN_MTLS_IAM_HOST,
                    ) and self.path.endswith(":generateAccessToken"):
                        outer.sovereign_iam_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        idx = len(outer.sovereign_iam_requests)
                        self._send_json(
                            200,
                            {
                                "accessToken": f"fake-tpc-impersonated-token-{idx}",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host == SPOOFED_IAM_HOST and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.spoofed_iam_hits += 1
                        self._send_json(
                            200,
                            {
                                "accessToken": "fake-spoofed-impersonated-token-1",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host in (GDU_IAM_HOST, GDU_MTLS_IAM_HOST) and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.gdu_iam_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        self._send_json(
                            401,
                            {
                                "error": {
                                    "code": 401,
                                    "message": "Invalid cross-universe credentials",
                                }
                            },
                        )
                        return
                    if host == GDU_SQLADMIN_HOST:
                        outer.gdu_sqladmin_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        self._send_json(
                            401,
                            {
                                "error": {
                                    "code": 401,
                                    "message": "Invalid cross-universe SQLAdmin token",
                                }
                            },
                        )
                        return
                self._send_json(404, {"error": "unknown endpoint"})

            def do_GET(self) -> None:
                host = self.headers.get("Host", "").split(":", 1)[0].lower()
                auth_header = (
                    self.headers.get("Authorization")
                    or self.headers.get("authorization")
                    or ""
                )
                with outer._lock:
                    if host == GDU_SQLADMIN_HOST:
                        outer.gdu_sqladmin_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        self._send_json(
                            401,
                            {
                                "error": {
                                    "code": 401,
                                    "message": "Invalid cross-universe SQLAdmin token",
                                }
                            },
                        )
                        return
                    if host == SOVEREIGN_SQLADMIN_HOST:
                        outer.sovereign_sqladmin_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        self._send_json(
                            403,
                            {
                                "error": {
                                    "code": 403,
                                    "message": "Reached sovereign SQLAdmin endpoint",
                                }
                            },
                        )
                        return
                self._send_json(404, {"error": "not found"})

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_ctx.load_cert_chain(
            certfile=str(server_cert_pem), keyfile=str(server_key_pem)
        )
        self._httpd.socket = tls_ctx.wrap_socket(self._httpd.socket, server_side=True)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


class _ImpersonationHarness:
    """Manages impersonated_service_account ADC files and loopback TLS server."""

    def __init__(self, temp_dir: pathlib.Path, server: _LoopbackTlsServer) -> None:
        self.temp_dir = temp_dir
        self.server = server

    def write_impersonated_adc(
        self,
        *,
        impersonation_host: str = SOVEREIGN_IAM_HOST,
        top_universe: Any = SOVEREIGN_UNIVERSE,
        source_universe: Any = None,
        quota_project_id: str | None = None,
        adc_path: pathlib.Path | None = None,
        set_env: bool = True,
    ) -> pathlib.Path:
        source_cfg: dict[str, Any] = {
            "type": "external_account_authorized_user",
            "audience": "//iam.googleapis.com/locations/global/workforcePools/tpc-pool/providers/tpc-prov",
            "refresh_token": "tpc-wfif-refresh-secret",
            "token_url": f"https://{SOVEREIGN_STS_HOST}/v1/oauth/token",
            "client_id": "tpc-client-id",
            "client_secret": "tpc-client-secret",
        }
        if source_universe is not None:
            source_cfg["universe_domain"] = source_universe
        payload: dict[str, Any] = {
            "type": "impersonated_service_account",
            "service_account_impersonation_url": (
                f"https://{impersonation_host}/v1/projects/-/serviceAccounts/"
                f"{TARGET_PRINCIPAL}:generateAccessToken"
            ),
            "source_credentials": source_cfg,
        }
        if top_universe is not None:
            payload["universe_domain"] = top_universe
        if quota_project_id is not None:
            payload["quota_project_id"] = quota_project_id
        target_file = adc_path or (self.temp_dir / "impersonated_adc.json")
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_text(json.dumps(payload), encoding="utf-8")
        if set_env:
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(target_file)
        return target_file


@pytest.fixture
def impersonation_harness() -> Generator[_ImpersonationHarness, None, None]:
    """Sets up loopback TLS interception for urllib3, socket, and aiohttp."""
    with ExitStack() as stack:
        tmp_str = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="csql_imp_univ_")
        )
        temp_dir = pathlib.Path(tmp_str)
        server = _LoopbackTlsServer(temp_dir)
        stack.callback(server.close)

        real_create_conn = urllib3.util.connection.create_connection

        def _loopback_create_conn(
            address: tuple[str, int], *args: Any, **kwargs: Any
        ) -> Any:
            host, port = address
            if host.lower() in INTERCEPTED_HOSTS:
                return real_create_conn(("127.0.0.1", server.port), *args, **kwargs)
            return real_create_conn((host, port), *args, **kwargs)

        stack.enter_context(
            patch.object(
                urllib3.util.connection,
                "create_connection",
                side_effect=_loopback_create_conn,
            )
        )
        req_urllib3_util = getattr(
            getattr(getattr(requests, "packages", None), "urllib3", None), "util", None
        )
        if (
            req_urllib3_util is not None
            and hasattr(req_urllib3_util, "connection")
            and req_urllib3_util.connection is not urllib3.util.connection
        ):
            stack.enter_context(
                patch.object(
                    req_urllib3_util.connection,
                    "create_connection",
                    side_effect=_loopback_create_conn,
                )
            )

        real_getaddrinfo = socket.getaddrinfo
        loopback_port = server.port

        def _loopback_getaddrinfo(
            host: Any, port: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if isinstance(host, str) and host.lower() in INTERCEPTED_HOSTS:
                mapped_port = loopback_port if port in (443, "443", "https") else port
                return real_getaddrinfo("127.0.0.1", mapped_port, *args, **kwargs)
            return real_getaddrinfo(host, port, *args, **kwargs)

        stack.enter_context(
            patch.object(socket, "getaddrinfo", side_effect=_loopback_getaddrinfo)
        )

        real_create_default_ctx = ssl.create_default_context
        ca_pem_str = str(server.ca_pem)

        def _loopback_ssl_ctx(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            ctx = real_create_default_ctx(*args, **kwargs)
            ctx.load_verify_locations(cafile=ca_pem_str)
            return ctx

        stack.enter_context(
            patch.object(ssl, "create_default_context", side_effect=_loopback_ssl_ctx)
        )
        if hasattr(aiohttp, "connector") and hasattr(
            aiohttp.connector, "_SSL_CONTEXT_VERIFIED"
        ):
            per_test_aio_ctx = real_create_default_ctx(cafile=ca_pem_str)
            per_test_aio_ctx.set_alpn_protocols(("http/1.1",))
            stack.enter_context(
                patch.object(
                    aiohttp.connector,
                    "_SSL_CONTEXT_VERIFIED",
                    per_test_aio_ctx,
                )
            )

        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "GOOGLE_CLOUD_PROJECT",
                "GCLOUD_PROJECT",
                "GOOGLE_CLOUD_UNIVERSE_DOMAIN",
                "GOOGLE_CLOUD_QUOTA_PROJECT",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "CLOUDSDK_CONFIG",
            }
        }
        env_clean["REQUESTS_CA_BUNDLE"] = str(server.ca_pem)
        env_clean["SSL_CERT_FILE"] = str(server.ca_pem)
        env_clean["GOOGLE_API_USE_CLIENT_CERTIFICATE"] = "false"
        stack.enter_context(patch.dict(os.environ, env_clean, clear=True))

        yield _ImpersonationHarness(temp_dir, server)


def test_top_level_sovereign_universe_domain_adc_default_connector(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Top-level sovereign universe_domain in impersonated ADC must fail closed on default Connector."""
    impersonation_harness.write_impersonated_adc(
        impersonation_host=SOVEREIGN_IAM_HOST,
        top_universe=SOVEREIGN_UNIVERSE,
    )

    with pytest.raises(ValueError, match="universe domain"):
        Connector(refresh_strategy="lazy")

    assert impersonation_harness.server.sovereign_sts_hits == 0
    assert impersonation_harness.server.gdu_iam_requests == []
    assert impersonation_harness.server.gdu_sqladmin_requests == []


def test_gcloud_well_known_impersonated_adc_guarded(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Well-known gcloud ADC path without GOOGLE_APPLICATION_CREDENTIALS is also validated."""
    gcloud_dir = impersonation_harness.temp_dir / "gcloud_cfg"
    well_known_adc = gcloud_dir / "application_default_credentials.json"
    impersonation_harness.write_impersonated_adc(
        impersonation_host=SOVEREIGN_IAM_HOST,
        top_universe=SOVEREIGN_UNIVERSE,
        adc_path=well_known_adc,
        set_env=False,
    )

    with (
        patch.dict(os.environ, {"CLOUDSDK_CONFIG": str(gcloud_dir)}),
        pytest.raises(ValueError, match="universe domain"),
    ):
        Connector(refresh_strategy="lazy")

    assert impersonation_harness.server.sovereign_sts_hits == 0
    assert impersonation_harness.server.gdu_iam_requests == []


def test_sovereign_impersonation_url_without_top_level_universe_blocked(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Sovereign service_account_impersonation_url without top-level universe_domain must be rejected."""
    impersonation_harness.write_impersonated_adc(
        impersonation_host=SOVEREIGN_IAM_HOST,
        top_universe=None,
    )

    with pytest.raises(ValueError, match="universe domain"):
        Connector(refresh_strategy="lazy")

    assert impersonation_harness.server.sovereign_sts_hits == 0
    assert impersonation_harness.server.gdu_iam_requests == []


def test_conflicting_and_invalid_impersonated_universe_domains_blocked(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Conflicting or malformed universe_domain values in impersonated ADC JSON must fail closed."""
    impersonation_harness.write_impersonated_adc(
        impersonation_host=SOVEREIGN_IAM_HOST,
        top_universe=SOVEREIGN_UNIVERSE,
        source_universe="other-universe.goog",
    )
    with pytest.raises(ValueError, match="Conflicting universe_domain"):
        Connector(universe_domain=SOVEREIGN_UNIVERSE, refresh_strategy="lazy")

    for bad_universe in ("", "   ", 123, ["apis-tpclp.goog"], "bad/domain"):
        impersonation_harness.write_impersonated_adc(
            impersonation_host=SOVEREIGN_IAM_HOST,
            top_universe=bad_universe,
        )
        with pytest.raises(ValueError, match="valid non-empty domain string"):
            Connector(universe_domain=SOVEREIGN_UNIVERSE, refresh_strategy="lazy")


def test_programmatic_iam_endpoint_override_blocked(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Programmatic impersonated credentials with mismatched iam_endpoint_override are rejected."""
    source_user = oauth2_credentials.Credentials(
        token="fake-tpc-user-source-token-1",
        expiry=datetime.datetime(2099, 1, 1),
    )
    creds = impersonated_credentials.Credentials(
        source_credentials=source_user,
        target_principal=TARGET_PRINCIPAL,
        target_scopes=SQLADMIN_SCOPES,
        iam_endpoint_override=(
            f"https://{SOVEREIGN_IAM_HOST}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
    )

    with pytest.raises(ValueError, match="iam_endpoint_override"):
        Connector(credentials=creds, refresh_strategy="lazy")

    assert impersonation_harness.server.sovereign_iam_requests == []
    assert impersonation_harness.server.gdu_sqladmin_requests == []

    # Sovereign Connector must also reject a GDU iam_endpoint_override.
    sovereign_source = oauth2_credentials.Credentials(
        token="fake-tpc-user-source-token-2",
        expiry=datetime.datetime(2099, 1, 1),
        universe_domain=SOVEREIGN_UNIVERSE,
    )
    gdu_override_creds = impersonated_credentials.Credentials(
        source_credentials=sovereign_source,
        target_principal=TARGET_PRINCIPAL,
        target_scopes=SQLADMIN_SCOPES,
        iam_endpoint_override=(
            f"https://{GDU_IAM_HOST}/v1/projects/-/serviceAccounts/"
            f"{TARGET_PRINCIPAL}:generateAccessToken"
        ),
    )
    with pytest.raises(ValueError, match="iam_endpoint_override"):
        Connector(
            credentials=gdu_override_creds,
            universe_domain=SOVEREIGN_UNIVERSE,
            refresh_strategy="lazy",
        )


def test_spoofed_host_blocked_and_matching_sovereign_connector_succeeds(
    impersonation_harness: _ImpersonationHarness,
) -> None:
    """Spoofed impersonation host is blocked, while matching sovereign config isolates all traffic to TPC."""
    impersonation_harness.write_impersonated_adc(
        impersonation_host=SPOOFED_IAM_HOST,
        top_universe=None,
    )
    with pytest.raises(ValueError, match="service_account_impersonation_url"):
        Connector(refresh_strategy="lazy")
    assert impersonation_harness.server.spoofed_iam_hits == 0

    impersonation_harness.write_impersonated_adc(
        impersonation_host=SOVEREIGN_IAM_HOST,
        top_universe=SOVEREIGN_UNIVERSE,
        quota_project_id="tpc-quota-proj",
    )
    with Connector(
        universe_domain=SOVEREIGN_UNIVERSE, refresh_strategy="lazy"
    ) as tpc_conn:
        assert tpc_conn.universe_domain == SOVEREIGN_UNIVERSE
        assert tpc_conn._credentials.universe_domain == SOVEREIGN_UNIVERSE
        assert tpc_conn._credentials.quota_project_id == "tpc-quota-proj"  # type: ignore[attr-defined]
        assert tpc_conn._credentials._target_scopes == SQLADMIN_SCOPES  # type: ignore[attr-defined]

        with pytest.raises(aiohttp.ClientResponseError):
            tpc_conn.connect(
                "tpc-proj:us-central1:tpc-inst",
                "pymysql",
                user="root",
                password="pw",
                db="mydb",
            )

        assert impersonation_harness.server.sovereign_sts_hits == 1
        assert len(impersonation_harness.server.sovereign_iam_requests) == 1
        assert (
            impersonation_harness.server.sovereign_iam_requests[0]["authorization"]
            == "Bearer fake-tpc-sts-token-1"
        )
        assert len(impersonation_harness.server.sovereign_sqladmin_requests) >= 1
        assert (
            impersonation_harness.server.sovereign_sqladmin_requests[0]["authorization"]
            == "Bearer fake-tpc-impersonated-token-1"
        )
        assert impersonation_harness.server.gdu_iam_requests == []
        assert impersonation_harness.server.gdu_sqladmin_requests == []
