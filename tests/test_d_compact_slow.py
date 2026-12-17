"""D: the offline compact-slow fault makes a native summary slow at the isolated upstream."""
import sys
import unittest
from unittest import mock

import _support  # noqa: F401  (adds the repository to sys.path)

from benchmark32 import lab,local_http
from benchmark32.models import TEST_MODELS
from benchmark32.native_context import COMPACT_REQUEST


def summary_request(tools=()):
    return dict(model=next(iter(TEST_MODELS.values())),stream=False,store=False,parallel_tool_calls=False,
                max_output_tokens=1000,tool_choice="auto",reasoning=dict(effort="high"),tools=list(tools),
                input=[dict(type="message",role="user",content=[dict(type="input_text",text=COMPACT_REQUEST)])])


class CompactSlow(unittest.TestCase):
    def test_registered_fault(self):
        self.assertIn("compact-slow",lab.FAULTS)
        self.assertGreater(lab.COMPACT_SLOW,60)

    def test_lab_service_wiring(self):
        self.assertEqual(lab.Lab("compact-slow").service(None,0).compact_delay,lab.COMPACT_SLOW)
        self.assertEqual(lab.Lab("rt-advance").service(None,0).compact_delay,0)

    def test_summary_request_is_delayed(self):
        service=lab.Lab("compact-slow").service(None,0)
        slept=[]
        with mock.patch.object(local_http.time,"sleep",slept.append):
            status,payload=service.native("0"*64,b"{}",summary_request())
        self.assertEqual(status,200)
        self.assertEqual(slept,[lab.COMPACT_SLOW])
        # The reply is still a complete summary.
        self.assertIn(b'"status":"completed"',payload)

    def test_no_delay_without_the_fault(self):
        service=lab.Lab(None).service(None,0)
        slept=[]
        with mock.patch.object(local_http.time,"sleep",slept.append):
            status,_=service.native("1"*64,b"{}",summary_request())
        self.assertEqual((status,slept),(200,[]))

    def test_offline_compaction_threshold_override(self):
        from benchmark32.client_configuration import make
        from courtkit.util import IntegrityError
        if sys.platform not in ("darwin","linux"):
            self.skipTest("client configuration is defined for macOS and Linux")
        doc=make(sys.executable,compact=20000)
        self.assertEqual((doc["GPT"]["compact_tokens"],doc["Seed"]["compact_tokens"]),(20000,20000))
        self.assertEqual(make(sys.executable)["GPT"]["compact_tokens"],720000)
        with self.assertRaises(IntegrityError):
            make(sys.executable,proxy=sys.executable,compact=20000,dedicated=sys.platform=="darwin")


if __name__=="__main__":
    unittest.main()
