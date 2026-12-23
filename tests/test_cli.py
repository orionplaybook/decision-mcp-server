"""decide and decidectl against the running test server."""

import json
import os
import stat

import pytest

from decisionserver import cli, ctl
from decisionserver.mcpclient import read_client_config, write_client_config
from tests.conftest import FRENCH


@pytest.fixture
def client_cfg(server, cfg, tmp_path, monkeypatch):
    base, token = server
    write_client_config(cfg.client.config_file, base + "/mcp", token)
    monkeypatch.setenv("DECISION_CLIENT_CONFIG", str(cfg.client.config_file))
    return cfg.client.config_file


def test_client_config_is_private(client_cfg):
    assert stat.S_IMODE(os.stat(client_cfg).st_mode) == 0o600
    assert read_client_config(client_cfg)["token"].startswith("dm-")


def test_choice_human_and_json(client_cfg, capsys):
    assert cli.main(["choice", FRENCH, "-i", "Route this message", "-c", "billing=payments, refunds",
                     "-c", "technical=bugs"]) == 0
    out = capsys.readouterr().out
    assert "billing" in out and "0.963" in out and "clef-flash" in out
    assert cli.main(["choice", FRENCH, "-i", "Route", "-c", "billing=money", "-c", "technical=bugs", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["response"]["answers"]["choice"]["probabilities"]["billing"] == 0.963


def test_score_noul_raw_models_tools(client_cfg, tmp_path, capsys, monkeypatch):
    assert cli.main(["score", "Site down", "-i", "Urgency", "-l", "low", "-l", "high", "--json"]) == 0
    assert "score" in json.loads(capsys.readouterr().out)["response"]["answers"]
    assert cli.main(["noul", "Hello", "-i", "Existing customer?", "--json"]) == 0
    assert "answer" in json.loads(capsys.readouterr().out)["response"]["answers"]
    req = tmp_path / "req.json"
    req.write_text(json.dumps({"state": FRENCH, "questions": {
        "r": {"type": "choice", "instructions": "Route", "criteria": {"billing": "a", "other": "b"}}}}))
    assert cli.main(["raw", str(req), "--json"]) == 0
    assert "r" in json.loads(capsys.readouterr().out)["response"]["answers"]
    assert cli.main(["models"]) == 0
    assert json.loads(capsys.readouterr().out)["default_model"] == "clef-flash"
    assert cli.main(["tools"]) == 0
    assert "decide_choice" in capsys.readouterr().out


def test_state_from_stdin(client_cfg, capsys, monkeypatch):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(FRENCH))
    assert cli.main(["noul", "-", "-i", "Existing customer?", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "clef-flash"


def test_errors_are_one_line(client_cfg, capsys):
    assert cli.main(["choice", "x", "-i", "Route", "-c", "billing"]) == 1
    assert "label=" in capsys.readouterr().err
    assert cli.main(["choice", "x", "-i", "Route", "-c", "only=one"]) == 1
    assert "at least two" in capsys.readouterr().err


def test_missing_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DECISION_CLIENT_CONFIG", str(tmp_path / "none.toml"))
    assert cli.main(["noul", "x", "-i", "y"]) == 1
    assert "decidectl tokens add cli --save-client" in capsys.readouterr().err


def test_selftest_passes(client_cfg, cfg, capsys):
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 0
    out = capsys.readouterr().out
    assert "french->billing" in out and "self-test passed" in out


def test_selftest_creates_the_client_token_when_there_is_none(server, cfg, store, capsys):
    store.add("cli")  # someone else's: stays
    store.add("decidectl")  # its file is gone, or in another place: stays too
    conf = str(cfg.base)
    assert not cfg.client.config_file.exists()
    assert ctl.main(["selftest", "--config", conf]) == 0
    out = capsys.readouterr()
    assert "self-test passed" in out.out and "dm-" not in out.out + out.err
    assert [e["name"] for e in store.names()][-3:] == ["cli", "decidectl", "decidectl-2"]
    assert stat.S_IMODE(os.stat(cfg.client.config_file).st_mode) == 0o600
    before = cfg.client.config_file.read_text(), cfg.server.tokens_file.read_text()
    assert ctl.main(["selftest", "--config", conf]) == 0
    assert before == (cfg.client.config_file.read_text(), cfg.server.tokens_file.read_text())


def test_selftest_says_whether_the_backend_key_is_missing_or_refused(client_cfg, cfg, capsys):
    cfg.backend.api_key_file.write_text("wrong-key\n")
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 1
    out = capsys.readouterr().out
    assert "refused this server's API key" in out and "wrong-key" not in out
    cfg.backend.api_key_file.unlink()
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 1
    assert "needs an API key and none is stored" in capsys.readouterr().out


def test_selftest_leaves_a_client_file_as_it_is(cfg, store, tmp_path, capsys):
    cfg.client.config_file.write_text('url = "http://elsewhere.test/mcp"\n')
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 1
    assert "no client token in" in capsys.readouterr().err
    assert cfg.client.config_file.read_text() == 'url = "http://elsewhere.test/mcp"\n'
    typo = tmp_path / "typo.toml"
    assert ctl.main(["selftest", "--client-config", str(typo), "--config", str(cfg.base)]) == 1
    assert not typo.exists() and store.names() == []


def test_a_client_token_that_cannot_be_saved_is_not_left_behind(cfg, store, tmp_path, monkeypatch, capsys):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("DECISION_CLIENT_CONFIG", str(tmp_path / "file" / "client.toml"))
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 1
    err = capsys.readouterr().err
    assert "could not create the client token" in err and "dm-" not in err and store.names() == []
    cfg.server.tokens_file.write_text("not json")
    monkeypatch.setenv("DECISION_CLIENT_CONFIG", str(tmp_path / "new.toml"))
    assert ctl.main(["selftest", "--config", str(cfg.base)]) == 1
    assert cfg.server.tokens_file.read_text() == "not json" and not (tmp_path / "new.toml").exists()


def test_tokens_add_save_client_list_revoke(cfg, capsys):
    conf = str(cfg.base)
    assert ctl.main(["tokens", "add", "cli", "--save-client", "--config", conf]) == 0
    assert read_client_config(cfg.client.config_file)["url"].endswith("/mcp")
    assert "dm-" not in capsys.readouterr().out  # saved, never printed
    assert ctl.main(["tokens", "add", "workflows", "--config", conf]) == 0
    assert capsys.readouterr().out.strip().startswith("dm-")
    assert ctl.main(["tokens", "list", "--config", conf]) == 0
    listed = capsys.readouterr().out
    assert "cli" in listed and "workflows" in listed and "dm-" not in listed
    assert ctl.main(["tokens", "revoke", "workflows", "--config", conf]) == 0
    assert ctl.main(["tokens", "revoke", "workflows", "--config", conf]) == 1
    store = json.loads(cfg.server.tokens_file.read_text())
    assert stat.S_IMODE(os.stat(cfg.server.tokens_file).st_mode) == 0o600
    assert all("sha256" in e and "token" not in e for e in store["tokens"])


def test_backend_key_from_stdin(cfg, monkeypatch, capsys):
    import io
    cfg.backend.api_key_file.unlink()  # backend-key only stores a key where there is none
    monkeypatch.setattr("sys.stdin", io.StringIO("new-key\n"))
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 0
    assert cfg.backend.api_key_file.read_text() == "new-key\n"
    assert stat.S_IMODE(os.stat(cfg.backend.api_key_file).st_mode) == 0o600
    assert "new-key" not in capsys.readouterr().out


@pytest.mark.parametrize("response,expected", [
    ({"answers": {"route": {"answer": "billing", "probabilities": {"billing": 0.96, "other": 0.04}}}}, ("billing", 0.96)),
    ({"results": {"route": {"scores": {"a": 0.2, "b": 0.8}}}}, ("b", 0.8)),
    ({"route": {"billing": 0.963, "sales": 0.01, "confidence": 0.945}}, ("billing", 0.963)),
    ({"answers": {"route": {"probabilities": [{"label": "x", "probability": 0.7}, {"label": "y", "probability": 0.3}]}}}, ("x", 0.7)),
    ({"answers": {}}, (None, None)),
])
def test_top_choice_shapes(response, expected):
    assert ctl.top_choice(response, "route") == expected


def test_backend_key_never_replaces_a_stored_key(cfg, monkeypatch, capsys):
    import io
    stdin = io.StringIO("other-key\n")
    monkeypatch.setattr("sys.stdin", stdin)
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 1
    assert "already holds a key" in capsys.readouterr().err
    assert cfg.backend.api_key_file.read_text() == "test-backend-key\n"
    assert stdin.read() == "other-key\n"  # refused before reading: the piped key is not consumed


@pytest.mark.parametrize("content", ["", "  \n"])
def test_backend_key_fills_an_empty_key_file(cfg, monkeypatch, content):
    import io
    cfg.backend.api_key_file.write_text(content)
    monkeypatch.setattr("sys.stdin", io.StringIO("new-key\n"))
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 0
    assert cfg.backend.api_key_file.read_text() == "new-key\n"


def test_backend_key_refuses_a_symlink_or_unreadable_file(cfg, monkeypatch, tmp_path, capsys):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO("new-key\n"))
    target = tmp_path / "elsewhere.key"
    target.write_text("")
    cfg.backend.api_key_file.unlink()
    cfg.backend.api_key_file.symlink_to(target)
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 1
    cfg.backend.api_key_file.unlink()
    cfg.backend.api_key_file.write_text("k\n")
    cfg.backend.api_key_file.chmod(0)
    try:
        assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 1
        assert "cannot be read" in capsys.readouterr().err
    finally:
        cfg.backend.api_key_file.chmod(0o600)


def test_backend_key_refuses_a_multi_line_key(cfg, monkeypatch, capsys):
    import io
    cfg.backend.api_key_file.unlink()
    monkeypatch.setattr("sys.stdin", io.StringIO("key-one\nkey-two\n"))
    assert ctl.main(["backend-key", "--config", str(cfg.base)]) == 1
    assert not cfg.backend.api_key_file.exists()
