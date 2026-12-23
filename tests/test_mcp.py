"""The MCP server over real HTTP: tools, auth, pass-through, errors, health, logging."""

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from decisionserver.server import build_server
from decisionserver.mcpclient import ClientError, Endpoint, call_tool, list_tools
from tests.conftest import FRENCH

CRITERIA = {"billing": "payments, refunds, double charges", "technical": "bugs", "sales": "pricing"}


def test_lists_the_five_tools_with_usable_descriptions(endpoint):
    tools = {t["name"]: t["description"] for t in list_tools(endpoint)}
    assert set(tools) == {"decide", "decide_noul", "decide_choice", "decide_score", "models"}
    for name, desc in tools.items():
        assert len(desc) > 120, name
    assert "instructions" in tools["decide"] and "criteria" in tools["decide_choice"]


def test_choice_returns_backend_answer_unchanged_plus_latency(endpoint, fake_backend):
    r = call_tool(endpoint, "decide_choice", {"state": FRENCH, "instructions": "Route this message",
                                              "criteria": CRITERIA, "id": "route"})
    assert r["model"] == "clef-flash" and isinstance(r["latency_ms"], (int, float))
    assert r["response"]["answers"]["route"]["choice"] == "billing"
    assert r["response"]["answers"]["route"]["probabilities"]["billing"] == 0.963
    sent = json.loads(fake_backend.requests[-1].content)
    assert sent["questions"] == {"route": {"type": "choice", "instructions": "Route this message", "criteria": CRITERIA}}


def test_score_and_noul_build_single_questions(endpoint, fake_backend):
    call_tool(endpoint, "decide_score", {"state": "s", "instructions": "How urgent?", "criteria": ["low", "mid", "high"]})
    assert json.loads(fake_backend.requests[-1].content)["questions"] == {
        "score": {"type": "score", "instructions": "How urgent?", "criteria": ["low", "mid", "high"]}}
    call_tool(endpoint, "decide_noul", {"state": "s", "instructions": "Existing customer?"})
    assert json.loads(fake_backend.requests[-1].content)["questions"] == {
        "answer": {"type": "noul", "instructions": "Existing customer?"}}


def test_decide_full_request_with_object_state(endpoint, fake_backend):
    qs = {"route": {"type": "choice", "instructions": "Route", "criteria": CRITERIA},
          "urgency": {"type": "score", "instructions": "Urgency", "criteria": ["low", "high"]},
          "customer": {"type": "noul", "instructions": "Existing customer?"}}
    r = call_tool(endpoint, "decide", {"state": {"subject": "Double charge", "body": FRENCH}, "questions": qs})
    assert set(r["response"]["answers"]) == {"route", "urgency", "customer"}
    sent = json.loads(fake_backend.requests[-1].content)
    assert sent == {"model": "clef-flash", "state": {"subject": "Double charge", "body": FRENCH}, "questions": qs}


def test_invalid_request_is_a_tool_error_and_not_sent(endpoint, fake_backend):
    with pytest.raises(ClientError, match=r"\[invalid_request\].*instructions is required"):
        call_tool(endpoint, "decide", {"state": "s", "questions": {"q": {"type": "noul"}}})
    assert [r for r in fake_backend.requests if r.url.path == "/v1/systemone"] == []


def test_backend_down_is_a_clear_tool_error(endpoint, fake_backend):
    fake_backend.mode = "down"
    with pytest.raises(ClientError, match=r"\[backend_unreachable\] cannot connect"):
        call_tool(endpoint, "decide_noul", {"state": "s", "instructions": "i"})


def test_unknown_model_is_a_clear_tool_error(endpoint):
    with pytest.raises(ClientError, match=r"\[model_not_found\]"):
        call_tool(endpoint, "decide_noul", {"state": "s", "instructions": "i", "model": "some-chat-model"})


def test_models_tool(endpoint):
    r = call_tool(endpoint, "models", {})
    assert r["default_model"] == "clef-flash" and r["response"]["data"][0]["id"] == "clef-flash"


def test_no_token_wrong_token_refused(server):
    base, _ = server
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    hdrs = {"Accept": "application/json, text/event-stream"}
    assert httpx.post(base + "/mcp", json=body, headers=hdrs).status_code == 401
    r = httpx.post(base + "/mcp", json=body, headers={**hdrs, "Authorization": "Bearer dm-nope"})
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
    with pytest.raises(ClientError, match="refused the token"):
        list_tools(Endpoint(url=base + "/mcp", token="dm-nope"))


def test_revoked_token_stops_working_without_restart(server, store):
    base, _ = server
    t = store.add("short-lived")
    ep = Endpoint(url=base + "/mcp", token=t)
    assert list_tools(ep)
    store.revoke("short-lived")
    with pytest.raises(ClientError, match="refused"):
        list_tools(ep)


def test_foreign_host_header_rejected(server):
    base, token = server
    r = httpx.post(base + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {token}", "Host": "evil.example:8110",
                            "Accept": "application/json, text/event-stream"})
    assert r.status_code in (400, 403, 421)


def test_extra_allowed_host(cfg, store, fake_backend):
    import threading, time, uvicorn
    from decisionserver.backend import Backend
    from decisionserver.server import create_app
    from tests.conftest import free_port
    cfg.server.allowed_hosts = ["127.0.0.1", "decision"]
    cfg.server.port = free_port()
    token = store.add("relay")
    app = create_app(cfg, backend=Backend(cfg.backend, transport=httpx.MockTransport(fake_backend)), store=store)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.server.port, log_config=None))
    threading.Thread(target=srv.run, daemon=True).start()
    base = f"http://127.0.0.1:{cfg.server.port}"
    for _ in range(100):
        try:
            httpx.get(base + "/health", timeout=1); break
        except httpx.HTTPError:
            time.sleep(0.05)
    hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        assert httpx.post(base + "/mcp", json=body, headers={**hdrs, "Host": "decision:8110"}).status_code == 200
        assert httpx.post(base + "/mcp", json=body, headers={**hdrs, "Host": "other:8110"}).status_code in (400, 403, 421)
    finally:
        srv.should_exit = True


def test_health_is_open_and_reports_backend(server, fake_backend):
    base, _ = server
    h = httpx.get(base + "/health").json()
    assert h["status"] == "ok" and h["default_model"] == "clef-flash" and h["backend"]["authorized"] is True
    fake_backend.mode = "down"
    assert httpx.get(base + "/health").json()["backend"] == {"reachable": False, "error": "backend_unreachable"}


def test_log_names_consumer_never_token_key_or_content(endpoint, caplog):
    caplog.set_level(logging.INFO, logger="decisionserver")
    call_tool(endpoint, "decide_choice", {"state": FRENCH, "instructions": "Route", "criteria": CRITERIA})
    text = caplog.text
    assert "consumer=tester tool=decide_choice model=clef-flash questions=1 outcome=ok" in text
    assert endpoint.token not in text and "test-backend-key" not in text
    assert "débité" not in text and "Route" not in text


def test_the_apps_field_texts_are_about_fields_that_exist(cfg):
    mcp = json.loads((Path(__file__).parents[1] / "orion-tool.json").read_text())["mcp"]
    texts = mcp["help"]
    tools = asyncio.run(build_server(cfg).list_tools())
    fields = {f"{n}.{f}" for t in tools for n in (t.name, "*") for f in t.model_dump(by_alias=True)["inputSchema"]["properties"]}
    assert set(texts) <= fields
    required = {f"{t.name}.{f}" for t in tools for f in t.model_dump(by_alias=True)["inputSchema"].get("required", [])}
    assert set(mcp["hide"]) <= fields - required
    assert set(mcp["advanced"]) <= {t.name for t in tools}
