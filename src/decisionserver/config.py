"""Configuration, in layers (each overrides the one before):

  1. config.toml in the project folder: every setting, with its default;
  2. another base file, when one is chosen: --config, else $DECISION_MCP_CONFIG, else the one the
     installed launchd job was given (so `decidectl` and `decide` use the service's config);
  3. config.local.toml next to the base file in use (machine-specific settings such as file
     paths; never part of a public copy).

A relative path in a file is relative to that file's folder. Settings are type-checked.
Environment variables override single values:

  DECISION_BACKEND_URL       [backend].url
  DECISION_MODEL             [backend].default_model
  DECISION_BACKEND_API_KEY   the backend's API key (instead of [backend].api_key_file)

No secrets live in the config files."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
DEFAULT_LABEL = "local.decision-mcp-server"


class KeyFormatError(ValueError):
    """The backend API key is not a single line of visible ASCII (it would corrupt the HTTP
    header, and httpx would quote it in its error)."""


def check_key(key: str) -> str:
    if not all(0x21 <= ord(c) <= 0x7E for c in key):
        raise KeyFormatError("the backend API key must be one line of visible ASCII characters (no spaces, "
                             "line breaks or other characters); store it again with `decidectl backend-key`")
    return key


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8110
    tokens_file: Path = Path("~/.config/decision-mcp-server/tokens.json")
    log_dir: Path = Path("~/Library/Logs/decision-mcp-server")
    log_content: bool = False
    max_request_kb: int = 256
    # Host header values accepted (DNS-rebinding protection), any port. Add a relay's name here.
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost", "[::1]",
                                                               "host.docker.internal"])


@dataclass
class BackendConfig:
    url: str = "http://127.0.0.1:1234"
    decide_path: str = "/v1/systemone"
    models_path: str = "/v1/models"
    load_path: str = ""
    default_model: str = "clef-flash"
    api_key_file: Path = Path("~/.config/decision-mcp-server/backend.key")
    connect_timeout_s: float = 3
    timeout_s: float = 60
    load_timeout_s: float = 300

    def api_key(self) -> str | None:
        """The key, from the environment or the key file; None when neither is set. Raises
        OSError when the key file exists but cannot be read, KeyFormatError when the key is not
        one line of visible ASCII."""
        if key := os.environ.get("DECISION_BACKEND_API_KEY", "").strip():
            return check_key(key)
        try:
            key = self.api_key_file.read_text().strip()
        except FileNotFoundError:
            return None
        return check_key(key) if key else None

    def key_status(self) -> str:
        """'set', 'not set' or 'unreadable (...)', for status output; never the key."""
        try:
            return "set" if self.api_key() else "not set"
        except KeyFormatError:
            return "invalid (not one line of visible ASCII; store it again with `decidectl backend-key`)"
        except (OSError, UnicodeDecodeError) as e:
            return f"unreadable ({self.api_key_file}: {getattr(e, 'strerror', None) or type(e).__name__})"

    def key_file_warning(self) -> str | None:
        """A warning if the key file is readable by other users."""
        try:
            if self.api_key_file.stat().st_mode & 0o077:
                return f"{self.api_key_file} is readable by other users; run: chmod 600 '{self.api_key_file}'"
        except OSError:
            pass
        return None


@dataclass
class ClientConfig:
    config_file: Path = Path("~/.config/decision-mcp-server/client.toml")


@dataclass
class Config:
    server: ServerConfig
    backend: BackendConfig
    client: ClientConfig
    source: list[Path] = field(default_factory=list)  # every file read, in order
    base: Path | None = None  # the base file in use (what --config names)


def is_loopback(host: str) -> bool:
    """True only for a loopback IP address (127.0.0.0/8, ::1) or the exact name localhost. A name
    that merely looks like one (127.example.net) may resolve to any address, so it is not."""
    host = (host or "").strip().strip("[]")
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def url_host(host: str) -> str:
    """A host as it is written in a URL: an IPv6 address in brackets."""
    try:
        return f"[{host}]" if ipaddress.ip_address(host).version == 6 else host
    except ValueError:
        return host


def base_url(server: ServerConfig) -> str:
    return f"http://{url_host(server.host)}:{server.port}"


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


_TABLES = {"server": ServerConfig, "backend": BackendConfig, "client": ClientConfig}


def _is(v, kind: str) -> bool:
    if kind == "bool":
        return isinstance(v, bool)
    if kind == "int":
        return isinstance(v, int) and not isinstance(v, bool)
    if kind == "float":
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    if kind == "list[str]":
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    return isinstance(v, str)  # str and Path are written as strings


def _read(path: Path) -> dict:
    """One config file: known tables and keys only, values of the right type, and relative paths
    anchored at this file's folder (not at whatever folder a command runs in)."""
    data = tomllib.loads(path.read_text())
    unknown = sorted(set(data) - set(_TABLES))
    if unknown:
        raise ValueError(f"{path}: unknown table(s) or top-level key(s): {', '.join(unknown)} "
                         f"(expected [{'], ['.join(_TABLES)}])")
    for table, cls in _TABLES.items():
        raw = data.get(table, {})
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: {table} must be a table: [{table}]")
        kinds = {f.name: str(f.type) for f in fields(cls)}
        for key, value in raw.items():
            if key not in kinds:
                raise ValueError(f"{path}: unknown setting [{table}] {key}")
            if not _is(value, kinds[key]):
                want = {"list[str]": "a list of strings", "Path": "a path (a string)"}.get(kinds[key], kinds[key])
                raise ValueError(f"{path}: [{table}] {key} must be {want}, got {value!r}")
            if kinds[key] == "Path":
                if not value.strip():
                    raise ValueError(f"{path}: [{table}] {key} is empty")
                p = Path(value).expanduser()
                raw[key] = str(p if p.is_absolute() else (path.parent / p).resolve())
    return data


def _build(cls, raw: dict):
    obj = cls(**raw)
    for f in fields(cls):
        if str(f.type) == "Path":
            setattr(obj, f.name, Path(str(getattr(obj, f.name))).expanduser())
    return obj


def _check(server: ServerConfig, backend: BackendConfig) -> None:
    if not 1 <= server.port <= 65535:
        raise ValueError(f"[server] port must be 1 to 65535, got {server.port}")
    if server.max_request_kb < 1:
        raise ValueError(f"[server] max_request_kb must be 1 or more, got {server.max_request_kb}")
    if "[" in server.host or "]" in server.host:
        raise ValueError(f"[server] host: write an IPv6 address without brackets (::1), got {server.host!r}")
    hosts = []
    for h in server.allowed_hosts:
        h = h.strip().lower()
        try:  # a bare IPv6 address is written in brackets, as in a Host header
            h = url_host(h) if not h.startswith("[") else h
        except ValueError:
            pass
        bare = h[1:-1] if h.startswith("[") and h.endswith("]") else None
        if not h or "%" in h or (bare is None and ":" in h) or (bare is not None and not _is_ip(bare)):
            raise ValueError(f"[server] allowed_hosts: {h!r} must be a host name or address without a port "
                             "(any port is accepted)")
        hosts.append(h)
    server.allowed_hosts = hosts
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(backend.url)
        parts.port  # raises ValueError for a port that is not a number from 0 to 65535
        ok = (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None
              and parts.password is None and parts.path in ("", "/") and not parts.query and not parts.fragment
              and "#" not in backend.url and "?" not in backend.url)
    except ValueError:
        ok = False
    if not ok:  # the value is not echoed: a URL with credentials would print them
        raise ValueError("[backend] url must be http(s)://host[:port] with nothing else (no path, query, "
                         "user or password; the paths are decide_path, models_path and load_path)")
    for name in ("connect_timeout_s", "timeout_s", "load_timeout_s"):
        if getattr(backend, name) <= 0:
            raise ValueError(f"[backend] {name} must be more than 0, got {getattr(backend, name)}")


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def installed_config() -> str | None:
    """The config file the installed launchd job was given ($DECISION_MCP_CONFIG in its plist)."""
    import plistlib
    label = os.environ.get("DECISION_MCP_LABEL") or DEFAULT_LABEL
    try:
        with open(Path.home() / "Library" / "LaunchAgents" / f"{label}.plist", "rb") as f:
            value = plistlib.load(f).get("EnvironmentVariables", {}).get("DECISION_MCP_CONFIG")
    except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
        return None
    return value if isinstance(value, str) and value else None


def config_path(path: str | os.PathLike | None = None) -> Path:
    """The base file in use, as an absolute path (see the layers above)."""
    chosen = path or os.environ.get("DECISION_MCP_CONFIG")
    if chosen:
        return Path(chosen).expanduser().resolve()
    if installed := installed_config():
        p = Path(installed).expanduser()
        p = p if p.is_absolute() else PROJECT_DIR / p  # the job runs in the project folder
        if not p.exists():
            raise FileNotFoundError(f"the installed service was given the config file {p}, which no longer "
                                    "exists: pass --config FILE (or set DECISION_MCP_CONFIG), then reinstall "
                                    "with that file: DECISION_MCP_CONFIG=FILE scripts/install.sh")
        return p.resolve()
    return PROJECT_DIR / "config.toml"


def with_default_model(text: str, name: str) -> str:
    """The text of config.local.toml with [backend] default_model = name; nothing else changes."""
    setting = f"default_model = {json.dumps(name)}"
    lines = text.splitlines()
    at = next((i for i, line in enumerate(lines) if re.fullmatch(r"\s*\[\s*[\"']?backend[\"']?\s*\]\s*(#.*)?", line)), None)
    if at is None:
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[backend]\n{setting}\n"
    for i in range(at + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            break
        if re.match(r"\s*[\"']?default_model[\"']?\s*=", lines[i]):
            lines[i] = setting
            return "\n".join(lines) + "\n"
    lines.insert(at + 1, setting)
    return "\n".join(lines) + "\n"


def load_config(path: str | os.PathLike | None = None, local_text: str | None = None) -> Config:
    """`local_text` stands in for config.local.toml: a change can be tried before it is written."""
    base = config_path(path)
    defaults = PROJECT_DIR / "config.toml"
    sources = [defaults] if defaults.exists() else []
    data = _read(defaults) if sources else {}
    if base != defaults:
        data = _merge(data, _read(base))
        sources.append(base)
    local = base.with_name("config.local.toml")
    if local_text is not None or local.exists():
        data = _merge(data, _read(local) if local_text is None else tomllib.loads(local_text))
        sources.append(local)
    server = _build(ServerConfig, data.get("server", {}))
    backend = _build(BackendConfig, data.get("backend", {}))
    client = _build(ClientConfig, data.get("client", {}))
    if url := os.environ.get("DECISION_BACKEND_URL"):
        backend.url = url
    if model := os.environ.get("DECISION_MODEL"):
        backend.default_model = model
    backend.url = backend.url.rstrip("/")
    for attr in ("decide_path", "models_path", "load_path"):
        v = getattr(backend, attr)
        if v and not v.startswith("/"):
            setattr(backend, attr, "/" + v)
    if not backend.default_model.strip():
        raise ValueError("[backend] default_model is empty")
    _check(server, backend)
    return Config(server=server, backend=backend, client=client, source=sources, base=base)
