"""Engine, persistence and reliability: polling, dedupe, restarts, pause, reconcile, quota."""
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch
from datetime import timedelta

from replydesk.demo import demo_config, seed
from replydesk.service import Service, ServiceError
from replydesk.store import Store, iso, utcnow
from replydesk.youtube import SimYouTube, _map_http_error, parse_thread, QuotaExceeded, \
    AmbiguousSendError, PermanentError, RateLimited, TransientError

BASE = "http://127.0.0.1:8765"


class Harness(unittest.TestCase):
    auto_send = True

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="replydesk-test-")
        self.db = os.path.join(self.dir, "replydesk.sqlite")
        self.simpath = os.path.join(self.dir, "sim.sqlite")
        self.svc = self.new_service()
        self.sim = SimYouTube(self.simpath)
        self.cfg = seed(self.dir, self.sim, BASE, "long", fresh=False)
        self.svc.save_config(self.cfg.to_dict())

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def new_service(self):
        return Service("demo", self.db, lambda: SimYouTube(self.simpath), auto_send=self.auto_send)

    def start(self):
        self.svc.start(self.svc.authorization_summary()["config_hash"])

    def comment(self, text, **kw):
        return self.sim.add_comment(self.cfg.video_id, "Viewer", text, **kw)

    def outbox(self, comment_id):
        return self.svc.store._one("SELECT * FROM outbox WHERE comment_id=?", comment_id)


class EndToEnd(Harness):
    def test_acceptance_comments_without_human_action(self):
        self.start()
        ids = {t: self.comment(t) for t in [
            "guide!", "Where does the worked example begin?", "GUIDE please, and when does the example start?",
            "The guide link is broken", "I don't need the guide", "Which broker do you recommend?"]}
        r = self.svc.cycle()
        self.assertEqual((r["fetched"], r["routed"], r["sent"]), (6, 6, 3))
        n = {t: len(self.sim.replies_to(c)) for t, c in ids.items()}
        self.assertEqual(list(n.values()), [1, 1, 1, 0, 0, 0])
        kinds = sorted(v["kind"] for v in self.svc.store.open_reviews(self.svc.campaign()["id"]))
        self.assertEqual(kinds, ["pdf_problem", "question_unsupported"])

    def test_own_comments_and_pre_start_comments_ignored(self):
        old = self.comment("guide!", published_at="2020-01-01T00:00:00Z")
        self.start()
        own = self.comment("Comment GUIDE for the worksheet", author_channel_id=self.cfg.channel_id)
        self.svc.cycle()
        self.assertFalse(self.svc.store.known_comment(old))
        self.assertEqual(self.svc.store._one("SELECT status FROM comments WHERE comment_id=?", own)["status"],
                         "ignored_own")
        self.assertEqual(self.sim.all_replies(), [])

    def test_pagination_and_early_stop(self):
        self.start()
        for i in range(250):
            self.comment(f"nice video {i}")
        self.svc.cycle()
        self.assertEqual(self.svc.store._one("SELECT COUNT(*) n FROM comments")["n"], 250)
        calls = lambda: self.sim.db.execute(
            "SELECT COUNT(*) FROM calls WHERE method='commentThreads.list'").fetchone()[0]
        self.assertEqual(calls(), 3)                     # 100 + 100 + 50
        self.comment("guide!")
        self.svc.cycle()
        self.assertEqual(calls(), 4)                     # page 1 passes the newest stored comment -> stop
        self.assertEqual(len(self.sim.all_replies()), 1)


class Duplicates(Harness):
    def test_repeat_poll_and_restart(self):
        self.start()
        c = self.comment("guide!")
        self.svc.cycle()
        self.svc.cycle()
        self.svc.store.close()
        for _ in range(3):                              # "restart" = brand-new service + DB connection
            svc = self.new_service()
            svc.cycle()
            svc.store.close()
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    def test_overlapping_senders_send_once(self):
        """Many threads drain the same outbox concurrently with a slow YouTube."""
        self.start()
        ids = [self.comment("guide!") for _ in range(5)]
        camp = self.svc.campaign()
        eng = self.svc.engine()
        eng.fetch(camp, self.svc.config())
        eng.route_new(camp, self.svc.config())

        orig = SimYouTube.insert_reply

        def slow(sim_self, parent, text):
            time.sleep(0.05)
            return orig(sim_self, parent, text)

        SimYouTube.insert_reply = slow
        try:
            def worker():
                s = self.new_service()
                s.engine().drain()
                s.store.close()
            ts = [threading.Thread(target=worker) for _ in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        finally:
            SimYouTube.insert_reply = orig
        self.assertEqual([len(self.sim.replies_to(i)) for i in ids], [1] * 5)

    def test_overlapping_cycles_share_poll_lease(self):
        self.start()
        self.comment("guide!")
        results = []

        def worker():
            s = self.new_service()
            results.append(s.cycle())
            s.store.close()
        ts = [threading.Thread(target=worker) for _ in range(5)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(sum(r["fetched"] for r in results), 1)
        self.assertEqual(len(self.sim.all_replies()), 1)

    def test_timeout_after_success_reconciles_instead_of_resending(self):
        self.start()
        c = self.comment("send me the worksheet")
        self.sim.inject_fault("timeout_after_insert")
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["status"], "unknown")
        self.assertEqual(len(self.sim.replies_to(c)), 1)
        self.new_service().cycle()
        row = self.outbox(c)
        self.assertEqual((row["status"], row["sent_via"]), ("sent", "reconciled"))
        self.assertEqual(len(self.sim.replies_to(c)), 1)
        self.assertEqual(row["reply_id"], self.sim.replies_to(c)[0]["id"])

    def test_timeout_before_insert_waits_for_review(self):
        self.start()
        c = self.comment("guide!")
        self.sim.inject_fault("timeout_before_insert")
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["status"], "unknown")
        self.assertEqual(len(self.sim.replies_to(c)), 0)
        self.svc.cycle()
        row = self.outbox(c)
        self.assertEqual((row["status"], row["attempts"]), ("held", 1))
        self.new_service().cycle()
        self.assertEqual(self.sim.replies_to(c), [])
        review, = self.svc.store.open_reviews(self.svc.campaign()["id"])
        self.assertEqual(review["kind"], "uncertain_delivery")
        self.svc.review_reply(review["id"], review["draft_text"])
        self.svc.cycle()
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    def test_crash_mid_send_is_reconciled(self):
        """Process died after YouTube stored the reply but before we recorded it."""
        self.start()
        c = self.comment("guide!")
        camp = self.svc.campaign()
        eng = self.svc.engine()
        eng.fetch(camp, self.svc.config())
        eng.route_new(camp, self.svc.config())
        row = self.outbox(c)
        self.sim.insert_reply(c, row["text"])                 # it reached YouTube...
        self.svc.store.db.execute("UPDATE outbox SET status='sending', attempts=1, lease_until=? WHERE id=?",
                                  (iso(utcnow() - timedelta(minutes=5)), row["id"]))   # ...then we crashed
        self.new_service().cycle()
        self.assertEqual(self.outbox(c)["sent_via"], "reconciled")
        self.assertEqual(len(self.sim.replies_to(c)), 1)


class PauseAndAuthorisation(Harness):
    def test_pause_during_reconciliation_stops_next_attempt(self):
        self.start()
        c = self.comment("guide!")
        self.sim.inject_fault("quota_insert")
        self.svc.cycle()
        eng = self.svc.engine()
        def pause_during_lookup(_row):
            self.svc.pause()

        with patch.object(eng, "reconcile", side_effect=pause_during_lookup):
            self.assertEqual(eng.send_one(self.outbox(c)["id"]), "paused")
        self.assertEqual(self.outbox(c)["attempts"], 1)
        self.assertEqual(self.sim.replies_to(c), [])

    def _queue(self, text="GUIDE"):
        c = self.comment(text)
        camp = self.svc.campaign()
        eng = self.svc.engine()
        eng.fetch(camp, self.svc.config())
        eng.route_new(camp, self.svc.config())
        return c

    def test_pause_with_pending_reply(self):
        self.start()
        c = self._queue()
        self.svc.pause()
        self.assertEqual(self.svc.cycle()["skipped"], "campaign paused")
        self.assertEqual(self.svc.engine().drain(), 0)
        self.assertEqual((self.outbox(c)["status"], len(self.sim.replies_to(c))), ("pending", 0))
        self.svc.resume()
        self.svc.cycle()
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    def test_pause_between_claim_and_send(self):
        self.start()
        c = self._queue()
        r = self.svc.engine(before_send=lambda _r: self.svc.pause()).send_one(self.outbox(c)["id"])
        self.assertEqual(r, "paused")
        self.assertEqual((self.outbox(c)["status"], len(self.sim.replies_to(c))), ("pending", 0))

    def test_start_requires_current_hash(self):
        with self.assertRaises(ServiceError):
            self.svc.start("stale")

    def test_config_change_pauses_and_requires_reauthorisation(self):
        self.start()
        d = self.cfg.to_dict()
        d["knowledge"][0]["answer"] = "The worked example starts at 02:15."
        self.assertTrue(self.svc.save_config(d).get("paused"))
        with self.assertRaises(ServiceError):
            self.svc.resume()
        self.svc.resume(self.svc.authorization_summary()["config_hash"])
        self.assertEqual(self.svc.campaign()["status"], "active")

    def test_ownership_verified_on_start(self):
        d = self.cfg.to_dict()
        d["channel_id"] = "UCsomeoneElse"
        self.svc.save_config(d)
        with self.assertRaises(ServiceError):
            self.start()


class Errors(Harness):
    def test_quota_on_poll_backs_off_until_reset(self):
        self.start()
        self.sim.inject_fault("quota_list")
        self.svc.cycle()
        camp = self.svc.campaign()
        self.assertIn("quota", camp["last_poll_status"])
        self.assertGreater(camp["next_poll_after"], iso(utcnow()))
        self.comment("guide!")
        self.assertIn("backing off", self.svc.cycle()["skipped"])
        self.assertEqual(self.sim.all_replies(), [])

    def test_quota_on_send_keeps_reply_pending(self):
        self.start()
        c = self.comment("guide!")
        self.sim.inject_fault("quota_insert")
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["status"], "pending")
        self.svc.store.db.execute("UPDATE campaigns SET next_poll_after=NULL")   # quota reset
        self.svc.cycle()
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    def test_transient_poll_error_recovers(self):
        self.start()
        self.comment("guide!")
        self.sim.inject_fault("transient_list")
        self.svc.cycle()
        self.svc.store.db.execute("UPDATE campaigns SET next_poll_after=NULL")
        self.svc.cycle()
        self.assertEqual(len(self.sim.all_replies()), 1)

    def test_permanent_send_error_goes_to_review(self):
        self.start()
        c = self.comment("guide!")
        self.sim.db.execute("DELETE FROM comments WHERE id=?", (c,))    # viewer deleted their comment
        camp = self.svc.campaign()
        self.svc.store.insert_comment(camp["id"], {"comment_id": c, "thread_id": c, "text": "guide!",
                                                   "published_at": iso(utcnow())})
        self.svc.engine().route_new(camp, self.svc.config())
        self.svc.engine().drain()
        self.assertEqual(self.outbox(c)["status"], "failed")
        self.assertIn("send_failed", [v["kind"] for v in self.svc.store.open_reviews(camp["id"])])


class ReviewFindings(Harness):
    """Regression tests for the four P1 review findings."""

    def _queue(self, text="GUIDE"):
        c = self.comment(text)
        camp = self.svc.campaign()
        eng = self.svc.engine()
        eng.fetch(camp, self.svc.config())
        eng.route_new(camp, self.svc.config())
        return c

    def _change(self, **fields):
        d = self.svc.config().to_dict()
        for k, v in fields.items():
            if k.startswith("trigger_"):
                d["triggers"][0][k[len("trigger_"):]] = v
            else:
                d[k] = v
        self.svc.save_config(d)
        return self.svc.authorization_summary()["config_hash"]

    # P1: resume after changing the video must repeat the ownership check
    def test_resume_with_changed_video_verifies_ownership(self):
        self.start()
        self.svc.pause()
        new_hash = self._change(video_id="NO-SUCH-VIDEO")
        with self.assertRaises(ServiceError):
            self.svc.resume(new_hash)
        camp = self.svc.campaign()
        self.assertEqual(camp["status"], "paused")
        self.assertNotEqual(camp["authorized_hash"], new_hash)

    def test_resume_with_video_of_another_channel_refused(self):
        self.sim.db.execute("INSERT INTO videos VALUES('OTHER-vid','Not ours','UCsomeoneElse')")
        self.start()
        self.svc.pause()
        with self.assertRaises(ServiceError):
            self.svc.resume(self._change(video_id="OTHER-vid"))
        self.assertEqual(self.svc.campaign()["status"], "paused")

    def test_resume_with_owned_new_video_succeeds(self):
        self.sim.add_video("DEMO-vid-0002", "Second sample video")
        self.start()
        self.svc.pause()
        self.svc.resume(self._change(video_id="DEMO-vid-0002"))
        self.assertEqual(self.svc.campaign()["status"], "active")

    # P1: a queued reply must not publish an obsolete PDF link
    def test_queued_reply_rebuilt_with_new_destination(self):
        self.start()
        c = self._queue("GUIDE")
        old_text = self.outbox(c)["text"]
        self.svc.pause()
        new_url = "http://127.0.0.1:8765/files/chart-worksheet-v2.pdf"
        self.svc.resume(self._change(trigger_destination_url=new_url))
        self.svc.cycle()
        posted = self.sim.replies_to(c)
        self.assertEqual(len(posted), 1)
        self.assertIn(new_url, posted[0]["text"])
        self.assertNotEqual(old_text, posted[0]["text"])

    def test_queued_reply_cancelled_when_rules_no_longer_apply(self):
        self.start()
        c = self._queue("GUIDE")
        self.svc.pause()
        self.svc.resume(self._change(trigger_keywords=["WORKSHEET"], trigger_phrases=[], trigger_aliases=[],
                                     trigger_pdf_name="Chart Sheet"))
        self.svc.cycle()
        self.assertEqual(self.sim.replies_to(c), [])
        self.assertEqual(self.outbox(c)["status"], "cancelled")
        self.assertIn("stale_reply", [v["kind"] for v in self.svc.store.open_reviews(self.svc.campaign()["id"])])

    def test_queued_reply_held_when_video_changes(self):
        self.sim.add_video("DEMO-vid-0002", "Second sample video")
        self.start()
        c = self._queue("GUIDE")
        self.svc.pause()
        self.svc.resume(self._change(video_id="DEMO-vid-0002"))
        self.svc.cycle()
        self.assertEqual(self.sim.replies_to(c), [])
        self.assertEqual(self.outbox(c)["status"], "held")

    def test_unknown_send_reconciled_against_old_text_before_rebuild(self):
        """A reply that may already be live must be found by its old text, not re-sent with new text."""
        self.start()
        c = self.comment("GUIDE")
        self.sim.inject_fault("timeout_after_insert")
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["status"], "unknown")
        self.svc.pause()
        self.svc.resume(self._change(trigger_destination_url="http://127.0.0.1:8765/files/v2.pdf"))
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["sent_via"], "reconciled")
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    # P1: an interrupted poll must not permanently skip comments
    def test_failed_second_page_does_not_skip_comments(self):
        self.start()
        oldest = self.comment("guide!")                 # newest-first: lands on page 2
        for i in range(100):
            self.comment(f"nice video {i}")
        self.sim.inject_fault("transient_list_next_page")
        self.svc.cycle()
        self.assertEqual(self.svc.store._one("SELECT COUNT(*) n FROM comments")["n"], 100)
        self.assertFalse(self.svc.store.known_comment(oldest))
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 1)
        self.svc.store.db.execute("UPDATE campaigns SET next_poll_after=NULL")    # backoff elapsed
        self.svc.cycle()
        self.assertTrue(self.svc.store.known_comment(oldest))
        self.assertEqual(len(self.sim.replies_to(oldest)), 1)
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 0)

    def test_interrupted_scan_survives_restart(self):
        self.start()
        oldest = self.comment("send me the worksheet")
        for i in range(150):
            self.comment(f"thanks {i}")
        self.sim.inject_fault("transient_list_next_page")
        self.svc.cycle()
        self.svc.store.db.execute("UPDATE campaigns SET next_poll_after=NULL")
        self.svc.store.close()
        self.new_service().cycle()                       # restart, then recover
        self.assertEqual(len(self.sim.replies_to(oldest)), 1)


class LiveHold(Harness):
    auto_send = False      # live-mode policy hold

    def test_replies_held_for_approval_then_posted(self):
        self.start()
        c = self.comment("guide!")
        self.svc.cycle()
        self.assertEqual(self.outbox(c)["status"], "held")
        self.assertEqual(self.sim.all_replies(), [])
        rv = [v for v in self.svc.store.open_reviews(self.svc.campaign()["id"]) if v["kind"] == "live_hold"][0]
        self.assertIn("III.I.2", rv["reason"])
        self.svc.review_reply(rv["id"], rv["draft_text"])
        self.svc.cycle()
        self.assertEqual(len(self.sim.replies_to(c)), 1)

    def test_rules_change_after_approval_needs_new_approval(self):
        self.start()
        c = self.comment("guide!")
        self.svc.cycle()
        rv = [v for v in self.svc.store.open_reviews(self.svc.campaign()["id"]) if v["kind"] == "live_hold"][0]
        self.svc.review_reply(rv["id"], rv["draft_text"])
        self.svc.pause()
        d = self.svc.config().to_dict()
        d["triggers"][0]["destination_url"] = "http://127.0.0.1:8765/files/v2.pdf"
        self.svc.save_config(d)
        self.svc.resume(self.svc.authorization_summary()["config_hash"])
        self.svc.cycle()
        self.assertEqual(self.sim.all_replies(), [])           # nothing posted with unapproved text
        self.assertEqual(self.outbox(c)["status"], "held")
        holds = [v for v in self.svc.store.open_reviews(self.svc.campaign()["id"]) if v["kind"] == "live_hold"]
        self.assertIn("v2.pdf", holds[0]["draft_text"])


class Retention(Harness):
    def test_purge_clears_viewer_text_keeps_dedupe(self):
        self.start()
        c = self.comment("Which broker do you recommend?")
        self.svc.cycle()
        self.svc.store.db.execute("UPDATE comments SET fetched_at='2000-01-01T00:00:00Z'")
        self.assertEqual(self.svc.store.purge_older_than(30), 1)
        row = self.svc.store._one("SELECT * FROM comments WHERE comment_id=?", c)
        self.assertIsNone(row["text"])
        self.assertNotIn("broker", row["decision_json"])
        self.assertNotIn("broker", json.dumps(self.svc.store._all("SELECT clause, reason FROM reviews")))
        self.svc.cycle()
        self.assertEqual(self.svc.store._one("SELECT COUNT(*) n FROM comments")["n"], 1)


class LiveBoundary(unittest.TestCase):
    """The live client's parsing and error mapping (no network)."""

    def test_parse_thread_api_shape(self):
        item = {"kind": "youtube#commentThread", "id": "UgzThread",
                "snippet": {"channelId": "UCx", "videoId": "v1", "canReply": True, "totalReplyCount": 0,
                            "topLevelComment": {"id": "UgzTop", "snippet": {
                                "authorDisplayName": "A", "authorChannelId": {"value": "UCa"},
                                "textDisplay": "guide!", "publishedAt": "2026-11-26T10:00:00Z"}}}}
        c = parse_thread(item)
        self.assertEqual((c["comment_id"], c["author_channel_id"], c["text"]), ("UgzTop", "UCa", "guide!"))

    def _err(self, code, reason):
        body = json.dumps({"error": {"errors": [{"reason": reason}], "message": "m"}}).encode()
        return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))

    def test_error_mapping(self):
        self.assertIsInstance(_map_http_error(self._err(403, "quotaExceeded"), False), QuotaExceeded)
        self.assertIsInstance(_map_http_error(self._err(403, "rateLimitExceeded"), False), RateLimited)
        self.assertIsInstance(_map_http_error(self._err(503, "backendError"), False), TransientError)
        self.assertIsInstance(_map_http_error(self._err(503, "backendError"), True), AmbiguousSendError)
        self.assertIsInstance(_map_http_error(self._err(403, "forbidden"), True), PermanentError)

    def test_oauth_url_requests_only_force_ssl(self):
        from urllib.parse import parse_qs, urlparse
        from replydesk.oauth import build_auth_url
        q = parse_qs(urlparse(build_auth_url("cid", "http://127.0.0.1:1", "st", "ch")).query)
        self.assertEqual(q["scope"], ["https://www.googleapis.com/auth/youtube.force-ssl"])
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["access_type"], ["offline"])


if __name__ == "__main__":
    unittest.main()
