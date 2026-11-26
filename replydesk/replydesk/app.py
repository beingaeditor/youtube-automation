"""Wire a Service for demo or live mode. Demo and live data never share files."""
from __future__ import annotations

import logging
import os

from .service import Service
from .youtube import LiveYouTube, SimYouTube

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
log = logging.getLogger("replydesk")


def data_dir(mode: str) -> str:
    base = os.environ.get("REPLYDESK_DATA_ROOT", os.path.join(ROOT, "data"))
    return os.path.join(base, mode)


def live_auto_send_enabled() -> bool:
    # Off by default: see README "Policy hold". Only the creator should change this,
    # after resolving the Developer Policy III.I.2 consent question.
    return os.environ.get("REPLYDESK_LIVE_AUTO_SEND", "") == "1"


def build(mode: str) -> Service:
    if mode not in ("demo", "live"):
        raise ValueError("mode must be demo or live")
    dd = data_dir(mode)
    os.makedirs(dd, exist_ok=True)
    db = os.path.join(dd, "replydesk.sqlite")
    if mode == "demo":
        sim = os.path.join(dd, "youtube_sim.sqlite")
        return Service("demo", db, lambda: SimYouTube(sim), auto_send=True)
    from .oauth import DEFAULT_TOKEN_PATH, TokenProvider
    tokens = TokenProvider(os.environ.get("REPLYDESK_TOKEN_PATH", DEFAULT_TOKEN_PATH))
    auto = live_auto_send_enabled()
    if auto:
        log.warning("REPLYDESK_LIVE_AUTO_SEND=1: live replies will post without per-reply approval.")
    return Service("live", db, lambda: LiveYouTube(tokens), auto_send=auto)


def sim_for(mode_dir: str) -> SimYouTube:
    return SimYouTube(os.path.join(mode_dir, "youtube_sim.sqlite"))
