"""Bearer tokens, one per consumer, stored hashed.

The file holds {"tokens": [{"name", "sha256", "created"}]} and is written with mode 600. A token
is 32 random bytes (urlsafe base64, prefixed "dm-"), so a plain SHA-256 is enough to store it:
there is nothing to brute-force, unlike a password. Lookups compare digests in constant time.

Managed with `decidectl tokens add|list|revoke`. The server re-reads the file when it changes,
so a new or revoked token takes effect without a restart.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
from pathlib import Path

from .files import ensure_private_dir, write_private

log = logging.getLogger("decisionserver")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TokenStore:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        self._lock = threading.Lock()
        self._mtime: float | None = None
        self._entries: list[dict] = []

    # --- reading (service side) ---------------------------------------------------------

    def _load(self) -> list[dict]:
        """The entries; raises ValueError if the file is not a valid token store."""
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"{self.path}: cannot read the token store ({e})") from None
        entries = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not all(
                isinstance(e, dict) and isinstance(e.get("name"), str) and isinstance(e.get("sha256"), str)
                and re.fullmatch(r"[0-9a-f]{64}", e["sha256"]) for e in entries):
            raise ValueError(f"{self.path}: not a token store ({{\"tokens\": [{{\"name\", \"sha256\", ...}}]}})")
        return list(entries)

    def _refresh(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._entries, self._mtime = [], None
            return
        except OSError as e:  # e.g. no permission on its folder: refuse every token, log once
            if self._mtime != "unreadable":
                log.error("%s: cannot read the token store (%s); every token is refused", self.path,
                          e.strerror or type(e).__name__)
            self._entries, self._mtime = [], "unreadable"
            return
        if mtime != self._mtime:
            try:
                self._entries = self._load()
            except ValueError as e:
                # Fail closed: no token is accepted until the file is fixed. Logged once per change.
                log.error("%s; every token is refused until it is fixed", e)
                self._entries = []
            self._mtime = mtime

    def consumer(self, token: str | None) -> str | None:
        """The consumer name for a presented token, or None."""
        if not token:
            return None
        digest = _digest(token)
        with self._lock:
            self._refresh()
            match = None
            for entry in self._entries:  # no early exit: same work for every presented token
                if hmac.compare_digest(entry.get("sha256", ""), digest):
                    match = entry.get("name")
            return match

    def names(self) -> list[dict]:
        with self._lock:
            self._refresh()
            return [{"name": e["name"], "created": e.get("created", "")} for e in self._entries]

    def count(self) -> int:
        return len(self.names())

    # --- writing (CLI side) -------------------------------------------------------------

    def _save(self, entries: list[dict]) -> None:
        write_private(self.path, json.dumps({"tokens": entries}, indent=1) + "\n")

    @contextlib.contextmanager
    def _writing(self):
        """Serialise read-modify-write between concurrent `decidectl tokens` runs."""
        ensure_private_dir(self.path.parent)
        lock = self.path.with_name(f".{self.path.name}.lock")
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def add(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise ValueError("name: lowercase letters, digits, '.', '_' or '-', at most 64 characters")
        with self._writing():
            entries = self._load()
            if any(e["name"] == name for e in entries):
                raise ValueError(f"a token named {name!r} already exists; revoke it first to replace it")
            token = "dm-" + secrets.token_urlsafe(32)
            entries.append({"name": name, "sha256": _digest(token),
                            "created": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
            self._save(entries)
        return token

    def revoke(self, name: str) -> bool:
        with self._writing():
            entries = self._load()
            kept = [e for e in entries if e["name"] != name]
            if len(kept) == len(entries):
                return False
            self._save(kept)
        return True

    def check_permissions(self) -> str | None:
        """A warning if the file is readable by others."""
        if self.path.exists() and self.path.stat().st_mode & 0o077:
            return f"{self.path} is readable by other users; run: chmod 600 '{self.path}'"
        return None
