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

MAX_PAGES_PER_POLL = 50          # 5,000 comments per poll; a capped scan stays incomplete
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
        """Fetch new top-level comments without leaving holes, even if the worker is killed.

        Each poll runs a *head walk* from the newest page, stopping once it passes the
        newest comment stored before this poll (or the campaign start), then resumes any
        *gaps*: walks left unfinished by an earlier poll, each a continuation page token
        plus the timestamp ("floor") below which coverage is already complete.

        Durability: before any page is fetched, every walk this poll will make (the head
        walk included) is saved as open. Each page's comments are then committed in ONE
        transaction with that walk's new position (`Store.commit_page`), and a walk is
        closed only in the transaction that stores its last page. So a worker killed at any
        point leaves an exact record of what remains, and a later poll cannot mistake a
        partly imported scan for a finished one (its head floor rises, but the open walk
        still covers everything below).

        Floors are timestamps rather than "a page of known comments", so page tokens that
        shift as comments arrive cause re-reads, never skips. A rejected token is re-walked
        from the top to its floor. Head walk and gap walks each get MAX_PAGES_PER_POLL
        pages per poll; a capped walk stays open at its saved position.
        """
        start = parse_iso(camp["start_at"])
        newest = self.store.newest_comment_time(self.cid)
        head_floor = newest if newest and parse_iso(newest) > start else camp["start_at"]
        head = {"token": None, "floor": head_floor}
        saved = [{"token": g["token"], "floor": g["floor"]} for g in json.loads(camp["scan_gaps"] or "[]")]
        open_walks = [head] + [g for g in saved if g != head]
        self.store.set_scan_gaps(self.cid, open_walks)          # durable before the first fetch
        budget = {True: MAX_PAGES_PER_POLL, False: MAX_PAGES_PER_POLL}
        new, pages, error = 0, 0, None

        for w in list(open_walks):
            if error:
                break                                           # unvisited walks stay open
            is_head, floor, retried = w is head, parse_iso(w["floor"]), False
            while True:
                if budget[is_head] <= 0:
                    self.store.event(self.cid, "poll_truncated",
                                     f"page cap reached; {'new' if is_head else 'older'} comments continue next poll")
                    break                                       # stays open at its saved position
                try:
                    resp = self.yt.list_threads(cfg.video_id, w["token"], 100)
                except PermanentError as e:
                    if w["token"] and not retried:
                        # Saved continuation token rejected (e.g. expired): re-walk from the top.
                        self.store.event(self.cid, "page_token_rejected", f"{e}; re-reading from the newest page")
                        w["token"], retried = None, True
                        self.store.set_scan_gaps(self.cid, open_walks)
                        continue
                    error = e
                except YouTubeError as e:
                    error = e
                if error:
                    if is_head and w["token"] is None:
                        open_walks.remove(w)                    # nothing read; next poll's head walk redoes it
                    break
                budget[is_head] -= 1
                pages += 1
                rows, passed = [], False
                for c in (parse_thread(i) for i in resp.get("items", [])):
                    t = parse_iso(c["published_at"])
                    if t < start:
                        passed = True
                        continue
                    if t < floor:
                        passed = True                           # already covered; insert is a no-op
                    c["video_id"] = c.get("video_id") or cfg.video_id
                    rows.append((c, c["author_channel_id"] == cfg.channel_id))
                nxt = resp.get("nextPageToken")
                done = passed or not nxt
                if done:
                    open_walks.remove(w)
                else:
                    w["token"] = nxt
                new += self.store.commit_page(self.cid, rows, open_walks)   # page + position, one transaction
                if done:
                    break

        self.store.set_scan_gaps(self.cid, open_walks)
        gaps = open_walks
        left = f"; {len(gaps)} unfinished walk(s) continue next poll" if gaps else ""
        if new:
            self.store.event(self.cid, "poll", f"{new} new comment(s), {pages} page(s){left}")
        if error is None:
            self.store.set_poll_result(self.cid, f"ok: {new} new, {pages} page(s){left}")
        elif isinstance(error, QuotaExceeded):
            until = iso(next_quota_reset(utcnow()))
            self.store.set_poll_result(self.cid, f"quota exceeded; paused polling until {until}", until)
            self.store.event(self.cid, "quota_exceeded", str(error))
        elif isinstance(error, (RateLimited, TransientError)):
            until = iso(utcnow() + timedelta(seconds=min(1800, cfg.poll_interval_s * 4)))
            self.store.set_poll_result(self.cid, f"temporary error; retry after {until}{left}", until)
            self.store.event(self.cid, "poll_error", str(error))
        else:
            self.store.set_poll_result(self.cid, f"error: {error}{left}")
            self.store.event(self.cid, "poll_error", str(error))
        return new

    # ------------------------------------------------------------------
    def route_new(self, camp: dict, cfg: CampaignConfig) -> int:
        n = 0
        for c in self.store.new_comments(self.cid):
            d = route(c["text"] or "", cfg)
            reviews = [{"kind": r.kind, "reason": r.reason, "clause": r.clause} for r in d.reviews]
            outbox_status = "pending"
            if d.reply_text and c["video_id"] and c["video_id"] != cfg.video_id:
                reviews.append({"kind": "stale_reply", "reason": f"This comment is on video {c['video_id']}, not "
                                f"the campaign's current video, so no automatic reply was queued.", "clause": "",
                                "draft_text": d.reply_text})
                reply = None
            elif d.reply_text and not c["can_reply"]:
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
                                        reply, c["comment_id"], outbox_status, reviews,
                                        video_id=c["video_id"] or cfg.video_id):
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
                if back != "unknown":
                    self.store.release(outbox_id, back, f"reconcile failed: {e}")
                    return "error"
                found = None
            if found:
                self.store.mark_sent(outbox_id, found, "reconciled")
                self.store.event(self.cid, "reply_reconciled", f"outbox {outbox_id} -> {found}")
                return "sent"
            if back == "unknown":
                reason = "Delivery is uncertain. Check the thread before choosing whether to reply."
                self.store.db.execute("BEGIN IMMEDIATE")
                try:
                    held = self.store.db.execute(
                        "UPDATE outbox SET status='held', lease_owner=NULL, lease_until=NULL, last_error=? "
                        "WHERE id=? AND lease_owner=?", (reason, outbox_id, self.owner))
                    if held.rowcount != 1:
                        self.store.db.execute("ROLLBACK")
                        return "not-claimed"
                    self.store.add_review(self.cid, prior["comment_id"], "uncertain_delivery", reason,
                                          f"outbox {outbox_id}", prior["text"])
                    self.store.db.execute("COMMIT")
                except BaseException:
                    self.store.db.execute("ROLLBACK")
                    raise
                return "held"

        # The reply must still match the campaign's current video and rules.
        stale = self._refresh_if_stale(prior)
        if stale:
            return stale

        if prior["attempts"] >= MAX_SEND_ATTEMPTS:
            self.store.release(outbox_id, "failed", "too many attempts")
            self._send_failed_review(prior, "Gave up after repeated send failures.")
            return "failed"

        if not self.store.mark_attempt(outbox_id, self.owner):
            self.store.db.execute("UPDATE outbox SET status=?, lease_owner=NULL, lease_until=NULL "
                                  "WHERE id=? AND lease_owner=?", (back, outbox_id, self.owner))
            return "paused"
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

    def _refresh_if_stale(self, row: dict) -> str | None:
        """Hold or rebuild a reply composed under an older video or configuration.

        Runs after the reconcile check (which looks for the old text, the one that
        may already have been posted) and before any send. Mutates `row["text"]`
        when the reply is rebuilt; returns "stale" when it must not be sent now.
        """
        camp = self.store.get_campaign(self.cid)
        cfg = CampaignConfig.from_dict(json.loads(camp["config_json"]))
        oid, h = row["id"], cfg.config_hash()
        c = self.store.comment(row["comment_id"])
        # The comment's own video is the ground truth for where this reply would appear.
        origin = (c or {}).get("video_id") or row["video_id"]
        if origin is None or (row["purpose"] == "auto" and not row["config_hash"]):
            self.store.release(oid, "held", "origin unverifiable")
            self.store.add_review(self.cid, row["comment_id"], "unverified_reply",
                                  "The video or rule version behind this reply cannot be verified, so it was not "
                                  "sent. Check it, then post it yourself or dismiss it.", f"outbox {oid}", row["text"])
            self.store.event(self.cid, "reply_held_unverified", f"outbox {oid}")
            return "stale"
        if origin != cfg.video_id or (row["video_id"] and row["video_id"] != origin):
            self.store.release(oid, "held", "campaign video changed")
            self.store.add_review(self.cid, row["comment_id"], "stale_reply",
                                  f"This reply belongs to a comment on video {origin}, but the campaign now runs "
                                  f"on {cfg.video_id}, so it was not sent.", f"video {origin}", row["text"])
            self.store.event(self.cid, "reply_held_stale", f"outbox {oid}: video changed")
            return "stale"
        if row["purpose"] != "auto" or row["config_hash"] == h:
            return None
        new_text = route(c["text"], cfg).reply_text if c and c["text"] else ""
        if not new_text:
            self.store.release(oid, "cancelled", "rules changed; reply no longer applies")
            self.store.add_review(self.cid, row["comment_id"], "stale_reply",
                                  "The rules changed after this reply was queued and no longer produce an "
                                  "automatic reply, so it was not sent.", f"config {h}", row["text"])
            self.store.event(self.cid, "reply_cancelled_stale", f"outbox {oid}")
            return "stale"
        self.store.rewrite_reply(oid, new_text, h)
        if not self.auto_send:   # live hold: the creator approves the rebuilt text
            self.store.release(oid, "held", "rebuilt under new rules; awaiting approval")
            self.store.add_review(self.cid, row["comment_id"], "live_hold", LIVE_HOLD_REASON, f"config {h}", new_text)
            return "stale"
        row["text"], row["config_hash"] = new_text, h
        self.store.event(self.cid, "reply_rebuilt", f"outbox {oid}: recomposed with config {h}")
        return None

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
