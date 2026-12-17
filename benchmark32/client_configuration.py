"""Prepare key-free Codex client configurations. This command cannot dispatch any model."""
from __future__ import annotations
import argparse
import sys
from pathlib import Path
from courtkit.util import require,canonical,atomic,digest
from .codex_wire import EDITION
from .config import verify_lock

def make(binary,*,bwrap=None,bundle=None,proxy=None,dedicated=False,system="both",reviews=False,compact=None):
    def path(p,isdir=False):
        p=Path(p).resolve(strict=True)
        require((p.is_dir() if isdir else p.is_file()),"unexpected platform path")
        return str(p)
    base=dict(client="codex",binary=path(binary),version="0.177.4",request_bound=8,compact_tokens=180000)
    require(not (bwrap and bundle),"choose a single isolation method")
    require(sys.platform in ("darwin","linux"),"unsupported OS")
    if sys.platform=="darwin":
        require(not bundle and not bwrap,"Linux options on a Mac")
    if bwrap:base["bwrap"]=path(bwrap)
    if bundle:base["linux_bundle"]=path(bundle,True)
    direct=dict(base,wire=EDITION)
    if proxy:
        direct["responses_proxy"]=path(proxy)
        if sys.platform=="darwin":
            require(dedicated,"the macOS proxy requires a trusted dedicated machine")
            direct["dedicated_macos"]=True
    else:
        require(not dedicated,"offline config does not load a proxy")
    require(compact is None or not proxy and type(compact) is int and compact>0,
            "a compaction threshold override is for offline configs only")
    roles=["grader.GPT"] if reviews else ["court","judge","juror","grader.GPT"]
    doc={"@roles":{k:direct for k in roles}}
    if not reviews:
        # Local usage is measured in Unicode characters. With the live
        # token threshold, reading a single long packet can repeatedly
        # compact the same opportunity before the client can act.
        threshold=base["compact_tokens"] if proxy else (compact or 720000)
        if system in ("both","GPT"):doc["GPT"]=dict(direct,compact_tokens=threshold)
        if system in ("both","Seed"):doc["Seed"]=dict(base,compact_tokens=threshold)
    return doc

def write(args):
    p=argparse.ArgumentParser(prog="bench.sh native-config",allow_abbrev=False)
    p.add_argument("--codex",type=Path,required=True,help="官方 0.177.4 原生可执行文件")
    p.add_argument("--output",type=Path,required=True,help="新客户端配置文件")
    group=p.add_mutually_exclusive_group()
    group.add_argument("--bwrap",type=Path,help="Linux 原生隔离使用的 bubblewrap")
    group.add_argument("--linux-bundle",type=Path,help="受限 Linux 主机的显式无网卡备用平台")
    p.add_argument("--responses-proxy",type=Path,help="仅正式配置需要官方鉴权代理的绝对路径")
    p.add_argument("--dedicated-macos",action="store_true",help="仅限受信任的独占 macOS 工作站")
    p.add_argument("--only",choices=("GPT","Seed","both"),default="both")
    p.add_argument("--reviews",action="store_true",help="仅对已封存轨迹重新评分")
    p.add_argument("--compact-tokens",type=int,help="仅离线配置：降低压缩阈值（本地按字符计），配合 --fault compact-slow 演练")
    a=p.parse_args(args)
    lock=verify_lock()
    doc=make(a.codex,bwrap=a.bwrap,bundle=a.linux_bundle,proxy=a.responses_proxy,
             dedicated=a.dedicated_macos,system=a.only,reviews=a.reviews,compact=a.compact_tokens)
    require(not a.output.is_symlink() and not a.output.exists(),"use a new configuration path")
    atomic(a.output,doc)
    print(canonical(dict(status="configured",release=lock["release"],clients_sha256=digest(doc),
                         mode="formal-template" if a.responses_proxy else "isolated",
                         model_requests=0,authorization=False)))
    return 0
