"""The YouTube boundary. Everything above this module is shared by demo and live.

Both clients return the official Data API v3 JSON shapes, and the same
`parse_thread` / `parse_comment` functions read them, so the demo exercises
the same parsing, paging, error and reconciliation code as live mode.
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

API = "https://www.googleapis.com/youtube/v3"


# ---- errors --------------------------------------------------------------
class YouTubeError(Exception):
    reason = "error"


class QuotaExceeded(YouTubeError):
    """Daily quota exhausted (resets at midnight Pacific)."""
    reason = "quotaExceeded"


class RateLimited(YouTubeError):
    reason = "rateLimitExceeded"


class TransientError(YouTubeError):
    """Safe to retry: the request did not change anything (e.g. GET failed, 5xx before write)."""
    reason = "transient"


class AmbiguousSendError(YouTubeError):
    """A write timed out or the connection dropped; it may or may not have succeeded."""
    reason = "ambiguous"


class PermanentError(YouTubeError):
    """Will not succeed on retry (e.g. comment deleted, replies disabled, forbidden)."""


# ---- shared parsing ------------------------------------------------------
def parse_thread(item: dict) -> dict:
    sn = item["snippet"]
    top = sn["topLevelComment"]
    ts = top["snippet"]
    return {
        "thread_id": item["id"],
        "comment_id": top["id"],
        "video_id": sn.get("videoId"),
        "channel_id": sn.get("channelId"),
        "can_reply": sn.get("canReply", True),
        "total_reply_count": sn.get("totalReplyCount", 0),
        "author_channel_id": (ts.get("authorChannelId") or {}).get("value"),
        "author_name": ts.get("authorDisplayName"),
        # textOriginal is only guaranteed for the comment's own author; with
        # textFormat=plainText, textDisplay is the plain text for everyone else.
        "text": ts.get("textOriginal") or ts.get("textDisplay") or "",
        "published_at": ts["publishedAt"],
    }


def parse_comment(item: dict) -> dict:
    s = item["snippet"]
    return {
        "comment_id": item["id"],
        "parent_id": s.get("parentId"),
        "author_channel_id": (s.get("authorChannelId") or {}).get("value"),
        "text": s.get("textOriginal") or s.get("textDisplay") or "",
        "published_at": s.get("publishedAt"),
    }


# ---- live client ---------------------------------------------------------
class LiveYouTube:
    """Official YouTube Data API v3 over HTTPS with a creator OAuth token.

    Quota: commentThreads.list / comments.list / channels.list / videos.list
    = 1 unit each; comments.insert = 50 units. Default project quota 10,000/day.
    """

    def __init__(self, token_provider, timeout=20):
        self._token = token_provider       # callable -> access token (refreshes as needed)
        self.timeout = timeout

    def _request(self, method, path, params=None, body=None, write=False):
        url = f"{API}/{path}?{urllib.parse.urlencode(params or {})}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token()}")   # never logged
        req.add_header("Accept", "application/json")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise _map_http_error(e, write) from None
        except (socket.timeout, TimeoutError, ConnectionError, urllib.error.URLError) as e:
            if write:
                raise AmbiguousSendError(f"{type(e).__name__} during write") from None
            raise TransientError(f"{type(e).__name__}") from None

    def my_channel(self) -> dict:
        r = self._request("GET", "channels", {"part": "snippet", "mine": "true"})
        item = (r.get("items") or [None])[0]
        if not item:
            raise PermanentError("The authorised Google account has no YouTube channel.")
        return {"channel_id": item["id"], "title": item["snippet"]["title"]}

    def video(self, video_id) -> dict:
        r = self._request("GET", "videos", {"part": "snippet,contentDetails", "id": video_id})
        item = (r.get("items") or [None])[0]
        if not item:
            raise PermanentError(f"Video {video_id} not found or not visible to this account.")
        return {"video_id": item["id"], "title": item["snippet"]["title"],
                "channel_id": item["snippet"]["channelId"],
                "duration": item.get("contentDetails", {}).get("duration")}

    def list_threads(self, video_id, page_token=None, max_results=100) -> dict:
        params = {"part": "snippet", "videoId": video_id, "order": "time",
                  "maxResults": max_results, "textFormat": "plainText"}
        if page_token:
            params["pageToken"] = page_token
        return self._request("GET", "commentThreads", params)

    def list_replies(self, parent_id, page_token=None) -> dict:
        params = {"part": "snippet", "parentId": parent_id, "maxResults": 100, "textFormat": "plainText"}
        if page_token:
            params["pageToken"] = page_token
        return self._request("GET", "comments", params)

    def insert_reply(self, parent_id, text) -> dict:
        body = {"snippet": {"parentId": parent_id, "textOriginal": text}}
        return self._request("POST", "comments", {"part": "snippet"}, body, write=True)


def _map_http_error(e: urllib.error.HTTPError, write: bool) -> YouTubeError:
    try:
        payload = json.loads(e.read() or b"{}")
        errs = payload.get("error", {}).get("errors", [{}])
        reason = errs[0].get("reason", "") if errs else ""
        message = payload.get("error", {}).get("message", "")
    except Exception:
        reason, message = "", ""
    msg = f"HTTP {e.code} {reason}: {message}".strip()
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        return QuotaExceeded(msg)
    if reason in ("rateLimitExceeded", "userRateLimitExceeded") or e.code == 429:
        return RateLimited(msg)
    if e.code >= 500:
        # A 5xx on a write may still have been applied server-side.
        return AmbiguousSendError(msg) if write else TransientError(msg)
    return PermanentError(msg)


# ---- simulated client (demo only) ----------------------------------------
class SimYouTube:
    """A persistent stand-in for YouTube, used by the credential-free demo.

    State lives in its own SQLite file (separate from ReplyDesk's database and
    from live data) so restarts behave like the real service: comments and
    replies survive. Faults can be injected to exercise quota, timeout and
    "timed out after success" paths.
    """

    def __init__(self, path, channel_id="UCdemoDefinedgeSample", channel_title="Definedge Demo (fictional)"):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS videos(video_id TEXT PRIMARY KEY, title TEXT, channel_id TEXT);
            CREATE TABLE IF NOT EXISTS comments(
              id TEXT PRIMARY KEY, video_id TEXT, parent_id TEXT, author_channel_id TEXT,
              author_name TEXT, text TEXT, published_at TEXT, seq INTEGER);
            CREATE TABLE IF NOT EXISTS faults(name TEXT PRIMARY KEY, remaining INTEGER);
            CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, method TEXT, units INTEGER, ts TEXT);
        """)
        self.channel_id = channel_id
        self.channel_title = channel_title

    # -- test / demo controls (not part of the YouTube API) --
    def add_video(self, video_id, title):
        self.db.execute("INSERT OR REPLACE INTO videos VALUES(?,?,?)", (video_id, title, self.channel_id))

    def add_comment(self, video_id, author, text, author_channel_id=None, published_at=None) -> str:
        cid = "Ugw" + uuid.uuid4().hex[:20]
        seq = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM comments").fetchone()[0]
        ts = published_at or _now_iso()
        self.db.execute("INSERT INTO comments VALUES(?,?,?,?,?,?,?,?)",
                        (cid, video_id, None, author_channel_id or ("UCviewer" + uuid.uuid4().hex[:10]),
                         author, text, ts, seq))
        return cid

    def wipe(self):
        for t in ("videos", "comments", "faults", "calls"):
            self.db.execute(f"DELETE FROM {t}")

    def inject_fault(self, name, times=1):
        """name: quota_list | quota_insert | timeout_after_insert | timeout_before_insert | transient_list"""
        self.db.execute("INSERT OR REPLACE INTO faults VALUES(?,?)", (name, times))

    def replies_to(self, parent_id):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM comments WHERE parent_id=? ORDER BY seq", (parent_id,))]

    def all_replies(self):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM comments WHERE parent_id IS NOT NULL ORDER BY seq")]

    def quota_used(self):
        return self.db.execute("SELECT COALESCE(SUM(units),0) FROM calls").fetchone()[0]

    def _fault(self, name) -> bool:
        r = self.db.execute("UPDATE faults SET remaining=remaining-1 WHERE name=? AND remaining>0", (name,))
        return r.rowcount == 1

    def _call(self, method, units):
        self.db.execute("INSERT INTO calls(method,units,ts) VALUES(?,?,?)", (method, units, _now_iso()))

    # -- API surface (same shapes as LiveYouTube) --
    def my_channel(self):
        self._call("channels.list", 1)
        return {"channel_id": self.channel_id, "title": self.channel_title}

    def video(self, video_id):
        self._call("videos.list", 1)
        r = self.db.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
        if not r:
            raise PermanentError(f"Video {video_id} not found")
        return {"video_id": r["video_id"], "title": r["title"], "channel_id": r["channel_id"], "duration": None}

    def list_threads(self, video_id, page_token=None, max_results=100):
        self._call("commentThreads.list", 1)
        if self._fault("quota_list"):
            raise QuotaExceeded("HTTP 403 quotaExceeded (simulated)")
        if self._fault("transient_list"):
            raise TransientError("HTTP 503 backendError (simulated)")
        if page_token and self._fault("transient_list_next_page"):
            raise TransientError("HTTP 503 backendError on a later page (simulated)")
        if page_token and self._fault("crash_next_page"):
            os._exit(77)   # simulate the worker process being killed mid-scan (no cleanup runs)
        if page_token and self._fault("invalid_page_token"):
            raise PermanentError("HTTP 400 invalidPageToken (simulated)")
        offset = int(page_token or 0)
        rows = self.db.execute(
            "SELECT * FROM comments WHERE video_id=? AND parent_id IS NULL ORDER BY seq DESC LIMIT ? OFFSET ?",
            (video_id, max_results + 1, offset)).fetchall()
        items = []
        for r in rows[:max_results]:
            n = self.db.execute("SELECT COUNT(*) FROM comments WHERE parent_id=?", (r["id"],)).fetchone()[0]
            items.append({
                "kind": "youtube#commentThread", "id": r["id"],
                "snippet": {
                    "channelId": self.channel_id, "videoId": video_id, "canReply": True,
                    "totalReplyCount": n, "isPublic": True,
                    "topLevelComment": {"kind": "youtube#comment", "id": r["id"], "snippet": {
                        "authorDisplayName": r["author_name"],
                        "authorChannelId": {"value": r["author_channel_id"]},
                        "textDisplay": r["text"], "publishedAt": r["published_at"]}}}})
        resp = {"kind": "youtube#commentThreadListResponse", "items": items}
        if len(rows) > max_results:
            resp["nextPageToken"] = str(offset + max_results)
        return resp

    def list_replies(self, parent_id, page_token=None):
        self._call("comments.list", 1)
        items = [{"kind": "youtube#comment", "id": r["id"], "snippet": {
            "parentId": parent_id, "authorChannelId": {"value": r["author_channel_id"]},
            "textOriginal": r["text"], "textDisplay": r["text"], "publishedAt": r["published_at"]}}
            for r in self.replies_to(parent_id)]
        return {"kind": "youtube#commentListResponse", "items": items}

    def insert_reply(self, parent_id, text):
        self._call("comments.insert", 50)
        if self._fault("quota_insert"):
            raise QuotaExceeded("HTTP 403 quotaExceeded (simulated)")
        if self._fault("timeout_before_insert"):
            raise AmbiguousSendError("timeout (simulated; reply NOT stored)")
        parent = self.db.execute("SELECT video_id FROM comments WHERE id=?", (parent_id,)).fetchone()
        if not parent:
            raise PermanentError("HTTP 404 parentCommentNotFound (simulated)")
        rid = f"{parent_id}.{uuid.uuid4().hex[:12]}"
        seq = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM comments").fetchone()[0]
        ts = _now_iso()
        self.db.execute("INSERT INTO comments VALUES(?,?,?,?,?,?,?,?)",
                        (rid, parent["video_id"], parent_id, self.channel_id, self.channel_title, text, ts, seq))
        if self._fault("timeout_after_insert"):
            raise AmbiguousSendError("timeout (simulated; reply WAS stored)")
        return {"kind": "youtube#comment", "id": rid, "snippet": {
            "parentId": parent_id, "authorChannelId": {"value": self.channel_id},
            "textOriginal": text, "publishedAt": ts}}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
