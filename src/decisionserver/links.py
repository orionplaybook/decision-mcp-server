"""LM Link: LM Studio also offers the models of other computers, under the same names.

LM Studio chooses which copy answers a decision: one that is in memory somewhere, else it loads one,
on the preferred device set in its settings. This module only tells this Mac's copies from the
others', so that `decidectl` describes, loads, unloads and removes this Mac's alone. `lms` is run
only when LM Studio's port answers: it can start LM Studio."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import urllib.parse
from pathlib import Path

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
KEEP_LOADED_S = 900          # a model loaded with `decidectl` leaves memory after this long without a decision
ASK_S = 5
# What `lms load` says when it cannot do what is asked here (two of its options are not documented).
_CANNOT = ("unknown option", "model not found", "no model found")


class LoadFailed(Exception):
    """The model could not be loaded; the message says why."""


def lms_command() -> str | None:
    """LM Studio's command line tool: on the PATH, or where LM Studio puts it."""
    found = shutil.which("lms")
    if found:
        return found
    home = Path.home() / ".lmstudio" / "bin" / "lms"
    return str(home) if home.is_file() else None


def computers(status) -> dict[str, str]:
    """{identifier: name} of the other computers, from `lms link status --json`."""
    peers = status.get("peers") if isinstance(status, dict) else None
    return {p["deviceIdentifier"]: str(p.get("deviceName") or "another computer")
            for p in peers or [] if isinstance(p, dict) and p.get("deviceIdentifier")}


def here(rows: list[dict]) -> list[dict]:
    return [m for m in rows if not m.get("deviceIdentifier")]


def elsewhere(rows: list[dict]) -> list[dict]:
    return [m for m in rows if m.get("deviceIdentifier")]


def only_here(held: list[dict], model: str) -> list[str]:
    """The names under which this Mac alone holds `model` in memory."""
    taken = {m.get("identifier") for m in elsewhere(held)}
    return [m["identifier"] for m in here(held)
            if m.get("modelKey") == model and m.get("identifier") and m["identifier"] not in taken]


def _reason(text: str) -> str:
    """The last line of what `lms` printed."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else "no reason given")[:300]


# --- asking LM Studio (tests replace these two) ---
def _answers(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    try:
        socket.create_connection((parts.hostname, parts.port or 80), timeout=1).close()
        return True
    except OSError:
        return False


def _run(*args: str, timeout: float = ASK_S) -> tuple[int, str] | None:
    """(exit code, everything it printed), or None when there is no `lms` or it did not finish."""
    lms = lms_command()
    if not lms:
        return None
    try:
        p = subprocess.run([lms, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.returncode, p.stdout if p.returncode == 0 else p.stdout + p.stderr


def _rows(command: str) -> list[dict] | None:
    out = _run(command, "--json")
    try:
        rows = json.loads(out[1]) if out and out[0] == 0 else None
    except ValueError:
        return None
    return [m for m in rows if isinstance(m, dict)] if isinstance(rows, list) else None


def load(url: str, model: str, timeout: float) -> bool:
    """Put this Mac's copy in memory under the model's own name, which every program asks for.
    False: it was there already. Raises LoadFailed."""
    listing = held = None
    if _answers(url):
        listing, held = _rows("ls"), _rows("ps")
    if listing is None or held is None:
        raise LoadFailed("LM Studio's server does not answer. Start it, then try again")
    copies = [m for m in listing if m.get("modelKey") == model]
    mine = here(copies)
    if not mine:
        raise LoadFailed("it is only on another computer, through LM Link. Load it there" if copies
                         else "LM Studio has no such model on this Mac")
    if any(m.get("modelKey") == model for m in here(held)):
        return False
    if any(m.get("identifier") == model for m in elsewhere(held)):   # two copies would share one name
        raise LoadFailed("it is already in memory on another computer, and decisions use it there through LM Link")
    options = ["--identifier", model, "--ttl", str(KEEP_LOADED_S), "-y"]
    done = _run("load", str(mine[0].get("path")), "--local", "--exact", *options, timeout=timeout)
    if done and done[0] and any(s in done[1].lower() for s in _CANNOT):
        if elsewhere(copies):   # a plain load could be the other computer's copy
            raise LoadFailed("another computer has it too, and LM Studio could not be told to load this Mac's copy. "
                             "Load it in LM Studio")
        done = _run("load", model, *options, timeout=timeout)
    if done is None:
        raise LoadFailed(f"it was not ready within {timeout:g} s")
    if done[0]:
        raise LoadFailed(_reason(done[1]))
    return True
