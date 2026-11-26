"""Text normalisation and clause splitting shared by the matcher and answerer."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_APOS = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "`": "'"})
_TOKEN = re.compile(r"[a-z0-9]+(?::[0-9]+)?")

INTERROGATIVES = {
    "what", "whats", "when", "where", "wheres", "which", "who", "whom", "whose", "why", "how", "hows",
    "is", "are", "am", "can", "could", "would", "will", "should", "does", "do", "did",
    "has", "have", "any", "anyone", "kya", "kab", "kahan", "kaise",
}
QUESTION_CUES = re.compile(
    r"\b(tell me|let me know|explain|wondering|want to know|wanted to know|anyone know|curious)\b"
)


def normalize(text: str) -> str:
    """Lower-case, unify quotes, join contractions (don't -> dont), collapse space."""
    t = unicodedata.normalize("NFKC", text or "").translate(_APOS).lower()
    t = re.sub(r"(\w)'(\w)", r"\1\2", t)
    return re.sub(r"\s+", " ", t).strip()


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(normalize(text))


@dataclass
class Clause:
    text: str            # normalised clause text
    tokens: list[str]
    question: bool       # ends with "?" or reads as a question


_SEGMENT = re.compile(r"([^.!?;,\n]+)([.!?;,\n]*)")
_JOINERS = re.compile(r"\b(?:and|also|plus|but|aur)\b|&")


def split_clauses(text: str) -> list[Clause]:
    """Split a comment into clauses so each intent is judged on its own part.

    "GUIDE please, and when does the example start?" ->
        ["guide please"], ["when does the example start" (question)]
    """
    out: list[Clause] = []
    norm = normalize(text)
    for m in _SEGMENT.finditer(norm):
        body, punct = m.group(1), m.group(2)
        parts = [p.strip() for p in _JOINERS.split(body)]
        parts = [p for p in parts if p]
        for i, part in enumerate(parts):
            toks = _TOKEN.findall(part)
            if not toks:
                continue
            qmark = "?" in punct and i == len(parts) - 1
            is_q = qmark or toks[0] in INTERROGATIVES or bool(QUESTION_CUES.search(part))
            out.append(Clause(part, toks, is_q))
    return out


def contains_seq(haystack: list[str], needle: list[str]) -> bool:
    if not needle:
        return False
    n = len(needle)
    return any(haystack[i:i + n] == needle for i in range(len(haystack) - n + 1))
