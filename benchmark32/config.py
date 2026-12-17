"""Build an immutable, key-free dispatch description before opening a provider."""
from __future__ import annotations

from pathlib import Path
import re

from courtkit.util import read,digest,require,file_sha
from . import A17,B15,CASES,PROTOCOL,LOCAL,LIVE,LAWYERS,GRADERS,COST_MODE
from .hearing import verify_input
from .rubrics import freeze,MIXED
from .models import Routes,LIMIT,public_profile

ROOT = Path(__file__).resolve().parents[1]
KIT = tuple("courtkit/"+x+".py" for x in (
    "__init__ book bundle chronology choices documents004 early grading guard interface projection "
    "receipt_copy schedule snapshot transport util runtime_overlay/__init__ runtime_overlay/transport runtime_overlay/native").split())
PINNED = KIT+("pilot004/__init__.py","pilot004/agents.py","pilot004/courtroom.py","bench.py","bench.sh")


def runtime(root=ROOT):
    return {k:root/k for k in (*PINNED,*(p.relative_to(root).as_posix() for p in
            sorted((root/"benchmark32").glob("*.py"))))}


def runtime_pin(root=ROOT):
    code = runtime(root)
    require(all(p.is_file() and not p.is_symlink() for p in code.values()),"runtime source missing")
    return digest({k:file_sha(p) for k,p in code.items()})


def identification(folder,c):
    info = verify_input(folder,c)
    require(info["group"]==("A" if c in A17 else "B") and
            (info["folder"] in ("cases/"+c,"CA-PILOT-"+c) or
             c in B15 and re.fullmatch(c+r"_[A-Za-z_]+",info["folder"])),"case group or layout changed")
    return dict(version=digest(info),rules=freeze(c,folder,folder/info["folder"])["sha256"])


def build_lock(where,commit,root=ROOT):
    from .realtime import POLICY
    info = dict(protocol=PROTOCOL,cost_mode=COST_MODE,timing=POLICY,realtime_cases=list(CASES),hybrid=MIXED,runtime=runtime_pin(root),commit=commit,
                cases={c:identification(where/c,c) for c in CASES})
    return dict(info,release="DC32-"+digest(info)[:16])


def verify_lock(root=ROOT):
    lock = read(root/"LOCK.json")
    from .realtime import POLICY
    require(lock.get("cost_mode")==COST_MODE and lock.get("timing")==POLICY,"unbound timing or usage mode")
    require(lock["protocol"]==PROTOCOL and lock["hybrid"]==MIXED and set(lock["cases"])==set(CASES)
            and lock["runtime"]==runtime_pin(root) and
            lock["release"]=="DC32-"+digest({k:v for k,v in lock.items() if k!="release"})[:16],
            "verified release or source lock missing")
    return lock


def selection(arg,where):
    selector = {"A":A17,"B":B15,"all":CASES,
                "installed":tuple(k for k in CASES if (where/k/"INPUT.json").is_file())}
    chosen = selector.get(arg,tuple(re.split(r"[ ,]+",arg.strip())))
    require(chosen and len(set(chosen))==len(chosen) and set(chosen)<=set(CASES),"unknown or duplicate case")
    missing = [c for c in chosen if not (where/c/"INPUT.json").is_file()]
    require(not missing,"not installed "+" ".join(missing))
    return tuple(sorted(chosen))


def experiment(string):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,71}",string),"experiment must be a unique local name")
    return string


def plan_for(opts,where,lock):
    chosen = selection(opts.cases,where)
    require(1<=opts.parallel<=16 and 0<=opts.latency_ms<=5000,"scheduling limit")
    schedule = opts.schedule
    degree = 1 if schedule!="parallel" else opts.parallel
    plan = dict(protocol=PROTOCOL,cost_mode=COST_MODE,experiment=experiment(opts.experiment),release=lock["release"],
                runtime=lock["runtime"],kind=LIVE if opts.formal else LOCAL,inputs={},rules={},
                lawyers=list(LAWYERS),graders=list(GRADERS),deadline_seconds=LIMIT,
                schedule=schedule,parallel=degree)
    for c in chosen:
        entry = identification(where/c,c)
        require(entry==lock["cases"][c],"case does not match the release "+c)
        plan["inputs"][c],plan["rules"][c] = entry["version"],entry["rules"]
    profile=getattr(opts,"offline_api",None)
    if opts.formal:
        require(profile is None,"offline protocol option on a live plan")
        from .clearance import check_installed
        check_installed(where,plan["inputs"])
        require(not opts.fault and not opts.latency_ms and schedule!="cold","simulation controls denied")
        require(opts.models is not None,"model identity and secure endpoints required")
        plan.update(public_profile(read(opts.models)))
        Routes.validate_routes(plan)
    else:
        require(not (opts.approval or opts.confirm or opts.models),"test mode takes no provider files")
        if opts.fault in ("length-fields","length-rule"):
            allowed={"003","004"} if opts.fault=="length-fields" else {"004"}
            require(set(chosen)<=allowed,"select the registered length test case")
        if opts.fault in ("unknown-control","early"):
            from .no_progress import LEGACY,FROZEN
            require(set(chosen)<=set(LEGACY+FROZEN+("041","042")),
                    "continuous invalid-action drill requires a registered lawyer-failure rule")
        routes = Routes.offline(profile or "chat")
        if profile:
            plan["offline_api"]=profile
        plan.update(routes=routes.mapping,models={k:v.public() for k,v in routes.routes.items()},
                    fault=opts.fault,latency_ms=opts.latency_ms)
    choice=getattr(opts,"review_protocol",None)
    require(not choice or opts.review_bytes and choice in ("pages-v1","catalog-v2"),"review budget required")
    if opts.review_bytes:
        from .reading import EDITION,CATALOG
        from .capacity import MAX_BYTES
        require(200000<=opts.review_bytes<=MAX_BYTES,"review budget outside supported wire size")
        plan.update(review_bytes=opts.review_bytes,review_edition=CATALOG if choice=="catalog-v2" else EDITION)
    # Use JSON types for an identical plan on process restart.
    from courtkit.util import loads,canonical
    return loads(canonical(plan))


def authorize(plan,opts):
    if plan["kind"]==LOCAL:
        return Routes.offline(plan.get("offline_api","chat"))
    require(opts.approval and opts.confirm,"explicit paid authorization and case permissions required")
    return Routes.authorize(plan,read(opts.approval),opts.confirm)


def derive_subset_lock(reference,where,selected,commit,root=ROOT):
    """Pin a reviewed runtime and the selected installed cases, retaining all other known case digests."""
    from .realtime import POLICY
    from .dc5_runtime import CASES as dc5
    require(set(selected)==set(dc5) and len(selected)==len(dc5)
            and re.fullmatch("[0-9a-f]{40}",commit) and commit!=reference["commit"]
            and set(reference["cases"])==set(CASES) and reference["protocol"]==PROTOCOL
            and reference["hybrid"]==MIXED and reference["timing"]==POLICY
            and reference["cost_mode"]==COST_MODE,"wrong scope or source release")
    original={k:v for k,v in reference.items() if k!="release"}
    require(reference["release"]=="DC32-"+digest(original)[:16],"invalid parent identity")
    for c in selected:
        require(identification(where/c,c)==reference["cases"][c],"case edition changed")
    info=dict(original,commit=commit,runtime=runtime_pin(root),realtime_cases=sorted(selected))
    return dict(info,release="DC32-"+digest(info)[:16])
