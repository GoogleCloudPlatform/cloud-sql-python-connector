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

import os
import time
import uuid

import google.auth
import pytest

from google.cloud import monitoring_v3
from google.cloud.sql.connector import Connector
from google.cloud.sql.connector import IPTypes
from google.cloud.sql.connector import telemetry

_EXPECTED_METRIC_TYPES = (
    "cloudsql.googleapis.com/client/connector/open_connection_count",
    "cloudsql.googleapis.com/client/connector/connect_latencies",
    "cloudsql.googleapis.com/client/connector/open_connections",
    "cloudsql.googleapis.com/client/connector/closed_connection_count",
    "cloudsql.googleapis.com/client/connector/connection_durations",
)


@pytest.mark.skipif(
    not os.environ.get("POSTGRES_CONNECTION_NAME"),
    reason="POSTGRES_CONNECTION_NAME not configured for system tests",
)
def test_builtin_metrics_export_to_cloud_monitoring() -> None:
    """Verify all five built-in metrics export and arrive in Cloud Monitoring."""
    conn_name = os.environ["POSTGRES_CONNECTION_NAME"]
    project, _region, instance = conn_name.split(":")
    quota_project = os.environ.get("QUOTA_PROJECT") or project
    app_name = f"python-metrics-e2e-{uuid.uuid4().hex[:8]}"

    prev_interval_ms = telemetry.DEFAULT_EXPORT_INTERVAL_MS
    telemetry.DEFAULT_EXPORT_INTERVAL_MS = 5_000
    creds, _ = google.auth.default()
    if (
        getattr(creds, "quota_project_id", None) is not None
        and hasattr(creds, "with_quota_project")
    ):
        creds = creds.with_quota_project(None)
    client = monitoring_v3.MetricServiceClient(credentials=creds)
    start_ts = int(time.time()) - 60
    found_types: set[str] = set()
    try:
        with Connector(
            ip_type=IPTypes.PUBLIC,
            quota_project=quota_project,
            enable_builtin_metrics=True,
            application_name=app_name,
        ) as connector:
            conn = connector.connect(
                conn_name,
                "pg8000",
                user=os.environ["POSTGRES_USER"],
                password=os.environ["POSTGRES_PASS"],
                db=os.environ["POSTGRES_DB"],
            )
            conn.close()

            # Keep the connector open while polling so the periodic exporter
            # (with its full 10s export timeout) completes even under cold WIF
            # token exchange.
            deadline = time.monotonic() + 90.0
            while time.monotonic() < deadline and len(found_types) < len(
                _EXPECTED_METRIC_TYPES
            ):
                interval = monitoring_v3.TimeInterval(
                    start_time={"seconds": start_ts},
                    end_time={"seconds": int(time.time()) + 60},
                )
                for metric_type in _EXPECTED_METRIC_TYPES:
                    if metric_type in found_types:
                        continue
                    metric_filter = (
                        f'metric.type = "{metric_type}" '
                        'AND resource.type = "cloudsql.googleapis.com/InstanceClient" '
                        f'AND resource.labels.resource_id = "{project}:{instance}" '
                        f'AND resource.labels.application_name = "{app_name}"'
                    )
                    results = list(
                        client.list_time_series(
                            request={
                                "name": f"projects/{project}",
                                "filter": metric_filter,
                                "interval": interval,
                                "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
                            },
                            metadata=(("x-goog-user-project", quota_project),),
                        )
                    )
                    if results:
                        found_types.add(metric_type)
                if len(found_types) < len(_EXPECTED_METRIC_TYPES):
                    time.sleep(5.0)
    finally:
        telemetry.DEFAULT_EXPORT_INTERVAL_MS = prev_interval_ms
        client.transport.close()

    missing = set(_EXPECTED_METRIC_TYPES) - found_types
    assert not missing, (
        f"Expected all Cloud Monitoring metric series for application_name={app_name}, "
        f"missing: {sorted(missing)}"
    )
