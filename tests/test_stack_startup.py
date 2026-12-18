"""Start the real Compose infrastructure from a clean isolated workspace copy."""
import base64
import json
from ipaddress import ip_network
import os
import secrets
import shutil
import signal
import subprocess
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest

from tests.test_telegram_processes import Providers, ROOT, TOKENS, free_port, test_providers

pytestmark = pytest.mark.skipif(
    os.environ.get("VIAPOL_RUN_STACK_TEST") != "1",
    reason="Requires Docker, uv, PostgreSQL tools, and ports for an isolated full stack",
)


def expect_ready(client, url, *, headers=None, predicate=lambda data: bool(data), seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            response = client.get(url, headers=headers)
            if response.is_success:
                data = response.json()
                if predicate(data):
                    return data
        except (httpx.RequestError, ValueError):
            pass
        time.sleep(1)
    raise AssertionError(f"Endpoint did not become ready: {url}")


def unused_subnets():
    identifiers = subprocess.check_output(["docker", "network", "ls", "--quiet"], text=True).splitlines()
    used = []
    for network in json.loads(subprocess.check_output(["docker", "network", "inspect", *identifiers])):
        for item in network.get("IPAM", {}).get("Config") or []:
            if item.get("Subnet"):
                used.append(ip_network(item["Subnet"]))
    candidates = ip_network("172.30.240.0/20").subnets(new_prefix=24)
    free = [candidate for candidate in candidates
            if not any(candidate.version == existing.version and candidate.overlaps(existing) for existing in used)]
    if len(free) < 4:
        raise AssertionError("Four unused subnets are required for the fixture")
    return free[:4]


def isolated_copy(root):
    root.mkdir()
    shutil.copyfile(ROOT / "viapol", root / "viapol")
    shutil.copyfile(ROOT / "compose.yaml", root / "compose.yaml")
    shutil.copyfile(ROOT / ".dockerignore", root / ".dockerignore")
    shutil.copytree(ROOT / "packages/viapol_mcp", root / "packages/viapol_mcp",
                    ignore=shutil.ignore_patterns(".venv", "__pycache__"))
    (root / "viapol").chmod(0o755)
    for name in ("api", "mcp_sources", "public_bot", "staff_bot", "pwa", "widget", "database", "airflow", "minio"):
        shutil.copytree(
            ROOT / "services" / name, root / "services" / name,
            ignore=shutil.ignore_patterns(".venv", "__pycache__", ".git", ".env", "local",
                                          "*.local.toml", "compose.override.yaml"),
        )


def verify_airflow_resume(directory, env, dsn):
    command = ["docker", "compose"]
    subprocess.run([*command, "stop", "scheduler"], cwd=directory, env=env, check=True, timeout=45)
    with psycopg.connect(dsn) as db:
        db.execute("""
            UPDATE settings SET value=jsonb_set(jsonb_set(value,'{scheduler,retention_local_time}',to_jsonb('00:00'::text)),
                                                   '{catalog,programs_refresh_local_time}',to_jsonb('00:00'::text))
        """)
        jobs = ("catalog", "programs", "retention", "inactivity")
        for job in jobs:
            db.execute("""
                INSERT INTO job_ticks VALUES(%s,now()-interval '2 days')
                ON CONFLICT(name) DO UPDATE SET finished=excluded.finished
            """, (job,))
        expired = db.execute("""
            INSERT INTO cases(lang,last_tourist) VALUES ('ru',now()-interval '181 days') RETURNING id
        """).fetchone()[0]
        waiting = db.execute("""
            INSERT INTO cases(lang,last_tourist,state,inactivity_due_at)
            VALUES ('ru',now()-interval '75 minutes','{"phone":"fixture"}',now()-interval '10 minutes') RETURNING id
        """).fetchone()[0]
        db.execute("""
            INSERT INTO messages(case_id,author,body,primary_answer,created_at)
            VALUES (%s,'ai','Первый ответ',true,now()-interval '70 minutes')
        """, (waiting,))
        resumed_after = db.execute("SELECT clock_timestamp()").fetchone()[0]
    subprocess.run([*command, "start", "scheduler"], cwd=directory, env=env, check=True, timeout=45)
    end = time.monotonic() + 180
    with psycopg.connect(dsn, autocommit=True) as db:
        while time.monotonic() < end:
            completed = db.execute("""
                SELECT count(*) FROM job_ticks WHERE name=ANY(%s) AND finished>%s
            """, (list(jobs), resumed_after)).fetchone()[0]
            if completed == len(jobs):
                break
            time.sleep(1)
        else:
            pytest.fail("Airflow did not resume every due maintenance job")
        assert db.execute("SELECT count(*) FROM cases WHERE id=%s", (expired,)).fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM transfers WHERE case_id=%s", (waiting,)).fetchone() == (1,)
        assert db.execute("""
            SELECT count(*) FROM inbox WHERE bot='job:programs' AND created_at>%s
                AND event->'result' ? 'fresh' AND event->'result' ? 'cached'
        """, (resumed_after,)).fetchone() == (1,)


def test_full_stack_up_and_repeat_use_the_same_installation(tmp_path):
    state = Providers()
    root = tmp_path / "stack"
    isolated_copy(root)
    tag = "viapol-test-" + secrets.token_hex(4)
    ports = {}
    for name in ("api", "mcp_domain", "mcp_sources", "pwa", "widget", "db", "metadata", "airflow", "minio"):
        port = free_port()
        while port in ports.values():
            port = free_port()
        ports[name] = port
    addresses = {name: f"http://127.0.0.1:{port}" for name, port in ports.items()}
    password = secrets.token_hex(20)
    dsn = f"host=127.0.0.1 port={ports['db']} dbname=viapol user=viapol password={password}"
    environments = {
        "database": {"VIAPOL_DB_PASSWORD": password, "VIAPOL_DB_PORT": ports["db"]},
        "airflow/metadata-db": {"AIRFLOW_DB_PASSWORD": password, "AIRFLOW_DB_PORT": ports["metadata"]},
        "minio": {"MINIO_ROOT_USER": "fixture-root", "MINIO_ROOT_PASSWORD": password,
                  "VIAPOL_MINIO_PORT": ports["minio"]},
        "airflow": {"AIRFLOW_DB_PASSWORD": password, "AIRFLOW_DB_PORT": ports["metadata"],
                    "AIRFLOW_PORT": ports["airflow"], "AIRFLOW_JWT_SECRET": secrets.token_hex(32),
                    "AIRFLOW_FERNET_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
                    "AIRFLOW_BACKUP_DATABASE_URL": "postgresql://airflow:" + password +
                    f"@host.docker.internal:{ports['metadata']}/airflow",
                    "VIAPOL_API_URL": f"http://host.docker.internal:{ports['api']}"},
        "api": {"VIAPOL_DATABASE_URL": dsn, "VIAPOL_API_PORT": ports["api"],
                "VIAPOL_MCP_DOMAIN_PORT": ports["mcp_domain"],
                "VIAPOL_MCP_DOMAIN_URL": addresses["mcp_domain"] + "/mcp",
                "VIAPOL_MCP_SOURCE_URL": addresses["mcp_sources"] + "/mcp",
                "VIAPOL_MCP_DOMAIN_TOKEN": secrets.token_hex(32),
                "VIAPOL_MCP_SOURCE_TOKEN": secrets.token_hex(32)},
        "mcp_sources": {"VIAPOL_MCP_SOURCE_PORT": ports["mcp_sources"]},
        "public_bot": {"VIAPOL_API_URL": addresses["api"], "VIAPOL_PUBLIC_BOT_TOKEN": TOKENS["public"]},
        "staff_bot": {"VIAPOL_API_URL": addresses["api"], "VIAPOL_STAFF_BOT_TOKEN": TOKENS["staff"]},
        "pwa": {"VIAPOL_API_URL": addresses["api"], "PORT": ports["pwa"]},
        "widget": {"VIAPOL_API_URL": addresses["api"], "PORT": ports["widget"]},
    }
    environments["minio"].update({
        "VIAPOL_BACKUP_ACCESS_KEY": "fixture-app",
        "VIAPOL_BACKUP_SECRET_KEY": secrets.token_hex(20),
        "AIRFLOW_BACKUP_ACCESS_KEY": "fixture-metadata",
        "AIRFLOW_BACKUP_SECRET_KEY": secrets.token_hex(20),
    })
    for folder, owner in (("api", "VIAPOL"), ("airflow", "AIRFLOW")):
        for kind in ("ACCESS_KEY", "SECRET_KEY"):
            name = f"{owner}_BACKUP_{kind}"
            environments[folder][name] = environments["minio"][name]
        environments[folder][f"{owner}_BACKUP_ENCRYPTION_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
    for role in ("PUBLIC", "STAFF", "AIRFLOW"):
        name = f"VIAPOL_{role}_SERVICE_TOKEN"
        environments["api"][name] = environments[role.lower() if role == "AIRFLOW" else role.lower() + "_bot"][name] = secrets.token_hex(32)
    environments["api"]["VIAPOL_AIRFLOW_PASSWORD"] = environments["airflow"]["VIAPOL_AIRFLOW_PASSWORD"] = password
    environments["mcp_sources"]["VIAPOL_MCP_SOURCE_TOKEN"] = environments["api"]["VIAPOL_MCP_SOURCE_TOKEN"]
    docker_projects = ("database", "airflow/metadata-db", "minio", "airflow")
    for index, (folder, subnet) in enumerate(zip(docker_projects, unused_subnets(), strict=True)):
        environments[folder]["COMPOSE_PROJECT_NAME"] = f"{tag}-{index}"
        (root / "services" / folder / "compose.override.yaml").write_text(
            f"networks:\n  default:\n    ipam:\n      config:\n        - subnet: {subnet}\n"
        )
    for key, folder in (("VIAPOL_AIRFLOW_IMAGE", "airflow"), ("VIAPOL_MINIO_IMAGE", "minio")):
        if os.environ.get(key):
            environments[folder][key] = os.environ[key]
    # The application Compose project reaches the host-local fake providers.
    with test_providers(state) as provider:
        environments["mcp_sources"]["VIAPOL_MCP_CATALOG_LOOPBACK_ORIGIN"] = provider
        today = datetime.now(ZoneInfo("Europe/Minsk")).date()
        local = root / "services/api/config/local"
        local.mkdir()
        settings = {
            "staff": {"telegram_ids": [700]},
            "source": {kind: provider + "/schedule" for kind in ("excursions", "tours", "seasonal")},
            "models": {"primary": {"name": "primary", "url": provider + "/v1"},
                       "controller": {"name": "controller"}},
            "transport": {"telegram_url": provider, "delivery_concurrency": 2, "assignment_wait_seconds": 1},
            "web": {"origins": [addresses["pwa"], addresses["widget"]]},
            "airflow": {"url": addresses["airflow"]},
            "work_calendar": {"exceptions": {
                (today + timedelta(days=offset)).isoformat(): {"hours": ["00:00-23:59"]}
                for offset in (-1, 0, 1)
            }},
            "backup": {
                "application": {"endpoint": addresses["minio"]},
                "metadata": {"endpoint": f"http://host.docker.internal:{ports['minio']}"},
            },
        }
        import tomllib
        import tomli_w
        source = root / "services/api/config/defaults/backup.toml"
        defaults = tomllib.loads(source.read_text())["backup"]
        for owner, original in defaults.items():
            settings["backup"][owner] = original | settings["backup"][owner]
        (local / "test.toml").write_text(tomli_w.dumps(settings))
        environments["api"]["VIAPOL_LLM_PRIMARY_KEY"] = "fixture-provider-key"
        for folder, values in environments.items():
            if folder in ("api", "public_bot", "staff_bot"):
                cache = os.getenv("VIAPOL_TEST_" + ("API" if folder == "api" else "BOT") + "_UV_CACHE")
                if cache:
                    values["UV_CACHE_DIR"] = cache
            local_env = root / "services" / folder / ".env"
            local_env.write_text("".join(f"{key}={json.dumps(str(value))}\n" for key, value in values.items()))
            local_env.chmod(0o600)
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("VIAPOL_", "AIRFLOW_", "MINIO_", "PG", "COMPOSE_", "OPENAI_",
                                   "LANGSMITH_", "LANGCHAIN_", "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV"))
        }
        env.update({
            "VIAPOL_APP_PROJECT": tag + "-application",
            "VIAPOL_API_HEALTH_URL": addresses["api"] + "/health",
            "VIAPOL_PWA_HEALTH_URL": addresses["pwa"] + "/runtime.json",
            "VIAPOL_WIDGET_HEALTH_URL": addresses["widget"] + "/runtime.json",
            "VIAPOL_AIRFLOW_HEALTH_URL": addresses["airflow"],
            "VIAPOL_STARTUP_ATTEMPTS": "100",
        })
        processes = []

        def up(first=False):
            process = subprocess.Popen(
                ["./viapol", "up"], cwd=root, env=env, start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            processes.append(process)
            log, _ = process.communicate(
                f"demo-owner\n{password}\n{password}\n" if first else "", timeout=600
            )
            tainted_values = {
                str(value) for group in environments.values() for key, value in group.items()
                if any(part in key for part in ("PASSWORD", "TOKEN", "SECRET", "_KEY", "DATABASE_URL"))
            }
            for value in sorted(tainted_values, key=len, reverse=True):
                log = log.replace(value, "[fixture value]")
            assert process.returncode == 0, log[-12000:]

        try:
            up(first=True)
            running = subprocess.check_output(
                ["docker", "compose", "ps", "--services", "--status", "running"], cwd=root, env=env, text=True,
            ).splitlines()
            assert set(running) == {"api", "mcp_domain", "mcp_sources", "public_bot", "staff_bot", "pwa", "widget"}
            api = addresses["api"]
            airflow = addresses["airflow"]
            with httpx.Client(timeout=15, trust_env=False) as client:
                assert expect_ready(client, api + "/health")["status"] == "ok"
                assert expect_ready(client, addresses["pwa"] + "/runtime.json")["api"] == api
                widget = expect_ready(client, addresses["widget"] + "/runtime.json")
                assert "widget" in widget.values()
                token = client.post(airflow + "/auth/token",
                                    json={"username": "viapol", "password": password}).raise_for_status().json()["access_token"]
                auth_headers = {"Authorization": "Bearer " + token}
                catalog = "/api/v2/dags/viapol_catalog"
                expect_ready(client, airflow + catalog, headers=auth_headers)
                expect_ready(client, airflow + "/api/v2/dags/viapol_backup_application", headers=auth_headers)
                expect_ready(client, airflow + "/api/v2/dags/viapol_backup_metadata", headers=auth_headers)
                admin = ("demo-owner", password)
                jobs = client.get(api + "/admin/jobs", auth=admin).raise_for_status().json()
                assert not any(job["unavailable"] for job in jobs)
                assert {"viapol_catalog", "viapol_backup_application", "viapol_backup_metadata"}.issubset(
                    {job["name"] for job in jobs}
                )
                finished_runs = {}
                for job in ("viapol_catalog", "viapol_backup_application", "viapol_backup_metadata"):
                    trigger = api + "/admin/jobs/" + job
                    key = {"Idempotency-Key": "stack-" + job}
                    claimed = client.post(trigger, auth=admin, headers=key).raise_for_status().json()
                    duplicate = client.post(trigger, auth=admin, headers=key).raise_for_status().json()
                    run_id = claimed["dag_run_id"]
                    assert duplicate["dag_run_id"] == run_id
                    completed = expect_ready(
                        client, f"{airflow}/api/v2/dags/{job}/dagRuns/{run_id}",
                        headers=auth_headers, predicate=lambda result: result["state"] in ("success", "failed"),
                    )
                    assert completed["state"] == "success", (job, completed["state"])
                    finished_runs[job] = run_id
                with psycopg.connect(dsn) as db:
                    assert db.execute("SELECT count(*) FROM snapshots").fetchone() == (1,)
                state.push("public", 101, "Подберите поездку")
                state.push("public", 102, "Help me choose a tour")
                state.wait_for("public", 101, lambda message: "человек" in message["text"])
                state.wait_for("public", 102, lambda message: "people" in message["text"])
                state.push("staff", 700, "/start")
                welcome = state.wait_for("staff", 700, lambda msg: "Добро пожаловать" in msg["text"])[0]
                ready = welcome["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                state.push("staff", 700, callback=ready)
                state.wait_for("staff", 700, lambda msg: msg["text"] == "Вы на работе и можете принимать обращения")
                state.push("public", 101, "/staff")
                summary = state.wait_for("staff", 700, lambda msg: msg["text"].startswith("Просьба:"))[0]
                thread = summary["message_thread_id"]
                take = next(button["callback_data"] for row in summary["reply_markup"]["inline_keyboard"]
                            for button in row if button["callback_data"].startswith("/take "))
                state.push("staff", 700, topic=thread, callback=take)
                state.wait_for("staff", 700, lambda msg: msg.get("message_thread_id") == thread
                               and msg["text"].startswith("Вы ведёте этот диалог."))
                state.push("staff", 700, "/phone", topic=thread)
                state.wait_for("public", 101, lambda msg: msg["text"] == "Переведено в звонок.")
                with psycopg.connect(dsn) as db:
                    assert db.execute("""
                        SELECT c.owner,t.outcome,i.event ? 'staff_handoff_receipt',
                            EXISTS (SELECT 1 FROM deliveries d WHERE d.transfer=t.id)
                        FROM transfers t JOIN cases c ON c.id=t.case_id JOIN inbox i ON i.case_id=c.id
                        WHERE i.work_text='/staff'
                    """).fetchall() == [(700, "phone", True, True)]
                    password_before = db.execute("SELECT password FROM accounts WHERE login='demo-owner'").fetchone()
                up()
                with psycopg.connect(dsn) as db:
                    assert db.execute("SELECT password FROM accounts WHERE login='demo-owner'").fetchone() == password_before
                    assert db.execute("SELECT count(*) FROM accounts").fetchone() == (1,)
                for job, run_id in finished_runs.items():
                    completed = expect_ready(client, f"{airflow}/api/v2/dags/{job}/dagRuns/{run_id}", headers=auth_headers)
                    assert completed["state"] == "success"
                verify_airflow_resume(root / "services/airflow", env, dsn)
        finally:
            for process in processes:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            subprocess.run(
                ["docker", "compose", "down", "--remove-orphans"], cwd=root, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=False,
            )
            for folder in reversed(docker_projects):
                subprocess.run(
                    ["docker", "compose", "down", "--volumes", "--remove-orphans"],
                    cwd=root / "services" / folder, env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=60, check=False,
                )
