"""Exercise the production request builder offline at the HTTP boundary."""
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from replydesk.youtube import LiveYouTube, AmbiguousSendError, PermanentError, QuotaExceeded
from replydesk.__main__ import main
from replydesk.demo import demo_config
from replydesk.oauth import AuthError, TokenProvider
from replydesk.store import Store


class LiveHTTP(unittest.TestCase):
    def setUp(self):
        self.client = LiveYouTube(lambda: "test-token")
        mock = patch("urllib.request.urlopen")
        self.addCleanup(mock.stop)
        self.send = mock.start()

    def test_thread_pages_and_approved_reply_request(self):
        self.send.side_effect = [io.BytesIO(b'{"items":[],"nextPageToken":"page2"}'),
                                 io.BytesIO(b'{"items":[]}'), io.BytesIO(b'{"id":"reply1"}')]
        first = self.client.list_threads("video")
        self.client.list_threads("video", first["nextPageToken"])
        self.assertEqual(self.client.insert_reply("parent", "Approved text"), {"id": "reply1"})
        first, second, reply = [c.args[0] for c in self.send.call_args_list]
        self.assertTrue(urlsplit(first.full_url).path.endswith("/commentThreads"))
        self.assertNotIn("pageToken", parse_qs(urlsplit(first.full_url).query))
        query = parse_qs(urlsplit(second.full_url).query)
        self.assertEqual((query["videoId"], query["pageToken"]), (["video"], ["page2"]))
        self.assertTrue(urlsplit(reply.full_url).path.endswith("/comments"))
        self.assertEqual(reply.method, "POST")
        self.assertEqual(reply.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(json.loads(reply.data), {"snippet": {"parentId": "parent", "textOriginal": "Approved text"}})

    def test_write_failures(self):
        for status, reason, error in [(401, "authError", PermanentError), (403, "quotaExceeded", QuotaExceeded)]:
            with self.subTest(reason=reason):
                body = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode()
                self.send.side_effect = HTTPError("url", status, reason, {}, io.BytesIO(body))
                with self.assertRaises(error):
                    self.client.insert_reply("parent", "Approved text")
        self.send.side_effect = TimeoutError()
        with self.assertRaises(AmbiguousSendError):
            self.client.insert_reply("parent", "Approved text")

    def test_expired_token_refreshes_before_request(self):
        with TemporaryDirectory() as root:
            token = Path(root) / "token.json"
            token.write_text(json.dumps(dict(refresh_token="refresh", client_id="client", client_secret="secret")))
            self.send.side_effect = [io.BytesIO(b'{"access_token":"renewed","expires_in":3600}'),
                                     io.BytesIO(b'{"items":[]}')]
            LiveYouTube(TokenProvider(str(token))).list_threads("video")
            self.assertEqual(self.send.call_args.args[0].get_header("Authorization"), "Bearer renewed")

    def test_revocation_clears_live_data_and_can_retry_remote_failure(self):
        with TemporaryDirectory() as root:
            token = Path(root) / "test-token.json"
            token.write_text('{"refresh_token":"test-only"}')
            db = Path(root) / "live" / "replydesk.sqlite"
            store = Store(str(db))
            cfg = demo_config("http://localhost")
            store.create_campaign("live", json.dumps(cfg.to_dict()), cfg.config_hash())
            store.db.close()
            with patch.dict(os.environ, REPLYDESK_DATA_ROOT=root, REPLYDESK_TOKEN_PATH=str(token)):
                self.send.side_effect = HTTPError("url", 503, "unavailable", {}, io.BytesIO())
                with self.assertRaises(AuthError):
                    main(["revoke"])
                self.assertTrue(token.exists())
                store = Store(str(db))
                self.assertIsNone(store.get_campaign())
                store.db.close()
                self.send.side_effect = HTTPError("url", 400, "invalid", {}, io.BytesIO(b'{"error":"invalid_token"}'))
                self.assertEqual(main(["revoke"]), 0)
                self.assertFalse(token.exists())
