"""Closed manifests, exclusive publication and real fresh-directory verification."""
from __future__ import annotations

import os
from pathlib import Path
from dataclasses import dataclass
from typing import Callable
import stat
import tempfile
from zipfile import ZipFile,ZipInfo,ZIP_DEFLATED

from courtkit.util import require,sha,file_sha,canonical,loads,read,digest
from courtkit.bundle import check_names, inspect, INDEX, bytes_of, materialize
from . import PROTOCOL

CASE = "court.independent.case"
SOURCE = "court.common.runtime"
TEST_RESULT = "court.isolated_test.result"
LIVE_RESULT = "court.authorized.result"
FAULT = "court.private.incident"
SUMS = "SHA256SUMS"


def sums(index):
    return "".join(f"{index[k]['sha256']}  {k}\n" for k in sorted(index))


@dataclass(frozen=True)
class PendingExchange:
    """One immutable local receipt to encode when its ZIP member is visited."""
    encode: Callable[[],bytes]


def package(path,kind,contents,metadata):
    """An existing byte-identical release can be reused. Never replace a different one."""
    require(kind in (CASE,SOURCE,TEST_RESULT,LIVE_RESULT,FAULT) and contents and
            INDEX not in contents and SUMS not in contents,"wrong package or reserved member")
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    check_names([INDEX,SUMS,*contents])
    entries = {}
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp = Path(f.name)
    try:
        with ZipFile(temp,"w") as z:
            def add(name,body):
                info = ZipInfo(name,(1980,1,1,0,0,0))
                info.create_system = 3
                info.external_attr = (stat.S_IFREG|(0o700 if name=="bench.sh" else 0o600))<<16
                z.writestr(info,body,compress_type=ZIP_DEFLATED,compresslevel=2)
            for name,val in sorted(contents.items()):
                if isinstance(val,PendingExchange):
                    require(kind in (LIVE_RESULT,TEST_RESULT) and "/exchanges/" in name,
                            "unexpected deferred archive member")
                    data=val.encode()
                    require(type(data) is bytes,"nonbinary exchange")
                else:
                    data = bytes_of(val)
                add(name,data)
                entries[name] = dict(bytes=len(data),sha256=sha(data))
                del data
            add(SUMS,sums(entries).encode())
            add(INDEX,bytes_of(dict(protocol=PROTOCOL,kind=kind,metadata=metadata,files=entries)))
        with temp.open("rb") as fp:
            os.fsync(fp.fileno())
        signature = file_sha(temp)
        try:
            os.link(temp,path)
        except FileExistsError:
            require(not path.is_symlink() and path.is_file() and file_sha(path)==signature,
                    "a different ZIP already exists")
        return signature
    finally:
        temp.unlink(missing_ok=True)


def extract(path,dest,kind,pin=None):
    path,dest = Path(path),Path(dest)
    require(not path.is_symlink() and path.is_file() and not dest.exists() and not dest.is_symlink(),
            "need a file and a fresh destination")
    with path.open("rb") as fp:
        import hashlib
        signature = hashlib.file_digest(fp,"sha256").hexdigest()
        require(pin is None or signature==pin,"archive SHA-256 mismatch")
        fp.seek(0)
        with ZipFile(fp) as z:
            inspect(z)
            manifest = loads(z.read(INDEX))
            rows = manifest["files"]
            require(manifest["protocol"]==PROTOCOL and manifest["kind"] in
                    (kind if type(kind) is tuple else (kind,)) and
                    {SUMS,INDEX}.isdisjoint(rows) and set(z.namelist())==set(rows)|{SUMS,INDEX} and
                    sums(rows).encode()==z.read(SUMS),"wrong kind or inconsistent member list")
            dest.mkdir(parents=True,mode=0o700)
            for item in z.infolist():
                rel = item.filename
                if rel in rows:
                    require(rows[rel]["bytes"]==item.file_size,"bad length")
                target = dest/rel
                target.parent.mkdir(parents=True,exist_ok=True)
                require(target.resolve().is_relative_to(dest.resolve()),"member path escaped")
                with z.open(item) as src, target.open("xb") as dst:
                    while data:=src.read(256*1024):
                        dst.write(data)
                target.chmod(0o700 if rel=="bench.sh" else 0o600)
                if rel in rows:
                    require(file_sha(target)==rows[rel]["sha256"],"extracted file hash mismatch "+rel)
    return dict(sha256=signature,members=len(rows)+2,kind=manifest["kind"],metadata=manifest["metadata"],
                bytes=path.stat().st_size,crc=True,extracted=True)


def install(path,where,lock):
    """Load only verified data into the common launcher. Never run arbitrary archive tools."""
    from .hearing import verify_input
    from .config import runtime_pin
    from .rubrics import freeze
    where = Path(where)
    where.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=where) as name:
        root = Path(name)/"input"
        report = extract(path,root,CASE)
        c = report["metadata"]["case"]
        require(c in lock["cases"] and report["metadata"]["release"]==lock["release"] and
                report["metadata"]["cost_mode"]==lock["cost_mode"] and
                report["metadata"]["timing_sha256"]==digest(lock["timing"]) and
                read(root/"LOCK.json")==lock and runtime_pin(root)==lock["runtime"],
                "case belongs to a different release")
        source = root/"cases"/c
        record = verify_input(source,c)
        pins = lock["cases"][c]
        require(digest(record)==pins["version"] and
                freeze(c,source,source/record["folder"])["sha256"]==pins["rules"],"wrong edition")
        dest = where/c
        if dest.exists():
            require(not dest.is_symlink() and digest(verify_input(dest,c))==pins["version"],
                    "different edition already installed")
        else:
            materialize(Path(name)/"selected",{rel:(source/rel).read_bytes() for rel in [*record["files"],"INPUT.json"]})
            os.rename(Path(name)/"selected",dest)
        return dict(case=c,version=pins["version"],sha256=report["sha256"])
