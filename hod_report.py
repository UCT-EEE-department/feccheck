#!/usr/bin/env python3
"""Make the Head of Department report to the Faculty Examinations Committee (FEC).

The report follows the Faculty's HoD report template (sections 1 to 7) in the Department's brand
(the UCT EEE brand kit's Word template, hod_report_template.docx). Every table and graph is filled
from the FEC page's Department Statistics workbook (EEE_Department_FEC_Statistics_*.xlsx), and every
count is shown with its percentage, as 12 (34%), with the base named in the caption. The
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
from decimal import ROUND_HALF_UP, Decimal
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


def _count(v):
    """A cell as a number: plain numbers as they are, and text such as "12", "1,234" or "12 (34%)" by its first number."""
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, (int, float)):
        return v
    m = re.match(r"\s*(-?\d[\d,]*(?:\.\d+)?)", str(v))
    return _num(m.group(1).replace(",", "")) if m else 0


def _col_key(head):
    """The programme code (EB011) or TOTAL that a column heading names, or None for any other column (a % column)."""
    head = _text(head)
    if head.upper() == "TOTAL":
        return "TOTAL"
    m = re.match(r"([A-Z]{2}\d{3})\b", head)
    return m.group(1) if m and "%" not in head else None


def _row_dict(head, row):
    """{programme code or TOTAL: number} for one row of a table, ignoring any other column."""
    out = {}
    for k in range(1, len(head)):
        key = _col_key(head[k])
        if key and key not in out:
            out[key] = _count(row[k]) if k < len(row) else 0
    return out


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
    st["programmes"] = [k for k in map(_col_key, head[1:]) if k and k != "TOTAL"]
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
            st["levels"][code] = {h: _count(row[k]) if k < len(row) else 0 for k, h in enumerate(head)
                                  if k and re.fullmatch(r"Level \S+|Total", h)}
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
                      "progs": [k for k in map(_col_key, (head or [])[1:]) if k and k != "TOTAL"]}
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


def share(a, b, places=0):
    """a as a percentage of b, rounded half up as Excel rounds it, or None when b is 0."""
    if not b:
        return None
    return (Decimal(str(a)) * 100 / Decimal(str(b))).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def pct(a, b, places=0):
    """a as a percentage of b: "34%". A share that rounds to 0% or 100% without being exactly that shows as <1% or
    >99%, so a percentage never claims none or all."""
    p = share(a, b, places)
    if p is None:
        return "n/a"
    step = Decimal(1).scaleb(-places)
    if a and p == 0:
        return f"<{step}%"
    if a != b and p == 100:
        return f">{100 - step}%"
    return f"{p}%"


def cp(n, base, places=0):
    """A count with its percentage of base, as Robyn asked (11 Dec 2026): "12 (34%)". A zero, or a count with no
    base, is the number alone, as in the Department Statistics workbook."""
    return f"{n_(n)} ({pct(n, base, places)})" if n and base else n_(n)


def vbp(n, base, one, many):
    """The count with its percentage and its verb: "1 (3%) qualifies", "12 (34%) qualify"."""
    return f"{cp(n, base)} {one if n == 1 else many}"


def plural(n, one, many=None):
    return f"{n_(n)} {one if n == 1 else (many or one + 's')}"


def vb(n, one, many):
    """The number with its verb: 1 qualifies, 2 qualify."""
    return f"{n_(n)} {one if n == 1 else many}"


def join(items):
    items = [i for i in items if i]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def by_prog(st, d, fmt=None, skip_zero=False):
    """The programmes with their values, as in "EB011 12 and EB811 3". fmt(value, programme) formats each value."""
    parts = []
    for p in st["programmes"]:
        v = V(d, p)
        if skip_zero and not v:
            continue
        parts.append(f"{p} {fmt(v, p) if fmt else n_(v)}")
    return join(parts)


def prog_label(p):
    return f"{p} {PROG_NAMES[p]}" if p in PROG_NAMES else p


def trend(a, b, a_base=None, b_base=None, places=0):
    """From last year's a to this year's b, and in their shares of a_base and b_base: "Up 5, up 2 percentage points"."""
    if a is None or b is None:
        return ""
    diff = round(b - a, 1)
    out = f"{'Up' if diff > 0 else 'Down'} {n_(abs(diff))}" if diff else ""
    if a_base and b_base:
        dp = share(b, b_base, places) - share(a, a_base, places)
        if dp:
            moved = f"{'up' if dp > 0 else 'down'} {abs(dp)} percentage point{'' if abs(dp) == 1 else 's'}"
            out = f"{out}, {moved}" if out else f"No change in number, {moved}"
    return out or "No change"


# Montserrat Regular advance widths in ems (tabular figures), to size table columns and chart label room.
_EM = {**dict.fromkeys("0123456789", 0.66), " ": 0.26, ",": 0.21, ".": 0.21, ":": 0.21, "(": 0.33, ")": 0.33,
       "%": 0.83, "<": 0.58, ">": 0.58, "-": 0.38, "i": 0.27, "l": 0.27, "j": 0.27, "I": 0.3, "f": 0.34, "r": 0.4,
       "t": 0.41, "m": 1.06, "w": 0.88, "M": 0.96, "W": 1.11}


def text_mm(text, pt):
    """About how wide text is in Montserrat at pt points, in mm."""
    return sum(_EM.get(c, 0.72 if c.isupper() else 0.58) for c in text) * pt * 25.4 / 72


def fit_widths(rows, first_min=40, first_max=70, total=170):
    """Column widths (mm) for a table of a label column and number columns: each number column wide enough for its
    longest cell on one line in the 9pt Table Text style, and the label column the rest."""
    ncol = len(rows[0])
    need = [0.0] * ncol
    for i, row in enumerate(rows):
        if len(row) != ncol:
            continue
        for j in range(1, ncol):
            words = _text(row[j]).split(" ") if i == 0 else [_text(row[j])]
            need[j] = max(need[j], max(text_mm(w, 9) * (1.06 if i == 0 else 1) for w in words) + 4.4)
    first = total - sum(need[1:])
    if first < first_min:
        scale = (total - first_min) / sum(need[1:])
        return [first_min] + [w * scale for w in need[1:]]
    if first > first_max:
        extra = (first - first_max) / (ncol - 1)
        return [first_max] + [w + extra for w in need[1:]]
    return [first] + need[1:]


# ----------------------------------------------------------------------------- Word document parts
def mm(v):
    return int(round(v * 1440 / 25.4))


TABULAR = '<w14:numSpacing w14:val="tabular"/>'   # Word 2010 and later; others ignore it (mc:Ignorable w14)


def runs(text, bold=False, semi=False, tabular=False):
    """Text as runs, with [TO CONFIRM] and [TO COMPLETE] markers in the Placeholder Text style. tabular sets the
    figures to tabular, as the brand kit asks for numbers that line up in tables."""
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
        if tabular:
            rpr += TABULAR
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
                       f'<w:p>{ppr}{runs(_text(cell), semi=head, tabular=True)}</w:p></w:tc>')
            col += span
        xml.append("</w:tr>")
    xml.append("</w:tbl>")
    return "".join(xml)


def txpr(sz=800, color=GREY, bold=False, wrap=True):
    body = "<a:bodyPr/>" if wrap else '<a:bodyPr wrap="none"/>'
    return (f'<c:txPr>{body}<a:lstStyle/><a:p><a:pPr><a:defRPr sz="{sz}" b="{1 if bold else 0}">'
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


SHOW_VAL = ('<c:showLegendKey val="0"/><c:showVal val="1"/><c:showCatName val="0"/><c:showSerName val="0"/>'
            '<c:showPercent val="0"/><c:showBubbleSize val="0"/>')
NO_LINE = '<c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>'


def rich(text, sz=800, color=BLACK):
    """A data label's own text, such as "12 (34%)", in Montserrat."""
    look = (f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill><a:latin typeface="Montserrat"/>'
            '<a:cs typeface="Montserrat"/>')
    return (f'<c:tx><c:rich><a:bodyPr wrap="none"/><a:lstStyle/><a:p><a:pPr><a:defRPr sz="{sz}" b="0">{look}</a:defRPr></a:pPr>'
            f'<a:r><a:rPr lang="en-GB" sz="{sz}" b="0">{look}</a:rPr><a:t>{escape(text)}</a:t></a:r></a:p></c:rich></c:tx>')


def chart_xml(cats, series, horizontal=True, label_format="0", legend=None, gap=60, width_mm=170):
    """A Word bar chart in the brand colours, with values on the bars and no value axis. A series may give
    "labels", one text per bar (a count with its percentage), shown at the end of each bar in place of the value."""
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
        own = "".join(f'<c:dLbl><c:idx val="{i}"/>{rich(t)}{NO_LINE}<c:dLblPos val="outEnd"/>{SHOW_VAL}</c:dLbl>'
                      for i, t in enumerate(s.get("labels") or []) if t and s["values"][i] is not None)
        sers.append(
            f'<c:ser><c:idx val="{k}"/><c:order val="{k}"/>'
            f'<c:tx><c:strRef><c:f>Sheet1!${col}$1</c:f><c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>{escape(s["name"])}</c:v></c:pt></c:strCache></c:strRef></c:tx>'
            f'<c:spPr><a:solidFill><a:srgbClr val="{colour}"/></a:solidFill><a:ln><a:noFill/></a:ln></c:spPr>'
            f'<c:invertIfNegative val="0"/>{dpts}'
            f'<c:dLbls>{own}<c:numFmt formatCode={quoteattr(label_format)} sourceLinked="0"/>{NO_LINE}'
            f'{txpr(800, BLACK, wrap=False)}<c:dLblPos val="outEnd"/>{SHOW_VAL}</c:dLbls>'
            f'<c:cat><c:strRef><c:f>Sheet1!$A$2:$A${n + 1}</c:f><c:strCache><c:ptCount val="{n}"/>{str_pts}</c:strCache></c:strRef></c:cat>'
            f'<c:val><c:numRef><c:f>Sheet1!${col}$2:${col}${n + 1}</c:f><c:numCache><c:formatCode>General</c:formatCode>'
            f'<c:ptCount val="{n}"/>{num_pts}</c:numCache></c:numRef></c:val></c:ser>')
    show_legend = legend if legend is not None else len(series) > 1
    line = f'<c:spPr><a:ln w="6350"><a:solidFill><a:srgbClr val="{SOFT}"/></a:solidFill></a:ln></c:spPr>'
    top = max([v for s in series for v in s["values"] if isinstance(v, (int, float))] or [1]) or 1
    layout, vmax = "<c:layout/>", top * 1.15
    if horizontal:
        # The category labels get a fixed band on the left, and the longest bar stops short enough for its label.
        cat_w = min(58.0, max([text_mm(_text(c), 8) for c in cats] or [10]) + 5)
        plot_w = width_mm - cat_w - 2
        texts = [t for s in series for t in (s.get("labels") or []) if t] or [n_(top)]
        room = min(max(text_mm(t, 8) for t in texts) + 4, 0.6 * plot_w)
        vmax = top * plot_w / (plot_w - room)
        layout = ('<c:layout><c:manualLayout><c:layoutTarget val="inner"/><c:xMode val="edge"/><c:yMode val="edge"/>'
                  f'<c:x val="{cat_w / width_mm:.4f}"/><c:y val="0.03"/><c:w val="{plot_w / width_mm:.4f}"/>'
                  '<c:h val="0.94"/></c:manualLayout></c:layout>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<c:date1904 val="0"/><c:lang val="en-GB"/><c:roundedCorners val="0"/>'
        f'<c:chart><c:autoTitleDeleted val="1"/><c:plotArea>{layout}'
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
        f'<c:scaling><c:orientation val="minMax"/><c:max val="{vmax:.2f}"/><c:min val="0"/></c:scaling><c:delete val="1"/>'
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
        self.charts.append({"xml": chart_xml(cats, series, horizontal, label_format, legend, width_mm=170),
                            "xlsx": mini_xlsx(cats, series)})
        if height_mm is None:
            per = 4.6 * len(series) + 2.4 if horizontal else 0
            height_mm = max(40, 16 + len(cats) * per) if horizontal else 70
            if len(series) > 1:
                height_mm += 8
        cx, cy = int(170 * 36000), int(height_mm * 36000)
        self.figures += 1
        self.add(
            # single spacing: the body text is at 1.15 lines, which would add space above the chart too
            '<w:p><w:pPr><w:keepNext/><w:spacing w:before="160" w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:r><w:drawing>'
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

    def students(p):
        return V(st["total"], p)

    # Particulars
    r.table([
        ["FEC meeting", settings.get("fec_meeting") or TBC],
        ["Department", settings.get("department") or "Electrical Engineering"],
        ["Head of Department", settings.get("head_of_department") or TBC],
        ["Prepared by", settings.get("prepared_by") or TBC],
        ["Programmes", join(prog_label(p) for p in progs)],
        ["Source", f"Department Statistics from the FEC page ({st['file']}). Counts only, before supplementary and "
                   "deferred results."],
    ], [40, 130], header=False, keep=True)
    if N and not decided:
        r.add(para(f"No convener decisions were recorded on the FEC page yet, so all {plural(N, 'student')} are counted "
                   "by FECCheck's code, which estimates the FEC's decision. These counts may change at the meeting.",
                   "Notice"))
    elif N and decided < N:
        r.add(para(f"Convener decisions were recorded on the FEC page for {n_(decided)} of the {plural(N, 'student')} "
                   f"({pct(decided, N)}). The other {cp(N - decided, N)} are counted by FECCheck's code, which estimates "
                   "the FEC's decision, so these counts may change at the meeting.", "Notice"))

    # 1. Overview
    r.h1("1. Overview of Departmental Results")
    r.p(f"In {year} the Department reviewed {plural(N, 'undergraduate student')} in {count_words(len(progs), 'programme')}. "
        f"Of these, {vbp(qual, N, 'qualifies', 'qualify')} for the degree, {n_(fch)} with first-class honours and "
        f"{n_(hons)} with honours, and a further {vbp(cont, N, 'continues', 'continue')} in good standing, so "
        f"{vbp(good, N, 'qualifies or continues', 'qualify or continue')} without conditions. Students passed "
        f"{n_(cr_pass)} of the {n_(cr_reg)} credits they registered for this year ({pct(cr_pass, cr_reg, 1)}), before "
        "supplementary and deferred results.")
    trend_notes = []
    if racc_total == 1:
        trend_notes.append(f"The one student coded RACC or LRCC in {year - 1} is {'' if racc_cont else 'not '}CONT in {year}.")
    elif racc_total:
        trend_notes.append(f"Of the {plural(racc_total, 'student')} coded RACC or LRCC in {year - 1}, "
                           f"{vbp(racc_cont, racc_total, 'is', 'are')} CONT in {year}.")
    if np1:
        trend_notes.append(f"FECCheck counts {plural(np1, 'student')} ({pct(np1, N)}) at or beyond N+1 years with credits "
                           "outstanding.")
    if prev:
        pq, pn = V(prev["cats"].get("QUAL")), V(prev["total"])
        if qual == pq:
            trend_notes.append(f"Qualifiers held at {n_(qual)}, as in {prev['year']}: {pct(pq, pn)} of the students "
                               f"reviewed then and {pct(qual, N)} now.")
        else:
            trend_notes.append(f"Qualifiers {'rose' if qual > pq else 'fell'} from {n_(pq)} of the "
                               f"{plural(pn, 'student')} reviewed in {prev['year']} ({pct(pq, pn)}) to {n_(qual)} of "
                               f"{n_(N)} ({pct(qual, N)}).")
    trend_notes.append(TODO + ": the Department's comment on these trends")
    waiting = quas + supp + fecp
    supp_text = (f"Supplementary or deferred examinations are pending for {plural(supps, 'student')} ({pct(supps, N)})."
                 if supps else "No supplementary or deferred examinations are pending.")
    if waiting:
        parts = [f"{n_(quas)} will qualify if they pass (QUAS)" if quas else "",
                 f"{vb(supp, 'is', 'are')} coded SUPP" if supp else "",
                 f"{vb(fecp, 'is', 'are')} coded FECP" if fecp else ""]
        supp_text += (f" The year-end outcome waits on these results for {plural(waiting, 'student')} "
                      f"({pct(waiting, N)}): {join(parts)}.")
    progression = (f"Of the {plural(N, 'student')} reviewed, {vbp(cont, N, 'continues', 'continue')} in good standing, "
                   f"{vbp(fecr, N, 'is', 'are')} referred to the FEC for review or concession and "
                   f"{vbp(renn, N, 'is', 'are')} recommended for exclusion. ")
    if qual:
        progression += (f"Of the {plural(qual, 'qualifier')}, {vbp(fch, qual, 'earns', 'earn')} first-class honours and "
                        f"{vbp(hons, qual, 'earns', 'earn')} honours. ")
    progression += f"The BSc(Eng) is awarded with honours or first-class honours, not with distinction ({handbook}, FB9.2)."
    r.table([
        ["Summary area", "Comments and notes"],
        ["General overview of student performance (UG and PG)",
         f"Undergraduate: {n_(passed_all)} of the {plural(N, 'student')} ({pct(passed_all, N)}) passed every course they "
         f"took, and together they passed {n_(cr_pass)} of the {n_(cr_reg)} credits they registered for "
         f"({pct(cr_pass, cr_reg, 1)})." + (" Figure 1 gives each programme's credits." if len(progs) > 1 else "")
         + f" Postgraduate: {TBC}"],
        ["Notable trends or observations", " ".join(trend_notes)],
        ["Impact of supplementary and deferred examinations", supp_text],
        ["Comments on progression, pass and fail, honours and distinctions", progression],
    ], [52, 118])
    rate_progs = progs + (["TOTAL"] if len(progs) > 1 else [])
    rate_cats, rate_vals, rate_labels = [], [], []
    for p in rate_progs:
        reg_p, pass_p = V(h.get("cr_reg"), p), V(h.get("cr_pass"), p)
        rate_cats.append("All programmes" if p == "TOTAL" else
                         f"{p} {PROG_NAMES[p].replace(' Engineering', '')}" if p in PROG_NAMES else p)
        rate_vals.append(float(share(pass_p, reg_p, 1)) if reg_p else None)
        rate_labels.append(f"{n_(pass_p)} of {n_(reg_p)} ({pct(pass_p, reg_p, 1)})" if reg_p else None)
    r.chart(rate_cats, [{"name": "Credits passed (%)", "values": rate_vals, "labels": rate_labels,
                         "point_colours": {len(progs): SERIES[1]} if len(progs) > 1 else {}}],
            f"Credits passed out of credits registered in {year}, by programme, before supplementary and deferred "
            "results. The bars show the share passed.",
            "Bar chart of credits passed by programme: "
            + join(f"{c} {t}" for c, t in zip(rate_cats, rate_labels) if t) + ".")

    # 2. End-of-year summary
    r.h1("2. End-of-Year Student Performance Summary")
    special = join([f"{cp(fecr, N)} referred for review or concession (FECR/FECC)" if fecr else "",
                    f"{cp(renn, N)} recommended for exclusion (RENN)" if renn else "",
                    f"{plural(aa, 'possible Additional Assessment candidate')} ({pct(aa, N)})" if aa else "",
                    f"{cp(leav, N)} on leave of absence" if leav else ""])
    special = f"{special[0].upper()}{special[1:]}. " if special else ""
    r.table([
        ["Item", "Number and notes"],
        ["Total undergraduate students reviewed",
         f"{n_(N)}: {by_prog(st, st['total'], lambda v, p: cp(v, N))}" if len(progs) > 1 else
         f"{n_(N)}" + (f" ({progs[0]})" if progs else "")],
        ["Total Honours and postgraduate students reviewed", f"{TBC} (not in the CRS undergraduate export)"],
        ["Students completing a qualification (UG and PG)",
         f"Undergraduate: {n_(qual)} of the {plural(N, 'student')} reviewed ({pct(qual, N)})"
         + (", by programme in section 3" if len(progs) > 1 else "")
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
        sums, everyone = [0] * len(levels), 0
        for p in progs:
            if p in lv:
                n_p = V(lv[p], "Total") or sum(V(lv[p], k) for k in levels)
                rows.append([prog_label(p)] + [cp(V(lv[p], k), n_p) for k in levels] + [n_(n_p)])
                sums = [a + V(lv[p], k) for a, k in zip(sums, levels)]
                everyone += n_p
        if len(rows) > 2:
            rows.append(["Total"] + [cp(a, everyone) for a in sums] + [n_(everyone)])
        r.table(rows, fit_widths(rows, first_min=50, first_max=80), keep=True,
                caption=f"Undergraduate students reviewed in {year}, by programme and year of study on the CRS. "
                        "Percentages are of the students in the row.")

    # 3. Qualifiers and awards
    r.h1("3. Qualifiers and Awards")
    r.table([
        ["Career", "Number and notes"],
        ["Undergraduate qualifiers", f"{n_(qual)} of the {plural(N, 'student')} reviewed ({pct(qual, N)})"
         + ((", by programme and class of degree" if len(progs) > 1 else ", by class of degree")
            + f" in Table {r.tables + 1}" if qual else "")],
        ["Postgraduate (Honours) qualifiers", TBC],
        ["Postgraduate (Masters) qualifiers", TBC],
        ["Distinctions and first-class honours",
         (f"First-class honours: {n_(fch)} of the {plural(qual, 'qualifier')} ({pct(fch, qual)}). Honours: "
          f"{cp(hons, qual)}. " if qual else "")
         + f"Distinctions are not awarded for the BSc(Eng) ({handbook}, FB9.2)."],
    ], [52, 118], keep=True)
    if qual:
        rows = [["Programme", "Qualifiers", "First-class honours", "Honours", "Without honours"]]
        for p in progs + (["TOTAL"] if len(progs) > 1 else []):
            q, f_, hn = V(C["QUAL"], p), V(h.get("fch"), p), V(h.get("hons"), p)
            rows.append(["Total" if p == "TOTAL" else prog_label(p), cp(q, students(p)), cp(f_, q), cp(hn, q),
                         cp(max(q - f_ - hn, 0), q)])
        r.table(rows, fit_widths(rows, first_min=50, first_max=74), keep=True,
                caption=f"Undergraduate qualifiers in {year} by programme and class of degree. Qualifiers are a share of "
                        "the programme's students reviewed, and each class of degree a share of its qualifiers.")
        classes = ["First-class honours", "Honours", "Without honours"]
        class_vals = [fch, hons, max(qual - fch - hons, 0)]
        class_labels = [cp(v, qual) for v in class_vals]
        r.chart(classes, [{"name": "Qualifiers", "values": class_vals, "labels": class_labels}],
                f"The {n_(qual)} undergraduate qualifiers in {year} by class of degree, all programmes, with each class "
                "as a share of the qualifiers.",
                "Bar chart of qualifiers by class of degree: "
                + join(f"{c} {t}" for c, t in zip(classes, class_labels)) + ".")

    # 4. Academic standing
    r.h1("4. Academic Standing and Progression")
    r.p("Each student is counted once: the convener's decision where one was recorded on the FEC page, otherwise "
        "FECCheck's code for the FEC stage chosen on the page. QUAL with FCH or HONS counts as QUAL. Concatenated codes "
        "are included: DJ codes are counted with their academic code and L codes as leave of absence.")
    rows = [["Category", "UG", "Honours and PG", "Masters"]]
    for key, label, _ in CATEGORIES:
        if key == "OTHER" and not other:
            continue
        rows.append([label, cp(V(C[key]), N), "", ""])
    rows.append(["Total", n_(N), "", ""])
    rows.append(["Special cases and recommendations", TODO])
    r.table(rows, [92, 26, 26, 26], keep=True,
            caption=f"Academic standing at the end of {year}, in the Faculty's format, with undergraduate percentages of "
                    f"the students reviewed. The Honours, postgraduate and Masters columns are {TBC}, as the CRS "
                    "undergraduate export does not cover them.")
    rows = [["Category"] + progs + ["Total"]]
    for key, label, short in CATEGORIES:
        if key == "OTHER" and not other:
            continue
        rows.append([short] + [cp(V(C[key], p), students(p)) for p in progs] + [cp(V(C[key]), N)])
    rows.append(["Total"] + [n_(students(p)) for p in progs] + [n_(N)])
    r.table(rows, fit_widths(rows), keep=True,
            caption=f"Academic standing at the end of {year} by programme. Percentages are of the programme's students "
                    "reviewed, and in the last column of all students reviewed.")
    shown = [(k, short) for k, _, short in CATEGORIES if V(C[k]) or k in ("QUAL", "CONT", "FECR", "RENN")]
    labels = [cp(V(C[k]), N) for k, _ in shown]
    r.chart([s for _, s in shown], [{"name": "Students", "values": [V(C[k]) for k, _ in shown], "labels": labels}],
            f"Year-end decisions in {year}, all programmes, with each decision as a share of the {n_(N)} students "
            "reviewed.",
            "Bar chart of year-end decisions: " + join(f"{s} {t}" for (_, s), t in zip(shown, labels)) + ".")

    racc = st.get("racc")
    if racc and racc["now"]:
        r.h2(f"Students coded RACC or LRCC in {year - 1}")
        tot = sum(V(d) for d in racc["now"].values())
        n_cont = V(racc["now"].get("CONT"))
        before = [(c, V(d)) for c, d in racc["before"].items() if V(d)]
        coded = before[0][0] if len(before) == 1 else "RACC or LRCC"
        if tot == 1:
            code = next(iter(racc["now"]))
            first = (f"One student in the {year} CRS was coded {coded} for {year - 1}. This student "
                     + (f"is CONT for {year}." if n_cont else f"has no code for {year} yet." if code == "NO CODE YET"
                        else f"is {code} for {year}, not CONT."))
        else:
            split = (": " + join(f"{c} {cp(v, tot)}" for c, v in before)) if len(before) > 1 else ""
            first = (f"Of the students in the {year} CRS, {n_(tot)} were coded {coded} for {year - 1}{split}. "
                     + (f"None of them is CONT for {year}." if not n_cont else
                        f"Of these {n_(tot)}, {vbp(n_cont, tot, 'is', 'are')} CONT for {year}."))
        r.p(first + f" The code for {year} is the convener's decision where one was recorded on the FEC page, otherwise "
            f"FECCheck's code. Students coded RACC or LRCC in {year - 1} who are not registered in {year} are not in the "
            "CRS and are not counted.")
        rp = racc["progs"]
        order = sorted(racc["now"], key=lambda c: (c != "CONT", c != "QUAL", c))
        col = {p: sum(V(d, p) for d in racc["now"].values()) for p in rp}
        rows = [[f"Code for {year}"] + rp + ["Total"]]
        for c in order:
            rows.append([c] + [cp(V(racc["now"][c], p), col[p]) for p in rp] + [cp(V(racc["now"][c]), tot)])
        rows.append(["Total"] + [n_(col[p]) for p in rp] + [n_(tot)])
        r.table(rows, fit_widths(rows, first_min=34, first_max=60), keep=True,
                caption=f"Students coded RACC or LRCC on the CRS for {year - 1}, by their code for {year}. Percentages are "
                        "of the programme's students coded RACC or LRCC, and in the last column of all of them.")
        labels = [cp(V(racc["now"][c]), tot) for c in order]
        r.chart(order, [{"name": "Students", "values": [V(racc["now"][c]) for c in order], "labels": labels}],
                f"The {year} codes of the {plural(tot, 'student')} coded RACC or LRCC in {year - 1}, with each code as a "
                "share of them.",
                "Bar chart of this year's codes for last year's RACC and LRCC students: "
                + join(f"{c} {t}" for c, t in zip(order, labels)) + ".")

    # 5. Comparative performance
    r.h1("5. Comparative Performance")
    py = prev["year"] if prev else year - 1
    bases = ("Percentages are of the students reviewed that year, for the honours rows of that year's qualifiers, and for "
             "credits passed of the credits registered.")
    if prev:
        ph = prev["h"]

        def pv(k):
            return V(prev["cats"].get(k))
        p_N, p_qual = V(prev["total"]), pv("QUAL")
        p_good, p_fch, p_hons = p_qual + pv("CONT"), V(ph.get("fch")), V(ph.get("hons"))
        p_reg, p_pass = V(ph.get("cr_reg")), V(ph.get("cr_pass"))
        comp = [
            ["Undergraduate students reviewed", n_(p_N), n_(N), trend(p_N, N)],
            ["Undergraduate completions", cp(p_qual, p_N), cp(qual, N), trend(p_qual, qual, p_N, N)],
            ["First-class honours", cp(p_fch, p_qual), cp(fch, qual), trend(p_fch, fch, p_qual, qual)],
            ["Honours", cp(p_hons, p_qual), cp(hons, qual), trend(p_hons, hons, p_qual, qual)],
            ["Qualify or continue without conditions", cp(p_good, p_N), cp(good, N), trend(p_good, good, p_N, N)],
            ["Credits passed", cp(p_pass, p_reg, 1), cp(cr_pass, cr_reg, 1), trend(p_pass, cr_pass, p_reg, cr_reg, 1)],
            ["Referred for review (FECR/FECC)", cp(pv("FECR"), p_N), cp(fecr, N), trend(pv("FECR"), fecr, p_N, N)],
            ["Recommended for exclusion (RENN)", cp(pv("RENN"), p_N), cp(renn, N), trend(pv("RENN"), renn, p_N, N)],
        ]
        caption = f"Undergraduate figures for {py} and {year} from the FEC page's Department Statistics. {bases}"
    else:
        comp = [
            ["Undergraduate students reviewed", TBC, n_(N), ""],
            ["Undergraduate completions", TBC, cp(qual, N), ""],
            ["First-class honours", TBC, cp(fch, qual), ""],
            ["Honours", TBC, cp(hons, qual), ""],
            ["Credits passed", TBC, cp(cr_pass, cr_reg, 1), ""],
        ]
        caption = (f"Undergraduate figures for {year} from the FEC page's Department Statistics. {bases} The {py} column "
                   f"is {TBC}.")
    comp += [["Postgraduate completions (Honours)", TBC, TBC, ""], ["Postgraduate completions (Masters)", TBC, TBC, ""]]
    r.table([["Measure", str(py), str(year), "Comments and trend"]] + comp, [58, 32, 32, 48], keep=True, caption=caption)
    if prev:
        measures = [("Qualifiers", p_qual, p_N, qual, N),
                    ("Honours (all classes)", p_fch + p_hons, p_qual, fch + hons, qual),
                    ("FEC review (FECR)", pv("FECR"), p_N, fecr, N),
                    ("Exclusion (RENN)", pv("RENN"), p_N, renn, N)]
        cats, vals, labels, colours = [], [], [], {}
        for label, a, a_base, b, b_base in measures:
            cats += [f"{label}, {py}", f"{label}, {year}"]
            vals += [a, b]
            labels += [cp(a, a_base), cp(b, b_base)]
            colours[len(vals) - 1] = SERIES[1]
        r.chart(cats, [{"name": "Students", "values": vals, "labels": labels, "point_colours": colours}],
                f"Undergraduate outcomes in {py} and {year}, all programmes, with {year} in dark blue. Percentages are of "
                "the students reviewed that year, and for honours of that year's qualifiers.",
                f"Bar chart comparing {py} and {year}: "
                + join(f"{label} {cp(a, ab)} and {cp(b, bb)}" for label, a, ab, b, bb in measures) + ".")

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
             # the day the report is made, as on the masthead (Robyn, 12 Dec 2026: "the date is going to need to be
             # autogenerated when this is run")
             ["Date", long_date()]], [40, 130], header=False, keep=True)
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


def long_date(day=None):
    """A date as the report writes it, "12 December 2026": today's unless a day is given."""
    day = day or dt.date.today()
    return f"{day.day} {day.strftime('%B %Y')}"


def report_fields(year):
    """The masthead, title and footer text of the template."""
    return {"TITLE": TITLE, "TITLE_FOOTER": TITLE, "KIND": "Report",
            "SUBTITLE": f"End-of-year results {year}, undergraduate programmes",
            "DATE": long_date()}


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
