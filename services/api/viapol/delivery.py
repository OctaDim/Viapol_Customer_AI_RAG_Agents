"""Authoritative receipt times and anonymous counts retained after expiry."""
from . import store
from .staff_access import administrator_chats


CASE_NOT_EXPIRED = """
    c.last_tourist > now() - (CASE WHEN c.admin_delivered_at IS NULL
        THEN %s ELSE %s END) * interval '1 day'
"""


def retention_parameters(cfg):
    limits = cfg["conversation"]
    return limits["history_retention_days"], limits["admin_history_retention_days"]


def record_public_delivery(db, ident, delivered_at=None):
    message = db.execute(
        "SELECT case_id,created_at,author FROM messages WHERE id=%s AND public", (ident,)
    ).fetchone()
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


CASE_METRIC_ROWS = """
SELECT date_trunc('month',min(t.opened) AT TIME ZONE %s)::date AS period,
    CASE WHEN c.escalated THEN 'timeout' ELSE 'normal' END AS category,
    COALESCE((array_agg(
        CASE WHEN t.due_at IS NULL THEN 'text_unscheduled'
             WHEN t.answered<=t.due_at THEN 'text_on_time'
             ELSE 'text_late' END
        ORDER BY t.answered,t.id
    ) FILTER (WHERE t.outcome='text' AND t.answered IS NOT NULL))[1],
    CASE
        WHEN bool_or(t.outcome='phone') THEN 'phone'
        WHEN bool_or(t.outcome='administrator') THEN 'administrator'
        WHEN bool_or(d.transfer IS NOT NULL) THEN 'staff_not_answered'
        ELSE 'not_delivered'
    END) AS outcome,
    COALESCE(nullif(c.escalation_reason,''),'') AS reason
FROM eligible e JOIN cases c ON c.id=e.id JOIN transfers t ON t.case_id=c.id
LEFT JOIN deliveries d ON d.transfer=t.id
GROUP BY c.id
HAVING bool_or(t.outcome IS DISTINCT FROM 'assistant_resolved')
"""

ASSISTANT_METRIC_ROWS = """
SELECT date_trunc('month',t.opened AT TIME ZONE %s)::date AS period,
       CASE WHEN c.escalated THEN 'timeout' ELSE 'normal' END AS category,
       'assistant_resolved' AS outcome, '' AS reason
FROM eligible e JOIN cases c ON c.id=e.id JOIN transfers t ON t.case_id=c.id
JOIN assistant_resolutions r ON r.transfer=t.id AND r.corrected_at IS NULL
"""


def case_totals(db, zone):
    return db.execute(f"""
        WITH eligible AS (SELECT id FROM cases), current_totals AS (
            {CASE_METRIC_ROWS}
            UNION ALL
            {ASSISTANT_METRIC_ROWS}
        ), all_totals AS (
            SELECT period,category,outcome,reason,1 AS total FROM current_totals
            UNION ALL
            SELECT period,category,outcome,reason,total FROM monthly_case_totals
        )
        SELECT period,category,outcome,reason,sum(total)::bigint AS total
        FROM all_totals GROUP BY 1,2,3,4 ORDER BY period DESC,category,outcome,reason
    """, (zone,zone)).fetchall()


def expire_cases(db, cfg):
    zone = cfg["work_calendar"]["timezone"]
    # Lock cases first, so a concurrent input either extends retention or sees expiry.
    deleted = db.execute(f"""
        WITH eligible AS (
            SELECT c.id FROM cases c
            WHERE NOT ({CASE_NOT_EXPIRED})
            FOR UPDATE SKIP LOCKED
        ), aggregation AS (
            {CASE_METRIC_ROWS}
            UNION ALL
            {ASSISTANT_METRIC_ROWS}
        ), persisted AS (
            INSERT INTO monthly_case_totals(period,category,outcome,reason,total)
            SELECT period,category,outcome,reason,count(*) FROM aggregation GROUP BY 1,2,3,4
            ON CONFLICT(period,category,outcome,reason) DO UPDATE
                SET total=monthly_case_totals.total+excluded.total
        )
        DELETE FROM cases WHERE id IN (SELECT id FROM eligible)
    """, (*retention_parameters(cfg), zone, zone)).rowcount
    db.execute("""
        DELETE FROM web_sessions w WHERE NOT EXISTS (
            SELECT 1 FROM channels h WHERE h.kind='web' AND h.identity=w.identity
        ) AND NOT EXISTS (
            SELECT 1 FROM memberships m WHERE m.kind='web' AND m.identity=w.identity
        )
    """)
    return deleted
