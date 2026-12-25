"""decidectl: manage decision-mcp-server.

  decidectl status                          is it running, can it reach the backend
  decidectl version                         version and Orion Playbook tool contract
  decidectl models list                     the default decision model and the backend's models
  decidectl models discover|add|remove|load|unload|default|clean   find, add, remove, load and unload decision models in LM Studio, set the default
  decidectl tokens add|list|revoke NAME     consumer tokens (add cli --save-client for `decide`)
  decidectl setup                           ask for the backend's API key if it needs one, check it, store it
  decidectl backend-key                    store the backend's API key (prompt or stdin; never replaces one)
  decidectl connect claude-code             register the server with Claude Code (user scope)
  decidectl selftest                        live MCP round trip: French double-charge -> billing
  decidectl config                          show the effective configuration
  decidectl update [--check]                update packages (cooling-off, tests, rollback)
  decidectl autoupdate enable|disable|status   weekly automatic update
  decidectl start|stop|restart|logs|check|install|upgrade|uninstall

The selftest uses the same client config as `decide` (url and token), and creates it when there is none.
status, config, version, tokens list, tokens add, models list, discover and add,
update --check and autoupdate status take --json: one JSON object on stdout (the Orion Playbook tool contract, version 1), messages on stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import math
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__, links, versions
from .config import (DEFAULT_LABEL, PROJECT_DIR, base_url, check_key, config_path, installed_config,
                     load_config, with_default_model)
from .files import write_private
from .tokens import TokenStore

SCRIPTS = PROJECT_DIR / "scripts"
TOOL_ID = "decision"  # the id in orion-tool.json
CONTRACT = 1  # the Orion Playbook tool contract version this decidectl follows
QUICK_S = 3  # how long the quick --json commands wait for the server or the backend
PROCESS_BUDGET_S = 1.0  # the most that finding the engine's processes may add to `status --json`
LOCAL_HOSTS = links.LOCAL_HOSTS  # a backend at one of these runs on this Mac
SELFTEST_STATE = ("Bonjour, j'ai été débité deux fois pour ma commande de la semaine dernière. "
                  "Pouvez-vous me rembourser le doublon ?")
SELFTEST_CRITERIA = {
    "billing": "payments, invoices, refunds, double or wrong charges",
    "technical": "bugs, errors, outages, something does not work",
    "sales": "pricing, plans, quotes, buying more",
    "other": "anything else",
}


class CtlError(Exception):
    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.code = code


def _print_json(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _script(name: str, *args: str) -> int:
    command = ["/bin/bash", str(SCRIPTS / name), *args]
    if "logs" in args:  # becomes the script, so that stopping this command stops the log too
        sys.stdout.flush()
        os.execv(command[0], command)
    return subprocess.call(command)


def _launchd() -> tuple[str, int | None]:
    """The server's launchd agent: loaded (registered), not_loaded or unknown, and the process id
    `launchctl print` gives while it runs (its top-level `pid = N` line), else None."""
    label = os.environ.get("DECISION_MCP_LABEL") or DEFAULT_LABEL
    try:
        p = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True,
                           text=True, timeout=QUICK_S)
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if p.returncode != 0:
        return "not_loaded", None
    m = re.search(r"^\tpid = (\d+)$", p.stdout or "", re.M)
    return "loaded", (int(m.group(1)) if m and int(m.group(1)) > 0 else None)


def _quick_run(argv: list[str], deadline: float) -> str | None:
    """stdout of a read-only command that must finish before `deadline`, or None."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=left)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _engine_processes(backend_url: str, deadline: float) -> list[dict]:
    """The processes of the backend when it runs on this Mac: the one listening on its port, and
    the processes it started (LM Studio and Ollama load models in child processes), all named
    after the listening program. Empty for a backend on another host or on any failure."""
    try:
        u = urllib.parse.urlsplit(backend_url)
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return []
    if host not in LOCAL_HOSTS:
        return []
    out = _quick_run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], deadline)
    listeners = sorted({int(w) for w in (out or "").split() if w.isdigit() and int(w) > 0})
    if not listeners:
        return []
    table = _quick_run(["ps", "-axo", "pid=,ppid=,comm="], deadline)
    if table is None:
        return []
    comm: dict[int, str] = {}
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            pid, ppid = int(parts[0]), int(parts[1])
            comm[pid] = parts[2].strip()
            children.setdefault(ppid, []).append(pid)
    found: list[dict] = []
    seen: set[int] = set()
    for root in listeners:
        name = os.path.basename(comm.get(root, "").rstrip("/"))
        if not name or root in seen:
            continue
        stack = [root]
        while stack:
            pid = stack.pop()
            if pid in seen or pid <= 1:
                continue
            seen.add(pid)
            found.append({"name": name, "pid": pid, "role": "engine"})
            stack.extend(sorted(children.get(pid, []), reverse=True))
    return found


def _processes(server_pid: int | None, backend_url: str) -> list[dict]:
    """The `processes` of status --json: the server while launchd gives its pid, then the engine."""
    found = [{"name": "decision server", "pid": server_pid, "role": "tool"}] if server_pid else []
    engine = _engine_processes(backend_url, time.monotonic() + PROCESS_BUDGET_S)
    return found + [e for e in engine if e["pid"] != server_pid]


def _app_version(pid: int) -> tuple[str, str | None]:
    """Name and version of the Mac app a process belongs to (LM Studio), from the app itself."""
    path = _quick_run(["ps", "-o", "comm=", "-p", str(pid)], time.monotonic() + 1) or ""
    m = re.match(r"(/.+?\.app)/", path.strip())
    if not m:
        return "", None
    try:
        info = plistlib.loads((Path(m[1]) / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return "", None
    return Path(m[1]).stem, str(info.get("CFBundleShortVersionString") or "").partition("+")[0] or None  # no build number


def _health(url: str) -> dict | None:
    """The server's /health answer, or None when it does not answer."""
    try:
        with urllib.request.urlopen(url + "/health", timeout=QUICK_S) as r:
            h = json.load(r)
        return h if isinstance(h, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _quick_backend(cfg):
    """A backend client with short timeouts, for the quick commands (tests replace it)."""
    from .backend import Backend
    quick = dataclasses.replace(cfg.backend, connect_timeout_s=min(cfg.backend.connect_timeout_s, 2),
                                timeout_s=min(cfg.backend.timeout_s, QUICK_S))
    return Backend(quick)


def _backend_text(b: dict) -> str:
    if b.get("authorized"):
        return "reachable"
    if b.get("error") == "backend_auth":
        return "API key refused or unreadable (decidectl backend-key)"
    if b.get("reachable"):
        return f"answered HTTP {b.get('http_status')} on its models path"
    return f"unreachable ({b.get('error')})"


def status_json(cfg) -> dict:
    url = base_url(cfg.server)
    health = _health(url)
    if health is not None and isinstance(health.get("backend"), dict):
        probe = health["backend"]
    else:
        probe = asyncio.run(_quick_backend(cfg).probe())
    service, server_pid = _launchd()
    backend = {"url": cfg.backend.url, "reachable": probe.get("reachable"),
               "authorized": probe.get("authorized"), "error": probe.get("error"),
               "state": _backend_text(probe)}
    # LM Link: said only when decisions leave this Mac. `lms` is not run while LM Studio is off: it can start it.
    device = _device_of(cfg) if probe.get("reachable") else None
    if device:
        backend["device"] = device
    # One short line (contract): the address and the backend's full state are in other fields.
    if health is not None:
        message = ("Running, but its backend refused the key." if probe.get("error") == "backend_auth"
                   else _elsewhere_message(device) if device
                   else "Running, decision backend reachable." if probe.get("reachable")
                   else "Running, decision backend not reachable.")
    else:
        message = ("Not running; its agent is loaded but does not answer." if service == "loaded"
                   else "Not running. Start it with: decidectl start")
    out = {"installed": (PROJECT_DIR / ".venv" / "bin" / "python").exists(), "running": health is not None,
           "url": url, "service": service, "version": __version__,
           "message": message,
           "details": {"default_model": cfg.backend.default_model, "mcp_url": url + "/mcp", "backend": backend}}
    if (health or {}).get("version"):
        out["details"]["running_version"] = str(health["version"])
    processes = _processes(server_pid, cfg.backend.url)
    if processes:
        out["processes"] = processes
    engine = next((p["pid"] for p in processes if p["role"] == "engine"), None)
    app = _app_version(engine) if engine else None
    out["runs_on"] = versions.runs_on(*([app] if app else []))
    # What `decidectl setup` would settle, for the app's button; a backend that is off is not a missing setup.
    out["setup_needed"] = _key_needed(cfg, (app or ("",))[0]) if probe.get("error") == "backend_auth" else None
    return out


def _elsewhere_message(device: str) -> str:
    named = f"Running; decisions run on {device}."
    return named if len(named) <= 45 else "Running; decisions run on another computer."


def _key_needed(cfg, app: str) -> str:
    """One sentence: which key is missing, refused or unusable. `app` is the backend's Mac app, if known."""
    what, key = "API token" if app == "LM Studio" else "API key", cfg.backend.key_status()
    if key.startswith("unreadable"):
        return f"The file with the backend's {what} cannot be read."
    return f"{app or 'The decision backend'} " + (f"needs an {what}." if key == "not set" else f"refused the {what}.")


def cmd_status(args) -> int:
    cfg = load_config(args.config)
    if args.json:
        _print_json(status_json(cfg))
        return 0
    url = base_url(cfg.server)
    rc = _script("decision-server.sh", "status")
    try:
        with urllib.request.urlopen(url + "/health", timeout=8) as r:
            h = json.load(r)
        b = h.get("backend", {})
        if b.get("authorized"):
            state = "ok"
        elif b.get("error") == "backend_auth":
            state = "API key refused or unreadable (decidectl backend-key)"
        elif b.get("reachable"):
            state = f"answered HTTP {b.get('http_status')} on its models path (check [backend] models_path)"
        else:
            state = f"unreachable ({b.get('error')})"
        print(f"MCP endpoint: {url}/mcp   default model: {h.get('default_model')}   backend: {state}")
        if b.get("reachable") and (device := _device_of(cfg)):
            print(f"{cfg.backend.default_model} is not on this Mac: decisions run on {device}, through LM Link.")
    except (urllib.error.URLError, OSError):
        pass
    return rc


def cmd_tokens(args) -> int:
    cfg = load_config(args.config)
    store = TokenStore(cfg.server.tokens_file)
    as_json = getattr(args, "json", False)
    if as_json and args.tokens_cmd == "add":
        if args.save_client or args.save_to:
            raise CtlError("--json prints the token; it cannot be combined with --save-client or --save-to",
                           "usage")
        if any(e["name"] == args.name for e in store.names()):
            raise CtlError(f"A token named {args.name!r} already exists. Revoke it first to replace it: "
                           f"decidectl tokens revoke {args.name}", "exists")
        try:
            token = store.add(args.name)
        except ValueError as e:
            raise CtlError(str(e), "exists" if "already exists" in str(e) else "invalid_name") from None
        _print_json({"name": args.name, "token": token})
    elif as_json and args.tokens_cmd == "list":
        _print_json({"tokens": [{"name": e["name"], "created": e["created"] or None} for e in store.names()]})
    elif args.tokens_cmd == "add":
        try:
            token = store.add(args.name)
        except ValueError as e:
            raise CtlError(str(e)) from None
        if args.save_client:
            from .cli import client_config_path
            from .mcpclient import write_client_config
            path = client_config_path(args)  # --client-config, $DECISION_CLIENT_CONFIG, [client]
            write_client_config(path, base_url(cfg.server) + "/mcp", token)
            print(f"Token for {args.name!r} saved in {path} (mode 600) for `decide` and `decidectl selftest`.")
        elif args.save_to:
            path = Path(args.save_to).expanduser()
            write_private(path, token + "\n")
            print(f"Token for {args.name!r} saved in {path} (mode 600).")
        else:
            print(f"Token for {args.name!r} (shown once; store it with that program):", file=sys.stderr)
            print(token)
    elif args.tokens_cmd == "list":
        names = store.names()
        for e in names:
            print(f"{e['name']:30} created {e['created']}")
        if not names:
            print(f"no tokens yet ({store.path})")
    elif args.tokens_cmd == "revoke":
        if not store.revoke(args.name):
            raise CtlError(f"no token named {args.name!r} (decidectl tokens list)")
        print(f"revoked {args.name!r}; it stops working immediately")
    if warning := store.check_permissions():
        print(f"warning: {warning}", file=sys.stderr)
    return 0


CLIENT_TOKEN = "decidectl"  # the consumer name of the token made for this Mac's own command line


def ensure_client_token(args) -> Path:
    """The client file `decide` and the self-test use, created with a token of its own when there is
    none, by the install and by the self-test. A file that exists is left as it is, and no token is
    ever revoked: something else may still use it. A file named with --client-config is never created."""
    from .cli import client_config_path
    from .mcpclient import write_client_config
    path = client_config_path(args)
    if path.exists() or path.is_symlink() or getattr(args, "client_config", None):
        return path
    cfg = load_config(args.config)
    store = TokenStore(cfg.server.tokens_file)
    try:
        taken = {e["name"] for e in store.names()}
        name = next(n for i in range(1, len(taken) + 2) if (n := CLIENT_TOKEN if i == 1 else f"{CLIENT_TOKEN}-{i}") not in taken)
        token = store.add(name)
        try:
            write_client_config(path, base_url(cfg.server) + "/mcp", token)
        except OSError:
            store.revoke(name)  # saved nowhere: of no use to anyone
            raise
    except (OSError, ValueError) as e:
        raise CtlError(f"could not create the client token in {path}: {e}") from None
    print(f"Created the token {name!r} for `decide` and `decidectl selftest`, saved in {path} (mode 600).")
    return path


def cmd_backend_key(args) -> int:
    cfg = load_config(args.config)
    path = cfg.backend.api_key_file
    # Never replace a stored key: a working key is easy to lose and cannot be read back. Checked
    # before anything is read, so a key piped in by mistake is not even consumed.
    if path.is_symlink() or path.exists():
        try:
            has_content = path.is_symlink() or bool(path.read_text().strip())
        except (OSError, UnicodeDecodeError) as e:
            raise CtlError(f"{path} exists but cannot be read ({getattr(e, 'strerror', None) or type(e).__name__}), "
                           "so it may hold a key; nothing was changed. Fix or delete that file yourself first.") from None
        if has_content:
            raise CtlError(f"{path} already holds a key; nothing was changed. To replace it, empty or delete "
                           f"that file yourself first (rm '{path}'), then run `decidectl backend-key` again.")
    if sys.stdin.isatty():
        import getpass
        key = getpass.getpass(f"Backend API key (stored in {path}): ").strip()
    else:
        key = sys.stdin.read().strip()
    if not key:
        raise CtlError("no key given")
    check_key(key)
    if path.exists() and not path.is_symlink() and not path.read_text().strip():
        path.unlink()  # an empty file is filled; anything else was refused above
    try:
        write_private(path, key + "\n", replace=False)
    except FileExistsError:
        raise CtlError(f"{path} appeared while the key was being entered; nothing was changed. "
                       "Check that file, empty or delete it yourself, then run `decidectl backend-key` again.") from None
    print(f"saved the backend key in {path} (mode 600); the server reads it on each request, no restart needed")
    return 0


def _probe_with(cfg, key: str) -> dict:
    """The backend's answer to a key that is not stored yet."""
    backend = _quick_backend(cfg)
    backend.cfg = dataclasses.replace(backend.cfg)
    backend.cfg.api_key = lambda: key
    return asyncio.run(backend.probe())


def cmd_setup(args) -> int:
    """Ask for the backend's key when it wants one, and store it only once the backend accepts it. A
    stored key is never lost: one the backend refuses is moved aside, beside the new one."""
    cfg = load_config(args.config)
    path = cfg.backend.api_key_file
    engine = _engine_processes(cfg.backend.url, time.monotonic() + PROCESS_BUDGET_S)
    app = _app_version(engine[0]["pid"])[0] if engine else ""
    name = app or f"The decision backend ({cfg.backend.url})"
    probe = asyncio.run(_quick_backend(cfg).probe())
    if probe.get("authorized"):
        if cfg.backend.key_status() == "set":
            print(f"{name} accepts the stored key: nothing to do. To change it, delete {path}, then run this again.")
        else:
            print(f"{name} answers and asks for no key: nothing to do.")
        return 0
    if probe.get("error") != "backend_auth":
        raise CtlError(f"{name}: {_backend_text(probe)}. Open it and start its server, then try again.")
    if os.environ.get("DECISION_BACKEND_API_KEY", "").strip():
        raise CtlError("the key in DECISION_BACKEND_API_KEY was refused; correct or unset it, then try again")
    if path.is_symlink() or cfg.backend.key_status().startswith("unreadable"):
        raise CtlError(f"{path} is a link or cannot be read; nothing was changed. Fix or delete it yourself first.")
    if not sys.stdin.isatty():
        raise CtlError("setup asks for the key: run it in Terminal, or give the key on standard input to `decidectl backend-key`")
    import getpass
    print(_key_needed(cfg, app))
    if app == "LM Studio":
        print("Create one in LM Studio: Developer > Server Settings > API tokens.")
    for _ in range(3):
        key = getpass.getpass("Paste it here (it is not shown; Enter alone to skip): ").strip()
        if not key:
            raise CtlError("no key given; nothing was changed")
        try:
            answer = _probe_with(cfg, check_key(key))
        except ValueError:  # KeyFormatError
            print("That is not one line of plain characters. Try again.")
            continue
        if answer.get("authorized"):
            return _store_checked_key(path, key)
        if answer.get("error") != "backend_auth":
            raise CtlError(f"the key could not be checked ({_backend_text(answer)}); nothing was changed")
        print("It was refused. Try again.")
    raise CtlError("no working key given; nothing was changed")


def _store_checked_key(path: Path, key: str) -> int:
    if path.exists():
        if path.read_text().strip():
            old = path.with_name(f"{path.name}.refused-{time.strftime('%Y%m%d-%H%M%S')}")
            path.rename(old)
            print(f"The key that was refused is kept in {old}; delete it when you no longer need it.")
        else:
            path.unlink()
    try:
        write_private(path, key + "\n", replace=False)
    except FileExistsError:
        raise CtlError(f"{path} appeared meanwhile; it was left as it is. Run setup again.") from None
    print(f"It works. Saved in {path} (mode 600); no restart needed.")
    return 0


def cmd_connect(args) -> int:
    """Register with Claude Code at user scope, with a token of its own."""
    cfg = load_config(args.config)
    claude = shutil.which("claude")
    if not claude:
        raise CtlError("the `claude` command is not on PATH")
    store = TokenStore(cfg.server.tokens_file)
    name = args.token_name
    def claude_run(*a, timeout=60):
        try:
            return subprocess.run([claude, "mcp", *a], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise CtlError(f"`claude mcp {a[0]}` did not finish within {timeout} s; nothing more was changed") from None
    registered = claude_run("get", args.server_name).returncode == 0
    has_token = any(e["name"] == name for e in store.names())
    if (registered or has_token) and not args.replace_token:
        what = " and ".join(x for x, y in ((f"Claude Code already has a server named {args.server_name!r}", registered),
                                          (f"a token named {name!r} exists (its value is not stored)", has_token)) if y)
        raise CtlError(f"{what}; nothing was changed. Re-run with --replace-token to replace "
                       f"{'them' if registered and has_token else 'it'}")
    if registered:
        # Removed first, and checked: an entry at local or project scope would win over a new
        # user-scope one and keep using the old token.
        rm = claude_run("remove", "--scope", "user", args.server_name)
        if rm.returncode != 0 or claude_run("get", args.server_name).returncode == 0:
            raise CtlError(f"Claude Code still has a server named {args.server_name!r} (perhaps at local or "
                           f"project scope: claude mcp get {args.server_name}). Remove it yourself "
                           f"(claude mcp remove --scope local|project {args.server_name}), then run connect "
                           "again; nothing else was changed")
    if has_token:
        store.revoke(name)
    token = store.add(name)
    url = base_url(cfg.server) + "/mcp"
    p = claude_run("add", "--scope", "user", "--transport", "http", args.server_name, url,
                   "--header", f"Authorization: Bearer {token}")
    if p.returncode != 0:
        store.revoke(name)
        lost = (f" The old registration{' and token' if has_token else ''} had already been removed, so Claude "
                f"Code has no {args.server_name!r} server now; fix the error and run connect again."
                if registered or has_token else "")
        raise CtlError("claude mcp add failed: " + (p.stderr or p.stdout).strip().replace(token, "<token>") + lost)
    print(f"registered {args.server_name!r} with Claude Code (user scope) at {url}, token {name!r}")
    print("new Claude Code sessions see its tools; check with:  claude mcp get " + args.server_name)
    return 0


def cmd_selftest(args) -> int:
    from .mcpclient import ClientError, Endpoint, call_tool, list_tools, mcp_url, read_client_config
    path = ensure_client_token(args)
    conf = read_client_config(path)
    if not conf.get("token"):
        raise CtlError(f"no client token in {path}; create one:  decidectl tokens add cli --save-client")
    ep = Endpoint(url=mcp_url(conf.get("url") or base_url(load_config(args.config).server)), token=conf["token"])
    ok = True

    def report(passed: bool, name: str, detail: str) -> None:
        nonlocal ok
        ok &= passed
        print(f"{'ok  ' if passed else 'FAIL'} {name:18} {detail}")

    try:
        names = [t["name"] for t in list_tools(ep, timeout=args.timeout)]
        want = {"decide", "decide_noul", "decide_choice", "decide_score", "models"}
        report(want <= set(names), "tools", ", ".join(names))
        r = call_tool(ep, "decide_choice", {"state": SELFTEST_STATE, "instructions":
                      "Route this customer message to the team that should handle it.",
                      "criteria": SELFTEST_CRITERIA, "id": "route"}, timeout=args.timeout)
        label, p = top_choice(r.get("response") if isinstance(r, dict) else None, "route")
        ms = r.get("latency_ms") if isinstance(r, dict) else None
        report(label == "billing" and (p or 0) > 0.9, "french->billing",
               f"{label} {p if p is None else round(p, 3)} in "
               f"{f'{ms:.0f}' if isinstance(ms, (int, float)) else '?'} ms (want billing > 0.9)")
    except ClientError as e:
        report(False, "mcp call", str(e))
    print("self-test passed" if ok else "self-test FAILED")
    return 0 if ok else 1


def top_choice(response, qid: str) -> tuple[str | None, float | None]:
    """The most probable label of a choice answer. Tolerates the shapes Jev backends use:
    {"answers"|"results": {qid: {...}}} or {qid: {...}}, with probabilities under
    "probabilities"/"scores"/"distribution", or a flat {label: p} mapping."""
    if not isinstance(response, dict):
        return None, None
    container = response.get("answers") or response.get("results") or response
    ans = container.get(qid) if isinstance(container, dict) else None
    if isinstance(ans, dict):
        probs = ans.get("probabilities") or ans.get("scores") or ans.get("distribution") or ans
        if isinstance(probs, dict):
            nums = {k: v for k, v in probs.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            nums.pop("confidence", None)
            if nums:
                k = max(nums, key=nums.get)
                return k, float(nums[k])
        if isinstance(probs, list):
            pairs = [(d.get("label"), d.get("probability", d.get("p"))) for d in probs if isinstance(d, dict)]
            pairs = [x for x in pairs if isinstance(x[1], (int, float))]
            if pairs:
                k, v = max(pairs, key=lambda x: x[1])
                return k, float(v)
    return None, None


def config_json(cfg) -> dict:
    """The effective configuration. Never a secret: the backend key only as "set" or "not set"."""
    url, sv, b = base_url(cfg.server), cfg.server, cfg.backend
    key = b.key_status()
    out = {"url": url, "mcp_url": url + "/mcp", "files": [str(p) for p in cfg.source],
           "settings": {
               "server": {"host": sv.host, "port": sv.port, "tokens_file": str(sv.tokens_file),
                          "log_dir": str(sv.log_dir), "log_content": sv.log_content,
                          "max_request_kb": sv.max_request_kb, "allowed_hosts": list(sv.allowed_hosts)},
               "backend": {"url": b.url, "decide_path": b.decide_path, "models_path": b.models_path,
                           "load_path": b.load_path, "default_model": b.default_model,
                           "api_key": "set" if key == "set" else "not set",
                           "api_key_file": str(b.api_key_file),
                           "connect_timeout_s": b.connect_timeout_s, "timeout_s": b.timeout_s,
                           "load_timeout_s": b.load_timeout_s},
               "client": {"config_file": str(cfg.client.config_file)}},
           "keys": [{"name": "Backend key", "set": key == "set", "command": ["backend-key"]}]}
    if not os.environ.get("DECISION_BACKEND_API_KEY", "").strip():
        out["keys"][0]["file"] = str(b.api_key_file)
    if key not in ("set", "not set"):
        out["details"] = {"api_key_problem": key}  # says why, never the key itself
        out["keys"][0]["problem"] = key[:1].upper() + key[1:]
    return out


def cmd_config(args) -> int:
    cfg = load_config(args.config)
    if args.json:
        _print_json(config_json(cfg))
        return 0
    b = cfg.backend
    print(f"config files: {', '.join(str(p) for p in cfg.source)}")
    print(f"MCP endpoint: {base_url(cfg.server)}/mcp (loopback only)")
    print(f"tokens:       {cfg.server.tokens_file} ({TokenStore(cfg.server.tokens_file).count()} consumers)")
    print(f"logs:         {cfg.server.log_dir}{'  (content logging ON)' if cfg.server.log_content else ''}")
    print(f"backend:      {b.url}{b.decide_path}  models {b.models_path}  load {b.load_path or '-'}")
    print(f"model:        {b.default_model}")
    key_src = "$DECISION_BACKEND_API_KEY" if os.environ.get("DECISION_BACKEND_API_KEY") else str(b.api_key_file)
    print(f"backend key:  {b.key_status()} ({key_src})")
    print(f"timeouts:     connect {b.connect_timeout_s:g} s, decision {b.timeout_s:g} s, with load {b.load_timeout_s:g} s")
    print(f"client cfg:   {cfg.client.config_file}")
    return 0


def cmd_version(args) -> int:
    if args.json:
        _print_json({"tool": TOOL_ID, "version": __version__, "contract": CONTRACT})
    else:
        print(f"decision-mcp-server {__version__} (Orion Playbook tool contract {CONTRACT})")
    return 0


def _backend_models(response) -> list[dict]:
    """The model entries of a backend's models answer: OpenAI style {"data": [...]}, Ollama style
    {"models": [...]}, or a bare list."""
    if isinstance(response, dict):
        response = response.get("data", response.get("models"))
    return [e for e in response if isinstance(e, dict)] if isinstance(response, list) else []


def _model_kind(entry: dict, default_model: str, name: str) -> str:
    """decision for a model the backend marks as one (a type or kind saying "decision") and for the
    configured default; llm for anything else."""
    marks = [entry.get(k) for k in ("type", "kind", "model_type")]
    if name == default_model or any(isinstance(m, str) and "decision" in m.lower() for m in marks):
        return "decision"
    return "llm"


def _loaded(entry: dict) -> bool | None:
    state = entry.get("state")
    return state == "loaded" if isinstance(state, str) else None


ENGINE_PS_S = 3.0   # asking the engine which models are loaded adds at most this much


def _lms_command() -> str | None:
    return links.lms_command()


def _linked_computers(deadline: float) -> dict[str, str]:
    """{identifier: name} of the computers LM Studio is linked with; empty when there are none."""
    lms = _lms_command()
    out = _quick_run([lms, "link", "status", "--json"], deadline) if lms else None
    try:
        return links.computers(json.loads(out)) if out else {}
    except ValueError:
        return {}


def _device_of(cfg) -> str | None:
    """The other computer that has the default model when this Mac does not, or None."""
    deadline = time.monotonic() + QUICK_S
    if _is_ollama(cfg) or not _on_this_mac(cfg):
        return None
    names = _linked_computers(deadline)
    copies = [m for m in (engine_listing(cfg) if names else None) or [] if m.get("modelKey") == cfg.backend.default_model]
    far = links.elsewhere(copies)
    return names.get(far[0]["deviceIdentifier"], "another computer") if far and not links.here(copies) else None


def _ollama_get(url: str, path: str, deadline: float) -> dict | None:
    """An answer of Ollama's API (/api/ps, /api/tags), or None. Tests replace it."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        with urllib.request.urlopen(url.rstrip("/") + path, timeout=left) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def _ollama_ask(url: str, model: str, timeout: float = 30, **more) -> bool:
    """A request without a prompt loads a model, and with keep_alive=0 takes it out. Tests replace it."""
    body = json.dumps({"model": model, **more}).encode()
    request = urllib.request.Request(url.rstrip("/") + "/api/generate", data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def _when(ms) -> str | None:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    from datetime import datetime
    return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="seconds")


def _gb(size) -> float | None:
    return round(size / 1024 ** 3, 2) if isinstance(size, (int, float)) and size > 0 else None


def engine_ps(cfg) -> tuple[str, dict[str, dict], dict[str, dict]] | None:
    """(the engine's name, the models it holds in memory by name, those that other computers hold), from `lms ps --json` for LM
    Studio or /api/ps for Ollama (port 11434). None when the engine could not be asked. Only reads:
    nothing is loaded or unloaded."""
    deadline = time.monotonic() + ENGINE_PS_S
    url = cfg.backend.url
    if urllib.parse.urlsplit(url).port == 11434:
        answer = _ollama_get(url, "/api/ps", deadline)
        if not isinstance(answer, dict):
            return None
        held = {}
        for m in answer.get("models") or []:
            name = m.get("name") or m.get("model") if isinstance(m, dict) else None
            if isinstance(name, str):
                held[name] = {"memory_gb": _gb(m.get("size")), "context_length": m.get("context_length"),
                              "busy": None, "last_used": None}
        return "Ollama", held, {}
    lms = _lms_command()
    out = _quick_run([lms, "ps", "--json"], deadline) if lms else None
    try:
        answer = json.loads(out) if out else None
    except ValueError:
        answer = None
    if not isinstance(answer, list):
        return None
    held, far = {}, {}
    for m in answer:
        if not isinstance(m, dict):
            continue
        status = m.get("status")
        info = {"memory_gb": _gb(m.get("sizeBytes")),
                "context_length": m.get("contextLength") if isinstance(m.get("contextLength"), int) else None,
                "busy": status != "idle" if isinstance(status, str) else None,
                "last_used": _when(m.get("lastUsedTime"))}
        for name in {m.get("modelKey"), m.get("identifier")}:
            if isinstance(name, str) and name:
                (far if m.get("deviceIdentifier") else held)[name] = info
    return "LM Studio", held, far


def engine_listing(cfg) -> list[dict] | None:
    """What `lms ls --json` says about each downloaded model; None when LM Studio could not be asked."""
    lms = _lms_command()
    out = _quick_run([lms, "ls", "--json"], time.monotonic() + ENGINE_PS_S) if lms else None
    try:
        answer = json.loads(out) if out else None
    except ValueError:
        return None
    return [m for m in answer if isinstance(m, dict)] if isinstance(answer, list) else None


def _is_ollama(cfg) -> bool:
    return urllib.parse.urlsplit(cfg.backend.url).port == 11434


def engine_sizes(cfg, listing: list[dict] | None = None) -> dict[str, float]:
    """Each downloaded model's size on disk in GB (about what it takes in memory once loaded), from
    `lms ls --json` for LM Studio or /api/tags for Ollama. Empty when the engine could not be asked."""
    sizes: dict[str, float] = {}
    if _is_ollama(cfg):
        answer = _ollama_get(cfg.backend.url, "/api/tags", time.monotonic() + ENGINE_PS_S)
        for m in (answer or {}).get("models") or [] if isinstance(answer, dict) else []:
            name = m.get("name") or m.get("model") if isinstance(m, dict) else None
            if isinstance(name, str) and _gb(m.get("size")):
                sizes[name] = _gb(m.get("size"))
        return sizes
    rows = (engine_listing(cfg) if listing is None else listing) or []
    for m in links.elsewhere(rows) + links.here(rows):  # this Mac's copy counts when there is one
        if isinstance(m.get("modelKey"), str) and _gb(m.get("sizeBytes")):
            sizes[m["modelKey"]] = _gb(m.get("sizeBytes"))
    return sizes


def model_figure(default: str, ps, size: float | None = None, device: str | None = None) -> dict:
    """The "Model" figure for the app: how much memory the default model takes, or that it is not
    loaded."""
    if ps is None:
        return {"label": "Model", "value": "Unknown",
                "help": f"Could not ask the LLM engine whether {default} is in memory."}
    engine, held, far = ps
    if device:
        return {"label": "Model", "value": "Elsewhere",
                "help": f"{default} is not on this Mac: decisions run on {device}, through LM Link."}
    info = held.get(default)
    if info is None and default in far:
        return {"label": "Model", "value": "Elsewhere",
                "help": f"{default} is in memory on another computer: decisions run there, through LM Link, until it leaves."}
    if info is None:
        return {"label": "Model", "value": "Not loaded",
                "help": f"{default} is not in memory. {engine} loads it for the first decision, "
                        f"which then takes a few seconds" + (f" and about {size:.1f} GB" if size else "") + "."}
    parts = []
    if info.get("context_length"):
        parts.append(f"context {info['context_length']:,}")
    if info.get("busy") is not None:
        parts.append("answering now" if info["busy"] else "idle")
    if info.get("last_used"):
        parts.append(f"last used {info['last_used'][11:16]}")
    gb = info.get("memory_gb")
    return {"label": "Model", "value": f"{gb:.1f} GB" if gb else "Loaded",
            "help": f"{default} is in memory in {engine}" + (": " + ", ".join(parts) if parts else "") + "."}


# The MCP tools that take a decision model; none takes an ordinary LLM.
DECIDING = ["decide", "decide_choice", "decide_score", "decide_noul"]


def models_json(cfg) -> tuple[dict, str | None]:
    """(the models list, why the backend's models are missing or None)."""
    from .backend import BackendError
    default = cfg.backend.default_model
    models = [{"name": default, "kind": "decision", "default": True, "loaded": None, "removable": False,
               "used_by": DECIDING, "default_for": DECIDING,
               "description": "The decision model set in this server's settings."}]
    try:
        result = asyncio.run(_quick_backend(cfg).models())
    except BackendError as e:
        return _with_engine(cfg, models), e.as_text()
    seen = {default}
    for entry in _backend_models(result.response):
        name = entry.get("id") or entry.get("name") or entry.get("key")
        if not isinstance(name, str) or not name.strip():
            continue
        if name == default:
            models[0]["loaded"] = _loaded(entry)
            continue
        if name in seen:
            continue
        seen.add(name)
        kind = _model_kind(entry, default, name)
        models.append({"name": name, "kind": kind, "default": False, "loaded": _loaded(entry),
                       "removable": False, "used_by": DECIDING if kind == "decision" else []})
    return _with_engine(cfg, models), None


def _with_engine(cfg, models: list[dict]) -> dict:
    """The models answer with what the engine says about memory, and the app's figure."""
    from . import modelstore
    ps = engine_ps(cfg)
    listing = [] if _is_ollama(cfg) else engine_listing(cfg) or []
    sizes = engine_sizes(cfg, listing)
    default = cfg.backend.default_model
    mine, far = links.here(listing), {e.get("modelKey"): e for e in links.elsewhere(listing)}
    entries = {e.get("modelKey"): e for e in mine} if _on_this_mac(cfg) else {}
    names = _linked_computers(time.monotonic() + ENGINE_PS_S) if far else {}
    devices = {n: names.get(e["deviceIdentifier"], "another computer") for n, e in far.items()
               if n not in {m.get("modelKey") for m in mine}}
    for m in models:
        if entry := entries.get(m["name"]):
            m["removable"] = not m["default"] and modelstore.removable(entry, default, mine)
            if entry.get("type") == "decision":
                m["repo"] = "/".join(str(entry.get("path")).split("/")[:2])
                if m["kind"] != "decision":
                    m.update(kind="decision", used_by=DECIDING)
        if device := devices.get(m["name"]):
            m["details"] = {"device": device}
            m["description"] = f"On {device}, through LM Link."
            if far[m["name"]].get("type") == "decision" and m["kind"] != "decision":
                m.update(kind="decision", used_by=DECIDING)
        if m["name"] in sizes:
            m["size_gb"] = sizes[m["name"]]
    if ps is not None:
        for m in models:
            info = ps[2 if m["name"] in devices else 1].get(m["name"])
            m["loaded"] = info is not None
            if info:
                m.update({k: v for k, v in info.items()})
    for m in models:
        m["can_default"] = [{"title": "decisions"}] if m["kind"] == "decision" and not m["default"] else []
        if m["default"]:
            m["default_titles"] = ["decisions"]
    return {"models": models, "figures": [model_figure(default, ps, sizes.get(default), devices.get(default))],
            "unused": [{"repo": r, "size_gb": round(size / 1e9, 2)} for r, size in modelstore.leftovers().items()]}


def _on_this_mac(cfg) -> bool:
    return urllib.parse.urlsplit(cfg.backend.url).hostname in LOCAL_HOSTS


def load_model(name: str, cfg) -> str:
    """Put a model in this Mac's memory; returns what was done."""
    if _is_ollama(cfg):
        if not _ollama_ask(cfg.backend.url, name, cfg.backend.load_timeout_s):
            raise CtlError(f"Ollama did not load {name!r}")
        return f"{name} is in memory"
    if not _on_this_mac(cfg):
        raise CtlError(f"the models are on another machine ({cfg.backend.url}); load them there", "unsupported")
    try:
        loaded = links.load(cfg.backend.url, name, cfg.backend.load_timeout_s)
    except links.LoadFailed as e:
        raise CtlError(f"{name} was not loaded: {str(e).rstrip('. ')}") from None
    return f"{name} is in memory; it leaves after {links.KEEP_LOADED_S // 60} minutes without a decision" if loaded \
        else f"{name} is already in memory"


def unload_model(name: str, cfg) -> str:
    """Take a model out of this Mac's memory, whatever it is loaded as; returns what was done."""
    if _is_ollama(cfg):
        if not _ollama_ask(cfg.backend.url, name, keep_alive=0):
            raise CtlError(f"Ollama did not unload {name!r}")
        return f"{name} left memory; the next decision loads it again"
    if not _on_this_mac(cfg):
        raise CtlError(f"the models are on another machine ({cfg.backend.url}); unload them there", "unsupported")
    lms = _lms_command()
    out = _quick_run([lms, "ps", "--json"], time.monotonic() + ENGINE_PS_S) if lms else None
    try:
        held = [m for m in json.loads(out) if isinstance(m, dict)] if out else None
    except (ValueError, TypeError):
        held = None
    if held is None:
        raise CtlError("LM Studio does not answer. Open it, then try again.", "not_running")
    copies = [m for m in held if name in (m.get("modelKey"), m.get("identifier")) and m.get("identifier")]
    mine, far = links.here(copies), links.elsewhere(copies)
    if not mine:
        if far:
            raise CtlError(f"{name!r} is in memory on another computer, through LM Link. Unload it there.", "unsupported")
        return f"{name} is not in memory"
    if any(m.get("status", "idle") != "idle" for m in mine):
        raise CtlError(f"{name} is answering now. Unload it when it is done.", "busy")
    # `lms unload` takes a name only: one that another computer uses too could take that copy out.
    taken = {m.get("identifier") for m in links.elsewhere(held)}
    for m in mine:
        if m["identifier"] in taken:
            continue
        p = subprocess.run([lms, "unload", m["identifier"]], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        if p.returncode:
            raise CtlError(f"LM Studio did not unload {name!r}: {(p.stderr or p.stdout).strip() or 'no reason given'}")
    if any(m["identifier"] in taken for m in mine):
        raise CtlError(f"{name!r} is in memory here and on another computer under the same name, and LM Studio's "
                       "command cannot tell them apart. Unload it in LM Studio.", "unsupported")
    return f"{name} left memory; the next decision loads it again"


def _names_to_unload(model: str) -> list[str]:
    """The names to unload before `model` is removed: never one that another computer holds too."""
    lms = _lms_command()
    out = _quick_run([lms, "ps", "--json"], time.monotonic() + ENGINE_PS_S) if lms else None
    try:
        held = [m for m in json.loads(out) if isinstance(m, dict)] if out else []
    except (ValueError, TypeError):
        return []
    return links.only_here(held, model)


def _confirm(args, question: str) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise CtlError("needs confirmation; add --yes", "confirm")
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def set_default_model(name: str, cfg) -> str:
    """Use a model when none is named: writes it to config.local.toml; returns what was done."""
    from . import modelstore
    old = cfg.backend.default_model
    if name == old:
        return f"{name} is already the default"
    found, problem = models_json(cfg)
    kind = next((m["kind"] for m in found["models"] if m["name"] == name), None)
    if kind is None:
        raise CtlError(f"no model named {name!r}" + (f": {problem}" if problem else " (decidectl models list)"), "not_found")
    if kind != "decision":
        raise CtlError(f"{name!r} is not a decision model", "unsupported")
    local = cfg.base.with_name("config.local.toml")
    with modelstore.exclusive():
        text = with_default_model(local.read_text() if local.exists() else "", name)
        try:
            new = load_config(cfg.base, local_text=text)
        except ValueError as e:
            raise CtlError(f"the new config would be invalid ({e}); nothing changed", "invalid_config") from None
        if new.backend.default_model != name:
            raise CtlError("DECISION_MODEL is set, which overrules the settings file; change it there", "set_elsewhere")
        mode = local.stat().st_mode & 0o777 if local.exists() else 0o644
        write_private(local.resolve(), text)  # a link stays a link
        local.chmod(mode)
    return f"{name} is now the default, instead of {old}\nrestart to apply: decidectl restart"


def change_models(args, cfg) -> int:
    """discover, add, remove, load, unload, default and clean: the decision models in LM Studio on this Mac."""
    from . import modelstore
    say = lambda m: print(m, file=sys.stderr if getattr(args, "json", False) else sys.stdout, flush=True)  # noqa: E731
    if args.models_cmd in ("load", "unload"):
        say((load_model if args.models_cmd == "load" else unload_model)(args.name, cfg))
        return 0
    if args.models_cmd == "default":
        say(set_default_model(args.name, cfg))
        return 0
    if _is_ollama(cfg):
        raise CtlError("the models are Ollama's: use `ollama pull NAME` and `ollama rm NAME`", "unsupported")
    if not _on_this_mac(cfg):
        raise CtlError(f"the models are on another machine ({cfg.backend.url}); add and remove them there", "unsupported")
    if args.models_cmd == "clean":
        left = modelstore.leftovers()
        if not left:
            say("nothing to clean: no download was left unfinished")
            return 0
        for repo, size in left.items():
            say(f"  {size / 1e9:5.1f} GB  {repo} (unfinished)")
        if not _confirm(args, "Delete these unfinished downloads?"):
            return 1
        with modelstore.exclusive():
            say(f"freed {modelstore.clean() / 1e9:.1f} GB")
        return 0
    listing = lambda: engine_listing(cfg)  # noqa: E731
    if args.models_cmd == "discover":
        have = {"/".join(str(m.get("path")).split("/")[:2]) for m in listing() or []}
        found = modelstore.discover(args.days, args.search, args.all)
        for c in found:
            c["details"]["downloaded"] = c["repo"] in have
            c["details"]["configured"] = c["repo"] in have
            c["note"] = "; ".join(x for x in ("already in LM Studio" if c["repo"] in have else "", c["note"] or "") if x) or None
        if args.json:
            _print_json({"candidates": found})
            return 0
        for c in found:
            say(f"  {str(c['updated'])[:10]}  {c['repo']}  {c['size_gb'] or '?'} GB, licence {c['licence'] or '?'}"
                + (f"; {c['note']}" if c["note"] else ""))
        say("\nUse one:  decidectl models add REPO" if found else "  none")
        return 0
    if args.models_cmd == "remove":
        rows = listing()
        mine = None if rows is None else links.here(rows)
        if rows and args.name in {m.get("modelKey") for m in links.elsewhere(rows)} - {m.get("modelKey") for m in mine}:
            raise CtlError(f"{args.name!r} is on another computer, through LM Link. Remove it there.", "unsupported")
        done = modelstore.remove(args.name, cfg.backend.default_model, mine, _lms_command(),
                                 lambda question: _confirm(args, question), lambda: _names_to_unload(args.name))
        if done:
            say(done)
        return 0 if done else 1

    repo = args.repo or args.name  # NAME is there for the tool contract: LM Studio names a model itself
    if listing() is None:
        raise CtlError("LM Studio does not answer. Open it, then try again.", "not_running")

    def stopped() -> None:
        message = "Stopped: the model was not added. Adding it again continues the download."
        print(f"\ndecidectl: {message}", file=sys.stderr)
        if args.json:
            _print_json({"error": {"code": "interrupted", "message": message}})
    entry = modelstore.add(repo, args.quant, listing, say, stopped)
    name = entry["modelKey"]
    say(f"added {name!r}. Ask for it by name, or make it the default: decidectl models default {name}"
        f"\nRemove it again with: decidectl models remove {name}")
    if args.json:
        _print_json({"name": name, "kind": "decision", "repo": repo, "default": False, "removable": True,
                     "size_gb": _gb(entry.get("sizeBytes")), "used_by": DECIDING})
    return 0


def cmd_models(args) -> int:
    cfg = load_config(args.config)
    if args.models_cmd not in (None, "list"):
        from .modelstore import StoreError
        try:
            return change_models(args, cfg)
        except StoreError as e:
            raise CtlError(str(e), e.code) from None
    out, problem = models_json(cfg)
    if problem:
        print(f"decidectl: the backend's models are not listed: {problem}", file=sys.stderr)
    if args.json:
        _print_json(out)
        return 0
    for m in out["models"]:
        print(f"{m['name']:40} {m['kind']:9}{'  default' if m['default'] else ''}")
    return 0


def cmd_update(args) -> int:
    from .updater import Updater, changes_json
    if args.json and not args.check:
        raise CtlError("--json goes with --check only", "usage")
    u = Updater(args.config, cooldown_days=args.cooldown_days,
                log=lambda m: print(m, file=sys.stderr if args.json else sys.stdout, flush=True))
    if args.back or args.cleanup:
        status = u.go_back(restart=not args.no_restart) if args.back else u.cleanup()
        return 0 if status["result"] in ("went-back", "cleaned") else 1
    if args.check:
        from .updater import StepFailed
        try:
            changes = u.check()
        except (StepFailed, subprocess.SubprocessError) as e:
            why = e.reason() if isinstance(e, StepFailed) else str(e).splitlines()[0] if str(e) else type(e).__name__
            raise CtlError(f"could not work out the update: {why}") from None
        if args.json:
            _print_json(changes_json(changes))
            return 0
        if changes.get("note"):
            print(changes["note"])
        for p in changes.get("problems", []):
            print(f"held (an update would not apply): {p}")
        for r in changes["runtime"]:
            print(f"{r['name']}: {r['old']} -> {r['new']} (released {r['released']})")
        for p in changes["packages"]:
            print(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}"
                  + (f" (released {p['released']})" if p.get("released") else ""))
        for w in changes["waiting"]:
            print(f"waiting (released {w['released']}; younger than {args.cooldown_days:g} days, or date unknown): "
                  f"{w['name']} {w['old']} -> {w['new']}")
        for h in changes["held"]:
            print(f"not updated automatically: {h['name']} {h['available']} is available (now {h['current']})")
        if not changes["runtime"] and not changes["packages"] and not changes.get("problems") and not changes.get("note"):
            print(f"up to date (counting releases at least {args.cooldown_days:g} days old)")
        return 0
    status = u.apply(restart=not args.no_restart)
    return 0 if status["result"] in ("updated", "up-to-date") else 1


def cmd_autoupdate(args) -> int:
    from . import updater
    if args.json:
        if args.action != "status":
            raise CtlError("--json goes with status only", "usage")
        _print_json(updater.schedule_json(load_config(args.config).server.log_dir))
        return 0
    if args.action == "enable":
        try:
            when = updater.enable_schedule(args.weekday, args.time, args.cooldown_days,
                                           load_config(args.config).server.log_dir, args.config)
        except ValueError as e:
            raise CtlError(str(e)) from None
        except subprocess.CalledProcessError as e:
            raise CtlError(f"launchctl could not load the update job ({e}); see `launchctl print "
                           f"gui/{os.getuid()}/{updater.UPDATE_LABEL}`") from None
        print(f"automatic updates on: {when}, releases at least {args.cooldown_days:g} days old.")
    elif args.action == "disable":
        print("automatic updates off" if updater.disable_schedule() else "automatic updates were not on")
    else:
        print(f"automatic updates: {updater.schedule_description() or 'off (decidectl autoupdate enable)'}")
        path = load_config(args.config).server.log_dir / "update-status.json"
        if path.exists():
            st = json.loads(path.read_text())
            print(f"last run: {st.get('finished', '?')}: {st.get('result')}"
                  + (f", {len(st['packages']) + len(st.get('runtime') or [])} change(s)" if st.get("result") in ("updated", "rolled-back") else ""))
            if st.get("error"):
                print("  error: " + st["error"].splitlines()[0][:200])
        else:
            print("last run: never")
    return 0


def _cooldown_days(text: str) -> float:
    """A cooling-off period: a finite number of days, zero or more. A negative one would put the
    cutoff in the future and let every release through."""
    try:
        days = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of days: {text!r}") from None
    if not math.isfinite(days) or days < 0:
        raise argparse.ArgumentTypeError(f"must be zero or more days, got {text!r}")
    return days


def _common(default) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument("--config", default=default, help="config file (default: config.toml in the project)")
    return common


def build_parser() -> argparse.ArgumentParser:
    # --config is accepted before or after the command. The subcommands' copy has no default, so
    # it never overwrites a --config given before the command (argparse would otherwise apply
    # the subparser's default on top of the root's value).
    common = _common(argparse.SUPPRESS)
    ap = argparse.ArgumentParser(prog="decidectl", parents=[_common(None)], allow_abbrev=False, description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    p = sub.add_parser("status", parents=[common], help="service state and backend health")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("version", parents=[common], help="version and Orion Playbook tool contract")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout")
    p.set_defaults(func=cmd_version)

    p = sub.add_parser("models", parents=[common], help="decision models: list, discover, add, remove, load, unload, default, clean")
    ms = p.add_subparsers(dest="models_cmd", required=True)
    m = ms.add_parser("list", parents=[common], help="the default model and the backend's models")
    m.add_argument("--json", action="store_true", help="one JSON object on stdout")
    m = ms.add_parser("discover", parents=[common], help="decision models on Hugging Face, for LM Studio")
    m.add_argument("--kind", choices=["decision"], help="there is only one")
    m.add_argument("--days", type=float, help="updated within this many days (default: any time)")
    m.add_argument("--search", help="words in the repo name; also shows newer kinds, as --all")
    m.add_argument("--all", action="store_true", help="also newer kinds from accounts other than ggml-org")
    m.add_argument("--json", action="store_true", help="one JSON object on stdout")
    m = ms.add_parser("add", parents=[common], help="download a decision model into LM Studio",
                      description="Download a decision model from Hugging Face into LM Studio, checked and at a version "
                                  "at least 7 days old.")
    m.add_argument("name", help="the Hugging Face repo, e.g. ggml-org/Clef-GGUF (or any name, then the repo)")
    m.add_argument("repo", nargs="?", help="the repo, when a name comes first; LM Studio names the model itself")
    m.add_argument("--quant", help="which version of the file, e.g. Q8_0 (default Q4_K_M)")
    m.add_argument("--json", action="store_true", help="one JSON object on stdout")
    m = ms.add_parser("remove", parents=[common], help="move a decision model to the Trash (never the default)")
    m.add_argument("name", help="its name in `models list`")
    m.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    m = ms.add_parser("load", parents=[common], help="put this Mac's copy in memory now, so the next decision does not wait")
    m.add_argument("name", help="its name in `models list`")
    m = ms.add_parser("unload", parents=[common], help="give a model's memory back now; the next decision loads it again")
    m.add_argument("name", help="its name in `models list`")
    m = ms.add_parser("default", parents=[common], help="use this model when none is named")
    m.add_argument("name", help="its name in `models list`")
    m = ms.add_parser("clean", parents=[common], help="delete downloads that were stopped halfway")
    m.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("tokens", parents=[common], help="consumer tokens: add, list, revoke")
    ts = p.add_subparsers(dest="tokens_cmd", required=True)
    a = ts.add_parser("add", parents=[common], help="create a token for a consumer (printed once)")
    a.add_argument("name")
    a.add_argument("--save-client", action="store_true",
                   help="write it with the server URL into the client config file for `decide`, instead of printing it")
    a.add_argument("--client-config", metavar="FILE",
                   help="with --save-client: the client config file to write (default: as for `decide`)")
    a.add_argument("--save-to", metavar="FILE",
                   help="write the token to FILE (mode 600) instead of printing it, to hand it to that program later")
    a.add_argument("--json", action="store_true", help='print {"name", "token"} as one JSON object')
    ts.add_parser("list", parents=[common], help="consumer names and creation dates").add_argument(
        "--json", action="store_true", help="one JSON object on stdout")
    ts.add_parser("revoke", parents=[common], help="delete a consumer's token").add_argument("name")
    p.set_defaults(func=cmd_tokens)

    p = sub.add_parser("backend-key", parents=[common], help="store the backend's API key (prompt or stdin); refuses if the key file already holds one")
    p.set_defaults(func=cmd_backend_key)

    p = sub.add_parser("setup", parents=[common], help="ask for the backend's API key if it needs one, check it and store it")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("connect", parents=[common], help="register with an MCP client")
    p.add_argument("client", choices=["claude-code"])
    p.add_argument("--server-name", default="decision", help="name in Claude Code (default: decision)")
    p.add_argument("--token-name", default="claude-code", help="consumer token name (default: claude-code)")
    p.add_argument("--replace-token", action="store_true", help="replace an existing registration (user scope) and token of those names")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("selftest", parents=[common], help="live round trip over MCP")
    p.add_argument("--client-config", help="client config file (default: as for `decide`)")
    p.add_argument("--timeout", type=float, default=300, help="seconds (the first call may load the model)")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("config", parents=[common], help="effective configuration")
    p.add_argument("--json", action="store_true", help="one JSON object on stdout (never a secret)")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("update", parents=[common], help="update packages: cooling-off, tests, self-test, rollback")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--check", action="store_true", help="only report what would change")
    what.add_argument("--back", action="store_true",
                      help="return to the version before the last update, and turn automatic updates off")
    what.add_argument("--cleanup", action="store_true",
                      help="only remove old downloads; this version and the previous one stay")
    p.add_argument("--cooldown-days", type=_cooldown_days, default=7)
    p.add_argument("--no-restart", action="store_true", help="do not restart or self-test (tests still run)")
    p.add_argument("--json", action="store_true", help="with --check: one JSON object on stdout")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("autoupdate", parents=[common], help="weekly automatic update: enable, disable, status")
    p.add_argument("action", choices=["enable", "disable", "status"])
    p.add_argument("--weekday", default="sun")
    p.add_argument("--time", default="03:00", help="HH:MM, local time")
    p.add_argument("--cooldown-days", type=_cooldown_days, default=7)
    p.add_argument("--json", action="store_true", help="with status: one JSON object on stdout")
    p.set_defaults(func=cmd_autoupdate)

    for name, script, help_ in (("start", "decision-server.sh", "start the launchd agent"),
                                ("stop", "decision-server.sh", "stop it"),
                                ("restart", "decision-server.sh", "restart it"),
                                ("logs", "decision-server.sh", "follow the log"),
                                ("check", "health-check.sh", "health and auth checks (exit 0 = ok)"),
                                ("install", "install.sh", "install or reinstall the launchd agent"),
                                ("upgrade", "upgrade.sh", "apply uv.lock, restart, check"),
                                ("uninstall", "uninstall.sh", "remove the agents (--purge: and the environment)")):
        p = sub.add_parser(name, parents=[common], help=help_ + "; other arguments go to the script, as given")
        p.set_defaults(func=lambda a, n=name, s=script: _script(s, *([] if s != "decision-server.sh" else [n]), *a.extra),
                       extra=[])
    return ap


SCRIPT_COMMANDS = ("start", "stop", "restart", "logs", "check", "install", "upgrade", "uninstall")


def _split_script_args(argv: list[str]) -> tuple[list[str], list[str]]:
    """For a script command, the arguments after its name go to the script verbatim and in order
    (`uninstall --purge`, `install --cooldown-days 3`), except --config, which is decidectl's.
    Returns (what argparse parses, what the script gets)."""
    i, ours = 0, []
    while i < len(argv) and argv[i].startswith("-"):  # options before the command
        ours.append(argv[i])
        if argv[i] == "--config" and i + 1 < len(argv):
            ours.append(argv[i + 1])
            i += 1
        i += 1
    if i >= len(argv) or argv[i] not in SCRIPT_COMMANDS:
        return argv, []
    ours.append(argv[i])
    rest, extra = argv[i + 1:], []
    if "-h" in rest or "--help" in rest:  # decidectl's own help for the command
        return argv, []
    j = 0
    while j < len(rest):
        if rest[j] == "--config" and j + 1 < len(rest):
            ours += rest[j:j + 2]
            j += 2
            continue
        if rest[j].startswith("--config="):
            ours.append(rest[j])
        else:
            extra.append(rest[j])
        j += 1
    return ours, extra


def main(argv: list[str] | None = None) -> int:
    ours, extra = _split_script_args(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(ours)
    if extra:
        args.extra = extra
    from .mcpclient import ClientError
    from .updater import Interrupted
    try:
        if args.config or os.environ.get("DECISION_MCP_CONFIG"):
            # The scripts (start, restart, check, install, upgrade, ...) and the updater's child
            # processes read the config from the environment, and run in the project folder: hand
            # them the chosen file as an absolute path.
            chosen = config_path(args.config)
            os.environ["DECISION_MCP_CONFIG"] = str(chosen)
            installed = installed_config()
            if installed and Path(installed).resolve() != chosen and args.cmd != "install":
                print(f"decidectl: note: the installed service uses {installed}; this command uses {chosen}",
                      file=sys.stderr)
        return args.func(args)
    except (CtlError, ClientError, ValueError, OSError) as e:  # one line, no traceback
        print(f"decidectl: {e}", file=sys.stderr)
        if getattr(args, "json", False):
            code = e.code if isinstance(e, CtlError) else "config_error" if isinstance(e, ValueError) else "failed"
            _print_json({"error": {"code": code, "message": str(e) or type(e).__name__}})
        return 1
    except KeyboardInterrupt:  # Ctrl-C during `logs` or a long command
        return 130
    except Interrupted:  # SIGTERM during an update (already rolled back and recorded)
        return 143


if __name__ == "__main__":
    sys.exit(main())
