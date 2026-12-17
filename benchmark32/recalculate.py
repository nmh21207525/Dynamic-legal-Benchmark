"""Selective objective verification and merge. No client, credentials or hearing execution."""
from __future__ import annotations
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
if __name__=="__main__":
    sys.path.insert(0,str(ROOT))
from courtkit.util import read,loads,digest,file_sha,require,atomic,canonical
from benchmark32.rubrics import freeze,merge

def selected(root,terminal,ids,closures=()):
    c=terminal["case"]
    case=root/terminal["folder"]
    run=case/"runs"/terminal["run"]
    require(file_sha(run/"author_events.jsonl")==terminal["events"] and
            file_sha(run/terminal["state_name"])==terminal["state"],"source changed")
    rule=freeze(c,root,case)
    require(rule["sha256"]==terminal["contract"] and ids and
            set(ids)<={k for k,o in rule["owner"].items() if o=="script"},"unknown script item")
    os.environ.update(LEGAL_RUN_DIR=str(run),COURT_CASE_ID=c,COURT_RUNTIME_STATE=str(root/"runtime_state"))
    if c in ("003","004"):
        sys.path.insert(0,str(case))
        from rubric import checks
        if c=="003":
            mapping=dict(zip("W01 W03 W05 W06 W07 W08 W09 W10 R01 R03 R05 B01 B02 B03 T01 T02 T03 T04 T17 T08 T09".split(),
                             checks.CHECKS,strict=True))
            def check(k):
                r=mapping[k](run)
                require(r["point_id"]==k,"003 item identity")
                return r["score"],r.get("evidence"),not r.get("na")
        else:
            from engine.loading import Run
            record=Run(run)
            def check(k):
                return checks.check(k.replace("-","_"),record)
        rows,excluded=[],[]
        for k in ids:
            score,ev,applicable=check(k)
            if not applicable:
                excluded.append(k)
            else:
                rows.append(dict(id=k,score=score,max_points=rule["maximum"][k],status="scored",evidence=ev))
    else:
        sys.path.insert(0,str(root))
        from benchmark32.objective import later
        events=[loads(s) for s in (run/"author_events.jsonl").read_bytes().splitlines() if s.strip()]
        state=read(run/terminal["state_name"])
        from benchmark32.timeservice import INDEXED,receipt_support
        if c in INDEXED:
            proofs={(rid,digest(None)) for rid in closures}
            receipt_support(c,lambda:state["case_extension"]["court_state"],lambda:proofs)
        rows,semantic,excluded=later(c,case,run,events,state,
            read(case/"rubric/rubric.json"),terminal["terminal"].get("failure"),terminal["kind"],selected=set(ids))
        require(not semantic,"subjective item requested in script audit")
    require(sorted([r["id"] for r in rows]+excluded)==sorted(ids),"missing applicability result")
    return dict(rows=rows,excluded=excluded)

def trusted_checks(inputs,room,terminal,ids,place):
    from .hearing import clone,native_files
    c=terminal["case"]
    root=place/"checker"
    info=clone(inputs/c,root,c)
    require(info["source_set"]==terminal["source"] and info["folder"]==terminal["folder"],"different evidence edition")
    dest=root/info["folder"]/"runs"/terminal["run"]
    # Only sealed data may enter the run directory. Never import code from an archive.
    trial=native_files(room,terminal)
    for p in trial.rglob("*"):
        if not p.is_file():continue
        rel=p.relative_to(trial)
        require(rel.parts[0]=="artifacts" or rel.as_posix() in {"author_events.jsonl",terminal["state_name"],
                "summary.json","jury_record.json","current_failure.json"},"unknown record asset")
        output=dest/rel
        output.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(p,output)
    # compute() verified the entire package, its frozen chain and all deadlines
    # before extracting this copy. Never infer an empty callback from state alone.
    from .timeservice import INDEXED
    closures=[]
    if c in INDEXED:
        from .study_archive import exchanges
        for slot,row in exchanges(room):
            if "closure" in row and row["proof"]["disposition"]=="unanswered":
                require(row["descriptor"]["operation"]=="source_reader" and
                        row["proof"]["reply"]==digest(None),"invalid reader omission")
                closures.append(row["proof"]["id"])
    atomic(root/"check.json",dict(terminal=terminal,ids=ids,closures=closures))
    cmd=[sys.executable,"-I","-S","-B",str(Path(__file__).resolve())]
    proc=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        cwd=root,timeout=120,env=dict(HOME=str(root/"home"),TMPDIR=str(root/"tmp"),
                                                     PATH="/usr/bin:/bin",LANG="C.UTF-8"))
    require(proc.returncode==0,"evidence unavailable for the requested check")
    return read(root/"checked.json")

def compute(source,pin,lock,inputs,ids,td):
    from .study_archive import verify
    from .packs import extract
    old=verify(source,pin,lock,inputs,temp=td,actor_replay=False)
    outer=td/"prior"
    extract(source,outer,old["kind"],pin)
    pubs=read(outer/"publication.json")
    plan=read(outer/"plan.json")
    h=old["metadata"]["source"]
    extract(outer/"hearing.zip",td/"frozen",old["kind"],h)
    room=td/"frozen/record"
    terminal=read(room/"terminal.json")
    snap=pubs["snapshot"]
    owners=snap["contract"]["owner"]
    require(len(ids)==len(set(ids)) and all(owners[k]=="script" for k in ids),"invalid target list")
    checked=trusted_checks(inputs,room,terminal,ids,td) if ids else dict(rows=[],excluded=[])
    original={v["id"]:v for v in snap["objective"]}
    fresh={v["id"]:v for v in checked["rows"]}
    # Within a frozen release a disagreement is evidence of a problem, never
    # authority to overwrite a score or fill in an absent item.
    require(all((k in checked["excluded"])==(k in snap["excluded"]) and
            fresh.get(k)==original.get(k) for k in ids),"check or applicability drift")
    snap=dict(snap,objective=[fresh.get(v["id"],v) for v in snap["objective"]])
    recombined={g:merge(snap,pubs["review/"+g]) for g in plan["reviews"]}
    require(recombined==pubs["scores"] and file_sha(source)==pin,"changed parent or score")
    return dict(case=terminal["case"],hearing=terminal["run"],hearing_sha256=h,
          source_experiment=plan["experiment"],events=terminal["events"],state=terminal["state"],
          excluded=checked["excluded"],scripted=checked["rows"],recomputed_items=ids,
          preserved_reviews={k:v["review"] for k,v in recombined.items()},
          merges={k:{t:v[t] for t in ("objective_known","subjective","possible","pending","points","percent")}
                  for k,v in recombined.items()})

def derive(opts,inputs,lock):
    from .config import experiment
    source=opts.source.resolve(strict=True)
    key=experiment(opts.experiment)
    root=opts.output.resolve()/"recalculations"/key
    require(not root.is_relative_to(inputs) and not source.is_relative_to(root),"different output required")
    root.mkdir(mode=0o700,parents=True,exist_ok=False)
    report=dict(release=lock["release"],experiment=key,source_sha256=opts.sha256,
                mode="objective_delta_and_merge",new_requests=0,new_actions=0,new_grades=0,
                independent_samples=0,formal_result=False)
    try:
        require(file_sha(source)==opts.sha256,"incorrect source digest")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            result=compute(source,opts.sha256,lock,inputs,opts.script,Path(tmp))
        require(key!=result["source_experiment"],"new calculation id required")
        report.update(status="verified",**result)
    except (ValueError,OSError,KeyError,TypeError,RuntimeError,subprocess.SubprocessError) as exc:
        report.update(status="not_regradable",error=type(exc).__name__,
                      reason="Source, evidence, item or frozen edition could not be reconciled. No trial started.")
    atomic(root/"summary.json",report)
    atomic(root/"SHA256SUMS",file_sha(root/"summary.json")+"  summary.json\n")
    return report

if __name__=="__main__":
    from courtkit.guard import guard
    root=Path.cwd()
    blocked=guard(root,ROOT)
    data=read(root/"check.json")
    results=selected(root,data["terminal"],data["ids"],data["closures"])
    require(not blocked,"script requested unavailable inputs")
    atomic(root/"checked.json",results)
