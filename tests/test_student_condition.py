"""Student planner: FEC condition and Department guideline (made-up student, zero PII)."""
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, ".."))
sys.path.insert(0, os.path.join(here, "..", ".agents", "skills", "staffadvisor", "scripts"))
import advise_student as a

Y1 = ["CSC1015F", "EEE1008F", "MAM1020F", "PHY1012F", "CSC1016S", "EEE1009S", "MAM1021S", "PHY1013S"]
courses = [{"course": c, "yt": 2025, "perc": "PA", "symbol": "PA"} for c in Y1]
courses += [{"course": c, "yt": 2026, "perc": "PA", "symbol": "PA"} for c in ["EEE2045F", "EEE2046F", "MAM2083F", "MEC1003F", "MEC1009F", "EEE2044S"]]
courses += [{"course": c, "yt": 2026, "perc": "UF", "symbol": "F"} for c in ["EEE2047S", "EEE2048S", "MAM2084S", "PHY2010S"]]


def run(cond, prop):
    return json.loads(a.run_student_planner_audit(json.dumps({
        "program": "EB011", "first_eee_reg": 2025, "current_year": 2026, "gpa": 60,
        "courses": courses, "propose_courses": prop, "condition": cond})))


r = run({"code": "FECR", "must_pass": ["MAM2084S"]}, ["EEE3088F", "EEE3091F", "EEE3092F", "EEE4113F", "EEE2047S", "PHY2010S", "EEE4022F"])
cc = r["condition_check"]
txt = " ".join(m["text"] for m in cc["messages"])
assert cc["has_condition"] and cc["target"] == 112, cc
assert "EEE4022F is allowed only by special permission" in txt
assert "names MAM2084S" in txt and "64 allowed in a semester" in txt
assert "Lowest curriculum year first" in txt
sp = cc["suggested_plan"]
assert "MAM2084S" in sp["S2"] and "EEE4022F" not in sp["S1"] + sp["S2"]
assert sp["s1_credits"] <= 64 and sp["s2_credits"] <= 64 and sp["credits"] <= 128
assert any("EEE4022F" in w for chk in r["audit"]["proposal_validation"]["course_checks"] for w in chk["warnings"])

# Condition credits from the letter, met by the suggested plan
r2 = run({"code": "FECR", "min_credits": "80"}, sp["S1"] + sp["S2"])
t2 = " ".join(m["text"] for m in r2["condition_check"]["messages"])
assert sp["credits"] == 104 and "you can fail at most 24 credits" in t2, (sp["credits"], t2)

# Earlier FEC default makes the shortfall RENN (strike), no condition: guideline only
r3 = run({"earlier_defaults": 1}, [])
assert r3["audit"]["standing"]["fec_decision_pc"] == "RENN"
assert not r3["condition_check"]["has_condition"] and r3["condition_check"]["summary"] == ""
assert run({}, [])["audit"]["standing"]["fec_decision_pc"] == "FECR"
print("student condition OK")

# --- N+1 pace (Robyn, 10 Dec 2026): the guideline limits never rise; a short pace is flagged ---
l = a.np1_limits(140, 1, 2)
assert l["max_year"] == 128 and l["max_sem"] == 64 and not l["raised"] and l["out_of_reach"] and l["pace"] == 140
l = a.np1_limits(200, 3, 4)
assert l["max_year"] == 128 and l["max_sem"] == 64 and not l["out_of_reach"]
l = a.np1_limits(140, 1, 2, *a.guide_limits(True))
assert l["max_year"] == 120 and l["max_sem"] == 60 and l["out_of_reach"]
# ASPECT first-year student: plenty of time, guideline limits stand
asp = json.loads(a.run_student_planner_audit(json.dumps({
    "program": "EB811", "first_eee_reg": 2026, "current_year": 2026, "gpa": 60,
    "courses": [{"course": c, "yt": 2026, "perc": "PA", "symbol": "PA"} for c in ["MAM1023F", "MAM1024S", "PHY1014F", "PHY1015S", "EEE1009S"]]
             + [{"course": "EEE1008F", "yt": 2026, "perc": "UF", "symbol": "F"}],
    "propose_courses": [], "condition": {}})))
cc = asp["condition_check"]
assert cc["max_year"] == 120 and cc["np1"]["limit"] == "N+1" and cc["np1"]["years"] == 5, cc["np1"]
print("N+1 limits OK")
