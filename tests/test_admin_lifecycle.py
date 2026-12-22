import os
import tomllib
import uuid

import pytest
import tomli_w
from fastapi.testclient import TestClient
from psycopg import sql

from services.api.viapol import store
from services.api.viapol.app import app


@pytest.fixture
def panel(monkeypatch):
    dsn = os.environ.get("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("An isolated PostgreSQL test database is required")
    monkeypatch.setenv("VIAPOL_DATABASE_URL", dsn)
    schema = sql.Identifier("admin_test_" + uuid.uuid4().hex)
    with store.connect() as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        with monkeypatch.context() as local:
            local.setenv("PGOPTIONS", "-c search_path=" + schema.as_string())
            with TestClient(app) as client:
                with store.connect() as db:
                    db.execute("INSERT INTO accounts(login,password,role) VALUES ('chief',%s,'super')",
                               (store.password_hash("fixture-chief"),))
                    db.execute("INSERT INTO accounts(login,password,role) VALUES ('operator',%s,'admin')",
                               (store.password_hash("fixture-operator"),))
                yield client
    finally:
        with store.connect() as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


CHIEF = ("chief", "fixture-chief")
OPERATOR = ("operator", "fixture-operator")


def test_browser_session_checks_origin_and_cannot_return_after_reenabling(panel):
    origin = {"Origin": "http://testserver"}
    login = panel.post("/admin/session", headers=origin, json={
        "login": OPERATOR[0], "password": OPERATOR[1],
    })
    assert login.status_code == 200
    assert "httponly" in login.headers["set-cookie"].lower()
    token = login.json()["csrf"]
    assert panel.get("/admin/config").json()["login"] == OPERATOR[0]
    revision = panel.get("/admin/config").json()["revision"]
    preview = {"revision": revision, "patch": {"handoff": {"quoted_wait_minutes": 75}}}
    assert panel.post("/admin/preview", headers=origin, json=preview).status_code == 403
    assert panel.post("/admin/preview", headers={
        "Origin": "http://unrelated.example", "X-CSRF-Token": token,
    }, json=preview).status_code == 403
    assert panel.post("/admin/preview", headers=origin | {
        "X-CSRF-Token": token,
    }, json=preview).status_code == 200

    cookie = login.cookies["viapol_admin"]
    with TestClient(app) as chief:
        account = next(a for a in chief.get("/admin/accounts", auth=CHIEF).json()
                       if a["login"] == OPERATOR[0])
        account_url = f"/admin/accounts/{account['id']}"
        assert chief.patch(account_url, auth=CHIEF, json={"enabled": False}).status_code == 200
        assert chief.patch(account_url, auth=CHIEF, json={"enabled": True}).status_code == 200
    assert panel.get("/admin/config", headers={"Cookie": f"viapol_admin={cookie}"}).status_code == 401
    assert panel.post("/admin/session", headers=origin, json={
        "login": OPERATOR[0], "password": OPERATOR[1],
    }).status_code == 200


def test_browser_login_upgrades_old_hash_and_password_reset_revokes_session(panel, monkeypatch):
    import hashlib

    from services.api.viapol import cli

    salt = bytes.fromhex("0123456789abcdef0123456789abcdef")
    old_hash = hashlib.scrypt(CHIEF[1].encode(), salt=salt, n=16384, r=8, p=1)
    with store.connect() as db:
        db.execute("UPDATE accounts SET password=%s WHERE login=%s",
                   (f"{salt.hex()}.{old_hash.hex()}", CHIEF[0]))

    request = {"login": CHIEF[0], "password": CHIEF[1]}
    origin = {"Origin": "http://testserver"}
    assert panel.post("/admin/session", headers=origin, json=request).status_code == 200
    with store.connect() as db:
        row = db.execute("SELECT password FROM accounts WHERE login=%s", (CHIEF[0],)).fetchone()
        assert row["password"].startswith("$argon2id$")

    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "fixture-recovered")
    cli.configure_superadmin(CHIEF[0])
    assert panel.get("/admin/config").status_code == 401
    assert panel.post("/admin/session", headers=origin, json=request).status_code == 401
    assert panel.post("/admin/session", headers=origin, json=request | {
        "password": "fixture-recovered",
    }).status_code == 200


def test_password_reset_wins_over_inflight_scrypt_login(panel, monkeypatch):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from services.api.viapol import cli

    salt = bytes.fromhex("0123456789abcdef0123456789abcdef")
    legacy = f"{salt.hex()}.{hashlib.scrypt(CHIEF[1].encode(), salt=salt, n=16384, r=8, p=1).hex()}"
    with store.connect() as db:
        db.execute("UPDATE accounts SET password=%s WHERE login=%s", (legacy, CHIEF[0]))
        db.execute("UPDATE accounts SET password=%s, enabled=false WHERE login=%s", (legacy, OPERATOR[0]))

    origin = {"Origin": "http://testserver"}
    assert panel.post("/admin/session", headers=origin, json={
        "login": OPERATOR[0], "password": CHIEF[1],
    }).status_code == 401
    with store.connect() as db:
        assert db.execute("SELECT password FROM accounts WHERE login=%s", (OPERATOR[0],)).fetchone()["password"] == legacy

    verified, continue_login = Event(), Event()
    verify = store.password_ok

    def pause_verified_legacy_password(password, encoded):
        accepted = verify(password, encoded)
        if accepted and encoded == legacy:
            verified.set()
            assert continue_login.wait(10)
        return accepted

    monkeypatch.setattr(store, "password_ok", pause_verified_legacy_password)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "fixture-reset")
    with ThreadPoolExecutor(max_workers=1) as executor:
        login = executor.submit(panel.post, "/admin/session", headers=origin, json={
            "login": CHIEF[0], "password": CHIEF[1],
        })
        try:
            assert verified.wait(10)
            cli.configure_superadmin(CHIEF[0])
        finally:
            continue_login.set()
        assert login.result(timeout=10).status_code == 401
    assert panel.get("/admin/config").status_code == 401
    assert panel.post("/admin/session", headers=origin, json={
        "login": CHIEF[0], "password": "fixture-reset",
    }).status_code == 200


def test_basic_clients_still_work_but_cross_origin_browser_writes_are_rejected(panel):
    revision = panel.get("/admin/config", auth=CHIEF).json()["revision"]
    preview = {"revision": revision, "patch": {"handoff": {"quoted_wait_minutes": 75}}}
    cross_origin = {"Origin": "http://unrelated.example", "Sec-Fetch-Site": "cross-site"}
    assert panel.post("/admin/preview", auth=CHIEF, headers=cross_origin, json=preview).status_code == 403
    assert panel.post("/admin/preview", auth=CHIEF, json=preview).status_code == 200


def test_simultaneous_initialization_creates_only_the_first_superadmin(panel, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, current_thread

    from services.api.viapol import cli

    with store.connect() as db:
        db.execute("DELETE FROM accounts WHERE role='super'")
    ready = Barrier(2, timeout=15)
    needs_superadmin = cli.needs_superadmin

    def both_see_empty():
        empty = needs_superadmin()
        ready.wait()
        return empty

    monkeypatch.setattr(cli, "needs_superadmin", both_see_empty)
    monkeypatch.setattr("builtins.input", lambda _: current_thread().name)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "fixture-first-password")
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="initial-admin") as workers:
        list(workers.map(lambda _: cli.main(["init"]), range(2)))
    with store.connect() as db:
        records = db.execute("SELECT login FROM accounts WHERE role='super'").fetchall()
    assert len(records) == 1
    assert records[0]["login"].startswith("initial-admin")


def test_knowledge_probe_uses_current_settings(panel, monkeypatch):
    from psycopg.types.json import Jsonb

    from services.api.viapol import knowledge

    calls = []

    def search(cfg, query):
        calls.append(query)
        return [{'document_id':'sample','title':'Document','text':'Fragment'}]

    monkeypatch.setattr(knowledge, 'search', search)
    assert panel.post('/admin/knowledge/probe', auth=OPERATOR).json() == {'enabled':False}
    assert calls == []
    with store.connect() as db:
        cfg = store.config(db)
        cfg['knowledge_base'].update(enabled=True, recovery_probe_query='Check sample',
                                     recovery_probe_document_id='sample')
        db.execute('UPDATE settings SET value=%s', (Jsonb(cfg),))
    assert panel.post('/admin/knowledge/probe', auth=OPERATOR).json() == {'enabled':True,'matching_fragments':1}
    assert calls == [{'question':'Check sample'}]


def test_import_preview_requires_password_and_tracks_versions(panel):
    config = panel.get("/admin/config", auth=CHIEF).json()
    assert panel.get("/admin/export", auth=CHIEF).status_code == 200
    text = ('[handoff]\nquoted_wait_minutes = 75\n'
            '[work_calendar.exceptions."2027-01-04"]\nkind = "closed"\nhours = []\n')
    body = {"text": text, "revision": config["revision"], "replace": False}
    pre = panel.post("/admin/preview", auth=CHIEF, json=body)
    assert pre.status_code == 200
    assert all("reason" not in c for c in pre.json()["changes"] if c["action"] != "conflict")
    wrong = dict(body, preview=pre.json()["preview"], password="wrong")
    assert panel.post("/admin/apply", auth=CHIEF, json=wrong).status_code == 403
    body.update(preview=pre.json()["preview"], password=CHIEF[1])
    applied = panel.post("/admin/apply", auth=CHIEF, json=body)
    assert applied.status_code == 200
    history = panel.get("/admin/settings-history", auth=OPERATOR).json()
    assert [v["actor"] for v in history][:2] == ["chief", "system"]
    assert {"handoff.quoted_wait_minutes", "work_calendar.exceptions.2027-01-04.kind"} <= {
        c["key"] for c in history[0]["changes"]
    }
    result = panel.post("/admin/apply", auth=CHIEF, json=body)
    assert result.status_code == 409 and result.json()["detail"]["revision"] == applied.json()["revision"]


def test_admin_reopening_limit_changes_only_new_deadlines_and_survives_restart(panel):
    from datetime import UTC, datetime, timedelta

    from services.api.viapol import routing

    before = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    assert before["values"]["handoff"]["reopened_question_extra_minutes"] == 15
    original = datetime.now(UTC) + timedelta(hours=1)

    def reopen(chat):
        with store.connect() as db:
            case = store.channel_case(db, "telegram", str(chat), "ru")
            transfer = routing.handoff(db, case, {}, "Уточнить детали", reopening={"due_at": original})
            return db.execute("SELECT id,due_at,wait_minutes,revision FROM transfers WHERE id=%s", (transfer,)).fetchone()

    saved = reopen(4081)
    patch = {"handoff": {"reopened_question_extra_minutes": 10}, "staff": {"telegram_ids": [4083]}}
    request = {"revision": before["revision"], "patch": patch}
    preview = panel.post("/admin/preview", auth=CHIEF, json=request).raise_for_status().json()
    assert preview["can_apply"]
    applied = panel.post("/admin/apply", auth=CHIEF, json=request | {
        "preview": preview["preview"], "password": CHIEF[1],
    }).raise_for_status().json()
    with TestClient(app) as restarted:
        exported = tomllib.loads(restarted.get("/admin/export", auth=CHIEF).raise_for_status().text)
        assert exported["handoff"]["reopened_question_extra_minutes"] == 10
        assert exported["staff"]["telegram_ids"] == [4083]
        assert restarted.get("/admin/settings-history", auth=CHIEF).raise_for_status().json()[0]["actor"] == CHIEF[0]
        invalid = {"revision": applied["revision"], "patch": {"handoff": {"reopened_question_extra_minutes": -1}}}
        assert not restarted.post("/admin/preview", auth=CHIEF, json=invalid).raise_for_status().json()["can_apply"]
        assert restarted.get("/admin/config", auth=CHIEF).json()["revision"] == applied["revision"]
    new = reopen(4082)
    assert (saved["due_at"], saved["wait_minutes"], saved["revision"]) == (
        original + timedelta(minutes=15), 15, before["revision"],
    )
    assert (new["due_at"], new["wait_minutes"], new["revision"]) == (
        original + timedelta(minutes=10), 10, applied["revision"],
    )
    with store.connect() as db:
        assert db.execute("SELECT due_at FROM transfers WHERE id=%s", (saved["id"],)).fetchone()["due_at"] == saved["due_at"]


def test_cli_import_reprompts_after_a_panel_change(panel, monkeypatch, tmp_path, capsys):
    from services.api.viapol import cli

    config_url = "/admin/config"
    old = panel.get(config_url, auth=CHIEF).json()
    source = tmp_path / "settings.toml"
    source.write_text("[handoff]\nquoted_wait_minutes = 71\n", encoding="utf-8")
    confirmation_prompts = []

    def reply(prompt):
        if prompt == "Логин: ":
            return CHIEF[0]
        confirmation_prompts.append(prompt)
        if len(confirmation_prompts) > 1:
            return "n"
        body = {"revision": old["revision"], "patch": {"handoff": {"quoted_wait_minutes": 61}}}
        preview = panel.post("/admin/preview", json=body, auth=CHIEF).json()
        assert panel.post("/admin/apply", auth=CHIEF, json={
            **body, "preview": preview["preview"], "password": CHIEF[1],
        }).status_code == 200
        return "y"

    monkeypatch.setattr("builtins.input", reply)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: CHIEF[1])
    cli.main(["config", "import", str(source), "--apply"])
    assert len(confirmation_prompts) == 2
    assert "61 → 71" in capsys.readouterr().out
    current = panel.get(config_url, auth=CHIEF).json()
    assert current["revision"] == old["revision"] + 1
    assert current["values"]["handoff"]["quoted_wait_minutes"] == 61


def test_cli_can_confirm_full_replacement(panel, monkeypatch, tmp_path):
    import tomli_w

    from services.api.viapol import cli

    config = panel.get("/admin/config", auth=CHIEF).json()
    config["values"]["company_facts"].pop("guides")
    source = tmp_path / "settings.toml"
    source.write_text(tomli_w.dumps(config["values"]), encoding="utf-8")
    monkeypatch.setattr("builtins.input", lambda prompt: CHIEF[0] if prompt == "Логин: " else "y")
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: CHIEF[1])

    cli.main(["config", "import", str(source), "--preview", "--replace"])
    assert "guides" in panel.get("/admin/config", auth=CHIEF).json()["values"]["company_facts"]
    cli.main(["config", "import", str(source), "--apply", "--replace"])
    config = panel.get("/admin/config", auth=CHIEF).json()
    assert "guides" not in config["values"]["company_facts"]


def test_personal_roles_restore_and_soft_delete(panel):
    accounts = panel.get("/admin/accounts", auth=CHIEF).json()
    dates = {"created_at", "updated_at", "enabled_at", "disabled_at", "deleted_at"}
    assert all(dates <= account.keys() for account in accounts)
    admin_id = next(a["id"] for a in accounts if a["login"] == OPERATOR[0])
    chief_id = next(a["id"] for a in accounts if a["login"] == CHIEF[0])
    assert panel.get("/admin/accounts", auth=OPERATOR).status_code == 403
    assert panel.patch(f"/admin/accounts/{admin_id}", auth=CHIEF, json={"can_restore": True}).status_code == 200
    current = panel.get("/admin/config", auth=OPERATOR).json()
    assert current["can_restore"] and not current["can_replace"]
    assert panel.delete(f"/admin/accounts/{chief_id}", auth=CHIEF).status_code == 403
    result = panel.delete(f"/admin/accounts/{admin_id}", auth=CHIEF)
    assert result.status_code == 200
    row = result.json()
    assert row["enabled"] and row["deleted"] and row["disabled_at"] == row["deleted_at"]
    assert panel.get("/admin/config", auth=OPERATOR).status_code == 401


def test_superadministrator_recovery_keeps_revoked_access_closed(panel, monkeypatch, capsys):
    from services.api.viapol import cli

    def console(login, first, repeat=None):
        passwords = iter((first, first if repeat is None else repeat))
        monkeypatch.setattr("builtins.input", lambda _: login)
        monkeypatch.setattr(cli.getpass, "getpass", lambda _: next(passwords))
        cli.main(["superadmin"])

    second = ("fixture-second-chief", "fixture-second-pass")
    console(*second)
    rows = panel.get("/admin/accounts", auth=CHIEF).raise_for_status().json()
    peer = next(account for account in rows if account["login"] == second[0])
    person = f"/admin/accounts/{peer['id']}"
    changed = panel.patch(person, auth=CHIEF, json={"display_name": "Второй администратор"}).raise_for_status().json()
    assert changed["login"] == second[0] and changed["display_name"] == "Второй администратор"
    assert all(field in changed for field in ("created_at", "updated_at", "enabled_at", "disabled_at", "deleted_at"))
    assert panel.delete(person, auth=second).status_code == 403

    with pytest.raises(SystemExit, match="Проверьте введённые данные"):
        console(second[0], "fixture-mismatched-a", "fixture-mismatched-b")
    assert panel.get("/admin/config", auth=second).status_code == 200
    working = (second[0], "fixture-changed-pass")
    console(*working)
    assert panel.get("/admin/config", auth=second).status_code == 401
    assert panel.get("/admin/config", auth=working).status_code == 200
    assert panel.get("/admin/config", auth=CHIEF).status_code == 200

    preserved = ("enabled", "deleted", "disabled_at", "deleted_at")
    for deleted in (False, True):
        with TestClient(app) as browser:
            opened = browser.post("/admin/session", headers={"Origin": "http://testserver"}, json={
                "login": working[0], "password": working[1],
            }).raise_for_status()
            assert opened.cookies["viapol_admin"]
            action = (panel.delete(person, auth=CHIEF) if deleted
                      else panel.patch(person, auth=CHIEF, json={"enabled": False}))
            before = action.raise_for_status().json()
            assert browser.get("/admin/config").status_code == 401
        working = (second[0], "fixture-after-deletion" if deleted else "fixture-after-disable")
        console(*working)
        current = next(row for row in panel.get("/admin/accounts", auth=CHIEF).json() if row["id"] == peer["id"])
        assert {key: current[key] for key in preserved} == {key: before[key] for key in preserved}
        assert panel.get("/admin/config", auth=working).status_code == 401
        if not deleted:
            panel.patch(person, auth=CHIEF, json={"enabled": True}).raise_for_status()
            assert panel.get("/admin/config", auth=working).status_code == 200
        else:
            assert current["enabled"] and current["deleted"] and current["disabled_at"] == current["deleted_at"]

    chief_id = next(row["id"] for row in rows if row["login"] == CHIEF[0])
    panel.patch(f"/admin/accounts/{chief_id}", auth=CHIEF, json={"enabled": False}).raise_for_status()
    emergency = ("fixture-new-chief", "fixture-emergency-pass")
    console(*emergency)
    assert panel.get("/admin/config", auth=emergency).status_code == 200
    accounts = panel.get("/admin/accounts", auth=emergency).raise_for_status().json()
    assert not next(row for row in accounts if row["id"] == chief_id)["enabled"]
    assert next(row for row in accounts if row["id"] == peer["id"])["deleted"]
    log = capsys.readouterr()
    visible = str(accounts) + panel.get("/admin/export", auth=emergency).text + log.out + log.err
    with store.connect() as db:
        assert all(row["password"] not in visible for row in db.execute("SELECT password FROM accounts"))
    assert all(credential[1] not in visible for credential in (CHIEF, second, working, emergency))


def test_full_import_permission_is_personal_and_checked_again_on_confirmation(panel):
    other = ("fixture-other-admin", "fixture-other-pass")
    second = panel.post("/admin/accounts", auth=CHIEF, json={"login": other[0], "password": other[1]})
    assert not second.raise_for_status().json()["can_replace"]
    first_id = next(row["id"] for row in panel.get("/admin/accounts", auth=CHIEF).json() if row["login"] == OPERATOR[0])
    account_path = f"/admin/accounts/{first_id}"
    assert panel.patch(account_path, auth=OPERATOR, json={"can_replace": True}).status_code == 403
    panel.patch(account_path, auth=CHIEF, json={"can_replace": True}).raise_for_status()

    config = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    exported = tomllib.loads(panel.get("/admin/export", auth=CHIEF).raise_for_status().text)
    original_wait = exported["handoff"]["quoted_wait_minutes"]
    exported["handoff"]["quoted_wait_minutes"] = original_wait + 1
    payload = {"revision": config["revision"], "text": tomli_w.dumps(exported), "replace": True}

    with TestClient(app) as browser:
        origin = {"Origin": "http://testserver"}
        session = browser.post("/admin/session", headers=origin, json={
            "login": OPERATOR[0], "password": OPERATOR[1],
        }).raise_for_status().json()
        headers = origin | {"X-CSRF-Token": session["csrf"]}
        granted = browser.post("/admin/preview", headers=headers, json=payload).raise_for_status().json()
        denied = panel.post("/admin/preview", auth=other, json=payload).raise_for_status().json()
        assert granted["can_apply"] and not denied["can_apply"]
        assert "preview" not in denied
        assert panel.post("/admin/apply", auth=other, json=payload | {
            "preview": granted["preview"], "password": other[1],
        }).status_code == 403
        assert browser.post("/admin/apply", headers=headers, json=payload | {
            "preview": granted["preview"], "password": OPERATOR[1],
        }).raise_for_status().json()["changed"]
        applied_revision = panel.get("/admin/config", auth=CHIEF).json()["revision"]
        exported["handoff"]["quoted_wait_minutes"] = original_wait
        reverted_payload = payload | {"revision": applied_revision, "text": tomli_w.dumps(exported)}
        granted = browser.post("/admin/preview", headers=headers, json=reverted_payload).raise_for_status().json()
        assert granted["can_apply"]
        panel.patch(account_path, auth=CHIEF, json={"can_replace": False}).raise_for_status()
        assert browser.post("/admin/apply", headers=headers, json=reverted_payload | {
            "preview": granted["preview"], "password": OPERATOR[1],
        }).status_code == 403
    after = panel.get("/admin/config", auth=CHIEF).raise_for_status().json()
    assert after["revision"] == applied_revision
    assert tomllib.loads(panel.get("/admin/export", auth=CHIEF).text)["handoff"]["quoted_wait_minutes"] == original_wait + 1


def test_setting_history_restore_uses_personal_permissions_and_keeps_staff(panel):
    from psycopg.types.json import Jsonb

    def config(auth=CHIEF):
        return panel.get("/admin/config", auth=auth).json()

    def compare(payload, auth=CHIEF):
        response = panel.post("/admin/preview", auth=auth, json=payload)
        assert response.status_code == 200
        return response.json()

    def apply(payload, preview, auth=CHIEF):
        return panel.post("/admin/apply", auth=auth, json={
            **payload, "revision": preview["revision"], "preview": preview["preview"], "password": auth[1],
        })

    old = config()
    payload = {"revision": old["revision"], "patch": {"handoff": {"quoted_wait_minutes": 45},
                                                      "staff": {"telegram_ids": [101]}}}
    assert apply(payload, compare(payload)).status_code == 200
    restore = {"revision": config()["revision"], "restore_revision": old["revision"]}
    assert not compare(restore, OPERATOR)["can_apply"]

    row = next(a for a in panel.get("/admin/accounts", auth=CHIEF).json() if a["role"] == "admin")
    url = f"/admin/accounts/{row['id']}"
    assert panel.patch(url, auth=CHIEF, json={"can_restore": True}).status_code == 200
    pending = compare(restore, OPERATOR)
    assert pending["can_apply"]
    assert panel.patch(url, auth=CHIEF, json={"can_restore": False}).status_code == 200
    assert apply(restore, pending, OPERATOR).status_code == 403
    assert panel.patch(url, auth=CHIEF, json={"can_restore": True}).status_code == 200
    assert apply(restore, compare(restore, OPERATOR), OPERATOR).status_code == 200
    saved = config()["values"]
    assert saved["handoff"]["quoted_wait_minutes"] == old["values"]["handoff"]["quoted_wait_minutes"]
    assert saved["staff"]["telegram_ids"] == [101]
    history = panel.get("/admin/settings-history", auth=OPERATOR).json()
    assert history[0]["restored_from"] == old["revision"]

    # A full import can intentionally omit a row and a later restart keeps this deletion.
    saved["company_facts"].pop("guides")
    payload = {"revision": config()["revision"], "replace": True, "patch": saved}
    pre = compare(payload)
    assert pre["can_apply"]
    assert any(c["key"].startswith("company_facts.guides.") and c["action"] == "delete" for c in pre["changes"])
    assert apply(payload, pre).status_code == 200
    store.setup()
    assert "guides" not in config()["values"]["company_facts"]

    # A legacy configuration can contain an operator-supplied secret. Public output is clean.
    saved = config()["values"]
    saved["models"]["primary"]["api_key"] = "synthetic-private-fixture"
    with store.connect() as db:
        db.execute("UPDATE settings SET value=%s,revision=revision+1 WHERE id", (Jsonb(saved),))
    for route in ("config", "export", "settings-history"):
        assert "synthetic-private-fixture" not in panel.get("/admin/" + route, auth=CHIEF).text
    blocked = compare({"revision": config()["revision"], "text": '[models.primary]\napi_key="changed-private"'})
    assert not blocked["can_apply"]
    assert "synthetic-private-fixture" not in str(blocked)
    assert "changed-private" not in str(blocked)


def test_airflow_active_run_is_reused_then_same_click_replays(panel, monkeypatch):
    from services.api.viapol import admin

    calls = []
    live = [True]

    def request(method, path, body=None, conflict_ok=False, *, missing_ok=False):
        calls.append((method, path))
        if method == "POST":
            return {"dag_run_id": body["dag_run_id"], "state": "queued"}
        if "?state=" in path:
            return {"dag_runs": [{"dag_run_id": "scheduled-17", "state": "running"}]} if live[0] else {"dag_runs": []}
        if path.endswith("/scheduled-17"):
            return {"dag_run_id": "scheduled-17", "state": "running" if live[0] else "success"}
        if "/manual__viapol_" in path:
            return None if missing_ok else {"dag_run_id": path.rsplit("/", 1)[-1], "state": "running"}
        raise AssertionError((method, path))

    monkeypatch.setattr(admin, "airflow_request", request)
    route = "/admin/jobs/viapol_catalog"
    key = {"Idempotency-Key": "first-click"}
    first = panel.post(route, headers=key, auth=OPERATOR)
    assert first.status_code == 200 and first.json()["dag_run_id"] == "scheduled-17"
    live[0] = False
    second = panel.post(route, headers=key, auth=OPERATOR)
    assert second.status_code == 200 and second.json()["dag_run_id"] == "scheduled-17"
    assert not any(call[0] == "POST" for call in calls)
    new = panel.post(route, auth=OPERATOR, headers={"Idempotency-Key": "another-click"})
    assert new.status_code == 200 and new.json()["dag_run_id"].startswith("manual__viapol_")


def test_airflow_panel_keeps_last_confirmed_status_after_failure(panel, monkeypatch):
    from fastapi import HTTPException

    from services.api.viapol import admin

    online = True
    observations = {"catalog": (False, "running"), "programs": (True, "success"),
                    "retention": (False, "failed"), "inactivity": (False, None)}

    def airflow(method, path):
        if not online:
            raise HTTPException(503, "Airflow недоступен")
        if path.startswith("dags?"):
            return {"dags": [{"dag_id": f"viapol_{job}", "is_paused": paused}
                             for job, (paused, _) in observations.items()], "total_entries": len(observations)}
        job = path.split("/")[1].removeprefix("viapol_")
        state = observations[job][1]
        return {"dag_runs": [{"dag_run_id": f"scheduled-{job}", "state": state}] if state else []}

    monkeypatch.setattr(admin, "airflow_request", airflow)
    for account in (OPERATOR, CHIEF):
        first = panel.get("/admin/jobs", auth=account).raise_for_status().json()
        assert {row["name"].removeprefix("viapol_"): (row["paused"], row["latest"]) for row in first} == observations
        assert not any(row["unavailable"] for row in first)
    online = False
    failed = panel.get("/admin/jobs", auth=OPERATOR).raise_for_status().json()
    assert failed == [job | {"unavailable": True} for job in first]


@pytest.mark.parametrize("width", [390, 1440])
def test_admin_import_browser_round_trip(panel, width):
    executable = os.environ.get("VIAPOL_TEST_CHROMIUM")
    if not executable:
        pytest.skip("Set VIAPOL_TEST_CHROMIUM to the local Chromium executable")
    from playwright.sync_api import expect, sync_playwright

    current = tomllib.loads(panel.get("/admin/export", auth=CHIEF).raise_for_status().text)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable)
        page = browser.new_page(viewport={"width": width, "height": 740})
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))

        def serve(route):
            panel.cookies.clear()
            response = panel.request(route.request.method, route.request.url,
                                     content=route.request.post_data_buffer,
                                     headers=route.request.all_headers())
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("http://testserver/**", serve)
        page.goto("http://testserver/admin/")
        page.get_by_role("textbox", name="Логин").fill(CHIEF[0])
        page.get_by_label("Пароль", exact=True).fill(CHIEF[1])
        page.get_by_role("button", name="Войти").click()

        selection = page.get_by_text("Подбор поездок", exact=True)
        expect(selection).to_be_visible()
        selection.click()
        expect(page.get_by_text("Сочетания экскурсий", exact=True)).to_have_count(0)
        recommended = page.get_by_role("spinbutton", name="Максимальное число вариантов в подборке")
        expect(recommended).to_be_visible()
        expect(recommended).to_have_value(str(current["itinerary"]["recommended_options"]))
        for label, key in (
            ("Лимит вызовов MCP на реплику", "dialogue_mcp_calls"),
            ("Лимит обращений к диалоговой модели", "dialogue_model_calls"),
            ("Одновременные чтения для одной реплики", "dialogue_parallel_reads"),
            ("Повторы предложения без новых данных", "dialogue_repeats"),
            ("Исправления одного шага", "dialogue_repairs"),
        ):
            control = page.get_by_role("spinbutton", name=label)
            expect(control).to_be_visible()
            expect(control).to_have_value(str(current["itinerary"][key]))
        page.get_by_text("Время обработки реплики и ожидания внешних сервисов", exact=True).click()
        for label, key in (
            ("Общий срок обработки реплики", "dialogue_turn_seconds"),
            ("Срок получения данных в пределах реплики", "dialogue_data_seconds"),
            ("Резерв на сохранение ответа", "dialogue_save_seconds"),
            ("Обновление статуса", "dialogue_progress_seconds"),
            ("Сообщение об этапе проверки", "dialogue_detail_seconds"),
            ("Сообщение о продолжении проверки", "dialogue_wait_seconds"),
            ("Приоритет завершения ответа", "dialogue_finish_seconds"),
            ("Основная модель", "llm_primary_seconds"),
            ("Резервная модель", "llm_fallback_seconds"),
            ("Проверка одного фрагмента контроллером", "llm_privacy_controller_seconds"),
            ("Чтение одной страницы каталога", "viapol_website_seconds"),
        ):
            control = page.get_by_role("spinbutton", name=label)
            expect(control).to_be_visible()
            expect(control).to_have_value(str(current["timeouts"][key]))
        page.get_by_text("Модели", exact=True).click()
        for role, key, label in (
            ("primary", "name", "Имя основной модели"),
            ("primary", "url", "URL основного провайдера"),
            ("fallback", "name", "Имя резервной модели"),
            ("fallback", "url", "URL резервного провайдера"),
            ("controller", "name", "Имя контроллера приватности"),
        ):
            expect(page.get_by_role("textbox", name=label)).to_have_value(current["models"][role][key])
        page.get_by_text("Генерация ответов моделей", exact=True).click()
        for label, key in (
            ("Лимит токенов контроллера", "controller_max_tokens"),
            ("Лимит токенов разбора намерений", "intent_max_tokens"),
            ("Лимит токенов смысловой проверки", "semantic_max_tokens"),
            ("Лимит токенов ответа или перевода", "reply_max_tokens"),
        ):
            expect(page.get_by_role("spinbutton", name=label)).to_have_value(str(current["generation"][key]))
        effort = page.get_by_role("textbox", name="Уровень рассуждений при смысловой проверке")
        expect(effort).to_have_value(current["generation"]["semantic_effort"])
        for role, label in (("primary", "основная модель"), ("fallback", "резервная модель"),
                            ("controller", "контроллер приватности")):
            setting = page.get_by_role("textbox", name=f"OpenAI · {label}")
            expect(setting).to_have_value(current["generation"][f"openai_{role}_effort"])
        page.get_by_text("Доставка и соединения", exact=True).click()
        caption = page.get_by_role("spinbutton", name="Максимальная длина подписи к фото в Telegram")
        expect(caption).to_be_visible()
        expect(caption).to_have_value(str(current["transport"]["photo_caption_characters"]))
        hint = caption.locator("..").locator("small")
        expect(hint).to_be_visible()
        expect(hint).to_have_text(
            "При превышении лимита бот отправляет фото с краткой подписью, затем полный текст."
            " · символы · transport.photo_caption_characters"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        from services.api.viapol.admin_settings import leaves

        expected = {".".join(path): value for path, value in leaves(current)
                    if path[0] not in {"work_calendar", "company_facts"}}
        observed = page.locator("#content details label").evaluate_all("""labels => Object.fromEntries(labels.map(label => {
          const input = label.querySelector('input');
          const hint = label.querySelector('small').textContent;
          const value = input.type === 'checkbox' ? input.checked : input.type === 'number' ? input.valueAsNumber :
            hint.includes('список JSON') ? JSON.parse(input.value) : input.value;
          return [hint.split(' · ').at(-1), value];
        }))""")
        assert observed == expected
        assert "itinerary.minimum_connection_minutes" not in expected and "timeouts.exchange_rates_seconds" not in expected
        for name, value in (("Лимит обращений к диалоговой модели", 12),
                            ("Лимит вызовов MCP на реплику", 8), ("Одновременные чтения для одной реплики", 3),
                            ("Исправления одного шага", 2), ("Повторы предложения без новых данных", 0)):
            page.get_by_role("spinbutton", name=name).fill(str(value))
        section = page.locator("details").filter(has=selection)
        section.get_by_role("button", name="Сравнить изменения").click()
        dialog = page.get_by_role("dialog", name="Сравнение настроек")
        for key in ("dialogue_model_calls", "dialogue_repairs", "dialogue_repeats",
                    "dialogue_mcp_calls", "dialogue_parallel_reads"):
            expect(dialog.get_by_text(f"itinerary.{key}")).to_be_visible()
        dialog.get_by_label("Подтвердите пароль").fill(CHIEF[1])
        dialog.get_by_role("button", name="Применить").click()
        expect(page.get_by_role("status").filter(has_text="Сохранена версия")).to_be_visible()
        with store.connect() as db:
            values = store.config(db)["itinerary"]
            assert (values["dialogue_mcp_calls"], values["dialogue_parallel_reads"]) == (8, 3)
            assert (values["dialogue_model_calls"], values["dialogue_repairs"], values["dialogue_repeats"]) == (12, 2, 0)
        handoff = page.get_by_text("Передача сотруднику", exact=True)
        handoff.click()
        phone = page.get_by_role("checkbox", name="Передавать при наличии телефона туриста")
        login = page.get_by_role("checkbox", name="Передавать при наличии Telegram-логина туриста")
        expect(phone).to_be_checked()
        expect(login).to_be_checked()
        phone.uncheck()
        page.get_by_role("spinbutton", name="Ожидание ответа туриста").fill("5")
        page.locator("details").filter(has=handoff).get_by_role("button", name="Сравнить изменения").click()
        expect(dialog.get_by_text("handoff.inactivity_allow_phone")).to_be_visible()
        expect(dialog.get_by_text("handoff.tourist_inactivity_minutes")).to_be_visible()
        dialog.get_by_label("Подтвердите пароль").fill(CHIEF[1])
        dialog.get_by_role("button", name="Применить").click()
        expect(dialog).not_to_be_visible()
        with store.connect() as db:
            policy = store.config(db)["handoff"]
            assert policy["tourist_inactivity_minutes"] == 5
            assert not policy["inactivity_allow_phone"] and policy["inactivity_allow_telegram_username"]
        page.get_by_role("button", name="Рабочий график").click()
        expect(page.get_by_label("Часовой пояс", exact=False)).to_have_value(current["work_calendar"]["timezone"])
        expect(page.get_by_label("Проверка сотрудников до открытия", exact=False)).to_have_value(
            str(current["work_calendar"]["staff_check_lead_minutes"])
        )
        page.get_by_role("button", name="Факты и преимущества").click()
        expect(page.get_by_text("Добавить факт", exact=True)).to_be_visible()

        page.get_by_role("button", name="Импорт и экспорт").click()
        page.get_by_role("textbox", name="Текст файла для импорта").fill(
            "[handoff]\nquoted_wait_minutes = 52\n"
        )
        page.get_by_role("button", name="Сравнить с базой").click()
        preview = page.get_by_role("dialog", name="Сравнение настроек")
        expect(preview.get_by_text("handoff.quoted_wait_minutes")).to_be_visible()
        expect(preview.get_by_text("52", exact=True)).to_be_visible()
        preview.get_by_label("Подтвердите пароль").fill(CHIEF[1])
        preview.get_by_role("button", name="Применить").click()
        expect(page.get_by_role("status").filter(has_text="Сохранена версия")).to_be_visible()
        page.get_by_role("button", name="История версий").click()
        versions = page.locator("summary").filter(has_text="chief")
        expect(versions).to_have_count(3)
        for index in range(3):
            expect(versions.nth(index)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="Диагностика ИИ-помощника").click(timeout=3000)
        expect(page.get_by_text("Нет реплик по выбранным условиям")).to_be_visible()
        page.get_by_label("Этап обработки").select_option("semantic")
        page.get_by_role("combobox", name="Модель", exact=True).select_option("gpt-6.3-astra", timeout=4000)
        with page.expect_response(lambda res: "/admin/diagnostics?" in res.url and "stage=semantic" in res.url
                                  and "model=gpt-6.3-astra" in res.url and res.ok):
            page.get_by_role("button", name="Показать показатели").click()
        from psycopg.types.json import Jsonb

        from tests.test_diagnostic_statistics import sample

        with store.connect() as db:
            case_id = store.channel_case(db, "telegram", "1201", "ru")["id"]
            db.execute("INSERT INTO inbox(bot,seq,event,case_id,done) VALUES ('public','1201',%s,%s,true)",
                       (Jsonb({"diagnostics": sample()[0].model_dump()}), case_id))
        page.get_by_label("Этап обработки").select_option("intent")
        page.get_by_role("button", name="Показать показатели").click()
        expect(page.get_by_text("Тайм-аут — 1", exact=True)).to_be_visible()
        expect(page.get_by_text("0 % (0 из 1)", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(page.locator("#content a")).to_have_count(0)
        page.get_by_role("button", name="Выйти").click()
        expect(page.get_by_role("heading", name="Вход в панель")).to_be_visible()
        assert not page_errors
        browser.close()


def test_retention_removes_expired_case_without_archiving_statistics(panel):
    from psycopg.types.json import Jsonb

    from services.api.viapol.delivery import expire_cases

    with store.connect() as db:
        case = db.execute("""
            INSERT INTO cases(lang,last_tourist,state,admin_delivered_at)
            VALUES ('ru', now()-interval '400 days', %s, now()) RETURNING id
        """, (Jsonb({"phone": "synthetic-contact"}),)).fetchone()["id"]
        db.execute("""
            INSERT INTO transfers(id,case_id,requested,opened,due_at,answered,outcome,revision)
            VALUES (%s,%s,'private-message',now()-interval '400 days',now(),now(),'text',1)
        """, (uuid.uuid4(), case))
        revisions = db.execute("SELECT revision FROM setting_versions ORDER BY revision").fetchall()
    assert panel.get("/admin/reports/cases", auth=OPERATOR).status_code == 404
    assert panel.post(f"/admin/cases/{case}/review", auth=OPERATOR, json={"reason": "late"}).status_code == 404
    assert panel.get(f"/admin/cases/{case}", auth=OPERATOR).status_code == 404
    with store.connect() as db:
        assert expire_cases(db, store.config(db)) == 1
        assert not db.execute("SELECT 1 FROM transfers WHERE case_id=%s", (case,)).fetchone()
        assert not db.execute("SELECT to_regclass('monthly_case_totals') AS archive").fetchone()["archive"]
        assert db.execute("SELECT revision FROM setting_versions ORDER BY revision").fetchall() == revisions


def test_disabled_linked_administrator_loses_telegram_rights(panel, monkeypatch):
    from psycopg.types.json import Jsonb

    from services.api.viapol import staff_access

    chat = 9003
    account = next(r for r in panel.get("/admin/accounts", auth=CHIEF).json() if r["role"] == "admin")
    person = "/admin/accounts/" + str(account["id"])
    assert panel.patch(person, auth=CHIEF, json={"telegram_chat": chat}).status_code == 200
    with store.connect() as db:
        cfg = store.config(db)
        assert chat in staff_access.administrator_chats(db, cfg)
        assert db.execute("SELECT chat FROM staff WHERE chat=%s", (chat,)).fetchone()
        case = db.execute("INSERT INTO cases(lang,mode) VALUES ('ru','waiting') RETURNING id").fetchone()["id"]
        db.execute("INSERT INTO topics(staff_id,case_id,thread) VALUES (%s,%s,77)", (chat, case))
        cfg["team"]["administrator_telegram_ids"] = [chat]
        db.execute("UPDATE settings SET value=%s,revision=revision+1 WHERE id", (Jsonb(cfg),))
    monkeypatch.setenv("VIAPOL_STAFF_SERVICE_TOKEN", "fixture-telegram-service")

    def add(seq, text):
        return panel.post("/internal/telegram/staff/updates", json={
            "update_id": seq,
            "message": {"chat": {"type": "private", "id": chat}, "from": {"id": chat},
                        "message_thread_id": 77, "text": text},
        }, headers={"Authorization": "Bearer fixture-telegram-service"})

    assert add(1, "/take 0").status_code == 200
    assert add(2, "Комментарий действующего администратора").status_code == 200
    assert panel.patch(person, auth=CHIEF, json={"enabled": False}).status_code == 200
    assert add(3, "Комментарий отключённого администратора").status_code == 200
    with store.connect() as db:
        assert chat not in staff_access.administrator_chats(db, store.config(db))
        rows = db.execute("SELECT body FROM messages WHERE case_id=%s AND public AND author='admin'", (case,)).fetchall()
        assert len(rows) == 1 and "действующего" in rows[0]["body"]
