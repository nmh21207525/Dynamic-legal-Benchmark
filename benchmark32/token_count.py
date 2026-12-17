"""Offline counting for pinned byte-pair vocabularies. No download, automatic model guessing or secrets."""
from __future__ import annotations
import base64
from functools import lru_cache
from hashlib import sha256
import heapq
from pathlib import Path
import re
import unicodedata
from courtkit.util import require

VOCABULARIES={
    "cl100k_base":(100256,"223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"),
    "o200k_base":(199998,"446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"),
}
DIR=Path(__file__).resolve().parents[1]/"tokenizers"
MAX_FILE=8*1024**2


def vocabulary(path,name):
    """Accept rank-ordered length-prefixed bytes or the canonical base64 rank list."""
    require(name in VOCABULARIES,"unknown tokenizer")
    path=Path(path)
    require(not path.is_symlink() and path.is_file() and 0<path.stat().st_size<MAX_FILE,"missing local vocabulary")
    n,pin=VOCABULARIES[name]
    raw=path.read_bytes()
    words=[]
    if raw.startswith(b"\x01!"):
        offset=0
        while offset<len(raw):
            k=raw[offset]
            offset+=1
            if k>=128:
                require(offset<len(raw),"truncated rank")
                k=(k&127)+(raw[offset]<<7)
                offset+=1
            require(0<k<=128 and offset+k<=len(raw),"invalid token length")
            words.append(raw[offset:offset+k])
            offset+=k
    else:
        for i,line in enumerate(raw.splitlines()):
            pair=line.split()
            require(len(pair)==2 and pair[1]==str(i).encode(),"incomplete ranks")
            words.append(base64.b64decode(pair[0],validate=True))
    require(len(words)==n,"unexpected vocabulary size")
    h=sha256()
    for i,w in enumerate(words):
        h.update(base64.b64encode(w)+b" "+str(i).encode()+b"\n")
    require(h.hexdigest()==pin,"vocabulary digest mismatch")
    return {w:i for i,w in enumerate(words)}


class Categories(dict):
    """One character per input code point. Preserve positions and the literal contraction suffixes."""
    def __missing__(self,code):
        char=chr(code)
        k=unicodedata.category(char)
        if char in " \n\r/'" or char.isascii() and char.isalpha():
            out=char
        elif k in ("Lu","Lt"):
            out="X"
        elif k=="Ll":
            out="x"
        elif k.startswith("L"):
            out="_"
        elif k.startswith("M"):
            out="~"
        elif k.startswith("N"):
            out="0"
        elif char.isspace() and code not in (28,29,30,31):
            out="\t"
        else:
            out="!"
        if code<65536:
            self[code]=out
        return out


CATEGORIES=Categories()
# These expressions are for the category string, never search in or modify the original text.
_SUFFIX=r"'(?i:s|t|re|ve|m|ll|d)"
_NOT_LETTER=r"[^\r\na-zA-Z_0]?"
_WORD=r"[A-Za-z_]+"
_END=r"\s*[\r\n]|\s+(?!\S)|\s+"
CL=re.compile(_SUFFIX+"|"+_NOT_LETTER+_WORD+r"|0{1,3}| ?[^\sa-zA-Z_0]+[\r\n]*|"+_END)
O=re.compile(_NOT_LETTER+r"[A-Z_~]*[a-z_~]+(?:"+_SUFFIX+r")?|"+
             _NOT_LETTER+r"[A-Z_~]+[a-z_~]*(?:"+_SUFFIX+r")?|0{1,3}| ?[^\sa-zA-Z_0]+[\r\n/]*|"+_END)


class CounterBPE:
    """Count ordinary text. Cache small pieces within the current request only."""
    def __init__(self,name,path=None):
        self.name=name
        self.ranks=vocabulary(path or DIR/(name+".tiktoken"),name)
        self.groups=CL if name=="cl100k_base" else O

    def split(self,text):
        shape=text.translate(CATEGORIES)
        offset=0
        for match in self.groups.finditer(shape):
            require(offset==match.start() and match.end()>offset,"incomplete Unicode segmentation")
            yield text[offset:match.end()]
            offset=match.end()
        require(offset==len(text),"unconsumed input")

    def segment(self,word):
        """The smallest rank wins, with leftmost tie-breaking. Reject stale heap candidates."""
        table=self.ranks
        if word in table:
            return (table[word],)
        size=len(word)
        after=list(range(1,size+2))
        before=list(range(-1,size))
        heap=[]
        def candidate(i):
            if i<0 or after[i]>=size:
                return
            j=after[i]
            end=after[j]
            if end-i>128:
                return
            rank=table.get(word[i:end])
            if rank is not None:
                heapq.heappush(heap,(rank,i,j,end))
        for i in range(size-1):
            candidate(i)
        while heap:
            _,i,j,end=heapq.heappop(heap)
            if after[i]!=j or after[j]!=end:
                continue
            after[i],before[end]=end,i
            after[j]=-1
            candidate(before[i])
            candidate(i)
        tokens=[]
        i=0
        while i<size:
            j=after[i]
            tokens.append(table[word[i:j]])
            i=j
        return tuple(tokens)

    def count(self,text):
        small={}
        total=0
        for word in self.split(text):
            if word in small:
                total+=small[word]
                continue
            b=word.encode("utf-8")
            n=1 if b in self.ranks else len(self.segment(b))
            if len(b)<=64 and len(small)<20000:
                small[word]=n
            total+=n
        return total


@lru_cache(maxsize=2)
def installed(name):
    return CounterBPE(name)
