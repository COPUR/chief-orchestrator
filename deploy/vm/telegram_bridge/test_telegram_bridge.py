import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import telegram_bridge as tb  # noqa: E402


class FakeTG(tb.Telegram):
    def __init__(self):
        self.dry_run = True
        self.calls = []

    def call(self, method, params, timeout=60):
        self.calls.append((method, params))
        return {"ok": True, "result": {"message_id": len(self.calls)}}


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["BRIDGE_STATE_DIR"] = self.tmp.name
        os.environ["TELEGRAM_ALLOWED_CHAT_ID"] = "111"
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sanitize_redacts_and_truncates(self):
        tok = "123456789:" + "A" * 35
        fence = chr(96) * 3
        out = tb.sanitize(f"token {tok} ghp_{'b' * 36} password=hunter2 {fence}print('x'){fence}")
        self.assertNotIn(tok, out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("print", out)
        self.assertLessEqual(len(tb.sanitize("x" * 5000)), tb.MAX_LEN)

    def test_allowlist(self):
        self.assertTrue(tb.is_allowed(111))
        self.assertTrue(tb.is_allowed("111"))
        self.assertFalse(tb.is_allowed(222))

    def test_status_command_only_for_allowed_chat(self):
        tg = FakeTG()
        tb.handle_update(tg, {"message": {"chat": {"id": 222}, "text": "/status"}})
        self.assertEqual(tg.calls, [])
        tb.handle_update(tg, {"message": {"chat": {"id": 111}, "text": "/status"}})
        self.assertEqual(tg.calls[0][0], "sendMessage")

    def test_notify_queue_and_flush(self):
        tb.notify("LEND working")
        tg = FakeTG()
        self.assertEqual(tb.flush_outbox(tg), 1)
        self.assertEqual(tg.calls[0][1]["text"], "LEND working")

    def test_approval_roundtrip(self):
        tb.request_approval("lend-42", "push branch card-42?", "LEND")
        tg = FakeTG()
        tb.post_pending_approvals(tg)
        kb = tg.calls[0][1]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in kb], ["Onayla", "Reddet"])
        self.assertIsNone(tb.read_decision("lend-42"))
        tb.handle_update(tg, {"callback_query": {"id": "c0", "data": "ok:lend-42",
                                                 "from": {"id": 999}, "message": {"chat": {"id": 999}}}})
        self.assertIsNone(tb.read_decision("lend-42"))
        tb.handle_update(tg, {"callback_query": {"id": "c1", "data": "no:lend-42",
                                                 "from": {"id": 111}, "message": {"chat": {"id": 111}}}})
        self.assertEqual(tb.read_decision("lend-42")["decision"], "rejected")

    def test_expiry(self):
        tb.request_approval("x1", "t")
        tb.post_pending_approvals(FakeTG())
        os.environ["BRIDGE_APPROVAL_TTL_SEC"] = "1"
        tb.expire_approvals(now=time.time() + 10)
        os.environ.pop("BRIDGE_APPROVAL_TTL_SEC")
        self.assertEqual(tb.read_decision("x1")["decision"], "expired")

    def test_bad_request_id(self):
        with self.assertRaises(SystemExit):
            tb.request_approval("../etc", "t")


if __name__ == "__main__":
    unittest.main()

