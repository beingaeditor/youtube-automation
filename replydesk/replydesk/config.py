"""Campaign configuration: the video, approved answers, and PDF triggers.

The creator edits this through the dashboard. It is stored as JSON on the
campaign row; its hash is what the creator authorises before starting.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

VIDEO_TYPES = ("long", "short")

DEFAULT_REPLY_LONG = "Here is the {pdf_name} (PDF): {url}"
DEFAULT_REPLY_SHORT = (
    "You can get the {pdf_name} (PDF) from our channel profile: tap the channel name, "
    "then the link labelled “{profile_label}”."
)
_URL = re.compile(r"https?://|www\.", re.I)


class ConfigError(ValueError):
    pass


@dataclass
class Knowledge:
    """One creator-approved answer source: an FAQ or a video-specific note."""
    id: str
    kind: str                 # "faq" or "note"
    question: str             # canonical question (FAQ) or note title (note)
    answer: str               # the exact approved wording posted publicly
    examples: list[str] = field(default_factory=list)   # other phrasings viewers use


@dataclass
class Trigger:
    id: str
    pdf_name: str                         # e.g. "Chart Worksheet"
    keywords: list[str]                   # bare trigger words, e.g. ["GUIDE"]
    phrases: list[str] = field(default_factory=list)    # e.g. ["send me the worksheet"]
    aliases: list[str] = field(default_factory=list)    # other nouns for the PDF
    destination_url: str = ""             # creator-approved download link (long-form)
    profile_label: str = ""               # exact channel-profile link label (Shorts)
    reply_long: str = DEFAULT_REPLY_LONG
    reply_short: str = DEFAULT_REPLY_SHORT

    def nouns(self) -> list[str]:
        return list(dict.fromkeys([*self.keywords, *self.aliases, self.pdf_name]))


@dataclass
class CampaignConfig:
    channel_id: str
    channel_title: str
    video_id: str
    video_title: str
    video_type: str = "long"
    start_at: str = ""                    # ISO-8601 UTC; empty = when campaign starts
    poll_interval_s: int = 60
    knowledge: list[Knowledge] = field(default_factory=list)
    triggers: list[Trigger] = field(default_factory=list)

    # ---- serialisation -------------------------------------------------
    @classmethod
    def from_dict(cls, d: dict) -> "CampaignConfig":
        d = dict(d)
        d["knowledge"] = [Knowledge(**k) for k in d.get("knowledge", [])]
        d["triggers"] = [Trigger(**t) for t in d.get("triggers", [])]
        cfg = cls(**d)
        cfg.validate()
        return cfg

    def to_dict(self) -> dict:
        return asdict(self)

    def config_hash(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    # ---- validation ----------------------------------------------------
    def validate(self) -> None:
        if not self.video_id.strip():
            raise ConfigError("Choose a video.")
        if self.video_type not in VIDEO_TYPES:
            raise ConfigError("Video type must be 'long' or 'short'.")
        if not (15 <= int(self.poll_interval_s) <= 3600):
            raise ConfigError("Poll interval must be between 15 and 3600 seconds.")
        ids = [k.id for k in self.knowledge] + [t.id for t in self.triggers]
        if len(ids) != len(set(ids)):
            raise ConfigError("FAQ, note and trigger IDs must be unique.")
        for k in self.knowledge:
            if k.kind not in ("faq", "note"):
                raise ConfigError(f"{k.id}: kind must be 'faq' or 'note'.")
            if not k.answer.strip():
                raise ConfigError(f"{k.id}: approved answer is empty.")
        for t in self.triggers:
            if not [w for w in t.keywords if w.strip()] and not t.phrases:
                raise ConfigError(f"{t.id}: add at least one trigger word or phrase.")
            if self.video_type == "long":
                if not t.destination_url.startswith(("https://", "http://")):
                    raise ConfigError(f"{t.id}: long-form videos need a download link (http/https).")
                if "{url}" not in t.reply_long:
                    raise ConfigError(f"{t.id}: long-form reply wording must include {{url}}.")
            else:
                if not t.profile_label.strip():
                    raise ConfigError(f"{t.id}: Shorts need the exact profile-link label.")
                if _URL.search(t.reply_short) or "{url}" in t.reply_short:
                    raise ConfigError(f"{t.id}: Shorts reply wording must not contain a link; "
                                      "point viewers to the profile link instead.")
                if "{profile_label}" not in t.reply_short:
                    raise ConfigError(f"{t.id}: Shorts reply wording must include {{profile_label}}.")
