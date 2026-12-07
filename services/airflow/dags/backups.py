"""S3 backup jobs. Application data belongs to the Viapol API; metadata belongs to Airflow."""
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

import pendulum
from airflow.sdk import dag, get_current_context, task
from viapol_job_api import request, run_job


def api_timeout():
    return int(os.environ.get("VIAPOL_BACKUP_API_TIMEOUT", "300"))


@dag(dag_id="viapol_backup_application", schedule="* * * * *", catchup=False, max_active_runs=1,
     start_date=pendulum.datetime(2026, 1, 1, tz="UTC"), tags=["viapol", "backup"])
def application():
    @task
    def execute():
        run_id = get_current_context()["run_id"]
        return run_job("backup-application", run_id, timeout=api_timeout())
    execute()


@dag(dag_id="viapol_backup_metadata", schedule="* * * * *", catchup=False, max_active_runs=1,
     start_date=pendulum.datetime(2026, 1, 1, tz="UTC"), tags=["viapol", "backup"])
def metadata():
    @task
    def execute():
        ctx = get_current_context()
        _, settings = request("/internal/backup/settings/metadata", timeout=api_timeout())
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
