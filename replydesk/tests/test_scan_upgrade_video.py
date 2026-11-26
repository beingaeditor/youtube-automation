"""Regression tests for the second review round:
page-cap continuation, upgrading a pre-existing database, and binding replies to the comment's video."""
import json
import os
import sqlite3
import unittest
from unittest import mock

from replydesk import engine as engine_mod
from replydesk.service import Service, ServiceError
from replydesk.store import iso, utcnow
from replydesk.youtube import SimYouTube

from test_engine import Harness

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "schema_d248a65.sql")


def stored(svc):
    return svc.store._one("SELECT COUNT(*) n FROM comments")["n"]


class CappedScan(Harness):
    """P1: a scan cut short by the page cap must continue on later polls, across restarts."""

    def test_capped_scan_reaches_the_oldest_comment_across_restarts(self):
        self.start()
        oldest = self.comment("guide!")                       # newest-first: last page
        for i in range(100):
            self.comment(f"nice video {i}")
        counts = []
        with mock.patch.object(engine_mod, "MAX_PAGES_PER_POLL", 1):
            for _ in range(4):
                svc = self.new_service()                      # a fresh worker each poll ("restart")
                svc.cycle()
                counts.append(stored(svc))
                svc.store.close()
        self.assertEqual(counts[:2], [100, 101])              # reviewer saw 100, 0, 0
        self.assertEqual(len(self.sim.replies_to(oldest)), 1)
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 0)
        self.assertIsNone(self.svc.campaign()["scan_gaps"])

    def test_capped_scan_with_new_arrivals_never_skips(self):
        """Page tokens shift as comments arrive; the timestamp floor turns that into re-reads, not skips."""
        self.start()
        for i in range(250):
            self.comment(f"first wave {i}")
        with mock.patch.object(engine_mod, "MAX_PAGES_PER_POLL", 1):
            self.svc.cycle()
            for i in range(150):
                self.comment(f"second wave {i}")
            for _ in range(15):
                self.new_service().cycle()
                if not self.svc.campaign()["scan_gaps"]:
                    break
        self.assertEqual(stored(self.svc), 400)
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 0)

    def test_rejected_page_token_is_rewalked_from_the_top(self):
        self.start()
        for i in range(150):
            self.comment(f"c {i}")
        with mock.patch.object(engine_mod, "MAX_PAGES_PER_POLL", 1):
            self.svc.cycle()
            self.assertTrue(self.svc.campaign()["scan_gaps"])
            self.sim.inject_fault("invalid_page_token")
            for _ in range(5):
                self.svc.cycle()
        self.assertEqual(stored(self.svc), 150)
        self.assertEqual(self.svc.campaign()["scan_incomplete"], 0)


class PreUpgradeDatabase(Harness):
    """P1: replies queued by the original release (no video/config on outbox rows) must not
    publish obsolete content. Built from the original schema, populated, then opened by this code."""

    def setUp(self):
        super().setUp()
        self.svc.store.close()
        os.remove(self.db)                                   # replace with an original-release database
        for suffix in ("-wal", "-shm"):
            if os.path.exists(self.db + suffix):
                os.remove(self.db + suffix)
        self.cfg_hash = self.cfg.config_hash()

    def build_old_db(self, rows):
        """rows: [(text, routed_config_hash, outbox_text, outbox_status)] -> comment ids"""
        db = sqlite3.connect(self.db)
        with open(FIXTURE, encoding="utf-8") as f:
            db.executescript(f.read())
        now = iso(utcnow())
        auth = {"config_hash": self.cfg_hash, "video": {"id": self.cfg.video_id, "title": self.cfg.video_title}}
        db.execute("INSERT INTO campaigns(id,mode,status,config_json,config_hash,authorized_hash,authorized_at,"
                   "authorization_json,start_at,created_at,updated_at) VALUES(1,'demo','active',?,?,?,?,?,?,?,?)",
                   (json.dumps(self.cfg.to_dict()), self.cfg_hash, self.cfg_hash, now, json.dumps(auth),
                    "2020-01-01T00:00:00Z", now, now))
        ids = []
        for text, routed_hash, out_text, out_status in rows:
            cid = self.sim.add_comment(self.cfg.video_id, "Viewer", text)
            published = self.sim.db.execute("SELECT published_at FROM comments WHERE id=?", (cid,)).fetchone()[0]
            db.execute("INSERT INTO comments(comment_id,campaign_id,thread_id,author_channel_id,author_name,text,"
                       "published_at,can_reply,fetched_at,status,outcome,decision_json,config_hash,routed_at) "
                       "VALUES(?,1,?,?,?,?,?,1,?,'routed','auto_reply','{}',?,?)",
                       (cid, cid, "UCviewer", "Viewer", text, published, now, routed_hash, now))
            db.execute("INSERT INTO outbox(campaign_id,comment_id,purpose,parent_id,text,status,attempts,created_at) "
                       "VALUES(1,?,'auto',?,?,?,?,?)",
                       (cid, cid, out_text, out_status, 1 if out_status == "unknown" else 0, now))
            ids.append(cid)
        db.commit()
        db.close()
        return ids

    def open_upgraded(self):
        self.svc = self.new_service()
        return self.svc

    def test_recoverable_row_is_rebuilt_with_the_new_link(self):
        """The reviewer's scenario: an old queued GUIDE reply, destination changed, resumed."""
        old_text = "Here is the Chart Worksheet (PDF): " + self.cfg.triggers[0].destination_url
        (c,) = self.build_old_db([("GUIDE", self.cfg_hash, old_text, "pending")])
        svc = self.open_upgraded()
        row = self.outbox(c)
        self.assertEqual((row["config_hash"], row["video_id"]), (self.cfg_hash, self.cfg.video_id))  # recovered
        svc.pause()
        d = svc.config().to_dict()
        new_url = "http://127.0.0.1:8765/files/chart-worksheet-v2.pdf"
        d["triggers"][0]["destination_url"] = new_url
        svc.save_config(d)
        svc.resume(svc.authorization_summary()["config_hash"])
        svc.cycle()
        posted = self.sim.replies_to(c)
        self.assertEqual(len(posted), 1)
        self.assertIn(new_url, posted[0]["text"])
        self.assertNotEqual(posted[0]["text"], old_text)

    def test_unverifiable_rows_are_held_not_sent(self):
        old_text = "Here is the Chart Worksheet (PDF): http://old.example/worksheet.pdf"
        pending, unknown = self.build_old_db([("GUIDE", "0123456789abcdef", old_text, "pending"),
                                              ("send me the worksheet", None, old_text, "unknown")])
        svc = self.open_upgraded()
        for c in (pending, unknown):
            self.assertEqual(self.outbox(c)["status"], "held")
        reviews = {v["comment_id"]: v for v in svc.store.open_reviews(1) if v["kind"] == "unverified_reply"}
        self.assertEqual(set(reviews), {pending, unknown})
        self.assertIn("may already be on YouTube", reviews[unknown]["reason"])
        svc.cycle()
        self.assertEqual(self.sim.all_replies(), [])

    def test_upgrade_is_idempotent(self):
        self.build_old_db([("GUIDE", "0123456789abcdef", "old text", "pending")])
        self.open_upgraded().store.close()
        svc = self.open_upgraded()
        self.assertEqual(len([v for v in svc.store.open_reviews(1) if v["kind"] == "unverified_reply"]), 1)


class VideoBinding(Harness):
    """P1: a reply about a comment on video A must never be queued or sent after switching to video B."""

    def setUp(self):
        super().setUp()
        self.sim.add_video("DEMO-vid-B", "Second sample video")

    def switch_to_b(self):
        self.svc.pause()
        d = self.svc.config().to_dict()
        d["video_id"], d["video_title"] = "DEMO-vid-B", "Second sample video"
        self.svc.save_config(d)
        self.svc.resume(self.svc.authorization_summary()["config_hash"])

    def test_comment_and_review_record_their_video(self):
        self.start()
        c = self.comment("Which broker do you recommend?")
        self.svc.cycle()
        self.assertEqual(self.svc.store.comment(c)["video_id"], self.cfg.video_id)
        self.assertEqual(self.svc.store.open_reviews(self.svc.campaign()["id"])[0]["video_id"], self.cfg.video_id)

    def test_review_from_old_video_cannot_be_posted_after_switch(self):
        self.start()
        c = self.comment("Which broker do you recommend?")
        self.svc.cycle()
        rid = self.svc.store.open_reviews(self.svc.campaign()["id"])[0]["id"]
        self.switch_to_b()
        with self.assertRaises(ServiceError) as ctx:
            self.svc.review_reply(rid, "I don't recommend brokers in comments.")
        self.assertIn(self.cfg.video_id, str(ctx.exception))
        self.assertIsNone(self.svc.store._one("SELECT * FROM outbox WHERE comment_id=?", c))
        self.svc.cycle()
        self.assertEqual(self.sim.all_replies(), [])
        self.assertEqual(self.svc.store.get_review(rid)["status"], "open")   # still the creator's to dismiss

    def test_creator_reply_queued_before_switch_is_held_at_send(self):
        self.start()
        c = self.comment("Which broker do you recommend?")
        self.svc.cycle()
        rid = self.svc.store.open_reviews(self.svc.campaign()["id"])[0]["id"]
        self.svc.review_reply(rid, "I don't recommend brokers in comments.")   # queued on video A
        self.switch_to_b()                                                     # before it was sent
        self.svc.cycle()
        self.assertEqual(self.sim.all_replies(), [])
        row = self.svc.store._one("SELECT * FROM outbox WHERE comment_id=?", c)
        self.assertEqual((row["status"], row["video_id"]), ("held", self.cfg.video_id))


if __name__ == "__main__":
    unittest.main()
