"""A small synchronous wrapper around the MCP SDK client, for the CLIs: connect to the server's
/mcp endpoint with a bearer token, call one tool, return its structured result."""

from __future__ import annotations

import asyncio
import json
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


class ClientError(Exception):
    pass


@dataclass
class Endpoint:
    url: str      # .../mcp
    token: str | None


def mcp_url(url: str) -> str:
    """A server address as the MCP endpoint: "http://h:p", "http://h:p/" and "http://h:p/mcp" all
    give "http://h:p/mcp"."""
    url = url.strip().rstrip("/")
    return url if url.endswith("/mcp") else url + "/mcp"


def read_client_config(path: Path) -> dict:
    """client.toml: url = "http://127.0.0.1:8110/mcp", token = "dm-..." (mode 600)."""
    try:
        return tomllib.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ClientError(f"{path}: not valid TOML ({e})") from None


def write_client_config(path: Path, url: str, token: str) -> None:
    from .files import write_private
    write_private(path, "# decide CLI: server address and its token. Keep this file private (mode 600).\n"
                        f"url = {json.dumps(url)}\ntoken = {json.dumps(token)}\n")


def _text_of(result) -> str:
    return "\n".join(getattr(c, "text", "") for c in (result.content or []) if getattr(c, "text", None))


async def _call(ep: Endpoint, tool: str | None, arguments: dict | None, timeout: float) -> Any:
    headers = {"Authorization": f"Bearer {ep.token}"} if ep.token else {}
    statuses: list[int] = []  # the SDK reports HTTP errors without their status: record it here

    async def record(response) -> None:
        statuses.append(response.status_code)

    # trust_env=False: the token goes to the decision server only, never through a proxy.
    http = httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(timeout, connect=5),
                              event_hooks={"response": [record]}, trust_env=False)
    try:
        async with http, Client(streamable_http_client(ep.url, http_client=http), read_timeout_seconds=timeout,
                                cache=None) as client:
            if tool is None:
                listed = await client.list_tools()
                return [{"name": t.name, "description": t.description} for t in listed.tools]
            result = await client.call_tool(tool, arguments or {})
    except ClientError:
        raise
    except Exception as e:  # transport errors arrive wrapped in exception groups
        text = _explain(e, ep.url, statuses)
        raise ClientError(text.replace(ep.token, "<token>") if ep.token else text) from None
    if result.is_error:
        raise ClientError(_text_of(result) or "the tool failed")
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    text = _text_of(result)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _leaves(e: BaseException):
    if isinstance(e, BaseExceptionGroup):
        for sub in e.exceptions:
            yield from _leaves(sub)
    else:
        yield e


def _explain(e: BaseException, url: str, statuses: list[int] = ()) -> str:
    if 401 in statuses:
        return (f"the server at {url} refused the token (HTTP 401). Check the token in the client "
                "config file, or create one: decidectl tokens add cli --save-client")
    if any(s >= 400 for s in statuses):
        return f"the server at {url} answered HTTP {next(s for s in statuses if s >= 400)}"
    for leaf in _leaves(e):
        text = str(leaf)
        name = type(leaf).__name__
        if "401" in text or "Unauthorized" in text:
            return (f"the server at {url} refused the token (HTTP 401). Check the token in the client "
                    "config file, or create one: decidectl tokens add cli --save-client")
        if "ConnectError" in name or "connection refused" in text.lower() or "All connection attempts failed" in text:
            return f"cannot reach the decision server at {url}. Is it running?  decidectl status"
        if "Timeout" in name:
            return f"no answer from {url} in time (raise --timeout)"
    leaf = next(_leaves(e))
    if "header" in str(leaf).lower():  # h11 quotes the offending header, the token among them
        return f"MCP call to {url} failed: {type(leaf).__name__} (a malformed header)"
    return f"MCP call to {url} failed: {type(leaf).__name__}: {leaf}"


def call_tool(ep: Endpoint, tool: str, arguments: dict | None = None, timeout: float = 120) -> Any:
    return asyncio.run(_call(ep, tool, arguments, timeout))


def list_tools(ep: Endpoint, timeout: float = 30) -> list[dict]:
    return asyncio.run(_call(ep, None, None, timeout))
