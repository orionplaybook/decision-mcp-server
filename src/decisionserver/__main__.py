"""Entry point: `decision-mcp-server [--config FILE] [--port P] [--check-config] [--debug-content]`."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys
from urllib.parse import urlsplit

import uvicorn

from .config import base_url, is_loopback, load_config
from .server import create_app
from .tokens import TokenStore


def setup_logging(log_dir, debug_content: bool) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(log_dir / "decision-mcp-server.log", maxBytes=10 * 2**20,
                                                   backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    if sys.stderr.isatty():
        root.addHandler(logging.StreamHandler())
    root.setLevel(logging.INFO)
    logging.getLogger("decisionserver").setLevel(logging.DEBUG if debug_content else logging.INFO)
    # Libraries can log request details (headers, bodies); keep them at warnings.
    for noisy in ("uvicorn.access", "httpx", "httpcore", "httpx2", "mcp", "sse_starlette"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="decision-mcp-server")
    ap.add_argument("--config")
    ap.add_argument("--port", type=int)
    ap.add_argument("--check-config", action="store_true", help="validate the config, then exit")
    ap.add_argument("--debug-content", action="store_true",
                    help="log the state, questions and answers (never in normal operation)")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.port:
        cfg.server.port = args.port
    if args.debug_content:
        cfg.server.log_content = True
    if not is_loopback(cfg.server.host):
        sys.exit(f"decision-mcp-server: refusing to listen on {cfg.server.host}: this server binds to loopback "
                 "only (127.0.0.1). Put a TLS reverse proxy in front of it to reach it from other machines.")
    if args.check_config:
        b = cfg.backend
        print(f"config OK: {', '.join(str(p) for p in cfg.source)}")
        print(f"  listen  {base_url(cfg.server)}/mcp")
        print(f"  backend {b.url}{b.decide_path}, default model {b.default_model}, "
              f"API key {b.key_status()}")
        print(f"  tokens  {cfg.server.tokens_file} ({TokenStore(cfg.server.tokens_file).count()} consumer(s))")
        return
    setup_logging(cfg.server.log_dir, cfg.server.log_content)
    log = logging.getLogger("decisionserver")
    log.info("config: %s; backend %s, default model %s, API key %s", ", ".join(str(p) for p in cfg.source),
             cfg.backend.url, cfg.backend.default_model, cfg.backend.key_status())
    if not is_loopback(urlsplit(cfg.backend.url).hostname or "") and urlsplit(cfg.backend.url).scheme == "http":
        log.warning("the backend %s is not on this machine and uses plain http: its API key and every "
                    "state travel unencrypted; use https", cfg.backend.url)
    store = TokenStore(cfg.server.tokens_file)
    for warning in (store.check_permissions(), cfg.backend.key_file_warning()):
        if warning:
            log.warning(warning)
    uvicorn.run(create_app(cfg, store=store), host=cfg.server.host, port=cfg.server.port, log_config=None,
                access_log=False, server_header=False, timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
