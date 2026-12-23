"""CLI, decidectl and script fixes from the independent review."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from decisionserver import cli, ctl
from decisionserver.config import PROJECT_DIR, load_config
from decisionserver.mcpclient import mcp_url, read_client_config


@pytest.mark.parametrize("argv,script_args", [
    (["uninstall", "--purge"], ["--purge"]),
    (["install", "--no-start"], ["--no-start"]),
    (["install", "--cooldown-days", "3", "--no-start"], ["--cooldown-days", "3", "--no-start"]),
])
def test_script_commands_pass_their_options_in_order(monkeypatch, argv, script_args):
    seen = {}
    monkeypatch.setattr(ctl.subprocess, "call", lambda cmd, **k: seen.update(cmd=cmd) or 0)
    assert ctl.main(argv) == 0
    assert seen["cmd"][2:] == script_args


def test_logs_becomes_its_script_so_stopping_it_leaves_nothing(monkeypatch):
    seen = {}
    monkeypatch.setattr(ctl.os, "execv", lambda path, cmd: seen.update(cmd=cmd))
    monkeypatch.setattr(ctl.subprocess, "call", lambda cmd, **k: 0)
    assert ctl.main(["logs", "100"]) == 0
    assert seen["cmd"][0] == "/bin/bash" and seen["cmd"][2:] == ["logs", "100"]


def test_other_commands_still_refuse_unknown_options(capsys):
    with pytest.raises(SystemExit):
        ctl.main(["status", "--purge"])


def test_decide_reports_a_broken_server_config_instead_of_using_defaults(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "typo.toml"), "tools"]) == 1
    assert "typo.toml" in capsys.readouterr().err
    bad = tmp_path / "bad.toml"
    bad.write_text("[server]\nport = \"8110\"\n")
    assert cli.main(["--config", str(bad), "tools"]) == 1
    assert "port must be int" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://127.0.0.1:8110", "http://127.0.0.1:8110/", "http://127.0.0.1:8110/mcp",
                                 " http://127.0.0.1:8110/mcp/ "])
def test_one_url_rule_for_decide_and_selftest(url):
    assert mcp_url(url) == "http://127.0.0.1:8110/mcp"


def test_save_client_follows_decide_client_config_rule(cfg, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "client.toml"
    monkeypatch.setenv("DECISION_CLIENT_CONFIG", str(target))
    assert ctl.main(["tokens", "add", "cli", "--save-client", "--config", str(cfg.base)]) == 0
    assert read_client_config(target)["url"].endswith("/mcp")
    other = tmp_path / "flag.toml"
    assert ctl.main(["tokens", "add", "cli2", "--save-client", "--client-config", str(other),
                     "--config", str(cfg.base)]) == 0
    assert read_client_config(other)["token"].startswith("dm-")


def test_relative_env_config_is_made_absolute_for_child_processes(cfg, monkeypatch):
    monkeypatch.chdir(cfg.base.parent)
    monkeypatch.setenv("DECISION_MCP_CONFIG", cfg.base.name)
    monkeypatch.setattr(ctl.subprocess, "call", lambda cmd, **k: 0)
    assert ctl.main(["restart"]) == 0
    assert os.environ["DECISION_MCP_CONFIG"] == str(cfg.base)


def test_ctrl_c_is_not_a_traceback(monkeypatch):
    def interrupted(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(ctl.subprocess, "call", interrupted)
    assert ctl.main(["restart"]) == 130


def test_launchers_do_not_import_from_the_current_folder(tmp_path):
    (tmp_path / "tomllib.py").write_text("raise SystemExit('SHADOWED')\n")
    out = subprocess.run([str(PROJECT_DIR / "decidectl"), "--help"], cwd=tmp_path, capture_output=True, text=True)
    assert out.returncode == 0 and "SHADOWED" not in out.stdout + out.stderr


def test_check_repo_sees_files_with_non_ascii_names(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "Gérard.key").write_text("x\n")
    out = subprocess.run(["/bin/bash", str(PROJECT_DIR / "scripts" / "check-repo.sh"), str(tmp_path)],
                         capture_output=True, text=True)
    assert out.returncode == 1 and "Gérard.key" in out.stdout


def test_uninstall_refuses_an_unknown_option(tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_DIR / "scripts", proj / "scripts")
    env = {**os.environ, "DECISION_MCP_LABEL": "test.never-installed.decision", "HOME": str(tmp_path)}
    out = subprocess.run(["/bin/bash", str(proj / "scripts" / "uninstall.sh"), "--purg"],
                         capture_output=True, text=True, env=env)
    assert out.returncode != 0 and "unknown option: --purg" in out.stderr
    assert "removed the launchd agents" not in out.stdout


def test_install_creates_the_client_token_once(tmp_path):
    """The real install.sh on a copy, with a stand-in uv and without starting anything."""
    proj, home = tmp_path / "proj", tmp_path / "home"
    for d in ("scripts", "src"):
        shutil.copytree(PROJECT_DIR / d, proj / d, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(PROJECT_DIR / "config.toml", proj)
    shutil.copy(PROJECT_DIR / "pyproject.toml", proj)
    (proj / "uv.lock").write_text("")
    (proj / ".venv" / "bin").mkdir(parents=True)
    home.mkdir()
    for path, line in ((proj / ".venv/bin/python", f'exec "{sys.executable}" "$@"'),
                       (proj / ".venv/bin/decision-mcp-server", "exit 0"), (tmp_path / "uv", "exit 0")):
        path.write_text(f"#!/bin/sh\n{line}\n")
        path.chmod(0o755)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "DECISION_MCP_UV": str(tmp_path / "uv"),
           "DECISION_MCP_LABEL": "test.never-installed.decision"}

    def install(**extra):
        return subprocess.run(["/bin/bash", str(proj / "scripts" / "install.sh"), "--no-start"],
                              capture_output=True, text=True, env=env | extra)
    folder = home / ".config" / "decision-mcp-server"
    out = install()
    assert out.returncode == 0, out.stderr
    token = read_client_config(folder / "client.toml")["token"]
    assert token.startswith("dm-") and token not in out.stdout + out.stderr
    assert "--save-client" not in out.stdout
    before = {p.name: p.read_text() for p in folder.iterdir()}
    assert install().returncode == 0
    assert before == {p.name: p.read_text() for p in folder.iterdir()}
    # the same file as the self-test's rule, and a failure stops the install with one line
    other = tmp_path / "other" / "client.toml"
    assert install(DECISION_CLIENT_CONFIG=str(other)).returncode == 0 and other.exists()
    bad = install(DECISION_CLIENT_CONFIG=str(tmp_path / "uv" / "client.toml"))
    assert bad.returncode != 0 and "error: could not create the client token" in bad.stderr
    assert "Traceback" not in bad.stderr


class FakeClaude:
    def __init__(self, registered: bool, add_ok: bool = True):
        self.registered, self.add_ok, self.calls = registered, add_ok, []

    def __call__(self, cmd, **k):
        self.calls.append(cmd[1:3])
        rc = 0
        if cmd[2] == "get":
            rc = 0 if self.registered else 1
        elif cmd[2] == "remove":
            self.registered = getattr(self, "still_there_after_remove", False)
        elif cmd[2] == "add":
            rc = 0 if self.add_ok else 1
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="" if rc == 0 else "boom")


def test_connect_never_drops_an_existing_registration_unasked(cfg, monkeypatch, capsys):
    fake = FakeClaude(registered=True)
    monkeypatch.setattr(ctl.shutil, "which", lambda n: "/x/claude")
    monkeypatch.setattr(ctl.subprocess, "run", fake)
    assert ctl.main(["connect", "claude-code", "--config", str(cfg.base)]) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert ["mcp", "remove"] not in fake.calls


def test_connect_failure_says_what_is_left(cfg, monkeypatch, capsys):
    fake = FakeClaude(registered=True, add_ok=False)
    monkeypatch.setattr(ctl.shutil, "which", lambda n: "/x/claude")
    monkeypatch.setattr(ctl.subprocess, "run", fake)
    assert ctl.main(["connect", "claude-code", "--replace-token", "--config", str(cfg.base)]) == 1
    assert "has no 'decision' server now" in capsys.readouterr().err


def test_connect_stops_when_another_scope_keeps_the_server(cfg, monkeypatch, capsys):
    fake = FakeClaude(registered=True)
    fake.still_there_after_remove = True  # e.g. a local- or project-scope entry
    monkeypatch.setattr(ctl.shutil, "which", lambda n: "/x/claude")
    monkeypatch.setattr(ctl.subprocess, "run", fake)
    store_before = (cfg.server.tokens_file.read_text() if cfg.server.tokens_file.exists() else None)
    assert ctl.main(["connect", "claude-code", "--replace-token", "--config", str(cfg.base)]) == 1
    assert "local or project scope" in capsys.readouterr().err
    assert ["mcp", "add"] not in fake.calls
    assert (cfg.server.tokens_file.read_text() if cfg.server.tokens_file.exists() else None) == store_before


def test_backend_key_never_overwrites_a_key_written_meanwhile(cfg, monkeypatch, capsys):
    import io
    cfg.backend.api_key_file.unlink()

    class Racing(io.StringIO):
        def read(self, *a):
            cfg.backend.api_key_file.write_text("key-from-another-terminal\n")
            return "my-key\n"
    monkeypatch.setattr("sys.stdin", Racing())
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 1
    assert cfg.backend.api_key_file.read_text() == "key-from-another-terminal\n"
    assert "appeared while" in capsys.readouterr().err


@pytest.mark.parametrize("response", [{"answers": ["x"]}, {"answers": "s"}, {"route": 3}, None, []])
def test_top_choice_never_raises(response):
    assert ctl.top_choice(response, "route") == (None, None)


def test_selftest_config_errors_are_one_line(tmp_path, capsys):
    bad = tmp_path / "client.toml"
    bad.write_text("this is = not toml [")
    assert ctl.main(["selftest", "--client-config", str(bad)]) == 1
    assert "Traceback" not in capsys.readouterr().err


def test_abbreviated_options_are_refused():
    with pytest.raises(SystemExit):
        ctl.main(["--conf", "x.toml", "status"])


@pytest.mark.parametrize("cmd", [["stop", "--purge"], ["restart", "--no-start"], ["logs", "abc"]])
def test_service_script_refuses_stray_options(tmp_path, cmd):
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_DIR / "scripts", proj / "scripts")
    env = {**os.environ, "DECISION_MCP_LABEL": "test.never-installed.decision", "HOME": str(tmp_path)}
    out = subprocess.run(["/bin/bash", str(proj / "scripts" / "decision-server.sh"), *cmd],
                         capture_output=True, text=True, env=env)
    assert out.returncode != 0 and ("takes no options" in out.stderr or "usage" in out.stderr)


def test_check_repo_sees_names_with_quotes_and_backslashes(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / 'a"b.key').write_text("x\n")
    out = subprocess.run(["/bin/bash", str(PROJECT_DIR / "scripts" / "check-repo.sh"), str(tmp_path)],
                         capture_output=True, text=True)
    assert out.returncode == 1 and 'a"b.key' in out.stdout


def _plist_home(tmp_path, config: Path) -> dict:
    """A HOME whose installed service plist names `config` (fake label, never loaded)."""
    import plistlib
    label = "test.never-installed.decision"
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{label}.plist").write_bytes(plistlib.dumps(
        {"Label": label, "EnvironmentVariables": {"DECISION_MCP_CONFIG": str(config)}}))
    return {**os.environ, "HOME": str(tmp_path), "DECISION_MCP_LABEL": label}


def test_uninstall_purge_deletes_the_installed_services_token_store(tmp_path):
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "tokens.json").write_text('{"tokens": []}')
    (custom / "base.toml").write_text(f'[server]\ntokens_file = "{custom}/tokens.json"\n'
                                      f'log_dir = "{tmp_path}/logs/decision-mcp-server"\n')
    default_store = tmp_path / ".config" / "decision-mcp-server" / "tokens.json"
    default_store.parent.mkdir(parents=True)
    default_store.write_text('{"tokens": []}')
    proj = tmp_path / "proj"
    shutil.copytree(PROJECT_DIR / "scripts", proj / "scripts")
    shutil.copytree(PROJECT_DIR / "src", proj / "src")
    shutil.copy(PROJECT_DIR / "config.toml", proj / "config.toml")
    (proj / ".venv" / "bin").mkdir(parents=True)
    (proj / ".venv" / "bin" / "python").symlink_to(PROJECT_DIR / ".venv" / "bin" / "python")
    env = _plist_home(tmp_path, custom / "base.toml")
    out = subprocess.run(["/bin/bash", str(proj / "scripts" / "uninstall.sh"), "--purge"],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    assert not (custom / "tokens.json").exists() and default_store.exists()


def test_check_repo_sees_a_name_with_a_newline(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "note\nwith newline.txt").write_text('x = "sk-' + "a" * 30 + '"\n')
    out = subprocess.run(["/bin/bash", str(PROJECT_DIR / "scripts" / "check-repo.sh"), str(tmp_path)],
                         capture_output=True, text=True)
    assert out.returncode == 1 and "note\\nwith newline.txt" in out.stdout
