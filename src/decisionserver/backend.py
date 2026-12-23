"""The decision backend: any server implementing the Jev decision API,

  POST {url}{decide_path}   {"model": ..., "state": ..., "questions": {id: {...}, ...}}

LM Studio by default. Answers are returned exactly as the backend sent them; this module only
validates the request shape, adds the backend's API key, measures latency and turns transport
failures into errors an agent can act on."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import BackendConfig

QUESTION_TYPES = ("noul", "choice", "score")


class BackendError(Exception):
    """A failure with a stable code and a message that says what to do about it."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status

    def as_text(self) -> str:
        return f"[{self.code}] {self.message}"


class RequestError(ValueError):
    """The decision request itself is malformed (never sent to the backend)."""


# --- request validation -------------------------------------------------------------------------

def validate_request(state: Any, questions: Any) -> None:
    """Check the parts every Jev backend requires; anything else passes through unchanged."""
    if not isinstance(state, (str, dict, list)) and state is not None:
        raise RequestError("state must be a string, or a JSON object or array")
    if not state or (isinstance(state, str) and not state.strip()):
        raise RequestError("state is required: the text (or a non-empty object) the questions are asked about")
    if not isinstance(questions, dict) or not questions:
        raise RequestError('questions must be a non-empty object: {"<id>": {"type": ..., "instructions": ...}}')
    for qid, q in questions.items():
        where = f"questions[{qid!r}]"
        if not isinstance(qid, str) or not qid.strip():
            raise RequestError("every question needs a non-empty string id (its key in questions)")
        if not isinstance(q, dict):
            raise RequestError(f"{where} must be an object")
        qtype = q.get("type")
        if qtype not in QUESTION_TYPES:
            raise RequestError(f"{where}.type must be one of {', '.join(QUESTION_TYPES)} (got {qtype!r})")
        instr = q.get("instructions")
        if not isinstance(instr, str) or not instr.strip():
            raise RequestError(f"{where}.instructions is required for every question type: "
                               "say in plain words what is being decided")
        criteria = q.get("criteria")
        if qtype == "choice":
            if not isinstance(criteria, dict) or len(criteria) < 2:
                raise RequestError(f"{where}.criteria must be an object with at least two options: "
                                   '{"<label>": "<when to pick it>", ...}')
            for label, desc in criteria.items():
                if not label.strip():
                    raise RequestError(f"{where}.criteria: every label must be a non-empty string")
                if not isinstance(desc, str) or not desc.strip():
                    raise RequestError(f"{where}.criteria[{label!r}] needs a description (a non-empty string)")
        elif qtype == "score":
            if not isinstance(criteria, list) or len(criteria) < 2:
                raise RequestError(f"{where}.criteria must be an array of at least two levels, ordered from "
                                   "lowest to highest")
            if not all(isinstance(c, str) and c.strip() for c in criteria):
                raise RequestError(f"{where}.criteria: every level must be a non-empty string describing it")
        elif criteria is not None and qtype == "noul":
            raise RequestError(f"{where}: a noul question takes no criteria")


# --- client -------------------------------------------------------------------------------------

@dataclass
class Result:
    model: str
    latency_ms: float
    response: Any  # the backend's JSON, unchanged
    loaded_model: bool = False  # True when this call had to ask the backend to load the model

    def as_dict(self) -> dict:
        out = {"model": self.model, "latency_ms": round(self.latency_ms, 1), "response": self.response}
        if self.loaded_model:
            out["loaded_model"] = True
        return out


_NOT_LOADED = ("not loaded", "no models loaded", "no model loaded", "model is not loaded", "load the model",
               "failed to load", "model_not_loaded")
# Phrases that name a missing MODEL. A bare "not found" is not one: a server without the decision
# endpoint answers 404 "Not Found" too, and that must be reported as endpoint_not_found.
_NOT_FOUND = re.compile(r"\bmodel\b.{0,200}\b(not found|does not exist|not available)\b|unknown model|"
                        r"no such model|model_not_found|invalid model identifier")


def _error_text(body: bytes) -> str:
    try:
        data = json.loads(body)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            return str(err.get("message") or err.get("code") or err)[:500]
        return str(err)[:500]
    except Exception:
        return body.decode("utf-8", "replace")[:500]


class Backend:
    def __init__(self, cfg: BackendConfig, transport: httpx.AsyncBaseTransport | None = None):
        self.cfg = cfg
        self._transport = transport  # tests pass a mock transport
        # Models that answered since this server started: they are loaded, so a decision gets
        # timeout_s. Any other model may be loaded just in time by the backend: load_timeout_s.
        self._warm: set[str] = set()
        # One load at a time per model: concurrent first calls must not each ask the backend to
        # load it (LM Studio can load a second copy).
        self._load_locks: dict[str, asyncio.Lock] = {}
        self._loads: dict[str, int] = {}  # load attempts per model
        self._load_errors: dict[str, BackendError] = {}  # the last load attempt failed: why

    def _client(self, read_timeout: float) -> httpx.AsyncClient:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            key = self.cfg.api_key()
        except ValueError as e:  # KeyFormatError: never quote the key
            raise BackendError("backend_auth", str(e)) from None
        except (OSError, UnicodeDecodeError) as e:
            raise BackendError("backend_auth", f"cannot read the backend API key file {self.cfg.api_key_file} "
                               f"({getattr(e, 'strerror', None) or type(e).__name__}); fix its permissions, or "
                               "delete it and store the key again with `decidectl backend-key`") from None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        timeout = httpx.Timeout(read_timeout, connect=self.cfg.connect_timeout_s)
        # trust_env=False: no proxy from the environment or the macOS settings. The API key and
        # the state go to the configured backend only.
        return httpx.AsyncClient(base_url=self.cfg.url, headers=headers, timeout=timeout,
                                 transport=self._transport, follow_redirects=False, trust_env=False)

    async def _send(self, method: str, path: str, payload: dict | None, read_timeout: float) -> httpx.Response:
        try:
            async with self._client(read_timeout) as c:
                return await c.request(method, path, json=payload)
        except httpx.ConnectError:
            raise BackendError("backend_unreachable",
                               f"cannot connect to the decision backend at {self.cfg.url}. Is it running? "
                               "(LM Studio: open the app or run `lms server start`; the server must be on)") from None
        except httpx.TimeoutException:
            raise BackendError("backend_timeout",
                               f"the decision backend did not answer within {read_timeout:g} s. The model may "
                               "still be loading or the machine is busy: retry in a moment, or raise "
                               "[backend] timeout_s / load_timeout_s") from None
        except httpx.HTTPError as e:
            # The type only: an httpx message can quote request headers, the API key among them.
            raise BackendError("backend_unreachable",
                               f"request to the decision backend failed ({type(e).__name__})") from None

    def _raise_for(self, r: httpx.Response, model: str, path: str | None = None) -> None:
        if r.status_code < 400:
            return
        text = _error_text(r.content).rstrip(". ")
        low = text.lower()
        if r.status_code in (401, 403):
            raise BackendError("backend_auth",
                               ("the decision backend refused this server's API key"
                                if "authorization" in r.request.headers else
                                "the decision backend needs an API key and none is stored")
                               + f" (HTTP {r.status_code}). Store the right key with `decidectl backend-key` "
                               "(it is read on every request, no restart needed).", r.status_code)
        if any(s in low for s in _NOT_LOADED):
            raise BackendError("model_not_loaded",
                               f"model {model!r} is not loaded in the backend: {text}. Load it (LM Studio: "
                               f"`lms load {model}`, or turn on just-in-time model loading), then retry.",
                               r.status_code)
        if _NOT_FOUND.search(low):
            raise BackendError("model_not_found",
                               f"the backend has no model {model!r}: {text}. Call the `models` tool for the "
                               "names it knows; it must be a decision model, not a chat model.", r.status_code)
        if r.status_code == 404:
            raise BackendError("endpoint_not_found",
                               f"the backend has no {path or self.cfg.decide_path} endpoint (HTTP 404: {text}). It must "
                               "implement the Jev decision API (LM Studio 0.4.26 or later).", r.status_code)
        if 400 <= r.status_code < 500:
            raise BackendError("bad_request", f"the backend rejected the request (HTTP {r.status_code}): {text}",
                               r.status_code)
        raise BackendError("backend_error", f"the backend failed (HTTP {r.status_code}): {text}", r.status_code)

    @staticmethod
    def _json(r: httpx.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            raise BackendError("backend_error", "the backend answered with something other than JSON: "
                               + r.text[:200]) from None

    async def load_model(self, model: str) -> None:
        if not self.cfg.load_path:
            raise BackendError("model_not_loaded", f"model {model!r} is not loaded and no [backend] load_path "
                               "is configured to load it")
        r = await self._send("POST", self.cfg.load_path, {"model": model}, self.cfg.load_timeout_s)
        if r.status_code >= 400:
            raise BackendError("model_load_failed",
                               f"the backend could not load {model!r} (HTTP {r.status_code}): "
                               f"{_error_text(r.content).rstrip('. ')}",
                               r.status_code)

    async def decide(self, state: Any, questions: dict, model: str | None = None) -> Result:
        validate_request(state, questions)
        if model is not None and not isinstance(model, str):
            raise RequestError("model must be a string")
        model = (model or "").strip() or self.cfg.default_model
        payload = {"model": model, "state": state, "questions": questions}
        started = time.perf_counter()
        # A model that has not answered yet may be loaded just in time by this request: allow for it.
        timeout = self.cfg.timeout_s if model in self._warm else self.cfg.load_timeout_s
        loaded = False
        seen = self._loads.get(model, 0)  # loads finished before this call's first request
        try:
            r = await self._send("POST", self.cfg.decide_path, payload, timeout)
            try:
                self._raise_for(r, model)
            except BackendError as e:
                if e.code != "model_not_loaded" or not self.cfg.load_path:
                    raise
                async with self._load_locks.setdefault(model, asyncio.Lock()):
                    if self._loads.get(model, 0) == seen:  # no load attempt since this call started
                        try:
                            await self.load_model(model)
                            self._load_errors.pop(model, None)
                            loaded = True
                        except BackendError as failed:
                            self._load_errors[model] = failed
                            raise
                        finally:
                            self._loads[model] = self._loads.get(model, 0) + 1
                    elif model in self._load_errors:  # the load this call waited for failed
                        raise self._load_errors[model]
                r = await self._send("POST", self.cfg.decide_path, payload, self.cfg.timeout_s)
                self._raise_for(r, model)
            response = self._json(r)
        except BackendError:
            self._warm.discard(model)  # unloaded or restarted, perhaps: the next call allows for a load
            raise
        self._warm.add(model)
        return Result(model=model, latency_ms=(time.perf_counter() - started) * 1000,
                      response=response, loaded_model=loaded)

    async def models(self) -> Result:
        started = time.perf_counter()
        r = await self._send("GET", self.cfg.models_path, None, self.cfg.timeout_s)
        self._raise_for(r, self.cfg.default_model, self.cfg.models_path)
        return Result(model=self.cfg.default_model, latency_ms=(time.perf_counter() - started) * 1000,
                      response=self._json(r))

    async def probe(self) -> dict:
        """For /health: can we reach the backend, and does it accept our key? Never raises."""
        try:
            r = await self._send("GET", self.cfg.models_path, None, min(5.0, self.cfg.timeout_s))
        except BackendError as e:
            if e.code == "backend_auth":  # the key could not be read or used: nothing was sent
                return {"reachable": None, "authorized": False, "error": e.code}
            return {"reachable": False, "error": e.code}
        except Exception as e:  # noqa: BLE001 - /health must answer
            return {"reachable": False, "error": f"probe_failed ({type(e).__name__})"}
        if r.status_code in (401, 403):
            return {"reachable": True, "authorized": False, "error": "backend_auth"}
        # Only a successful answer counts: a redirect (to a login page, say) is not followed, so
        # the real calls would fail.
        return {"reachable": True, "authorized": 200 <= r.status_code < 300, "http_status": r.status_code}
