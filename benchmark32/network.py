"""Pooled HTTP/1.1 model requests. Offline requests only use private socket pairs."""
from __future__ import annotations

import http.client
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from courtkit.util import canonical, require, loads, sha
from . import LIVE, LOCAL
from .models import Stop
from .protocols import CHAT, RESPONSES, encode_pair, pair, accounting

from .capacity import MAX_RESPONSE,MAX_CAPTURE
from .interactions004 import Admission, parse_content, correction_hint, check_actor
from .selection004 import InvalidChoice
from .contracts import Contract, ContractError


CAPACITY_MARKS=("queue_started_ns","route_acquired_ns","capacity_acquired_ns")
SETUP_MARKS=CAPACITY_MARKS+("queue_cutoff_ns","proxy_ready_ns")


def delivery_phase(progress,before_send=False):
    """Only the writer can attest to starting a write. sent_ns can precede proxy setup."""
    if "body_received_ns" in progress:return "body_received"
    if progress.get("stream_bytes"):return "streaming"
    if "http_status" in progress:return "headers"
    if "upload_complete_ns" in progress:return "uploaded"
    if "write_started_ns" in progress:return "send_started"
    return "before_send" if before_send else "unknown"


class Capture:
    """A bounded copy of bytes actually received. Never contains HTTP headers."""
    def __init__(self):
        self.data=bytearray()
        self.lock=threading.Lock()
        self.complete=False
        self.capped=False

    def append(self,chunk):
        with self.lock:
            available=MAX_CAPTURE-len(self.data)
            self.data.extend(chunk[:available])
            self.capped|=len(chunk)>available
        if self.capped:
            raise WireIssue("response_capture_limit")

    def snapshot(self,stat,complete=False):
        with self.lock:
            data=bytes(self.data)
            self.complete|=complete
            status="limit" if self.capped else "complete" if self.complete else "incomplete"
        stat.update(captured_bytes=len(data),capture=status,wire_sha256=sha(data))
        return data


class WireIssue(Exception):
    def __init__(self, code, *, retry=False, uncertain=False, delay=0, status=0, body=None, detail=None):
        self.detail = detail
        self.code, self.retry, self.uncertain = code, retry, uncertain
        self.delay, self.status, self.body = delay, status, body
        super().__init__(code)


def check_json(spec, value):
    """Validate the restricted JSON contracts used by the courts before adoption."""
    if isinstance(spec,(Contract,Admission)):
        return spec.check(value)
    if not spec or not isinstance(spec,dict):
        return
    if "anyOf" in spec or "oneOf" in spec:
        count = 0
        for sub in spec.get("anyOf",spec.get("oneOf")):
            try:
                check_json(sub,value)
            except ValueError:
                continue
            count += 1
        require(count>0 and ("oneOf" not in spec or count==1),"invalid variant")
    kind = spec.get("type")
    if kind is not None:
        types = [kind] if isinstance(kind,str) else kind
        tag = {dict:"object",list:"array",str:"string",bool:"boolean",int:"integer",float:"number",
               type(None):"null"}.get(type(value))
        require(tag in types or tag=="integer" and "number" in types, "response type")
    if "enum" in spec:
        require(any(type(x)==type(value) and x==value for x in spec["enum"]), "response enum")
    if "const" in spec:
        require(type(value)==type(spec["const"]) and value==spec["const"], "response constant")
    if type(value) is dict:
        fields = spec.get("properties",{})
        require(set(spec.get("required",[]))<=set(value) and
                (spec.get("additionalProperties",True) is not False or set(value)<=set(fields)),"response fields")
        for k,v in value.items():
            check_json(fields.get(k,spec.get("additionalProperties")),v)
    elif type(value) is list:
        require(spec.get("minItems",0)<=len(value)<=spec.get("maxItems",2**31),"response length")
        for v in value:
            check_json(spec.get("items"),v)
    elif type(value) is str:
        require(spec.get("minLength",0)<=len(value)<=spec.get("maxLength",2**31),"string length")
    elif type(value) in (int,float):
        require(spec.get("minimum",float("-inf"))<=value<=spec.get("maximum",float("inf")),"response range")


def admission(case,job):
    """Parse transport shape without converting a completed illegal tool choice to a free retry.

    These adapters have a native service rejection path for arbitrary action names.
    Other contracts, including witness, jury and fixed objection windows, remain strict.
    The original menu on the wire is never widened.
    """
    if case=="004":
        check_actor(job)
        return Admission(job)
    schema = job["schema"]
    fields = schema.get("properties",{})
    if job["role"]!="R_DEFENSE" or "action" not in fields:
        return schema
    if ((case in ("041","042") and job["tag"]=="defense_action") or
            (case in ("005","006","015","016") and "detail_keys" in fields) or
            (case in ("029","031","034","036","038","059","063","069","070") and
             set(fields)=={"action","parameters_json"})):
        action = dict(fields["action"],type="string")
        action.pop("enum",None)
        return dict(schema,properties=dict(fields,action=action))
    return schema


def messages(job):
    # A stable prefix for this role and action. Do not send run IDs, model names
    # of peers, owner bookkeeping, API settings, flags or local simulation controls.
    spec = {"role":job["role"],"operation":job["tag"],"schema":job["schema"]}
    system = job["instructions"]+"\nReturn only a JSON object conforming to this contract.\n"+canonical(spec)
    payload = dict(stage=job["stage"],input=job["context"])
    if job.get("feedback"):
        payload["feedback"] = job["feedback"]
    return system,canonical(payload)


def envelope(route,texts):
    return encode_pair(route,texts)


def packet(route,job):
    texts=messages(job)
    return envelope(route,texts),texts


def encode(route,job):
    return packet(route,job)[0]


def corrected(body, number, detail=None):
    """A confirmed invalid completion can be regenerated without changing the decision inputs."""
    if not number:
        return body
    request = loads(body)
    first,_ = pair(request)
    prefix,rule = first.rsplit("\n",1)
    note = ("Format retry "+str(number)+". The previous object was incomplete or invalid. "
            "Return one complete compact JSON object, matching every field and type. "
            "Avoid padding or fences. Keep all required reasoning and evidence. Do not continue a fragment.")
    if detail is None or detail.startswith("hint:"):
        if detail is not None:
            note+=" "+detail[5:]
        if number>=2:
            note+=" Use compact JSON separators with no whitespace outside quoted strings."
        if number>=3:
            note+=" Check the closing delimiter of every nested object and list before submitting."
    else:
        spec=loads(rule)
        require(number==1,"only one completed-response correction per logical action")
        note+=" "+correction_hint(spec.get("operation"),detail)
        if spec.get("role")=="SCORER":
            note+=" Preserve requested item IDs, integer scores and exact event references."
    replacement = "\n".join((prefix,note,rule))
    if "instructions" in request:
        request["instructions"]=replacement
    else:
        request["messages"][0]["content"]=replacement
    return canonical(request).encode()


def assistant(protocol,envelope,body):
    """Only the final assistant object is admissible. Never join alternatives or tool items."""
    if protocol==CHAT:
        require("output" not in envelope and envelope.get("object","chat.completion")=="chat.completion"
                and type(envelope["choices"]) is list and len(envelope["choices"])==1,"invalid choices")
        choice=envelope["choices"][0]
        message=choice.get("message") or {}
        reason=choice.get("finish_reason")
        if reason in ("content_filter","safety","refusal") or message.get("refusal"):
            raise WireIssue("service_refusal",body=body)
        if reason in ("length","max_tokens","max_output_tokens"):
            raise WireIssue("truncated_completion",retry=True,body=body)
        require(reason=="stop" and message.get("role")=="assistant" and
                not message.get("tool_calls") and not message.get("function_call"),"invalid finish")
        content=message.get("content")
        if isinstance(content,list):
            require(len(content)==1 and type(content[0])==dict and set(content[0])=={"type","text"}
                    and content[0]["type"]=="text" and type(content[0]["text"]) is str,
                    "ambiguous chat assistant blocks")
            return content[0]["text"]
        return content
    require(protocol==RESPONSES and "choices" not in envelope and envelope["object"]=="response",
            "unexpected responses envelope")
    status=envelope["status"]
    detail=envelope.get("incomplete_details") or {}
    reason=detail.get("reason")
    items=envelope.get("output",[])
    require(type(items) is list,"invalid output")
    # Refusal has priority over any retry. Only a confirmed output limit changes the request.
    if reason in ("content_filter","safety","refusal") or any(
            x.get("type")=="refusal" or x.get("refusal") or any(
            y.get("type")=="refusal" or y.get("refusal") for y in (x.get("content") or [])) for x in items):
        raise WireIssue("service_refusal",body=body)
    if status=="incomplete" and reason in ("max_output_tokens","length","max_tokens"):
        raise WireIssue("truncated_completion",retry=True,body=body)
    require(status=="completed" and not detail and not envelope.get("previous_response_id") and
            not envelope.get("conversation") and not envelope.get("tools"),"nonfinal or stateful response")
    outputs=[]
    for item in items:
        if item.get("type")=="reasoning":
            require(item.get("status") in (None,"completed"),"unfinished reasoning")
            continue
        require(item["type"]=="message" and item["role"]=="assistant" and
                item.get("status","completed")=="completed" and not item.get("tool_calls") and
                not item.get("function_call"),"unexpected result item")
        outputs.append(item["content"])
    require(len(outputs)==1 and type(outputs[0]) is list and len(outputs[0])==1 and
            outputs[0][0]["type"]=="output_text","ambiguous or missing final text")
    return outputs[0][0].get("text")


def decode(route,body,schema,*,audit=None):
    try:
        envelope=loads(body)
        if envelope.get("error"):
            # Some gateways return a typed service refusal with HTTP 200.
            # Permit no retry of an undocumented in-band error.
            try:
                classify(400,body,None)
            except WireIssue as exc:
                if exc.code!="http_400":
                    raise
            raise WireIssue("service_error",uncertain=True,body=body)
        if envelope.get("model") not in route.accepts:
            raise WireIssue("unapproved_response_model",body=body)
        require(type(envelope["id"]) is str and 0<len(envelope["id"])<=512,"response id")
        expected=route.params.get("reasoning_effort")
        provided=((envelope.get("reasoning") or {}).get("effort") if route.protocol==RESPONSES
                  else envelope.get("reasoning_effort"))
        if expected and provided is not None and expected!=provided:
            raise WireIssue("provider_effort_mismatch",body=body)
        content=assistant(route.protocol,envelope,body)
        usage=accounting(envelope,route.protocol)
        if ((envelope.get("usage") or {}).get("total_tokens") or 0)>route.context:
            raise WireIssue("provider_context_limit",body=body)
        try:
            counsel=isinstance(schema,(Contract,Admission)) and schema.counsel
            value=schema.parse(content,audit) if isinstance(schema,Contract) else parse_content(content,counsel)
            require(counsel or isinstance(value,dict),"expected object")
            check_json(schema,value)
            canonical(value).encode("utf-8")
        except (ValueError,TypeError,KeyError,AttributeError,IndexError,RecursionError) as e:
            detail=e.key if isinstance(e,(InvalidChoice,ContractError)) else "format"
            raise WireIssue("malformed_completion",retry=True,body=body,detail=detail) from None
        return value, dict(model=envelope["model"],response_id=sha(envelope["id"].encode()),
                           protocol=route.protocol,effort_reported=provided if expected else None,**usage)
    except (ValueError,TypeError,KeyError,AttributeError,IndexError,RecursionError):
        raise WireIssue("invalid_envelope",uncertain=True,body=body) from None


def failed_usage(body,route):
    raw=loads(body)
    if route.protocol==RESPONSES:
        why=(raw.get("incomplete_details") or {}).get("reason") or raw.get("status")
    else:
        why=raw.get("choices",[{}])[0].get("finish_reason")
    usage=accounting(raw,route.protocol)
    info={}
    if why in ("length","max_tokens","max_output_tokens","stop","content_filter","safety","refusal",
               "completed","failed","incomplete","cancelled"):
        info["finish_reason"]=why
    names=dict(input="prompt_tokens",output="completion_tokens",cached="cached_tokens",reasoning="reasoning_tokens")
    partial={names[k]:v for k,v in usage.items() if v is not None}
    if partial:
        info["partial_usage"]=partial
    return info


def classify(status, data, retry_after):
    if status==200:
        return
    try:
        value = loads(data)["error"]
        reason = " ".join(str(value.get(k) or "") for k in ("type","code","message")).lower()
    except Exception:
        reason = ""
    def problem(code, **opts):
        # Only an enumerated diagnostic and digest of the error leave the client.
        raise WireIssue(code,status=status,body=data,**opts)
    if status==402 or any(tag in reason for tag in
                         ("insufficient_quota","insufficient balance","billing","accountbalance","overdue","欠费")):
        problem("billing_blocked")
    if status in (401,403,451) or any(tag in reason for tag in ("policy_violation","content_filter","refusal")):
        problem("service_refusal")
    if status==413:
        problem("provider_request_too_large")
    if status in (400,422) and any(k in reason for k in
            ("context_length_exceeded","maximum context length","context window","context_limit_exceeded")):
        problem("provider_context_limit")
    if status==429:
        try:
            delay = max(0,float(retry_after or 0))
        except ValueError:
            delay = 1
        problem("rate_limited",retry=True,delay=delay)
    if status in (408,409,500,502,503,504):
        problem("http_"+str(status),uncertain=True)
    problem("http_"+str(status))


class Pool:
    def __init__(self, routing, simulator=None, *, reuse=True):
        require((routing.kind==LOCAL and simulator is not None) or
                (routing.kind==LIVE and simulator is None and reuse), "mixed service modes")
        self.routing, self.simulator, self.reuse = routing, simulator, reuse
        self._keys = {}
        self.context = None  # Only the independent parent opens TLS connections.
        self.limits = {k:threading.BoundedSemaphore(r.limit) for k,r in routing.routes.items()}
        self.groups={}
        for r in routing.routes.values():
            if r.service_limit:
                host=urlsplit(r.url).hostname.lower().rstrip(".")
                self.groups.setdefault(host,threading.BoundedSemaphore(r.service_limit))
        self.lock = threading.Lock()
        self.store = {k:[] for k in routing.routes}
        self.blocked = {}
        self.created = 0
        self.official=None

    def prepare(self,lanes):
        """Plan-only operations and complete replays never consult the environment."""
        if self.routing.kind==LOCAL:
            return
        if self.routing.expires<=time.time():
            raise Stop("authorization_expired")
        names={self.routing.mapping[lane] for lane in lanes}
        with self.lock:
            missing=names-self._keys.keys()
            if missing:
                self._keys.update(self.routing.open_secrets(missing))

    def close(self):
        with self.lock:
            for store in self.store.values():
                while store:
                    store.pop()[0].close()
            self._keys.clear()
            if self.official:
                self.official.close()
                self.official=None

    def connect(self, route, deadline):
        with self.lock:
            store = self.store[route.name]
            if self.reuse and store:
                conn,n = store.pop()
                return conn,n,True
            self.created += 1
            serial = self.created
        address = urlsplit(route.url)
        require(self.routing.kind==LOCAL and self.simulator is not None,"external sockets unavailable")
        conn = http.client.HTTPConnection("isolated.invalid")
        conn.sock = self.simulator.socket()
        return conn,serial,False

    def send(self, route, body, token, deadline, stat, *, capture=None,client=None):
        from .dc5_runtime import checkpoint
        checkpoint()
        slots=getattr(self,"dc5",None)
        if slots:
            setup_end=stat.setup_deadline() if self.routing.kind==LIVE and hasattr(stat,"setup_deadline") else deadline
            with slots.reserve(route.name,setup_end,stat):
                if self.routing.kind==LIVE:
                    from .dc5_channel import transfer
                    return transfer(self,route,body,token,deadline,stat,capture or Capture(),client)
                return self._local(route,body,token,deadline,stat,capture,client,True)
        if self.routing.kind!=LOCAL:raise Stop("dc5_independent_entry_required")
        return self._local(route,body,token,deadline,stat,capture,client,False)

    def _local(self,route,body,token,deadline,stat,capture,client,reserved):
        from .dc5_runtime import writing
        require(client is None and self.simulator is not None and self.routing.kind==LOCAL,"unexpected routing")
        capture=capture or Capture()
        sem = self.limits[route.name]
        t = time.monotonic()
        if not reserved:
            if hasattr(stat,"capacity_mark"):stat.capacity_mark("queue_started_ns")
            if not sem.acquire(timeout=remaining(deadline)):
                raise WireIssue("capacity_timeout")
        conn = None
        good = False
        group=self.groups.get(urlsplit(route.url).hostname.lower().rstrip("."))
        acquired=False
        try:
            if not reserved and hasattr(stat,"capacity_mark"):stat.capacity_mark("route_acquired_ns")
            if not reserved and group is not None:
                acquired=group.acquire(timeout=max(0,deadline-time.monotonic()))
                if not acquired:
                    raise WireIssue("capacity_timeout")
            if not reserved and hasattr(stat,"capacity_mark"):stat.capacity_mark("capacity_acquired_ns")
            if route.name in self.blocked:
                raise Stop(self.blocked[route.name])
            if not reserved:stat["queue_s"] = time.monotonic()-t
            headers = {"Content-Type":"application/json","Accept":"application/json","X-Local-Reference":token}
            if route.idem:headers["Idempotency-Key"] = token
            conn,n,reused = self.connect(route,deadline)
            stat.update(connection=n,reused=reused)
            conn.sock.settimeout(min(5,remaining(deadline)))
            with writing(self):
                if hasattr(stat,"begin_send"):
                    stat.begin_send()
                stat["sent_wall_ns"] = time.time_ns()
                stat["sent_ns"] = time.monotonic_ns()
                conn.request("POST",urlsplit(route.url).path,body,headers)
                stat["upload_complete_ns"]=time.monotonic_ns()
            if hasattr(stat,"delivered"):
                stat.delivered()
            conn.sock.settimeout(remaining(deadline))
            # Some Python versions keep the response reader open after
            # read1 drains Content-Length. Retire it before publishing the
            # connection to the pool, including on failed or short reads.
            with conn.getresponse() as response:
                stat["http_status"]=response.status
                if self.simulator is not None:
                    elapsed=response.getheader("X-Isolated-Service-Ns")
                    if elapsed and elapsed.isdigit():
                        stat["isolated_service_ns"]=int(elapsed)
                        stat["isolated_wait_ns"]=min(int(elapsed),int(self.simulator.latency*1e9))
                from .timing_wire import FirstOutput
                tracker=FirstOutput() if response.getheader("Content-Type","").startswith("text/event-stream") else None
                while True:
                    if conn.sock:
                        conn.sock.settimeout(remaining(deadline))
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    if tracker is not None:
                        tracker.feed(chunk)
                        stat["stream_bytes"]=stat.get("stream_bytes",0)+len(chunk)
                    capture.append(chunk)
                stat["body_received_ns"]=time.monotonic_ns()
                if tracker and tracker.observed is not None:
                    stat["first_output_ns"]=tracker.observed-stat["sent_ns"]
                if response.length not in (0,None):
                    raise WireIssue("truncated_http",uncertain=True)
                reuse = conn.sock is not None and not response.will_close
                retry_after=response.getheader("Retry-After")
            good = reuse
            data=capture.snapshot(stat,True)
            classify(stat["http_status"],data,retry_after)
            if len(data)>(route.max_response_bytes or MAX_RESPONSE):
                raise WireIssue("oversized_completion",body=data)
            return data
        except WireIssue as exc:
            if exc.body is None and "sent_ns" in stat:
                exc.body=capture.snapshot(stat)
            raise
        except (OSError,http.client.HTTPException) as exc:
            before = "sent_ns" not in stat
            if isinstance(exc,http.client.IncompleteRead) and exc.partial:
                try:
                    capture.append(exc.partial)
                except WireIssue as limit:
                    limit.body=capture.snapshot(stat)
                    raise limit from None
            if isinstance(exc,ssl.SSLCertVerificationError):
                raise WireIssue("certificate_rejected") from None
            raise WireIssue("connect_error" if before else
                            "socket_timeout" if isinstance(exc,TimeoutError) else
                            "ssl_eof" if isinstance(exc,ssl.SSLEOFError) else
                            "tls_error" if isinstance(exc,ssl.SSLError) else "disconnected",
                            retry=before,uncertain=not before,body=None if before else capture.snapshot(stat)) from None
        finally:
            stat["end_ns"] = time.monotonic_ns()
            stat["end_wall_ns"] = time.time_ns()
            if conn is not None:
                if good and self.reuse:
                    with self.lock:
                        self.store[route.name].append((conn,n))
                else:
                    conn.close()
            if acquired:
                group.release()
            if not reserved:sem.release()


def remaining(deadline):
    t = deadline-time.monotonic()
    if t<=0:
        raise WireIssue("total_timeout",uncertain=True)
    return t
