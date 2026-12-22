"""Timing, privacy and fresh evidence on the selection path."""
import json
from datetime import UTC, datetime
from threading import Barrier, Event, get_ident

import httpx
import pytest
from viapol_mcp import site

from services.api.viapol import (
    catalog,
    dialogue,
    privacy,
    source_mcp,
    store,
    turn_limits,
)
from tests.test_mcp_sources import departures
from tests.test_model_privacy import turn
from tests.test_telegram_isolation import client as client  # noqa: PLC0414
from tests.test_telegram_isolation import mock_model


def response(url, seats):
    return httpx.Response(200, request=httpx.Request("GET", url),
                          text="<html>" + departures("2032-01-03", seats) + "</html>")


def test_parser_reuse_never_skips_http_or_shares_mutable_results(monkeypatch, caplog):
    url = "https://viapol.by/check-cache"
    bodies = iter([2, 2, 1])
    parsed = []
    original = site.parse_page

    def parse(text, source):
        parsed.append(source)
        return original(text, source)

    monkeypatch.setattr(site, "parse_page", parse)
    monkeypatch.setattr(site, "fetch", lambda url, timeout: response(url, next(bodies)))
    first = site.read_schedule(url, 2)
    first.rows[0].seats = "invalid"
    second = site.read_schedule(url, 2)
    assert second.checked_at != first.checked_at and second.rows[0].seats == "2"
    assert site.read_schedule(url, 2).rows[0].seats == "1"
    assert parsed == [url, url]
    with pytest.raises(StopIteration):
        site.read_schedule(url, 2)
    assert url not in caplog.text


def test_catalogue_overlaps_reads_but_keeps_database_and_precedence(client, monkeypatch):
    cfg = {"source": {str(i): f"https://viapol.by/latency-{i}" for i in range(3)},
           "timeouts": {"viapol_website_seconds": 3}}
    urls = list(cfg["source"].values())
    barrier = Barrier(3, timeout=3)
    main = get_ident()
    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(site, "fetch", lambda url, timeout: response(url, urls.index(url)+1))

    def schedule(url, timeout):
        barrier.wait()
        result = site.read_schedule(url, timeout)
        result.checked_at = "2031-01-01T00:00:00+00:00"
        return result

    monkeypatch.setattr(source_mcp, "schedule", schedule)
    saved = []

    with store.connect() as db:
        db.autocommit = True
        write = catalog.store_observation

        def observe(conn, url, *args):
            assert get_ident() == main and conn is db
            saved.append(url)
            return write(conn, url, *args)

        monkeypatch.setattr(catalog, "store_observation", observe)
        result = catalog.refresh(db, cfg)
        assert saved == urls and result.complete_sources == set(urls)
        assert len(result) == 1 and result[0]["source"] == urls[0]

        def partial(url, timeout):
            if url == urls[0]:
                raise source_mcp.SourceUnavailable()
            return site.read_schedule(url, timeout)

        monkeypatch.setattr(source_mcp, "schedule", partial)
        result = catalog.refresh(db, cfg)
        assert len(result) == 1 and result[0]["source"] != urls[0] and not result[0]["cached"]
        assert result.complete_sources == set(urls[1:])


@pytest.mark.parametrize("verdict", ["SAFE", "BLOCK", None])
def test_parallel_checks_require_every_verdict_and_preserve_order(monkeypatch, verdict, caplog):
    state = turn()
    state["model_messages"] = [("test@example.org", datetime.now(UTC)), ("Saturday", datetime.now(UTC))]
    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    seen = []
    answers = []
    all_started = Barrier(3, timeout=3)
    released = Event()

    def model(cfg, role, instruction, content):
        assert turn_limits.active.get() is budget
        if role == "controller":
            seen.append(content)
            all_started.wait()
            if content == "<email>":
                assert released.wait(2)
                return verdict
            released.set()
            return "SAFE"
        answers.append(json.loads(content)["fragments"])
        return '{"intent":"plan","people":2}'

    mock_model(monkeypatch, model)
    with turn_limits.scope(state["cfg"]) as budget:
        result = dialogue.interpret_telegram(state)
    assert len(seen) == 3 and "test@example.org" not in str(seen)
    if verdict == "SAFE":
        assert answers[0][:2] == ["<email>", "Saturday"]
    else:
        assert answers == [] and result["intent"] == "model_unavailable"
    events = [json.loads(r.message) for r in caplog.records if r.name == "viapol.timing"]
    assert {"local_privacy", "privacy_batch"} <= {e["stage"] for e in events}
    for event in events:
        assert set(event) == {"time", "stage", "duration_seconds", "result", "model"}
        assert event["duration_seconds"] >= 0 and event["model"] == ""
    assert "test@example.org" not in caplog.text and "Saturday" not in caplog.text


def test_no_external_checks_if_last_local_fragment_is_unsafe(monkeypatch, caplog):
    state = turn()
    state["model_messages"] = [("First", datetime.now(UTC)), ("Second", datetime.now(UTC))]
    state["profile"] = {}

    def redact(text, *args, **kwargs):
        if text == "Second":
            raise privacy.UnsafeFragment
        return text

    monkeypatch.setattr(privacy, "prepare_fragment", redact)
    mock_model(monkeypatch, lambda *a: pytest.fail("No remote call allowed"))
    assert dialogue.interpret_telegram(state)["intent"] == "model_unavailable"
    assert sum("local_privacy" in r.message for r in caplog.records) == 1


def test_controller_wave_stops_on_refusal_and_respects_width(monkeypatch):
    state = turn()
    state["model_messages"] = [(str(i), datetime.now(UTC)) for i in range(5)]
    state["cfg"]["itinerary"] = {"dialogue_parallel_reads": 2}
    checked = []
    barrier = Barrier(2, timeout=2)

    def model(cfg, role, instruction, content):
        assert role == "controller"
        checked.append(content)
        barrier.wait()
        return "BLOCK" if content == "1" else "SAFE"

    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    mock_model(monkeypatch, model)
    assert dialogue.interpret_telegram(state)["intent"] == "model_unavailable"
    assert sorted(checked) == ["0", "1"]


@pytest.mark.parametrize("unavailable", [True, False, "missing"])
def test_startup_prepares_configured_analyzer_and_fails_closed(monkeypatch, caplog, unavailable):
    import asyncio

    from services.api.viapol import app

    state = turn()
    models = state["cfg"]["privacy"]
    observed = []
    if unavailable == "missing":
        del state["cfg"]["privacy"]

    def load(ru, en):
        observed.append((ru, en))
        if unavailable:
            raise RuntimeError("sensitive startup failure")

    from contextlib import nullcontext
    monkeypatch.delenv("VIAPOL_INSTALLATION_FILE", raising=False)
    monkeypatch.setattr(store, "setup", lambda: None)
    monkeypatch.setattr(store, "connect", nullcontext)
    monkeypatch.setattr(store, "config", lambda db: state["cfg"])
    monkeypatch.setattr(privacy, "_analyzer", load)
    mock_model(monkeypatch, lambda *a: pytest.fail("Unexpected remote call"))

    async def start():
        async with app.lifespan(app.app):
            if unavailable == "missing":
                assert not observed and dialogue.approved_fragments(state, ["test"]) is None
                return
            assert observed == [(models["ru_model"], models["en_model"])]
            if unavailable:
                assert dialogue.approved_fragments(state, ["test"]) is None
                assert len(observed) == 2

    asyncio.run(start())
    assert "sensitive startup failure" not in caplog.text


def test_timing_rejects_untrusted_fields_and_never_logs_exception(caplog):
    from pydantic import ValidationError
    from viapol_mcp.timing import Timing, measure

    fields = {"stage": "schedule_parse", "duration_seconds": 0.5, "time": datetime.now(UTC)}
    for change in ({"extra": "payload"}, {"stage": "secret"}, {"duration_seconds": "1"},
                   {"duration_seconds": -1}, {"model": "secret"}):
        with pytest.raises(ValidationError):
            Timing.model_validate(fields | change)
    with pytest.raises(ValidationError):
        Timing.model_validate({})
    with pytest.raises(ValueError), measure("read_catalog"):
        raise ValueError("secret")
    assert "secret" not in caplog.text
    assert json.loads(caplog.records[-1].message)["result"] == "failed"


@pytest.mark.parametrize("verdict", ["BLOCK", None])
def test_refusal_in_second_batch_blocks_both_models(monkeypatch, verdict):
    state = turn()
    state["profile"] = {}
    state["model_messages"] = [(str(i), datetime.now(UTC)) for i in range(3)]
    state["cfg"]["itinerary"] = {"dialogue_parallel_reads": 2}
    seen = []

    def model(cfg, role, instruction, content):
        assert role == "controller"
        seen.append(content)
        return verdict if content == "2" else "SAFE"

    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    mock_model(monkeypatch, model)
    assert dialogue.interpret_telegram(state)["intent"] == "model_unavailable"
    assert sorted(seen[:2]) == ["0", "1"] and seen[2:] == ["2"]


def test_refusal_cancels_running_checks(monkeypatch):
    import asyncio

    from services.api.viapol import model_transport

    state = turn()
    state["profile"] = {}
    state["model_messages"] = [(s, datetime.now(UTC)) for s in ["slow", "deny"]]
    started = Event()
    cancelled = Event()

    async def generate(factory, cfg, role, task, instruction, content, *args):
        assert role == "controller"
        if content == "deny":
            while not started.is_set():
                await asyncio.sleep(.01)
            return "BLOCK"
        started.set()
        try:
            await asyncio.sleep(.5)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "SAFE"

    monkeypatch.setattr(privacy, "entity_spans", lambda *args: [])
    monkeypatch.setattr(model_transport, "configured", lambda *args: True)
    monkeypatch.setattr(model_transport, "generate", generate)
    assert dialogue.interpret_telegram(state)["intent"] == "model_unavailable"
    assert cancelled.is_set()


def test_catalogue_reserves_only_running_observations(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    first, second = ["https://viapol.by/serial-" + n for n in ("a", "b")]
    cfg = {"source": {"a": first, "b": second}, "timeouts": {"viapol_website_seconds": 2},
           "itinerary": {"dialogue_parallel_reads": 1}}
    blocked, release = Event(), Event()

    def schedule(url, timeout):
        if url == first and not blocked.is_set():
            blocked.set()
            assert release.wait(5)
        return site.read_schedule(url, timeout)

    def run():
        with store.connect() as db:
            db.autocommit = True
            return catalog.refresh(db, cfg)

    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(source_mcp, "schedule", schedule)
    monkeypatch.setattr(site, "fetch", lambda url, timeout: response(url, 0 if release.is_set() else 5))
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(run)
        try:
            assert blocked.wait(5)
            assert run()[0]["seats"] == "5"
        finally:
            release.set()
        final = reading.result()
    assert second in final.complete_sources and final[0]["seats"] == "0"


@pytest.mark.parametrize("failure", [ValueError, RuntimeError])
def test_read_failure_timing(client, monkeypatch, caplog, failure):
    def broken(*args):
        raise failure("sensitive diagnostic")

    monkeypatch.setattr(source_mcp, "enabled", lambda: True)
    monkeypatch.setattr(source_mcp, "schedule", broken)
    cfg = {"source": {"a": "https://viapol.by/broken"}, "timeouts": {"viapol_website_seconds": 1}}
    with store.connect() as db:
        if failure is RuntimeError:
            with pytest.raises(RuntimeError):
                catalog.refresh(db, cfg)
        else:
            assert catalog.refresh(db, cfg) == []
    records = [json.loads(r.message) for r in caplog.records if r.name == "viapol.timing"]
    assert [e["result"] for e in records if e["stage"] == "catalog_reads"] == ["failed"]
    assert "sensitive diagnostic" not in caplog.text


def test_identical_relative_links_resolve_against_each_schedule(monkeypatch):
    def fetch(url, timeout):
        html = departures("2032-01-03", 2).replace("https://viapol.by/tour.htm", "tour.htm")
        return httpx.Response(200, request=httpx.Request("GET", url), text=html)

    monkeypatch.setattr(site, "fetch", fetch)
    for section in ("a", "b"):
        root = f"https://viapol.by/{section}/"
        assert site.read_schedule(root + "dates", 1).rows[0].url == root + "tour.htm"


def test_importable_non_model_cannot_trigger_download(monkeypatch):
    import spacy

    monkeypatch.setattr(spacy.cli, "download", lambda *a: pytest.fail("Unexpected download"))
    with pytest.raises(privacy.UnsafeFragment):
        privacy._analyzer("json", "json")


def test_late_root_logging_setup_does_not_duplicate_metrics():
    import subprocess
    import sys

    script = """
import logging
from viapol_mcp.timing import measure
logging.basicConfig(level=logging.INFO)
with measure("schedule_parse"):
    pass
"""
    process = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert process.stderr.count('"stage":"schedule_parse"') == 1
