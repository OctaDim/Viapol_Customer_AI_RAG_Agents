"""Local preparation of message fragments for the independent privacy check."""
import re
from datetime import date
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class UnsafeFragment(ValueError):
    """The API cannot establish that the fragment is suitable for external review."""


_PHONE_DIGITS = r"\d(?:[ ().-]*\d){8,14}"
_HORIZONTAL_SPACE = r"[ \t\u00a0\u202f]"

# Labelled values supplement Presidio's language-specific entity recognizers.
_PATTERNS = (
    ("паспорт", re.compile(r"\b(?:passport(?:\s+(?:number|no\.?))?|паспорт(?:а|ные данные)?(?:\s+№)?)\s*[:#№=-]?\s*([A-ZА-Я]{0,3}\s*\d[\d -]*\d)", re.IGNORECASE)),
    ("паспорт", re.compile(r"(?<!\w)([A-ZА-Я]{2}\d{7})(?!\w)", re.IGNORECASE)),
    ("секрет", re.compile(r"\b(?:api[ _-]?key|token|password|secret|bearer|пароль|токен|ключ)\b\s*(?:(?:is|это)\b\s*)?[:=]?\s*([^\n,;]+)", re.IGNORECASE)),
    ("секрет", re.compile(r"(?<!\w)((?:sk-|ghp_|xox[bp]-)[\w-]+)")),
    ("email", re.compile(r"([\w.!#$%&'*+/=?^_`{|}~-]+@[\w.-]+\.[\w-]+)")),
    ("телефон", re.compile(rf"(?<!\w)(\+?{_PHONE_DIGITS})(?!\w)")),
    ("ссылка", re.compile(r"(https?://[^\s<>]+)", re.IGNORECASE)),
)
_MASKS = {"PERSON": "имя", "PHONE_NUMBER": "телефон", "EMAIL_ADDRESS": "email",
          "IP_ADDRESS": "IP", "URL": "ссылка", "CREDIT_CARD": "карта"}
_GROUP_WITH_ISO_DATE = re.compile(
    rf"\bнас{_HORIZONTAL_SPACE}+"
    rf"(?P<preference>[1-9][0-9]?{_HORIZONTAL_SPACE}+(?P<date>[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}))"
    rf"(?![\w-])(?:{_HORIZONTAL_SPACE}+(?P<phone>\(?{_PHONE_DIGITS})(?!\w|[ ().-]*\d)|(?![ ().-]*\d))",
    re.IGNORECASE,
)


class AnalyzerSettings(BaseModel):
    model_config = ConfigDict(strict=True)
    ru_model: str = Field(min_length=1)
    en_model: str = Field(min_length=1)


def preload(settings):
    models = AnalyzerSettings.model_validate(settings)
    _analyzer(models.ru_model, models.en_model)


@lru_cache(maxsize=2)
def _analyzer(ru_model, en_model):
    # Presidio can download missing models. Deployment supplies local packages;
    # a missing model makes local privacy screening unavailable.
    for model in (ru_model, en_model):
        if not isinstance(model, str) or not model:
            raise UnsafeFragment()
        if not Path(model).is_dir() and not (model.isidentifier() and find_spec(model)):
            raise UnsafeFragment()
    from spacy.util import is_package
    if any(not (Path(model).is_dir() or is_package(model)) for model in (ru_model, en_model)):
        raise UnsafeFragment()
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    provider = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "ru", "model_name": ru_model},
                   {"lang_code": "en", "model_name": en_model}],
    })
    return AnalyzerEngine(nlp_engine=provider.create_engine(), supported_languages=["ru", "en"])


def entity_spans(text, lang, cfg):
    analyzer = _analyzer(cfg["ru_model"], cfg["en_model"])
    # A tourist can use either language irrespective of the interface language.
    languages = dict.fromkeys([lang, *(["ru"] if re.search(r"[А-Яа-яЁё]", text) else []),
                                   *(["en"] if re.search(r"[a-zA-Z]", text) else [])])
    for language in languages:
        for item in analyzer.analyze(text=text, language=language):
            yield item.start, item.end, item.entity_type


def prepare_fragment(text, lang, case_id, cfg, public_routes, *, replacements=None):
    if not isinstance(text, str) or lang not in {"ru", "en"} or type(case_id) is not int or case_id < 1:
        raise UnsafeFragment()
    # Phone detections can start at the group size and swallow the date or part of the next phone.
    # Preserve the group/date only at a clear boundary or when the following phone can be masked in full.
    group_dates = []
    spans = []
    for match in _GROUP_WITH_ISO_DATE.finditer(text):
        try:
            date.fromisoformat(match["date"])
        except ValueError:
            continue
        start, end = match.span("preference")
        covered_end = end
        if match["phone"] is not None:
            phone_start, covered_end = match.span("phone")
            spans.append((phone_start, covered_end, "<телефон>"))
        group_dates.append((start, end, covered_end))

    for label, pattern in _PATTERNS:
        spans.extend((*match.span(1), f"<{label}>") for match in pattern.finditer(text))
    for start, end, kind in entity_spans(text, lang, cfg):
        if not 0 <= start < end <= len(text):
            raise UnsafeFragment()
        if kind == "DATE_TIME" or (kind == "LOCATION" and text[start:end].casefold() in public_routes):
            continue
        mask = f"<ID: {case_id}>" if kind == "PERSON" else "<" + _MASKS.get(kind, "данные") + ">"
        spans.append((start, end, mask))
    merged = []
    for start, end, mask in sorted(spans, key=lambda item: (item[0], -item[1])):
        if mask == "<телефон>" and any(left <= start < right and end <= covered_end
                                       for left, right, covered_end in group_dates):
            continue
        if merged and start < merged[-1][1]:
            # Keep the whole union of overlapping detections.
            old_start, old_end, old_mask = merged[-1]
            merged[-1] = (old_start, max(end, old_end), old_mask)
        else:
            merged.append((start, end, mask))
    if replacements is not None:
        replacements.extend(merged)
    for start, end, mask in reversed(merged):
        text = text[:start] + mask + text[end:]
    return text
