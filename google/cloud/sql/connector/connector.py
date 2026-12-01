"""
Copyright 2019 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

  https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
import json
import logging
import os
import random
import re
import socket
import ssl
from threading import Thread
import time
from types import TracebackType
from typing import Any
import urllib.parse

import google.auth
from google.auth import external_account
from google.auth import external_account_authorized_user
from google.auth import impersonated_credentials
from google.auth.credentials import Credentials
from google.auth.credentials import with_scopes_if_required

from google.cloud.sql.connector import asyncpg
from google.cloud.sql.connector import pg8000
from google.cloud.sql.connector import psycopg
from google.cloud.sql.connector import pymysql
from google.cloud.sql.connector import pytds
from google.cloud.sql.connector.client import CloudSQLClient
from google.cloud.sql.connector.connection_info import ConnectionInfo
from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.enums import DriverMapping
from google.cloud.sql.connector.enums import IPTypes
from google.cloud.sql.connector.enums import RefreshStrategy
from google.cloud.sql.connector.exceptions import ClosedConnectorError
from google.cloud.sql.connector.exceptions import ConnectorLoopError
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.exceptions import ResourceExhaustedError
from google.cloud.sql.connector.instance import RefreshAheadCache
from google.cloud.sql.connector.lazy import LazyRefreshCache
from google.cloud.sql.connector.monitored_cache import MonitoredCache
from google.cloud.sql.connector.postgres_connection import PostgresConnection
from google.cloud.sql.connector.resolver import DefaultResolver
from google.cloud.sql.connector.resolver import DnsResolver
from google.cloud.sql.connector.sqldata_client import SqlDataClient
from google.cloud.sql.connector.utils import format_database_user
from google.cloud.sql.connector.utils import generate_keys

logger = logging.getLogger(name=__name__)

ASYNC_DRIVERS = ["asyncpg"]
SERVER_PROXY_PORT = 3307
_DEFAULT_SCHEME = "https://"
_DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
_SQLADMIN_HOST_TEMPLATE = "sqladmin.{universe_domain}"
_UNIVERSE_DOMAIN_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_DEFAULT_UNIVERSE_HOST_PATTERN = re.compile(
    rf"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*{re.escape(_DEFAULT_UNIVERSE_DOMAIN)}$"
)
_GCLOUD_ENV_CRED_SUFFIX = (
    " file via the GOOGLE_APPLICATION_CREDENTIALS environment variable"
)


def _validate_universe_domain_str(universe_domain: Any) -> str:
    """Validates that universe_domain is a valid non-empty domain string."""
    if not isinstance(universe_domain, str) or not _UNIVERSE_DOMAIN_RE.fullmatch(
        universe_domain
    ):
        raise ValueError("universe_domain must be a valid non-empty domain string.")
    return universe_domain


def _has_default_universe_host(url: Any) -> bool:
    """Checks whether an HTTPS URL's host is in the default googleapis.com universe."""
    if not isinstance(url, str) or not url or "#" in url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or "@" in parsed.netloc:
            return False
        host = parsed.hostname
        return bool(host and _DEFAULT_UNIVERSE_HOST_PATTERN.fullmatch(host))
    except ValueError:
        return False


def _has_matching_universe_host(url: Any, universe_domain: str) -> bool:
    """Checks whether an HTTPS URL's host is a subdomain of universe_domain."""
    if not isinstance(url, str) or not url or "#" in url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or "@" in parsed.netloc:
            return False
        host = parsed.hostname
        if not host:
            return False
        pattern = re.compile(
            rf"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+{re.escape(universe_domain.lower())}$"
        )
        return bool(pattern.fullmatch(host.lower()))
    except ValueError:
        return False


def _validate_external_account_endpoints(
    creds: Credentials, universe_domain: str
) -> None:
    """Rejects non-default external account endpoints when universe_domain defaults to googleapis.com."""
    if universe_domain.lower() != _DEFAULT_UNIVERSE_DOMAIN:
        return
    if isinstance(creds, external_account.Credentials):
        token_url = getattr(creds, "_token_url", None)
        impersonation_url = getattr(creds, "_service_account_impersonation_url", None)
        if not _has_default_universe_host(token_url) or (
            impersonation_url and not _has_default_universe_host(impersonation_url)
        ):
            raise ValueError(
                "External account credentials configured with a non-default "
                "endpoint host require an explicit matching universe_domain."
            )
    elif isinstance(creds, external_account_authorized_user.Credentials):
        token_url = getattr(creds, "_token_url", None)
        if token_url and not _has_default_universe_host(token_url):
            raise ValueError(
                "External account credentials configured with a non-default "
                "endpoint host require an explicit matching universe_domain."
            )


def _extract_adc_file_path(cred_file_path: Any) -> str | None:
    """Extracts the local filesystem path from google-auth's _cred_file_path metadata."""
    if not isinstance(cred_file_path, str) or not cred_file_path:
        return None
    candidate = cred_file_path.removesuffix(_GCLOUD_ENV_CRED_SUFFIX)
    return candidate if os.path.isfile(candidate) else None


def _validate_and_normalize_impersonated_credentials(
    creds: Credentials, universe_domain: str, scopes: list[str]
) -> Credentials:
    """Validates impersonated credentials' universe domain and endpoints, normalizing
    top-level universe_domain propagation when loaded from an ADC file.
    """
    target_universe = _validate_universe_domain_str(universe_domain)
    if not isinstance(creds, impersonated_credentials.Credentials):
        return creds

    adc_path = _extract_adc_file_path(getattr(creds, "_cred_file_path", None))
    if adc_path is not None:
        with open(adc_path, encoding="utf-8") as fh:
            info = json.load(fh)
        if isinstance(info, dict) and info.get("type") == "impersonated_service_account":
            top_universe = info.get("universe_domain")
            source_info = info.get("source_credentials")
            source_universe = (
                source_info.get("universe_domain")
                if isinstance(source_info, dict)
                else None
            )
            if top_universe is not None:
                _validate_universe_domain_str(top_universe)
            if source_universe is not None:
                _validate_universe_domain_str(source_universe)
            if (
                top_universe is not None
                and source_universe is not None
                and top_universe.lower() != source_universe.lower()
            ):
                raise ValueError(
                    "Conflicting universe_domain values in impersonated credentials "
                    f"({top_universe} vs {source_universe})."
                )
            effective_universe = (
                source_universe or top_universe or _DEFAULT_UNIVERSE_DOMAIN
            )
            if effective_universe.lower() != target_universe.lower():
                raise ValueError(
                    f"The configured universe domain ({target_universe}) does "
                    "not match the universe domain found in the credentials "
                    f"({effective_universe}). If you haven't configured the "
                    "universe domain explicitly, `googleapis.com` is the default."
                )
            impersonation_url = info.get("service_account_impersonation_url")
            if impersonation_url is not None and not _has_matching_universe_host(
                impersonation_url, target_universe
            ):
                raise ValueError(
                    "The service_account_impersonation_url host does not match "
                    f"the configured universe domain ({target_universe})."
                )
            cred_univ = getattr(creds, "universe_domain", None)
            if (
                top_universe is not None
                and source_universe is None
                and (
                    not isinstance(cred_univ, str)
                    or cred_univ.lower() != top_universe.lower()
                )
                and isinstance(source_info, dict)
            ):
                patched_info = {
                    **info,
                    "source_credentials": {
                        **source_info,
                        "universe_domain": top_universe,
                    },
                }
                effective_scopes = getattr(creds, "_target_scopes", None) or scopes
                reloaded = impersonated_credentials.Credentials.from_impersonated_service_account_info(
                    patched_info, scopes=effective_scopes
                )
                if creds.quota_project_id:
                    reloaded = reloaded.with_quota_project(creds.quota_project_id)
                if getattr(creds, "_iam_endpoint_override", None) is not None:
                    reloaded._iam_endpoint_override = creds._iam_endpoint_override
                reloaded._cred_file_path = creds._cred_file_path
                creds = reloaded

    source_creds = getattr(creds, "_source_credentials", None)
    source_cred_univ = getattr(source_creds, "universe_domain", None)
    if isinstance(source_cred_univ, str):
        _validate_universe_domain_str(source_cred_univ)
        if source_cred_univ.lower() != target_universe.lower():
            raise ValueError(
                f"The configured universe domain ({target_universe}) does not "
                "match the universe domain found in source_credentials "
                f"({source_cred_univ})."
            )
    if isinstance(source_creds, Credentials):
        _validate_external_account_endpoints(source_creds, target_universe)
    iam_override = getattr(creds, "_iam_endpoint_override", None)
    if iam_override is not None and not _has_matching_universe_host(
        iam_override, target_universe
    ):
        raise ValueError(
            "The impersonated credentials iam_endpoint_override host does not "
            f"match the configured universe domain ({target_universe})."
        )
    return creds


class SqlDataConnState:
    """Tracks connection state, fallback status, and resource exhaustion cooldown for SQL Data Service."""

    def __init__(self) -> None:
        self.allowed: bool = True
        self.cooldown_until: float | None = None
        self.backoff_counter: int = 0
        self.last_err: Exception | None = None

    def is_cooldown_active(self) -> bool:
        """Returns True if the instance connection is in cooldown due to resource exhaustion."""
        return bool(
            self.allowed
            and self.cooldown_until
            and time.time() < self.cooldown_until
        )

    def record_exhausted(self, err: Exception, base_cooldown: float) -> float:
        """Records a resource exhaustion error, increments backoff counter, and returns the cooldown duration."""
        if self.backoff_counter < 5:
            self.backoff_counter += 1
        backoff = _cooldown_backoff(base_cooldown, self.backoff_counter)
        self.cooldown_until = time.time() + backoff
        self.last_err = err
        return backoff

    def record_success(self) -> None:
        """Resets cooldown and backoff state on successful communication."""
        self.backoff_counter = 0
        self.cooldown_until = None
        self.last_err = None

    def record_fallback(self) -> None:
        """Marks SQL Data Service as not allowed for this instance."""
        self.allowed = False


def _cooldown_backoff(base_cooldown: float, attempt: int) -> float:
    multi = 1.618
    exp = float(attempt - 1) + random.random()
    return base_cooldown * (multi**exp)


class Connector:
    """Configure and create secure connections to Cloud SQL."""

    def __init__(
        self,
        ip_type: str | IPTypes = IPTypes.PUBLIC,
        enable_iam_auth: bool = False,
        timeout: int = 30,
        credentials: Credentials | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        quota_project: str | None = None,
        sqladmin_api_endpoint: str | None = None,
        user_agent: str | None = None,
        universe_domain: str | None = None,
        refresh_strategy: str | RefreshStrategy = RefreshStrategy.BACKGROUND,
        resolver: type[DefaultResolver | DnsResolver] = DefaultResolver,
        failover_period: int = 30,
        sql_data_endpoint: str | None = None,
        sql_data_stream_timeout: int = 7200,
        resource_exhausted_cooldown_period: float = 5.0,
    ) -> None:
        """Initializes a Connector instance.

        Args:
            ip_type (str | IPTypes): The default IP address type used to connect to
                Cloud SQL instances. Can be one of the following:
                IPTypes.PUBLIC ("PUBLIC"), IPTypes.PRIVATE ("PRIVATE"),
                IPTypes.PSC ("PSC"), or IPTypes.SQL_DATA ("SQL_DATA").
                Note: IPTypes.SQL_DATA is not currently supported with the
                asyncpg driver.
                Default: IPTypes.PUBLIC

            enable_iam_auth (bool): Enables automatic IAM database authentication
                (Postgres and MySQL) as the default authentication method for all
                connections.

            timeout (int): The default time limit in seconds for a connection before
                raising a TimeoutError.

            credentials (google.auth.credentials.Credentials): A credentials object
                created from the google-auth Python library to be used.
                If not specified, Application Default Credentials (ADC) are used.

            quota_project (str): The Project ID for an existing Google Cloud
                project. The project specified is used for quota and billing
                purposes. If not specified, defaults to project sourced from
                environment.

            loop (asyncio.AbstractEventLoop): Event loop to run asyncio tasks, if
                not specified, defaults to creating new event loop on background
                thread.

            sqladmin_api_endpoint (str): Base URL to use when calling the Cloud SQL
                Admin API endpoint. Defaults to "https://sqladmin.googleapis.com",
                this argument should only be used in development.

            universe_domain (str): The universe domain for Cloud SQL API calls.
                Default: "googleapis.com".

            refresh_strategy (str | RefreshStrategy): The default refresh strategy
                used to refresh SSL/TLS cert and instance metadata. Can be one
                of the following: RefreshStrategy.LAZY ("LAZY") or
                RefreshStrategy.BACKGROUND ("BACKGROUND").
                Default: RefreshStrategy.BACKGROUND

            resolver (DefaultResolver | DnsResolver): The class name of the
                resolver to use for resolving the Cloud SQL instance connection
                name. To resolve a DNS record to an instance connection name, use
                DnsResolver.
                Default: DefaultResolver

            failover_period (int): The time interval in seconds between each
                attempt to check if a failover has occured for a given instance.
                Must be used with `resolver=DnsResolver` to have any effect.
                Default: 30

            sql_data_endpoint (str | None): Endpoint host for SQL Data Service
                calls. If not specified, derived from `sqladmin_api_endpoint`.
                Default: "sqladmin.googleapis.com".

            sql_data_stream_timeout (int): Timeout in seconds for the SQL Data
                Service gRPC stream. Default: 7200.

            resource_exhausted_cooldown_period (float): Cooldown period in seconds
                after a ResourceExhausted error. Default: 5.0.
        """
        # if refresh_strategy is str, convert to RefreshStrategy enum
        if isinstance(refresh_strategy, str):
            refresh_strategy = RefreshStrategy._from_str(refresh_strategy)
        self._refresh_strategy = refresh_strategy
        # if event loop is given, use for background tasks
        if loop:
            self._loop: asyncio.AbstractEventLoop = loop
            self._thread: Thread | None = None
            # if lazy refresh is specified we should lazy init keys
            if self._refresh_strategy == RefreshStrategy.LAZY:
                self._keys: asyncio.Future | None = None
            else:
                self._keys = loop.create_task(generate_keys())
        # if no event loop is given, spin up new loop in background thread
        else:
            self._loop = asyncio.new_event_loop()
            self._thread = Thread(target=self._loop.run_forever, daemon=True)
            self._thread.start()
            # if lazy refresh is specified we should lazy init keys
            if self._refresh_strategy == RefreshStrategy.LAZY:
                self._keys = None
            else:
                self._keys = asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(generate_keys(), self._loop),
                    loop=self._loop,
                )
        # initialize dict to store caches, key is a tuple consisting of instance
        # connection name string and enable_iam_auth boolean flag
        self._cache: dict[tuple[str, bool], MonitoredCache] = {}
        self._client: CloudSQLClient | None = None
        self._closed: bool = False

        try:
            # Resolve credentials without scoping first so google.auth.default()
            # does not trigger external_account.Credentials.get_project_id()
            # before universe_domain and endpoint-host validation.
            scopes = ["https://www.googleapis.com/auth/sqlservice.admin"]
            if credentials:
                # verify custom credentials are proper type
                # and at least base class of google.auth.credentials
                if not isinstance(credentials, Credentials):
                    raise TypeError(
                        "credentials must be of type google.auth.credentials.Credentials,"
                        f" got {type(credentials)}"
                    )
                raw_credentials = credentials
            # otherwise use application default credentials
            else:
                raw_credentials, _ = google.auth.default()
            # set default params for connections
            self._timeout = timeout
            self._enable_iam_auth = enable_iam_auth
            self._user_agent = user_agent
            self._resolver_cls = resolver
            self._resolver: DefaultResolver | DnsResolver | None = None
            self._failover_period = failover_period
            # if ip_type is str, convert to IPTypes enum
            if isinstance(ip_type, str):
                ip_type = IPTypes._from_str(ip_type)
            self._ip_type = ip_type
            # check for quota project arg and then env var
            if quota_project:
                self._quota_project = quota_project
            else:
                self._quota_project = os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")  # type: ignore
            # check for universe domain arg and then env var
            if universe_domain:
                self._universe_domain = universe_domain
            else:
                self._universe_domain = os.environ.get("GOOGLE_CLOUD_UNIVERSE_DOMAIN")  # type: ignore
            _validate_universe_domain_str(self.universe_domain)
            # construct service endpoint for Cloud SQL Admin API calls
            if not sqladmin_api_endpoint:
                self._sqladmin_api_endpoint = (
                    _DEFAULT_SCHEME
                    + _SQLADMIN_HOST_TEMPLATE.format(
                        universe_domain=self.universe_domain
                    )
                )
            # otherwise if endpoint override is passed in use it
            else:
                self._sqladmin_api_endpoint = sqladmin_api_endpoint

            raw_credentials = _validate_and_normalize_impersonated_credentials(
                raw_credentials, self.universe_domain, scopes
            )
            # validate that the universe domain of the credentials matches the
            # universe domain of the service endpoint before scoping
            if raw_credentials.universe_domain.lower() != self.universe_domain.lower():
                raise ValueError(
                    f"The configured universe domain ({self.universe_domain}) does "
                    "not match the universe domain found in the credentials "
                    f"({raw_credentials.universe_domain}). If you haven't "
                    "configured the universe domain explicitly, `googleapis.com` "
                    "is the default."
                )
            _validate_external_account_endpoints(raw_credentials, self.universe_domain)
            self._credentials = with_scopes_if_required(raw_credentials, scopes=scopes)
        except Exception:
            if self._thread and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=3)
            raise
        if sql_data_endpoint:
            self._sql_data_endpoint = sql_data_endpoint
        else:
            self._sql_data_endpoint = (
                self._sqladmin_api_endpoint.split("://", 1)[-1].split("/", 1)[0]
            )
        self._sql_data_stream_timeout = sql_data_stream_timeout
        self._resource_exhausted_cooldown_period = (
            resource_exhausted_cooldown_period
        )
        self._sql_data_fallback_cache: set[str] = set()
        self._sql_data_conn_state: dict[str, SqlDataConnState] = {}
        self._sqldata_clients: set[Any] = set()
        self._sqldata_client: SqlDataClient | None = None



    @property
    def universe_domain(self) -> str:
        return self._universe_domain or _DEFAULT_UNIVERSE_DOMAIN

    def connect(
        self, instance_connection_string: str, driver: str, **kwargs: Any
    ) -> Any:
        """Connect to a Cloud SQL instance.

        Prepares and returns a database connection object connected to a Cloud
        SQL instance using SSL/TLS. Starts a background refresh to periodically
        retrieve up-to-date ephemeral certificate and instance metadata.

        Args:
            instance_connection_string (str): The instance connection name of the
                Cloud SQL instance to connect to. Takes the form of
                "project-id:region:instance-name"

                Example: "my-project:us-central1:my-instance"

            driver (str): A string representing the database driver to connect
                with. Supported drivers are pymysql, pg8000, and pytds.

            **kwargs: Any driver-specific arguments to pass to the underlying
                driver .connect call.

        Returns:
            A DB-API connection to the specified Cloud SQL instance.
        """

        # connect runs sync database connections on background thread.
        # Async database connections should call 'connect_async' directly to
        # avoid hanging indefinitely.

        # Check if the connector is closed before attempting to connect.
        if self._closed:
            raise ClosedConnectorError(
                "Connection attempt failed because the connector has already been closed."
            )
        connect_future = asyncio.run_coroutine_threadsafe(
            self.connect_async(instance_connection_string, driver, **kwargs),
            self._loop,
        )
        return connect_future.result()

    def _get_or_create_cache(
        self,
        conn_name: ConnectionName,
        enable_iam_auth: bool,
        ip_type: IPTypes | None = None,
    ) -> MonitoredCache:
        assert self._client is not None, "client must be initialized before creating cache"
        assert self._keys is not None, "keys must be initialized before creating cache"
        assert self._resolver is not None, "resolver must be initialized before creating cache"
        if (str(conn_name), enable_iam_auth) in self._cache and not self._cache[
            (str(conn_name), enable_iam_auth)
        ].closed:
            return self._cache[(str(conn_name), enable_iam_auth)]

        effective_ip_type = ip_type if ip_type is not None else self._ip_type
        dial_func = partial(
            self._dial_probe_connection,
            enable_iam_auth=enable_iam_auth,
            ip_type=effective_ip_type,
        )

        if self._refresh_strategy == RefreshStrategy.LAZY:
            logger.debug(
                f"['{conn_name}']: Refresh strategy is set to lazy refresh"
            )
            cache: LazyRefreshCache | RefreshAheadCache = LazyRefreshCache(
                conn_name,
                self._client,
                self._keys,
                enable_iam_auth,
                ip_type=effective_ip_type,
                timeout=self._timeout,
                dial_func=dial_func,
            )
        else:
            logger.debug(
                f"['{conn_name}']: Refresh strategy is set to backgound refresh"
            )
            cache = RefreshAheadCache(
                conn_name,
                self._client,
                self._keys,
                enable_iam_auth,
                ip_type=effective_ip_type,
                timeout=self._timeout,
                dial_func=dial_func,
            )
        # wrap cache as a MonitoredCache
        monitored_cache = MonitoredCache(
            cache,
            self._failover_period,
            self._resolver,
        )
        logger.debug(f"['{conn_name}']: Connection info added to cache")
        self._cache[(str(conn_name), enable_iam_auth)] = monitored_cache
        return monitored_cache

    async def connect_async(
        self, instance_connection_string: str, driver: str, **kwargs: Any
    ) -> Any:
        """Connect asynchronously to a Cloud SQL instance.

        Prepares and returns a database connection object connected to a Cloud
        SQL instance using SSL/TLS. Schedules a refresh to periodically
        retrieve up-to-date ephemeral certificate and instance metadata. Async
        version of Connector.connect.

        Args:
            instance_connection_string (str): The instance connection name of the
                Cloud SQL instance to connect to. Takes the form of
                "project-id:region:instance-name"

                Example: "my-project:us-central1:my-instance"

            driver (str): A string representing the database driver to connect
                with. Supported drivers are pymysql, asyncpg, pg8000, and pytds.

            **kwargs: Any driver-specific arguments to pass to the underlying
                driver .connect call.

        Returns:
            A DB-API connection to the specified Cloud SQL instance.

        Raises:
            ValueError: Connection attempt with built-in database authentication
                and then subsequent attempt with IAM database authentication.
            KeyError: Unsupported database driver Must be one of pymysql, asyncpg,
                pg8000, and pytds.
            RuntimeError: Connector has been closed. Cannot connect using a closed
                Connector.
        """
        if self._closed:
            raise ClosedConnectorError(
                "Connection attempt failed because the connector has already been closed."
            )
        # check if event loop is running in current thread
        if self._loop != asyncio.get_running_loop():
            raise ConnectorLoopError(
                "Running event loop does not match 'connector._loop'. "
                "Connector.connect_async() must be called from the event loop "
                "the Connector was initialized with. If you need to connect "
                "across event loops, please use a new Connector object."
            )

        if self._keys is None:
            self._keys = asyncio.create_task(generate_keys())
        if self._client is None:
            # lazy init client as it has to be initialized in async context
            self._client = CloudSQLClient(
                self._sqladmin_api_endpoint,
                self._quota_project,
                self._credentials,
                user_agent=self._user_agent,
                driver=driver,
            )
        if self._resolver is None:
            self._resolver = self._resolver_cls(client=self._client)
        enable_iam_auth = kwargs.pop("enable_iam_auth", self._enable_iam_auth)
        ip_type = kwargs.pop("ip_type", self._ip_type)
        if isinstance(ip_type, str):
            ip_type = IPTypes._from_str(ip_type)

        conn_name = await self._resolver.resolve(instance_connection_string)
        if ip_type != IPTypes.SQL_DATA:
            monitored_cache = self._get_or_create_cache(
                conn_name, enable_iam_auth, ip_type
            )

        connect_func = {
            "pymysql": pymysql.connect,
            "pg8000": pg8000.connect,
            "asyncpg": asyncpg.connect,
            "pytds": pytds.connect,
            "psycopg": psycopg.connect,
        }

        # only accept supported database drivers
        try:
            connector: Callable = connect_func[driver]  # type: ignore
        except KeyError:
            raise KeyError(f"Driver '{driver}' is not supported.")
        kwargs["timeout"] = kwargs.get("timeout", self._timeout)

        # Host and ssl options come from the certificates and metadata, so we don't
        # want the user to specify them.
        kwargs.pop("host", None)
        kwargs.pop("ssl", None)
        kwargs.pop("port", None)

        # attempt to establish connection
        try:
            if ip_type == IPTypes.SQL_DATA:
                if driver in ASYNC_DRIVERS:
                    raise IncompatibleDriverError(
                        f"Driver '{driver}' is not supported with ip_type '{ip_type}'."
                    )
                state = self._sql_data_conn_state.setdefault(
                    str(conn_name), SqlDataConnState()
                )
                if state.is_cooldown_active():
                    logger.debug(
                        f"['{conn_name}']: SQL Data Service in cooldown until {state.cooldown_until}"
                    )
                    raise ResourceExhaustedError(
                        "cooldown active", str(conn_name), state.last_err
                    )

                logger.debug(f"['{conn_name}']: Connecting via SQL Data Service tunnel")
                if enable_iam_auth:
                    engine = DriverMapping[driver.upper()].value
                    formatted_user = format_database_user(
                        engine, kwargs["user"]
                    )
                    if formatted_user != kwargs["user"]:
                        logger.debug(
                            f"['{instance_connection_string}']: Truncated IAM database username from {kwargs['user']} to {formatted_user}"
                        )
                        kwargs["user"] = formatted_user

                if self._sqldata_client is None:
                    sqldata_client = SqlDataClient(
                        endpoint=self._sql_data_endpoint,
                        credentials=self._credentials,
                        quota_project=self._quota_project,
                        timeout=self._sql_data_stream_timeout,
                    )
                    self._sqldata_client = sqldata_client
                    self._sqldata_clients.add(sqldata_client)
                    sqldata_client._on_close_callbacks.append(
                        lambda: self._sqldata_clients.discard(sqldata_client)
                    )
                else:
                    sqldata_client = self._sqldata_client

                def on_resource_exhausted(err: Exception) -> None:
                    backoff = state.record_exhausted(
                        err, self._resource_exhausted_cooldown_period
                    )
                    logger.debug(
                        f"['{conn_name}']: ResourceExhausted occurred, backing off for {backoff:.2f}s "
                        f"(attempt {state.backoff_counter})"
                    )

                def on_success() -> None:
                    state.record_success()

                def on_fallback(name: str) -> None:
                    state.record_fallback()
                    self._sql_data_fallback_cache.add(name)

                def is_fallback_cached(name: str) -> bool:
                    return not state.allowed or name in self._sql_data_fallback_cache

                # Defer cache creation and connect_info call
                async def get_conn_info():
                    cache = self._get_or_create_cache(conn_name, enable_iam_auth)
                    return await cache.connect_info()

                sock = await sqldata_client.connect(
                    instance_connection_name=str(conn_name),
                    region=conn_name.region,
                    project=conn_name.project,
                    get_conn_info=get_conn_info,
                    enable_iam_auth=enable_iam_auth,
                    on_fallback=on_fallback,
                    is_fallback_cached=is_fallback_cached,
                    on_resource_exhausted=on_resource_exhausted,
                    on_success=on_success,
                    connect_timeout=kwargs.get("timeout", self._timeout),
                )

                cache = None
                if conn_name.domain_name:
                    cache = self._get_or_create_cache(conn_name, enable_iam_auth)
                    cache.sockets.append(sock)

                connect_partial = partial(
                    connector,
                    "127.0.0.1",
                    sock,
                    **kwargs,
                )
                try:
                    return await self._loop.run_in_executor(None, connect_partial)
                except Exception:
                    sock.close()
                    if conn_name.domain_name and cache:
                        cache._purge_closed_sockets()
                    raise
            else:
                try:
                    conn_info = await monitored_cache.connect_info()
                    # validate driver matches intended database engine
                    DriverMapping.validate_engine(driver, conn_info.database_version)
                    preferred_ips = conn_info.get_preferred_ips(ip_type)
                except Exception:
                    # with an error from Cloud SQL Admin API call or IP type, invalidate
                    # the cache and re-raise the error
                    await self._remove_cached(str(conn_name), enable_iam_auth)
                    raise

                targets = await self._resolve_targets(conn_info, preferred_ips)
                # format `user` param for automatic IAM database authn
                if enable_iam_auth:
                    formatted_user = format_database_user(
                        conn_info.database_version, kwargs["user"]
                    )
                    if formatted_user != kwargs["user"]:
                        logger.debug(
                            f"['{instance_connection_string}']: Truncated IAM database username from {kwargs['user']} to {formatted_user}"
                        )
                        kwargs["user"] = formatted_user

                last_ex = None
                for target_ip in targets:
                    logger.debug(f"['{conn_info.conn_name}']: Connecting to {target_ip}:3307")
                    try:
                        # async drivers are unblocking and can be awaited directly
                        if driver in ASYNC_DRIVERS:
                            conn = await connector(
                                target_ip,
                                await conn_info.create_ssl_context(enable_iam_auth),
                                **kwargs,
                            )
                            if (
                                enable_iam_auth
                                and conn_info.database_version.startswith("POSTGRES")
                            ):
                                db_name = kwargs.get("database")
                                if db_name is None:
                                    db_name = kwargs.get("db")
                                user = kwargs.get("user")
                                if user:
                                    monitored_cache.record_principal(
                                        str(user),
                                        str(db_name) if db_name else str(user),
                                    )
                            last_ex = None
                            return conn

                        # Create socket with SSLContext for sync drivers
                        ctx = await conn_info.create_ssl_context(enable_iam_auth)
                        raw_sock = socket.create_connection((target_ip, SERVER_PROXY_PORT))
                        sync_sock: socket.socket | ssl.SSLSocket | PostgresConnection
                        try:
                            sync_sock = ctx.wrap_socket(
                                raw_sock,
                                server_hostname=target_ip,
                            )
                        except Exception:
                            raw_sock.close()
                            raise

                        if (
                            enable_iam_auth
                            and conn_info.database_version.startswith("POSTGRES")
                        ):
                            sync_sock = PostgresConnection(
                                sync_sock,
                                on_startup=monitored_cache.record_principal,
                            )

                        # If this connection was opened using a domain name, then store it
                        # for later in case we need to forcibly close it on failover.
                        if conn_info.conn_name.domain_name:
                            monitored_cache.sockets.append(sync_sock)
                        # Synchronous drivers are blocking and run using executor
                        connect_partial = partial(
                            connector,
                            target_ip,
                            sync_sock,
                            **kwargs,
                        )
                        conn = await self._loop.run_in_executor(None, connect_partial)
                        last_ex = None
                        return conn
                    except Exception as e:  # noqa: BLE001
                        logger.debug(
                            f"['{conn_info.conn_name}']: Connection to {target_ip} failed: {e}"
                        )
                        last_ex = e
                if last_ex:
                    raise last_ex

        except Exception:
            # with any exception, we attempt a force refresh, then throw the error
            cached_entry = self._cache.get((str(conn_name), enable_iam_auth))
            if cached_entry:
                await cached_entry.force_refresh()
            raise

    async def _remove_cached(
        self, instance_connection_string: str, enable_iam_auth: bool
    ) -> None:
        """Stops all background refreshes and deletes the connection
        info cache from the map of caches.
        """
        logger.debug(
            f"['{instance_connection_string}']: Removing connection info from cache"
        )
        # remove cache from stored caches and close it
        cache = self._cache.pop((instance_connection_string, enable_iam_auth))
        await cache.close()

    async def _resolve_targets(
        self,
        conn_info: ConnectionInfo,
        preferred_ips: list[str],
    ) -> list[str]:
        """Resolves target IP addresses for a Cloud SQL instance, with DNS fallback."""
        targets: list[str] = []
        if conn_info.conn_name.domain_name and isinstance(self._resolver, DnsResolver):
            try:
                ips = await self._resolver.resolve_a_record(
                    conn_info.conn_name.domain_name
                )
                if ips:
                    targets.extend(ips)
                    logger.debug(
                        f"['{conn_info.conn_name}']: Custom DNS name "
                        f"'{conn_info.conn_name.domain_name}' resolved to '{ips}', "
                        "using it to connect"
                    )
                else:
                    logger.debug(
                        f"['{conn_info.conn_name}']: Custom DNS name "
                        f"'{conn_info.conn_name.domain_name}' resolved but returned no "
                        f"entries, using '{preferred_ips}' from instance metadata"
                    )
                    targets.extend(preferred_ips)
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    f"['{conn_info.conn_name}']: Custom DNS name "
                    f"'{conn_info.conn_name.domain_name}' did not resolve to an IP "
                    f"address: {e}, using '{preferred_ips}' from instance metadata"
                )
                targets.extend(preferred_ips)
        else:
            targets.extend(preferred_ips)
        return targets

    async def _dial_probe_connection(
        self,
        conn_info: ConnectionInfo,
        enable_iam_auth: bool,
        ip_type: IPTypes | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Dials a TLS probe connection using the connector's IP resolution and SSLContext."""
        effective_ip_type = ip_type if ip_type is not None else self._ip_type
        preferred_ips = conn_info.get_preferred_ips(effective_ip_type)
        targets = await self._resolve_targets(conn_info, preferred_ips)

        if not targets:
            raise ConnectionError(
                f"No target IP addresses found for {conn_info.conn_name}"
            )

        ssl_context = await conn_info.create_ssl_context(enable_iam_auth)
        server_hostname = (
            conn_info.conn_name.domain_name
            if conn_info.conn_name.domain_name
            else None
        )

        last_err: Exception | None = None
        for target in targets:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        host=target,
                        port=SERVER_PROXY_PORT,
                        ssl=ssl_context,
                        server_hostname=server_hostname,
                    ),
                    timeout=float(max(1, self._timeout)),
                )
                return reader, writer
            except Exception as e:  # noqa: BLE001
                last_err = e
        if last_err:
            raise last_err
        raise ConnectionError(
            f"Failed to connect to any target for {conn_info.conn_name}"
        )

    def __enter__(self) -> Any:
        """Enter context manager by returning Connector object"""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit context manager by closing Connector"""
        self.close()

    async def __aenter__(self) -> Any:
        """Enter async context manager by returning Connector object"""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit async context manager by closing Connector"""
        await self.close_async()

    def close(self) -> None:
        """Close Connector by stopping tasks and releasing resources."""
        if self._loop.is_running():
            close_future = asyncio.run_coroutine_threadsafe(
                self.close_async(), loop=self._loop
            )
            try:
                # Will attempt to safely shut down tasks for 3s
                close_future.result(timeout=3)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error during close_async: {e}")
        # if background thread exists for Connector, clean it up
        if self._thread:
            if self._loop.is_running():
                # stop event loop running in background thread
                self._loop.call_soon_threadsafe(self._loop.stop)
            # wait for thread to finish closing (i.e. loop to stop)
            self._thread.join()

    async def close_async(self) -> None:
        """Helper function to cancel the cache's tasks
        and close aiohttp.ClientSession."""
        self._closed = True
        self._sqldata_client = None
        if self._client:
            await self._client.close()
        await asyncio.gather(
            *[cache.close() for cache in self._cache.values()],
            *[client.close() for client in list(self._sqldata_clients)],
            return_exceptions=True,
        )


async def create_async_connector(
    ip_type: str | IPTypes = IPTypes.PUBLIC,
    enable_iam_auth: bool = False,
    timeout: int = 30,
    credentials: Credentials | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    quota_project: str | None = None,
    sqladmin_api_endpoint: str | None = None,
    user_agent: str | None = None,
    universe_domain: str | None = None,
    refresh_strategy: str | RefreshStrategy = RefreshStrategy.BACKGROUND,
    resolver: type[DefaultResolver | DnsResolver] = DefaultResolver,
    failover_period: int = 30,
    sql_data_endpoint: str | None = None,
    sql_data_stream_timeout: int = 7200,
    resource_exhausted_cooldown_period: float = 5.0,
) -> Connector:
    """Helper function to create Connector object for asyncio connections.

    Force use of Connector in an asyncio context. Auto-detect and use current
    thread's running event loop.

    Args:
        ip_type (str | IPTypes): The default IP address type used to connect to
            Cloud SQL instances. Can be one of the following:
            IPTypes.PUBLIC ("PUBLIC"), IPTypes.PRIVATE ("PRIVATE"),
            IPTypes.PSC ("PSC"), or IPTypes.SQL_DATA ("SQL_DATA").
            Note: IPTypes.SQL_DATA is not currently supported with the
            asyncpg driver.
            Default: IPTypes.PUBLIC

        enable_iam_auth (bool): Enables automatic IAM database authentication
            (Postgres and MySQL) as the default authentication method for all
            connections.

        timeout (int): The default time limit in seconds for a connection before
            raising a TimeoutError.

        credentials (google.auth.credentials.Credentials): A credentials object
            created from the google-auth Python library to be used.
            If not specified, Application Default Credentials (ADC) are used.

        quota_project (str): The Project ID for an existing Google Cloud
            project. The project specified is used for quota and billing
            purposes. If not specified, defaults to project sourced from
            environment.

        loop (asyncio.AbstractEventLoop): Event loop to run asyncio tasks, if
            not specified, defaults to creating new event loop on background
            thread.

        sqladmin_api_endpoint (str): Base URL to use when calling the Cloud SQL
            Admin API endpoint. Defaults to "https://sqladmin.googleapis.com",
            this argument should only be used in development.

        universe_domain (str): The universe domain for Cloud SQL API calls.
                Default: "googleapis.com".

        refresh_strategy (str | RefreshStrategy): The default refresh strategy
            used to refresh SSL/TLS cert and instance metadata. Can be one
            of the following: RefreshStrategy.LAZY ("LAZY") or
            RefreshStrategy.BACKGROUND ("BACKGROUND").
            Default: RefreshStrategy.BACKGROUND

        resolver (DefaultResolver | DnsResolver): The class name of the
            resolver to use for resolving the Cloud SQL instance connection
            name. To resolve a DNS record to an instance connection name, use
            DnsResolver.
            Default: DefaultResolver

        failover_period (int): The time interval in seconds between each
            attempt to check if a failover has occured for a given instance.
            Must be used with `resolver=DnsResolver` to have any effect.
            Default: 30

        sql_data_endpoint (str | None): Endpoint host for SQL Data Service
            calls. If not specified, derived from `sqladmin_api_endpoint`.
            Default: "sqladmin.googleapis.com".

        sql_data_stream_timeout (int): Timeout in seconds for the SQL Data
            Service gRPC stream. Default: 7200.

        resource_exhausted_cooldown_period (float): Cooldown period in seconds
            after a ResourceExhausted error. Default: 5.0.

    Returns:
        A Connector instance configured with running event loop.
    """
    # if no loop given, automatically detect running event loop
    if loop is None:
        loop = asyncio.get_running_loop()
    return Connector(
        ip_type=ip_type,
        enable_iam_auth=enable_iam_auth,
        timeout=timeout,
        credentials=credentials,
        loop=loop,
        quota_project=quota_project,
        sqladmin_api_endpoint=sqladmin_api_endpoint,
        user_agent=user_agent,
        universe_domain=universe_domain,
        refresh_strategy=refresh_strategy,
        resolver=resolver,
        failover_period=failover_period,
        sql_data_endpoint=sql_data_endpoint,
        sql_data_stream_timeout=sql_data_stream_timeout,
        resource_exhausted_cooldown_period=resource_exhausted_cooldown_period,
    )
