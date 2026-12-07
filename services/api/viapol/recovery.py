"""Reconcile an application archive while the restored installation is offline."""
import json

from psycopg.types.json import Jsonb

from . import store
from .delivery import expire_cases


def review(db, *, lock=False):
    found = db.execute("SELECT to_regclass('viapol_restore_state.review') AS present").fetchone()["present"]
    if found is None:
        return None
    return db.execute("SELECT * FROM viapol_restore_state.review WHERE id" +
                      (" FOR UPDATE" if lock else "")).fetchone()


def holding(db):
    restored = review(db)
    return bool(restored and not restored["released_at"])


def status(db, record):
    result = dict(record)
    if record["prepared_at"]:
        result["deliveries"] = db.execute("""
            SELECT id,bot,case_id,method FROM outbox WHERE status='restore_review' ORDER BY id
        """).fetchall()
        result["updates"] = db.execute("""
            SELECT bot,seq,case_id FROM inbox WHERE phase='restore_review' ORDER BY bot,seq
        """).fetchall()
    print(json.dumps(result, default=str, ensure_ascii=False))


def prepare(db, record, verified, staff_chats):
    if record["prepared_at"]:
        return
    accounts = db.execute("""
        SELECT login,role,telegram_chat FROM accounts WHERE enabled AND NOT deleted AND role IN ('admin','super')
    """).fetchall()
    if not set(verified) <= {row["login"] for row in accounts} or not any(
            row["role"] == "super" and row["login"] in verified for row in accounts):
        raise SystemExit("Укажите действующую проверенную учётную запись супер-администратора")
    db.execute("""
        UPDATE accounts SET enabled=false,disabled_at=now(),updated_at=now()
        WHERE enabled AND NOT deleted AND role IN ('admin','super') AND NOT(login=ANY(%s))
    """, (verified,))
    administrators = {row["telegram_chat"] for row in accounts if row["login"] in verified and row["telegram_chat"]}
    cfg = store.config(db)
    known_staff = cfg["staff"]["telegram_ids"]
    if not set(staff_chats) <= set(known_staff):
        raise SystemExit("Проверьте идентификаторы действующих сотрудников в восстановленной установке")
    cfg["staff"]["telegram_ids"] = [chat for chat in known_staff if chat in staff_chats]
    cfg["team"]["administrator_telegram_ids"] = [
        chat for chat in cfg["team"]["administrator_telegram_ids"] if chat in administrators
    ]
    db.execute("UPDATE settings SET value=%s,revision=revision+1 WHERE id", (Jsonb(cfg),))
    store.sync_staff(db, cfg)
    permitted = list(set(staff_chats) | administrators)
    db.execute("""
        UPDATE cases SET owner=NULL,mode=CASE WHEN mode='human' THEN 'waiting' ELSE mode END,
            assignment_version=assignment_version+1
        WHERE owner IS NOT NULL AND NOT(owner=ANY(%s::bigint[]))
    """, (permitted,))
    db.execute("UPDATE tasks SET closed=now() WHERE closed IS NULL AND NOT(staff_id=ANY(%s::bigint[]))",
               (permitted,))
    db.execute("DELETE FROM admin_sessions")
    db.execute("DELETE FROM web_sessions")
    db.execute("DELETE FROM memberships WHERE kind='web'")
    db.execute("DELETE FROM channels WHERE kind='web'")
    db.execute("DELETE FROM links")
    expire_cases(db, cfg)
    db.execute("""
        WITH invalid AS (
            DELETE FROM invitations i USING cases c
            WHERE i.case_id=c.id AND i.state='pending' AND (
                NOT %s OR i.version<>c.assignment_version OR NOT EXISTS (
                    SELECT FROM staff s WHERE s.chat=i.recipient AND s.available
                )
            )
            RETURNING i.case_id,i.recipient
        )
        UPDATE tasks t SET closed=now() FROM invalid WHERE t.case_id=invalid.case_id
            AND t.staff_id=invalid.recipient AND t.closed IS NULL AND t.kind='accept'
    """, (record["planned"],))
    db.execute("UPDATE outbox SET status='revoked' WHERE bot='staff' AND status='ready' AND NOT(target=ANY(%s::bigint[]))",
               (permitted,))
    db.execute("UPDATE outbox SET status='superseded' WHERE method='sendMessageDraft' AND status='ready'")
    db.execute("""
        UPDATE outbox SET status='restore_review',lease=NULL,deadline=NULL,send_started=false
        WHERE status='ready' AND (NOT %s OR send_started OR failure_outcome='unknown')
    """, (record["planned"],))
    db.execute("""
        UPDATE inbox SET attempt_id=NULL,attempt_until=NULL,event=event-'response_draft',
            phase=CASE WHEN %s THEN phase ELSE 'restore_review' END, failed=NOT %s OR failed
        WHERE NOT done
    """, (record["planned"], record["planned"]))
    db.execute("""
        CREATE TABLE IF NOT EXISTS viapol_restore_state.decisions (
            object_kind text NOT NULL, object_key text NOT NULL, resolution text NOT NULL,
            decided_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    db.execute("UPDATE viapol_restore_state.review SET prepared_at=now() WHERE id")


def decide(db, args):
    retry = args.resolution == "retry"
    if args.recovery_action == "delivery":
        target = str(args.command_id)
        updated = db.execute("""
            UPDATE outbox SET status=%s WHERE id=%s AND status='restore_review' RETURNING id
        """, ("ready" if retry else "revoked", args.command_id)).fetchone()
    else:
        target = args.bot + ":" + args.event
        updated = db.execute("""
            UPDATE inbox SET done=%s,failed=false,phase=%s
            WHERE bot=%s AND seq=%s AND phase='restore_review' RETURNING seq
        """, (not retry, "queued" if retry else None, args.bot, args.event)).fetchone()
    if not updated:
        raise SystemExit("Задание отсутствует в списке сверки")
    db.execute("INSERT INTO viapol_restore_state.decisions VALUES(%s,%s,%s,DEFAULT)",
               (args.recovery_action, target, args.resolution))


def handle(args):
    action = args.recovery_action
    if action == "prepare":
        with store.connect() as db:
            record = review(db)
            if not record or not record["dump_restored"] or record["released_at"]:
                raise SystemExit("Нет загруженного архива, ожидающего сверки")
        store.setup(recovering=True)
    with store.connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(58291343)")
        record = review(db, lock=True)
        if not record:
            raise SystemExit("Эта база не помечена как восстановленная")
        if action == "status":
            return status(db, record)
        store.require_installation(db)
        if not record["dump_restored"] or record["released_at"]:
            raise SystemExit("Архив ещё не загружен или сверка уже завершена")
        if action == "prepare":
            prepare(db, record, args.verified_admin, args.verified_staff_chat)
        elif not record["prepared_at"]:
            raise SystemExit("Сначала проверьте полномочия и выполните подготовку")
        elif action == "resume":
            if db.execute("""
                SELECT EXISTS (SELECT FROM outbox WHERE status='restore_review')
                  OR EXISTS (SELECT FROM inbox WHERE phase='restore_review') AS pending
            """).fetchone()["pending"]:
                raise SystemExit("В очереди остались задания без решения")
            db.execute("UPDATE viapol_restore_state.review SET released_at=now() WHERE id")
        else:
            decide(db, args)
        status(db, review(db))
