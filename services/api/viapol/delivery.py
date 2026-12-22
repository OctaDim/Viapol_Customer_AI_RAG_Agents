"""Authoritative receipt times and conversation retention."""
from . import store
from .staff_access import administrator_chats

CASE_NOT_EXPIRED = """
    c.last_tourist > now() - (CASE WHEN c.admin_delivered_at IS NULL
        THEN %s ELSE %s END) * interval '24 hours'
"""

# Use the original author even for notifications queued before an upgrade.
SYSTEM_NOTICE = """(args ? 'forwarded_input' OR args ? 'delivery_feedback' OR
    EXISTS (SELECT FROM messages m WHERE m.id=public_message AND m.author='system'))"""


def retention_parameters(cfg):
    limits = cfg["conversation"]
    return limits["history_retention_days"], limits["admin_history_retention_days"]


def record_public_delivery(db, ident, delivered_at=None):
    message = db.execute(
        "SELECT case_id,created_at,author FROM messages WHERE id=%s AND public", (ident,)
    ).fetchone()
    if message and message["author"] == "ai" and delivered_at is not None:
        from . import tourist_wait

        tourist_wait.sent(db, message["case_id"], ident, delivered_at)
    if not message or message["author"] not in {"staff", "admin"}:
        return
    delivered_at = message["created_at"] if delivered_at is None else delivered_at
    role = "text" if message["author"] == "staff" else "administrator"
    db.execute("""
        UPDATE transfers SET answered=%s,outcome=%s
        WHERE id=(
            SELECT id FROM transfers WHERE case_id=%s AND opened<=%s
            ORDER BY opened DESC,id DESC LIMIT 1
        ) AND (answered IS NULL OR (outcome=%s AND answered>%s))
    """, (delivered_at, role, message["case_id"], message["created_at"], role, delivered_at))


def keep_admin_history(db, command):
    if not command["case_id"] or not (command["admin_summary"] or command["transfer"]):
        return
    cfg = store.config(db)
    if command["target"] in administrator_chats(db,cfg):
        db.execute("UPDATE cases SET admin_delivered_at=COALESCE(admin_delivered_at,now()) WHERE id=%s",
                   (command["case_id"],))


def expire_cases(db, cfg):
    # Lock cases first, so concurrent input either extends retention or sees expiry.
    deleted = db.execute(f"""
        WITH eligible AS (
            SELECT c.id FROM cases c WHERE NOT ({CASE_NOT_EXPIRED}) ORDER BY c.id FOR UPDATE
        )
        DELETE FROM cases WHERE id IN (SELECT id FROM eligible)
    """, retention_parameters(cfg)).rowcount
    db.execute("""
        DELETE FROM web_sessions w WHERE NOT EXISTS (
            SELECT 1 FROM channels h WHERE h.kind='web' AND h.identity=w.identity
        ) AND NOT EXISTS (
            SELECT 1 FROM memberships m WHERE m.kind='web' AND m.identity=w.identity
        )
    """)
    return deleted
