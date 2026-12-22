"""Current provisional replies, fenced by the inbox attempt and case version."""
from psycopg.types.json import Jsonb

from . import catalog_progress, routing

METHOD = "sendMessageDraft"
FIELD = "response_draft"


def current(db, case_id):
    result = db.execute("""
        SELECT i.event->'response_draft' AS draft FROM inbox i JOIN cases c ON c.id=i.case_id
        WHERE i.case_id=%s AND i.phase='responding' AND NOT i.done AND i.attempt_until>now()
            AND c.mode!='human' AND i.event->'response_draft'->>'id'=i.attempt_id::text
            AND i.event->'response_draft'->>'assignment'=c.assignment_version::text
            AND i.event->'response_draft'->>'selection'=c.selection_version::text
    """, (case_id,)).fetchone()
    if result:
        draft = result["draft"]
        if draft.get("scope"):
            return None
        return {"id": draft["id"], "text": draft["text"]}


def reporter(db, case, item):
    published_length = 0

    def publish(text):
        nonlocal published_length
        if published_length and len(text) - published_length < 8:
            return True
        with db.transaction():
            draft = {"id": str(item["attempt_id"]), "text": text, "assignment": case["assignment_version"],
                     "selection": case["selection_version"]}
            updated = db.execute("""
                UPDATE inbox i SET phase='responding', event=i.event || %s
                FROM cases c WHERE i.case_id=c.id AND i.bot=%s AND i.seq=%s AND i.attempt_id=%s
                    AND NOT i.done AND i.attempt_until>now() AND c.mode!='human'
                    AND c.assignment_version=%s AND c.selection_version=%s
            """, (Jsonb({FIELD: draft}), item["bot"], item["seq"], item["attempt_id"],
                  draft["assignment"], draft["selection"]))
            if not updated.rowcount:
                return False
            if not published_length:
                catalog_progress.finish(db, item)
            db.execute("""
                UPDATE outbox SET status='superseded' WHERE method=%s AND case_id=%s
                    AND status='ready' AND NOT send_started
            """, (METHOD, case["id"]))
            draft_id = item["attempt_id"].int % (2**31 - 1) + 1
            for channel in db.execute("""
                SELECT h.identity FROM channels h JOIN cases c ON c.id=h.case_id
                WHERE h.kind='telegram' AND c.id=%s AND c.origin_channel='telegram' AND c.origin_identity=h.identity
            """, (case["id"],)):
                routing.queue(db, "public", int(channel["identity"]), METHOD,
                              {"draft_id": draft_id, "text": text, FIELD: draft["id"]}, case["id"])
        published_length = len(text)
        return True

    return publish


def may_deliver(db, cmd):
    target = str(cmd["target"])
    draft = current(db, cmd["case_id"])
    if not draft or draft != {"id": cmd["args"][FIELD], "text": cmd["args"]["text"]}:
        return False
    return db.execute("""
        SELECT 1 FROM channels h JOIN cases c ON c.id=h.case_id
        WHERE h.kind='telegram' AND c.id=%s AND h.identity=%s AND c.origin_channel='telegram' AND c.origin_identity=h.identity
    """, (cmd["case_id"], target)).fetchone() is not None


def finish(db, item):
    if item["attempt_id"]:
        db.execute("""
            UPDATE inbox SET event=event-'response_draft' WHERE bot=%s AND seq=%s
                AND event->'response_draft'->>'id'=%s
        """, (item["bot"], item["seq"], str(item["attempt_id"])))
        db.execute("""
            UPDATE outbox SET status='superseded' WHERE method=%s AND case_id=%s AND status='ready'
                AND args->>'response_draft'=%s AND NOT send_started
        """, (METHOD, item["case_id"], str(item["attempt_id"])))
