"""Nicknames and the words kept out of the chat.

A nickname is Latin letters and digits only, at most 15 of them: it is also
Warcraft's LAN name (15 bytes). Nicknames, and the game and map names of LAN
game announcements, must not be offensive, including Russian swearing written
in Latin letters (transliteration, digits for letters, look-alike letters).
The rules live in name_filter.json; web/src/name-filter.mjs applies the same
rules in the page (GET /api/names), and tests/name_filter_cases.json keeps the
two in step.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import unicodedata

RULES = json.loads(Path(__file__).with_name("name_filter.json").read_text(encoding="utf-8"))
NAME_LENGTH = 15
NAME = re.compile(r"[A-Za-z0-9]{1,%d}" % NAME_LENGTH)
_NOT_LETTER = re.compile(r"[^a-z]+")


def _map(text, table):
    return "".join(table.get(char, char) for char in text)


def _squeeze(text, most):
    """Runs of one letter cut to `most` letters."""
    return re.sub(r"(.)\1{%d,}" % most, lambda match: match[1] * most, text)


def _units(text):
    """Whitespace-separated words, and every run of one- or two-character
    words joined into one ('х у й', 'fu ck')."""
    words = text.split()
    units, run = [], []
    for word in words + [""]:
        if 1 <= len(word) <= 2:
            run.append(word)
            continue
        if run:
            units.append("".join(run))
            run = []
        if word:
            units.append(word)
    return units


def forms(text, squeeze=(2, 1)):
    """The folded spellings checked for a word."""
    lower = unicodedata.normalize("NFKC", text).lower()
    plain = _NOT_LETTER.sub("", _map(_map(lower, RULES["cyrillic"]), RULES["digits"]))
    folded = plain
    for old, new in RULES["folds"]:
        folded = folded.replace(old, new)
    lookalike = _NOT_LETTER.sub("", _map(_map(lower, RULES["lookalikes"]), RULES["cyrillic"]))
    for old, new in RULES["folds"]:
        lookalike = lookalike.replace(old, new)
    found = []
    for form in (plain, folded, lookalike):
        for most in squeeze:
            squeezed = _squeeze(form, most)
            if squeezed and squeezed not in found:
                found.append(squeezed)
    return found


# Innocent words that contain a stem, in each folded form; "^": at the start
# only. Not squeezed: "chui" must not become "shi" and cut "shit" short.
_ALLOW = sorted({(form, word.startswith("^")) for word in RULES["allow"] for form in forms(word.lstrip("^"), (2,))},
                key=lambda item: (not item[1], item[0]))


def offensive(text):
    if not isinstance(text, str):
        return False
    for unit in _units(text):
        for form in forms(unit):
            for word, start in _ALLOW:
                if not start:
                    form = form.replace(word, " ")
                elif form.startswith(word):
                    form = " " + form[len(word):]
            if any(stem in form for stem in RULES["block"]):
                return True
    return False


def clean_name(value):
    """The nickname, or None: Latin letters and digits, 1–15, not offensive."""
    if not isinstance(value, str) or not NAME.fullmatch(value) or offensive(value):
        return None
    return value
