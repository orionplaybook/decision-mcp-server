"""decidectl models discover, add, remove and clean: Hugging Face and LM Studio are fakes, everything
is in temporary folders, and nothing goes to the real Trash."""

import datetime as dt
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from decisionserver import ctl, modelstore

NOW = dt.datetime.now(dt.timezone.utc)
ago = lambda days: (NOW - dt.timedelta(days=days)).isoformat().replace("+00:00", "Z")  # noqa: E731
MODEL, VISION = b"m" * 3_000_000, b"v" * 1_000_000
REPO = "ggml-org/Clef-GGUF"


def file(name, data):
    return {"rfilename": name, "size": len(data), "lfs": {"sha256": hashlib.sha256(data).hexdigest()}}


class Hub:
    """Hugging Face on a loopback port."""
    def __init__(self):
        self.files = {"Clef-Q4_K_M.gguf": MODEL, "Clef-Q8_0.gguf": MODEL * 2, "mmproj-Clef-BF16.gguf": VISION}
        self.sent, self.ranges, self.slow, self.spoil = [], [], None, False
        self.young = False  # every file is only a few days old
        self.deep = {"someone/Nemo-Decision-GGUF": ("mistral3", "nemo")}  # listed only when asked for by name
        self.repos = {REPO: ("clef", "clef"), "ggml-org/Clef-2-GGUF": ("clef2", "clef"), "someone/Chat-GGUF": ("qwen", None),
                      "someone/other-clef": ("clef9", "clef")}
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/api/models":
                    body = [{"id": r, "lastModified": ago(3), "downloads": 5, "tags": ["license:apache-2.0"] if r.startswith("ggml") else [],
                             "gguf": {"architecture": a} | ({"decision_type": d} if d else {})}
                            for r, (a, d) in (hub.repos | (hub.deep if "nemo" in self.path else {})).items()]
                elif "/resolve/" in path:
                    return self.download(path)
                else:
                    repo = "/".join(path.split("/")[3:5])
                    if repo not in hub.repos:
                        return self.answer(401, b"{}")
                    if path.endswith("/commits/main"):
                        body = [{"id": "new", "date": ago(2)}, {"id": "settled", "date": ago(9)}, {"id": "old", "date": ago(90)}]
                        body = [{"id": "new", "date": ago(2)}, {"id": "empty", "date": ago(3)}] if hub.young else body
                    else:
                        a, d = hub.repos[repo]
                        body = {"gguf": {"architecture": a} | ({"decision_type": d} if d else {}),
                                "siblings": [file(n, x) for n, x in hub.files.items() if "/revision/empty" not in path] + [{"rfilename": "README.md", "size": 3}]}
                self.answer(200, json.dumps(body).encode())

            def answer(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def download(self, path):
                name = path.rsplit("/", 1)[1]
                hub.sent.append((path.split("/")[4], name))
                data, start = hub.files[name], int((self.headers.get("Range") or "bytes=0-")[6:-1])
                hub.ranges.append(start)
                if hub.spoil:
                    data = b"x" * len(data)
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(data) - start))
                self.end_headers()
                self.wfile.write(data[start:start + 1_500_000])
                self.wfile.flush()
                if hub.slow and name.startswith("Clef"):
                    hub.slow.wait(20)
                try:
                    self.wfile.write(data[start + 1_500_000:])
                except OSError:
                    pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def hub():
    h = Hub()
    yield h
    if h.slow:
        h.slow.set()
    h.server.shutdown()


@pytest.fixture
def store(cfg, hub, tmp_path, monkeypatch, capsys):
    """decidectl models …, with LM Studio's models folder at .folder."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    folder = home / ".lmstudio" / "models"
    (folder / "ggml-org" / "Clef-Flash-GGUF").mkdir(parents=True)
    (folder / "ggml-org" / "Clef-Flash-GGUF" / "Clef-Flash-Q4_K_M.gguf").write_bytes(b"default")
    (folder / "someone" / "Chat-GGUF").mkdir(parents=True)
    (folder / "someone" / "Chat-GGUF" / "Chat-Q4_K_M.gguf").write_bytes(b"chat")
    s = SimpleNamespace(folder=folder, answers=True, kind="decision", calls=[], hub=hub, home=home)

    def listing(cfg_):
        if not s.answers:
            return None
        out = []
        for f in sorted(folder.rglob("*.gguf")):
            if "mmproj" not in f.name:
                chat = "Chat" in f.name
                out.append({"type": "llm" if chat else s.kind if "Flash" not in f.name else "decision",
                            "modelKey": modelstore.name_for("/".join(f.relative_to(folder).parts[:2])),
                            "path": str(f.relative_to(folder)), "sizeBytes": f.stat().st_size})
        return s.linked + out
    monkeypatch.setattr(ctl, "engine_listing", listing)
    monkeypatch.setattr(ctl, "_lms_command", lambda: "/fake/lms")
    s.linked, s.held = [], [{"modelKey": "clef", "identifier": "clef"}]
    monkeypatch.setattr(ctl, "_quick_run", lambda argv, deadline: json.dumps(s.held) if argv[1] == "ps" else None)
    monkeypatch.setattr(ctl, "_on_this_mac", lambda cfg_: True)
    monkeypatch.setattr(modelstore, "HUB", hub.url)
    monkeypatch.setattr(modelstore, "LOCK_FOLDER", tmp_path)
    monkeypatch.setattr(modelstore, "LISTED_WITHIN_S", 0)
    trash = tmp_path / "trash"
    trash.mkdir()

    def run(argv, **kw):
        s.calls.append(argv)
        if argv[0] == modelstore.TRASH:
            for p in argv[2:]:
                assert p.startswith(str(folder))
                os.rename(p, trash / os.path.basename(p))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(modelstore.subprocess, "run", run)
    s.trash = trash

    def go(*argv):
        capsys.readouterr()
        code = ctl.main(["models", *argv, "--config", str(cfg.base)])
        out, err = capsys.readouterr()
        if "--json" in argv:
            assert out.count("\n") == 1, out
            return code, json.loads(out), err
        return code, out, err
    s.run = go
    return s


def test_discover_lists_decision_models_only(store):
    code, obj, _ = store.run("discover", "--json")
    found = {c["repo"]: c for c in obj["candidates"]}
    assert code == 0 and set(found) == {REPO, "ggml-org/Clef-2-GGUF"}
    assert found[REPO]["supported"] is True and found["ggml-org/Clef-2-GGUF"]["supported"] is None
    assert found[REPO]["size_gb"] == 0.0 and found[REPO]["licence"] == "apache-2.0" and found[REPO]["kind"] == "decision"
    assert "newer LM Studio" in found["ggml-org/Clef-2-GGUF"]["note"]
    assert found[REPO]["note"] is None
    everything = {c["repo"]: c for c in store.run("discover", "--all", "--json")[1]["candidates"]}
    assert len(everything) == 3 and "check the licence" in everything["someone/other-clef"]["note"]
    assert store.run("discover", "--search", "clef-2", "--json")[1]["candidates"][0]["repo"] == "ggml-org/Clef-2-GGUF"
    assert store.run("discover", "--days", "1", "--json")[1]["candidates"] == []


def test_a_search_asks_for_its_words_and_hides_no_newer_kind(store):
    for text in ("nemo", "GGUF  nemo"):
        found, = store.run("discover", "--search", text, "--json")[1]["candidates"]
        assert found["repo"] == "someone/Nemo-Decision-GGUF" and "not tried yet" in found["note"]
    assert len(store.run("discover", "--search", "clef", "--json")[1]["candidates"]) == 3
    assert store.run("discover", "--search", "chat", "--json")[1]["candidates"] == []  # not a decision model


def test_add_takes_a_settled_version_and_its_image_part(store):
    code, obj, err = store.run("add", REPO, "--json")
    assert code == 0 and obj["name"] == "clef" and obj["repo"] == REPO and obj["removable"] is True and "100%" in err
    assert store.hub.sent == [("settled", "mmproj-Clef-BF16.gguf"), ("settled", "Clef-Q4_K_M.gguf")]
    target = store.folder / REPO
    assert (target / "Clef-Q4_K_M.gguf").read_bytes() == MODEL and len(list(target.iterdir())) == 2
    assert modelstore.leftovers() == {}
    assert store.run("add", REPO, "--json")[1]["error"]["code"] == "exists"
    assert store.run("add", "any", REPO, "--quant", "Q8_0", "--json")[0] == 0  # NAME REPO, as the contract has it
    assert (target / "Clef-Q8_0.gguf").exists()


def test_add_refusals_leave_lm_studio_alone(store, monkeypatch):
    before = sorted(store.folder.rglob("*"))

    def refused(*argv):
        code, obj, _ = store.run("add", *argv, "--json")
        assert code == 1 and sorted(store.folder.rglob("*")) == before
        return obj["error"]["code"]
    assert refused("someone/Chat-GGUF") == "unsupported"  # chat models are not this server's
    assert refused("no/such") == "not_found" and refused("../../etc") == "not_found"
    assert refused(REPO, "--quant", "Q2_K") == "not_found"
    store.kind = "llm"  # LM Studio does not know it as a decision model
    assert refused(REPO) == "unsupported"
    store.kind, store.hub.spoil = "decision", True
    assert refused(REPO) == "download_failed" and modelstore.leftovers() == {}
    store.hub.spoil = False
    monkeypatch.setattr(modelstore.shutil, "disk_usage", lambda p: SimpleNamespace(free=5e9))
    assert refused(REPO) == "disk_full"


def test_add_waits_for_nothing_else(store):
    with modelstore.exclusive():
        assert store.run("add", REPO, "--json")[1]["error"]["code"] == "busy"
    store.answers = False
    assert store.run("add", REPO, "--json")[1]["error"]["code"] == "not_running"


def test_the_default_is_never_removed(store):
    code, _, err = store.run("remove", "clef-flash", "--yes")
    assert code == 1 and "is the default model, which cannot be removed" in err
    assert store.calls == [] and (store.folder / "ggml-org/Clef-Flash-GGUF/Clef-Flash-Q4_K_M.gguf").exists()


def test_the_default_under_another_name_is_kept_too():
    entry = {"type": "decision", "modelKey": "ggml-org/clef-flash", "path": "ggml-org/Clef-Flash-GGUF/x.gguf"}
    other = {"type": "decision", "modelKey": "clef-flash", "path": "b/c/y.gguf"}
    assert modelstore.is_default(entry, "clef-flash", [entry])
    assert not modelstore.is_default(entry, "clef-flash", [entry, other])
    assert modelstore.is_default(entry, "ggml-org/clef-flash@q4_k_m", [entry])


def test_remove_moves_it_to_the_trash(store):
    store.run("add", REPO)
    assert store.run("remove", "clef")[0] == 1 and store.calls == []  # nobody to ask, and no --yes
    code, out, _ = store.run("remove", "clef", "--yes")
    assert code == 0 and "Trash" in out and store.calls[0] == ["/fake/lms", "unload", "clef"]
    assert not (store.folder / REPO).exists() and (store.trash / "Clef-GGUF").is_dir()
    assert (store.folder / "ggml-org/Clef-Flash-GGUF").is_dir()  # its neighbour stays


def test_remove_touches_only_this_macs_copy(store):
    """Spec 0032: linked computers have the same names in LM Studio."""
    far = {"type": "decision", "modelKey": "clef", "path": "d1:ggml-org/Clef-GGUF/Clef-Q4_K_M.gguf", "deviceIdentifier": "d1"}
    store.linked = [far]
    code, _, err = store.run("remove", "clef", "--yes")
    assert code == 1 and "on another computer" in err and store.calls == []
    store.linked = []
    store.run("add", REPO)
    store.linked = [far]
    store.held = [{"modelKey": "clef", "identifier": "clef", "deviceIdentifier": "d1"}, {"modelKey": "clef", "identifier": "clef"},
                  {"modelKey": "clef", "identifier": "my-clef"}, {"modelKey": "chat", "identifier": "chat"},
                  {"modelKey": "clef", "identifier": "clef:2", "deviceIdentifier": "d1"}]
    assert store.run("remove", "clef", "--yes")[0] == 0
    assert [c[2] for c in store.calls if c[1] == "unload"] == ["my-clef"]
    assert (store.trash / "Clef-GGUF").is_dir()


def test_remove_refuses_what_is_not_a_decision_model(store):
    for name, why in (("chat", "not a decision model"), ("nope", "has no model")):
        code, _, err = store.run("remove", name, "--yes")
        assert code == 1 and why in err
    assert store.calls == []


def test_a_file_outside_the_models_folder_is_never_touched(store, tmp_path):
    outside = tmp_path / "precious.gguf"
    outside.write_bytes(b"x")
    for path in (str(outside), "../../../precious.gguf", "ggml-org/Clef-Flash-GGUF", "ggml-org"):
        assert modelstore.files_of({"path": path}, store.folder) == []


def test_removing_one_of_two_versions_leaves_the_other(store):
    store.run("add", REPO)
    store.run("add", REPO, "--quant", "Q8_0")
    assert [p.name for p in modelstore.files_of({"path": f"{REPO}/Clef-Q8_0.gguf"}, store.folder)] == ["Clef-Q8_0.gguf"]


def test_ollama_and_other_machines_say_what_to_do(store, cfg, monkeypatch):
    monkeypatch.setattr(ctl, "_on_this_mac", lambda cfg_: False)
    assert "another machine" in store.run("discover")[2]
    monkeypatch.setattr(ctl, "_is_ollama", lambda cfg_: True)
    assert "ollama pull" in store.run("add", REPO)[2]


def test_unload_takes_it_out_of_this_macs_memory_only(store, monkeypatch):
    unloaded = lambda: [c[2] for c in store.calls if c[1] == "unload"]  # noqa: E731
    own = {"modelKey": "clef-flash", "identifier": "my-clef-flash", "status": "idle"}
    far = {"modelKey": "clef-flash", "identifier": "clef-flash", "deviceIdentifier": "d1", "status": "generating"}
    store.held = [own, far, {"modelKey": "chat", "identifier": "chat"}]
    code, out, _ = store.run("unload", "clef-flash")  # the default one too, and without a question
    assert code == 0 and "left memory" in out and unloaded() == [own["identifier"]]
    store.calls.clear()
    store.held = [{**own, "status": "generating"}]
    code, _, err = store.run("unload", "clef-flash")
    assert code == 1 and "answering now" in err
    store.held = [far]
    code, _, err = store.run("unload", "clef-flash")
    assert code == 1 and "on another computer" in err
    store.held = [far, {"modelKey": "clef-flash", "identifier": "clef-flash", "status": "idle"}]
    code, _, err = store.run("unload", "clef-flash")
    assert code == 1 and "cannot tell them apart" in err
    store.held = []
    code, out, _ = store.run("unload", "clef-flash")
    assert code == 0 and "is not in memory" in out
    store.held = None  # LM Studio gives no list
    assert store.run("unload", "clef-flash")[0] == 1
    assert store.calls == []


def test_load_and_unload_ask_ollama_too(store, monkeypatch):
    asked = []
    monkeypatch.setattr(ctl, "_is_ollama", lambda cfg_: True)
    monkeypatch.setattr(ctl, "_ollama_ask", lambda url, name, *a, **more: asked.append((name, more)) or name == "clef")
    assert store.run("unload", "clef")[0] == 0 and store.run("unload", "other")[0] == 1
    assert store.run("load", "clef")[0] == 0
    assert asked == [("clef", {"keep_alive": 0}), ("other", {"keep_alive": 0}), ("clef", {})] and store.calls == []


PROGRAM = """
import sys
from pathlib import Path
from decisionserver import ctl, modelstore
modelstore.HUB, modelstore.LOCK_FOLDER = sys.argv[1], Path(sys.argv[2])
ctl.engine_listing = lambda cfg: []
ctl._on_this_mac = lambda cfg: True
sys.exit(ctl.main(["models", "add", "ggml-org/Clef-GGUF", "--json", "--config", sys.argv[3]]))
"""


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGKILL])
def test_a_stopped_add_leaves_lm_studio_alone_and_is_continued(store, cfg, tmp_path, sig):
    store.hub.slow = threading.Event()
    p = subprocess.Popen([sys.executable, "-c", PROGRAM, store.hub.url, str(tmp_path), str(cfg.base)], text=True,
                         env=os.environ | {"HOME": str(store.home)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    seen = ""
    while "  51%" not in seen:
        line = p.stderr.readline()
        assert line, seen
        seen += line
    p.send_signal(sig)
    out, _ = p.communicate(timeout=10)
    if sig != signal.SIGKILL:
        assert p.returncode == 1 and json.loads(out)["error"]["code"] == "interrupted"
    assert not (store.folder / REPO).exists() and list(modelstore.leftovers()) == [REPO]
    store.hub.slow.set()
    store.hub.ranges.clear()
    assert store.run("add", REPO)[0] == 0 and store.hub.ranges[0] > 0  # goes on where it stopped
    assert (store.folder / REPO / "Clef-Q4_K_M.gguf").read_bytes() == MODEL


def test_clean_deletes_only_unfinished_downloads(store):
    part = modelstore._partial(REPO)
    part.mkdir(parents=True)
    (part / "x").write_bytes(b"1" * 10_000_000)
    assert store.run("clean")[0] == 1 and part.exists()
    assert store.run("clean", "--yes")[0] == 0 and not part.exists() and (store.folder / "someone").exists()
    assert "nothing to clean" in store.run("clean", "--yes")[1]


def test_a_model_that_is_too_new_says_when_it_can_be_added(store):
    store.hub.young = True
    code, obj, _ = store.run("add", REPO, "--json")
    day = (NOW + dt.timedelta(days=6)).strftime("%Y-%m-%d")
    assert code == 1 and obj["error"]["code"] == "too_new" and f"from {day}" in obj["error"]["message"]
    assert not (store.folder / REPO).exists()


def test_the_default_can_be_changed_and_the_old_one_removed(store, cfg, monkeypatch):
    from decisionserver.config import load_config
    store.run("add", REPO)
    monkeypatch.setattr(ctl, "models_json", lambda c: ({"models": [
        {"name": "clef-flash", "kind": "decision"}, {"name": "clef", "kind": "decision"}, {"name": "chat", "kind": "llm"}]}, None))
    local = cfg.base.with_name("config.local.toml")
    local.write_text("# mine\n[backend]  # LM Studio\ntimeout_s = 9\n[client]\n")
    local.chmod(0o640)
    code, out, _ = store.run("default", "clef")
    assert code == 0 and "instead of clef-flash" in out and load_config(cfg.base).backend.default_model == "clef"
    assert local.read_text() == '# mine\n[backend]  # LM Studio\ndefault_model = "clef"\ntimeout_s = 9\n[client]\n'
    assert local.stat().st_mode & 0o777 == 0o640
    assert "already the default" in store.run("default", "clef")[1]
    assert "not a decision model" in store.run("default", "chat")[2] and "no model named" in store.run("default", "nope")[2]
    assert store.run("remove", "clef-flash", "--yes")[0] == 0 and store.run("remove", "clef", "--yes")[0] == 1
    monkeypatch.setenv("DECISION_MODEL", "clef")
    before = local.read_text()
    code, _, err = store.run("default", "clef-flash")
    assert code == 1 and "DECISION_MODEL" in err and local.read_text() == before


def test_what_can_become_the_default(store, cfg):
    store.run("add", REPO)
    out = ctl._with_engine(cfg, [{"name": n, "kind": k, "default": n == "clef-flash", "loaded": None, "removable": False}
                                 for n, k in (("clef-flash", "decision"), ("clef", "decision"), ("chat", "llm"))])
    assert [m["can_default"] for m in out["models"]] == [[], [{"title": "decisions"}], []]
