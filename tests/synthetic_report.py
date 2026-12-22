"""Export fixed diagnostic fields from a synthetic test runner's own histories."""
import json

from services.api.viapol.diagnostics import History


def turn_trace(number, history):
    steps = [{"attempt": i, **step.model_dump(include={"stage", "role", "model", "kind", "duration", "result"})}
             for i, attempt in enumerate(history.attempts, 1) for step in attempt.steps]
    publication = history.publication
    return {"turn": number, "steps": steps, "calls": [s["model"] for s in steps if s["kind"] == "call"],
            "source": publication.source if publication else "unknown",
            "result": publication.result if publication else "unknown",
            "delivery": [d.result for d in history.deliveries]}


def write_report(path, histories: list[History]):
    traces = [turn_trace(i, history) for i, history in enumerate(histories, 1)]
    path.write_text(json.dumps(traces, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
