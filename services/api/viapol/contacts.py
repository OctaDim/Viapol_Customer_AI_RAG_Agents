"""Validate the callback details of the tourist in the original private channel."""

from pydantic import BaseModel, ConfigDict, Field


class Contact(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    phone: bool
    username: str | None = Field(default=None, pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$")


def phone_number(value):
    if not isinstance(value, str):
        return None
    digits = value.removeprefix("+").translate(str.maketrans("", "", " ()-."))
    return value if 9 <= len(digits) <= 15 and digits.isascii() and digits.isdecimal() else None


def telegram_login(db, case):
    from .ingress import fields

    if case["origin_channel"] != "telegram":
        return None
    latest = db.execute("""
        SELECT event FROM inbox WHERE case_id=%s AND bot='public' AND stream_key=%s
            AND work_text IS NOT NULL ORDER BY created_at DESC,seq::numeric DESC LIMIT 1
    """, (case["id"], case["origin_identity"])).fetchone()
    if latest:
        _, _, chat, sender, text = fields(latest["event"])
        if text and str(chat["id"]) == case["origin_identity"] and not sender.get("is_bot"):
            return sender.get("username")
    return None
