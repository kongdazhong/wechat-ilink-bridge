"""Command line interface.

Subcommands: qrcode, login, bind, poll, watch, send, inbox, ack, health.
Machine-readable marker lines (QR_CODE:, LOGIN_OK, BIND_OK, ...) are printed
to stdout so an agent driving this CLI can parse them; human hints go to
stderr. Credentials are never printed.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .client import (DEFAULT_BASE_URL, ILinkClient, ILinkError, Transport,
                     client_id_for_key, normalise_message, parse_login_success)
from .store import DataStore, atomic_write_bytes

WELCOME_TEXT = "你好，我是 Muse。微信桥已绑定成功，以后可以直接在这里找我。"


def _client(store: DataStore, transport: Transport | None = None) -> ILinkClient:
    session = store.load_session() or {}
    kwargs: dict[str, Any] = {
        "base_url": session.get("baseurl") or DEFAULT_BASE_URL,
        "bot_token": session.get("bot_token"),
    }
    if transport is not None:
        kwargs["transport"] = transport
    return ILinkClient(**kwargs)


def _require_session(store: DataStore) -> dict[str, Any]:
    session = store.load_session()
    if not session:
        raise ILinkError("no session yet: run `qrcode` then `login <QR_CODE>` first")
    return session


# ---------------------------------------------------------------------------
# qrcode / login
# ---------------------------------------------------------------------------

def save_qrcode_image(store: DataStore, img_content: str) -> Path | None:
    """Persist a data-URI QR image into the data dir; return its path."""
    if not img_content.startswith("data:image/"):
        return None
    header, _, payload = img_content.partition(",")
    if ";base64" not in header or not payload:
        return None
    ext = "png" if "png" in header else "jpg" if "jpeg" in header or "jpg" in header else "img"
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    store.ensure_dir()
    path = store.dir / f"qrcode.{ext}"
    atomic_write_bytes(path, raw)
    return path


def emit_qrcode(store: DataStore, client: ILinkClient, out: Callable[[str], None]) -> str:
    info = client.get_qrcode()
    out(f"QR_CODE:{info['qrcode']}")
    content = info.get("qrcode_img_content") or ""
    image_path = save_qrcode_image(store, content) if content else None
    if image_path is not None:
        out(f"QR_IMAGE:{image_path}")
    elif content.startswith(("http://", "https://")):
        out(f"QR_URL:{content}")
    elif content:
        out(f"QR_CONTENT:{content}")
    return info["qrcode"]


def cmd_qrcode(args: argparse.Namespace, store: DataStore,
               transport: Transport | None, out: Callable[[str], None]) -> int:
    emit_qrcode(store, _client(store, transport), out)
    print("Scan the QR code with WeChat within ~1-2 minutes, then run "
          "`login <QR_CODE>`.", file=sys.stderr)
    return 0


def cmd_login(args: argparse.Namespace, store: DataStore,
              transport: Transport | None, out: Callable[[str], None],
              *, sleep: Callable[[float], None] = time.sleep,
              now: Callable[[], float] = time.time) -> int:
    client = _client(store, transport)
    qrcode = args.qrcode or emit_qrcode(store, client, out)
    deadline = now() + args.timeout
    refreshes = 0
    while now() < deadline:
        data = client.get_qrcode_status(qrcode)
        status = data.get("status") or ""
        session = parse_login_success(data)
        if session is not None:
            session["saved_at"] = int(now())
            store.save_session(session)
            out(f"LOGIN_OK bot_id={session['ilink_bot_id']} user_id={session['ilink_user_id']}")
            print("Session saved. Next: run `bind` and send the bot a WeChat "
                  "message within the binding window.", file=sys.stderr)
            return 0
        if status == "confirmed":
            raise ILinkError("login confirmed but response carried no bot_token")
        if status == "scaned_but_redirect":
            host = data.get("redirect_host") or ""
            if host:
                client.base_url = f"https://{host}".rstrip("/")
                out(f"LOGIN_REDIRECT host={host}")
        elif status == "expired":
            refreshes += 1
            if refreshes > 3:
                out("LOGIN_EXPIRED")
                return 1
            out("QR_EXPIRED_REFRESHING")
            qrcode = emit_qrcode(store, client, out)
        elif status in ("wait", "scaned", "scanned", ""):
            out(f"LOGIN_WAITING status={status or 'unknown'}")
        else:
            out(f"LOGIN_WAITING status={status}")
        sleep(args.interval)
    out("LOGIN_TIMEOUT")
    return 1


# ---------------------------------------------------------------------------
# shared long-poll step
# ---------------------------------------------------------------------------

def poll_once(store: DataStore, client: ILinkClient, *, timeout: float = 40.0,
              owner_id: str | None = None, queue: bool = True) -> dict[str, Any]:
    """One getupdates round. Updates the persisted cursor, optionally queues
    owner messages. Returns stats plus the normalised records seen."""
    # Network long-poll happens WITHOUT the inter-process lock, so a
    # concurrent `send` is never blocked behind a ~40s getupdates call.
    # The lock only guards the short state-merge below.
    cursor = (store.load_state().get("get_updates_buf") or "")
    data = client.get_updates(cursor, timeout=timeout)
    new_cursor = data.get("get_updates_buf")
    raw_msgs = data.get("msgs") or data.get("messages") or []
    records = [r for r in (normalise_message(m) for m in raw_msgs if isinstance(m, dict))
               if r is not None]
    with store.lock():
        state = store.load_state()
        if isinstance(new_cursor, str) and new_cursor:
            state["get_updates_buf"] = new_cursor
        seen = set(state.get("seen_message_ids") or [])
        fresh: list[dict[str, Any]] = []
        for record in records:
            if record["message_id"] in seen:
                continue
            seen.add(record["message_id"])
            fresh.append(record)
        state["seen_message_ids"] = sorted(seen)[-2000:]
        for record in fresh:
            if record.get("context_token"):
                state.setdefault("context_tokens", {})[record["from_user_id"]] = \
                    record["context_token"]
        state["last_poll_at"] = int(time.time())
        state.pop("last_error", None)
        queued = 0
        if queue:
            to_queue = [r for r in fresh
                        if owner_id is None or r["from_user_id"] == owner_id]
            queued = store.append_inbox(to_queue)
        store.save_state(state)
        store.touch_heartbeat({"queued": queued, "received": len(records)})
    return {"received": len(records), "fresh": fresh, "queued": queued,
            "cursor_updated": bool(new_cursor)}


# ---------------------------------------------------------------------------
# bind / poll / watch
# ---------------------------------------------------------------------------

def cmd_bind(args: argparse.Namespace, store: DataStore,
             transport: Transport | None, out: Callable[[str], None],
             *, now: Callable[[], float] = time.time) -> int:
    _require_session(store)
    existing = store.load_owner()
    if existing:
        out(f"ALREADY_BOUND:{existing['owner_id']}")
        return 0
    client = _client(store, transport)
    deadline = now() + args.timeout
    out(f"BIND_WAITING window_seconds={int(args.timeout)}")
    print("Send the bot any WeChat message now; the first sender becomes "
          "the owner.", file=sys.stderr)
    while now() < deadline:
        remaining = max(1.0, deadline - now())
        result = poll_once(store, client, timeout=min(40.0, remaining + 5),
                           owner_id=None, queue=False)
        for record in result["fresh"]:
            owner = store.save_owner(record["from_user_id"])
            out(f"BIND_OK:{owner['owner_id']}")
            if not args.no_welcome:
                try:
                    _send_text(store, client, owner["owner_id"], WELCOME_TEXT,
                               context_token=record.get("context_token") or "",
                               key=f"welcome-{owner['owner_id']}")
                    out("BIND_WELCOME_SENT")
                except ILinkError as exc:
                    out(f"BIND_WELCOME_FAILED:{exc}")
            return 0
    out("BIND_TIMEOUT")
    return 1


def cmd_poll(args: argparse.Namespace, store: DataStore,
             transport: Transport | None, out: Callable[[str], None]) -> int:
    _require_session(store)
    owner = store.load_owner()
    if not owner:
        raise ILinkError("no owner bound yet: run `bind` first")
    client = _client(store, transport)
    result = poll_once(store, client, timeout=args.timeout,
                       owner_id=owner["owner_id"], queue=True)
    out(f"POLL_OK received={result['received']} queued={result['queued']}")
    return 0


def cmd_watch(args: argparse.Namespace, store: DataStore,
              transport: Transport | None, out: Callable[[str], None],
              *, sleep: Callable[[float], None] = time.sleep) -> int:
    _require_session(store)
    owner = store.load_owner()
    if not owner:
        raise ILinkError("no owner bound yet: run `bind` first")
    client = _client(store, transport)
    failures = 0
    rounds = 0
    out("WATCH_STARTED")
    while True:
        try:
            result = poll_once(store, client, timeout=args.timeout,
                               owner_id=owner["owner_id"], queue=True)
            failures = 0
            if result["queued"]:
                out(f"WATCH_QUEUED count={result['queued']}")
        except ILinkError as exc:
            failures += 1
            state = store.load_state()
            state["last_error"] = str(exc)
            state["last_error_at"] = int(time.time())
            store.save_state(state)
            out(f"WATCH_ERROR failures={failures} error={exc}")
            if exc.errcode == -14:
                # Documented session-timeout signal: back off hard instead of
                # hammering; a re-scan may be needed.
                out("TOKEN_EXPIRED_OR_STALE errcode=-14")
                sleep(args.session_backoff)
            else:
                sleep(min(30.0, 2.0 * failures))
        rounds += 1
        if args.max_rounds and rounds >= args.max_rounds:
            out("WATCH_STOPPED")
            return 0


# ---------------------------------------------------------------------------
# send / inbox / ack / health
# ---------------------------------------------------------------------------

def _send_text(store: DataStore, client: ILinkClient, to_user_id: str, text: str,
               *, context_token: str = "", key: str | None = None) -> str:
    """Send with idempotency. Returns 'sent' or 'already_sent'."""
    with store.lock():
        state = store.load_state()
        if key and key in (state.get("sent_keys") or {}):
            return "already_sent"
    if not context_token:
        context_token = (state.get("context_tokens") or {}).get(to_user_id, "")
    client_id = client_id_for_key(key) if key else None
    client.send_text(to_user_id, text, context_token=context_token, client_id=client_id)
    if key:
        with store.lock():
            state = store.load_state()
            state.setdefault("sent_keys", {})[key] = {
                "to_user_id": to_user_id, "client_id": client_id,
                "sent_at": int(time.time()),
            }
            store.save_state(state)
    return "sent"


def cmd_send(args: argparse.Namespace, store: DataStore,
             transport: Transport | None, out: Callable[[str], None]) -> int:
    _require_session(store)
    owner = store.load_owner()
    to_user_id = args.to or (owner or {}).get("owner_id")
    if not to_user_id:
        raise ILinkError("no recipient: bind an owner first or pass --to")
    text = sys.stdin.read() if args.text == "-" else args.text
    if not text:
        raise ILinkError("empty text")
    client = _client(store, transport)
    result = _send_text(store, client, to_user_id, text,
                        context_token=args.context_token or "", key=args.key)
    out("SEND_ALREADY_SENT" if result == "already_sent" else "SEND_OK")
    return 0


def cmd_inbox(args: argparse.Namespace, store: DataStore,
              transport: Transport | None, out: Callable[[str], None]) -> int:
    for item in store.read_inbox():
        out(json.dumps(item, ensure_ascii=False))
    return 0


def cmd_ack(args: argparse.Namespace, store: DataStore,
            transport: Transport | None, out: Callable[[str], None]) -> int:
    with store.lock():
        removed = store.ack_inbox(args.message_ids)
    out(f"ACK_OK removed={removed}")
    return 0


def cmd_health(args: argparse.Namespace, store: DataStore,
               transport: Transport | None, out: Callable[[str], None]) -> int:
    session = store.load_session()
    owner = store.load_owner()
    state = store.load_state()
    inbox = store.read_inbox()
    heartbeat = None
    if store.heartbeat_path.exists():
        try:
            heartbeat = json.loads(store.heartbeat_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            heartbeat = None
    report = {
        "version": __version__,
        "data_dir": str(store.dir),
        "session_present": bool(session),
        "bot_id": (session or {}).get("ilink_bot_id") or None,
        "session_saved_at": (session or {}).get("saved_at"),
        "owner_bound": bool(owner),
        "owner_id": (owner or {}).get("owner_id"),
        "inbox_queued": len(inbox),
        "cursor_present": bool(state.get("get_updates_buf")),
        "last_poll_at": state.get("last_poll_at"),
        "last_error": state.get("last_error"),
        "heartbeat": heartbeat,
    }
    out(json.dumps(report, ensure_ascii=False, indent=2))
    if not session:
        return 2
    if not owner:
        return 1
    return 0


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-ilink-bridge",
        description="Self-written WeChat iLink bridge (text MVP).")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--data-dir", default=None,
                        help="runtime data directory (default: "
                             "$WECHAT_ILINK_DATA_DIR or ~/.local/share/wechat-ilink-bridge)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("qrcode", help="fetch a login QR code")

    p_login = sub.add_parser("login", help="poll scan status and save the session")
    p_login.add_argument("qrcode", nargs="?", default=None,
                         help="QR_CODE id from `qrcode` (omit to fetch a fresh one)")
    p_login.add_argument("--timeout", type=float, default=300.0)
    p_login.add_argument("--interval", type=float, default=2.0)

    p_bind = sub.add_parser("bind", help="bind the first sender in the window as owner")
    p_bind.add_argument("--timeout", type=float, default=600.0)
    p_bind.add_argument("--no-welcome", action="store_true")

    p_poll = sub.add_parser("poll", help="one long-poll round; queue owner messages")
    p_poll.add_argument("--timeout", type=float, default=40.0)

    p_watch = sub.add_parser("watch", help="long-poll forever, queueing owner messages")
    p_watch.add_argument("--timeout", type=float, default=40.0)
    p_watch.add_argument("--max-rounds", type=int, default=0,
                         help="stop after N rounds (0 = forever; mainly for tests)")
    p_watch.add_argument("--session-backoff", type=float, default=3600.0,
                         help="pause after errcode -14 (session timeout)")

    p_send = sub.add_parser("send", help="send a text message")
    p_send.add_argument("--to", default=None, help="recipient id (default: bound owner)")
    p_send.add_argument("--context-token", default=None)
    p_send.add_argument("--key", default=None,
                        help="idempotency key; a repeat send with the same key is a no-op")
    p_send.add_argument("text", help="message text, or - to read from stdin")

    sub.add_parser("inbox", help="print queued inbound messages as JSON lines")

    p_ack = sub.add_parser("ack", help="remove processed messages from the inbox")
    p_ack.add_argument("message_ids", nargs="+")

    sub.add_parser("health", help="report session/owner/queue state (no credentials)")
    return parser


COMMANDS: dict[str, Callable[..., int]] = {
    "qrcode": cmd_qrcode,
    "login": cmd_login,
    "bind": cmd_bind,
    "poll": cmd_poll,
    "watch": cmd_watch,
    "send": cmd_send,
    "inbox": cmd_inbox,
    "ack": cmd_ack,
    "health": cmd_health,
}


def main(argv: list[str] | None = None, *, transport: Transport | None = None,
         out: Callable[[str], None] = print) -> int:
    args = build_parser().parse_args(argv)
    store = DataStore(args.data_dir)
    if os.environ.get("WECHAT_ILINK_DATA_DIR") and not args.data_dir:
        store = DataStore(os.environ["WECHAT_ILINK_DATA_DIR"])
    try:
        return COMMANDS[args.command](args, store, transport, out)
    except ILinkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except TimeoutError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
