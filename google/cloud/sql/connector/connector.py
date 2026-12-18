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
import logging
import os
import random
import socket
import ssl
from threading import Lock
from threading import Thread
import time
from types import TracebackType
from typing import Any

import google.auth
from google.auth.credentials import Credentials
from google.auth.credentials import with_scopes_if_required

from google.cloud.sql.connector import asyncpg
from google.cloud.sql.connector import pg8000
from google.cloud.sql.connector import psycopg
from google.cloud.sql.connector import pymysql
from google.cloud.sql.connector import pytds
from google.cloud.sql.connector import telemetry
from google.cloud.sql.connector.client import CloudSQLClient
from google.cloud.sql.connector.connection_info import ConnectionInfo
from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.enums import ComputePlatform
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
from google.cloud.sql.connector.telemetry import _TelemetryMixin
from google.cloud.sql.connector.telemetry import classify_dial_error
from google.cloud.sql.connector.telemetry import CONNECT_ERROR
from google.cloud.sql.connector.telemetry import CONNECT_SUCCESS
from google.cloud.sql.connector.telemetry import detect_database_engine_type
from google.cloud.sql.connector.telemetry import InstrumentedSocket
from google.cloud.sql.connector.telemetry import MetricAttributes
from google.cloud.sql.connector.telemetry import MetricRecorderType
from google.cloud.sql.connector.telemetry import NullMetricRecorder
from google.cloud.sql.connector.telemetry import validate_compute_platform
from google.cloud.sql.connector.tls_verify import is_authorized_domain_name
from google.cloud.sql.connector.tls_verify import log_cn_fallback_warning
from google.cloud.sql.connector.tls_verify import normalize_dns_name
from google.cloud.sql.connector.utils import format_database_user
from google.cloud.sql.connector.utils import generate_keys

logger = logging.getLogger(name=__name__)

ASYNC_DRIVERS = ["asyncpg"]
SERVER_PROXY_PORT = 3307
_DEFAULT_SCHEME = "https://"
_DEFAULT_UNIVERSE_DOMAIN = "googleapis.com"
_SQLADMIN_HOST_TEMPLATE = "sqladmin.{universe_domain}"
_SQL_DATA_DOMAIN_CACHE_TTL_SECONDS = 300.0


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


class Connector(_TelemetryMixin):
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
        enable_builtin_metrics: bool | None = None,
        application_name: str = "",
        compute_platform: str | ComputePlatform | None = None,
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

            enable_builtin_metrics (bool | None): Enables or disables built-in
                client-side Cloud Monitoring metrics export. Defaults to True
                for the default universe domain and googleapis.com endpoints,
                and False otherwise. Connection attempts and latencies are
                measured across full connection establishment (including
                database driver login).

            application_name (str): Optional application name attached to the
                built-in metrics monitored resource labels. Default: "".

            compute_platform (str | ComputePlatform | None): Optional compute
                platform override (e.g. ComputePlatform.GKE, "cloud_run") for
                built-in metrics. If omitted, detected automatically from
                environment variables and GCE metadata. Default: None.
        """
        # if refresh_strategy is str, convert to RefreshStrategy enum
        if isinstance(refresh_strategy, str):
            refresh_strategy = RefreshStrategy._from_str(refresh_strategy)
        self._refresh_strategy = refresh_strategy
        # Validate compute_platform eagerly before starting any background thread.
        validated_compute_platform = validate_compute_platform(compute_platform)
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

        # initialize credentials
        scopes = ["https://www.googleapis.com/auth/sqlservice.admin"]
        used_adc = credentials is None
        if credentials:
            # verify custom credentials are proper type
            # and atleast base class of google.auth.credentials
            if not isinstance(credentials, Credentials):
                raise TypeError(
                    "credentials must be of type google.auth.credentials.Credentials,"
                    f" got {type(credentials)}"
                )
            self._credentials = with_scopes_if_required(credentials, scopes=scopes)
        # otherwise use application default credentials
        else:
            self._credentials, _ = google.auth.default(scopes=scopes)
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
        # construct service endpoint for Cloud SQL Admin API calls
        if not sqladmin_api_endpoint:
            self._sqladmin_api_endpoint = (
                _DEFAULT_SCHEME
                + _SQLADMIN_HOST_TEMPLATE.format(universe_domain=self.universe_domain)
            )
        # otherwise if endpoint override is passed in use it
        else:
            self._sqladmin_api_endpoint = sqladmin_api_endpoint

        # validate that the universe domain of the credentials matches the
        # universe domain of the service endpoint
        if self._credentials.universe_domain != self.universe_domain:
            raise ValueError(
                f"The configured universe domain ({self.universe_domain}) does "
                "not match the universe domain found in the credentials "
                f"({self._credentials.universe_domain}). If you haven't "
                "configured the universe domain explicitly, `googleapis.com` "
                "is the default."
            )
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
        self._sql_data_dns_names_cache: dict[
            str, tuple[tuple[str, ...], str, float]
        ] = {}
        self._sqldata_clients: set[Any] = set()
        self._sqldata_client: SqlDataClient | None = None
        self._warned_cn_fallback_keys: set[tuple[str, str]] = set()
        self._warned_cn_fallback_lock = Lock()
        self._init_telemetry(
            enable_builtin_metrics=enable_builtin_metrics,
            application_name=application_name,
            compute_platform=validated_compute_platform,
            credentials=credentials if not used_adc else None,
            used_adc=used_adc,
            universe_domain=self.universe_domain,
            sqladmin_api_endpoint=sqladmin_api_endpoint,
            sql_data_endpoint=sql_data_endpoint,
            quota_project=self._quota_project,
            user_agent=self._user_agent,
        )

    def _warn_cn_fallback_once(
        self, domain_name: str, connection_string: str
    ) -> None:
        """Log the CN-fallback warning at most once per (normalized domain, instance)."""
        key = (normalize_dns_name(domain_name), connection_string)
        with self._warned_cn_fallback_lock:
            if key in self._warned_cn_fallback_keys:
                return
            self._warned_cn_fallback_keys.add(key)
        log_cn_fallback_warning(domain_name, connection_string)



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

        if self._enable_builtin_metrics and not self._telemetry_started:
            if (
                self._telemetry_start_future is None
                or self._telemetry_start_future.done()
            ):
                self._telemetry_start_future = self._loop.run_in_executor(
                    None, self._ensure_telemetry_started
                )
            wait_timeout = min(
                float(self._timeout), telemetry.TELEMETRY_INIT_WAIT_TIMEOUT_S
            )
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._telemetry_start_future),
                    timeout=wait_timeout,
                )
            except TimeoutError:
                logger.debug(
                    "Built-in metrics initialization timed out after %.2fs; "
                    "proceeding without blocking connection",
                    wait_timeout,
                )
            if self._closed:
                raise ClosedConnectorError(
                    "Connection attempt failed because the connector has already been closed."
                )

        start_time = time.monotonic()
        conn_name = await self._resolver.resolve(instance_connection_string)
        mr = self._metric_recorder(
            conn_name.project, conn_name.region, conn_name.instance_name
        )

        def _record_dial_failure(
            err: BaseException,
            *,
            fail_ip_type: IPTypes | str = ip_type,
            fail_start: float = start_time,
            is_refresh: bool = False,
            recorder: MetricRecorderType | None = None,
        ) -> None:
            target_mr = mr if recorder is None else recorder
            part, attempt_status = classify_dial_error(err, is_refresh=is_refresh)
            fail_attrs = MetricAttributes(
                iam_authn=enable_iam_auth,
                ip_type=fail_ip_type,
                dial_status=CONNECT_ERROR,
                connection_part=part,
                attempt_status=attempt_status,
            )
            target_mr.record_connect_latencies(
                fail_attrs, max(0.0, (time.monotonic() - fail_start) * 1000.0)
            )
            target_mr.record_open_connection_count(fail_attrs)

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
        except KeyError as e:
            key_err = KeyError(f"Driver '{driver}' is not supported.")
            _record_dial_failure(key_err)
            raise key_err from e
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
                    incompat_err = IncompatibleDriverError(
                        f"Driver '{driver}' is not supported with ip_type '{ip_type}'."
                    )
                    _record_dial_failure(incompat_err)
                    raise incompat_err
                state = self._sql_data_conn_state.setdefault(
                    str(conn_name), SqlDataConnState()
                )
                if state.is_cooldown_active():
                    logger.debug(
                        f"['{conn_name}']: SQL Data Service in cooldown until {state.cooldown_until}"
                    )
                    cooldown_err = ResourceExhaustedError(
                        "cooldown active", str(conn_name), state.last_err
                    )
                    _record_dial_failure(cooldown_err)
                    raise cooldown_err

                logger.debug(f"['{conn_name}']: Connecting via SQL Data Service tunnel")
                if enable_iam_auth:
                    try:
                        engine = DriverMapping[driver.upper()].value
                        formatted_user = format_database_user(
                            engine, kwargs["user"]
                        )
                    except Exception as e:
                        _record_dial_failure(e, fail_ip_type=IPTypes.SQL_DATA)
                        raise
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

                sql_data_lock = Lock()
                sql_data_attempt_done = False
                sql_data_opened = False
                sql_data_open_time = 0.0
                sql_data_closed = False
                used_direct_fallback = False
                sql_data_ok_attrs = MetricAttributes(
                    iam_authn=enable_iam_auth,
                    ip_type=IPTypes.SQL_DATA,
                    dial_status=CONNECT_SUCCESS,
                    connection_part="",
                    attempt_status=CONNECT_SUCCESS,
                )

                def _record_sql_data_success() -> None:
                    nonlocal sql_data_attempt_done, sql_data_opened, sql_data_open_time
                    with sql_data_lock:
                        if sql_data_attempt_done:
                            return
                        sql_data_attempt_done = True
                        sql_data_opened = True
                        sql_data_open_time = time.monotonic()
                    mr.record_open_connection(sql_data_ok_attrs)
                    mr.record_connect_latencies(
                        sql_data_ok_attrs,
                        max(0.0, (sql_data_open_time - start_time) * 1000.0),
                    )
                    mr.record_open_connection_count(sql_data_ok_attrs)

                def _record_sql_data_failure(err: Exception) -> None:
                    nonlocal sql_data_attempt_done
                    with sql_data_lock:
                        if sql_data_attempt_done:
                            return
                        sql_data_attempt_done = True
                    _record_dial_failure(err, fail_ip_type=IPTypes.SQL_DATA)

                def _record_sql_data_close() -> None:
                    nonlocal sql_data_closed
                    _record_sql_data_success()
                    with sql_data_lock:
                        if not sql_data_opened or sql_data_closed:
                            return
                        sql_data_closed = True
                        opened_at = sql_data_open_time
                    mr.record_closed_connection(sql_data_ok_attrs)
                    mr.record_closed_connection_count(sql_data_ok_attrs)
                    mr.record_connection_duration(
                        sql_data_ok_attrs, max(0.0, time.monotonic() - opened_at)
                    )

                direct_lock = Lock()
                direct_pending: dict[str, Any] | None = None

                def _on_direct_fallback_socket(
                    raw_sock: socket.socket,
                    resolved_type: IPTypes,
                    db_version: str,
                    direct_start: float,
                ) -> Any:
                    nonlocal used_direct_fallback, direct_pending
                    used_direct_fallback = True
                    direct_mr = self._metric_recorder(
                        conn_name.project,
                        conn_name.region,
                        conn_name.instance_name,
                        database_engine_type=detect_database_engine_type(db_version),
                    )
                    direct_attrs = MetricAttributes(
                        iam_authn=enable_iam_auth,
                        ip_type=resolved_type,
                        dial_status=CONNECT_SUCCESS,
                        connection_part="",
                        attempt_status=CONNECT_SUCCESS,
                    )
                    state_box: dict[str, Any] = {
                        "mr": direct_mr,
                        "attrs": direct_attrs,
                        "start": direct_start,
                        "opened": False,
                        "open_time": 0.0,
                        "closed_early": False,
                        "close_recorded": False,
                    }
                    with direct_lock:
                        direct_pending = state_box
                    if isinstance(direct_mr, NullMetricRecorder):
                        return raw_sock

                    def _on_direct_close() -> None:
                        with direct_lock:
                            if not state_box["opened"]:
                                state_box["closed_early"] = True
                                return
                            if state_box["close_recorded"]:
                                return
                            state_box["close_recorded"] = True
                            opened_at = state_box["open_time"]
                        direct_mr.record_closed_connection(direct_attrs)
                        direct_mr.record_closed_connection_count(direct_attrs)
                        direct_mr.record_connection_duration(
                            direct_attrs,
                            max(0.0, time.monotonic() - opened_at),
                        )

                    return InstrumentedSocket(raw_sock, _on_direct_close)

                def _on_direct_fallback_error(
                    err: Exception,
                    resolved_type: IPTypes | str,
                    db_version: str,
                    direct_start: float,
                    is_refresh: bool = False,
                ) -> None:
                    nonlocal used_direct_fallback
                    used_direct_fallback = True
                    direct_mr = self._metric_recorder(
                        conn_name.project,
                        conn_name.region,
                        conn_name.instance_name,
                        database_engine_type=detect_database_engine_type(db_version),
                    )
                    _record_dial_failure(
                        err,
                        fail_ip_type=resolved_type,
                        fail_start=direct_start,
                        is_refresh=is_refresh,
                        recorder=direct_mr,
                    )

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
                    _record_sql_data_success()

                def on_fallback(name: str) -> None:
                    state.record_fallback()
                    self._sql_data_fallback_cache.add(name)

                def is_fallback_cached(name: str) -> bool:
                    return not state.allowed or name in self._sql_data_fallback_cache

                if conn_name.domain_name and not is_fallback_cached(str(conn_name)):
                    try:
                        await self._verify_sql_data_domain(conn_name)
                    except Exception as e:
                        _record_dial_failure(e, fail_ip_type=IPTypes.SQL_DATA)
                        raise

                # Defer cache creation and connect_info call
                async def get_conn_info():
                    cache = self._get_or_create_cache(conn_name, enable_iam_auth)
                    return await cache.connect_info()

                try:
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
                        on_cn_fallback=self._warn_cn_fallback_once,
                        on_initial_error=_record_sql_data_failure,
                        on_socket_close=_record_sql_data_close,
                        on_fallback_error=_record_sql_data_failure,
                        on_direct_socket=_on_direct_fallback_socket,
                        on_direct_error=_on_direct_fallback_error,
                    )
                except Exception as e:
                    if not used_direct_fallback:
                        _record_sql_data_failure(e)
                    raise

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
                    conn = await self._loop.run_in_executor(None, connect_partial)
                except Exception as e:
                    with direct_lock:
                        pending = direct_pending
                    if pending is not None:
                        _record_dial_failure(
                            e,
                            fail_ip_type=pending["attrs"].ip_type,
                            fail_start=pending["start"],
                            recorder=pending["mr"],
                        )
                    elif not used_direct_fallback:
                        _record_sql_data_failure(e)
                    sock.close()
                    if conn_name.domain_name and cache:
                        cache._purge_closed_sockets()
                    raise

                with direct_lock:
                    pending = direct_pending
                if pending is not None:
                    direct_open_time = time.monotonic()
                    direct_mr = pending["mr"]
                    direct_attrs = pending["attrs"]
                    direct_mr.record_open_connection(direct_attrs)
                    direct_mr.record_connect_latencies(
                        direct_attrs,
                        max(0.0, (direct_open_time - pending["start"]) * 1000.0),
                    )
                    direct_mr.record_open_connection_count(direct_attrs)
                    record_early_close = False
                    with direct_lock:
                        pending["open_time"] = direct_open_time
                        pending["opened"] = True
                        if (
                            pending["closed_early"]
                            and not pending["close_recorded"]
                        ):
                            pending["close_recorded"] = True
                            record_early_close = True
                    if record_early_close:
                        direct_mr.record_closed_connection(direct_attrs)
                        direct_mr.record_closed_connection_count(direct_attrs)
                        direct_mr.record_connection_duration(direct_attrs, 0.0)
                return conn
            else:
                try:
                    conn_info = await monitored_cache.connect_info()
                except Exception as e:
                    # with an error from Cloud SQL Admin API call, invalidate
                    # the cache, record failure, and re-raise the error
                    _record_dial_failure(e, is_refresh=True)
                    await self._remove_cached(str(conn_name), enable_iam_auth)
                    raise

                mr = self._metric_recorder(
                    conn_name.project,
                    conn_name.region,
                    conn_name.instance_name,
                    database_engine_type=detect_database_engine_type(
                        conn_info.database_version
                    ),
                )
                try:
                    # validate driver matches intended database engine
                    DriverMapping.validate_engine(driver, conn_info.database_version)
                    preferred_ips = conn_info.get_preferred_ips(ip_type)
                except Exception as e:
                    _record_dial_failure(e)
                    await self._remove_cached(str(conn_name), enable_iam_auth)
                    raise

                targets = await self._resolve_targets(conn_info, preferred_ips)
                # format `user` param for automatic IAM database authn
                if enable_iam_auth:
                    try:
                        formatted_user = format_database_user(
                            conn_info.database_version, kwargs["user"]
                        )
                    except Exception as e:
                        _record_dial_failure(e)
                        raise
                    if formatted_user != kwargs["user"]:
                        logger.debug(
                            f"['{instance_connection_string}']: Truncated IAM database username from {kwargs['user']} to {formatted_user}"
                        )
                        kwargs["user"] = formatted_user

                ok_attrs = MetricAttributes(
                    iam_authn=enable_iam_auth,
                    ip_type=ip_type,
                    dial_status=CONNECT_SUCCESS,
                    connection_part="",
                    attempt_status=CONNECT_SUCCESS,
                )
                last_ex = None
                for target_ip in targets:
                    logger.debug(f"['{conn_info.conn_name}']: Connecting to {target_ip}:3307")
                    try:
                        # async drivers are unblocking and can be awaited directly
                        if driver in ASYNC_DRIVERS:
                            conn = await connector(
                                target_ip,
                                await conn_info.create_ssl_context(
                                    enable_iam_auth,
                                    on_cn_fallback=self._warn_cn_fallback_once,
                                ),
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
                            open_time = time.monotonic()
                            mr.record_open_connection(ok_attrs)
                            mr.record_connect_latencies(
                                ok_attrs,
                                max(0.0, (open_time - start_time) * 1000.0),
                            )
                            mr.record_open_connection_count(ok_attrs)
                            self._attach_asyncpg_close_hook(
                                conn, mr, ok_attrs, open_time
                            )
                            last_ex = None
                            return conn

                        # Create socket with SSLContext for sync drivers
                        ctx = await conn_info.create_ssl_context(
                            enable_iam_auth,
                            on_cn_fallback=self._warn_cn_fallback_once,
                        )
                        raw_sock = socket.create_connection((target_ip, SERVER_PROXY_PORT))
                        sync_sock: (
                            socket.socket
                            | ssl.SSLSocket
                            | PostgresConnection
                            | InstrumentedSocket
                        )
                        try:
                            sync_sock = ctx.wrap_socket(
                                raw_sock,
                                server_hostname=conn_info.tls_server_hostname(
                                    target_ip
                                ),
                            )
                        except Exception:
                            raw_sock.close()
                            raise

                        conn_state_lock = Lock()
                        conn_state: dict[str, Any] = {
                            "opened": False,
                            "open_time": 0.0,
                            "closed_early": False,
                            "close_recorded": False,
                        }

                        def _make_close_cb(
                            rec: MetricRecorderType,
                            attrs: MetricAttributes,
                            state_lock: Lock,
                            state_box: dict[str, Any],
                        ) -> Callable[[], None]:
                            def _on_sync_close() -> None:
                                with state_lock:
                                    if not state_box["opened"]:
                                        state_box["closed_early"] = True
                                        return
                                    if state_box["close_recorded"]:
                                        return
                                    state_box["close_recorded"] = True
                                    opened_at = state_box["open_time"]
                                rec.record_closed_connection(attrs)
                                rec.record_closed_connection_count(attrs)
                                rec.record_connection_duration(
                                    attrs,
                                    max(0.0, time.monotonic() - opened_at),
                                )

                            return _on_sync_close

                        if not isinstance(mr, NullMetricRecorder):
                            sync_sock = InstrumentedSocket(
                                sync_sock,
                                _make_close_cb(mr, ok_attrs, conn_state_lock, conn_state),
                            )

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
                        try:
                            conn = await self._loop.run_in_executor(
                                None, connect_partial
                            )
                        except Exception:
                            sync_sock.close()
                            raise
                        conn_open_time = time.monotonic()
                        mr.record_open_connection(ok_attrs)
                        mr.record_connect_latencies(
                            ok_attrs,
                            max(0.0, (conn_open_time - start_time) * 1000.0),
                        )
                        mr.record_open_connection_count(ok_attrs)
                        record_early_close = False
                        with conn_state_lock:
                            conn_state["open_time"] = conn_open_time
                            conn_state["opened"] = True
                            if (
                                conn_state["closed_early"]
                                and not conn_state["close_recorded"]
                            ):
                                conn_state["close_recorded"] = True
                                record_early_close = True
                        if record_early_close:
                            mr.record_closed_connection(ok_attrs)
                            mr.record_closed_connection_count(ok_attrs)
                            mr.record_connection_duration(ok_attrs, 0.0)
                        last_ex = None
                        return conn
                    except Exception as e:  # noqa: BLE001
                        logger.debug(
                            f"['{conn_info.conn_name}']: Connection to {target_ip} failed: {e}"
                        )
                        last_ex = e
                if last_ex:
                    _record_dial_failure(last_ex)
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

        ssl_context = await conn_info.create_ssl_context(
            enable_iam_auth,
            on_cn_fallback=self._warn_cn_fallback_once,
        )
        server_hostname = conn_info.tls_server_hostname()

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

    async def _verify_sql_data_domain(self, conn_name: ConnectionName) -> None:
        """Verify that a DNS-resolved domain name is authorized in the target
        instance's ConnectSettings metadata before opening a SQL_DATA tunnel.
        """
        if not conn_name.domain_name:
            return
        assert self._client is not None
        key = conn_name.get_connection_string()
        now = time.monotonic()
        cached = self._sql_data_dns_names_cache.get(key)
        if cached is not None:
            cached_dns_names, cached_dns_name, expiry = cached
            if now < expiry and is_authorized_domain_name(
                conn_name.domain_name, cached_dns_names, cached_dns_name
            ):
                return

        dns_names, dns_name = await self._client.get_authoritative_dns_names(conn_name)
        if not is_authorized_domain_name(conn_name.domain_name, dns_names, dns_name):
            raise ssl.SSLCertVerificationError(
                f"Configured domain name {conn_name.domain_name!r} is not listed "
                f"in the instance metadata for {key}"
            )
        self._sql_data_dns_names_cache[key] = (
            dns_names,
            dns_name,
            time.monotonic() + _SQL_DATA_DOMAIN_CACHE_TTL_SECONDS,
        )

    @staticmethod
    def _attach_asyncpg_close_hook(
        conn: Any,
        mr: MetricRecorderType,
        attrs: MetricAttributes,
        open_time: float,
    ) -> None:
        add_listener = getattr(conn, "add_termination_listener", None)
        if not callable(add_listener):
            return
        lock = Lock()
        closed = False

        def _on_terminate(_conn: Any = None) -> None:
            nonlocal closed
            with lock:
                if closed:
                    return
                closed = True
            mr.record_closed_connection(attrs)
            mr.record_closed_connection_count(attrs)
            mr.record_connection_duration(
                attrs, max(0.0, time.monotonic() - open_time)
            )

        add_listener(_on_terminate)
        is_closed = getattr(conn, "is_closed", None)
        if callable(is_closed) and is_closed():
            _on_terminate()

    async def close_async(self) -> None:
        """Helper function to cancel the cache's tasks
        and close aiohttp.ClientSession."""
        self._closed = True
        self._sqldata_client = None
        self._sql_data_dns_names_cache.clear()
        if self._client:
            await self._client.close()
        await asyncio.gather(
            *[cache.close() for cache in self._cache.values()],
            *[client.close() for client in list(self._sqldata_clients)],
            return_exceptions=True,
        )
        await self._shutdown_telemetry()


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
    enable_builtin_metrics: bool | None = None,
    application_name: str = "",
    compute_platform: str | ComputePlatform | None = None,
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

        enable_builtin_metrics (bool | None): Enables or disables built-in
            client-side Cloud Monitoring metrics export. Defaults to True
            for the default universe domain and googleapis.com endpoints,
            and False otherwise.

        application_name (str): Optional application name attached to the
            built-in metrics monitored resource labels. Default: "".

        compute_platform (str | ComputePlatform | None): Optional compute
            platform override (e.g. ComputePlatform.GKE, "cloud_run") for
            built-in metrics. If omitted, detected automatically from
            environment variables and GCE metadata. Default: None.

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
        enable_builtin_metrics=enable_builtin_metrics,
        application_name=application_name,
        compute_platform=compute_platform,
    )
