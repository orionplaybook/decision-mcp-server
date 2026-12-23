"""Fixtures: a real decision-mcp-server on a free loopback port, in a thread, with the backend
replaced by an httpx MockTransport (no LM Studio needed), and a token store in a temp folder."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from decisionserver.backend import Backend
from decisionserver.config import load_config
from decisionserver.mcpclient import Endpoint
from decisionserver.server import create_app
from decisionserver.tokens import TokenStore

FRENCH = ("Bonjour, j'ai été débité deux fois pour ma commande de la semaine dernière. "
          "Pouvez-vous me rembourser le doublon ?")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeBackend:
    """Stands in for LM Studio's /v1/systemone. `mode` switches the failure being simulated."""

    def __init__(self):
        self.mode = "ok"
        self.requests: list[httpx.Request] = []
        self.loaded = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.mode == "down":
            raise httpx.ConnectError("Connection refused", request=request)
        if self.mode == "slow":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.mode == "auth" or request.headers.get("authorization") != "Bearer test-backend-key":
            return httpx.Response(401, json={"error": {"message": "An LM Studio API token is required",
                                                       "code": "invalid_api_key"}})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": "clef-flash", "object": "model"}]})
        if request.url.path == "/api/v1/models/load":
            self.loaded = True
            return httpx.Response(200, json={"status": "loaded"})
        body = json.loads(request.content)
        if self.mode == "not_loaded" and not self.loaded:
            return httpx.Response(400, json={"error": {"message": f"Model {body['model']} is not loaded"}})
        if body["model"] != "clef-flash":
            return httpx.Response(404, json={"error": {"message": f"Model {body['model']} not found"}})
        answers = {}
        for qid, q in body["questions"].items():
            if q["type"] == "choice":
                labels = list(q["criteria"])
                probs = {l: (0.963 if l == "billing" else round(0.037 / (len(labels) - 1), 4)) for l in labels}
                answers[qid] = {"type": "choice", "choice": max(probs, key=probs.get), "probabilities": probs, "confidence": 0.945}
            elif q["type"] == "score":
                answers[qid] = {"type": "score", "score": 1.47, "legend": {str(i): c for i, c in enumerate(q["criteria"])}, "probabilities": {str(i): round(1 / len(q["criteria"]), 3) for i in range(len(q["criteria"]))}, "confidence": 0.41}
            else:
                answers[qid] = {"type": "noul", "noul": 0.908}
        return httpx.Response(200, json={"model": body["model"], "answers": answers,
                                         "usage": {"input_tokens": 42, "output_tokens": 0}})


REAL_HOME = Path.home().resolve()


@pytest.fixture(autouse=True)
def _never_touch_real_files(request, tmp_path_factory, monkeypatch):
    """No test may write this machine's real configuration, and only the live test (opt-in,
    DECISION_LIVE=1) may read it: for every other test HOME is a temp folder (so "~" and the
    installed launchd job resolve there) and the config variables are cleared. Any private-file
    write under the real home folder fails the test instead of happening."""
    if request.node.get_closest_marker("live") is None:
        home = tmp_path_factory.mktemp("home")
        monkeypatch.setenv("HOME", str(home))
        for var in ("DECISION_MCP_CONFIG", "DECISION_CLIENT_CONFIG", "DECISION_MCP_LABEL",
                    "DECISION_BACKEND_API_KEY", "DECISION_BACKEND_URL", "DECISION_MODEL"):
            monkeypatch.delenv(var, raising=False)
    from decisionserver import files, links, updater
    if not request.node.get_closest_marker("live"):
        monkeypatch.setattr(links, "lms_command", lambda: None)  # never this Mac's LM Studio
    # The update job's plist path is computed at import time from the real home folder.
    monkeypatch.setattr(updater, "UPDATE_PLIST", tmp_path_factory.mktemp("agents") / "update.plist")
    real_write = files.write_private

    def guarded(path, text, *args, **kwargs):
        if Path(path).expanduser().resolve().is_relative_to(REAL_HOME):
            raise AssertionError(f"test tried to write a real file: {path}")
        return real_write(path, text, *args, **kwargs)
    monkeypatch.setattr(files, "write_private", guarded)
    for mod in ("decisionserver.tokens", "decisionserver.ctl", "decisionserver.mcpclient"):
        m = __import__(mod, fromlist=["write_private"])
        if hasattr(m, "write_private"):
            monkeypatch.setattr(m, "write_private", guarded)


@pytest.fixture
def fake_backend():
    return FakeBackend()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("DECISION_BACKEND_API_KEY", raising=False)
    monkeypatch.delenv("DECISION_BACKEND_URL", raising=False)
    monkeypatch.delenv("DECISION_MODEL", raising=False)
    conf = tmp_path / "config.toml"
    conf.write_text(f"""
[server]
port = {free_port()}
tokens_file = "{tmp_path}/tokens.json"
log_dir = "{tmp_path}/logs"
[backend]
url = "http://backend.test"
load_path = "/api/v1/models/load"
api_key_file = "{tmp_path}/backend.key"
timeout_s = 5
load_timeout_s = 5
[client]
config_file = "{tmp_path}/client.toml"
""")
    (tmp_path / "backend.key").write_text("test-backend-key\n")
    return load_config(conf)


@pytest.fixture
def store(cfg):
    return TokenStore(cfg.server.tokens_file)


@pytest.fixture
def server(cfg, store, fake_backend):
    """Running server; yields (base_url, token)."""
    token = store.add("tester")
    backend = Backend(cfg.backend, transport=httpx.MockTransport(fake_backend))
    app = create_app(cfg, backend=backend, store=store)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.server.port, log_config=None,
                                        access_log=False, lifespan="on"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{cfg.server.port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        raise RuntimeError("test server did not start")
    yield base, token
    srv.should_exit = True
    t.join(timeout=5)


@pytest.fixture
def endpoint(server):
    base, token = server
    return Endpoint(url=base + "/mcp", token=token)


@pytest.fixture(autouse=True, scope="session")
def _real_files_stay_as_they_are():
    """Fails the run if a test changed a file of the installed server."""
    root = Path(__file__).resolve().parents[1]
    real = [root / n for n in ("uv.lock", "runtime.lock", "config.toml", "config.local.toml")]
    read = lambda: {p.name: p.read_bytes() if p.exists() else None for p in real}  # noqa: E731
    before = read()
    yield
    changed = [n for n, data in read().items() if data != before[n]]
    assert not changed, f"a test changed real files of this server: {changed}"


@pytest.fixture(autouse=True)
def _tests_stay_in_their_own_process(monkeypatch):
    """`logs` becomes its script; a test that gets there by mistake would end the whole run."""
    def refuse(path, args):
        raise AssertionError(f"a test tried to become {args}")
    monkeypatch.setattr("os.execv", refuse)
