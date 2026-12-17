"""The new version is bound consistently in LOCK.json and MCP.json."""
import unittest

from _support import ROOT

from courtkit.util import canonical,digest,read
from benchmark32 import PROTOCOL,COST_MODE
from benchmark32.mcp_server import CONTRACT
from benchmark32.realtime import POLICY


class Release(unittest.TestCase):
    def test_lock_binds_timing_and_protocol(self):
        lock=read(ROOT/"LOCK.json")
        # The same checks as the first lines of config.verify_lock.
        self.assertEqual(lock["timing"],POLICY)
        self.assertEqual(lock["cost_mode"],COST_MODE)
        self.assertEqual(lock["protocol"],PROTOCOL)
        self.assertEqual(lock["release"],"DC32-"+digest({k:v for k,v in lock.items() if k!="release"})[:16])
        self.assertNotEqual(lock["release"],"DC32-6152670c512112d4")
        self.assertEqual((ROOT/"LOCK.json").read_text(),canonical(lock)+"\n")

    def test_mcp_json_is_the_contract(self):
        self.assertEqual((ROOT/"MCP.json").read_text(),canonical(CONTRACT)+"\n")


if __name__=="__main__":
    unittest.main()
