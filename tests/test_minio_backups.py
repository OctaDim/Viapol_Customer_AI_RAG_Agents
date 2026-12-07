"""Run with VIAPOL_RUN_MINIO_TEST=1 after building services/minio and installing both backup CLIs."""
import base64
import json
import os
import secrets
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.getenv("VIAPOL_RUN_MINIO_TEST") != "1",
                    reason="Requires Docker, built MinIO image, postgres:16, PostgreSQL CLI and the owner backup venvs")
def test_two_databases_restore_from_private_minio(tmp_path):
    project = "viapol-backup-test-" + uuid.uuid4().hex[:12]
    override = tmp_path / "test-compose.yaml"
    override.write_text("""services:
  application-db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: ${TEST_PG_PASSWORD}
    ports: ["127.0.0.1:0:5432"]
    tmpfs: [/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "postgres"]
      interval: 1s
      timeout: 3s
      retries: 20
  metadata-db:
    extends:
      service: application-db
""")
    # Keep the isolated fixture independent of the host's default address pool.
    subnet = secrets.randbelow(240) + 8
    with override.open("a") as network:
        network.write(f"networks:\n  default:\n    ipam:\n      config:\n        - subnet: 10.226.{subnet}.0/24\n")
    moved_network = tmp_path / "moved-network.yaml"
    moved_network.write_text(f"networks:\n  default:\n    ipam:\n      config:\n        - subnet: 10.227.{subnet}.0/24\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("VIAPOL_", "MINIO_", "AIRFLOW_", "PG"))}
    env.update(MINIO_ROOT_USER=secrets.token_hex(10), MINIO_ROOT_PASSWORD=secrets.token_hex(24),
               TEST_PG_PASSWORD=secrets.token_hex(20), VIAPOL_MINIO_PORT="0")
    for prefix in ("VIAPOL","AIRFLOW"):
        env[prefix + "_BACKUP_ACCESS_KEY"] = secrets.token_hex(10)
        env[prefix + "_BACKUP_SECRET_KEY"] = secrets.token_hex(24)
        env[prefix + "_BACKUP_ENCRYPTION_KEY"] = base64.b64encode(os.urandom(32)).decode()

    def call(command, **updates):
        return subprocess.run(command, env=env | updates, capture_output=True, text=True)

    compose = ["docker", "compose", "-p", project, "-f", str(ROOT/"services/minio/compose.yaml"), "-f", str(override)]
    def run(command, **updates):
        result = call(command, **updates)
        assert result.returncode == 0, f"failed: {Path(command[0]).name}, status {result.returncode}"
        return result.stdout.strip()

    moved = ["docker", "compose", "-p", project+"-moved", "-f", str(ROOT/"services/minio/compose.yaml"), "-f", str(moved_network)]
    archived = []
    try:
        run([*compose, "up", "-d", "--no-build", "--wait", "application-db", "metadata-db", "minio"])
        run([*compose, "run", "--rm", "provision"])
        run([*compose, "run", "--rm", "provision"])
        env["VIAPOL_MINIO_URL"] = "http://" + run([*compose, "port", "minio", "9000"])
        for folder, prefix, db_service, dsn_key, value in [
            ("api", "VIAPOL", "application-db", "VIAPOL_DATABASE_URL", "nesvizh"),
            ("airflow", "AIRFLOW", "metadata-db", "AIRFLOW_BACKUP_DATABASE_URL", "dag-run")]:
            port = run([*compose, "port", db_service, "5432"]).rsplit(":", 1)[1]
            opts = dict(PGHOST="127.0.0.1", PGPORT=port, PGUSER="postgres", PGPASSWORD=env["TEST_PG_PASSWORD"])
            sql = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c"]
            run([*sql, "CREATE DATABASE source"], **opts)
            run([*sql, "CREATE DATABASE recovered"], **opts)
            run(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "source", "-c",
                 f"CREATE TABLE sample(v text); INSERT INTO sample VALUES ('{value}')"], **opts)
            if prefix == "VIAPOL":
                run(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "source", "-c",
                     "CREATE TABLE viapol_installation_pending(id boolean)"], **opts)
            # Keep the password in the child environment.
            owner = {dsn_key: f"host=127.0.0.1 port={port} user=postgres dbname=source",
                     "EMPTY_DB": f"host=127.0.0.1 port={port} user=postgres dbname=recovered",
                     "PGPASSWORD": opts["PGPASSWORD"]}
            package = ROOT/"services"/folder/"backup"
            interpreter = os.getenv("VIAPOL_TEST_BACKUP_PYTHON") or package/".venv/bin/python"
            cli = [str(interpreter), str(package/"archive.py")]
            create = [*cli, "create", "--operation", "test-create"]
            first = json.loads(run(create, **owner))
            again = json.loads(run(create, **owner))
            assert first["created"] and not again["created"] and first["archive_id"] == again["archive_id"]
            other_bucket = "airflow-postgres" if prefix == "VIAPOL" else "viapol-postgres"
            assert call(create, **owner, **{prefix+"_BACKUP_BUCKET": other_bucket}).returncode != 0
            restore = [*cli, "restore", "--archive-id", first["archive_id"], "--target-env", "EMPTY_DB"]
            wrong_key = base64.b64encode(os.urandom(32)).decode()
            assert call(restore, **owner, **{prefix+"_BACKUP_ENCRYPTION_KEY": wrong_key}).returncode != 0
            result = json.loads(run(restore, **owner))
            assert result["restored"] == first["archive_id"]
            if prefix == "VIAPOL":
                assert result["requires_review"]
                assert run([*sql[:-1], "-d", "recovered", "-At", "-c",
                            "SELECT dump_restored AND released_at IS NULL FROM viapol_restore_state.review"],
                           **opts) == "t"
                assert run([*sql[:-1], "-d", "recovered", "-At", "-c",
                            "SELECT to_regclass('viapol_installation_pending') IS NULL"], **opts) == "t"
            assert run(["psql","-XAt","-d","recovered","-c","SELECT v FROM sample"], **opts) == value
            assert call(restore, **owner).returncode != 0
            assert json.loads(run([*cli, "prune"], **owner)) == {"removed": 0}
            archived.append((cli, owner, opts, first["archive_id"], value))
        # Move MinIO to a second isolated Compose project and port. Copy only the
        # stopped storage volume, including MinIO's IAM state; do not reprovision.
        run([*compose, "stop", "minio"])
        run([*moved, "create", "--no-build", "minio"])
        run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "bash",
             "-v", project+"_objects:/source:ro", "-v", project+"-moved_objects:/destination",
             "postgres:16", "-euc", "set -o pipefail; tar -C /source -cf - . | tar -C /destination -xf -"])
        run([*moved, "start", "minio"])
        env["VIAPOL_MINIO_URL"] = "http://" + run([*moved, "port", "minio", "9000"])
        import time
        from urllib.request import urlopen
        for attempt in range(40):
            try:
                with urlopen(env["VIAPOL_MINIO_URL"] + "/minio/health/ready", timeout=2):
                    break
            except OSError:
                if attempt == 39:
                    raise
                time.sleep(0.5)
        for cli, owner, opts, archive_id, value in archived:
            run(["createdb", "after_relocation"], **opts)
            after = owner["EMPTY_DB"].replace("dbname=recovered", "dbname=after_relocation")
            run([*cli, "restore", "--archive-id", archive_id, "--target-env", "EMPTY_DB"],
                **(owner | {"EMPTY_DB": after}))
            assert run(["psql", "-XAt", "-d", "after_relocation", "-c", "SELECT v FROM sample"], **opts) == value
    finally:
        try:
            run([*moved, "down", "-v", "--remove-orphans"])
        finally:
            run([*compose, "down", "-v", "--remove-orphans"])
