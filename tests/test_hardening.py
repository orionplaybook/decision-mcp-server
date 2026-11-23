"""Fixes from review: error mapping, timeouts, token store, private files, Host checks, plists."""

import asyncio
import json
import os
import plistlib
import stat
import threading
from pathlib import Path

import httpx
import pytest

from decisionserver import updater
from decisionserver.backend import Backend, BackendError
from decisionserver.files import ensure_private_dir, write_private
from decisionserver.tokens import TokenStore

CHOICE = {"route": {"type": "choice", "instructions": "Route it", "criteria": {"billing": "money", "technical": "bugs"}}}


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("body", ["404 page not found", '{"detail": "Not Found"}'])
def test_plain_404_is_a_missing_endpoint_not_a_missing_model(cfg, body):
    b = Backend(cfg.backend, transport=httpx.MockTransport(lambda r: httpx.Response(404, text=body)))
    with pytest.raises(BackendError) as e:
        run(b.decide("x", CHOICE))
    assert e.value.code == "endpoint_not_found"


@pytest.mark.parametrize("text", ['model "chat" not found, try pulling it first', "Model chat not found"])
def test_missing_model_phrasings(cfg, text):
    b = Backend(cfg.backend, transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"error": text})))
    with pytest.raises(BackendError) as e:
        run(b.decide("x", CHOICE, model="chat"))
    assert e.value.code == "model_not_found"


def test_load_timeout_only_until_the_model_has_answered(cfg, fake_backend):
    cfg.backend.timeout_s, cfg.backend.load_timeout_s = 7, 300
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        return fake_backend(request)

    b = Backend(cfg.backend, transport=httpx.MockTransport(handler))
    run(b.decide("x", CHOICE))
    run(b.decide("x", CHOICE))
    assert [t for t in seen] == [300, 7]


def test_unreadable_key_file_is_a_backend_auth_error(cfg, fake_backend):
    cfg.backend.api_key_file.unlink()
    cfg.backend.api_key_file.mkdir()  # reading a folder fails with an OSError
    b = Backend(cfg.backend, transport=httpx.MockTransport(fake_backend))
    with pytest.raises(BackendError) as e:
        run(b.decide("x", CHOICE))
    assert e.value.code == "backend_auth" and str(cfg.backend.api_key_file) in e.value.message
    assert run(b.probe())["error"] == "backend_auth"
    assert cfg.backend.key_status().startswith("unreadable")


@pytest.mark.parametrize("content", ["{not json", '{"tokens": [{"name": 1}]}', "[]"])
def test_corrupt_token_store_refuses_everything_without_crashing(tmp_path, content, caplog):
    store = TokenStore(tmp_path / "tokens.json")
    good = store.add("a")
    store.path.write_text(content)
    assert store.consumer(good) is None
    assert store.consumer(good) is None
    assert sum("token store" in r.getMessage() for r in caplog.records) == 1  # logged once, not per request
    with pytest.raises(ValueError):
        store.add("b")


def test_concurrent_token_adds_keep_every_token(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    tokens = {}

    def add(i):
        tokens[i] = TokenStore(store.path).add(f"c{i}")

    threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(store.consumer(tok) == f"c{i}" for i, tok in tokens.items())


def test_write_private_replaces_symlinks_and_loose_modes(tmp_path):
    target = tmp_path / "elsewhere.txt"
    target.write_text("untouched")
    link = tmp_path / "secret.key"
    link.symlink_to(target)
    write_private(link, "s3cret\n")
    assert target.read_text() == "untouched" and not link.is_symlink()
    assert link.read_text() == "s3cret\n" and stat.S_IMODE(link.stat().st_mode) == 0o600
    loose = tmp_path / "loose.key"
    loose.write_text("old")
    os.chmod(loose, 0o644)
    write_private(loose, "new")
    assert stat.S_IMODE(loose.stat().st_mode) == 0o600


def test_only_created_folders_are_made_private(tmp_path):
    os.chmod(tmp_path, 0o755)
    ensure_private_dir(tmp_path / "a" / "b")
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "a").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "a" / "b").stat().st_mode) == 0o700


@pytest.mark.parametrize("path", ["/health", "/mcp"])
def test_foreign_host_header_is_refused_on_every_path(server, path):
    base, token = server
    r = httpx.request("GET" if path == "/health" else "POST", base + path,
                      headers={"Host": "attacker.example:8110", "Authorization": f"Bearer {token}"})
    assert r.status_code == 421


def test_allowed_host_names_with_any_port(server):
    base, _ = server
    for host in ("localhost:8110", "127.0.0.1", "[::1]:9", "host.docker.internal:8110"):
        assert httpx.get(base + "/health", headers={"Host": host}).status_code == 200, host


def test_update_plist_escapes_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "u.plist")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: None)
    updater.enable_schedule("sun", "03:00", 7, tmp_path / "R&D <logs>")
    p = plistlib.loads((tmp_path / "u.plist").read_bytes())
    assert p["StandardOutPath"].endswith("R&D <logs>/update-launchd.log")
    assert p["StartCalendarInterval"] == {"Weekday": 0, "Hour": 3, "Minute": 0}


@pytest.mark.parametrize("at", ["25:00", "3", "ab:cd"])
def test_update_schedule_rejects_bad_times(tmp_path, monkeypatch, at):
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "u.plist")
    with pytest.raises(ValueError):
        updater.enable_schedule("sun", at, 7, tmp_path)


def test_decide_reports_unreadable_state_file_without_traceback(tmp_path, capsys, endpoint):
    from decisionserver import cli
    from decisionserver.mcpclient import write_client_config
    conf = tmp_path / "c.toml"
    write_client_config(conf, endpoint.url, endpoint.token)
    assert cli.main(["noul", "--client-config", str(conf), "--state-file", str(tmp_path), "-i", "x"]) == 1
    assert "decide:" in capsys.readouterr().err


def test_decidectl_reports_a_corrupt_token_store_in_one_line(cfg, capsys):
    from decisionserver import ctl
    cfg.server.tokens_file.write_text("{oops")
    assert ctl.main(["tokens", "revoke", "x", "--config", str(cfg.base)]) == 1
    assert "cannot read the token store" in capsys.readouterr().err


def test_update_plist_carries_the_chosen_config(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path / "u.plist")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: None)
    monkeypatch.delenv("DECISION_MCP_CONFIG", raising=False)
    updater.enable_schedule("sun", "03:00", 7, tmp_path)
    assert "DECISION_MCP_CONFIG" not in plistlib.loads((tmp_path / "u.plist").read_bytes())["EnvironmentVariables"]
    (tmp_path / "other.toml").write_text("")
    monkeypatch.chdir(tmp_path)
    updater.enable_schedule("sun", "03:00", 7, tmp_path, "other.toml")
    env = plistlib.loads((tmp_path / "u.plist").read_bytes())["EnvironmentVariables"]
    assert env["DECISION_MCP_CONFIG"] == str((tmp_path / "other.toml").resolve())












# --- options before or after the command; the chosen config reaches the scripts -------------

@pytest.mark.parametrize("argv", [["--config", "x.toml", "status"], ["status", "--config", "x.toml"],
                                  ["--config", "x.toml", "tokens", "list"]])
def test_decidectl_config_before_or_after_the_command(argv):
    from decisionserver import ctl
    assert ctl.build_parser().parse_args(argv).config == "x.toml"


def test_decide_shared_options_before_the_command_are_kept():
    from decisionserver import cli
    a = cli.build_parser().parse_args(["--client-config", "/c.toml", "--timeout", "5", "--json", "models"])
    assert (a.client_config, a.timeout, a.json) == ("/c.toml", 5.0, True)
    b = cli.build_parser().parse_args(["models"])
    assert (b.client_config, b.timeout, b.json, b.url, b.config) == (None, 120, False, None, None)


def test_decidectl_hands_the_config_to_scripts(tmp_path, monkeypatch):
    from decisionserver import ctl
    seen = {}
    monkeypatch.setattr(ctl.subprocess, "call", lambda cmd, **k: seen.update(
        cmd=cmd, env=os.environ.get("DECISION_MCP_CONFIG")) or 0)
    monkeypatch.delenv("DECISION_MCP_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    assert ctl.main(["restart", "--config", "other.toml"]) == 0
    assert seen["env"] == str(tmp_path.resolve() / "other.toml")
    assert seen["cmd"][-2:] == [str(ctl.SCRIPTS / "decision-server.sh"), "restart"]


def test_scripts_take_the_log_dir_from_the_config(tmp_path):
    import subprocess
    from decisionserver.config import PROJECT_DIR
    cfg = tmp_path / "base.toml"
    cfg.write_text((PROJECT_DIR / "config.toml").read_text().replace(
        'log_dir = "~/Library/Logs/decision-mcp-server"', f'log_dir = "{tmp_path}/logs"'))
    assert f'{tmp_path}/logs' in cfg.read_text()
    out = subprocess.run(["/bin/bash", "-c", f"source '{PROJECT_DIR}/scripts/common.sh'; echo \"$LOG_DIR\""],
                         capture_output=True, text=True, env={**os.environ, "DECISION_MCP_CONFIG": str(cfg)})
    assert out.stdout.strip() == f"{tmp_path}/logs"





def test_a_release_is_as_young_as_its_newest_file(monkeypatch):
    import io
    body = json.dumps({"urls": [{"upload_time_iso_8601": "2020-01-01T00:00:00.000000Z"},       # old sdist
                                {"upload_time_iso_8601": "2026-11-23T08:00:00.000000Z"}]})     # wheel added today
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(body.encode()))
    assert updater._pypi_release_date("x", "1.0").isoformat().startswith("2026-11-23T08:00")


# --- loopback means a loopback address; cooling-off is never negative; config resolved once ---

@pytest.mark.parametrize("host,ok", [("127.0.0.1", True), ("127.8.9.10", True), ("::1", True), ("[::1]", True),
                                     ("localhost", True), ("LOCALHOST", True), ("127.service.local", False),
                                     ("127.0.0.1.example.net", False), ("0.0.0.0", False), ("203.0.113.5", False),
                                     ("localhost.example.net", False), ("", False)])
def test_is_loopback_takes_addresses_not_prefixes(host, ok):
    from decisionserver.config import is_loopback
    assert is_loopback(host) is ok


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "-0.5", "abc"])
def test_cooldown_days_must_be_zero_or_more(value, capsys):
    from decisionserver import ctl
    for cmd in (["update", "--check"], ["autoupdate", "enable"]):
        with pytest.raises(SystemExit):
            ctl.build_parser().parse_args([*cmd, "--cooldown-days", value])
    assert ctl.build_parser().parse_args(["update", "--cooldown-days", "0"]).cooldown_days == 0


def test_updater_and_schedule_refuse_a_negative_cooldown(tmp_path):
    with pytest.raises(ValueError):
        updater.Updater(cooldown_days=-1)
    with pytest.raises(ValueError):
        updater.enable_schedule("sun", "03:00", float("nan"), tmp_path)


def test_updater_resolves_a_relative_config(tmp_path, monkeypatch):
    from decisionserver.config import PROJECT_DIR
    cfg = tmp_path / "base.toml"
    cfg.write_text((PROJECT_DIR / "config.toml").read_text().replace(
        'log_dir = "~/Library/Logs/decision-mcp-server"', f'log_dir = "{tmp_path}/logs"'))
    monkeypatch.chdir(tmp_path)
    u = updater.Updater("base.toml")
    assert u.config == str(cfg.resolve())






def test_artifacts_in_reads_the_real_lock():
    from decisionserver.config import PROJECT_DIR
    if not (PROJECT_DIR / "uv.lock").exists():
        pytest.skip("uv.lock is created by scripts/install.sh")
    files = updater._artifacts_in(PROJECT_DIR / "uv.lock")
    assert files and all(h.startswith("sha256:") for fs in files.values() for h, _ in fs)
    assert any(t is not None for fs in files.values() for _, t in fs)
