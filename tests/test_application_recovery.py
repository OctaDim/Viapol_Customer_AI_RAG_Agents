"""An old application snapshot remains offline until privileges and queues are reconciled."""
import asyncio
import os
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from services.api.viapol import cli, domain_mcp, ingress, routing, store
from services.api.viapol.app import claim_command
from tests.test_mcp_domain import serve
from tests.test_telegram_isolation import client as client  # noqa: PLC0414


def test_old_snapshot_stays_offline_until_reconciliation(monkeypatch):
    dsn = os.environ.get("VIAPOL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Provide an isolated VIAPOL_TEST_DATABASE_URL")

    database = "recovery_" + uuid4().hex
    quoted = sql.Identifier(database)
    with psycopg.connect(dsn, autocommit=True) as host:
        host.execute(sql.SQL("CREATE DATABASE {}").format(quoted))
        try:
            monkeypatch.setenv("VIAPOL_DATABASE_URL", make_conninfo(dsn, dbname=database))
            store.setup()
            with store.connect() as db:
                db.execute("""
                    INSERT INTO accounts(login,password,role,telegram_chat)
                    VALUES ('owner','test-hash','super',701),('old-admin','test-hash','admin',702)
                """)
                db.execute("""
                    INSERT INTO admin_sessions(token_hash,account_id,expires_at)
                    SELECT 'test-session',id,now()+interval '1 hour' FROM accounts WHERE login='owner'
                """)
                cfg = store.config(db)
                cfg["staff"]["telegram_ids"] = [703, 704]
                cfg["team"]["administrator_telegram_ids"] = [702]
                db.execute("UPDATE settings SET value=%s", (Jsonb(cfg),))
                store.sync_staff(db, cfg)
                db.execute("INSERT INTO web_sessions VALUES('old-web','pwa')")
                expired = db.execute("""
                    INSERT INTO cases(lang,last_tourist) VALUES('ru',now()-interval '400 days') RETURNING id
                """).fetchone()["id"]
                case = db.execute("INSERT INTO cases(lang) VALUES('ru') RETURNING id").fetchone()["id"]
                delivery = db.execute("""
                    INSERT INTO outbox(bot,target,method,args,case_id,send_started)
                    VALUES ('public',700,'sendMessage','{}',%s,true) RETURNING id
                """, (case,)).fetchone()["id"]
                tourist = store.channel_case(db, "telegram", "800", "ru")
                note = store.message(db, tourist["id"], "ai", "Карточка экскурсии")
                card_command = routing.queue(db, "public", 800, "sendMessage", {
                    "text": "Карточка экскурсии", "published_card": {"key": "fixture-excursion"},
                }, tourist["id"], selection_version=tourist["selection_version"], public_message=note)
                db.execute("UPDATE outbox SET send_started=true WHERE id=%s", (card_command,))
                other = store.channel_case(db, "telegram", "801", "ru")
                notice = routing.public(db, other, "system", "Подбор снова ведёт помощник.")
                notice_command = db.execute("""
                    UPDATE outbox SET failure_outcome='unknown' WHERE public_message=%s RETURNING id
                """, (notice,)).fetchone()["id"]
                db.execute("""
                    INSERT INTO inbox(bot,seq,event,case_id,attempts,next_attempt)
                    VALUES('public','14','{}',%s,%s,now()+interval '1 day')
                """, (case, cfg['telegram_ingress']['max_processing_attempts']))
                db.execute("""
                    CREATE SCHEMA viapol_restore_state;
                    CREATE TABLE viapol_restore_state.review (
                        id boolean PRIMARY KEY DEFAULT true CHECK(id),
                        archive text NOT NULL,snapshot_at timestamptz NOT NULL,planned boolean NOT NULL,
                        dump_restored boolean NOT NULL,prepared_at timestamptz,released_at timestamptz
                    );
                    INSERT INTO viapol_restore_state.review(archive,snapshot_at,planned,dump_restored)
                    VALUES('test-archive',now()-interval '1 day',false,true)
                """)

            with pytest.raises(RuntimeError, match="БД закрыта до сверки"):
                store.setup()
            cli.main(["recovery", "prepare", "--verified-admin", "owner", "--verified-staff-chat", "703"])
            with store.connect() as db:
                assert db.execute("SELECT login FROM accounts WHERE enabled").fetchall() == [{"login": "owner"}]
                assert store.config(db)["staff"]["telegram_ids"] == [703]
                assert db.execute("SELECT 1 FROM admin_sessions").fetchone() is None
                assert db.execute("SELECT 1 FROM web_sessions").fetchone() is None
                assert db.execute("SELECT 1 FROM cases WHERE id=%s", (expired,)).fetchone() is None
                assert db.execute("SELECT 1 FROM cases WHERE id=%s", (case,)).fetchone()
                assert db.execute("SELECT status FROM outbox WHERE id=%s", (delivery,)).fetchone()["status"] == "restore_review"
                assert db.execute("SELECT status,failure_outcome FROM outbox WHERE id=%s", (card_command,)).fetchone() == {
                    "status": "restore_review", "failure_outcome": "unknown",
                }
            with pytest.raises(SystemExit, match="остались задания"):
                cli.main(["recovery", "resume"])
            cli.main(["recovery", "delivery", str(delivery), "discard"])
            cli.main(["recovery", "delivery", str(card_command), "retry"])
            cli.main(["recovery", "delivery", str(notice_command), "retry"])
            cli.main(["recovery", "update", "public", "14", "retry"])
            cli.main(["recovery", "resume"])
            store.setup()
            with store.connect() as db:
                assert db.execute("SELECT status FROM outbox WHERE id=%s", (delivery,)).fetchone()["status"] == "revoked"
            assert claim_command("public")["id"] == card_command
            assert claim_command("public")["id"] == notice_command
            claimed = ingress.claim("public")
            assert claimed is not None and claimed["seq"] == "14"
        finally:
            host.execute(sql.SQL("DROP DATABASE {}").format(quoted))


def test_restore_hold_blocks_domain_reads_and_catalog_cli(client, monkeypatch):
    with store.connect() as db:
        db.execute("""
            CREATE SCHEMA viapol_restore_state;
            CREATE TABLE viapol_restore_state.review (id boolean, released_at timestamptz);
            INSERT INTO viapol_restore_state.review VALUES(true, NULL)
        """)
    try:
        monkeypatch.setenv("VIAPOL_MCP_DOMAIN_TOKEN", "fixture-restore-domain")
        with serve(domain_mcp.build_app()[0]) as address:
            monkeypatch.setenv("VIAPOL_MCP_DOMAIN_URL", address + "/mcp")
            with pytest.raises(domain_mcp.ToolResultUnavailable):
                asyncio.run(domain_mcp.call_tool("read_facts", {}, {"read_facts"}, 3))
        with pytest.raises(RuntimeError, match="БД закрыта до сверки"):
            cli.refresh_catalog()
        with store.connect() as db:
            assert db.execute("SELECT 1 FROM job_ticks WHERE name='catalog'").fetchone() is None
    finally:
        with store.connect() as db:
            db.execute("DROP SCHEMA viapol_restore_state CASCADE")
