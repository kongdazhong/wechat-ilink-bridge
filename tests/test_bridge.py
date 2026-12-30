"""Offline tests: all HTTP is mocked, no network, no real credentials."""

import base64
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechat_ilink_bridge.cli import main, poll_once  # noqa: E402
from wechat_ilink_bridge.client import (  # noqa: E402
    ILinkClient, build_send_body, extract_text, normalise_message,
    parse_login_success)
from wechat_ilink_bridge.store import DataStore  # noqa: E402

OWNER = "owner@im.wechat"
STRANGER = "stranger@im.wechat"
BOT = "bot@im.bot"


def user_msg(mid, sender=OWNER, text="hello", ctx="ctx-1"):
    return {
        "message_id": mid, "from_user_id": sender, "to_user_id": BOT,
        "message_type": 1, "message_state": 2, "context_token": ctx,
        "create_time_ms": 123,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


class FakeTransport:
    """Scripted transport: routes by path, records every call."""

    def __init__(self):
        self.calls = []
        self.routes = {}  # path -> list of (status, payload_dict)

    def add(self, path, payload, status=200):
        self.routes.setdefault(path, []).append((status, payload))
        return self

    def __call__(self, method, url, headers, body, timeout):
        path = urlparse(url).path
        self.calls.append({
            "method": method, "url": url, "path": path, "headers": headers,
            "body": json.loads(body) if body else None,
            "query": parse_qs(urlparse(url).query),
        })
        queue = self.routes.get(path)
        if not queue:
            raise AssertionError(f"unexpected request {method} {url}")
        status, payload = queue.pop(0) if len(queue) > 1 else queue[0]
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, {}, raw

    def calls_to(self, path):
        return [c for c in self.calls if c["path"] == path]


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.store = DataStore(self.data_dir)
        self.transport = FakeTransport()
        self.lines = []

    def run_cli(self, *argv):
        return main(["--data-dir", str(self.data_dir), *argv],
                    transport=self.transport, out=self.lines.append)

    def seed_session_and_owner(self):
        self.store.save_session({"bot_token": "secret-token", "ilink_bot_id": BOT,
                                 "ilink_user_id": OWNER,
                                 "baseurl": "https://ilinkai.weixin.qq.com"})
        self.store.save_owner(OWNER)


class TestLoginParsing(BridgeTestCase):
    def test_parse_login_success_strips_bearer(self):
        session = parse_login_success({
            "status": "confirmed", "bot_token": "Bearer abc123",
            "ilink_bot_id": BOT, "ilink_user_id": OWNER,
            "baseurl": "https://ilinkai.weixin.qq.com/"})
        self.assertEqual(session["bot_token"], "abc123")
        self.assertEqual(session["baseurl"], "https://ilinkai.weixin.qq.com")

    def test_parse_login_success_rejects_unconfirmed(self):
        self.assertIsNone(parse_login_success({"status": "wait", "bot_token": "x"}))
        self.assertIsNone(parse_login_success({"status": "confirmed"}))

    def test_qrcode_saves_image_and_prints_markers(self):
        png = b"\x89PNG-fake"
        content = "data:image/png;base64," + base64.b64encode(png).decode()
        self.transport.add("/ilink/bot/get_bot_qrcode",
                           {"qrcode": "qr-1", "qrcode_img_content": content})
        self.assertEqual(self.run_cli("qrcode"), 0)
        self.assertIn("QR_CODE:qr-1", self.lines)
        image_lines = [l for l in self.lines if l.startswith("QR_IMAGE:")]
        self.assertEqual(len(image_lines), 1)
        path = Path(image_lines[0].split(":", 1)[1])
        self.assertEqual(path.read_bytes(), png)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        call = self.transport.calls[0]
        self.assertEqual(call["query"].get("bot_type"), ["3"])

    def test_login_polls_redirects_and_saves_session_0600(self):
        self.transport.add("/ilink/bot/get_qrcode_status", {"status": "wait"})
        self.transport.add("/ilink/bot/get_qrcode_status",
                           {"status": "scaned_but_redirect",
                            "redirect_host": "redirect.example.com"})
        self.transport.add("/ilink/bot/get_qrcode_status", {
            "status": "confirmed", "bot_token": "tok-9", "ilink_bot_id": BOT,
            "ilink_user_id": OWNER, "baseurl": "https://ilinkai.weixin.qq.com"})
        rc = main(["--data-dir", str(self.data_dir), "login", "qr-1",
                   "--timeout", "60", "--interval", "0"],
                  transport=self.transport, out=self.lines.append)
        self.assertEqual(rc, 0)
        session = self.store.load_session()
        self.assertEqual(session["bot_token"], "tok-9")
        self.assertEqual(stat.S_IMODE(self.store.session_path.stat().st_mode), 0o600)
        self.assertTrue(any(l.startswith("LOGIN_OK") for l in self.lines))
        self.assertFalse(any("tok-9" in l for l in self.lines))
        # third poll went to the redirect host
        self.assertIn("redirect.example.com", self.transport.calls[2]["url"])

    def test_login_expired_refreshes_qrcode(self):
        self.transport.add("/ilink/bot/get_qrcode_status", {"status": "expired"})
        self.transport.add("/ilink/bot/get_bot_qrcode",
                           {"qrcode": "qr-2", "qrcode_img_content": "https://x/qr.png"})
        self.transport.add("/ilink/bot/get_qrcode_status", {
            "status": "confirmed", "bot_token": "tok", "ilink_bot_id": BOT,
            "ilink_user_id": OWNER})
        rc = main(["--data-dir", str(self.data_dir), "login", "qr-1",
                   "--timeout", "60", "--interval", "0"],
                  transport=self.transport, out=self.lines.append)
        self.assertEqual(rc, 0)
        self.assertIn("QR_CODE:qr-2", self.lines)
        self.assertIn("QR_URL:https://x/qr.png", self.lines)


class TestMessageParsing(unittest.TestCase):
    def test_extract_text_and_voice_transcript(self):
        self.assertEqual(extract_text(user_msg(1, text="hi")), "hi")
        voice = {"item_list": [{"type": 3, "voice_item": {"text": "spoken"}}]}
        self.assertEqual(extract_text(voice), "spoken")
        image = {"item_list": [{"type": 2, "image_item": {}}]}
        self.assertIsNone(extract_text(image))
        self.assertIsNone(extract_text({}))

    def test_normalise_skips_bot_and_malformed(self):
        bot_msg = user_msg(2)
        bot_msg["message_type"] = 2
        self.assertIsNone(normalise_message(bot_msg))
        self.assertIsNone(normalise_message({"message_type": 1}))
        self.assertIsNone(normalise_message("nope"))
        record = normalise_message(user_msg(3))
        self.assertEqual(record["message_id"], "message_id:3")
        self.assertEqual(record["text"], "hello")


class TestPoll(BridgeTestCase):
    def test_owner_filter_cursor_and_dedupe(self):
        self.seed_session_and_owner()
        self.transport.add("/ilink/bot/getupdates", {
            "ret": 0, "get_updates_buf": "cursor-2",
            "msgs": [user_msg(1, text="from owner"),
                     user_msg(2, sender=STRANGER, text="from stranger")]})
        # second round: server replays message 1 (stale cursor behaviour)
        self.transport.add("/ilink/bot/getupdates", {
            "ret": 0, "get_updates_buf": "cursor-3",
            "msgs": [user_msg(1, text="from owner")]})
        self.assertEqual(self.run_cli("poll"), 0)
        self.assertEqual(self.run_cli("poll"), 0)
        inbox = self.store.read_inbox()
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0]["text"], "from owner")
        state = self.store.load_state()
        self.assertEqual(state["get_updates_buf"], "cursor-3")
        self.assertEqual(state["context_tokens"][OWNER], "ctx-1")
        # cursor from round 1 was sent in round 2
        second = self.transport.calls_to("/ilink/bot/getupdates")[1]
        self.assertEqual(second["body"]["get_updates_buf"], "cursor-2")
        self.assertIn("base_info", second["body"])
        headers = second["headers"]
        self.assertEqual(headers["Authorization"], "Bearer secret-token")
        self.assertEqual(headers["AuthorizationType"], "ilink_bot_token")
        uin = base64.b64decode(headers["X-WECHAT-UIN"]).decode()
        self.assertTrue(uin.isdigit())

    def test_poll_requires_owner(self):
        self.store.save_session({"bot_token": "t", "ilink_bot_id": BOT})
        self.assertEqual(self.run_cli("poll"), 1)


class TestBind(BridgeTestCase):
    def test_bind_first_sender_and_welcome(self):
        self.store.save_session({"bot_token": "t", "ilink_bot_id": BOT,
                                 "baseurl": "https://ilinkai.weixin.qq.com"})
        self.transport.add("/ilink/bot/getupdates", {
            "ret": 0, "get_updates_buf": "c1",
            "msgs": [user_msg(7, sender=STRANGER, text="bind me")]})
        self.transport.add("/ilink/bot/sendmessage", {})
        self.assertEqual(self.run_cli("bind", "--timeout", "30"), 0)
        self.assertEqual(self.store.load_owner()["owner_id"], STRANGER)
        self.assertIn(f"BIND_OK:{STRANGER}", self.lines)
        send = self.transport.calls_to("/ilink/bot/sendmessage")[0]
        self.assertEqual(send["body"]["msg"]["to_user_id"], STRANGER)
        # binding again is a no-op
        self.lines.clear()
        self.assertEqual(self.run_cli("bind"), 0)
        self.assertIn(f"ALREADY_BOUND:{STRANGER}", self.lines)


class TestSend(BridgeTestCase):
    def test_send_body_construction(self):
        body = build_send_body(OWNER, "hi there", context_token="ctx-9",
                               client_id="cid-1")
        msg = body["msg"]
        self.assertEqual(msg["from_user_id"], "")
        self.assertEqual(msg["to_user_id"], OWNER)
        self.assertEqual(msg["client_id"], "cid-1")
        self.assertEqual(msg["message_type"], 2)
        self.assertEqual(msg["message_state"], 2)
        self.assertEqual(msg["context_token"], "ctx-9")
        self.assertEqual(msg["item_list"],
                         [{"type": 1, "text_item": {"text": "hi there"}}])
        self.assertIn("channel_version", body["base_info"])

    def test_send_uses_stored_context_token_and_idempotency(self):
        self.seed_session_and_owner()
        state = self.store.load_state()
        state["context_tokens"][OWNER] = "stored-ctx"
        self.store.save_state(state)
        self.transport.add("/ilink/bot/sendmessage", {})
        self.assertEqual(
            self.run_cli("send", "--key", "reply-1", "hello owner"), 0)
        self.assertEqual(
            self.run_cli("send", "--key", "reply-1", "hello owner"), 0)
        self.assertEqual(self.lines, ["SEND_OK", "SEND_ALREADY_SENT"])
        sends = self.transport.calls_to("/ilink/bot/sendmessage")
        self.assertEqual(len(sends), 1)  # second send never hit the network
        self.assertEqual(sends[0]["body"]["msg"]["context_token"], "stored-ctx")
        self.assertTrue(sends[0]["body"]["msg"]["client_id"].startswith("bridge-"))

    def test_send_error_propagates_and_key_not_recorded(self):
        self.seed_session_and_owner()
        self.transport.add("/ilink/bot/sendmessage",
                           {"ret": -1, "errcode": -14, "errmsg": "session timeout"})
        self.assertEqual(self.run_cli("send", "--key", "k1", "hi"), 1)
        self.assertNotIn("k1", self.store.load_state()["sent_keys"])


class TestQueueAndHealth(BridgeTestCase):
    def test_atomic_inbox_write_permissions_and_ack(self):
        self.store.append_inbox([{"message_id": "message_id:1", "text": "a"}])
        self.store.append_inbox([{"message_id": "message_id:1", "text": "dup"},
                                 {"message_id": "message_id:2", "text": "b"}])
        inbox = self.store.read_inbox()
        self.assertEqual([i["text"] for i in inbox], ["a", "b"])
        self.assertEqual(stat.S_IMODE(self.store.inbox_path.stat().st_mode), 0o600)
        leftovers = [p.name for p in self.data_dir.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        self.assertEqual(self.run_cli("ack", "message_id:1"), 0)
        self.assertEqual([i["text"] for i in self.store.read_inbox()], ["b"])

    def test_health_never_prints_token(self):
        self.seed_session_and_owner()
        self.assertEqual(self.run_cli("health"), 0)
        report = json.loads("\n".join(self.lines))
        self.assertTrue(report["session_present"])
        self.assertTrue(report["owner_bound"])
        self.assertNotIn("secret-token", "\n".join(self.lines))

    def test_health_exit_codes(self):
        self.assertEqual(self.run_cli("health"), 2)  # no session
        self.store.save_session({"bot_token": "t"})
        self.lines.clear()
        self.assertEqual(self.run_cli("health"), 1)  # session, no owner


class TestWatch(BridgeTestCase):
    def test_watch_max_rounds_queues(self):
        self.seed_session_and_owner()
        self.transport.add("/ilink/bot/getupdates", {
            "ret": 0, "get_updates_buf": "c1", "msgs": [user_msg(1)]})
        self.assertEqual(self.run_cli("watch", "--max-rounds", "1"), 0)
        self.assertEqual(len(self.store.read_inbox()), 1)
        self.assertTrue(self.store.heartbeat_path.exists())


class TestClientErrors(unittest.TestCase):
    def test_http_error_raises(self):
        transport = FakeTransport().add("/ilink/bot/getupdates",
                                        {"errmsg": "boom"}, status=500)
        client = ILinkClient(bot_token="t", transport=transport)
        with self.assertRaises(Exception) as ctx:
            client.get_updates("")
        self.assertIn("500", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class TestLocking(BridgeTestCase):
    def test_poll_network_call_does_not_hold_lock(self):
        # Regression: watch long-poll held the lock for ~40s, so a
        # concurrent `send` timed out acquiring it. The network call
        # must happen outside the lock.
        self.seed_session_and_owner()
        store = self.store
        acquired = []

        def transport(method, url, headers, body, timeout):
            with store.lock(timeout=1.0):
                acquired.append(True)
            payload = {"msgs": [user_msg("m-lock")],
                       "get_updates_buf": "cursor-1"}
            return 200, {}, json.dumps(payload).encode()

        client = ILinkClient(base_url="https://ilinkai.weixin.qq.com",
                             bot_token="tok", transport=transport)
        result = poll_once(store, client, owner_id=OWNER, queue=True)
        self.assertEqual(acquired, [True])
        self.assertEqual(result["queued"], 1)

    def test_stale_lock_from_dead_process_is_stolen(self):
        self.store.ensure_dir()
        # PID 1 is alive; use an implausibly large PID for a dead holder.
        self.store.lock_path.write_text("99999999")
        with self.store.lock(timeout=2.0):
            pass
        self.assertFalse(self.store.lock_path.exists())
