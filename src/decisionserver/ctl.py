"""decidectl: manage decision-mcp-server.

  decidectl status                          is it running, can it reach the backend
  decidectl tokens add|list|revoke NAME     consumer tokens (add cli --save-client for `decide`)
  decidectl backend-key                    store the backend's API key (prompt or stdin; never replaces one)
  decidectl connect claude-code             register the server with Claude Code (user scope)
  decidectl selftest                        live MCP round trip: French double-charge -> billing
  decidectl config                          show the effective configuration
  decidectl update [--check]                update packages (cooling-off, tests, rollback)
  decidectl autoupdate enable|disable|status   weekly automatic update
  decidectl start|stop|restart|logs|check|install|upgrade|uninstall

The selftest uses the same client config as `decide` (url and token).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .config import PROJECT_DIR, base_url, check_key, config_path, installed_config, load_config
from .files import write_private
from .tokens import TokenStore

SCRIPTS = PROJECT_DIR / "scripts"
SELFTEST_STATE = ("Bonjour, j'ai été débité deux fois pour ma commande de la semaine dernière. "
                  "Pouvez-vous me rembourser le doublon ?")
SELFTEST_CRITERIA = {
    "billing": "payments, invoices, refunds, double or wrong charges",
    "technical": "bugs, errors, outages, something does not work",
    "sales": "pricing, plans, quotes, buying more",
    "other": "anything else",
}


class CtlError(Exception):
    pass


def _script(name: str, *args: str) -> int:
    return subprocess.call(["/bin/bash", str(SCRIPTS / name), *args])


def cmd_status(args) -> int:
    cfg = load_config(args.config)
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
    except (urllib.error.URLError, OSError):
        pass
    return rc


def cmd_tokens(args) -> int:
    cfg = load_config(args.config)
    store = TokenStore(cfg.server.tokens_file)
    if args.tokens_cmd == "add":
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
    from .cli import client_config_path
    from .mcpclient import ClientError, Endpoint, call_tool, list_tools, mcp_url, read_client_config
    path = client_config_path(args)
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


def cmd_config(args) -> int:
    cfg = load_config(args.config)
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


def cmd_update(args) -> int:
    from .updater import Updater
    u = Updater(args.config, cooldown_days=args.cooldown_days, log=lambda m: print(m, flush=True))
    if args.check:
        from .updater import StepFailed
        try:
            changes = u.check()
        except (StepFailed, subprocess.SubprocessError) as e:
            raise CtlError(f"could not work out the update: {str(e).splitlines()[0] if str(e) else type(e).__name__}") from None
        if changes.get("note"):
            print(changes["note"])
        for p in changes.get("problems", []):
            print(f"held (an update would not apply): {p}")
        for p in changes["packages"]:
            print(f"package {p['name']}: {p['old'] or '-'} -> {p['new'] or 'removed'}"
                  + (f" (released {p['released']})" if p.get("released") else ""))
        for w in changes["waiting"]:
            print(f"waiting (released {w['released']}; younger than {args.cooldown_days:g} days, or date unknown): "
                  f"{w['name']} {w['old']} -> {w['new']}")
        if not changes["packages"] and not changes.get("problems") and not changes.get("note"):
            print(f"up to date (counting releases at least {args.cooldown_days:g} days old)")
        return 0
    status = u.apply(restart=not args.no_restart)
    return 0 if status["result"] in ("updated", "up-to-date") else 1


def cmd_autoupdate(args) -> int:
    from . import updater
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
                  + (f", {len(st['packages'])} package(s) changed" if st.get("result") in ("updated", "rolled-back") else ""))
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

    sub.add_parser("status", parents=[common], help="service state and backend health").set_defaults(func=cmd_status)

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
    ts.add_parser("list", parents=[common], help="consumer names and creation dates")
    ts.add_parser("revoke", parents=[common], help="delete a consumer's token").add_argument("name")
    p.set_defaults(func=cmd_tokens)

    p = sub.add_parser("backend-key", parents=[common], help="store the backend's API key (prompt or stdin); refuses if the key file already holds one")
    p.set_defaults(func=cmd_backend_key)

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

    sub.add_parser("config", parents=[common], help="effective configuration").set_defaults(func=cmd_config)

    p = sub.add_parser("update", parents=[common], help="update packages: cooling-off, tests, self-test, rollback")
    p.add_argument("--check", action="store_true", help="only report what would change")
    p.add_argument("--cooldown-days", type=_cooldown_days, default=7)
    p.add_argument("--no-restart", action="store_true", help="do not restart or self-test (tests still run)")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("autoupdate", parents=[common], help="weekly automatic update: enable, disable, status")
    p.add_argument("action", choices=["enable", "disable", "status"])
    p.add_argument("--weekday", default="sun")
    p.add_argument("--time", default="03:00", help="HH:MM, local time")
    p.add_argument("--cooldown-days", type=_cooldown_days, default=7)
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
        return 1
    except KeyboardInterrupt:  # Ctrl-C during `logs` or a long command
        return 130
    except Interrupted:  # SIGTERM during an update (already rolled back and recorded)
        return 143


if __name__ == "__main__":
    sys.exit(main())
