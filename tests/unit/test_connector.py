"""
Copyright 2021 Google LLC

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
import os
import socket
import ssl
from threading import Thread
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from aiohttp import ClientResponseError
from google.auth.credentials import Credentials
import pytest

from google.cloud.sql.connector import Connector
from google.cloud.sql.connector import create_async_connector
from google.cloud.sql.connector import IPTypes
from google.cloud.sql.connector.client import CloudSQLClient
from google.cloud.sql.connector.connection_name import ConnectionName
from google.cloud.sql.connector.enums import RefreshStrategy
from google.cloud.sql.connector.exceptions import ClosedConnectorError
from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError
from google.cloud.sql.connector.exceptions import ConnectorLoopError
from google.cloud.sql.connector.exceptions import IncompatibleDriverError
from google.cloud.sql.connector.instance import RefreshAheadCache
from google.cloud.sql.connector.monitored_cache import MonitoredCache
from google.cloud.sql.connector.resolver import DnsResolver
from google.cloud.sql.connector.sqldata_client import SqlDataClient


@pytest.mark.asyncio
async def test_connect_enable_iam_auth_error(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that calling connect() with different enable_iam_auth
    argument values creates two cache entries."""
    connect_string = "test-project:test-region:test-instance"
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        # patch db connection creation
        with patch("google.cloud.sql.connector.asyncpg.connect") as mock_connect:
            mock_connect.return_value = True
            # connect with enable_iam_auth False
            connection = await connector.connect_async(
                connect_string,
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
                enable_iam_auth=False,
            )
            # verify connector made connection call
            assert connection is True
            # connect with enable_iam_auth True
            connection = await connector.connect_async(
                connect_string,
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
                enable_iam_auth=True,
            )
            # verify connector made connection call
            assert connection is True
            # verify both cache entries for same instance exist
            assert len(connector._cache) == 2
            assert (connect_string, True) in connector._cache
            assert (connect_string, False) in connector._cache


async def test_connect_incompatible_driver_error(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test that calling connect() with driver that is incompatible with
    database version throws error."""
    connect_string = "test-project:test-region:test-instance"
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        # try to connect using pymysql driver to a Postgres database
        with pytest.raises(IncompatibleDriverError) as exc_info:
            await connector.connect_async(connect_string, "pymysql")
        assert (
            exc_info.value.args[0]
            == "Database driver 'pymysql' is incompatible with database version"
            " 'POSTGRES_15'. Given driver can only be used with Cloud SQL MYSQL"
            " databases."
        )


def test_connector_invalid_refresh_strategy() -> None:
    """Test that initializing Connector with invalid refresh_strategy raises ValueError."""
    with pytest.raises(ValueError) as exc_info:
        Connector(refresh_strategy="INVALID")
    assert "Incorrect value for refresh_strategy, got 'INVALID'" in str(exc_info.value)


def test_connect_with_unsupported_driver(fake_credentials: Credentials) -> None:
    with Connector(credentials=fake_credentials) as connector:
        # try to connect using unsupported driver, should raise KeyError
        with pytest.raises(KeyError) as exc_info:
            connector.connect(
                "my-project:my-region:my-instance",
                "bad_driver",
            )
        # assert custom error message for unsupported driver is present
        assert exc_info.value.args[0] == "Driver 'bad_driver' is not supported."


def test_Connector_Init(fake_credentials: Credentials) -> None:
    """Test that Connector __init__ sets default properties properly."""
    with patch("google.auth.default") as mock_auth:
        mock_auth.return_value = fake_credentials, None
        connector = Connector()
        assert connector._ip_type == IPTypes.PUBLIC
        assert connector._enable_iam_auth is False
        assert connector._timeout == 30
        assert connector._credentials == fake_credentials
        mock_auth.assert_called_once()
        connector.close()


def test_Connector_Init_with_lazy_refresh(fake_credentials: Credentials) -> None:
    """Test that Connector with lazy refresh sets keys to None."""
    with Connector(credentials=fake_credentials, refresh_strategy="lazy") as connector:
        assert connector._keys is None


def test_Connector_Init_with_credentials(fake_credentials: Credentials) -> None:
    """Test that Connector uses custom credentials when given them."""
    with patch(
        "google.cloud.sql.connector.connector.with_scopes_if_required"
    ) as mock_auth:
        mock_auth.return_value = fake_credentials
        connector = Connector(credentials=fake_credentials)
        assert connector._credentials == fake_credentials
        mock_auth.assert_called_once()
        connector.close()


def test_Connector_Init_with_bad_credentials_type() -> None:
    """Test that Connector with bad custom credentials type throws error."""
    pytest.raises(TypeError, Connector, credentials="bad creds")


def test_Connector_Init_context_manager(fake_credentials: Credentials) -> None:
    """Test that Connector as context manager sets default properties properly."""
    with Connector(credentials=fake_credentials) as connector:
        assert connector._ip_type == IPTypes.PUBLIC
        assert connector._enable_iam_auth is False
        assert connector._timeout == 30
        assert connector._credentials == fake_credentials


@pytest.mark.asyncio
async def test_Connector_Init_async_context_manager(
    fake_credentials: Credentials,
) -> None:
    """Test that Connector as async context manager sets default properties
    properly."""
    loop = asyncio.get_running_loop()
    async with Connector(credentials=fake_credentials, loop=loop) as connector:
        assert connector._ip_type == IPTypes.PUBLIC
        assert connector._enable_iam_auth is False
        assert connector._timeout == 30
        assert connector._credentials == fake_credentials
        assert connector._loop == loop


@pytest.mark.parametrize(
    "ip_type, expected",
    [
        (
            "private",
            IPTypes.PRIVATE,
        ),
        (
            "PRIVATE",
            IPTypes.PRIVATE,
        ),
        (
            IPTypes.PRIVATE,
            IPTypes.PRIVATE,
        ),
        (
            "public",
            IPTypes.PUBLIC,
        ),
        (
            "PUBLIC",
            IPTypes.PUBLIC,
        ),
        (
            IPTypes.PUBLIC,
            IPTypes.PUBLIC,
        ),
        (
            "psc",
            IPTypes.PSC,
        ),
        (
            "PSC",
            IPTypes.PSC,
        ),
        (
            IPTypes.PSC,
            IPTypes.PSC,
        ),
    ],
)
def test_Connector_init_ip_type(
    ip_type: str | IPTypes, expected: IPTypes, fake_credentials: Credentials
) -> None:
    """
    Test to check whether the __init__ method of Connector
    properly sets ip_type.
    """
    connector = Connector(credentials=fake_credentials, ip_type=ip_type)
    assert connector._ip_type == expected
    connector.close()


def test_Connector_Init_bad_ip_type(fake_credentials: Credentials) -> None:
    """Test that Connector errors due to bad ip_type str."""
    bad_ip_type = "bad-ip-type"
    with pytest.raises(ValueError) as exc_info:
        Connector(ip_type=bad_ip_type, credentials=fake_credentials)
    assert (
        exc_info.value.args[0]
        == f"Incorrect value for ip_type, got '{bad_ip_type.upper()}'. "
        "Want one of: 'PRIMARY', 'PRIVATE', 'PSC', 'SQL_DATA', 'PUBLIC'."
    )


def test_Connector_connect_bad_ip_type(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect errors due to bad ip_type str."""
    with Connector(credentials=fake_credentials) as connector:
        connector._client = fake_client
        bad_ip_type = "bad-ip-type"
        with pytest.raises(ValueError) as exc_info:
            connector.connect(
                "test-project:test-region:test-instance",
                "pg8000",
                user="my-user",
                password="my-pass",
                db="my-db",
                ip_type=bad_ip_type,
            )
        assert (
            exc_info.value.args[0]
            == f"Incorrect value for ip_type, got '{bad_ip_type.upper()}'. "
            "Want one of: 'PRIMARY', 'PRIVATE', 'PSC', 'SQL_DATA', 'PUBLIC'."
        )


@pytest.mark.asyncio
async def test_Connector_connect_async(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async can properly return a DB API connection."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        # patch db connection creation
        with patch("google.cloud.sql.connector.asyncpg.connect") as mock_connect:
            mock_connect.return_value = True
            connection = await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
            # verify connector made connection call
            assert connection is True


@pytest.mark.asyncio
async def test_Connector_connect_async_multiple_event_loops(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async errors when run on wrong event loop."""

    new_loop = asyncio.new_event_loop()
    thread = Thread(target=new_loop.run_forever, daemon=True)
    thread.start()

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        with pytest.raises(ConnectorLoopError) as exc_info:
            future = asyncio.run_coroutine_threadsafe(
                connector.connect_async(
                    "test-project:test-region:test-instance", "asyncpg"
                ),
                loop=new_loop,
            )
            future.result()
        assert (
            exc_info.value.args[0] == "Running event loop does not match "
            "'connector._loop'. Connector.connect_async() must be called from "
            "the event loop the Connector was initialized with. If you need to "
            "connect across event loops, please use a new Connector object."
        )
    new_loop.call_soon_threadsafe(new_loop.stop)
    thread.join()


@pytest.mark.asyncio
async def test_create_async_connector(fake_credentials: Credentials) -> None:
    """Test that create_async_connector properly initializes connector
    object using current thread's event loop"""
    connector = await create_async_connector(credentials=fake_credentials)
    assert connector._loop == asyncio.get_running_loop()
    await connector.close_async()


def test_Connector_close_kills_thread(fake_credentials: Credentials) -> None:
    """Test that Connector.close kills background threads."""
    # open and close Connector object
    connector = Connector(credentials=fake_credentials)
    # verify background thread exists
    assert connector._thread
    connector.close()
    # check that connector thread is no longer running
    assert connector._thread.is_alive() is False


def test_Connector_close_called_multiple_times(fake_credentials: Credentials) -> None:
    """Test that Connector.close can be called multiple times."""
    # open and close Connector object
    connector = Connector(credentials=fake_credentials)
    # verify background thread exists
    assert connector._thread
    connector.close()
    # check that connector thread is no longer running
    assert connector._thread.is_alive() is False
    # call connector.close a second time
    connector.close()


async def test_Connector_remove_cached_bad_instance(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """When a Connector attempts to retrieve connection info for a
    non-existent instance, it should delete the instance from
    the cache and ensure no background refresh happens (which would be
    wasted cycles).
    """
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        conn_name = ConnectionName("bad-project", "bad-region", "bad-inst")
        # populate cache
        cache = RefreshAheadCache(conn_name, fake_client, connector._keys)
        connector._cache[(str(conn_name), False)] = cache
        # aiohttp client should throw a 404 ClientResponseError
        with pytest.raises(ClientResponseError):
            await connector.connect_async(
                str(conn_name),
                "pg8000",
            )
        # check that cache has been removed from dict
        assert (str(conn_name), False) not in connector._cache


@pytest.mark.parametrize("enable_iam_auth", [False, True])
async def test_Connector_concurrent_failed_connections(
    fake_credentials: Credentials, enable_iam_auth: bool
) -> None:
    """Concurrent failures preserve the error and close the shared cache once."""
    connect_string = "test-project:test-region:test-instance"
    both_started = asyncio.Event()
    started = 0

    async def fail_connect_info():
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await both_started.wait()
        raise ValueError("instance metadata unavailable")

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        cache = MagicMock(spec=MonitoredCache, closed=False)
        cache.connect_info.side_effect = fail_connect_info
        cache_key = (connect_string, enable_iam_auth)
        connector._cache[cache_key] = cache
        other_cache = MagicMock(spec=MonitoredCache, closed=False)
        connector._cache[(connect_string, not enable_iam_auth)] = other_cache

        errors = await asyncio.wait_for(
            asyncio.gather(
                *(
                    connector.connect_async(
                        connect_string, "pg8000", enable_iam_auth=enable_iam_auth
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            ),
            timeout=5,
        )

        assert all(isinstance(error, ValueError) for error in errors), errors
        assert all(str(error) == "instance metadata unavailable" for error in errors)
        assert cache_key not in connector._cache
        cache.close.assert_awaited_once()
        assert connector._cache[(connect_string, not enable_iam_auth)] is other_cache
        other_cache.close.assert_not_awaited()


async def test_Connector_failed_connection_preserves_replacement_cache(
    fake_credentials: Credentials,
) -> None:
    """A late failure from an old cache must not remove its replacement."""
    connect_string = "test-project:test-region:test-instance"
    cache_key = (connect_string, False)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def fail_connect_info():
        started.set()
        await finish.wait()
        raise ValueError("old cache failed")

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        cache = MagicMock(spec=MonitoredCache, closed=False)
        cache.connect_info.side_effect = fail_connect_info
        connector._cache[cache_key] = cache
        connection = asyncio.create_task(connector.connect_async(connect_string, "pg8000"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            # Another connection removes the failed cache and creates a new one.
            await connector._remove_cached(*cache_key)
            replacement = MagicMock(spec=MonitoredCache, closed=False)
            connector._cache[cache_key] = replacement
            finish.set()
            with pytest.raises(ValueError, match="old cache failed"):
                await asyncio.wait_for(connection, timeout=5)

            assert connector._cache[cache_key] is replacement
            replacement.close.assert_not_awaited()
            cache.close.assert_awaited_once()
        finally:
            connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)


async def test_Connector_remove_cached_no_ip_type(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """When a Connector attempts to connect and preferred IP type is not present,
    it should delete the instance from the cache and ensure no background refresh
    happens (which would be wasted cycles).
    """
    # set instance to only have public IP
    fake_client.instance.ip_addrs = {"PRIMARY": "127.0.0.1"}
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        conn_name = ConnectionName("test-project", "test-region", "test-instance")
        # populate cache
        cache = RefreshAheadCache(conn_name, fake_client, connector._keys)
        connector._cache[(str(conn_name), False)] = cache
        # test instance does not have Private IP, thus should invalidate cache
        with pytest.raises(CloudSQLIPTypeError):
            await connector.connect_async(
                str(conn_name),
                "pg8000",
                user="my-user",
                password="my-pass",
                ip_type="private",
            )
        # check that cache has been removed from dict
        assert (str(conn_name), False) not in connector._cache


def test_default_universe_domain(fake_credentials: Credentials) -> None:
    """Test that default universe domain and constructed service endpoint are
    formatted correctly.
    """
    with Connector(credentials=fake_credentials) as connector:
        # test universe domain was not configured
        assert connector._universe_domain is None
        # test property and service endpoint construction
        assert connector.universe_domain == "googleapis.com"
        assert connector._sqladmin_api_endpoint == "https://sqladmin.googleapis.com"


def test_configured_universe_domain_matches_GDU(fake_credentials: Credentials) -> None:
    """Test that configured universe domain succeeds with matched GDU credentials."""
    universe_domain = "googleapis.com"
    with Connector(
        credentials=fake_credentials, universe_domain=universe_domain
    ) as connector:
        # test universe domain was configured
        assert connector._universe_domain == universe_domain
        # test property and service endpoint construction
        assert connector.universe_domain == universe_domain
        assert connector._sqladmin_api_endpoint == f"https://sqladmin.{universe_domain}"


def test_configured_universe_domain_matches_credentials(
    fake_credentials: Credentials,
) -> None:
    """Test that configured universe domain succeeds with matching universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    # set fake credentials to be configured for the universe domain
    fake_credentials._universe_domain = universe_domain
    with Connector(
        credentials=fake_credentials, universe_domain=universe_domain
    ) as connector:
        # test universe domain was configured
        assert connector._universe_domain == universe_domain
        # test property and service endpoint construction
        assert connector.universe_domain == universe_domain
        assert connector._sqladmin_api_endpoint == f"https://sqladmin.{universe_domain}"


def test_configured_universe_domain_mismatched_credentials(
    fake_credentials: Credentials,
) -> None:
    """Test that configured universe domain errors with mismatched universe
    domain credentials.
    """
    universe_domain = "test-universe.test"
    # credentials have GDU domain ("googleapis.com")
    with pytest.raises(ValueError) as exc_info:
        Connector(credentials=fake_credentials, universe_domain=universe_domain)
    err_msg = (
        f"The configured universe domain ({universe_domain}) does "
        "not match the universe domain found in the credentials "
        f"({fake_credentials.universe_domain}). If you haven't "
        "configured the universe domain explicitly, `googleapis.com` "
        "is the default."
    )
    assert exc_info.value.args[0] == err_msg


def test_configured_universe_domain_env_var(
    fake_credentials: Credentials,
) -> None:
    """Test that configured universe domain succeeds with universe
    domain set via GOOGLE_CLOUD_UNIVERSE_DOMAIN env var.
    """
    universe_domain = "test-universe.test"
    # set fake credentials to be configured for the universe domain
    fake_credentials._universe_domain = universe_domain
    # set environment variable
    os.environ["GOOGLE_CLOUD_UNIVERSE_DOMAIN"] = universe_domain
    # Note: we are not passing universe_domain arg, env var should set it
    with Connector(credentials=fake_credentials) as connector:
        # test universe domain was configured
        assert connector._universe_domain == universe_domain
        # test property and service endpoint construction
        assert connector.universe_domain == universe_domain
        assert connector._sqladmin_api_endpoint == f"https://sqladmin.{universe_domain}"
    # unset env var
    del os.environ["GOOGLE_CLOUD_UNIVERSE_DOMAIN"]


def test_configured_quota_project_env_var(
    fake_credentials: Credentials,
) -> None:
    """Test that configured quota project succeeds with quota project
    set via GOOGLE_CLOUD_QUOTA_PROJECT env var.
    """
    quota_project = "my-cool-project"
    # set environment variable
    os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"] = quota_project
    # Note: we are not passing quota_project arg, env var should set it
    with Connector(credentials=fake_credentials) as connector:
        # test quota project was configured
        assert connector._quota_project == quota_project
    # unset env var
    del os.environ["GOOGLE_CLOUD_QUOTA_PROJECT"]


@pytest.mark.asyncio
async def test_connect_async_closed_connector(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that calling connect_async() on a closed connector raises an error."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        await connector.close_async()
        with pytest.raises(ClosedConnectorError) as exc_info:
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
        assert (
            exc_info.value.args[0]
            == "Connection attempt failed because the connector has already been closed."
        )


def test_connect_closed_connector(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that calling connect() on a closed connector raises an error."""
    with Connector(credentials=fake_credentials) as connector:
        connector._client = fake_client
        connector.close()
        with pytest.raises(ClosedConnectorError) as exc_info:
            connector.connect(
                "test-project:test-region:test-instance",
                "pg8000",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
        assert (
            exc_info.value.args[0]
            == "Connection attempt failed because the connector has already been closed."
        )


@pytest.mark.asyncio
async def test_Connector_connect_async_custom_dns_resolver(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async uses custom DNS name resolution."""

    # Create a mock DnsResolver that returns a fixed IP
    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve_a_record"
    ) as mock_resolve_a:
        mock_resolve_a.return_value = ["1.2.3.4"]

        # We also need to patch resolve because DnsResolver.resolve does DNS lookup for TXT
        # But we can patch DnsResolver.resolve to return a ConnectionName with domain name
        with patch(
            "google.cloud.sql.connector.resolver.DnsResolver.resolve"
        ) as mock_resolve:
            # This must return a ConnectionName object with domain_name set
            conn_name_with_domain = ConnectionName(
                "test-project", "test-region", "test-instance", "db.example.com"
            )
            mock_resolve.return_value = conn_name_with_domain

            async with Connector(
                credentials=fake_credentials,
                loop=asyncio.get_running_loop(),
                resolver=DnsResolver,
            ) as connector:
                connector._client = fake_client

                # patch db connection creation
                with patch(
                    "google.cloud.sql.connector.asyncpg.connect"
                ) as mock_connect:
                    mock_connect.return_value = True

                    # Call connect_async
                    # Use "db.example.com" as instance connection string (resolver will handle it)
                    connection = await connector.connect_async(
                        "db.example.com",
                        "asyncpg",
                        user="my-user",
                        password="my-pass",
                        db="my-db",
                    )

                    # Verify mock_connect was called with resolved IP "1.2.3.4"
                    # The first arg to mock_connect (which patches connector call) is ip_address
                    args, _ = mock_connect.call_args
                    assert args[0] == "1.2.3.4"
                    assert connection is True


@pytest.mark.asyncio
async def test_Connector_connect_async_custom_dns_resolver_fallback(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async falls back if DNS resolution fails."""

    # Create a mock DnsResolver that returns empty list (failure)
    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve_a_record"
    ) as mock_resolve_a:
        mock_resolve_a.return_value = []

        with patch(
            "google.cloud.sql.connector.resolver.DnsResolver.resolve"
        ) as mock_resolve:
            conn_name_with_domain = ConnectionName(
                "test-project", "test-region", "test-instance", "db.example.com"
            )
            mock_resolve.return_value = conn_name_with_domain

            async with Connector(
                credentials=fake_credentials,
                loop=asyncio.get_running_loop(),
                resolver=DnsResolver,
            ) as connector:
                connector._client = fake_client

                # Save original IPs to restore later (fake_instance is session-scoped)
                original_ips = fake_client.instance.ip_addrs
                # Set metadata IP to something specific
                fake_client.instance.ip_addrs = {"PRIMARY": "5.6.7.8"}

                try:
                    with patch(
                        "google.cloud.sql.connector.asyncpg.connect"
                    ) as mock_connect:
                        mock_connect.return_value = True

                        connection = await connector.connect_async(
                            "db.example.com",
                            "asyncpg",
                            user="my-user",
                            password="my-pass",
                            db="my-db",
                        )

                        # Verify mock_connect was called with metadata IP "5.6.7.8"
                        args, _ = mock_connect.call_args
                        assert args[0] == "5.6.7.8"
                        assert connection is True
                finally:
                    # Restore original IPs
                    fake_client.instance.ip_addrs = original_ips


@pytest.mark.asyncio
async def test_Connector_connect_async_custom_dns_resolver_no_fallback_psc_to_private_ip(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async does not fall back to Private IP if CNAME/PSC DNS resolution fails."""

    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve_a_record"
    ) as mock_resolve_a:
        # DNS resolution fails
        mock_resolve_a.return_value = []

        with patch(
            "google.cloud.sql.connector.resolver.DnsResolver.resolve"
        ) as mock_resolve:
            conn_name_with_domain = ConnectionName(
                "test-project", "test-region", "test-instance", "db.example.com"
            )
            mock_resolve.return_value = conn_name_with_domain

            async with Connector(
                credentials=fake_credentials,
                loop=asyncio.get_running_loop(),
                resolver=DnsResolver,
                ip_type="PSC",  # Use PSC IP type
            ) as connector:
                connector._client = fake_client

                original_ips = fake_client.instance.ip_addrs
                original_dns_names = fake_client.instance.dns_names
                # Configure instance to be PSC enabled, but also have a PRIVATE IP!
                fake_client.instance.psc_enabled = True
                fake_client.instance.dns_names = ["1ad3b5d73f10.3oxon2yfo9tob.us-east1.sql.goog"]
                fake_client.instance.ip_addrs = {
                    "PSC": "1ad3b5d73f10.3oxon2yfo9tob.us-east1.sql.goog",
                    "PRIVATE": "10.0.0.1",
                }

                try:
                    with patch(
                        "google.cloud.sql.connector.asyncpg.connect"
                    ) as mock_connect:
                        mock_connect.return_value = True

                        connection = await connector.connect_async(
                            "db.example.com",
                            "asyncpg",
                            user="my-user",
                            password="my-pass",
                            db="my-db",
                        )

                        # Verify mock_connect used PSC DNS instead of falling back to PRIVATE IP "10.0.0.1"!
                        args, _ = mock_connect.call_args
                        assert args[0] == "1ad3b5d73f10.3oxon2yfo9tob.us-east1.sql.goog"
                        assert connection is True
                finally:
                    # Restore original IPs and DNS names
                    fake_client.instance.ip_addrs = original_ips
                    fake_client.instance.dns_names = original_dns_names
                    fake_client.instance.psc_enabled = False


def test_Connector_init_lazy_with_loop(fake_credentials: Credentials) -> None:
    """Test Connector initialization with custom loop and LAZY refresh strategy."""
    loop = asyncio.new_event_loop()
    try:
        connector = Connector(
            credentials=fake_credentials,
            loop=loop,
            refresh_strategy=RefreshStrategy.LAZY,
        )
        assert connector._loop == loop
        assert connector._refresh_strategy == RefreshStrategy.LAZY
        assert connector._keys is None
    finally:
        loop.close()


def test_Connector_init_quota_project(fake_credentials: Credentials) -> None:
    """Test Connector initialization with quota_project argument."""
    connector = Connector(credentials=fake_credentials, quota_project="my-quota-project")
    assert connector._quota_project == "my-quota-project"


def test_Connector_init_sqladmin_endpoint(fake_credentials: Credentials) -> None:
    """Test Connector initialization with sqladmin_api_endpoint argument."""
    connector = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://my-custom-endpoint.com",
    )
    assert connector._sqladmin_api_endpoint == "https://my-custom-endpoint.com"
    assert connector._sql_data_endpoint == "my-custom-endpoint.com"
    connector.close()

    connector_override = Connector(
        credentials=fake_credentials,
        sqladmin_api_endpoint="https://my-custom-endpoint.com",
        sql_data_endpoint="explicit-sqldata-endpoint.com",
    )
    assert connector_override._sql_data_endpoint == "explicit-sqldata-endpoint.com"
    connector_override.close()


@pytest.mark.asyncio
async def test_Connector_connect_async_sync_driver(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async works with a sync driver (pg8000)."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        # Mock socket.create_connection to avoid real network call
        # Mock ssl.SSLContext.wrap_socket to return a mock socket
        mock_sock = MagicMock()
        with patch(
            "google.cloud.sql.connector.connector.socket.create_connection",
            return_value=mock_sock,
        ), patch(
            "ssl.SSLContext.wrap_socket", return_value=mock_sock
        ), patch(
            "google.cloud.sql.connector.pg8000.connect"
        ) as mock_connect:

            mock_connect.return_value = True

            connection = await connector.connect_async(
                "test-project:test-region:test-instance",
                "pg8000",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
            assert connection is True
            mock_connect.assert_called_once()


@pytest.mark.asyncio
async def test_Connector_connect_async_postgres_wraps_with_postgres_connection(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async wraps socket with PostgresConnection when IAM is enabled on Postgres."""
    from google.cloud.sql.connector.postgres_connection import (
        build_postgres_startup_packet,
    )
    from google.cloud.sql.connector.postgres_connection import PostgresConnection

    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        fake_client.instance.db_version = "POSTGRES_15"

        mock_sock = MagicMock()
        with patch(
            "google.cloud.sql.connector.connector.socket.create_connection",
            return_value=mock_sock,
        ), patch(
            "ssl.SSLContext.wrap_socket", return_value=mock_sock
        ), patch(
            "google.cloud.sql.connector.pg8000.connect"
        ) as mock_connect:
            mock_connect.return_value = True

            await connector.connect_async(
                "test-project:test-region:test-instance",
                "pg8000",
                user="iam-user@example.com",
                password="my-pass",
                db="my-db",
                enable_iam_auth=True,
            )

            mock_connect.assert_called_once()
            passed_sock = mock_connect.call_args[0][1]
            assert isinstance(passed_sock, PostgresConnection)

            # Test writing startup packet triggers record_principal
            passed_sock.sendall(
                build_postgres_startup_packet("wire-user@example.com", "wiredb")
            )
            cache = connector._cache[
                ("test-project:test-region:test-instance", True)
            ].cache
            assert ("wire-user@example.com", "wiredb") in cache._iam_principals


@pytest.mark.asyncio
async def test_Connector_connect_async_asyncpg_records_iam_principal(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that asyncpg connections record IAM principals only on success when enable_iam_auth=True."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client
        fake_client.instance.db_version = "POSTGRES_15"

        # 1. Failed asyncpg connection must NOT record principal
        with (
            patch(
                "google.cloud.sql.connector.asyncpg.connect",
                AsyncMock(side_effect=ConnectionError("auth failed")),
            ),
            patch.object(MonitoredCache, "force_refresh", AsyncMock()),
            pytest.raises(ConnectionError, match="auth failed"),
        ):
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="failed-user@example.com",
                password="my-pass",
                db="faildb",
                enable_iam_auth=True,
            )

        cache_entry = connector._cache[
            ("test-project:test-region:test-instance", True)
        ].cache
        assert cache_entry._iam_principals == []

        # 2. Successful asyncpg connection records truncated IAM user & db
        with patch(
            "google.cloud.sql.connector.asyncpg.connect",
            AsyncMock(return_value=True),
        ):
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="sa@my-project.iam.gserviceaccount.com",
                password="my-pass",
                database="asyncpgdb",
                enable_iam_auth=True,
            )

        assert (
            "sa@my-project.iam",
            "asyncpgdb",
        ) in cache_entry._iam_principals

        # 3. enable_iam_auth=False must NOT record principal
        with patch(
            "google.cloud.sql.connector.asyncpg.connect",
            AsyncMock(return_value=True),
        ):
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="builtin-user",
                password="my-pass",
                db="my-db",
                enable_iam_auth=False,
            )

        non_iam_cache = connector._cache[
            ("test-project:test-region:test-instance", False)
        ].cache
        assert non_iam_cache._iam_principals == []


@pytest.mark.asyncio
async def test_Connector_wires_dial_func_private_ip_refresh_ahead(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test Connector wires ip_type, timeout, and _dial_probe_connection into RefreshAheadCache."""
    async with Connector(
        credentials=fake_credentials,
        ip_type=IPTypes.PRIVATE,
        timeout=17,
        enable_iam_auth=True,
        loop=asyncio.get_running_loop(),
    ) as connector:
        connector._client = fake_client
        fake_client.instance.db_version = "POSTGRES_15"
        original_ips = fake_client.instance.ip_addrs
        fake_client.instance.ip_addrs = {
            "PRIMARY": "1.2.3.4",
            "PRIVATE": "10.0.0.5",
        }
        try:
            with patch(
                "google.cloud.sql.connector.asyncpg.connect",
                AsyncMock(return_value=True),
            ):
                await connector.connect_async(
                    "test-project:test-region:test-instance",
                    "asyncpg",
                    user="private-user@example.com",
                    db="privdb",
                )

            cache = connector._cache[
                ("test-project:test-region:test-instance", True)
            ].cache
            assert isinstance(cache, RefreshAheadCache)
            assert cache._ip_type == IPTypes.PRIVATE
            assert cache._timeout == 17
            assert cache._dial_func is not None

            conn_info = await cache.connect_info()
            mock_reader = AsyncMock()
            mock_reader.read = AsyncMock(
                return_value=b"R\x00\x00\x00\x08\x00\x00\x00\x00"
            )
            mock_writer = MagicMock()
            mock_writer.drain = AsyncMock()
            mock_writer.wait_closed = AsyncMock()

            with patch(
                "google.cloud.sql.connector.connector.asyncio.open_connection",
                AsyncMock(return_value=(mock_reader, mock_writer)),
            ) as mock_open_conn:
                await cache._probe_connection(conn_info)

            mock_open_conn.assert_awaited_once()
            assert mock_open_conn.call_args.kwargs["host"] == "10.0.0.5"
        finally:
            fake_client.instance.ip_addrs = original_ips


@pytest.mark.asyncio
async def test_Connector_wires_dial_func_dns_resolver_lazy_cache(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test Connector wires dial_func into LazyRefreshCache and uses DnsResolver with IP fallback."""
    from google.cloud.sql.connector.connection_name import ConnectionName
    from google.cloud.sql.connector.exceptions import DnsResolutionError
    from google.cloud.sql.connector.lazy import LazyRefreshCache
    from google.cloud.sql.connector.resolver import DnsResolver

    async with Connector(
        credentials=fake_credentials,
        ip_type=IPTypes.PSC,
        timeout=12,
        enable_iam_auth=True,
        refresh_strategy="lazy",
        loop=asyncio.get_running_loop(),
    ) as connector:
        connector._client = fake_client
        fake_client.instance.db_version = "POSTGRES_15"
        original_ips = fake_client.instance.ip_addrs
        original_dns_names = fake_client.instance.dns_names
        fake_client.instance.ip_addrs = {"PSC": "psc.dns.internal"}
        fake_client.instance.dns_names = ["db.example.com"]
        mock_resolver = MagicMock(spec=DnsResolver)
        mock_resolver.resolve = AsyncMock(
            return_value=ConnectionName(
                "test-project", "test-region", "test-instance", "db.example.com"
            )
        )
        mock_resolver.resolve_a_record = AsyncMock(return_value=["10.20.30.40"])
        connector._resolver = mock_resolver
        try:
            with patch(
                "google.cloud.sql.connector.asyncpg.connect",
                AsyncMock(return_value=True),
            ):
                await connector.connect_async(
                    "db.example.com",
                    "asyncpg",
                    user="dns-user@example.com",
                    db="dnsdb",
                )

            cache = connector._cache[
                ("db.example.com -> test-project:test-region:test-instance", True)
            ].cache
            assert isinstance(cache, LazyRefreshCache)
            assert cache._ip_type == IPTypes.PSC
            assert cache._timeout == 12
            assert cache._dial_func is not None

            conn_info = await cache.connect_info()
            mock_reader = AsyncMock()
            mock_reader.read = AsyncMock(
                return_value=b"R\x00\x00\x00\x08\x00\x00\x00\x00"
            )
            mock_writer = MagicMock()
            mock_writer.drain = AsyncMock()
            mock_writer.wait_closed = AsyncMock()

            # 1. Uses DnsResolver.resolve_a_record target
            with patch(
                "google.cloud.sql.connector.connector.asyncio.open_connection",
                AsyncMock(return_value=(mock_reader, mock_writer)),
            ) as mock_open_conn:
                await cache._probe_connection(conn_info)

            mock_resolver.resolve_a_record.assert_awaited_with("db.example.com")
            assert mock_open_conn.call_args.kwargs["host"] == "10.20.30.40"
            assert (
                mock_open_conn.call_args.kwargs["server_hostname"]
                == "db.example.com"
            )

            # 2. Falls back to preferred PSC IP when A-record resolution fails
            mock_resolver.resolve_a_record = AsyncMock(
                side_effect=DnsResolutionError("no A record")
            )
            with patch(
                "google.cloud.sql.connector.connector.asyncio.open_connection",
                AsyncMock(return_value=(mock_reader, mock_writer)),
            ) as mock_open_conn:
                await cache._probe_connection(conn_info)

            assert (
                mock_open_conn.call_args.kwargs["host"] == "psc.dns.internal"
            )
        finally:
            fake_client.instance.ip_addrs = original_ips
            fake_client.instance.dns_names = original_dns_names


@pytest.mark.asyncio
async def test_Connector_dial_probe_connection_errors(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test _dial_probe_connection error handling for missing targets and connection failures."""
    async with Connector(
        credentials=fake_credentials,
        ip_type=IPTypes.PUBLIC,
        enable_iam_auth=True,
        loop=asyncio.get_running_loop(),
    ) as connector:
        connector._client = fake_client
        with patch(
            "google.cloud.sql.connector.asyncpg.connect",
            AsyncMock(return_value=True),
        ):
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="err-user@example.com",
                db="errdb",
            )
        cache = connector._cache[
            ("test-project:test-region:test-instance", True)
        ].cache
        conn_info = await cache.connect_info()

        # 1. Missing target IPs raises ConnectionError
        original_addrs = conn_info.ip_addrs
        conn_info.ip_addrs = {"PRIMARY": []}
        try:
            with pytest.raises(
                ConnectionError, match="No target IP addresses found"
            ):
                await connector._dial_probe_connection(conn_info, True)
        finally:
            conn_info.ip_addrs = original_addrs

        # 2. Failed dial re-raises underlying exception
        with (
            patch(
                "google.cloud.sql.connector.connector.asyncio.open_connection",
                AsyncMock(side_effect=OSError("probe connect refused")),
            ),
            pytest.raises(OSError, match="probe connect refused"),
        ):
            await connector._dial_probe_connection(conn_info, True)


@pytest.mark.asyncio
async def test_Connector_connect_async_iam_username_truncation(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that IAM username is truncated and warning is logged."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        # Modify database version to POSTGRES to trigger truncation for postgres SA
        fake_client.instance.db_version = "POSTGRES_15"

        with patch("google.cloud.sql.connector.asyncpg.connect") as mock_connect, patch(
            "google.cloud.sql.connector.connector.logger"
        ) as mock_logger:
            mock_connect.return_value = True

            # Use a username that needs truncation (ends with .gserviceaccount.com)
            long_user = "my-sa@my-project.iam.gserviceaccount.com"
            expected_user = "my-sa@my-project.iam"

            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user=long_user,
                password="my-pass",
                db="my-db",
                enable_iam_auth=True,
            )

            # Verify truncated user was passed to driver
            _, kwargs = mock_connect.call_args
            assert kwargs["user"] == expected_user

            # Verify truncation warning was logged
            mock_logger.debug.assert_any_call(
                f"['test-project:test-region:test-instance']: Truncated IAM database username from {long_user} to {expected_user}"
            )


@pytest.mark.asyncio
async def test_Connector_connect_async_lazy_refresh(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async works with LAZY refresh strategy."""
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        refresh_strategy=RefreshStrategy.LAZY,
    ) as connector:
        connector._client = fake_client

        with patch("google.cloud.sql.connector.asyncpg.connect") as mock_connect:
            mock_connect.return_value = True

            # self._keys should be None initially for LAZY
            assert connector._keys is None

            connection = await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
            assert connection is True
            # self._keys should now be initialized
            assert connector._keys is not None
            mock_connect.assert_called_once()


@pytest.mark.asyncio
async def test_Connector_connect_async_custom_dns_resolver_exception(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async falls back if DNS resolution raises exception."""
    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve_a_record",
        side_effect=Exception("DNS Resolution Failed"),
    ), patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve"
    ) as mock_resolve:
        conn_name_with_domain = ConnectionName(
            "test-project", "test-region", "test-instance", "db.example.com"
        )
        mock_resolve.return_value = conn_name_with_domain

        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            resolver=DnsResolver,
        ) as connector:
            connector._client = fake_client

            original_ips = fake_client.instance.ip_addrs
            fake_client.instance.ip_addrs = {"PRIMARY": "5.6.7.8"}

            try:
                with patch(
                    "google.cloud.sql.connector.asyncpg.connect"
                ) as mock_connect:
                    mock_connect.return_value = True

                    connection = await connector.connect_async(
                        "db.example.com",
                        "asyncpg",
                        user="my-user",
                        password="my-pass",
                        db="my-db",
                    )

                    # Verify mock_connect was called with metadata IP "5.6.7.8"
                    args, _ = mock_connect.call_args
                    assert args[0] == "5.6.7.8"
                    assert connection is True
            finally:
                fake_client.instance.ip_addrs = original_ips


@pytest.mark.asyncio
async def test_Connector_connect_async_sync_driver_ssl_error(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async closes raw socket if SSL wrap fails."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        mock_raw_sock = MagicMock()
        with patch(
            "google.cloud.sql.connector.connector.socket.create_connection",
            return_value=mock_raw_sock,
        ), patch(
            "ssl.SSLContext.wrap_socket", side_effect=Exception("SSL wrap failed")
        ), patch(
            "google.cloud.sql.connector.pg8000.connect"
        ) as mock_connect:

            with pytest.raises(Exception, match="SSL wrap failed"):
                await connector.connect_async(
                    "test-project:test-region:test-instance",
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )

            mock_raw_sock.close.assert_called_once()
            mock_connect.assert_not_called()


@pytest.mark.asyncio
async def test_Connector_connect_async_sync_driver_domain_name(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async stores socket in monitored_cache if domain name is used."""
    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve_a_record",
        return_value=["1.2.3.4"],
    ), patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve"
    ) as mock_resolve:
        conn_name_with_domain = ConnectionName(
            "test-project", "test-region", "test-instance", "db.example.com"
        )
        mock_resolve.return_value = conn_name_with_domain

        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            resolver=DnsResolver,
        ) as connector:
            connector._client = fake_client

            mock_sock = MagicMock()
            with patch(
                "google.cloud.sql.connector.connector.socket.create_connection",
                return_value=mock_sock,
            ), patch(
                "ssl.SSLContext.wrap_socket", return_value=mock_sock
            ), patch(
                "google.cloud.sql.connector.pg8000.connect"
            ) as mock_connect:

                mock_connect.return_value = True

                connection = await connector.connect_async(
                    "db.example.com",
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
                assert connection is True

                # Get monitored cache from connector
                monitored_cache = connector._cache[(str(conn_name_with_domain), False)]
                # Verify mock_sock was appended to monitored_cache.sockets
                assert mock_sock in monitored_cache.sockets


@pytest.mark.asyncio
async def test_Connector_connect_async_connection_error_triggers_force_refresh(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that connection error triggers force_refresh on monitored cache."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        with patch(
            "google.cloud.sql.connector.asyncpg.connect",
            side_effect=Exception("Connection Refused"),
        ), patch.object(
            MonitoredCache, "force_refresh", AsyncMock()
        ) as mock_force_refresh:

            with pytest.raises(Exception, match="Connection Refused"):
                await connector.connect_async(
                    "test-project:test-region:test-instance",
                    "asyncpg",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )

            mock_force_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_Connector_connect_async_psycopg(
    fake_credentials: Credentials, fake_client: CloudSQLClient
) -> None:
    """Test that Connector.connect_async works with psycopg driver."""
    async with Connector(
        credentials=fake_credentials, loop=asyncio.get_running_loop()
    ) as connector:
        connector._client = fake_client

        mock_sock = MagicMock()
        with (
            patch(
                "google.cloud.sql.connector.connector.socket.create_connection",
                return_value=mock_sock,
            ),
            patch("ssl.SSLContext.wrap_socket", return_value=mock_sock),
            patch("google.cloud.sql.connector.psycopg.connect") as mock_connect,
        ):
            mock_connect.return_value = True

            connection = await connector.connect_async(
                "test-project:test-region:test-instance",
                "psycopg",
                user="my-user",
                password="my-pass",
                db="my-db",
            )
            assert connection is True
            mock_connect.assert_called_once()


def test_Connector_Init_sqldata_options(fake_credentials: Credentials) -> None:
    """Test that Connector initializes with custom SQL data endpoint and timeout."""
    with Connector(
        credentials=fake_credentials,
        sql_data_endpoint="custom.sqladmin.googleapis.com",
        sql_data_stream_timeout=3600,
    ) as connector:
        assert connector._sql_data_endpoint == "custom.sqladmin.googleapis.com"
        assert connector._sql_data_stream_timeout == 3600


@pytest.mark.asyncio
async def test_create_async_connector_sqldata_options(
    fake_credentials: Credentials,
) -> None:
    """Test that create_async_connector properly forwards SQL data options."""
    connector = await create_async_connector(
        credentials=fake_credentials,
        sql_data_endpoint="custom.sqladmin.googleapis.com",
        sql_data_stream_timeout=1800,
    )
    assert connector._sql_data_endpoint == "custom.sqladmin.googleapis.com"
    assert connector._sql_data_stream_timeout == 1800
    await connector.close_async()


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_iam_auth(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test that connect_async with SQL_DATA and IAM auth properly maps driver engine without KeyError."""
    connect_string = "test-project:test-region:test-instance"
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client

        with patch("google.cloud.sql.connector.connector.SqlDataClient") as mock_sqldata_cls:
            mock_client_instance = MagicMock()
            mock_sock = MagicMock(spec=socket.socket)
            mock_client_instance.connect = AsyncMock(return_value=mock_sock)
            mock_client_instance.close = AsyncMock()
            mock_sqldata_cls.return_value = mock_client_instance

            with patch("google.cloud.sql.connector.pg8000.connect") as mock_connect:
                mock_connect.return_value = True

                connection = await connector.connect_async(
                    connect_string,
                    "pg8000",
                    user="test-sa@test-project.iam.gserviceaccount.com",
                    db="my-db",
                    enable_iam_auth=True,
                )
                assert connection is True
                # Verify IAM user was formatted and passed without error
                assert mock_connect.called
                _, kwargs = mock_connect.call_args
                assert kwargs["user"] == "test-sa@test-project.iam"


def test_sqldata_client_init(fake_credentials: Credentials) -> None:
    """Test that SqlDataClient initializes with expected properties."""
    client = SqlDataClient(
        endpoint="custom.sqladmin.googleapis.com",
        credentials=fake_credentials,
        quota_project="test-quota-project",
        timeout=3600,
    )
    assert client._endpoint == "custom.sqladmin.googleapis.com"
    assert client._credentials == fake_credentials
    assert client._quota_project == "test-quota-project"
    assert client._timeout == 3600
    assert len(client._active_sockets) == 0


@pytest.mark.asyncio
async def test_sqldata_client_close(fake_credentials: Credentials) -> None:
    """Test that SqlDataClient.close cleanly closes active sockets."""
    client = SqlDataClient(
        endpoint="sqladmin.googleapis.com",
        credentials=fake_credentials,
    )
    mock_sock = MagicMock()
    client._active_sockets.add(mock_sock)

    callback_called = False

    def on_close() -> None:
        nonlocal callback_called
        callback_called = True

    client._on_close_callbacks.append(on_close)

    await client.close()

    assert mock_sock.close.called
    assert len(client._active_sockets) == 0
    assert callback_called


def test_Connector_Init_resource_exhausted_options(
    fake_credentials: Credentials,
) -> None:
    """Test that Connector initializes with resource_exhausted_cooldown_period."""
    with Connector(
        credentials=fake_credentials,
        resource_exhausted_cooldown_period=10.0,
    ) as connector:
        assert connector._resource_exhausted_cooldown_period == 10.0


@pytest.mark.asyncio
async def test_create_async_connector_resource_exhausted_options(
    fake_credentials: Credentials,
) -> None:
    """Test that create_async_connector forwards resource_exhausted_cooldown_period."""
    connector = await create_async_connector(
        credentials=fake_credentials,
        resource_exhausted_cooldown_period=8.5,
    )
    assert connector._resource_exhausted_cooldown_period == 8.5
    await connector.close_async()


def test_cooldown_backoff_calculation() -> None:
    """Test exponential backoff with jitter calculation."""
    from google.cloud.sql.connector.connector import _cooldown_backoff

    base = 5.0
    for attempt in range(1, 6):
        backoff = _cooldown_backoff(base, attempt)
        # 1.618^(attempt-1) <= multiplier <= 1.618^attempt
        min_expected = base * (1.618 ** (attempt - 1))
        max_expected = base * (1.618**attempt)
        assert min_expected <= backoff <= max_expected


def test_is_resource_exhausted_error_helper() -> None:
    """Test is_resource_exhausted_error helper with various exception types."""
    import grpc

    from google.cloud.sql.connector.sqldata_client import is_resource_exhausted_error

    class MockRpcError(Exception):
        def __init__(self, code):
            self._code = code

        def code(self):
            return self._code

    assert is_resource_exhausted_error(
        MockRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED)
    )
    assert not is_resource_exhausted_error(
        MockRpcError(grpc.StatusCode.FAILED_PRECONDITION)
    )
    assert not is_resource_exhausted_error(Exception("other error"))

    # Test wrapped cause
    wrapped = Exception("wrapper error")
    wrapped.__cause__ = MockRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED)
    assert is_resource_exhausted_error(wrapped)


def test_SqlDataConnState_methods() -> None:
    """Test SqlDataConnState state transitions and helper methods."""
    import time

    from google.cloud.sql.connector.connector import SqlDataConnState

    state = SqlDataConnState()
    assert state.allowed is True
    assert state.is_cooldown_active() is False

    err = Exception("resource busy")
    backoff = state.record_exhausted(err, base_cooldown=2.0)
    assert state.backoff_counter == 1
    assert state.last_err is err
    assert state.cooldown_until is not None
    assert state.cooldown_until > time.time()
    assert state.is_cooldown_active() is True
    assert backoff > 0

    state.record_success()
    assert state.backoff_counter == 0
    assert state.cooldown_until is None
    assert state.last_err is None
    assert state.is_cooldown_active() is False

    state.record_fallback()
    assert state.allowed is False
    assert state.is_cooldown_active() is False


@pytest.mark.asyncio
async def test_ResourceExhausted_cooldown_blocks_connection(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test that active cooldown raises ResourceExhaustedError without connecting."""
    import time

    from google.cloud.sql.connector.connector import SqlDataConnState
    from google.cloud.sql.connector.exceptions import ResourceExhaustedError

    connect_string = "proj:reg:inst"
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
        resource_exhausted_cooldown_period=2.0,
    ) as connector:
        connector._client = fake_client

        # Manually set state to cooldown active
        state = SqlDataConnState()
        state.cooldown_until = time.time() + 10.0
        state.backoff_counter = 1
        state.last_err = Exception("resource busy")
        connector._sql_data_conn_state[connect_string] = state

        with (
            patch(
                "google.cloud.sql.connector.connector.SqlDataClient"
            ) as mock_sqldata_cls,
            pytest.raises(ResourceExhaustedError) as exc_info,
        ):
            await connector.connect_async(
                connect_string,
                "pg8000",
                user="test-user",
                db="test-db",
            )
        assert "cooldown active" in str(exc_info.value)
        assert not mock_sqldata_cls.called


@pytest.mark.asyncio
async def test_ResourceExhausted_callbacks_lifecycle(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test that on_resource_exhausted and on_success callbacks properly update state."""
    import time

    from google.cloud.sql.connector.exceptions import ResourceExhaustedError

    connect_string = "proj:reg:inst"
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
        resource_exhausted_cooldown_period=0.5,
    ) as connector:
        connector._client = fake_client

        captured_on_resource_exhausted = None
        captured_on_success = None

        mock_sqldata_instance = MagicMock()

        async def mock_connect(**kwargs):
            nonlocal captured_on_resource_exhausted, captured_on_success
            captured_on_resource_exhausted = kwargs.get("on_resource_exhausted")
            captured_on_success = kwargs.get("on_success")
            return MagicMock(spec=socket.socket)

        mock_sqldata_instance.connect = AsyncMock(side_effect=mock_connect)
        mock_sqldata_instance.close = AsyncMock()

        with (
            patch(
                "google.cloud.sql.connector.connector.SqlDataClient",
                return_value=mock_sqldata_instance,
            ),
            patch("google.cloud.sql.connector.pg8000.connect", return_value=True),
        ):
            # 1. Connect and trigger on_resource_exhausted
            await connector.connect_async(
                connect_string,
                "pg8000",
                user="test-user",
                db="test-db",
            )
            assert captured_on_resource_exhausted is not None
            assert captured_on_success is not None

            state = connector._sql_data_conn_state[connect_string]
            assert state.backoff_counter == 0
            assert state.cooldown_until is None

            # Trigger resource exhausted
            captured_on_resource_exhausted(Exception("resource exhausted"))
            assert state.backoff_counter == 1
            assert state.cooldown_until is not None
            assert state.cooldown_until > time.time()

            # Second connect attempt during cooldown fails with ResourceExhaustedError
            with pytest.raises(ResourceExhaustedError):
                await connector.connect_async(
                    connect_string,
                    "pg8000",
                    user="test-user",
                    db="test-db",
                )

            # Reset via on_success
            captured_on_success()
            assert state.backoff_counter == 0
            assert state.cooldown_until is None
            assert state.last_err is None


@pytest.mark.asyncio
async def test_sqldata_fallback_ip_order(fake_credentials: Credentials) -> None:
    """Test that direct fallback queries IP addresses in PRIVATE, PSC, PUBLIC order."""
    client = SqlDataClient(
        endpoint="sqladmin.googleapis.com",
        credentials=fake_credentials,
    )
    mock_conn_info = MagicMock()
    queried_ip_types: list[IPTypes] = []

    def mock_get_preferred_ips(ip_type: IPTypes):
        queried_ip_types.append(ip_type)
        if ip_type == IPTypes.PUBLIC:
            return ["1.2.3.4"]
        from google.cloud.sql.connector.exceptions import CloudSQLIPTypeError

        raise CloudSQLIPTypeError(f"{ip_type} not available")

    mock_conn_info.get_preferred_ips.side_effect = mock_get_preferred_ips
    mock_ssl_ctx = MagicMock()
    mock_ssl_sock = MagicMock(spec=socket.socket)
    mock_ssl_ctx.wrap_socket.return_value = mock_ssl_sock
    mock_conn_info.create_ssl_context = AsyncMock(return_value=mock_ssl_ctx)
    get_conn_info = AsyncMock(return_value=mock_conn_info)

    mock_raw_sock = MagicMock(spec=socket.socket)

    with patch("socket.create_connection", return_value=mock_raw_sock):
        sock = await client.connect(
            instance_connection_name="proj:reg:inst",
            region="reg",
            project="proj",
            get_conn_info=get_conn_info,
            enable_iam_auth=False,
            on_fallback=MagicMock(),
            is_fallback_cached=MagicMock(return_value=True),
        )

        assert sock is mock_ssl_sock
        assert queried_ip_types == [IPTypes.PRIVATE, IPTypes.PSC, IPTypes.PUBLIC]
        await client.close()


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_incompatible_driver(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test that connecting with SQL_DATA and an async driver raises IncompatibleDriverError."""
    async with Connector(
        credentials=fake_credentials,
        loop=asyncio.get_running_loop(),
        ip_type=IPTypes.SQL_DATA,
    ) as connector:
        connector._client = fake_client

        with pytest.raises(IncompatibleDriverError, match="Driver 'asyncpg' is not supported"):
            await connector.connect_async(
                "test-project:test-region:test-instance",
                "asyncpg",
                user="my-user",
                password="my-pass",
                db="my-db",
            )


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_domain_name_and_error_cleanup(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that connecting with SQL_DATA and a domain name manages socket cache and cleans up on error."""
    from google.cloud.sql.connector.resolver import DnsResolver

    mock_sqldata_client = MagicMock()
    mock_sock = MagicMock()
    mock_sqldata_client.connect = AsyncMock(return_value=mock_sock)
    mock_sqldata_client.close = AsyncMock()
    mock_sqldata_client._on_close_callbacks = []

    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve",
        return_value=ConnectionName(
            "test-project", "test-region", "test-instance", "db.example.com"
        ),
    ), patch(
        "google.cloud.sql.connector.connector.SqlDataClient",
        return_value=mock_sqldata_client,
    ):
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            ip_type=IPTypes.SQL_DATA,
            resolver=DnsResolver,
        ) as connector:
            monkeypatch.setattr(fake_client.instance, "dns_names", ["db.example.com"])
            connector._client = fake_client

            with patch(
                "google.cloud.sql.connector.pg8000.connect",
                side_effect=RuntimeError("pg8000 connect failed"),
            ), patch.object(
                MonitoredCache, "force_refresh", AsyncMock()
            ):
                with pytest.raises(RuntimeError, match="pg8000 connect failed"):
                    await connector.connect_async(
                        "db.example.com",
                        "pg8000",
                        user="my-user",
                        password="my-pass",
                        db="my-db",
                    )
                mock_sock.close.assert_called_once()



@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_fallback_and_callbacks(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
) -> None:
    """Test on_fallback, on_success, and is_fallback_cached callbacks for SQL_DATA."""
    mock_sqldata_client = MagicMock()
    mock_sock = MagicMock()
    mock_sqldata_client.close = AsyncMock()
    mock_sqldata_client._on_close_callbacks = []

    async def fake_connect(**kwargs):
        # Trigger on_fallback and verify
        on_fallback = kwargs["on_fallback"]
        is_fallback_cached = kwargs["is_fallback_cached"]
        on_success = kwargs["on_success"]
        get_conn_info = kwargs["get_conn_info"]

        if is_fallback_cached("test-project:test-region:test-instance"):
            return mock_sock

        # Call get_conn_info
        conn_info = await get_conn_info()
        assert conn_info is not None

        # Trigger fallback
        on_fallback("test-project:test-region:test-instance")
        assert is_fallback_cached("test-project:test-region:test-instance")

        on_success()
        return mock_sock

    mock_sqldata_client.connect = AsyncMock(side_effect=fake_connect)

    with patch(
        "google.cloud.sql.connector.connector.SqlDataClient",
        return_value=mock_sqldata_client,
    ):
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            ip_type=IPTypes.SQL_DATA,
        ) as connector:
            connector._client = fake_client

            with patch("google.cloud.sql.connector.pg8000.connect", return_value=True):
                conn = await connector.connect_async(
                    "test-project:test-region:test-instance",
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
                assert conn is True
                await connector.connect_async(
                    "test-project:test-region:test-instance",
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
            assert len(connector._sqldata_clients) == 1


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_domain_verification(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test SQL_DATA verifies DNS-resolved domain names against authoritative metadata."""
    from google.cloud.sql.connector.resolver import DnsResolver

    # 1. Authorized domain succeeds and caches metadata across calls.
    mock_sqldata_client = MagicMock()
    mock_sock = MagicMock()
    mock_sqldata_client.connect = AsyncMock(return_value=mock_sock)
    mock_sqldata_client.close = AsyncMock()
    mock_sqldata_client._on_close_callbacks = []

    authorized_domain = "write.cluster.global.sql-psc.goog"
    monkeypatch.setattr(fake_client.instance, "dns_names", [authorized_domain + "."])

    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve",
        return_value=ConnectionName(
            "test-project", "test-region", "test-instance", authorized_domain
        ),
    ), patch(
        "google.cloud.sql.connector.connector.SqlDataClient",
        return_value=mock_sqldata_client,
    ), patch.object(
        fake_client,
        "get_authoritative_dns_names",
        wraps=fake_client.get_authoritative_dns_names,
    ) as spy_get_dns:
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            ip_type=IPTypes.SQL_DATA,
            resolver=DnsResolver,
        ) as connector:
            connector._client = fake_client
            with patch("google.cloud.sql.connector.pg8000.connect", return_value=True):
                await connector.connect_async(
                    authorized_domain,
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
                await connector.connect_async(
                    authorized_domain,
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
    assert spy_get_dns.await_count == 1
    assert mock_sqldata_client.connect.await_count == 2


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_domain_verification_unauthorized(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test SQL_DATA rejects unauthorized DNS-resolved domain before opening stream."""
    from google.cloud.sql.connector.resolver import DnsResolver

    mock_sqldata_client_unauth = MagicMock()
    mock_sqldata_client_unauth.connect = AsyncMock(return_value=MagicMock())
    mock_sqldata_client_unauth.close = AsyncMock()
    mock_sqldata_client_unauth._on_close_callbacks = []

    unlisted_domain = "write.cluster-b.global.sql-psc.goog"
    monkeypatch.setattr(
        fake_client.instance, "dns_names", ["instance-a.12345.test-region.sql-psc.goog."]
    )

    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve",
        return_value=ConnectionName(
            "test-project", "test-region", "test-instance", unlisted_domain
        ),
    ), patch(
        "google.cloud.sql.connector.connector.SqlDataClient",
        return_value=mock_sqldata_client_unauth,
    ):
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            ip_type=IPTypes.SQL_DATA,
            resolver=DnsResolver,
        ) as connector:
            connector._client = fake_client
            with pytest.raises(
                ssl.SSLCertVerificationError, match="not listed in the instance metadata"
            ):
                await connector.connect_async(
                    unlisted_domain,
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
            mock_sqldata_client_unauth.connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_Connector_connect_async_sqldata_skips_domain_check_when_fallback_cached(
    fake_credentials: Credentials,
    fake_client: CloudSQLClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test SQL_DATA skips domain verification once direct-IP fallback is cached."""
    mock_sqldata_client = MagicMock()
    mock_sock = MagicMock()
    mock_sqldata_client.close = AsyncMock()
    mock_sqldata_client._on_close_callbacks = []

    async def fake_connect(**kwargs):
        name = kwargs["instance_connection_name"]
        if not kwargs["is_fallback_cached"](name):
            kwargs["on_fallback"](name)
        return mock_sock

    mock_sqldata_client.connect = AsyncMock(side_effect=fake_connect)

    authorized_domain = "write.cluster.global.sql-psc.goog"
    monkeypatch.setattr(fake_client.instance, "dns_names", [authorized_domain + "."])

    with patch(
        "google.cloud.sql.connector.resolver.DnsResolver.resolve",
        return_value=ConnectionName(
            "test-project", "test-region", "test-instance", authorized_domain
        ),
    ), patch(
        "google.cloud.sql.connector.connector.SqlDataClient",
        return_value=mock_sqldata_client,
    ), patch.object(
        fake_client,
        "get_authoritative_dns_names",
        wraps=fake_client.get_authoritative_dns_names,
    ) as spy_get_dns:
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
            ip_type=IPTypes.SQL_DATA,
            resolver=DnsResolver,
        ) as connector:
            connector._client = fake_client
            with patch.object(
                connector,
                "_verify_sql_data_domain",
                wraps=connector._verify_sql_data_domain,
            ) as spy_verify_domain, patch(
                "google.cloud.sql.connector.pg8000.connect", return_value=True
            ):
                await connector.connect_async(
                    authorized_domain,
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
                assert spy_verify_domain.await_count == 1
                assert spy_get_dns.await_count == 1

                # Clear DNS metadata cache so the second call relies on fallback caching.
                connector._sql_data_dns_names_cache.clear()

                await connector.connect_async(
                    authorized_domain,
                    "pg8000",
                    user="my-user",
                    password="my-pass",
                    db="my-db",
                )
                assert spy_verify_domain.await_count == 1
    assert spy_get_dns.await_count == 1
    assert mock_sqldata_client.connect.await_count == 2




def test_Connector_close_handles_exception(fake_credentials: Credentials) -> None:
    """Test Connector.close() safely handles exception if close_future raises."""
    connector = Connector(credentials=fake_credentials)
    with patch(
        "asyncio.run_coroutine_threadsafe"
    ) as mock_run:
        mock_future = MagicMock()
        mock_future.result.side_effect = TimeoutError("Timed out")
        mock_run.return_value = mock_future
        # Should log and not raise exception
        connector.close()


@pytest.mark.asyncio
async def test_Connector_deduplicates_cn_fallback_warning(
    fake_credentials: Credentials,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Connector logs DNS CN-fallback warning once per (normalized domain, instance)."""
    import logging

    from google.cloud.sql.connector.tls_verify import format_cn_fallback_warning

    with caplog.at_level(
        logging.WARNING, logger="google.cloud.sql.connector.tls_verify"
    ):
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
        ) as connector_one:
            connector_one._warn_cn_fallback_once(
                "Custom-DB.Example.COM.", "proj:us-central1:inst"
            )
            # Same normalized domain + instance must be deduplicated.
            connector_one._warn_cn_fallback_once(
                "custom-db.example.com", "proj:us-central1:inst"
            )
            # Different domain on the same instance warns again.
            connector_one._warn_cn_fallback_once(
                "other.example.com", "proj:us-central1:inst"
            )
            # Same domain on a different instance warns again.
            connector_one._warn_cn_fallback_once(
                "custom-db.example.com", "proj:us-central1:inst2"
            )

        # A separate Connector instance tracks its own deduplication state.
        async with Connector(
            credentials=fake_credentials,
            loop=asyncio.get_running_loop(),
        ) as connector_two:
            connector_two._warn_cn_fallback_once(
                "custom-db.example.com", "proj:us-central1:inst"
            )

    warning_msgs = [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    assert warning_msgs == [
        format_cn_fallback_warning("Custom-DB.Example.COM.", "proj:us-central1:inst"),
        format_cn_fallback_warning("other.example.com", "proj:us-central1:inst"),
        format_cn_fallback_warning("custom-db.example.com", "proj:us-central1:inst2"),
        format_cn_fallback_warning("custom-db.example.com", "proj:us-central1:inst"),
    ]
