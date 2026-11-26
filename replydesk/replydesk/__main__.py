"""ReplyDesk command line.

  python -m replydesk serve [--mode demo|live] [--port 8765]   dashboard + background poller
  python -m replydesk walkthrough                               acceptance run (simulated YouTube)
  python -m replydesk poll [--mode demo|live] [--json]          run one engine cycle and exit
  python -m replydesk inject "text" [--author NAME]             demo: add a viewer comment
  python -m replydesk status [--mode demo|live]                 print recent decisions
  python -m replydesk auth --client-secrets FILE                live: creator OAuth consent
  python -m replydesk revoke                                    live: revoke + delete token
  python -m replydesk purge [--days 30]                         live: drop API data older than N days
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:
            pass
    p = argparse.ArgumentParser(prog="replydesk")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve")
    sp.add_argument("--mode", choices=["demo", "live"], default="demo")
    sp.add_argument("--port", type=int, default=8765)
    sub.add_parser("walkthrough")
    pp = sub.add_parser("poll")
    pp.add_argument("--mode", choices=["demo", "live"], default="demo")
    pp.add_argument("--json", action="store_true")
    ip = sub.add_parser("inject")
    ip.add_argument("text")
    ip.add_argument("--author", default="Sample Viewer")
    st = sub.add_parser("status")
    st.add_argument("--mode", choices=["demo", "live"], default="demo")
    ap = sub.add_parser("auth")
    ap.add_argument("--client-secrets", required=True)
    sub.add_parser("revoke")
    pu = sub.add_parser("purge")
    pu.add_argument("--days", type=int, default=30)
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.cmd == "walkthrough":
        from .walkthrough import run
        return run()
    from .app import build, data_dir, sim_for
    from .oauth import DEFAULT_TOKEN_PATH, authorize, revoke
    from .store import Store
    token_path = os.environ.get("REPLYDESK_TOKEN_PATH", DEFAULT_TOKEN_PATH)
    if a.cmd == "auth":
        from pathlib import Path
        notice = Path(__file__).resolve().parents[1] / "static" / "privacy.html"
        print(f"Review the ReplyDesk privacy notice and terms before signing in: {notice.as_uri()}")
        if input("Do you agree to the notice and terms? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
        authorize(a.client_secrets, token_path)
        return 0
    if a.cmd == "revoke":
        db_path = os.path.join(data_dir("live"), "replydesk.sqlite")
        if os.path.isfile(db_path):
            store = Store(db_path)
            try:
                store.wipe()
            finally:
                store.db.close()
        revoke(token_path)
        print("Live campaign data cleared. The local token has been removed or was already absent.")
        return 0
    if a.cmd == "serve":
        from .server import serve
        serve(build(a.mode), port=a.port)
        return 0
    if a.cmd == "poll":
        r = build(a.mode).cycle()
        print(json.dumps(r) if a.json else r)
        return 0
    if a.cmd == "inject":
        svc = build("demo")
        cfg = svc.config()
        if not cfg:
            print("No demo campaign yet. Start `serve` once to seed it.")
            return 1
        print(sim_for(data_dir("demo")).add_comment(cfg.video_id, a.author, a.text))
        return 0
    if a.cmd == "status":
        svc = build(a.mode)
        camp = svc.campaign()
        if not camp:
            print("No campaign.")
            return 0
        print(f"Campaign {camp['id']} [{camp['status']}] last poll: {camp['last_poll_status']}")
        for c in svc.store.activity(camp["id"], 30):
            sent = [o for o in c["replies"] if o["status"] == "sent"]
            print(f"- {c['text']!r}: {c['outcome'] or c['status']}; "
                  f"{'reply posted ' + sent[0]['reply_id'] if sent else 'no reply posted'}"
                  + (f"; review: {[v['kind'] for v in c['reviews']]}" if c["reviews"] else ""))
        return 0
    if a.cmd == "purge":
        store = Store(os.path.join(data_dir("live"), "replydesk.sqlite"))
        try:
            n = store.purge_older_than(a.days)
        finally:
            store.db.close()
        print(f"Cleared viewer text from {n} comment(s) older than {a.days} days.")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
