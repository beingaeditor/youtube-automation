"""PDF-request intent: does this comment ask for a configured PDF?

Each clause is classified for each trigger as one of:
  request   - viewer wants the PDF ("guide!", "GUIDE please", "send me the worksheet")
  problem   - viewer reports a delivery problem ("the guide link is broken")
  declined  - viewer says they do not want it ("I don't need the guide")
  mention   - the PDF is mentioned without a request ("great guide")
Precedence across a comment: problem > declined > request > mention.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Trigger
from .textnorm import Clause, contains_seq, split_clauses, tokens

# Words that may surround a bare trigger word without changing its meaning.
FILLERS = {
    "please", "pls", "plz", "plez", "pl", "kindly", "thanks", "thank", "you", "thx", "ty",
    "sir", "maam", "bhai", "bro", "ji", "sirji", "the", "a", "me", "my", "for", "hi", "hello",
    "hey", "send", "share", "want", "need", "link", "pdf", "free", "now", "asap", "here",
    "dear", "team", "definedge", "yes", "yess", "copy", "one", "it", "this", "to",
}
GENERIC_NOUNS = ["pdf", "link", "download", "file", "worksheet", "guide", "sheet"]

PROBLEM = re.compile(
    r"\b(broken|not working|isnt working|doesnt work|dont work|wont open|doesnt open|not opening|"
    r"cant open|cannot open|cant download|cannot download|unable to (?:open|download|access)|"
    r"error|404|expired|dead link|corrupt\w*|blank|wrong (?:file|link|pdf)|"
    r"didnt (?:get|receive)|not received|never (?:got|received)|havent (?:got|received)|"
    r"no link|link (?:is )?missing|missing|access denied|asks? for (?:a )?(?:password|login)|"
    r"same (?:reply|link) again|keeps? failing|fail(?:s|ed|ing)?)\b"
)
NEGATION = re.compile(
    r"\b(dont|do not|didnt|did not|no need|not need|dont want|do not want|not interested|"
    r"no thanks|no thank you|without|nahi|nahin|never mind|nevermind|already have|already got)\b"
)
IMPERATIVE_REQUEST = re.compile(
    r"\b(send|share|give|want|need|mail|email|dm|bhejo|bhej|chahiye|please|pls|plz|kindly|"
    r"drop|post|link)\b"
)
QUESTION_REQUEST = re.compile(
    r"\b(where (?:is|are|can i|can we|do i|to|did you put)|wheres|"
    r"how (?:do|can|could) (?:i|we) (?:get|download|find|access)|how to (?:get|download|access)|"
    r"can (?:i|we) (?:get|have|download|access)|could (?:i|we) (?:get|have)|may i (?:get|have)|"
    r"(?:can|could|will|would) you (?:please )?(?:send|share|give|drop|post)|"
    r"any link|link (?:for|to)|do (?:share|send))\b"
)


@dataclass
class PdfMatch:
    trigger_id: str | None
    kind: str          # request | problem | declined | mention | none
    clause: str = ""
    rule: str = ""     # which rule fired, for the audit trail


def _has_noun(clause: Clause, nouns: list[str]) -> bool:
    return any(contains_seq(clause.tokens, tokens(n)) for n in nouns if n.strip())


def classify_clause(clause: Clause, trig: Trigger, generic_ok: bool) -> PdfMatch | None:
    nouns = trig.nouns()
    mentions_pdf = _has_noun(clause, nouns)
    mentions_generic = generic_ok and _has_noun(clause, GENERIC_NOUNS)
    text = clause.text

    if (mentions_pdf or mentions_generic) and PROBLEM.search(text):
        return PdfMatch(trig.id, "problem", text, "delivery-problem words")

    if clause.question and (mentions_generic or mentions_pdf) and QUESTION_REQUEST.search(text):
        # A link or PDF can qualify a different object, such as a camera or a PDF viewer.
        request_words = FILLERS | set(GENERIC_NOUNS) | {"get", "have", "find", "access", "can", "i", "we"}
        for name in nouns + trig.phrases:
            request_words.update(tokens(name))
        if set(tokens(QUESTION_REQUEST.sub(" ", text))) - request_words:
            return None

    for phrase in trig.phrases:
        p = tokens(phrase)
        if p and contains_seq(clause.tokens, p) and not NEGATION.search(text):
            return PdfMatch(trig.id, "request", text, f"phrase “{phrase}”")

    if not mentions_pdf:
        # With one PDF configured, a question that asks for "the pdf" / "the link" can only mean it.
        # Only the question form counts: statements with generic words ("make a guide please") do not.
        if (mentions_generic and clause.question and QUESTION_REQUEST.search(text)
                and not NEGATION.search(text)):
            return PdfMatch(trig.id, "request", text, "question asking for the PDF (generic word)")
        return None
    if NEGATION.search(text):
        return PdfMatch(trig.id, "declined", text, "negated mention")

    # Bare trigger: the clause is only the keyword plus politeness fillers.
    for label, words in [("keyword", trig.keywords), ("alias", [*trig.aliases, trig.pdf_name])]:
        for w in words:
            k = tokens(w)
            core = [t for t in clause.tokens if t not in FILLERS or t in k]
            if k and core == k:
                return PdfMatch(trig.id, "request", text, f"{label} “{w}”")

    if clause.question:
        if QUESTION_REQUEST.search(text):
            return PdfMatch(trig.id, "request", text, "question asking for the PDF")
        return PdfMatch(trig.id, "mention", text, "question about the PDF")
    if IMPERATIVE_REQUEST.search(text):
        return PdfMatch(trig.id, "request", text, "request verb + PDF name")
    return PdfMatch(trig.id, "mention", text, "mentioned without a request")


_RANK = {"problem": 4, "declined": 3, "request": 2, "mention": 1}


def match_pdf(comment: str, triggers: list[Trigger]) -> tuple[list[PdfMatch], list[Clause]]:
    """Return per-trigger outcomes (strongest per trigger) and the clauses used.

    The second value lists clauses consumed by a PDF intent, so the answerer
    does not also treat "where can I get the guide?" as an FAQ question.
    """
    clauses = split_clauses(comment)
    best: dict[str, PdfMatch] = {}
    consumed: list[Clause] = []
    generic_ok = len(triggers) == 1   # "the link is broken" is unambiguous with one PDF
    for clause in clauses:
        for trig in triggers:
            m = classify_clause(clause, trig, generic_ok)
            if not m:
                continue
            if m.kind in ("request", "problem", "declined") or (m.kind == "mention" and not clause.question):
                consumed.append(clause)
            cur = best.get(trig.id)
            if cur is None or _RANK[m.kind] > _RANK[cur.kind]:
                best[trig.id] = m
    return list(best.values()), consumed
