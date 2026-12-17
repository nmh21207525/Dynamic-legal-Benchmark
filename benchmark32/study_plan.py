"""Compile a schedule, then replay that schedule exactly. No service or credential lookup in planning."""
from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from courtkit.util import read,digest,canonical,require,loads,file_sha
from . import LOCAL,LIVE,PROTOCOL,COST_MODE
from .config import identification,selection,experiment
from .models import Routes,LIMIT,public_profile
from .identity import EDITION,counts,samples,expand
from .reading import CATALOG
from .study_archive import open_hearing
from .preflight import ready_routes,risk

def edition(case,rule):
    obj=dict(id="court32.method.v3",rule=rule)
    if case in ("041","042"):
        obj.update(id="court32.method.catalog-v2",pages=CATALOG,bytes=900000)
    if case=="003":
        obj["id"]="court32.method.003-exchange.v3"
    return obj

def isolated(profile,systems,grades,regrade):
    base=Routes.offline(profile)
    mapping={}
    if not regrade:
        mapping.update(court="C",judge="D",juror="E")
        for n,k in enumerate(sorted(systems)):
            mapping["lawyer."+k]="AB"[n%2]
    for n,k in enumerate(sorted(grades)):
        mapping["grader."+k]="FG"[n%2]
    return dict(routes=mapping,models={v:base.routes[v].public() for v in sorted(set(mapping.values()))},
                offline_api=profile,cost_mode=COST_MODE)

def inspect_source(opts,inputs,lock):
    path=opts.source.resolve(strict=True)
    pin=opts.sha256
    if not pin:
        prior=read(path.parent/"HEARING.json")
        pin=prior["sha256"]
    require(pin and file_sha(path)==pin,"source digest required")
    with tempfile.TemporaryDirectory(dir=opts.output) as td:
        _,terminal,report=open_hearing(path,pin,Path(td)/"source",lock,inputs,actor_replay=False)
    require(report["unit"]["kind"]==(LIVE if opts.formal else LOCAL),"cannot mix study modes")
    require(report["unit"]["experiment"]!=opts.experiment,"new assessment experiment required")
    return dict(sha256=pin,unit=report["unit"],events=terminal["events"],state=terminal["state"],
                path=str(path),objective=terminal["objective"])

def compile_study(opts,inputs,lock):
    require(1<=opts.parallel<=16 and 0<=opts.latency_ms<=5000,"invalid schedule")
    source=None
    if opts.source:
        require(not opts.system and not opts.cases,"regrade is a read-only single record")
        source=inspect_source(opts,inputs,lock)
        chosen=[source["unit"]["case"]]
    else:
        chosen=selection(opts.cases or "installed",inputs)
    systems=counts(opts.system,["candidate"]) if not source else {}
    grading=counts(opts.grader,["first","second"])
    master=dict(study=EDITION,cost_mode=COST_MODE,experiment=experiment(opts.experiment),protocol=PROTOCOL,
                runtime=lock["runtime"],release=lock["release"],kind=LIVE if opts.formal else LOCAL,
                inputs={},rules={},editions={},systems={},hearing_counts=systems,grading_counts=grading,
                parallel=opts.parallel,schedule="parallel",deadline_seconds=LIMIT,
                diagnostics=dict(two="absolute_difference",many="range",criterion_0_10="unconfirmed",
                                 pending="no_imputation",not_scored="no_imputation"))
    from .realtime import POLICY
    require(set(chosen)<=set(lock.get("realtime_cases",chosen)),"case outside realtime release")
    master["timing"]=POLICY
    from .unit_guard import policy
    master["supervision"]=policy(master["kind"])
    if source:
        master["regrade"]=source
    for c in chosen:
        info=identification(inputs/c,c)
        require(lock["cases"][c]==info,"changed input "+c)
        master["inputs"][c]=info["version"]
        master["rules"][c]=info["rules"]
        master["editions"][c]=edition(c,info["rules"])
    if opts.formal:
        from .clearance import check_installed
        check_installed(inputs,master["inputs"])
        require(opts.models and not (opts.fault or opts.fault_case or opts.offline_api or opts.latency_ms),
                "live plan requires provider settings and rejects simulation controls")
        master.update(public_profile(read(opts.models)))
        Routes.validate_routes(master)
    else:
        require(not (opts.approval or opts.confirm or opts.models),"isolated mode does not accept service settings")
        require(not opts.fault_case or opts.fault and opts.fault_case in chosen,"invalid fault selection")
        master.update(isolated(opts.offline_api or "mixed",systems,grading,source is not None))
        master.update(fault=opts.fault,fault_case=opts.fault_case,latency_ms=opts.latency_ms)
    clients=read(opts.clients) if opts.clients else {}
    roles=clients.pop("@roles",{})
    require(set(clients)<=set(systems),"unplanned client")
    def model(lane):
        return master["models"][master["routes"][lane]]
    for k in systems:
        backend=model("lawyer."+k)
        spec=clients.get(k,{"client":"http"})
        if not opts.formal and spec!={"client":"http"} and backend.get("protocol")!="responses":
            require(master["offline_api"]=="mixed","choose a compatible offline client protocol")
            master["routes"]["lawyer."+k]="A"
            master["models"]["A"]=Routes.offline("mixed").routes["A"].public()
            backend=model("lawyer."+k)
        if spec=={"client":"http"}:
            client=dict(client="http",version="court32.http.v3",transport=backend.get("protocol","chat"))
        else:
            from .agent_clients import freeze_client
            client=freeze_client(spec,backend,master["kind"])
        master["systems"][k]=dict(client,model=backend["model"],parameters=digest(backend),
                                   requested=backend["model"],accepted=backend["accepts"])
    if roles:
        from .agent_clients import freeze_client
        from .codex_wire import EDITION as DIRECT
        from .codex_roles import MAX_RESIDENT
        require(type(roles) is dict and set(roles)<=set(master["routes"]) and
                all(not s.startswith("lawyer.") for s in roles),"unplanned environment client")
        master["role_clients"]={}
        frozen={}
        for lane,spec in roles.items():
            backend=model(lane)
            key=digest([spec,backend])
            if key not in frozen:
                agent=freeze_client(spec,backend,master["kind"])
                require(agent.get("wire")==DIRECT and agent["client"]=="codex" and agent["runtime"]=="app-server.stdio",
                        "roles require separate persistent official clients")
                frozen[key]=dict(agent,transport="codex-role",tools="none",context="ephemeral_exact_pair",
                                startup="persistent_per_actor_per_hearing",resident_limit=MAX_RESIDENT,
                                parameters=digest(backend),
                                model=backend["model"],instruction="frozen_role_contract",
                                incomplete_recovery="court_limit",request_bound=1)
            master["role_clients"][lane]=frozen[key]
    if not opts.formal:
        master["models"]={k:master["models"][k] for k in set(master["routes"].values())}
    master["environment"]=source["unit"]["environment"] if source else dict(
        runtime=master["runtime"],court={k:digest(model(k)) for k in ("court","judge","juror")})
    if roles and not source:
        master["environment"]["clients"]={k:digest(v) for k,v in master["role_clients"].items()
                                        if not k.startswith("grader.")}
    from .codex_wire import bind
    bind(master)
    return loads(canonical(master))

def check(master,lock,inputs):
    from .unit_guard import policy
    from .realtime import POLICY
    require(master.get("cost_mode")==COST_MODE and master.get("timing")==lock.get("timing",POLICY)==POLICY and
            set(master["inputs"])<=set(lock.get("realtime_cases",master["inputs"])),"different realtime policy")
    from .codex_wire import bind
    bind(master)
    require(master["supervision"]==policy(master["kind"]),"different supervision policy")
    require(master["runtime"]==lock["runtime"] and master["release"]==lock["release"] and
            set(master["systems"])==set(master["hearing_counts"]) and master["grading_counts"] and
            1<=master["parallel"]<=16 and master["deadline_seconds"]==LIMIT and master["schedule"]=="parallel",
            "incompatible study")
    if master.get("regrade"):
        s=master["regrade"]
        require(file_sha(Path(s["path"]))==s["sha256"] and master["experiment"]!=s["unit"]["experiment"],
                "changed source or reused experiment")
    for c,pin in master["inputs"].items():
        require(identification(inputs/c,c)==lock["cases"][c]==dict(version=pin,rules=master["rules"][c])
                and master["editions"][c]==edition(c,master["rules"][c]),"foreign case or scoring edition")
    units=samples(master)
    plans=[expand(master,u) for u in units]
    if master["kind"]==LIVE:
        if not master.get("regrade"):
            require(all(s["transport"]=="native-mcp" for s in master["systems"].values()),
                    "realtime counsel requires a native MCP client")
    blocked={}
    for plan in plans:
        routes=ready_routes(plan)
        profile=risk(routes,plan)
        if profile["blocked"]:
            blocked[plan["unit"]["id"]]={c:v["blocked"] for c,v in profile["cases"].items()}
    return plans,blocked

class Limits:
    """Share provider concurrency limits across independently authorized ledgers."""
    def __init__(self,master,options):
        self.master=master
        self.options=options
        self.limits={}
        self.groups={}
        self.base=None
        if master["kind"]==LIVE:
            require(options.approval and options.confirm,"signed approval file and explicit confirmation required")
            self.base=Routes.authorize(master,read(options.approval),options.confirm)
            for k,r in self.base.routes.items():
                self.limits[k]=threading.BoundedSemaphore(r.limit)
                if r.service_limit:
                    host=urlsplit(r.url).hostname.lower().rstrip(".")
                    self.groups.setdefault(host,threading.BoundedSemaphore(r.service_limit))

    def routing(self,plan):
        if not self.base:
            return Routes.isolated_unit(plan)
        require(plan["master"]==self.base.plan_hash and plan==expand(self.master,plan["unit"])
                and plan["unit"] in samples(self.master),"unauthorized unit")
        r=Routes(LIVE,plan["routes"],Routes.validate_routes(plan),
                 expires=self.base.expires,plan_hash=digest(plan))
        r.cleared_inputs=self.base.cleared_inputs
        return r

    def attach(self,pool):
        if self.base:
            pool.limits={k:self.limits[k] for k in pool.limits}
            pool.groups=self.groups
