"""Local creator dashboard (127.0.0.1 only) + background poller."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .app import ROOT, data_dir, sim_for
from .demo import DEMO_CHANNEL_TITLE, seed
from .service import Service, ServiceError
from .store import parse_iso, utcnow

log = logging.getLogger("replydesk")
STATIC = os.path.join(ROOT, "static")


class Poller(threading.Thread):
    """Runs one engine cycle whenever the campaign is active and the interval has elapsed."""

    def __init__(self, svc: Service):
        super().__init__(daemon=True)
        self.svc = svc
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                camp = self.svc.campaign()
                if camp and camp["status"] == "active":
                    interval = json.loads(camp["config_json"]).get("poll_interval_s", 60)
                    last = camp["last_poll_at"]
                    if not last or (utcnow() - parse_iso(last)).total_seconds() >= interval:
                        r = self.svc.cycle()
                        if r.get("fetched") or r.get("sent"):
                            log.info("cycle: %s", r)
            except Exception:
                log.exception("poll cycle failed")   # never crash the poller; retried next tick
            self.stop.wait(1.0)


def make_handler(svc: Service, base_url: str):
    mode = svc.mode
    dd = data_dir(mode)

    class H(BaseHTTPRequestHandler):
        server_version = "ReplyDesk"

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        # ---- helpers ----
        def _send(self, code, body: bytes, ctype, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode(), "application/json")

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _clip_download(self, path):
            try:
                source = path.open("rb")
            except FileNotFoundError:
                return self._send(404, b"not found", "text/plain")
            with source:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    shutil.copyfileobj(source, self.wfile)

        # ---- GET ----
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html", "/privacy"):
                with open(os.path.join(STATIC, "privacy.html" if path == "/privacy" else "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/state":
                st = svc.state()
                if mode == "demo" and st.get("campaign"):
                    sim = sim_for(dd)
                    st["youtube_view"] = {"replies": sim.all_replies(), "quota_units": sim.quota_used()}
                    st["demo_profile_url"] = f"{base_url}/demo/channel"
                return self._json(st)
            clip = re.fullmatch(r"/api/clip/([^/]+)/([^/]+)", path)
            if clip and (file := svc.campaign_clip_file(*clip.groups())):
                return self._clip_download(file)
            m = re.fullmatch(r"/files/([A-Za-z0-9._-]+\.pdf)", path)
            if m and mode == "demo":
                fp = os.path.join(dd, "files", m.group(1))
                if os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        return self._send(200, f.read(), "application/pdf",
                                          {"Content-Disposition": f'inline; filename="{m.group(1)}"'})
                return self._send(404, b"not found", "text/plain")
            if path == "/demo/channel" and mode == "demo":
                return self._send(200, _profile_page(svc).encode(), "text/html; charset=utf-8")
            self._send(404, b"not found", "text/plain")

        # ---- POST ----
        def do_POST(self):
            # Local-only tool: refuse cross-site form posts.
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._json({"error": "JSON required"}, 415)
            origin = self.headers.get("Origin")
            if origin and origin.rstrip("/") != base_url.rstrip("/"):
                return self._json({"error": "cross-origin request refused"}, 403)
            path = self.path.split("?")[0]
            try:
                body = self._body()
                if mode == "live" and path == "/api/clip":
                    video_id = body.get("video_id")
                    clip = svc.create_campaign_clip(video_id)
                    return self._json({**asdict(clip), "download_url": f"/api/clip/{video_id}/{clip.path.name}"})
                if path == "/api/config":
                    return self._json(svc.save_config(body))
                if path == "/api/start":
                    return self._json(svc.start(body.get("confirm_hash", "")))
                if path == "/api/pause":
                    return self._json(svc.pause())
                if path == "/api/resume":
                    return self._json(svc.resume(body.get("confirm_hash")))
                if path == "/api/poll":
                    return self._json(svc.cycle())
                m = re.fullmatch(r"/api/review/(\d+)/(reply|dismiss)", path)
                if m:
                    rid = int(m.group(1))
                    return self._json(svc.review_reply(rid, body.get("text", "")) if m.group(2) == "reply"
                                      else svc.review_dismiss(rid))
                if mode == "demo":
                    if path == "/api/demo/comment":
                        cfg = svc.config()
                        text = (body.get("text") or "").strip()
                        if not text:
                            raise ServiceError("Comment text is empty.")
                        own = bool(body.get("as_channel"))
                        cid = sim_for(dd).add_comment(cfg.video_id, DEMO_CHANNEL_TITLE if own else
                                                      (body.get("author") or "Sample Viewer"), text,
                                                      author_channel_id=cfg.channel_id if own else None)
                        return self._json({"comment_id": cid})
                    if path == "/api/demo/fault":
                        sim_for(dd).inject_fault(body["name"], int(body.get("times", 1)))
                        return self._json({"ok": True})
                    if path == "/api/demo/reset":
                        vt = body.get("video_type", "long")
                        reset_demo(svc, base_url, vt)
                        return self._json({"ok": True})
                self._json({"error": "unknown endpoint"}, 404)
            except ServiceError as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:
                log.exception("request failed")
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    return H


def reset_demo(svc: Service, base_url: str, video_type="long"):
    """Wipe demo tables (files stay open in other threads on Windows) and re-seed."""
    if svc.mode != "demo":
        raise ServiceError("Reset is only available in demo mode.")
    dd = data_dir("demo")
    svc.store.wipe()
    sim = sim_for(dd)
    sim.wipe()
    cfg = seed(dd, sim, base_url, video_type, fresh=False)
    svc.save_config(cfg.to_dict())


def _profile_page(svc: Service) -> str:
    cfg = svc.config()
    links = "".join(f'<li><a href="{t.destination_url}">{t.profile_label}</a></li>' for t in cfg.triggers
                    if t.profile_label)
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{cfg.channel_title} - profile (simulated)</title>
<style>body{{font-family:system-ui,sans-serif;max-width:560px;margin:40px auto;padding:0 16px;color:#1d2a24}}
.banner{{background:#fff4d6;border:1px solid #e3c87a;padding:8px 12px;border-radius:6px;font-size:14px}}
li{{margin:8px 0}}a{{color:#1a5c43;font-weight:600}}</style>
<p class=banner>Simulated channel profile for the local demo. On YouTube, viewers reach this by tapping the channel name.</p>
<h1>{cfg.channel_title}</h1><h2>Links</h2><ul>{links}</ul>"""


def serve(svc: Service, host="127.0.0.1", port=8765):
    base_url = f"http://{host}:{port}"
    if svc.mode == "demo" and not svc.campaign():
        reset_demo(svc, base_url)
    httpd = ThreadingHTTPServer((host, port), make_handler(svc, base_url))
    poller = Poller(svc)
    poller.start()
    print(f"ReplyDesk ({svc.mode}) on {base_url}  - Ctrl+C to stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop.set()
        httpd.server_close()
