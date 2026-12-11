#!/usr/bin/env python3
"""Make the Head of Department report to the Faculty Examinations Committee (FEC).

The report follows the Faculty's HoD report template (sections 1 to 7) in the Department's brand
(the UCT EEE brand kit's Word template, hod_report_template.docx). Every table and graph is filled
from the FEC page's Department Statistics workbook (EEE_Department_FEC_Statistics_*.xlsx). The
narrative fields that need the Department's own judgement (challenges, recommendations, other
matters) are left marked [TO COMPLETE], and facts the workbook does not hold (postgraduate figures,
names) are marked [TO CONFIRM].

Python 3 standard library only, so it runs in the FEC page's Pyodide (the HoD Report button calls
build_report_json) and on any Mac from the command line. The statistics workbook holds counts only,
and so does the report: no names, student numbers or marks.

Usage:
  python3 hod_report.py [STATS.xlsx] [--previous LAST_YEARS_STATS.xlsx] [--out REPORT.docx]

With no STATS.xlsx, the newest EEE_Department_FEC_Statistics_*.xlsx in your Downloads folder or in
this folder is used. A statistics workbook for the year before, found in the same places, fills the
comparison in section 5. Settings (Department, Head of Department, meeting date, who prepared it)
come from hod_report_settings.json beside this script.
"""
import argparse
import base64
import datetime as dt
import glob
import io
import json
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape, quoteattr

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "hod_report_template.docx")
SETTINGS = os.path.join(HERE, "hod_report_settings.json")
STATS_GLOB = "EEE_Department_FEC_Statistics_*.xlsx"
TITLE = "Head of Department Report to the Faculty Examinations Committee"

# Brand kit colours (UCT EEE brand kit, BRAND.md): chart series in this order.
SERIES = ["0098DB", "003C69", "09802D", "72808A"]
GREY, SOFT, BLACK, HAIR = "42454F", "72808A", "1E1E1E", "C7CCD0"

PROG_NAMES = {
    "EB009": "Electrical Engineering", "EB809": "Electrical Engineering (ASPECT)",
    "EB011": "Mechatronics", "EB811": "Mechatronics (ASPECT)",
    "EB022": "Electrical and Computer Engineering", "EB822": "Electrical and Computer Engineering (ASPECT)",
}
CATEGORIES = [  # key, label in the report, short label for graphs
    ("QUAL", "Qualifies (QUAL)", "Qualifies (QUAL)"),
    ("CONT", "Good academic standing (CONT)", "Good standing (CONT)"),
    ("QUAS", "Will qualify subject to a pass in a deferred or supplementary examination (QUAS)", "Qualifies if supp passed (QUAS)"),
    ("SUPP", "Outcome depends on supplementary or deferred results (SUPP)", "Depends on supps (SUPP)"),
    ("FECP", "Conditional on supplementary or deferred results (FECP)", "Conditional (FECP)"),
    ("FECR", "Referred to the FEC for review or concession (FECR/FECC)", "FEC review (FECR)"),
    ("RENN", "Recommended for exclusion, readmission required (RENN)", "Exclusion (RENN)"),
    ("LEAV", "Leave of absence (LEAV and L codes)", "Leave of absence (LEAV)"),
    ("OTHER", "Other or not yet decided", "Not yet decided"),
]
TBC, TODO = "[TO CONFIRM]", "[TO COMPLETE]"


class ReportError(Exception):
    """A problem with the input that the user can fix (wrong file, missing sheet)."""


# ----------------------------------------------------------------------------- reading the workbook
NS_X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
NS_P = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _col(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _num(text):
    try:
        f = float(text)
    except (TypeError, ValueError):
        return text
    return int(f) if f.is_integer() else f


def read_xlsx(source):
    """{sheet name: [[cell, ...], ...]} with plain values, using only the standard library.
    source is a path or the workbook's bytes."""
    with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(NS_X + "si"):
                shared.append("".join(t.text or "" for t in si.iter(NS_X + "t")))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = {r.get("Id"): r.get("Target") for r in rels.findall(NS_P + "Relationship")}
        sheets = {}
        for sh in ET.fromstring(z.read("xl/workbook.xml")).find(NS_X + "sheets"):
            t = target[sh.get(NS_R + "id")].lstrip("/")
            part = t if t.startswith("xl/") else "xl/" + t
            rows, auto = {}, 0
            for row in ET.fromstring(z.read(part)).iter(NS_X + "row"):
                auto = int(row.get("r") or auto + 1)
                for i, c in enumerate(row.findall(NS_X + "c")):
                    kind, v = c.get("t", "n"), c.find(NS_X + "v")
                    if kind == "s":
                        val = shared[int(v.text)]
                    elif kind == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter(NS_X + "t"))
                    elif kind in ("str", "e"):
                        val = v.text if v is not None else ""
                    elif kind == "b":
                        val = v is not None and v.text == "1"
                    else:
                        val = _num(v.text) if v is not None and v.text is not None else None
                    rows.setdefault(auto, {})[_col(c.get("r")) if c.get("r") else i] = val
            grid = []
            for r in range(1, (max(rows) if rows else 0) + 1):
                cells = rows.get(r, {})
                grid.append([cells.get(i) for i in range((max(cells) + 1) if cells else 0)])
            sheets[sh.get("name")] = grid
    return sheets


def _text(v):
    return "" if v is None else str(v).strip()


def _table(grid, first, start=0):
    """The table whose header row starts with `first`: (header, rows, index after it)."""
    for i in range(start, len(grid)):
        filled = [c for c in (grid[i] or []) if _text(c)]
        if len(filled) >= 2 and _text(grid[i][0]).lower().startswith(first.lower()):
            head = [_text(c) for c in grid[i]]
            body, j = [], i + 1
            while j < len(grid) and grid[j] and _text(grid[j][0]):
                body.append(grid[j])
                j += 1
            return head, body, j
    return None, [], len(grid)


def _row_dict(head, row):
    return {head[k]: (row[k] if k < len(row) and row[k] not in (None, "") else 0) for k in range(1, len(head)) if head[k]}


HEADLINE_KEYS = [  # key, test on the lower-cased label in the Headlines sheet
    ("students", lambda s: s.startswith("undergraduate students reviewed")),
    ("qual", lambda s: s.startswith("qualify (qual)")),
    ("fch", lambda s: "first-class honours" in s or "first class honours" in s),
    ("hons", lambda s: "of whom honours" in s),
    ("good", lambda s: s.startswith("qualify or continue")),
    ("cr_reg", lambda s: s.startswith("credits registered")),
    ("cr_pass", lambda s: s.startswith("credits passed")),
    ("passed_all", lambda s: s.startswith("students who passed every course")),
    ("supps", lambda s: "supplementary or deferred examinations pending" in s),
    ("aa", lambda s: "additional assessment" in s),
    ("np1", lambda s: "n+1" in s),
    ("racc_total", lambda s: s.startswith("coded racc")),
    ("racc_cont", lambda s: "of whom cont" in s),
    ("decided", lambda s: "convener decision" in s or "convenor decision" in s),
    ("not_processed", lambda s: "not yet processed" in s),
]


def _category_key(label):
    m = re.search(r"\(([A-Z]+)(?:/[A-Z]+)?\)\s*$", label)
    if m and m.group(1) in [k for k, _, _ in CATEGORIES]:
        return m.group(1)
    low = label.lower()
    if low.startswith("leave of absence"):
        return "LEAV"
    if low.startswith("other"):
        return "OTHER"
    return None


def load_stats(source, name=None):
    """The counts in a Department Statistics workbook (a path, or its bytes with a name for the report)."""
    if isinstance(source, (bytes, bytearray)):
        label = name or "Department Statistics workbook"
    else:
        if not os.path.exists(source):
            raise ReportError(f"Cannot find {source}.")
        label = name or os.path.basename(source)
    try:
        sheets = read_xlsx(source)
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        raise ReportError(f"{label} is not an Excel workbook that can be read.")
    missing = [s for s in ("Standing", "Headlines") if s not in sheets]
    if missing:
        raise ReportError(f"{label} is not a Department Statistics workbook from the FEC page "
                          f"(no {', '.join(missing)} sheet).")
    st = {"file": label}
    standing = sheets["Standing"]
    m = re.search(r"(20\d\d)", _text(standing[0][0]) if standing and standing[0] else "")
    st["year"] = int(m.group(1)) if m else None
    head, body, _ = _table(standing, "Category")
    if not head:
        raise ReportError(f"The Standing sheet of {label} has no table starting with 'Category'.")
    st["programmes"] = [h for h in head[1:] if h and h.upper() != "TOTAL"]
    st["cats"], st["total"] = {}, {}
    for row in body:
        label = _text(row[0])
        if label.lower() == "total":
            st["total"] = _row_dict(head, row)
            continue
        key = _category_key(label)
        if key:
            st["cats"][key] = _row_dict(head, row)
    for key, _, _ in CATEGORIES:
        st["cats"].setdefault(key, {})
    head, body, _ = _table(sheets["Headlines"], "Measure")
    st["h"] = {}
    for row in body:
        label = _text(row[0]).lower()
        for key, test in HEADLINE_KEYS:
            if key not in st["h"] and test(label):
                st["h"][key] = _row_dict(head, row)
                break
        if st["year"] is None:
            m = re.search(r"this year \((20\d\d)\)", label)
            if m:
                st["year"] = int(m.group(1))
    if not st["total"]:
        st["total"] = st["h"].get("students", {})
    st["levels"] = {}
    if "Levels" in sheets:
        head, body, _ = _table(sheets["Levels"], "Programme")
        for row in body:
            code = _text(row[0]).split(" ")[0]
            st["levels"][code] = {h: (row[k] if k < len(row) and row[k] else 0) for k, h in enumerate(head) if k and h}
    st["handbook_year"] = None
    for row in sheets.get("Notes", []):
        m = re.search(r"(20\d\d) EBE Handbook", _text(row[0]) if row else "")
        if m:
            st["handbook_year"] = int(m.group(1))
            break
    st["racc"] = None
    if "RACC last year" in sheets:
        g = sheets["RACC last year"]
        head, body, nxt = _table(g, "Code for")
        now = {}
        if head:
            for row in body:
                if _text(row[0]).lower() != "total":
                    now[_text(row[0])] = _row_dict(head, row)
        head2, body2, _ = _table(g, "Code for", nxt)
        before = {_text(r[0]): _row_dict(head2, r) for r in body2} if head2 else {}
        st["racc"] = {"now": now, "before": before,
                      "progs": [h for h in (head or [])[1:] if h and h.upper() != "TOTAL"]}
    return st


def V(d, prog="TOTAL"):
    v = (d or {}).get(prog, 0)
    return v if isinstance(v, (int, float)) else 0


def stats_year(path):
    try:
        return load_stats(path)["year"]
    except Exception:
        return None


# ----------------------------------------------------------------------------- words and numbers
def n_(x):
    x = int(round(x)) if isinstance(x, float) and float(x).is_integer() else x
    return f"{x:,}" if isinstance(x, int) else f"{x:,.1f}"


def pct(a, b):
    return f"{100.0 * a / b:.1f}%" if b else "n/a"


def plural(n, one, many=None):
    return f"{n_(n)} {one if n == 1 else (many or one + 's')}"


def vb(n, one, many):
    """The number with its verb: 1 qualifies, 2 qualify."""
    return f"{n_(n)} {one if n == 1 else many}"


def join(items):
    items = [i for i in items if i]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def by_prog(st, d, fmt=None, skip_zero=False):
    parts = []
    for p in st["programmes"]:
        v = V(d, p)
        if skip_zero and not v:
            continue
        parts.append(f"{p} {fmt(v) if fmt else n_(v)}")
    return join(parts)


def change(a, b, points=False):
    if a is None or b is None:
        return ""
    diff = round(b - a, 1)
    if not diff:
        return "No change"
    unit = " percentage points" if points else ""
    return f"{'Up' if diff > 0 else 'Down'} {n_(abs(diff))}{unit}"


# ----------------------------------------------------------------------------- Word document parts
def mm(v):
    return int(round(v * 1440 / 25.4))


def runs(text, bold=False, semi=False):
    """Text as runs, with [TO CONFIRM] and [TO COMPLETE] markers in the Placeholder Text style."""
    out = []
    for part in re.split(r"(\[TO (?:CONFIRM|COMPLETE)[^\]]*\])", text):
        if not part:
            continue
        rpr = ""
        if part.startswith("[TO "):
            rpr = '<w:rStyle w:val="PlaceholderText"/>'
        if semi:
            rpr += ('<w:rFonts w:ascii="Montserrat SemiBold" w:hAnsi="Montserrat SemiBold" w:cs="Montserrat SemiBold"/>'
                    f'<w:color w:val="{BLACK}"/>')
        elif bold:
            rpr += "<w:b/>"
        out.append(f'<w:r>{"<w:rPr>" + rpr + "</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{escape(part)}</w:t></w:r>')
    return "".join(out)


def para(text, style=None, keep_next=False, before=None, after=None):
    ppr = ""
    if style:
        ppr += f'<w:pStyle w:val="{style}"/>'
    if keep_next:
        ppr += "<w:keepNext/>"
    if before is not None or after is not None:
        ppr += f'<w:spacing{"" if before is None else f" w:before={quoteattr(str(before))}"}{"" if after is None else f" w:after={quoteattr(str(after))}"}/>'
    return f'<w:p>{"<w:pPr>" + ppr + "</w:pPr>" if ppr else ""}{runs(text)}</w:p>'


def table(rows, widths, header=True, keep=False):
    """The UCT table of the brand kit: a rule above and below, hairlines between rows, heading row in SemiBold.
    A row with fewer cells than columns lets its last cell span the rest. keep holds the table (and its caption)
    together on one page."""
    tw = [mm(w) for w in widths]
    rule = f'w:val="single" w:sz="8" w:space="0" w:color="{SOFT}"'
    borders = (f'<w:tblBorders><w:top {rule}/><w:left w:val="nil"/><w:bottom {rule}/><w:right w:val="nil"/>'
               f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{HAIR}"/><w:insideV w:val="nil"/></w:tblBorders>')
    xml = [f'<w:tbl><w:tblPr><w:tblStyle w:val="UCTTable"/><w:tblW w:w="{sum(tw)}" w:type="dxa"/>{borders}'
           '<w:tblLayout w:type="fixed"/><w:tblLook w:val="0420" w:firstRow="1" w:lastRow="0" w:firstColumn="0" '
           'w:lastColumn="0" w:noHBand="1" w:noVBand="1"/></w:tblPr><w:tblGrid>'
           + "".join(f'<w:gridCol w:w="{w}"/>' for w in tw) + "</w:tblGrid>"]
    mar = (f'<w:tcMar><w:top w:w="{mm(0.8)}" w:type="dxa"/><w:left w:w="{mm(1.5)}" w:type="dxa"/>'
           f'<w:bottom w:w="{mm(0.8)}" w:type="dxa"/><w:right w:w="{mm(1.5)}" w:type="dxa"/></w:tcMar>')
    ppr = '<w:pPr><w:pStyle w:val="TableText"/>' + ("<w:keepNext/>" if keep else "") + "</w:pPr>"
    for i, row in enumerate(rows):
        head = header and i == 0
        xml.append("<w:tr><w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if head else "") + "</w:trPr>")
        col = 0
        for j, cell in enumerate(row):
            span = len(tw) - col if j == len(row) - 1 else 1
            gs = f'<w:gridSpan w:val="{span}"/>' if span > 1 else ""
            tcb = f"<w:tcBorders><w:bottom {rule}/></w:tcBorders>" if head else ""
            xml.append(f'<w:tc><w:tcPr><w:tcW w:w="{sum(tw[col:col + span])}" w:type="dxa"/>{gs}{tcb}{mar}</w:tcPr>'
                       f'<w:p>{ppr}{runs(_text(cell), semi=head)}</w:p></w:tc>')
            col += span
        xml.append("</w:tr>")
    xml.append("</w:tbl>")
    return "".join(xml)


def txpr(sz=800, color=GREY, bold=False):
    return (f'<c:txPr><a:bodyPr/><a:lstStyle/><a:p><a:pPr><a:defRPr sz="{sz}" b="{1 if bold else 0}">'
            f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill><a:latin typeface="Montserrat"/>'
            '<a:cs typeface="Montserrat"/></a:defRPr></a:pPr><a:endParaRPr lang="en-GB"/></a:p></c:txPr>')


def _col_letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def mini_xlsx(cats, series):
    """The chart's data as a small workbook embedded in the report, so Word's Edit Data works."""
    def cell(ref, v):
        if isinstance(v, (int, float)):
            return f'<c r="{ref}"><v>{v}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(_text(v))}</t></is></c>'
    rows = ['<row r="1">' + cell("A1", "") + "".join(cell(f"{_col_letter(k + 1)}1", s["name"]) for k, s in enumerate(series)) + "</row>"]
    for i, c in enumerate(cats):
        r = i + 2
        rows.append(f'<row r="{r}">' + cell(f"A{r}", c) + "".join(cell(f"{_col_letter(k + 1)}{r}", s["values"][i]) for k, s in enumerate(series)) + "</row>")
    parts = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="1"><font><sz val="11"/><name val="Montserrat"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',
        "xl/worksheets/sheet1.xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + "".join(rows) + "</sheetData></worksheet>",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def chart_xml(cats, series, horizontal=True, label_format="0", legend=None, gap=60):
    """A Word bar chart in the brand colours, with values on the bars and no value axis."""
    n = len(cats)
    sers = []
    for k, s in enumerate(series):
        col = _col_letter(k + 1)
        colour = s.get("colour") or SERIES[k % len(SERIES)]
        dpts = "".join(
            f'<c:dPt><c:idx val="{i}"/><c:invertIfNegative val="0"/><c:bubble3D val="0"/>'
            f'<c:spPr><a:solidFill><a:srgbClr val="{c}"/></a:solidFill></c:spPr></c:dPt>'
            for i, c in sorted((s.get("point_colours") or {}).items()))
        str_pts = "".join(f'<c:pt idx="{i}"><c:v>{escape(_text(c))}</c:v></c:pt>' for i, c in enumerate(cats))
        num_pts = "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(s["values"]) if v is not None)
        sers.append(
            f'<c:ser><c:idx val="{k}"/><c:order val="{k}"/>'
            f'<c:tx><c:strRef><c:f>Sheet1!${col}$1</c:f><c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>{escape(s["name"])}</c:v></c:pt></c:strCache></c:strRef></c:tx>'
            f'<c:spPr><a:solidFill><a:srgbClr val="{colour}"/></a:solidFill><a:ln><a:noFill/></a:ln></c:spPr>'
            f'<c:invertIfNegative val="0"/>{dpts}'
            f'<c:dLbls><c:numFmt formatCode={quoteattr(label_format)} sourceLinked="0"/><c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>'
            f'{txpr(800, BLACK)}<c:dLblPos val="outEnd"/><c:showLegendKey val="0"/><c:showVal val="1"/><c:showCatName val="0"/>'
            '<c:showSerName val="0"/><c:showPercent val="0"/><c:showBubbleSize val="0"/></c:dLbls>'
            f'<c:cat><c:strRef><c:f>Sheet1!$A$2:$A${n + 1}</c:f><c:strCache><c:ptCount val="{n}"/>{str_pts}</c:strCache></c:strRef></c:cat>'
            f'<c:val><c:numRef><c:f>Sheet1!${col}$2:${col}${n + 1}</c:f><c:numCache><c:formatCode>General</c:formatCode>'
            f'<c:ptCount val="{n}"/>{num_pts}</c:numCache></c:numRef></c:val></c:ser>')
    show_legend = legend if legend is not None else len(series) > 1
    line = f'<c:spPr><a:ln w="6350"><a:solidFill><a:srgbClr val="{SOFT}"/></a:solidFill></a:ln></c:spPr>'
    top = max([v for s in series for v in s["values"] if isinstance(v, (int, float))] or [1])
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<c:date1904 val="0"/><c:lang val="en-GB"/><c:roundedCorners val="0"/>'
        '<c:chart><c:autoTitleDeleted val="1"/><c:plotArea><c:layout/>'
        f'<c:barChart><c:barDir val="{"bar" if horizontal else "col"}"/><c:grouping val="clustered"/><c:varyColors val="0"/>'
        + "".join(sers) +
        f'<c:gapWidth val="{gap}"/>' + ('<c:overlap val="-5"/>' if len(series) > 1 else "") +
        '<c:axId val="50010001"/><c:axId val="50010002"/></c:barChart>'
        '<c:catAx><c:axId val="50010001"/>'
        f'<c:scaling><c:orientation val="{"maxMin" if horizontal else "minMax"}"/></c:scaling><c:delete val="0"/>'
        f'<c:axPos val="{"l" if horizontal else "b"}"/><c:numFmt formatCode="General" sourceLinked="0"/>'
        f'<c:majorTickMark val="none"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>{line}{txpr(800)}'
        '<c:crossAx val="50010002"/><c:crosses val="autoZero"/><c:auto val="1"/><c:lblAlgn val="ctr"/>'
        '<c:lblOffset val="100"/><c:noMultiLvlLbl val="0"/></c:catAx>'
        '<c:valAx><c:axId val="50010002"/>'
        f'<c:scaling><c:orientation val="minMax"/><c:max val="{top * 1.15:.2f}"/><c:min val="0"/></c:scaling><c:delete val="1"/>'
        f'<c:axPos val="{"b" if horizontal else "l"}"/><c:numFmt formatCode="General" sourceLinked="0"/>'
        '<c:majorTickMark val="none"/><c:minorTickMark val="none"/><c:tickLblPos val="nextTo"/>'
        '<c:crossAx val="50010001"/><c:crosses val="autoZero"/><c:crossBetween val="between"/></c:valAx>'
        '<c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr></c:plotArea>'
        + (f'<c:legend><c:legendPos val="b"/><c:overlay val="0"/>{txpr(800)}</c:legend>' if show_legend else "")
        + '<c:plotVisOnly val="1"/><c:dispBlanksAs val="gap"/></c:chart>'
        '<c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>'
        f'{txpr(800)}<c:externalData r:id="rId1"><c:autoUpdate val="0"/></c:externalData></c:chartSpace>')


class Report:
    def __init__(self):
        self.body, self.charts, self.figures, self.tables = [], [], 0, 0

    def add(self, xml):
        self.body.append(xml)

    def p(self, text, **kw):
        self.add(para(text, **kw))

    def h1(self, text):
        self.add(para(text, "Heading1"))

    def h2(self, text):
        self.add(para(text, "Heading2"))

    def table(self, rows, widths, header=True, caption=None, keep=False):
        self.add(table(rows, widths, header, keep))
        if caption:
            self.tables += 1
            self.add(para(f"Table {self.tables}. {caption}", "Caption"))
        else:
            self.add(para("", after=0, before=0))   # Word needs a paragraph between tables

    def chart(self, cats, series, caption, alt, horizontal=True, label_format="0", height_mm=None, legend=None):
        k = len(self.charts) + 1
        self.charts.append({"xml": chart_xml(cats, series, horizontal, label_format, legend),
                            "xlsx": mini_xlsx(cats, series)})
        if height_mm is None:
            per = 4.6 * len(series) + 2.4 if horizontal else 0
            height_mm = max(40, 16 + len(cats) * per) if horizontal else 70
            if len(series) > 1:
                height_mm += 8
        cx, cy = int(170 * 36000), int(height_mm * 36000)
        self.figures += 1
        self.add(
            '<w:p><w:pPr><w:keepNext/><w:spacing w:before="160" w:after="0"/></w:pPr><w:r><w:drawing>'
            f'<wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="{cx}" cy="{cy}"/>'
            f'<wp:effectExtent l="0" t="0" r="0" b="0"/><wp:docPr id="{4000 + k}" name="Figure {self.figures}" descr={quoteattr(alt)}/>'
            '<wp:cNvGraphicFramePr/><a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
            '<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:id="rIdHodChart{k}"/>'
            '</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')
        self.add(para(f"Figure {self.figures}. {caption}", "Caption"))

    def render(self, template, fields):
        """The report as .docx bytes, from the template (a path or its bytes)."""
        if isinstance(template, (bytes, bytearray)):
            template = io.BytesIO(template)
        with zipfile.ZipFile(template) as zin:
            files = {n: zin.read(n) for n in zin.namelist()}
        doc = files["word/document.xml"].decode("utf-8")
        m = re.search(r"<w:p>(?:(?!</w:p>).)*?\{\{BODY\}\}(?:(?!</w:p>).)*?</w:p>", doc, re.S)
        if not m:
            raise ReportError("The report template has no {{BODY}} marker.")
        doc = doc[:m.start()] + "".join(self.body) + para("") + doc[m.end():]
        for part in [n for n in files if n == "word/document.xml" or re.match(r"word/(header|footer)\d+\.xml$", n)]:
            xml = doc if part == "word/document.xml" else files[part].decode("utf-8")
            for key, val in fields.items():
                xml = xml.replace("{{" + key + "}}", escape(val))
            files[part] = xml.encode("utf-8")
        ct = files["[Content_Types].xml"].decode("utf-8")
        rels = files["word/_rels/document.xml.rels"].decode("utf-8")
        if 'Extension="xlsx"' not in ct:
            ct = ct.replace("</Types>", '<Default Extension="xlsx" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"/></Types>')
        for k, c in enumerate(self.charts, 1):
            files[f"word/charts/chart{k}.xml"] = c["xml"].encode("utf-8")
            files[f"word/embeddings/hod_chart_data{k}.xlsx"] = c["xlsx"]
            files[f"word/charts/_rels/chart{k}.xml.rels"] = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/package" '
                f'Target="../embeddings/hod_chart_data{k}.xlsx"/></Relationships>').encode("utf-8")
            ct = ct.replace("</Types>", f'<Override PartName="/word/charts/chart{k}.xml" ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/></Types>')
            rels = rels.replace("</Relationships>", f'<Relationship Id="rIdHodChart{k}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/chart" Target="charts/chart{k}.xml"/></Relationships>')
        files["[Content_Types].xml"] = ct.encode("utf-8")
        files["word/_rels/document.xml.rels"] = rels.encode("utf-8")
        core = files["docProps/core.xml"].decode("utf-8")
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        core = re.sub(r"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)", r"\g<1>" + stamp + r"\g<2>", core)
        files["docProps/core.xml"] = core.encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", files.pop("[Content_Types].xml"))
            for name, data in files.items():
                z.writestr(name, data)
        return buf.getvalue()

    def save(self, template, out, fields):
        data = self.render(template, fields)
        tmp = out + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, out)


# ----------------------------------------------------------------------------- the report
def count_words(n, one):
    words = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    return f"{words[n] if 0 <= n < 10 else n_(n)} {one if n == 1 else one + 's'}"


def build(st, prev, settings):
    r = Report()
    year = st["year"] or dt.date.today().year
    N = V(st["total"])
    C = {k: st["cats"].get(k, {}) for k, _, _ in CATEGORIES}
    h = st["h"]
    qual, cont, quas, supp, fecp = V(C["QUAL"]), V(C["CONT"]), V(C["QUAS"]), V(C["SUPP"]), V(C["FECP"])
    fecr, renn, leav, other = V(C["FECR"]), V(C["RENN"]), V(C["LEAV"]), V(C["OTHER"])
    fch, hons = V(h.get("fch")), V(h.get("hons"))
    cr_reg, cr_pass = V(h.get("cr_reg")), V(h.get("cr_pass"))
    passed_all, supps, aa, np1 = V(h.get("passed_all")), V(h.get("supps")), V(h.get("aa")), V(h.get("np1"))
    racc_total, racc_cont = V(h.get("racc_total")), V(h.get("racc_cont"))
    decided = V(h.get("decided"))
    good = qual + cont
    progs = st["programmes"]
    handbook = f"EBE Handbook {st['handbook_year']}" if st.get("handbook_year") else "EBE Handbook"

    # Particulars
    r.table([
        ["FEC meeting", settings.get("fec_meeting") or TBC],
        ["Department", settings.get("department") or "Electrical Engineering"],
        ["Head of Department", settings.get("head_of_department") or TBC],
        ["Prepared by", settings.get("prepared_by") or TBC],
        ["Programmes", join(f"{p} {PROG_NAMES.get(p, '')}".strip() for p in progs)],
        ["Source", f"Department Statistics from the FEC page ({st['file']}). Counts only, before supplementary and "
                   "deferred results."],
    ], [40, 130], header=False, keep=True)
    if N and not decided:
        r.add(para(f"No convener decisions were recorded on the FEC page yet, so all {plural(N, 'student')} are counted "
                   "by FECCheck's code, which estimates the FEC's decision. These counts may change at the meeting.",
                   "Notice"))
    elif N and decided < N:
        r.add(para(f"Convener decisions were recorded on the FEC page for {n_(decided)} of the {plural(N, 'student')} "
                   f"({pct(decided, N)}). The other {n_(N - decided)} are counted by FECCheck's code, which estimates the "
                   "FEC's decision, so these counts may change at the meeting.", "Notice"))

    # 1. Overview
    r.h1("1. Overview of Departmental Results")
    r.p(f"In {year} the Department reviewed {plural(N, 'undergraduate student')} in {count_words(len(progs), 'programme')}. "
        f"Of these, {vb(qual, 'qualifies', 'qualify')} for the degree, {n_(fch)} with first-class honours and {n_(hons)} "
        f"with honours, and a further {vb(cont, 'continues', 'continue')} in good standing, so {n_(good)} ({pct(good, N)}) "
        f"{'qualifies or continues' if good == 1 else 'qualify or continue'} without conditions. Students passed {pct(cr_pass, cr_reg)} of the credits they registered for this year, before "
        "supplementary and deferred results.")
    trend = []
    if racc_total == 1:
        trend.append(f"The one student coded RACC or LRCC in {year - 1} is {'' if racc_cont else 'not '}CONT in {year}.")
    elif racc_total:
        trend.append(f"Of the {plural(racc_total, 'student')} coded RACC or LRCC in {year - 1}, {n_(racc_cont)} "
                     f"{'is' if racc_cont == 1 else 'are'} CONT in {year} ({pct(racc_cont, racc_total)}).")
    if np1:
        trend.append(f"FECCheck counts {plural(np1, 'student')} at or beyond N+1 years with credits outstanding.")
    if prev:
        pq, pn = V(prev["cats"].get("QUAL")), V(prev["total"])
        if qual == pq:
            trend.append(f"Qualifiers held at {n_(qual)}, as in {prev['year']}.")
        else:
            trend.append(f"Qualifiers {'rose' if qual > pq else 'fell'} from {n_(pq)} in {prev['year']} to {n_(qual)}, "
                         f"with {plural(pn, 'student')} reviewed in {prev['year']}.")
    trend.append(TODO + ": the Department's comment on these trends")
    prog_rates = join(f"{p} {pct(V(h.get('cr_pass'), p), V(h.get('cr_reg'), p))}" for p in progs)
    waiting = quas + supp + fecp
    supp_text = (f"Supplementary or deferred examinations are pending for {plural(supps, 'student')}." if supps else
                 "No supplementary or deferred examinations are pending.")
    if waiting:
        parts = [f"{n_(quas)} will qualify if they pass (QUAS)" if quas else "",
                 f"{vb(supp, 'is', 'are')} coded SUPP" if supp else "",
                 f"{vb(fecp, 'is', 'are')} coded FECP" if fecp else ""]
        supp_text += f" The year-end outcome waits on these results for {plural(waiting, 'student')}: {join(parts)}."
    r.table([
        ["Summary area", "Comments and notes"],
        ["General overview of student performance (UG and PG)",
         f"Undergraduate: {n_(passed_all)} of {plural(N, 'student')} ({pct(passed_all, N)}) passed every course they "
         f"took, and the credit pass rate was {pct(cr_pass, cr_reg)}" + (f" ({prog_rates})" if len(progs) > 1 else "")
         + f". Postgraduate: {TBC}"],
        ["Notable trends or observations", " ".join(trend)],
        ["Impact of supplementary and deferred examinations", supp_text],
        ["Comments on progression, pass and fail, honours and distinctions",
         f"Of the students reviewed, {vb(cont, 'continues', 'continue')} in good standing, {vb(fecr, 'is', 'are')} "
         f"referred to the FEC for review or concession and {vb(renn, 'is', 'are')} recommended for exclusion. Of the "
         f"{plural(qual, 'qualifier')}, {vb(fch, 'earns', 'earn')} first-class honours and {vb(hons, 'earns', 'earn')} "
         "honours. The "
         f"BSc(Eng) is awarded with honours or first-class honours, not with distinction ({handbook}, FB9.2)."],
    ], [52, 118])
    rate_cats = [f"{p} {PROG_NAMES.get(p, p).replace(' Engineering', '')}" for p in progs] + ["All programmes"]
    rate_vals = [round(100.0 * V(h.get("cr_pass"), p) / V(h.get("cr_reg"), p), 1) if V(h.get("cr_reg"), p) else None
                 for p in progs]
    rate_vals.append(round(100.0 * cr_pass / cr_reg, 1) if cr_reg else None)
    r.chart(rate_cats, [{"name": "Credits passed (%)", "values": rate_vals, "point_colours": {len(progs): SERIES[1]}}],
            f"Credits passed in {year} as a share of credits registered, by programme, before supplementary and "
            "deferred results.",
            "Bar chart of the credit pass rate by programme: "
            + join(f"{c} {v}%" for c, v in zip(rate_cats, rate_vals) if v is not None) + ".",
            label_format='0.0"%"')

    # 2. End-of-year summary
    r.h1("2. End-of-Year Student Performance Summary")
    special = join([f"{n_(fecr)} referred for review or concession (FECR/FECC)" if fecr else "",
                    f"{n_(renn)} recommended for exclusion (RENN)" if renn else "",
                    f"{plural(aa, 'possible Additional Assessment candidate')}" if aa else "",
                    f"{n_(leav)} on leave of absence" if leav else ""])
    special = f"{special[0].upper()}{special[1:]}. " if special else ""
    r.table([
        ["Item", "Number and notes"],
        ["Total undergraduate students reviewed", f"{n_(N)}: {by_prog(st, st['total'])}"],
        ["Total Honours and postgraduate students reviewed", f"{TBC} (not in the CRS undergraduate export)"],
        ["Students completing a qualification (UG and PG)",
         f"Undergraduate: {n_(qual)} ({by_prog(st, C['QUAL'])})"
         + (f", with {n_(quas)} more expected to qualify subject to a supplementary or deferred result" if quas else "")
         + f". Postgraduate: {TBC}"],
        ["Special or complex cases for FEC attention",
         f"{special}{TODO}: any case the Department wants to raise, without identifying students"],
    ], [52, 118], keep=True)
    lv = st["levels"]
    if lv:
        levels = sorted({k for d in lv.values() for k in d if k.lower().startswith("level")})
        names = [("Not known" if k.endswith("?") else k.replace("Level", "Year")) for k in levels]
        rows = [["Programme"] + names + ["Total"]]
        for p in progs:
            if p in lv:
                rows.append([f"{p} {PROG_NAMES.get(p, '')}".strip()] + [n_(V(lv[p], k)) for k in levels]
                            + [n_(V(st["total"], p))])
        w = (170 - 70) / (len(levels) + 1)
        r.table(rows, [70] + [w] * (len(levels) + 1), keep=True,
                caption=f"Undergraduate students reviewed in {year}, by programme and year of study on the CRS.")

    # 3. Qualifiers and awards
    r.h1("3. Qualifiers and Awards")
    fch_by = f" ({by_prog(st, h.get('fch'), skip_zero=True)})" if fch else ""
    hons_by = f" ({by_prog(st, h.get('hons'), skip_zero=True)})" if hons else ""
    r.table([
        ["Career", "Number and notes"],
        ["Undergraduate qualifiers", f"{n_(qual)} ({by_prog(st, C['QUAL'])})"],
        ["Postgraduate (Honours) qualifiers", TBC],
        ["Postgraduate (Masters) qualifiers", TBC],
        ["Distinctions and first-class honours",
         f"First-class honours: {n_(fch)}{fch_by}. Honours: {n_(hons)}{hons_by}. Distinctions are not awarded for the "
         f"BSc(Eng) ({handbook}, FB9.2)."],
    ], [52, 118], keep=True)
    classes = ["First-class honours", "Honours", "Without honours"]
    class_vals = [fch, hons, max(qual - fch - hons, 0)]
    r.chart(classes, [{"name": "Qualifiers", "values": class_vals}],
            f"The {n_(qual)} undergraduate qualifiers in {year} by class of degree, all programmes.",
            "Bar chart of qualifiers by class of degree: " + join(f"{c} {v}" for c, v in zip(classes, class_vals)) + ".")

    # 4. Academic standing
    r.h1("4. Academic Standing and Progression")
    r.p("Each student is counted once: the convener's decision where one was recorded on the FEC page, otherwise "
        "FECCheck's code for the FEC stage chosen on the page. QUAL with FCH or HONS counts as QUAL. Concatenated codes "
        "are included: DJ codes are counted with their academic code and L codes as leave of absence.")
    rows = [["Category", "UG", "Honours and PG", "Masters"]]
    for key, label, _ in CATEGORIES:
        if key == "OTHER" and not other:
            continue
        rows.append([label, n_(V(C[key])), "", ""])
    rows.append(["Total", n_(N), "", ""])
    rows.append(["Special cases and recommendations", TODO])
    r.table(rows, [98, 24, 24, 24], keep=True,
            caption=f"Academic standing at the end of {year}, in the Faculty's format. The Honours, postgraduate and "
                    f"Masters columns are {TBC}, as the CRS undergraduate export does not cover them.")
    rows = [["Category"] + progs + ["Total"]]
    for key, label, short in CATEGORIES:
        if key == "OTHER" and not other:
            continue
        rows.append([short] + [n_(V(C[key], p)) for p in progs] + [n_(V(C[key]))])
    rows.append(["Total"] + [n_(V(st["total"], p)) for p in progs] + [n_(N)])
    w = (170 - 52) / (len(progs) + 1)
    r.table(rows, [52] + [w] * (len(progs) + 1), keep=True,
            caption=f"Academic standing at the end of {year} by programme.")
    shown = [(k, short) for k, _, short in CATEGORIES if V(C[k]) or k in ("QUAL", "CONT", "FECR", "RENN")]
    r.chart([s for _, s in shown], [{"name": "Students", "values": [V(C[k]) for k, _ in shown]}],
            f"Year-end decisions in {year}, all programmes.",
            "Bar chart of year-end decisions: " + join(f"{s} {V(C[k])}" for k, s in shown) + ".")

    racc = st.get("racc")
    if racc and racc["now"]:
        r.h2(f"Students Coded RACC or LRCC in {year - 1}")
        tot = sum(V(d) for d in racc["now"].values())
        n_cont = V(racc["now"].get("CONT"))
        split = join(f"{c} {n_(V(d))}" for c, d in racc["before"].items() if V(d))
        split = f" ({split})" if split else ""
        if tot == 1:
            code = next(iter(racc["now"]))
            first = (f"One student in the {year} CRS was coded RACC or LRCC for {year - 1}{split}. This student "
                     + (f"is CONT for {year}." if n_cont else f"has no code for {year} yet." if code == "NO CODE YET"
                        else f"is {code} for {year}, not CONT."))
        else:
            first = (f"Of the students in the {year} CRS, {n_(tot)} were coded RACC or LRCC for {year - 1}{split}, and "
                     + (f"none of them is CONT for {year}." if not n_cont else
                        f"{n_(n_cont)} of them {'is' if n_cont == 1 else 'are'} CONT for {year} ({pct(n_cont, tot)})."))
        r.p(first + f" The code for {year} is the convener's decision where one was recorded on the FEC page, otherwise "
            f"FECCheck's code. Students coded RACC or LRCC in {year - 1} who are not registered in {year} are not in the "
            "CRS and are not counted.")
        rp = racc["progs"]
        order = sorted(racc["now"], key=lambda c: (c != "CONT", c != "QUAL", c))
        rows = [[f"Code for {year}"] + rp + ["Total"]]
        for c in order:
            rows.append([c] + [n_(V(racc["now"][c], p)) for p in rp] + [n_(V(racc["now"][c]))])
        rows.append(["Total"] + [n_(sum(V(d, p) for d in racc["now"].values())) for p in rp] + [n_(tot)])
        w = (170 - 40) / (len(rp) + 1)
        r.table(rows, [40] + [w] * (len(rp) + 1), keep=True,
                caption=f"Students coded RACC or LRCC on the CRS for {year - 1}, by their code for {year}.")
        r.chart(order, [{"name": "Students", "values": [V(racc["now"][c]) for c in order]}],
                f"The {year} codes of the students coded RACC or LRCC in {year - 1}.",
                "Bar chart of this year's codes for last year's RACC and LRCC students: "
                + join(f"{c} {V(racc['now'][c])}" for c in order) + ".")

    # 5. Comparative performance
    r.h1("5. Comparative Performance")
    py = prev["year"] if prev else year - 1
    if prev:
        ph = prev["h"]

        def pv(k):
            return V(prev["cats"].get(k))
        p_good, p_N = pv("QUAL") + pv("CONT"), V(prev["total"])
        p_rate = round(100.0 * V(ph.get("cr_pass")) / V(ph.get("cr_reg")), 1) if V(ph.get("cr_reg")) else None
        c_rate = round(100.0 * cr_pass / cr_reg, 1) if cr_reg else None
        p_share = round(100.0 * p_good / p_N, 1) if p_N else None
        c_share = round(100.0 * good / N, 1) if N else None
        comp = [
            ["Undergraduate students reviewed", n_(p_N), n_(N), change(p_N, N)],
            ["Undergraduate completions", n_(pv("QUAL")), n_(qual), change(pv("QUAL"), qual)],
            ["First-class honours", n_(V(ph.get("fch"))), n_(fch), change(V(ph.get("fch")), fch)],
            ["Honours", n_(V(ph.get("hons"))), n_(hons), change(V(ph.get("hons")), hons)],
            ["Qualify or continue without conditions", pct(p_good, p_N), pct(good, N), change(p_share, c_share, True)],
            ["Credit pass rate", "n/a" if p_rate is None else f"{p_rate:.1f}%", "n/a" if c_rate is None else f"{c_rate:.1f}%",
             change(p_rate, c_rate, True)],
            ["Referred for review (FECR/FECC)", n_(pv("FECR")), n_(fecr), change(pv("FECR"), fecr)],
            ["Recommended for exclusion (RENN)", n_(pv("RENN")), n_(renn), change(pv("RENN"), renn)],
        ]
    else:
        comp = [
            ["Undergraduate students reviewed", TBC, n_(N), ""],
            ["Undergraduate completions", TBC, n_(qual), ""],
            ["First-class honours and honours awarded", TBC, f"{n_(fch)} and {n_(hons)}", ""],
            ["Credit pass rate", TBC, pct(cr_pass, cr_reg), ""],
        ]
    comp += [["Postgraduate completions (Honours)", TBC, TBC, ""], ["Postgraduate completions (Masters)", TBC, TBC, ""]]
    r.table([["Measure", str(py), str(year), "Comments and trend"]] + comp, [70, 30, 30, 40], keep=True,
            caption=(f"Undergraduate figures for {py} and {year} from the FEC page's Department Statistics." if prev else
                     f"Undergraduate figures for {year} from the FEC page's Department Statistics. The {py} column is "
                     f"{TBC}."))
    if prev:
        measures = [("Qualifiers", pv("QUAL"), qual), ("Honours (all classes)", V(ph.get("fch")) + V(ph.get("hons")), fch + hons),
                    ("FEC review (FECR)", pv("FECR"), fecr), ("Exclusion (RENN)", pv("RENN"), renn)]
        cats, vals, colours = [], [], {}
        for label, a, b in measures:
            cats += [f"{label}, {py}", f"{label}, {year}"]
            vals += [a, b]
            colours[len(vals) - 1] = SERIES[1]
        r.chart(cats, [{"name": "Students", "values": vals, "point_colours": colours}],
                f"Undergraduate outcomes in {py} and {year}, all programmes, with {year} in dark blue.",
                "Bar chart comparing " + str(py) + " and " + str(year) + ": "
                + join(f"{label} {a} and {b}" for label, a, b in measures) + ".")

    # 6 and 7: the Department's own words
    r.h1("6. Challenges and Recommendations")
    r.table([
        ["Area", "Notes"],
        ["Result processing", TODO],
        ["Timeline or administrative issues", TODO],
        ["Academic support or quality issues", TODO],
        ["System-related observations", TODO],
    ], [52, 118], keep=True)
    r.h1("7. Other Matters for Faculty Attention")
    r.table([
        ["Matter", "Detail and request"],
        ["Any other concerns or issues for FEC consideration, such as pending appeals, late submissions or complex cases",
         TODO],
    ], [52, 118], keep=True)
    r.h1("Sign-Off")
    r.table([["Prepared by", settings.get("prepared_by") or TBC],
             ["Head of Department", settings.get("head_of_department") or TBC],
             ["Date", TBC]], [40, 130], header=False, keep=True)
    return r


# ----------------------------------------------------------------------------- finding files
def candidates():
    places = [os.path.expanduser("~/Downloads"), HERE, os.getcwd()]
    seen, out = set(), []
    for d in places:
        for f in glob.glob(os.path.join(d, STATS_GLOB)):
            f = os.path.abspath(f)
            if f not in seen:
                seen.add(f)
                out.append(f)
    return sorted(out, key=os.path.getmtime, reverse=True)


def report_fields(year):
    """The masthead, title and footer text of the template."""
    today = dt.date.today()
    return {"TITLE": TITLE, "TITLE_FOOTER": TITLE, "KIND": "Report",
            "SUBTITLE": f"End-of-year results {year}, undergraduate programmes",
            "DATE": f"{today.day} {today.strftime('%B %Y')}"}


def build_report_json(stats_b64, settings_json="{}", prev_b64="", template=None):
    """For the FEC page (Pyodide): the HoD report as a base64 .docx, from the Department Statistics workbook.

    settings_json may give fec_meeting, head_of_department, prepared_by and department, and source (the
    workbook's file name, shown in the report). prev_b64 is last year's workbook, for section 5, or empty.
    Returns JSON: {"docx": base64, "year": year, "note": text} or {"error": text}."""
    try:
        settings = {k: v for k, v in json.loads(settings_json or "{}").items() if not k.startswith("_")}
        st = load_stats(base64.b64decode(stats_b64), settings.get("source"))
        prev = None
        if prev_b64:
            prev = load_stats(base64.b64decode(prev_b64), settings.get("previous_source") or "last year's workbook")
        note = ""
        if prev and st["year"] and prev["year"] and prev["year"] != st["year"] - 1:
            note = f"Last year's workbook is for {prev['year']}, not {st['year'] - 1}."
        year = st["year"] or dt.date.today().year
        data = build(st, prev, settings).render(template or TEMPLATE, report_fields(year))
        return json.dumps({"docx": base64.b64encode(data).decode("ascii"), "year": year, "note": note})
    except ReportError as e:
        return json.dumps({"error": str(e)})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stats", nargs="?", help="Department Statistics workbook from the FEC page")
    ap.add_argument("--previous", help="the same workbook for the year before, for section 5")
    ap.add_argument("--out", help="where to save the report (.docx)")
    ap.add_argument("--template", default=TEMPLATE)
    a = ap.parse_args()
    settings = {}
    if os.path.exists(SETTINGS):
        with open(SETTINGS, encoding="utf-8") as f:
            settings = {k: v for k, v in json.load(f).items() if not k.startswith("_")}
    found = candidates()
    path = a.stats or (found[0] if found else None)
    if not path:
        raise SystemExit(f"No {STATS_GLOB} found in Downloads or {HERE}. On the FEC page, click "
                         "Department Statistics (.xlsx) first, or give the workbook's path.")
    try:
        st = load_stats(path)
        prev_path = a.previous or settings.get("previous_stats") or None
        if prev_path:
            prev_path = os.path.expanduser(prev_path)
            if not os.path.exists(prev_path) and os.path.exists(os.path.join(HERE, prev_path)):
                prev_path = os.path.join(HERE, prev_path)
        if not prev_path and st["year"]:
            prev_path = next((f for f in found if os.path.abspath(f) != os.path.abspath(path)
                              and stats_year(f) == st["year"] - 1), None)
        prev = load_stats(prev_path) if prev_path else None
        if prev and st["year"] and prev["year"] and prev["year"] != st["year"] - 1:
            print(f"Note: the previous workbook is for {prev['year']}, not {st['year'] - 1}.")
        year = st["year"] or dt.date.today().year
        out = a.out or os.path.join(os.path.dirname(os.path.abspath(path)),
                                    f"HoD_report_FEC_{year}_{dt.date.today().strftime('%Y%m%d')}.docx")
        build(st, prev, settings).save(a.template, out, report_fields(year))
    except ReportError as e:
        raise SystemExit(str(e))
    print(f"Statistics: {path}")
    if prev:
        print(f"Previous year: {prev_path}")
    print(f"Report: {out}")
    return out


if __name__ == "__main__":
    main()
