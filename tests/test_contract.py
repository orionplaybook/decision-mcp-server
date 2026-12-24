"""decidectl's side of the Orion Playbook tool contract, version 1: the manifest, --help, and the --json
forms of version, status, config, tokens and models list. Every test runs against the temp config
of the `cfg` fixture and a mocked backend; nothing real is read or written."""

import dataclasses
import io
import json
import subprocess
import time

import httpx
import pytest

from decisionserver import __version__, ctl
from decisionserver.backend import Backend
from decisionserver.config import PROJECT_DIR

REAL_LAUNCHD, REAL_QUICK_RUN = ctl._launchd, ctl._quick_run  # before any fixture replaces them
STATUS_KEYS = {"setup_needed", "installed", "running", "url", "service", "version", "memory_gb", "loaded_models", "processes",
               "message", "details", "runs_on"}
MODEL_KEYS = {"name", "kind", "repo", "revision", "default", "loaded", "size_gb", "memory_gb", "aliases",
              "description", "licence", "removable", "can_default", "used_by", "default_for", "details", "context_length", "busy", "last_used"}


def run_json(capsys, *argv) -> tuple[int, dict]:
    rc = ctl.main(list(argv))
    out = capsys.readouterr().out
    return rc, json.loads(out)  # one object and nothing else, or this fails


@pytest.fixture
def backend_with(monkeypatch, cfg):
    """Replace the quick backend client of decidectl with a mock answering `handler`."""
    def use(handler):
        monkeypatch.setattr(ctl, "_quick_backend", lambda c: Backend(c.backend, transport=httpx.MockTransport(handler)))
    return use


@pytest.fixture(autouse=True)
def _no_launchctl(monkeypatch):
    """No test asks the real launchd, lsof or ps: the agent is not loaded and every lookup fails
    unless a test fakes it."""
    monkeypatch.setattr(ctl, "_launchd", lambda: ("not_loaded", None))
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: None)
    monkeypatch.setattr(ctl, "_ollama_get", lambda url, path, deadline: None)


def test_manifest_matches_decidectl():
    m = json.loads((PROJECT_DIR / "orion-tool.json").read_text())
    assert m["contract"] == ctl.CONTRACT and m["id"] == ctl.TOOL_ID and m["kind"] == "server"
    assert (PROJECT_DIR / m["ctl"]).is_file() and m["ctl"] == "decidectl"
    assert (PROJECT_DIR / m["install"]["script"]).is_file()
    assert m["install"]["installed_when"] == ".venv/bin/python"  # what decidectl itself needs
    assert m["mcp"]["path"] == "/mcp"
    assert {"status", "config", "tokens", "models"} <= set(m["features"]) and {"models.discover", "models.add", "models.remove", "models.load", "models.unload", "models.default"} <= set(m["features"])
    assert set(m) <= {"contract", "id", "name", "summary", "kind", "repository", "ctl", "install", "features",
                      "mcp", "requires", "memory_gb", "actions"}


def test_version_json(capsys):
    rc, out = run_json(capsys, "version", "--json")
    assert rc == 0 and out == {"tool": "decision", "version": __version__, "contract": 1}


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_names_every_command_and_runs_nothing(flag, capsys, monkeypatch):
    monkeypatch.setattr(ctl.subprocess, "call", lambda *a, **k: pytest.fail("--help ran a script"))
    with pytest.raises(SystemExit) as e:
        ctl.main([flag])
    assert e.value.code == 0
    text = capsys.readouterr().out
    for word in ("version", "status", "config", "tokens", "models", "start", "stop", "restart", "selftest",
                 "update", "autoupdate", "logs", "setup"):
        assert word in text.split() or f" {word} " in text, word


@pytest.mark.parametrize("argv", [["--help", "install"], ["-h", "install", "--no-start"],
                                  ["install", "--no-start", "--help"], ["uninstall", "-h", "--purge"],
                                  ["--help", "uninstall", "--purge"], ["upgrade", "--help"]])
def test_help_never_reaches_a_script(argv, monkeypatch, capsys):
    monkeypatch.setattr(ctl.subprocess, "call", lambda *a, **k: pytest.fail(f"{argv} ran a script"))
    with pytest.raises(SystemExit) as e:
        ctl.main(argv)
    assert e.value.code == 0


def test_status_json_running(server, cfg, capsys, monkeypatch):
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    rc, out = run_json(capsys, "status", "--json", "--config", str(cfg.base))
    assert rc == 0 and set(out) <= STATUS_KEYS
    assert out["installed"] is True and out["running"] is True and out["service"] == "loaded"
    assert out["url"] == f"http://127.0.0.1:{cfg.server.port}"
    assert out["details"]["backend"]["reachable"] is True
    assert out["message"] == "Running, decision backend reachable." and out["setup_needed"] is None
    assert out["processes"] == [{"name": "decision server", "pid": 4242, "role": "tool"}]


def test_status_json_says_when_the_key_is_refused(server, cfg, capsys, fake_backend, monkeypatch):
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    fake_backend.mode = "auth"
    rc, out = run_json(capsys, "status", "--json", "--config", str(cfg.base))
    assert rc == 0 and out["running"] is True and out["details"]["backend"]["error"] == "backend_auth"
    assert out["message"] == "Running, but its backend refused the key." and len(out["message"]) <= 45
    assert out["setup_needed"] == "The decision backend refused the API key."
    cfg.backend.api_key_file.unlink()
    monkeypatch.setattr(ctl, "_engine_processes", lambda url, deadline: [{"name": "node", "pid": 7, "role": "engine"}])
    monkeypatch.setattr(ctl, "_app_version", lambda pid: ("LM Studio", "0.4.26"))
    assert run_json(capsys, "status", "--json", "--config", str(cfg.base))[1]["setup_needed"] == "LM Studio needs an API token."


@pytest.fixture
def typed(monkeypatch):
    """Answers typed at the hidden prompt."""
    def use(*answers):
        left = list(answers)
        monkeypatch.setattr("sys.stdin", type("Tty", (), {"isatty": lambda self: True})())
        monkeypatch.setattr("getpass.getpass", lambda prompt: left.pop(0))
        return left
    return use


def test_setup_stores_a_key_only_once_the_backend_accepts_it(cfg, capsys, backend_with, fake_backend, typed):
    backend_with(fake_backend)
    file, conf = cfg.backend.api_key_file, str(cfg.base)
    file.unlink()
    typed("wrong-key", "two words", "test-backend-key")
    assert ctl.main(["setup", "--config", conf]) == 0
    out = capsys.readouterr()
    assert "needs an API key" in out.out and "It works." in out.out
    assert not any(k in out.out + out.err for k in ("wrong-key", "two words", "test-backend-key"))
    assert file.read_text() == "test-backend-key\n" and file.stat().st_mode & 0o777 == 0o600
    left = typed("never-asked")
    assert ctl.main(["setup", "--config", conf]) == 0 and left == ["never-asked"]  # a working key is not asked again
    assert "nothing to do" in capsys.readouterr().out


def test_setup_keeps_a_refused_key_aside(cfg, capsys, backend_with, fake_backend, typed):
    backend_with(fake_backend)
    file, conf = cfg.backend.api_key_file, str(cfg.base)
    file.write_text("old-key\n")
    typed("")
    assert ctl.main(["setup", "--config", conf]) == 1 and file.read_text() == "old-key\n"
    typed("a", "b", "c")
    assert ctl.main(["setup", "--config", conf]) == 1 and file.read_text() == "old-key\n"
    typed("test-backend-key")
    assert ctl.main(["setup", "--config", conf]) == 0
    assert file.read_text() == "test-backend-key\n"
    assert [p.read_text() for p in file.parent.glob("backend.key.refused-*")] == ["old-key\n"]
    out = capsys.readouterr()
    assert "old-key" not in out.out + out.err


def test_setup_asks_nothing_when_it_cannot_help(cfg, capsys, backend_with, fake_backend, typed, monkeypatch):
    backend_with(fake_backend)
    conf, left = str(cfg.base), typed("never-asked")
    fake_backend.mode = "down"
    assert ctl.main(["setup", "--config", conf]) == 1 and "start its server" in capsys.readouterr().err
    fake_backend.mode = "ok"
    cfg.backend.api_key_file.unlink()
    monkeypatch.setattr("sys.stdin", io.StringIO("piped"))  # no terminal: it never waits
    assert ctl.main(["setup", "--config", conf]) == 1 and "in Terminal" in capsys.readouterr().err
    assert left == ["never-asked"] and not cfg.backend.api_key_file.exists()


@pytest.mark.parametrize("mode, reachable", [("down", False), ("ok", True)])
def test_status_json_stopped_is_not_a_failure(cfg, capsys, backend_with, fake_backend, mode, reachable):
    fake_backend.mode = mode
    backend_with(fake_backend)
    rc, out = run_json(capsys, "status", "--json", "--config", str(cfg.base))
    assert rc == 0 and set(out) <= STATUS_KEYS
    assert out["running"] is False and out["service"] == "not_loaded" and out["message"]
    assert out["details"]["backend"]["reachable"] is reachable
    # One short line for the app's card; the backend's state is in details, not in the message.
    assert len(out["message"]) <= 45 and "decidectl start" in out["message"]
    assert "processes" not in out  # nothing runs: the field is left out


def test_status_json_broken_config_is_an_error_object(tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text("[server]\nport = 'x'\n")
    rc, out = run_json(capsys, "status", "--json", "--config", str(bad))
    assert rc == 1 and set(out) == {"error"} and out["error"]["code"] == "config_error"
    assert out["error"]["message"]


def test_config_json_never_shows_a_secret(cfg, capsys, monkeypatch):
    rc, out = run_json(capsys, "config", "--json", "--config", str(cfg.base))
    assert rc == 0 and set(out) <= {"url", "mcp_url", "files", "settings", "keys", "details"}
    assert out["mcp_url"] == out["url"] + "/mcp" and all(f.startswith("/") for f in out["files"])
    assert out["settings"]["backend"]["api_key"] == "set"
    assert out["settings"]["backend"]["default_model"] == "clef-flash"
    assert "test-backend-key" not in json.dumps(out)
    assert out["keys"] == [{"name": "Backend key", "set": True, "command": ["backend-key"],
                            "file": str(cfg.backend.api_key_file)}]
    monkeypatch.setenv("DECISION_BACKEND_API_KEY", "env-secret-value")
    rc, out = run_json(capsys, "config", "--json", "--config", str(cfg.base))
    assert out["settings"]["backend"]["api_key"] == "set" and "env-secret-value" not in json.dumps(out)
    monkeypatch.delenv("DECISION_BACKEND_API_KEY")
    cfg.backend.api_key_file.unlink()
    rc, out = run_json(capsys, "config", "--json", "--config", str(cfg.base))
    assert out["settings"]["backend"]["api_key"] == "not set"
    assert out["keys"][0]["set"] is False and "problem" not in out["keys"][0]


def test_config_json_unreadable_key_says_why_not_what(cfg, capsys):
    cfg.backend.api_key_file.write_text("two words\n")  # not a valid key: reported, never shown
    rc, out = run_json(capsys, "config", "--json", "--config", str(cfg.base))
    assert rc == 0 and out["settings"]["backend"]["api_key"] == "not set"
    assert "invalid" in out["details"]["api_key_problem"] and "two words" not in json.dumps(out)
    assert out["keys"][0]["set"] is False and out["keys"][0]["problem"].startswith("Invalid")


def test_tokens_json(cfg, capsys):
    conf = str(cfg.base)
    rc, out = run_json(capsys, "tokens", "list", "--json", "--config", conf)
    assert rc == 0 and out == {"tokens": []}
    rc, out = run_json(capsys, "tokens", "add", "orion-toolkit", "--json", "--config", conf)
    assert rc == 0 and set(out) == {"name", "token"} and out["name"] == "orion-toolkit"
    token = out["token"]
    assert token.startswith("dm-") and len(token) >= 16
    rc, out = run_json(capsys, "tokens", "list", "--json", "--config", conf)
    assert rc == 0 and [e["name"] for e in out["tokens"]] == ["orion-toolkit"]
    assert out["tokens"][0]["created"].endswith("Z") and token not in json.dumps(out)
    rc, out = run_json(capsys, "tokens", "add", "orion-toolkit", "--json", "--config", conf)
    assert rc == 1 and out["error"]["code"] == "exists"
    rc, out = run_json(capsys, "tokens", "add", "Bad Name", "--json", "--config", conf)
    assert rc == 1 and out["error"]["code"] == "invalid_name"
    rc, out = run_json(capsys, "tokens", "add", "other", "--json", "--save-client", "--config", conf)
    assert rc == 1 and out["error"]["code"] == "usage"
    assert [e["name"] for e in json.loads(cfg.server.tokens_file.read_text())["tokens"]] == ["orion-toolkit"]


def test_models_list_json_with_backend(cfg, capsys, backend_with):
    def handler(request):
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [
            {"id": "clef-flash", "state": "loaded"},
            {"id": "other-decider", "type": "decision", "state": "not-loaded"},
            {"id": "chat-model", "type": "llm"}, {"id": "plain"}, {"object": "model"}]})
    backend_with(handler)
    rc, out = run_json(capsys, "models", "list", "--json", "--config", str(cfg.base))
    assert rc == 0 and all(set(m) <= MODEL_KEYS for m in out["models"])
    got = {m["name"]: (m["kind"], m["default"], m["loaded"]) for m in out["models"]}
    assert got == {"clef-flash": ("decision", True, True), "other-decider": ("decision", False, False),
                   "chat-model": ("llm", False, None), "plain": ("llm", False, None)}


@pytest.mark.parametrize("mode", ["down", "slow", "auth"])
def test_models_list_json_without_backend_still_lists_the_default(cfg, capsys, backend_with, fake_backend, mode):
    fake_backend.mode = mode
    backend_with(fake_backend)
    rc = ctl.main(["models", "list", "--json", "--config", str(cfg.base)])
    captured = capsys.readouterr()
    assert rc == 0 and json.loads(captured.out) == {"models": [
        {"name": "clef-flash", "kind": "decision", "default": True, "loaded": None, "removable": False, "can_default": [],
         "used_by": ["decide", "decide_choice", "decide_score", "decide_noul"],
         "default_for": ["decide", "decide_choice", "decide_score", "decide_noul"],
         "description": "The decision model set in this server's settings."}], "unused": [],
        "figures": [{"label": "Model", "value": "Unknown",
                     "help": "Could not ask the LLM engine whether clef-flash is in memory."}]}
    assert "not listed" in captured.err


def test_plain_forms_exit_zero_when_stopped(cfg, capsys, backend_with, fake_backend):
    fake_backend.mode = "down"
    backend_with(fake_backend)
    conf = str(cfg.base)
    assert ctl.main(["version", "--config", conf]) == 0
    assert "Orion Playbook tool contract 1" in capsys.readouterr().out
    assert ctl.main(["models", "list", "--config", conf]) == 0
    assert "clef-flash" in capsys.readouterr().out
    assert ctl.main(["config", "--config", conf]) == 0
    assert "backend key:  set" in capsys.readouterr().out
    assert ctl.main(["tokens", "list", "--config", conf]) == 0
    assert "no tokens yet" in capsys.readouterr().out


# --- processes (spec 0008): launchctl, the health route and the port lookup are all faked ---

HEALTHY = {"status": "ok", "version": "9.9.9", "default_model": "clef-flash",
           "backend": {"reachable": True, "authorized": True, "error": None}}
PS_TABLE = ("    1     0 /sbin/launchd\n"
            "  500     1 /Applications/LM Studio.app/Contents/MacOS/LM Studio\n"
            "  501   500 /opt/lmstudio/.internal/utils/node\n"
            "  502   501 /opt/lmstudio/.internal/utils/node\n"
            "  503   500 /Applications/LM Studio.app/Contents/Frameworks/LM Studio Helper (GPU).app/Contents/MacOS/LM Studio Helper (GPU)\n"
            "  600     1 /usr/bin/unrelated\n"
            " 4242     1 /some/venv/bin/python\n")


def with_backend_url(cfg, url):
    return dataclasses.replace(cfg, backend=dataclasses.replace(cfg.backend, url=url))


@pytest.fixture
def lookups(monkeypatch):
    """Fake lsof and ps: `answers` maps the command name to its stdout (None: it fails)."""
    calls: list[list[str]] = []
    answers = {"lsof": "500\n", "ps": PS_TABLE}

    def fake(argv, deadline):
        calls.append(argv)
        return answers[argv[0]]
    monkeypatch.setattr(ctl, "_quick_run", fake)
    return calls, answers


class Ran:
    def __init__(self, returncode=0, stdout=""):
        self.returncode, self.stdout = returncode, stdout


@pytest.mark.parametrize("result, expected", [
    (Ran(0, "gui/501/x = {\n\tactive count = 1\n\tstate = running\n\tpid = 4242\n\tendpoints = {\n\t\tpid = 9\n\t}\n}\n"),
     ("loaded", 4242)),
    (Ran(0, "gui/501/x = {\n\tstate = not running\n}\n"), ("loaded", None)),  # loaded, no pid: left out
    (Ran(113, ""), ("not_loaded", None)),
    (OSError("no launchctl"), ("unknown", None)),
    (subprocess.TimeoutExpired("launchctl", 3), ("unknown", None)),
])
def test_launchd_reads_the_pid_line(monkeypatch, result, expected):
    def run(argv, **kw):
        assert argv[:2] == ["launchctl", "print"]
        if isinstance(result, BaseException):
            raise result
        return result
    monkeypatch.setattr(ctl.subprocess, "run", run)
    assert REAL_LAUNCHD() == expected


def test_status_json_running_lists_the_server(cfg, monkeypatch):
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    monkeypatch.setattr(ctl, "_health", lambda url: HEALTHY)
    out = ctl.status_json(cfg)  # backend.test is not on this Mac: no engine, no lookup
    assert out["running"] is True
    # The folder's version, and the one the server that runs answers with (it may be older).
    assert out["version"] == __version__ and out["details"]["running_version"] == "9.9.9"
    assert out["processes"] == [{"name": "decision server", "pid": 4242, "role": "tool"}]


def test_status_json_running_without_a_pid_leaves_the_server_out(cfg, monkeypatch):
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", None))
    monkeypatch.setattr(ctl, "_health", lambda url: HEALTHY)
    out = ctl.status_json(cfg)
    assert out["running"] is True and "processes" not in out


@pytest.mark.parametrize("url", ["http://127.0.0.1:1234", "http://localhost:1234/", "http://[::1]:1234"])
def test_local_backend_lists_the_engine_and_its_children(cfg, monkeypatch, lookups, url):
    calls, _ = lookups
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    monkeypatch.setattr(ctl, "_health", lambda u: HEALTHY)
    out = ctl.status_json(with_backend_url(cfg, url))
    assert calls[0] == ["lsof", "-nP", "-iTCP:1234", "-sTCP:LISTEN", "-t"] and calls[1][0] == "ps"
    assert out["processes"] == [{"name": "decision server", "pid": 4242, "role": "tool"}] + [
        {"name": "LM Studio", "pid": pid, "role": "engine"} for pid in (500, 501, 502, 503)]


def test_local_backend_without_a_port_uses_the_scheme_port(cfg, lookups):
    calls, _ = lookups
    ctl._engine_processes("http://localhost/v1", time.monotonic() + 1)
    assert calls[0][2] == "-iTCP:80"


def test_local_backend_while_the_server_is_stopped(cfg, monkeypatch, lookups, backend_with, fake_backend):
    backend_with(fake_backend)
    out = ctl.status_json(with_backend_url(cfg, "http://127.0.0.1:11434"))
    assert out["running"] is False
    assert [p["role"] for p in out["processes"]] == ["engine"] * 4
    assert [x["name"] for x in out["runs_on"]] == ["Python"]  # the engine is not a Mac app here


def test_runs_on_names_the_app_the_engine_belongs_to(tmp_path, monkeypatch):
    import plistlib
    app = tmp_path / "Some Engine.app" / "Contents"
    (app / "MacOS").mkdir(parents=True)
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: f"{app}/MacOS/Some Engine\n")
    assert ctl._app_version(7) == ("", None)  # an app without its Info.plist
    (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "0.4.32+3"}))
    assert ctl._app_version(7) == ("Some Engine", "0.4.32")
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: None)
    assert ctl._app_version(7) == ("", None)


@pytest.mark.parametrize("url", ["http://192.0.2.20:1234", "https://models.example.com", "http://backend.test",
                                 "not a url"])
def test_backend_on_another_host_has_no_engine_and_looks_nothing_up(cfg, monkeypatch, lookups, url):
    calls, _ = lookups
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    monkeypatch.setattr(ctl, "_health", lambda u: HEALTHY)
    out = ctl.status_json(with_backend_url(cfg, url))
    assert calls == [] and [p["role"] for p in out["processes"]] == ["tool"]


@pytest.mark.parametrize("failing, answer", [("lsof", None), ("lsof", ""), ("lsof", "garbage\n"), ("ps", None),
                                             ("ps", "  600 1 /usr/bin/unrelated\n")])
def test_failed_lookup_leaves_the_engine_out(cfg, monkeypatch, lookups, failing, answer):
    _, answers = lookups
    answers[failing] = answer
    monkeypatch.setattr(ctl, "_launchd", lambda: ("loaded", 4242))
    monkeypatch.setattr(ctl, "_health", lambda u: HEALTHY)
    out = ctl.status_json(with_backend_url(cfg, "http://127.0.0.1:1234"))
    assert out["processes"] == [{"name": "decision server", "pid": 4242, "role": "tool"}]


def test_slow_lookup_is_cut_at_one_second(monkeypatch):
    """lsof hangs: the lookup gives up within its one-second budget and reports nothing."""
    monkeypatch.setattr(ctl, "_quick_run", REAL_QUICK_RUN)  # the real one, with subprocess.run faked
    timeouts = []

    def hang(argv, capture_output, text, timeout):
        timeouts.append(timeout)
        time.sleep(min(timeout, 5))
        raise subprocess.TimeoutExpired(argv, timeout)
    monkeypatch.setattr(ctl.subprocess, "run", hang)
    start = time.monotonic()
    assert ctl._processes(None, "http://127.0.0.1:1234") == []
    assert time.monotonic() - start < ctl.PROCESS_BUDGET_S + 0.3
    assert timeouts and all(t <= ctl.PROCESS_BUDGET_S for t in timeouts)


def test_quick_run_past_its_deadline_runs_nothing(monkeypatch):
    monkeypatch.setattr(ctl.subprocess, "run", lambda *a, **k: pytest.fail("ran after the deadline"))
    assert REAL_QUICK_RUN(["lsof"], time.monotonic() - 0.1) is None


LMS_PS = [{"type": "llm", "modelKey": "clef-flash", "identifier": "clef-flash", "sizeBytes": 7654486752,
           "contextLength": 4096, "status": "idle", "lastUsedTime": 1797804057693},
          {"type": "llm", "modelKey": "chat-model", "identifier": "chat-model", "sizeBytes": 1024 ** 3,
           "contextLength": 8192, "status": "processing", "lastUsedTime": None}]


def test_models_list_asks_lms_ps(cfg, capsys, backend_with, monkeypatch):
    backend_with(lambda r: httpx.Response(200, json={"data": [{"id": "clef-flash"}, {"id": "chat-model"},
                                                             {"id": "plain"}]}))
    calls = []
    monkeypatch.setattr(ctl, "_lms_command", lambda: "/fake/lms")
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: calls.append(argv) or json.dumps(LMS_PS))
    rc, out = run_json(capsys, "models", "list", "--json", "--config", str(cfg.base))
    assert rc == 0 and calls == [["/fake/lms", "ps", "--json"], ["/fake/lms", "ls", "--json"]]
    m = {x["name"]: x for x in out["models"]}
    assert m["clef-flash"]["loaded"] is True and m["clef-flash"]["memory_gb"] == 7.13
    assert m["clef-flash"]["context_length"] == 4096 and m["clef-flash"]["busy"] is False
    assert m["clef-flash"]["last_used"].startswith("2026-12-")
    assert m["chat-model"]["busy"] is True and m["plain"]["loaded"] is False
    fig = out["figures"][0]
    assert fig["label"] == "Model" and fig["value"] == "7.1 GB"
    assert "context 4,096, idle, last used" in fig["help"] and len(fig["value"]) <= 14


def test_models_list_not_loaded(cfg, capsys, backend_with, monkeypatch):
    backend_with(lambda r: httpx.Response(200, json={"data": [{"id": "clef-flash"}]}))
    monkeypatch.setattr(ctl, "_lms_command", lambda: "/fake/lms")
    lms_ls = [{"modelKey": "clef-flash", "type": "decision", "sizeBytes": 7654486752}]
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: json.dumps(lms_ls) if argv[1] == "ls" else "[]")
    rc, out = run_json(capsys, "models", "list", "--json", "--config", str(cfg.base))
    assert out["models"][0]["loaded"] is False and out["figures"][0]["value"] == "Not loaded"
    assert out["models"][0]["size_gb"] == 7.13
    assert "LM Studio loads it" in out["figures"][0]["help"] and "about 7.1 GB" in out["figures"][0]["help"]


def test_models_list_asks_ollama(cfg, capsys, backend_with, monkeypatch):
    import dataclasses
    ollama = dataclasses.replace(cfg.backend, url="http://127.0.0.1:11434")
    monkeypatch.setattr(ctl, "load_config", lambda path: dataclasses.replace(cfg, backend=ollama))
    backend_with(lambda r: httpx.Response(200, json={"models": [{"name": "clef-flash"}]}))
    seen = []
    monkeypatch.setattr(ctl, "_ollama_get", lambda url, path, deadline: seen.append(path) or
                        {"models": [{"name": "clef-flash", "size": 2 * 1024 ** 3, "context_length": 4096}]})
    rc, out = run_json(capsys, "models", "list", "--json", "--config", str(cfg.base))
    assert seen == ["/api/ps", "/api/tags"] and out["models"][0]["size_gb"] == 2.0
    assert out["models"][0]["memory_gb"] == 2.0 and out["figures"][0]["value"] == "2.0 GB"
    assert "in Ollama: context 4,096." in out["figures"][0]["help"]


def test_the_version_is_the_same_everywhere():
    import tomllib
    from pathlib import Path

    from decisionserver import __version__
    root = Path(__file__).parents[1]
    assert tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"] == __version__
    if not (root / "uv.lock").exists():  # made by the install, not kept in git
        return
    own = [p for p in tomllib.loads((root / "uv.lock").read_text())["package"] if p["name"] == "decision-mcp-server"]
    assert [p["version"] for p in own] == [__version__]
