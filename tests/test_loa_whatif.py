import json, sys, os
REPO = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO); sys.path.insert(0, os.path.join(REPO, ".agents/skills/staffadvisor/scripts"))
import advise_student as a
# Made-up EB011 student (no real data): 2025 first year all passed, 2026 second year.
hdr = '"DOE,JANE",ABCDEF001,1000001,EB011,/,EB011EEE05, 0,Second Yr,Second Yr,,     1'
y25 = '2025,R,EB011,BSc Eng in Mechatronics,First Year,CONT,EB011EEE05,,,,,132,132,  0,  0,132,132,132,65.00,65.00,65.00'
c25 = [',CSC1015F,65,2-, 18.0, 18.0,CS1,,EEE1008F,66,2-, 12.0, 12.0,EEE A',
       ',MAM1020F,60,3, 18.0, 18.0,Maths 1A,,PHY1012F,62,3, 18.0, 18.0,Phys A',
       ',CSC1016S,65,2-, 18.0, 18.0,CS2,,EEE1009S,66,2-, 12.0, 12.0,EEE B',
       ',MAM1021S,60,3, 18.0, 18.0,Maths 1B,,PHY1013S,62,3, 18.0, 18.0,Phys B']
y26 = '2026,R,EB011,BSc Eng in Mechatronics,Second Yr,,EB011EEE05,,,,,136,  0,  0,  0,268,132,132,65.00,65.00,65.00'
c26 = [',EEE2045F,60,3, 16.0, 16.0,Circuits,,EEE2046F,62,3, 16.0, 16.0,Embedded',
       ',MAM2083F,58,3, 16.0, 16.0,Maths 2A,,MEC1003F,70,1, 8.0, 8.0,Drawing',
       ',MEC1009F,55,3, 24.0, 24.0,Intro Eng Mech,,EEE2044S,40,F, 0.0, 16.0,Analogue',
       ',EEE2047S,45,F, 0.0, 16.0,Signals,,EEE2048S,30,F, 0.0, 8.0,Ethics',
       ',MAM2084S,42,F, 0.0, 16.0,Maths 2B,,PHY2010S,44,F, 0.0, 16.0,Phys 2']
ft = 'Course Counts (Current Programme):,Passed:, 13.00,,,,'
crs = "\n".join([hdr, y25] + c25 + [y26] + c26 + [ft])
S2 = ["EEE2044S", "EEE2047S", "EEE2048S", "MAM2084S", "PHY2010S"]
def run(**kw):
    r = json.loads(a.run_browser_audit(crs, **kw)); assert "error" not in r, r
    return r
def pc(r): return r["audit"]["standing"]["fec_decision_pc"]
def show(lbl, r):
    st = r["audit"]["standing"]; w = r["audit"].get("loa_whatif") or {}
    print(f"{lbl:34s} {st['fec_decision_pc']:5s} {st['fec_decision_pmess']!s:50.50s} alt={(w.get('alternative') or {}).get('fec_decision_pc')}")
b = run(apply_leave_rule=True); show("no LOA, rule switch on", b)
assert pc(b) == "FECR" and "loa_whatif" not in b["audit"]
l = run(loa_courses=S2, apply_leave_rule=True); show("S2 on leave, switch on", l)
assert pc(l) == "LCNT" and l["audit"]["loa_whatif"]["leave_rule_applied"] and l["audit"]["loa_whatif"]["alternative"]["fec_decision_pc"] == "FECR"
o = run(loa_courses=S2); show("S2 on leave, switch off", o)
assert pc(o) == "FECR" and o["audit"]["loa_whatif"]["alternative"]["fec_decision_pc"] == "LCNT"
one = run(loa_courses=["PHY2010S"], apply_leave_rule=True); show("one course on leave, switch on", one)
assert pc(one) == "FECR" and not one["audit"]["loa_whatif"]["leave_rule_applied"] and not one["audit"]["loa_whatif"]["alternative"]
st = {r["course"]: r["status"] for r in l["audit"]["current_year_courses"]}
assert all(st[c] == "Leave of absence" for c in S2), st
assert not set(S2) & set(l["audit"]["standing"]["failed_current_year"])
assert [sc["ccrp"] for sc in l["audit"]["scenarios"][:3]] == [80.0, 80.0, 80.0], "PY/PS2 must not pass LOA courses"
assert "Leave of Absence What-If" in l["anonymized_markdown"] and "ABCDEF001" not in l["anonymized_markdown"]
print("OK")
