"""One frozen item, one owner. No model-dependent scoring rules."""
from __future__ import annotations

from courtkit.snapshot import item_key, item_max
from courtkit.util import digest, file_sha, read, require
from . import BASE, CASES, EARLY, FIXED, HISTORY, LIVE, LOCAL

MIXED = "court32.heterogeneous-items.v3"
AUX = frozenset("021 023 027 028 031 033 034 036 043 045 046 047 048 049 063".split())
APPROVED_METHOD = AUX.intersection(CASES)
# The approved edition changes the scoring contract, never external data-transfer authority.
REVIEW = AUX | {"003","029"}
APPROVED_RULES = {
    "003":"80c7d2de9bfcf4d835e65ee6aca14f156986a3b9807255ab050c238a7fbeaae7",
    "021":"e0f8b8141e207b3cecd1d77214c5d97221f6c684cbf8fd70fd4c51b8329513e2",
    "023":"67d082d0c5ab193c618db777668504436b1f9472cf72e4275ffd999c68346c63",
    "027":"8811ce2ee9d95e78e638d2ad6671a13fa5433a5ebcf37b80a44fdbab9ab5467a",
    "028":"a191490941809aa70db2c40753c2c34be4c618a4c50bd596931c20c426697f81",
    "029":"c3c63dc679dc396e71691d3b01dd49b81946d9fb52e9e3d7714aed4f49d92ac4",
    "033":"2a6b4153f4050ddc6ccbc2b12ecd39366c20f2d5c63e6c44e83b185600a618e8",
    "034":"0b1752576bfa5459111e891692f6c5802ff14d20cce61852808059b7e301cf14",
    "036":"42c52950ff3366abe11b702a4cd3a5ba9317f3ee15a5661ee0fe48aea4cdb574",
    "045":"0eac2801920c548775feb5f6233709f2e44809c44d6d3ac96c4cf2251468adee",
    "046":"96d4e8a36e7fff16c46f485d9de230b9ecde51dc4d31b43111273c59a1a30f64",
    "047":"89f438bf4b65fb92284bf8caa715bffc87edac600bbf6cd146e61b4c494456b1",
    "048":"027161a4612902c6f0995d8376f7d1a61c169d004b55cf5135c83cd378bdb740",
    "049":"a3e3b12097469afef6287382c290fbdc519ca627c39400625eb0c1283b0f9a25",
}
EXPECTED = dict(zip(BASE, [
    (21,23),(52,12),(43,17),(43,17),(25,10),(24,10),(9,18),(9,17),(10,22),(13,24),(13,12),
    (10,3),(9,15),(9,5),(9,5),(9,5),(18,14),(11,21),(9,8),(11,12),(7,9),(7,8),(7,10),
    (4,5),(4,5),(4,1),(6,1),(7,1),(6,1),(1,8),(6,1),(6,1)],strict=True))
EXPECTED.update({"031":(8,4),"043":(9,17),"063":(2,9)})


def rows(rubric):
    return next(rubric[k] for k in ("criteria","points","items") if k in rubric)


def freeze(c, root, folder):
    path = folder/"rubric/rubric.json"
    rubric = read(path)
    frozen = file_sha(path)
    raw = rows(rubric)
    ids = [item_key(x) for x in raw]
    require(c in CASES and len(set(ids))==len(raw) and all(ids), "unknown or duplicate criterion")
    if c in EARLY:
        partition = read(root/"partition.json")
        require(partition["case_id"]==c and partition["source_rubric_sha256"]==frozen and
                partition["additional_percentage_penalty"] is False, "early partition mismatch")
        script, model = partition["script_ids"], partition["model_ids"]
        if c=="003":
            approved={item_key(i):i["scoring"] for i in raw}
            require(approved["T05"]=="script" and approved["T17"]=="model","003 rubric drift")
            approved.update(T05="model",T17="script")
            require(partition["protocol"]=="003.method.v3" and partition["mapping_sha256"]==digest(approved)
                    and script==[k for k in ids if approved[k]=="script"]
                    and model==[k for k in ids if approved[k]=="model"],"003 owner drift")
    else:
        script = [i["id"] for i in raw if i["method"]=="script"]
        model = [i["id"] for i in raw if i["method"]=="dual_model"]
        require("O01" in script and all(i["method"] in ("script","dual_model") for i in raw),
                "missing outcome or owner")
    require((len(script),len(model))==EXPECTED[c] and sorted(script+model)==sorted(ids)
            and not set(script)&set(model), "not an exclusive complete partition "+c)
    require(all(type(item_max(x)) is int and item_max(x)==2 for x in raw), "anchor weight changed")
    require(not rubric.get("penalty_policy",{}).get("primary_model_penalties"),"unregistered deduction")
    if c in EARLY:
        require(rubric.get("maximum_points",rubric.get("max_points"))==len(ids)*2,"early maximum changed")
    owner = {k:"script" if k in script else "model" for k in ids}
    maximum = {item_key(x):item_max(x) for x in raw}
    if c=="029":
        import ast
        from pathlib import Path
        def pure(path):
            nodes=ast.parse(path.read_text(encoding="utf8")).body
            func,=[x for x in nodes if isinstance(x,ast.FunctionDef) and x.name=="_total"]
            return ast.dump(func)
        require(pure(root/"scoring/formal.py")==pure(Path(__file__).with_name("total029.py")),
                "029 combined function differs")
    result = dict(protocol=MIXED,case=c,rubric_sha256=frozen,owner=owner,maximum=maximum,
                  raw_possible=sum(maximum.values()),annotation_outcome_weight=rubric.get("outcome_weight"),
                  prior_scope="auxiliary" if c in AUX else "partitioned" if c in EARLY+FIXED+("025",)
                  else "combined_rubric",review_required=c in REVIEW and c not in APPROVED_RULES)
    if c=="029":
        result.update(penalty_policy=rubric["penalty_policy"],formula="formal._total/combined_rubric")
    if c=="003":
        result.update(formula="003.method.v3",severe="separate_no_extra_penalty")
    return result | {"sha256":digest(result)}


def validate(contract, objective, subjective, excluded, failure=False):
    require(digest({k:v for k,v in contract.items() if k!="sha256"})==contract["sha256"],
            "corrupt scoring contract")
    ids = []
    require(not (failure and excluded),"lawyer failure cannot erase applicable items")
    for owner,group in (("script",objective),("model",subjective)):
        for row in group:
            k = item_key(row)
            require(contract["owner"].get(k)==owner and item_max(row)==contract["maximum"][k],
                    "item owner or maximum changed")
            if owner=="script":
                score = row.get("score")
                require((row["status"]=="scored" and type(score) is int and 0<=score<=item_max(row)) or
                        (row["status"] in ("pending","objective_pending") and score is None),
                        "bad objective row")
            ids.append(k)
    require(sorted(ids+list(excluded))==sorted(contract["owner"]), "overlap or missing grading item")
    return sum(contract["maximum"][i] for i in ids)


def merge(snapshot, review):
    """No averaging of percentages or diagnostic proxies. Retain every unknown."""
    contract = snapshot["contract"]
    objective = snapshot["objective"]
    applicable = validate(contract,objective,snapshot["subjective"],snapshot["excluded"],snapshot["failure"])
    require(review["snapshot"]==digest(snapshot) and review["grader"] in snapshot["binding"].get("reviewers",("GPT","Seed"))
            and review["kind"]==snapshot["binding"]["kind"] in (LIVE,LOCAL), "grade from different trial")
    keys = {item_key(i) for i in snapshot["subjective"]}
    require(set(review["items"])==keys and all(k==v["id"] and type(v["score"]) is int and
            0<=v["score"]<=contract["maximum"][k] and v["evidence"] and v["reason"].strip()
            for k,v in review["items"].items()), "missing, unsupported or duplicate subjective rating")
    pending = sorted(x["id"] for x in objective if x["status"]!="scored")
    objective_points = sum(r["score"] for r in objective if r["status"]=="scored")
    subjective_points = sum(r["score"] for r in review["items"].values())
    credit = objective_points+subjective_points
    require(0<=credit<=applicable and applicable>0, "invalid grade bounds")
    require(not (snapshot["binding"]["kind"]==LOCAL and not snapshot["failure"] and
                 "O01" in contract["owner"] and "O01" not in pending), "fixture outcome credit")
    if contract["case"]=="029":
        from .total029 import _total
        # The method is the original combined_rubric. No primary penalty is permitted in this edition.
        result=_total(dict(objective=objective,na=snapshot["excluded"],rubric={"penalty_policy":
                      contract["penalty_policy"]}),dict(items=[dict(row,max_points=contract["maximum"][k])
                      for k,row in review["items"].items()],severe_errors=review["severe_errors"]),"combined_rubric")
        require(result["possible"]==applicable and result["penalty_points"]==0 and
                result["points"]==(None if pending else credit) and
                result["percent"]==(None if pending else round(100*credit/applicable,6)),"029 merge drift")
    return dict(protocol=MIXED,kind=review["kind"],run=snapshot["binding"]["run"],grader=review["grader"],
                case=contract["case"],snapshot=digest(snapshot),review=digest(review),
                source=snapshot["binding"]["events"],rubric=contract["rubric_sha256"],script=digest(objective),
                objective_known=objective_points,subjective=subjective_points,possible=applicable,
                raw_possible=contract["raw_possible"],pending=pending,excluded=snapshot["excluded"],
                points=None if pending else credit, percent=None if pending else round(100*credit/applicable,6),
                status="objective_pending" if pending else "scored",trial_status=snapshot["binding"]["status"],
                formal=review["kind"]==LIVE and not pending)
