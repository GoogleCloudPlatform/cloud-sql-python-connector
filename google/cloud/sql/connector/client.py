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

import asyncio
from collections.abc import Mapping
import datetime
import logging
from typing import Any, TYPE_CHECKING
from urllib.parse import quote

import aiohttp
from cryptography.hazmat.backends import default_backend
from cryptography.x509 import load_pem_x509_certificate
from google.auth.credentials import TokenState
from google.auth.transport import requests

from google.cloud.sql.connector.connection_info import ConnectionInfo
from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.exceptions import AutoIAMAuthNotSupported
from google.cloud.sql.connector.refresh_utils import _downscope_credentials
from google.cloud.sql.connector.refresh_utils import retry_50x
from google.cloud.sql.connector.tls_verify import is_google_managed_cloud_sql_domain
from google.cloud.sql.connector.version import __version__ as version

if TYPE_CHECKING:
    from google.auth.credentials import Credentials

USER_AGENT: str = f"cloud-sql-python-connector/{version}"
API_VERSION: str = "v1beta4"
DEFAULT_SERVICE_ENDPOINT: str = "https://sqladmin.googleapis.com"

logger = logging.getLogger(name=__name__)


def _format_user_agent(driver: str | None, custom: str | None) -> str:
    agent = f"{USER_AGENT}+{driver}" if driver else USER_AGENT
    if custom and isinstance(custom, str):
        agent = f"{agent} {custom}"
    return agent


def _quote_path_segment(value: str, name: str) -> str:
    """Percent-encode a URL path segment and reject empty or dot segments."""
    if not value or value in (".", ".."):
        raise ValueError(f"Invalid {name!r} URL path segment: {value!r}")
    return quote(value, safe="")


def _collect_authoritative_dns_names(ret_dict: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect deduplicated authoritative DNS names from ConnectSettings metadata."""
    seen: set[str] = set()
    collected: list[str] = []

    def add_name(raw_name: Any) -> None:
        if not isinstance(raw_name, str) or not raw_name:
            return
        normalized = raw_name.removesuffix(".")
        if not normalized:
            return
        key = normalized.lower()
        if key not in seen:
            seen.add(key)
            collected.append(normalized)

    for entry in ret_dict.get("dnsNames", []) or []:
        if isinstance(entry, Mapping):
            add_name(entry.get("name"))
    add_name(ret_dict.get("dnsName"))
    for san in ret_dict.get("customSubjectAlternativeNames", []) or []:
        # Ignore Google-managed Cloud SQL domains in customSubjectAlternativeNames;
        # only dnsNames and dnsName authorize *.sql*.goog names.
        if isinstance(san, str) and is_google_managed_cloud_sql_domain(san):
            continue
        add_name(san)

    return tuple(collected)


def _select_primary_dns_name(
    ret_dict: Mapping[str, Any], ip_addresses: Mapping[str, Any]
) -> str:
    """Select the primary instance DNS name for TLS SAN verification."""
    psc_ips = ip_addresses.get("PSC")
    if psc_ips:
        return str(psc_ips[0]).removesuffix(".")
    for entry in ret_dict.get("dnsNames", []) or []:
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
            candidate = entry["name"].removesuffix(".")
            if candidate:
                return candidate
    legacy = ret_dict.get("dnsName")
    if isinstance(legacy, str):
        return legacy.removesuffix(".")
    return ""


class CloudSQLClient:
    def __init__(
        self,
        sqladmin_api_endpoint: str | None,
        quota_project: str | None,
        credentials: Credentials,
        client: aiohttp.ClientSession | None = None,
        driver: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        """Establishes the client to be used for Cloud SQL Admin API requests.

        Args:
            sqladmin_api_endpoint (str): Base URL to use when calling
                the Cloud SQL Admin API endpoints.
            quota_project (str): The Project ID for an existing Google Cloud
                project. The project specified is used for quota and
                billing purposes.
            credentials (google.auth.credentials.Credentials):
                A credentials object created from the google-auth Python library.
                Must have the Cloud SQL Admin scopes. For more info check out
                https://google-auth.readthedocs.io/en/latest/.
            client (aiohttp.ClientSession): Async client used to make requests to
                Cloud SQL Admin APIs.
                Optional, defaults to None and creates new client.
            driver (str): Database driver to be used by the client.
        """
        user_agent = _format_user_agent(driver, user_agent)
        headers = {
            "x-goog-api-client": user_agent,
            "User-Agent": user_agent,
            "Content-Type": "application/json",
        }
        if quota_project:
            headers["x-goog-user-project"] = quota_project

        self._client = client if client else aiohttp.ClientSession(headers=headers)
        self._credentials = credentials
        if sqladmin_api_endpoint is None:
            self._sqladmin_api_endpoint = DEFAULT_SERVICE_ENDPOINT
        else:
            self._sqladmin_api_endpoint = sqladmin_api_endpoint
        self._user_agent = user_agent

    async def _get_metadata(
        self,
        project: str,
        region: str,
        instance: str,
    ) -> dict[str, Any]:
        """Requests metadata from the Cloud SQL Instance and returns a dictionary
        containing the IP addresses and certificate authority of the Cloud SQL
        Instance.

        Args:
            project (str): A string representing the name of the project.
            region (str): A string representing the name of the region.
            instance (str): A string representing the name of the instance.

        Returns:
            A dictionary containing a dictionary of all IP addresses
            and their type and a string representing the certificate authority.

        Raises:
            ValueError: Provided region does not match the region of the
                Cloud SQL instance.
        """

        headers = {
            "Authorization": f"Bearer {self._credentials.token}",
        }

        quoted_project = _quote_path_segment(project, "project")
        quoted_instance = _quote_path_segment(instance, "instance")
        url = f"{self._sqladmin_api_endpoint}/sql/{API_VERSION}/projects/{quoted_project}/instances/{quoted_instance}/connectSettings"

        resp = await self._client.get(url, headers=headers)
        if resp.status >= 500:
            resp = await retry_50x(self._client.get, url, headers=headers)
        # try to get response json for better error message
        try:
            ret_dict = await resp.json()
            if resp.status >= 400:
                # if detailed error message is in json response, use as error message
                message = ret_dict.get("error", {}).get("message")
                if message:
                    resp.reason = message
        # skip, raise_for_status will catch all errors in finally block
        except Exception:  # noqa: BLE001, S110
            pass
        finally:
            resp.raise_for_status()

        if ret_dict["region"] != region:
            raise ValueError(
                f'[{project}:{region}:{instance}]: Provided region was mismatched - got region {region}, expected {ret_dict["region"]}.'
            )

        ip_addresses = (
            {ip["type"]: [ip["ipAddress"]] for ip in ret_dict["ipAddresses"]}
            if "ipAddresses" in ret_dict
            else {}
        )
        # resolve dnsName into IP address for PSC
        # Note that we have to check for PSC enablement also because CAS
        # instances also set the dnsName field.
        if ret_dict.get("pscEnabled"):
            # Find PSC instance DNS name in the dns_names field
            psc_dns_names = [
                d["name"].rstrip(".")
                for d in ret_dict.get("dnsNames", [])
                if d["connectionType"] == "PRIVATE_SERVICE_CONNECT"
                and d["dnsScope"] == "INSTANCE"
            ]
            # Sort: .sql-psc.goog first
            psc_dns_names.sort(
                key=lambda x: x.lower().endswith(".sql-psc.goog"), reverse=True
            )

            # Fall back do dns_name field if dns_names is not set
            if not psc_dns_names:
                dns_name = ret_dict.get("dnsName", None)
                if dns_name:
                    psc_dns_names = [dns_name.rstrip(".")]

            if psc_dns_names:
                ip_addresses["PSC"] = psc_dns_names

        server_ca_cert = None
        if "serverCaCert" in ret_dict and "cert" in ret_dict["serverCaCert"]:
            server_ca_cert = ret_dict["serverCaCert"]["cert"]

        server_ca_mode = ret_dict.get("serverCaMode") or ""
        dns_names = _collect_authoritative_dns_names(ret_dict)
        dns_name = _select_primary_dns_name(ret_dict, ip_addresses)

        return {
            "ip_addresses": ip_addresses,
            "server_ca_cert": server_ca_cert,
            "server_ca_mode": server_ca_mode,
            "dns_name": dns_name,
            "dns_names": dns_names,
            "database_version": ret_dict["databaseVersion"],
        }

    async def resolve_connect_settings(
        self,
        dns_name: str,
        location: str,
    ) -> dict[str, Any]:
        """Asynchronously calls the resolveConnectSettings endpoint to resolve a
        PSC DNS name to a connection name.

        Args:
            dns_name (str): The DNS name of the Cloud SQL instance.
            location (str): The region/location of the instance.

        Returns:
            A dictionary containing the resolve response (e.g. connectionName).
        """
        # before making Cloud SQL Admin API calls, refresh creds if required
        if self._credentials.token_state != TokenState.FRESH:
            self._credentials.refresh(requests.Request())

        headers = {
            "Authorization": f"Bearer {self._credentials.token}",
        }

        quoted_location = _quote_path_segment(location, "location")
        quoted_dns_name = _quote_path_segment(dns_name, "dns_name")
        url = f"{self._sqladmin_api_endpoint}/sql/{API_VERSION}/locations/{quoted_location}/dns/{quoted_dns_name}:resolveConnectSettings"

        resp = await self._client.get(url, headers=headers)
        if resp.status >= 500:
            resp = await retry_50x(self._client.get, url, headers=headers)
        try:
            ret_dict = await resp.json()
            if resp.status >= 400:
                message = ret_dict.get("error", {}).get("message")
                if message:
                    resp.reason = message
        except Exception:  # noqa: BLE001, S110
            pass
        finally:
            resp.raise_for_status()

        return ret_dict

    async def _get_ephemeral(
        self,
        project: str,
        instance: str,
        pub_key: str,
        enable_iam_auth: bool = False,
    ) -> tuple[str, datetime.datetime]:
        """Asynchronously requests an ephemeral certificate from the Cloud SQL Instance.

        Args:
            project (str):  A string representing the name of the project.
            instance (str):  string representing the name of the instance.
            pub_key (str): A string representing PEM-encoded RSA public key.
            enable_iam_auth (bool): Enables automatic IAM database
                 authentication for Postgres or MySQL instances.

        Returns:
            A tuple containing an ephemeral certificate from
            the Cloud SQL instance as well as a datetime object
            representing the expiration time of the certificate.
        """
        headers = {
            "Authorization": f"Bearer {self._credentials.token}",
        }

        quoted_project = _quote_path_segment(project, "project")
        quoted_instance = _quote_path_segment(instance, "instance")
        url = f"{self._sqladmin_api_endpoint}/sql/{API_VERSION}/projects/{quoted_project}/instances/{quoted_instance}:generateEphemeralCert"

        data = {"public_key": pub_key}

        if enable_iam_auth:
            # down-scope credentials with only IAM login scope (refreshes them too)
            login_creds = _downscope_credentials(self._credentials)
            data["access_token"] = login_creds.token

        resp = await self._client.post(url, headers=headers, json=data)
        if resp.status >= 500:
            resp = await retry_50x(self._client.post, url, headers=headers, json=data)
        # try to get response json for better error message
        try:
            ret_dict = await resp.json()
            if resp.status >= 400:
                # if detailed error message is in json response, use as error message
                message = ret_dict.get("error", {}).get("message")
                if message:
                    resp.reason = message
        # skip, raise_for_status will catch all errors in finally block
        except Exception:  # noqa: BLE001, S110
            pass
        finally:
            resp.raise_for_status()

        try:
            ephemeral_cert: str = ret_dict["ephemeralCert"]["cert"]
        except KeyError as e:
            logger.error(
                "KeyError in _get_ephemeral parsing generateEphemeralCert: %s. Response dict: %s",
                e,
                ret_dict,
            )
            raise

        # decode cert to read expiration
        x509 = load_pem_x509_certificate(
            ephemeral_cert.encode("UTF-8"), default_backend()
        )
        expiration = x509.not_valid_after_utc
        # for IAM authentication OAuth2 token is embedded in cert so it
        # must still be valid for successful connection
        if enable_iam_auth:
            token_expiration: datetime.datetime = login_creds.expiry
            # google.auth library strips timezone info for backwards compatibality
            # reasons with Python 2. Add it back to allow timezone aware datetimes.
            # Ref: https://github.com/googleapis/google-auth-library-python/blob/49a5ff7411a2ae4d32a7d11700f9f961c55406a9/google/auth/_helpers.py#L93-L99
            token_expiration = token_expiration.replace(tzinfo=datetime.UTC)

            expiration = min(expiration, token_expiration)
        return ephemeral_cert, expiration

    async def get_authoritative_dns_names(
        self,
        conn_name: ConnectionName,
    ) -> tuple[tuple[str, ...], str]:
        """Fetch authoritative DNS names for conn_name from ConnectSettings metadata
        without generating an ephemeral certificate.
        """
        if self._credentials.token_state != TokenState.FRESH:
            self._credentials.refresh(requests.Request())

        metadata = await self._get_metadata(
            conn_name.project,
            conn_name.region,
            conn_name.instance_name,
        )
        return metadata.get("dns_names", ()), metadata.get("dns_name", "")

    async def get_connection_info(
        self,
        conn_name: ConnectionName,
        keys: asyncio.Future,
        enable_iam_auth: bool,
    ) -> ConnectionInfo:
        """Immediately performs a full refresh operation using the Cloud SQL
        Admin API.

        Args:
            conn_name (ConnectionName): The Cloud SQL instance's
                connection name.
            keys (asyncio.Future): A future to the client's public-private key
                pair.
            enable_iam_auth (bool): Whether an automatic IAM database
                authentication connection is being requested (Postgres and MySQL).

        Returns:
            ConnectionInfo: All the information required to connect securely to
                the Cloud SQL instance.
        Raises:
            AutoIAMAuthNotSupported: Database engine does not support automatic
                IAM authentication.
        """
        priv_key, pub_key = await keys
        # before making Cloud SQL Admin API calls, refresh creds if required
        if self._credentials.token_state != TokenState.FRESH:
            self._credentials.refresh(requests.Request())

        metadata_task = asyncio.create_task(
            self._get_metadata(
                conn_name.project,
                conn_name.region,
                conn_name.instance_name,
            )
        )

        ephemeral_task = asyncio.create_task(
            self._get_ephemeral(
                conn_name.project,
                conn_name.instance_name,
                pub_key,
                enable_iam_auth,
            )
        )
        try:
            metadata = await metadata_task
            # check if automatic IAM database authn is supported for database engine
            if enable_iam_auth and not metadata["database_version"].startswith(
                ("POSTGRES", "MYSQL")
            ):
                raise AutoIAMAuthNotSupported(
                    f"'{metadata['database_version']}' does not support "
                    "automatic IAM authentication. It is only supported with "
                    "Cloud SQL Postgres or MySQL instances."
                )
        except BaseException:
            # Cancellation while awaiting metadata also leaves the certificate
            # request running. Drain it without masking the original exception.
            ephemeral_task.cancel()
            await asyncio.gather(ephemeral_task, return_exceptions=True)
            raise

        ephemeral_cert, expiration = await ephemeral_task

        return ConnectionInfo(
            conn_name,
            ephemeral_cert,
            metadata["server_ca_cert"],
            priv_key,
            metadata["ip_addresses"],
            metadata["database_version"],
            expiration,
            server_ca_mode=metadata.get("server_ca_mode", ""),
            dns_name=metadata.get("dns_name", ""),
            dns_names=metadata.get("dns_names", ()),
        )

    async def close(self) -> None:
        """Close CloudSQLClient gracefully."""
        logger.debug("Waiting for Connector's http client to close")
        await self._client.close()
        logger.debug("Closed Connector's http client")
