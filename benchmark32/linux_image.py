"""Create a newc boot image without a host mount or a shell invocation."""
from __future__ import annotations
from pathlib import Path
import stat

class Image:
    def __init__(self,stream):
        self.out=stream
        self.entries=set()
    def pad(self,n=4):
        self.out.write(bytes(-self.out.tell()%n))
    def entry(self,path,mode,data=b"",uid=0):
        if path in self.entries or not path or path.startswith("/") or ".." in path.split("/"):
            raise ValueError("invalid guest file")
        self.entries.add(path)
        name=path.encode("ascii")+b"\0"
        self.out.write(b"070701"+b"".join(b"%08x"%n for n in
                       (len(self.entries),mode,uid,uid,1,0,len(data),0,0,0,0,len(name),0)))
        self.out.write(name)
        self.pad()
        self.out.write(data)
        self.pad()
    def mkdir(self,path,uid=0,mode=0o755):
        if path in self.entries:return
        if "/" in path:self.mkdir(path.rsplit("/",1)[0])
        self.entry(path,stat.S_IFDIR|mode,uid=uid)
    def file(self,path,data,mode=0o444,uid=0):
        if "/" in path:self.mkdir(path.rsplit("/",1)[0])
        self.entry(path,stat.S_IFREG|mode,data,uid)
    def end(self):
        self.entry("TRAILER!!!",0)
        self.pad(512)
