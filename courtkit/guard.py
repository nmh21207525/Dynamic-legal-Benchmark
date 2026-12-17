"""Only for pinned, inspected Python sources, not an OS sandbox for arbitrary programs."""
import os
from pathlib import Path
import sys
import sysconfig

from .util import require


def guard(root, trusted):
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode, "use -I -S -B")
    require(not set(os.environ)-{"PATH","HOME","TMPDIR","LC_ALL","LC_CTYPE","LANG","TZ","__CF_USER_TEXT_ENCODING"},
            "unexpected inherited environment")
    root=root.resolve()
    require(Path.cwd()==root and Path(os.environ["HOME"]).resolve().is_relative_to(root),"private home required")
    readonly=[Path(sysconfig.get_path(i)).resolve() for i in ("stdlib","platstdlib")]
    readonly.extend([trusted.resolve(),Path("/usr/share/zoneinfo")])
    specials={os.path.realpath(p) for p in ["/dev/null","/dev/urandom","/etc/localtime"]}
    denied=[]
    def reject(reason):
        denied.append(reason)
        raise PermissionError(reason)
    def check(path,writing):
        if not isinstance(path,(str,bytes,os.PathLike)):
            return
        actual=Path(os.path.realpath(os.fsdecode(path)))
        if actual.is_relative_to(root):
            return
        if not writing and (str(actual) in specials or (not {"site-packages","dist-packages"}.intersection(actual.parts)
            and any(actual.is_relative_to(r) for r in readonly))):
            return
        reject("file_outside_isolated_copy")
    def hook(event,args):
        if (event.startswith(("socket.","subprocess.","ctypes.","pty.","telnetlib.","ftplib.","http.client.")) or
            event in {"os.fork","os.system","os.posix_spawn","os.exec","os.spawn","os.kill","os.symlink","os.link",
                      "os.forkpty","os.startfile","os.truncate","os.chroot","sys.settrace","sys.setprofile"}):
            reject("operation_not_allowed:"+event)
        if event=="open":
            flags=args[2] or 0
            check(args[0],bool(flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)))
        elif event in {"os.listdir","os.scandir"}:
            check(args[0],False)
        elif event in {"os.remove","os.rmdir","os.mkdir","os.chdir","os.chmod","os.utime","os.rename"}:
            check(args[0],True)
            if event=="os.rename":
                check(args[1],True)
    sys.addaudithook(hook)
    return denied
