"""Validate administrative configuration without changing deployment secrets."""
import math
import re
import tomllib
from datetime import date, time
from itertools import pairwise
from typing import Literal
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError

from . import store, telegram_receivers, turn_limits
from .calendar import DAYS

DYNAMIC = {
    ("company_facts",): {
        "text_ru": "", "text_en": "", "source": "", "scope": "", "approved_for_tourists": False,
    },
    ("work_calendar", "exceptions"): {"kind": "", "label": "", "hours": []},
}
REVISABLE = {"work_calendar", "handoff", "conversation", "telegram_delivery", "telegram_ingress",
             "timeouts", "generation", "catalog", "scheduler", "backup"}
URL_LEAVES = {"url", "api_url", "webhook_url", "telegram_url", "endpoint", "widget_url", "pwa_url",
              "excursions", "tours", "seasonal", "source"}
SECRET_TERMS = {"password", "secret", "token", "api_key", "access_key", "encryption_key", "authorization"}
MASK = "••••••"


OpenAIEffort = Literal["low", "medium", "high", "xhigh"]


class Generation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    controller_max_tokens: PositiveInt
    intent_max_tokens: PositiveInt
    semantic_max_tokens: PositiveInt
    reply_max_tokens: PositiveInt
    semantic_effort: Literal["model", "none", "low", "medium", "high"]
    openai_primary_effort: OpenAIEffort = "medium"
    openai_fallback_effort: OpenAIEffort = "medium"
    openai_controller_effort: Literal["none", "low", "medium", "high", "xhigh"] = "high"


class DialogueTimeouts(BaseModel):
    model_config = ConfigDict(strict=True)
    viapol_website_seconds: PositiveInt
    llm_primary_seconds: PositiveInt
    llm_fallback_seconds: PositiveInt
    llm_privacy_controller_seconds: PositiveInt
    dialogue_turn_seconds: PositiveInt
    dialogue_data_seconds: PositiveInt
    dialogue_save_seconds: PositiveInt
    dialogue_progress_seconds: PositiveInt
    dialogue_detail_seconds: PositiveInt
    dialogue_wait_seconds: PositiveInt
    dialogue_finish_seconds: PositiveInt


def model_conflicts(cfg):
    for section, schema in (("generation", Generation), ("timeouts", DialogueTimeouts)):
        try:
            values = schema.model_validate(cfg.get(section))
        except ValidationError as error:
            for item in error.errors(include_input=False):
                path = (section, *item["loc"])
                if path[-1] == "semantic_effort":
                    yield path, "Выберите model, none, low, medium или high"
                elif path[-1] == "openai_controller_effort":
                    yield path, "Выберите none, low, medium, high или xhigh"
                elif path[-1] in {"openai_primary_effort", "openai_fallback_effort"}:
                    yield path, "Выберите low, medium, high или xhigh"
                else:
                    yield path, "Нужно положительное целое число"
            continue
        if isinstance(values, DialogueTimeouts):
            if values.dialogue_data_seconds > values.dialogue_turn_seconds:
                yield ("timeouts", "dialogue_data_seconds"), "Время на данные превышает общий срок обработки реплики"
            if values.dialogue_save_seconds > turn_limits.CEILINGS["dialogue_save_seconds"]:
                yield ("timeouts", "dialogue_save_seconds"), "Резерв не должен превышать 60 секунд"
            stages = ("dialogue_progress_seconds", "dialogue_detail_seconds",
                      "dialogue_wait_seconds", "dialogue_finish_seconds")
            for left, right in pairwise(stages):
                if getattr(values, left) >= getattr(values, right):
                    for key in (left, right):
                        yield ("timeouts", key), "Этапы ожидания должны идти в порядке возрастания времени"


def secret_key(name):
    key = name.lower().replace("-", "_")
    return any(key == term or key.endswith("_" + term) for term in SECRET_TERMS)


def secret_url(value):
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        return False
    try:
        parts = urlsplit(value)
        return bool(parts.username or parts.password or any(secret_key(k) for k, _ in parse_qsl(parts.query)))
    except ValueError:
        return True


def public_tree(data):
    """Omit private values even in old configuration inserted by an operator."""
    if isinstance(data, dict):
        return {name: public_tree(value) for name, value in data.items() if not secret_key(name)
                and not secret_url(value)}
    if isinstance(data, list):
        return [MASK if secret_url(value) else public_tree(value) for value in data]
    if isinstance(data, float) and not math.isfinite(data):
        return str(data)
    return data


def merge(old, update):
    if not isinstance(old, dict):
        old = {}
    result = dict(old)
    for key, value in update.items():
        result[key] = merge(old.get(key, {}), value) if isinstance(value, dict) else value
    return result


def leaves(data, path=()):
    if isinstance(data, dict):
        for name, value in data.items():
            yield from leaves(value, (*path, name))
    else:
        yield path, data


def differences(old, new, incoming=None):
    a = dict(leaves(old))
    b = dict(leaves(new))
    keys = a.keys() | b.keys() if incoming is None else dict(leaves(incoming)).keys() | (a.keys() - b.keys())
    result = []
    for path in sorted(keys):
        before, after = a.get(path), b.get(path)
        action = ("delete" if path not in b else "add" if path not in a else
                  "same" if before == after else "change")
        sensitive = any(secret_key(key) for key in path)
        result.append({
            "key": ".".join(path),
            "old": MASK if before is not None and (sensitive or secret_url(before)) else public_tree(before),
            "new": MASK if after is not None and (sensitive or secret_url(after)) else public_tree(after),
            "action": action,
        })
    return result


def read_toml(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ValueError("Файл не соответствует формату TOML") from None


def validate(incoming, old, *, replace):
    schema = store.local_defaults(include_local=False)
    # Compare only the submitted fields for patch imports. Full imports are
    # checked against all fixed sections. Forecast exceptions/facts are rows.
    result = []
    full = incoming if replace else merge(old, incoming)

    def conflict(path, message):
        def view(cursor):
            for key in path:
                cursor = cursor.get(key) if isinstance(cursor, dict) else None
            if cursor is None:
                return None
            return MASK if any(secret_key(k) for k in path) or secret_url(cursor) else public_tree(cursor)

        result.append({"key": ".".join(path), "action": "conflict",
                       "old": view(old), "new": view(incoming), "reason": message})

    def check(table, template, path=(), required=False):
        if not isinstance(table, dict):
            conflict(path, "Нужен раздел TOML")
            return
        dynamic = DYNAMIC.get(path)
        if dynamic is not None:
            for key, record in table.items():
                row = (*path, key)
                if path == ("company_facts",):
                    if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
                        conflict(row, "Недопустимый ключ факта")
                    check(record, dynamic, row, required=required)
                else:
                    try:
                        if date.fromisoformat(key).isoformat() != key:
                            raise ValueError()
                    except ValueError:
                        conflict(row, "Дата должна быть в формате ГГГГ-ММ-ДД")
                    # Earlier installations store arrays directly as exceptions.
                    if isinstance(record, list):
                        validate_hours(record, row, conflict)
                    else:
                        check(record, dynamic, row)
                        if isinstance(record, dict):
                            kind, hours = record.get("kind", "special"), record.get("hours", [])
                            if kind not in ("holiday", "closed", "special"):
                                conflict((*row, "kind"), "Допустимо holiday, closed или special")
                            if kind in ("holiday", "closed") and hours:
                                conflict((*row, "hours"), "Для нерабочего дня оставьте пустой список")
            return
        if required:
            for k in template.keys() - table.keys():
                conflict((*path, k), "Нет обязательного параметра")
        for key, value in table.items():
            current = (*path, key)
            if secret_key(key):
                conflict(current, "Реквизиты задаются в локальной конфигурации владельца")
                continue
            if key not in template:
                conflict(current, "Неизвестный параметр")
                continue
            example = template[key]
            if isinstance(example, dict):
                check(value, example, current, required=required)
                continue
            expected_types = (type(example),)
            if path == ("transport",) and key in {"retry_seconds", "idle_poll_seconds"}:
                expected_types = (int, float)
            if type(value) not in expected_types:
                conflict(current, "Недопустимый тип значения")
                continue
            if path == ("itinerary",) and key.startswith("dialogue_"):
                minimum = {"dialogue_mcp_calls": 3, "dialogue_repeats": 0, "dialogue_repairs": 0}.get(key, 1)
                if value < minimum:
                    conflict(current, f"Минимальное значение — {minimum}")
                    continue
            if (path in {("itinerary",), ("timeouts",)}
                    and (key.startswith(("dialogue_", "llm_")) or key == "viapol_website_seconds")
                    and value > (maximum := turn_limits.CEILINGS.get(key, example))):
                conflict(current, f"Максимальное значение — {maximum}")
            if type(value) is float and not math.isfinite(value):
                conflict(current, "Нужно конечное число")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
                conflict(current, "Значение должно быть неотрицательным")
            if key in URL_LEAVES and isinstance(value, str) and value:
                try:
                    parsed = urlsplit(value)
                    if parsed.scheme not in ("http", "https") or not parsed.hostname or secret_url(value):
                        raise ValueError()
                    _ = parsed.port
                except ValueError:
                    conflict(current, "Нужен адрес HTTP(S) без реквизитов доступа")
            if (path == ("work_calendar", "weekly") and key in DAYS) or key == "hours":
                validate_hours(value, current, conflict)
            if key in ("telegram_ids", "administrator_telegram_ids"):
                if any(type(chat) is not int or not 0 < chat < 2**52 for chat in value):
                    conflict(current, "Нужны числовые Telegram ID личных чатов")
                elif len(set(value)) != len(value):
                    conflict(current, "В списке повторяется Telegram ID")
            if key == "timezone":
                try:
                    ZoneInfo(value)
                except (ValueError, ZoneInfoNotFoundError):
                    conflict(current, "Неизвестный часовой пояс")
            if key.endswith("local_time"):
                try:
                    time.fromisoformat(value)
                except ValueError:
                    conflict(current, "Укажите время ЧЧ:ММ")

    check(incoming, schema, required=replace)
    if result:
        return full, result
    for fact_id, fact in full["company_facts"].items():
        if not isinstance(fact, dict) or set(fact) != set(DYNAMIC[("company_facts",)]) or any(
                not isinstance(fact.get(k), str) or not fact[k].strip()
                for k in ("text_ru", "text_en", "source", "scope")):
            conflict(("company_facts", fact_id), "Нужны формулировки RU и EN, источник и область применения")
    if full["handoff"]["tourist_inactivity_minutes"] <= 0:
        conflict(("handoff", "tourist_inactivity_minutes"), "Нужно положительное число минут")
    limits = full["timeouts"]
    for path, reason in model_conflicts(full):
        conflict(path, reason)
    if limits["knowledge_base_deadline_seconds"] <= limits["knowledge_base_initial_seconds"]:
        conflict(("timeouts", "knowledge_base_deadline_seconds"), "Дедлайн должен быть больше времени быстрого ответа")
    if limits["knowledge_base_request_timeout_seconds"] < limits["knowledge_base_deadline_seconds"]:
        conflict(("timeouts", "knowledge_base_request_timeout_seconds"), "Таймаут соединения должен покрывать срок ожидания ответа")
    knowledge = full["knowledge_base"]
    if knowledge["enabled"] and not knowledge["api_url"]:
        conflict(("knowledge_base", "api_url"), "Для включения укажите адрес внешней базы знаний")
    if knowledge["max_concurrent_searches"] <= 0:
        conflict(("knowledge_base", "max_concurrent_searches"), "Нужно положительное значение")
    ingress = full["telegram_ingress"]
    if not 0 < ingress["attempt_heartbeat_seconds"] < ingress["attempt_lease_seconds"]:
        conflict(("telegram_ingress", "attempt_heartbeat_seconds"), "Интервал должен быть положительным и меньше срока захвата")
    if ingress["webhook_failure_timeout_minutes"] <= 0:
        conflict(("telegram_ingress", "webhook_failure_timeout_minutes"), "Нужно положительное значение")
    for role in ("tourist", "staff"):
        receiver = ingress[role]
        if receiver["mode"] not in {"long_polling", "webhook"}:
            conflict(("telegram_ingress", role, "mode"), "Выберите long_polling или webhook")
        if receiver["mode"] == "webhook" and not telegram_receivers.valid_url(receiver["webhook_url"]):
            conflict(("telegram_ingress", role, "webhook_url"), "Укажите HTTPS-адрес для регистрации webhook")
    for owner, backup in full["backup"].items():
        for field in ("retention_days", "interval_minutes"):
            if backup[field] <= 0:
                conflict(("backup", owner, field), "Нужно положительное значение")
    for field, value in full["admin_session"].items():
        if value <= 0:
            conflict(("admin_session", field), "Нужно положительное значение")
    for key in ("assignment_wait_seconds", "delivery_concurrency", "lease_seconds", "request_timeout_seconds"):
        if full["transport"][key] <= 0:
            conflict(("transport", key), "Нужно положительное значение")
    return full, result


def validate_hours(values, path, conflict):
    parsed = []
    for item in values:
        try:
            if not isinstance(item, str) or not re.fullmatch(r"\d\d:\d\d-\d\d:\d\d", item):
                raise ValueError()
            start, end = map(time.fromisoformat, item.split("-"))
            if start >= end:
                raise ValueError()
            parsed.append((start, end))
        except ValueError:
            conflict(path, "Рабочий интервал имеет формат ЧЧ:ММ-ЧЧ:ММ, начало раньше конца")
            return
    ordered = sorted(parsed)
    if any(end > next_start for (_, end), (next_start, _) in pairwise(ordered)):
        conflict(path, "Рабочие интервалы пересекаются")
