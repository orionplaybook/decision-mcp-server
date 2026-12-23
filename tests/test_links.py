"""LM Link (specs 0032 and 0036): LM Studio chooses the copy that answers; `decidectl` tells this Mac's
copies from the other computers'. LM Studio is a stand-in: `lms` never runs."""

import asyncio
import json

import httpx
import pytest

from decisionserver import ctl, links
from decisionserver.backend import Backend

URL = "http://127.0.0.1:1234"
PATH = "ggml-org/Clef-Flash-GGUF/Clef-Flash-Q4_K_M.gguf"


def row(name, device=None, identifier=None, **more):
    return {"type": "decision", "modelKey": name, "path": f"{device}:{PATH}" if device else PATH, "sizeBytes": 1024 ** 3,
            "deviceIdentifier": device} | ({"identifier": identifier} if identifier else {}) | more


@pytest.fixture
def studio(monkeypatch):
    class Studio:
        ls, ps, asked, on, refusal = [row("clef-flash"), row("clef-flash", "d1")], [], [], True, None
    s = Studio()
    s.ps, s.asked = [], []

    def run(*args, timeout=0):
        s.asked.append(args)
        if args[0] != "load":
            return 0, json.dumps({"ls": s.ls, "ps": s.ps}[args[0]])
        if s.refusal and (s.refusal[0] is None or s.refusal[0] in args):
            return 1, s.refusal[1]
        s.ps.append(row("clef-flash", None, args[args.index("--identifier") + 1]))
        return 0, "Model loaded successfully"
    monkeypatch.setattr(links, "_answers", lambda url: s.on)
    monkeypatch.setattr(links, "_run", run)
    s.loads = lambda: [a for a in s.asked if a[0] == "load"]
    return s


def why(name="clef-flash"):
    with pytest.raises(links.LoadFailed) as e:
        links.load(URL, name, 5)
    return str(e.value)


def test_a_decision_asks_for_the_plain_name_and_never_runs_lms(cfg, studio):
    """Other programs share the model under this name; which copy answers is LM Studio's choice."""
    sent = []

    def answer(r):
        sent.append(json.loads(r.content)["model"])
        return httpx.Response(200, json={"answers": {}})
    b = Backend(cfg.backend, transport=httpx.MockTransport(answer))
    for _ in range(2):
        asyncio.run(b.decide("x", {"a": {"type": "noul", "instructions": "Is this about billing?"}}))
    assert sent == ["clef-flash"] * 2 and studio.asked == []


@pytest.mark.parametrize("linked", [True, False])
def test_load_puts_this_macs_copy_in_memory_under_its_plain_name(studio, linked):
    if not linked:
        studio.ls = [row("clef-flash")]
    assert links.load(URL, "clef-flash", 5) and not links.load(URL, "clef-flash", 5)
    (args,) = studio.loads()
    assert args == ("load", PATH, "--local", "--exact", "--identifier", "clef-flash", "--ttl", "900", "-y")


def test_load_adds_no_second_copy_when_another_computer_has_it_in_memory(studio):
    studio.ps = [row("clef-flash", "d1", "clef-flash")]
    assert "in memory on another computer" in why() and studio.loads() == []


def test_load_with_an_lms_without_the_hidden_options(studio):
    studio.refusal = ("--local", "error: unknown option '--local'")
    assert "could not be told" in why() and len(studio.loads()) == 1  # a plain load could be the other computer's
    studio.ls = [row("clef-flash")]
    assert links.load(URL, "clef-flash", 5)
    assert studio.loads()[-1][:4] == ("load", "clef-flash", "--identifier", "clef-flash")


def test_load_says_why_not(studio):
    studio.refusal = (None, "Error: insufficient system resources")
    assert "insufficient" in why()
    studio.ls = [row("clef-flash", "d1")]
    assert "only on another computer" in why()
    studio.ls = []
    assert "no such model" in why()
    studio.on = False
    studio.asked.clear()
    assert "does not answer" in why() and studio.asked == []  # `lms` could start LM Studio


def test_decidectl_models_load(cfg, studio, monkeypatch, capsys):
    monkeypatch.setattr(ctl, "_on_this_mac", lambda c: True)
    run = lambda name: (ctl.main(["models", "load", name, "--config", str(cfg.base)]), *capsys.readouterr())  # noqa: E731
    code, out, _ = run("clef-flash")
    assert code == 0 and "15 minutes" in out
    assert "already in memory" in run("clef-flash")[1]
    code, _, err = run("nope")
    assert code == 1 and "nope was not loaded" in err


@pytest.fixture
def listed(cfg, monkeypatch, capsys):
    """decidectl's answers with these `lms` rows."""
    def use(*argv, ls=(), ps=(), names=("clef-flash",)):
        monkeypatch.setattr(ctl, "_launchd", lambda: ("not_loaded", None))
        monkeypatch.setattr(ctl, "_on_this_mac", lambda c: True)
        monkeypatch.setattr(ctl, "_lms_command", lambda: "/fake/lms")
        monkeypatch.setattr(ctl, "_quick_backend", lambda c: Backend(c.backend, transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": [{"id": n} for n in names]}))))
        said = {"ls": list(ls), "ps": list(ps), "link": {"peers": [{"deviceIdentifier": "d1", "deviceName": "Desk Mac"}]}}
        monkeypatch.setattr(ctl, "_quick_run", lambda a, deadline: json.dumps(said[a[1]]) if a[0] == "/fake/lms" else None)
        assert ctl.main([*argv, "--json", "--config", str(cfg.base)]) == 0
        return json.loads(capsys.readouterr().out)
    return use


def test_the_list_describes_this_macs_copy(listed):
    both = [row("clef-flash"), row("clef-flash", "d1", sizeBytes=5 * 1024 ** 3)]
    out = listed("models", "list", ls=both)
    m, = out["models"]
    assert m["loaded"] is False and m["size_gb"] == 1.0 and "details" not in m
    assert out["figures"][0]["value"] == "Not loaded"
    out = listed("models", "list", ls=both, ps=[row("clef-flash", "d1", "clef-flash")])
    assert out["models"][0]["loaded"] is False  # not in this Mac's memory, and decisions run where it is
    assert out["figures"][0]["value"] == "Elsewhere" and "decisions run there" in out["figures"][0]["help"]
    m, = listed("models", "list", ls=both, ps=[row("clef-flash", None, "clef-flash")])["models"]
    assert m["loaded"] is True


def test_the_list_and_status_name_the_other_computer(listed):
    far = dict(ls=[row("clef-flash", "d1"), row("clef", "d1")], ps=[row("clef-flash", "d1", "clef-flash")], names=("clef-flash", "clef"))
    out = listed("models", "list", **far)
    assert [m["details"] for m in out["models"]] == [{"device": "Desk Mac"}] * 2
    assert out["models"][0]["loaded"] is True and out["models"][1]["removable"] is False
    assert out["figures"][0]["value"] == "Elsewhere" and "Desk Mac" in out["figures"][0]["help"]
    s = listed("status", **far)
    assert s["details"]["backend"]["device"] == "Desk Mac"
    assert "device" not in listed("status", ls=[row("clef-flash"), row("clef-flash", "d1")])["details"]["backend"]
    assert ctl._elsewhere_message("Desk Mac") == "Running; decisions run on Desk Mac."
    assert len(ctl._elsewhere_message("A computer with a very long name")) <= 45
