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

"""Loopback TLS and unit regression tests for external account universe isolation."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import ExitStack
import datetime
import http.server
import ipaddress
import json
import os
import pathlib
import ssl
import tempfile
import threading
from typing import Any
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from google.auth import aws
from google.auth import external_account_authorized_user
from google.auth import identity_pool
from google.auth import impersonated_credentials
from google.auth import pluggable
import pytest
import requests
import urllib3.util.connection

from google.cloud.sql.connector import Connector

SOVEREIGN_UNIVERSE = "apis-tpclp.goog"
SOVEREIGN_STS_HOST = "sts.apis-tpclp.goog"
SOVEREIGN_IAM_HOST = "iamcredentials.apis-tpclp.goog"
SOVEREIGN_CRM_HOST = "cloudresourcemanager.apis-tpclp.goog"
SPOOFED_STS_HOST = "sts.googleapis.com.evil.example"
GDU_STS_HOST = "sts.googleapis.com"
GDU_IAM_HOST = "iamcredentials.googleapis.com"
GDU_CRM_HOST = "cloudresourcemanager.googleapis.com"
INTERCEPTED_HOSTS = frozenset(
    {
        SOVEREIGN_STS_HOST,
        SOVEREIGN_IAM_HOST,
        SOVEREIGN_CRM_HOST,
        SPOOFED_STS_HOST,
        GDU_STS_HOST,
        GDU_IAM_HOST,
        GDU_CRM_HOST,
    }
)
WORKLOAD_AUDIENCE = (
    "//iam.googleapis.com/projects/123456789012/locations/global/"
    "workloadIdentityPools/tpc-pool/providers/tpc-provider"
)
SQLADMIN_SCOPES = ["https://www.googleapis.com/auth/sqlservice.admin"]


def _generate_loopback_tls_bundle(
    cert_dir: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Generates a self-signed CA and multi-SAN leaf certificate for loopback HTTPS."""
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
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GDU_CRM_HOST)])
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
    """Real loopback HTTPS server acting as sovereign STS/IAM and GDU CRM."""

    def __init__(self, temp_dir: pathlib.Path) -> None:
        self.ca_pem, server_cert_pem, server_key_pem = _generate_loopback_tls_bundle(
            temp_dir
        )
        self._lock = threading.Lock()
        self.sovereign_sts_hits = 0
        self.sovereign_iam_hits = 0
        self.spoofed_sts_hits = 0
        self.gdu_sts_hits = 0
        self.gdu_iam_hits = 0
        self.crm_requests: list[dict[str, str]] = []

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
                with outer._lock:
                    if host == SOVEREIGN_STS_HOST and self.path == "/v1/token":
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
                    if host == SOVEREIGN_IAM_HOST and self.path.endswith(
                        ":generateAccessToken"
                    ):
                        outer.sovereign_iam_hits += 1
                        tok = f"fake-tpc-impersonated-token-{outer.sovereign_iam_hits}"
                        self._send_json(
                            200,
                            {
                                "accessToken": tok,
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                    if host == SPOOFED_STS_HOST and self.path == "/v1/token":
                        outer.spoofed_sts_hits += 1
                        tok = f"fake-spoofed-sts-token-{outer.spoofed_sts_hits}"
                        self._send_json(
                            200,
                            {
                                "access_token": tok,
                                "expires_in": 3600,
                                "token_type": "Bearer",
                            },
                        )
                        return
                    if host == GDU_STS_HOST and self.path == "/v1/token":
                        outer.gdu_sts_hits += 1
                        tok = f"fake-gdu-sts-token-{outer.gdu_sts_hits}"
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
                        outer.gdu_iam_hits += 1
                        tok = f"fake-gdu-impersonated-token-{outer.gdu_iam_hits}"
                        self._send_json(
                            200,
                            {
                                "accessToken": tok,
                                "expireTime": "2099-01-01T00:00:00Z",
                            },
                        )
                        return
                self._send_json(404, {"error": "unknown endpoint"})

            def do_GET(self) -> None:
                host = self.headers.get("Host", "").split(":", 1)[0].lower()
                auth_header = self.headers.get("Authorization", "")
                if host == SOVEREIGN_CRM_HOST and self.path.startswith("/v1/projects/"):
                    self._send_json(200, {"projectId": "tpc-verified-project"})
                    return
                if host == GDU_CRM_HOST and self.path.startswith("/v1/projects/"):
                    with outer._lock:
                        outer.crm_requests.append(
                            {
                                "host": host,
                                "path": self.path,
                                "authorization": auth_header,
                            }
                        )
                    if auth_header.startswith("Bearer fake-gdu-"):
                        self._send_json(200, {"projectId": "gdu-verified-project"})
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


class _IsolationHarness:
    """Provides isolated ADC config creation and loopback HTTPS interception."""

    def __init__(self, temp_dir: pathlib.Path, server: _LoopbackTlsServer) -> None:
        self.temp_dir = temp_dir
        self.server = server
        self.subject_token_file = temp_dir / "oidc_subject_token.jwt"
        self.subject_token_file.write_text(
            "eyJhbGciOiJSUzI1NiJ9.tpc-subject-jwt.sig", encoding="utf-8"
        )

    def write_adc_config(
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


@pytest.fixture
def isolation_harness() -> Generator[_IsolationHarness, None, None]:
    """Sets up loopback TLS interception and clean GCP env vars per test."""
    with ExitStack() as stack:
        tmp_str = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="csql_ext_acct_")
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
            }
        }
        env_clean["REQUESTS_CA_BUNDLE"] = str(server.ca_pem)
        env_clean["SSL_CERT_FILE"] = str(server.ca_pem)
        stack.enter_context(patch.dict(os.environ, env_clean, clear=True))

        yield _IsolationHarness(temp_dir, server)


def test_sovereign_token_url_with_explicit_connector_universe_domain(
    isolation_harness: _IsolationHarness,
) -> None:
    """Explicit universe_domain mismatch must fail before any STS or CRM call."""
    isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token"
    )

    with pytest.raises(ValueError, match="does not match the universe domain"):
        Connector(universe_domain=SOVEREIGN_UNIVERSE, refresh_strategy="lazy")

    assert isolation_harness.server.sovereign_sts_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_sovereign_impersonation_url_with_omitted_connector_universe_domain(
    isolation_harness: _IsolationHarness,
) -> None:
    """Sovereign external_account endpoints must be rejected when universe_domain defaults to googleapis.com."""
    isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token",
        impersonation_url=(
            f"https://{SOVEREIGN_IAM_HOST}/v1/projects/-/serviceAccounts/"
            "tpc-sa@tpc-proj.iam.gserviceaccount.com:generateAccessToken"
        ),
    )

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(
            sqladmin_api_endpoint=f"https://sqladmin.{SOVEREIGN_UNIVERSE}",
            refresh_strategy="lazy",
        )

    assert isolation_harness.server.sovereign_sts_hits == 0
    assert isolation_harness.server.sovereign_iam_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_sovereign_impersonation_url_with_gdu_token_url_blocked(
    isolation_harness: _IsolationHarness,
) -> None:
    """Sovereign impersonation URL with GDU token URL must be rejected when universe_domain defaults to GDU."""
    isolation_harness.write_adc_config(
        token_url=f"https://{GDU_STS_HOST}/v1/token",
        impersonation_url=(
            f"https://{SOVEREIGN_IAM_HOST}/v1/projects/-/serviceAccounts/"
            "tpc-sa@tpc-proj.iam.gserviceaccount.com:generateAccessToken"
        ),
    )

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(refresh_strategy="lazy")

    assert isolation_harness.server.gdu_sts_hits == 0
    assert isolation_harness.server.sovereign_iam_hits == 0
    assert isolation_harness.server.crm_requests == []


@pytest.mark.parametrize(
    "malicious_token_url",
    [
        f"https://{SPOOFED_STS_HOST}/v1/token",
        f"https://{GDU_STS_HOST}@evil.example/v1/token",
        f"https://evil.example#@{GDU_STS_HOST}/v1/token",
        f"https://evil{GDU_STS_HOST.split('.', 1)[1]}/v1/token",
        f"ftp://{GDU_STS_HOST}/v1/token",
        f"//{GDU_STS_HOST}/v1/token",
        f"https://-invalid.{GDU_STS_HOST}/v1/token",
        f"https://{GDU_STS_HOST}./v1/token",
    ],
)
def test_spoofed_or_non_http_token_urls_blocked(
    isolation_harness: _IsolationHarness,
    malicious_token_url: str,
) -> None:
    """Spoofed suffix, userinfo, fragment, and non-HTTP token URLs must be rejected on GDU."""
    isolation_harness.write_adc_config(token_url=malicious_token_url)

    with pytest.raises(ValueError, match="universe_domain"):
        Connector(refresh_strategy="lazy")

    assert isolation_harness.server.spoofed_sts_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_explicit_external_account_credentials_argument_guarded(
    isolation_harness: _IsolationHarness,
) -> None:
    """Both unscoped and pre-scoped explicit external_account credentials are guarded."""
    adc_file = isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token"
    )
    unscoped_creds = identity_pool.Credentials.from_file(str(adc_file))
    prescoped_creds = identity_pool.Credentials.from_file(
        str(adc_file), scopes=SQLADMIN_SCOPES
    )

    for creds in (unscoped_creds, prescoped_creds):
        with pytest.raises(ValueError, match="universe_domain"):
            Connector(credentials=creds, refresh_strategy="lazy")

    assert isolation_harness.server.sovereign_sts_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_aws_and_pluggable_external_account_subclasses_guarded(
    isolation_harness: _IsolationHarness,
) -> None:
    """AWS and pluggable external_account subclasses with sovereign token_url are rejected on GDU."""
    aws_creds = aws.Credentials(
        audience=WORKLOAD_AUDIENCE,
        subject_token_type="urn:ietf:params:aws:token-type:aws4_request",
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token",
        credential_source={
            "environment_id": "aws1",
            "region_url": "http://169.254.169.254/latest/meta-data/placement/availability-zone",
            "regional_cred_verification_url": "https://sts.{region}.amazonaws.com?Action=GetCallerIdentity&Version=2011-06-15",
        },
    )
    pluggable_creds = pluggable.Credentials(
        audience=WORKLOAD_AUDIENCE,
        subject_token_type="urn:ietf:params:oauth:token-type:jwt",
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token",
        credential_source={"executable": {"command": "/bin/true"}},
    )

    for creds in (aws_creds, pluggable_creds):
        with pytest.raises(ValueError, match="universe_domain"):
            Connector(credentials=creds, refresh_strategy="lazy")

    assert isolation_harness.server.sovereign_sts_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_external_account_authorized_user_guarded(
    isolation_harness: _IsolationHarness,
) -> None:
    """Sovereign token_url on external_account_authorized_user is rejected on GDU, while token-only creds succeed."""
    sovereign_user_creds = external_account_authorized_user.Credentials(
        refresh_token="refresh-tok",
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/oauth/token",
        client_id="client-id",
        client_secret="client-secret",
    )
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(credentials=sovereign_user_creds, refresh_strategy="lazy")

    token_only_creds = external_account_authorized_user.Credentials(
        token="valid-token",
        expiry=datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        + datetime.timedelta(hours=1),
    )
    with Connector(credentials=token_only_creds, refresh_strategy="lazy") as connector:
        assert connector.universe_domain == "googleapis.com"


def test_impersonated_credentials_wrapping_sovereign_external_account_guarded(
    isolation_harness: _IsolationHarness,
) -> None:
    """Impersonated credentials wrapping sovereign external_account or sovereign override are rejected on GDU."""
    adc_file = isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token"
    )
    sovereign_source = identity_pool.Credentials.from_file(str(adc_file))
    wrapped_creds = impersonated_credentials.Credentials(
        source_credentials=sovereign_source,
        target_principal="tpc-sa@tpc-proj.iam.gserviceaccount.com",
        target_scopes=SQLADMIN_SCOPES,
    )
    with pytest.raises(ValueError, match="universe_domain"):
        Connector(credentials=wrapped_creds, refresh_strategy="lazy")

    gdu_adc_file = isolation_harness.write_adc_config(
        token_url=f"https://{GDU_STS_HOST}/v1/token"
    )
    gdu_source = identity_pool.Credentials.from_file(str(gdu_adc_file))
    sovereign_override_creds = impersonated_credentials.Credentials(
        source_credentials=gdu_source,
        target_principal="tpc-sa@tpc-proj.iam.gserviceaccount.com",
        target_scopes=SQLADMIN_SCOPES,
        iam_endpoint_override=(
            f"https://{SOVEREIGN_IAM_HOST}/v1/projects/-/serviceAccounts/"
            "tpc-sa@tpc-proj.iam.gserviceaccount.com:generateAccessToken"
        ),
    )
    with pytest.raises(ValueError, match="iam_endpoint_override"):
        Connector(credentials=sovereign_override_creds, refresh_strategy="lazy")

    assert isolation_harness.server.sovereign_sts_hits == 0
    assert isolation_harness.server.sovereign_iam_hits == 0
    assert isolation_harness.server.gdu_sts_hits == 0
    assert isolation_harness.server.crm_requests == []


def test_default_universe_and_matching_sovereign_universe_succeed(
    isolation_harness: _IsolationHarness,
) -> None:
    """Valid GDU and matching sovereign external_account configurations succeed and scope credentials."""
    isolation_harness.write_adc_config(
        token_url=f"https://{GDU_STS_HOST.upper()}:443/v1/token",
        impersonation_url=(
            f"https://{GDU_IAM_HOST}/v1/projects/-/serviceAccounts/"
            "gdu-sa@gdu-proj.iam.gserviceaccount.com:generateAccessToken"
        ),
    )
    with Connector(refresh_strategy="lazy") as gdu_connector:
        assert gdu_connector.universe_domain == "googleapis.com"
        assert gdu_connector._credentials._scopes == SQLADMIN_SCOPES  # type: ignore[attr-defined]
        assert isolation_harness.server.gdu_sts_hits == 0
        assert isolation_harness.server.crm_requests == []

    isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token",
        universe_domain=SOVEREIGN_UNIVERSE,
    )
    with Connector(
        universe_domain=SOVEREIGN_UNIVERSE,
        refresh_strategy="lazy",
    ) as tpc_connector:
        assert tpc_connector.universe_domain == SOVEREIGN_UNIVERSE
        assert tpc_connector._credentials._scopes == SQLADMIN_SCOPES  # type: ignore[attr-defined]

    with (
        patch.dict(os.environ, {"GOOGLE_CLOUD_UNIVERSE_DOMAIN": SOVEREIGN_UNIVERSE}),
        Connector(refresh_strategy="lazy") as env_tpc_connector,
    ):
        assert env_tpc_connector.universe_domain == SOVEREIGN_UNIVERSE
        assert env_tpc_connector._credentials._scopes == SQLADMIN_SCOPES  # type: ignore[attr-defined]


def test_init_failure_cleans_up_background_thread_and_rejects_falsy_credentials(
    isolation_harness: _IsolationHarness,
) -> None:
    """Validation failure in default background mode must stop the spawned thread, and falsy non-None credentials must raise TypeError."""
    isolation_harness.write_adc_config(
        token_url=f"https://{SOVEREIGN_STS_HOST}/v1/token"
    )
    before_threads = {t.ident for t in threading.enumerate()}

    with pytest.raises(ValueError, match="does not match the universe domain"):
        Connector(universe_domain=SOVEREIGN_UNIVERSE)

    after_threads = {t.ident for t in threading.enumerate()}
    assert after_threads - before_threads == set()

    with pytest.raises(TypeError, match="google.auth.credentials.Credentials"):
        Connector(credentials="")  # type: ignore[arg-type]

    after_type_err_threads = {t.ident for t in threading.enumerate()}
    assert after_type_err_threads - before_threads == set()
