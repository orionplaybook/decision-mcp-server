"""Updater fixes from the independent review: the cutoff reaches every file, nothing moves
backwards, one run at a time, and an interrupted or failed run never leaves untested packages."""

from __future__ import annotations

import datetime as dt
import json
import os
import signal
from pathlib import Path

import pytest

from decisionserver import updater

NOW = dt.datetime.now(dt.timezone.utc)
OLD = "2020-01-01T00:00:00Z"
YESTERDAY = (NOW - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def lock_text(pkgs: list[tuple]) -> str:
    """uv.lock with [[package]] entries: (name, version, [(hash, upload time), ...])."""
    out = ["version = 1\n"]
    for name, version, files in pkgs:
        wheels = ",\n    ".join(f'{{ url = "https://x/{h}.whl", hash = "sha256:{h}", upload-time = "{t}" }}'
                               for h, t in files or [])
        if files is None:  # this project itself
            out.append(f'\n[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ editable = "." }}\n')
            continue
        out.append(f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
                   f'source = {{ registry = "https://pypi.org/simple" }}\nwheels = [\n    {wheels}\n]\n')
    return "".join(out)


@pytest.fixture
def project(tmp_path, monkeypatch, cfg):
    """A project folder for the updater, and an Updater whose uv calls are faked: `uv lock` with
    --exclude-newer writes `settled`, without it writes `latest`. PyPI dates come from `dates`."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    monkeypatch.setattr(updater, "PROJECT_DIR", proj)
    state = {"settled": None, "latest": None, "dates": {}, "calls": [], "on": {}, "uvs": {}, "pythons": []}
    u = updater.Updater(str(cfg.base), cooldown_days=7, log=lambda m: None)

    def run(*cmd, cwd=None, **_):
        state["calls"].append(cmd)
        if "--version" in cmd:
            return "uv 0.9.9 (abc 2026-01-01)\n"
        if "python" in cmd and "list" in cmd:
            return json.dumps(state["pythons"])
        if "lock" in cmd:
            key = "settled" if "--exclude-newer" in cmd else "latest"
            (Path(cwd) / "uv.lock").write_text(lock_text(state[key]))
        step = "sync" if "sync" in cmd else "pytest" if "pytest" in cmd else None
        if step and step in state["on"]:
            raise state["on"][step]
        return ""
    monkeypatch.setattr(u, "run", run)
    monkeypatch.setattr(u, "uv", lambda: "uv")
    monkeypatch.setattr(updater, "_uv_releases", lambda: state["uvs"])
    monkeypatch.setattr(updater, "_pypi_release_date",
                        lambda n, v: state["dates"].get((n, v), NOW - dt.timedelta(days=400)))
    return u, proj, state


def write_lock(proj, pkgs):
    (proj / "uv.lock").write_text(lock_text(pkgs))


# --- the plan -------------------------------------------------------------------------------

def test_a_clean_plan_lists_changes_and_waiting(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = [("a", "1.1", [("a11", OLD)])]
    st["latest"] = [("a", "1.2", [("a12", YESTERDAY)])]
    plan = u.plan()
    assert plan["problems"] == [] and plan["files_changed"]
    assert [(c["name"], c["old"], c["new"]) for c in plan["changes"]] == [("a", "1.0", "1.1")]
    assert [(w["name"], w["new"]) for w in plan["waiting"]] == [("a", "1.2")]
    assert any("--exclude-newer" in c for c in st["calls"])


def test_a_young_wheel_added_to_an_unchanged_version_is_held(project):
    u, proj, st = project
    write_lock(proj, [("b", "1.0", [("b1", OLD)])])
    st["settled"] = st["latest"] = [("b", "1.0", [("b1", OLD), ("b1new", YESTERDAY)])]
    assert any("b: a file new to the lock" in p for p in u.plan()["problems"])


def test_a_downgrade_is_held(project):
    u, proj, st = project
    write_lock(proj, [("dep", "3.1", [("d31", OLD)])])
    st["settled"] = st["latest"] = [("dep", "2.9", [("d29", OLD)])]
    assert any("would move back from 3.1 to 2.9" in p for p in u.plan()["problems"])


def test_a_package_locked_at_two_versions_is_checked_in_full(project):
    u, proj, st = project
    write_lock(proj, [("dep", "1.0", [("d10", OLD)]), ("dep", "1.0.1", [("d101", OLD)])])
    st["settled"] = st["latest"] = [("dep", "9.9", [("d99", YESTERDAY)]), ("dep", "1.0.1", [("d101", OLD)])]
    problems = u.plan()["problems"]
    assert any(p.startswith("dep: a file new to the lock") for p in problems)


def test_a_version_whose_pypi_files_are_young_is_held(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    st["dates"][("a", "1.1")] = NOW - dt.timedelta(hours=3)  # a file added on PyPI, not in the lock
    assert any("a 1.1: its newest file on PyPI" in p for p in u.plan()["problems"])


def test_check_changes_nothing_without_a_lock(project):
    u, proj, st = project
    out = u.check()
    assert "install.sh creates it" in out["note"] and not (proj / "uv.lock").exists() and st["calls"] == []


# --- applying -------------------------------------------------------------------------------

def status(u):
    return json.loads((u.log_dir / "update-status.json").read_text())


def test_held_changes_nothing(project):
    u, proj, st = project
    write_lock(proj, [("dep", "3.1", [("d31", OLD)])])
    st["settled"] = st["latest"] = [("dep", "2.9", [("d29", OLD)])]
    before = (proj / "uv.lock").read_text()
    assert u.apply(restart=False)["result"] == "held"
    assert (proj / "uv.lock").read_text() == before and not any("sync" in c for c in st["calls"])


def test_a_second_run_at_the_same_time_does_nothing(project):
    import fcntl
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    with open(proj / ".update.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert u.apply(restart=False)["result"] == "busy"
    assert st["calls"] == []


def test_ctrl_c_during_the_tests_rolls_back_and_clears_the_marker(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    old = (proj / "uv.lock").read_text()
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    st["on"]["pytest"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        u.apply(restart=False)
    assert (proj / "uv.lock").read_text() == old
    assert status(u)["result"] == "rolled-back"
    assert not (u.log_dir / "update-backup" / "IN_PROGRESS").exists()


def test_a_failed_rollback_is_finished_by_the_next_run(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    old = (proj / "uv.lock").read_text()
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    st["on"]["pytest"] = updater.StepFailed("tests failed")
    st["on"]["sync"] = updater.StepFailed("offline")  # the first sync fails too: no install, no rollback
    assert u.apply(restart=False)["result"] == "failed"
    assert (u.log_dir / "update-backup" / "IN_PROGRESS").exists()
    st["on"].clear()
    (proj / "uv.lock").write_text("garbage left by the failed run")
    assert u.apply(restart=False)["result"] == "recovered"
    assert (proj / "uv.lock").read_text() == old  # the real previous lock, not the failed one
    assert not (u.log_dir / "update-backup" / "IN_PROGRESS").exists()


def test_sigterm_is_handled_like_ctrl_c(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    old = (proj / "uv.lock").read_text()
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    real_run = u.run

    def run(*cmd, **k):
        if "pytest" in cmd:  # launchd stops the job while the tests run
            os.kill(os.getpid(), signal.SIGTERM)
        return real_run(*cmd, **k)
    u.run = run
    with pytest.raises(updater.Interrupted):
        u.apply(restart=False)
    assert (proj / "uv.lock").read_text() == old and status(u)["result"] == "rolled-back"
    assert signal.getsignal(signal.SIGTERM) is not None  # the previous handler is back


def test_an_unhealthy_service_skips_the_update(project, monkeypatch):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    before = (proj / "uv.lock").read_text()
    monkeypatch.setattr(u, "selftest", lambda: (_ for _ in ()).throw(updater.StepFailed("backend down")))
    assert u.apply(restart=True)["result"] == "skipped"
    assert (proj / "uv.lock").read_text() == before and st["calls"] == []


def test_a_uv_setup_failure_is_recorded_not_raised(project, monkeypatch):
    import subprocess
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    monkeypatch.setattr(u, "uv", lambda: (_ for _ in ()).throw(subprocess.CalledProcessError(1, "uv_bin")))
    assert u.apply(restart=False)["result"] == "failed"
    assert "cannot set up uv" in status(u)["error"]


def test_every_install_passes_the_cutoff_to_uv_sync(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    assert u.apply(restart=False)["result"] == "updated"
    syncs = [c for c in st["calls"] if "sync" in c]
    assert syncs and all(c[c.index("--exclude-newer") + 1] == u.cutoff_arg() for c in syncs)


def test_up_to_date_when_nothing_changes(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.0", [("a1", OLD)])]
    assert u.apply(restart=False)["result"] == "up-to-date"
    assert not any("sync" in c for c in st["calls"])


# --- round 2 -------------------------------------------------------------------------------

def test_bumping_the_projects_own_version_is_not_held(project, monkeypatch):
    u, proj, st = project
    write_lock(proj, [("decision-mcp-server", "0.1.0", None), ("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("decision-mcp-server", "0.2.0", None), ("a", "1.0", [("a1", OLD)])]
    asked = []
    monkeypatch.setattr(updater, "_pypi_release_date", lambda n, v: asked.append(n) or None)
    plan = u.plan()
    assert plan["problems"] == [] and "decision-mcp-server" not in asked  # never looked up on PyPI


def test_a_downgrade_in_one_fork_is_held(project):
    u, proj, st = project
    write_lock(proj, [("dep", "1.0", [("d10", OLD)]), ("dep", "2.0", [("d20", OLD)])])
    st["settled"] = st["latest"] = [("dep", "0.9", [("d09", OLD)]), ("dep", "2.1", [("d21", OLD)])]
    assert any("would move back from 1.0 to 0.9" in p for p in u.plan()["problems"])


def test_moving_off_a_yanked_release_is_allowed(project, monkeypatch):
    u, proj, st = project
    write_lock(proj, [("dep", "3.1", [("d31", OLD)])])
    st["settled"] = st["latest"] = [("dep", "3.0", [("d30", OLD)])]
    monkeypatch.setattr(updater, "_pypi_yanked", lambda n, v: (n, v) == ("dep", "3.1"))
    assert u.plan()["problems"] == []


def test_the_waiting_list_never_fails_the_plan(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = [("a", "1.1", [("a11", OLD)])]
    st["latest"] = None  # the uncapped resolution fails (network, a build)
    real = u.run

    def run(*cmd, cwd=None, **k):
        if "lock" in cmd and "--exclude-newer" not in cmd:
            assert "--no-build" in cmd
            raise updater.StepFailed("network down")
        return real(*cmd, cwd=cwd, **k)
    u.run = run
    plan = u.plan()
    assert plan["problems"] == [] and plan["waiting"] == [] and plan["changes"]


def test_pyproject_is_never_touched_by_a_rollback(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]

    def pull_then_fail(*cmd, **k):
        (proj / "pyproject.toml").write_text("[project]\nname = 'x'\n# pulled\n")
        raise updater.StepFailed("tests failed")
    st["on"]["pytest"] = None
    real = u.run
    u.run = lambda *cmd, **k: pull_then_fail() if "pytest" in cmd else real(*cmd, **k)
    assert u.apply(restart=False)["result"] == "rolled-back"
    assert "# pulled" in (proj / "pyproject.toml").read_text()


def test_a_created_lock_that_is_held_is_removed_again(project, monkeypatch):
    u, proj, st = project
    def create():
        write_lock(proj, [("dep", "3.1", [("d31", OLD)])])
    monkeypatch.setattr(u, "ensure_locks", lambda: None if (proj / "uv.lock").exists() else create())
    st["settled"] = st["latest"] = [("dep", "2.9", [("d29", OLD)])]
    assert u.apply(restart=False)["result"] == "held"
    assert not (proj / "uv.lock").exists()


def test_a_created_lock_that_fails_its_tests_is_removed_and_reported(project, monkeypatch):
    u, proj, st = project
    monkeypatch.setattr(u, "ensure_locks", lambda: None if (proj / "uv.lock").exists()
                        else write_lock(proj, [("a", "1.0", [("a1", OLD)])]))
    st["settled"] = st["latest"] = [("a", "1.0", [("a1", OLD)])]
    st["on"]["pytest"] = updater.StepFailed("tests failed")
    out = u.apply(restart=False)
    assert out["result"] == "failed" and "no previous versions" in out["error"]
    assert not (proj / "uv.lock").exists() and not (u.log_dir / "update-backup" / "IN_PROGRESS").exists()


def test_a_closed_stdout_does_not_skip_the_rollback(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    old = (proj / "uv.lock").read_text()
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    st["on"]["pytest"] = updater.StepFailed("tests failed")

    def broken(msg):
        raise BrokenPipeError(32, "Broken pipe")
    u._log = broken
    assert u.apply(restart=False)["result"] == "rolled-back"
    assert (proj / "uv.lock").read_text() == old and status(u)["result"] == "rolled-back"


def test_an_interrupt_before_any_change_is_recorded(project, monkeypatch):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    monkeypatch.setattr(u, "plan", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        u.apply(restart=False)
    assert status(u)["result"] == "interrupted"


def test_a_stop_right_after_success_keeps_the_update(project):
    u, proj, st = project
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    real_say = u.say

    def say(msg):
        real_say(msg)
        if msg == "update complete":
            os.kill(os.getpid(), signal.SIGTERM)
    u.say = say
    assert u.apply(restart=False)["result"] == "updated"
    assert "1.1" in (proj / "uv.lock").read_text()


def test_check_notes_file_only_changes_and_a_pending_recovery(project):
    u, proj, st = project
    write_lock(proj, [("b", "1.0", [("b1", OLD)])])
    st["settled"] = st["latest"] = [("b", "1.0", [("b1", OLD), ("b1new", OLD.replace("2020", "2021"))])]
    (u.log_dir / "update-backup").mkdir(parents=True)
    (u.log_dir / "update-backup" / "IN_PROGRESS").write_text("x")
    note = u.check()["note"]
    assert "new files" in note and "did not finish" in note


def test_the_update_job_gets_time_to_roll_back(tmp_path, monkeypatch):
    import plistlib
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: None)
    updater.enable_schedule("sun", "03:00", 7, tmp_path)
    assert plistlib.loads(updater.UPDATE_PLIST.read_bytes())["ExitTimeOut"] >= 600


def test_what_programs_read_about_updates(monkeypatch, tmp_path):
    import json
    from decisionserver import updater
    c = updater.changes_json({"packages": [{"name": "a", "old": None, "new": "2", "released": "2026-12-01"}], "waiting": [],
                              "models": [{"repo": "x/y", "old": "1", "new": "2", "date": "2026-11-01"}]})
    assert [x["what"] for x in c["changes"]] == ["package", "model"] and c["changes"][1]["name"] == "x/y"
    assert c["changes"][0]["old"] is None and c["problems"] == [] and c["note"] is None
    plist = tmp_path / "weekly.plist"
    monkeypatch.setattr(updater, "UPDATE_PLIST", plist)
    monkeypatch.setattr(updater, "PROJECT_DIR", tmp_path)  # not this installation, which may have a version before
    assert updater.schedule_json(tmp_path) == {"enabled": False, "weekday": None, "time": None, "last": None, "previous": None, "held": []}
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: None)
    updater.enable_schedule("wed", "04:05", 7, tmp_path)
    (tmp_path / "update-status.json").write_text(json.dumps({"finished": "2026-12-20T03:01:00+01:00", "result": "rolled-back",
                                                             "packages": [{}], "error": "tests failed\nmore"}))
    s = updater.schedule_json(tmp_path)
    assert (s["enabled"], s["weekday"], s["time"]) == (True, "wed", "04:05")
    assert s["last"] == {"finished": "2026-12-20T03:01:00+01:00", "result": "rolled-back", "ok": False, "changed": 1,
                         "error": "tests failed"}


# --- uv and Python ---------------------------------------------------------------------------

H1, H2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


def days_ago(n):
    return NOW - dt.timedelta(days=n)


def pythons(*versions):
    return [{"version": v, "variant": "default", "implementation": "cpython",
             "url": f"https://x/releases/download/{days_ago(age):%Y%m%d}/cpython-{v}.tar.gz"} for v, age in versions]


@pytest.fixture
def runtime(project, monkeypatch):
    """An update with nothing new but uv 0.9.10 and Python 3.14.10."""
    u, proj, st = project
    (proj / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = "==3.14.*"  # why\n')
    write_lock(proj, [("a", "1.0", [("a1", OLD)])])
    st["settled"] = st["latest"] = [("a", "1.0", [("a1", OLD)])]
    st["uvs"] = {"0.9.8": (days_ago(90), [H1]), "0.9.10": (days_ago(20), [H1, H2]), "0.10.0": (days_ago(2), [H1])}
    st["pythons"] = pythons(("3.14.12", 1), ("3.14.10", 30), ("3.14.8", 90), ("3.15.1", 30))
    monkeypatch.setattr(updater.platform, "python_version", lambda: "3.14.9")
    (proj / ".tools" / "bin").mkdir(parents=True)
    (proj / ".tools" / "bin" / "uv").write_text("old uv")
    return u, proj, st


def test_check_reports_uv_and_python_and_changes_nothing(runtime):
    u, proj, st = runtime
    before = sorted(p.name for p in proj.iterdir())
    c = updater.changes_json(u.check())
    assert [(x["what"], x["name"], x["old"], x["new"]) for x in c["changes"]] == [
        ("runtime", "uv", "0.9.9", "0.9.10"), ("runtime", "python", "3.14.9", "3.14.10")]
    assert [(x["name"], x["new"]) for x in c["waiting"]] == [("uv", "0.10.0"), ("python", "3.14.12")]
    assert [(x["name"], x["available"]) for x in c["held"]] == [("Python", "3.15.1")]
    assert sorted(p.name for p in proj.iterdir()) == before
    # The Pythons are asked of the new uv, installed on the side by its hashes.
    assert any("install_uv" in " ".join(cmd) for cmd in st["calls"])
    assert next(cmd for cmd in st["calls"] if "python" in cmd and "list" in cmd)[0].endswith("/uv/bin/uv")


def test_an_update_pins_uv_with_its_hashes_and_python(runtime):
    u, proj, _ = runtime
    assert u.apply(restart=False)["result"] == "updated"
    assert (proj / "runtime.lock").read_text() == f"uv=0.9.10\nuv-hash={H1}\nuv-hash={H2}\npython=3.14.10\n"
    s = status(u)
    assert s["runtime"][0] == {"name": "uv", "old": "0.9.9", "new": "0.9.10", "released": f"{days_ago(20):%Y-%m-%d}"}
    assert updater.schedule_json(u.log_dir)["last"]["changed"] == 2
    assert updater.schedule_json(u.log_dir)["held"][0]["available"] == "3.15.1"
    assert updater._uv_env()["UV_PYTHON"] == "3.14.10"
    u.pin_runtime([{"name": "uv", "new": "0.9.11", "hashes": [H2]}])  # the old hashes go
    assert (proj / "runtime.lock").read_text() == f"python=3.14.10\nuv=0.9.11\nuv-hash={H2}\n"


@pytest.mark.parametrize("before", [None, "python=3.14.9\n", f"uv=0.9.9\nuv-hash={H1}\n"])
@pytest.mark.parametrize("error", [updater.StepFailed("tests failed"), KeyboardInterrupt()])
def test_a_failed_update_brings_back_uv_and_python(runtime, before, error):
    u, proj, st = runtime
    if before:
        (proj / "runtime.lock").write_text(before)
    st["on"]["pytest"] = error
    seen, real = [], u.run

    def run(*cmd, **k):
        if "sync" in cmd:
            seen.append(updater._uv_env().get("UV_PYTHON"))
            if len(seen) == 1:
                (proj / ".tools" / "bin" / "uv").write_text("new uv")
        return real(*cmd, **k)
    u.run = run
    try:
        u.apply(restart=False)
    except KeyboardInterrupt:
        pass
    assert status(u)["result"] == "rolled-back"
    assert seen == ["3.14.10", "3.14.9"]  # the old Python by name, also when it was not pinned before
    assert (proj / ".tools" / "bin" / "uv").read_text() == "old uv"
    assert ("uv=0.9.9" in (proj / "runtime.lock").read_text()) == bool(before and "uv=" in before)


def test_an_update_killed_half_way_is_undone_by_the_next_one(runtime):
    u, proj, st = runtime
    backup = u.log_dir / "update-backup"
    backup.mkdir(parents=True)
    (backup / "IN_PROGRESS").write_text("x")
    (backup / "uv.lock").write_text((proj / "uv.lock").read_text())
    (backup / "runtime.lock").write_text("python=3.14.9\n")
    (backup / "uv").write_text("old uv")
    (proj / "runtime.lock").write_text(f"uv=0.9.10\nuv-hash={H1}\npython=3.14.10\n")
    (proj / ".tools" / "bin" / "uv").write_text("new uv")
    assert u.apply(restart=False)["result"] == "recovered"
    assert (proj / "runtime.lock").read_text() == "python=3.14.9\n"
    assert (proj / ".tools" / "bin" / "uv").read_text() == "old uv"


def test_no_answer_about_uv_does_not_hold_up_the_packages(runtime, monkeypatch):
    u, proj, st = runtime
    (u.log_dir / "update-status.json").write_text(json.dumps(
        {"held": [{"what": "runtime", "name": "Python", "current": "3.14.9", "available": "3.15.0"}]}))
    monkeypatch.setattr(updater, "_uv_releases", lambda: (_ for _ in ()).throw(OSError("no network")))
    st["settled"] = st["latest"] = [("a", "1.1", [("a11", OLD)])]
    assert u.apply(restart=False)["result"] == "updated"
    assert not (proj / "runtime.lock").exists() and "1.1" in (proj / "uv.lock").read_text()
    assert status(u)["held"][0]["available"] == "3.15.0"  # what the last update knew


def test_a_run_that_did_not_look_keeps_what_was_held(runtime, monkeypatch):
    u, _, _ = runtime
    held = [{"what": "runtime", "name": "Python", "current": "3.14.9", "available": "3.15.0"}]
    (u.log_dir / "update-status.json").write_text(json.dumps({"held": held}))
    monkeypatch.setattr(u, "selftest", lambda: (_ for _ in ()).throw(updater.StepFailed("backend down")))
    assert u.apply(restart=True)["result"] == "skipped" and status(u)["held"] == held


def test_old_pythons_go_only_after_a_successful_update(runtime, monkeypatch):
    u, proj, state = runtime
    for v in ("3.12.16", "3.14.9", "3.14.10"):
        (proj / ".python" / f"cpython-{v}-macos-aarch64-none" / "bin").mkdir(parents=True)
        (proj / ".python" / f"cpython-{v}-macos-aarch64-none" / "bin" / "python3").write_text("")
    env = proj / ".venv" / "bin"
    env.mkdir(parents=True)
    (env / "python").symlink_to(proj / ".python" / "cpython-3.14.9-macos-aarch64-none" / "bin" / "python3")
    (proj / ".venv" / "package").write_text("before")
    real = u.run

    def run(*cmd, **k):
        if "sync" in cmd:
            (proj / ".venv" / "package").write_text("after")
            (env / "python").unlink()
            (env / "python").symlink_to(proj / ".python" / "cpython-3.14.10-macos-aarch64-none" / "bin" / "python3")
        return real(*cmd, **k)
    monkeypatch.setattr(u, "run", run)
    def removed():
        return [c[-1] for c in state["calls"] if "uninstall" in c]
    state["on"]["pytest"] = updater.StepFailed("tests failed")
    assert u.apply(restart=False)["result"] == "rolled-back" and removed() == []
    # the copy made before the update is back: nothing was installed a second time
    assert (proj / ".venv" / "package").read_text() == "before" and sum("sync" in c for c in state["calls"]) == 1
    assert not (proj / ".previous").exists() and not (proj / ".previous.new").exists()
    state["on"].clear()
    assert u.apply(restart=False)["result"] == "updated"
    assert removed() == ["3.12.16"]  # the previous one stays, to go back to
    assert (proj / ".previous" / "venv" / "package").read_text() == "before"
    assert "python=3.14.9" in (proj / ".previous" / "runtime.lock").read_text()
    assert not (u.log_dir / "update-backup").exists()

def test_the_scripts_follow_runtime_lock(tmp_path):
    import shutil
    import subprocess
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "scripts").mkdir()
    for f in ("common.sh", "uv-requirements.txt"):
        shutil.copy2(root / "scripts" / f, tmp_path / "scripts" / f)
    (tmp_path / "pyproject.toml").write_text('requires-python = "==3.14.*"  # why\n')

    def ask(lock):
        (tmp_path / "runtime.lock").write_text(lock)
        env = {k: v for k, v in os.environ.items() if k != "UV_PYTHON"}
        out = subprocess.run(["/bin/bash", "-euo", "pipefail", "-c",
                              f"source '{tmp_path}/scripts/common.sh'; echo \"$UV_VERSION ${{UV_PYTHON:-none}}\"; uv_requirements"],
                             capture_output=True, text=True, check=True, env=env).stdout.splitlines()
        return out[0], out[-1]
    built_in = ask("")[0].split()[0]
    assert ask("")[0] == f"{built_in} none"
    assert ask(f"uv=99.1.0\nuv-hash={H1}\nuv-hash={H2}\npython=3.14.11\n") == (
        "99.1.0 3.14.11", f"uv==99.1.0 --hash={H1} --hash={H2}")
    assert ask("uv=99.1.0\npython=3.13.2\n")[0] == f"{built_in} none"  # no hashes; another minor version
    assert ask(f"uv=0.1.0\nuv-hash={H1}\n")[0] == f"{built_in} none"  # never older than the project's own


def test_a_failed_step_says_why_in_one_line():
    failed = updater.StepFailed
    assert failed("uv lock --quiet failed:\nerror: No solution found\n  cause: Because mlx has no wheels\n\nhint: x").reason() \
        == "No solution found Because mlx has no wheels"
    assert failed("uv lock failed:\nno network").reason() == "no network"
    assert failed("python -m pytest failed:\nE  boom\nFAILED tests/test_a.py::test_b - Asserti...\n1 failed, 3 passed").reason() \
        == "the test tests/test_a.py::test_b failed"
    assert failed("python -m x selftest failed:\nok   health: ok\nFAIL speech en: HTTP 400\nself-test FAILED").reason() \
        == "self-test: speech en: HTTP 400"
    assert failed("uv lock failed:\n").reason() == "uv lock failed:"
    assert failed("does not install").reason() == "does not install"
    assert failed("").reason() == "StepFailed"


def test_only_the_standard_python_is_resolved():
    """A package without builds for PyPy would stop every update of uv.lock, and so of the server."""
    import tomllib
    environments = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())["tool"]["uv"]["environments"]
    assert environments and all("platform_python_implementation == 'CPython'" in e for e in environments)
