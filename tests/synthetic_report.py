"""Export fixed diagnostic fields from a synthetic test runner's own histories."""
import json

from services.api.viapol.diagnostics import History


def turn_trace(number, history):
    steps = [{"attempt": i, **step.model_dump(include={"stage", "role", "model", "kind", "duration", "result"})}
             for i, attempt in enumerate(history.attempts, 1) for step in attempt.steps]
    publication = history.publication
    return {"turn": number, "steps": steps, "calls": [s["model"] for s in steps if s["kind"] == "call"],
            "substantive": publication.substantive if publication else None,
            "source": publication.source if publication else "unknown",
            "result": publication.result if publication else "unknown",
            "delivery": [d.result for d in history.deliveries]}


def write_report(path, histories: list[History]):
    traces = [turn_trace(i, history) for i, history in enumerate(histories, 1)]
    path.write_text(json.dumps(traces, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_quality_report(directory, reports):
    from collections import Counter
    from html import escape

    from tests.quality_eval import acceptance

    summary = acceptance(reports)
    reviews = []
    calls: Counter[str] = Counter()
    for report in reports:
        data = report.model_dump(mode="json", exclude={"observed": {"trace"}})
        observation = report.observed
        if not observation.substantive:
            data["observed"]["times"]["answer"] = None
        if observation.trace:
            trace = turn_trace(observation.turn, observation.trace)
            data["observed"]["trace"] = trace
            for step in trace["steps"]:
                if step["kind"] in ("call", "tool"):
                    calls[step["model"] or step["stage"]] += 1
        reviews.append(data | {"success": report.success})
    bundle = {"summary": summary, "reviews": reviews, "calls": dict(calls)}
    (directory / "quality.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")

    def dump(value):
        return escape(json.dumps(value, ensure_ascii=False, indent=2))

    def latency(value):
        return "—" if value is None else f"{value:.2f}"

    status = "Пороги достигнуты" if summary["ready"] else "Приёмка открыта"
    page = ['''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>Виаполь · Приёмка диалогов</title>
<style>body{font:16px/1.55 system-ui;color:#163238;background:#f6f8f6;margin:3vw auto;max-width:1080px;padding:1rem}
h1,h2{line-height:1.2}th,td{text-align:left;padding:.55rem;border-bottom:1px solid #cfdbd6}
table{width:100%;border-collapse:collapse}section,details{margin:1rem 0}section{border-top:2px solid #237669}
summary{cursor:pointer;color:#145548;font-weight:600}pre,p{overflow-wrap:anywhere;white-space:pre-wrap}
pre{font:14px/1.5 monospace;background:#fff;padding:1em}.tourist{border-left:3px solid #257369;padding-left:1em}
div{overflow:auto}</style><main><h1>Виаполь · Оценка диалогов</h1>''',
            f'<p>{status} · {summary["dialogues"]} штатных диалогов</p>',
            ('<div><table><tr><th>Канал и язык</th><th>Успех</th><th>Условия</th><th>Медиана, с</th>'
            '<th>p95, с</th><th>Открытые ходы</th></tr>')]
    for label, group in summary["metrics"].items():
        page.append(f'<tr><td>{escape(label)}</td>')
        for key in ("success", "retention"):
            ratio = group[key]
            page.append(f'<td>{ratio["numerator"]} / {ratio["denominator"]}</td>')
        page.append(f'<td>{latency(group["answer"]["median"])}</td><td>{latency(group["answer"]["p95"])}</td>'
                    f'<td>{group["unresolved"]}</td></tr>')
    page.append('</table></div><details><summary>Пороги, знаменатели и исключения</summary><pre>'
                + dump(summary) + '</pre></details><details><summary>Вызовы моделей и инструментов по всем сериям'
                '</summary><pre>' + dump(dict(calls)) + '</pre></details>')
    for item in reviews:
        obs = item["observed"]
        page.append(f'<section><h2>№{obs["dialogue"]} · ход {obs["turn"]} · {obs["channel"]} / {obs["language"]}'
                    f' · {obs["series"]}</h2><p>Ожидание · {escape(item["expected"]["goal"])}</p>'
                    f'<p class="tourist">Турист<br>{escape(obs["question"])}</p>')
        page.extend('<p>Помощник<br>' + escape(message) + '</p>' for message in obs["messages"])
        if not obs["messages"]:
            page.append("<p>Ответ не получен</p>")
        page.append('<div><table><tr><th>Измерение</th><th>Программа</th><th>Модель</th><th>Итог</th></tr>')
        for dimension in item["checks"]:
            page.append("<tr><td>" + escape(dimension) + "</td>")
            for key in ("automatic", "semantic", "checks"):
                cell = (item[key] or {}).get(dimension)
                value = cell["status"] + " · " + cell["reason"] if cell else "—"
                page.append("<td>" + escape(value) + "</td>")
            page.append("</tr>")
        page.append('</table></div><details><summary>Основания, действия, время и решение эксперта</summary><pre>'
                    + dump(item) + '</pre></details></section>')
    (directory / "quality.html").write_text("".join(page) + "</main></html>", encoding="utf-8")
