"""C: a failure before any upstream byte is retryable and closes at most its own case (problem 1).

The broker is exercised with socket.socketpair() and a fake gate only. Its
control-layer module core004 is not part of this repository, so a minimal
stand-in with the same helper semantics is installed for the import.
"""
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import types
import unittest

from _support import ROOT

from benchmark32.dc5_diagnostics import fields,eligible,SEVERE,STEPS


class Refused(Exception):
    pass


def stub_core004():
    m=types.ModuleType("core004")
    def need(ok,code="CHECK_FAILED"):
        if not ok:
            raise Refused(code)
    def canonical(o):
        return json.dumps(o,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    def sha(raw):
        return hashlib.sha256(raw).hexdigest()
    def put(p,data,*,once=False):
        mode="xb" if once else "wb"
        with open(p,mode) as f:
            f.write(canonical(data))
    m.__dict__.update(
        ROUTES={"candidate":("model-a","high",1),"environment":("model-b","medium",2),
                "reviewer":("model-c","high",1),"seed":("model-d","high",1)},
        PROXY=Path("/nonexistent/proxy"),PROXY_PIN="0"*64,ARK="ark.invalid",PACKY="packy.invalid",
        BATCH="test",PYTHON=Path(sys.executable),Refused=Refused,need=need,sha=sha,canonical=canonical,
        pin=lambda o:sha(canonical(o)),parse=json.loads,put=put,
        is_pin=lambda s:isinstance(s,str) and len(s)==64,clean=lambda home:{},
        filepin=lambda p:"0"*64,read=lambda p:json.loads(Path(p).read_bytes()),safe=lambda p,**k:p)
    return m


def load_broker():
    sys.modules.setdefault("core004",stub_core004())
    spec=importlib.util.spec_from_file_location("broker004_under_test",ROOT/"transport"/"broker004.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeGate:
    def __init__(self,root):
        self.root=Path(root)
        self.stops=0

    def stopped(self):
        return self.stops>0

    def stop(self):
        self.stops+=1

    def _open(self):
        pass


class Classification(unittest.TestCase):
    def test_fields(self):
        cases=[(ssl.SSLCertVerificationError(1,"verify"),"SSLCertVerificationError","certificate"),
               (socket.gaierror(socket.EAI_AGAIN,"again"),"gaierror","dns_temporary"),
               (OSError(errno.EIO,"io"),"OSError","unclassified"),
               (TimeoutError(),"TimeoutError","timeout")]
        for exc,name,reason in cases:
            with self.subTest(exc=exc):
                data=fields(exc)
                self.assertEqual((data["exception"],data["reason"]),(name,reason))
                self.assertLessEqual(set(data),set(STEPS))
        self.assertEqual(fields(socket.gaierror(socket.EAI_AGAIN,"x"))["system_code"],"EAI_AGAIN")
        self.assertEqual(fields(OSError(errno.EIO,"x"))["system_code"],"EIO")

    def test_any_preparation_failure_is_eligible(self):
        for stage,reason in [("tls_handshake","certificate"),("dns","dns_temporary"),("tcp","unclassified"),
                             ("route_capacity","deadline"),("host_capacity","timeout"),
                             ("proxy_spawn","policy_rejected"),("tls_context","tls_policy")]:
            with self.subTest(stage=stage,reason=reason):
                self.assertTrue(eligible(stage,reason))

    def test_not_eligible(self):
        for stage,reason in [("route_capacity","stopped"),("policy","policy_rejected"),
                             ("intent_check","timeout"),("storage","resources"),
                             ("tls_write","timeout"),("http_body","connection_reset"),("wait_go","timeout")]:
            with self.subTest(stage=stage,reason=reason):
                self.assertFalse(eligible(stage,reason))


class BrokerFailure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod=load_broker()

    def setUp(self):
        self.dir=tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.gate=FakeGate(self.dir.name)
        self.broker=self.mod.Broker(self.gate,{},lambda case,route:None)
        self.ours,self.peer=socket.socketpair()
        self.peer.settimeout(2)

    def tearDown(self):
        self.ours.close()
        self.peer.close()
        self.dir.cleanup()

    def trigger(self,stage,exc,*,trial=1,ready=False,go=False,key=True):
        k=("004","a"*64,trial) if key else None
        with contextlib.redirect_stdout(io.StringIO()):
            self.broker.failure(self.ours,"004","candidate",k,stage,exc,0,ready,go)

    def not_sent(self):
        self.assertEqual(self.mod.recv(self.peer,8),b"NOT_SENT")
        return json.loads(self.mod.recv(self.peer,4096))

    def assert_others_unaffected(self):
        self.assertFalse(self.broker.shared.is_set())
        self.assertEqual(self.gate.stops,0)

    def test_queue_timeout_is_retryable(self):
        self.trigger("route_capacity",Refused("TIMEOUT"))
        rec=self.not_sent()
        self.assertEqual((rec["reason"],rec["delivery"],rec["retryable"]),("deadline","before_ready",True))
        self.assertNotIn("004",self.broker.closed)
        self.assert_others_unaffected()

    def test_unclassified_errno_is_retryable(self):
        self.assertIn("unclassified",SEVERE)
        self.trigger("tcp",OSError(errno.EIO,"io"))
        rec=self.not_sent()
        self.assertEqual((rec["reason"],rec["retryable"]),("unclassified",True))
        self.assertNotIn("004",self.broker.closed)
        self.assert_others_unaffected()

    def test_severe_after_last_attempt_closes_only_this_case(self):
        self.trigger("tls_handshake",ssl.SSLCertVerificationError(1,"verify"),trial=4)
        rec=self.not_sent()
        self.assertEqual((rec["reason"],rec["retryable"]),("certificate",False))
        self.assertIn("004",self.broker.closed)
        self.assert_others_unaffected()

    def test_after_go_closes_only_this_case(self):
        self.trigger("http_body",ConnectionResetError(errno.ECONNRESET,"reset"),ready=True,go=True)
        self.peer.setblocking(False)
        with self.assertRaises(BlockingIOError):
            self.peer.recv(1)
        self.assertIn("004",self.broker.lost)
        self.assertIn("004",self.broker.closed)
        self.assert_others_unaffected()

    def test_integrity_stage_still_stops_all(self):
        self.trigger("policy",Refused("POLICY"))
        rec=self.not_sent()
        self.assertFalse(rec["retryable"])
        self.assertTrue(self.broker.shared.is_set())
        self.assertEqual(self.gate.stops,1)

    def test_unbound_request_for_a_closed_case(self):
        self.broker.closed.add("004")
        self.trigger("intent_check",Refused("CLOSED"),key=False)
        self.assertIn("004",self.broker.closed)
        self.assert_others_unaffected()
        self.assertEqual(len(list(Path(self.dir.name).glob("unbound-*.json"))),1)

    def test_unbound_unverified_request_still_stops_all(self):
        self.trigger("intent_check",Refused("INTENT"),key=False)
        self.assertTrue(self.broker.shared.is_set())


if __name__=="__main__":
    unittest.main()
