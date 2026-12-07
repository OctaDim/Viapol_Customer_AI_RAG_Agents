"""Run Airflow service requests and replay committed job results."""

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb

from . import jobs


def _keys(name, key):
    prefix, separator, old_key = key.partition("/")
    if prefix.startswith("airflow:") and separator:
        if prefix != f"airflow:{name}":
            raise HTTPException(409, "Idempotency key belongs to another job")
        return old_key, key
    return key, f"airflow:{name}/{key}"


def _event(db, stream, key, alternate):
    # Older schedulers used the same bare run ID for separate DAGs. Preserve
    # receipts already committed for the requested DAG before detecting reuse.
    rows = db.execute("""
        SELECT bot,event FROM inbox WHERE (seq=%s AND bot LIKE 'job:%%') OR (seq=%s AND bot=%s)
        ORDER BY (bot=%s) DESC, (seq=%s) DESC LIMIT 1
    """, (key, alternate, stream, stream, key)).fetchone()
    if rows is not None:
        if rows["bot"] != stream:
            raise HTTPException(409, "Idempotency key belongs to another job")
        return rows["event"]


def _result(event):
    # Before receipts were stored, a completed job left only an empty marker.
    return {"result": event.get("result", "already completed")}


def invoke(db, name, key, scheduled):
    stream = "job:" + name
    legacy, canonical = _keys(name, key)
    lock_keys = (f"job:{key}", f"job-alias:{canonical}")
    for lock_key in lock_keys:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (lock_key,))
    event = _event(db, stream, key, legacy if key == canonical else canonical)
    if event is not None:
        if "scheduled" in event and event["scheduled"] != scheduled:
            raise HTTPException(409, "Idempotency key was used with different job parameters")
        return _result(event)

    result = jobs.run(db, name, scheduled, operation=legacy)
    # The caller commits changes on this connection and the receipt together.
    db.execute("INSERT INTO inbox(bot,seq,event,done) VALUES(%s,%s,%s,true)",
               (stream, key, Jsonb({"scheduled": scheduled, "result": result})))
    return {"result": result}


def get(db, name, key):
    stream = "job:" + name
    legacy, canonical = _keys(name, key)
    alternate = legacy if key == canonical else canonical
    event = _event(db, stream, key, alternate)
    if event is not None:
        return _result(event)

    for lock_key in (f"job:{key}", f"job-alias:{canonical}"):
        acquired = db.execute("SELECT pg_try_advisory_xact_lock_shared(hashtextextended(%s,0)) AS acquired",
                              (lock_key,)).fetchone()["acquired"]
        if not acquired:
            return JSONResponse({"status": "running"}, status_code=202)
    # A concurrent run may have committed between the first read and this lock.
    event = _event(db, stream, key, alternate)
    if event is None:
        raise HTTPException(404, "Job receipt not found")
    return _result(event)
