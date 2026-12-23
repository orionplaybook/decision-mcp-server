"""The MCP server: decision tools over Streamable HTTP at /mcp, bearer token per consumer,
unauthenticated GET /health. Tools return the backend's answers unchanged, plus latency."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from typing import Annotated, Any
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .backend import Backend, BackendError, RequestError
from .config import Config
from .tokens import TokenStore

log = logging.getLogger("decisionserver")
consumer_var: contextvars.ContextVar[str] = contextvars.ContextVar("consumer", default="?")

INSTRUCTIONS = """\
Local decision model. Use these tools instead of reasoning in prose whenever you need a fast,
calibrated, repeatable judgement about a piece of text: routing a message, classifying it,
rating it on a scale, or a yes/no check. The model reads `state` (the text, or a JSON object,
to judge) and answers each question with numbers, not prose, typically in well under a second.

- decide_choice: pick one label out of several (routing, intent, category).
- decide_score: place the state on an ordered scale (severity, urgency, quality).
- decide_noul: one yes/no-style judgement: a single number from 0 to 1.
- decide: several questions about the same state in one call (cheaper than separate calls).
- models: which decision models the backend has.

Every question needs `instructions`: one or two plain sentences saying what is being decided and
from whose point of view. Write criteria descriptions as the conditions under which each label
applies. Answers are probabilities between 0 and 1; treat a low `confidence` (or, for noul, a
value near 0.5) as "unsure" and fall back to asking or to your own judgement. The first call
after the backend restarts can take a few seconds while the model loads; later calls take a few
hundred milliseconds. The state is processed locally."""

STATE_DESC = ("The text to judge (a message, ticket, log line, document excerpt), or a JSON object "
              "with the facts the questions are about. Pass it verbatim; do not summarise it first.")
INSTR_DESC = ("Required. One or two plain sentences: what is being decided, for whom. Example: "
              "'Route this customer message to the team that should handle it.'")
MODEL_DESC = "Decision model name. Omit to use the server's default (see the `models` tool)."
ID_DESC = "Key under which the answer appears in the response's answers. Default shown."

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def _clean(value: Any, limit: int = 200) -> str:
    """A value fit for one log line: control characters escaped (no forged lines), length capped."""
    text = str(value)
    # C0 and C1 controls, DEL, and Unicode line/paragraph separators (U+0085, U+2028, U+2029).
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", lambda m: f"\\u{ord(m.group()):04x}", text)[:limit]


def _summary(response: Any) -> str:
    """Short, content-free description of a backend answer for the log."""
    if isinstance(response, dict):
        return "keys=" + ",".join(sorted(response)[:8])
    return type(response).__name__


def build_server(cfg: Config, backend: Backend | None = None) -> MCPServer:
    backend = backend or Backend(cfg.backend)
    mcp = MCPServer(name="decision-mcp-server", version=__version__, instructions=INSTRUCTIONS)

    async def run(tool: str, state: Any, questions: dict, model: str | None) -> dict:
        started = time.perf_counter()
        try:
            result = await backend.decide(state, questions, model)
        except RequestError as e:
            log.info("consumer=%s tool=%s outcome=invalid-request", consumer_var.get(), tool)
            raise ToolError(f"[invalid_request] {e}") from None
        except BackendError as e:
            log.warning("consumer=%s tool=%s model=%s outcome=%s ms=%.0f", consumer_var.get(), tool,
                        _clean(model or cfg.backend.default_model), e.code, (time.perf_counter() - started) * 1000)
            raise ToolError(e.as_text()) from None
        log.info("consumer=%s tool=%s model=%s questions=%d outcome=ok ms=%.0f %s", consumer_var.get(), tool,
                 _clean(result.model), len(questions), result.latency_ms, _clean(_summary(result.response)))
        if cfg.server.log_content:
            log.debug("content state=%s questions=%s response=%s", json.dumps(state, ensure_ascii=False)[:2000],
                      json.dumps(questions, ensure_ascii=False)[:2000],
                      json.dumps(result.response, ensure_ascii=False)[:2000])
        return result.as_dict()

    @mcp.tool(title="Several questions", annotations=READ_ONLY, description="""\
Ask the local decision model one or more questions about the same state in a single call (the
full Jev decision request). Use it when you need several judgements about one text, e.g. route
plus urgency plus "is this spam". Each entry of `questions` is keyed by an id you choose and has:
  {"type": "choice", "instructions": "...", "criteria": {"<label>": "<when it applies>", ...}}
  {"type": "score",  "instructions": "...", "criteria": ["<lowest>", ..., "<highest>"]}
  {"type": "noul",   "instructions": "..."}
`instructions` is required on every question. Returns {"model", "latency_ms", "response"}, where
`response` is the backend's JSON unchanged: {"answers": {<id>: ...}, "usage": {...}}, each answer
shaped as described in decide_choice, decide_score and decide_noul. Errors start with a code in
brackets, e.g. [model_not_loaded], [backend_unreachable], [invalid_request].""")
    async def decide(
        state: Annotated[str | dict[str, Any] | list[Any], Field(title="Text to judge", description=STATE_DESC)],
        questions: Annotated[dict[str, dict[str, Any]], Field(description=(
            "Questions keyed by id. Each: type (noul | choice | score), instructions (required), and "
            "criteria: an object label -> description for choice, an array ordered low to high for score."))],
        model: Annotated[str | None, Field(description=MODEL_DESC)] = None,
    ) -> dict[str, Any]:
        return await run("decide", state, questions, model)

    @mcp.tool(title="Choice", annotations=READ_ONLY, description="""\
Pick exactly one label for the state from a fixed set: routing, intent detection, categorising.
Give two or more labels in `criteria`, each with a description of when it applies; the model
returns a probability per label (they sum to about 1) and its confidence. Prefer this over asking
an LLM to "choose the best category". Example: state = a customer email, instructions = "Route
this message to the team that should handle it", criteria = {"billing": "payments, invoices,
refunds, double charges", "technical": "bugs, errors, outages", "sales": "pricing, plans, demos"}.
Returns {"model", "latency_ms", "response"}; the answer is response.answers[id] =
{"type": "choice", "choice": "<most probable label>", "probabilities": {"<label>": p, ...},
"confidence": c}. Act on "choice" when confidence is high (say above 0.8).""")
    async def decide_choice(
        state: Annotated[str | dict[str, Any] | list[Any], Field(title="Text to judge", description=STATE_DESC)],
        instructions: Annotated[str, Field(title="What to decide", description=INSTR_DESC)],
        criteria: Annotated[dict[str, str], Field(title="Options", description=(
            "Two or more options: label -> when this label applies. Labels are returned as given."))],
        model: Annotated[str | None, Field(description=MODEL_DESC)] = None,
        id: Annotated[str, Field(description=ID_DESC)] = "choice",
    ) -> dict[str, Any]:
        return await run("decide_choice", state, {id: {"type": "choice", "instructions": instructions,
                                                       "criteria": criteria}}, model)

    @mcp.tool(title="Score", annotations=READ_ONLY, description="""\
Place the state on an ordered scale: severity, urgency, sentiment, quality, risk. `criteria` is
an array of levels ordered from lowest to highest, each a short description of that level, e.g.
["not urgent: can wait a week", "soon: answer within a day", "urgent: answer within the hour",
"critical: service down or money lost"]. Returns {"model", "latency_ms", "response"}; the answer
is response.answers[id] = {"type": "score", "score": s, "legend": {"0": "<lowest>", ...},
"probabilities": {"0": p, ...}, "confidence": c}, where s is the expected level as a decimal
(0 = lowest; 1.47 means between levels 1 and 2, nearer 1) and probabilities are per level.""")
    async def decide_score(
        state: Annotated[str | dict[str, Any] | list[Any], Field(title="Text to judge", description=STATE_DESC)],
        instructions: Annotated[str, Field(title="What to decide", description=INSTR_DESC)],
        criteria: Annotated[list[Any], Field(title="Levels", description=(
            "The scale, ordered from lowest to highest: one short description per level."))],
        model: Annotated[str | None, Field(description=MODEL_DESC)] = None,
        id: Annotated[str, Field(description=ID_DESC)] = "score",
    ) -> dict[str, Any]:
        return await run("decide_score", state, {id: {"type": "score", "instructions": instructions,
                                                      "criteria": criteria}}, model)

    @mcp.tool(title="Yes or no", annotations=READ_ONLY, description="""\
Ask one yes/no-style question about the state with no options to choose from (the Jev "noul"
type): the instructions alone say what to judge, phrased so that a high number means yes, e.g.
"How likely is it that the sender is an existing customer?" or "Does this reply promise a
refund?". The answer is a single number from 0 (no) to 1 (yes). Use it for guardrails and
checks; for a fixed set of options use decide_choice, for a graded scale decide_score. Returns
{"model", "latency_ms", "response"}; the answer is response.answers[id] =
{"type": "noul", "noul": p}.""")
    async def decide_noul(
        state: Annotated[str | dict[str, Any] | list[Any], Field(title="Text to judge", description=STATE_DESC)],
        instructions: Annotated[str, Field(title="What to decide", description=INSTR_DESC)],
        model: Annotated[str | None, Field(description=MODEL_DESC)] = None,
        id: Annotated[str, Field(description=ID_DESC)] = "answer",
    ) -> dict[str, Any]:
        return await run("decide_noul", state, {id: {"type": "noul", "instructions": instructions}}, model)

    @mcp.tool(annotations=READ_ONLY, description="""\
List the models the decision backend knows (its /v1/models answer, unchanged) and the server's
default. Only decision models can answer decide* calls; a chat model listed here will not score.
Returns {"default_model", "latency_ms", "response"}.""")
    async def models() -> dict[str, Any]:
        try:
            result = await backend.models()
        except BackendError as e:
            log.warning("consumer=%s tool=models outcome=%s", consumer_var.get(), e.code)
            raise ToolError(e.as_text()) from None
        log.info("consumer=%s tool=models outcome=ok ms=%.0f", consumer_var.get(), result.latency_ms)
        return {"default_model": cfg.backend.default_model, "latency_ms": round(result.latency_ms, 1),
                "response": result.response}

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(request: Request) -> JSONResponse:
        probe = await backend.probe()
        return JSONResponse({"status": "ok", "version": __version__, "default_model": cfg.backend.default_model,
                             "backend": probe})

    return mcp


_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::[0-9]{1,5})?")


def _host_name(host: str) -> str | None:
    """The name part of a Host header ("localhost:8110" -> "localhost", "[::1]:8110" -> "[::1]"),
    lower-cased; None for anything that is not exactly a name or address with an optional port."""
    m = _HOST.fullmatch(host.strip().lower())
    return m.group(1) if m else None


def _origin_host(origin: str) -> str | None:
    """The host of an Origin header (http or https), as _host_name gives it; None if malformed."""
    try:
        parts = urlsplit(origin.strip().lower())
        if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment:
            return None
        return _host_name(parts.netloc)
    except ValueError:
        return None


async def _reply(send, status: int, code: str, message: str, extra_headers=()) -> None:
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), *extra_headers]})
    await send({"type": "http.response.body", "body": body})


class BearerAuth:
    """ASGI middleware, and the server's only Host/Origin check (one rule everywhere). Every path:
    the Host header must name an allowed host, any port, case-insensitive (DNS-rebinding
    protection); an Origin header, when a browser sends one, must name an allowed host too.
    /mcp: needs `Authorization: Bearer <token>` for a known consumer."""

    def __init__(self, app, store: TokenStore, protected_prefix: str = "/mcp",
                 allowed_hosts: list[str] | None = None):
        self.app, self.store, self.prefix = app, store, protected_prefix
        self.allowed_hosts = {h.lower() for h in allowed_hosts} if allowed_hosts is not None else None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers: dict[bytes, str] = {}
        for k, v in scope.get("headers", []):
            headers.setdefault(k, v.decode("latin-1"))  # the first of each header counts
        where = f"{_clean(scope.get('method'), 16)} {_clean(scope.get('path'))}"
        if self.allowed_hosts is not None:
            if _host_name(headers.get(b"host", "")) not in self.allowed_hosts:
                log.warning("refused %s: Host header not allowed", where)
                return await _reply(send, 421, "misdirected_request",
                                    "this Host is not served here; add its name to [server] allowed_hosts")
            origin = headers.get(b"origin")
            if origin is not None and _origin_host(origin) not in self.allowed_hosts:
                log.warning("refused %s: Origin header not allowed", where)
                return await _reply(send, 403, "forbidden_origin",
                                    "requests from this web origin are not accepted")
        if not scope.get("path", "").startswith(self.prefix):
            return await self.app(scope, receive, send)
        auth = headers.get(b"authorization", "")
        token = auth[7:].strip() if auth[:7].lower() == "bearer " else None
        name = self.store.consumer(token)
        if name is None:
            log.warning("refused %s: %s", where, "no bearer token" if not token else "unknown token")
            return await _reply(send, 401, "unauthorized",
                                "a valid bearer token is required (Authorization: Bearer <token>)",
                                [(b"www-authenticate", b'Bearer realm="decision-mcp-server"')])
        consumer_var.set(name)
        scope.setdefault("state", {})["consumer"] = name
        await self.app(scope, receive, send)


def create_app(cfg: Config, backend: Backend | None = None, store: TokenStore | None = None):
    mcp = build_server(cfg, backend)
    host = cfg.server.host
    # BearerAuth checks Host and Origin on every path with one rule; the SDK's own check (case-
    # sensitive, port required) would disagree with it on /mcp, so it is off.
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(stateless_http=True, json_response=True, host=host,
                                  transport_security=security,
                                  max_request_body_size=cfg.server.max_request_kb * 1024)
    return BearerAuth(app, store or TokenStore(cfg.server.tokens_file), allowed_hosts=cfg.server.allowed_hosts)
