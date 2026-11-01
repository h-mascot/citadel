#!/usr/bin/env python3
"""Create a new random credential file for an operator-approved Citadel client.

The file is created 0600 with O_EXCL inside an existing-or-new 0700 directory
owned by the current user, outside any git checkout. An existing file is never
overwritten, and the credential value is never printed or logged; distribute it
out of band by reading the file.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import stat
from pathlib import Path


def _inside_git_checkout(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def create_secret_file(path: Path, *, nbytes: int = 48) -> dict[str, object]:
    if not path.is_absolute():
        raise ValueError("path must be absolute")
    if nbytes < 32:
        raise ValueError("at least 32 random bytes are required")
    checkout = _inside_git_checkout(path.parent)
    if checkout is not None:
        raise ValueError(f"refusing to create a credential inside a git checkout: {checkout}")
    parent = path.parent
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True)
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError("parent directory must be a 0700 directory owned by the current user")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (secrets.token_urlsafe(nbytes) + "\n").encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    final = os.lstat(path)
    return {
        "ok": True,
        "path": str(path),
        "mode": f"{stat.S_IMODE(final.st_mode):04o}",
        "bytes": final.st_size,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--random-bytes", type=int, default=48)
    args = parser.parse_args(argv)
    try:
        result = create_secret_file(args.out, nbytes=args.random_bytes)
    except (OSError, ValueError) as exc:
        result = {"ok": False, "path": str(args.out), "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
