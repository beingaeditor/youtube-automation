"""Route one comment: evaluate both intents independently, then decide.

Rule: resolved parts are posted automatically in ONE reply; unresolved parts
go to review with a reason. Comments matching neither intent are ignored.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .answerer import QuestionResult, answer_clause
from .config import CampaignConfig, Trigger
from .matcher import PdfMatch, match_pdf
from .textnorm import split_clauses


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def pdf_instructions(trig: Trigger, video_type: str) -> str:
    vals = _SafeDict(pdf_name=trig.pdf_name, url=trig.destination_url, profile_label=trig.profile_label)
    template = trig.reply_short if video_type == "short" else trig.reply_long
    return template.format_map(vals).strip()


@dataclass
class ReviewItem:
    kind: str          # question_unsupported | question_ambiguous | pdf_problem
    reason: str
    clause: str = ""


@dataclass
class Decision:
    question: str = "none"           # none | answered | partial | unresolved
    pdf: str = "none"                # none | request | problem | declined | mention
    reply_text: str = ""             # one composed reply ("" = nothing to post)
    sources: list[dict] = field(default_factory=list)
    reviews: list[ReviewItem] = field(default_factory=list)
    outcome: str = "ignore"          # auto_reply | review | auto_reply+review | ignore
    summary: str = ""
    questions: list[dict] = field(default_factory=list)
    pdf_matches: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def route(text: str, cfg: CampaignConfig) -> Decision:
    d = Decision()
    pdf_matches, consumed = match_pdf(text, cfg.triggers)
    consumed_text = {c.text for c in consumed}
    d.pdf_matches = [asdict(m) for m in pdf_matches]

    # ---- question intent (independent of the PDF intent) ----------------
    q_clauses = [c for c in split_clauses(text) if c.question and c.text not in consumed_text]
    results: list[QuestionResult] = [answer_clause(c, cfg.knowledge) for c in q_clauses]
    d.questions = [asdict(r) for r in results]
    answered = [r for r in results if r.status == "answered"]
    unresolved = [r for r in results if r.status != "answered"]
    if results:
        d.question = "answered" if not unresolved else ("partial" if answered else "unresolved")

    parts: list[str] = []
    seen_answers = set()
    for r in answered:
        if r.answer not in seen_answers:
            seen_answers.add(r.answer)
            parts.append(r.answer)
            d.sources.append({"type": r.source_kind, "id": r.source_id, "score": r.score,
                              "for": r.clause})
    for r in unresolved:
        kind = "question_unsupported" if r.status == "unsupported" else "question_ambiguous"
        d.reviews.append(ReviewItem(kind, r.reason, r.clause))

    # ---- PDF intent -----------------------------------------------------
    by_kind: dict[str, list[PdfMatch]] = {}
    for m in pdf_matches:
        by_kind.setdefault(m.kind, []).append(m)
    triggers = {t.id: t for t in cfg.triggers}
    if by_kind.get("problem"):
        d.pdf = "problem"
        for m in by_kind["problem"]:
            d.reviews.append(ReviewItem(
                "pdf_problem",
                f"Viewer reports a problem with the {triggers[m.trigger_id].pdf_name}; "
                "instructions were not re-sent. Check the destination and reply personally.",
                m.clause))
    elif by_kind.get("request"):
        d.pdf = "request"
        for m in by_kind["request"]:
            t = triggers[m.trigger_id]
            parts.append(pdf_instructions(t, cfg.video_type))
            dest = (f"profile link “{t.profile_label}”" if cfg.video_type == "short"
                    else t.destination_url)
            d.sources.append({"type": "trigger", "id": t.id, "rule": m.rule, "destination": dest,
                              "for": m.clause})
    elif by_kind.get("declined"):
        d.pdf = "declined"
    elif by_kind.get("mention"):
        d.pdf = "mention"

    d.reply_text = "\n\n".join(parts)
    if d.reply_text and d.reviews:
        d.outcome = "auto_reply+review"
    elif d.reply_text:
        d.outcome = "auto_reply"
    elif d.reviews:
        d.outcome = "review"
    else:
        d.outcome = "ignore"
    d.summary = _summary(d)
    return d


def _summary(d: Decision) -> str:
    bits = []
    if d.question != "none":
        bits.append(f"question {d.question}")
    if d.pdf != "none":
        bits.append(f"PDF {d.pdf}")
    if not bits:
        bits.append("no question or PDF request")
    return "; ".join(bits) + f" → {d.outcome}"
