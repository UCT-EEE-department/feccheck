"""
Synthetic (zero-PII) regression tests for UCT CRS CSV export format variants.

Verifies that both Python (`crs_parser.py` + `fec_check.py`) and browser JS
(`docs/fec.js`, `docs/app.js`) parse all known Crystal Reports / Excel CRS
export dialects identically:
  1. Standard quoted name ("DOE,JANE",ABCDEF001,...) — Dec 2026 CRS style
  2. Unquoted name + trailing semicolons (DOE,JANE,ABCDEF001,...;;) — Mar/Jun 2026 style
  3. Whole-line wrapped quotes + doubled inner quotes ("DOE,""JANE"",ABCDEF001,...";)
  4. UTF-8 BOM + Leave of Absence footer line after Passed:
  5. Completed (this Term) QUAL exclusion + DJPP combined ODR code mapping
"""

import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from crs_parser import parsecrsinput
from fec_check import FECCheck


DIALECT_SAMPLES = {
    "dec2026_quoted_name": "\n".join([
        '"DOE,JANE",ABCDEF001,1000001,EB009,/,EB009EEE01, 0,Second Yr,Second Yr,Finalist,     1',
        '2026,R,EB009,BScEng in Electrical Eng,Second Yr,CONT,EB009EEE01,,,,,132,132,  0,  0,132,132,132,72.00,72.00,72.00',
        ',MAM1020F,72,2+, 18.0, 18.0,Mathematics 1A,,EEE1008F,68,2-, 12.0, 12.0,Electrical Engineering A',
        'Course Counts (Current Programme):,Passed:, 2.00,,,,',
    ]),
    "june2026_unquoted_semicolons": "\n".join([
        'DOE,JANE,ABCDEF001,1000001,EB009,/,EB009EEE01, 0,Second Yr,Second Yr,Finalist;;',
        '2026,R,EB009,BScEng in Electrical Eng,Second Yr,CONT,EB009EEE01,,,,,132,132,  0,  0,132,132,132,72.00,72.00,72.00;;',
        ',MAM1020F,72,2+, 18.0, 18.0,Mathematics 1A,,EEE1008F,68,2-, 12.0, 12.0,Electrical Engineering A;;',
        'Course Counts (Current Programme):,Passed:, 2.00,,,,;;',
    ]),
    "whole_line_wrapped_doubled_quotes": "\n".join([
        '"DOE,""JANE"",ABCDEF001,1000001,EB009,/,EB009EEE01, 0,Second Yr,Second Yr,Finalist";',
        '"2026,R,EB009,BScEng in Electrical Eng,Second Yr,CONT,EB009EEE01,,,,,132,132,  0,  0,132,132,132,72.00,72.00,72.00";',
        '",MAM1020F,72,2+, 18.0, 18.0,Mathematics 1A,,EEE1008F,68,2-, 12.0, 12.0,Electrical Engineering A";',
        '"Course Counts (Current Programme):,Passed:, 2.00,,,,";',
    ]),
    "bom_crlf_and_loa": "\ufeff" + "\r\n".join([
        '"DOE,JANE",ABCDEF001,1000001,EB011,/,EB011EEE05, 0,First Year,First Year,,     1',
        '2026,R,EB011,BSc Eng in Mechatronics,First Year,LEAV,EB011EEE05,,,,, 96,  0,  0,  0, 96,  0,  0,     ,     ,',
        ',MAM1020F,LOA,LOA,     , 18.0,Mathematics 1A,,EEE1008F,LOA,LOA,     , 12.0,Electrical Engineering A',
        'Course Counts (Current Programme):,Passed:, 0.00,,,,',
        'Leave of Absence as of,2026-08-03',
    ]),
}


def test_python_crs_dialects():
    for name, text in DIALECT_SAMPLES.items():
        enc = "utf-8" if name == "bom_crlf_and_loa" else "latin-1"
        with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding=enc, delete=False) as tf:
            tf.write(text)
            path = tf.name
        try:
            stinfo, _ = parsecrsinput(path)
            assert len(stinfo) == 1, f"{name}: expected 1 student, got {len(stinfo)}"
            rec = stinfo[0]
            assert rec["sinfo"][1].strip() == "ABCDEF001", f"{name}: bad campus id {rec['sinfo']}"
            assert rec["sinfo"][3].strip() in ("EB009", "EB011"), f"{name}: bad prog {rec['sinfo']}"
            assert len(rec["srec"]) == 2, f"{name}: expected 2 courses, got {len(rec['srec'])}"
            feco = FECCheck(stinfo, phase="eoy-exam")
            assert len(feco.stinfo) == 1, f"{name}: FECCheck filtered out student"
            res = feco.genfecdecision(feco.stinfo[0])
            if name == "bom_crlf_and_loa":
                assert res["pc"] == "LEAV", f"{name}: expected LEAV, got {res['pc']}"
            else:
                assert res["pc"] in ("CONT", "RENN"), f"{name}: unexpected pc {res['pc']}"
                assert res["pcs"]["ccrp"] == 30.0, f"{name}: expected 30.0 cr, got {res['pcs']['ccrp']}"
        finally:
            if os.path.exists(path):
                os.remove(path)


def test_completed_and_djpp():
    csv_text = "\n".join([
        '"GRAD,DONE",ABCDEF002,1000002,EB009,/,EB009EEE01, 0,Fourth Yr,Fourth Yr,Completed (this Term),     1',
        '2026,R,EB009,BScEng in Electrical Eng,Fourth Yr,QUAL,EB009EEE01,,,,, 16, 16,560,560,576,576,576,70.00,70.00,70.00',
        ',EEE4022S,70,2+, 40.0, 40.0,Research Project',
        'Course Counts (Current Programme):,Passed:, 1.00,,,,',
        '"HOLD,DISC",ABCDEF003,1000003,EB022,/,EB022EEE02, 0,Second Yr,Second Yr,,     2',
        '2026,R,EB022,BScEng in Elec & Computer Eng,Second Yr,DJPP,EB022EEE02,,,,,132, 30,  0,  0,132, 30, 30,40.00,40.00,40.00',
        ',MAM1020F,35,F,     , 18.0,Mathematics 1A,,EEE1008F,55,3, 12.0, 12.0,Electrical Engineering A',
        'Course Counts (Current Programme):,Passed:, 1.00,,,,',
    ])
    with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
        tf.write(csv_text)
        path = tf.name
    try:
        stinfo, _ = parsecrsinput(path)
        assert len(stinfo) == 2
        feco = FECCheck(stinfo, phase="eoy-exam")
        assert feco.completed_excluded == 1
        assert len(feco.stinfo) == 1
        res = feco.genfecdecision(feco.stinfo[0])
        assert res["pc"] == "RENN"
        assert res["djpp_flag"] is True
        assert res["odr_pc"] == "DJPR"
    finally:
        if os.path.exists(path):
            os.remove(path)


def test_js_parse_csv_row():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for js_rel in ("docs/fec.js", "docs/app.js"):
        js_path = os.path.join(repo_root, js_rel)
        node_script = """
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/function parseCsvRow\\(line\\) \\{[\\s\\S]*?\\n\\}/);
if (!m) process.exit(2);
eval(m[0]);
const cidRe = /^[A-Z]{6}[0-9]{3}$/;
const samples = JSON.parse(process.argv[2]);
for (const [name, text] of Object.entries(samples)) {
  let found = false;
  for (const rawLine of text.split(/\\r?\\n/)) {
    let cleaned = rawLine.replace(/^\\uFEFF/, '').replace(/""(.*?)""/g, '"$1"').trim().replace(/;+$/, '');
    if (cleaned.startsWith('"') && cleaned.endsWith('"') && !cleaned.includes('","')) cleaned = cleaned.slice(1, -1);
    if (!cleaned) continue;
    const row = parseCsvRow(cleaned);
    const cidIdx = (row.length > 1 && cidRe.test((row[1] || '').trim())) ? 1 : ((row.length > 2 && cidRe.test((row[2] || '').trim())) ? 2 : -1);
    if (cidIdx !== -1) {
      if ((row[cidIdx] || '').trim() !== 'ABCDEF001') process.exit(3);
      found = true;
    }
  }
  if (!found) process.exit(4);
}
console.log('JS OK:', process.argv[1]);
"""
        import json
        proc = subprocess.run(
            ["node", "-e", node_script, js_path, json.dumps(DIALECT_SAMPLES)],
            capture_output=True, text=True, check=True,
        )
        assert "JS OK" in proc.stdout


if __name__ == "__main__":
    test_python_crs_dialects()
    test_completed_and_djpp()
    test_js_parse_csv_row()
    print("ALL SYNTHETIC CRS FORMAT REGRESSION TESTS PASSED!")
