"""The campaign engine: poll -> store -> route -> send. Shared by demo and live.

One `cycle()` is safe to run from several threads or processes at once:
a poll lease serialises fetching, comment IDs are primary keys, decisions are
saved only for comments still in 'new', and every send is claimed atomically.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import CampaignConfig
from .router import route
from .store import Store, iso, new_owner, parse_iso, utcnow
from .textnorm import normalize
from .youtube import (AmbiguousSendError, PermanentError, QuotaExceeded, RateLimited,
                      TransientError, YouTubeError, parse_comment, parse_thread)

log = logging.getLogger("replydesk")

MAX_PAGES_PER_POLL = 20
MAX_SEND_ATTEMPTS = 5
LIVE_HOLD_REASON = (
    "Live auto-send is held for creator approval. YouTube API Services Developer Policy III.I.2 "
    "requires the user's “prior specific and express consent” before automating comments; "
    "whether one campaign authorisation satisfies this for every reply is unresolved. Approve to post.")


def next_quota_reset(now: datetime) -> datetime:
    """YouTube quota resets at midnight Pacific Time."""
    pt = now.astimezone(ZoneInfo("America/Los_Angeles"))
    midnight = (pt + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return midnight.astimezone(timezone.utc)


class Engine:
    def __init__(self, store: Store, yt, campaign_id: int, auto_send: bool, before_send=None):
        self.store = store
        self.yt = yt
        self.cid = campaign_id
        self.auto_send = auto_send
        self.owner = new_owner()
        self._before_send = before_send   # test hook: called after claim, before the status recheck

    # ------------------------------------------------------------------
    def cycle(self) -> dict:
        report = {"fetched": 0, "routed": 0, "sent": 0, "skipped": None}
        if not self.store.acquire_poll_lease(self.cid, self.owner):
            report["skipped"] = "another run holds the poll lease"
            return report
        try:
            camp = self.store.get_campaign(self.cid)
            if camp["status"] != "active":
                report["skipped"] = f"campaign {camp['status']}"
                return report
            if camp["next_poll_after"] and utcnow() < parse_iso(camp["next_poll_after"]):
                report["skipped"] = f"backing off until {camp['next_poll_after']}"
                return report
            cfg = CampaignConfig.from_dict(json.loads(camp["config_json"]))
            report["fetched"] = self.fetch(camp, cfg)
            report["routed"] = self.route_new(camp, cfg)
            report["sent"] = self.drain()
            return report
        finally:
            self.store.release_poll_lease(self.cid, self.owner)

    # ------------------------------------------------------------------
    def fetch(self, camp: dict, cfg: CampaignConfig) -> int:
        """Page newest-first until we pass the campaign start or reach known comments."""
        start = parse_iso(camp["start_at"])
        token, pages, new = None, 0, 0
        try:
            while True:
                resp = self.yt.list_threads(cfg.video_id, token, 100)
                pages += 1
                items = [parse_thread(i) for i in resp.get("items", [])]
                reached_start = False
                page_new = 0
                for c in items:
                    if parse_iso(c["published_at"]) < start:
                        reached_start = True
                        continue
                    own = c["author_channel_id"] == cfg.channel_id
                    if self.store.insert_comment(self.cid, c, "ignored_own" if own else "new"):
                        page_new += 1
                        new += 0 if own else 1
                token = resp.get("nextPageToken")
                all_known = items and page_new == 0
                if reached_start or not token or all_known:
                    break
                if pages >= MAX_PAGES_PER_POLL:
                    self.store.event(self.cid, "poll_truncated", f"stopped after {pages} pages")
                    break
            self.store.set_poll_result(self.cid, f"ok: {new} new, {pages} page(s)")
            if new:
                self.store.event(self.cid, "poll", f"{new} new comment(s), {pages} page(s)")
        except QuotaExceeded as e:
            until = iso(next_quota_reset(utcnow()))
            self.store.set_poll_result(self.cid, f"quota exceeded; paused polling until {until}", until)
            self.store.event(self.cid, "quota_exceeded", str(e))
        except (RateLimited, TransientError) as e:
            until = iso(utcnow() + timedelta(seconds=min(1800, cfg.poll_interval_s * 4)))
            self.store.set_poll_result(self.cid, f"temporary error; retry after {until}", until)
            self.store.event(self.cid, "poll_error", str(e))
        except YouTubeError as e:
            self.store.set_poll_result(self.cid, f"error: {e}")
            self.store.event(self.cid, "poll_error", str(e))
        return new

    # ------------------------------------------------------------------
    def route_new(self, camp: dict, cfg: CampaignConfig) -> int:
        n = 0
        for c in self.store.new_comments(self.cid):
            d = route(c["text"] or "", cfg)
            reviews = [{"kind": r.kind, "reason": r.reason, "clause": r.clause} for r in d.reviews]
            outbox_status = "pending"
            if d.reply_text and not c["can_reply"]:
                reviews.append({"kind": "cannot_reply", "reason": "YouTube reports replies are not allowed on "
                                "this thread.", "clause": "", "draft_text": d.reply_text})
                reply = None
            else:
                reply = d.reply_text or None
            if reply and not self.auto_send:
                outbox_status = "held"
                reviews.append({"kind": "live_hold", "reason": LIVE_HOLD_REASON, "clause": "",
                                "draft_text": reply})
            if self.store.save_decision(c["comment_id"], d.outcome, d.to_dict(), cfg.config_hash(),
                                        reply, c["comment_id"], outbox_status, reviews):
                n += 1
        return n

    # ------------------------------------------------------------------
    def drain(self) -> int:
        sent = 0
        for row in self.store.sendable(self.cid):
            result = self.send_one(row["id"])
            if result == "sent":
                sent += 1
            elif result in ("paused", "quota"):
                break
        return sent

    def send_one(self, outbox_id: int) -> str:
        prior = self.store.claim(outbox_id, self.owner)
        if prior is None:
            return "not-claimed"
        if self._before_send:
            self._before_send(prior)
        back = prior["status"]   # 'pending' or 'unknown'

        # Recheck immediately before sending: a pause wins over a pending reply.
        status = self.store.campaign_status(self.cid)
        if status != "active":
            self.store.release(outbox_id, back, prior["last_error"])
            self.store.event(self.cid, "send_held", f"outbox {outbox_id}: campaign {status}")
            return "paused"

        # A previous attempt may have reached YouTube: look before retrying.
        if back == "unknown" or prior["attempts"] > 0:
            try:
                found = self.reconcile(prior)
            except YouTubeError as e:
                self.store.release(outbox_id, back, f"reconcile failed: {e}")
                return "error"
            if found:
                self.store.mark_sent(outbox_id, found, "reconciled")
                self.store.event(self.cid, "reply_reconciled", f"outbox {outbox_id} -> {found}")
                return "sent"

        if prior["attempts"] >= MAX_SEND_ATTEMPTS:
            self.store.release(outbox_id, "failed", "too many attempts")
            self._send_failed_review(prior, "Gave up after repeated send failures.")
            return "failed"

        self.store.mark_attempt(outbox_id)
        try:
            resp = self.yt.insert_reply(prior["parent_id"], prior["text"])
        except AmbiguousSendError as e:
            self.store.release(outbox_id, "unknown", str(e))
            self.store.event(self.cid, "send_unknown", f"outbox {outbox_id}: {e}; will reconcile")
            return "unknown"
        except QuotaExceeded as e:
            self.store.release(outbox_id, "pending", str(e))
            until = iso(next_quota_reset(utcnow()))
            self.store.set_poll_result(self.cid, f"quota exceeded on send; waiting until {until}", until)
            self.store.event(self.cid, "quota_exceeded", f"send: {e}")
            return "quota"
        except (RateLimited, TransientError) as e:
            self.store.release(outbox_id, "pending", str(e))
            return "error"
        except PermanentError as e:
            self.store.release(outbox_id, "failed", str(e))
            self._send_failed_review(prior, f"YouTube rejected the reply: {e}")
            return "failed"
        self.store.mark_sent(outbox_id, resp["id"], "posted")
        self.store.event(self.cid, "reply_posted", f"outbox {outbox_id} -> {resp['id']}")
        return "sent"

    def reconcile(self, row: dict) -> str | None:
        """Return the reply ID if our reply already exists in the thread."""
        camp = self.store.get_campaign(self.cid)
        channel_id = json.loads(camp["config_json"])["channel_id"]
        want = normalize(row["text"])
        token = None
        while True:
            resp = self.yt.list_replies(row["parent_id"], token)
            for item in resp.get("items", []):
                c = parse_comment(item)
                if c["author_channel_id"] == channel_id and normalize(c["text"]) == want:
                    return c["comment_id"]
            token = resp.get("nextPageToken")
            if not token:
                return None

    def _send_failed_review(self, row, reason):
        self.store.db.execute(
            "INSERT OR IGNORE INTO reviews(campaign_id,comment_id,kind,clause,reason,draft_text,created_at) "
            "VALUES(?,?,?,?,?,?,?)", (self.cid, row["comment_id"], "send_failed", row["purpose"], reason,
                                      row["text"], iso(utcnow())))
