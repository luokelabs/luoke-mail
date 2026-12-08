"""What language the words written for a person came out in: observed, never scored (the Chinese scores stay what
they were). The benches follow LUOKE_LANG as the app does (luoke_mail/uilang.py), so one commit runs both ways:

  LUOKE_LANG=en python3 bench/run_bench.py --hub SOCKET --label en-…

`han_ratio`: of the letters in those fields, how many are Chinese characters. Rough: a run of Chinese characters
found word for word in the mail (a name, an organisation, a quote -- kept as written in English too) is left out;
a name the model wrote differently from the mail still counts. `Tap`: the model's raw answers, to count what was
cut or dropped for being too long before the app's own limits hid it. Stdlib only, Python 3.9.
"""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luoke_mail import uilang  # noqa: E402
from luoke_mail.triage import _loads  # noqa: E402

_HAN = re.compile("[\u3400-\u9fff\uf900-\ufaff]+")
_LATIN = re.compile(r"[A-Za-z]")


def han_counts(texts, source: str = "") -> tuple[int, int]:
    """(Chinese characters, all letters) in `texts`, runs found in `source` left out of both."""
    han = letters = 0
    for t in texts:
        t = str(t or "")
        for run in _HAN.findall(t):
            if source and run in source:
                continue
            han += len(run)
        letters += len(_LATIN.findall(t))
    return han, han + letters


def ratio(pairs) -> float | None:
    """The share over several (han, letters) counts; None with no letters at all."""
    han = sum(h for h, _ in pairs)
    total = sum(n for _, n in pairs)
    return round(han / total, 3) if total else None


class Tap:
    """A link that keeps each raw answer, by task (everything else is the link's own)."""

    def __init__(self, link):
        self._link = link
        self.raw: dict[str, list[str]] = {}

    def chat(self, task, *args, **kwargs):
        out = self._link.chat(task, *args, **kwargs)
        self.raw.setdefault(task, []).append(out[0] if out else "")
        return out

    def __getattr__(self, name):
        return getattr(self._link, name)


def answers(raw: list[str]) -> list:
    out = []
    for content in raw:
        try:
            out.append(_loads(content))
        except ValueError:
            continue
    return out


def too_long(values, limit: int) -> int:
    """How many of `values` the app cut (longer than `limit`, as the app counts: whitespace squeezed)."""
    return sum(1 for v in values if len(" ".join(str(v or "").split())) > limit)


def lang() -> str:
    return uilang.current()
