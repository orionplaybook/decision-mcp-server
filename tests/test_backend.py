"""Backend client: request validation, pass-through, error mapping, on-demand loading."""

import asyncio

import httpx
import pytest

from decisionserver.backend import Backend, BackendError, RequestError, validate_request

CHOICE = {"route": {"type": "choice", "instructions": "Route it", "criteria": {"billing": "money", "technical": "bugs"}}}


def run(coro):
    return asyncio.run(coro)


def backend(cfg, fake):
    return Backend(cfg.backend, transport=httpx.MockTransport(fake))


def test_passes_request_and_answer_through_unchanged(cfg, fake_backend):
    r = run(backend(cfg, fake_backend).decide("texte", CHOICE))
    sent = fake_backend.requests[-1]
    assert sent.url.path == "/v1/systemone"
    assert sent.headers["authorization"] == "Bearer test-backend-key"
    import json
    assert json.loads(sent.content) == {"model": "clef-flash", "state": "texte", "questions": CHOICE}
    assert r.response["answers"]["route"]["probabilities"]["billing"] == 0.963
    assert r.response["usage"] == {"input_tokens": 42, "output_tokens": 0}
    assert r.as_dict()["latency_ms"] >= 0 and r.model == "clef-flash"


def test_model_override(cfg, fake_backend):
    with pytest.raises(BackendError) as e:
        run(backend(cfg, fake_backend).decide("x", CHOICE, model="chat-model"))
    assert e.value.code == "model_not_found" and "models" in e.value.message


@pytest.mark.parametrize("mode,code", [("down", "backend_unreachable"), ("slow", "backend_timeout"),
                                       ("auth", "backend_auth")])
def test_backend_failures_have_clear_codes(cfg, fake_backend, mode, code):
    fake_backend.mode = mode
    with pytest.raises(BackendError) as e:
        run(backend(cfg, fake_backend).decide("x", CHOICE))
    assert e.value.code == code


def test_missing_key_is_reported_as_auth(cfg, fake_backend, monkeypatch):
    cfg.backend.api_key_file.unlink()
    with pytest.raises(BackendError) as e:
        run(backend(cfg, fake_backend).decide("x", CHOICE))
    assert e.value.code == "backend_auth"
    assert "authorization" not in fake_backend.requests[-1].headers


def test_env_key_wins_over_file(cfg, fake_backend, monkeypatch):
    monkeypatch.setenv("DECISION_BACKEND_API_KEY", "wrong")
    with pytest.raises(BackendError):
        run(backend(cfg, fake_backend).decide("x", CHOICE))
    assert fake_backend.requests[-1].headers["authorization"] == "Bearer wrong"


def test_not_loaded_model_is_loaded_then_retried(cfg, fake_backend):
    fake_backend.mode, fake_backend.loaded = "not_loaded", False
    r = run(backend(cfg, fake_backend).decide("x", CHOICE))
    paths = [q.url.path for q in fake_backend.requests]
    assert paths == ["/v1/systemone", "/api/v1/models/load", "/v1/systemone"]
    assert r.loaded_model and r.as_dict()["loaded_model"] is True


def test_not_loaded_without_load_path_explains(cfg, fake_backend):
    cfg.backend.load_path = ""
    fake_backend.mode, fake_backend.loaded = "not_loaded", False
    with pytest.raises(BackendError) as e:
        run(backend(cfg, fake_backend).decide("x", CHOICE))
    assert e.value.code == "model_not_loaded" and "lms load clef-flash" in e.value.message


def test_endpoint_missing(cfg):
    b = Backend(cfg.backend, transport=httpx.MockTransport(
        lambda r: httpx.Response(404, json={"error": "Unexpected endpoint or method. (POST /v1/systemone)"})))
    with pytest.raises(BackendError) as e:
        run(b.decide("x", CHOICE))
    assert e.value.code == "endpoint_not_found"


def test_non_json_answer(cfg):
    b = Backend(cfg.backend, transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")))
    with pytest.raises(BackendError) as e:
        run(b.decide("x", CHOICE))
    assert e.value.code == "backend_error"


def test_probe(cfg, fake_backend):
    assert run(backend(cfg, fake_backend).probe()) == {"reachable": True, "authorized": True, "http_status": 200}
    fake_backend.mode = "down"
    assert run(backend(cfg, fake_backend).probe()) == {"reachable": False, "error": "backend_unreachable"}
    fake_backend.mode = "auth"
    assert run(backend(cfg, fake_backend).probe())["error"] == "backend_auth"


@pytest.mark.parametrize("state,questions,msg", [
    ("", CHOICE, "state is required"),
    ("x", {}, "non-empty object"),
    ("x", {"q": {"type": "maybe", "instructions": "i"}}, "type must be one of"),
    ("x", {"q": {"type": "noul"}}, "instructions is required"),
    ("x", {"q": {"type": "noul", "instructions": "  "}}, "instructions is required"),
    ("x", {"q": {"type": "choice", "instructions": "i", "criteria": {"a": "x"}}}, "at least two"),
    ("x", {"q": {"type": "choice", "instructions": "i", "criteria": {"a": "x", "b": ""}}}, "needs a description"),
    ("x", {"q": {"type": "score", "instructions": "i", "criteria": {"a": "x"}}}, "at least two levels"),
    ("x", {"q": {"type": "noul", "instructions": "i", "criteria": ["a"]}}, "takes no criteria"),
])
def test_validation(state, questions, msg):
    with pytest.raises(RequestError, match=msg):
        validate_request(state, questions)


def test_validation_accepts_all_three_types_and_extra_fields():
    validate_request({"message": "hi", "channel": "email"}, {
        "a": {"type": "noul", "instructions": "i"},
        "b": {"type": "choice", "instructions": "i", "criteria": {"x": "1", "y": "2"}, "future_field": 1},
        "c": {"type": "score", "instructions": "i", "criteria": ["low", "high"]},
    })
