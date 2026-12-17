"""Lossless content-addressed copies of the client's provider inputs, scoped to one ledger."""
from __future__ import annotations
import zlib
from courtkit.util import digest,require,canonical,loads,read,sha
from .capacity import allowance,enforce,MARGIN

# Client control messages, pinned by the isolated CLI integration. These
# checks match wire formats only. No linguistic judgment of courtroom text.
COMPACT_REQUEST="4c1e178f5be1209f528808f343090bae7ea37f1444b1ad5ffb314608ebecdab1"
SUMMARY_PREFIX="072ea25b2337e8face4adf8244b1553d168717a7e1cb48ffe1aa5797cf73c72b"

def is_compact(req):
    return (not req["tools"] and req["input"] and digest(req["input"][-1])==COMPACT_REQUEST)

def summary(response):
    msg,=[x for x in response["output"] if x.get("type")!="reasoning"]
    require(msg.get("type")=="message" and msg.get("role")=="assistant" and
            msg.get("status","completed")=="completed" and msg.get("content") and
            all(x.get("type")=="output_text" and type(x.get("text"))==str for x in msg["content"]),
            "unsupported native compaction response")
    text="".join(x["text"] for x in msg["content"])
    require(text.strip(),"empty native compaction")
    return text

def user_parts(item):
    parts=item.get("content",[])
    require(parts and all(p.get("type")=="input_text" and type(p["text"])==str for p in parts),
            "nontext client packet")
    return [p["text"] for p in parts]

def matches(parts,text):
    if len(parts)==1:
        return parts[0]==text
    if len(parts)==3 and parts[0] and parts[2]:
        import re
        return (re.fullmatch(r"…[0-9]+ tokens? truncated…",parts[1]) is not None and
                len(parts[0])+len(parts[2])<len(text) and text.startswith(parts[0]) and text.endswith(parts[2]))
    return False

PREFIX="client-packet/"

class Context:
    """References only affect storage. They do not enter the provider or the client."""
    def __init__(self):
        self.items={}
        self.sizes={}
        self.issued={}
        self.memories=set()
        self.compressions={}
        self.used=set()

    def extend(self,key,value):
        text=canonical(value)
        data=text.encode()
        require(key==sha(data) and key not in self.items,"foreign or duplicate client record")
        self.items[key]=value
        self.sizes[key]=(len(data),len(text))

    @classmethod
    def prior(cls,db,run):
        ctx=cls()
        for slot,pin,blob in db.all("SELECT slot,pin,value FROM publications WHERE run=? AND slot LIKE ?",run,PREFIX+"%"):
            require(slot==PREFIX+pin,"wrong client record key")
            ctx.extend(pin,loads(zlib.decompress(blob)))
        from .agent_api import view
        for d,raw in db.all("SELECT descriptor,request FROM calls WHERE run=?",run):
            descriptor=loads(d)
            if descriptor.get("transport")=="native-mcp":
                value=view(descriptor["window"],loads(zlib.decompress(raw)))
                ctx.issued[digest(value)]=canonical(value)
        from .native_memory import hydrate
        hydrate(ctx,db,run)
        return ctx

    @classmethod
    def archive(cls,room):
        ctx=cls()
        for path in (room/"client-input").glob("*.json"):
            ctx.extend(path.stem,read(path))
        return ctx

    def record(self,db,run,body):
        ids=[]
        for item in body["input"]:
            pin=digest(item)
            if pin not in self.items:
                db.publish(run,PREFIX+pin,item)
                self.extend(pin,item)
            ids.append(pin)
        return dict(body,input=ids)

    def expand(self,request):
        refs=request["input"]
        require(refs and all(type(k)==str and k in self.items for k in refs),"missing client context")
        self.used.update(refs)
        return dict(request,input=[self.items[key] for key in refs])

    def local_measure(self,request,route):
        # JSON array brackets are already counted by the skeleton.
        base=canonical(dict(request,input=[]))
        refs=request["input"]
        wire,chars=len(base.encode())+len(refs)-1,len(base)+len(refs)-1
        for k in refs:
            b,c=self.sizes[k]
            wire+=b
            chars+=c
        return enforce(allowance(route,wire,chars,"local_unicode",MARGIN),"native_agent")

    def verify_scope(self,window,job,request):
        from .agent_api import view
        current=canonical(view(window,job))
        self.issued[sha(current.encode())]=current
        summary_request=is_compact(request)
        clipped=0
        latest=None
        for i,item in enumerate(request["input"]):
            if item.get("role")!="user":
                continue
            if i==len(request["input"])-1 and summary_request:
                continue
            parts=user_parts(item)
            if len(parts)==1:
                text=parts[0]
                if sha(text.encode()) in self.issued:
                    latest=text
                    continue
                if any(text.endswith(note) and digest(text[:-len(note)])==SUMMARY_PREFIX
                       for note in self.memories):
                    continue
            elif len(parts)==3 and self.memories:
                candidates=[full for full in self.issued.values() if matches(parts,full)]
                if len(candidates)==1:
                    latest=candidates[0]
                    clipped+=1
                    continue
            raise ValueError("unissued or cross-hearing user context")
        require(summary_request or current==latest,"current decision window not delivered")
        return dict(clipped_by_client=clipped,compaction=summary_request)
