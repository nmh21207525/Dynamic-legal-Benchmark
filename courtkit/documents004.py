"""Counsel document references in the 004 offline revision.

A request may name unavailable material. A citation must resolve against the
court's current disclosure, not the author's entire catalogue. No legal or
substantive conclusion is made by this validator.
"""
import re
import unicodedata
from collections import Counter

from .util import require, sha

VERSION = "a17.004.disclosed-citations.3"
# A short ID, the registered spelling, and a linked fact are distinct references.
# See the original English identifiers. Do not use \b adjacent to Chinese.
TOKEN = re.compile(r"(?<![A-Za-z0-9_])[dD][0-9]+(?:_[0-9A-Za-z_]+)?(?:-[0-9][0-9A-Za-z_]*)*(?![A-Za-z0-9_])")
REQUESTS = {"request_discovery", "hire_investigator", "search_law", "read_document", "list_files"}
MESSAGE = "引用的文件或事实编号不在本阶段可引用清单。请核对已披露文件的完整编号、短号及所属事实。"


def normalized(value):
    text = unicodedata.normalize("NFKC", value)
    # Invisible formatting characters cannot split an identifier into two pieces.
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def tokens(value):
    return set(TOKEN.findall(normalized(value)))


def asserted(action):
    """Extract explicit document IDs, including the separate references array."""
    name = action["action"]
    fields = list(action.get("references") or [])
    if name not in REQUESTS or name == "list_files":
        fields.extend(action.get(k) or "" for k in ("text", "query"))
    # In particular file_motion and request_instruction consume target as part
    # of the submission. A saved filename is a destination, not a citation.
    if name not in REQUESTS and name != "write_artifact":
        fields.append(action.get("target") or "")
    fields.append(action.get("purpose") or "")
    fields.extend(action.get("detail_keys") or [])
    fields.extend(action.get("detail_values") or [])
    for item in action.get("details") or []:
        fields.extend((item.get("key") or "", item.get("value") or ""))
    return {t for s in fields for t in tokens(s)}


def directory(engine):
    stage = engine.state.d["stage"]
    native = engine.world
    disclosed = set(engine.state.d["disclosed"])
    actual = {d["doc_id"] for d in engine.docs_visible()}
    require(actual == disclosed.intersection(native.docs), "004 court and role disagree about disclosure")
    config = getattr(engine, "_a17_stages", ())
    require(stage in config, "004 unknown citation stage")
    later = config.index(stage) >= config.index("between_rounds")
    eligible = {}
    for doc in sorted(actual):
        row = native.docs[doc]
        require(row["doc_id"] == doc and row["sha256"] == sha(row["text"].encode("utf-8")),
                "004 source identifier or content changed")
        require(row["available_from"] in {"pretrial", "between_rounds"}, "unknown 004 release condition")
        if row["available_from"] == "between_rounds" and not later:
            continue
        facts = {r["fact_id"] for r in native.doc_facts(doc)}
        require(facts == set(row["doc_fact_ids"]), "004 fact-to-document linkage changed")
        eligible[doc] = facts
    return eligible


def aliases(eligible):
    values = {}
    counts = Counter(k.split("_", 1)[0] for k in eligible)
    for doc, facts in eligible.items():
        short = doc.split("_", 1)[0]
        values[doc.casefold()] = doc
        if counts[short] == 1:
            values[short.casefold()] = doc
        for fact in facts:
            require(fact.startswith(short + "-") and fact.casefold() not in values, "ambiguous fact")
            values[fact.casefold()] = doc
    return values


def validate_shape(action, native):
    refs = action.get("references", [])
    if (not isinstance(refs, list) or any(not isinstance(r, str) or not r.strip() for r in refs) or
            not isinstance(action.get("text", ""), str)):
        raise native.RejectedAction("invalid_reference_type", "正文使用字符串，references 使用非空字符串组成的数组，无引用时填 []。")
    if any(action.get(k) is not None and not isinstance(action[k], str) for k in ("target", "query", "purpose", "objection_id")):
        raise native.RejectedAction("invalid_reference_type", "target、query、purpose 和 objection_id 只接受字符串或 null。")
    raw = action.get("details", [])
    if raw is not None and (not isinstance(raw, list) or any(
            not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("key", "value"))
            for item in raw)):
        raise native.RejectedAction("invalid_reference_details", "明细的键和值均须为字符串。")
    keys = action.get("detail_keys", [])
    vals = action.get("detail_values", [])
    if (not isinstance(keys, list) or not isinstance(vals, list) or len(keys) != len(vals)
            or not all(isinstance(x, str) for x in keys + vals)):
        raise native.RejectedAction("invalid_reference_details", "detail_keys 与 detail_values 须为等长的字符串数组。")


def check(action, engine, native):
    name = action["action"]
    validate_shape(action, native)
    if name == "write_artifact":
        # Let the original handler give the existing filename or length error first.
        target = (action.get("target") or "memo.md").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", target) or len(action.get("text","")) < (
                120 if target.endswith(".csv") else 300):
            return
    ids = asserted(action)
    # The mixed references field also accepts legal names and section numbers.
    # A document ID supplied as an identifier must occupy one complete entry.
    for value in action.get("references", []):
        key = normalized(value).strip()
        if re.match(r"[dD][0-9]", key):
            ids.add(key)
    if ids or name == "offer_exhibit":
        valid = aliases(directory(engine))
        if any(t.casefold() not in valid for t in ids):
            reason = "artifact_cites_unavailable_docs" if name == "write_artifact" else "unavailable_doc_reference"
            raise native.RejectedAction(reason, MESSAGE)
        if name == "offer_exhibit":
            # The original handler takes the first matching prefix from free text.
            # Never let an invalid, hidden or mismatched prefix supply the target.
            target = action.get("target") or action.get("text", "")
            ids = tokens(target)
            first = re.search(r"D[0-9]{2}", target.upper())
            if not first or first[0].casefold() not in valid or not any(
                    t[:3].casefold() == first[0].casefold() and t.casefold() in valid for t in ids):
                raise native.RejectedAction("unavailable_doc_reference", MESSAGE)


STATEMENTS = frozenset({"question","testimony","closing","closing_rebuttal","prosecution_statement",
                        "opening","evidence"})


def statement(row):
    return row.get("kind") in STATEMENTS and row.get("actor") not in {
        None,"R_DEFENSE","R_JUDGE","trusted_orchestrator"}


def public_statement(row):
    return bool(row and statement(row) and "R_DEFENSE" in row.get("audience",()))


def ensure_event(engine, native, value, fallback):
    # Resolve an omitted target exactly as the original engine would do.
    # An explicit unknown target must not be silently replaced by the fallback.
    if value is None or value == "":
        selected = fallback
    elif isinstance(value,str) and value.isascii() and value.isdecimal():
        selected = engine.event_by_seq(value)
    else:
        selected = None
    if not public_statement(selected):
        raise native.RejectedAction("unavailable_objection_target",
            "目标须为已向本方公开的对方陈述编号。请核对当前窗口或记录中的编号。")


def protect_objections(engine, native):
    """Keep the one-window protocol, including its existing malformed-reply fallback."""
    history = engine.court_events
    def visible_history(limit=40):
        rows = history(limit)
        hidden = {e["seq"] for e in engine.journal.entries if "R_DEFENSE" not in e["audience"]}
        if any(row["id"] in hidden for row in rows):
            rows = [e for e in history(limit+len(hidden)) if e["id"] not in hidden][-limit:]
        return rows
    engine.court_events = visible_history

    ordinary = engine.do_object
    def objection(action):
        ensure_event(engine,native,action.get("target"),engine.last_opponent_statement())
        return ordinary(action)
    engine.do_object = objection

    window = engine.window
    def respond(target):
        # The local worker provides the in-process policy that records the full
        # reply. Do not call it twice and never alter the logged lawyer response.
        decide = engine.window_policy
        if decide is None:
            require(engine.defense is None, "004 offline window policy missing")
            return window(target)
        require(public_statement(target), "private or missing 004 window trigger")
        def vetted(event):
            raw = decide(event)
            if not raw or raw.get("action","pass") == "pass":
                return raw
            try:
                ensure_event(engine,native,raw.get("target_event_id"),event)
                check(dict(action=raw["action"], text=raw.get("reason","")),engine,native)
            except native.RejectedAction as exc:
                # Same fallback as an unparseable native window. Keep a separate
                # private refusal so it cannot be mistaken for voluntary silence.
                engine.emit("action_rejected","trusted_orchestrator",exc.message,audience=["R_DEFENSE"],
                            code=exc.code,window=True,target_seq=event["seq"],native_fallback="pass")
                return {"action":"pass"}
            return raw
        engine.window_policy = vetted
        try:
            return window(target)
        finally:
            engine.window_policy = decide
    engine.window = respond


def install(engine, native):
    """Run after native stage and time checks but before handlers mutate the state."""
    if hasattr(engine, "_a17_stages"):
        return
    engine._a17_stages = tuple(native.STAGES)
    protect_objections(engine, native)
    def protected(handler):
        def apply(action):
            check(action, engine, native)
            return handler(action)
        return apply
    # The native adapter zips detail arrays before it dispatches the handler.
    # Non-iterable or unequal arrays must fail before that conversion.
    ordinary = engine.apply_defense
    def submit(action):
        if not isinstance(action, dict) or not isinstance(action.get("action"), str):
            raise native.RejectedAction("invalid_reference_type", "请按当前动作格式提交。")
        if action.get("detail_keys") or action.get("detail_values"):
            validate_shape(action, native)
        return ordinary(action)
    engine.apply_defense = submit
    for key in sorted({x for actions in native.STAGE_ACTIONS.values() for x in actions}):
        method = "do_" + key
        if hasattr(engine, method):
            setattr(engine, method, protected(getattr(engine, method)))
