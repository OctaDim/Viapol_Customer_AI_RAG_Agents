"""Start the real Compose infrastructure from a clean isolated workspace copy."""
import asyncio
import base64
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from ipaddress import ip_network
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from viapol_mcp.protocol import Peer, discover, session

from tests.test_mcp_domain import serve
from tests.test_telegram_processes import (
    ROOT,
    TOKENS,
    Providers,
    free_port,
    test_providers,
)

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


def unused_subnets(count):
    identifiers = subprocess.check_output(["docker", "network", "ls", "--quiet"], text=True).splitlines()
    used = []
    for network in json.loads(subprocess.check_output(["docker", "network", "inspect", *identifiers])):
        for item in network.get("IPAM", {}).get("Config") or []:
            if item.get("Subnet"):
                used.append(ip_network(item["Subnet"]))
    candidates = ip_network("172.30.224.0/19").subnets(new_prefix=24)
    free = [candidate for candidate in candidates
            if not any(candidate.version == existing.version and candidate.overlaps(existing) for existing in used)]
    if len(free) < count:
        raise AssertionError(f"The fixture requires {count} unused subnets, found {len(free)}")
    return free[:count]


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
            VALUES ('ru',now()-interval '75 minutes','{"phone":"+375 00 000 00 00","pending_clarification":{"question":"Какие даты удобны?"}}',now()-interval '10 minutes') RETURNING id
        """).fetchone()[0]
        db.execute("""
            INSERT INTO messages(case_id,author,body,primary_answer,created_at)
            VALUES (%s,'ai','Какие даты удобны?',true,now()-interval '70 minutes')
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


def apply_settings(client, api, admin, patch):
    revision = client.get(api + "/admin/config", auth=admin).raise_for_status().json()["revision"]
    body = {"revision": revision, "patch": patch}
    preview = client.post(api + "/admin/preview", auth=admin, json=body).raise_for_status().json()
    result = client.post(api + "/admin/apply", auth=admin, json=body | {
        "preview": preview["preview"], "password": admin[1],
    }).raise_for_status().json()
    assert result["changed"]


def write_service_env(folder, values):
    config = folder / ".env"
    config.write_text("".join(f"{key}={json.dumps(str(value))}\n" for key, value in values.items()))
    config.chmod(0o600)


async def list_mcp_tools(peer):
    async with asyncio.timeout(8), session(peer, 5) as client:
        return {tool.name for tool in await discover(client)}


def verify_airflow_statuses(root, env, client, api, airflow, owner, headers, metadata_dsn):
    suffixes = {"empty": None, "running": "running", "failed": "failed", "paused": "success"}
    samples = {f"viapol_fixture_{suffix}": value for suffix, value in suffixes.items()}
    for name, state in samples.items():
        dag = f"{airflow}/api/v2/dags/{name}"
        expect_ready(client, dag, headers=headers)
        if state is None:
            continue
        run = client.post(dag + "/dagRuns", headers=headers,
                          json={"dag_run_id": "manual__status-fixture", "logical_date": None}).raise_for_status().json()
        assert run["state"] == "queued"
        with psycopg.connect(metadata_dsn) as db:
            db.execute("UPDATE dag_run SET state=%s,start_date=now(),end_date=CASE WHEN %s='running' THEN NULL ELSE now() END "
                       "WHERE dag_id=%s AND run_id=%s", (state, state, name, run["dag_run_id"]))

    operator = ("fixture-status-operator", "fixture-status-password")
    client.post(api + "/admin/accounts", auth=owner, json={"login": operator[0], "password": operator[1]}).raise_for_status()
    for auth in (owner, operator):
        jobs = client.get(api + "/admin/jobs", auth=auth).raise_for_status().json()
        assert {job["name"]: job["latest"] for job in jobs if job["name"] in samples} == samples
        assert all(job["paused"] for job in jobs if job["name"] in samples)
    executable = os.getenv("VIAPOL_TEST_CHROMIUM")
    if executable:
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as playwright, playwright.chromium.launch(executable_path=executable) as browser:
            for login, password in (owner, operator):
                with browser.new_context() as context:
                    page = context.new_page()
                    page.goto(api + "/admin/")
                    page.get_by_role("textbox", name="Логин").fill(login)
                    page.get_by_label("Пароль", exact=True).fill(password)
                    page.get_by_role("button", name="Войти").click()
                    page.get_by_role("button", name="Задания Airflow").click()
                    for suffix, text in {"empty": "Ещё не запускалось", "running": "Выполняется", "failed": "С ошибкой",
                                         "paused": "Расписание приостановлено · Выполнено"}.items():
                        item = page.get_by_role("heading", name=f"viapol_fixture_{suffix}").locator("..")
                        expect(item).to_contain_text(text, timeout=25000)
                    with page.expect_popup() as popup:
                        page.get_by_role("link", name="Открыть Airflow").click()
                    expect(popup.value).to_have_title(re.compile("airflow", re.IGNORECASE))
    subprocess.run(["docker", "compose", "stop", "api"], cwd=root / "services/airflow", env=env, check=True, timeout=50)
    try:
        jobs = client.get(api + "/admin/jobs", auth=operator).raise_for_status().json()
        assert jobs and all(job["unavailable"] for job in jobs)
    finally:
        subprocess.run(["docker", "compose", "start", "api"], cwd=root / "services/airflow", env=env, check=True, timeout=50)
        expect_ready(client, airflow + "/api/v2/monitor/health")


def verify_airflow_metadata_move(root, tag, env, environments, ports, client, api, admin, run_id, backup,
                                 after_move=None):
    """Move a stopped Airflow owner to a second database, address and Compose project."""
    source = root / "services/airflow"
    target = shutil.copytree(source, root / "moved-airflow", ignore=shutil.ignore_patterns(".env", "compose.override.yaml"))
    db_target = target / "metadata-db"
    database_port = free_port()
    airflow_port = free_port()
    assert len({*ports.values(), database_port, airflow_port}) == len(ports) + 2
    source_db = environments["airflow/metadata-db"]
    password = source_db["AIRFLOW_DB_PASSWORD"]
    target_db = source_db | {"AIRFLOW_DB_PORT": database_port, "COMPOSE_PROJECT_NAME": tag + "-moved-db"}
    for path, subnet in zip((db_target, target), unused_subnets(2), strict=True):
        (path / "compose.override.yaml").write_text(f"networks:\n  default:\n    ipam:\n      config:\n        - subnet: {subnet}\n")
    with (target / "compose.override.yaml").open("a") as override:
        override.write(f"  metadata:\n    external: true\n    name: {tag}-moved-db_default\nservices:\n")
        for service in ("init", "api", "parser", "scheduler"):
            override.write(f"  {service}:\n    networks: [default, metadata]\n")

    def dsn(port):
        return f"host=127.0.0.1 port={port} dbname=airflow user=airflow password={password}"

    target_airflow = environments["airflow"] | {
        "COMPOSE_PROJECT_NAME": tag + "-moved-airflow", "AIRFLOW_PORT": airflow_port,
        "AIRFLOW_DB_HOST": "metadata-db", "AIRFLOW_DB_PORT": 5432,
        "AIRFLOW_BACKUP_DATABASE_URL": environments["airflow"]["AIRFLOW_BACKUP_DATABASE_URL"].replace(
            f"@host.docker.internal:{ports['metadata']}/", "@metadata-db:5432/"),
    }
    write_service_env(db_target, target_db)
    write_service_env(target, target_airflow)
    archive_env = env | {key: value for key, value in environments["airflow"].items()
                         if key.startswith("AIRFLOW_BACKUP_")}
    archive_env.update({f"AIRFLOW_BACKUP_{key.upper()}": str(backup[key])
                        for key in ("bucket", "installation", "retention_days")})
    archive_env.update(AIRFLOW_BACKUP_ENDPOINT=f"http://127.0.0.1:{ports['minio']}",
                       AIRFLOW_BACKUP_DATABASE_URL=dsn(ports["metadata"]), MOVED_AIRFLOW_DB=dsn(database_port))
    home = ROOT / "services/airflow/backup"
    archive = [str(home / ".venv/bin/python"), str(home / "archive.py")]
    try:
        subprocess.run(["docker", "compose", "stop", "api", "parser", "scheduler"], cwd=source, env=env,
                       check=True, timeout=60)
        with psycopg.connect(dsn(ports["metadata"])) as db:
            installation = db.execute("SELECT installation_id FROM viapol_airflow_installation").fetchone()[0]
            previous = db.execute("SELECT id, state, start_date, end_date FROM dag_run WHERE run_id=%s AND dag_id=%s",
                                  (run_id, "viapol_catalog")).fetchone()
            assert previous and previous[1] == "success" and previous[2] and previous[3]
        snapshot = subprocess.check_output([*archive, "create", "--operation", "frozen-metadata-move"],
                                           env=archive_env, timeout=90)
        archive_id = json.loads(snapshot)["archive_id"]
        subprocess.run(["./run"], cwd=db_target, env=env, check=True, timeout=60)
        subprocess.run([*archive, "restore", "--archive-id", archive_id, "--target-env", "MOVED_AIRFLOW_DB"],
                       env=archive_env, check=True, timeout=90)
        with psycopg.connect(dsn(database_port)) as db:
            assert db.execute("SELECT id, state, start_date, end_date FROM dag_run WHERE run_id=%s AND dag_id=%s",
                              (run_id, "viapol_catalog")).fetchone() == previous
        subprocess.run(["./run", "adopt-metadata", str(installation)], cwd=target, env=env, check=True, timeout=120)
        subprocess.run(["./run"], cwd=target, env=env, check=True, timeout=240)
        new_airflow = f"http://127.0.0.1:{airflow_port}"
        apply_settings(client, api, admin, {"airflow": {"url": new_airflow}})
        assert all(not job["unavailable"] and job["airflow_url"] == new_airflow
                   for job in client.get(api + "/admin/jobs", auth=admin).raise_for_status().json())
        new_token = client.post(new_airflow + "/auth/token", json={"username": "viapol", "password": password})
        headers = {"Authorization": "Bearer " + new_token.raise_for_status().json()["access_token"]}
        runs = new_airflow + "/api/v2/dags/viapol_catalog/dagRuns"
        assert client.get(f"{runs}/{run_id}", headers=headers).raise_for_status().json()["state"] == "success"
        operator = ("fixture-operator", secrets.token_urlsafe(24))
        client.post(api + "/admin/accounts", auth=admin, json={"login": operator[0], "password": operator[1]}).raise_for_status()
        assert client.get(api + "/admin/accounts", auth=operator).status_code == 403
        assert {job["name"] for job in client.get(api + "/admin/jobs", auth=operator).raise_for_status().json()} >= {"viapol_catalog"}
        trigger = api + "/admin/jobs/viapol_catalog"
        operation = {"Idempotency-Key": "catalog-after-metadata-move"}
        dag = new_airflow + "/api/v2/dags/viapol_catalog"
        client.patch(dag, headers=headers, json={"is_paused": True}).raise_for_status()
        expect_ready(client, runs + "?state=queued&state=running", headers=headers,
                     predicate=lambda data: not data["dag_runs"])
        created = []

        async def drop_create_response(request):
            forward = {name: request.headers[name] for name in ("authorization", "content-type")
                       if name in request.headers}
            async with httpx.AsyncClient(base_url=new_airflow, timeout=15, trust_env=False) as upstream:
                reply = await upstream.request(request.method, request.url.path, params=request.query_params,
                                               headers=forward, content=await request.body())
            if request.method == "POST" and request.url.path.endswith("/dagRuns") and reply.is_success:
                created.append(reply.json()["dag_run_id"])
                return Response(status_code=503)
            return Response(reply.content, reply.status_code, media_type="application/json")

        proxy = Starlette(routes=[Route("/{path:path}", drop_create_response, methods=["GET", "POST"])])
        with serve(proxy) as proxy_url:
            apply_settings(client, api, admin, {"airflow": {"url": proxy_url}})
            lost = client.post(trigger, auth=operator, headers=operation)
            assert lost.status_code == 503 and len(created) == 1
            new_id = client.post(trigger, auth=operator, headers=operation).raise_for_status().json()["dag_run_id"]
            assert created == [new_id] and new_id != run_id
            assert client.post(trigger, auth=operator, headers=operation).raise_for_status().json()["dag_run_id"] == new_id
            apply_settings(client, api, admin, {"airflow": {"url": new_airflow}})
        client.patch(dag, headers=headers, json={"is_paused": False}).raise_for_status()
        completed = expect_ready(client, f"{runs}/{new_id}", headers=headers,
                                 predicate=lambda data: data["state"] in {"success", "failed"})
        assert completed["state"] == "success"
        assert client.post(trigger, auth=operator, headers=operation).raise_for_status().json()["state"] == "success"
        if after_move:
            after_move()
    finally:
        for folder in (target, db_target):
            subprocess.run(["docker", "compose", "down", "--volumes", "--remove-orphans"], cwd=folder, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=60)


@contextmanager
def move_compose_volume(root, component, service, volume, variables, port_key, port, env):
    source = root / "services" / component
    target = root / f"moved-{component}"
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".env", "compose.override.yaml"))
    project = variables["COMPOSE_PROJECT_NAME"]
    subnet = unused_subnets(1)[0]
    (target / "compose.override.yaml").write_text(f"""networks:
  default:
    ipam:
      config:
        - subnet: {subnet}
volumes:
  {volume}:
    external: true
    name: {project}_{volume}
""")
    write_service_env(target, variables | {"COMPOSE_PROJECT_NAME": project + "-moved", port_key: port})
    subprocess.run(["docker", "compose", "stop", service], cwd=source, env=env, check=True, timeout=45)
    try:
        yield target
    finally:
        subprocess.run(["docker", "compose", "down", "--remove-orphans"], cwd=target, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=60)


def verify_relocated_stack(root, env, environments, ports, client, admin, state, dsn, tag, run_id, backup):
    def address(name):
        return f"http://127.0.0.1:{ports[name]}"

    def new_port(name):
        port = free_port()
        while port in ports.values():
            port = free_port()
        ports[name] = port
        return port

    def patch_env(service, **changes):
        environments[service].update(changes)
        write_service_env(root / "services" / service, environments[service])

    def compose(*args, folder=root):
        subprocess.run(["docker", "compose", *args], cwd=folder, env=env, check=True, timeout=180)

    def recreate(*services):
        compose("up", "-d", "--no-build", "--force-recreate", *services)
        expect_ready(client, address("api") + "/health")
        if "api" in services:
            for level, required in (("mcp_domain", {"read_catalog", "read_program"}),
                                    ("mcp_sources", {"read_schedule", "read_program"})):
                end = time.monotonic() + 75
                while True:
                    token_key = "VIAPOL_MCP_DOMAIN_TOKEN" if level == "mcp_domain" else "VIAPOL_MCP_SOURCE_TOKEN"
                    peer = Peer(address(level) + "/mcp", environments["api"][token_key])
                    try:
                        available = asyncio.run(list_mcp_tools(peer))
                    except (ExceptionGroup, ValueError, TimeoutError):
                        available = set()
                    if required <= available:
                        break
                    assert time.monotonic() < end, f"MCP {level} after isolated relocation"
                    time.sleep(1)

    chats = (131, 132)
    topics = {}
    for chat in chats:
        state.push("public", chat, f"Подберите Несвиж, нас 2 {state.day}")
        state.wait_for("public", chat, lambda msg: "Вот подходящие выезды" in msg["text"])
        with psycopg.connect(dsn) as db:
            case = db.execute("SELECT case_id FROM channels WHERE kind='telegram' AND identity=%s", (str(chat),)).fetchone()[0]
        state.push("public", chat, "/staff")
        summary = state.wait_for("staff", 700, lambda msg, case=case: msg["text"].startswith("Просьба:")
                                 and f"№{case} ·" in msg["text"])[0]
        topic = summary["message_thread_id"]
        take = next(button["callback_data"] for row in summary["reply_markup"]["inline_keyboard"]
                    for button in row if button["callback_data"].startswith("/take "))
        state.push("staff", 700, topic=topic, callback=take)
        state.wait_for("staff", 700, lambda msg, topic=topic: msg.get("message_thread_id") == topic
                       and msg["text"].startswith("Вы ведёте этот диалог."))
        topics[chat] = topic
    assert len(set(topics.values())) == 2

    def identities():
        with psycopg.connect(dsn) as db:
            return db.execute("""SELECT c.id,c.origin_identity,t.thread FROM cases c JOIN topics t ON c.id=t.case_id
                WHERE c.origin_channel='telegram' AND c.origin_identity=ANY(%s) AND t.staff_id=700 ORDER BY c.id""",
                              ([str(chat) for chat in chats],)).fetchall()

    original = identities()
    assert len(original) == 2

    def await_receipts():
        # Seeing the message at the fake Telegram endpoint precedes its API
        # receipt. A planned cutover must not interrupt that acknowledgement.
        end = time.monotonic() + 40
        with psycopg.connect(dsn, autocommit=True) as db:
            while db.execute("""
                SELECT 1 FROM outbox WHERE status='ready' AND case_id=ANY(%s) LIMIT 1
            """, ([case for case, _, _ in original],)).fetchone():
                assert time.monotonic() < end, "Pending delivery before planned relocation"
                time.sleep(0.1)

    def after_step(step, since):
        assert identities() == original
        response = client.post(address("api") + "/internal/jobs/catalog", headers={
            "Authorization": "Bearer " + environments["airflow"]["VIAPOL_AIRFLOW_SERVICE_TOKEN"],
            "Idempotency-Key": "acceptance-cutover:" + step,
        }).raise_for_status().json()["result"]
        assert response["status"] == "verified" and response["departures"]
        for chat, topic in topics.items():
            question = f"Сверка обращения {chat} после {step}"
            answer = f"Сотрудник подтвердил обращение {chat} после {step}"
            state.push("public", chat, question)
            forwarded = state.wait_for("staff", 700, lambda m, question=question: question in m["text"])
            assert [msg["message_thread_id"] for msg in forwarded] == [topic]
            state.push("staff", 700, answer, topic=topic)
            assert len(state.wait_for("public", chat, lambda m, answer=answer: answer in m["text"])) == 1
            assert not any(answer in msg.get("text", "") for role, _, msg in state.sent
                           if role == "public" and msg.get("chat_id") in chats and msg.get("chat_id") != chat)
        await_receipts()
        print(f"Acceptance cutover {step}: two conversations, {time.monotonic() - since:.1f} s", flush=True)

    await_receipts()
    with ExitStack() as moved:
        when = time.monotonic()
        compose("stop", "api", "mcp_domain")
        db_port = new_port("db")
        target = moved.enter_context(move_compose_volume(root, "database", "db", "data", environments["database"],
                                                         "VIAPOL_DB_PORT", db_port, env))
        compose("up", "-d", "--wait", "db", folder=target)
        dsn = make_conninfo(dsn, port=db_port)
        patch_env("api", VIAPOL_DATABASE_URL=dsn)
        recreate("api", "mcp_domain")
        after_step("PostgreSQL", when)

        when = time.monotonic()
        minio_port = new_port("minio")
        target = moved.enter_context(move_compose_volume(root, "minio", "minio", "objects", environments["minio"] | {
            "VIAPOL_MINIO_BIND": "0.0.0.0",
        },
                                                         "VIAPOL_MINIO_PORT", minio_port, env))
        backup_job = address("api") + "/internal/jobs/backup-application"
        headers = {"Authorization": "Bearer " + environments["airflow"]["VIAPOL_AIRFLOW_SERVICE_TOKEN"]}
        failure = client.post(backup_job, headers=headers | {"Idempotency-Key": "acceptance:minio-down"}, timeout=60)
        assert not failure.is_success
        after_step("MinIO-unavailable", when)
        compose("up", "-d", "--no-build", "minio", folder=target)
        end = time.monotonic() + 40
        while True:
            try:
                if client.get(address("minio") + "/minio/health/ready", timeout=2).is_success:
                    break
            except httpx.RequestError:
                pass
            assert time.monotonic() < end, "MinIO did not open its relocated endpoint"
            time.sleep(1)
        apply_settings(client, address("api"), admin, {"backup": {
            "application": {"endpoint": address("minio")},
            "metadata": {"endpoint": f"http://host.docker.internal:{minio_port}"},
        }})
        created = client.post(backup_job, headers=headers | {"Idempotency-Key": "acceptance:minio-moved"}, timeout=90)
        assert created.raise_for_status().json()["result"]["archive_id"]
        after_step("MinIO", when)

        for service, prefix in (("mcp_sources", "SOURCE"), ("mcp_domain", "DOMAIN")):
            when = time.monotonic()
            port = new_port(service)
            patch_env("api", **{f"VIAPOL_MCP_{prefix}_URL": address(service) + "/mcp"})
            patch_env("mcp_sources" if prefix == "SOURCE" else "api", **{f"VIAPOL_MCP_{prefix}_PORT": port})
            services = ("mcp_sources", "mcp_domain", "api") if prefix == "SOURCE" else ("mcp_domain", "api")
            recreate(*services)
            after_step(service, when)

        when = time.monotonic()
        patch_env("api", VIAPOL_API_PORT=new_port("api"))
        for peer in ("public_bot", "staff_bot", "pwa", "widget"):
            patch_env(peer, VIAPOL_API_URL=address("api"))
        environments["airflow"]["VIAPOL_API_URL"] = f"http://host.docker.internal:{ports['api']}"
        recreate("api", "public_bot", "staff_bot", "pwa", "widget")
        after_step("API", when)

        for service in ("public_bot", "staff_bot", "pwa", "widget"):
            when = time.monotonic()
            if service in ("pwa", "widget"):
                patch_env(service, PORT=new_port(service))
                apply_settings(client, address("api"), admin, {"web": {"origins": [address("pwa"), address("widget")]}})
            recreate(service)
            if service in ("pwa", "widget"):
                assert expect_ready(client, address(service) + "/runtime.json")["api"] == address("api")
                assert client.get(address(service) + "/").raise_for_status().text
            after_step(service, when)

        when = time.monotonic()
        verify_airflow_metadata_move(root, tag, env, environments, ports, client, address("api"), admin, run_id, backup,
                                     after_move=lambda: after_step("Airflow", when))
        compose("stop", "api", "mcp_domain")


def test_full_stack_up_and_repeat_use_the_same_installation(tmp_path):
    state = Providers()
    root = tmp_path / "stack"
    isolated_copy(root)
    (root / "services/airflow/dags/acceptance_status_fixture.py").write_text('''import pendulum
from airflow.sdk import DAG, task

for suffix in ("empty", "running", "failed", "paused"):
    with DAG(f"viapol_fixture_{suffix}", schedule=None, start_date=pendulum.datetime(2026, 1, 1),
             is_paused_upon_creation=True) as workflow:
        @task
        def noop():
            return None
        noop()
    globals()[workflow.dag_id] = workflow
''')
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
    subnets = unused_subnets(len(docker_projects))
    for index, (folder, subnet) in enumerate(zip(docker_projects, subnets, strict=True)):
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
            # Relocation can interrupt the interval between claiming an edit
            # and starting it. Allow lease recovery within the 40 s assertion.
            "transport": {"telegram_url": provider, "delivery_concurrency": 2, "assignment_wait_seconds": 1,
                          "request_timeout_seconds": 5, "lease_seconds": 8},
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

        def up(first=False, expected=0):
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
            assert process.returncode == expected, log[-12000:]
            return log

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
                metadata = f"host=127.0.0.1 port={ports['metadata']} dbname=airflow user=airflow password={password}"
                verify_airflow_statuses(root, env, client, api, airflow, admin, auth_headers, metadata)
                original = environments["public_bot"]
                invalid_token = "900000:fixture-invalid-bot"
                write_service_env(root / "services/public_bot", original | {"VIAPOL_PUBLIC_BOT_TOKEN": invalid_token})
                try:
                    report = up(expected=10)
                    assert "Telegram · доступен с ограничениями" in report
                    assert invalid_token not in report
                    for web in ("pwa", "widget"):
                        assert client.get(addresses[web] + "/").raise_for_status().status_code == 200
                        session = client.post(api + "/v1/sessions", json={"lang": "ru", "channel": web}).raise_for_status().json()
                        browser_headers = {"Authorization": "Bearer " + session["token"]}
                        client.post(api + "/v1/messages", headers=browser_headers, json={
                            "text": f"Запрос после закрытия процесса запуска {web}", "lang": "ru", "case": session["case"],
                            "operation": secrets.token_hex(16),
                        }).raise_for_status()
                        with client.stream("GET", api + "/v1/events", headers=browser_headers,
                                           params={"case": session["case"]}, timeout=20) as stream:
                            stream.raise_for_status()
                            limit = time.monotonic() + 30
                            for line in stream.iter_lines():
                                if line.startswith("data: ") and '"author": "ai"' in line:
                                    break
                                assert time.monotonic() < limit, f"No SSE answer for {web} with one bot unavailable"
                            else:
                                pytest.fail(f"No SSE answer for {web} with one bot unavailable")
                    print("Acceptance invalid bot is named:", any("public_bot" in line or "Туристический бот" in line
                                                                    for line in report.splitlines() if "не пройдена" in line))
                finally:
                    write_service_env(root / "services/public_bot", original)
                    subprocess.run(["docker", "compose", "up", "-d", "--no-build", "public_bot"], cwd=root, env=env,
                                   check=True, timeout=90)
                verify_relocated_stack(root, env, environments, ports, client, admin, state, dsn, tag,
                                       finished_runs["viapol_catalog"], settings["backup"]["metadata"])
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
