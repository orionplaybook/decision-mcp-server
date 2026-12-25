"""Update what the service runs on, safely: uv and Python itself (runtime.lock) and the Python
packages (uv.lock), with a cooling-off period, unit tests, a live self-test, and automatic rollback.

  decidectl update            check for updates and apply them
  decidectl update --check    only report what would change (changes nothing)
  decidectl autoupdate enable [--weekday sun --time 03:00]   run `update` weekly via launchd

Steps of an update (one at a time: a second run while one is going stops at once):
  1. A previous run that was interrupted is finished first: its backup is restored.
  2. The service must pass its self-test before anything changes (else: skipped, nothing changed;
     a backend that is down is not mistaken for a bad package).
  3. uv moves to its newest release on PyPI, and Python to the newest patch release that this uv
     offers (a uv release only knows the Pythons that existed when it was made), both only once
     older than the cutoff. uv is installed by the hashes PyPI gives for it, kept in runtime.lock.
     A failure to look for them does not hold up the packages.
     In a scratch copy, every package moves to its newest release published before the cutoff
     (now minus `cooldown_days`): `uv lock --upgrade --exclude-newer <cutoff>`. The result is
     checked: nothing moves backwards, and every file new to the lock (also a wheel added later
     to a version already locked) was uploaded before the cutoff, by uv.lock and by PyPI.
  4. Nothing changed: stop. Otherwise back up the lock files, uv and the environment, install the new lock
     (`uv sync --exclude-newer <cutoff>`: the build tools uv fetches obey the cutoff too), run
     the unit tests, restart the service and self-test it.
  5. Any failure, Ctrl-C or SIGTERM: put the lock files and the environment back, restart, self-test.
  6. It worked: what was there before becomes the previous version (.previous/, see previous.py;
     `decidectl update --back` returns to it), and everything older goes: uv's cache, other Pythons.

Every run writes update-status.json (for monitoring) and appends to update.log, both in the
service's log folder. The lock files are local to this machine (never committed). Not updated here: the minor version of
Python (3.15 to 3.16 is a change to pyproject.toml) and the decision backend (LM Studio updates
itself)."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import previous, versions
from .config import PROJECT_DIR, load_config

LOCKED_FILES = ("uv.lock", "runtime.lock")  # pyproject.toml is never changed here, so never restored
UPDATE_LABEL = os.environ.get("DECISION_MCP_LABEL", "local.decision-mcp-server") + ".update"
UPDATE_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{UPDATE_LABEL}.plist"


class StepFailed(Exception):
    def reason(self) -> str:
        """In one line, why: the command alone ("uv lock ... failed:") does not say it."""
        first, *rest = [line.strip() for line in str(self).splitlines() if line.strip()] or [type(self).__name__]
        if not first.endswith("failed:") or not rest:
            return first
        if test := next((line for line in rest if line.startswith(("FAILED ", "ERROR "))), None):  # pytest's summary
            return f"the test {test.split(' ', 1)[1].split(' - ')[0]} failed"[:400]
        if check := next((line for line in rest if line.startswith("FAIL ")), None):  # the self-test's own lines
            return f"self-test: {check.removeprefix('FAIL ').strip()}"[:400]
        why = next((line for line in rest if line.startswith("error:")), rest[-1]).removeprefix("error:").strip()
        cause = next((line for line in rest if line.startswith("cause:")), "").removeprefix("cause:").strip()
        return (f"{why} {cause}" if cause else why)[:400]


class NoPreviousLock(Exception):
    """A rollback of an update that started without a uv.lock: nothing to return to."""


class Interrupted(BaseException):
    """SIGTERM during an update (launchd stopping the job): roll back like Ctrl-C."""


class Updater:
    _pythons: dict[str, dt.datetime] | None = None  # what check_runtime found on offer

    def __init__(self, config: str | None = None, cooldown_days: float = 7, log=print):
        if not math.isfinite(cooldown_days) or cooldown_days < 0:
            raise ValueError(f"the cooling-off period must be zero or more days, got {cooldown_days!r}")
        # Resolved once: child commands run in the project folder, where a relative path would
        # name another file.
        self.config = str(Path(config).expanduser().resolve()) if config else None
        self.cfg = load_config(self.config)
        self.cooldown_days = cooldown_days
        self.log_dir = self.cfg.server.log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._log = log
        self.lines: list[str] = []
        self._release_dates: dict[tuple[str, str], dt.datetime | None] = {}
        self._done = False  # set once an update has succeeded
        # One cutoff for the whole run, so the plan and the install agree.
        self.cutoff = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(days=cooldown_days)

    # --- plumbing ------------------------------------------------------------------------

    def say(self, msg: str) -> None:
        """Log a line; never raises: a closed stdout (`decidectl update | head`) must not cut a
        rollback short. The line is still kept for update.log."""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.lines.append(f"{stamp} {msg}")
        try:
            self._log(msg)
        except Exception:  # noqa: BLE001
            pass

    def run(self, *cmd: str, env: dict | None = None, timeout: float = 1800, cwd=None) -> str:
        e = {**os.environ, **_uv_env(), **(env or {})}
        p = subprocess.run(cmd, cwd=cwd or PROJECT_DIR, capture_output=True, text=True, env=e, timeout=timeout)
        if p.returncode != 0:
            raise StepFailed(f"{' '.join(Path(c).name if i == 0 else c for i, c in enumerate(cmd))} failed:\n"
                             + (p.stderr or p.stdout)[-1500:])
        return p.stdout

    def uv(self) -> str:
        return subprocess.run(["/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh' && uv_bin"],
                              capture_output=True, text=True, check=True).stdout.strip()

    # --- uv and Python -------------------------------------------------------------------

    def plan_runtime(self) -> tuple[list[dict], list[dict]]:
        """uv, and the patch release of Python: (settled changes, too-young ones), never backwards.
        A change of uv carries the hashes of its files."""
        uv = self.uv()
        settled, young = [], []

        def pick(name: str, current: str, releases: dict[str, dt.datetime]) -> str:
            newer = sorted((v for v in releases if _version(v) > _version(current)), key=_version, reverse=True)
            new = next((v for v in newer if releases[v] <= self.cutoff), None)
            for version, into in ((new, settled), (newer[0] if newer and newer[0] != new else None, young)):
                if version:
                    into.append({"name": name, "old": current, "new": version, "released": _date(releases[version])})
            return new or current

        current, offered = self.run(uv, "--version").split()[1], _uv_releases()
        new = pick("uv", current, {v: when for v, (when, _) in offered.items()})
        with tempfile.TemporaryDirectory() as tmp:
            if new != current:
                settled[-1]["hashes"] = offered[new][1]
                wanted = Path(tmp) / "uv-requirements.txt"
                wanted.write_text(f"uv=={new}" + "".join(f" --hash={h}" for h in offered[new][1]) + "\n")
                self.run("/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh' && install_uv \"$0\" \"$1\"",
                         f"{tmp}/uv", str(wanted))
                uv = f"{tmp}/uv/bin/uv"
            listed = json.loads(self.run(uv, "python", "list", "--only-downloads", "--all-versions",
                                         "--output-format", "json"))
        self._pythons = _python_releases(listed)
        minor = _python_minor()
        if minor:
            pick("python", platform.python_version(),
                 {v: when for v, when in self._pythons.items() if v.rpartition(".")[0] == minor})
        return settled, young

    def check_runtime(self) -> tuple[list[dict], list[dict]]:
        """plan_runtime, but a failure to look does not hold up the packages."""
        try:
            return self.plan_runtime()
        except Exception as e:  # noqa: BLE001
            self.say(f"could not check for a new uv and Python: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            return [], []

    def pin_runtime(self, changes: list[dict]) -> None:
        if not changes:
            return
        path = PROJECT_DIR / "runtime.lock"
        lines = path.read_text().splitlines() if path.exists() else []
        for c in changes:
            lines = [x for x in lines if not x.startswith((f"{c['name']}=", f"{c['name']}-hash="))]
            lines += [f"{c['name']}={c['new']}", *(f"{c['name']}-hash={h}" for h in c.get("hashes", []))]
        path.write_text("".join(x + "\n" for x in lines))

    # --- what stays on disk: this version and the one before (previous.py) ----------------

    def clean_up(self) -> None:
        """Remove what neither this version nor the previous one needs. Never fails an update."""
        try:
            self.run(self.uv(), "cache", "clean", "--quiet")
            keep = {previous.python_of(PROJECT_DIR / ".venv"), previous.python_of(PROJECT_DIR / previous.FOLDER / "venv")} - {None}
            if keep:
                self.drop_old_pythons(keep)
            if not (self.log_dir / "update-backup" / "IN_PROGRESS").exists():
                shutil.rmtree(self.log_dir / "update-backup", ignore_errors=True)
                previous.discard(PROJECT_DIR)
        except Exception as e:  # noqa: BLE001
            self.say(f"could not clean up: {str(e).splitlines()[0] if str(e) else type(e).__name__}")

    def cleanup(self) -> dict:
        """clean_up on its own (`update --cleanup`)."""
        with self._exclusive() as mine:
            if not mine:
                self.say("another update is running; nothing done")
                return {"result": "busy"}
            places = (PROJECT_DIR / ".uv-cache", PROJECT_DIR / ".python", self.log_dir / "update-backup")
            before = sum(map(_size, places))
            self.clean_up()
            self.say(f"removed {max(0, before - sum(map(_size, places))) / 1e9:.1f} GB of old downloads")
            return {"result": "cleaned"}

    def go_back(self, restart: bool = True) -> dict:
        """Return to the previous version; the one left behind becomes the previous version."""
        started = time.time()
        with self._exclusive() as mine:
            if not mine:
                self.say("another update is running; nothing done")
                return {"result": "busy", "error": "another update is running"}
            saved = previous.about(PROJECT_DIR)
            if saved is None or (self.log_dir / "update-backup" / "IN_PROGRESS").exists():
                why = ("there is no previous version to go back to" if saved is None
                       else "an interrupted update comes first: run `decidectl update`")
                self.say(why)
                return {"result": "no-previous", "error": why}
            status = {"started": _now(), "cooldown_days": self.cooldown_days, "cutoff": self.cutoff_arg(),
                      "result": "went-back", "runtime": [], "packages": [], "error": None}
            for s in (signal.SIGTERM, signal.SIGINT):  # short, and never left half done
                with contextlib.suppress(ValueError):  # not the main thread (tests)
                    signal.signal(s, signal.SIG_IGN)
            self.say(f"going back to the version saved on {saved['saved'][:10]} ({saved['changed']} differences)")
            try:
                previous.swap(PROJECT_DIR)
                if restart:
                    self.restart_and_selftest()
                if disable_schedule():
                    self.say("automatic updates are off now: the next one would install the same versions again")
                self.say("went back")
            except Exception as e:  # noqa: BLE001
                status["result"], status["error"] = "rolled-back", str(e)[-2000:] or type(e).__name__
                self.say(f"FAILED: {StepFailed(status['error']).reason()}; returning to the version of before")
                try:
                    previous.swap(PROJECT_DIR)
                    if restart:
                        self.restart_and_selftest()
                except Exception as e2:  # noqa: BLE001
                    status["result"] = "failed"
                    self.say(f"FAILED: {e2}; run scripts/install.sh")
            return self._finish(status, started)

    def drop_old_pythons(self, keep: set[str]) -> None:
        for d in (PROJECT_DIR / ".python").glob("cpython-*.*.*-*"):
            version = d.name.split("-")[1]
            if version not in keep and not d.is_symlink():
                try:
                    self.run(self.uv(), "python", "uninstall", version)
                    self.say(f"removed Python {version}, no longer needed")
                except (StepFailed, subprocess.SubprocessError, OSError) as e:
                    self.say(f"could not remove Python {version}: {str(e).splitlines()[-1]}")

    def held(self) -> list[dict]:
        """Newer versions an update does not install (versions.py), after plan_runtime. What cannot
        be looked up now stays as the last update found it."""
        last = versions.last_held(self.log_dir / "update-status.json")
        if self._pythons is None:
            out = [h for h in last if h["what"] == "runtime"]
        else:
            out = versions.held_python(self._pythons, self.cutoff)
        try:
            return out + versions.held_packages(PROJECT_DIR / "pyproject.toml", self.cutoff)
        except Exception:  # noqa: BLE001 - informative, never fatal
            self.say("could not look for package releases beyond the limits in pyproject.toml")
            return out + [h for h in last if h["what"] == "package"]

    # --- the update ----------------------------------------------------------------------

    def ensure_locks(self) -> None:
        """uv.lock missing (a lost file, or a fresh checkout): create it first, as
        scripts/install.sh does (ensure_locks in scripts/common.sh)."""
        if (PROJECT_DIR / "uv.lock").exists():
            return
        days = max(0, int(-(-self.cooldown_days // 1)))  # whole days, rounded up
        out = self.run("/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh' && ensure_locks {days}")
        for line in out.strip().splitlines():
            self.say(line)


    def cutoff_arg(self) -> str:
        return self.cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _released(self, name: str, version: str) -> dt.datetime | None:
        if (name, version) not in self._release_dates:
            self._release_dates[(name, version)] = _pypi_release_date(name, version)
        return self._release_dates[(name, version)]

    def plan(self) -> dict:
        """What an update would install, worked out in a scratch copy (the project is not
        touched): the new uv.lock text, the version changes, the problems that forbid it, and
        the newer releases still inside the cooling-off period."""
        lock = PROJECT_DIR / "uv.lock"
        before_v, before_f = _versions_in(lock), _artifacts_in(lock)
        with tempfile.TemporaryDirectory() as tmp:
            scratch = _scratch_copy(PROJECT_DIR, Path(tmp))
            self.run(self.uv(), "lock", "--upgrade", "--exclude-newer", self.cutoff_arg(), "--quiet", cwd=scratch)
            new_text = (scratch / "uv.lock").read_text()
            after_v, after_f = _versions_in(scratch / "uv.lock"), _artifacts_in(scratch / "uv.lock")
            after_registry = _registry_entries(scratch / "uv.lock")
        latest: dict[str, set[str]] = {}
        try:  # the newest releases, for the "waiting" list only: informative, never fatal, builds nothing
            with tempfile.TemporaryDirectory() as tmp:
                scratch = _scratch_copy(PROJECT_DIR, Path(tmp))
                self.run(self.uv(), "lock", "--upgrade", "--no-build", "--quiet", cwd=scratch)
                latest = _versions_in(scratch / "uv.lock")
        except (StepFailed, subprocess.SubprocessError, OSError):
            self.say("could not list the newer releases still inside the cooling-off period")
        registry = _registry_entries(lock) | after_registry
        cutoff = self.cutoff
        changes = _diff(_joined(before_v), _joined(after_v))
        problems = []
        for name in sorted(set(before_v) & set(after_v)):
            for old, new in _downgrades(before_v[name], after_v[name]):
                if (name, old) in registry and _pypi_yanked(name, old):
                    continue  # the locked release was withdrawn: moving off it is right
                problems.append(f"{name} would move back from {old} to {new} (never downgraded)")
        known = {digest for files in before_f.values() for digest, _ in files}
        for name, files in sorted(after_f.items()):
            for digest, uploaded in files:
                if digest not in known and (uploaded is None or uploaded > cutoff):
                    problems.append(f"{name}: a file new to the lock was uploaded {_date(uploaded)}, after the cutoff")
        for name, versions in sorted(after_v.items()):
            for v in versions - before_v.get(name, set()):
                if (name, v) not in registry:
                    continue  # this project itself, or a path/git source: not a PyPI release
                released = self._released(name, v)
                if released is None or released > cutoff:
                    problems.append(f"{name} {v}: its newest file on PyPI is from {_date(released)}, after the cutoff")
        for c in changes:
            if c["new"]:
                c["released"] = ", ".join(_date(self._released(c["name"], v)) for v in sorted(after_v[c["name"]])
                                          if (c["name"], v) in registry) or "local"
        waiting = []
        for name, versions in sorted(latest.items()):
            newest, settled = max(versions, key=_version_key), after_v.get(name)
            if settled and (name, newest) not in after_registry and (name, newest) not in registry:
                if not any((name, v) in registry for v in settled):
                    continue  # not a PyPI package
            if settled and _version_key(newest) > _version_key(max(settled, key=_version_key)):
                waiting.append({"name": name, "old": max(settled, key=_version_key), "new": newest,
                                "released": _date(self._released(name, newest))})
        return {"lock": new_text, "changes": changes, "problems": sorted(set(problems)), "waiting": waiting,
                "files_changed": _fingerprint(before_v, before_f) != _fingerprint(after_v, after_f)}

    def check(self) -> dict:
        """What an update would change, without changing anything."""
        if not (PROJECT_DIR / "uv.lock").exists():
            return {"runtime": [], "packages": [], "waiting": [], "problems": [], "held": [],
                    "note": "no uv.lock on this machine yet: scripts/install.sh creates it"}
        notes = []
        if (self.log_dir / "update-backup" / "IN_PROGRESS").exists():
            notes.append("a previous update did not finish: the next update restores the versions from before it "
                         "first (this plan starts from the lock it left)")
        runtime, runtime_young = self.check_runtime()
        plan = self.plan()
        if plan["files_changed"] and not plan["changes"] and not plan["problems"]:
            notes.append("new files (e.g. wheels) for versions already locked would be installed")
        return {"runtime": [] if plan["problems"] else runtime, "packages": [] if plan["problems"] else plan["changes"],
                "waiting": runtime_young + plan["waiting"], "problems": plan["problems"], "held": self.held(), "note": "; ".join(notes) or None}

    @contextlib.contextmanager
    def _exclusive(self):
        """One update at a time on this machine: yields True if this run holds the lock."""
        with open(PROJECT_DIR / ".update.lock", "a") as f:  # install.sh and upgrade.sh take it too
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def apply(self, restart: bool = True) -> dict:
        started = time.time()
        status = {"started": _now(), "cooldown_days": self.cooldown_days, "cutoff": self.cutoff_arg(),
                  "result": None, "runtime": [], "packages": [], "error": None}
        with self._exclusive() as mine:
            if not mine:
                status["result"] = "busy"
                self.say("another update is running; nothing done")
                return self._finish(status, started)

            def on_term(signum, frame):
                if not self._done:  # once the update has succeeded, a stop no longer undoes it
                    raise Interrupted("stopped (SIGTERM)")
            try:
                previous = signal.signal(signal.SIGTERM, on_term)
            except ValueError:  # not the main thread (tests): no handler
                previous = None
            try:
                return self._apply(status, restart, started)
            except (KeyboardInterrupt, Interrupted) as e:
                if status["result"] is None:  # stopped before anything changed
                    status["result"], status["error"] = "interrupted", f"{type(e).__name__}: nothing changed"
                    self.say("interrupted before any change; nothing changed")
                    self._finish(status, started)
                raise
            finally:
                if previous is not None:
                    signal.signal(signal.SIGTERM, previous)

    def _fail(self, status: dict, started: float, message: str, error: BaseException) -> dict:
        status["result"], status["error"] = "failed", f"{message}: {error}"[-2000:]
        self.say(f"FAILED: {message}: {StepFailed(str(error) or type(error).__name__).reason()}")
        return self._finish(status, started)

    def _apply(self, status: dict, restart: bool, started: float) -> dict:
        backup = self.log_dir / "update-backup"
        marker = backup / "IN_PROGRESS"
        try:
            if marker.exists():
                self._restore_files(backup)  # first: the uv it names is the one to go on with
            uv = self.uv()
        except (subprocess.SubprocessError, OSError) as e:
            pending = " (an interrupted update is still to be restored)" if marker.exists() else " (nothing changed)"
            return self._fail(status, started, "cannot set up uv" + pending, e)
        if marker.exists():
            self.say("the previous update did not finish: restoring the versions from before it")
            try:
                self._restore(backup, restart)
            except NoPreviousLock as e:  # nothing more to do for this backup: the next run must not try again
                marker.unlink()
                return self._fail(status, started, "the interrupted update cannot be restored", e)
            except (Exception, KeyboardInterrupt, Interrupted) as e:  # noqa: BLE001
                return self._fail(status, started, "restoring after the interrupted update failed", e)
            marker.unlink()
            status["result"] = "recovered"
            self.say("restored; the next run updates")
            return self._finish(status, started)
        created = not (PROJECT_DIR / "uv.lock").exists()
        try:
            self.ensure_locks()
        except (StepFailed, subprocess.SubprocessError, OSError) as e:
            return self._fail(status, started, "could not create the lock file (nothing changed)", e)

        def undo_created() -> None:  # a lock created here and never installed must not stay
            if created:
                (PROJECT_DIR / "uv.lock").unlink(missing_ok=True)
        if restart:
            try:
                self.selftest()
            except (StepFailed, subprocess.SubprocessError, OSError) as e:
                undo_created()
                status["result"], status["error"] = "skipped", str(e)[-2000:]
                self.say("skipped: the service fails its self-test before any change (backend down?); "
                         "nothing changed")
                return self._finish(status, started)
        self.say(f"checking uv and Python (only releases from before {self.cutoff_arg()})")
        runtime, runtime_young = self.check_runtime()
        self.say(f"checking packages (only releases published before {self.cutoff_arg()})")
        try:
            plan = self.plan()
        except (StepFailed, subprocess.SubprocessError, OSError, ValueError) as e:
            undo_created()
            return self._fail(status, started, "could not work out the update (nothing changed)", e)
        status["waiting"], status["problems"] = runtime_young + plan["waiting"], plan["problems"]
        status["held"] = self.held()
        for w in status["waiting"]:
            self.say(f"waiting: {w['name']} {w['new']} (released {w['released']}: inside the cooling-off period)")
        if plan["problems"]:
            for p in plan["problems"]:
                self.say(f"held: {p}")
            undo_created()
            status["result"] = "held"
            self.say("nothing changed")
            return self._finish(status, started)
        if not plan["files_changed"] and not created and not runtime:
            status["result"] = "up-to-date"
            self.say("everything is up to date")
            self.clean_up()
            return self._finish(status, started)
        try:
            shutil.rmtree(backup, ignore_errors=True)
            backup.mkdir(parents=True)
            if created:
                (backup / "NO_PREVIOUS_LOCK").write_text("uv.lock was missing before this update\n")
            else:
                for f in LOCKED_FILES:
                    if (PROJECT_DIR / f).exists():
                        shutil.copy2(PROJECT_DIR / f, backup / f)
            if (PROJECT_DIR / ".tools/bin/uv").exists():
                shutil.copy2(PROJECT_DIR / ".tools/bin/uv", backup / "uv")  # going back must not need the network
            if any(c["name"] == "python" for c in runtime) and "python=" not in _text(backup / "runtime.lock"):
                # Name the Python in use: without a pin, going back would take the newest one installed.
                (backup / "runtime.lock").write_text(_text(backup / "runtime.lock")
                                                     + f"python={platform.python_version()}\n")
            previous.begin(PROJECT_DIR)
            marker.write_text(_now() + "\n")  # removed only once the run finished or was rolled back
        except OSError as e:
            undo_created()
            return self._fail(status, started, "could not back up the current version (nothing changed)", e)
        try:
            (PROJECT_DIR / "uv.lock").write_text(plan["lock"])
            self.pin_runtime(runtime)
            status["runtime"] = [{k: v for k, v in c.items() if k != "hashes"} for c in runtime]
            status["packages"] = plan["changes"]
            for r in runtime:
                self.say(f"{r['name']}: {r['old']} -> {r['new']}")
            for p in plan["changes"]:
                self.say(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}")
            self.say("installing")
            self.sync(self.uv() if runtime else uv)
            self.say("running unit tests")
            self.run(sys.executable, "-m", "pytest", "-q", "-x", "tests", "-m", "not live", timeout=900)
            if restart:
                self.restart_and_selftest()
            if os.environ.get("DECISION_MCP_UPDATE_SIMULATE_FAILURE"):  # to test the rollback
                raise StepFailed("simulated failure (DECISION_MCP_UPDATE_SIMULATE_FAILURE)")
            self._done = True
            status["result"] = "updated"
            marker.unlink(missing_ok=True)
            try:
                previous.commit(PROJECT_DIR, backup)
            except Exception as e:  # noqa: BLE001 - the update itself is good
                self.say(f"could not keep the previous version: {str(e).splitlines()[0] if str(e) else type(e).__name__}")
            self.clean_up()
            self.say("update complete")
        except (Exception, KeyboardInterrupt, Interrupted) as e:  # noqa: BLE001 - always roll back
            status["error"] = str(e)[-2000:] or type(e).__name__
            self.say(f"FAILED: {StepFailed(str(e) or type(e).__name__).reason()}; rolling back")
            try:
                self._restore(backup, restart)
                marker.unlink(missing_ok=True)
                status["result"] = "rolled-back"
                self.say("rolled back to the previous versions; service is healthy")
            except NoPreviousLock as e2:
                marker.unlink(missing_ok=True)
                status["result"] = "failed"
                status["error"] += f"\n{e2}"
                self.say(f"FAILED: {e2}")
            except (Exception, KeyboardInterrupt, Interrupted) as e2:  # noqa: BLE001
                status["result"] = "failed"
                status["error"] += f"\nrollback also failed: {e2}"[-1500:]
                self.say(f"ROLLBACK FAILED: {e2}; the next run restores the backup again "
                         f"({backup}); see {self.log_dir / 'update.log'}")
            if isinstance(e, (KeyboardInterrupt, Interrupted)):
                self._finish(status, started)
                raise
        return self._finish(status, started)

    def sync(self, uv: str) -> None:
        """Install uv.lock exactly; build tools uv fetches (for the project itself, or a package
        with no wheel) obey the cutoff too."""
        self.run(uv, "sync", "--frozen", "--all-groups", "--exclude-newer", self.cutoff_arg(), "--quiet")

    def _restore_files(self, backup: Path) -> None:
        """The lock files and uv as they were, without installing anything."""
        for f in LOCKED_FILES:
            if (backup / f).exists():
                shutil.copy2(backup / f, PROJECT_DIR / f)
        if not (backup / "runtime.lock").exists():
            (PROJECT_DIR / "runtime.lock").unlink(missing_ok=True)
        if (backup / "uv").exists():
            own = PROJECT_DIR / ".tools/bin/uv"
            own.unlink(missing_ok=True)
            shutil.copy2(backup / "uv", own)

    def _restore(self, backup: Path, restart: bool) -> None:
        self._restore_files(backup)
        if (backup / "NO_PREVIOUS_LOCK").exists():
            (PROJECT_DIR / "uv.lock").unlink(missing_ok=True)
            raise NoPreviousLock("uv.lock was missing before this update, so there are no previous versions "
                                 "to return to; the new lock was removed: run scripts/install.sh")
        if not previous.restore_env(PROJECT_DIR):  # needs no network
            self.sync(self.uv())
        if restart:
            self.restart_and_selftest()

    def restart_and_selftest(self) -> None:
        self.say("restarting the service")
        self.run("/bin/bash", str(PROJECT_DIR / "scripts" / "decision-server.sh"), "restart", timeout=600)
        self.selftest()

    def selftest(self) -> None:
        self.say("self-test")
        out = self.run(str(PROJECT_DIR / ".venv" / "bin" / "python"), "-m", "decisionserver.ctl", "selftest",
                       *(["--config", self.config] if self.config else []), timeout=600)
        for line in out.strip().splitlines():
            self.say("  " + line)

    def _finish(self, status: dict, started: float) -> dict:
        status["finished"] = _now()
        status["duration_s"] = round(time.time() - started)
        status["tools"] = _tool_versions()
        if "held" not in status:  # this run did not get to look: keep what the last one found
            status["held"] = versions.last_held(self.log_dir / "update-status.json")
        (self.log_dir / "update-status.json").write_text(json.dumps(status, indent=1) + "\n")
        with open(self.log_dir / "update.log", "a") as f:
            f.write("\n".join(self.lines) + "\n")
        _trim(self.log_dir / "update.log", 2000)
        return status


# --- helpers ----------------------------------------------------------------------------------

def _uv_env() -> dict[str, str]:
    """The same settings as scripts/common.sh."""
    env = {"UV_PYTHON_INSTALL_DIR": str(PROJECT_DIR / ".python"), "UV_CACHE_DIR": str(PROJECT_DIR / ".uv-cache"),
           "UV_PYTHON_PREFERENCE": "only-managed", "UV_PYTHON_INSTALL_BIN": "0"}
    pin = re.search(r"^python=([\d.]+)$", _text(PROJECT_DIR / "runtime.lock"), re.M)
    if pin and pin[1].rpartition(".")[0] == _python_minor():
        env["UV_PYTHON"] = pin[1]
    return env


def _size(folder: Path) -> int:
    return sum(f.lstat().st_blocks * 512 for f in folder.rglob("*") if not f.is_symlink()) if folder.is_dir() else 0


def _text(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def _python_minor() -> str | None:
    """The minor version of Python that pyproject.toml asks for, e.g. "3.14"."""
    m = re.search(r'^requires-python = "==(\d+\.\d+)\.\*"', _text(PROJECT_DIR / "pyproject.toml"), re.M)
    return m[1] if m else None


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def _uv_releases() -> dict[str, tuple[dt.datetime, list[str]]]:
    """Final releases of uv on PyPI (not withdrawn ones): when their newest file for macOS was
    uploaded, and the hashes of those files."""
    import urllib.request
    with urllib.request.urlopen("https://pypi.org/pypi/uv/json", timeout=20) as r:
        releases = json.load(r)["releases"]
    out = {}
    for v, files in releases.items():
        mac = [f for f in files if f["filename"].endswith(".whl") and "macosx" in f["filename"]]
        if re.fullmatch(r"\d+\.\d+\.\d+", v) and mac and not any(f.get("yanked") for f in files):
            out[v] = (max(dt.datetime.fromisoformat(f["upload_time_iso_8601"].replace("Z", "+00:00")) for f in mac),
                      sorted("sha256:" + f["digests"]["sha256"] for f in mac))
    return out


def _python_releases(listed: list[dict]) -> dict[str, dt.datetime]:
    """From `uv python list`: version and build date, which is part of the download address."""
    out = {}
    for p in listed:
        built = re.search(r"/download/(\d{8})/", p.get("url") or "")
        if built and p["implementation"] == "cpython" and p["variant"] == "default" and re.fullmatch(r"[\d.]+", p["version"]):
            out[p["version"]] = (dt.datetime.strptime(built[1], "%Y%m%d").replace(tzinfo=dt.timezone.utc)
                                 + dt.timedelta(days=1))  # only the day is known: count from its end
    return out


def _scratch_copy(workdir: Path, tmp: Path) -> Path:
    """Just enough of the project for `uv lock` to resolve it."""
    for f in ("pyproject.toml", "uv.lock"):
        shutil.copy2(workdir / f, tmp / f)
    (tmp / "README.md").write_text("x")
    return tmp


def _date(released: dt.datetime | None) -> str:
    return released.strftime("%Y-%m-%d") if released else "unknown"


def _lock_packages(lock: Path) -> list[dict]:
    import tomllib
    return [p for p in tomllib.loads(lock.read_text()).get("package", []) if isinstance(p, dict)]


def _artifacts_in(lock: Path) -> dict[str, list[tuple[str, dt.datetime | None]]]:
    """Every file uv.lock pins (sdist and wheels), per package name, across all its entries (a
    package can be locked at two versions, for different platforms): (hash, upload time)."""
    out: dict[str, list[tuple[str, dt.datetime | None]]] = {}
    for pkg in _lock_packages(lock):
        files = [pkg["sdist"]] if isinstance(pkg.get("sdist"), dict) else []
        files += [w for w in pkg.get("wheels", []) if isinstance(w, dict)]
        for f in files:
            t = f.get("upload-time")
            when = dt.datetime.fromisoformat(t.replace("Z", "+00:00")) if isinstance(t, str) else None
            out.setdefault(pkg.get("name", "?"), []).append((f.get("hash") or f.get("url") or repr(f), when))
    return out


def _registry_entries(lock: Path) -> set[tuple[str, str]]:
    """(name, version) of the entries that come from a package index (PyPI): not this project
    itself (editable), nor path, directory or git sources."""
    out = set()
    for pkg in _lock_packages(lock):
        src = pkg.get("source")
        if isinstance(src, dict) and "registry" in src and isinstance(pkg.get("name"), str):
            out.add((pkg["name"], str(pkg.get("version"))))
    return out


def _downgrades(before: set[str], after: set[str]) -> list[tuple[str, str]]:
    """(old, new) pairs where a version moves back. One version each: compared directly. Several
    (a platform-split lock): compared in order, lowest with lowest, so a fork that moves back is
    seen even when another fork moves forward; with different counts, lowest and highest."""
    b, a = sorted(before, key=_version_key), sorted(after, key=_version_key)
    pairs = list(zip(b, a)) if len(b) == len(a) else [(b[0], a[0]), (b[-1], a[-1])]
    return [(o, n) for o, n in pairs if _version_key(n) < _version_key(o)]


def _versions_in(lock: Path) -> dict[str, set[str]]:
    """Every version locked per package name (usually one; two for a platform-split lock)."""
    out: dict[str, set[str]] = {}
    for pkg in _lock_packages(lock):
        if isinstance(pkg.get("name"), str) and isinstance(pkg.get("version"), str):
            out.setdefault(pkg["name"], set()).add(pkg["version"])
    return out


def _joined(versions: dict[str, set[str]]) -> dict[str, str]:
    return {n: ", ".join(sorted(v, key=_version_key)) for n, v in versions.items()}


def _version_key(version: str):
    try:
        from packaging.version import Version
        return (1, Version(version))
    except Exception:  # not PEP 440 (or packaging missing): compare as text, after real versions
        return (0, version)


def _fingerprint(versions: dict[str, set[str]], files: dict[str, list]) -> tuple:
    return (tuple(sorted((n, tuple(sorted(v))) for n, v in versions.items())),
            tuple(sorted((n, tuple(sorted(h for h, _ in fs))) for n, fs in files.items())))


def _diff(before: dict[str, str], after: dict[str, str]) -> list[dict]:
    names = sorted(set(before) | set(after))
    return [{"name": n, "old": before.get(n), "new": after.get(n)} for n in names if before.get(n) != after.get(n)]


def _pypi_release_date(name: str, version: str) -> dt.datetime | None:
    """When that release's newest file was uploaded to PyPI (None if not a PyPI package, e.g. a
    direct URL). The newest, not the first: a wheel added today to an old release is as young as
    today, and it may be the very file `uv sync` installs on this machine."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as r:
            files = json.load(r).get("urls", [])
        times = [f["upload_time_iso_8601"] for f in files if f.get("upload_time_iso_8601")]
        return max(dt.datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times) if times else None
    except Exception:
        return None


def _pypi_yanked(name: str, version: str) -> bool:
    """True if PyPI marks that release as yanked (withdrawn); False when unknown."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as r:
            info = json.load(r).get("info", {})
        return bool(info.get("yanked"))
    except Exception:
        return False


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _tool_versions() -> dict[str, str]:
    def first_line(*cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.splitlines()[0]
        except Exception:
            return "not found"
    return {"uv": first_line("/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh' && \"$(uv_bin)\" --version"),
            "python": first_line(sys.executable, "--version").removeprefix("Python ")}  # the installed one, not this process


def _trim(path: Path, keep_lines: int) -> None:
    lines = path.read_text().splitlines()
    if len(lines) > keep_lines:
        path.write_text("\n".join(lines[-keep_lines:]) + "\n")


# --- schedule ---------------------------------------------------------------------------------

WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def enable_schedule(weekday: str, at: str, cooldown_days: float, log_dir: Path,
                    config: str | None = None) -> str:
    """`config` (or $DECISION_MCP_CONFIG) is carried into the job, so the scheduled update uses
    the same config file as the command that enabled it."""
    import plistlib
    if not math.isfinite(cooldown_days) or cooldown_days < 0:
        raise ValueError(f"--cooldown-days must be zero or more days, got {cooldown_days!r}")
    try:
        hour, minute = (int(x) for x in at.split(":"))
        day = WEEKDAYS[weekday[:3].lower()]
    except (ValueError, KeyError):
        raise ValueError(f"--weekday must be one of {', '.join(WEEKDAYS)} and --time HH:MM") from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"--time {at!r} is not a time of day (HH:MM, 00:00 to 23:59)")
    env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
    if config := (config or os.environ.get("DECISION_MCP_CONFIG")):
        env["DECISION_MCP_CONFIG"] = str(Path(config).expanduser().resolve())
    # The job restarts and self-tests the service: it needs the same label and client config.
    for var in ("DECISION_MCP_LABEL", "DECISION_CLIENT_CONFIG"):
        if value := os.environ.get(var):
            env[var] = str(Path(value).expanduser().resolve()) if var == "DECISION_CLIENT_CONFIG" else value
    UPDATE_PLIST.parent.mkdir(parents=True, exist_ok=True)
    UPDATE_PLIST.write_bytes(plistlib.dumps({
        "Label": UPDATE_LABEL,
        "ProgramArguments": [f"{PROJECT_DIR}/decidectl", "update", "--cooldown-days", f"{cooldown_days:g}"],
        "WorkingDirectory": str(PROJECT_DIR),
        "EnvironmentVariables": env,
        "StartCalendarInterval": {"Weekday": day, "Hour": hour, "Minute": minute},
        "ExitTimeOut": 1200,  # after SIGTERM, time to roll back before launchd sends SIGKILL
        "StandardOutPath": f"{log_dir}/update-launchd.log",
        "StandardErrorPath": f"{log_dir}/update-launchd.log",
    }))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{UPDATE_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(UPDATE_PLIST)], check=True)
    return f"weekly on {weekday[:3].capitalize()} at {hour:02d}:{minute:02d}"


def disable_schedule() -> bool:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{UPDATE_LABEL}"], capture_output=True)
    existed = UPDATE_PLIST.exists()
    UPDATE_PLIST.unlink(missing_ok=True)
    return existed


def schedule_description() -> str | None:
    if not UPDATE_PLIST.exists():
        return None
    import plistlib
    p = plistlib.loads(UPDATE_PLIST.read_bytes())
    c = p["StartCalendarInterval"]
    day = next(k for k, v in WEEKDAYS.items() if v == c["Weekday"])
    cd = p["ProgramArguments"][-1]
    return f"weekly on {day.capitalize()} at {c['Hour']:02d}:{c['Minute']:02d}, cooling-off {cd} days"

# --- for programs (--json) --------------------------------------------------------------------

def changes_json(c: dict) -> dict:
    """What `check()` found, as `update --check --json` gives it (docs of the tool contract)."""
    def item(what: str, x: dict) -> dict:
        return {"what": what, "name": x.get("name") or x.get("repo"), "old": x.get("old") or None,
                "new": x.get("new") or None, "released": x.get("released") or x.get("date") or None}
    return {"changes": [item("runtime", x) for x in c.get("runtime", [])] + [item("package", x) for x in c["packages"]]
            + [item("model", x) for x in c.get("models", [])],
            "waiting": [item("package", x) for x in c["waiting"]],
            "problems": c.get("problems", []), "note": c.get("note"), "held": c.get("held", [])}


def schedule_json(log_dir: Path) -> dict:
    """The weekly update and its last run, as `autoupdate status --json` gives them."""
    import plistlib
    out: dict = {"enabled": UPDATE_PLIST.exists(), "weekday": None, "time": None, "last": None,
                 "previous": previous.about(PROJECT_DIR), "held": versions.last_held(log_dir / "update-status.json")}
    if out["enabled"]:
        c = plistlib.loads(UPDATE_PLIST.read_bytes())["StartCalendarInterval"]
        out["weekday"] = next(k for k, v in WEEKDAYS.items() if v == c["Weekday"])
        out["time"] = f"{c['Hour']:02d}:{c['Minute']:02d}"
    try:
        st = json.loads((log_dir / "update-status.json").read_text())
    except (OSError, ValueError):
        return out
    if st.get("finished") and st.get("result"):
        error = str(st.get("error") or "").strip()
        out["last"] = {"finished": st["finished"], "result": st["result"],
                       "ok": st["result"] in ("updated", "up-to-date", "went-back"),
                       "changed": sum(len(st.get(k) or []) for k in ("runtime", "packages", "models")),
                       "error": StepFailed(error).reason()[:300] if error else None}
    return out
