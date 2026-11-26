"""SQLite persistence: campaigns, comments, decisions, outbox, review queue, events.

Duplicate prevention lives here:
  * comments.comment_id is the primary key -> a re-fetched comment is a no-op.
  * outbox has UNIQUE(comment_id, purpose) -> at most one automatic reply per
    comment, and at most one creator reply per review item, ever.
  * claims use BEGIN IMMEDIATE + a lease so overlapping runs (threads or
    processes) cannot send the same row twice.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
  id INTEGER PRIMARY KEY,
  mode TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',          -- draft | active | paused
  config_json TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  authorized_hash TEXT,
  authorized_at TEXT,
  authorization_json TEXT,
  start_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_poll_at TEXT,
  last_poll_status TEXT,
  next_poll_after TEXT,
  poll_lease_owner TEXT,
  poll_lease_until TEXT,
  scan_incomplete INTEGER NOT NULL DEFAULT 0,    -- 1 = gaps remain (see scan_gaps)
  scan_gaps TEXT                                 -- JSON [{token, floor}]: unfinished walks to resume
);
CREATE TABLE IF NOT EXISTS comments (
  comment_id TEXT PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  thread_id TEXT NOT NULL,
  video_id TEXT,                                 -- video the comment was posted on
  author_channel_id TEXT,
  author_name TEXT,
  text TEXT,
  published_at TEXT NOT NULL,
  can_reply INTEGER NOT NULL DEFAULT 1,
  fetched_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new',            -- new | routed | ignored_own
  outcome TEXT,
  decision_json TEXT,
  config_hash TEXT,
  routed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_comments_campaign ON comments(campaign_id, published_at);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  comment_id TEXT NOT NULL,
  purpose TEXT NOT NULL,                         -- auto | review:<id>
  parent_id TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',        -- pending | sending | unknown | sent | failed | held
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_until TEXT,
  last_attempt_at TEXT,
  last_error TEXT,
  reply_id TEXT,
  sent_via TEXT,                                 -- posted | reconciled
  created_at TEXT NOT NULL,
  sent_at TEXT,
  config_hash TEXT,                              -- configuration that composed this text
  video_id TEXT,                                 -- campaign video when queued
  UNIQUE(comment_id, purpose)
);
CREATE TABLE IF NOT EXISTS reviews (
  id INTEGER PRIMARY KEY,
  campaign_id INTEGER NOT NULL,
  comment_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  clause TEXT,
  reason TEXT NOT NULL,
  draft_text TEXT,
  video_id TEXT,                                 -- video of the comment under review
  status TEXT NOT NULL DEFAULT 'open',           -- open | replied | dismissed
  created_at TEXT NOT NULL,
  resolved_at TEXT,
  UNIQUE(comment_id, kind, clause)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  campaign_id INTEGER,
  kind TEXT NOT NULL,
  detail TEXT
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)  # autocommit; explicit txns
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Add columns introduced after the first release to existing databases."""
        for table, col, decl in (("campaigns", "scan_incomplete", "INTEGER NOT NULL DEFAULT 0"),
                                 ("campaigns", "scan_gaps", "TEXT"),
                                 ("comments", "video_id", "TEXT"), ("reviews", "video_id", "TEXT"),
                                 ("outbox", "config_hash", "TEXT"), ("outbox", "video_id", "TEXT")):
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        self._backfill()

    def _backfill(self):
        """Recover the video and rule version of rows written before those columns existed,
        and hold any queued reply whose origin still cannot be verified. Idempotent."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # Rule version of an automatic reply = the version that routed its comment.
            self.db.execute(
                "UPDATE outbox SET config_hash=(SELECT c.config_hash FROM comments c "
                "WHERE c.comment_id=outbox.comment_id) WHERE config_hash IS NULL AND purpose='auto'")
            # A comment's video, from the configuration version that routed it. The config hash
            # covers the video ID, so a hash still on record (current or authorised) pins the video.
            for camp in self.db.execute("SELECT id, config_hash, config_json, authorization_json "
                                        "FROM campaigns").fetchall():
                known = {}
                try:
                    known[camp["config_hash"]] = json.loads(camp["config_json"])["video_id"]
                except (TypeError, ValueError, KeyError):
                    pass
                try:
                    auth = json.loads(camp["authorization_json"] or "{}")
                    if auth.get("config_hash") and auth.get("video", {}).get("id"):
                        known[auth["config_hash"]] = auth["video"]["id"]
                except (TypeError, ValueError, AttributeError):
                    pass
                for h, vid in known.items():
                    self.db.execute("UPDATE comments SET video_id=? WHERE campaign_id=? AND video_id IS NULL "
                                    "AND config_hash=?", (vid, camp["id"], h))
            for table in ("outbox", "reviews"):
                self.db.execute(f"UPDATE {table} SET video_id=(SELECT c.video_id FROM comments c "
                                f"WHERE c.comment_id={table}.comment_id) WHERE video_id IS NULL")
            # Still unverifiable and not yet sent: hold for the creator instead of guessing.
            rows = self.db.execute(
                "SELECT id, campaign_id, comment_id, text, status FROM outbox "
                "WHERE status IN ('pending','unknown','sending') "
                "AND (video_id IS NULL OR (purpose='auto' AND config_hash IS NULL))").fetchall()
            for r in rows:
                self.db.execute("UPDATE outbox SET status='held', lease_owner=NULL, lease_until=NULL, "
                                "last_error='queued before upgrade; origin unverifiable' WHERE id=?", (r["id"],))
                maybe = (" A send attempt timed out, so it may already be on YouTube: check the thread first."
                         if r["status"] != "pending" else "")
                self.db.execute(
                    "INSERT OR IGNORE INTO reviews(campaign_id,comment_id,kind,clause,reason,draft_text,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (r["campaign_id"], r["comment_id"], "unverified_reply", f"outbox {r['id']}",
                     "This reply was queued before an upgrade and its video or rule version cannot be verified, "
                     "so it was not sent." + maybe, r["text"], iso(utcnow())))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def close(self):
        self.db.close()

    # ---- helpers --------------------------------------------------------
    def _one(self, sql, *args):
        r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    def _all(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def event(self, campaign_id, kind, detail=""):
        self.db.execute("INSERT INTO events(ts,campaign_id,kind,detail) VALUES(?,?,?,?)",
                        (iso(utcnow()), campaign_id, kind, detail if isinstance(detail, str) else json.dumps(detail)))

    # ---- campaigns ------------------------------------------------------
    def get_campaign(self, cid=None):
        if cid is None:
            return self._one("SELECT * FROM campaigns ORDER BY id DESC LIMIT 1")
        return self._one("SELECT * FROM campaigns WHERE id=?", cid)

    def campaign_status(self, cid) -> str | None:
        """Fresh read used immediately before every send."""
        r = self.db.execute("SELECT status FROM campaigns WHERE id=?", (cid,)).fetchone()
        return r[0] if r else None

    def create_campaign(self, mode, config_json, config_hash) -> int:
        now = iso(utcnow())
        cur = self.db.execute(
            "INSERT INTO campaigns(mode,status,config_json,config_hash,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)", (mode, "draft", config_json, config_hash, now, now))
        return cur.lastrowid

    def update_config(self, cid, config_json, config_hash):
        self.db.execute("UPDATE campaigns SET config_json=?, config_hash=?, updated_at=? WHERE id=?",
                        (config_json, config_hash, iso(utcnow()), cid))

    def set_status(self, cid, status, **extra):
        cols = {"status": status, "updated_at": iso(utcnow()), **extra}
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE campaigns SET {sets} WHERE id=?", (*cols.values(), cid))

    def set_poll_result(self, cid, status, next_after=None):
        self.db.execute("UPDATE campaigns SET last_poll_at=?, last_poll_status=?, next_poll_after=? WHERE id=?",
                        (iso(utcnow()), status, next_after, cid))

    def acquire_poll_lease(self, cid, owner, seconds=300) -> bool:
        now = utcnow()
        cur = self.db.execute(
            "UPDATE campaigns SET poll_lease_owner=?, poll_lease_until=? WHERE id=? AND "
            "(poll_lease_owner IS NULL OR poll_lease_owner=? OR poll_lease_until < ?)",
            (owner, iso(now + timedelta(seconds=seconds)), cid, owner, iso(now)))
        return cur.rowcount == 1

    def release_poll_lease(self, cid, owner):
        self.db.execute("UPDATE campaigns SET poll_lease_owner=NULL, poll_lease_until=NULL "
                        "WHERE id=? AND poll_lease_owner=?", (cid, owner))

    # ---- comments -------------------------------------------------------
    def insert_comment(self, cid, c: dict, status="new") -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO comments(comment_id,campaign_id,thread_id,video_id,author_channel_id,"
            "author_name,text,published_at,can_reply,fetched_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (c["comment_id"], cid, c["thread_id"], c.get("video_id"), c.get("author_channel_id"),
             c.get("author_name"), c.get("text"), c["published_at"], 1 if c.get("can_reply", True) else 0,
             iso(utcnow()), status))
        return cur.rowcount == 1

    def commit_page(self, cid, rows, gaps: list) -> int:
        """Store one page of comments together with the scan position after it, atomically.

        rows: [(comment dict, is_own_comment)]. gaps: every walk still open after this page.
        A worker killed mid-page rolls the whole page back and leaves the previous position,
        so a partly imported page can never look like a finished scan. Returns new viewer comments.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            new = 0
            for c, own in rows:
                if self.insert_comment(cid, c, "ignored_own" if own else "new") and not own:
                    new += 1
            self.db.execute("UPDATE campaigns SET scan_gaps=?, scan_incomplete=? WHERE id=?",
                            (json.dumps(gaps) if gaps else None, 1 if gaps else 0, cid))
            self.db.execute("COMMIT")
            return new
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def newest_comment_time(self, cid) -> str | None:
        """Newest stored publishedAt (all from the API, so one string format)."""
        r = self.db.execute("SELECT MAX(published_at) FROM comments WHERE campaign_id=?", (cid,)).fetchone()
        return r[0]

    def known_comment(self, comment_id) -> bool:
        return self.db.execute("SELECT 1 FROM comments WHERE comment_id=?", (comment_id,)).fetchone() is not None

    def new_comments(self, cid):
        return self._all("SELECT * FROM comments WHERE campaign_id=? AND status='new' ORDER BY published_at", cid)

    def save_decision(self, comment_id, outcome, decision: dict, config_hash,
                      outbox_text=None, parent_id=None, outbox_status="pending", reviews=(), video_id=None):
        """Persist the decision, its outbox row and review items atomically."""
        now = iso(utcnow())
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT status, campaign_id, video_id FROM comments WHERE comment_id=?",
                                  (comment_id,)).fetchone()
            if row is None or row["status"] != "new":   # another run already routed it
                self.db.execute("ROLLBACK")
                return False
            cid = row["campaign_id"]
            self.db.execute("UPDATE comments SET status='routed', outcome=?, decision_json=?, config_hash=?, "
                            "routed_at=? WHERE comment_id=?",
                            (outcome, json.dumps(decision, ensure_ascii=False), config_hash, now, comment_id))
            if outbox_text:
                self.db.execute(
                    "INSERT OR IGNORE INTO outbox(campaign_id,comment_id,purpose,parent_id,text,status,created_at,"
                    "config_hash,video_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (cid, comment_id, "auto", parent_id, outbox_text, outbox_status, now, config_hash, video_id))
            for r in reviews:
                self.db.execute(
                    "INSERT OR IGNORE INTO reviews(campaign_id,comment_id,kind,clause,reason,draft_text,created_at,"
                    "video_id) VALUES(?,?,?,?,?,?,?,?)",
                    (cid, comment_id, r["kind"], r.get("clause", ""), r["reason"], r.get("draft_text"), now,
                     row["video_id"]))
            self.db.execute("COMMIT")
            return True
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    # ---- outbox ---------------------------------------------------------
    def enqueue_reply(self, cid, comment_id, purpose, parent_id, text, status="pending",
                      config_hash=None, video_id=None) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO outbox(campaign_id,comment_id,purpose,parent_id,text,status,created_at,"
            "config_hash,video_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, comment_id, purpose, parent_id, text, status, iso(utcnow()), config_hash, video_id))
        return cur.rowcount == 1

    def comment(self, comment_id):
        return self._one("SELECT * FROM comments WHERE comment_id=?", comment_id)

    def rewrite_reply(self, outbox_id, text, config_hash):
        """Replace a queued reply's text with one composed from the current configuration."""
        self.db.execute("UPDATE outbox SET text=?, config_hash=? WHERE id=?", (text, config_hash, outbox_id))

    def add_review(self, cid, comment_id, kind, reason, clause="", draft_text=None) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO reviews(campaign_id,comment_id,kind,clause,reason,draft_text,created_at,video_id) "
            "VALUES(?,?,?,?,?,?,?,(SELECT video_id FROM comments WHERE comment_id=?))",
            (cid, comment_id, kind, clause, reason, draft_text, iso(utcnow()), comment_id))
        return cur.rowcount == 1

    def set_scan_gaps(self, cid, gaps: list):
        self.db.execute("UPDATE campaigns SET scan_gaps=?, scan_incomplete=? WHERE id=?",
                        (json.dumps(gaps) if gaps else None, 1 if gaps else 0, cid))

    def sendable(self, cid):
        now = iso(utcnow())
        return self._all(
            "SELECT * FROM outbox WHERE campaign_id=? AND (status IN ('pending','unknown') OR "
            "(status='sending' AND lease_until < ?)) ORDER BY id", cid, now)

    def claim(self, outbox_id, owner, lease_s=120):
        """Atomically claim one row. Returns the row (with its prior status) or None."""
        now = utcnow()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            ok = row is not None and (row["status"] in ("pending", "unknown") or
                                      (row["status"] == "sending" and row["lease_until"] < iso(now)))
            if not ok:
                self.db.execute("ROLLBACK")
                return None
            prior = dict(row)
            # A stale 'sending' row may have reached YouTube before the process died.
            if prior["status"] == "sending":
                prior["status"] = "unknown"
            self.db.execute("UPDATE outbox SET status='sending', lease_owner=?, lease_until=? WHERE id=?",
                            (owner, iso(now + timedelta(seconds=lease_s)), outbox_id))
            self.db.execute("COMMIT")
            return prior
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def mark_attempt(self, outbox_id, owner):
        return self.db.execute(
            "UPDATE outbox SET attempts=attempts+1, last_attempt_at=? WHERE id=? AND lease_owner=? "
            "AND campaign_id IN (SELECT id FROM campaigns WHERE status='active')",
            (iso(utcnow()), outbox_id, owner)).rowcount == 1

    def release(self, outbox_id, status, error=None):
        self.db.execute("UPDATE outbox SET status=?, lease_owner=NULL, lease_until=NULL, last_error=? WHERE id=?",
                        (status, error, outbox_id))

    def mark_sent(self, outbox_id, reply_id, via):
        self.db.execute("UPDATE outbox SET status='sent', reply_id=?, sent_via=?, sent_at=?, lease_owner=NULL, "
                        "lease_until=NULL, last_error=NULL WHERE id=?", (reply_id, via, iso(utcnow()), outbox_id))

    # ---- reviews --------------------------------------------------------
    def open_reviews(self, cid):
        return self._all(
            "SELECT r.*, c.text AS comment_text, c.author_name, c.thread_id FROM reviews r "
            "JOIN comments c USING(comment_id) WHERE r.campaign_id=? AND r.status='open' ORDER BY r.id", cid)

    def get_review(self, rid):
        return self._one("SELECT * FROM reviews WHERE id=?", rid)

    def resolve_review(self, rid, status):
        self.db.execute("UPDATE reviews SET status=?, resolved_at=? WHERE id=?", (status, iso(utcnow()), rid))

    # ---- reporting ------------------------------------------------------
    def activity(self, cid, limit=200):
        rows = self._all("SELECT * FROM comments WHERE campaign_id=? ORDER BY published_at DESC LIMIT ?",
                         cid, limit)
        out = {r["comment_id"]: r for r in rows}
        for r in rows:
            r["decision"] = json.loads(r.pop("decision_json") or "null")
            r["replies"] = []
            r["reviews"] = []
        if out:
            marks = ",".join("?" * len(out))
            for o in self._all(f"SELECT * FROM outbox WHERE comment_id IN ({marks}) ORDER BY id", *out):
                out[o["comment_id"]]["replies"].append(o)
            for v in self._all(f"SELECT * FROM reviews WHERE comment_id IN ({marks}) ORDER BY id", *out):
                out[v["comment_id"]]["reviews"].append(v)
        return rows

    def events(self, cid, limit=50):
        return self._all("SELECT * FROM events WHERE campaign_id=? ORDER BY id DESC LIMIT ?", cid, limit)

    def wipe(self):
        """Clear this mode's database as one operation."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for t in ("events", "reviews", "outbox", "comments", "campaigns"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def purge_older_than(self, days=30) -> int:
        """YouTube API policy III.E.4.c: delete stored API data after 30 days.
        Keeps comment IDs and decisions (needed to prevent duplicate replies);
        clears the viewer's text and display name."""
        cutoff = iso(utcnow() - timedelta(days=days))
        rows = self._all("SELECT comment_id, decision_json FROM comments WHERE fetched_at < ? "
                         "AND text IS NOT NULL", cutoff)
        for r in rows:
            d = json.loads(r["decision_json"] or "{}")
            # Reasons can quote the viewer's words ("Missing information about: ...").
            for q in d.get("questions", []):
                q["clause"] = q["reason"] = None
            for m in d.get("pdf_matches", []):
                m["clause"] = None
            for s in d.get("sources", []):
                s["for"] = None
            for v in d.get("reviews", []):
                v["clause"], v["reason"] = None, v.get("kind")
            self.db.execute("UPDATE comments SET text=NULL, author_name=NULL, decision_json=? WHERE comment_id=?",
                            (json.dumps(d), r["comment_id"]))
            self.db.execute("UPDATE reviews SET clause=NULL, reason='(details removed after retention period)' "
                            "WHERE comment_id=?", (r["comment_id"],))
        return len(rows)


def new_owner() -> str:
    return f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
