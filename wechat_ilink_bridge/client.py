"""Minimal client for the WeChat iLink bot HTTP/JSON interface.

Written from scratch against the publicly documented protocol facts
(endpoint paths and field names). No third-party code or dependencies;
the default transport is urllib from the standard library.

Protocol facts used here (see README for sources and what still needs
live verification):
  base URL            https://ilinkai.weixin.qq.com
  GET  /ilink/bot/get_bot_qrcode?bot_type=3
  GET  /ilink/bot/get_qrcode_status?qrcode=...
  POST /ilink/bot/getupdates     long poll, cursor field get_updates_buf
  POST /ilink/bot/sendmessage
  headers: AuthorizationType: ilink_bot_token,
           Authorization: Bearer <bot_token>,
           X-WECHAT-UIN: base64(str(random uint32))
  send body: {"msg": {from_user_id: "", to_user_id, client_id,
                      message_type: 2, message_state: 2,
                      item_list: [{type: 1, text_item: {text}}],
                      context_token},
              "base_info": {"channel_version": ...}}
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from . import __version__

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
BOT_TYPE = 3

# transport(method, url, headers, body_bytes_or_None, timeout_seconds)
#   -> (status_code, response_headers_dict, response_body_bytes)
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, dict[str, str], bytes]]


class ILinkError(RuntimeError):
    def __init__(self, message: str, *, errcode: Any = None, status: int | None = None) -> None:
        super().__init__(message)
        self.errcode = errcode
        self.status = status


def urllib_transport(method: str, url: str, headers: dict[str, str],
                     body: bytes | None, timeout: float) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:  # non-2xx still carries a body worth parsing
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read()


def _client_version_uint32(version: str = __version__) -> int:
    """Encode x.y.z as 0x00MMNNPP, the documented header format."""
    parts = []
    for chunk in version.split(".")[:3]:
        digits = "".join(c for c in chunk if c.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    major, minor, patch = (min(p, 255) for p in parts)
    return (major << 16) | (minor << 8) | patch


def build_headers(bot_token: str | None = None, *, json_body: bool = False) -> dict[str, str]:
    headers = {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": str(_client_version_uint32()),
        "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
        "AuthorizationType": "ilink_bot_token",
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    if bot_token:
        headers["Authorization"] = f"Bearer {bot_token}"
    return headers


def base_info() -> dict[str, str]:
    return {"channel_version": __version__}


@dataclass
class ILinkClient:
    base_url: str = DEFAULT_BASE_URL
    bot_token: str | None = None
    transport: Transport = field(default=urllib_transport)

    def __post_init__(self) -> None:
        self.base_url = (self.base_url or DEFAULT_BASE_URL).rstrip("/")

    # -- low level -------------------------------------------------------
    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                 body: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = build_headers(self.bot_token, json_body=body is not None)
        try:
            status, _resp_headers, resp_body = self.transport(method, url, headers, raw, timeout)
        except ILinkError:
            raise
        except Exception as exc:  # network error, timeout, DNS, ...
            raise ILinkError(f"request to {path} failed: {exc}") from exc
        text = resp_body.decode("utf-8", errors="replace").strip() if resp_body else ""
        data: dict[str, Any] = {}
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                data = parsed
            elif status >= 400:
                raise ILinkError(f"{path} returned HTTP {status}: {text[:200]}", status=status)
        if status >= 400:
            raise ILinkError(
                f"{path} returned HTTP {status}: {data.get('errmsg') or text[:200]}",
                errcode=data.get("errcode"), status=status)
        # Some endpoints report errors in-band with ret/errcode instead of HTTP.
        errcode = data.get("errcode")
        ret = data.get("ret")
        if (isinstance(errcode, int) and errcode != 0) or (isinstance(ret, int) and ret != 0):
            raise ILinkError(
                f"{path} error ret={ret} errcode={errcode} errmsg={data.get('errmsg')}",
                errcode=errcode if errcode is not None else ret, status=status)
        return data

    # -- login -------------------------------------------------------------
    def get_qrcode(self) -> dict[str, Any]:
        """Return the raw get_bot_qrcode payload (defensively normalised)."""
        data = self._request("GET", "/ilink/bot/get_bot_qrcode",
                             params={"bot_type": BOT_TYPE}, timeout=15.0)
        qrcode = data.get("qrcode") or data.get("qrcode_id") or data.get("qr_code")
        if not qrcode:
            raise ILinkError(f"get_bot_qrcode response has no qrcode field: {sorted(data)}")
        return {
            "qrcode": str(qrcode),
            "qrcode_img_content": data.get("qrcode_img_content") or data.get("qrcode_url")
                                  or data.get("url") or "",
            "raw_keys": sorted(data),
        }

    def get_qrcode_status(self, qrcode: str, *, timeout: float = 35.0) -> dict[str, Any]:
        return self._request("GET", "/ilink/bot/get_qrcode_status",
                             params={"qrcode": qrcode}, timeout=timeout)

    # -- messaging -----------------------------------------------------------
    def get_updates(self, cursor: str, *, timeout: float = 40.0) -> dict[str, Any]:
        body = {"get_updates_buf": cursor or "", "base_info": base_info()}
        return self._request("POST", "/ilink/bot/getupdates", body=body, timeout=timeout)

    def send_text(self, to_user_id: str, text: str, *, context_token: str = "",
                  client_id: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
        body = build_send_body(to_user_id, text, context_token=context_token,
                               client_id=client_id)
        return self._request("POST", "/ilink/bot/sendmessage", body=body, timeout=timeout)


def build_send_body(to_user_id: str, text: str, *, context_token: str = "",
                    client_id: str | None = None) -> dict[str, Any]:
    return {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id or uuid.uuid4().hex,
            "message_type": 2,   # BOT
            "message_state": 2,  # FINISH
            "item_list": [{"type": 1, "text_item": {"text": text}}],
            "context_token": context_token or "",
        },
        "base_info": base_info(),
    }


def client_id_for_key(idempotency_key: str) -> str:
    """Stable client_id for an idempotency key, so a retried send reuses the
    same client_id and the server can deduplicate it too."""
    return "bridge-" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Inbound message parsing (defensive: field presence varies by version)
# ---------------------------------------------------------------------------

def extract_text(msg: dict[str, Any]) -> str | None:
    """Text of a message, or None if it carries no text item.
    Voice items sometimes carry a server-side transcript in text; use it."""
    items = msg.get("item_list")
    if not isinstance(items, list):
        return None
    texts: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == 1:
            text_item = item.get("text_item")
            if isinstance(text_item, dict) and isinstance(text_item.get("text"), str):
                texts.append(text_item["text"])
        elif itype == 3:
            voice_item = item.get("voice_item")
            if isinstance(voice_item, dict) and isinstance(voice_item.get("text"), str) \
                    and voice_item["text"]:
                texts.append(voice_item["text"])
    return "\n".join(texts) if texts else None


def message_key(msg: dict[str, Any]) -> str:
    """Stable dedupe key for an inbound message."""
    for field_name in ("message_id", "msg_id", "seq", "client_id"):
        value = msg.get(field_name)
        if value not in (None, "", 0):
            return f"{field_name}:{value}"
    digest = hashlib.sha256(
        json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    return f"hash:{digest}"


def normalise_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a raw WeixinMessage into a queue record, or None to skip it
    (bot's own messages, malformed entries). Non-text messages are kept as
    records with text=None so the agent can see something arrived."""
    if not isinstance(msg, dict):
        return None
    from_user_id = msg.get("from_user_id")
    if not isinstance(from_user_id, str) or not from_user_id:
        return None
    if msg.get("message_type") == 2:  # our own BOT messages echoed back
        return None
    return {
        "message_id": message_key(msg),
        "from_user_id": from_user_id,
        "to_user_id": msg.get("to_user_id") or "",
        "text": extract_text(msg),
        "context_token": msg.get("context_token") or "",
        "create_time_ms": msg.get("create_time_ms"),
        "group_id": msg.get("group_id") or "",
        "raw_message_type": msg.get("message_type"),
        "item_types": [i.get("type") for i in msg.get("item_list") or []
                       if isinstance(i, dict)],
    }


def parse_login_success(data: dict[str, Any]) -> dict[str, Any] | None:
    """Session dict from a confirmed get_qrcode_status payload, else None."""
    if data.get("status") != "confirmed":
        return None
    token = data.get("bot_token") or ""
    if isinstance(token, str) and token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return None
    return {
        "bot_token": token,
        "ilink_bot_id": data.get("ilink_bot_id") or "",
        "ilink_user_id": data.get("ilink_user_id") or "",
        "baseurl": (data.get("baseurl") or data.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
    }
