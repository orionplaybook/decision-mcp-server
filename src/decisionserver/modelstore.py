"""Decision models in LM Studio: find one on Hugging Face, add it, remove it.

LM Studio's own command downloads models but cannot remove one, and its download goes on inside
LM Studio when the command is stopped. So the files are fetched here, into a folder of this tool,
at the newest commit at least `COOLDOWN_DAYS` old, with their SHA-256 checked; only complete files
move into LM Studio's models folder. A stop at any point leaves LM Studio as it was, and the next
try goes on from what was fetched. Removing moves the files to the Trash, since LM Studio may have
downloaded them and other programs may use them. Ordinary chat models are never touched."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import httpx

from .config import PROJECT_DIR

HUB = "https://huggingface.co"
COOLDOWN_DAYS = 7
SPARE_GB = 5             # what a download must leave free on the disk
SEARCHES = ("clef", "jev", "decision")   # Hugging Face cannot be asked for `decision_type` itself
TRIED = {"clef"}         # architectures known to work here; others may need a newer LM Studio
OPEN_LICENCES = {"apache-2.0", "mit", "bsd-3-clause", "cc-by-4.0"}
DEFAULT_QUANT = "Q4_K_M"
LISTED_WITHIN_S = 30     # LM Studio notices new files by itself, within a few seconds
LOCK_FOLDER = PROJECT_DIR
TRASH = "/usr/bin/trash"
REPO = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*")
SPLIT = re.compile(r"-\d{5}-of-\d{5}\.gguf$")


class StoreError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --- where things are ---------------------------------------------------------------------------

def _home() -> Path:
    return Path.home() / ".lmstudio"


def models_folder() -> Path:
    """Where LM Studio keeps its models: its own setting, or its usual place."""
    folder = None
    with contextlib.suppress(OSError, ValueError, AttributeError):
        folder = json.loads((_home() / "settings.json").read_text()).get("downloadsFolder")
    path = Path(folder).expanduser() if isinstance(folder, str) and folder else _home() / "models"
    if not path.is_dir():
        raise StoreError("not_found", "LM Studio's models folder was not found. Open LM Studio once, then try again.")
    return path


def partial_folder() -> Path:
    return Path.home() / "Library" / "Caches" / "decision-mcp-server" / "downloads"


def leftovers() -> dict[str, int]:
    """Downloads that were stopped (repo -> bytes)."""
    out: dict[str, int] = {}
    with contextlib.suppress(OSError):
        for d in partial_folder().iterdir():
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            if size and "--" in d.name:
                repo = d.name.replace("--", "/", 1)
                out[repo] = size
    return out


def _partial(repo: str) -> Path:
    return partial_folder() / repo.replace("/", "--", 1)


def clean() -> int:
    freed = sum(leftovers().values())
    shutil.rmtree(partial_folder(), ignore_errors=True)
    return freed


# --- Hugging Face -------------------------------------------------------------------------------

def _client() -> httpx.Client:
    return httpx.Client(base_url=HUB, follow_redirects=True, timeout=httpx.Timeout(30, connect=10))


def _get(c: httpx.Client, path: str, repo: str = "", **params):
    try:
        r = c.get(path, params=params)
    except httpx.HTTPError as e:
        raise StoreError("download_failed", f"Hugging Face cannot be reached ({type(e).__name__}).") from None
    if r.status_code in (401, 404) and repo:  # 401 is its answer for a repo that does not exist, too
        raise StoreError("not_found", f"Hugging Face has no public model {repo}.")
    if r.status_code != 200:
        raise StoreError("download_failed", f"Hugging Face answered with an error (HTTP {r.status_code}).")
    try:
        return r.json()
    except ValueError:
        raise StoreError("download_failed", "Hugging Face's answer could not be read.") from None


def _time(text) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def name_for(repo: str) -> str:
    """The name LM Studio will most likely give it."""
    return re.sub(r"[-_.]?gguf$", "", repo.split("/")[1], flags=re.I).lower()


def pick_files(siblings: list[dict], quant: str | None) -> list[dict]:
    """The model in the wanted version, preceded by its image part when there is one."""
    ggufs = [s for s in siblings if str(s.get("rfilename", "")).lower().endswith(".gguf") and "/" not in s["rfilename"]
             and not SPLIT.search(s["rfilename"])]
    vision = [s for s in ggufs if "mmproj" in s["rfilename"].lower()]
    models = [s for s in ggufs if s not in vision]
    if not models:
        raise StoreError("unsupported", "it has no GGUF file that LM Studio could use.")
    versions = {_quant(s["rfilename"]): s for s in models}
    wanted = (quant or DEFAULT_QUANT).upper()
    chosen = versions.get(wanted)
    if chosen is None and quant is None:  # no Q4_K_M: the 4-bit one there is, or the smallest
        chosen = next((s for q, s in sorted(versions.items()) if q.startswith("Q4")), None) \
            or min(models, key=lambda s: s.get("size") or 0)
    if chosen is None:
        raise StoreError("not_found", f"it has no version {quant}; there is {', '.join(sorted(versions))}.")
    # The full-precision image part, as LM Studio takes: it is small next to the model.
    part = max(vision, key=lambda s: ("16" in _quant(s["rfilename"]), s.get("size") or 0), default=None)
    return [*([part] if part else []), chosen]


def _quant(filename: str) -> str:
    m = re.search(r"[-_.]((?:I?Q\d[\w]*)|BF16|F16|F32)\.gguf$", filename, re.I)
    return m[1].upper() if m else filename


def discover(days: float | None, search: str | None, everything: bool = False) -> list[dict]:
    """GGUF decision models, newest first. A search also shows the newer kinds from other accounts (their
    note says so), and asks Hugging Face for its words: each answer there stops at 200 models."""
    from concurrent.futures import ThreadPoolExecutor
    found: dict[str, dict] = {}
    words = (search or "").lower().split()
    text = " ".join(words)
    everything = everything or bool(words)
    with _client() as c:
        for term in (*SEARCHES, *((text, f"{text} decision") if words else ())):
            for m in _get(c, "/api/models", search=term, filter="gguf", limit=200,
                          **{"expand[]": ["gguf", "lastModified", "downloads", "tags"]}):
                g = m.get("gguf") or {}
                if g.get("decision_type") and isinstance(m.get("id"), str) and "for-testing" not in m["id"]:
                    found[m["id"]] = m
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days) if days else None
        chosen = [m for m in found.values()
                  if all(w in m["id"].lower() for w in words)
                  and (since is None or ((t := _time(m.get("lastModified"))) and t >= since))
                  and (everything or m["gguf"].get("architecture") in TRIED or m["id"].startswith("ggml-org/"))]

        def size(m: dict) -> int | None:
            try:
                files = pick_files(_get(c, f"/api/models/{m['id']}", m["id"], blobs="true").get("siblings") or [], None)
                return sum(f.get("size") or 0 for f in files) or None
            except StoreError:
                return None
        with ThreadPoolExecutor(8) as pool:
            sizes = list(pool.map(size, chosen))
    out = []
    for m, bytes_ in sorted(zip(chosen, sizes), key=lambda x: str(x[0].get("lastModified")), reverse=True):
        arch = m["gguf"].get("architecture")
        licence = next((t.split(":", 1)[1] for t in m.get("tags") or [] if t.startswith("license:")), None)
        notes = [None if arch in TRIED else f"newer kind ({arch}), not tried yet: it may need a newer LM Studio",
                 None if licence in OPEN_LICENCES else "check the licence"]
        out.append({"repo": m["id"], "kind": "decision", "name": name_for(m["id"]), "updated": m.get("lastModified"),
                    "licence": licence, "size_gb": round(bytes_ / 1e9, 2) if bytes_ else None,
                    "supported": True if arch in TRIED else None,
                    "note": "; ".join(n for n in notes if n) or None,
                    "details": {"downloads": m.get("downloads") or 0, "architecture": arch}})
    return out


# --- adding -------------------------------------------------------------------------------------

@contextlib.contextmanager
def exclusive():
    """One update, or one change to the models, at a time."""
    with open(LOCK_FOLDER / ".update.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StoreError("busy", "An update or another download is running. Try again when it has finished.") from None
        yield


@contextlib.contextmanager
def _exit_on_stop(say):
    def stop(signum, frame):
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, signal.SIG_IGN)
        say()
        with contextlib.suppress(Exception):
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(1)
    before = [(s, signal.signal(s, stop)) for s in (signal.SIGTERM, signal.SIGINT)]
    try:
        yield
    finally:
        for s, handler in before:
            signal.signal(s, handler)


def _settled(c: httpx.Client, repo: str) -> tuple[str, dt.datetime | None]:
    """The commit to take, and when none is old enough yet (its first one is taken): when the newest will be."""
    commits = [x for x in _get(c, f"/api/models/{repo}/commits/main", repo) if isinstance(x, dict) and x.get("id")]
    if not commits:
        raise StoreError("not_found", f"Hugging Face has no files for {repo}.")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=COOLDOWN_DAYS)
    if sha := next((x["id"] for x in commits if (t := _time(x.get("date"))) and t <= cutoff), None):
        return sha, None
    newest = _time(commits[0].get("date"))
    return commits[-1]["id"], newest and newest + dt.timedelta(days=COOLDOWN_DAYS)


def _fetch(c: httpx.Client, repo: str, sha: str, f: dict, into: Path, done: int, total: int, log) -> Path:
    """One file, resumed where an earlier try stopped, and checked."""
    name, size, want = f["rfilename"], f.get("size") or 0, (f.get("lfs") or {}).get("sha256")
    if not want:
        raise StoreError("download_failed", f"Hugging Face gives no checksum for {name}, so it was not downloaded.")
    path = into / f"{want[:16]}-{name}"
    digest, have = hashlib.sha256(), 0
    if path.exists() and path.stat().st_size <= size:
        with open(path, "rb") as part:
            while block := part.read(1 << 22):
                digest.update(block)
                have += len(block)
    if have < size:
        headers = {"Range": f"bytes={have}-"} if have else {}
        shown = -1
        try:
            with c.stream("GET", f"/{repo}/resolve/{sha}/{urllib.parse.quote(name)}", headers=headers) as r:
                if r.status_code not in (200, 206):
                    raise StoreError("download_failed", f"Hugging Face answered with an error (HTTP {r.status_code}) for {name}.")
                if r.status_code == 200 and have:  # the whole file again
                    digest, have = hashlib.sha256(), 0
                with open(path, "ab" if have else "wb") as out:
                    for block in r.iter_bytes(1 << 20):
                        out.write(block)
                        digest.update(block)
                        have += len(block)
                        percent = (done + have) * 100 // total
                        if percent > shown:
                            shown = percent
                            log(f"  {percent}% of {total / 1e9:.1f} GB")
        except httpx.HTTPError as e:
            raise StoreError("download_failed", f"The download stopped ({type(e).__name__}). Adding it again continues it.") from None
    if have != size or digest.hexdigest() != want:
        path.unlink(missing_ok=True)
        raise StoreError("download_failed", f"{name} arrived damaged and was deleted. Try again.")
    return path


def _place(source: Path, target: Path) -> None:
    """Move a complete file into place in one step, also from another disk."""
    try:
        os.rename(source, target)
    except OSError:
        waiting = target.with_name("." + target.name + ".incoming")
        try:
            shutil.copyfile(source, waiting)
            os.replace(waiting, target)
        except BaseException:
            waiting.unlink(missing_ok=True)
            raise
        source.unlink()


def add(repo: str, quant: str | None, listing, log, stopped) -> dict:
    """Download `repo` into LM Studio and return its entry there. `listing()` gives LM Studio's
    models (None when it does not answer), `stopped()` is called when the user stops the download."""
    if not REPO.fullmatch(repo):
        raise StoreError("not_found", f"{repo!r} is not a Hugging Face model (ACCOUNT/MODEL).")
    folder = models_folder()
    with exclusive(), _client() as c:
        with _exit_on_stop(stopped):
            about = _get(c, f"/api/models/{repo}", repo, **{"expand[]": ["gguf"]})
            if not (about.get("gguf") or {}).get("decision_type"):
                raise StoreError("unsupported", f"{repo} is not a decision model in GGUF format, so this server cannot use it.")
            sha, ready = _settled(c, repo)
            try:
                files = pick_files(_get(c, f"/api/models/{repo}/revision/{sha}", repo, blobs="true").get("siblings") or [], quant)
            except StoreError as e:
                if ready and e.code == "unsupported":  # its first commit holds no model yet
                    raise StoreError("too_new", f"{repo} was not added: its files are less than {COOLDOWN_DAYS} days old. "
                                     f"It can be added from {ready + dt.timedelta(days=1):%Y-%m-%d}.") from None
                raise StoreError(e.code, f"{repo} was not added: {e}") from None
            target = folder / repo
            if (target / files[-1]["rfilename"]).exists():
                raise StoreError("exists", f"{repo} is already in LM Studio.")
            files = [f for f in files if not (target / f["rfilename"]).exists()]
            into = _partial(repo)
            into.mkdir(parents=True, exist_ok=True)
            total = sum(f.get("size") or 0 for f in files)
            missing = total - sum(p.stat().st_size for p in into.iterdir() if p.is_file())
            free = min(shutil.disk_usage(into).free, shutil.disk_usage(folder).free)
            if free < missing + SPARE_GB * 1e9:
                raise StoreError("disk_full", f"{repo} needs {max(missing, 0) / 1e9:.1f} GB, and {SPARE_GB} GB should stay "
                                 f"free, but the disk has only {free / 1e9:.1f} GB left.")
            log(f"downloading {repo} @ {sha[:10]}: {', '.join(f['rfilename'] for f in files)}")
            fetched, done = [], 0
            for f in files:
                fetched.append(_fetch(c, repo, sha, f, into, done, total, log))
                done += f.get("size") or 0
        # From here to the end a stop is ignored: it takes seconds, and must not leave half a model.
        before = [(s, signal.signal(s, signal.SIG_IGN)) for s in (signal.SIGTERM, signal.SIGINT)]
        try:
            created = [p for p in (target, target.parent) if not p.exists()]
            target.mkdir(parents=True, exist_ok=True)
            placed = []
            for part, f in zip(fetched, files):
                placed.append(target / f["rfilename"])
                _place(part, placed[-1])
            shutil.rmtree(into, ignore_errors=True)
            log("waiting for LM Studio to list it")
            entry = _wait_for(listing, f"{repo}/{files[-1]['rfilename']}")
            if entry is None or entry.get("type") != "decision":
                for p in placed:
                    p.unlink(missing_ok=True)
                for p in created:
                    with contextlib.suppress(OSError):
                        p.rmdir()
                raise StoreError("unsupported", f"LM Studio does not list {repo} as a decision model, so it was taken out "
                                 "again. A newer LM Studio may know it.")
            return entry
        finally:
            for s, handler in before:
                signal.signal(s, handler)


def _wait_for(listing, path: str) -> dict | None:
    deadline = time.monotonic() + LISTED_WITHIN_S
    while True:
        entry = next((m for m in listing() or [] if path in (m.get("path"), m.get("indexedModelIdentifier"))), None)
        if entry or time.monotonic() >= deadline:
            return entry
        time.sleep(1)


# --- removing -----------------------------------------------------------------------------------

def is_default(entry: dict, default: str, listing: list[dict]) -> bool:
    """Whether the server's default_model means this entry. In doubt, yes: the default is never removed."""
    names = lambda m: {m.get("modelKey"), m.get("path"), m.get("indexedModelIdentifier")}  # noqa: E731
    wanted = default.split("@")[0]
    if wanted in names(entry):
        return True
    if any(wanted in names(m) for m in listing):
        return False
    return str(entry.get("modelKey")).split("/")[-1].lower() == wanted.split("/")[-1].lower()


def files_of(entry: dict, folder: Path) -> list[Path]:
    """What to move to the Trash for an entry: its file with its image part, or the whole folder when
    nothing else is in there. Empty when it is not a file in LM Studio's models folder."""
    path = folder / str(entry.get("path") or "")
    if path.suffix.lower() != ".gguf" or not path.is_file() or folder.resolve() not in path.resolve().parents \
            or len(Path(entry["path"]).parts) != 3:
        return []
    others = [p for p in path.parent.iterdir() if p.name != path.name and not p.name.startswith(".")
              and "mmproj" not in p.name.lower()]
    return [path] if others else [path.parent]


def removable(entry: dict, default: str, listing: list[dict]) -> bool:
    if entry.get("type") != "decision" or is_default(entry, default, listing):
        return False
    try:
        return bool(files_of(entry, models_folder()))
    except (StoreError, OSError):
        return False


def remove(name: str, default: str, listing: list[dict] | None, lms: str | None, confirm,
           to_unload) -> str | None:
    """Unload a decision model and move it to the Trash; returns what was done, None if not confirmed.
    `listing` has only this Mac's models; `to_unload()` gives the names it is in memory under here."""
    if listing is None:
        raise StoreError("not_running", "LM Studio does not answer. Open it, then try again.")
    entry = next((m for m in listing if m.get("modelKey") == name), None)
    if name == default or (entry and is_default(entry, default, listing)):
        raise StoreError("default_model", f"{name!r} is the default model, which cannot be removed. Make another model the "
                         "default first: decidectl models default NAME")
    if entry is None:
        raise StoreError("not_found", f"LM Studio has no model {name!r}.")
    if entry.get("type") != "decision":
        raise StoreError("unsupported", f"{name!r} is not a decision model. Remove it in LM Studio.")
    paths = files_of(entry, models_folder())
    if not paths:
        raise StoreError("unsupported", f"{name!r} comes from LM Studio's own catalogue. Remove it in LM Studio.")
    if not confirm(f"Move {name!r} ({', '.join(str(p) for p in paths)}) to the Trash?"):
        return None
    with exclusive():
        for held in to_unload() if lms else []:
            subprocess.run([lms, "unload", held], capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
        p = subprocess.run([TRASH, "--stopOnError", *map(str, paths)], capture_output=True, text=True, timeout=60)
        if p.returncode or any(x.exists() for x in paths):
            raise StoreError("failed", f"{name!r} could not be moved to the Trash: {(p.stderr or p.stdout).strip() or 'no reason given'}")
    return f"moved {name!r} to the Trash"
