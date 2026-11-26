"""Question intent: answer from creator-approved FAQs and notes only.

Matching is deterministic and explainable: content words are canonicalised
(synonyms + light stemming), then each approved item is scored by how much of
the viewer's question it covers (precision) and how much of the item's
phrasing the question uses (recall). The posted text is always the approved
answer verbatim; nothing is generated.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Knowledge
from .textnorm import Clause, tokens

STOP = {
    "a", "an", "the", "is", "are", "am", "was", "were", "be", "been", "do", "does", "did", "doing",
    "what", "whats", "when", "where", "wheres", "which", "who", "why", "how", "hows", "can", "could",
    "would", "will", "should", "shall", "may", "might", "i", "me", "my", "we", "our", "you", "your",
    "it", "its", "this", "that", "these", "those", "there", "here", "of", "in", "on", "at", "to",
    "for", "from", "with", "about", "by", "as", "and", "or", "if", "so", "any", "anyone", "pls",
    "please", "plz", "sir", "bhai", "ji", "bro", "maam", "tell", "know", "let", "explain", "point",
    "part", "exactly", "actually", "just", "video", "vid", "kindly", "hi", "hello", "hey", "thanks",
    "thank", "dear", "get", "have", "has", "had", "into", "kya", "hai", "wondering", "curious",
    "want", "wanted", "someone", "us", "they", "he", "she", "them", "also", "much", "many", "one",
    "timestamp", "time", "minute", "minutes", "min", "mins", "second", "seconds", "number", "show",
    "shown", "see", "go", "goes", "come", "comes", "use", "uses", "used", "using", "need", "needed",
}
SYNONYMS = {
    "begin": "start", "begins": "start", "beginning": "start", "started": "start", "starts": "start",
    "starting": "start", "commence": "start", "kick": "start", "kicks": "start", "shuru": "start",
    "examples": "example", "demo": "example", "demonstration": "example", "walkthrough": "example",
    "illustration": "example", "sample": "example", "practical": "example",
    "worked": "work", "solved": "work",
    "cost": "free", "price": "free", "paid": "free", "charge": "free", "charges": "free",
    "fee": "free", "fees": "free", "pay": "free", "chargeable": "free",
    "pdf": "material", "worksheet": "material", "guide": "material", "sheet": "material",
    "handout": "material", "notes": "material",
    "app": "software", "tool": "software", "platform": "software", "program": "software",
    "chart": "chart", "charts": "chart", "graph": "chart", "graphs": "chart",
    "end": "finish", "ends": "finish", "ending": "finish", "finish": "finish",
    "recommend": "recommend", "suggest": "recommend", "best": "recommend",
}


def _stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def content_terms(text: str | list[str]) -> list[str]:
    toks = tokens(text) if isinstance(text, str) else text
    out = []
    for t in toks:
        if t in STOP or t.isdigit():
            continue
        t = SYNONYMS.get(t, t)
        t = SYNONYMS.get(_stem(t), _stem(t)) if t not in SYNONYMS.values() else t
        out.append(t)
    return list(dict.fromkeys(out))


def _score(q: list[str], ref: list[str]) -> float:
    if not q or not ref:
        return 0.0
    common = len(set(q) & set(ref))
    if not common:
        return 0.0
    p, r = common / len(q), common / len(ref)
    return 2 * p * r / (p + r)


ANSWER_AT = 0.6     # auto-answer threshold
CONSIDER_AT = 0.4   # below this the question is "unsupported"
TIE_MARGIN = 0.08   # two different items this close -> ambiguous


@dataclass
class QuestionResult:
    clause: str
    status: str                      # answered | unsupported | ambiguous
    source_id: str | None = None
    source_kind: str | None = None
    answer: str | None = None
    score: float = 0.0
    reason: str = ""
    candidates: list[str] = field(default_factory=list)


def answer_clause(clause: Clause, knowledge: list[Knowledge]) -> QuestionResult:
    q = content_terms(clause.tokens)
    if not q:
        return QuestionResult(clause.text, "ambiguous",
                              reason="Question is too vague to match an approved answer.")
    scored = []
    for item in knowledge:
        refs = [item.question, *item.examples]
        best = max((_score(q, content_terms(r)) for r in refs if r.strip()), default=0.0)
        scored.append((best, item))
    scored.sort(key=lambda s: s[0], reverse=True)
    top_score, top = scored[0] if scored else (0.0, None)

    if top is None or top_score < CONSIDER_AT:
        covered = set()
        for _, item in scored:
            for r in [item.question, *item.examples]:
                covered |= set(content_terms(r))
        # Report the viewer's own words, not the canonical stems.
        missing = [w for w in clause.tokens
                   if content_terms([w]) and content_terms([w])[0] not in covered]
        missing = list(dict.fromkeys(missing)) or clause.tokens
        return QuestionResult(
            clause.text, "unsupported", score=round(top_score, 2),
            reason=("No approved FAQ or note covers this question. Missing information about: "
                    + ", ".join(missing) + ". Add an approved answer to automate it."))
    if len(scored) > 1:
        second_score, second = scored[1]
        if second_score >= ANSWER_AT and top_score - second_score < TIE_MARGIN \
                and second.answer.strip() != top.answer.strip():
            return QuestionResult(
                clause.text, "ambiguous", score=round(top_score, 2),
                candidates=[top.id, second.id],
                reason=f"Matches two approved answers equally ({top.id}, {second.id}); creator should choose.")
    if top_score < ANSWER_AT:
        return QuestionResult(
            clause.text, "ambiguous", score=round(top_score, 2), candidates=[top.id],
            reason=f"Partial match with {top.id} ({top_score:.2f}); not confident enough to post automatically.")
    return QuestionResult(clause.text, "answered", top.id, top.kind, top.answer, round(top_score, 2),
                          reason=f"Answered from {top.kind} “{top.question}” ({top.id}).")
