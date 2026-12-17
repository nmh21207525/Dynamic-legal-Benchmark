"""Protocol timing at the actual response reader. No credentials or text in timings."""
import json
import time

class FirstOutput:
    # Only a non-empty generated delta. HTTP headers, role, response.created,
    # thinking-start markers and a complete, buffered message are not tokens.
    def __init__(self):
        self.buf=b""
        self.observed=None
        self.disabled=False

    def feed(self,part):
        if self.disabled or self.observed is not None:
            return
        lines=(self.buf+part).split(b"\n")
        self.buf=lines.pop()
        if len(self.buf)>1024*1024:
            self.disabled=True
            self.buf=b""
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            try:
                o=json.loads(line[5:])
                ok=(o.get("type") in ("response.output_text.delta","response.function_call_arguments.delta",
                         "response.reasoning_text.delta","response.reasoning_summary_text.delta") and
                    isinstance(o.get("delta"),str) and o["delta"])
                if ok or any((i.get("delta") or {}).get(k) for i in o.get("choices",[])
                             for k in ("content","reasoning_content")):
                    self.observed=time.monotonic_ns()
                    return
            except (TypeError,ValueError,AttributeError,RecursionError):
                continue


def read_stream(reply,bound,start_ns,*,progress=None):
    token=FirstOutput()
    body=bytearray()
    while len(body)<=bound:
        part=reply.read1(min(65536,bound+1-len(body)))
        if not part:
            break
        token.feed(part)
        body.extend(part)
        if progress is not None:
            progress["stream_bytes"]=len(body)
            if token.observed is not None:
                progress["first_output_ns"]=token.observed-start_ns
    if len(body)>bound or reply.length not in (None,0):
        raise EOFError
    delay=None if token.observed is None else token.observed-start_ns
    return bytes(body),delay
