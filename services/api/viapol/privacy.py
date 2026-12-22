"""Local preparation of message fragments for the independent privacy check."""
import itertools
import re
from datetime import date
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from secrets import token_hex

from pydantic import BaseModel, ConfigDict, Field


class UnsafeFragment(ValueError):
    """The API cannot establish that the fragment is suitable for external review."""


_PHONE_DIGITS = r"\d(?:[ ().-]*\d){8,14}"
_HORIZONTAL_SPACE = r"[ \t\u00a0\u202f]"

# Labelled values supplement Presidio's language-specific entity recognizers.
_PATTERNS = (
    ("имя", re.compile(r"\b(?:имя|name|попутчик[ау]?|companion)\s*[:=]\s*([^,;.!?\n\"]+)", re.IGNORECASE)),
    ("данные", re.compile(
        r"\b(?:дата рождения|д\.?\s?р\.?|родил(?:ся|ась)|born(?: on)?|date of birth|dob|"
        r"диагноз(?:ом)?|диагностирован\w*|болею|страдаю от|diagnosis|diagnosed with|suffer(?:ing)? from)(?!\w)"
        r"\s*[:=-]?\s*([^,;!?\n\"]+?)(?=[,;!?\n\"]|\.(?!\d)|$)", re.IGNORECASE)),
    ("секрет", re.compile(
        r"\b(?:код доступа|пин[- ]?код|код из смс|access code|passcode|pin|otp)\b\s*(?:is\s+)?[:=-]?\s*([^,;!\n\"]+)", re.IGNORECASE)),
    ("карта", re.compile(
        r"\b(?:iban|bic|swift|cvv2?|cvc2?|реквизиты|номер карт[ыи]|сч[её]т|card number|bank account)"
        r"\b\s*[:№#=-]?\s*((?=[\w -]*\d)[\w -]+)", re.IGNORECASE)),
    ("карта", re.compile(r"(?<!\w)([A-Z]{2}\d{2}[A-Z0-9]{11,30})(?!\w)", re.IGNORECASE)),
    ("контакт", re.compile(r"(?<!\w)(@[\w.]+)")),
    ("имя", re.compile(r"\b(?:меня зовут|мо[её] имя|фамилия|my name is|full name|surname)\s*[:=-]?\s*([^,;.!?\n\"]+)", re.IGNORECASE)),
    ("адрес", re.compile(r"\b(?:адрес|address|живу по адресу|live at)\s*[:=-]?\s*([^;\n\"]+)", re.IGNORECASE)),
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


# Names from published programmes. These are used for local screening only,
# never to infer a destination, task or trip constraint.
_PUBLIC = {
    "минска", "минске", "минску", "беларусь", "belarus", "дудутки", "дудутках",
    "дудуток", "dudutki", "trinity suburb", "троицкое предместье", "музей маляванки",
    'музей материальной культуры "дудутки"', "легенды старого заславля",
}
_PRIVATE_CONTEXT = re.compile(
    r"\b(?:имя|зовут|фамили\w*|живу|адрес\w*|улиц\w*|ул\.|name|address|live at|street)\b", re.IGNORECASE
)
_TRAVEL_CONTEXT = re.compile(
    r"\b(?:из|в|по|город\w*|направлени\w*|отправлени\w*|выезд\w*|тур\w*|программ\w*|экскурси\w*|"
    r"from|in|to|tour|tours|excursions?|departures?|city|trip|route|program)\b", re.IGNORECASE
)


def _public_entity(text, start, end, kind, routes, *, travel_location=False):
    if kind not in {"LOCATION", "ORGANIZATION", "PERSON", "NRP"}:
        return False
    value = text[start:end].casefold()
    # The English NER can tag an imperative followed by a time as a
    # person's name. Limit this exception to unambiguous timetable labels.
    if (not re.split(r"[;.!?\n]", text[:start])[-1].strip()
            and value in {"depart", "arrive", "departure", "arrival"}
            and re.match(r"\s+(?:at\s+)?\d{1,2}:\d{2}\b", text[end:], re.IGNORECASE)):
        return True
    if value == "byn" and re.search(r"\d\s*$", text[:start]):
        return True
    if value == "музеи" and text[end:].startswith(" не "):
        return True
    if value == "russian" and text[:start].endswith("in "):
        return True
    if value not in routes and value not in _PUBLIC:
        # Use only the catalogue's existing inflections of verified city
        # names, with a native location tag and an explicit travel context.
        from .programs import normalized_name

        if (kind != "LOCATION" or not re.fullmatch("[а-яё]+", value)
                or normalized_name(value) not in {normalized_name(name) for name in routes.values()}):
            return False
    context = text[text.rfind(";", 0, start) + 1:]
    if _PRIVATE_CONTEXT.search(context):
        return False
    # An isolated structured travel field lacks the surrounding travel words.
    # Require an exact public name. Never extend this to a clause or person.
    standalone = travel_location and start == 0 and end == len(text)
    return kind != "PERSON" and (standalone or bool(_TRAVEL_CONTEXT.search(context)))


def entity_spans(text, lang, cfg):
    analyzer = _analyzer(cfg["ru_model"], cfg["en_model"])
    # A tourist can use either language irrespective of the interface language.
    languages = dict.fromkeys([lang, *(["ru"] if re.search(r"[А-Яа-яЁё]", text) else []),
                                   *(["en"] if re.search(r"[a-zA-Z]", text) else [])])
    artifacts = {code: analyzer.nlp_engine.process_text(text, code) for code in languages}
    for language, doc in artifacts.items():
        for item in analyzer.analyze(text=text, language=language, nlp_artifacts=doc):
            if _foreign_noise(text, item, language, artifacts):
                continue
            yield item.start, item.end, item.entity_type


def _foreign_noise(text, item, language, artifacts):
    # Judge a cross-script NER hit against the native parse. Retain unknown
    # proper names, mixed scripts, partial tokens and all structured identifiers.
    if item.entity_type not in {"PERSON", "ORGANIZATION", "NRP", "LOCATION"}:
        return False
    value = text[item.start:item.end]
    native = "ru" if language == "en" else "en"
    if native not in artifacts or _PRIVATE_CONTEXT.search(text[:item.start].rsplit(";", 1)[-1]):
        return False
    if not re.fullmatch(r"[а-яёА-ЯЁ \d-]+" if native == "ru" else r"[a-zA-Z \d-]+", value):
        return False
    span = artifacts[native].tokens.char_span(item.start, item.end)
    if not span:
        return False
    for token in span:
        if token.pos_ in {"PROPN", "X", "SYM"} and not (_public_entity(text, token.idx, token.idx + len(token), "LOCATION", {})
                    or token.text.casefold() in {"минск", "minsk"} and _TRAVEL_CONTEXT.search(text)):
            return False
    return True


def _segmented_entities(text, lang, cfg, boundaries):
    for left, right in itertools.pairwise(boundaries):
        fragment = text[left:right]
        for start, end, kind in entity_spans(fragment, lang, cfg):
            if not 0 <= start < end <= len(fragment):
                raise UnsafeFragment()
            yield left + start, left + end, kind


def _title_matches(text, title, cfg, document):
    matches = list(re.finditer(r"(?<!\w)" + re.escape(title) + r"(?!\w)", text, re.IGNORECASE))
    for match in matches:
        yield match.span()
    if (len(title.split()) < 2 or not re.search("[а-яё]", title, re.IGNORECASE)
            or not any(word.casefold() in text.casefold() for word in title.split() if len(word) >= 4)):
        return
    engine = _analyzer(cfg["ru_model"], cfg["en_model"]).nlp_engine
    words = tuple(engine.process_text(title, "ru").lemmas)
    doc = document("ru")
    for i in range(len(doc.lemmas) - len(words) + 1):
        if tuple(doc.lemmas[i:i + len(words)]) == words:
            span = doc.tokens[i:i + len(words)]
            yield span.start_char, span.end_char


@lru_cache(maxsize=2)
def _public_landmarks(ru_model, en_model):
    engine = _analyzer(ru_model, en_model).nlp_engine
    return {tuple(engine.process_text(title, "ru").lemmas)
            for title in _PUBLIC if " " in title and re.search("[а-яё]", title)}


def _landmark_spans(text, cfg, document):
    # Only match complete multiword names from the public catalogue. Parse
    # lower case locally to handle headings with inflected words in capitals.
    lower = text.lower()
    if (len(text) != len(lower) or not _TRAVEL_CONTEXT.search(text)
            or not any(" " in title and re.match("[а-яё]", title) and title[:3] in lower for title in _PUBLIC)):
        return
    documents = [document("ru")]
    if re.search("[А-ЯЁ]{2,}", text):
        engine = _analyzer(cfg["ru_model"], cfg["en_model"]).nlp_engine
        documents.append(engine.process_text(lower, "ru"))
    for doc in documents:
        for words in _public_landmarks(cfg["ru_model"], cfg["en_model"]):
            for i in range(len(doc.lemmas) - len(words) + 1):
                if tuple(doc.lemmas[i:i + len(words)]) != words:
                    continue
                span = doc.tokens[i:i + len(words)]
                clause = re.split(r"[;\n]", text[:span.start_char])[-1]
                if _TRAVEL_CONTEXT.search(clause) and not _PRIVATE_CONTEXT.search(clause):
                    yield span.start_char, span.end_char


def _landmark_adjective(document, left, right, start, end):
    # The recognizer can tag just the inflected adjective as a person.
    # Require the native parse to bind it to the verified place noun.
    doc = document("ru").tokens
    place, part = doc.char_span(left, right), doc.char_span(start, end)
    return bool(place and part and len(part) == 1 and part[0].pos_ == "ADJ"
                and part[0].dep_ == "amod" and part[0].head == place.root and place.root.pos_ == "NOUN")


def _catalog_spans(text, titles, cfg, document):
    # Only the server can supply titles from published cards. A private clause
    # always takes precedence, including a name that coincides with a title.
    for title in titles:
        for start, end in set(_title_matches(text, title, cfg, document)):
            clause = re.split(r"[;,.!?\n]", text[:start])[-1]
            if _PRIVATE_CONTEXT.search(clause):
                continue
            yield start, end, title


def _embedded_name(text, start, end, public, document):
    # Only a modifier of a public noun inside the verified title (e.g. a
    # museum's namesake) can be public. Nearby travel words are insufficient.
    left, right, _ = public
    if (left, right) == (start, end):
        return False
    language = "ru" if re.search("[а-яё]", text[left:right], re.IGNORECASE) else "en"
    doc = document(language).tokens
    title, name = doc.char_span(left, right), doc.char_span(start, end)
    return bool(title and name and title.root.pos_ == "NOUN" and name.root.head == title.root
                and name.root.dep_ in {"nmod", "compound"})


def prepare_fragment(text, lang, case_id, cfg, public_routes, *, replacements=None, titles=(), aliases=None,
                     travel_location=False):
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
        mask = f"<ID: {case_id}>" if label == "имя" else f"<{label}>"
        spans.extend((*match.span(1), mask) for match in pattern.finditer(text))
    # A labelled secret can contaminate NER of the next sentence. Screen
    # the text after that boundary independently, preserving source offsets.
    boundaries = [0, *(end + 1 for _, end, mask in spans
                       if mask == "<секрет>" and text[end:end + 1] == ";"), len(text)]

    @lru_cache(maxsize=2)
    def document(language):
        return _analyzer(cfg["ru_model"], cfg["en_model"]).nlp_engine.process_text(text, language)

    objects = None
    landmarks = None
    for start, end, kind in _segmented_entities(text, lang, cfg, sorted(set(boundaries))):
        if kind == "DATE_TIME" or _public_entity(text, start, end, kind, public_routes,
                                                  travel_location=travel_location):
            continue
        if kind in {"PERSON", "ORGANIZATION", "LOCATION", "NRP"}:
            if landmarks is None:
                landmarks = list(_landmark_spans(text, cfg, document))
            if any(left <= start and end <= right and (
                kind != "PERSON" or _landmark_adjective(document, left, right, start, end)
            ) for left, right in landmarks):
                continue
            if objects is None:
                objects = list(_catalog_spans(text, titles, cfg, document))
            public = next((obj for obj in objects if obj[0] <= start and end <= obj[1]), None)
            if public:
                left, right, title = public
                if len(title.split()) > 1 and (kind != "PERSON" or _embedded_name(text, start, end, public, document)):
                    continue
                if aliases is not None:
                    alias = aliases.setdefault(title, "object_" + token_hex(6))
                    spans.append((left, right, alias))
                    continue
                start, end = left, right
        # Only the current input has a replacement ledger. An opaque
        # location can be used as a local lookup key, never as a fact.
        if (kind == "LOCATION" and aliases is not None and replacements is not None
                and _TRAVEL_CONTEXT.search(text[:start]) and not _PRIVATE_CONTEXT.search(text)
                and all(c.isalpha() or c in " -" for c in text[start:end])):
            key = text[start:end]
            spans.append((start, end, aliases.setdefault(key, "place_" + token_hex(6))))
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
