"""Run with VIAPOL_RUN_MINIO_TEST=1 after building services/minio and installing both backup CLIs."""
import base64
import json
import os
import secrets
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from services.api.viapol import cli, store
from services.api.viapol.app import app

ROOT = Path(__file__).resolve().parents[1]


def seed_application(db):
    db.execute("INSERT INTO accounts(login,password,role) VALUES ('owner','fixture-hash','super'),"
               " ('revoked','fixture-hash','admin')")
    cfg = store.config(db)
    cfg["staff"]["telegram_ids"] = [700]
    db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
    store.sync_staff(db, cfg)
    first = store.channel_case(db, "telegram", "101", "ru")["id"]
    second = store.channel_case(db, "telegram", "102", "en")["id"]
    db.execute("UPDATE cases SET mode='human',owner=700 WHERE id IN (%s,%s)", (first, second))
    db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (700,%s,501),(700,%s,502)", (first, second))
    db.execute("INSERT INTO bookings(case_id,status,number,departure) VALUES(%s,'booked','test-booking','{}')", (first,))
    db.execute("INSERT INTO cases(lang,last_tourist) VALUES('ru',now()-interval '400 days')")
    db.execute("""
        INSERT INTO outbox(bot,target,method,args,case_id,send_started,lease,deadline)
        VALUES ('public',101,'sendMessage','{"text":"Несвиж"}',%s,false,%s,now()+interval '1 day'),
               ('public',102,'sendMessage','{"text":"Mir"}',%s,true,%s,now()+interval '1 day')
    """, (first, uuid.uuid4(), second, uuid.uuid4()))
    db.execute("INSERT INTO inbox(bot,seq,event,done) VALUES('job:catalog','fixture-dag-id',%s,true)",
               (Jsonb({"scheduled": False, "result": "verified"}),))


def verify_restored_application(planned):
    with pytest.raises(RuntimeError, match="БД закрыта до сверки"), TestClient(app):
        pass
    cli.main(["recovery", "prepare", "--verified-admin", "owner", "--verified-staff-chat", "700"])
    with store.connect() as db:
        assert db.execute("SELECT login FROM accounts WHERE enabled").fetchall() == [{"login": "owner"}]
        assert db.execute("SELECT count(*) FROM cases").fetchone()["count"] == 2
        assert db.execute("SELECT thread FROM topics ORDER BY thread").fetchall() == [{"thread": 501}, {"thread": 502}]
        assert db.execute("SELECT number FROM bookings").fetchone() == {"number": "test-booking"}
        first, second = db.execute("SELECT id,status,failure_outcome FROM outbox ORDER BY target").fetchall()
        assert first["status"] == ("ready" if planned else "restore_review")
        assert (second["status"], second["failure_outcome"]) == ("restore_review", "unknown")
    with pytest.raises(SystemExit, match="остались задания"):
        cli.main(["recovery", "resume"])
    cli.main(["recovery", "delivery", str(second["id"]), "discard"])
    if not planned:
        cli.main(["recovery", "delivery", str(first["id"]), "retry"])
    cli.main(["recovery", "resume"])
    with TestClient(app) as api:
        route = "/internal/telegram/public"
        telegram = {"Authorization": "Bearer fixture-public"}
        outgoing = api.post(route + "/next", headers=telegram).json()
        assert outgoing["id"] == first["id"] and outgoing["args"] == {"chat_id": 101, "text": "Несвиж"}
        path = f"{route}/{outgoing['id']}"
        ack = {"lease": outgoing["lease"]}
        assert api.post(path + "/begin", headers=telegram, json=ack).json() == {"send": True}
        assert api.post(path + "/ack", headers=telegram, json=ack | {"message_id": 888}).json() == {"sent": True}
        assert api.post(route + "/next", headers=telegram).json() == {}
        airflow = {"Authorization": "Bearer fixture-airflow", "Idempotency-Key": "airflow:catalog/fixture-dag-id"}
        assert api.post("/internal/jobs/catalog", headers=airflow).json() == {"result": "verified"}


ARCHIVE_FAILURES = '''
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
import json
import sys

import archive

cfg = archive.load()
client = archive.s3_client(cfg)
action, ident = sys.argv[1:]
record = archive.read_manifest(client, cfg["bucket"], ident)
if action == "upload":
    operation = "interrupted-upload"
    original = client.upload_file

    def interrupted(filename, bucket, object_key):
        client.put_object(Bucket=bucket, Key=object_key, Body=b"unfinished")
        raise OSError("upload interrupted")

    client.upload_file = interrupted
    try:
        archive.create(client, cfg, operation)
    except OSError:
        pass
    else:
        raise AssertionError("the upload should fail")
    client.upload_file = original
    abandoned = archive.hashlib.sha256(archive.aad(cfg, operation)).hexdigest()
    assert archive.read_manifest(client, cfg["bucket"], abandoned) is None
    assert archive.read_manifest(client, cfg["bucket"], ident) == record
elif action == "damage":
    client.put_object(Bucket=cfg["bucket"], Key=record["object_key"], Body=b"damaged")
else:
    base = datetime.now(UTC)
    archive.datetime = Mock(wraps=datetime)
    archive.datetime.now.return_value = base + timedelta(days=cfg["retention_days"] + 1)
    assert archive.prune(client, cfg) > 0
    assert archive.read_manifest(client, cfg["bucket"], ident) == record
print(json.dumps({"checked": True}))
'''


@pytest.mark.skipif(os.getenv("VIAPOL_RUN_MINIO_TEST") != "1",
                    reason="Requires Docker, built MinIO image, postgres:16, PostgreSQL CLI and the owner backup venvs")
def test_two_databases_restore_from_private_minio(tmp_path, monkeypatch):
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
        return subprocess.run(command, env=env | updates, capture_output=True, text=True, check=False)

    compose = ["docker", "compose", "-p", project, "-f", str(ROOT/"services/minio/compose.yaml"), "-f", str(override)]
    def run(command, **updates):
        result = call(command, **updates)
        assert result.returncode == 0, f"failed: {Path(command[0]).name}, status {result.returncode}"
        return result.stdout.strip()

    moved = ["docker", "compose", "-p", project+"-moved", "-f", str(ROOT/"services/minio/compose.yaml"), "-f", str(moved_network)]
    monkeypatch.setenv("VIAPOL_INSTALLATION_FILE", str(tmp_path / "api-identity.json"))
    monkeypatch.setenv("VIAPOL_PUBLIC_SERVICE_TOKEN", "fixture-public")
    monkeypatch.setenv("VIAPOL_AIRFLOW_SERVICE_TOKEN", "fixture-airflow")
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
            opts = {"PGHOST": "127.0.0.1", "PGPORT": port, "PGUSER": "postgres", "PGPASSWORD": env["TEST_PG_PASSWORD"]}
            sql = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c"]
            run([*sql, "CREATE DATABASE source"], **opts)
            run([*sql, "CREATE DATABASE recovered"], **opts)
            # Keep the password in the child environment.
            owner = {dsn_key: f"host=127.0.0.1 port={port} user=postgres dbname=source",
                     "EMPTY_DB": f"host=127.0.0.1 port={port} user=postgres dbname=recovered",
                     "PGPASSWORD": opts["PGPASSWORD"]}
            if prefix == "VIAPOL":
                with monkeypatch.context() as local:
                    local.setenv("PGPASSWORD", opts["PGPASSWORD"])
                    local.setenv(dsn_key, owner[dsn_key])
                    store.setup()
                    with store.connect() as db:
                        seed_application(db)
                run(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "source", "-c",
                     "CREATE TABLE viapol_installation_pending(id boolean)"], **opts)
            run(["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "source", "-c",
                 f"CREATE TABLE sample(v text); INSERT INTO sample VALUES ('{value}')"], **opts)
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
            result = json.loads(run(restore + (["--planned"] if prefix == "VIAPOL" else []), **owner))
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
            if prefix == "VIAPOL":
                with monkeypatch.context() as local:
                    local.setenv("PGPASSWORD", opts["PGPASSWORD"])
                    local.setenv(dsn_key, owner["EMPTY_DB"])
                    verify_restored_application(planned=True)
            assert json.loads(run([*cli, "prune"], **owner)) == {"removed": 0}
            inspect = [str(interpreter), "-c", ARCHIVE_FAILURES]
            assert json.loads(run([*inspect, "upload", first["archive_id"]], **owner,
                                  PYTHONPATH=str(package))) == {"checked": True}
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
            if "VIAPOL_DATABASE_URL" in owner:
                with monkeypatch.context() as local:
                    local.setenv("PGPASSWORD", opts["PGPASSWORD"])
                    local.setenv("VIAPOL_DATABASE_URL", after)
                    verify_restored_application(planned=False)
                protected = json.loads(run([*cli, "create", "--operation", "before-schema-upgrade:fixture"], **owner))
                package = Path(cli[1]).parent
                inspect = [cli[0], "-c", ARCHIVE_FAILURES]
                assert json.loads(run([*inspect, "expire", protected["archive_id"]], **owner,
                                      PYTHONPATH=str(package))) == {"checked": True}
                run(["createdb", "protected_copy"], **opts)
                protected_target = owner["EMPTY_DB"].replace("dbname=recovered", "dbname=protected_copy")
                run([*cli, "restore", "--archive-id", protected["archive_id"], "--target-env", "EMPTY_DB"],
                    **(owner | {"EMPTY_DB": protected_target}))
                assert run(["psql", "-XAt", "-d", "protected_copy", "-c", "SELECT v FROM sample"], **opts) == value
            else:
                package = Path(cli[1]).parent
                inspect = [cli[0], "-c", ARCHIVE_FAILURES]
                run([*inspect, "damage", archive_id], **owner, PYTHONPATH=str(package))
                run(["createdb", "damaged_copy"], **opts)
                damaged_target = owner["EMPTY_DB"].replace("dbname=recovered", "dbname=damaged_copy")
                assert call([*cli, "restore", "--archive-id", archive_id, "--target-env", "EMPTY_DB"],
                            **(owner | {"EMPTY_DB": damaged_target})).returncode != 0
                assert run(["psql", "-XAt", "-d", "damaged_copy", "-c", "SELECT to_regclass('sample') IS NULL"],
                           **opts) == "t"
    finally:
        try:
            run([*moved, "down", "-v", "--remove-orphans"])
        finally:
            run([*compose, "down", "-v", "--remove-orphans"])
