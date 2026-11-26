"""Crash recovery for polling: a worker killed mid-scan must not lose older comments.

The worker is a real subprocess that is hard-killed (os._exit, no cleanup) after page one
is stored and just before page two is fetched. A fresh worker then polls the same database.
"""
import os
import subprocess
import sys
import unittest
from datetime import timedelta

from replydesk.store import iso, utcnow

from test_engine import Harness

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = """
import sys
from replydesk.service import Service
from replydesk.youtube import SimYouTube
db, sim = sys.argv[1], sys.argv[2]
print(Service("demo", db, lambda: SimYouTube(sim), auto_send=True).cycle())
"""


class WorkerKilledMidScan(Harness):
    def run_worker(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, "-c", WORKER, self.db, self.simpath], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=120)

    def stored(self):
        return self.svc.store._one("SELECT COUNT(*) n FROM comments")["n"]

    def test_killed_after_page_one_recovers_every_comment(self):
        self.start()
        base = utcnow() + timedelta(seconds=5)
        # 102 comments with distinct timestamps; "guide!" is the oldest, so it is on page two.
        oldest = self.comment("guide!", published_at=iso(base))
        for i in range(1, 102):
            self.comment(f"nice video {i}", published_at=iso(base + timedelta(seconds=i)))
        self.svc.store.close()

        self.sim.inject_fault("crash_next_page")
        crashed = self.run_worker()
        self.assertEqual(crashed.returncode, 77, crashed.stderr)

        self.svc = self.new_service()
        self.assertEqual(self.stored(), 100)                     # page one was stored before the kill
        self.assertFalse(self.svc.store.known_comment(oldest))
        # A killed worker cannot release its poll lease; it expires after 5 minutes. Fast-forward that.
        self.svc.store.db.execute("UPDATE campaigns SET poll_lease_until=?", (iso(utcnow() - timedelta(seconds=1)),))

        recovered = self.run_worker()                            # fresh worker, same database
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(self.stored(), 102)
        self.assertEqual(len(self.sim.replies_to(oldest)), 1)

        again = self.run_worker()                                # and another poll changes nothing
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.stored(), 102)
        self.assertEqual(len(self.sim.replies_to(oldest)), 1)
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 0)


if __name__ == "__main__":
    unittest.main()
