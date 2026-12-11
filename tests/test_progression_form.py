import json, sys, os, base64, io
REPO = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO); sys.path.insert(0, os.path.join(REPO, ".agents/skills/staffadvisor/scripts"))
import advise_student as a
here = os.path.dirname(os.path.abspath(__file__))
crs = open(os.path.join(here, "fixtures", "synthetic_crs.csv")).read()   # made-up students only
tri = json.loads(a.run_browser_cohort_triage(crs, "eoy-exam", ""))["by_id"]
f1 = a.progression_form_fields(tri["ABCDEF001"]["form_basis"], "FECR")
assert f1["FECC or FECR concession text"].startswith("In 2027, pass ") and not f1["N+1 information when the RENN decision is made"]
assert f1["Concession text with a one-year plan (draft)"].startswith("DRAFT")
f2 = a.progression_form_fields(tri["ABCDEF002"]["form_basis"], "RENN")
assert "six registered years (N+2). Finishing within N+1 would need about 131 credits a year." in f2["N+1 information when the RENN decision is made"] and f2["Distinction Y/N"] == "N"
b = dict(tri["ABCDEF001"]["form_basis"], hons_now="FCH")
assert a.progression_form_fields(b, "QUAL")["FCH Y/N"] == "Y"
assert a.progression_form_fields(dict(b, finalist_if_all_passed=True), "SUPP")["Finalist Yes/No"] == "Yes"
x = a.generate_progression_form_base64(json.dumps({"lens_key": "eoy_exam", "rows": [
    {"campusId": k, "name": v["name"], "program": v["program"], "decision": "", "triage": v} for k, v in tri.items()]}))
import openpyxl
wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(x)))
assert wb.sheetnames == ["Progression_Form", "Working", "Notes"] and wb["Progression_Form"].max_row == 3
_h = [c.value for c in wb["Progression_Form"][1]]
assert _h == a.FACULTY_FORM_HEADERS, _h
assert wb["Progression_Form"]["A2"].value and wb["Working"]["F1"].value.startswith("Concession text with a one-year plan")
assert wb["Working"]["G1"].value.startswith("SUPP, RENN")
print("OK")
# Yunus Abdul Gaffar's FECR wording (Robyn, 10 Dec 2026): four-year 128/64, ASPECT 120/60
b2 = tri["ABCDEF002"]["form_basis"]
# (a first-year student: EEE1000X is due after the first year, so it is named; Robyn, 10 Dec 2026)
assert a.concession_condition(b2, "FECR") == ("In 2027, pass at least 112 credits from courses that count towards your degree. "
    "Register for no more than 128 credits for the year and no more than 64 credits in either semester. "
    "Register for outstanding courses from the lowest curriculum year first. "
    "Also complete your vacation work (EEE1000X)."), a.concession_condition(b2, "FECR")
b2a = dict(b2, aspect=True, rcurcr=576, program="EB811")
assert a.concession_condition(b2a, "FECR") == ("In 2027, pass at least 96 credits from courses that count towards your degree. "
    "Register for no more than 120 credits for the year and no more than 60 credits in either semester. "
    "Register for outstanding courses from the lowest curriculum year first."), a.concession_condition(b2a, "FECR")
assert "Semester 2: CSC1016S (18 credits)" in a.concession_instruction(b2, "FECR")
# More credits left than the 112 target (Robyn, 10 Dec 2026): the general wording, even though only
# 88 credits can be planned; the plan text says it falls short of the target
c = a.concession_instruction(tri["ABCDEF001"]["form_basis"], "FECR")
cc1 = a.concession_condition(tri["ABCDEF001"]["form_basis"], "FECR")
assert cc1.startswith("In 2027, pass at least 112 credits from courses that count towards your degree.") and "EEE3088F" not in cc1, cc1
assert cc1 in c and "not eligible to continue (RENN)" in c and "\u2014" not in c
assert ("That is 88 credits, 24 fewer than the 112 the condition asks for, because no more of your outstanding courses can be "
        "planned for 2027") in c and "agree how to reach 112." in c and "If you pass fewer than 112 credits in 2027" in c, c
# At or below the target the courses are named: the same student with only the planned courses left
_p1 = tri["ABCDEF001"]["form_basis"]["plan_next_year"]
_b1n = dict(tri["ABCDEF001"]["form_basis"], cmissing=list(_p1["S1"]) + list(_p1["S2"]),
            totalcr=float(tri["ABCDEF001"]["form_basis"]["rcurcr"]) - _p1["credits"])
_c1n = a.concession_condition(_b1n, "FECR")
assert _c1n.startswith("In 2027, pass EEE3088F (8 credits)") and "in Semester 1, and EEE2044S (16 credits)" in _c1n and "no more than" not in _c1n, _c1n
pl = tri["ABCDEF001"]["form_basis"]["plan_next_year"]
assert pl["s1_credits"] <= pl["max_sem"] and pl["s2_credits"] <= pl["max_sem"] and pl["credits"] <= pl["max_year"]
assert "EEE4022F" not in pl["S1"] + pl["S2"]
fin = dict(tri["ABCDEF001"]["form_basis"], totalcr=520.0, cmissing=["EEE4022F"], ccyfailed=["EEE4022F"],
           plan_next_year=a.plan_next_year({"EEE3099S", "EEE4117F", "EEE4118F", "EEE4119F"}, ["EEE4022F"], "EB011", 2023, attempted={"EEE4022F"}))
c2 = a.concession_instruction(fin, "FECC")
assert "EEE4022S" in c2 and "EEE4022F" not in c2 and "If you do not pass it" in c2
pb = tri["ABCDEF002"]["form_basis"]["plan_next_year"]
# The N+1 pace (524 cr over 4 years = 131 a year) raises the limits, so PHY1013S fits in
# Semester 2; with the plain 120/60 limits it goes to its repeat course PHY1015F in Semester 1.
assert pb["np1"]["out_of_reach"] and pb["max_year"] == 128 and pb["max_sem"] == 64 and pb["credits"] <= 128
assert "PHY1015F" in pb["S1"] and "PHY1015F" in pb["repeat_courses_used"]
p120 = a.plan_next_year(set(), ["PHY1013S", "EEE1008F", "MAM1020F", "MAM1021S", "CSC1016S", "EEE1009S"], "EB011", 2026,
                        attempted={"PHY1013S", "EEE1008F", "MAM1020F", "MAM1021S", "CSC1016S", "EEE1009S"})
assert p120["s1_credits"] <= 64 and p120["s2_credits"] <= 64 and p120["max_year"] == 128
p60 = a.plan_next_year(set(), ["PHY1013S", "EEE1008F", "MAM1020F", "MAM1021S", "CSC1016S", "EEE1009S"], "EB811", 2026,
                       *a.guide_limits(True), attempted={"PHY1013S", "EEE1008F", "MAM1020F", "MAM1021S", "CSC1016S", "EEE1009S"})
assert p60["s1_credits"] <= 60 and p60["s2_credits"] <= 60 and p60["max_year"] == 120
print("OK concession")
rows = [{"program": v["program"], "decision": "", "triage": v} for v in tri.values()]
st = a.department_stats(rows)
assert st["students"]["TOTAL"] == 2 and st["categories"]["FECR"]["EB011"] == 1 and st["categories"]["RENN"]["EB011"] == 1
assert st["cr_registered"]["TOTAL"] == 284 and st["cr_passed"]["TOTAL"] == 116
x = base64.b64decode(a.generate_department_stats_base64(json.dumps({"rows": rows, "year": 2026})))
import zipfile
z = zipfile.ZipFile(io.BytesIO(x))
assert not any(b"ABCDEF" in z.read(n) or b"DOE" in z.read(n) for n in z.namelist()), "identifier leaked"
print("OK stats")

# --- Students coded RACC last year, by this year's code (Robyn, 10 Dec 2026) ---
assert tri["ABCDEF001"]["form_basis"]["codes_by_year"] == {"2025": "CONT"}, tri["ABCDEF001"]["form_basis"]["codes_by_year"]
assert tri["ABCDEF002"]["form_basis"]["codes_by_year"] == {}
_rc = crs.replace("2025,R,EB011,BSc Eng in Mechatronics,First Year,CONT,", "2025,R,EB011,BSc Eng in Mechatronics,First Year,RACC,")
assert _rc != crs
_rt = json.loads(a.run_browser_cohort_triage(_rc, "eoy-exam", ""))["by_id"]
assert _rt["ABCDEF001"]["form_basis"]["codes_by_year"] == {"2025": "RACC"}
def _stats_wb(rows_):
    return openpyxl.load_workbook(io.BytesIO(base64.b64decode(a.generate_department_stats_base64(json.dumps({"rows": rows_, "year": 2026})))))
def _headline(wb_, label):
    for r_ in wb_["Headlines"].iter_rows(values_only=True):
        if r_[0] == label:
            return r_[-1]
    raise AssertionError(label)
# With your decision CONT for the RACC student
_rows = [{"program": v["program"], "decision": ("CONT" if k == "ABCDEF001" else ""), "triage": v} for k, v in _rt.items()]
_st = a.department_stats(_rows)
_fl = _st["follow"]
assert _fl["year"] == 2026 and _fl["last_year"] == 2025, _fl
assert _fl["total"] == {"EB011": 1, "TOTAL": 1} and _fl["from"] == {"RACC": {"EB011": 1, "TOTAL": 1}}, _fl
assert _fl["now"] == {"CONT": {"EB011": 1, "TOTAL": 1}} and _fl["decided"]["TOTAL"] == 1, _fl
_wb = _stats_wb(_rows)
assert _wb.sheetnames == ["Charts", "Standing", "Headlines", "Levels", "RACC last year", "Chart data", "Notes"], _wb.sheetnames
assert _wb.active.title == "Charts" and [w_.sheet_view.tabSelected for w_ in _wb.worksheets].count(True) == 1
_ws = _wb["RACC last year"]
assert _ws["A2"].value == "1 student in this CRS was coded RACC or LRCC for 2025 (RACC 1). This student is CONT for 2026.", _ws["A2"].value
assert _ws["A3"].value == "Code for 2026: your decision on the FEC page.", _ws["A3"].value
_tab = [r_ for r_ in _ws.iter_rows(values_only=True) if r_[0]]
assert ("CONT", 1, 1) in _tab and ("Total", 1, 1) in _tab and ("RACC", 1, 1) in _tab, _tab
assert _headline(_wb, "Coded RACC or LRCC on the CRS for last year (2025)") == 1
assert _headline(_wb, "  of whom CONT this year (2026)") == 1
# With no decision: FECCheck's code (the 2025 RACC is a strike, so the shortfall is RENN)
_pc = _rt["ABCDEF001"]["lenses"]["eoy_exam"]["pc"]
assert _pc != "CONT", _pc
_rows0 = [{"program": v["program"], "decision": "", "triage": v} for v in _rt.values()]
_ws0 = _stats_wb(_rows0)["RACC last year"]
assert _ws0["A2"].value.endswith(f"This student is {_pc} for 2026, not CONT."), _ws0["A2"].value
assert "no decision recorded" in _ws0["A3"].value
assert _headline(_ws0.parent, "  of whom CONT this year (2026)") == 0
# Nobody coded RACC last year
assert _stats_wb(rows)["RACC last year"]["A2"].value == "No student in this CRS was coded RACC or LRCC for 2025."
# Several students, both codes, two programmes (made-up triage stubs)
def _stub(prog, prev, pc, dec=""):
    return {"program": prog, "decision": dec,
            "triage": {"lenses": {"eoy_exam": {"pc": pc}}, "form_basis": {"cyear": 2026, "codes_by_year": {"2025": prev}}}}
_many = [_stub("EB011", "RACC", "CONT"), _stub("EB811", "LRCC", "FECR"), _stub("EB011", "RACC", "FECR", "CONT"),
         _stub("EB011", "CONT", "CONT"), _stub("EB022", "FECR", "RENN")]
_fm = a.department_stats(_many)["follow"]
assert _fm["total"] == {"EB011": 2, "EB811": 1, "TOTAL": 3}, _fm
assert _fm["now"]["CONT"] == {"EB011": 2, "TOTAL": 2} and _fm["now"]["FECR"] == {"EB811": 1, "TOTAL": 1}, _fm
assert _fm["from"]["LRCC"]["TOTAL"] == 1 and _fm["decided"]["TOTAL"] == 1, _fm
_wsm = _stats_wb(_many)["RACC last year"]
assert _wsm["A2"].value == "3 students in this CRS were coded RACC or LRCC for 2025 (RACC 2, LRCC 1). 2 of them are CONT for 2026 (66.7%).", _wsm["A2"].value
assert _wsm["A3"].value == "Code for 2026: your decision on the FEC page for 1, and FECCheck's code for the chosen FEC stage for the other 2.", _wsm["A3"].value
_hd = [r_ for r_ in _wsm.iter_rows(values_only=True) if r_[0] == "Code for 2026"][0]
assert list(_hd) == ["Code for 2026", "EB011", "EB811", "TOTAL"], _hd
_z = zipfile.ZipFile(io.BytesIO(base64.b64decode(a.generate_department_stats_base64(json.dumps({"rows": _rows, "year": 2026})))))
assert not any(b"ABCDEF" in _z.read(n) or b"DOE" in _z.read(n) for n in _z.namelist()), "identifier leaked"
print("OK RACC last year")

# --- Charts (Robyn, 11 Dec 2026: "we also need graphs"): brand colours, values on the bars, captions under them ---
_wbm = _stats_wb(_many)
_cs = _wbm["Charts"]
assert len(_cs._charts) == 5, len(_cs._charts)   # no qualifier in _many, so Figure 5 is a caption only
_caps = [r_[0] for r_ in _cs.iter_rows(values_only=True) if r_[0] and str(r_[0]).startswith("Figure ")]
assert [c_.split(".")[0] for c_ in _caps] == [f"Figure {i}" for i in range(1, 7)], _caps
assert "no student qualifies" in _caps[4] and "The 3 students coded RACC or LRCC on the CRS for 2025" in _caps[5], _caps
for ch_ in _cs._charts:
    assert ch_.title is None
    for i_, ser_ in enumerate(ch_.series):
        _rgb = ser_.graphicalProperties.solidFill.srgbClr
        assert str(getattr(_rgb, "value", _rgb)).upper() == a.STATS_CHART_COLOURS[i_]
        assert ser_.dLbls.showVal
_cdv = [r_[:2] for r_ in _wbm["Chart data"].iter_rows(values_only=True)]
assert ("Continue (CONT)", 3) in _cdv and ("CONT", 2) in _cdv and ("FECR", 1) in _cdv, _cdv
# Figure 2's stacked percentages: labels hidden below 5%, so the per-point label list names those points
_f2 = _cs._charts[1]
assert _f2.grouping == "stacked" and _f2.y_axis.scaling.max == 100
_x = base64.b64decode(a.generate_department_stats_base64(json.dumps({"rows": _many, "year": 2026})))
_zx = zipfile.ZipFile(io.BytesIO(_x))
assert any(n.startswith("xl/charts/") for n in _zx.namelist())
assert all(b"Montserrat" in _zx.read(n) for n in _zx.namelist() if n.startswith("xl/charts/chart"))
assert not any(b"FF69B4" in _zx.read(n).upper() or b"FFC0CB" in _zx.read(n).upper() for n in _zx.namelist()), "pink"
print("OK charts")

# --- Numbers and percentages (Robyn, 11 Dec 2026): each count shows "12 (34%)", the cell value stays the number ---
def _cell(ws_, label, col):
    hdr = None
    for row_ in ws_.iter_rows():
        if row_[0].value in ("Category", "Measure", "Programme") or str(row_[0].value or "").startswith("Code for"):
            hdr = [c_.value for c_ in row_]
        elif row_[0].value == label and hdr:
            return row_[hdr.index(col)]
    raise AssertionError((ws_.title, label, col))
_c = _cell(_wbm["Headlines"], "  of whom CONT this year (2026)", "TOTAL")
assert _c.value == 2 and _c.number_format == '#,##0" (67%)"', (_c.value, _c.number_format)
_c = _cell(_wbm["Headlines"], "Undergraduate students reviewed", "TOTAL")
assert _c.value == 5 and "%" not in _c.number_format, _c.number_format
_c = _cell(_wbm["Standing"], "Good academic standing (CONT)", "EB011")
assert _c.value == 3 and _c.number_format == '#,##0" (100%)"', (_c.value, _c.number_format)
_c = _cell(_wbm["Standing"], "Good academic standing (CONT)", "TOTAL")
assert _c.value == 3 and _c.number_format == '#,##0" (60%)"', (_c.value, _c.number_format)
_c = _cell(_wbm["Standing"], "Total", "TOTAL")
assert _c.value == 5 and "%" not in _c.number_format
_c = _cell(_wbm["RACC last year"], "CONT", "TOTAL")
assert _c.value == 2 and _c.number_format == '#,##0" (67%)"', (_c.value, _c.number_format)
_c = _cell(_wbm["Levels"], "EB011 Mechatronics (4-year)", "Level ?")
assert _c.value == 3 and _c.number_format == '#,##0" (100%)"', (_c.value, _c.number_format)
_fd = {r_[0].value: r_ for r_ in _wbm["Chart data"].iter_rows() if r_[0].value}
assert _fd["Continue (CONT)"][1].value == 3 and _fd["Continue (CONT)"][1].number_format == '#,##0" (60%)"'
_pr = [r_ for r_ in _wbm["Chart data"].iter_rows() if r_[0].value == "EB011 Mechatronics (4-year)"]
assert _pr[0][1].value == 3 and _pr[1][1].value == 100 and _pr[1][1].number_format == '"3 ("0"%)"', [(c_.value, c_.number_format) for c_ in _pr[1][:2]]
assert a._np_format(1, 300) == '#,##0" (<1%)"' and a._np_format(0, 5) == "#,##0" and a._np_format(5, 0) == "#,##0"
assert a._pct_count_format(1234) == '"1,234 ("0"%)"'
print("OK numbers and percentages")

# --- Final-year project checks (made-up finalists, tests/fixtures/synthetic_finalists.csv) ---
fin = json.loads(a.run_browser_cohort_triage(
    open(os.path.join(here, "fixtures", "synthetic_finalists.csv")).read(), "eoy-exam", ""))["by_id"]
def _fb(i): return fin[i]["form_basis"]
# A: failed EEE4022F, passed EEE4022S at 78 -> FCH, project counted once
assert fin["FINALA001"]["pc"] == "QUAL", fin["FINALA001"]["pc"]
assert _fb("FINALA001")["totalcr"] == 582, _fb("FINALA001")["totalcr"]
assert _fb("FINALA001")["hons_now"] == "FCH"
# B: HONS
assert _fb("FINALB002")["hons_now"] == "HONS"
# C: only the project failed -> finalist, project in S2 of the plan, no AA for the project
c = _fb("FINALC003")
assert c["finalist_if_all_passed"] and c["cmissing"] == ["EEE4022S"] and not c["aa_course"]
assert "EEE4022S" in c["plan_next_year"]["S2"] and "EEE4022F" not in json.dumps(c["plan_next_year"])
# D: project 58 -> no honours despite a high average
assert not _fb("FINALD004")["hons_now"]
print("final-year project checks OK")

# --- SUPP, FECP, RENN and LRNN recommendation text (made-up, tests/fixtures/synthetic_supp_renn.csv) ---
REC = "SUPP, RENN or LRNN recommendation text"
sr = json.loads(a.run_browser_cohort_triage(
    open(os.path.join(here, "fixtures", "synthetic_supp_renn.csv")).read(), "eoy-exam", ""))["by_id"]
def _rec(i, code=None):
    b = sr[i]["form_basis"]
    return a.progression_form_fields(b, code or sr[i]["lenses"]["eoy_exam"]["pc"])
fecp = _rec("SUPPAA001")[REC]
assert "MAM2084S" in fecp and "at least 16 more credits" in fecp and "(FECR)" in fecp, fecp
supp = _rec("SUPPBB002")[REC]
assert "not eligible to continue (RENN)" in supp and "lodge a readmission appeal now" in supp, supp
lrnn = _rec("LRNNCC003")
assert "half the usual credits: 56" in lrnn[REC] and "(LRNN)" in lrnn[REC], lrnn[REC]
assert lrnn["FECC or FECR concession text"] == ""
renn = a.progression_form_fields(fin["FINALC003"]["form_basis"], "RENN")[REC]
assert "appeal" in renn and "EEE4022S" in renn, renn
assert _rec("SUPPAA001", "CONT")[REC] == ""
# Electives are never planned ahead of the final curriculum year
assert "HUB2005F" not in fecp
print("recommendation text OK")

# --- Other RENN-like and supplementary codes (combined ODR codes from FECCheck's own maps) ---
_b = sr["LRNNCC003"]["form_basis"]
for c in ("DJPR", "LRNN", "RENN"):
    assert f"({c})" in a.progression_form_fields(_b, c)[REC] and "FB8.7" in a.progression_form_fields(_b, c)[REC], c
for c in ("RACC", "LRCC"):
    t = a.progression_form_fields(_b, c)
    assert "Readmission Appeal Committee has granted you a concession" in t[REC] and t["FECC or FECR concession text"] == "", c
for c in ("DJPS", "DJPB", "LSUP", "LECP"):
    assert "supplementary examinations" in a.progression_form_fields(sr["SUPPBB002"]["form_basis"], c)[REC], c
for c in ("DJPN", "RUSR", "CONT", "QUAL"):
    assert a.progression_form_fields(_b, c)[REC] == "", c
print("other codes OK")

# --- Absent (AB) final-year project with surplus credits: never "no credits outstanding" ---
ab = json.loads(a.run_browser_cohort_triage(
    open(os.path.join(here, "fixtures", "synthetic_absent_project.csv")).read(), "eoy-exam", ""))["by_id"]["ABSENT003"]["form_basis"]
assert ab["totalcr"] >= ab["rcurcr"] and ab["cmissing"] == ["EEE4022S"]
assert a._need_credits(ab)[0] == 40
t = a.progression_form_fields(ab, "RENN")["N+1 information when the RENN decision is made"]
assert "No credits remain" not in t and "at least 40 credits remain, including EEE4022S" in t, t
# Department wording (Yunus Abdul Gaffar's examples, Dec 2026)
y = {"N": 4, "eedur": 3, "aspect": False, "yfdreg": 2024, "program": "EB022", "tfer": 2,
     "rcurcr": 584, "totalcr": 438, "cmissing": []}
assert a._limit_text(y, 1) == ("Yes on current results. The student first registered in EB022 in 2024 and has completed three years "
    "of registration in the programme. Including recognised transfer credits, 438 credits count towards the degree and at least "
    "146 credits remain. At up to 128 credits per year, the student would need two more years, giving a projected total of five "
    "registered years (N+1)."), a._limit_text(y, 1)
assert a._limit_text(y, 2).endswith("giving a projected total of five registered years, within the N+2 limit of six years.")
y = {"N": 5, "eedur": 6, "aspect": True, "yfdreg": 2021, "program": "EB811", "rcurcr": 576, "totalcr": 472, "cmissing": []}
assert a._limit_text(y, 1).startswith("No on current results.") and "At up to 120 credits per year" in a._limit_text(y, 1)
assert "seven registered years (N+2)" in a._limit_text(y, 1)
assert a._limit_text(y, 2).startswith("Yes on current results.")
assert "EEE4022S" in a.progression_form_fields(ab, "FECR")["FECC or FECR concession text"]
print("absent project OK")

# Final-year students: vacation work and complementary studies not yet passed are on the list (Robyn, 10 Dec 2026)
c3 = json.loads(a.run_browser_cohort_triage(open(os.path.join(here, "fixtures", "synthetic_finalists.csv")).read(), "eoy-exam", ""))["by_id"]["FINALC003"]["form_basis"]
assert a.concession_condition(c3, "FECR") == "In 2027, pass EEE4022S (40 credits) in Semester 2."   # no "the last course you need" (Robyn, 10 Dec)
v3 = dict(c3, cmissing=["EEE4022S", "EEE3000X"])
assert a.concession_condition(v3, "FECR") == ("In 2027, pass EEE4022S (40 credits) in Semester 2. Also complete your vacation work (EEE3000X)."), a.concession_condition(v3, "FECR")
assert "If you do not complete all of these" in a.concession_instruction(v3, "FECR")
vc3 = dict(c3, cmissing=["EEE4022S", "COMPSTUD", "EEE1000X", "EEE3000X"])
assert "Also pass an approved complementary studies course (COMPSTUD) and complete your vacation work (EEE1000X and EEE3000X)." in a.concession_condition(vc3, "FECR")
only = dict(fin["FINALA001"]["form_basis"], cmissing=["EEE3000X"])
assert a.concession_condition(only, "FECC") == "In 2027, complete your vacation work (EEE3000X)."
assert "You still need 0 credits" not in a.concession_instruction(only, "FECC")
# Not in the final year (Robyn, 10 Dec 2026): vacation work is named once it is due, by the curriculum year
# the student has reached (2026 Handbook core lists: EEE1000X year 1, EEE3000X year 3; ASPECT years 2 and 4)
_b2 = tri["ABCDEF002"]["form_basis"]
assert _b2["year_reached"] == 1 and "EEE3000X" in _b2["cmissing"] and "EEE1000X" in _b2["cmissing"]
assert a.concession_condition(_b2, "FECR").endswith("year first. Also complete your vacation work (EEE1000X).")
_b1 = tri["ABCDEF001"]["form_basis"]
assert _b1["year_reached"] == 2, _b1["year_reached"]
_c1 = a.concession_condition(_b1, "FECR")
assert _c1.endswith("year first. Also complete your vacation work (EEE1000X).") and "EEE3000X" not in _c1, _c1
# Named courses (credits left at or below the target): the reminder follows the plan sentence, and the RENN
# warning is about the courses only
_c1n = a.concession_condition(dict(_b1n, cmissing=_b1n["cmissing"] + ["EEE1000X"]), "FECR")
assert "(88 credits in all). Also complete your vacation work (EEE1000X)." in _c1n, _c1n
_i1 = a.concession_instruction(dict(_b1n, cmissing=_b1n["cmissing"] + ["EEE1000X"]), "FECR")
assert "If you do not pass them, the FEC can decide" in _i1 and "complete all of these" not in _i1, _i1
assert "complete your vacation work (EEE1000X and EEE3000X)." in a.concession_condition(dict(_b1, year_reached=3), "FECR")
_asp = dict(_b1, program="EB811", aspect=True)
assert "vacation work" not in a.concession_condition(dict(_asp, year_reached=1), "FECR")
assert "(EEE1000X)." in a.concession_condition(dict(_asp, year_reached=3), "FECR")
assert "(EEE1000X and EEE3000X)." in a.concession_condition(dict(_asp, year_reached=4), "FECR")
assert "vacation work" not in a.concession_condition(dict(_b1, cmissing=[c for c in _b1["cmissing"] if c != "EEE1000X"]), "FECR")
# Saved results from before this change have no year_reached: years in EEE stand in
assert "(EEE1000X)." in a.concession_condition({k: v for k, v in _b1.items() if k != "year_reached"}, "FECR")
# Final year with the general wording: the vacation work sentence is added
_b = tri["ABCDEF002"]["form_basis"]; _pl = dict(_b["plan_next_year"], deferred=[], electives_still_needed=0)
_g = dict(_b, plan_next_year=_pl, cmissing=list(_pl["S1"]) + list(_pl["S2"]) + ["EEE3000X"], totalcr=float(_b["rcurcr"]) - _pl["credits"])
assert a.concession_condition(_g, "FECR").endswith("lowest curriculum year first. To graduate, you must also complete your vacation work (EEE3000X).")
assert "and your vacation work (EEE1000X and EEE3000X)." in a.recommendation_text(tri["ABCDEF002"]["form_basis"], "RENN")
print("vacation work OK")

# Mechatronics electives (Robyn, 10 Dec 2026): at least two of EEE4117F, EEE4118F and EEE4119F, each rule met
# on its own (another elective never stands in for a named one), plus 48 elective credits
from program_defs import PROGRAM_SPECS
_core = [sp for sp in PROGRAM_SPECS if sp["code"] == "EB011" and sp["start_year"] <= 2023 <= sp["end_year"]][0]["core"]
def _plan(missing, extra, **kw):
    passed = {c for c in _core if c not in missing} | set(extra)
    return a.plan_next_year(passed, [c for c in _core if c in missing], "EB011", 2023, attempted=set(missing), rcurcr=576, **kw)
_fy = ["CML4607F", "EEE4113F", "EEE4125C", "EEE4124C", "EEE4022S"]
pb_ = _plan(_fy, ["EEE4114F", "EEE4120F"])          # none of the three passed: two planned, then the project
assert {"EEE4117F", "EEE4118F"} <= set(pb_["S1"]) and "EEE4022S" in pb_["S2"] and not pb_["elective_shortfall"], pb_
pa_ = _plan(_fy, [])                                # nothing passed: the project comes before extra elective credits
assert "EEE4022S" in pa_["S2"] and not [x for x in pa_["S1"] + pa_["S2"] if x in ("EEE4123C", "EEE2051L", "HUB4045F", "HUB2005F")], pa_
assert pa_["elective_shortfall"][0]["kind"] == "credits" and pa_["elective_shortfall"][0]["credits"] == 16
pd_ = _plan(_fy + ["EEE3094S"], ["EEE4114F"])       # EEE4118F and EEE4119F blocked: never replaced by EEE4120F
sh = [e for e in pd_["elective_shortfall"] if e["kind"] == "choice"]
assert sh and sh[0]["needed"] == 1 and sh[0]["reasons"] == {"EEE4118F": "EEE3094S must be passed first", "EEE4119F": "EEE3094S must be passed first"}, pd_
sd = " ".join(a._elective_short_sentences(pd_, 2027))
assert sd == ("You also still need one more of EEE4117F, EEE4118F and EEE4119F, because at least two of these three are required for your degree. "
              "In 2027, EEE4118F and EEE4119F cannot be planned (EEE3094S must be passed first)."), sd
# EEE3091F and EEE3092F still outstanding (Robyn, 10 Dec 2026): EEE4117F needs EEE3091F first and EEE4119F's lectures
# clash with EEE3091F on the 2027 timetable, so one named elective fits. The text names both blocks, plans no
# discontinued HUB4045F, and adds no elective that the second named course will cover anyway.
pr_ = _plan(["EEE3091F", "EEE3092F", "EEE4022S"], [])
assert pr_["S1"] == ["EEE3091F", "EEE3092F", "EEE4118F", "HUB4049F"] and pr_["S2"] == ["EEE4022S"], pr_
assert [e["kind"] for e in pr_["elective_shortfall"]] == ["choice"], pr_   # 16 + 16 now, the second named one later: 48
sr = " ".join(a._elective_short_sentences(pr_, 2027))
assert sr.endswith("In 2027, EEE4117F cannot be planned (EEE3091F must be passed first); "
                   "EEE4119F cannot be planned (lecture clash with EEE3091F on the 2027 timetable)."), sr
pr2 = _plan(["EEE3091F", "EEE3092F", "EEE4022S"], ["EEE4114F"])
assert pr2["S1"] == ["EEE3091F", "EEE3092F", "EEE4118F"] and pr2["credits"] == 88, pr2   # no surplus HUB4049F
# Robyn's choice (10 Dec 2026): in the FEC texts a required named elective is planned despite a lecture clash, and
# the text says the clash needs the convener's approval (the student planner's own suggestions stay clash-free)
pc_ = _plan(["EEE3091F", "EEE3092F", "EEE4022S"], ["EEE4114F"], allow_named_clash=True)
assert pc_["S1"] == ["EEE3091F", "EEE3092F", "EEE4118F", "EEE4119F"] and pc_["S2"] == ["EEE4022S"] and not pc_["elective_shortfall"], pc_
assert pc_["clash_flags"] == [{"course": "EEE4119F", "with": ["EEE3091F"], "when": "Wednesday 10:00 to 12:00"}], pc_
_cb = tri["ABCDEF002"]["form_basis"]
_cc = dict(_cb, plan_next_year=pc_, cmissing=list(pc_["S1"]) + list(pc_["S2"]), totalcr=float(_cb["rcurcr"]) - pc_["credits"])
_ct = a.concession_condition(_cc, "FECR")
assert _ct == ("In 2027, pass EEE3091F (16 credits), EEE3092F (16 credits), EEE4118F (16 credits) and EEE4119F (16 credits) in "
               "Semester 1, and EEE4022S (40 credits) in Semester 2. EEE4119F and EEE3091F "
               "have a lecture clash on the 2027 timetable (Wednesday 10:00 to 12:00), so you need the programme convener's approval "
               "to take them together."), _ct
assert a.concession_instruction(_cc, "FECR").count("have a lecture clash") == 1
assert "have a lecture clash" in a.recommendation_text(_cc, "RENN")
pn_ = _plan(["EEE3091F", "EEE3092F", "EEE4022S"], [], allow_named_clash=True)   # no elective passed: 16 credits still short
assert "EEE4119F" in pn_["S1"] and [e["kind"] for e in pn_["elective_shortfall"]] == ["credits"], pn_
# Robyn, 10 Dec 2026: a student should not come back for a single course. In the FEC texts (finish_one) the one course
# left goes into the year anyway, with what needs the convener's approval
pf_ = _plan(["EEE3091F", "EEE3092F", "EEE4022S"], [], allow_named_clash=True, finish_one=True)
assert pf_["S1"] == ["EEE3091F", "EEE3092F", "EEE4118F", "EEE4119F", "HUB4049F"] and pf_["S2"] == ["EEE4022S"], pf_
assert not pf_["deferred"] and not pf_["elective_shortfall"] and pf_["approvals"] == [{"kind": "sem_cap", "sem": 1, "credits": 80.0, "cap": 128 // 2}], pf_
_fb = dict(_cb, plan_next_year=pf_, cmissing=list(pf_["S1"]) + list(pf_["S2"]), totalcr=float(_cb["rcurcr"]) - pf_["credits"])
# 120 credits left, more than the 112 target: the condition is the general wording (Robyn, 10 Dec 2026), and the
# plan text in the Working sheet carries the plan with the clash and the heavier semester to approve
_ft = a.concession_condition(_fb, "FECR")
assert _ft.startswith("In 2027, pass at least 112 credits") and "HUB4049F" not in _ft, _ft
_fi = a.concession_instruction(_fb, "FECR")
assert ("Semester 1 then has 80 credits, more than the Department's guideline of 64 a semester, so you need the "
        "programme convener's approval.") in _fi and "EEE4119F and EEE3091F have a lecture clash" in _fi, _fi
# On the 576-credit curriculum the target is 116: 120 left is still more, so still the general wording
_fb116 = dict(_fb, rcurcr=576, totalcr=576.0 - pf_["credits"])
assert a._need_credits(_fb116)[0] == 120 and a.concession_condition(_fb116, "FECR").startswith("In 2027, pass at least 116")
_fb104 = dict(_cc)   # 104 credits left, at or below the target: the courses are named, with the clash
assert a.concession_condition(_fb104, "FECR").startswith("In 2027, pass EEE3091F (16 credits)")
# The same student with EEE3000X not done (Robyn, 10 Dec 2026: the text must tell them to complete it)
_fvt = a.concession_condition(dict(_fb, cmissing=_fb["cmissing"] + ["EEE3000X"]), "FECR")
assert _fvt.endswith("year first. To graduate, you must also complete your vacation work (EEE3000X)."), _fvt
_cvt = a.concession_condition(dict(_cc, cmissing=_cc["cmissing"] + ["EEE3000X"]), "FECR")
assert ("and EEE4022S (40 credits) in Semester 2. Also complete your vacation work (EEE3000X). EEE4119F and EEE3091F have a "
        "lecture clash") in _cvt, _cvt
# One elective left over and more than the target left: the general wording, with the vacation work once due
_nv = dict(_cb, plan_next_year=pn_, cmissing=list(pn_["S1"]) + list(pn_["S2"]) + ["HUB4049F", "EEE3000X"], year_reached=4,
           totalcr=float(_cb["rcurcr"]) - pn_["credits"] - 16)
_nvt = a.concession_condition(_nv, "FECR")
assert _nvt.endswith("year first. Also complete your vacation work (EEE3000X)."), _nvt
pj_ = _plan(["EEE3094S", "EEE4022S"], ["EEE4117F", "EEE4118F", "EEE4114F"], finish_one=True)   # the project with a third-year course
assert pj_["S2"] == ["EEE3094S", "EEE4022S"] and pj_["approvals"] == [{"kind": "fyp_core", "with": ["EEE3094S"]}], pj_
assert "Taking EEE4022S in Semester 2 alongside EEE3094S needs the programme convener's approval." in a._clash_sentences(pj_)
assert _plan(["EEE3094S", "EEE4022S"], ["EEE4117F", "EEE4118F", "EEE4114F"])["deferred"][0]["course"] == "EEE4022S"   # strict: deferred
pm_ = _plan(["EEE3088F", "EEE3090F", "EEE4022S"], [], allow_named_clash=True, finish_one=True)
assert any(x.startswith("EEE4118F has a lecture clash with EEE3088F and EEE3090F on the 2027 timetable") for x in a._clash_sentences(pm_)), a._clash_sentences(pm_)
# Third-year courses and the whole final year outstanding: one elective goes ahead of the final-year core so that
# EEE4022S (40 credits) fits in Semester 2, instead of CML4607F and EEE4113F filling Semester 1
pw_ = _plan(["EEE3091F", "EEE3092F"] + _fy, [])
assert "EEE4022S" in pw_["S2"] and "EEE4118F" in pw_["S1"] and pw_["credits"] >= 120, pw_
pg_ = _plan(["EEE4022S"], ["EEE4119F", "EEE4114F", "EEE4120F", "CML4607F", "EEE4113F", "EEE4125C", "EEE4124C"])
assert pg_["S1"] == ["EEE4117F"] and pg_["S2"] == ["EEE4022S"] and not pg_["elective_shortfall"], pg_   # EEE4119F passed: one more is enough
# Electrical and Computer: the third-year elective choice (two of CSC2042S, EEE3093S, EEE3094S) is planned as year 3
_ec = [sp for sp in PROGRAM_SPECS if sp["code"] == "EB022" and sp["start_year"] <= 2025 <= sp["end_year"]][0]["core"]
_ecp = {c for c in _ec if c[3] in "12" and c != "EEE1000X"} - {"PHY2010S"}
pe_ = a.plan_next_year(_ecp, [c for c in _ec if c not in _ecp], "EB022", 2025, attempted={"PHY2010S"}, rcurcr=560)
assert {"CSC2042S", "EEE3093S", "EEE3094S"} & set(pe_["S1"] + pe_["S2"]), pe_
print("electives OK")

# Faculty form for a list of IDs (made-up students only)
import re as _re
crs3 = open(os.path.join(here, "fixtures", "synthetic_finalists.csv")).read()
tri3 = json.loads(a.run_browser_cohort_triage(crs3, "eoy-exam", ""))["by_id"]
ids = a.read_id_list("finalb002\n9000001, NOBODY999")
assert ids == ["FINALB002", "9000001", "NOBODY999"], ids
rows = [{"campusId": k, "emplId": "9000001" if k == "FINALA001" else "", "seq": 3, "name": v["name"],
         "program": v["program"], "decision": "", "triage": v} for k, v in tri3.items()]
x = a.generate_faculty_form_base64(json.dumps({"lens_key": "eoy_exam", "ids": ids, "rows": rows}))
wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(x)))
ws = wb["Progression_Form"]
hdr = [c.value for c in ws[1]]
assert hdr[:6] == ["Progression Code", "Seq #", "Campus ID", "Empl ID", "Name", "Prgrm"] and hdr[-1].startswith("N+2 information") and len(hdr) == 13, hdr
vals = [[c.value for c in r] for r in ws.iter_rows(min_row=2)]
assert [v[2] for v in vals] == ["FINALB002", "FINALA001", "NOBODY999"] and vals[2][0] == "NOT IN CRS" and vals[1][0] == "QUAL", vals
assert "NOBODY999" in wb["Notes"]["A4"].value
print("OK faculty form list")

# --- A named-elective student who passed EEE4114F by supplementary (UP): no HUB course (Robyn, 10 Dec 2026) ---
_up = open(os.path.join(here, "fixtures", "synthetic_up_elective.csv")).read()   # made-up record
_ub = json.loads(a.run_browser_cohort_triage(_up, "eoy-exam", ""))["by_id"]["UPSUPP001"]["form_basis"]
assert _ub["plan_next_year"]["S1"] == ["EEE3091F", "EEE3092F", "EEE4118F", "EEE4119F"] and _ub["plan_next_year"]["S2"] == ["EEE4022S"], _ub["plan_next_year"]
_ut = a.concession_condition(_ub, "FECR")
assert "HUB" not in _ut and "Also complete your vacation work (EEE3000X)." in _ut, _ut
_ua = json.loads(a.run_browser_audit(_up, phase="eoy-exam"))
_ue = {i["id"]: i["detail"] for i in _ua["audit"]["certification"]["graduation_requirements"]["items"] if i["group"] == "Electives"}
assert _ue["ECcred1"] == "16 of 48 cr (EEE4114F). The named electives still needed complete it", _ue
assert [c["code"] for c in _ua["candidates"] if c["category"] != "Core"] == ["EEE4117F", "EEE4118F", "EEE4119F"], _ua["candidates"]
assert all(not c["code"].startswith("HUB") for c in _ua["candidates"])
# Without that elective the 48 credits need a third elective, and only courses still offered are named
_ua2 = json.loads(a.run_browser_audit(_up.replace(",EEE4114F,UP,SP, 16.0, 16.0,T\n", ""), phase="eoy-exam"))
_ue2 = {i["id"]: i["detail"] for i in _ua2["audit"]["certification"]["graduation_requirements"]["items"] if i["group"] == "Electives"}
assert _ue2["ECcred1"] == "0 of 48 cr, 48 to go, from EEE4117F, EEE4118F, EEE4119F, EEE4114F, EEE4120F, HUB4049F", _ue2
assert "HUB4045F" not in json.dumps(_ua2["candidates"]) and "HUB2005F" not in json.dumps(_ua2["candidates"])
print("UP elective OK")
