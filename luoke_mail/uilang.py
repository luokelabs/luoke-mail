"""The language people read the assistant's words in (界面语言): what the model writes for a person -- a summary, a
reason, a title, a fact -- follows it; what is a value (an enum, a date, an address, a name, words quoted from the
mail) stays as it is.

LUOKE_LANG=en is English, any other value is Chinese (the convention every luoke app reads; 螺壳 sets it for the
processes it starts). Without it, the config's profile.language ("English" is English; the App hands it over when
it loads the config, set_profile) decides, and Chinese is the rest. Read each time a prompt is built, never once at
import: the bench runs one commit both ways (`LUOKE_LANG=en python3 bench/run_bench.py …`).

With Chinese, every prompt is word for word what it was before English existed: English adds a note of its own and
its own length limits, Chinese changes nothing."""
from __future__ import annotations

import os

ENV = "LUOKE_LANG"
EN, ZH = "en", "zh"
WORDS = {EN: "English", ZH: "中文"}          # the triage prompt's {language}
_profile: str | None = None                 # the config's profile.language, when LUOKE_LANG is not set


def code_of(value) -> str:
    """"en" for English however it is written ("en", "English", "en-US"), "zh" for anything else."""
    v = str(value or "").strip().lower().replace("_", "-")
    return EN if v in ("en", "english", "英文", "英语") or v.startswith("en-") else ZH


def set_profile(language: str | None) -> None:
    """The config's profile.language: what decides while LUOKE_LANG is not set."""
    global _profile
    _profile = language


def current(profile_language: str | None = None) -> str:
    """LUOKE_LANG when it is set ("en" is English, anything else Chinese); else `profile_language`, or the config's
    (set_profile)."""
    env = (os.environ.get(ENV) or "").strip()
    if env:
        return EN if env.lower() == EN else ZH
    return code_of(_profile if profile_language is None else profile_language)


def resolve(lang: str | None = None) -> str:
    """A caller's language (a code or a word), or the current one when it gives none."""
    return current() if lang is None else code_of(lang)


def word(lang: str | None = None) -> str:
    return WORDS[resolve(lang)]


def pick(lang: str | None, zh, en):
    """`zh` or `en`, by the language."""
    return en if resolve(lang) == EN else zh
