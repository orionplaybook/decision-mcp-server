"""decide: ask the local decision model from the command line. Speaks MCP to decision-mcp-server
(never to the backend directly), so it exercises exactly what an agent gets.

  decide choice "I was charged twice" -i "Route this message" -c billing="payments, refunds" -c technical="bugs"
  decide score  "Site is down for everyone" -i "How urgent is this?" -l "can wait" -l "today" -l "now"
  decide noul   "Hi, my order #123 ..." -i "How likely is it that the sender is an existing customer?"
  decide raw    request.json         # {"state": ..., "questions": {...}, "model": optional}
  decide models | decide tools

The state is the positional argument, or stdin with "-" (or nothing), or --state-file. Add
--json for the tool's full JSON result. The server URL and token come from the client config file
(written by `decidectl tokens add cli --save-client`): --client-config, $DECISION_CLIENT_CONFIG,
or the path in the server config's [client].config_file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from urllib.parse import urlsplit

from .config import is_loopback
from .mcpclient import ClientError, Endpoint, call_tool, list_tools, mcp_url, read_client_config

def _server_config(args):
    """The server config, or a one-line error naming the file: a broken config is never replaced
    by defaults (that could mean another token file or another server)."""
    import tomllib
    from .config import config_path, load_config
    try:
        return load_config(getattr(args, "config", None))
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        raise ClientError(f"cannot use the server config {config_path(getattr(args, 'config', None))}: {e}") from None


def client_config_path(args) -> Path:
    if getattr(args, "client_config", None):
        return Path(args.client_config).expanduser()
    if env := os.environ.get("DECISION_CLIENT_CONFIG"):
        return Path(env).expanduser()
    return _server_config(args).client.config_file


def endpoint(args) -> Endpoint:
    path = client_config_path(args)
    conf = read_client_config(path)
    url = args.url or conf.get("url") or ""
    if not url:
        from .config import base_url
        url = base_url(_server_config(args).server)
    url = mcp_url(url)
    token = conf.get("token")
    if isinstance(token, str):
        token = token.strip()
    if token and (not isinstance(token, str) or not all(0x21 <= ord(c) <= 0x7E for c in token)):
        raise ClientError(f"the token in {path} is not one line of visible ASCII; create a new one with "
                          "decidectl tokens add cli --save-client (revoke the old name first)")
    if not token:
        raise ClientError(f"no token in {path}. Create one with:  decidectl tokens add cli --save-client\n"
                          f"  (or write url = \"...\" and token = \"...\" into that file, mode 600)")
    if path.exists() and path.stat().st_mode & 0o077:
        print(f"warning: {path} is readable by other users; run: chmod 600 '{path}'", file=sys.stderr)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ClientError(f"server URL {url!r} must be http(s)://host:port/mcp")
    if parts.scheme == "http" and not is_loopback(parts.hostname):
        print(f"warning: {url} is plain http to another machine: the token travels unencrypted", file=sys.stderr)
    return Endpoint(url=url, token=token)


def read_state(args) -> str:
    if args.state_file:
        return Path(args.state_file).read_text()
    if args.state in (None, "-"):
        if sys.stdin.isatty():
            raise ClientError("no state given: pass it as an argument, with --state-file, or on stdin")
        return sys.stdin.read()
    return args.state


def parse_criteria(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        label, sep, desc = item.partition("=")
        if not sep or not label.strip() or not desc.strip():
            raise ClientError(f"criterion {item!r}: write it as label=\"when this label applies\"")
        out[label.strip()] = desc.strip()
    return out


# --- output -------------------------------------------------------------------------------

def _num(v: Any) -> str:
    return f"{v:.3f}" if isinstance(v, float) else str(v)


def _bar(p: float, width: int = 20) -> str:
    n = max(0, min(width, round(p * width)))
    return "█" * n + "·" * (width - n)


def render(result: Any) -> str:
    """Readable summary of a decision result; falls back to indented JSON for shapes it does
    not recognise (the backend's answer is passed through unchanged, so shapes may vary)."""
    if not isinstance(result, dict) or "response" not in result:
        return json.dumps(result, indent=2, ensure_ascii=False)
    lines = []
    resp = result["response"]
    answers = resp.get("answers", resp.get("results")) if isinstance(resp, dict) else None
    if isinstance(answers, dict):
        for qid, ans in answers.items():
            lines.append(f"{qid}:")
            if isinstance(ans, dict):
                probs = ans.get("probabilities") or ans.get("scores") or ans.get("distribution")
                legend = ans.get("legend") if isinstance(ans.get("legend"), dict) else {}
                for k, v in ans.items():
                    if v is probs or k == "type":
                        continue
                    if not isinstance(v, (dict, list)):
                        lines.append(f"  {k}: {_num(v)}" + (f"  {_bar(v)}" if k == "noul" and isinstance(v, float) else ""))
                if isinstance(probs, dict):
                    # A score's levels are indices: show them in scale order, with their text.
                    items = (sorted(probs.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 0)
                             if legend else
                             sorted(probs.items(), key=lambda kv: -kv[1] if isinstance(kv[1], (int, float)) else 0))
                    names = {k: (f"{k} {legend[k]}" if k in legend else str(k)) for k, _ in items}
                    width = min(60, max(len(n) for n in names.values())) if names else 0
                    for label, p in items:
                        bar = _bar(p) if isinstance(p, (int, float)) else ""
                        lines.append(f"    {names[label][:60]:{width}}  {_num(p)}  {bar}")
                elif probs is not None:
                    lines.append(f"  {json.dumps(probs, ensure_ascii=False)}")
            else:
                lines.append(f"  {json.dumps(ans, ensure_ascii=False)}")
        extra = {k: v for k, v in resp.items() if k not in ("answers", "results")}
        if extra:
            lines.append(" ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in extra.items()))
    else:
        lines.append(json.dumps(resp, indent=2, ensure_ascii=False))
    lines.append(f"({result.get('model', '?')}, {result.get('latency_ms', '?')} ms)")
    return "\n".join(lines)


# --- commands -----------------------------------------------------------------------------

def run(args) -> Any:
    ep = endpoint(args)
    if args.cmd == "tools":
        return list_tools(ep, timeout=args.timeout)
    if args.cmd == "models":
        return call_tool(ep, "models", {}, timeout=args.timeout)
    if args.cmd == "raw":
        if args.file in (None, "-") and sys.stdin.isatty():
            raise ClientError("no request given: pass a JSON file, or pipe it on stdin")
        src = sys.stdin.read() if args.file in (None, "-") else Path(args.file).read_text()
        try:
            req = json.loads(src)
        except ValueError as e:
            raise ClientError(f"request is not valid JSON: {e}") from None
        if not isinstance(req, dict) or "questions" not in req or "state" not in req:
            raise ClientError('raw request needs {"state": ..., "questions": {...}} (and optionally "model")')
        arguments = {"state": req["state"], "questions": req["questions"]}
        if req.get("model") or args.model:
            arguments["model"] = args.model or req["model"]
        return call_tool(ep, "decide", arguments, timeout=args.timeout)
    arguments: dict[str, Any] = {"state": read_state(args), "instructions": args.instructions}
    if args.model:
        arguments["model"] = args.model
    if args.id:
        arguments["id"] = args.id
    if args.cmd == "choice":
        arguments["criteria"] = parse_criteria(args.criterion)
    elif args.cmd == "score":
        arguments["criteria"] = args.level
    return call_tool(ep, f"decide_{args.cmd}", arguments, timeout=args.timeout)


def _common(root: bool) -> argparse.ArgumentParser:
    """The shared options, accepted before or after the command. Only the root parser has
    defaults: a subparser's default would overwrite a value given before the command."""
    def d(v):
        return v if root else argparse.SUPPRESS
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--json", action="store_true", default=d(False), help="print the full JSON result")
    common.add_argument("--client-config", default=d(None), help="client config file with url and token")
    common.add_argument("--config", default=d(None), help="server config file (to find the default client config)")
    common.add_argument("--url", default=d(None),
                        help="server MCP URL, e.g. http://127.0.0.1:8110/mcp (default: client config)")
    common.add_argument("--timeout", type=float, default=d(120), help="seconds to wait (default 120)")
    return common


def build_parser() -> argparse.ArgumentParser:
    common = _common(root=False)
    ap = argparse.ArgumentParser(prog="decide", parents=[_common(root=True)], allow_abbrev=False, description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    def question(name, help_):
        p = sub.add_parser(name, parents=[common], help=help_)
        p.add_argument("state", nargs="?", help='the text to judge; "-" or nothing reads stdin')
        p.add_argument("--state-file", help="read the state from this file")
        p.add_argument("-i", "--instructions", required=True, help="what is being decided, in plain words")
        p.add_argument("-m", "--model", help="decision model (default: the server's)")
        p.add_argument("--id", help="question id in the answer")
        return p

    p = question("choice", "pick one label: -c label=\"when it applies\" (two or more)")
    p.add_argument("-c", "--criterion", action="append", required=True, metavar="LABEL=DESCRIPTION")
    p = question("score", "place on an ordered scale: -l lowest ... -l highest")
    p.add_argument("-l", "--level", action="append", required=True, metavar="DESCRIPTION",
                   help="one level of the scale; repeat, lowest first")
    question("noul", "one open numeric judgement described by the instructions")
    p = sub.add_parser("raw", parents=[common], help="send a full request: {state, questions, model?} as JSON")
    p.add_argument("file", nargs="?", help='JSON file; "-" or nothing reads stdin')
    p.add_argument("-m", "--model", help="override the request's model")
    sub.add_parser("models", parents=[common], help="decision models the backend knows")
    sub.add_parser("tools", parents=[common], help="list the server's MCP tools")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.config or os.environ.get("DECISION_MCP_CONFIG"):
        from .config import config_path  # resolved once, against the folder this command runs in
        os.environ["DECISION_MCP_CONFIG"] = str(config_path(args.config))
    try:
        result = run(args)
    except (ClientError, OSError, UnicodeError) as e:
        print(f"decide: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    if args.json or args.cmd == "models":
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.cmd == "tools":
        for t in result:
            print(f"{t['name']:14} {((t.get('description') or '').splitlines() or [''])[0]}")
    else:
        print(render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
