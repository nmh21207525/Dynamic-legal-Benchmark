"""Only presentation whitespace changes for intermediate native checkpoints.

Every save still replaces the full JSON file, with the same key order and
numeric spelling. At a terminal boundary the installed writer is authoritative.
Never serialize a newer in-memory state over an earlier recorded failure.
"""
from __future__ import annotations
import json

from courtkit.util import require


def open_state(native,path):
    class Checkpoint(native):
        compact_on_disk=False

        def save(self):
            if self.d["stage"]=="done":
                super().save()
                self.compact_on_disk=False
                return
            self.path.parent.mkdir(parents=True,exist_ok=True)
            temp=self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.d,ensure_ascii=False,separators=(",",":")),encoding="utf-8")
            temp.replace(self.path)
            self.compact_on_disk=True

        def seal_failure(self):
            # The native failure certificate signs the file bytes, not just
            # the state object. It must use the last, final representation.
            super().save()
            self.compact_on_disk=False

        def seal_native_format(self):
            if self.compact_on_disk:
                require(self.path.is_file(),"missing checkpoint")
                # Reload the saved edition. Pending decisions after a failed step
                # must never enter the signed terminal as a side effect of sealing.
                frozen=native(self.path)
                frozen.save()
                self.compact_on_disk=False
    return Checkpoint(path)
