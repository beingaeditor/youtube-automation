"""Campaign lifecycle, authorisation summary and review actions.

The dashboard and CLI call this; the engine does the per-cycle work.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import CampaignConfig, ConfigError
from .engine import Engine
from .router import pdf_instructions
from .store import Store, iso, utcnow
from .youtube import YouTubeError


class ServiceError(Exception):
    pass


class Service:
    def __init__(self, mode: str, db_path: str, yt_factory, auto_send: bool):
        self.mode = mode
        self.db_path = db_path
        self._yt_factory = yt_factory      # callable -> YouTube client (one per thread)
        self.auto_send = auto_send
        self._local = threading.local()
        self._clip_lock = threading.Lock()

    # one SQLite connection + client per thread
    @property
    def store(self) -> Store:
        if not hasattr(self._local, "store"):
            self._local.store = Store(self.db_path)
        return self._local.store

    @property
    def yt(self):
        if not hasattr(self._local, "yt"):
            self._local.yt = self._yt_factory()
        return self._local.yt

    def campaign(self) -> dict | None:
        return self.store.get_campaign()

    def config(self) -> CampaignConfig | None:
        c = self.campaign()
        return CampaignConfig.from_dict(json.loads(c["config_json"])) if c else None

    # ---- configuration --------------------------------------------------
    def save_config(self, data: dict) -> dict:
        try:
            cfg = CampaignConfig.from_dict(data)
        except (ConfigError, TypeError, ValueError) as e:
            raise ServiceError(str(e)) from None
        camp = self.campaign()
        blob = json.dumps(cfg.to_dict(), ensure_ascii=False)
        if camp is None:
            self.store.create_campaign(self.mode, blob, cfg.config_hash())
            return {"saved": True}
        changed = cfg.config_hash() != camp["config_hash"]
        self.store.update_config(camp["id"], blob, cfg.config_hash())
        if changed and camp["status"] == "active":
            # New rules have not been authorised: stop sending until the creator re-confirms.
            self.store.set_status(camp["id"], "paused")
            self.store.event(camp["id"], "paused", "configuration changed; re-authorise to resume")
            return {"saved": True, "paused": True}
        return {"saved": True}

    # ---- authorisation --------------------------------------------------
    def authorization_summary(self) -> dict:
        cfg = self.config()
        camp = self.campaign()
        if not cfg:
            return {}
        samples = []
        for t in cfg.triggers:
            samples.append({
                "trigger": t.id, "pdf_name": t.pdf_name,
                "active_type": cfg.video_type,
                "long": pdf_instructions(t, "long") if t.destination_url else None,
                "short": pdf_instructions(t, "short") if t.profile_label else None,
            })
        return {
            "mode": self.mode,
            "channel": {"id": cfg.channel_id, "title": cfg.channel_title},
            "video": {"id": cfg.video_id, "title": cfg.video_title, "type": cfg.video_type},
            "start_at": cfg.start_at or "when you press Start",
            "poll_interval_s": cfg.poll_interval_s,
            "auto_send": self.auto_send,
            "answers": [{"id": k.id, "kind": k.kind, "question": k.question, "answer": k.answer}
                        for k in cfg.knowledge],
            "triggers": [{"id": t.id, "pdf_name": t.pdf_name, "keywords": t.keywords, "phrases": t.phrases,
                          "destination": (f"Channel profile link “{t.profile_label}”"
                                          if cfg.video_type == "short" else t.destination_url)}
                         for t in cfg.triggers],
            "sample_replies": samples,
            "statement": (
                f"I authorise ReplyDesk to read new top-level comments on “{cfg.video_title}” and "
                f"{'post' if self.auto_send else 'prepare'} public replies as “{cfg.channel_title}”, "
                "using only the approved answers and PDF reply wording listed here."
                + ("" if self.auto_send else " Each reply waits for my approval before it is posted.")),
            "config_hash": cfg.config_hash(),
            "authorized": bool(camp and camp["authorized_hash"] == cfg.config_hash()),
            "authorized_at": camp and camp["authorized_at"],
        }

    def _verify_ownership(self, cfg: CampaignConfig):
        """The signed-in channel must be the configured channel and must own the video.
        Used by Start and by every re-authorisation; any failure raises ServiceError."""
        try:
            me = self.yt.my_channel()
            vid = self.yt.video(cfg.video_id)
        except YouTubeError as e:
            raise ServiceError(f"Could not verify the channel and video: {e}") from None
        if me["channel_id"] != cfg.channel_id:
            raise ServiceError(f"Signed-in channel {me['channel_id']} does not match the configured channel "
                               f"{cfg.channel_id}.")
        if vid["channel_id"] != me["channel_id"]:
            raise ServiceError("That video is not owned by the signed-in channel.")
        return me, vid

    def _clip_directory(self, video_id: str) -> Path:
        return Path(self.db_path).resolve().parent / "clips" / video_id

    def create_campaign_clip(self, expected_video_id: str):
        """Export the best moment from the configured live campaign video."""
        from .clips import create_best_clip, ingest_source

        if self.mode != "live":
            raise ServiceError("Clipping needs a live campaign video.")
        cfg = self.config()
        if not cfg or not re.fullmatch(r"[A-Za-z0-9_-]{11}", cfg.video_id):
            raise ServiceError("Save the campaign's YouTube video first.")
        if cfg.video_id != expected_video_id:
            raise ServiceError("The campaign video changed. Refresh and try again.")
        if not self._clip_lock.acquire(blocking=False):
            raise ServiceError("A clip is already being generated. Wait for it to finish.")
        try:
            self._verify_ownership(cfg)
            with TemporaryDirectory(prefix="replydesk-clip-") as directory:
                source = ingest_source(f"https://www.youtube.com/watch?v={cfg.video_id}", directory,
                                       cookies_file=os.environ.get("REPLYDESK_CLIP_COOKIES") or None)
                return create_best_clip(source, self._clip_directory(cfg.video_id),
                                        model_size=os.environ.get("REPLYDESK_CLIP_MODEL") or "small")
        finally:
            self._clip_lock.release()

    def campaign_clip_file(self, video_id: str, filename: str) -> Path | None:
        if self.mode != "live" or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return None
        cfg = self.config()
        if cfg and cfg.video_id == video_id and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.mp4", filename):
            path = self._clip_directory(video_id) / filename
            if path.is_file():
                return path
        return None

    def start(self, confirm_hash: str) -> dict:
        camp, cfg = self.campaign(), self.config()
        if not camp:
            raise ServiceError("Save a configuration first.")
        if camp["status"] == "active":
            return {"status": "active"}
        if confirm_hash != cfg.config_hash():
            raise ServiceError("The configuration changed since you reviewed it. Review and confirm again.")
        self._verify_ownership(cfg)
        start_at = cfg.start_at or iso(utcnow())
        auth = self.authorization_summary()
        self.store.set_status(camp["id"], "active", start_at=camp["start_at"] or start_at,
                              authorized_hash=cfg.config_hash(), authorized_at=iso(utcnow()),
                              authorization_json=json.dumps(auth, ensure_ascii=False), next_poll_after=None)
        self.store.event(camp["id"], "started", f"authorised config {cfg.config_hash()}; "
                                                f"processing comments from {camp['start_at'] or start_at}")
        return {"status": "active", "start_at": camp["start_at"] or start_at}

    def pause(self) -> dict:
        camp = self.campaign()
        if camp and camp["status"] == "active":
            self.store.set_status(camp["id"], "paused")
            self.store.event(camp["id"], "paused", "paused by creator")
        return {"status": "paused"}

    def resume(self, confirm_hash: str | None = None) -> dict:
        camp, cfg = self.campaign(), self.config()
        if not camp or camp["status"] != "paused":
            raise ServiceError("Only a paused campaign can be resumed.")
        if camp["authorized_hash"] != cfg.config_hash():
            if confirm_hash != cfg.config_hash():
                raise ServiceError("Rules changed while paused. Review the authorisation and confirm to resume.")
            # Same check as Start: a changed video or channel must still be owned. On failure the
            # campaign stays paused and the new rules stay unauthorised.
            self._verify_ownership(cfg)
            self.store.set_status(camp["id"], "paused", authorized_hash=cfg.config_hash(),
                                  authorized_at=iso(utcnow()),
                                  authorization_json=json.dumps(self.authorization_summary(), ensure_ascii=False))
        self.store.set_status(camp["id"], "active")
        self.store.event(camp["id"], "resumed", "resumed by creator")
        return {"status": "active"}

    # ---- engine ---------------------------------------------------------
    def engine(self, **kw) -> Engine:
        return Engine(self.store, self.yt, self.campaign()["id"], self.auto_send, **kw)

    def cycle(self) -> dict:
        if not self.campaign():
            return {"skipped": "no campaign"}
        return self.engine().cycle()

    # ---- review queue ---------------------------------------------------
    def review_reply(self, rid: int, text: str) -> dict:
        """Creator approves/writes a reply for a review item. Sent by the engine (respects pause)."""
        text = (text or "").strip()
        r = self.store.get_review(rid)
        if not r or r["status"] != "open":
            raise ServiceError("Review item is not open.")
        if not text:
            raise ServiceError("Write a reply first.")
        cfg, camp = self.config(), self.campaign()
        # A public reply may only go out on the video the campaign is currently authorised for.
        comment = self.store.comment(r["comment_id"]) or {}
        origin = r.get("video_id") or comment.get("video_id")
        try:
            authorised = json.loads(camp["authorization_json"] or "{}").get("video", {}).get("id")
        except ValueError:
            authorised = None
        if origin is None:
            raise ServiceError("Cannot verify which video this comment is on. Reply on YouTube directly, "
                               "or dismiss it.")
        if origin != cfg.video_id or (authorised and origin != authorised):
            raise ServiceError(f"This comment is on video {origin}, but the campaign is authorised for "
                               f"{authorised or cfg.video_id}. Reply on YouTube directly, or dismiss it.")
        if r["kind"] == "live_hold":
            # The creator approved this exact text under the current rules.
            self.store.db.execute(
                "UPDATE outbox SET status='pending', text=?, config_hash=? WHERE comment_id=? AND purpose='auto' "
                "AND status='held'", (text, cfg.config_hash(), r["comment_id"]))
        else:
            self.store.enqueue_reply(r["campaign_id"], r["comment_id"], f"review:{rid}", r["comment_id"], text,
                                     video_id=origin)
        self.store.resolve_review(rid, "replied")
        self.store.event(r["campaign_id"], "review_replied", f"review {rid}")
        return {"queued": True}

    def review_dismiss(self, rid: int) -> dict:
        r = self.store.get_review(rid)
        if not r or r["status"] != "open":
            raise ServiceError("Review item is not open.")
        if r["kind"] == "live_hold":
            self.store.db.execute("UPDATE outbox SET status='cancelled' WHERE comment_id=? AND purpose='auto' "
                                  "AND status='held'", (r["comment_id"],))
        self.store.resolve_review(rid, "dismissed")
        self.store.event(r["campaign_id"], "review_dismissed", f"review {rid}")
        return {"dismissed": True}

    # ---- reporting ------------------------------------------------------
    def state(self) -> dict:
        camp = self.campaign()
        if not camp:
            return {"mode": self.mode, "campaign": None}
        cid = camp["id"]
        counts = {r["status"]: r["n"] for r in self.store._all(
            "SELECT status, COUNT(*) n FROM outbox WHERE campaign_id=? GROUP BY status", cid)}
        return {
            "mode": self.mode,
            "auto_send": self.auto_send,
            "campaign": {k: camp[k] for k in ("id", "status", "start_at", "authorized_at", "last_poll_at",
                                              "last_poll_status", "next_poll_after", "config_hash",
                                              "authorized_hash")},
            "config": json.loads(camp["config_json"]),
            "authorization": self.authorization_summary(),
            "outbox_counts": counts,
            "reviews": self.store.open_reviews(cid),
            "activity": self.store.activity(cid),
            "events": self.store.events(cid),
        }
