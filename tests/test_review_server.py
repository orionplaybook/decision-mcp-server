"""Server, authentication and backend fixes from the independent review (each test reproduces
the reported failure)."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from decisionserver.backend import Backend, BackendError, RequestError, validate_request
from decisionserver.server import _host_name
from decisionserver.tokens import TokenStore

HDRS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def post(base, token, **headers):
    return httpx.post(base + "/mcp", json=PING, headers={**HDRS, "Authorization": f"Bearer {token}", **headers})


# --- one Host/Origin rule on every path --------------------------------------------------

@pytest.mark.parametrize("host", ["localhost", "LOCALHOST:1", "127.0.0.1", "[::1]:8110", "Host.Docker.Internal:80"])
def test_allowed_host_any_port_any_case_on_mcp(server, host):
    base, token = server
    assert post(base, token, Host=host).status_code == 200, host


@pytest.mark.parametrize("host", ["[::1]evil.example", "localhost:abc", "evil.example", "localhost:80:80", "", "[::1"])
def test_malformed_or_foreign_host_is_421_everywhere(server, host):
    base, token = server
    assert httpx.get(base + "/health", headers={"Host": host}).status_code == 421, host
    assert post(base, token, Host=host).status_code == 421, host


def test_host_name_parsing():
    assert _host_name("LocalHost:8110") == "localhost"
    assert _host_name("[::1]:8110") == "[::1]"
    assert _host_name("[::1]evil") is None and _host_name("a b") is None


@pytest.mark.parametrize("origin,status", [("http://localhost:3000", 200), ("https://[::1]", 200),
                                           ("http://host.docker.internal:8110", 200),
                                           ("http://evil.example", 403), ("null", 403),
                                           ("http://localhost.evil.example", 403)])
def test_origin_must_name_an_allowed_host(server, origin, status):
    base, token = server
    assert post(base, token, Origin=origin).status_code == status, origin


# --- secrets never in errors; /health never 500 --------------------------------------------

@pytest.mark.parametrize("key", ["SECRETKEY123\nsecond-line", "SECRET\x00KEY", "clé-secrète"])
def test_a_malformed_key_never_appears_in_an_error(cfg, key):
    cfg.backend.api_key_file.write_text(key)
    b = Backend(cfg.backend)  # real transport: nothing is sent, the key is refused first
    with pytest.raises(BackendError) as e:
        asyncio.run(b.decide("x", {"q": {"type": "noul", "instructions": "i"}}))
    assert e.value.code == "backend_auth" and "SECRET" not in e.value.message and "secr" not in e.value.message
    probe = asyncio.run(b.probe())
    assert probe["error"] == "backend_auth"


def test_httpx_errors_are_reported_by_type_only(cfg):
    def boom(request):
        raise httpx.RemoteProtocolError("Illegal header value b'Bearer test-backend-key'", request=request)
    b = Backend(cfg.backend, transport=httpx.MockTransport(boom))
    with pytest.raises(BackendError) as e:
        asyncio.run(b.decide("x", {"q": {"type": "noul", "instructions": "i"}}))
    assert "test-backend-key" not in e.value.message and "RemoteProtocolError" in e.value.message


def test_probe_never_raises(cfg, monkeypatch):
    b = Backend(cfg.backend)
    monkeypatch.setattr(b, "_send", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert asyncio.run(b.probe())["reachable"] is False


# --- one load per model at a time ----------------------------------------------------------

def test_concurrent_first_calls_load_the_model_once(cfg, fake_backend):
    fake_backend.mode, fake_backend.loaded = "not_loaded", False
    b = Backend(cfg.backend, transport=httpx.MockTransport(fake_backend))
    q = {"q": {"type": "noul", "instructions": "i"}}

    async def many():
        return await asyncio.gather(*(b.decide("x", q) for _ in range(4)))
    results = asyncio.run(many())
    assert len(results) == 4
    assert [r.url.path for r in fake_backend.requests].count("/api/v1/models/load") == 1


# --- validation ----------------------------------------------------------------------------

@pytest.mark.parametrize("state,questions", [
    ({}, {"q": {"type": "noul", "instructions": "i"}}),
    ([], {"q": {"type": "noul", "instructions": "i"}}),
    ("x", {"q": {"type": "choice", "instructions": "i", "criteria": {"": "a", "b": "c"}}}),
    ("x", {"q": {"type": "choice", "instructions": "i", "criteria": {"  ": "a", "b": "c"}}}),
    ("x", {"q": {"type": "score", "instructions": "i", "criteria": [None, "", {"k": 1}]}}),
    ("x", {"q": {"type": "score", "instructions": "i", "criteria": ["only one"]}}),
])
def test_malformed_requests_never_reach_the_backend(state, questions):
    with pytest.raises(RequestError):
        validate_request(state, questions)


def test_blank_model_means_the_default(cfg, fake_backend):
    b = Backend(cfg.backend, transport=httpx.MockTransport(fake_backend))
    assert asyncio.run(b.decide("x", {"q": {"type": "noul", "instructions": "i"}}, "   ")).model == "clef-flash"


def test_models_404_names_the_models_path(cfg):
    b = Backend(cfg.backend, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="Not Found")))
    with pytest.raises(BackendError) as e:
        asyncio.run(b.models())
    assert e.value.code == "endpoint_not_found" and "/v1/models" in e.value.message
    assert "/v1/systemone" not in e.value.message


# --- logs cannot be forged -----------------------------------------------------------------

def test_a_path_with_a_newline_cannot_forge_a_log_line(server, caplog):
    base, _ = server
    with caplog.at_level(logging.WARNING, logger="decisionserver"):
        httpx.post(base + "/mcp%0A2026-11-23 12:00:00,000 INFO consumer=admin tool=decide outcome=ok",
                   json=PING, headers=HDRS)
    lines = [r.getMessage() for r in caplog.records]
    assert lines and all("\n" not in m for m in lines)
    assert any("\\u000a" in m for m in lines)


# --- token store -----------------------------------------------------------------------------

def test_a_digest_that_is_not_hex_fails_closed_without_500(tmp_path):
    p = tmp_path / "tokens.json"
    p.write_text('{"tokens": [{"name": "x", "sha256": "é' + "0" * 63 + '"}]}')
    s = TokenStore(p)
    assert s.consumer("dm-anything") is None  # refused, no TypeError


# --- round 2 -------------------------------------------------------------------------------

def test_backend_and_client_never_use_a_proxy(cfg, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    client = Backend(cfg.backend)._client(5)
    assert client._trust_env is False
    import inspect
    from decisionserver import mcpclient
    assert "trust_env=False" in inspect.getsource(mcpclient._call)


def _loading_backend(load_ok=True):
    """Async fake: decide answers 'not loaded' until a load succeeds; a state of "slow" gets its
    answer late, after another call has loaded the model."""
    import json as _json
    st = {"loaded": False, "loads": 0}

    async def handler(request):
        if request.url.path == "/api/v1/models/load":
            st["loads"] += 1
            await asyncio.sleep(0.05)
            if not load_ok:
                return httpx.Response(500, json={"error": {"message": "out of memory"}})
            st["loaded"] = True
            return httpx.Response(200, json={"status": "loaded"})
        body = _json.loads(request.content)
        if not st["loaded"]:
            if body["state"] == "slow":
                await asyncio.sleep(0.3)
            return httpx.Response(400, json={"error": {"message": "Model clef-flash is not loaded"}})
        return httpx.Response(200, json={"answers": {"q": {"noul": 0.5}}})
    return handler, st


def test_a_late_not_loaded_answer_does_not_load_again(cfg):
    handler, st = _loading_backend()
    b = Backend(cfg.backend, transport=httpx.MockTransport(handler))
    q = {"q": {"type": "noul", "instructions": "i"}}

    async def both():
        return await asyncio.gather(b.decide("fast", q), b.decide("slow", q))
    a, c = asyncio.run(both())
    assert st["loads"] == 1 and a.loaded_model and not c.loaded_model


def test_a_failed_load_is_not_retried_by_every_waiting_call(cfg):
    handler, st = _loading_backend(load_ok=False)
    b = Backend(cfg.backend, transport=httpx.MockTransport(handler))
    q = {"q": {"type": "noul", "instructions": "i"}}

    async def many():
        return await asyncio.gather(*(b.decide("x", q) for _ in range(5)), return_exceptions=True)
    results = asyncio.run(many())
    assert all(isinstance(r, BackendError) and r.code == "model_load_failed" for r in results)
    assert st["loads"] == 1


@pytest.mark.parametrize("line", ['timeout_s = nan', 'connect_timeout_s = inf', 'api_key_file = ""',
                                  'url = "ftp://x"', 'url = ""'])
def test_round2_config_values_refused(tmp_path, line):
    from decisionserver.config import load_config
    p = tmp_path / "c.toml"
    p.write_text(f"[backend]\n{line}\n")
    with pytest.raises(ValueError):
        load_config(p)


def test_zone_id_in_allowed_hosts_refused(tmp_path):
    from decisionserver.config import load_config
    p = tmp_path / "c.toml"
    p.write_text('[server]\nallowed_hosts = ["fe80::1%en0"]\n')
    with pytest.raises(ValueError):
        load_config(p)


def test_an_unreadable_token_store_refuses_without_500(tmp_path):
    folder = tmp_path / "t"
    folder.mkdir()
    (folder / "tokens.json").write_text('{"tokens": []}')
    folder.chmod(0)
    try:
        assert TokenStore(folder / "tokens.json").consumer("dm-x") is None
    finally:
        folder.chmod(0o700)


def test_health_does_not_claim_reachable_without_contact(cfg):
    cfg.backend.api_key_file.write_text("bad key with spaces")
    assert asyncio.run(Backend(cfg.backend).probe()) == {"reachable": None, "authorized": False,
                                                         "error": "backend_auth"}


@pytest.mark.parametrize("sep", ["\u2028", "\u0085", "\x9b"])
def test_unicode_separators_are_escaped_in_logs(sep):
    from decisionserver.server import _clean
    assert sep not in _clean(f"a{sep}b") and "\n" not in _clean(f"a{sep}b").splitlines()[0] + "\n"[:0]
    assert len(_clean(f"a{sep}b").splitlines()) == 1


def test_cli_strips_and_checks_the_token(tmp_path, monkeypatch, capsys):
    from decisionserver import cli
    conf = tmp_path / "client.toml"
    conf.write_text('url = "http://127.0.0.1:9/mcp"\ntoken = "dm-clé"\n')
    conf.chmod(0o600)
    assert cli.main(["--client-config", str(conf), "tools"]) == 1
    err = capsys.readouterr().err
    assert "visible ASCII" in err and "dm-cl" not in err


# --- Codex review of 18f4faa ----------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://localhost:not-a-port", "http://localhost:99999", "http://u:p@localhost:1234",
                                 "http://localhost:1234/v1", "http://localhost:1234?x=1", "http://localhost:1234#f"])
def test_backend_url_must_be_a_bare_authority(tmp_path, url):
    from decisionserver.config import load_config
    p = tmp_path / "c.toml"
    p.write_text(f'[backend]\nurl = "{url}"\n')
    with pytest.raises(ValueError) as e:
        load_config(p)
    assert "u:p" not in str(e.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:1234", "https://backend.example", "http://[::1]:1234/"])
def test_valid_backend_urls_still_load(tmp_path, url):
    from decisionserver.config import load_config
    p = tmp_path / "c.toml"
    p.write_text(f'[backend]\nurl = "{url}"\n')
    assert load_config(p).backend.url == url.rstrip("/")


@pytest.mark.parametrize("status,authorized", [(200, True), (204, True), (302, False), (307, False), (404, False)])
def test_only_a_2xx_models_answer_counts_as_authorized(cfg, status, authorized):
    headers = {"location": "https://login.example/"} if 300 <= status < 400 else {}
    b = Backend(cfg.backend, transport=httpx.MockTransport(lambda r: httpx.Response(status, headers=headers)))
    assert asyncio.run(b.probe())["authorized"] is authorized
