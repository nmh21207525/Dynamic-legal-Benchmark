"""Content-pinned, deterministic local archives. Never execute a supplied launcher."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unicodedata
import zipfile

from . import CASES,VERSION,LABEL,EARLY
from .util import canonical,digest,read,loads,sha,file_sha,atomic,require

INDEX="MEMBERS.json"
CASESET="A17_LOCAL_CASE"
RUNTIME="A17_OFFLINE_ENGINE"
REVIEW="A17_SYNTHETIC_REVIEW"
FAILURE="A17_SYNTHETIC_BLOCKED"
ALLOWED={CASESET,RUNTIME,REVIEW,FAILURE}
MAX_MEMBER=512*1024**2
MAX_BYTES=2*1024**3


def key(name):
    require(isinstance(name,str) and name and len(name.encode("utf8"))<=1600 and
            not any(ord(c)<32 or ord(c)==127 or c in "\\:" for c in name),"unsafe archive name")
    for part in name.split("/"):
        require(part and part not in {".",".."} and part==part.strip() and not part.endswith(".") and
                len(part.encode())<=240,"unsafe archive component")
    return unicodedata.normalize("NFC",name).casefold()


def check_names(names):
    names=list(names)
    require(0<len(names)<=50000,"empty or excessive archive")
    seen=set()
    directories=set()
    for n in names:
        normalized=key(n)
        dirs=normalized.split("/")[:-1]
        heads={"/".join(dirs[:i+1]) for i in range(len(dirs))}
        require(normalized not in seen|directories and not heads&seen,"archive path collision")
        seen.add(normalized)
        directories.update(heads)


def inspect(z):
    infos=z.infolist()
    check_names(item.filename for item in infos)
    require(sum(item.file_size for item in infos)<=MAX_BYTES,"oversized archive")
    for item in infos:
        mode=stat.S_IFMT(item.external_attr>>16)
        require(item.orig_filename==item.filename and not item.is_dir() and mode in {0,stat.S_IFREG}
                and item.file_size<=MAX_MEMBER and not item.flag_bits&1
                and item.compress_type in {zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED},"unsupported ZIP member")
    require(INDEX in z.namelist() and z.getinfo(INDEX).file_size<12*1024**2,"missing or invalid index")


def checked(path,kind,pin=None):
    """Verify paths, SHA-256 pin, CRC, exact member list and each payload digest before use."""
    path=Path(path)
    require(kind in ALLOWED and not path.is_symlink() and path.is_file(),"missing package")
    with path.open("rb") as file:
        if pin is not None:
            require(hashlib.file_digest(file,"sha256").hexdigest()==pin,"archive SHA-256 changed")
            file.seek(0)
        with zipfile.ZipFile(file) as z:
            inspect(z)
            manifest=loads(z.read(INDEX))
            require(manifest.get("type")==kind and manifest.get("version")==VERSION and
                    manifest.get("dispatch_allowed") is False,"wrong release type")
            require(set(z.namelist())==set(manifest["files"])|{INDEX} and INDEX not in manifest["files"],"unmanifested members")
            data={}
            for name,row in manifest["files"].items():
                require(row["bytes"]==z.getinfo(name).file_size,"archive member length changed")
                value=z.read(name)
                require(sha(value)==row["sha256"],"member digest changed")
                data[name]=value
    return data,manifest


def bytes_of(v):
    if isinstance(v,Path):
        require(v.is_file() and not v.is_symlink(),"untrusted input")
        return v.read_bytes()
    if isinstance(v,bytes):
        return v
    return (v if isinstance(v,str) else canonical(v)+"\n").encode("utf8")


def write_zip(path,kind,contents,metadata):
    require(kind in ALLOWED and INDEX not in contents and contents,"bad package arguments")
    check_names([*contents,INDEX])
    path=Path(path)
    path.parent.mkdir(exist_ok=True,parents=True)
    index={"type":kind,"version":VERSION,"dispatch_allowed":False,"metadata":metadata,"files":{}}
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp=Path(f.name)
    try:
        with zipfile.ZipFile(temp,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            def put(name,value):
                record=zipfile.ZipInfo(name,(1980,1,1,0,0,0))
                record.create_system=3
                record.external_attr=(stat.S_IFREG|(0o700 if name=="court.sh" else 0o600))<<16
                record.compress_type=zipfile.ZIP_DEFLATED
                z.writestr(record,value)
            for name,blob in sorted(contents.items()):
                value=bytes_of(blob)
                put(name,value)
                index["files"][name]=dict(bytes=len(value),sha256=sha(value))
            put(INDEX,bytes_of(index))
        h=file_sha(temp)
        checked(temp,kind,h)
        if path.exists():
            require(not path.is_symlink() and file_sha(path)==h,"refusing to overwrite different release")
        else:
            with temp.open("rb") as fp:
                os.fsync(fp.fileno())
            os.replace(temp,path)
        return h
    finally:
        temp.unlink(missing_ok=True)


def materialize(dest,entries):
    check_names(entries)
    require(not dest.exists() and not dest.is_symlink(),"fresh directory required")
    dest.mkdir(parents=True,mode=0o700)
    for name,data in entries.items():
        path=dest/name
        require(path.resolve().is_relative_to(dest.resolve()),"unsafe target")
        path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"wb") as f:
            f.write(data)


def extract(path,kind,pin,dest):
    entries,index=checked(path,kind,pin)
    materialize(Path(dest),{**entries,INDEX:bytes_of(index)})
    return index


def installed_scope(cfg):
    cases=tuple(sorted(cfg["cases"]))
    if "standalone" in cfg:
        require(cfg["standalone"] in CASES and cases==(cfg["standalone"],),"standalone scope changed")
    else:
        require(cases==CASES,"incomplete group distribution")
    return cases


def read_release(root,expected):
    root=Path(root)
    fp=root/"FROZEN.json"
    require(not fp.is_symlink() and file_sha(fp)==expected,"release inventory drift")
    cfg=read(fp)
    installed_scope(cfg)
    require(cfg["kind"]==LABEL and cfg["dispatch_allowed"] is False,
            "scope or execution policy changed")
    for name,h in cfg["engine"].items():
        key(name)
        path=root/name
        require(path.resolve().is_relative_to(root.resolve()) and path.is_file() and not path.is_symlink() and
                file_sha(path)==h,"engine changed "+name)
    actual={p.relative_to(root).as_posix() for sub in ("courtkit","tests","support","pilot004") for p in
            (root/sub).rglob("*") if p.is_file() or p.is_symlink()}
    expected_files={k for k in cfg["engine"] if k.startswith(("courtkit/","tests/","support/","pilot004/"))}
    require(actual==expected_files,"unregistered modules in engine")
    if "standalone" in cfg:
        folder=root/"packages"
        require(folder.is_dir() and not folder.is_symlink() and
                {p.name for p in folder.iterdir() if p.name!=".DS_Store"}==
                {cfg["cases"][cfg["standalone"]]["archive"]},"unexpected package directory")
    return cfg


def unpack_case(root,release,case,packagedir=None):
    """Only the frozen engine owns Python modules. The ZIP is data and a registration."""
    require(case in CASES and case in release["cases"],"case is not installed")
    root=Path(root)
    cfg=release["cases"][case]
    directory=Path(packagedir) if packagedir is not None else root/"packages"
    require(not directory.is_symlink(),"package directory link")
    key(cfg["archive"])
    files,index=checked(directory/cfg["archive"],CASESET,cfg["sha256"])
    control=loads(files["case.json"])
    require(index["metadata"]["case"]==control["case"]==case and control["version"]==cfg["version"]
            and digest(control)==cfg["config_sha256"] and control["dispatch_allowed"] is False,"case registration mismatch")
    expected={"case.json","CASE.md","tests.json","checklist.json"}
    require(digest(loads(files["checklist.json"]))==control["checklist"],"checklist registration mismatch")
    if case in EARLY:
        expected.update({"partition.json","task.json"})
        task=loads(files["task.json"])
        require(task["case"]==case and digest(task)==control["task_sha256"] and all(
                control["files"].get(r["file"])==r["sha256"] for r in task["source"].values()),
                "early task registration mismatch")
    payload={}
    for name,h in control["files"].items():
        key(name)
        if name.endswith(".py"):
            path=root/"support"/(h+".src")
            require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to((root/"support").resolve()),
                    "missing approved engine source")
            blob=path.read_bytes()
        else:
            expected.add("data/"+name)
            blob=files["data/"+name]
        require(sha(blob)==h,"frozen dependency mismatch")
        payload[name]=blob
    require(set(files)==expected,"unexpected case payload")
    check_names(payload)
    return payload,control,loads(files["partition.json"]) if case in EARLY else None
