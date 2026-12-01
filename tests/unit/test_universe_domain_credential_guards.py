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

"""Loopback TLS regression tests for external_account and impersonated credential universe isolation."""

from __future__ import annotations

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
import unittest
from unittest.mock import patch

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from google.auth import external_account_authorized_user
from google.auth import identity_pool
from google.auth import impersonated_credentials
from google.oauth2 import credentials as oauth2_credentials
import requests
import urllib3.util.connection

from google.cloud.sql.connector import Connector

CUSTOM_UNIVERSE = "my-universe.example"
OTHER_UNIVERSE = "other-universe.example"
CUSTOM_STS_HOST = f"sts.{CUSTOM_UNIVERSE}"
CUSTOM_IAM_HOST = f"iamcredentials.{CUSTOM_UNIVERSE}"
CUSTOM_CRM_HOST = f"cloudresourcemanager.{CUSTOM_UNIVERSE}"
CUSTOM_SQLADMIN_HOST = f"sqladmin.{CUSTOM_UNIVERSE}"
SPOOFED_STS_HOST = "sts.googleapis.com.evil.example"
SPOOFED_IAM_HOST = "iamcredentials.googleapis.com.evil.example"
GDU_STS_HOST = "sts.googleapis.com"
GDU_IAM_HOST = "iamcredentials.googleapis.com"
GDU_CRM_HOST = "cloudresourcemanager.googleapis.com"
GDU_SQLADMIN_HOST = "sqladmin.googleapis.com"
TARGET_PRINCIPAL = "target-sa@test-project.iam.gserviceaccount.com"
WORKLOAD_AUDIENCE = (
    "//iam.googleapis.com/projects/123456789012/locations/global/"
    "workloadIdentityPools/custom-pool/providers/custom-provider"
)
WORKFORCE_AUDIENCE = (
    "//iam.googleapis.com/locations/global/"
    "workforcePools/custom-pool/providers/custom-provider"
)
INTERCEPTED_HOSTS = frozenset(
    {
        CUSTOM_STS_HOST,
        CUSTOM_IAM_HOST,
        CUSTOM_CRM_HOST,
        CUSTOM_SQLADMIN_HOST,
        SPOOFED_STS_HOST,
        SPOOFED_IAM_HOST,
        GDU_STS_HOST,
        GDU_IAM_HOST,
        GDU_CRM_HOST,
        GDU_SQLADMIN_HOST,
    }
)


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
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        )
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
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                ca_key.public_key()
            ),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = cert_dir / "ca.pem"
    server_cert_pem = cert_dir / "server.pem"
    server_key_pem = cert_dir / "server.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server_cert_pem.write_bytes(
        leaf_cert.public_bytes(serialization.Encoding.PEM)
    )
    server_key_pem.write_bytes(
        leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return ca_pem, server_cert_pem, server_key_pem


class _LoopbackTlsServer:
    """Loopback HTTPS server recording STS, IAM, CRM, and SQLAdmin traffic."""

    def __init__(self, temp_dir: pathlib.Path) -> None:
        self.ca_pem, server_cert_pem, server_key_pem = (
            _generate_loopback_tls_bundle(temp_dir)
        )
        self._lock = threading.Lock()
        self.custom_sts_hits = 0
        self.custom_iam_requests: list[dict[str, str]] = []
        self.spoofed_sts_hits = 0
        self.spoofed_iam_hits = 0
        self.gdu_sts_hits = 0
        self.gdu_iam_requests: list[dict[str, str]] = []
        self.gdu_crm_requests: list[dict[str, str]] = []
        self.gdu_sqladmin_requests: list[dict[str, str]] = []
        self.custom_sqladmin_requests: list[dict[str, str]] = []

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
                    if host == CUSTOM_STS_HOST and self.path in (
                        "/v1/token",
                        "/v1/oauth/token",
                    ):
                        outer.custom_sts_hits += 1
                        tok = f"ya29.custom-sts-token-{outer.custom_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host == CUSTOM_IAM_HOST and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.custom_iam_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        idx = len(outer.custom_iam_requests)
                        self._send_json(
                            200,
                            {
                                "accessToken": f"ya29.custom-impersonated-token-{idx}",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host == SPOOFED_STS_HOST and self.path == "/v1/token":
                        outer.spoofed_sts_hits += 1
                        tok = f"ya29.spoofed-sts-token-{outer.spoofed_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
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
                                "accessToken": "ya29.spoofed-impersonated-token-1",
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host == GDU_STS_HOST and self.path == "/v1/token":
                        outer.gdu_sts_hits += 1
                        tok = f"ya29.gdu-sts-token-{outer.gdu_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host == GDU_IAM_HOST and self.path.endswith(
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
                    if host == CUSTOM_CRM_HOST and self.path.startswith(
                        "/v1/projects/"
                    ):
                        self._send_json(
                            200, {"projectId": "custom-verified-project"}
                        )
                        return
                    if host == GDU_CRM_HOST and self.path.startswith(
                        "/v1/projects/"
                    ):
                        outer.gdu_crm_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                        if auth_header.startswith("Bearer ya29.gdu-"):
                            self._send_json(
                                200, {"projectId": "gdu-verified-project"}
                            )
                        else:
                            self._send_json(
                                401,
                                {
                                    "error": {
                                        "code": 401,
                                        "message": "Invalid credentials",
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
                    if host == CUSTOM_SQLADMIN_HOST:
                        outer.custom_sqladmin_requests.append(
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
                                    "message": "Reached custom SQLAdmin endpoint",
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
        self._httpd.socket = tls_ctx.wrap_socket(
            self._httpd.socket, server_side=True
        )
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


class _LoopbackUniverseTestCase(unittest.TestCase):
    """Base test case routing intercepted HTTPS hosts to a loopback TLS server."""

    def setUp(self) -> None:
        super().setUp()
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        tmp_str = self._stack.enter_context(
            tempfile.TemporaryDirectory(prefix="csql_univ_guard_")
        )
        self.temp_dir = pathlib.Path(tmp_str)
        self.server = _LoopbackTlsServer(self.temp_dir)
        self.addCleanup(self.server.close)

        real_create_conn = urllib3.util.connection.create_connection

        def _loopback_create_conn(
            address: tuple[str, int], *args: Any, **kwargs: Any
        ) -> Any:
            host, port = address
            if host.lower() in INTERCEPTED_HOSTS:
                return real_create_conn(
                    ("127.0.0.1", self.server.port), *args, **kwargs
                )
            return real_create_conn((host, port), *args, **kwargs)

        self._stack.enter_context(
            patch.object(
                urllib3.util.connection,
                "create_connection",
                side_effect=_loopback_create_conn,
            )
        )
        req_urllib3_conn = getattr(
            getattr(getattr(requests, "packages", None), "urllib3", None),
            "util",
            None,
        )
        if (
            req_urllib3_conn is not None
            and hasattr(req_urllib3_conn, "connection")
            and req_urllib3_conn.connection is not urllib3.util.connection
        ):
            self._stack.enter_context(
                patch.object(
                    req_urllib3_conn.connection,
                    "create_connection",
                    side_effect=_loopback_create_conn,
                )
            )

        real_getaddrinfo = socket.getaddrinfo
        loopback_port = self.server.port

        def _loopback_getaddrinfo(
            host: Any, port: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if isinstance(host, str) and host.lower() in INTERCEPTED_HOSTS:
                mapped_port = (
                    loopback_port if port in (443, "443", "https") else port
                )
                return real_getaddrinfo(
                    "127.0.0.1", mapped_port, *args, **kwargs
                )
            return real_getaddrinfo(host, port, *args, **kwargs)

        self._stack.enter_context(
            patch.object(
                socket, "getaddrinfo", side_effect=_loopback_getaddrinfo
            )
        )

        real_create_default_ctx = ssl.create_default_context
        ca_pem_str = str(self.server.ca_pem)

        def _loopback_ssl_ctx(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            ctx = real_create_default_ctx(*args, **kwargs)
            ctx.load_verify_locations(cafile=ca_pem_str)
            return ctx

        self._stack.enter_context(
            patch.object(
                ssl, "create_default_context", side_effect=_loopback_ssl_ctx
            )
        )
        if hasattr(aiohttp, "connector") and hasattr(
            aiohttp.connector, "_SSL_CONTEXT_VERIFIED"
        ):
            per_test_aio_ctx = real_create_default_ctx(cafile=ca_pem_str)
            per_test_aio_ctx.set_alpn_protocols(("http/1.1",))
            self._stack.enter_context(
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
                "CURL_CA_BUNDLE",
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "https_proxy",
                "http_proxy",
            }
        }
        env_clean["REQUESTS_CA_BUNDLE"] = str(self.server.ca_pem)
        env_clean["SSL_CERT_FILE"] = str(self.server.ca_pem)
        self._stack.enter_context(patch.dict(os.environ, env_clean, clear=True))


class TestExternalAccountUniverseIsolation(_LoopbackUniverseTestCase):
    """Verifies external_account universe-domain isolation during Connector init."""

    def setUp(self) -> None:
        super().setUp()
        self.subject_token_file = self.temp_dir / "oidc_subject_token.jwt"
        self.subject_token_file.write_text(
            "eyJhbGciOiJSUzI1NiJ9.custom-subject-jwt.sig", encoding="utf-8"
        )

    def _write_adc_config(
        self,
        *,
        token_url: str,
        impersonation_url: str | None = None,
        universe_domain: str | None = None,
    ) -> pathlib.Path:
        payload: dict[str, Any] = {
            "type": "external_account",
            "audience": WORKLOAD_AUDIENCE,
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "token_url": token_url,
            "credential_source": {"file": str(self.subject_token_file)},
        }
        if impersonation_url is not None:
            payload["service_account_impersonation_url"] = impersonation_url
        if universe_domain is not None:
            payload["universe_domain"] = universe_domain
        adc_file = self.temp_dir / "external_account_adc.json"
        adc_file.write_text(json.dumps(payload), encoding="utf-8")
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_file)
        return adc_file

    def test_custom_universe_token_url_with_explicit_connector_universe_domain(
        self,
    ) -> None:
        self._write_adc_config(token_url=f"https://{CUSTOM_STS_HOST}/v1/token")

        with self.assertRaises(ValueError) as ctx:
            Connector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")
        self.assertIn("does not match the universe domain", str(ctx.exception))
        self.assertEqual(self.server.custom_sts_hits, 0)
        self.assertEqual(self.server.gdu_crm_requests, [])

    def test_custom_universe_impersonation_url_with_default_connector_universe_domain(
        self,
    ) -> None:
        self._write_adc_config(
            token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
            impersonation_url=(
                f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
                f"{TARGET_PRINCIPAL}:generateAccessToken"
            ),
        )

        with self.assertRaises(ValueError) as ctx:
            Connector(
                sqladmin_api_endpoint=f"https://{CUSTOM_SQLADMIN_HOST}",
                refresh_strategy="lazy",
            )
        self.assertIn("universe_domain", str(ctx.exception))
        self.assertEqual(self.server.custom_sts_hits, 0)
        self.assertEqual(self.server.custom_iam_requests, [])
        self.assertEqual(self.server.gdu_crm_requests, [])

    def test_custom_universe_impersonation_url_with_default_token_url_blocked(
        self,
    ) -> None:
        self._write_adc_config(
            token_url=f"https://{GDU_STS_HOST}/v1/token",
            impersonation_url=(
                f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
                f"{TARGET_PRINCIPAL}:generateAccessToken"
            ),
        )

        with self.assertRaises(ValueError) as ctx:
            Connector(refresh_strategy="lazy")
        self.assertIn("universe_domain", str(ctx.exception))
        self.assertEqual(self.server.gdu_sts_hits, 0)
        self.assertEqual(self.server.custom_iam_requests, [])
        self.assertEqual(self.server.gdu_crm_requests, [])

    def test_spoofed_and_insecure_token_urls_blocked(self) -> None:
        malicious_urls = [
            f"https://{SPOOFED_STS_HOST}/v1/token",
            "https://sts.googleapis.com@evil.example/v1/token",
            "https://evil.example/#sts.googleapis.com",
            f"http://{GDU_STS_HOST}/v1/token",
        ]
        for token_url in malicious_urls:
            self._write_adc_config(token_url=token_url)
            with self.assertRaises(ValueError):
                Connector(refresh_strategy="lazy")
        self.assertEqual(self.server.spoofed_sts_hits, 0)
        self.assertEqual(self.server.gdu_crm_requests, [])

    def test_explicit_external_account_credentials_argument_guarded(self) -> None:
        adc_file = self._write_adc_config(
            token_url=f"https://{CUSTOM_STS_HOST}/v1/token"
        )
        creds = identity_pool.Credentials.from_file(str(adc_file))

        with self.assertRaises(ValueError):
            Connector(credentials=creds, refresh_strategy="lazy")
        self.assertEqual(self.server.custom_sts_hits, 0)
        self.assertEqual(self.server.gdu_crm_requests, [])

    def test_explicit_external_account_authorized_user_guarded(self) -> None:
        creds = external_account_authorized_user.Credentials(
            token="ya29.custom-wfif-token",
            refresh_token="custom-refresh-token",
            audience=WORKFORCE_AUDIENCE,
            client_id="custom-client-id",
            client_secret="custom-client-secret",
            token_url=f"https://{CUSTOM_STS_HOST}/v1/oauth/token",
        )
        with self.assertRaises(ValueError):
            Connector(credentials=creds, refresh_strategy="lazy")

    def test_default_universe_and_matching_custom_universe_succeed(self) -> None:
        self._write_adc_config(token_url=f"https://{GDU_STS_HOST}/v1/token")
        with Connector(refresh_strategy="lazy") as gdu_connector:
            self.assertEqual(gdu_connector.universe_domain, "googleapis.com")
            self.assertEqual(
                gdu_connector._credentials._scopes,
                ["https://www.googleapis.com/auth/sqlservice.admin"],
            )

        self._write_adc_config(
            token_url=f"https://{CUSTOM_STS_HOST}/v1/token",
            universe_domain=CUSTOM_UNIVERSE,
        )
        with Connector(
            universe_domain=CUSTOM_UNIVERSE,
            refresh_strategy="lazy",
        ) as custom_connector:
            self.assertEqual(custom_connector.universe_domain, CUSTOM_UNIVERSE)
            self.assertEqual(
                custom_connector._credentials._scopes,
                ["https://www.googleapis.com/auth/sqlservice.admin"],
            )


class TestImpersonatedCredentialsUniverseIsolation(_LoopbackUniverseTestCase):
    """Verifies impersonated_service_account universe validation and normalization."""

    def _write_impersonated_adc(
        self,
        *,
        impersonation_host: str = CUSTOM_IAM_HOST,
        top_universe: str | None = CUSTOM_UNIVERSE,
        source_universe: str | None = None,
        token_host: str = CUSTOM_STS_HOST,
    ) -> pathlib.Path:
        source_cfg: dict[str, Any] = {
            "type": "external_account_authorized_user",
            "audience": WORKFORCE_AUDIENCE,
            "refresh_token": "custom-wfif-refresh-secret",
            "token_url": f"https://{token_host}/v1/oauth/token",
            "client_id": "custom-client-id",
            "client_secret": "custom-client-secret",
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
        adc_file = self.temp_dir / "impersonated_adc.json"
        adc_file.write_text(json.dumps(payload), encoding="utf-8")
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(adc_file)
        return adc_file

    def test_top_level_custom_universe_domain_adc_rejected_by_default_connector(
        self,
    ) -> None:
        self._write_impersonated_adc(
            impersonation_host=CUSTOM_IAM_HOST,
            top_universe=CUSTOM_UNIVERSE,
        )

        with self.assertRaises(ValueError) as ctx:
            Connector(refresh_strategy="lazy")
        self.assertIn("universe domain", str(ctx.exception))
        self.assertEqual(self.server.custom_sts_hits, 0)
        self.assertEqual(self.server.gdu_iam_requests, [])
        self.assertEqual(self.server.gdu_sqladmin_requests, [])

    def test_custom_impersonation_url_without_top_level_universe_rejected(
        self,
    ) -> None:
        self._write_impersonated_adc(
            impersonation_host=CUSTOM_IAM_HOST,
            top_universe=None,
        )

        with self.assertRaises(ValueError) as ctx:
            Connector(refresh_strategy="lazy")
        self.assertIn("universe domain", str(ctx.exception))
        self.assertEqual(self.server.custom_sts_hits, 0)
        self.assertEqual(self.server.gdu_iam_requests, [])

    def test_conflicting_top_level_and_source_universe_domain_rejected(
        self,
    ) -> None:
        self._write_impersonated_adc(
            impersonation_host=CUSTOM_IAM_HOST,
            top_universe=CUSTOM_UNIVERSE,
            source_universe=OTHER_UNIVERSE,
        )

        with self.assertRaises(ValueError) as ctx:
            Connector(universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy")
        self.assertIn("Conflicting universe_domain", str(ctx.exception))

    def test_programmatic_iam_endpoint_override_mismatch_rejected(self) -> None:
        source_user = oauth2_credentials.Credentials(
            token="ya29.custom-user-source-token-1",
            expiry=datetime.datetime(2099, 1, 1),
        )
        creds = impersonated_credentials.Credentials(
            source_credentials=source_user,
            target_principal=TARGET_PRINCIPAL,
            target_scopes=["https://www.googleapis.com/auth/sqlservice.admin"],
            iam_endpoint_override=(
                f"https://{CUSTOM_IAM_HOST}/v1/projects/-/serviceAccounts/"
                f"{TARGET_PRINCIPAL}:generateAccessToken"
            ),
        )

        with self.assertRaises(ValueError):
            Connector(credentials=creds, refresh_strategy="lazy")
        self.assertEqual(self.server.custom_iam_requests, [])
        self.assertEqual(self.server.gdu_sqladmin_requests, [])

    def test_programmatic_source_credentials_universe_mismatch_rejected(
        self,
    ) -> None:
        source_user = oauth2_credentials.Credentials(
            token="ya29.custom-user-source-token-1",
            expiry=datetime.datetime(2099, 1, 1),
            universe_domain=CUSTOM_UNIVERSE,
        )
        creds = impersonated_credentials.Credentials(
            source_credentials=source_user,
            target_principal=TARGET_PRINCIPAL,
            target_scopes=["https://www.googleapis.com/auth/sqlservice.admin"],
        )
        with self.assertRaises(ValueError) as ctx:
            Connector(credentials=creds, refresh_strategy="lazy")
        self.assertIn("source_credentials", str(ctx.exception))

    def test_invalid_universe_domain_rejected(self) -> None:
        source_user = oauth2_credentials.Credentials(
            token="ya29.token",
            expiry=datetime.datetime(2099, 1, 1),
        )
        with self.assertRaises(ValueError):
            Connector(
                credentials=source_user,
                universe_domain="invalid domain/path",
                refresh_strategy="lazy",
            )

    def test_spoofed_impersonation_host_blocked(self) -> None:
        self._write_impersonated_adc(
            impersonation_host=SPOOFED_IAM_HOST,
            top_universe=None,
        )
        with self.assertRaises(ValueError):
            Connector(refresh_strategy="lazy")
        self.assertEqual(self.server.spoofed_iam_hits, 0)

    def test_matching_custom_universe_impersonated_adc_stays_in_universe(
        self,
    ) -> None:
        self._write_impersonated_adc(
            impersonation_host=CUSTOM_IAM_HOST,
            top_universe=CUSTOM_UNIVERSE,
        )
        with Connector(
            universe_domain=CUSTOM_UNIVERSE, refresh_strategy="lazy"
        ) as custom_conn:
            self.assertEqual(custom_conn.universe_domain, CUSTOM_UNIVERSE)
            self.assertEqual(
                custom_conn._credentials.universe_domain, CUSTOM_UNIVERSE
            )
            with self.assertRaises(aiohttp.ClientResponseError):
                custom_conn.connect(
                    "test-project:us-central1:test-instance",
                    "pymysql",
                    user="root",
                    password="pw",
                    db="mydb",
                )
            self.assertEqual(self.server.custom_sts_hits, 1)
            self.assertEqual(len(self.server.custom_iam_requests), 1)
            self.assertGreaterEqual(
                len(self.server.custom_sqladmin_requests), 1
            )
            self.assertEqual(self.server.gdu_iam_requests, [])
            self.assertEqual(self.server.gdu_sqladmin_requests, [])


if __name__ == "__main__":
    unittest.main()
