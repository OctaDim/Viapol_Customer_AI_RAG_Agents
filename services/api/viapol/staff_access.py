"""Effective Telegram administrators and their retained staff identities."""


def administrator_chats(db, cfg):
    """A linked account's live status takes precedence over legacy configuration."""
    configured = set(cfg["team"]["administrator_telegram_ids"])
    linked = db.execute("""
        SELECT telegram_chat,enabled AND NOT deleted AS active
        FROM accounts WHERE telegram_chat IS NOT NULL AND role IN ('admin','super')
    """).fetchall()
    for record in linked:
        if record["active"]:
            configured.add(record["telegram_chat"])
        else:
            configured.discard(record["telegram_chat"])
    return sorted(configured)


def historical_administrator_chats(db, cfg):
    """Keep delivered appeals visible when the receiving administrator is revoked."""
    return sorted(set(cfg["team"]["administrator_telegram_ids"]) | {
        row["telegram_chat"] for row in db.execute("""
            SELECT telegram_chat FROM accounts
            WHERE telegram_chat IS NOT NULL AND role IN ('admin','super')
        """)
    })


def register_bound_staff(db):
    db.execute("""
        INSERT INTO staff(chat)
        SELECT telegram_chat FROM accounts
        WHERE telegram_chat IS NOT NULL AND role IN ('admin','super')
        ON CONFLICT DO NOTHING
    """)
