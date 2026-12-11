"""HoD report to the FEC (hod_report.py), built from the Department Statistics workbook of made-up students.

Run: python3 tests/test_hod_report.py
"""
import base64, io, json, os, re, sys, zipfile
REPO = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO); sys.path.insert(0, os.path.join(REPO, ".agents/skills/staffadvisor/scripts"))
import advise_student as a
import hod_report as h

here = os.path.dirname(os.path.abspath(__file__))
fixtures = ["synthetic_crs.csv", "synthetic_finalists.csv", "synthetic_supp_renn.csv"]   # made-up students only
crs = "\n".join(open(os.path.join(here, "fixtures", f)).read().strip() for f in fixtures)
tri = json.loads(a.run_browser_cohort_triage(crs, "eoy-exam", ""))["by_id"]
assert len(tri) >= 3, len(tri)
ids = list(tri)
rows = [{"program": t["program"], "decision": "CONT" if k == ids[0] else "", "triage": t} for k, t in tri.items()]
year = max(int((t.get("form_basis") or {}).get("cyear") or 0) for t in tri.values())
stats = a.generate_department_stats_base64(json.dumps({"lens_key": "eoy_exam", "year": year, "rows": rows}))

settings = {"fec_meeting": "Friday 11 December 2026", "head_of_department": "Prof A.B. Example",
            "prepared_by": "C. Example", "source": "EEE_Department_FEC_Statistics_eoy_exam_2026-12-11.xlsx"}
res = json.loads(h.build_report_json(stats, json.dumps(settings), ""))
assert "error" not in res, res
assert res["year"] == year and res["note"] == ""
docx = base64.b64decode(res["docx"])
z = zipfile.ZipFile(io.BytesIO(docx))
names = z.namelist()
doc = z.read("word/document.xml").decode("utf-8")
text = " ".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", doc))
parts = "".join(z.read(n).decode("utf-8") for n in names if re.match(r"word/(document|header\d+|footer\d+)\.xml$", n))

# Every marker of the template is filled, and the settings reach the report
assert not re.search(r"\{\{[A-Z_]+\}\}", parts), re.findall(r"\{\{[A-Z_]+\}\}", parts)
for v in ("Friday 11 December 2026", "Prof A.B. Example", "C. Example", settings["source"]):
    assert v in text, v
# The Faculty's sections, with the Department's own words left to the Department
for sec in ("1. Overview of Departmental Results", "2. End-of-Year Student Performance Summary",
            "3. Qualifiers and Awards", "4. Academic Standing and Progression", "5. Comparative Performance",
            "6. Challenges and Recommendations", "7. Other Matters for Faculty Attention", "Sign-Off"):
    assert sec in text, sec
assert text.count("[TO COMPLETE]") >= 6 and "[TO CONFIRM]" in text
assert f"In {year} the Department reviewed {len(tri)} undergraduate students" in text, text[:600]
# One convener decision recorded, so the notice says the other counts may still change
assert f"Convener decisions were recorded on the FEC page for 1 of the {len(tri)} students" in text
# Word charts with their data, one per graph, and the right content types and relationships
charts = sorted(n for n in names if re.match(r"word/charts/chart\d+\.xml$", n))
assert len(charts) >= 3, charts
ct = z.read("[Content_Types].xml").decode("utf-8")
rels = z.read("word/_rels/document.xml.rels").decode("utf-8")
for n in charts:
    k = re.search(r"(\d+)", n.split("/")[-1]).group(1)
    assert f'PartName="/{n}"' in ct and f'Target="charts/chart{k}.xml"' in rels
    assert f"word/embeddings/hod_chart_data{k}.xlsx" in names
    zipfile.ZipFile(io.BytesIO(z.read(f"word/embeddings/hod_chart_data{k}.xlsx"))).testzip()
    assert "<c:legend>" not in z.read(n).decode("utf-8")   # values on the bars, no legend
# No names, campus IDs or student numbers of the made-up students anywhere in the report
everything = b"".join(z.read(n) for n in names if n.endswith((".xml", ".rels")))
for k, t in tri.items():
    assert k.encode() not in everything, k
codes = {"FCH", "HONS", "SUPP", "RENN", "FECP"}   # made-up names that are also standing codes in the report
for surname, first in re.findall(r'^"([A-Z]+),([A-Z]+)"', crs, re.M):
    for word in {f"{surname},{first}", f"{surname}, {first}", surname, first} - codes:
        assert word.encode() not in everything, word
# House style: no em dashes, semicolons or exclamation marks in the generated text
assert "—" not in text and ";" not in text and "!" not in text

# Last year's workbook fills section 5 (here the same workbook, so the year mismatch is noted)
res2 = json.loads(h.build_report_json(stats, json.dumps(settings), stats))
assert "error" not in res2 and res2["note"] == f"Last year's workbook is for {year}, not {year - 1}.", res2.get("note")
doc2 = zipfile.ZipFile(io.BytesIO(base64.b64decode(res2["docx"]))).read("word/document.xml").decode("utf-8")
assert "No change" in doc2

# A file that is not a Department Statistics workbook gives a plain message, not a traceback
bad = json.loads(h.build_report_json(base64.b64encode(b"not a workbook").decode(), "{}", ""))
assert bad == {"error": "Department Statistics workbook is not an Excel workbook that can be read."}, bad
other = a.generate_progression_form_base64(json.dumps({"lens_key": "eoy_exam", "rows": []}))
bad2 = json.loads(h.build_report_json(other, json.dumps({"source": "form.xlsx"}), ""))
assert bad2["error"].startswith("form.xlsx is not a Department Statistics workbook"), bad2
print("OK")
