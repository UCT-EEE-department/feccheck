"""HoD report to the FEC (hod_report.py), built from the Department Statistics workbook of made-up students.

Run: python3 tests/test_hod_report.py
"""
import base64, io, json, os, re, sys, zipfile
from xml.sax.saxutils import unescape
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
text = " ".join(unescape(t) for t in re.findall(r"<w:t[^>]*>([^<]*)</w:t>", doc))
TITLE_TEXT = "Head of Department Report to the Faculty Examinations Committee"
parts = "".join(z.read(n).decode("utf-8") for n in names if re.match(r"word/(document|header\d+|footer\d+)\.xml$", n))

# Every marker of the template is filled, and the settings reach the report
assert not re.search(r"\{\{[A-Z_]+\}\}", parts), re.findall(r"\{\{[A-Z_]+\}\}", parts)
for v in ("Friday 11 December 2026", "Prof A.B. Example", "C. Example", settings["source"]):
    assert v in text, v
# The sign-off date is the day the report is made, as on the masthead (Robyn, 12 Dec 2026)
assert f"Date {h.long_date()}" in text and text.count(h.long_date()) >= 2, text[-300:]
assert h.long_date(h.dt.date(2026, 12, 2)) == "2 December 2026"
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
# The masthead with the UCT logo is on the first page itself, not in a page header that some viewers leave out
# (Robyn, 11 Dec 2026: "where is the uct logo"), as the kit's PNG, and every picture has an id of its own
assert doc.index("Faculty of Engineering") < doc.index(TITLE_TEXT)
drels = z.read("word/_rels/document.xml.rels").decode("utf-8")
logo = re.search(r'Id="rIdMastheadUct"[^>]*Target="([^"]+)"', drels).group(1)
assert logo.endswith(".png") and "word/" + logo in names and 'title="University of Cape Town"' in doc
assert 'r:embed="rIdMastheadUct"' in doc and 'r:embed="rIdMastheadEee"' in doc
assert not any(b"svgBlip" in z.read(n) or b"<w:drawing>" in z.read(n) for n in names if re.match(r"word/header\d+\.xml$", n))
pic_ids = [i for n in names if re.match(r"word/(document|header\d+|footer\d+)\.xml$", n)
           for i in re.findall(r'<wp:docPr id="(\d+)"', z.read(n).decode("utf-8"))]
assert len(pic_ids) == len(set(pic_ids)) and len(pic_ids) >= 2 + len(charts), pic_ids
# Body text at 1.15 lines (Robyn, 11 Dec 2026), with tables, the footer and the pictures and charts at single spacing
sty = z.read("word/styles.xml").decode("utf-8")
def style_spacing(sid):
    return re.search(r"<w:spacing\b[^>]*/>", re.search(r'<w:style [^>]*w:styleId="%s"[^>]*>(.*?)</w:style>' % sid, sty, re.S).group(1)).group(0)
assert 'w:line="276" w:lineRule="auto"' in style_spacing("Normal"), style_spacing("Normal")
for sid in ("TableText", "RunningFooter"):
    assert 'w:line="240" w:lineRule="auto"' in style_spacing(sid), (sid, style_spacing(sid))
pic_paras = [p for p in re.findall(r"<w:p[ >].*?</w:p>", doc, re.S) if "<w:drawing" in p]
assert len(pic_paras) >= 2 + len(charts) and all('w:line="240" w:lineRule="auto"' in p for p in pic_paras)
# Brand kit: tabular figures in tables, subheads in sentence case
assert 'w14:numSpacing w14:val="tabular"' in doc
assert "Students Coded" not in text

# Numbers with their percentages, as Robyn asked (11 Dec 2026): "12 (34%)" in the tables and on every graph's bars
assert h.pct(1, 8) == "13%" and h.pct(1, 3, 1) == "33.3%" and h.pct(0, 5) == "0%"   # rounded half up, as Excel does
assert h.pct(1, 1000) == "<1%" and h.pct(999, 1000) == ">99%" and h.pct(5, 5) == "100%" and h.pct(1, 0) == "n/a"
assert h.cp(12, 35) == "12 (34%)" and h.cp(0, 35) == "0" and h.cp(3, 0) == "3" and h.cp(1234, 2000) == "1,234 (62%)"
assert h.trend(10, 12, 100, 100) == "Up 2, up 2 percentage points" and h.trend(5, 5) == "No change"
assert h.trend(10, 10, 100, 50) == "No change in number, up 10 percentage points"
assert re.search(r"\b\d+ \(\d+%\)", text), "no table cell shows a number with its percentage"
assert f"In {year} the Department reviewed {len(tri)} undergraduate students" in text
label = re.compile(r"^[\d,]+(?: of [\d,]+)?(?: \([<>]?\d+(?:\.\d)?%\))?$")
for n in charts:
    xml = z.read(n).decode("utf-8")
    texts = re.findall(r"<a:t>([^<]*)</a:t>", xml)
    points = len(re.findall(r"<c:dLbl>", xml))
    assert points and len(texts) == points, (n, points, texts)
    assert all(label.match(t) for t in texts), (n, texts)
    assert any("%" in t for t in texts), (n, texts)
    assert 'wrap="none"' in xml   # a label stays on one line

# The workbook's cells are read as numbers even if a later workbook shows them as text such as "12 (34%)",
# and columns that are not programme codes or TOTAL (such as "EB011 %") are left out
assert h._count("12 (34%)") == 12 and h._count("1,234") == 1234 and h._count(7) == 7 and h._count(None) == 0
assert h._col_key("EB011") == "EB011" and h._col_key("Total") == "TOTAL" and h._col_key("EB011 %") is None
raw = base64.b64decode(stats)
zin = zipfile.ZipFile(io.BytesIO(raw))
rid = re.search(r'<sheet [^>]*name="Standing"[^>]*r:id="([^"]+)"', zin.read("xl/workbook.xml").decode()).group(1)
target = re.search(r'Id="%s"[^>]*Target="([^"]+)"|Target="([^"]+)"[^>]*Id="%s"' % (rid, rid),
                   zin.read("xl/_rels/workbook.xml.rels").decode())
part = (target.group(1) or target.group(2)).lstrip("/")
part = part if part.startswith("xl/") else "xl/" + part


def as_text(m):
    col, attrs, v = m.group(1), m.group(3).replace(' t="n"', ""), m.group(4)
    if col == "A" or " t=" in attrs:
        return m.group(0)
    return f'<c r="{col}{m.group(2)}"{attrs} t="inlineStr"><is><t>{v} (50%)</t></is></c>'


buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zout:
    for item in zin.namelist():
        data = zin.read(item)
        if item == part:
            data, k = re.subn(r'<c r="([A-Z]+)(\d+)"([^>]*)><v>(\d+)</v></c>', as_text, data.decode())
            data = data.encode()
            assert data.count(b"(50%)") >= 9, data.count(b"(50%)")   # the counts are now text
        zout.writestr(item, data)
plain, texty = h.load_stats(raw), h.load_stats(buf.getvalue())
assert texty["cats"] == plain["cats"] and texty["total"] == plain["total"] and texty["programmes"] == plain["programmes"]
assert any(v for d in texty["cats"].values() for v in d.values())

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
