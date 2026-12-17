"""One entry point for installation, planning, execution, resumption and verification."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from courtkit.util import digest,canonical,read,require,IntegrityError,exclusive
from . import PROTOCOL,LOCAL,LIVE,CASES,GROUPS
from .config import ROOT,verify_lock,experiment,identification,selection,plan_for,authorize
from .models import Stop
from .lab import FAULTS


def parser():
    top = argparse.ArgumentParser(description="Dynamic Courtroom 32 题统一入口",allow_abbrev=False)
    group = top.add_subparsers(dest="verb",required=True,metavar="操作")
    for name,title in [
        ("list","列出已安装题目"),("install","安装单题 ZIP 或整批题包"),
        ("plan","核验版本及容量，输出不含凭据的计划摘要"),("run","运行或重入指定实验"),
        ("resume","从已冻结计划恢复"),("status","查看监管、断点和结果"),
        ("verify","独立解压、复核轨迹与评分"),("verify-failure","独立解压、复核故障回执与断点"),
        ("_supervisor",None),("_coordinator",None)]:
        cli = group.add_parser(name,help=title,allow_abbrev=False)
        if name in ("verify","verify-failure"):
            cli.add_argument("archive",type=Path)
            cli.add_argument("--sha256")
            cli.add_argument("--inputs",type=Path,default=ROOT/"cases")
            continue
        if name!="status":
            cli.add_argument("--inputs",type=Path,default=ROOT/"cases",help="安装目录")
        if name=="install":
            cli.add_argument("archives",nargs="+",type=Path)
        if name in ("list","install"):
            continue
        cli.add_argument("--experiment",required=True,help="实验名，使用英文、数字、下划线和短横线")
        cli.add_argument("--output",type=Path,default=ROOT/"runs")
        cli.add_argument("--formal",action="store_true",help="授权模式，与离线目录分开")
        if name=="status":
            continue
        cli.add_argument("--approval",type=Path)
        cli.add_argument("--confirm")
        if name in ("run","resume"):
            cli.add_argument("--background",action="store_true",help="交给独立后台监管进程")
        if name.startswith("_"):
            cli.add_argument("--pin",required=True)
            cli.add_argument("--inherited",type=int)
        if name in ("plan","run"):
            cli.add_argument("--cases",default="installed",help="004 或 004,041 或 A / B / all / installed")
            cli.add_argument("--models",type=Path,help="不含密钥的正式路由与限额")
            cli.add_argument("--parallel",type=int,default=4,help="并行案件上限")
            cli.add_argument("--schedule",choices=("cold","serial","seats","parallel"),default="parallel")
            cli.add_argument("--review-bytes",type=int,default=0,help="可选分卷评审版的共同请求字节预算，默认整卷")
            cli.add_argument("--review-protocol",choices=("pages-v1","catalog-v2"),
                             help="独立分卷协议，需要另行授权。未设置字节预算时只用整卷。")
            cli.add_argument("--latency-ms",type=int,default=0,help="本地服务附加延迟")
            cli.add_argument("--offline-api",choices=("chat","responses","mixed"),
                             help="仅本地协议演练。mixed 为 GPT Responses 和 Seed Chat")
            cli.add_argument("--fault",choices=FAULTS,help="离线故障演练")
    return top


def current(home):
    require((home/"plan.json").is_file(),"experiment not found")
    state = {"path":str(home),"plan":digest(read(home/"plan.json"))}
    for k in ("supervisor","summary"):
        path = home/(k+".json")
        if path.exists():
            state[k] = {name:val for name,val in read(path).items() if name not in
                        ("history","progress","cases","coordinator","metrics")}
    state["runs"] = [read(f) for f in sorted((home/"status").glob("*.json"))]
    from .observe import activity
    state["activity"]=activity(home,state)
    return state


def case_archives(paths):
    """Support both a flat collection and a release separated by sharing scope."""
    selected=[]
    for source in paths:
        require(not source.is_symlink(),"a package source must not be a link")
        if source.is_dir():
            selected.extend(sorted(source.glob("*.zip")))
            for child in sorted(source.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    selected.extend(sorted(child.glob("*.zip")))
        else:
            selected.append(source)
    require(selected and all(not p.is_symlink() and p.is_file() for p in selected),
            "no ZIPs found or unverifiable package")
    return selected


def handle(opts):
    cmd = opts.verb
    if cmd=="verify-failure":
        from .terminal import verify_failure
        print(canonical(verify_failure(opts.archive,expected=opts.sha256,lock=verify_lock())))
        return 0
    if cmd=="verify":
        from .results import verify
        print(canonical(verify(opts.archive,expected=opts.sha256,lock=verify_lock(),inputs=opts.inputs.resolve())))
        return 0
    if cmd=="status":
        print(canonical(current(opts.output.resolve()/("formal" if opts.formal else "isolated")/
                                experiment(opts.experiment))))
        return 0
    lock = verify_lock()
    inputs = opts.inputs.resolve()
    if cmd=="list":
        installed = [dict(case=c,group=GROUPS[c],ready=identification(inputs/c,c)==lock["cases"][c])
                     for c in CASES if (inputs/c/"INPUT.json").is_file()]
        print(canonical(dict(release=lock["release"],installed=installed)))
        return 0
    if cmd=="install":
        from .packs import install
        sources = case_archives(opts.archives)
        inputs.mkdir(parents=True,exist_ok=True)
        with exclusive(inputs/".install.lock"):
            print(canonical([install(p,inputs,lock) for p in sources]))
        return 0
    home = opts.output.resolve()/("formal" if opts.formal else "isolated")/experiment(opts.experiment)
    require(not home.is_relative_to(inputs) and not inputs.is_relative_to(home),"separate inputs and result paths")
    if cmd in ("plan","run"):
        plan = plan_for(opts,inputs,lock)
    else:
        plan = read(home/"plan.json")
        require(plan["protocol"]==PROTOCOL and plan["kind"]==(LIVE if opts.formal else LOCAL)
                and plan["experiment"]==opts.experiment and plan["release"]==lock["release"]
                and plan["runtime"]==lock["runtime"],"cannot resume a different release")
        for c in selection(",".join(plan["inputs"]),inputs):
            require(identification(inputs/c,c)==lock["cases"][c]==dict(version=plan["inputs"][c],rules=plan["rules"][c]),
                    "cannot resume modified files")
    if opts.formal:
        require(not lock.get("timing"),"use study with configured native clients for realtime hearings")
        from .clearance import check_installed
        check_installed(inputs,plan["inputs"])
    if cmd=="plan":
        from .preflight import risk,ready_routes
        prepared=ready_routes(plan)
        capacity=risk(prepared,plan)
        client_blocks={}
        for name,route in prepared.routes.items():
            try:
                route.check_client()
            except Stop as exc:
                client_blocks[name]=exc.cause
        from .clearance import requirements
        print(canonical(dict(plan_sha256=digest(plan),plan=plan,authorized=False,model_calls=0,
                             capacity=capacity,client_blocks=client_blocks,external_review=requirements(plan))))
        return 0
    if cmd.startswith("_"):
        require(digest(plan)==opts.pin,"plan digest mismatch")
    if not opts.formal:
        require(not opts.approval and not opts.confirm and os.environ.get("COURTROOM_TEST_SANDBOX")=="1",
                "test run requires a clean account")
    routes = authorize(plan,opts)
    if cmd=="_coordinator":
        from .session import execute
        summary = execute(home,inputs,plan,lock,routes)
        return 0 if summary["status"]=="verified" else 4
    from .supervise import monitor,launch
    if cmd=="_supervisor":
        return monitor(home,inputs,plan,opts,opts.inherited)
    return launch(home,inputs,plan,opts)


def main():
    try:
        if sys.argv[1:2] not in (["study-plan"],["replay"],["install"],["list"],["study-status"],["status"]):
            from .dc5_runtime import init_offline
            init_offline()
        if sys.argv[1:2]==["native-config"]:
            from .client_configuration import write
            return write(sys.argv[2:])
        from .study import COMMANDS,dispatch
        if sys.argv[1:2] and sys.argv[1] in COMMANDS:
            return dispatch(sys.argv[1:])
        return handle(parser().parse_args())
    except BlockingIOError:
        print(canonical(dict(status="already_running",explanation="同一任务的单写锁仍在使用。")))
        return 75
    except (IntegrityError,Stop) as exc:
        print(canonical(dict(status="blocked",reason=str(exc))))
        return 3
    except Exception as error:
        from .session import incident
        print(canonical(dict(status="blocked",incident=incident(error))))
        return 3
