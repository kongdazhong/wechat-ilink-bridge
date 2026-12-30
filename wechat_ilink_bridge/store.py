"""Local state storage for the bridge.

Everything that can identify an account or carry a credential lives in a
data directory outside the repository. Files are written atomically
(temp file + fsync + rename) with 0600 permissions.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

ENV_DATA_DIR = "WECHAT_ILINK_DATA_DIR"


def default_data_dir() -> Path:
    env = os.environ.get(ENV_DATA_DIR)
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "wechat-ilink-bridge"


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_bytes(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, UnicodeDecodeError):
        return default


class DataStore:
    """Paths and (de)serialisation for all runtime state."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.dir = Path(data_dir).expanduser() if data_dir else default_data_dir()

    # -- paths ---------------------------------------------------------
    @property
    def session_path(self) -> Path:
        return self.dir / "session.json"

    @property
    def owner_path(self) -> Path:
        return self.dir / "owner.json"

    @property
    def state_path(self) -> Path:
        return self.dir / "state.json"

    @property
    def inbox_path(self) -> Path:
        return self.dir / "inbox.jsonl"

    @property
    def heartbeat_path(self) -> Path:
        return self.dir / "heartbeat.json"

    @property
    def lock_path(self) -> Path:
        return self.dir / ".lock"

    def ensure_dir(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.dir, 0o700)

    # -- session / owner ------------------------------------------------
    def load_session(self) -> dict[str, Any] | None:
        data = read_json(self.session_path)
        return data if isinstance(data, dict) and data.get("bot_token") else None

    def save_session(self, session: dict[str, Any]) -> None:
        self.ensure_dir()
        atomic_write_json(self.session_path, session)

    def load_owner(self) -> dict[str, Any] | None:
        data = read_json(self.owner_path)
        return data if isinstance(data, dict) and data.get("owner_id") else None

    def save_owner(self, owner_id: str) -> dict[str, Any]:
        self.ensure_dir()
        owner = {"owner_id": owner_id, "bound_at": int(time.time())}
        atomic_write_json(self.owner_path, owner)
        return owner

    # -- mutable sync state ---------------------------------------------
    def load_state(self) -> dict[str, Any]:
        data = read_json(self.state_path, {})
        if not isinstance(data, dict):
            data = {}
        data.setdefault("get_updates_buf", "")
        data.setdefault("seen_message_ids", [])
        data.setdefault("sent_keys", {})
        data.setdefault("context_tokens", {})
        return data

    def save_state(self, state: dict[str, Any]) -> None:
        self.ensure_dir()
        # Bound the dedupe / idempotency ledgers so state.json cannot grow
        # without limit on a long-lived install.
        seen = state.get("seen_message_ids") or []
        if len(seen) > 2000:
            state["seen_message_ids"] = seen[-2000:]
        sent = state.get("sent_keys") or {}
        if len(sent) > 2000:
            state["sent_keys"] = dict(list(sent.items())[-2000:])
        atomic_write_json(self.state_path, state)

    # -- inbox queue ------------------------------------------------------
    def read_inbox(self) -> list[dict[str, Any]]:
        try:
            lines = self.inbox_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            with contextlib.suppress(ValueError):
                item = json.loads(line)
                if isinstance(item, dict):
                    out.append(item)
        return out

    def write_inbox(self, items: list[dict[str, Any]]) -> None:
        self.ensure_dir()
        payload = "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items)
        atomic_write_bytes(self.inbox_path, payload.encode("utf-8"))

    def append_inbox(self, new_items: list[dict[str, Any]]) -> int:
        """Append items not already queued (by message_id). Returns count added."""
        existing = self.read_inbox()
        known = {str(i.get("message_id")) for i in existing}
        added = [i for i in new_items if str(i.get("message_id")) not in known]
        if added:
            self.write_inbox(existing + added)
        elif not self.inbox_path.exists():
            self.write_inbox(existing)
        return len(added)

    def ack_inbox(self, message_ids: list[str]) -> int:
        drop = {str(m) for m in message_ids}
        existing = self.read_inbox()
        kept = [i for i in existing if str(i.get("message_id")) not in drop]
        self.write_inbox(kept)
        return len(existing) - len(kept)

    def touch_heartbeat(self, extra: dict[str, Any] | None = None) -> None:
        self.ensure_dir()
        payload: dict[str, Any] = {"ts": int(time.time())}
        if extra:
            payload.update(extra)
        atomic_write_json(self.heartbeat_path, payload)

    # -- advisory lock ------------------------------------------------------
    @contextlib.contextmanager
    def lock(self, timeout: float = 30.0, stale_after: float = 180.0) -> Iterator[None]:
        """Best-effort inter-process lock so poll/send/bind do not interleave
        cursor or ledger updates. A lock older than ``stale_after`` seconds is
        treated as abandoned (previous holder crashed)."""
        self.ensure_dir()
        deadline = time.time() + timeout
        fd: int | None = None
        while True:
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(fd, str(os.getpid()).encode())
                break
            except FileExistsError:
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                    holder = int(self.lock_path.read_text().strip() or 0)
                except FileNotFoundError:
                    continue
                except (ValueError, OSError):
                    holder = 0
                # A lock whose holder process is gone is abandoned,
                # however fresh it looks (e.g. watch was killed
                # mid-poll). Steal it instead of waiting out stale_after.
                holder_dead = False
                if holder and holder != os.getpid():
                    try:
                        os.kill(holder, 0)
                    except ProcessLookupError:
                        holder_dead = True
                    except (PermissionError, OSError):
                        holder_dead = False
                if holder_dead or age > stale_after:
                    with contextlib.suppress(FileNotFoundError):
                        self.lock_path.unlink()
                    continue
                if time.time() >= deadline:
                    raise TimeoutError(f"another bridge process holds {self.lock_path}")
                time.sleep(0.1)
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                self.lock_path.unlink()
