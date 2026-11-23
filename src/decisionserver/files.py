"""Writing private files (tokens, keys, client configs) safely.

A secret is written to a new mode-600 file in the target's folder and moved into place, so it is
never readable by others while being written, an existing file's looser mode is not inherited,
and a symlink at the target is replaced rather than followed."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def ensure_private_dir(path: Path) -> None:
    """Create `path` (and parents) if missing; only a folder created here is set to mode 700.
    An existing folder (the home folder, /tmp, ~/.config) is left as it is."""
    path = Path(path)
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    path.mkdir(parents=True, exist_ok=True)
    for d in missing:
        os.chmod(d, 0o700)


def write_private(path: Path, text: str, replace: bool = True) -> None:
    """Atomically replace `path` with `text`, mode 600. With replace=False the file must not exist
    when it is put in place (FileExistsError otherwise): nothing that appeared meanwhile, a key
    stored from another terminal for instance, is ever overwritten."""
    path = Path(path)
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())  # on disk before it replaces the old file (power loss)
        os.chmod(tmp, 0o600)
        if replace:
            os.replace(tmp, path)
        else:
            os.link(tmp, path)  # fails if path exists, even as a dangling symlink
            Path(tmp).unlink()
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
