"""Acceptance walkthrough (simulated YouTube boundary, real everything else).

Run:  python -m replydesk walkthrough
Writes a Markdown report to data/walkthrough/REPORT.md and exits non-zero on failure.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from .app import ROOT
from .demo import seed
from .service import Service
from .youtube import SimYouTube

WALK_ROOT = os.path.join(ROOT, "data", "walkthrough")


class Report:
    def __init__(self):
        self.lines: list[str] = []
        self.failures: list[str] = []

    def h(self, s):
        self.lines.append(f"\n## {s}\n")
        print(f"\n=== {s} ===")

    def say(self, s=""):
        self.lines.append(s)
        print(s)

    def check(self, ok: bool, what: str):
        mark = "PASS" if ok else "FAIL"
        self.lines.append(f"- **{mark}** {what}")
        print(f"  [{mark}] {what}")
        if not ok:
            self.failures.append(what)


def _quote(text: str) -> str:
    return "> " + (text or "(no reply)").replace("\n", "\n> ")


def _replies_for(sim: SimYouTube, cid: str) -> list[dict]:
    return sim.replies_to(cid)


def _service(mode_dir: str) -> tuple[Service, SimYouTube]:
    sim_path = os.path.join(mode_dir, "youtube_sim.sqlite")
    svc = Service("demo", os.path.join(mode_dir, "replydesk.sqlite"), lambda: SimYouTube(sim_path), auto_send=True)
    return svc, SimYouTube(sim_path)


def _poll_subprocess(data_root: str) -> dict:
    env = dict(os.environ, REPLYDESK_DATA_ROOT=data_root, PYTHONIOENCODING="utf-8")
    out = subprocess.run([sys.executable, "-m", "replydesk", "poll", "--mode", "demo", "--json"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(out.stderr)
    return json.loads(out.stdout.strip().splitlines()[-1])


def run() -> int:
    if os.path.isdir(WALK_ROOT):
        shutil.rmtree(WALK_ROOT)
    long_root = os.path.join(WALK_ROOT, "long")
    long_dir = os.path.join(long_root, "demo")
    os.makedirs(long_dir)
    os.environ["REPLYDESK_DATA_ROOT"] = long_root     # the viewer-facing file server reads from here

    R = Report()
    R.say("# ReplyDesk acceptance walkthrough (SIMULATED YouTube boundary)")
    R.say("Every step below ran the production routing, answering, persistence and send code. Only the "
          "YouTube API was replaced by the local simulator. Nothing was posted to YouTube.")

    svc, sim = _service(long_dir)

    # Viewer-facing destination server (serves the demo PDF + simulated profile page).
    from .server import make_handler
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.RequestHandlerClass = make_handler(svc, base_url)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        cfg = seed(long_dir, sim, base_url, "long", fresh=False)
        svc.save_config(cfg.to_dict())

        # ---------------- setup ----------------
        R.h("Setup: fictional video, approved FAQ, Chart Worksheet PDF")
        auth = svc.authorization_summary()
        R.say(f"- Channel: {auth['channel']['title']} (`{auth['channel']['id']}`)")
        R.say(f"- Video: {auth['video']['title']} (`{auth['video']['id']}`, {auth['video']['type']}-form)")
        R.say(f"- Approved FAQ: “{cfg.knowledge[0].question}” → “{cfg.knowledge[0].answer}”")
        R.say(f"- Trigger: keyword GUIDE + phrases {cfg.triggers[0].phrases} → {cfg.triggers[0].destination_url}")
        R.say(f"- Authorisation statement: {auth['statement']}")
        started = svc.start(auth["config_hash"])
        R.check(started["status"] == "active", f"Campaign started; processing comments from {started['start_at']}")

        # Comment posted by the channel itself must be ignored.
        own_id = sim.add_comment(cfg.video_id, cfg.channel_title, "Thanks for watching! Comment GUIDE for the worksheet.",
                                 author_channel_id=cfg.channel_id)

        comments = [
            ("1", "guide!", "Automatic reply with PDF access instructions"),
            ("2", "Where does the worked example begin?", "Automatic answer “02:10” from the approved FAQ"),
            ("3", "GUIDE please, and when does the example start?", "One reply with timestamp + PDF instructions"),
            ("4", "The guide link is broken", "Flagged for review; instructions not repeated"),
            ("5", "I don't need the guide", "No PDF reply"),
            ("6", "Which broker do you recommend for options trading?", "Queued for review naming the missing info"),
        ]
        ids = {}
        for n, text, _ in comments:
            ids[n] = sim.add_comment(cfg.video_id, f"Viewer {n}", text)

        R.h("Poll 1: one engine cycle (no human action)")
        rep = svc.cycle()
        R.say(f"Cycle report: `{json.dumps(rep)}`")
        act = {a["comment_id"]: a for a in svc.store.activity(svc.campaign()["id"])}
        R.check(act[own_id]["status"] == "ignored_own" and not _replies_for(sim, own_id),
                "Channel's own comment ignored (no reply)")

        for n, text, expect in comments:
            a = act[ids[n]]
            yt_replies = _replies_for(sim, ids[n])
            reviews = [f"{v['kind']}: {v['reason']}" for v in a["reviews"]]
            R.h(f"Comment {n}: “{text}”")
            R.say(f"Expected: {expect}")
            R.say(f"Decision: {a['decision']['summary']}")
            R.say(f"Sources: {json.dumps(a['decision']['sources'], ensure_ascii=False)}")
            R.say("Reply visible on YouTube (simulated thread):")
            R.say(_quote(yt_replies[0]["text"]) if yt_replies else "> (none)")
            if a["replies"]:
                o = a["replies"][0]
                R.say(f"Outbox: status={o['status']} via={o['sent_via']} reply_id=`{o['reply_id']}` "
                      "(observed: reply posted; download not observable)")
            if reviews:
                R.say("Review queue: " + " | ".join(reviews))
            url = cfg.triggers[0].destination_url
            if n == "1":
                R.check(len(yt_replies) == 1 and url in yt_replies[0]["text"] and not a["reviews"],
                        "Exactly one automatic reply containing the PDF link; no review")
            elif n == "2":
                R.check(len(yt_replies) == 1 and "02:10" in yt_replies[0]["text"]
                        and a["decision"]["sources"][0]["id"] == "faq-example-start",
                        "Automatic answer contains 02:10, sourced from faq-example-start")
            elif n == "3":
                R.check(len(yt_replies) == 1 and "02:10" in yt_replies[0]["text"] and url in yt_replies[0]["text"],
                        "One reply contains both the timestamp and the PDF instructions")
            elif n == "4":
                R.check(not yt_replies and any(v["kind"] == "pdf_problem" for v in a["reviews"]),
                        "No reply posted; pdf_problem review created")
            elif n == "5":
                R.check(not yt_replies and a["decision"]["pdf"] == "declined" and not a["reviews"],
                        "No PDF reply (declined), nothing queued")
            elif n == "6":
                rv = [v for v in a["reviews"] if v["kind"] == "question_unsupported"]
                R.check(not yt_replies and rv and "broker" in rv[0]["reason"],
                        "No reply; review names the missing information (broker)")

        # ---------------- step 7 ----------------
        R.h("Step 7: poll again, restart, overlapping runs → no duplicates")
        before = len(sim.all_replies())
        rep2 = svc.cycle()
        R.say(f"In-process poll again: `{json.dumps(rep2)}`")
        R.check(rep2["fetched"] == 0 and rep2["sent"] == 0 and len(sim.all_replies()) == before,
                "Second poll fetched 0 new comments and sent 0 replies")
        svc.store.close()   # "restart": drop the app's DB connection entirely
        r1 = _poll_subprocess(long_root)
        R.say(f"Fresh process after restart: `{json.dumps(r1)}`")
        procs = [threading.Thread(target=lambda: results.append(_poll_subprocess(long_root))) for _ in range(3)]
        results: list[dict] = []
        [p.start() for p in procs]
        [p.join() for p in procs]
        R.say(f"Three overlapping processes: `{json.dumps(results)}`")
        svc, sim = _service(long_dir)
        per_thread = {n: len(_replies_for(sim, ids[n])) for n in ids}
        R.say(f"Replies per thread on YouTube (simulated): {per_thread}")
        R.check(len(sim.all_replies()) == before and max(per_thread.values()) <= 1,
                "No duplicate replies after restart and overlapping runs")

        R.h("Step 7b: send times out after YouTube stored it → reconcile, no retry duplicate")
        tid = sim.add_comment(cfg.video_id, "Viewer 7b", "send me the worksheet")
        sim.inject_fault("timeout_after_insert")
        rep3 = svc.cycle()
        row = svc.store._one("SELECT * FROM outbox WHERE comment_id=?", tid)
        R.say(f"Cycle: `{json.dumps(rep3)}` → outbox status `{row['status']}` ({row['last_error']})")
        R.check(row["status"] == "unknown" and len(_replies_for(sim, tid)) == 1,
                "Timed-out send recorded as unknown (reply actually exists on YouTube)")
        svc.store.close()
        r4 = _poll_subprocess(long_root)
        svc, sim = _service(long_dir)
        row = svc.store._one("SELECT * FROM outbox WHERE comment_id=?", tid)
        R.say(f"Restarted process: `{json.dumps(r4)}` → status `{row['status']}` via `{row['sent_via']}`")
        R.check(row["status"] == "sent" and row["sent_via"] == "reconciled" and len(_replies_for(sim, tid)) == 1,
                "Reconciled to the existing reply; still exactly one reply")

        # ---------------- step 8 ----------------
        R.h("Step 8: pause with a reply pending → no send while paused")
        pid = sim.add_comment(cfg.video_id, "Viewer 8", "GUIDE")
        camp = svc.campaign()
        eng = svc.engine()
        eng.fetch(camp, svc.config())
        eng.route_new(camp, svc.config())
        row = svc.store._one("SELECT * FROM outbox WHERE comment_id=?", pid)
        R.say(f"Reply queued: outbox status `{row['status']}`")
        svc.pause()
        rp = svc.cycle()
        drained = svc.engine().drain()
        row = svc.store._one("SELECT * FROM outbox WHERE comment_id=?", pid)
        R.say(f"While paused: cycle `{json.dumps(rp)}`, direct drain sent {drained}; outbox `{row['status']}`")
        R.check(row["status"] == "pending" and not _replies_for(sim, pid), "Nothing sent while paused")

        # race: pause lands after the row is claimed but before the send
        svc.resume()
        race = svc.engine(before_send=lambda _row: svc.pause()).send_one(row["id"])
        row = svc.store._one("SELECT * FROM outbox WHERE comment_id=?", pid)
        R.check(race == "paused" and row["status"] == "pending" and not _replies_for(sim, pid),
                "Pause arriving between claim and send still blocks the send (status rechecked)")
        svc.resume()
        rr = svc.cycle()
        R.say(f"After resume: `{json.dumps(rr)}`")
        R.check(len(_replies_for(sim, pid)) == 1, "Sent exactly once after resume")

        # ---------------- PDF destination ----------------
        R.h("Viewer destination: the PDF opens")
        reply_text = _replies_for(sim, ids["1"])[0]["text"]
        link = re.search(r"https?://\S+", reply_text).group(0)
        with urllib.request.urlopen(link, timeout=10) as resp:
            body, ctype, code = resp.read(), resp.headers.get("Content-Type"), resp.status
        R.say(f"GET {link} → HTTP {code}, {ctype}, {len(body)} bytes")
        ok_pdf = code == 200 and ctype == "application/pdf" and body.startswith(b"%PDF-")
        try:
            import io
            from pypdf import PdfReader   # optional verifier; not a runtime dependency
            pr = PdfReader(io.BytesIO(body))
            txt = pr.pages[0].extract_text()
            R.say(f"pypdf: {len(pr.pages)} page(s); first line: “{txt.splitlines()[0]}”")
            ok_pdf = ok_pdf and "Chart Worksheet" in txt
        except ImportError:
            R.say("pypdf not installed; checked PDF header only")
        R.check(ok_pdf, "Link from the posted long-form reply serves a valid, parseable PDF")

        # ---------------- Shorts ----------------
        R.h("Short-form video: profile-link instructions")
        short_root = os.path.join(WALK_ROOT, "short")
        short_dir = os.path.join(short_root, "demo")
        os.makedirs(short_dir)
        ssvc, ssim = _service(short_dir)
        scfg = seed(short_dir, ssim, base_url, "short", fresh=False)
        ssvc.save_config(scfg.to_dict())
        ssvc.start(ssvc.authorization_summary()["config_hash"])
        s1 = ssim.add_comment(scfg.video_id, "Shorts viewer", "guide!")
        s2 = ssim.add_comment(scfg.video_id, "Shorts viewer 2", "GUIDE please, and when does the example start?")
        ssvc.cycle()
        for sid in (s1, s2):
            rs = ssim.replies_to(sid)
            R.say(_quote(rs[0]["text"] if rs else ""))
            R.say("")
        st1 = ssim.replies_to(s1)[0]["text"]
        R.check(scfg.triggers[0].profile_label in st1 and "http" not in st1,
                "Shorts reply names the exact profile-link label and contains no URL")
        with urllib.request.urlopen(f"{base_url}/demo/channel", timeout=10) as resp:
            page = resp.read().decode()
        m = re.search(r'<a href="([^"]+)">' + re.escape(scfg.triggers[0].profile_label) + "</a>", page)
        R.check(bool(m), "Simulated channel profile shows a link with that exact label")
        if m:
            with urllib.request.urlopen(m.group(1), timeout=10) as resp:
                R.check(resp.status == 200 and resp.read(5) == b"%PDF-",
                        "Tapping the profile link opens the PDF")

        R.h("Sample reply wording (from the authorisation screen)")
        for s in svc.authorization_summary()["sample_replies"]:
            R.say("Long-form:")
            R.say(_quote(s["long"]))
            R.say("Short:")
            R.say(_quote(s["short"]))
        R.say(f"\nSimulated quota used: {sim.quota_used()} units (long), {ssim.quota_used()} units (short).")
    finally:
        httpd.shutdown()

    R.h("Result")
    R.say("ALL CHECKS PASSED" if not R.failures else f"{len(R.failures)} FAILED: {R.failures}")
    with open(os.path.join(WALK_ROOT, "REPORT.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(R.lines) + "\n")
    print(f"\nReport written to {os.path.join(WALK_ROOT, 'REPORT.md')}")
    return 1 if R.failures else 0
