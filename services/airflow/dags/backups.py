"""S3 backup jobs. Application data belongs to the Viapol API; metadata belongs to Airflow."""
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

import pendulum
from airflow.sdk import dag, get_current_context, task


def request(path, method="GET", key=None):
    headers = {"Authorization": "Bearer " + os.environ["VIAPOL_AIRFLOW_SERVICE_TOKEN"]}
    if key:
        headers["Idempotency-Key"] = key
    req = Request(os.environ["VIAPOL_API_URL"].rstrip("/") + path, headers=headers,
                  data=b"" if method == "POST" else None, method=method)
    with urlopen(req, timeout=int(os.environ.get("VIAPOL_BACKUP_API_TIMEOUT", "300"))) as response:
        return json.load(response)


@dag(dag_id="viapol_backup_application", schedule="* * * * *", catchup=False, max_active_runs=1,
     start_date=pendulum.datetime(2026, 1, 1, tz="UTC"), tags=["viapol", "backup"])
def application():
    @task
    def execute():
        run_id = get_current_context()["run_id"]
        scheduled = str(not run_id.startswith("manual")).lower()
        return request("/internal/jobs/backup-application?scheduled=" + scheduled, method="POST", key=run_id)
    execute()


@dag(dag_id="viapol_backup_metadata", schedule="* * * * *", catchup=False, max_active_runs=1,
     start_date=pendulum.datetime(2026, 1, 1, tz="UTC"), tags=["viapol", "backup"])
def metadata():
    @task
    def execute():
        ctx = get_current_context()
        settings = request("/internal/backup/settings/metadata")
        if not settings["enabled"]:
            return {"enabled": False}
        run_id = ctx["run_id"]
        if run_id.startswith("manual"):
            operation = run_id
        else:
            seconds = int(settings["interval_minutes"]) * 60
            if seconds <= 0:
                raise ValueError("Invalid backup interval")
            tick = ctx["data_interval_end"]
            if not isinstance(tick, datetime):
                raise ValueError("Missing schedule timestamp")
            operation = f"scheduled:{seconds}:{int(tick.timestamp()) // seconds}"
        directory = Path("/opt/airflow/backup")
        cli = [str(directory / ".venv/bin/python"), str(directory / "archive.py")]
        env = os.environ.copy()
        for field in ("retention_days", "bucket", "endpoint", "installation"):
            env["AIRFLOW_BACKUP_" + field.upper()] = str(settings[field])
        created = subprocess.run([*cli, "create", "--operation", operation], env=env, check=True, capture_output=True)
        # A schedule tick in an already archived slot only checks its ready manifest.
        result = json.loads(created.stdout)
        if result["created"]:
            subprocess.run([*cli, "prune"], env=env, check=True)
        return result
    execute()


viapol_backup_application = application()
viapol_backup_metadata = metadata()
