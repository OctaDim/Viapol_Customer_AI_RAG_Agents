"""Read-only import of the two frozen synthetic comparison cohorts."""
import hashlib
import re
from collections import Counter
from html.parser import HTMLParser

from pydantic import Field, NonNegativeInt

from tests import quality_eval as quality

BASELINE = "50cf84ee883c244b4e1aac89e903723de522ce59cc1f6d76de41eca53f3de994"
RETEST = "fcaea3eb233db5042d101841b412c467e18031b545818909bc4cad6bc7dabbca"
ORIGINALS = (7, 15, 16, 17, 18, 19, 20, 21)
EXTRA = (22, 23, 24, 28, 29)


class Historical(quality.Strict):
    key: tuple[int, int, int]
    question: quality.Text
    messages: list[quality.Text] = Field(default_factory=list)
    unavailable: bool = False
    fields: tuple[NonNegativeInt, NonNegativeInt] = (0, 0)


class Transcript(HTMLParser):
    def __init__(self, numbered):
        self.numbered = numbered
        super().__init__()
        self.rows: list[Historical] = []
        self.key = None
        self.section = 0
        self.index = 0
        self.kind = self.tag = ""
        self.fragments: list[str] = []
        self.fields = (0, 0)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "section":
            self.section += 1
            self.index = 0
        if tag == "div" and values.get("class") == "turn":
            match = re.fullmatch(r"d(\d+)-(\d+)-(\d+)", values.get("id", ""))
            if not match:
                raise ValueError("Invalid turn reference")
            self.key = tuple(map(int, match.groups()))
            self.fields = (0, 0)
        if tag == "article":
            self.kind = values.get("class", "") if self.key or not self.numbered else ""
            self.fragments = []
        if tag == "br" and self.kind:
            self.fragments.append("\n")
        if tag in ("small", "div"):
            self.tag = tag

    def handle_data(self, data):
        if self.tag == "small" and (match := re.search(r"поля (\d+)/(\d+)", data)):
            self.fields = int(match[1]), int(match[2])
        if self.kind and self.tag == "div":
            self.fragments.append(data)

    def handle_endtag(self, tag):
        if tag == self.tag:
            self.tag = ""
        if tag != "article":
            return
        text = "".join(self.fragments).strip()
        if self.kind == "tr":
            self.index += 1
            key = self.key or (ORIGINALS[self.section - 1], 1, self.index)
            self.rows.append(Historical(key=key, question=text, fields=self.fields))
        elif self.kind in ("ai", "err") and self.rows:
            self.rows[-1].messages.append(text)
            self.rows[-1].unavailable |= self.kind == "err"
        self.kind = ""


def read(path, fingerprint=None):
    data = path.read_bytes()
    if fingerprint and hashlib.sha256(data).hexdigest() != fingerprint:
        raise ValueError("Unexpected historical cohort")
    parser = Transcript(fingerprint == RETEST)
    parser.feed(data.decode("utf-8"))
    parser.close()
    return parser.rows


def inventory(first, second):
    baseline = read(first, BASELINE)
    retest = [r for r in read(second, RETEST) if r.key[0] in ORIGINALS + EXTRA]
    if len({row.key for row in retest}) != len(retest):
        raise ValueError("Duplicate historical turn")
    return {"baseline": len(baseline), "messages": sum(len(r.messages) for r in baseline),
            "original_replays": sum(r.key[0] in ORIGINALS for r in retest),
            "extra": sum(r.key[0] in EXTRA for r in retest),
            "unavailable": dict(Counter(r.key[0] for r in retest if r.unavailable)),
            "fields": [sum(r.fields[i] for r in retest) for i in range(2)]}
