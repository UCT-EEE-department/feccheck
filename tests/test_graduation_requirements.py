"""Outstanding requirements for graduation: GAs, complementary studies, vac work (made-up data only)."""
import json, os, re, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, ".."))
sys.path.insert(0, os.path.join(here, "..", ".agents", "skills", "staffadvisor", "scripts"))
import advise_student as a


def gr_for(fixture, sid):
    crs = open(os.path.join(here, "fixtures", fixture)).read()
    for b in re.split(r'\n(?=")', crs):
        if sid in b.split("\n")[0]:
            r = json.loads(a.run_browser_audit(b))
            return r["audit"]["certification"]["graduation_requirements"]
    raise AssertionError(sid)


# Finalist with everything passed
g = gr_for("synthetic_finalists.csv", "FINALA001")
assert g["all_met"] and not g["ga_outstanding"] and len(g["graduate_attributes"]) == 11, g["summary"]

# Absent for EEE4022S: the project GAs are not done
g = gr_for("synthetic_absent_project.csv", "ABSENT003")
assert g["ga_outstanding"] == ["GA1", "GA4", "GA5", "GA6", "GA8", "GA9"], g["ga_outstanding"]   # EEE3096S passed after 2024
ga1 = next(i for i in g["items"] if i["id"] == "GA1")
assert ga1["detail"] == "Needs EEE4022S" and ga1["status"] == "outstanding"
assert any(i["id"] == "EEE4022S" and i["status"] == "outstanding" for i in g["items"])

# GA rules directly
P = {"EEE4022S", "EEE3099S", "EEE4113F", "EEE4125C", "MEC4063C", "EEE4119F"}
st = {x["id"]: x["status"] for x in a.ga_status(P, set(), set(), 560)}
assert all(v == "met" for v in st.values()), st          # MEC4063C counts for EEE4124C
st = {x["id"]: x for x in a.ga_status({"EEE3096S"}, {"EEE4113F"}, {"EEE3099S"}, 576, pass_years={"EEE3096S": 2024})}
assert st["GA5"]["status"] == "met"                       # EEE3096S passed while it was the GA5 course
assert st["GA3"]["status"] == "planned"                   # EEE4113F registered, EEE3099S planned
assert a.ga_status({"EEE3096S"}, set(), set(), 576, pass_years={"EEE3096S": 2025})[4]["status"] == "outstanding"
assert a.ga_status(set(), {"EEE3096S"}, set(), 576)[4]["status"] == "outstanding"   # registered now: too late

# Second-year student (2025 start, 560 cr): complementary studies and vac work outstanding,
# no ASL1200S/CON2026S (core only on the 576-credit curricula)
Y1 = ["CSC1015F", "EEE1008F", "MAM1020F", "PHY1012F", "CSC1016S", "EEE1009S", "MAM1021S", "PHY1013S"]
courses = [{"course": c, "yt": 2025, "perc": "60", "symbol": "3"} for c in Y1 + ["EEE1000X"]]
courses += [{"course": c, "yt": 2026, "perc": "", "symbol": ""} for c in ["EEE2045F", "AXL1100S"]]
r = json.loads(a.run_student_planner_audit(json.dumps({
    "program": "EB011", "first_eee_reg": 2025, "current_year": 2026, "gpa": 60,
    "courses": courses, "propose_courses": ["EEE3099S"]})))
g = r["audit"]["certification"]["graduation_requirements"]
ids = {i["id"]: i["status"] for i in g["items"]}
assert ids["EEE1000X"] == "met" and ids["EEE3000X"] == "outstanding", ids
assert ids["COMPSTUD"] == "registered", ids
assert "ASL1200S" not in ids and "CON2026S" not in ids, ids
assert "graduate attributes (11)" in g["summary"] and "vacation work (1)" in g["summary"], g["summary"]
print("OK graduation requirements")

# Electrical and ECE rules (from the 2026 ECSA reports; made-up passes)
r9 = a.GA_RULES_BY_PROGRAMME["EB009"]
st = {x["id"]: x["status"] for x in a.ga_status({"EEE4121F", "EEE3098S", "EEE4113F", "EEE3100S"}, set(), set(), 576, r9, {"EEE3100S": 2023})}
assert st["GA2"] == st["GA3"] == st["GA5"] == "met" and st["GA1"] == "outstanding", st
r22 = a.GA_RULES_BY_PROGRAMME["EB022"]
st = {x["id"]: x["status"] for x in a.ga_status({"EEE4120F", "EEE3097S", "EEE4113F", "EEE3096S"}, set(), set(), 576, r22, {"EEE3096S": 2024})}
assert st["GA2"] == st["GA3"] == st["GA5"] == "met", st
assert a.GA_RULES_MECHATRONICS["GA3"][0] == {"all": [["EEE3099S"], ["EEE4113F"]]}
assert a.ga_status({"EEE3100S"}, set(), set(), 576, r9, {"EEE3100S": 2025})[4]["status"] == "outstanding"   # passed after the change
# GA3 through EEE3088F only if passed by 2023 (procedural design moved to the design courses in 2024)
st = {x["id"]: x["status"] for x in a.ga_status({"EEE3088F", "EEE4113F"}, set(), set(), 576, None, {"EEE3088F": 2023, "EEE4113F": 2025})}
assert st["GA3"] == "met", st
st = {x["id"]: x for x in a.ga_status({"EEE3088F", "EEE4113F"}, set(), set(), 576, None, {"EEE3088F": 2024, "EEE4113F": 2025})}
assert st["GA3"]["status"] == "outstanding" and st["GA3"]["needs"] == ["EEE3099S"], st["GA3"]
# 3088F passed by 2023 and 4113F registered this year: met once 4113F passes
st = {x["id"]: x["status"] for x in a.ga_status({"EEE3088F"}, {"EEE4113F"}, set(), 576, None, {"EEE3088F": 2022})}
assert st["GA3"] == "registered", st
print("OK EB009/EB022 and year limits")

# GIP (grade in progress) is not complete and not failed
r = json.loads(a.run_student_planner_audit(json.dumps({
    "program": "EB011", "first_eee_reg": 2025, "current_year": 2026, "gpa": 60,
    "courses": [{"course": c, "yt": 2025, "perc": "60", "symbol": "3"} for c in Y1]
             + [{"course": "EEE2045F", "yt": 2026, "perc": "GIP", "symbol": "GIP"}]})))
row = next(c for c in r["audit"]["current_year_courses"] if c["course"] == "EEE2045F")
assert row["status"] == "Registered (In Progress, GIP)", row
assert "EEE2045F" not in r["audit"]["standing"]["failed_current_year"]
print("OK GIP")

# Result symbols (UCT "Explanation of Codes and Symbols Used"): SF, AB, DPR, INC and UF SM are
# fails; FS, DE, OS, OSS, GIP, LOA, ATT and EXC are not current-year fails.
rows = [("EEE2045F", "47", "SF"), ("EEE2046F", "AB", "AB"), ("MAM2083F", "DPR", "DPR"),
        ("MEC1003F", "INC", "INC"), ("MEC1009F", "30", "UF SM"), ("EEE2044S", "46S", "FS"),
        ("EEE2047S", "DE", "DE"), ("EEE2048S", "OS", "OS"), ("MAM2084S", "ATT", "ATT"), ("PHY2010S", "EXC", "EXC")]
r = json.loads(a.run_student_planner_audit(json.dumps({
    "program": "EB011", "first_eee_reg": 2025, "current_year": 2026, "gpa": 60,
    "courses": [{"course": c, "yt": 2025, "perc": "60", "symbol": "3"} for c in Y1]
             + [{"course": c, "yt": 2026, "perc": p, "symbol": s} for c, p, s in rows]})))
failed = set(r["audit"]["standing"]["failed_current_year"])
assert failed == {"EEE2045F", "EEE2046F", "MAM2083F", "MEC1003F", "MEC1009F"}, failed
lab = {c["course"]: c["status"] for c in r["audit"]["current_year_courses"]}
assert lab["MAM2084S"] == "Attended (no credit)" and lab["PHY2010S"] == "Credit excluded (EXC)", lab
assert lab["EEE2044S"].startswith("Pending") and lab["EEE2045F"] == "Failed", lab
print("OK result symbols")
