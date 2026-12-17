"""Strict JSON and durable local files. No external dependencies."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile


class IntegrityError(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise IntegrityError(reason)


def _unique(pairs):
    out = dict(pairs)
    require(len(pairs) == len(out), "duplicate JSON key")
    return out


def _nonfinite(value):
    raise IntegrityError("non-finite JSON number")


def loads(data):
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_nonfinite)


def read(path):
    return loads(Path(path).read_bytes())


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(obj):
    return sha(canonical(obj).encode())


def file_sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(data, (str, bytes)):
        data = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)+"\n"
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data.encode() if isinstance(data, str) else data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temp.name).unlink(missing_ok=True)


@contextlib.contextmanager
def exclusive(path):
    """A live lock wins over a stale PID, even if the last heartbeat is late."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield f
