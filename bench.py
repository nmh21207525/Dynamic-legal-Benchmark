#!/usr/bin/env python3
"""Unified CLI. Offline commands start with an empty provider environment."""
import os
import sys
from pathlib import Path

if __name__=="__main__":
    os.umask(0o077)
    if sys.version_info<(3,11):
        raise SystemExit("需要 Python 3.11 或更高版本")
    here = Path(__file__).resolve()
    # Only the explicitly selected formal command may retain a configured environment.
    formal = "--formal" in sys.argv and sys.argv[1] in ("run","resume","_supervisor","_coordinator",
                      "study","study-resume","regrade","_study_supervisor","_study_coordinator","_study_unit")
    args = [sys.executable,"-I","-S","-B",str(here),*sys.argv[1:]]
    if not formal:
        clean = {"PATH":str(Path(sys.executable).parent)+":/usr/bin:/bin","LANG":"en_US.UTF-8",
                 "HOME":str(here.parent),"COURTROOM_TEST_SANDBOX":"1"}
        tmp=os.environ.get("DC5_LOCAL_TMP")
        if tmp:
            target=Path(tmp)
            if not (target.is_absolute() and target.resolve()==target and target.is_dir()
                    and target.stat().st_uid==os.getuid() and not target.stat().st_mode & 0o077):
                raise SystemExit("invalid private temporary directory")
            clean.update(TMPDIR=tmp,DC5_LOCAL_TMP=tmp)
        if os.environ.get("COURTROOM_TEST_SANDBOX")!="1" or set(os.environ)-set(clean)-{"LC_CTYPE","__CF_USER_TEXT_ENCODING"}:
            os.execve(sys.executable,args,clean)
    if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:
        os.execv(sys.executable,args)
    if not formal:
        def private(event,args):
            if event=="socket.bind" and "benchmark32.agent_api" in sys.modules:
                if sys.modules["benchmark32.agent_api"].permitted(*args):
                    return
            if event in ("socket.connect","socket.bind","socket.getaddrinfo","socket.gethostbyname",
                         "socket.gethostbyaddr","socket.sendto","socket.sendmsg"):
                raise PermissionError("external networking disabled")
        sys.addaudithook(private)
    sys.path.insert(0,str(here.parent))
    if formal:
        # This development edition only dispatches from the separately armed local process.
        from benchmark32.dc5_runtime import require_launcher
        require_launcher(here)
    from benchmark32.cli import main
    raise SystemExit(main())
