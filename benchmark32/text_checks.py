"""Worker-local accelerators for two frozen character range checks. Unknown routines stay native."""
from __future__ import annotations
import inspect
import json
import re
import sys

from courtkit.util import sha

OLD=re.compile(r"[\u2e80-\u303f\u31c0-\u31ef\u3400-\u9fff\uf900-\ufaff\uff01-\uff60\U00020000-\U000323af]")
PANEL=re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")
KNOWN={"9c96279f4f22471304c672c493f3cac41e4b0c4b13b320cd5a383c444ddf7c23":OLD,
       "56d59c04c8e225e26123cee93ee04f3091173306cb3dbe8cf3495b7b865eaf05":OLD,
       "df42ec3cd4a0c7e20de5c5df189d2cf2169fa6700fe8281d7fed034d75fa391f":PANEL}


def make(pattern,source):
    if pattern is OLD:
        def english(v):
            text=json.dumps(v,ensure_ascii=False)
            source.require(not pattern.search(text),"Use English text and punctuation.")
    else:
        def english(value):
            if pattern.search(source.canonical(value)):
                raise ValueError("Callback and generated content must be English.")
    return english


def enable():
    # There is one native interpreter per trial. Replace only imports of the precise
    # registered routine; do not change the installed modules or the global JSON codec.
    modules=[mod for name,mod in tuple(sys.modules.items()) if name.startswith("engine.case") and mod]
    changed=[]
    for module in modules:
        func=vars(module).get("english")
        if not module.__name__.endswith(".primitives") or not inspect.isfunction(func):
            continue
        try:
            signature=sha(inspect.getsource(func).strip().encode())
        except (OSError,TypeError):
            continue
        pattern=KNOWN.get(signature)
        if pattern is None:
            continue
        replacement=make(pattern,module)
        for m in modules:
            if vars(m).get("english") is func:
                m.english=replacement
                changed.append(m.__name__)
    return changed
