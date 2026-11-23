import pytest

from decisionserver.config import load_config


def test_local_overlay_and_env(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[backend]\ndefault_model = "a"\nurl = "http://x:1/"\n')
    (tmp_path / "config.local.toml").write_text('[backend]\ndefault_model = "b"\n')
    c = load_config(tmp_path / "config.toml")
    assert c.backend.default_model == "b" and c.backend.url == "http://x:1"
    monkeypatch.setenv("DECISION_MODEL", "c")
    monkeypatch.setenv("DECISION_BACKEND_URL", "http://127.0.0.1:11434")
    c = load_config(tmp_path / "config.toml")
    assert c.backend.default_model == "c" and c.backend.url == "http://127.0.0.1:11434"


def test_paths_expand_and_unknown_keys_fail(tmp_path):
    (tmp_path / "config.toml").write_text('[server]\ntokens_file = "~/t.json"\n')
    assert "~" not in str(load_config(tmp_path / "config.toml").server.tokens_file)
    (tmp_path / "config.toml").write_text('[server]\nprot = 1\n')
    with pytest.raises(ValueError, match="unknown setting"):
        load_config(tmp_path / "config.toml")


def test_shipped_config_is_generic():
    from decisionserver.config import PROJECT_DIR
    text = (PROJECT_DIR / "config.toml").read_text()
    assert 'host = "127.0.0.1"' in text and "/Users/" not in text
