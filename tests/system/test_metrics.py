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

import pytest

from google.cloud import monitoring_v3
from google.cloud.sql.connector import Connector
from google.cloud.sql.connector import IPTypes


@pytest.mark.skipif(
    not os.environ.get("POSTGRES_CONNECTION_NAME"),
    reason="POSTGRES_CONNECTION_NAME not configured for system tests",
)
def test_builtin_metrics_export_to_cloud_monitoring() -> None:
    """Verify built-in metrics export and arrive in Cloud Monitoring on close()."""
    conn_name = os.environ["POSTGRES_CONNECTION_NAME"]
    project, _region, instance = conn_name.split(":")
    app_name = f"python-metrics-e2e-{uuid.uuid4().hex[:8]}"

    with Connector(
        ip_type=IPTypes.PUBLIC,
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

    client = monitoring_v3.MetricServiceClient()
    now = time.time()
    interval = monitoring_v3.TimeInterval(
        start_time={"seconds": int(now - 300)},
        end_time={"seconds": int(now + 60)},
    )
    metric_filter = (
        'metric.type = "cloudsql.googleapis.com/client/connector/open_connection_count" '
        f'AND resource.type = "cloudsql.googleapis.com/InstanceClient" '
        f'AND resource.labels.resource_id = "{project}:{instance}" '
        f'AND resource.labels.application_name = "{app_name}"'
    )
    deadline = time.monotonic() + 90.0
    found = False
    while time.monotonic() < deadline:
        results = list(
            client.list_time_series(
                request={
                    "name": f"projects/{project}",
                    "filter": metric_filter,
                    "interval": interval,
                    "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
                }
            )
        )
        if results:
            found = True
            break
        time.sleep(5.0)
    assert found, f"Expected Cloud Monitoring series for application_name={app_name}"
