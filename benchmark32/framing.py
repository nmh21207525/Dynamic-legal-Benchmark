"""Transparent framing for a batch of independent native jobs. One logical JSON record per exchange."""
from __future__ import annotations

import re
from courtkit.util import sha
from .models import Stop

MAX_FRAME=64*1024**2
MAX_MESSAGE=256*1024**2
CHUNK=1024**2
PREFIX=b"!dc35-ipc-1 "
LIMIT=b"!dc35-ipc-limit\n"


def write_all(out,data):
    view=memoryview(data)
    while view:
        n=out.write(view)
        if not n:
            raise Stop("ipc_short_write")
        view=view[n:]


def write_packet(out,data):
    size=len(data)
    if size>MAX_MESSAGE:
        write_all(out,LIMIT)
        out.flush()
        raise Stop("ipc_message_limit")
    if not data.startswith(b"{") or not data.endswith(b"}\n"):
        raise Stop("ipc_invalid_envelope")
    if size<=MAX_FRAME:
        write_all(out,data)
    else:
        # A single lane is still measured against its own API limits after reassembly.
        header=PREFIX+str(size).encode("ascii")+b" "+sha(data).encode("ascii")+b"\n"
        write_all(out,header)
        view=memoryview(data)
        for start in range(0,size,CHUNK):
            write_all(out,view[start:start+CHUNK])
    out.flush()


def read_packet(stream):
    line=stream.readline(MAX_FRAME+1)
    if not line:
        return b""
    if line==LIMIT:
        raise Stop("ipc_message_limit")
    if len(line)>MAX_FRAME or not line.endswith(b"\n"):
        raise Stop("ipc_incomplete_frame")
    if line.startswith(b"{") and line.endswith(b"}\n"):
        return line
    m=re.fullmatch(PREFIX+rb"([1-9]\d{0,8}) ([a-f0-9]{64})\n",line)
    if not m:
        raise Stop("ipc_malformed_header")
    size=int(m[1])
    if not MAX_FRAME<size<=MAX_MESSAGE:
        raise Stop("ipc_message_limit")
    # No allocation based only on a peer's declared size.
    data=bytearray()
    while len(data)<size:
        part=stream.read(min(size-len(data),CHUNK))
        if not part:
            raise Stop("ipc_partial_message")
        data.extend(part)
    if sha(data).encode("ascii")!=m[2] or not data.startswith(b"{") or not data.endswith(b"}\n"):
        raise Stop("ipc_digest_mismatch")
    return data
