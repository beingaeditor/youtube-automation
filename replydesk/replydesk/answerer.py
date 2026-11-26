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
    "shown", "see", "go", "goes", "come", "comes", "lesson", "tutorial", "clip", "use", "uses", "used", "using", "need", "needed",
}
SYNONYMS = {
    "begin": "start", "begins": "start", "beginning": "start", "started": "start", "starts": "start",
    "starting": "start", "commence": "start", "kick": "start", "kicks": "start", "shuru": "start",
    "examples": "example", "demo": "example", "demonstration": "example", "walkthrough": "example",
    "illustration": "example", "sample": "example", "practical": "example",
    "worked": "work", "solved": "work",
    # Cost words stay separate from "free": they ask opposite-polarity questions.
    "price": "cost", "paid": "cost", "charge": "cost", "charges": "cost", "fee": "cost", "fees": "cost",
    "pay": "cost", "chargeable": "cost", "costs": "cost",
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


# Canonical terms that only name WHAT is being discussed (the PDF), never which fact is asked.
# A question made only of these ("the pdf?") is fully "covered" by any PDF FAQ, e.g. the approved
# "Is the PDF paid?", so it must not be auto-answered.
SUBJECT_ONLY = {"material"}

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


def _viewer_words(clause: Clause, canon: set[str]) -> list[str]:
    """The viewer's own words whose canonical term is in `canon` (for readable reasons)."""
    words = [w for w in clause.tokens if content_terms([w]) and content_terms([w])[0] in canon]
    return list(dict.fromkeys(words))


def answer_clause(clause: Clause, knowledge: list[Knowledge]) -> QuestionResult:
    """Answer only when one approved phrasing covers EVERY fact word in the question.

    Shared topic words are not enough: "When does the worked example end?" shares
    "worked example" with the approved "When does the worked example start?", but
    "end" is not covered, so it goes to review instead of being answered "02:10".
    """
    q = content_terms(clause.tokens)
    if not q:
        return QuestionResult(clause.text, "ambiguous",
                              reason="Question is too vague to match an approved answer.")
    if set(q) <= SUBJECT_ONLY:
        return QuestionResult(clause.text, "ambiguous",
                              reason="Question names the PDF but not what the viewer wants to know about "
                                     "it, so no approved answer was posted.")
    qs = set(q)
    scored = []      # (best score with all question terms covered, best score overall, uncovered, item)
    for item in knowledge:
        full, best, uncovered = 0.0, 0.0, qs
        for r in [item.question, *item.examples]:
            terms = content_terms(r)
            sc = _score(q, terms)
            if not sc:
                continue
            missing = qs - set(terms)
            if not missing:
                full = max(full, sc)
            if sc > best:
                best, uncovered = sc, missing
        scored.append((full, best, uncovered, item))

    # 1. Automatic answer: a phrasing that covers the whole question.
    by_full = sorted(scored, key=lambda s: s[0], reverse=True)
    if by_full and by_full[0][0] >= ANSWER_AT:
        score, _, _, top = by_full[0]
        if len(by_full) > 1:
            s2, _, _, second = by_full[1]
            if s2 >= ANSWER_AT and score - s2 < TIE_MARGIN and second.answer.strip() != top.answer.strip():
                return QuestionResult(
                    clause.text, "ambiguous", score=round(score, 2), candidates=[top.id, second.id],
                    reason=f"Matches two approved answers equally ({top.id}, {second.id}); creator should choose.")
        return QuestionResult(clause.text, "answered", top.id, top.kind, top.answer, round(score, 2),
                              reason=f"Answered from {top.kind} “{top.question}” ({top.id}).")

    # 2. Related but not covered: review, naming what the approved answer does not cover.
    by_best = sorted(scored, key=lambda s: s[1], reverse=True)
    if by_best and by_best[0][1] >= CONSIDER_AT:
        _, score, uncovered, item = by_best[0]
        if uncovered:
            words = ", ".join(_viewer_words(clause, uncovered) or sorted(uncovered))
            reason = (f"Related to {item.id} (“{item.question}”), but that approved answer does not "
                      f"cover: {words}. Not posted automatically; add an approved answer for this question.")
        else:
            reason = f"Partial match with {item.id} ({score:.2f}); not confident enough to post automatically."
        return QuestionResult(clause.text, "ambiguous", score=round(score, 2), candidates=[item.id],
                              reason=reason)

    # 3. Nothing approved is close.
    covered = set()
    for *_, item in scored:
        for r in [item.question, *item.examples]:
            covered |= set(content_terms(r))
    missing = _viewer_words(clause, qs - covered) or clause.tokens
    top_score = by_best[0][1] if by_best else 0.0
    return QuestionResult(
        clause.text, "unsupported", score=round(top_score, 2),
        reason=("No approved FAQ or note covers this question. Missing information about: "
                + ", ".join(missing) + ". Add an approved answer to automate it."))
