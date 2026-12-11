#!/usr/bin/env python3
"""
Deterministic UCT EEE Student Advising & Progression CLI Helper.

Wraps the source-of-truth `feccheck` engine (`crs_parser.py`, `program_defs.py`,
`fec_check.py`, and `timetable_schedule.json`) to provide zero-hallucination:
  1. Student record lookup (by Campus ID / Name in CRS CSVs, pasted CRS excerpts,
     or synthetic JSON course lists for conversational queries).
  2. Complete qualification, core/elective (`tcert`), equivalency, Honours,
     N+1/N+2, Additional Assessment (`aa_course`), and 7-scenario What-If audits.
  3. Registration proposal validation: Prerequisites, Corequisites, Capstone
     (`EEE4022S/F`) rules, Hard vs Soft (`_P`) Timetable Clashes, and credit load.
  4. Cohort triage across a CRS dump (staff mode only).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


def _find_feccheck_dir() -> Path:
    env_dir = os.environ.get("FECCHECK_DIR")
    if env_dir and (Path(env_dir) / "fec_check.py").is_file():
        return Path(env_dir).resolve()

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "fec_check.py").is_file() and (parent / "program_defs.py").is_file():
            return parent
        candidate = parent / "feccheck"
        if (candidate / "fec_check.py").is_file() and (candidate / "program_defs.py").is_file():
            return candidate

    cwd = Path.cwd().resolve()
    for base in [cwd, cwd / "feccheck", *cwd.parents]:
        if (base / "fec_check.py").is_file():
            return base
    raise FileNotFoundError("Could not locate feccheck directory containing fec_check.py and program_defs.py")


FECCHECK_DIR = _find_feccheck_dir()
if str(FECCHECK_DIR) not in sys.path:
    sys.path.insert(0, str(FECCHECK_DIR))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from crs_parser import (  # noqa: E402
    SREC_HEADERS,
    YSTATS_HEADERS,
    apply_delta_records,
    apply_update,
    parse_delta_dataframe,
    parsecrsinput,
)
from fec_check import EEE_PROGS, FECCheck, DJPP_CODE_MAP, LEAV_CODE_MAP  # noqa: E402
from program_defs import (  # noqa: E402
    COURSE_COREQUISITES,
    COURSE_CREDITS,
    COURSE_EQUIVALENCIES,
    COURSE_PREREQUISITES,
    PROGRAM_SPECS,
    TIMETABLE_SEMESTER_1,
    TIMETABLE_SEMESTER_2,
)

PROG_DESCRIPTIONS = {
    "EB009": "BSc(Eng) in Electrical Engineering",
    "EB809": "BSc(Eng) in Electrical Engineering (ASPECT)",
    "EB011": "BSc(Eng) in Mechatronics",
    "EB811": "BSc(Eng) in Mechatronics (ASPECT)",
    "EB022": "BSc(Eng) in Electrical & Computer Engineering",
    "EB822": "BSc(Eng) in Electrical & Computer Engineering (ASPECT)",
}

TFER_DESCRIPTIONS = {
    0: "Standard direct-entry (tfer = 0)",
    1: "Internal UCT transfer (tfer = 1)",
    2: "External transfer with credits (tfer = 2)",
    3: "Interrupted / left & returned to EEE (tfer = 3)",
    -1: "Non-EEE / unclassified (tfer = -1)",
}

PERIOD_LABELS = [
    ("1", "08:00"),
    ("2", "09:00"),
    ("3", "10:00"),
    ("4", "11:00"),
    ("5", "12:00"),
    ("M", "13:00"),
    ("6", "14:00"),
    ("7", "15:00"),
    ("8", "16:00"),
    ("9", "17:00"),
]
DAY_LABELS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def _candidate_crs_dirs() -> List[Path]:
    """Return cross-platform search directories (env var, macOS/Windows OneDrive FEC, workspace)."""
    dirs: List[Path] = []
    env_crs = os.environ.get("FECCHECK_CRS_DIR")
    if env_crs:
        dirs.append(Path(env_crs))

    # Windows / cross-platform OneDrive environment variables
    for env_key in ("OneDriveCommercial", "ONEDRIVECOMMERCIAL", "OneDrive", "ONEDRIVE"):
        od_root = os.environ.get(env_key)
        if od_root:
            dirs.append(Path(od_root) / "EE Department" / "FEC")

    # Standard macOS & Windows home directory OneDrive locations
    try:
        home = Path.home()
        dirs.append(home / "OneDrive - University of Cape Town" / "EE Department" / "FEC")
        cloud_storage = home / "Library" / "CloudStorage"
        if cloud_storage.is_dir():
            for od_dir in sorted(cloud_storage.glob("OneDrive*")):
                dirs.append(od_dir / "EE Department" / "FEC")
    except Exception:
        pass

    dirs.extend([FECCHECK_DIR, FECCHECK_DIR.parent])
    return dirs


def discover_default_crs_files() -> List[Path]:
    """Find candidate CRS CSV dumps across OneDrive FEC and workspace, prioritising CURRENT_ADVISING_CRS.csv."""
    canonical: List[Path] = []
    candidates: List[Path] = []
    seen: Set[Path] = set()
    for d in _candidate_crs_dirs():
        try:
            if not d.is_dir():
                continue
            canon_file = d / "CURRENT_ADVISING_CRS.csv"
            if canon_file.is_file():
                rp = canon_file.resolve()
                if rp not in seen:
                    seen.add(rp)
                    canonical.append(rp)
            for p in d.glob("*.csv"):
                rp = p.resolve()
                if rp in seen:
                    continue
                name_upper = p.name.upper()
                if "GPA" in name_upper:
                    continue
                if "CSV" in name_upper or "CRS" in name_upper:
                    seen.add(rp)
                    candidates.append(rp)
        except PermissionError:
            continue
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return canonical + candidates


def load_course_titles() -> Dict[str, str]:
    """Build a course-code -> course-title map from available CRS CSVs if fast, or fallback."""
    titles: Dict[str, str] = {}
    for csv_path in discover_default_crs_files():
        try:
            stinfo, _ = parsecrsinput(str(csv_path), maxrec=80)
            for rec in stinfo:
                srec = rec.get("srec")
                if isinstance(srec, pd.DataFrame) and not srec.empty:
                    for _, r in srec.iterrows():
                        code = str(r["course"]).strip()
                        title = str(r["coursen"]).strip()
                        if code and title and code not in titles and title != "Updated/New Course":
                            titles[code] = title
            if len(titles) > 40:
                break
        except Exception:
            continue
    return titles


def ensure_crs_excerpt_parseable(raw_text: str) -> str:
    """Ensure a pasted CRS snippet has a valid header and trailing ',Passed:' marker."""
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        return raw_text
    has_passed = any("Passed:" in ln for ln in lines)
    if not has_passed:
        lines.append(",Passed:,,,,")
    return "\n".join(lines) + "\n"


def extract_student_slice_from_csv(csv_path: Path, campus_id: Optional[str], name_query: Optional[str]) -> List[Dict[str, Any]]:
    """
    Fast scan of a potentially huge CRS CSV to extract only matching student blocks
    before invoking parsecrsinput, avoiding parsing thousands of unrelated records.
    """
    cid_upper = campus_id.strip().upper() if campus_id else None
    name_upper = name_query.strip().upper() if name_query else None

    header_re = re.compile(r"[A-Z]{6}[0-9]{3}")
    matched_blocks: List[str] = []
    current_block: List[str] = []
    in_match = False

    with open(csv_path, "r", encoding="latin-1", errors="replace") as f:
        for line in f:
            # Check if this line starts a new student record
            if header_re.search(line):
                # Verify via lightweight CSV split like crs_parser
                cleaned = re.sub(r'""(.*?)""', r'"\1"', line).strip().rstrip(";").strip('"')
                try:
                    import csv as _csv
                    row = next(_csv.reader(io.StringIO(cleaned)))
                except Exception:
                    row = []
                if len(row) > 2 and re.match(r"^[A-Z]{6}[0-9]{3}$", row[2].strip()):
                    if in_match and current_block:
                        matched_blocks.append("".join(current_block))
                    current_block = []
                    rec_cid = row[2].strip().upper()
                    rec_empl = row[3].strip().upper() if len(row) > 3 else ""
                    rec_name = f"{row[0]},{row[1]}".upper()
                    if cid_upper:
                        in_match = (rec_cid == cid_upper) or (rec_empl == cid_upper)
                    elif name_upper:
                        in_match = name_upper in rec_name
                    else:
                        in_match = False

            if in_match:
                current_block.append(line)
                if "Passed:" in line:
                    matched_blocks.append("".join(current_block))
                    current_block = []
                    in_match = False

    if in_match and current_block:
        matched_blocks.append(ensure_crs_excerpt_parseable("".join(current_block)))

    if not matched_blocks:
        return []

    combined_text = "\n".join(matched_blocks)
    with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
        tf.write(combined_text)
        temp_path = tf.name
    try:
        stinfo, _ = parsecrsinput(temp_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return stinfo


def build_synthetic_record(spec: Dict[str, Any]) -> Dict[str, Any]:
    """
    Construct a FECCheck-compatible `strec` from a JSON dictionary for conversational
    advising queries where no raw CRS dump is available.
    """
    cid = str(spec.get("campus_id", "SYNTH001")).strip().upper()
    name = str(spec.get("name", "Student, Synthetic")).strip()
    emplid = str(spec.get("empl_id", "0000000")).strip()
    prog = str(spec.get("program", "EB009")).strip().upper()

    courses_in = spec.get("courses", [])
    years_in = spec.get("years", [])

    # Infer years from courses if years_in omitted
    if not years_in:
        inferred_years = sorted({int(c.get("yt", 2026)) for c in courses_in} or {2026})
        for idx, yr in enumerate(inferred_years, start=1):
            ayos_names = {1: "First Year", 2: "Second Yr", 3: "Third Year", 4: "Fourth Yr", 5: "Fifth Year"}
            years_in.append({
                "yr": yr,
                "tt": "R",
                "preg": prog,
                "pnam": PROG_DESCRIPTIONS.get(prog, prog),
                "ayosn": ayos_names.get(idx, f"Year {idx}"),
                "pcode": "CONT" if idx < len(inferred_years) else "",
                "Cum": float(spec.get("gpa", 60.0)),
                "Wghtd": float(spec.get("gpa", 60.0)),
                "Term": float(spec.get("term_gpa", spec.get("gpa", 60.0))),
            })

    srec_rows = []
    for c in courses_in:
        code = str(c["course"]).strip().upper()
        yt = int(c.get("yt", years_in[-1]["yr"]))
        perc = str(c.get("perc", "")).strip()
        symbol = str(c.get("symbol", "")).strip()
        default_cr = float(COURSE_CREDITS.get(code, COURSE_CREDITS.get(code[:7], 16)))
        crt = float(c.get("crt", default_cr))

        num_perc = pd.to_numeric(perc, errors="coerce")
        is_pass = (
            (pd.notna(num_perc) and float(num_perc) >= 50.0)
            or perc in {"PA", "UP", "50C", "CX", "EX", "CR"}
        )
        if not symbol:
            if is_pass:
                symbol = "PA"
            elif perc.endswith("S") and len(perc) > 1:
                symbol = "FS"
            elif perc in {"UF", "F"} or (pd.notna(num_perc) and float(num_perc) < 50.0):
                symbol = "F"
        cre = float(c["cre"]) if "cre" in c else (crt if is_pass else 0.0)
        title = str(c.get("coursen", c.get("title", code)))
        srec_rows.append([code, yt, perc, symbol, cre, crt, title])

    srec_df = pd.DataFrame(srec_rows, columns=SREC_HEADERS)
    if not srec_df.empty:
        srec_df = srec_df.drop_duplicates(subset=["course", "yt"], keep="first")

    ystats_rows = []
    cum_credits = 0.0
    for y in years_in:
        yr = int(y["yr"])
        yr_cre = float(srec_df[srec_df["yt"] == yr]["cre"].sum()) if not srec_df.empty else 0.0
        yr_crt = float(srec_df[srec_df["yt"] == yr]["crt"].sum()) if not srec_df.empty else 0.0
        cum_credits += yr_cre
        te = float(y.get("TE", yr_crt))
        ce = float(y.get("CE", cum_credits))
        wghtd = float(y.get("Wghtd", spec.get("gpa", 60.0)))
        term = float(y.get("Term", spec.get("term_gpa", wghtd)))
        cum = float(y.get("Cum", spec.get("gpa", wghtd)))
        ystats_rows.append([
            yr,
            str(y.get("tt", "R")),
            str(y.get("preg", prog)).upper(),
            str(y.get("pnam", PROG_DESCRIPTIONS.get(prog, prog))),
            str(y.get("ayosn", "First Year")),
            str(y.get("pcode", "")).upper(),
            str(y.get("progc", "")),
            0.0, 0.0, 0.0, 0.0, yr_crt, te, ce, wghtd, term, cum,
        ])

    ystats_df = pd.DataFrame(ystats_rows, columns=YSTATS_HEADERS)
    sinfo = [name, cid, emplid, prog, "", prog, "", "", "", ""]
    return {"sinfo": sinfo, "ystats": ystats_df, "srec": srec_df}


def apply_custom_overrides(
    strec: Dict[str, Any],
    as_program: Optional[str] = None,
    pass_courses: Optional[List[str]] = None,
    fail_courses: Optional[List[str]] = None,
    add_courses: Optional[List[str]] = None,
    loa_courses: Optional[List[str]] = None,
    leave_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Clone `strec` and apply optional program override or custom course simulations.

    loa_courses: current-year courses to mark as cancelled under a leave of absence,
    exactly as the CRS shows them (mark 'LOA', symbol 'LOA', 0 credits earned).
    leave_message: if given (and the CRS has no 'Leave of Absence as of' line already),
    the student is treated as on leave, which switches FECCheck to its leave-of-absence
    branch (LCNT, or LEAV codes with the 0.5x single-semester thresholds).
    """
    out = {
        "sinfo": list(strec["sinfo"]),
        "ystats": strec["ystats"].copy(deep=True),
        "srec": strec["srec"].copy(deep=True),
    }
    if strec.get("leavmess"):
        out["leavmess"] = strec["leavmess"]

    cyear = int(out["ystats"]["yr"].max()) if not out["ystats"].empty else 2026

    if as_program:
        prog = as_program.strip().upper()
        out["sinfo"][3] = prog
        if not out["ystats"].empty:
            # Set latest year program to simulated EEE program if not already in EEE
            last_idx = out["ystats"].index[-1]
            if out["ystats"].loc[last_idx, "preg"] not in EEE_PROGS or prog in EEE_PROGS:
                out["ystats"].loc[last_idx, "preg"] = prog

    srec_df = out["srec"]

    if add_courses:
        for raw in add_courses:
            code = raw.strip().upper()
            if not code:
                continue
            exists = ((srec_df["course"] == code) & (srec_df["yt"] == cyear)).any()
            if not exists:
                cr = float(COURSE_CREDITS.get(code, COURSE_CREDITS.get(code[:7], 16)))
                new_row = pd.DataFrame(
                    [[code, cyear, "", "", 0.0, cr, "Simulated Registration"]],
                    columns=SREC_HEADERS,
                )
                srec_df = pd.concat([srec_df, new_row], ignore_index=True)

    if pass_courses:
        for item in pass_courses:
            if ":" in item:
                code, mark = item.split(":", 1)
                code, mark = code.strip().upper(), mark.strip()
            else:
                code, mark = item.strip().upper(), "PA"
            if not code:
                continue
            mask = (srec_df["course"] == code) & (srec_df["yt"] == cyear)
            if not mask.any():
                cr = float(COURSE_CREDITS.get(code, COURSE_CREDITS.get(code[:7], 16)))
                new_row = pd.DataFrame(
                    [[code, cyear, mark, "PA", cr, cr, "Simulated Pass"]],
                    columns=SREC_HEADERS,
                )
                srec_df = pd.concat([srec_df, new_row], ignore_index=True)
            else:
                srec_df.loc[mask, "perc"] = mark
                srec_df.loc[mask, "symbol"] = "PA"
                srec_df.loc[mask, "cre"] = srec_df.loc[mask, "crt"]

    if fail_courses:
        for raw in fail_courses:
            code = raw.strip().upper()
            if not code:
                continue
            mask = (srec_df["course"] == code) & (srec_df["yt"] == cyear)
            if mask.any():
                srec_df.loc[mask, "perc"] = "UF"
                srec_df.loc[mask, "symbol"] = "F"
                srec_df.loc[mask, "cre"] = 0.0

    if loa_courses:
        for raw in loa_courses:
            code = raw.strip().upper()
            if not code:
                continue
            mask = (srec_df["course"] == code) & (srec_df["yt"] == cyear)
            if mask.any():
                srec_df.loc[mask, "perc"] = "LOA"
                srec_df.loc[mask, "symbol"] = "LOA"
                srec_df.loc[mask, "cre"] = 0.0

    if leave_message and not out.get("leavmess"):
        out["leavmess"] = leave_message

    out["srec"] = srec_df
    return out


# ---------------------------------------------------------------------------
# Prerequisite, Corequisite, Equivalence & Timetable Clash Checking
# ---------------------------------------------------------------------------

def is_req_token_satisfied(req_token: str, passed_set: Set[str]) -> Tuple[bool, str]:
    """
    Check if a prerequisite/corequisite token (which may be 7-char prefix like 'MAM1020'
    or full 8-char code like 'EEE2045F') is satisfied by `passed_set` directly or via
    `COURSE_EQUIVALENCIES`.
    """
    req_token = req_token.strip().upper()
    # 1. Exact match
    if req_token in passed_set:
        return True, req_token

    # 2. Prefix match if token has 7 chars (no term suffix, e.g., 'MAM1020' matches 'MAM1020F'/'MAM1020S')
    if len(req_token) == 7:
        for p in sorted(passed_set):
            if p[:7] == req_token:
                return True, p

    # 3. Equivalencies check (for exact token or any 8-char variant matching a 7-char prefix)
    for eq_entry in COURSE_EQUIVALENCIES:
        lhs = str(eq_entry[0]).upper()
        lhs_matches = (lhs == req_token) or (len(req_token) == 7 and lhs[:7] == req_token)
        if not lhs_matches:
            continue
        for alt in eq_entry[1:]:
            if isinstance(alt, (list, tuple)):
                sub_ev = []
                ok = True
                for sub in alt:
                    sub_u = str(sub).upper()
                    if sub_u in passed_set:
                        sub_ev.append(sub_u)
                    else:
                        ok = False
                        break
                if ok:
                    return True, "+".join(sub_ev)
            else:
                alt_u = str(alt).upper()
                if alt_u in passed_set:
                    return True, alt_u
                if len(alt_u) == 7:
                    for p in sorted(passed_set):
                        if p[:7] == alt_u:
                            return True, p

    return False, ""


def find_prereq_rule(course_code: str) -> Optional[List[Any]]:
    """Find matching prerequisite rule in COURSE_PREREQUISITES (exact 8-char or 7-char prefix)."""
    code = course_code.strip().upper()
    for rule in COURSE_PREREQUISITES:
        lhs = str(rule[0]).upper()
        if lhs == code or (len(lhs) == 7 and code[:7] == lhs):
            return rule[1:]
    return None


def find_coreq_rules(course_code: str) -> List[List[Any]]:
    code = course_code.strip().upper()
    matches = []
    for rule in COURSE_COREQUISITES:
        lhs = str(rule[0]).upper()
        if lhs == code or (len(lhs) == 7 and code[:7] == lhs):
            matches.append(rule[1:])
    return matches


def check_timetable_clashes(proposed_courses: Sequence[str]) -> Dict[str, Any]:
    """
    Evaluate Semester 1 and Semester 2 timetable slots and detect:
      - Hard Clashes: Lecture vs Lecture in same [Semester, Period, Day]
      - Soft Clashes: Practical/Tutorial (`_P`) overlap in same [Semester, Period, Day]
      - Unlisted courses: Not in TIMETABLE_SEMESTER_1 / TIMETABLE_SEMESTER_2
    """
    prop_clean = [c.strip().upper() for c in proposed_courses if c.strip()]
    prop_set = set(prop_clean)

    all_grid_courses: Set[str] = set()
    for grid in (TIMETABLE_SEMESTER_1, TIMETABLE_SEMESTER_2):
        for period_row in grid:
            for day_cell in period_row:
                for token in day_cell:
                    all_grid_courses.add(token.replace("_P", "").upper())

    hard_clashes: List[Dict[str, Any]] = []
    soft_clashes: List[Dict[str, Any]] = []
    schedule_slots: List[Dict[str, Any]] = []

    for sem_num, grid in ((1, TIMETABLE_SEMESTER_1), (2, TIMETABLE_SEMESTER_2)):
        for p_idx, period_row in enumerate(grid):
            p_label, p_time = PERIOD_LABELS[p_idx]
            for d_idx, day_cell in enumerate(period_row):
                day_name = DAY_LABELS[d_idx]
                present_tokens = [
                    tok for tok in day_cell if tok.replace("_P", "").upper() in prop_set
                ]
                for tok in present_tokens:
                    schedule_slots.append({
                        "semester": sem_num,
                        "period": p_label,
                        "time": p_time,
                        "day": day_name,
                        "entry": tok,
                        "is_practical": tok.endswith("_P"),
                    })
                # Distinct base courses occupying this exact slot
                base_courses = {tok.replace("_P", "").upper() for tok in present_tokens}
                if len(base_courses) > 1:
                    lecture_tokens = [tok for tok in present_tokens if not tok.endswith("_P")]
                    lecture_bases = {tok.upper() for tok in lecture_tokens}
                    clash_item = {
                        "semester": sem_num,
                        "period": p_label,
                        "time": p_time,
                        "day": day_name,
                        "entries": present_tokens,
                    }
                    if len(lecture_bases) >= 2:
                        hard_clashes.append(clash_item)
                    else:
                        soft_clashes.append(clash_item)

    unlisted = []
    for c in prop_clean:
        if c in {"EEE1000X", "EEE3000X", "EEE4022S", "EEE4022F", "EEE4124C"}:
            continue
        if c not in all_grid_courses:
            unlisted.append(c)

    return {
        "timetable_year": 2027,
        "proposed_courses": prop_clean,
        "hard_clashes": hard_clashes,
        "soft_clashes": soft_clashes,
        "unlisted_in_eee_grid": unlisted,
        "unlisted_courses": unlisted,
        "schedule_slots": schedule_slots,
    }


def evaluate_registration_proposal(
    proposed_courses: Sequence[str],
    passed_courses: Set[str],
    program_code: Optional[str] = None,
    yfdreg: int = 2026,
    assume_s1_passed_for_s2: bool = True,
) -> Dict[str, Any]:
    """Validate prerequisites, corequisites, capstone constraints, credits, and clashes."""
    prop_list = [c.strip().upper() for c in proposed_courses if c.strip()]
    prop_set = set(prop_list)

    s1_proposed = {c for c in prop_list if len(c) >= 8 and c[7] in {"F", "A"}}

    course_checks: List[Dict[str, Any]] = []
    total_credits = 0
    s1_credits = 0
    s2_credits = 0

    for code in prop_list:
        cr = COURSE_CREDITS.get(code, COURSE_CREDITS.get(code[:7], 16))
        total_credits += cr
        term_char = code[7] if len(code) >= 8 else ""
        if term_char in {"F", "A"}:
            s1_credits += cr
        elif term_char in {"S", "C"}:
            s2_credits += cr

        already_sat, already_ev = is_req_token_satisfied(code, passed_courses)

        # Effective passed set for S2 courses can optionally assume proposed S1 courses pass
        effective_passed = set(passed_courses)
        assumed_s1_used: List[str] = []
        if assume_s1_passed_for_s2 and term_char in {"S", "C"}:
            effective_passed |= s1_proposed

        prereq_rule = find_prereq_rule(code)
        missing_prereqs: List[str] = []
        satisfied_prereqs: List[str] = []
        if prereq_rule:
            for item in prereq_rule:
                if isinstance(item, (list, tuple)):
                    group_sat = False
                    for opt in item:
                        ok, ev = is_req_token_satisfied(str(opt), passed_courses)
                        if ok:
                            satisfied_prereqs.append(f"[{' OR '.join(item)}] via {ev}")
                            group_sat = True
                            break
                        if assume_s1_passed_for_s2 and term_char in {"S", "C"}:
                            ok_s1, ev_s1 = is_req_token_satisfied(str(opt), effective_passed)
                            if ok_s1:
                                satisfied_prereqs.append(f"[{' OR '.join(item)}] via {ev_s1} (requires S1 pass)")
                                assumed_s1_used.append(ev_s1)
                                group_sat = True
                                break
                    if not group_sat:
                        missing_prereqs.append(f"One of ({' OR '.join(str(x) for x in item)})")
                else:
                    ok, ev = is_req_token_satisfied(str(item), passed_courses)
                    if ok:
                        satisfied_prereqs.append(f"{item} via {ev}")
                    elif assume_s1_passed_for_s2 and term_char in {"S", "C"}:
                        ok_s1, ev_s1 = is_req_token_satisfied(str(item), effective_passed)
                        if ok_s1:
                            satisfied_prereqs.append(f"{item} via {ev_s1} (requires S1 pass)")
                            assumed_s1_used.append(ev_s1)
                        else:
                            missing_prereqs.append(str(item))
                    else:
                        missing_prereqs.append(str(item))

        coreq_rules = find_coreq_rules(code)
        missing_coreqs: List[str] = []
        pool_with_coreg = effective_passed | prop_set
        for crule in coreq_rules:
            for item in crule:
                if isinstance(item, (list, tuple)):
                    if not any(is_req_token_satisfied(str(opt), pool_with_coreg)[0] for opt in item):
                        missing_coreqs.append(f"Coreq: one of ({' OR '.join(str(x) for x in item)})")
                else:
                    if not is_req_token_satisfied(str(item), pool_with_coreg)[0]:
                        missing_coreqs.append(f"Coreq: {item}")

        warnings: List[str] = []
        if already_sat:
            warnings.append(f"Already satisfied via {already_ev}")
        if assumed_s1_used:
            warnings.append(f"Conditional on passing S1 course(s): {', '.join(sorted(set(assumed_s1_used)))}")

        if code == "EEE4022F":
            warnings.append("EEE4022F (first-semester project) only by special permission of the programme convener; plan EEE4022S")
        # Special EEE4022S / EEE4022F capstone checks (Handbook rules)
        if code in {"EEE4022S", "EEE4022F"}:
            same_sem_other_cr = (s2_credits - cr) if code == "EEE4022S" else (s1_credits - cr)
            if same_sem_other_cr > 32:
                warnings.append(
                    f"Handbook EEE4022 co-registration limit: {same_sem_other_cr} other credits in same semester (> 32 cr max without HoD concession)"
                )
            if program_code:
                std_prog = program_code[:2] + "0" + program_code[3:]
                specs = [
                    p for p in PROGRAM_SPECS
                    if p["code"] == std_prog and p["start_year"] <= yfdreg <= p["end_year"]
                ]
                if specs:
                    yr123_cores = [
                        c for c in specs[0]["core"]
                        if c not in {"EEE4113F", "CML4607F", "EEE4125C", "EEE4124C", "EEE4022S", "EEE1000X", "EEE3000X", "COMPSTUD"}
                    ]
                    unmet_123 = [
                        c for c in yr123_cores if not is_req_token_satisfied(c, effective_passed)[0]
                    ]
                    if unmet_123:
                        warnings.append(
                            f"Handbook EEE4022 rule requires all 1st–3rd year cores passed; unmet: {', '.join(unmet_123)}"
                        )

        course_checks.append({
            "course": code,
            "credits": cr,
            "already_satisfied": already_sat,
            "prereqs_ok": len(missing_prereqs) == 0,
            "missing_prereqs": missing_prereqs,
            "satisfied_prereqs": satisfied_prereqs,
            "coreqs_ok": len(missing_coreqs) == 0,
            "missing_coreqs": missing_coreqs,
            "warnings": warnings,
        })

    clash_report = check_timetable_clashes(prop_list)
    return {
        "total_proposed_credits": total_credits,
        "s1_credits": s1_credits,
        "s2_credits": s2_credits,
        "course_checks": course_checks,
        "timetable": clash_report,
    }


# ---------------------------------------------------------------------------
# Full Student Audit Assembly & Formatting
# ---------------------------------------------------------------------------

def _assemble_lenses(
    strec: Dict[str, Any],
    cpcs: Dict[str, Any],
    pcres: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """
    Build all yearly FEC activity lenses and raw What-If lenses from cpcs + pcres:
      - eoy_exam:  End-of-Year FEC (Nov/Dec — before Jan supps)
      - eoy_final: Post-Supp Final FEC (Jan/Feb — after supps)
      - cleanup:   Curriculum Cleanup (Feb/Mar & Aug — assumes all registered courses pass)
      - midyear:   Mid-Year FEC (June/July — S1 marks in, assumes Sem 2 courses pass)
      - curr, py, ps2, pspremb, fspremb, fsfrem: Direct scenario lenses
    """
    srec_df: pd.DataFrame = strec["srec"]
    ystats_df: pd.DataFrame = strec["ystats"]
    cyear = int(ystats_df["yr"].max()) if not ystats_df.empty else 2026
    reg_cyear = srec_df[srec_df["yt"] == cyear] if not srec_df.empty else srec_df

    pcs_curr = cpcs["pcs_curr"]
    pcs_py = cpcs["pcs_pY"]
    pcs_ps2 = cpcs["pcs_pS2"]
    pcs_pspremb = cpcs["pcs_pspremb"]
    pcs_fspremb = cpcs["pcs_fspremb"]
    pcs_fsfrem = cpcs["pcs_fsfrem"]
    pcsp = pcres["pcsp"]

    # 1. Curriculum Cleanup (post-registration check using PY = pass all registered)
    has_s2 = bool(reg_cyear["course"].astype(str).str.endswith(("S", "W", "C")).any()) if not reg_cyear.empty else True
    if pcs_py["pc"] == "QUAL":
        cl_code = "POTA" if has_s2 else "POTS"
        h_tag = f" ({pcs_py['hons']})" if pcs_py.get("hons") else ""
        cl_msg = f"Potential {'April' if has_s2 else 'September'} Qualifier{h_tag} if registered courses pass"
    elif pcs_py["pc"] == "QUAS":
        cl_code = "QUAS"
        cl_msg = f"Qualifies if registered courses + Prac Training pass ({pcs_py['pmess']})"
    elif pcs_py["pc"] in ("RENN", "FECR"):
        cl_code = str(pcs_py["pc"])
        cl_msg = f"REG DANGER: Even passing 100% of {cyear} courses yields {cl_code} ({pcs_py['pmess']})"
    elif pcs_py["totalcr"] >= pcs_py["rcurcr"] and pcs_py["cmissing"]:
        cl_code = "FECR"
        cl_msg = f"Near-grad credits ({pcs_py['totalcr']:.0f} cr) if passed, BUT missing core/elective: {', '.join(pcs_py['cmissing'])}"
    else:
        cl_code = "CONT"
        cl_msg = f"Valid registration ({pcs_py['ccrp']:.0f} cr in {cyear} -> CONT if passed)"

    # 2. Mid-Year FEC (June/July: S1 results in, assume S2 courses pass = PS2 vs PsPremB)
    if pcs_curr["pc"] == "QUAL":
        my_code = "QUAL"
        my_msg = f"Mid-Year Qualifier {pcs_curr['pmess']}".strip()
    elif pcsp["pc"] == "QUAL":
        my_code = "QUAS"
        my_msg = "Mid-Year Sept Qualifier pending S1 Supp/DE or Prac Training"
    elif pcs_ps2["pc"] == "QUAL":
        my_code = "POTA"
        my_msg = "On track for April Graduation if Sem 2 passes"
    elif pcs_pspremb["pc"] == "QUAL":
        my_code = "QUAS"
        my_msg = "On track for April Graduation if S1 Supp/DE + Sem 2 pass"
    elif pcs_ps2["pc"] == "CONT":
        my_code = "CONT"
        my_msg = f"On track if Sem 2 passes ({pcs_ps2['ccrp']:.0f} cr full year)"
    elif pcs_ps2["pc"] == "RENN" and pcs_pspremb["pc"] == "CONT":
        my_code = "SUPP"
        my_msg = f"Needs S1 Supp/DE + Sem 2 to reach CONT ({pcs_ps2['pmess']} vs {pcs_pspremb['pmess']})"
    elif pcs_ps2["pc"] in ("RENN", "FECR") and pcs_pspremb["pc"] in ("CONT", "FECR") and pcs_ps2["pc"] != pcs_pspremb["pc"]:
        my_code = "FECP"
        my_msg = f"Mid-Year Pending S1 Supp/DE: {pcs_ps2['pc']} ({pcs_ps2['pmess']}) vs {pcs_pspremb['pc']}"
    else:
        my_code = str(pcs_ps2["pc"])
        my_msg = f"Mid-Year Risk: even passing all Sem 2 yields {my_code} ({pcs_ps2['pmess']})"

    def _pack(
        code: str,
        msg: str,
        ref_pcs: Dict[str, Any],
        alt_code: str = "",
        alt_msg: str = "",
        alt_pcs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return {
            "pc": str(code),
            "pmess": str(msg or ""),
            "ccrp": float(ref_pcs["ccrp"]),
            "totalcr": float(ref_pcs["totalcr"]),
            "gpa": round(float(ref_pcs["gpa"]), 2),
            "alt_pc": str(alt_code),
            "alt_pmess": str(alt_msg),
            "alt_ccrp": float(alt_pcs["ccrp"]) if alt_pcs is not None else None,
        }

    return {
        "eoy_exam": _pack(pcres["pc"], pcres["pmess"], pcs_curr, pcsp["pc"], pcsp["pmess"], pcsp),
        "eoy_final": _pack(pcres["eoy_final_code"], pcres["eoy_final_message"], pcs_curr, pcsp["pc"], pcsp["pmess"], pcsp),
        "cleanup": _pack(cl_code, cl_msg, pcs_py, pcs_curr["pc"], pcs_curr["pmess"], pcs_curr),
        "midyear": _pack(my_code, my_msg, pcs_ps2, pcs_pspremb["pc"], pcs_pspremb["pmess"], pcs_pspremb),
        "curr": _pack(pcs_curr["pc"], pcs_curr["pmess"], pcs_curr),
        "py": _pack(pcs_py["pc"], pcs_py["pmess"], pcs_py),
        "ps2": _pack(pcs_ps2["pc"], pcs_ps2["pmess"], pcs_ps2),
        "pspremb": _pack(pcs_pspremb["pc"], pcs_pspremb["pmess"], pcs_pspremb),
        "fspremb": _pack(pcs_fspremb["pc"], pcs_fspremb["pmess"], pcs_fspremb),
        "fsfrem": _pack(pcs_fsfrem["pc"], pcs_fsfrem["pmess"], pcs_fsfrem),
    }


# ---------------------------------------------------------------------------
# Outstanding requirements for graduation (local addition, 10 Dec 2026).
# Graduate attributes (GA1 to GA11), complementary studies, vacation work,
# electives, core and credits. The GA rules are the Mechatronics convener's
# FEC spreadsheet formulas (July 2026 template, eb011 and eb811 sheets).
# Fred's FEC check has no GA logic of its own.
# ---------------------------------------------------------------------------
GA_NAMES = {
    "GA1": "Problem solving",
    "GA2": "Application of scientific and engineering knowledge",
    "GA3": "Engineering design",
    "GA4": "Investigations, experiments and data analysis",
    "GA5": "Use of engineering tools",
    "GA6": "Professional and technical communication",
    "GA7": "The engineer and the world",
    "GA8": "Individual and collaborative teamwork",
    "GA9": "Independent learning ability",
    "GA10": "Engineering professionalism",
    "GA11": "Project management and finance",
}
# Year limits from the Department's 2026 ECSA self-evaluation reports (Mechatronics,
# Electrical, Electrical and Computer; section 1.6.4 and section 4.3):
# - GA3 procedural design was assessed in EEE3088F until 2023 and in the programme's
#   design course (EEE3097S EC, EEE3098S EE, EEE3099S ME) from 2024. Non-procedural
#   design stays in EEE4113F.
# - GA5 was assessed in the third-year course (EEE3096S ME and EC, EEE3100S EE) until
#   2024 and in EEE4022 from 2025 (Robyn confirmed 2024, 10 Dec 2026).
# - EEE4006C/EEE4051C (GA6, 8, 10, 11) became EEE4125C and MEC4063C (GA7, 8) became
#   EEE4124C in 2022.
# A course counts for the old route only if the student passed it by that year
# (Robyn, 10 Dec 2026: it depends on when the student passed the course).
GA3_EEE3088F_LAST = 2023
GA5_THIRD_YEAR_LAST = 2024
_P = ["EEE4022S", "EEE4022F"]          # final-year project, either semester
_CAP = ["EEE4125C", "EEE4006C"]        # capstone design
_IMP = ["EEE4124C", "MEC4063C"]        # impact of engineering
# Each GA: a list of alternatives. An alternative is a list of groups, every
# group needs one pass from its list. "passed_by" maps a course to the last year
# a pass in it counts for this GA; "only_576" limits an alternative to the
# 576-credit curricula.


def _ga_rules(ga2: List[str], design: str, ga5_course: str) -> Dict[str, List[Dict[str, Any]]]:
    return {
        "GA1": [{"all": [_P]}],
        "GA2": [{"all": [list(ga2)]}],
        "GA3": [{"all": [[design], ["EEE4113F"]]},
                {"all": [["EEE3088F"], ["EEE4113F"]], "passed_by": {"EEE3088F": GA3_EEE3088F_LAST}}],
        "GA4": [{"all": [_P]}],
        "GA5": [{"all": [_P]}, {"all": [[ga5_course]], "passed_by": {ga5_course: GA5_THIRD_YEAR_LAST}}],
        "GA6": [{"all": [_P, _CAP]}],
        "GA7": [{"all": [["EEE4113F"], _IMP]}],
        "GA8": [{"all": [_P, ["EEE4113F"], _CAP, _IMP]}],
        "GA9": [{"all": [_P]}],
        "GA10": [{"all": [["EEE4113F"], _CAP]}],
        "GA11": [{"all": [["EEE4125C", "EEE4051C"]]}],
    }


GA_RULES_MECHATRONICS = _ga_rules(["EEE4118F", "EEE4119F", "EEE4120F"], "EEE3099S", "EEE3096S")
GA_RULES_BY_PROGRAMME: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
    "EB011": GA_RULES_MECHATRONICS,
    "EB009": _ga_rules(["EEE4118F", "EEE4121F", "EEE4126F"], "EEE3098S", "EEE3100S"),
    "EB022": _ga_rules(["EEE4118F", "EEE4120F", "EEE4121F"], "EEE3097S", "EEE3096S"),
}
# Older or special-permission codes still count as passes but are not offered
# as the way to meet a GA (EEE4022F only by special permission, Robyn 9 Dec 2026).
GA_OLD_CODES = {"EEE4022F", "EEE4006C", "MEC4063C", "EEE4051C"}
_GA_COMMON = ("GA1, GA4 and GA9 in EEE4022; GA6 in EEE4022 and EEE4125C; GA7 in EEE4113F and EEE4124C; GA8 in "
              "EEE4022, EEE4113F, EEE4124C and EEE4125C; GA10 in EEE4113F and EEE4125C; GA11 in EEE4125C. GA3 "
              "through EEE3088F only if passed in 2023 or earlier, GA5 through the third-year course only if "
              "passed in 2024 or earlier. A GA is met by passing the courses shown.")
GA_RULES_SOURCE = ("Exit-level GA courses from the Department's 2026 ECSA report for Mechatronics (section 4.3), "
                   "which agree with your FEC spreadsheet formulas: GA2 in EEE4118F, EEE4119F or EEE4120F; GA3 in "
                   "EEE3099S and EEE4113F; GA5 in EEE4022 or EEE3096S. " + _GA_COMMON)
GA_SOURCE_BY_PROGRAMME = {
    "EB011": GA_RULES_SOURCE,
    "EB009": ("Exit-level GA courses from the Department's 2026 ECSA report for Electrical Engineering (section 4.3): "
              "GA2 in EEE4118F, EEE4121F or EEE4126F; GA3 in EEE3098S and EEE4113F; GA5 in EEE4022 or EEE3100S. "
              + _GA_COMMON),
    "EB022": ("Exit-level GA courses from the Department's 2026 ECSA report for Electrical and Computer "
              "Engineering (section 4.3): GA2 in EEE4118F, EEE4120F or EEE4121F; GA3 in EEE3097S and EEE4113F; "
              "GA5 in EEE4022 or EEE3096S. " + _GA_COMMON),
}


def _ga_alt_text(alt: Dict[str, Any]) -> str:
    parts = [" or ".join(g) if len(g) > 1 else g[0] for g in alt["all"]]
    parts = [f"({p})" if " or " in p and len(alt["all"]) > 1 else p for p in parts]
    txt = " and ".join(parts)
    for code, yr in (alt.get("passed_by") or {}).items():
        txt += f" ({code} passed in {yr} or earlier)"
    return txt + (" (576-credit curricula only)" if alt.get("only_576") else "")


def ga_status(passed: Set[str], registered: Set[str], planned: Set[str], rcurcr: int,
              rules: Optional[Dict[str, List[Dict[str, Any]]]] = None,
              pass_years: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    """Status of each GA: met, registered (met if this year's courses pass),
    planned (met if the planned courses pass) or outstanding."""
    rules = rules or GA_RULES_MECHATRONICS

    def _has(code_set: Set[str], code: str) -> bool:
        return is_req_token_satisfied(code, code_set)[0]

    out = []
    for ga, alts in rules.items():
        live = [a for a in alts if not a.get("only_576") or rcurcr >= 576]
        status, evidence, needs = "outstanding", [], []
        for level, pool in (("met", passed), ("registered", passed | registered),
                            ("planned", passed | registered | planned)):
            for alt in live:
                hits = []
                apool = pool
                for code, yr in (alt.get("passed_by") or {}).items():
                    # only a pass on record by that year counts; this year's or a planned course does not
                    apool = apool - {code} if (code not in passed or (pass_years or {}).get(code, 9999) > yr) else apool
                for grp in alt["all"]:
                    hit = next((c for c in grp if _has(apool, c)), None)
                    if hit is None:
                        break
                    hits.append(hit)
                else:
                    status, evidence = level, hits
                    break
            if evidence:
                break
        if status != "met":
            # what is still missing, for the simplest live alternative
            best = None
            for alt in live:
                if alt.get("passed_by"):
                    continue   # can no longer be met this way
                miss = [g for g in alt["all"] if not any(_has(passed, c) for c in g)]
                if best is None or len(miss) < len(best):
                    best = miss
            needs = [" or ".join([c for c in g if c not in GA_OLD_CODES] or g) for g in (best or [])]
        out.append({
            "id": ga,
            "name": GA_NAMES.get(ga, ga),
            "status": status,
            "evidence": evidence,
            "needs": needs,
            "rule": "; or ".join(_ga_alt_text(a) for a in live),
        })
    return out


def _offered_electives(prog_code: str) -> Set[str]:
    """Electives on the newest curriculum's lists for this programme, i.e. still offered.
    Older options (HUB4045F, HUB2005F, EEE4123C, EEE2051L) count when passed but are not offered."""
    p_ = str(prog_code or "").strip().upper()
    std = p_[:2] + "0" + p_[3:] if len(p_) >= 5 else p_
    specs = [sp for sp in PROGRAM_SPECS if sp["code"] == std]
    if not specs:
        return set()
    newest = max(specs, key=lambda sp: sp["start_year"])
    return {str(o) for r in list(newest.get("necore", [])) + list(newest.get("cecore", [])) for o in r[1:]}


def _basket_named_owed(cgrp: Dict[str, Any], necore: List[Dict[str, Any]], passed: Set[str],
                       offered: Set[str]) -> float:
    """Credits that the named electives still owed (Mechatronics: two of EEE4117F, EEE4118F and
    EEE4119F) will add to a credit basket (48 elective credits), since they count towards it."""
    opts = set(cgrp.get("options") or [])
    tot = 0.0
    for g in necore or []:
        short = int(g.get("required_count", 0)) - int(g.get("passed_count", 0))
        if short <= 0 or g.get("satisfied"):
            continue
        rem = sorted(float(COURSE_CREDITS.get(o, 16)) for o in g.get("options") or []
                     if o in opts and not is_req_token_satisfied(o, passed)[0] and (not offered or o in offered))
        tot += sum(rem[:short])
    return tot


def _basket_still_open(cgrp: Dict[str, Any], necore: List[Dict[str, Any]], passed: Set[str], offered: Set[str]) -> bool:
    """False when the named electives still owed complete the credit basket by themselves, so no
    other elective is needed (e.g. EEE4114F passed: EEE4118F and EEE4119F bring it to 48)."""
    if cgrp.get("satisfied"):
        return False
    rem = float(cgrp.get("required_credits", 0)) - float(cgrp.get("earned_credits", 0))
    return _basket_named_owed(cgrp, necore, passed, offered) < rem - 0.5


def graduation_requirements(prog_code: str, rcurcr: int, totalcr: float,
                            passed: Set[str], registered: Set[str],
                            core_rows: "pd.DataFrame", necore: List[Dict[str, Any]],
                            cecore: List[Dict[str, Any]],
                            planned: Optional[Sequence[str]] = None,
                            pass_years: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Everything still standing between the student and graduation."""
    planned_set = {str(c).strip().upper() for c in (planned or []) if str(c).strip()}
    pool_reg = registered - passed
    mech_560 = (prog_code[:2] + "0" + prog_code[3:]) == "EB011" and rcurcr < 576

    def _row_status(req: str, sat: bool) -> str:
        if sat:
            return "met"
        if is_req_token_satisfied(req, pool_reg)[0] or (req == "COMPSTUD" and _compstud_in(pool_reg)):
            return "registered"
        if req in planned_set or (req == "COMPSTUD" and _compstud_in(planned_set)):
            return "planned"
        return "outstanding"

    comp_list = next((eq[1:] for eq in COURSE_EQUIVALENCIES if eq and eq[0] == "COMPSTUD"), [])

    def _compstud_in(codes: Set[str]) -> bool:
        return any(c in comp_list for c in codes)

    rows = {}
    if core_rows is not None and not core_rows.empty:
        for _, r in core_rows.iterrows():
            rows[str(r["Req"])] = (bool(r["Sat"]), str(r["Satev"]))

    items: List[Dict[str, Any]] = []
    # Credits
    items.append({
        "group": "Credits", "id": "CREDITS", "label": f"{rcurcr} EEE credits",
        "status": "met" if totalcr >= rcurcr else "outstanding",
        "detail": f"{totalcr:.0f} of {rcurcr} passed" + ("" if totalcr >= rcurcr else f", {rcurcr - totalcr:.0f} to go"),
    })
    # Complementary studies
    for req, label in (("COMPSTUD", "Complementary studies course"), ("ASL1200S", "ASL1200S (or an approved complementary studies course)")):
        if req == "ASL1200S" and mech_560:
            continue
        if req in rows:
            sat, ev = rows[req]
            items.append({"group": "Complementary studies", "id": req, "label": label,
                          "status": _row_status(req, sat), "detail": f"Passed: {ev}" if sat and ev else ""})
    # Vacation work
    for req, label in (("EEE1000X", "EEE1000X vacation work (first)"), ("EEE3000X", "EEE3000X vacation work (second)")):
        if req in rows:
            sat, ev = rows[req]
            items.append({"group": "Vacation work", "id": req, "label": label,
                          "status": _row_status(req, sat), "detail": ""})
    # Other core courses. ASL1200S and CON2026S are core only on the 576-credit
    # curricula (2026 Handbook, Mechatronics notes); program_defs lists them for
    # 2025 starters too, so they are left out below 576.
    for req, (sat, ev) in rows.items():
        if req in ("COMPSTUD", "ASL1200S", "EEE1000X", "EEE3000X") or sat:
            continue
        if req == "CON2026S" and mech_560:
            continue
        items.append({"group": "Core courses", "id": req,
                      "label": f"{req} ({COURSE_CREDITS.get(req, 16)} cr)",
                      "status": _row_status(req, False), "detail": ""})
    # Electives. Only courses still offered are named as options (older ones count when passed),
    # and a credit basket that the named electives still owed complete says so instead of
    # listing every other elective (Robyn, 10 Dec 2026: no HUB course offered when not needed).
    offered = _offered_electives(prog_code)
    for g in list(necore) + list(cecore):
        opts_left = [o for o in g["options"] if not is_req_token_satisfied(o, passed)[0] and (not offered or o in offered)]
        if "required_count" in g:
            det = f"{g['passed_count']} of {g['required_count']} passed" + (f", from {', '.join(opts_left)}" if not g["satisfied"] and opts_left else "")
        else:
            done = [o for o in g["options"] if is_req_token_satisfied(o, passed)[0]]
            det = f"{g['earned_credits']:.0f} of {g['required_credits']} cr" + (f" ({', '.join(done)})" if done else "")
            if not g["satisfied"]:
                owed = _basket_named_owed(g, necore, passed, offered)
                rem = float(g["required_credits"]) - float(g["earned_credits"])
                if owed and owed >= rem - 0.5:
                    det += ". The named electives still needed complete it"
                elif opts_left:
                    det += f", {rem:.0f} to go, from {', '.join(opts_left)}"
        st = "met" if g["satisfied"] else (
            "registered" if any(c in pool_reg for c in g["options"]) else (
                "planned" if any(c in planned_set for c in g["options"]) else "outstanding"))
        items.append({"group": "Electives", "id": g["id"], "label": g["label"], "status": st, "detail": det})
    # Graduate attributes
    std_prog = prog_code[:2] + "0" + prog_code[3:]
    ga_supported = std_prog in GA_RULES_BY_PROGRAMME
    gas = ga_status(passed, pool_reg, planned_set, rcurcr, GA_RULES_BY_PROGRAMME.get(std_prog), pass_years) if ga_supported else []
    for g in gas:
        if g["status"] == "met":
            det = "Met by " + ", ".join(g["evidence"])
        else:
            det = "Needs " + "; ".join(g["needs"])
            if g["status"] in ("registered", "planned"):
                det += f" ({'registered this year' if g['status'] == 'registered' else 'in the plan'})"
        items.append({"group": "Graduate attributes", "id": g["id"], "label": f"{g['id']} {g['name']}",
                      "status": g["status"], "detail": det, "rule": g["rule"]})

    not_met = [i for i in items if i["status"] != "met"]
    ga_out = [g["id"] for g in gas if g["status"] != "met"]
    summary_bits = []
    for grp in ("Credits", "Core courses", "Complementary studies", "Vacation work", "Electives", "Graduate attributes"):
        n = len([i for i in not_met if i["group"] == grp])
        if n:
            summary_bits.append(f"{grp.lower()} ({n})")
    return {
        "programme_supported_for_ga": ga_supported,
        "ga_source": GA_SOURCE_BY_PROGRAMME.get(std_prog) if ga_supported else
        "No graduate attribute rules are set for this programme.",
        "ga_rules_draft": False,
        "items": items,
        "graduate_attributes": gas,
        "ga_outstanding": ga_out,
        "outstanding_count": len(not_met),
        "all_met": not not_met,
        "summary": ("All graduation requirements met." if not not_met else
                    "Still outstanding: " + ", ".join(summary_bits) + "."),
    }


def build_audit_dict(
    feco: FECCheck,
    strec: Dict[str, Any],
    course_titles: Dict[str, str],
    propose_courses: Optional[List[str]] = None,
    include_full_history: bool = False,
) -> Dict[str, Any]:
    cpcs = feco.gencondprogs(strec)
    pcres = feco.genfecdecision(strec)
    pcs = cpcs["pcs_curr"]
    pcsp = pcres["pcsp"]

    sinfo = strec["sinfo"]
    ystats: pd.DataFrame = strec["ystats"]
    srec: pd.DataFrame = strec["srec"]

    prog_code = str(sinfo[3]).strip()
    std_prog = prog_code[:2] + "0" + prog_code[3:]
    yfdreg = int(pcs["yfdreg"])
    cyear = int(ystats["yr"].max())
    ubdrdur = int(feco.unbrokendeptregdur(strec))

    # Locate matched program spec for necore / cecore descriptions
    spec_matches = [
        p for p in PROGRAM_SPECS
        if p["code"] == std_prog and p["start_year"] <= yfdreg <= p["end_year"]
    ] or [p for p in PROGRAM_SPECS if p["code"] == std_prog]
    prog_spec = spec_matches[0] if spec_matches else {}

    tcert: pd.DataFrame = pcs["tcert"]
    core_rows = tcert[~tcert["Req"].str.startswith(("ECnum", "ECcred"))] if not tcert.empty else pd.DataFrame()
    ecnum_rows = tcert[tcert["Req"].str.startswith("ECnum")] if not tcert.empty else pd.DataFrame()
    eccred_rows = tcert[tcert["Req"].str.startswith("ECcred")] if not tcert.empty else pd.DataFrame()

    # Current year registrations
    curr_reg_df = srec[srec["yt"] == cyear].copy()
    # Courses cancelled under a leave of absence (CRS mark/symbol LOA) are not active registrations
    _is_loa = (curr_reg_df["symbol"].astype(str).str.strip() == "LOA") | (curr_reg_df["perc"].astype(str).str.strip() == "LOA")
    loa_reg_codes = set(curr_reg_df.loc[_is_loa, "course"].astype(str).tolist())
    curr_reg_codes = set(curr_reg_df.loc[~_is_loa, "course"].astype(str).tolist())

    srecp_df, _ = feco.getsrecp(srec)
    passed_codes = set(srecp_df["course"].astype(str).tolist())

    passed_cores = []
    active_cores = []
    outstanding_cores = []
    for _, row in core_rows.iterrows():
        req = str(row["Req"])
        if bool(row["Sat"]):
            ev = str(row["Satev"])
            passed_cores.append({"req": req, "evidence": ev})
        else:
            # Check if req or an equivalent is currently registered in cyear
            is_reg = req in curr_reg_codes
            reg_as = req if is_reg else ""
            if not is_reg:
                for eq in COURSE_EQUIVALENCIES:
                    if eq[0] == req:
                        for alt in eq[1:]:
                            if isinstance(alt, str) and alt in curr_reg_codes:
                                is_reg = True
                                reg_as = alt
                                break
            cr = COURSE_CREDITS.get(req, 16)
            prule = find_prereq_rule(req)
            prereq_str = (
                ", ".join(f"[{' OR '.join(x)}]" if isinstance(x, list) else str(x) for x in prule)
                if prule else "None"
            )
            entry = {
                "code": req,
                "title": course_titles.get(req, req),
                "credits": cr,
                "status": (f"Registered in {cyear}" + (f" (as {reg_as})" if reg_as and reg_as != req else "")) if is_reg
                else (f"Outstanding (leave of absence in {cyear})" if (req in loa_reg_codes or any(
                    eq[0] == req and any(isinstance(a, str) and a in loa_reg_codes for a in eq[1:]) for eq in COURSE_EQUIVALENCIES
                )) else "Outstanding (Not Registered)"),
                "prereqs": prereq_str,
            }
            if is_reg:
                active_cores.append(entry)
            else:
                outstanding_cores.append(entry)

    # Elective details
    def _friendly_req_label(req_id: str, pcode: str = "") -> str:
        p_up = str(pcode or "").upper()
        if req_id == "ECnum1":
            if p_up in ("EB009", "EB809"):
                return "EE Specialist Electives"
            if p_up in ("EB022", "EB822"):
                return "ECE Specialist Electives (3rd-Yr: EEE3093S/3094S/3099S)"
            return "Specialist Electives (Group 1)"
        if req_id == "ECnum2":
            if p_up in ("EB022", "EB822"):
                return "ECE Specialist Electives (4th-Yr: EEE4114F/4118F/4120F/4121F)"
            return "Specialist Electives (Group 2)"
        if req_id == "ECcred1":
            return "48-Credit Elective Basket"
        if req_id == "COMPSTUD":
            return "Complementary Studies Elective (18 cr)"
        return req_id

    necore_summary = []
    for idx, rule in enumerate(prog_spec.get("necore", [])):
        req_n = rule[0]
        opts = rule[1:]
        req_id = f"ECnum{idx + 1}"
        row_match = ecnum_rows[ecnum_rows["Req"] == req_id]
        sat = bool(row_match.iloc[0]["Sat"]) if not row_match.empty else False
        ev = str(row_match.iloc[0]["Satev"]) if not row_match.empty else ""
        passed_n = len([x for x in ev.split(",") if x.strip()]) if ev else 0
        necore_summary.append({
            "id": req_id,
            "label": _friendly_req_label(req_id, prog_code),
            "required_count": req_n,
            "passed_count": passed_n,
            "satisfied": sat,
            "evidence": ev,
            "options": opts,
        })

    cecore_summary = []
    for idx, rule in enumerate(prog_spec.get("cecore", [])):
        req_cr = rule[0]
        opts = rule[1:]
        req_id = f"ECcred{idx + 1}"
        row_match = eccred_rows[eccred_rows["Req"] == req_id]
        sat = bool(row_match.iloc[0]["Sat"]) if not row_match.empty else False
        ev = str(row_match.iloc[0]["Satev"]) if not row_match.empty else ""
        # Sum earned credits from evidence courses
        ev_codes = [x.split("(")[0].strip() for x in ev.split(",") if x.strip()]
        earned_cr = float(srecp_df[srecp_df["course"].isin(ev_codes)]["cre"].sum()) if ev_codes else 0.0
        _off = _offered_electives(prog_code)
        cecore_summary.append({
            "id": req_id,
            "label": _friendly_req_label(req_id, prog_code),
            "required_credits": req_cr,
            "earned_credits": earned_cr,
            "satisfied": sat,
            "evidence": ev,
            "options": opts,
            # Still offered (older options count when passed but are not offered)
            "options_offered": [o for o in opts if not _off or o in _off],
        })

    # Honours diagnostics
    aspect = bool(pcs["aspect"])
    mtime = 5 if aspect else 4
    eedur = int(pcs["eedur"])
    gpa_val = float(pcs["gpa"])
    gpa_rounded = round(gpa_val)
    res4022 = float(pcs["res4022"])
    if pcs["qualf"]:
        hons_status = pcs["hons"] or "None (Pass without Honours)"
    else:
        reasons = []
        if eedur > mtime:
            reasons.append(f"eedur ({eedur}) > max Honours duration ({mtime})")
        elif eedur == mtime:
            reasons.append(f"currently in final Honours-eligible year ({eedur}/{mtime})")
        if gpa_rounded >= 75:
            reasons.append(f"rounded GPA {gpa_rounded} meets FCH (>=75), requires EEE4022 >=75 and qualification within {mtime} yrs")
        elif gpa_rounded >= 65:
            reasons.append(f"rounded GPA {gpa_rounded} meets HONS (>=65), requires EEE4022 >=60 and qualification within {mtime} yrs")
        else:
            reasons.append(f"rounded GPA {gpa_rounded} currently below HONS threshold (65)")
        hons_status = "Not yet qualified (" + "; ".join(reasons) + ")"

    # Current year registration rows (with multi-year attempt counts & ACA52 delta audit info)
    applied_deltas_list: List[Dict[str, Any]] = list(strec.get("applied_deltas", []))
    delta_by_course: Dict[str, Dict[str, Any]] = {
        str(d.get("course", "")).upper(): d for d in applied_deltas_list
    }
    prefix_counts = srec["course"].astype(str).str[:7].value_counts().to_dict() if not srec.empty else {}
    curr_courses = []
    for _, r in curr_reg_df.iterrows():
        code = str(r["course"])
        perc = str(r["perc"]).strip()
        sym = str(r["symbol"]).strip()
        num_p = pd.to_numeric(perc, errors="coerce")
        if (pd.notna(num_p) and num_p >= 50) or perc in {"PA", "UP", "50C", "CX", "EX", "CR"}:
            st_label = "Passed"
        elif perc == "LOA" or sym == "LOA":
            st_label = "Leave of absence"
        elif (perc.endswith("S") and len(perc) > 1) or sym == "FS" or perc in {"DE", "OS", "OSS"}:
            st_label = "Pending (Supp/DE/OS)"
        elif perc == "" and sym == "":
            st_label = "Registered (In Progress)"
        elif perc == "GIP" or sym == "GIP":
            # GIP: multi-year course still in progress, result expected in a later year (G26)
            st_label = "Registered (In Progress, GIP)"
        elif perc == "ATT" or sym == "ATT":
            st_label = "Attended (no credit)"
        elif perc == "EXC" or sym == "EXC":
            st_label = "Credit excluded (EXC)"
        else:
            st_label = "Failed"
        curr_courses.append({
            "course": code,
            "title": str(r["coursen"]).strip() or course_titles.get(code, STATIC_COURSE_TITLES.get(code, code)),
            "cre": float(r["cre"]),
            "crt": float(r["crt"]),
            "perc": perc,
            "symbol": sym,
            "status": st_label,
            "attempts": int(prefix_counts.get(code[:7], 1)),
            "delta": delta_by_course.get(code.upper()),
        })

    # Scenarios summary
    def _scen(p_obj: Dict[str, Any], label: str, cond: str) -> Dict[str, Any]:
        return {
            "scenario": label,
            "conditions": cond,
            "pc": p_obj["pc"],
            "pmess": p_obj["pmess"],
            "totalcr": float(p_obj["totalcr"]),
            "ccrp": float(p_obj["ccrp"]),
            "gpa": round(float(p_obj["gpa"]), 2),
            "cmissing": list(p_obj["cmissing"]),
        }

    scenarios = [
        _scen(cpcs["pcs_curr"], "Current Actual (Curr)", "Worst-case: pending/blank/supps/DE treated as 0 cr"),
        _scen(cpcs["pcs_pY"], "Pass All Current (PA / PY)", f"All {cyear} registered courses passed (PA)"),
        _scen(cpcs["pcs_pS2"], "Pass Semester 2 (PS2)", f"All {cyear} S2 ('S'/'C') courses passed (PA)"),
        _scen(pcsp, "Awarded Supps/DE Passed (pcsp)", "Currently awarded S/OSS/DE/OS passed + vacwork passed"),
        _scen(cpcs["pcs_pspremb"], "Best Case Pass (PsPremB)", "Supps at 50% + remaining blank/OS/DE at 100% + vacwork"),
        _scen(cpcs["pcs_pspremw"], "Worst Case Pass (PsPremW)", "Supps at 50% + remaining blank/OS/DE at 50%"),
        _scen(cpcs["pcs_fspremb"], "Supps Failed, Rest Passed (FsPremB)", "Supps/OS/DE failed + blank in-progress passed at 100%"),
        _scen(cpcs["pcs_fsfrem"], "Worst Case Fail All Pending (FsFrem)", "All supps/OS/DE and blank in-progress failed (UF)"),
    ]

    N = 5 if aspect else 4
    audit = {
        "profile": {
            "name": str(sinfo[0]),
            "campus_id": str(sinfo[1]),
            "empl_id": str(sinfo[2]) if len(sinfo) > 2 else "",
            "program_code": prog_code,
            "program_name": PROG_DESCRIPTIONS.get(prog_code, prog_code),
            "aspect": aspect,
            "tfer": int(pcs["tfer"]),
            "tfer_description": TFER_DESCRIPTIONS.get(int(pcs["tfer"]), str(pcs["tfer"])),
            "first_uct_reg": int(pcs["yfreg"]),
            "first_eee_reg": yfdreg,
            "current_year": cyear,
            "eedur": eedur,
            "ubdrdur": ubdrdur,
            "ubdreg": bool(pcs["ubdreg"]),
            "single_sem_reg": bool(pcs["ssreg"]),
            "nstrikes": int(pcs["nstrikes"]),
            "crs_ayos": str(ystats.iloc[-1]["ayosn"]) if not ystats.empty else "",
            "est_ayos": int(pcs["est_ayos"]),
            "comments": pcs.get("comments", ""),
        },
        "standing": {
            "totalcr": float(pcs["totalcr"]),
            "rcurcr": int(pcs["rcurcr"]),
            "ccrp": float(pcs["ccrp"]),
            "lcrp": float(pcs["lcrp"]),
            "gpa": round(gpa_val, 2),
            "gpa_rounded": gpa_rounded,
            "res4022": res4022,
            "actual_pc": pcs["pc"],
            "actual_pmess": pcs["pmess"],
            "pcsp_pc": pcsp["pc"],
            "pcsp_pmess": pcsp["pmess"],
            "pcsp_ccrp": float(pcsp["ccrp"]),
            "fec_decision_pc": pcres["pc"],
            "fec_decision_pmess": pcres["pmess"],
            "djpp_flag": bool(pcres.get("djpp_flag", False)),
            "odr_pc": str(pcres.get("odr_pc", pcres["pc"])),
            "leavf": bool(pcs.get("leavf", False)),
            "suppdecr": float(pcres["suppdecr"]),
            "honours_eligibility": hons_status,
            "N": N,
            "rem_years_np1": (N + 1) - eedur,
            "np1crpy": float(pcs["np1crpy"]),
            "rem_years_np2": (N + 2) - eedur,
            "np2crpy": float(pcs["np2crpy"]),
            "aa_course": pcres["aa_course"] or "None",
            "outstanding_supps": list(pcs["suppdes"]),
            "failed_current_year": list(pcs["ccyfailed"]),
        },
        "stages": {
            "snapshot": {"code": pcres["cur_code"], "message": pcres["cur_message"]},
            "cleanup_fec_raw": {"code": pcres["cleanup_code"], "message": pcres["cleanup_message"]},
            "cleanup_py_check": {
                "code": "POTA/POTS" if cpcs["pcs_pY"]["pc"] == "QUAL" else cpcs["pcs_pY"]["pc"],
                "message": cpcs["pcs_pY"]["pmess"],
            },
            "midyear_exam": {"code": pcres["midyear_exam_code"], "message": pcres["midyear_exam_message"]},
            "midyear_supp": {"code": pcres["midyear_supp_code"], "message": pcres["midyear_supp_message"]},
            "eoy_exam": {"code": pcres["eoy_exam_code"], "message": pcres["eoy_exam_message"]},
            "eoy_final": {"code": pcres["eoy_final_code"], "message": pcres["eoy_final_message"]},
        },
        "certification": {
            "core_passed_count": len(passed_cores),
            "core_total_count": len(core_rows),
            "passed_cores": passed_cores,
            "active_cores": active_cores,
            "outstanding_cores": outstanding_cores,
            "necore": necore_summary,
            "cecore": cecore_summary,
            "cmissing_raw": list(pcs["cmissing"]),
            "graduation_requirements": graduation_requirements(
                prog_code, int(pcs["rcurcr"]), float(pcs["totalcr"]), passed_codes,
                {c["course"] for c in curr_courses if c["status"].startswith(("Pending", "Registered"))}, core_rows, necore_summary, cecore_summary, propose_courses,
                {str(k): int(v) for k, v in srecp_df.groupby("course")["yt"].min().items()} if not srecp_df.empty else {}),
        },
        "yearly_summary": ystats[["yr", "tt", "preg", "ayosn", "pcode", "TE", "CE", "Term", "Cum", "Wghtd"]].to_dict(orient="records"),
        "current_year_courses": curr_courses,
        "scenarios": scenarios,
        "lenses": _assemble_lenses(strec, cpcs, pcres),
        "applied_deltas": applied_deltas_list,
        "form_basis": _form_basis(feco, strec, cpcs, pcres),
    }

    if include_full_history:
        audit["full_srec"] = srec.to_dict(orient="records")

    if propose_courses:
        audit["proposal_validation"] = evaluate_registration_proposal(
            propose_courses,
            passed_courses=passed_codes,
            program_code=prog_code,
            yfdreg=yfdreg,
        )

    return audit


def render_audit_markdown(audit: Dict[str, Any], student_mode: bool = False) -> str:
    p = audit["profile"]
    s = audit["standing"]
    c = audit["certification"]
    lines: List[str] = []

    if student_mode:
        lines.append("> [!IMPORTANT]")
        lines.append("> **Non-Official Planning Aid**: Calculations below are generated from the `feccheck` advising engine. Official rules in the UCT EBE Faculty Handbook and FEC decisions take precedence.\n")

    lines.append(f"# FECCheck Deterministic Audit: {p['name']} ({p['campus_id']})")
    lines.append("")
    lines.append("## 1. Profile & Duration")
    lines.append(f"- **Program**: `{p['program_code']}` — {p['program_name']} | **ASPECT**: `{'Yes' if p['aspect'] else 'No'}`")
    lines.append(f"- **Transfer Status**: {p['tfer_description']}")
    lines.append(f"- **First UCT Reg**: `{p['first_uct_reg']}` | **First EEE Reg (`yfdreg`)**: `{p['first_eee_reg']}` | **Latest Year**: `{p['current_year']}`")
    lines.append(f"- **EEE Duration (`eedur`)**: `{p['eedur']}` yrs | **Unbroken EEE Duration (`ubdrdur`)**: `{p['ubdrdur']}` yrs | **CRS AYOS**: `{p['crs_ayos']}` (Est. AYOS: `{p['est_ayos']}`)")
    lines.append(f"- **Previous Strikes (`nstrikes`)**: `{p['nstrikes']}` | **Single-Semester Reg**: `{p['single_sem_reg']}`")
    lines.append(f"- **Spec & Equivalency Trace**: {p['comments']}")
    lines.append("")

    lines.append("## 2. Standing, Credits, Honours & Additional Assessment")
    lines.append(f"- **EEE Credits Earned (`totalcr` / `rcurcr`)**: `{s['totalcr']:.0f} / {s['rcurcr']}`")
    lines.append(f"- **Current Year Credits Passed (`ccrp`)**: `{s['ccrp']:.0f}` | **Prior Year (`lcrp`)**: `{s['lcrp']:.0f}`")
    lines.append(f"- **FEC GPA**: `{s['gpa']:.2f}` (rounded `{s['gpa_rounded']}`) | **EEE4022 Mark**: `{s['res4022'] if s['res4022'] >= 0 else 'N/A'}`")
    lines.append(f"- **Actual Worst-Case Standing (`Curr`)**: **`{s['actual_pc']}`** (`{s['actual_pmess']}`)")
    lines.append(f"- **Conditional FEC Decision (`pcres`)**: **`{s['fec_decision_pc']}`** (`{s['fec_decision_pmess']}`)")
    lines.append(f"- **Honours Check**: {s['honours_eligibility']}")
    lines.append(f"- **N+1 Pace** (`N={s['N']}`, `{s['rem_years_np1']}` yrs left after `{p['current_year']}`): `{s['np1crpy']}` cr/yr | **N+2 Pace** (`{s['rem_years_np2']}` yrs left): `{s['np2crpy']}` cr/yr")
    lines.append(f"- **Additional Assessment (`aa_course`)**: `{s['aa_course']}`")
    lines.append(f"- **Pending Supps/DE (`suppdes`)**: `{', '.join(s['outstanding_supps']) or 'None'}` | **Failed in {p['current_year']}**: `{', '.join(s['failed_current_year']) or 'None'}`")
    loa = audit.get("loa_whatif")
    if loa:
        lines.append(
            f"- **Leave of Absence What-If**: courses cancelled `{', '.join(loa['courses']) or 'None'}` "
            f"({loa['credits_cancelled']:.0f} cr) | Half-year leave rule applied: `{'Yes' if loa['leave_rule_applied'] else 'No'}`"
            + (" (CRS already shows a Leave of Absence line)" if loa.get("crs_leave_line") else "")
        )
        alt = loa.get("alternative") or {}
        if alt:
            lines.append(
                f"  - With the half-year rule {'applied' if alt['leave_rule_applied'] else 'not applied'}: "
                f"**`{alt['fec_decision_pc']}`** (`{alt['fec_decision_pmess']}`). The half-year rule (half the annual credit threshold "
                "when a whole semester is on leave) is the programme convener's ruling and matches FECCheck's 0.5x rule; "
                "no Handbook rule setting a pro-rata threshold has been confirmed."
            )
    lines.append("")

    lines.append("## 3. Certification (`tcert`)")
    lines.append(f"- **Core Courses**: `{c['core_passed_count']} / {c['core_total_count']}` passed")
    for ne in c["necore"]:
        lines.append(
            f"- **`{ne['id']}` (Need >= {ne['required_count']} from {', '.join(ne['options'])})**: "
            f"`{'SATISFIED' if ne['satisfied'] else 'UNSATISFIED'}` ({ne['passed_count']} passed: {ne['evidence'] or 'none'})"
        )
    for ce in c["cecore"]:
        lines.append(
            f"- **`{ce['id']}` (Need >= {ce['required_credits']} cr from {', '.join(ce['options'])})**: "
            f"`{'SATISFIED' if ce['satisfied'] else 'UNSATISFIED'}` ({ce['earned_credits']:.0f}/{ce['required_credits']} cr: {ce['evidence'] or 'none'})"
        )

    passed_fmt = ", ".join(
        f"{x['req']}" + (f" [via {x['evidence']}]" if x["req"] not in x["evidence"] else f" ({x['evidence']})")
        for x in c["passed_cores"]
    )
    lines.append(f"- **Passed Cores**: {passed_fmt or 'None'}")
    if c["active_cores"]:
        lines.append("- **Active (Registered Current Year) Cores**: " + ", ".join(
            f"{x['code']} ({x['credits']} cr, Prereqs: {x['prereqs']})" for x in c["active_cores"]
        ))
    if c["outstanding_cores"]:
        lines.append("- **Outstanding (Unregistered/Failed) Cores**: " + ", ".join(
            f"{x['code']} ({x['credits']} cr, Prereqs: {x['prereqs']})" for x in c["outstanding_cores"]
        ))
    lines.append("")

    lines.append(f"## 4. Current Year ({p['current_year']}) Course Registrations")
    lines.append("| Course | Title | Earned / Total Cr | Mark | Symbol | Status |")
    lines.append("|---|---|---|---|---|---|")
    for r in audit["current_year_courses"]:
        lines.append(f"| `{r['course']}` | {r['title']} | {r['cre']:.0f} / {r['crt']:.0f} | `{r['perc'] or '-'}` | `{r['symbol'] or '-'}` | {r['status']} |")
    lines.append("")

    lines.append("## 5. Yearly Progression History (`ystats`)")
    lines.append("| Year | Term | Prog | AYOS | PCode | TE | CE | Term GPA | Cum GPA |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for y in audit["yearly_summary"]:
        lines.append(
            f"| {y['yr']} | {y['tt']} | `{y['preg']}` | {y['ayosn']} | `{y['pcode'] or '-'}` | "
            f"{y['TE']:.0f} | {y['CE']:.0f} | {y['Term']:.2f} | {y['Cum']:.2f} |"
        )
    lines.append("")

    lines.append("## 6. Simulation Scenarios (What-If Outcomes)")
    lines.append("| Scenario | Conditions | PCode | Message | Total Cr | Year Cr (`ccrp`) | Missing Reqs |")
    lines.append("|---|---|---|---|---|---|---|")
    for sc in audit["scenarios"]:
        miss_str = ", ".join(sc["cmissing"]) if len(sc["cmissing"]) <= 6 else f"{len(sc['cmissing'])} items ({', '.join(sc['cmissing'][:5])}, ...)"
        lines.append(
            f"| **{sc['scenario']}** | {sc['conditions']} | **`{sc['pc']}`** | {sc['pmess'] or '-'} | "
            f"{sc['totalcr']:.0f} | {sc['ccrp']:.0f} | {miss_str or 'None'} |"
        )
    lines.append("")

    if "proposal_validation" in audit:
        lines.append(render_proposal_markdown(audit["proposal_validation"]))

    return "\n".join(lines)


def render_proposal_markdown(pv: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("## Proposed Registration Validation")
    lines.append(
        f"- **Proposed Total Credits**: `{pv['total_proposed_credits']}` cr "
        f"(Semester 1: `{pv['s1_credits']}` cr | Semester 2: `{pv['s2_credits']}` cr)"
    )
    lines.append("")
    lines.append("### Prerequisite & Corequisite Check")
    lines.append("| Course | Credits | Prereqs OK? | Missing Prereqs / Coreqs | Satisfied Evidence & Warnings |")
    lines.append("|---|---|---|---|---|")
    for chk in pv["course_checks"]:
        ok_flag = "YES" if (chk["prereqs_ok"] and chk["coreqs_ok"]) else "NO"
        missing_all = chk["missing_prereqs"] + chk["missing_coreqs"]
        notes = chk["satisfied_prereqs"] + chk["warnings"]
        lines.append(
            f"| `{chk['course']}` | {chk['credits']} | **{ok_flag}** | "
            f"{'; '.join(missing_all) or 'None'} | {'; '.join(notes) or '-'} |"
        )
    lines.append("")

    tt = pv["timetable"]
    lines.append("### Timetable Clash Check (2027 Grid)")
    if tt["hard_clashes"]:
        lines.append("- **HARD CLASHES (PROHIBITED — Lecture vs Lecture)**:")
        for hc in tt["hard_clashes"]:
            lines.append(f"  - Semester {hc['semester']} | {hc['day']} Period {hc['period']} ({hc['time']}): `{', '.join(hc['entries'])}`")
    else:
        lines.append("- **Hard Clashes**: None")

    if tt["soft_clashes"]:
        lines.append("- **SOFT CLASHES (Practical/Tutorial `_P` overlap — check section flexibility)**:")
        for sc in tt["soft_clashes"]:
            lines.append(f"  - Semester {sc['semester']} | {sc['day']} Period {sc['period']} ({sc['time']}): `{', '.join(sc['entries'])}`")
    else:
        lines.append("- **Soft Clashes**: None")

    if tt["unlisted_in_eee_grid"]:
        lines.append(
            f"- **Not in EEE Timetable Grid (verify on central UCT timetable)**: `{', '.join(tt['unlisted_in_eee_grid'])}`"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Deterministic UCT EEE Student Advising & Progression CLI Helper (powered by feccheck)."
    )
    parser.add_argument("--crs", help="Path to CRS CSV dump (auto-discovers newest workspace CRS CSV if omitted).")
    parser.add_argument("--updates", default="", help="Optional Excel updates file (for crs_parser.apply_update).")
    parser.add_argument("--id", dest="campus_id", help="Lookup student by Campus ID (e.g. ABCDEF001) or Empl ID.")
    parser.add_argument("--name", help="Lookup student by name substring (staff mode only).")
    parser.add_argument("--crs-text", help="Path to file (or '-' for stdin) containing a pasted CRS text excerpt.")
    parser.add_argument("--synthetic-json", help="JSON string or path to .json file defining a synthetic student record.")
    parser.add_argument("--as-program", help="Override/simulate student under an EEE program code (e.g. EB009, EB011, EB022, EB809).")
    parser.add_argument("--phase", default="eoy-exam", help="Academic cycle phase label (default: eoy-exam).")
    parser.add_argument("--pass-courses", help="Comma-separated courses to simulate as passed in current year (e.g. EEE3094S,EEE3096S:65).")
    parser.add_argument("--fail-courses", help="Comma-separated courses to simulate as failed (UF) in current year.")
    parser.add_argument("--add-courses", help="Comma-separated courses to append as in-progress registrations in current year.")
    parser.add_argument("--propose", help="Comma-separated candidate courses to check for prerequisites, corequisites, and timetable clashes.")
    parser.add_argument("--passed-list", help="Comma-separated already-passed courses when running --propose without a student record.")
    parser.add_argument("--cohort-summary", action="store_true", help="Run cohort-wide FEC summary/triage on --crs (staff mode only).")
    parser.add_argument("--filter-code", help="Comma-separated progression codes to filter in --cohort-summary (e.g. RENN,FECR,SUPP,FECP,QUAS).")
    parser.add_argument("--only-aa", action="store_true", help="In --cohort-summary, show only students eligible for Additional Assessment.")
    parser.add_argument("--full-history", action="store_true", help="Include full multi-year srec list in JSON output.")
    parser.add_argument("--student-mode", action="store_true", help="Enforce single-student privacy guardrails and student disclaimer.")
    parser.add_argument("--anonymize", action="store_true", help="Redact student name, Campus ID, and Empl ID from all outputs (POPIA-safe).")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format (default: markdown).")

    args = parser.parse_args()

    if args.student_mode and (args.cohort_summary or args.name):
        sys.exit("Error: --cohort-summary and --name substring searches are disabled in --student-mode for student privacy.")

    propose_list = [x.strip() for x in args.propose.split(",") if x.strip()] if args.propose else None
    pass_list = [x.strip() for x in args.pass_courses.split(",") if x.strip()] if args.pass_courses else None
    fail_list = [x.strip() for x in args.fail_courses.split(",") if x.strip()] if args.fail_courses else None
    add_list = [x.strip() for x in args.add_courses.split(",") if x.strip()] if args.add_courses else None

    # Standalone proposal check (no student record required)
    if propose_list and not any([args.campus_id, args.name, args.crs_text, args.synthetic_json, args.cohort_summary]):
        passed_set = {x.strip().upper() for x in (args.passed_list or "").split(",") if x.strip()}
        pv = evaluate_registration_proposal(
            propose_list,
            passed_courses=passed_set,
            program_code=args.as_program,
        )
        if args.format == "json":
            print(json.dumps(pv, indent=2))
        else:
            print(render_proposal_markdown(pv))
        return

    # Cohort summary mode (staff only)
    if args.cohort_summary:
        crs_files = [Path(args.crs)] if args.crs else discover_default_crs_files()
        if not crs_files or not crs_files[0].is_file():
            sys.exit("Error: No CRS CSV file found. Pass --crs <path>.")
        crs_target = crs_files[0]
        stinfo, _ = parsecrsinput(str(crs_target), ufname=args.updates or "")
        feco = FECCheck(stinfo, phase=args.phase)
        filter_codes = {c.strip().upper() for c in args.filter_code.split(",") if c.strip()} if args.filter_code else set()
        counts: Dict[str, int] = {}
        matched_rows = []
        for s in feco.stinfo:
            pcres = feco.genfecdecision(s)
            code = pcres["pc"]
            counts[code] = counts.get(code, 0) + 1
            if args.only_aa and not pcres["aa_course"]:
                continue
            if filter_codes and code not in filter_codes and pcres["eoy_exam_code"] not in filter_codes and pcres["cleanup_code"] not in filter_codes:
                continue
            if filter_codes or args.only_aa:
                idx = len(matched_rows) + 1
                matched_rows.append({
                    "campus_id": f"ANON_{idx:03d}" if args.anonymize else s["sinfo"][1],
                    "name": "[REDACTED]" if args.anonymize else s["sinfo"][0],
                    "program": s["sinfo"][3],
                    "pc": code,
                    "pmess": pcres["pmess"],
                    "cleanup": pcres["cleanup_code"],
                    "aa_course": pcres["aa_course"],
                    "suppdes": ",".join(pcres["suppdes"]),
                    "totalcr": float(pcres["pcs"]["totalcr"]),
                    "ccrp": float(pcres["pcs"]["ccrp"]),
                })
        summary_out = {
            "crs_file": str(crs_target),
            "total_eee_students": len(feco.stinfo),
            "counts_by_pc": counts,
            "matched_count": len(matched_rows),
            "students": matched_rows,
        }
        if args.format == "json":
            print(json.dumps(summary_out, indent=2))
        else:
            print(f"# Cohort FEC Summary (`{crs_target.name}` — {len(feco.stinfo)} EEE students)\n")
            print("## Progression Code Counts")
            for k, v in sorted(counts.items()):
                print(f"- **`{k}`**: {v}")
            if matched_rows:
                print(f"\n## Filtered Students ({len(matched_rows)})")
                print("| Campus ID | Name | Prog | PCode | Message | Cleanup | AA Course | Pending Supps | Total Cr | Year Cr |")
                print("|---|---|---|---|---|---|---|---|---|---|")
                for r in matched_rows:
                    print(
                        f"| `{r['campus_id']}` | {r['name']} | `{r['program']}` | **`{r['pc']}`** | {r['pmess'] or '-'} | "
                        f"`{r['cleanup']}` | `{r['aa_course'] or '-'}` | `{r['suppdes'] or '-'}` | {r['totalcr']:.0f} | {r['ccrp']:.0f} |"
                    )
        return

    # Single-student load
    matched_records: List[Dict[str, Any]] = []
    source_label = ""

    if args.synthetic_json:
        raw_json = args.synthetic_json
        if os.path.isfile(raw_json):
            with open(raw_json, "r", encoding="utf-8") as f:
                spec = json.load(f)
        else:
            spec = json.loads(raw_json)
        matched_records = [build_synthetic_record(spec)]
        source_label = "synthetic-json"

    elif args.crs_text:
        if args.crs_text == "-":
            raw_text = sys.stdin.read()
        else:
            with open(args.crs_text, "r", encoding="utf-8", errors="replace") as f:
                raw_text = f.read()
        fixed_text = ensure_crs_excerpt_parseable(raw_text)
        with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
            tf.write(fixed_text)
            tmp_name = tf.name
        try:
            matched_records, _ = parsecrsinput(tmp_name, ufname=args.updates or "")
        finally:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        source_label = "crs-text"

    elif args.campus_id or args.name:
        crs_files = [Path(args.crs)] if args.crs else discover_default_crs_files()
        if not crs_files:
            sys.exit("Error: No CRS CSV files found in workspace. Provide --crs <path>, --crs-text, or --synthetic-json.")
        for cf in crs_files:
            if not cf.is_file():
                continue
            recs = extract_student_slice_from_csv(cf, args.campus_id, args.name)
            if recs:
                if args.updates:
                    recs = apply_update(recs, args.updates)
                matched_records = recs
                source_label = str(cf)
                break
    else:
        parser.print_help()
        sys.exit(1)

    if not matched_records:
        sys.exit("No matching student record found.")

    if len(matched_records) > 1 and not args.campus_id:
        print(f"Multiple students matched ({len(matched_records)}). Re-run with --id <CAMPUS_ID>:")
        if not args.anonymize:
            for r in matched_records[:25]:
                print(f"  - {r['sinfo'][1]}: {r['sinfo'][0]} ({r['sinfo'][3]})")
        sys.exit(0)

    target = apply_custom_overrides(
        matched_records[0],
        as_program=args.as_program,
        pass_courses=pass_list,
        fail_courses=fail_list,
        add_courses=add_list,
    )

    if target["sinfo"][3] not in EEE_PROGS:
        label = "STUDENT_ANON" if args.anonymize else target["sinfo"][1]
        sys.exit(
            f"Student {label} is currently in non-EEE program '{target['sinfo'][3]}'. "
            "Pass --as-program EB009 (or EB011 / EB022 / EB809 / EB811 / EB822) to simulate transfer into EEE."
        )

    feco = FECCheck([target], phase=args.phase)
    if not feco.stinfo:
        sys.exit("Record has no valid EEE course entries after filtering.")

    course_titles = load_course_titles()
    audit = build_audit_dict(
        feco,
        feco.stinfo[0],
        course_titles=course_titles,
        propose_courses=propose_list,
        include_full_history=args.full_history,
    )
    audit["data_source"] = "[REDACTED]" if args.anonymize else source_label
    if args.anonymize:
        audit["profile"]["name"] = "[REDACTED]"
        audit["profile"]["campus_id"] = "STUDENT_ANON"
        audit["profile"]["empl_id"] = ""

    if args.format == "json":
        print(json.dumps(_clean_for_json(audit), indent=2))
    else:
        print(render_audit_markdown(audit, student_mode=args.student_mode))


def _clean_for_json(obj: Any) -> Any:
    """Recursively replace NaN/Inf and numpy scalars so json.dumps produces strict RFC 8259 JSON."""
    if isinstance(obj, dict):
        return {str(k): _clean_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_for_json(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        val = float(obj)
        if np.isnan(val) or np.isinf(val):
            return None
        return val
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    return obj


STATIC_COURSE_TITLES: Dict[str, str] = {
    "ASL1200S": "Africa: Culture, ID & Glblsn",
    "AXL1200S": "Africa: Culture, ID & Glblsn",
    "AXL1301S": "Sociolinguistics",
    "CML4607F": "Law for Engineers",
    "CML4607Z": "Law for Engineers",
    "COMPSTUD": "Complementary Studies Elective",
    "CON2026S": "Project Management",
    "CSC1015F": "Computer Science 1015",
    "CSC1015S": "Computer Science 1015",
    "CSC1016F": "Computer Science 1016",
    "CSC1016S": "Computer Science 1016",
    "CSC2001F": "Computer Science 2001",
    "CSC2002S": "Computer Science 2002",
    "CSC2042S": "Computer Science 2042",
    "CSC3002F": "Computer Science 3002",
    "CSC3003S": "Computer Science 3003",
    "CSC3021F": "Concurrent Programming",
    "CSC3022F": "C++ and Machine Learning",
    "CSC3022H": "C++ and Machine Learning",
    "CSC3023F": "Computer Systems",
    "CSC3042F": "Computer Science 3042",
    "EEE1000X": "Practical Training I",
    "EEE1006F": "Intro Electronic Engineering",
    "EEE1007S": "Intro Electrical Engineering",
    "EEE1008F": "Electrical Engineering A",
    "EEE1009S": "Electrical Engineering B",
    "EEE2044S": "Introduction to Power Eng",
    "EEE2045F": "Analogue Electronics",
    "EEE2046F": "Embedded Systems I",
    "EEE2046S": "Embedded Systems I",
    "EEE2047S": "Signals and Systems I",
    "EEE2048F": "Prof Comm for Elec Eng",
    "EEE2048S": "Prof Comm for Elec Eng",
    "EEE2051L": "Embedded Systems Lab",
    "EEE3000X": "Practical Training II",
    "EEE3088F": "Design Principles",
    "EEE3089F": "Electromagnetic Engineering",
    "EEE3090F": "Electronic Devices & Circuits",
    "EEE3091F": "Energy Conversion I",
    "EEE3092F": "Signals & Systems II",
    "EEE3093S": "Communication and Network Eng",
    "EEE3094S": "Control Systems Engineering",
    "EEE3096S": "Embedded Systems II",
    "EEE3097S": "Engineering Design: ECE",
    "EEE3098S": "Engineering Design: EE",
    "EEE3099S": "Engineering Design: ME",
    "EEE3100S": "Energy Systems and Grids I",
    "EEE4006C": "Professional Communication",
    "EEE4022F": "Research Project",
    "EEE4022S": "Research Project",
    "EEE4051C": "New Venture Planning",
    "EEE4113F": "Engineering Systems Design",
    "EEE4114F": "Digital Signal Processing",
    "EEE4117F": "Energy Conversion II",
    "EEE4118F": "Control and Instrumentation",
    "EEE4119F": "Mechatronics",
    "EEE4120F": "Digital Systems",
    "EEE4121F": "Mobile and Wireless Networks",
    "EEE4123C": "Electrical Machines and Drives",
    "EEE4124C": "Impact of Engineering",
    "EEE4125C": "New Venture Planning & Prof Practice",
    "EEE4126F": "Energy Systems & Grids II",
    "END1019L": "Social Infrastructures",
    "HUB2005F": "Intro to Medical Engineering",
    "HUB4045F": "Intro Med Imaging & Processing",
    "HUB4049F": "Medical Imaging Fundamentals",
    "MAM1000W": "Mathematics 1000",
    "MAM1020F": "Mathematics 1A for Engineers",
    "MAM1020S": "Mathematics 1A for Engineers",
    "MAM1021F": "Mathematics 1B for Engineers",
    "MAM1021S": "Mathematics 1B for Engineers",
    "MAM1023F": "Maths 1A Engineers Extended",
    "MAM1024S": "Maths 1B Engineers Extended",
    "MAM2083F": "Vector Calculus for Engineers",
    "MAM2083S": "Vector Calculus for Engineers",
    "MAM2084F": "Linear Alg & DE for Engineers",
    "MAM2084S": "Linear Alg & DE for Engineers",
    "MAM2085F": "Vector Calculus for ASPECT",
    "MEC1003F": "Engineering Drawing",
    "MEC1009F": "Intro to Engineering Mechanics",
    "MEC1009S": "Intro to Engineering Mechanics",
    "MEC2026S": "Project Management",
    "MEC2045S": "Applied Engineering Mechanics",
    "MEC2047F": "Engineering Dynamics",
    "MEC2047S": "Engineering Dynamics",
    "MEC2053F": "Engineering Dynamics",
    "MEC2053S": "Engineering Dynamics",
    "MEC4063C": "Industrial Ecology",
    "PHY1012F": "Physics A for Engineers",
    "PHY1012S": "Physics A for Engineers",
    "PHY1013F": "Physics B for Engineers",
    "PHY1013S": "Physics B for Engineers",
    "PHY1014F": "Physics A for ASPECT",
    "PHY1014S": "Physics A for ASPECT",
    "PHY1015F": "Physics B for ASPECT",
    "PHY1015S": "Physics B for ASPECT",
    "PHY2010S": "Electromagnetism for Engineers",
}


def _active_2027_registration_code(req_code: str, program_code: str) -> Tuple[str, str]:
    """Map legacy/renumbered curriculum codes to their active 2027 registration codes."""
    if req_code == "MEC2047F":
        return "MEC2053F", " (2027 code for MEC2047F)"
    if req_code == "CSC2002S" and program_code == "EB022":
        return "CSC2042S", " (2027 EB022 code for CSC2002S)"
    return req_code, ""


def get_catalog_metadata() -> str:
    """Return JSON catalog of courses, titles, credits, programmes, and 2027 timetable grids for browser UI."""
    all_courses: Set[str] = set(COURSE_CREDITS.keys())
    for pg in PROGRAM_SPECS:
        for c in pg.get("core", []):
            if c != "COMPSTUD":
                all_courses.add(c)
        for grp in pg.get("necore", []):
            all_courses.update(str(x) for x in grp[1:])
        for grp in pg.get("cecore", []):
            all_courses.update(str(x) for x in grp[1:])
    for grid in (TIMETABLE_SEMESTER_1, TIMETABLE_SEMESTER_2):
        for row in grid:
            for cell in row:
                for tok in cell:
                    all_courses.add(tok.replace("_P", "").upper())

    catalog = [
        {
            "code": c,
            "credits": COURSE_CREDITS.get(c, 16),
            "title": STATIC_COURSE_TITLES.get(c, c),
        }
        for c in sorted(all_courses)
    ]
    return json.dumps({
        "timetable_year": 2027,
        "courses": catalog,
        "titles": STATIC_COURSE_TITLES,
        "programs": PROG_DESCRIPTIONS,
        "period_labels": PERIOD_LABELS,
        "day_labels": DAY_LABELS,
        "timetable_s1": TIMETABLE_SEMESTER_1,
        "timetable_s2": TIMETABLE_SEMESTER_2,
    })


LOA_WHATIF_MESSAGE = "Leave of absence (BACKSEAT what-if)"


def _loa_semester_cover(strec: Dict[str, Any], loa_courses: Sequence[str]) -> Dict[str, Any]:
    """Which semesters of the current-year registration are wholly on leave of absence.

    Counts courses simulated as LOA and courses the CRS already shows as LOA, and
    ignores 0-credit practical training (EEE1000X, EEE3000X)."""
    srec_df = strec["srec"]
    ystats_df = strec["ystats"]
    if srec_df is None or srec_df.empty or ystats_df is None or ystats_df.empty:
        return {"whole_semester": False, "semesters": []}
    cyear = ystats_df["yr"].max()
    cy = srec_df[(srec_df["yt"] == cyear) & (~srec_df["course"].isin(["EEE1000X", "EEE3000X"]))]
    loa = {c.strip().upper() for c in loa_courses if c.strip()}
    loa |= set(cy.loc[cy["symbol"].astype(str).str.strip() == "LOA", "course"].astype(str))
    codes = cy["course"].astype(str)
    sems = {
        "S1": set(codes[codes.str[7].isin(["F", "A"])]),
        "S2": set(codes[codes.str[7].isin(["S", "C"])]),
    }
    covered = [k for k, v in sems.items() if v and v <= loa]
    return {"whole_semester": bool(covered), "semesters": covered}


def run_browser_audit(
    raw_crs_excerpt: str,
    as_program: Optional[str] = None,
    pass_courses: Optional[List[str]] = None,
    fail_courses: Optional[List[str]] = None,
    add_courses: Optional[List[str]] = None,
    propose_courses: Optional[List[str]] = None,
    phase: str = "eoy-exam",
    course_titles: Optional[Dict[str, str]] = None,
    delta_entries: Optional[List[Dict[str, str]]] = None,
    loa_courses: Optional[List[str]] = None,
    apply_leave_rule: bool = False,
    _skip_loa_alt: bool = False,
) -> str:
    """
    Browser/Pyodide entry point: parse a single student's CRS excerpt locally in memory,
    run FECCheck + registration/clash/concession checks, and return strict JSON including
    both local staff view and POPIA-anonymised markdown for external AI handoff.
    """
    fixed_text = ensure_crs_excerpt_parseable(raw_crs_excerpt)
    with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
        tf.write(fixed_text)
        tmp_name = tf.name
    try:
        records, _ = parsecrsinput(tmp_name)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)

    if not records:
        return json.dumps({"error": "Could not parse student CRS record."})

    if delta_entries:
        records = apply_delta_records(records, delta_entries)

    # Robyn's convener ruling (9 Dec 2026): a half-year leave of absence halves the
    # year's credit threshold. Apply the leave rule only when the courses on leave
    # cover at least one whole semester of the current registration.
    loa_cover = _loa_semester_cover(records[0], loa_courses or [])
    rule_effective = bool(apply_leave_rule and loa_cover["whole_semester"])
    target = apply_custom_overrides(
        records[0],
        as_program=as_program or None,
        pass_courses=pass_courses or [],
        fail_courses=fail_courses or [],
        add_courses=add_courses or [],
        loa_courses=loa_courses or [],
        leave_message=LOA_WHATIF_MESSAGE if rule_effective else None,
    )
    crs_leave_line = bool(records[0].get("leavmess"))

    orig_prog = str(target["sinfo"][3]).strip()
    if orig_prog not in EEE_PROGS:
        return json.dumps({
            "error": f"Student is currently registered in non-EEE programme '{orig_prog}'. Select an EEE stream above (EB009, EB011, EB022, or ASPECT) to simulate internal transfer.",
            "non_eee_program": orig_prog,
        })

    feco = FECCheck([target], phase=phase, include_completed=True)
    if not feco.stinfo:
        return json.dumps({"error": "Student record contains no valid course entries."})

    titles = course_titles or {}
    strec = feco.stinfo[0]
    strec["applied_deltas"] = list(records[0].get("applied_deltas", []))
    srecp_df, _ = feco.getsrecp(strec["srec"])
    passed_codes = set(srecp_df["course"].astype(str).tolist())

    prop_clean = [c.strip().upper() for c in (propose_courses or []) if c.strip()]
    audit = build_audit_dict(
        feco,
        strec,
        course_titles=titles,
        propose_courses=prop_clean,
        include_full_history=True,
    )
    if "proposal_validation" not in audit:
        audit["proposal_validation"] = evaluate_registration_proposal(
            prop_clean,
            passed_courses=passed_codes,
            program_code=audit["profile"]["program_code"],
            yfdreg=audit["profile"]["first_eee_reg"],
        )

    # Build candidate course suggestions (missing cores + stream electives, mapped to 2027 offering codes)
    prog_c = audit["profile"]["program_code"]
    candidates: List[Dict[str, Any]] = []
    seen_cand: Set[str] = set()
    for item in audit["certification"]["outstanding_cores"] + audit["certification"]["active_cores"]:
        raw_code = item["code"]
        if raw_code == "COMPSTUD":
            continue
        code, map_note = _active_2027_registration_code(raw_code, prog_c)
        if code in seen_cand:
            continue
        seen_cand.add(code)
        candidates.append({
            "code": code,
            "title": titles.get(code, STATIC_COURSE_TITLES.get(code, item.get("title", code))),
            "credits": COURSE_CREDITS.get(code, 16),
            "category": "Core",
            "note": item["status"] + map_note,
        })
    for grp in audit["certification"]["necore"]:
        for raw_code in grp["options"]:
            sat, _ = is_req_token_satisfied(raw_code, passed_codes)
            if not sat and not grp.get("satisfied"):
                code, map_note = _active_2027_registration_code(raw_code, prog_c)
                if code not in seen_cand:
                    seen_cand.add(code)
                    candidates.append({
                        "code": code,
                        "title": titles.get(code, STATIC_COURSE_TITLES.get(code, code)),
                        "credits": COURSE_CREDITS.get(code, 16),
                        "category": f"Specialist ({grp['id']})",
                        "note": f"Need {grp['required_count']} from list{map_note}",
                    })
    _offered = _offered_electives(prog_c)
    for grp in audit["certification"]["cecore"]:
        _open = _basket_still_open(grp, audit["certification"]["necore"], passed_codes, _offered)
        for raw_code in grp["options"]:
            sat, _ = is_req_token_satisfied(raw_code, passed_codes)
            if _offered and raw_code not in _offered:
                continue  # no longer offered (counts when passed)
            if not _open:
                continue  # the named electives still needed complete the basket
            if not sat:
                code, map_note = _active_2027_registration_code(raw_code, prog_c)
                if code not in seen_cand:
                    seen_cand.add(code)
                    candidates.append({
                        "code": code,
                        "title": titles.get(code, STATIC_COURSE_TITLES.get(code, code)),
                        "credits": COURSE_CREDITS.get(code, 16),
                        "category": "Elective (48cr basket)",
                        "note": f"{grp['earned_credits']:.0f}/{grp['required_credits']} cr earned{map_note}",
                    })

    # Leave of absence what-if: report the standing under both readings so the
    # advisor can see what Fred's leave-of-absence branch changes.
    loa_clean = sorted({c.strip().upper() for c in (loa_courses or []) if c.strip()})
    if loa_clean:
        alt: Dict[str, Any] = {}
        if not crs_leave_line and not _skip_loa_alt:
            alt_json = json.loads(run_browser_audit(
                raw_crs_excerpt,
                as_program=as_program,
                pass_courses=pass_courses,
                fail_courses=fail_courses,
                add_courses=add_courses,
                propose_courses=None,
                phase=phase,
                course_titles=course_titles,
                delta_entries=delta_entries,
                loa_courses=loa_courses,
                apply_leave_rule=not apply_leave_rule,
                _skip_loa_alt=True,
            ))
            if "audit" in alt_json and (alt_json["audit"].get("loa_whatif") or {}).get("leave_rule_applied") != rule_effective:
                st = alt_json["audit"]["standing"]
                alt = {
                    "leave_rule_applied": not rule_effective,
                    "fec_decision_pc": st.get("fec_decision_pc"),
                    "fec_decision_pmess": st.get("fec_decision_pmess"),
                    "ccrp": st.get("ccrp"),
                }
        audit["loa_whatif"] = {
            "courses": loa_clean,
            "credits_cancelled": float(sum(
                r["crt"] for r in audit["current_year_courses"] if r["course"].upper() in loa_clean
            )),
            "leave_rule_applied": bool(rule_effective or crs_leave_line),
            "leave_rule_switch": bool(apply_leave_rule),
            "whole_semester": loa_cover["whole_semester"],
            "semesters_on_leave": loa_cover["semesters"],
            "crs_leave_line": crs_leave_line,
            "alternative": alt,
        }

    # Generate POPIA-anonymised markdown audit for 1-click AI handoff
    anon_copy = json.loads(json.dumps(_clean_for_json(audit)))
    anon_copy["profile"]["name"] = "[REDACTED]"
    anon_copy["profile"]["campus_id"] = "STUDENT_ANON"
    anon_copy["profile"]["empl_id"] = ""
    anon_copy["data_source"] = "[REDACTED]"
    anon_md = render_audit_markdown(anon_copy, student_mode=False)

    return json.dumps(_clean_for_json({
        "audit": audit,
        "candidates": candidates,
        "anonymized_markdown": anon_md,
    }))


# ---------------------------------------------------------------------------
# Student Self-Service Planner Helpers (Browser Student Mode)
# ---------------------------------------------------------------------------

_YR1_SET = {
    "CSC1015F", "EEE1006F", "EEE1008F", "MAM1020F", "MEC1003F", "PHY1012F",
    "CSC1016S", "EEE1007S", "EEE1009S", "MAM1021S", "PHY1013S", "EEE1000X",
}
_YR2_SET = {
    "EEE2045F", "EEE2046F", "EEE2048F", "EEE2048S", "MAM2083F", "MEC1009F",
    "EEE2044S", "EEE2047S", "MAM2084S", "PHY2010S", "ASL1200S", "AXL1200S",
}
_YR4_SET = {
    "EEE4113F", "CML4607F", "EEE4125C", "EEE4124C", "EEE4022S", "EEE4022F",
}


def get_student_program_checklist(program_code: str, first_eee_reg: int) -> str:
    """Return grouped Year 1-4 Core & Elective checklist for the selected EEE stream and entry year."""
    prog = (program_code or "EB009").strip().upper()
    std_prog = prog[:2] + "0" + prog[3:] if len(prog) == 5 else "EB009"
    yfdreg = int(first_eee_reg or 2025)
    matches = [
        p for p in PROGRAM_SPECS
        if p["code"] == std_prog and p["start_year"] <= yfdreg <= p["end_year"]
    ] or [p for p in PROGRAM_SPECS if p["code"] == std_prog]
    spec = matches[0] if matches else PROGRAM_SPECS[0]

    def _item(code: str) -> Dict[str, Any]:
        return {
            "code": code,
            "title": STATIC_COURSE_TITLES.get(code, code),
            "credits": COURSE_CREDITS.get(code, 16),
        }

    groups = {"year1": [], "year2": [], "year3": [], "year4": [], "electives": []}
    for c in spec.get("core", []):
        if c == "COMPSTUD":
            # Represent COMPSTUD via an ECSA-valid breadth placeholder option (AXL1301S / custom)
            continue
        if c in _YR1_SET:
            groups["year1"].append(_item(c))
        elif c in _YR2_SET:
            groups["year2"].append(_item(c))
        elif c in _YR4_SET:
            groups["year4"].append(_item(c))
        else:
            groups["year3"].append(_item(c))

    seen_elec: Set[str] = set()
    for grp in spec.get("necore", []) + spec.get("cecore", []):
        for c in grp[1:]:
            if c not in seen_elec:
                seen_elec.add(c)
                groups["electives"].append(_item(c))

    return json.dumps({
        "program_code": prog,
        "first_eee_reg": yfdreg,
        "required_credits": 560 if yfdreg >= 2025 else 576,
        "has_compstud_core": "COMPSTUD" in spec.get("core", []),
        "groups": groups,
    })


def parse_pasted_student_text(
    raw_text: str,
    default_program: str = "EB009",
    default_start_year: int = 2025,
    default_gpa: float = 65.0,
) -> str:
    """
    Parse either a pasted single-student CRS excerpt OR free-form text copied from a
    UCT PeopleSoft unofficial transcript PDF/page into a clean student course list.
    """
    text = (raw_text or "").strip()
    if not text:
        return json.dumps({"error": "No transcript text provided."})

    # 1. Try CRS parser first if it looks like comma-separated CRS output
    if "," in text and re.search(r"\b(EB009|EB809|EB011|EB811|EB022|EB822|[A-Z]{6}[0-9]{3})\b", text):
        try:
            fixed = ensure_crs_excerpt_parseable(text)
            with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
                tf.write(fixed)
                tmp_name = tf.name
            try:
                recs, _ = parsecrsinput(tmp_name)
            finally:
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)
            if recs and not recs[0]["srec"].empty:
                r0 = recs[0]
                prog = str(r0["sinfo"][3]).strip().upper()
                if prog not in EEE_PROGS:
                    prog = default_program
                ys = r0["ystats"]
                eee_ys = ys[ys["preg"].isin(EEE_PROGS)] if not ys.empty else ys
                start_yr = int(eee_ys["yr"].min()) if not eee_ys.empty else default_start_year
                curr_yr = int(ys["yr"].max()) if not ys.empty else max(start_yr, 2026)
                gpa_val = float(ys["Cum"].dropna().iloc[-1]) if (not ys.empty and not ys["Cum"].dropna().empty) else default_gpa
                parsed_courses = []
                for _, row in r0["srec"].iterrows():
                    parsed_courses.append({
                        "course": str(row["course"]).strip().upper(),
                        "yt": int(row["yt"]),
                        "perc": str(row["perc"]).strip(),
                        "symbol": str(row["symbol"]).strip(),
                    })
                return json.dumps(_clean_for_json({
                    "program": prog,
                    "first_eee_reg": start_yr,
                    "current_year": curr_yr,
                    "gpa": round(gpa_val, 2),
                    "courses": parsed_courses,
                }))
        except Exception:
            pass

    # 2. Fallback: Regex extraction for PeopleSoft Unofficial Transcript / free-form course text
    prog_match = re.search(r"\b(EB009|EB809|EB011|EB811|EB022|EB822)\b", text.upper())
    prog = prog_match.group(1) if prog_match else default_program

    gpa_match = re.search(r"(?:CUMULATIVE|WEIGHTED|GPA)[^\d]{0,20}(\d{2}(?:\.\d{1,2})?)", text.upper())
    gpa_val = float(gpa_match.group(1)) if gpa_match else default_gpa

    current_yr_ctx = default_start_year
    years_seen: Set[int] = set()
    courses_found: List[Dict[str, Any]] = []
    course_re = re.compile(r"\b([A-Z]{3}[0-9]{4}[A-Z])\b")
    year_re = re.compile(r"\b(201[89]|202[0-9])\b")

    for line in text.splitlines():
        up = line.upper()
        ym = year_re.search(up)
        if ym and not course_re.search(up):
            current_yr_ctx = int(ym.group(1))
            years_seen.add(current_yr_ctx)

        for cm in course_re.finditer(up):
            code = cm.group(1)
            if code.endswith("_P"):
                continue
            tail = up[cm.end():cm.end() + 65]
            ym_inline = year_re.search(up[:cm.start()]) or year_re.search(tail)
            yt = int(ym_inline.group(1)) if ym_inline else current_yr_ctx
            years_seen.add(yt)

            # Detect mark or result symbol on the remainder of the line
            sym_m = re.search(r"\b(\d{2,3}S?)\b|\b(PA|UP|50C|EX|CR|FS|SF|OSS|DE|OS|UF|DPR|AB|F)\b", tail)
            perc = "PA"
            symbol = "PA"
            if sym_m:
                tok = sym_m.group(1) or sym_m.group(2)
                if tok.endswith("S") and tok[:-1].isdigit():
                    perc, symbol = tok, "FS"
                elif tok.isdigit():
                    val = int(tok)
                    if 0 <= val <= 100:
                        perc = str(val)
                        symbol = "PA" if val >= 50 else "F"
                elif tok in {"FS", "SF", "OSS", "DE", "OS"}:
                    perc, symbol = ("46S" if tok == "FS" else tok), tok
                elif tok in {"UF", "DPR", "AB", "F"}:
                    perc, symbol = tok, "F"
                else:
                    perc, symbol = tok, "PA"

            courses_found.append({"course": code, "yt": yt, "perc": perc, "symbol": symbol})

    if not courses_found:
        return json.dumps({"error": "No UCT course codes (e.g. MAM1020F, EEE2045F) found in pasted text."})

    start_yr = min(years_seen) if years_seen else default_start_year
    curr_yr = max(years_seen) if years_seen else max(start_yr, 2026)
    return json.dumps({
        "program": prog,
        "first_eee_reg": start_yr,
        "current_year": curr_yr,
        "gpa": round(gpa_val, 2),
        "courses": courses_found,
    })


CONDITION_CODES = ("FECR", "FECC", "RACC", "LECR", "LRCC", "LFCC", "DJCR", "DJPF")


def student_condition_check(condition: Dict[str, Any], audit: Dict[str, Any], strec: Dict[str, Any],
                            feco: "FECCheck", proposed: List[str], prog: str, start_yr: int,
                            curr_yr: int) -> Dict[str, Any]:
    """Check a student's proposed registration against their FEC condition (if any) and the
    Department's guideline (Yunus Abdul Gaffar: no more than 128 credits a year and 64 a
    semester, ASPECT 120 and 60, lowest curriculum year first), and suggest a plan that meets both.
    Local addition, 10 Dec 2026. The condition is what the student enters from their letter."""
    code = str(condition.get("code") or "").strip().upper()
    s = audit["standing"]
    aspect = bool(audit["profile"].get("aspect"))
    rcurcr = int(s.get("rcurcr") or 560)

    def _num(v, default):
        try:
            return float(v) if str(v).strip() != "" else default
        except (TypeError, ValueError):
            return default

    st_need = _need_credits({"rcurcr": s.get("rcurcr") or 560, "totalcr": s.get("totalcr") or 0,
                             "cmissing": audit["certification"].get("cmissing_raw") or []})[0]
    lim = np1_limits(st_need, int(s.get("rem_years_np1") or 0), int(s.get("rem_years_np2") or 0),
                     *guide_limits(aspect))
    caps_from_letter = str(condition.get("max_year") or "").strip() != ""
    max_year = _num(condition.get("max_year"), lim["max_year"])
    max_sem = _num(condition.get("max_sem"), lim["max_sem"])
    must = [str(c).strip().upper() for c in (condition.get("must_pass") or []) if str(c).strip()]
    # FB8.10(c) returning-student threshold (2026 EBE Handbook), the usual FECR condition
    thr = (96 if rcurcr >= 576 else 92) if aspect else (116 if rcurcr >= 576 else 112)
    has_cond = code in CONDITION_CODES or bool(must) or str(condition.get("min_credits") or "").strip() != ""
    target = _num(condition.get("min_credits"), float(thr) if code in CONDITION_CODES else 0.0)
    target_source = "your condition" if str(condition.get("min_credits") or "").strip() != "" else (
        f"the usual condition for a returning student (FB8.10(c): {thr} credits)" if code in CONDITION_CODES else "")

    srecp_df, _ = feco.getsrecp(strec["srec"])
    passed = set(srecp_df["course"].astype(str).str.strip().str.upper())
    attempted = set(strec["srec"]["course"].astype(str).str.strip().str.upper())
    cmissing = list(audit["certification"].get("cmissing_raw") or [])
    plan = plan_next_year(passed, cmissing, prog, start_yr, max_year=int(max_year), max_sem=int(max_sem),
                          attempted=attempted, rcurcr=rcurcr)
    for m in must:
        c = _next_year_code(m, prog)
        if c not in plan["S1"] + plan["S2"]:
            plan["deferred"].append({"course": c, "reason": "named in your condition but could not be fitted; ask your convener"})

    # Proposed load (courses not yet passed)
    def _cr(c):
        return float(COURSE_CREDITS.get(c, COURSE_CREDITS.get(c[:7], 16)))
    prop = [c for c in proposed if c not in passed]
    s1 = sum(_cr(c) for c in prop if len(c) > 7 and c[7] in ("F", "A"))
    s2 = sum(_cr(c) for c in prop) - s1
    total = s1 + s2
    msgs: List[Dict[str, str]] = []
    if prop:
        if total > max_year:
            msgs.append({"level": "err" if has_cond else "warn",
                         "text": f"{total:.0f} credits planned: more than the {max_year:.0f} credits a year allowed"
                                 + (" by your condition." if str(condition.get('max_year') or '').strip() else " by the Department's guideline.")})
        for lab, v in (("Semester 1", s1), ("Semester 2", s2)):
            cap = max_sem + (12 if lab == "Semester 2" and "EEE4022S" in prop else 0)
            if v > cap:
                msgs.append({"level": "err" if has_cond else "warn",
                             "text": f"{v:.0f} credits in {lab}: more than the {cap:.0f} allowed in a semester."})
        if "EEE4022F" in prop:
            msgs.append({"level": "err", "text": "EEE4022F is allowed only by special permission. Plan EEE4022S instead."})
        skip = {"COMPSTUD", "EEE1000X", "EEE3000X"} | ({"ASL1200S", "CON2026S"} if rcurcr < 576 else set())
        core_out = [c for c in cmissing if c not in skip and not str(c).upper().startswith(("ECNUM", "ECCRED"))]
        low = min([_curriculum_year(c, prog) for c in core_out] or [9])
        left_out = [_next_year_code(c, prog) for c in core_out if _curriculum_year(c, prog) == low and _next_year_code(c, prog) not in prop]
        ahead = [c for c in prop if _curriculum_year(c, prog) > low + 1]
        if left_out and ahead:
            msgs.append({"level": "warn",
                         "text": f"Lowest curriculum year first: {', '.join(left_out)} (year {low}) is not in your plan, but {', '.join(ahead)} is two or more years ahead."})
        missing_must = [m for m in must if _next_year_code(m, prog) not in prop and m not in prop]
        if missing_must:
            msgs.append({"level": "err", "text": f"Your condition names {', '.join(missing_must)}, which is not in your plan."})
        if target > 0:
            if total + 0.5 < target:
                msgs.append({"level": "err",
                             "text": f"Your plan has {total:.0f} credits, but you must pass at least {target:.0f}. Add courses or ask your convener."})
            else:
                spare = total - target
                msgs.append({"level": "ok",
                             "text": f"You must pass at least {target:.0f} of your {total:.0f} planned credits"
                                     + (f", so you can fail at most {spare:.0f} credits and still meet the condition." if spare > 0.5
                                        else ", so you need to pass every course in the plan.")})
    if lim["pace"] > 0:
        if lim["out_of_reach"]:
            msgs.append({"level": "warn",
                         "text": f"Finishing within {lim['limit']} would need about {lim['pace']:.0f} credits a year, more than the {lim['max_year']:.0f} allowed. Talk to your convener about your time limit."})
        if caps_from_letter and max_year + 0.5 < lim["pace"]:
            msgs.append({"level": "warn",
                         "text": f"Your condition allows {max_year:.0f} credits a year, but finishing within {lim['limit']} needs about {lim['pace']:.0f}. Ask your convener how this affects your time limit."})
        if prop and total + 0.5 < lim["pace"]:
            msgs.append({"level": "warn",
                         "text": f"Your plan has {total:.0f} credits, below the {lim['pace']:.0f} a year you need to finish within {lim['limit']} ({lim['years']} year(s) left, {st_need:.0f} credits outstanding)."})
        if plan["credits"] + 0.5 < lim["pace"]:
            msgs.append({"level": "warn",
                         "text": f"Prerequisites and the timetable allow about {plan['credits']:.0f} credits next year, below the {lim['pace']:.0f} a year needed to finish within {lim['limit']}. Talk to your convener."})
    if target > 0 and plan["credits"] + 0.5 < target:
        msgs.append({"level": "warn",
                     "text": f"The most this tool can fit within the rules is {plan['credits']:.0f} credits, below the {target:.0f} you must pass. "
                             "Check your condition letter, and ask your convener before you register."})
    nyear = curr_yr + 1
    summary = ""
    if has_cond:
        summary = (f"Condition {code or '(entered)'} for {nyear}: pass at least {target:.0f} credits"
                   + (f" ({target_source})" if target_source else "")
                   + (f", including {', '.join(must)}" if must else "")
                   + f"; register for no more than {max_year:.0f} credits a year and {max_sem:.0f} a semester. "
                   + "If you do not meet it, the FEC can decide that you are not eligible to continue (RENN) and would need to appeal to the Readmission Appeal Committee.")
    return {
        "has_condition": has_cond,
        "code": code,
        "target": target,
        "target_source": target_source,
        "must_pass": must,
        "max_year": max_year,
        "max_sem": max_sem,
        "planned": {"total": total, "s1": s1, "s2": s2},
        "messages": msgs,
        "summary": summary,
        "suggested_plan": plan,
        "earlier_defaults": int(condition.get("earlier_defaults") or 0),
        "np1": lim,
        "credits_outstanding": st_need,
    }


def run_student_planner_audit(req_json: str) -> str:
    """
    Browser/Pyodide entry point for the Student Self-Service Planner (`student.html`).
    Always enforces `--student-mode` disclaimers and single-student privacy.
    """
    req = json.loads(req_json)
    prog = str(req.get("program", "EB009")).strip().upper()
    start_yr = int(req.get("first_eee_reg", 2025))
    curr_yr = max(start_yr, int(req.get("current_year", 2026)))
    gpa_val = float(req.get("gpa", 65.0))
    courses_in = req.get("courses", [])
    prop_clean = [str(c).strip().upper() for c in req.get("propose_courses", []) if str(c).strip()]
    # Local addition (Dec 2026): the student's FEC condition and earlier FEC defaults
    condition = req.get("condition") or {}
    try:
        earlier_defaults = max(0, int(condition.get("earlier_defaults") or 0))
    except (TypeError, ValueError):
        earlier_defaults = 0

    # Handle brand-new 1st-year planner with zero completed/current courses yet
    if not courses_in:
        pv = evaluate_registration_proposal(
            prop_clean,
            passed_courses=set(),
            program_code=prog,
            yfdreg=start_yr,
        )
        chk = json.loads(get_student_program_checklist(prog, start_yr))
        cands = []
        for grp_key, label in (("year1", "Year 1 Core"), ("year2", "Year 2 Core"), ("year3", "Year 3 Core"), ("year4", "Year 4 Core"), ("electives", "Elective")):
            for item in chk["groups"][grp_key]:
                cands.append({**item, "category": label, "note": "Not yet taken"})
        return json.dumps(_clean_for_json({
            "empty_record": True,
            "program_code": prog,
            "program_name": PROG_DESCRIPTIONS.get(prog, prog),
            "first_eee_reg": start_yr,
            "required_credits": chk["required_credits"],
            "proposal_validation": pv,
            "candidates": cands,
            "student_markdown": (
                f"# Student Planning Draft ({prog}, entry {start_yr})\n"
                f"- Completed EEE credits: 0 / {chk['required_credits']}\n"
                f"- Proposed courses ({pv['total_proposed_credits']} cr): {', '.join(prop_clean) or 'None'}\n"
            ),
        }))

    ayos_names = {1: "First Year", 2: "Second Yr", 3: "Third Year", 4: "Fourth Yr", 5: "Fifth Year"}
    years_list = []
    for idx, yr in enumerate(range(start_yr, curr_yr + 1), start=1):
        years_list.append({
            "yr": yr,
            "tt": "R",
            "preg": prog,
            "pnam": PROG_DESCRIPTIONS.get(prog, prog),
            "ayosn": ayos_names.get(idx, f"Year {idx}"),
            "pcode": ("FECR" if yr < curr_yr and (curr_yr - yr) <= earlier_defaults else "CONT") if yr < curr_yr else "",
            "Cum": gpa_val,
            "Wghtd": gpa_val,
            "Term": gpa_val,
        })

    strec = build_synthetic_record({
        "campus_id": "STUDENT",
        "name": "Your Degree Plan",
        "empl_id": "",
        "program": prog,
        "gpa": gpa_val,
        "years": years_list,
        "courses": [
            {
                **c,
                "coursen": STATIC_COURSE_TITLES.get(str(c["course"]).upper(), str(c["course"]).upper()),
            }
            for c in courses_in
        ],
    })

    feco = FECCheck([strec], phase="eoy-exam")
    if not feco.stinfo:
        return json.dumps({"error": "Could not evaluate course list."})

    st0 = feco.stinfo[0]
    srecp_df, _ = feco.getsrecp(st0["srec"])
    passed_codes = set(srecp_df["course"].astype(str).tolist())

    audit = build_audit_dict(
        feco,
        st0,
        course_titles=STATIC_COURSE_TITLES,
        propose_courses=prop_clean,
        include_full_history=False,
    )
    if "proposal_validation" not in audit:
        audit["proposal_validation"] = evaluate_registration_proposal(
            prop_clean,
            passed_courses=passed_codes,
            program_code=prog,
            yfdreg=start_yr,
        )

    candidates: List[Dict[str, Any]] = []
    seen_cand: Set[str] = set()
    for item in audit["certification"]["outstanding_cores"] + audit["certification"]["active_cores"]:
        raw_code = item["code"]
        if raw_code == "COMPSTUD":
            continue
        code, map_note = _active_2027_registration_code(raw_code, prog)
        if code in seen_cand:
            continue
        seen_cand.add(code)
        candidates.append({
            "code": code,
            "title": STATIC_COURSE_TITLES.get(code, code),
            "credits": COURSE_CREDITS.get(code, 16),
            "category": "Core",
            "note": item["status"] + map_note,
        })
    for grp in audit["certification"]["necore"]:
        for raw_code in grp["options"]:
            sat, _ = is_req_token_satisfied(raw_code, passed_codes)
            if not sat and not grp.get("satisfied"):
                code, map_note = _active_2027_registration_code(raw_code, prog)
                if code not in seen_cand:
                    seen_cand.add(code)
                    candidates.append({
                        "code": code,
                        "title": STATIC_COURSE_TITLES.get(code, code),
                        "credits": COURSE_CREDITS.get(code, 16),
                        "category": f"Specialist ({grp['id']})",
                        "note": f"Need {grp['required_count']} from list{map_note}",
                    })
    _offered = _offered_electives(prog)
    for grp in audit["certification"]["cecore"]:
        _open = _basket_still_open(grp, audit["certification"]["necore"], passed_codes, _offered)
        for raw_code in grp["options"]:
            sat, _ = is_req_token_satisfied(raw_code, passed_codes)
            if _offered and raw_code not in _offered:
                continue  # no longer offered (counts when passed)
            if not _open:
                continue  # the named electives still needed complete the basket
            if not sat:
                code, map_note = _active_2027_registration_code(raw_code, prog)
                if code not in seen_cand:
                    seen_cand.add(code)
                    candidates.append({
                        "code": code,
                        "title": STATIC_COURSE_TITLES.get(code, code),
                        "credits": COURSE_CREDITS.get(code, 16),
                        "category": "Elective (48cr basket)",
                        "note": f"{grp['earned_credits']:.0f}/{grp['required_credits']} cr earned{map_note}",
                    })

    student_md = render_audit_markdown(audit, student_mode=True)
    try:
        cond_check = student_condition_check(condition, audit, st0, feco, prop_clean, prog, start_yr, curr_yr)
    except Exception as exc:  # never let the condition check break the planner
        cond_check = {"error": str(exc)}
    return json.dumps(_clean_for_json({
        "empty_record": False,
        "condition_check": cond_check,
        "audit": audit,
        "candidates": candidates,
        "student_markdown": student_md,
    }))



# ---------------------------------------------------------------------------
# Progression form fields (HONS, FCH, Distinction, concession text, Finalist,
# N+1 and N+2 information). Added 9 Dec 2026 (Mechatronics convener).
# ---------------------------------------------------------------------------
PROGRESSION_FORM_HEADERS = [
    "HONS Y/N",
    "FCH Y/N",
    "Distinction Y/N",
    "FECC or FECR concession text",
    "Concession text with a one-year plan (draft)",
    "SUPP, RENN or LRNN recommendation text",
    "Finalist Yes/No",
    "N+1 information when the RENN decision is made",
    "N+2 information when the RENN decision is made",
]

# Codes whose outcome is, or could still become, RENN: the N+1/N+2 text is filled for these.
FORM_RENN_RISK_CODES = {"RENN", "SUPP", "FECP", "LECR", "LRCC", "LRNN", "LSUP", "LECP", "DJPR", "DJCR", "DJPS", "DJPB", "RACC"}
FORM_QUAL_CODES = {"QUAL", "QUAS", "LQUA", "DJPQ", "DJQS", "POTA", "POTS"}


def _codes_by_year(ystats_df: "pd.DataFrame") -> Dict[str, str]:
    """{year: standing code} from the CRS year lines (the last non-blank code of each year)."""
    out: Dict[str, str] = {}
    try:
        for _, r in ystats_df.iterrows():
            code = str(r.get("pcode") or "").strip().upper()
            yr = int(float(r.get("yr")))
            if code and code not in ("NAN", "NONE"):
                out[str(yr)] = code
    except Exception:
        pass
    return out


def _form_basis(feco: FECCheck, strec: Dict[str, Any], cpcs: Dict[str, Any], pcres: Dict[str, Any]) -> Dict[str, Any]:
    """Compact facts from FECCheck that the progression form fields are built from."""
    pcs = cpcs["pcs_curr"]
    pcsp = pcres["pcsp"]
    pcs_py = cpcs["pcs_pY"]
    ystats_df = strec["ystats"]
    cyear = int(ystats_df["yr"].max()) if not ystats_df.empty else 2026
    aspect = bool(pcs["aspect"])
    sinfo = list(strec.get("sinfo", []))
    crs_finalist = len(sinfo) > 9 and str(sinfo[9]).strip().lower() == "finalist"
    program = str(sinfo[3]).strip().upper() if len(sinfo) > 3 else ""
    try:
        srecp_df, _ = feco.getsrecp(strec["srec"])
        passed = set(srecp_df["course"].astype(str).str.strip().str.upper())
        attempted = set(strec["srec"]["course"].astype(str).str.strip().str.upper())
        _N = 5 if aspect else 4
        _need = _need_credits({"rcurcr": pcs["rcurcr"], "totalcr": pcs["totalcr"], "cmissing": pcs["cmissing"]})[0]
        lim = np1_limits(_need, _N + 1 - int(pcs["eedur"]), _N + 2 - int(pcs["eedur"]), *guide_limits(aspect))
        plan = plan_next_year(passed, list(pcs["cmissing"]), program, int(pcs["yfdreg"]),
                              max_year=int(lim["max_year"]), max_sem=int(lim["max_sem"]),
                              attempted=attempted, rcurcr=int(pcs["rcurcr"]), allow_named_clash=True, finish_one=True)
        plan["np1"] = lim
    except Exception as exc:  # never let planning break the FEC page
        plan = {"error": str(exc)}
    srec_df = strec["srec"]
    # Highest curriculum year the student has registered for, for when vacation work is due
    try:
        _yrs = [_curriculum_year(c, program) for c in set(srec_df["course"].astype(str).str.strip().str.upper())
                if c not in ("EEE1000X", "EEE3000X", "COMPSTUD")] if not srec_df.empty else []
        year_reached = max([y for y in _yrs if y < 9] or [0])
    except Exception:
        year_reached = None
    cy = srec_df[(srec_df["yt"] == cyear) & (srec_df["symbol"].astype(str).str.strip() != "LOA")
                 & (~srec_df["course"].isin(["EEE1000X", "EEE3000X"]))] if not srec_df.empty else srec_df
    cr_registered = float(pd.to_numeric(cy["crt"], errors="coerce").fillna(0).sum()) if not cy.empty else 0.0
    # Supplementary and deferred examinations outstanding this year (same test as FECCheck's suppdes)
    supps = []
    if not srec_df.empty:
        recs = srec_df["perc"].astype(str)
        sp = (srec_df["yt"] == cyear) & (recs.str.contains(r"[0-9].*S", regex=True, na=False)
                                         | recs.str.contains("OSS", regex=False, na=False) | recs.isin(["DE", "OS"]))
        for _, r in srec_df[sp].iterrows():
            kind = "deferred" if str(r["perc"]).strip() in ("DE", "OS") else "supplementary"
            supps.append({"course": str(r["course"]).strip(), "credits": float(pd.to_numeric(r["crt"], errors="coerce") or 0), "kind": kind})
    # Credit threshold FECCheck tested against, read from its message ("98<116 (ret, ...)")
    def _thr(msg):
        m = re.search(r"(\d+)\s*[<>]=?\s*(\d+)", str(msg))
        return float(m.group(2)) if m else None
    thr_now = _thr(pcres["pcs"]["pmess"])
    thr_after = _thr(pcsp["pmess"])
    return {
        "cr_registered": cr_registered,
        "plan_next_year": plan,
        "program": str(sinfo[3]).strip().upper() if len(sinfo) > 3 else "",
        "cyear": cyear,
        "N": 5 if aspect else 4,
        "aspect": aspect,
        "eedur": int(pcs["eedur"]),
        "year_reached": year_reached,
        # The standing code the CRS shows for each year (e.g. {"2025": "RACC"}), for the
        # Department statistics' last-year-to-this-year counts. Codes only, no identifiers.
        "codes_by_year": _codes_by_year(ystats_df),
        "yfdreg": int(pcs["yfdreg"]),
        "tfer": int(pcs["tfer"]),
        "totalcr": float(pcs["totalcr"]),
        "rcurcr": int(pcs["rcurcr"]),
        "ccrp": float(pcs["ccrp"]),
        "np1crpy": float(pcs["np1crpy"]),
        "np2crpy": float(pcs["np2crpy"]),
        "nstrikes": int(pcs["nstrikes"]),
        "engine_pc": str(pcres["pc"]),
        "pmess": str(pcres["pmess"]),
        "hons_now": str(pcs.get("hons") or "") if pcs["pc"] == "QUAL" else "",
        "hons_after_supps": str(pcsp.get("hons") or "") if pcsp["pc"] == "QUAL" else "",
        "hons_if_all_passed": str(pcs_py.get("hons") or "") if pcs_py["pc"] == "QUAL" else "",
        "finalist_if_all_passed": pcs_py["pc"] in ("QUAL", "QUAS"),
        "crs_finalist": bool(crs_finalist),
        "ccyfailed": list(pcs["ccyfailed"]),
        "cmissing": list(pcs["cmissing"]),
        "suppdes": list(pcres["suppdes"]),
        "supps": supps,
        "pc_if_supps_passed": str(pcsp["pc"]),
        "pc_if_supps_failed": str(pcres["pcs"]["pc"]),
        "thr_now": thr_now,
        "thr_after_supps": thr_after,
        "pmess_now": str(pcres["pcs"]["pmess"]),
        "aa_course": str(pcres["aa_course"] or ""),
    }


def _need_credits(basis: Dict[str, Any]) -> Tuple[float, List[str]]:
    """Credits still needed for the degree. The total-credit gap alone can be 0 while a
    core course (e.g. an absent or incomplete EEE4022S) is still missing, when the student has
    surplus credits, so take the larger of the gap and the missing core credits."""
    gap = max(0.0, float(basis["rcurcr"]) - float(basis["totalcr"]))
    core = [str(c).strip().upper() for c in basis.get("cmissing") or []
            if not str(c).upper().startswith(("ECNUM", "ECCRED"))]
    core_cr = sum(float(COURSE_CREDITS.get(c, COURSE_CREDITS.get(c[:7], 16))) for c in core
                  if c not in ("EEE1000X", "EEE3000X"))
    return max(gap, core_cr), core


_NUM_WORDS = {0: "no", 1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven",
              8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}


def _words(n: int) -> str:
    return _NUM_WORDS.get(int(n), str(int(n)))


# Projection workload in the Department's N+1/N+2 wording (Yunus Abdul Gaffar's examples,
# Dec 2026): up to 128 credits a year on a four-year programme, 120 on ASPECT.
PROJECTION_CREDITS_PER_YEAR = {"four-year": 128, "aspect": 120}


def _limit_text(basis: Dict[str, Any], which: int) -> str:
    """N+1 (which=1) or N+2 (which=2) text in the Department's wording (Yunus Abdul Gaffar,
    Dec 2026): Yes/No on current results, then the projection at the Department's yearly
    workload. Years are counted as FECCheck counts them (years registered in EEE)."""
    N, eedur = int(basis["N"]), int(basis["eedur"])
    need, core = _need_credits(basis)
    aspect = bool(basis.get("aspect"))
    per_year = float(PROJECTION_CREDITS_PER_YEAR["aspect" if aspect else "four-year"])
    more = int(np.ceil(need / per_year)) if need > 0 else 0
    total = eedur + more
    lim = N + which
    yes = total <= lim
    over = total - N
    label = "N" if over <= 0 else f"N+{over}"
    prog = basis.get("program") or ("the ASPECT programme" if aspect else "the programme")
    first = basis.get("yfdreg")
    yrs = f"{_words(eedur)} year{'s' if eedur != 1 else ''}"
    parts = [f"{'Yes' if yes else 'No'} on current results."]
    parts.append((f"The student first registered in {prog} in {first}" if first else "The student")
                 + f" and has completed {yrs} of registration in the programme.")
    transfer = int(basis.get("tfer") or 0) in (1, 2)
    remain = (f"at least {need:.0f} credits remain" + (f", including {', '.join(core)}" if core and
              float(basis["rcurcr"]) - float(basis["totalcr"]) < need else "")) if need > 0 else "no credits remain"
    parts.append(f"{'Including recognised transfer credits, ' if transfer else ''}{float(basis['totalcr']):.0f} credits count towards the degree and {remain}.")
    if need <= 0:
        return " ".join(parts)
    head = f"At up to {per_year:.0f} credits per year, the student would need {_words(more)} more year{'s' if more != 1 else ''}, giving a projected total of {_words(total)} registered years"
    if which == 1:
        parts.append(f"{head} ({label}).")
        if not yes and lim - eedur > 0:
            pace = float(np.ceil(need / (lim - eedur)))
            if pace <= 160:
                parts.append(f"Finishing within N+1 would need about {pace:.0f} credits a year.")
    else:
        parts.append(f"{head}, {'within' if yes else 'beyond'} the N+2 limit of {_words(lim)} years.")
    return " ".join(parts)


# Courses replaced by a newer code for registration (from the curriculum equivalences;
# EEE4022F is never planned: first-semester project only by special permission, Robyn 9 Dec 2026).
_REG_CODE_NEXT_YEAR = {"EEE4022F": "EEE4022S", "EEE2048F": "EEE2048S", "EEE1006F": "EEE1008F", "EEE1007S": "EEE1009S"}


def _next_year_code(code: str, program: str) -> str:
    code = _REG_CODE_NEXT_YEAR.get(code, code)
    return _active_2027_registration_code(code, program)[0]


def _course_list(codes: List[str]) -> str:
    items = [f"{c} ({COURSE_CREDITS.get(c, COURSE_CREDITS.get(c[:7], 16)):.0f} credits)" for c in codes]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]



# Department guideline for a student on conditions (Yunus Abdul Gaffar's FECR text, Dec 2026,
# which Robyn adopted on 10 Dec 2026): register for no more than 128 credits a year and 64 in
# either semester on a four-year programme, 120 and 60 on ASPECT. Not a Handbook rule.
GUIDE_MAX_YEAR_CREDITS = 128
GUIDE_MAX_SEM_CREDITS = 64
GUIDE_MAX_YEAR_CREDITS_ASPECT = 120
GUIDE_MAX_SEM_CREDITS_ASPECT = 60


def guide_limits(aspect: bool) -> Tuple[int, int]:
    """(credits a year, credits a semester) in the Department's guideline for this student."""
    if aspect:
        return GUIDE_MAX_YEAR_CREDITS_ASPECT, GUIDE_MAX_SEM_CREDITS_ASPECT
    return GUIDE_MAX_YEAR_CREDITS, GUIDE_MAX_SEM_CREDITS


def np1_limits(need: float, rem_np1: int, rem_np2: int,
               base_year: float = GUIDE_MAX_YEAR_CREDITS, base_sem: float = GUIDE_MAX_SEM_CREDITS) -> Dict[str, Any]:
    """Credit limits and the pace needed to finish within N+1 (Robyn, 10 Dec 2026).
    The limits stay at the Department's guideline (guide_limits: 128 a year and 64 a semester,
    ASPECT 120 and 60); the pace is reported so a plan that falls short of N+1 can be flagged.
    Past N+1, the N+2 pace is used."""
    if rem_np1 > 0:
        years, limit = rem_np1, "N+1"
    elif rem_np2 > 0:
        years, limit = rem_np2, "N+2"
    else:
        years, limit = 1, "past N+2"
    pace = float(np.ceil(max(0.0, need) / years)) if need > 0 else 0.0
    # Robyn, 10 Dec 2026: the limits never rise above the guideline; a student who would
    # need more to finish within N+1 is flagged instead.
    max_year = float(base_year)
    max_sem = max(float(base_sem), float(np.ceil(max_year / 2.0)))
    return {"max_year": max_year, "max_sem": max_sem, "pace": pace, "years": years, "limit": limit,
            "raised": max_year > float(base_year), "out_of_reach": pace > max_year}
_NO_PLAN = {"EEE1000X", "EEE3000X", "COMPSTUD"}
# 2027 repeat courses that run in the other semester (Robyn's course planner, planner_rules.json,
# from the 2027 draft test timetable). Used only for a course the student has attempted before.
REPEAT_COURSES_2027 = {
    "PHY1013S": "PHY1015F", "PHY1015S": "PHY1015F", "MAM1021S": "MAM1021F", "MAM1024S": "MAM1024F",
    "MAM2084S": "MAM2084F", "MAM1020F": "MAM1020S", "MEC1009F": "MEC1009S", "MEC2053F": "MEC2053S",
    "MEC2047F": "MEC2053S", "CSC1015F": "CSC1015S", "PHY1012F": "PHY1012S", "PHY1014F": "PHY1014S",
    "MAM2083F": "MAM2083S", "MAM2085F": "MAM2085S",
}


def _curriculum_year(code: str, program: str) -> int:
    """Curriculum year of a course for this programme, from Fred's timetable_schedule.json."""
    global _CURR_YEAR_CACHE
    try:
        _CURR_YEAR_CACHE
    except NameError:
        _CURR_YEAR_CACHE = {}
        try:
            rows = json.loads((FECCHECK_DIR / "timetable_schedule.json").read_text(encoding="utf-8"))
        except Exception:
            rows = []
        for r in rows:
            try:
                yr = int(str(r.get("year", "")).strip()[0])
            except Exception:
                continue
            key = (str(r.get("program", "")).upper(), str(r.get("course_code", "")).upper())
            _CURR_YEAR_CACHE[key] = min(yr, _CURR_YEAR_CACHE.get(key, 9))
    y = _CURR_YEAR_CACHE.get((program, code))
    if y is None:
        try:
            y = int(code[3])  # course level digit, e.g. EEE3088F -> 3
        except Exception:
            y = 9
    return y


def _timetable_year(code: str, program: str) -> Optional[int]:
    """Curriculum year of a course for this programme only if Fred's timetable lists it."""
    _curriculum_year(code, program)  # fills the cache
    return _CURR_YEAR_CACHE.get((program, code))


def _prereqs_met(code: str, passed: Set[str]) -> bool:
    rule = find_prereq_rule(code)
    if not rule:
        return True
    for item in rule:
        opts = item if isinstance(item, (list, tuple)) else [item]
        if not any(is_req_token_satisfied(str(o), passed)[0] for o in opts):
            return False
    return True


def plan_next_year(passed: Set[str], cmissing: List[str], program: str, yfdreg: int,
                   max_year: int = GUIDE_MAX_YEAR_CREDITS, max_sem: int = GUIDE_MAX_SEM_CREDITS,
                   attempted: Optional[Set[str]] = None, rcurcr: int = 560,
                   allow_named_clash: bool = False, finish_one: bool = False) -> Dict[str, Any]:
    """One-year registration for a student on conditions: outstanding courses, lowest
    curriculum year first, prerequisites met (a Semester 1 course in the plan counts for
    Semester 2), no lecture clash on the 2027 grid, within the credit caps. Never EEE4022F.
    allow_named_clash (FEC texts, Robyn's choice on 10 Dec 2026): when a required named
    elective (Mechatronics: two of EEE4117F, EEE4118F and EEE4119F) can only be fitted despite
    a lecture clash, plan it anyway and flag the clash for the convener's approval.
    finish_one (FEC texts, Robyn 10 Dec 2026: a student should not come back for a single
    course): when only one course would be left after the year, plan it in the year anyway if
    its prerequisites are met, and flag what needs the convener's approval (a semester or year
    over the guideline, the project with more than 32 other credits or with a first to third
    year core course, a lecture clash)."""
    std = program[:2] + "0" + program[3:] if len(program) >= 5 else program
    wanted: List[str] = []
    for m in cmissing:
        m = str(m).strip().upper()
        if m in _NO_PLAN or m.startswith(("ECNUM", "ECCRED")):
            continue
        # ASL1200S and CON2026S are core only on the 576-credit curriculum (2026 Handbook notes)
        if m in ("ASL1200S", "CON2026S") and rcurcr < 576:
            continue
        c = _next_year_code(m, program)
        if c not in wanted:
            wanted.append(c)
    # Electives still needed
    spec = ([sp for sp in PROGRAM_SPECS if sp["code"] == std and sp["start_year"] <= yfdreg <= sp["end_year"]]
            or [sp for sp in PROGRAM_SPECS if sp["code"] == std])
    spec = spec[0] if spec else {}
    # Elective rules: "necore" = at least n of a named list (Mechatronics: two of EEE4117F,
    # EEE4118F and EEE4119F); "cecore" = a credit total from a wider list (48 credits).
    ne_rules = [(int(r[0]), list(r[1:])) for r in spec.get("necore", [])]
    ce_rules = [(float(r[0]), list(r[1:])) for r in spec.get("cecore", [])]
    elective_opts: List[str] = []
    for _n, opts in ne_rules + ce_rules:
        elective_opts += [o for o in opts if o not in elective_opts]
    # Only electives still on the newest curriculum's lists are planned (older options such as
    # HUB4045F, HUB2005F, EEE4123C or EEE2051L still count when passed, but are not offered).
    _all_specs = [sp for sp in PROGRAM_SPECS if sp["code"] == std]
    _newest = max(_all_specs, key=lambda sp: sp["start_year"]) if _all_specs else {}
    offered = {o for r in list(_newest.get("necore", [])) + list(_newest.get("cecore", [])) for o in r[1:]}

    def sem_of(c: str) -> int:
        return 1 if len(c) > 7 and c[7] in ("F", "A") else 2

    attempted = {a_[:7] for a_ in (attempted or set())}
    order = sorted(wanted, key=lambda c: (_curriculum_year(c, program), c[:7] not in attempted, sem_of(c), c))
    # Pace: nothing more than one curriculum year ahead of the lowest outstanding year
    lowest = min([_curriculum_year(c, program) for c in wanted] or [4])
    ceiling = lowest + 1
    plan = {1: [], 2: []}
    cred = {1: 0.0, 2: 0.0}
    later: List[Tuple[str, str]] = []
    # Project rules as Fred's validator and Robyn's course planner apply them (FYP_LOAD, FYP_CORE):
    # at most 32 other credits alongside EEE4022S, and no outstanding 1st to 3rd year core
    # course in the same semester. Either needs a concession, so the plan avoids both.
    fyp = "EEE4022S"
    yr123 = {c for c in wanted if _curriculum_year(c, program) <= 3}

    repeats_used: List[str] = []

    # Electives belong to the final curriculum year (Y4, or Y5 on ASPECT), whatever their code level
    final_year = 5 if len(program) > 2 and program[2] == "8" else 4
    elective_only = {o for o in elective_opts if o not in wanted}

    def try_add(c: str) -> Optional[str]:
        # An elective takes its year from the programme's timetable (the Electrical and Computer
        # third-year electives CSC2042S, EEE3093S and EEE3094S are year 3), otherwise the final year.
        yr = (_timetable_year(c, program) or final_year) if c in elective_only else _curriculum_year(c, program)
        if yr > ceiling:
            return f"a later year of the curriculum (after the year {lowest} and {lowest + 1} courses)"
        why = _try_add(c)
        alt = REPEAT_COURSES_2027.get(c)
        if why and alt and c[:7] in attempted and alt not in plan[1] + plan[2]:
            if _try_add(alt, check_clash=False) is None:
                repeats_used.append(alt)
                return None
        return why

    def _try_add(c: str, check_clash: bool = True) -> Optional[str]:
        sem = sem_of(c)
        cr = float(COURSE_CREDITS.get(c, COURSE_CREDITS.get(c[:7], 16)))
        if cred[1] + cred[2] + cr > max_year:
            return "over the year's credit limit"
        # The project semester is limited by the project rule instead (40 + at most 32 other credits)
        sem_cap = 72 if sem == 2 and (c == fyp or fyp in plan[2]) else max_sem
        if cred[sem] + cr > sem_cap:
            return f"over the Semester {sem} credit limit"
        effective = set(passed) | (set(plan[1]) if sem == 2 else set())
        if not _prereqs_met(c, effective):
            return "prerequisites not yet met"
        if c == fyp:
            if cred[2] > 32:
                return f"it would sit with {cred[2]:.0f} other credits in Semester 2, more than the 32 allowed alongside the project without a concession"
            core_s2 = [x for x in plan[2] if x in yr123]
            if core_s2:
                return f"it would share Semester 2 with the first to third year core course {', '.join(core_s2)}, which needs a concession"
        elif sem == 2 and fyp in plan[2]:
            if cred[2] - 40 + cr > 32:
                return "more than 32 other credits alongside the project in Semester 2"
            if c in yr123:
                return "a first to third year core course cannot share Semester 2 with the project without a concession"
        if check_clash and c not in ("EEE4022S", "EEE4124C", "EEE1000X", "EEE3000X"):
            tt = check_timetable_clashes(plan[sem] + [c])
            if any(c in " ".join(h["entries"]).upper() for h in tt["hard_clashes"]):
                return "lecture clash on the 2027 timetable"
        plan[sem].append(c)
        cred[sem] += cr
        return None

    # EEE4022S (40 credits) needs a final-year elective first. When none is passed, one Semester 1
    # elective is planned ahead of the other final-year courses (same curriculum year), so that a
    # 10 or 16 credit core course does not crowd out the project. Skipped when a first to third
    # year Semester 2 core course is outstanding, since the project cannot share that semester.
    fyp_opts = [str(x) for item in (find_prereq_rule(fyp) or []) for x in (item if isinstance(item, (list, tuple)) else [item])]
    named_first = [o for _n, opts in ne_rules for o in opts] + [o for o in elective_opts]
    opener_due = (fyp in wanted and fyp_opts and not _prereqs_met(fyp, set(passed))
                  and not [c for c in yr123 if sem_of(c) == 2])

    def _open_project() -> None:
        for o in dict.fromkeys(x for x in named_first if x in fyp_opts):
            if (is_req_token_satisfied(o, passed)[0] or o in plan[1] + plan[2] or sem_of(o) != 1
                    or (offered and o not in offered)):
                continue
            if try_add(o) is None:
                return

    for c in order:
        if opener_due and _curriculum_year(c, program) >= final_year:
            opener_due = False
            _open_project()
        why = try_add(c)
        if why:
            later.append((c, why))
    # Electives next, so that a Semester 1 elective can open EEE4022S in Semester 2. The named
    # choice comes first (each rule is met on its own: another elective never stands in for one
    # of the named courses), then the credit total, counting what is passed and planned.
    def _done(o: str) -> bool:
        return is_req_token_satisfied(o, passed)[0]

    def _planned(o: str) -> bool:
        return o in plan[1] + plan[2]

    elective_why: Dict[str, str] = {}
    named = {o for _n, opts in ne_rules for o in opts}
    for n_req, opts in ne_rules:
        for o in opts:
            if sum(1 for x in opts if _done(x) or _planned(x)) >= n_req:
                break
            if _done(o) or _planned(o):
                continue
            if offered and o not in offered:
                elective_why[o] = "no longer offered"
                continue
            why = try_add(o)
            if why:
                elective_why[o] = why
    # A required named elective blocked only by a lecture clash with a planned course: planned
    # anyway when the rule cannot be met otherwise, with the clash flagged for the convener.
    clash_flags: List[Dict[str, Any]] = []
    if allow_named_clash:
        for n_req, opts in ne_rules:
            for o in opts:
                if sum(1 for x in opts if _done(x) or _planned(x)) >= n_req:
                    break
                if _done(o) or _planned(o) or elective_why.get(o) != "lecture clash on the 2027 timetable":
                    continue
                sem = sem_of(o)
                hits = [h for h in check_timetable_clashes(plan[sem] + [o])["hard_clashes"]
                        if o in [t.upper() for t in h["entries"] if not t.endswith("_P")]]
                if _try_add(o, check_clash=False) is None:
                    others: List[str] = []
                    for h in hits:
                        others += [t.upper() for t in h["entries"] if not t.endswith("_P") and t.upper() != o
                                   and t.upper() not in others]
                    clash_flags.append({"course": o, "with": others, "when": _clash_when(hits)})
                    elective_why.pop(o, None)
    # Re-try deferred courses whose prerequisite is now planned in Semester 1 (EEE4022S after
    # a Semester 1 elective), before more electives are added for the credit total.
    retried: List[Tuple[str, str]] = []
    for c, why in later:
        if c not in plan[1] + plan[2]:
            w2 = try_add(c) if why == "prerequisites not yet met" else why
            if w2:
                retried.append((c, w2))
    later = retried
    def _named_future_cr(ce_opts: List[str]) -> float:
        # Credits that the named choice still owes (courses the student must take in a later
        # year anyway) and that also count towards this credit total. Counting them keeps the
        # plan from adding an elective that the second named course will cover anyway.
        tot = 0.0
        for n_req, opts in ne_rules:
            short = n_req - sum(1 for o in opts if _done(o) or _planned(o))
            rem = sorted(float(COURSE_CREDITS.get(o, 16)) for o in opts
                         if o in ce_opts and not (_done(o) or _planned(o)) and (not offered or o in offered))
            if short > 0:
                tot += sum(rem[:short])
        return tot

    for cr_req, opts in ce_rules:
        for o in [x for x in opts if x in named] + [x for x in opts if x not in named]:
            if sum(float(COURSE_CREDITS.get(x, 16)) for x in opts if _done(x) or _planned(x)) + _named_future_cr(opts) >= cr_req:
                break
            if _done(o) or _planned(o):
                continue
            if offered and o not in offered:
                continue
            why = try_add(o)
            if why:
                elective_why.setdefault(o, why)
    def _detail(o: str, why: str) -> str:
        # Name what blocks an elective, hard blocks first (a credit limit would hide them): the
        # prerequisite still to pass, then the planned course whose lectures clash with it.
        if not why or why.startswith("a later year") or why == "no longer offered":
            return why
        sem = sem_of(o)
        effective = set(passed) | (set(plan[1]) if sem == 2 else set())
        miss = []
        for item in find_prereq_rule(o) or []:
            alts = [str(x) for x in (item if isinstance(item, (list, tuple)) else [item])]
            if not any(is_req_token_satisfied(x, effective)[0] for x in alts):
                miss.append(" or ".join(alts))
        if miss:
            return f"{_join_and(miss)} must be passed first"
        others: List[str] = []
        for h in check_timetable_clashes(plan[sem] + [o])["hard_clashes"]:
            lec = [t.upper() for t in h["entries"] if not t.endswith("_P")]
            if o in lec:
                others += [t for t in lec if t != o and t not in others]
        if others:
            return f"lecture clash with {_join_and(others)} on the 2027 timetable"
        return why

    def _shortfalls() -> Tuple[List[Dict[str, Any]], int]:
        es: List[Dict[str, Any]] = []
        n_still = 0
        for n_req, opts in ne_rules:
            short = n_req - sum(1 for o in opts if _done(o) or _planned(o))
            if short > 0:
                n_still += short
                es.append({"kind": "choice", "needed": short, "n_req": n_req, "of": opts,
                           "reasons": {o: _detail(o, elective_why.get(o, "")) for o in opts if not (_done(o) or _planned(o))}})
        for cr_req, opts in ce_rules:
            # Net of the named courses still owed, which count towards this total too
            short_cr = (cr_req - sum(float(COURSE_CREDITS.get(o, 16)) for o in opts if _done(o) or _planned(o))
                        - _named_future_cr(opts))
            if short_cr > 0.5:
                n_still += int(np.ceil(short_cr / 16.0))
                es.append({"kind": "credits", "credits": short_cr, "cr_req": cr_req,
                           "of": [o for o in opts if (not offered or o in offered) and not (_done(o) or _planned(o))]})
        return es, n_still

    elective_short, elect_still = _shortfalls()
    # Re-try deferred courses whose prerequisite is now planned in Semester 1
    still: List[Tuple[str, str]] = []
    for c, why in later:
        if c not in plan[1] + plan[2]:
            w2 = try_add(c) if why == "prerequisites not yet met" else why
            if w2:
                still.append((c, w2))

    # One course left after the year: plan it now and flag what needs the convener's approval
    approvals: List[Dict[str, Any]] = []

    def _relaxed_flags(c: str) -> Optional[List[Dict[str, Any]]]:
        sem = sem_of(c)
        cr = float(COURSE_CREDITS.get(c, COURSE_CREDITS.get(c[:7], 16)))
        if not _prereqs_met(c, set(passed) | (set(plan[1]) if sem == 2 else set())):
            return None
        fl: List[Dict[str, Any]] = []
        if cred[1] + cred[2] + cr > max_year:
            fl.append({"kind": "year_cap", "credits": cred[1] + cred[2] + cr, "cap": max_year})
        if c == fyp or (sem == 2 and fyp in plan[2]):
            other = cred[2] if c == fyp else cred[2] - 40 + cr
            if other > 32:
                fl.append({"kind": "fyp_load", "other": other})
            core = [x for x in plan[2] if x in yr123] + ([c] if c != fyp and c in yr123 else [])
            if core:
                fl.append({"kind": "fyp_core", "with": core})
        elif cred[sem] + cr > max_sem:
            fl.append({"kind": "sem_cap", "sem": sem, "credits": cred[sem] + cr, "cap": max_sem})
        if c not in ("EEE4022S", "EEE4124C", "EEE1000X", "EEE3000X"):
            hits = [h for h in check_timetable_clashes(plan[sem] + [c])["hard_clashes"]
                    if c in [t.upper() for t in h["entries"] if not t.endswith("_P")]]
            if hits:
                others: List[str] = []
                for h in hits:
                    others += [t.upper() for t in h["entries"] if not t.endswith("_P") and t.upper() != c
                               and t.upper() not in others]
                fl.append({"kind": "clash", "course": c, "with": others, "when": _clash_when(hits)})
        return fl

    if finish_one:
        left = [c for c, _w in still]
        one_opts: List[str] = []
        if len(left) == 1 and not elective_short:
            one_opts = left
        elif not left and elective_short:
            need_named = sum(int(e["needed"]) for e in elective_short if e["kind"] == "choice")
            need_cr = sum(float(e["credits"]) for e in elective_short if e["kind"] == "credits")
            kind = "choice" if (need_named == 1 and need_cr < 0.5) else ("credits" if (need_named == 0 and need_cr <= 16.5) else "")
            one_opts = [o for e in elective_short if e["kind"] == kind for o in e["of"]
                        if not (_done(o) or _planned(o)) and (not offered or o in offered)]
        best: Optional[Tuple[str, List[Dict[str, Any]]]] = None
        for o in dict.fromkeys(one_opts):
            fl = _relaxed_flags(o)
            if fl is not None and (best is None or len(fl) < len(best[1])):
                best = (o, fl)
        if best:
            o, fl = best
            plan[sem_of(o)].append(o)
            cred[sem_of(o)] += float(COURSE_CREDITS.get(o, COURSE_CREDITS.get(o[:7], 16)))
            for f_ in fl:
                if f_["kind"] == "clash":
                    clash_flags.append({k: v for k, v in f_.items() if k != "kind"})
                else:
                    approvals.append(f_)
            still = [(c, w) for c, w in still if c != o]
            elective_short, elect_still = _shortfalls()
    return {
        "S1": plan[1], "S2": plan[2],
        "s1_credits": cred[1], "s2_credits": cred[2], "credits": cred[1] + cred[2],
        "deferred": [{"course": c, "reason": w} for c, w in still],
        "electives_still_needed": elect_still,
        "elective_shortfall": elective_short,
        "electives_due": final_year <= ceiling,
        "repeat_courses_used": repeats_used,
        "clash_flags": clash_flags,
        "approvals": approvals,
        "max_year": max_year, "max_sem": max_sem,
    }


def _clash_when(hits: List[Dict[str, Any]]) -> str:
    """'Wednesday 10:00 to 12:00' from the clashing one-hour periods of check_timetable_clashes."""
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    by_day: Dict[str, List[int]] = {}
    for h in hits:
        try:
            hr = int(str(h["time"]).split(":")[0])
        except Exception:
            continue
        by_day.setdefault(str(h["day"]), []).append(hr)
    parts = []
    for d in sorted(by_day, key=lambda x: days.index(x) if x in days else 9):
        hrs = sorted(set(by_day[d]))
        start = prev = hrs[0]
        for hr in hrs[1:] + [None]:
            if hr is not None and hr == prev + 1:
                prev = hr
                continue
            parts.append(f"{d} {start:02d}:00 to {prev + 1:02d}:00")
            if hr is not None:
                start = prev = hr
    return _join_and(parts) if parts else "the 2027 timetable"


def _clash_sentences(plan: Dict[str, Any]) -> List[str]:
    """What the plan needs the convener to approve: a lecture clash (allow_named_clash, finish_one),
    and for a last course planned in the year (finish_one) a heavier semester or year than the
    guideline, or the project alongside more than 32 credits or a first to third year core course."""
    out = []
    for c in plan.get("clash_flags") or []:
        if not c.get("with"):
            continue
        pair = (f"{c['course']} and {c['with'][0]} have a lecture clash" if len(c["with"]) == 1
                else f"{c['course']} has a lecture clash with {_join_and(c['with'])}")
        out.append(f"{pair} on the 2027 timetable ({c['when']}), so you need the programme convener's approval "
                   "to take them together.")
    for f in plan.get("approvals") or []:
        if f["kind"] == "sem_cap":
            out.append(f"Semester {f['sem']} then has {f['credits']:.0f} credits, more than the Department's guideline of "
                       f"{f['cap']} a semester, so you need the programme convener's approval.")
        elif f["kind"] == "year_cap":
            out.append(f"The year then has {f['credits']:.0f} credits, more than the Department's guideline of {f['cap']}, "
                       "so you need the programme convener's approval.")
        elif f["kind"] == "fyp_core":
            out.append(f"Taking EEE4022S in Semester 2 alongside {_join_and(f['with'])} needs the programme convener's approval.")
        elif f["kind"] == "fyp_load":
            out.append(f"Taking EEE4022S with {f['other']:.0f} other credits in Semester 2, more than the 32 usually allowed "
                       "alongside the project, needs the programme convener's approval.")
    return out


def _sem_sentence(label: str, codes: List[str], credits: float) -> str:
    return f"{label}: {_course_list(codes)}, {credits:.0f} credits in all." if len(codes) > 1 else (
        f"{label}: {_course_list(codes)}." if codes else "")


_DJ_BASE = {v: k for k, v in DJPP_CODE_MAP.items()}
_LEAVE_BASE = {v: k for k, v in LEAV_CODE_MAP.items()}


def _base_code(code: str) -> Tuple[str, bool, bool]:
    """Plain academic code behind a combined ODR code: (base, on_leave, disciplinary_hold).
    LRNN -> RENN (leave), DJPR -> RENN (DJPP hold), from FECCheck's own code maps."""
    code = (code or "").strip().upper()
    if code in _LEAVE_BASE:
        return _LEAVE_BASE[code], True, False
    if code in _DJ_BASE:
        return _DJ_BASE[code], False, True
    return code, False, False


def _returning_threshold(basis: Dict[str, Any]) -> int:
    """FB8.10(c) credits for a returning student (2026 EBE Handbook)."""
    if basis.get("aspect"):
        return 96 if float(basis["rcurcr"]) >= 576 else 92
    return 116 if float(basis["rcurcr"]) >= 576 else 112


def _sem_phrase(plan: Dict[str, Any]) -> str:
    """'A (x credits) and B (y credits) in Semester 1, and C (z credits) in Semester 2'."""
    parts = []
    for key, label in (("S1", "Semester 1"), ("S2", "Semester 2")):
        codes = list(plan.get(key) or [])
        if codes:
            parts.append(f"{_course_list(codes)} in {label}")
    return ", and ".join(parts)


def _join_and(codes: List[str]) -> str:
    codes = list(codes)
    return codes[0] if len(codes) == 1 else ", ".join(codes[:-1]) + " and " + codes[-1]


def _elective_short_sentences(plan: Dict[str, Any], nyear: int) -> List[str]:
    """Elective rules the one-year plan could not meet, for a student whose electives are due
    (final curriculum year): the named choice (Mechatronics: at least two of EEE4117F, EEE4118F
    and EEE4119F) and the elective credit total (48 credits)."""
    if not plan.get("electives_due"):
        return []
    out = []
    for e in plan.get("elective_shortfall") or []:
        if e["kind"] == "choice":
            k, opts = int(e["needed"]), list(e["of"])
            sent = (f"You also still need {_NUM_WORDS.get(k, k)} more of {_join_and(opts)}, because at least "
                    f"{_NUM_WORDS.get(int(e['n_req']), e['n_req'])} of these {_NUM_WORDS.get(len(opts), len(opts))} are required for your degree.")
            by_reason: Dict[str, List[str]] = {}
            for o, r in (e.get("reasons") or {}).items():
                if r and not r.startswith("a later year"):
                    by_reason.setdefault(r, []).append(o)
            if by_reason:
                sent += f" In {nyear}, " + "; ".join(
                    f"{_join_and(cs)} cannot be planned ({r})" for r, cs in by_reason.items()) + "."
            out.append(sent)
        elif e.get("of"):
            out.append(f"You also still need {e['credits']:.0f} more elective credits from {_join_and(e['of'])}, "
                       f"because at least {e['cr_req']:.0f} elective credits are required for your degree.")
    return out


_VAC_WORK = ("EEE1000X", "EEE3000X")


def _unplanned_outstanding(basis: Dict[str, Any]) -> Tuple[List[str], bool]:
    """Requirements the one-year plan never schedules but the degree needs: vacation work
    (EEE1000X, EEE3000X) and complementary studies (COMPSTUD), from FECCheck's missing list."""
    cm = {str(c).strip().upper() for c in basis.get("cmissing") or []}
    return [c for c in _VAC_WORK if c in cm], "COMPSTUD" in cm


# The year whose core list carries each piece of vacation work (2026 EBE Handbook programme
# tables, all three EEE programmes): EEE1000X in the first year (ASPECT: second), EEE3000X in
# the third year (ASPECT: fourth). The course outlines put EEE1000X in the long vacation after
# the first year of registration and EEE3000X at the end of the third year.
_VAC_DUE_YEAR = {"EEE1000X": (1, 2), "EEE3000X": (3, 4)}


def _vac_due(basis: Dict[str, Any], vac: List[str]) -> List[str]:
    """Vacation work not yet done that is due by now: the student has reached the curriculum
    year whose core list carries it (Robyn, 10 Dec 2026: the FEC texts must tell students to
    complete their vacation work, not only in the final year)."""
    prog = str(basis.get("program") or "").strip().upper()
    aspect = prog[2] == "8" if len(prog) > 2 else bool(basis.get("aspect"))
    reached = basis.get("year_reached")
    if reached is None:  # older saved results: years registered in EEE instead
        reached = int(basis.get("eedur") or 0)
    return [c for c in vac if int(reached) >= _VAC_DUE_YEAR.get(c, (1, 2))[1 if aspect else 0]]


def _vac_phrase(vac: List[str]) -> str:
    return f"your vacation work ({' and '.join(vac)})"


def _extras_clause(vac: List[str], comp: bool) -> str:
    """'pass an approved complementary studies course (COMPSTUD) and complete your vacation work (EEE3000X)'."""
    parts = []
    if comp:
        parts.append("pass an approved complementary studies course (COMPSTUD)")
    if vac:
        parts.append(f"complete {_vac_phrase(vac)}")
    return " and ".join(parts)


def _concession_facts(basis: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    """Shared working for the concession texts (FECR, FECC, RACC and their L and DJ forms)."""
    base, on_leave, _dj = _base_code(code)
    if base not in ("FECR", "FECC", "RACC"):
        return None
    nyear = int(basis["cyear"]) + 1
    need = _need_credits(basis)[0]
    thr = _returning_threshold(basis)
    plan = basis.get("plan_next_year") or {}
    vac, comp = _unplanned_outstanding(basis)
    comp_cr = float(COURSE_CREDITS.get("COMPSTUD", 18)) if comp else 0.0
    if need < 0.5 and not (plan.get("S1") or plan.get("S2")) and not vac:
        return None  # nothing outstanding on FECCheck's count: no condition to draft
    gy, gs = guide_limits(bool(basis.get("aspect")))
    s1, s2 = list(plan.get("S1") or []), list(plan.get("S2") or [])
    planned = float(plan.get("credits") or 0)
    has_plan = bool(s1 or s2)
    # Final year: the plan, with complementary studies and vacation work, completes the degree.
    complete = has_plan and planned + comp_cr >= need - 0.5 and not plan.get("deferred") and not plan.get("electives_still_needed")
    extras_only = not has_plan and bool(vac or comp) and need <= comp_cr + 0.5
    # Robyn, 10 Dec 2026: Yunus's general wording whenever more credits are left than the year's
    # target (FB8.10(c): 112 or 116, ASPECT 92 or 96), whatever the code or the plan; the courses
    # are named by semester only when the credits left are at or below the target.
    over = need > thr + 0.5
    specific = (has_plan and not over) or extras_only
    target = planned if specific else float(min(thr, need)) if not has_plan else float(thr)
    # Robyn, 10 Dec 2026: a final-year student's list must include vacation work not yet passed
    # (and, on the same footing, complementary studies).
    final_year = complete or extras_only
    # Otherwise vacation work is named once it is due (Robyn, 10 Dec 2026), as a reminder that
    # is not part of the condition; complementary studies stay with the final-year list.
    # The credit shortfall is already net of the named courses still owed, so the two add up
    elect_short_cr = (sum(16.0 * float(e.get("needed") or 0) for e in plan.get("elective_shortfall") or [] if e["kind"] == "choice")
                      + sum(float(e.get("credits") or 0) for e in plan.get("elective_shortfall") or [] if e["kind"] == "credits"))
    return {"comp_cr": comp_cr, "elect_short_cr": elect_short_cr,
            "base": base, "on_leave": on_leave, "nyear": nyear, "need": need, "thr": thr, "plan": plan,
            "s1": s1, "s2": s2, "planned": planned, "has_plan": has_plan, "complete": complete,
            "specific": specific, "over": over, "target": target, "extras_only": extras_only, "final_year": final_year,
            "vac": vac if final_year else _vac_due(basis, vac), "comp": comp if final_year else False,
            "When": f"In {nyear}" if not on_leave else "In the year you return",
            "when": f"in {nyear}" if not on_leave else "in the year you return",
            "max_year": gy, "max_sem": gs}


def concession_condition(basis: Dict[str, Any], code: str) -> str:
    """The condition itself, for the progression form, in the Department's wording (Yunus
    Abdul Gaffar's FECR text, adopted by Robyn on 10 Dec 2026): "In 2027, pass at least 116
    credits from courses that count towards your degree. Register for no more than 128 credits
    for the year and no more than 64 credits in either semester. Register for outstanding
    courses from the lowest curriculum year first." ASPECT: 96 (or 92), 120 and 60.
    A student with fewer credits or courses left gets the courses by name instead."""
    f = _concession_facts(basis, code)
    if not f:
        return ""
    n = len(f["s1"] + f["s2"])
    vac, comp = f["vac"], f["comp"]
    extras = _extras_clause(vac, comp)
    if f["extras_only"]:
        # No "the last requirement for your degree" (Robyn, 10 Dec 2026)
        return f"{f['When']}, {extras}."
    if not f["has_plan"] and not f["over"]:
        core = [c for c in _need_credits(basis)[1] if c not in ("EEE1000X", "EEE3000X", "COMPSTUD")]
        return (f"{f['When']}, pass the remaining {f['need']:.0f} credits you need for your degree"
                + (f", including {_course_list(core)}." if core else ".")
                + (f" Also {extras}." if extras else ""))
    if f["specific"]:
        clash = _clash_sentences(f["plan"])
        # No "the last course(s) you need for your degree" (Robyn, 10 Dec 2026)
        if f["complete"] and extras:
            return " ".join([f"{f['When']}, pass {_sem_phrase(f['plan'])}. Also {extras}."] + clash)
        if f["complete"]:
            return " ".join([f"{f['When']}, pass {_sem_phrase(f['plan'])}."] + clash)
        return " ".join([f"{f['When']}, pass {_sem_phrase(f['plan'])}"
                         f" ({f['planned']:.0f} credits{'' if n == 1 else ' in all'})."]
                        + ([f"Also {extras}."] if extras else [])
                        + _elective_short_sentences(f["plan"], f["nyear"]) + clash)
    return (f"{f['When']}, pass at least {f['target']:.0f} credits from courses that count towards your degree. "
            f"Register for no more than {f['max_year']} credits for the year and no more than {f['max_sem']} credits in either semester. "
            "Register for outstanding courses from the lowest curriculum year first."
            + (f" To graduate, you must also {extras}." if extras and f["final_year"]
               else f" Also {extras}." if extras else ""))


def concession_instruction(basis: Dict[str, Any], code: str) -> str:
    """Draft letter-style text for an FECR, LECR, DJCR, FECC or RACC decision: the condition in
    the Department's wording (concession_condition), then a one-year plan by semester, what
    failing would mean and a request to confirm registration."""
    f = _concession_facts(basis, code)
    if not f:
        return ""
    base, nyear, plan = f["base"], f["nyear"], f["plan"]
    s1, s2, planned, target = f["s1"], f["s2"], f["planned"], f["target"]
    n = len(s1 + s2)
    lines = ["DRAFT for the programme convener to check before sending."]
    if base == "RACC":
        lines.append(f"The Readmission Appeal Committee has granted you a concession to continue in your programme ({code})"
                     + (", to take effect when you return from leave." if f["on_leave"] else f" in {nyear}.")
                     + " These are the conditions.")
    elif f["on_leave"] and base == "FECR":
        lines.append(f"When you return from leave, you may continue on conditions set by the FEC ({code}).")
    elif base == "FECC":
        lines.append(f"The FEC has granted you a concession ({code}) to "
                     + (f"complete your degree {f['when']}." if f["complete"] else f"continue {f['when']}."))
    else:
        lines.append(f"You may continue in {nyear} on conditions set by the FEC ({code}).")
    lines.append(concession_condition(basis, code))

    if not f["has_plan"]:
        if f["extras_only"]:
            lines.append("Please see me so that we can agree how you will complete this.")
        else:
            lines.append(f"You still need {f['need']:.0f} credits for your degree. Please see me before you register so that we can agree your courses.")
        lines.append(f"If you do not meet the conditions {f['when']}, the FEC can decide that you are not eligible to continue (RENN) and would need to appeal to the Readmission Appeal Committee.")
        return " ".join(l for l in lines if l)

    if not f["specific"]:
        lines.append("Register for these courses:" if planned <= target + 0.5 else "We suggest these courses:")
        if s1:
            lines.append(_sem_sentence("Semester 1", s1, float(plan.get("s1_credits") or 0)))
        if s2:
            lines.append(_sem_sentence("Semester 2", s2, float(plan.get("s2_credits") or 0)))
        if planned < target - 0.5:
            # More credits left than the target, but fewer can be planned: say so for the convener
            lines.append(f"That is {planned:.0f} credits, {target - planned:.0f} fewer than the {target:.0f} the condition asks for, "
                         f"because no more of your outstanding courses can be planned for {nyear} (prerequisites, the timetable "
                         f"and the Department's limits). Please see me before you register so that we can agree how to reach {target:.0f}.")
        elif planned <= target + 0.5:
            lines.append(f"That is {planned:.0f} credits, so you need to pass {'it' if n == 1 else 'all of them'}.")
        else:
            lines.append(f"That is {planned:.0f} credits, so you can fail at most {planned - target:.0f} credits and still meet the condition.")
        # Only when the electives are all that would be left after this year (final-year students)
        if planned + f["comp_cr"] + f["elect_short_cr"] >= f["need"] - 0.5:
            lines.extend(_elective_short_sentences(plan, nyear))
        lines.extend(_clash_sentences(plan))
    elif not f["complete"]:
        lines.append("These are the outstanding courses you can register for, lowest curriculum year first.")
    for d in plan.get("deferred") or []:
        if d["course"] == "EEE4022S" and "concession" in d["reason"]:
            lines.append(f"EEE4022S is not in this plan because {d['reason']}. Speak to me if you want to ask for that concession.")
    for r in plan.get("repeat_courses_used") or []:
        lines.append(f"{r} is a repeat course that runs in the other semester. Check its lecture times when the {nyear} timetable is final.")
    if f["specific"]:
        if f["final_year"] and (f["vac"] or f["comp"]):
            lines.append("If you do not complete all of these, the FEC can decide that you are not eligible to continue (RENN) and would need to appeal to the Readmission Appeal Committee.")
        else:
            lines.append(f"If you do not pass {'it' if n == 1 else 'them'}, the FEC can decide that you are not eligible to continue (RENN) and would need to appeal to the Readmission Appeal Committee.")
    else:
        lines.append(f"If you pass fewer than {target:.0f} credits {f['when']}, the FEC can decide that you are not eligible to continue (RENN) and would need to appeal to the Readmission Appeal Committee.")
    lines.append("Please confirm your registration with me before you register.")
    return " ".join(l for l in lines if l)


_PC_WORDS = {
    "CONT": "continue in good standing (CONT)",
    "FECR": "continue only on conditions set by the FEC (FECR)",
    "QUAL": "qualify for your degree (QUAL)",
    "RENN": "not be eligible to continue (RENN), if the FEC so decides",
}


def _guide_phrase(basis: Dict[str, Any]) -> str:
    gy, gs = guide_limits(bool(basis.get("aspect")))
    return (f"no more than {gy} credits for the year and {gs} in either semester, "
            "outstanding courses from the lowest curriculum year first")


def _plan_sentences(plan: Dict[str, Any]) -> List[str]:
    out = []
    if plan.get("S1"):
        out.append(_sem_sentence("Semester 1", list(plan["S1"]), float(plan.get("s1_credits") or 0)))
    if plan.get("S2"):
        out.append(_sem_sentence("Semester 2", list(plan["S2"]), float(plan.get("s2_credits") or 0)))
    return out + _clash_sentences(plan)


def recommendation_text(basis: Dict[str, Any], code: str) -> str:
    """Draft recommendation to the student for SUPP/FECP (and their leave forms LSUP/LECP)
    and for RENN/LRNN. Sources: 2026 EBE Handbook FB7.1 (supplementary examinations),
    FB8.6(a) (supplementary and deferred results count), FB8.7 (appeal, readmission after
    at least a year); Department guideline (Yunus Abdul Gaffar) for the plan. A draft only."""
    code = (code or "").strip().upper()
    base, leave, dj = _base_code(code)
    if base == "RACC":
        return concession_instruction(basis, code)
    if base not in ("SUPP", "FECP", "RENN"):
        return ""
    cyear = basis["cyear"]
    nyear = cyear + 1
    ccrp = float(basis.get("ccrp") or 0)
    lines = ["DRAFT for the programme convener to check before sending."]

    if base in ("SUPP", "FECP"):
        supps = basis.get("supps") or [{"course": c, "credits": 0, "kind": "supplementary"} for c in basis.get("suppdes") or []]
        sup = [x["course"] for x in supps if x["kind"] == "supplementary"]
        de = [x["course"] for x in supps if x["kind"] == "deferred"]
        parts = []
        if sup:
            parts.append(f"a supplementary examination in {_course_list(sup)}" if len(sup) == 1 else f"supplementary examinations in {_course_list(sup)}")
        if de:
            parts.append(f"a deferred examination in {_course_list(de)}" if len(de) == 1 else f"deferred examinations in {_course_list(de)}")
        lines.append(f"You have been granted {' and '.join(parts)}. Their results count towards this year's credits and decide whether you may continue.")
        tot = sum(float(x.get("credits") or 0) for x in supps)
        thr = basis.get("thr_now")
        after = basis.get("pc_if_supps_passed", "")
        fail = basis.get("pc_if_supps_failed", "")
        if thr:
            short = max(0.0, thr - ccrp)
            aim = "avoid exclusion" if fail == "RENN" else "continue in good standing"
            if fail == "RENN" and after == "CONT":
                aim = "avoid exclusion and continue in good standing"
            if leave:
                lines.append(f"Because you were on leave of absence for part of the year, the requirement is half the usual credits: {thr:.0f}.")
            lines.append(f"You have passed {ccrp:.0f} credits this year. To {aim} you need {thr:.0f}, so you must pass at least {short:.0f} more credits"
                         + (f" from these examinations, which carry {tot:.0f} credits in all." if tot else " from these examinations."))
            if tot and short > tot - 0.5:
                lines.append(f"That means you need to pass {'it' if len(supps) == 1 else 'all of them'}.")
        lines.append(f"If you pass {'it' if len(supps) == 1 else 'all of them'}, you will {_PC_WORDS.get(after, after)}." if after else "")
        if fail == "RENN":
            lines.append("If you do not reach that total, the FEC can decide that you are not eligible to continue (RENN). Because these results decide whether you may continue, "
                         "you must also lodge a readmission appeal now, in case you do not pass: appeal to a Faculty Readmission Appeal Committee (RAC), using the RAC Service Request in PeopleSoft Self Service, by that faculty's deadline. Late appeals are not accepted, and the RAC's decision is final.")
        elif fail:
            lines.append(f"If you do not reach that total, you will {_PC_WORDS.get(fail, fail)}, and I will send you the conditions.")
        if after == "FECR" or fail == "FECR":
            pl = _plan_sentences(basis.get("plan_next_year") or {})
            if pl:
                lines.append(f"On conditions, a {nyear} plan that follows the Department's guideline ({_guide_phrase(basis)}) would be:")
                lines.extend(pl)
                for r in (basis.get("plan_next_year") or {}).get("repeat_courses_used") or []:
                    lines.append(f"{r} is a repeat course that runs in the other semester. Check its lecture times when the {nyear} timetable is final.")
        lines.append("Please make sure you know the examination dates and venues, and tell me at once if you cannot write.")
        return " ".join(l for l in lines if l)

    # RENN / LRNN
    thr = basis.get("thr_now")
    if leave:
        lines.append(f"You were on leave of absence for part of {cyear}, so you needed only half the usual credits"
                     + (f": {thr:.0f}." if thr else "."))
    if thr:
        lines.append(f"In {cyear} you passed {ccrp:.0f} credits from courses that count towards your degree, and the minimum needed to avoid exclusion was {thr:.0f}.")
    lines.append(f"This means you are not eligible to continue in {nyear} ({code}).")
    lines.append("You may appeal to a Faculty Readmission Appeal Committee (RAC), using the RAC Service Request in PeopleSoft Self Service, by that faculty's deadline. Late appeals are not accepted, and the RAC's decision is final. The RAC considers events beyond your control, the evidence for them, and evidence that the difficulties have been resolved or planned for.")
    lines.append("If you do not appeal, or the appeal is unsuccessful, you may apply for readmission after an interval of at least one year, with evidence of academic rehabilitation or significantly improved motivation (FB8.7).")
    need = _need_credits(basis)[0]
    _vac, _comp = _unplanned_outstanding(basis)
    lines.append(f"You still need {need:.0f} credits for your degree"
                 + (f", and {_vac_phrase(_vac)}." if _vac else "."))
    plan = basis.get("plan_next_year") or {}
    pl = _plan_sentences(plan)
    if pl:
        lines.append(f"If you are readmitted, a one-year plan that follows the Department's guideline ({_guide_phrase(basis)}) would be:")
        lines.extend(pl)
        planned = float(plan.get("credits") or 0)
        lines.append(f"That is {planned:.0f} credits. The conditions of any readmission are set by the RAC or the FEC, not by this plan.")
        for r in plan.get("repeat_courses_used") or []:
            lines.append(f"{r} is a repeat course that runs in the other semester. Check its lecture times when the {nyear} timetable is final.")
    lines.append("Please contact me to discuss an appeal or your options.")
    return " ".join(l for l in lines if l)


def progression_form_fields(basis: Dict[str, Any], code: str) -> Dict[str, str]:
    """The seven progression form fields for one student under the given code
    (the convener's decision if made, else FECCheck's). Concession text is a draft."""
    code = (code or basis.get("engine_pc") or "").strip().upper()
    out = {h: "" for h in PROGRESSION_FORM_HEADERS}
    if not basis:
        return out
    if code in FORM_QUAL_CODES:
        hons = basis.get("hons_now") or basis.get("hons_after_supps") or basis.get("hons_if_all_passed") or ""
    else:
        hons = ""
    out["HONS Y/N"] = "Y" if hons == "HONS" else "N"
    out["FCH Y/N"] = "Y" if hons == "FCH" else "N"
    # FB9 (2026 EBE Handbook): BSc(Eng) is awarded with honours or first class honours (FB9.2).
    # Distinction is a rule only for BAS (FB9.1) and BSc(ConstStudies)/BSc(PropStudies) (FB9.3).
    out["Distinction Y/N"] = "N"
    out["Finalist Yes/No"] = "Yes" if basis.get("finalist_if_all_passed") else "No"

    if _base_code(code)[0] != "RACC":
        out["FECC or FECR concession text"] = concession_condition(basis, code)
        out["Concession text with a one-year plan (draft)"] = concession_instruction(basis, code)
    out["SUPP, RENN or LRNN recommendation text"] = recommendation_text(basis, code)

    if code in FORM_RENN_RISK_CODES:
        prefix = "" if code == "RENN" else f"If RENN follows ({code}): "
        out["N+1 information when the RENN decision is made"] = prefix + _limit_text(basis, 1)
        out["N+2 information when the RENN decision is made"] = prefix + _limit_text(basis, 2)
    return out


def progression_form_fields_json(basis_json: str, code: str) -> str:
    """Browser entry point: form fields for one student as JSON."""
    try:
        basis = json.loads(basis_json) if basis_json else {}
    except Exception:
        basis = {}
    return json.dumps(progression_form_fields(basis, code))


def generate_progression_form_base64(payload_json: str) -> str:
    """One row per student with the Faculty progression form's own headings (Robyn, 10 Dec 2026),
    as .xlsx (base64). Same layout as the ID-list export, in the order of the rows given.
    payload: {"lens_key": ..., "rows": [{campusId, emplId, seq, name, program, decision, triage}]}"""
    payload = json.loads(payload_json)
    payload["ids"] = [str(r.get("campusId", "")).strip().upper() for r in payload.get("rows", []) if r.get("campusId")]
    payload["notes"] = PROGRESSION_FORM_NOTES
    return generate_faculty_form_base64(json.dumps(payload))


PROGRESSION_FORM_NOTES = [
        "Progression form fields, worked out from FECCheck in your browser. Check every row before it goes on the form.",
        "Code used: your decision on the FEC page if you made one, otherwise FECCheck's code for the active FEC stage.",
        "HONS and FCH: from FECCheck's honours test (FB9.2: minimum time; credit-weighted average 65 and EEE4022 60 or more for HONS, 75 and 75 for FCH). Filled only for qualifying codes (QUAL, QUAS, LQUA, POTA, POTS).",
        "Distinction: the 2026 EBE Handbook awards BSc(Eng) with honours or first class honours (FB9.2). Distinction is a rule only for BAS (FB9.1) and BSc(ConstStudies)/BSc(PropStudies) (FB9.3), so this is N for every EEE student.",
        "FECC or FECR concession text: the condition in the Department's wording (Yunus Abdul Gaffar's FECR text, adopted 10 Dec 2026): pass at least the returning-student credits (FB8.10(c): 116, or 112 on the 560-credit curriculum; ASPECT 96 or 92), no more than 128 credits a year and 64 in either semester (ASPECT 120 and 60), outstanding courses from the lowest curriculum year first. A student with no more credits left than that target gets the courses by name and semester instead; a student with more left always gets the general wording (Robyn, 10 Dec 2026), and where the one-year plan cannot reach the target the Working sheet's plan text says so. Vacation work not yet done is named once it is due (EEE1000X from the first year, EEE3000X from the third; ASPECT the second and fourth, as the 2026 Handbook's core lists place them), and for a student in their final year complementary studies (COMPSTUD) too, because the plan never schedules them. The same condition with a one-year plan by semester, what failing would mean and the request to confirm registration is in the Working sheet. Drafts for FECR, LECR, DJCR, FECC, LFCC and DJPF rows only, not decisions.",
        "Code meanings follow UCT's Glossary of Higher Education Planning Terms (Academic Standing Codes): RENN academically not eligible to continue, SUPP continue if supp/DE exams passed and must appeal in case they are failed, RACC concession (RAC) to continue in the same faculty and programme. The L and DJ combined codes are not defined there; FECCheck maps them to the plain codes.",
        "SUPP, RENN or LRNN recommendation text: a DRAFT for the supplementary codes SUPP, FECP, LSUP, LECP, DJPS and DJPB, the exclusion codes RENN, LRNN and DJPR, and the RAC concession codes RACC and LRCC (with the one-year plan as the conditions). DJPN and RUSR are left blank because their meaning is not defined in FECCheck. For supplementary and deferred examinations it names them, the credits still needed (from FECCheck's threshold) and what follows from passing or not (FB7.1, FB8.6(a)). For RENN and LRNN it states the shortfall, the right to appeal and readmission after at least a year (FB8.7), and a one-year plan in the Department's guideline style if readmitted. Appeal dates and procedure are not in the Handbook, so add them yourself.",
        "Finalist: Yes if the student would have qualified had they passed every course registered this year (FECCheck's pass-all scenario). The last column shows the CRS's own Finalist flag for comparison.",
        "N+1 and N+2: filled for RENN and for codes that could still end in RENN, in the Department's wording (Yunus Abdul Gaffar's examples): Yes or No on current results, the year of first registration, years registered, credits counted and remaining (including a missing core course), and the projection at up to 128 credits a year (120 for ASPECT). Years are counted as FECCheck counts them. FECCheck shows N+1 and N+2 but never changes a code because of them.",
]


# ---------------------------------------------------------------------------
# Progression form for a list of students (local addition, 10 Dec 2026).
# The convener uploads a list of campus IDs or employee IDs; the sheet has the
# Faculty form's own headings, in this order, one row per listed student.
# ---------------------------------------------------------------------------
FACULTY_FORM_HEADERS = [
    "Progression Code", "Seq #", "Campus ID", "Empl ID", "Name", "Prgrm",
    "HONS Y/N", "FCH Y/N", "Distinction Y/N", "FECC or FECR concession text ",
    "Finalist Yes//No ", "N+1 information when the RENN decision is made \n",
    "N+2 information when the RENN decision is made \n",
]
_FORM_FIELD_FOR = {
    "HONS Y/N": "HONS Y/N", "FCH Y/N": "FCH Y/N", "Distinction Y/N": "Distinction Y/N",
    "FECC or FECR concession text ": "FECC or FECR concession text",
    "Finalist Yes//No ": "Finalist Yes/No",
    "N+1 information when the RENN decision is made \n": "N+1 information when the RENN decision is made",
    "N+2 information when the RENN decision is made \n": "N+2 information when the RENN decision is made",
}
_ID_TOKEN = re.compile(r"\b([A-Za-z]{6}[0-9]{3}|[0-9]{7,10})\b")


def read_id_list(text: str) -> List[str]:
    """Campus IDs (ABCDEF001) and employee IDs (7 to 10 digits) in the order given, no repeats."""
    out: List[str] = []
    for tok in _ID_TOKEN.findall(text or ""):
        t = tok.upper()
        if t not in out:
            out.append(t)
    return out


def read_id_list_xlsx_base64(b64: str) -> str:
    """Every cell of an uploaded .xlsx/.xlsm, joined, for read_id_list (runs in the browser)."""
    import base64
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(b64)), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for v in row:
                if v is None:
                    continue
                if isinstance(v, float) and v.is_integer():
                    v = int(v)
                parts.append(str(v))
    return json.dumps(read_id_list(" ".join(parts)))


def generate_faculty_form_base64(payload_json: str) -> str:
    """payload: {"lens_key", "ids": [...], "rows": [{campusId, emplId, seq, name, program,
    decision, confirmed, triage}]}. One row per listed ID, in the list's order."""
    import base64
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as ox_col_letter

    payload = json.loads(payload_json)
    lens_key = payload.get("lens_key", "eoy_exam")
    by_id: Dict[str, Dict[str, Any]] = {}
    for r in payload.get("rows", []):
        for k in (r.get("campusId"), r.get("emplId")):
            if k:
                by_id[str(k).strip().upper()] = r
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Progression_Form"
    ws.append(FACULTY_FORM_HEADERS)
    fill = PatternFill("solid", fgColor="003B5C")
    for i, _ in enumerate(FACULTY_FORM_HEADERS, start=1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color="FFFFFF", name="Montserrat", size=10)
        c.fill = fill
        c.alignment = Alignment(wrap_text=True, vertical="top")
    not_found = []
    working_rows = []
    for ident in payload.get("ids", []):
        key = str(ident).strip().upper()
        r = by_id.get(key)
        if not r:
            not_found.append(key)
            is_campus = bool(re.match(r"^[A-Z]{6}[0-9]{3}$", key))
            ws.append(["NOT IN CRS", "", key if is_campus else "", "" if is_campus else key, "", ""]
                      + [""] * (len(FACULTY_FORM_HEADERS) - 6))
            continue
        tri = r.get("triage") or {}
        basis = tri.get("form_basis") or {}
        lens_pc = ((tri.get("lenses") or {}).get(lens_key) or {}).get("pc") or tri.get("pc") or ""
        decision = (r.get("decision") or "").strip().upper()
        code = decision or lens_pc
        fields = progression_form_fields(basis, code) if basis else {}
        seq = r.get("seq")
        src = "Convener decision" if decision else (("FECCheck, confirmed by convener" if r.get("confirmed") else "FECCheck") if basis else "Not processed")
        working_rows.append((r.get("campusId", ""), r.get("name", ""), code, src, lens_pc,
                             fields.get("Concession text with a one-year plan (draft)", ""),
                             fields.get("SUPP, RENN or LRNN recommendation text", ""),
                             ("Yes" if basis.get("crs_finalist") else "No") if basis else ""))
        ws.append([code, int(seq) if isinstance(seq, (int, float)) and seq == seq else (seq or ""),
                   r.get("campusId", ""), r.get("emplId", ""), r.get("name", ""), r.get("program", "")]
                  + [fields.get(_FORM_FIELD_FOR[h], "") for h in FACULTY_FORM_HEADERS[6:]])
    widths = [11, 7, 12, 11, 26, 8, 8, 8, 10, 60, 9, 60, 60]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ox_col_letter(i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.font = Font(name="Montserrat", size=10)
    ws.freeze_panes = "F2"
    work = wb.create_sheet("Working")
    wh = ["Campus ID", "Name", "Code used", "Code source", "FECCheck code",
          "Concession text with a one-year plan (draft)",
          "SUPP, RENN or LRNN recommendation text", "CRS Finalist flag"]
    work.append(wh)
    for i, _ in enumerate(wh, start=1):
        c = work.cell(row=1, column=i)
        c.font = Font(bold=True, color="FFFFFF", name="Montserrat", size=10)
        c.fill = fill
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for (cid, nm, code, src, lpc, full, rec, crsfin) in working_rows:
        work.append([cid, nm, code, src, lpc, full, rec, crsfin])
    for i, w in enumerate([12, 26, 9, 18, 10, 70, 70, 9], start=1):
        work.column_dimensions[ox_col_letter(i)].width = w
    for row in work.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.font = Font(name="Montserrat", size=10)
    work.freeze_panes = "C2"
    notes = wb.create_sheet("Notes")
    for line in [
        "DRAFT. One row per student, in the order of your list (or of the FEC page for the full export). Check every row before it goes on the form.",
        "Progression Code: your decision on the FEC page where you made one, otherwise FECCheck's code for the active FEC stage.",
        "Seq #: the sequence number from the CRS. Concession and N+1/N+2 texts are drafts, as in the full progression form export.",
        f"Not found in the CRS (or not an active EEE student): {', '.join(not_found) if not_found else 'none'}.",
        "Working sheet: the code's source, FECCheck's own code, the concession text with a one-year plan (draft), the SUPP, RENN or LRNN recommendation text (draft) and the CRS's Finalist flag, which are not columns on the Faculty form.",
    ] + list(payload.get("notes") or []):
        notes.append([line])
    notes.column_dimensions["A"].width = 140
    for row in notes.iter_rows():
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
            c.font = Font(name="Montserrat", size=10)
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# Department statistics for the HoD report to the FEC (counts only, no names or numbers).
# Local addition, 9 Dec 2026.
# ---------------------------------------------------------------------------
STATS_PROGRAMMES = ["EB009", "EB809", "EB011", "EB811", "EB022", "EB822"]
STATS_PROG_NAMES = {
    "EB009": "Electrical (4-year)", "EB809": "Electrical (ASPECT)",
    "EB011": "Mechatronics (4-year)", "EB811": "Mechatronics (ASPECT)",
    "EB022": "Electrical and Computer (4-year)", "EB822": "Electrical and Computer (ASPECT)",
}
STATS_CATEGORIES = [
    ("QUAL", "Qualifies (QUAL)"),
    ("CONT", "Good academic standing (CONT)"),
    ("QUAS", "Will qualify subject to a pass in a deferred or supplementary examination (QUAS)"),
    ("SUPP", "Outcome depends on supplementary or deferred results (SUPP)"),
    ("FECP", "Conditional on supplementary or deferred results (FECP)"),
    ("FECR", "Referred to the FEC for review or concession (FECR/FECC)"),
    ("RENN", "Recommended for exclusion, readmission required (RENN)"),
    ("LEAV", "Leave of absence (LEAV and L codes)"),
    ("OTHER", "Other or not yet decided"),
]


def _stats_category(code: str) -> str:
    c = (code or "").strip().upper()
    if c in ("QUAL", "DJPQ", "POTA", "POTS", "LQUA"):
        return "QUAL" if c != "LQUA" else "LEAV"
    if c in ("CONT", "DJPC"):
        return "CONT"
    if c in ("QUAS", "DJQS"):
        return "QUAS"
    if c in ("SUPP", "DJPS"):
        return "SUPP"
    if c in ("FECP", "DJPB"):
        return "FECP"
    if c in ("FECR", "FECC", "FECF", "DJCR", "DJPF", "DJPM", "RACC"):
        return "FECR"
    if c in ("RENN", "DJPR", "DJPN"):
        return "RENN"
    if c in ("LEAV", "LCNT", "LECR", "LRCC", "LRNN", "LSUP", "LECP", "LFCC", "DJPL"):
        return "LEAV"
    return "OTHER"


def _level_of(ayos: str) -> str:
    a_ = (ayos or "").strip().lower()
    for key, lvl in (("first", "1"), ("second", "2"), ("third", "3"), ("fourth", "4"), ("fifth", "5"), ("final", "4")):
        if a_.startswith(key):
            return lvl
    m = re.search(r"\d", a_)
    return m.group(0) if m else "?"


# Chart colours from the Department brand kit (UCT-EEE-department/uct-eee-brand-kit, in its order: UCT blue,
# UCT dark blue, EBE green, UCT grey), plus a light tint of UCT grey for leave of absence or other.
STATS_CHART_COLOURS = ["0098DB", "003C69", "09802D", "72808A", "C3CACF"]
# Standing categories grouped for the charts (five groups, so five colours; the tables keep all nine)
STATS_CHART_GROUPS = [
    ("Qualify or continue (QUAL, CONT)", ("QUAL", "CONT")),
    ("Results pending (QUAS, SUPP, FECP)", ("QUAS", "SUPP", "FECP")),
    ("FEC review or concession (FECR, FECC)", ("FECR",)),
    ("Recommended for exclusion (RENN)", ("RENN",)),
    ("Leave of absence or other", ("LEAV", "OTHER")),
]
STATS_CHART_SHORT = {"QUAL": "Qualify (QUAL)", "CONT": "Continue (CONT)", "QUAS": "Qualify after supps (QUAS)",
                     "SUPP": "Depends on supps (SUPP)", "FECP": "Conditional on supps (FECP)",
                     "FECR": "FEC review or concession (FECR, FECC)", "RENN": "Recommended for exclusion (RENN)",
                     "LEAV": "Leave of absence", "OTHER": "Other or not yet decided"}


# Last year's codes followed in the statistics (Robyn, 10 Dec 2026: of the students coded RACC
# last year, how many are CONT this year). LRCC is RACC with a leave of absence.
STATS_FOLLOW_CODES = ("RACC", "LRCC")


def department_stats(rows: List[Dict[str, Any]], lens_key: str = "eoy_exam", year: Optional[int] = None) -> Dict[str, Any]:
    """Aggregate counts by programme. rows: [{program, decision, triage}] with no identifiers."""
    progs = list(STATS_PROGRAMMES)
    if not year:
        year = max([int(((r.get("triage") or {}).get("form_basis") or {}).get("cyear") or 0) for r in rows] or [0]) or None
    last_year = str(int(year) - 1) if year else ""
    follow: Dict[str, Any] = {"year": int(year) if year else None, "last_year": int(last_year) if last_year else None,
                              "now": {}, "from": {}, "total": {}, "decided": {}, "no_history": 0}
    blank = lambda: {p: 0 for p in progs + ["TOTAL"]}
    out: Dict[str, Any] = {
        "students": blank(), "categories": {k: blank() for k, _ in STATS_CATEGORIES},
        "fch": blank(), "hons": blank(), "cr_registered": blank(), "cr_passed": blank(),
        "passed_all": blank(), "supps_pending": blank(), "aa_candidates": blank(),
        "at_or_past_np1": blank(), "levels": {}, "decided_by_convener": blank(), "not_processed": blank(),
        "cat_by_level": {},
    }

    def add(key: str, prog: str, n: float = 1) -> None:
        d = out[key]
        d[prog] = d.get(prog, 0) + n
        d["TOTAL"] += n

    for r in rows:
        tri = r.get("triage") or {}
        prog = (r.get("program") or tri.get("program") or "").strip().upper()
        if prog not in progs:
            progs.append(prog)
            for k in ("students", "fch", "hons", "cr_registered", "cr_passed", "passed_all", "supps_pending",
                      "aa_candidates", "at_or_past_np1", "decided_by_convener", "not_processed"):
                out[k].setdefault(prog, 0)
            for k, _ in STATS_CATEGORIES:
                out["categories"][k].setdefault(prog, 0)
        add("students", prog)
        basis = tri.get("form_basis") or {}
        if not tri:
            add("not_processed", prog)
            out["categories"]["OTHER"][prog] += 1
            out["categories"]["OTHER"]["TOTAL"] += 1
            continue
        lens_pc = ((tri.get("lenses") or {}).get(lens_key) or {}).get("pc") or tri.get("pc") or ""
        dec = (r.get("decision") or "").strip().upper()
        code = lens_pc if dec in ("", "AGREE") else dec
        if dec:
            add("decided_by_convener", prog)
        cat = _stats_category(code)
        out["categories"][cat][prog] += 1
        out["categories"][cat]["TOTAL"] += 1
        # Students coded RACC (or LRCC) on the CRS for last year: what they are this year
        cby = basis.get("codes_by_year")
        if cby is None:
            follow["no_history"] += 1
        prev = str((cby or {}).get(last_year) or "").strip().upper()
        if prev in STATS_FOLLOW_CODES:
            now = (code or "").strip().upper() or "NO CODE YET"
            for d in (follow["total"], follow["from"].setdefault(prev, {}), follow["now"].setdefault(now, {}))\
                     + ((follow["decided"],) if dec else ()):
                d[prog] = d.get(prog, 0) + 1
                d["TOTAL"] = d.get("TOTAL", 0) + 1
        if cat == "QUAL":
            hons = basis.get("hons_now") or basis.get("hons_after_supps") or tri.get("hons") or ""
            if hons == "FCH":
                add("fch", prog)
            elif hons == "HONS":
                add("hons", prog)
        add("cr_registered", prog, float(basis.get("cr_registered") or 0))
        add("cr_passed", prog, float(tri.get("ccrp") or 0))
        if not tri.get("ccyfailed") and not tri.get("suppdes"):
            add("passed_all", prog)
        if tri.get("suppdes"):
            add("supps_pending", prog)
        if tri.get("aa_course"):
            add("aa_candidates", prog)
        N = 5 if tri.get("aspect") else 4
        if int(tri.get("eedur") or 0) >= N + 1 and float(tri.get("totalcr") or 0) < float(tri.get("rcurcr") or 0):
            add("at_or_past_np1", prog)
        lvl = _level_of(str(tri.get("ayos_crs") or ""))
        out["levels"].setdefault(prog, {})
        out["levels"][prog][lvl] = out["levels"][prog].get(lvl, 0) + 1
        cbl = out["cat_by_level"].setdefault(lvl, {})
        cbl[cat] = cbl.get(cat, 0) + 1
    out["programmes"] = progs
    out["follow"] = follow
    return out


def _np_format(n: Any, d: Any, base: str = "#,##0") -> str:
    """Excel number format that shows a count with its percentage of d, e.g. 12 of 35 as "12 (34%)". The cell keeps
    its plain number; only the display changes (Robyn, 11 Dec 2026: numbers and percentages in every table)."""
    try:
        n_, d_ = float(n or 0), float(d or 0)
    except (TypeError, ValueError):
        return base
    if not n_ or not d_:
        return base
    p_ = 100.0 * n_ / d_
    return f'{base}" ({"<1" if 0 < p_ < 0.5 else int(p_ + 0.5)}%)"'


def _pct_count_format(count: Any) -> str:
    """Excel number format for a cell holding a percentage that shows its count first, e.g. 34.3 as "12 (34%)"."""
    try:
        c_ = int(round(float(count or 0)))
    except (TypeError, ValueError):
        return '0"%"'
    return f'"{c_:,} ("0"%)"'


def _stats_charts(wb: Any, st: Dict[str, Any], progs: List[str], year: Any, header: Any, pct: Any, bold: Any) -> None:
    """Charts sheet (first) and Chart data sheet for the Department statistics workbook (Robyn, 11 Dec 2026:
    "we also need graphs"). Department brand kit: Montserrat, series colours in the kit's order, values
    labelled on the bars, and a caption under each chart instead of a title inside it. Counts only."""
    from openpyxl.chart import BarChart, Reference
    from openpyxl.chart.label import DataLabel, DataLabelList
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.chart.text import RichText
    from openpyxl.drawing.line import LineProperties
    from openpyxl.drawing.text import CharacterProperties, Paragraph, ParagraphProperties, RichTextProperties
    from openpyxl.drawing.text import Font as DFont
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    ink, light = "42454F", STATS_CHART_COLOURS[4]
    yr = str(year or "").strip()
    of_year = f" at the end of {yr}" if yr else ""

    def _txt(size: float = 9, colour: str = ink, b: bool = False) -> Any:
        cp = CharacterProperties(latin=DFont(typeface="Montserrat"), sz=int(size * 100), b=b, solidFill=colour)
        return RichText(bodyPr=RichTextProperties(), p=[Paragraph(pPr=ParagraphProperties(defRPr=cp), endParaRPr=cp)])

    def _bar(horizontal: bool = True, stacked: bool = False, pct_axis: bool = False, legend: bool = True) -> Any:
        ch = BarChart()
        ch.type = "bar" if horizontal else "col"
        if stacked:
            ch.grouping = "stacked"
            ch.overlap = 100
        ch.gapWidth = 60 if stacked else 70
        ch.title = None
        ch.x_axis.delete = False
        ch.y_axis.delete = False
        ch.x_axis.txPr = _txt(9)
        ch.y_axis.txPr = _txt(8)
        ch.x_axis.majorTickMark = "none"
        ch.y_axis.majorTickMark = "none"
        ch.x_axis.spPr = GraphicalProperties(ln=LineProperties(solidFill="BFC5CA", w=9525))
        ch.y_axis.spPr = GraphicalProperties(ln=LineProperties(noFill=True))
        ch.y_axis.majorGridlines.spPr = GraphicalProperties(ln=LineProperties(solidFill="E3E6E8", w=6350))
        if horizontal:
            ch.x_axis.scaling.orientation = "maxMin"   # first row of the table at the top
            ch.y_axis.crosses = "max"                  # value axis along the bottom
        if pct_axis:
            ch.y_axis.scaling.min = 0
            ch.y_axis.scaling.max = 100
            ch.y_axis.majorUnit = 25
            ch.y_axis.number_format = '0"%"'
        else:
            ch.y_axis.number_format = "#,##0"   # not the "12 (34%)" format of the data cells
        if legend:
            ch.legend.position = "b"
            ch.legend.txPr = _txt(9)
        else:
            ch.legend = None
        return ch

    def _style_series(ch: Any, rows_: List[List[Any]], inside: bool, min_label: float = 0) -> None:
        """Brand colour per series and values on the bars. Labels come in the number format of the Chart data
        cells. A segment below min_label (or empty) gets no label, so small stacked segments stay readable."""
        for i, ser in enumerate(ch.series):
            col = STATS_CHART_COLOURS[min(i, len(STATS_CHART_COLOURS) - 1)]
            ser.graphicalProperties = GraphicalProperties(solidFill=col, ln=LineProperties(solidFill="FFFFFF", w=12700))
            dl = DataLabelList()
            dl.showVal = True
            dl.showLegendKey = dl.showCatName = dl.showSerName = dl.showPercent = dl.showBubbleSize = False
            dl.dLblPos = "ctr" if inside else "outEnd"
            dl.txPr = _txt(7.5 if inside else 8, ("FFFFFF" if col != light else ink) if inside else ink, True)
            off = {"showVal": False, "showLegendKey": False, "showCatName": False, "showSerName": False,
                   "showPercent": False, "showBubbleSize": False}
            dl.dLbl = [DataLabel(idx=j, **off) for j, r_ in enumerate(rows_)
                       if r_[i + 1] is None or (inside and float(r_[i + 1]) < max(min_label, 0.5))]
            ser.dLbls = dl

    prog_label = lambda p: "All EEE programmes" if p == "TOTAL" else f"{p} {STATS_PROG_NAMES.get(p, '')}".strip()
    allp = progs + ["TOTAL"]
    cat = st["categories"]

    # Chart data: the tables each chart is drawn from (also the table view of every chart)
    cd = wb.create_sheet("Chart data")
    cd.append(["The tables the charts on the Charts sheet are drawn from. Counts and percentages only, no names or student numbers."])
    cd.column_dimensions["A"].width = 46

    def _table(title: str, head: List[str], rows_: List[List[Any]], fmt: Any = "#,##0") -> tuple:
        """fmt: one number format, or fmt(i, j) for row i and value column j. The chart labels show the cells
        in these formats, so a count reads "12 (34%)" and a percentage "12 (34%)" too."""
        cd.append([])
        cd.append([title])
        cd.cell(row=cd.max_row, column=1).font = bold
        header(cd, head)
        h = cd.max_row
        for i, r_ in enumerate(rows_):
            cd.append(r_)
            for j, c_ in enumerate(cd[cd.max_row][1:len(r_)]):
                c_.number_format = fmt(i, j) if callable(fmt) else fmt
        return h, cd.max_row

    def _ref(h: int, last: int, ncols: int) -> tuple:
        return (Reference(cd, min_col=2, max_col=1 + ncols, min_row=h, max_row=last),
                Reference(cd, min_col=1, min_row=h + 1, max_row=last))

    groups = [g for g, _ in STATS_CHART_GROUPS]

    def _gcount(get) -> List[int]:
        return [sum(get(k) for k in ks) for _, ks in STATS_CHART_GROUPS]

    def _gpct(counts: List[int]) -> List[Any]:
        n = sum(counts)
        return [pct(c_, n) for c_ in counts]

    # Charts sheet, moved to the front
    wc = wb.create_sheet("Charts")
    wb.move_sheet(wc, offset=-(len(wb.sheetnames) - 1))
    wb.active = 0
    wc.append([f"Department statistics in charts{of_year}"])
    wc.cell(row=1, column=1).font = Font(name="Montserrat", size=12, bold=True)
    wc.append(["Each student is counted under your decision on the FEC page where you made one, otherwise under FECCheck's code "
               "for the chosen FEC stage. Labels give the number and the percentage, as 12 (34%). The numbers behind each chart "
               "are on the Chart data sheet. To use a chart in a report, click it, then copy and paste it."])
    wc.row_dimensions[2].height = 44
    wc.column_dimensions["A"].width = 97
    state = {"row": 4, "fig": 0}

    def _place(ch: Any, height_cm: float, caption: str) -> None:
        state["fig"] += 1
        r0 = state["row"]
        if ch is not None:
            ch.width, ch.height = 18, height_cm
            wc.add_chart(ch, f"A{r0}")
            span = int(-(-height_cm // 0.529)) + 1          # rows of 15 pt (0.529 cm) under the chart
            for r_ in range(r0, r0 + span):
                wc.row_dimensions[r_].height = 15
            r0 += span
        text = f"Figure {state['fig']}. {caption}"
        wc.cell(row=r0, column=1, value=text)
        wc.row_dimensions[r0].height = 14 * (-(-len(text) // 85)) + 2
        state["row"] = r0 + 3

    # Figure 1: standing, all EEE programmes, by category
    f1_rows = [[STATS_CHART_SHORT.get(k, k), cat[k].get("TOTAL", 0)] for k, _ in STATS_CATEGORIES]
    n_all = st["students"].get("TOTAL", 0)
    h, last = _table("Figure 1. Standing, all EEE programmes (number of students)", ["Standing", "Students"], f1_rows,
                     lambda i, j: _np_format(f1_rows[i][1], n_all))
    ch = _bar(legend=False)
    data, cats = _ref(h, last, 1)
    ch.add_data(data, titles_from_data=True)
    ch.set_categories(cats)
    _style_series(ch, f1_rows, inside=False)
    _place(ch, 9, f"Standing of the {n_all} EEE undergraduates in the CRS{of_year}: number of students in each category "
                  "and its percentage of all of them.")

    # Figure 2: standing by programme, % of each programme's students (five groups)
    cnt_rows, pct_rows = [], []
    for p in allp:
        cs = _gcount(lambda k, p=p: cat[k].get(p, 0))
        cnt_rows.append([prog_label(p)] + cs)
        pct_rows.append([prog_label(p)] + _gpct(cs))
    _table("Figure 2 counts. Standing by programme (number of students)", ["By programme"] + groups, cnt_rows,
           lambda i, j: _np_format(cnt_rows[i][j + 1], sum(cnt_rows[i][1:])))
    h, last = _table("Figure 2. Standing by programme (% of the programme's students)", ["By programme"] + groups, pct_rows,
                     lambda i, j: _pct_count_format(cnt_rows[i][j + 1]) if cnt_rows[i][j + 1] else '0"%"')
    ch = _bar(horizontal=False, stacked=True, pct_axis=True)   # columns leave room for "12 (34%)" labels
    data, cats = _ref(h, last, len(groups))
    ch.add_data(data, titles_from_data=True)
    ch.set_categories(cats)
    _style_series(ch, pct_rows, inside=True, min_label=5)
    _place(ch, 11, "Standing by programme: number of students and percentage of each programme's students. Segments under 5% "
                   "are not labelled; every figure is on the Chart data sheet.")

    # Figure 3: standing by year of study (CRS academic year), all programmes
    cbl = st.get("cat_by_level") or {}
    lvls = sorted(cbl, key=lambda l_: (not l_.isdigit(), l_))
    lab = lambda l_: f"Year {l_}" if l_.isdigit() else "Year not shown"
    cnt_rows = [[lab(l_)] + _gcount(lambda k, l_=l_: cbl[l_].get(k, 0)) for l_ in lvls]
    pct_rows = [[r_[0]] + _gpct(r_[1:]) for r_ in cnt_rows]
    _table("Figure 3 counts. Standing by year of study, all EEE programmes (number of students)", ["Year of study"] + groups,
           cnt_rows, lambda i, j: _np_format(cnt_rows[i][j + 1], sum(cnt_rows[i][1:])))
    h, last = _table("Figure 3. Standing by year of study, all EEE programmes (% of the students in that year)",
                     ["Year of study"] + groups, pct_rows,
                     lambda i, j: _pct_count_format(cnt_rows[i][j + 1]) if cnt_rows[i][j + 1] else '0"%"')
    if pct_rows:
        ch = _bar(horizontal=False, stacked=True, pct_axis=True)
        data, cats = _ref(h, last, len(groups))
        ch.add_data(data, titles_from_data=True)
        ch.set_categories(cats)
        _style_series(ch, pct_rows, inside=True, min_label=5)
        _place(ch, 10, "Standing by year of study on the CRS, all EEE programmes: number of students and percentage of the "
                       "students in each year. Segments under 5% are not labelled.")
    else:
        _place(None, 0, "Standing by year of study: no year of study was found on the CRS.")

    # Figure 4: headline rates by programme
    good = {p: cat["QUAL"].get(p, 0) + cat["CONT"].get(p, 0) for p in allp}
    rate_rows = [[prog_label(p), pct(good[p], st["students"].get(p, 0)),
                  pct(st["cr_passed"].get(p, 0), st["cr_registered"].get(p, 0))] for p in allp]
    h, last = _table("Figure 4. Headline rates by programme (%)",
                     ["By programme", "Qualify or continue without conditions (% of students)",
                      "Credits passed (% of credits registered)"], rate_rows,
                     lambda i, j: _pct_count_format(good[allp[i]] if j == 0 else st["cr_passed"].get(allp[i], 0)))
    ch = _bar(pct_axis=True)
    data, cats = _ref(h, last, 2)
    ch.add_data(data, titles_from_data=True)
    ch.set_categories(cats)
    _style_series(ch, rate_rows, inside=False)
    _place(ch, 11, "Students who qualify or continue without conditions (QUAL or CONT): number and percentage of the students "
                   "reviewed. Credits passed this year: number and percentage of credits registered (before supplementary and "
                   "deferred results).")

    # Figure 5: qualifiers by class of degree
    q_rows = []
    for p in progs:
        q = cat["QUAL"].get(p, 0)
        if q:
            f_, h_ = st["fch"].get(p, 0), st["hons"].get(p, 0)
            q_rows.append([prog_label(p), f_, h_, max(q - f_ - h_, 0)])
    h, last = _table("Figure 5. Qualifiers by class of degree (number of students)",
                     ["Qualifiers", "First-class honours (FCH)", "Honours (HONS)", "Without honours"], q_rows,
                     lambda i, j: _np_format(q_rows[i][j + 1], sum(q_rows[i][1:])))
    if q_rows:
        ch = _bar(stacked=True)
        data, cats = _ref(h, last, 3)
        ch.add_data(data, titles_from_data=True)
        ch.set_categories(cats)
        _style_series(ch, q_rows, inside=True, min_label=0.12 * max(sum(r_[1:]) for r_ in q_rows))
        _place(ch, max(6, 2.5 + 1.2 * len(q_rows)), "Students who qualify (QUAL), by programme and class of degree "
                                                    "(FB9.2): number and percentage of the programme's qualifiers. "
                                                    "Small segments are not labelled.")
    else:
        _place(None, 0, "Qualifiers by class of degree: no student qualifies (QUAL) in this CRS.")

    # Figure 6: students coded RACC or LRCC last year, by their code this year
    fl = st.get("follow") or {}
    ly, ty = fl.get("last_year") or "last year", fl.get("year") or "this year"
    now = fl.get("now") or {}
    r_rows = [[c_, now[c_].get("TOTAL", 0)] for c_ in sorted(now, key=lambda c_: (c_ != "CONT", c_ != "QUAL", c_))]
    tot_r = sum(r_[1] for r_ in r_rows)
    h, last = _table(f"Figure 6. Students coded RACC or LRCC for {ly}, by their code for {ty} (number of students)",
                     [f"Coded RACC or LRCC for {ly}", "Students"], r_rows, lambda i, j: _np_format(r_rows[i][1], tot_r))
    if r_rows:
        ch = _bar(legend=False)
        data, cats = _ref(h, last, 1)
        ch.add_data(data, titles_from_data=True)
        ch.set_categories(cats)
        _style_series(ch, r_rows, inside=False)
        tot = (fl.get("total") or {}).get("TOTAL", 0)
        who = "The one student" if tot == 1 else f"The {tot} students"
        _place(ch, max(5, 2.5 + 1.0 * len(r_rows)), f"{who} coded RACC or LRCC on the CRS for {ly}, by their code for {ty}. "
               "Details on the RACC last year sheet.")
    else:
        _place(None, 0, f"No student in this CRS was coded RACC or LRCC for {ly}, so there is no chart.")
    for i in range(2, 8):
        cd.column_dimensions[get_column_letter(i)].width = 16


def generate_department_stats_base64(payload_json: str) -> str:
    """Department statistics workbook (.xlsx, base64): counts only, no student identifiers."""
    import base64
    import openpyxl
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as ox_col_letter

    payload = json.loads(payload_json)
    lens_key = payload.get("lens_key", "eoy_exam")
    try:
        _yr = int(payload.get("year") or 0) or None
    except (TypeError, ValueError):
        _yr = None
    st = department_stats(payload.get("rows", []), lens_key, _yr)
    progs = [p for p in st["programmes"] if st["students"].get(p, 0) > 0]
    cols = progs + ["TOTAL"]
    wb = openpyxl.Workbook()
    head_fill = PatternFill("solid", fgColor="003B5C")
    font = Font(name="Montserrat", size=10)
    bold = Font(name="Montserrat", size=10, bold=True)
    head = Font(name="Montserrat", size=10, bold=True, color="FFFFFF")

    def header(ws, values):
        ws.append(values)
        for i in range(1, len(values) + 1):
            c = ws.cell(row=ws.max_row, column=i)
            c.font, c.fill = head, head_fill
            c.alignment = Alignment(wrap_text=True, vertical="top")

    def pct(a_, b_):
        return round(100.0 * a_ / b_, 1) if b_ else None

    # Sheet 1: standing by programme (section 4 of the HoD report)
    ws = wb.active
    ws.title = "Standing"
    ws.append([f"Academic standing and progression, end of year {payload.get('year', '')}".strip()])
    ws.cell(row=1, column=1).font = Font(name="Montserrat", size=12, bold=True)
    ws.append(["Each student is counted once: your decision on the FEC page where you made one, otherwise FECCheck's code for the chosen FEC stage. QUAL with FCH or HONS counts as QUAL."])
    ws.append([])
    header(ws, ["Category"] + cols)
    for k, label in STATS_CATEGORIES:
        ws.append([label] + [st["categories"][k].get(p, 0) for p in cols])
        for j, p in enumerate(cols):   # shown as "12 (34%)" of the programme's students; the value stays 12
            ws.cell(row=ws.max_row, column=j + 2).number_format = _np_format(st["categories"][k].get(p, 0), st["students"].get(p, 0))
    ws.append(["Total"] + [st["students"].get(p, 0) for p in cols])
    for c in ws[ws.max_row]:
        c.font = bold
    ws.column_dimensions["A"].width = 62
    for i in range(2, len(cols) + 2):
        ws.column_dimensions[ox_col_letter(i)].width = 11

    # Sheet 2: headline figures (sections 1 to 3)
    fl = st["follow"]
    ws2 = wb.create_sheet("Headlines")
    header(ws2, ["Measure"] + cols)
    reg, pas = st["cr_registered"], st["cr_passed"]
    good = {p: st["categories"]["QUAL"].get(p, 0) + st["categories"]["CONT"].get(p, 0) for p in cols}
    racc_label = f"Coded RACC or LRCC on the CRS for last year ({fl['last_year'] or 'last year'})"
    racc_cont_label = f"  of whom CONT this year ({fl['year'] or 'this year'})"
    rows_out = [
        ("Undergraduate students reviewed", st["students"]),
        ("Qualify (QUAL)", st["categories"]["QUAL"]),
        ("  of whom first-class honours (FCH)", st["fch"]),
        ("  of whom honours (HONS)", st["hons"]),
        ("Distinctions (not awarded for BSc(Eng), FB9.2)", {p: 0 for p in cols}),
        ("Qualify or continue without conditions (QUAL + CONT)", good),
        ("  as % of students reviewed", {p: pct(good[p], st["students"].get(p, 0)) for p in cols}),
        ("Credits registered this year (excluding LOA and practical training)", reg),
        ("Credits passed this year (before supplementary and deferred results)", pas),
        ("  credit pass rate %", {p: pct(pas.get(p, 0), reg.get(p, 0)) for p in cols}),
        ("Students who passed every course they took", st["passed_all"]),
        ("Students with supplementary or deferred examinations pending", st["supps_pending"]),
        ("Possible Additional Assessment candidates (FECCheck)", st["aa_candidates"]),
        ("Students at or beyond N+1 years with credits outstanding (FECCheck year count)", st["at_or_past_np1"]),
        (racc_label, {p: fl["total"].get(p, 0) for p in cols}),
        (racc_cont_label, {p: fl["now"].get("CONT", {}).get(p, 0) for p in cols}),
        ("Students with a convener decision recorded on the FEC page", st["decided_by_convener"]),
        ("Students not yet processed (counted as Other)", st["not_processed"]),
    ]
    # What each count is a percentage of, for the "12 (34%)" display (the values stay plain numbers)
    studs, qual = st["students"], st["categories"]["QUAL"]
    base_of = {"Qualify (QUAL)": studs, "  of whom first-class honours (FCH)": qual, "  of whom honours (HONS)": qual,
               "Qualify or continue without conditions (QUAL + CONT)": studs,
               "Credits passed this year (before supplementary and deferred results)": reg,
               "Students who passed every course they took": studs,
               "Students with supplementary or deferred examinations pending": studs,
               "Possible Additional Assessment candidates (FECCheck)": studs,
               "Students at or beyond N+1 years with credits outstanding (FECCheck year count)": studs,
               racc_label: studs, racc_cont_label: fl["total"],
               "Students with a convener decision recorded on the FEC page": studs,
               "Students not yet processed (counted as Other)": studs}
    for label, d in rows_out:
        ws2.append([label] + [d.get(p, 0) if d.get(p) is not None else "" for p in cols])
        b_ = base_of.get(label)
        for j, p in enumerate(cols):
            c_ = ws2.cell(row=ws2.max_row, column=j + 2)
            if b_ is not None and isinstance(c_.value, (int, float)):
                c_.number_format = _np_format(c_.value, b_.get(p, 0))
            elif label.startswith("Credits"):
                c_.number_format = "#,##0"
    ws2.column_dimensions["A"].width = 70
    for i in range(2, len(cols) + 2):
        ws2.column_dimensions[ox_col_letter(i)].width = 11

    # Sheet 3: academic level on the CRS
    ws3 = wb.create_sheet("Levels")
    levels = sorted({l for d in st["levels"].values() for l in d})
    header(ws3, ["Programme"] + [f"Level {l}" for l in levels] + ["Total"])
    for p in progs:
        d = st["levels"].get(p, {})
        ws3.append([f"{p} {STATS_PROG_NAMES.get(p, '')}".strip()] + [d.get(l, 0) for l in levels] + [sum(d.values())])
        for j, l in enumerate(levels):   # "12 (34%)" of the programme's students
            ws3.cell(row=ws3.max_row, column=j + 2).number_format = _np_format(d.get(l, 0), sum(d.values()))
    ws3.column_dimensions["A"].width = 40

    # Sheet 4: students coded RACC (or LRCC) last year, by this year's code (Robyn, 10 Dec 2026)
    ws4 = wb.create_sheet("RACC last year")
    ly, ty = fl["last_year"] or "last year", fl["year"] or "this year"
    tot = fl["total"].get("TOTAL", 0)
    ws4.append([f"Students coded RACC or LRCC on the CRS for {ly}: their code for {ty}"])
    ws4.cell(row=1, column=1).font = Font(name="Montserrat", size=12, bold=True)
    n_cont = fl["now"].get("CONT", {}).get("TOTAL", 0)
    n_dec = fl["decided"].get("TOTAL", 0)
    split = ", ".join(f"{c} {fl['from'][c].get('TOTAL', 0)}" for c in STATS_FOLLOW_CODES if c in fl["from"])
    if not tot:
        ws4.append([f"No student in this CRS was coded RACC or LRCC for {ly}."])
    elif tot == 1:
        now1 = next(iter(fl["now"]), "")
        if n_cont:
            now_s = f"This student is CONT for {ty}."
        elif now1 in ("", "NO CODE YET"):
            now_s = f"This student has no code for {ty} yet."
        else:
            now_s = f"This student is {now1} for {ty}, not CONT."
        ws4.append([f"1 student in this CRS was coded RACC or LRCC for {ly} ({split}). {now_s}"])
        ws4.append([f"Code for {ty}: " + ("your decision on the FEC page." if n_dec else
                    "FECCheck's code for the chosen FEC stage (no decision recorded on the FEC page yet).")])
    else:
        p_ = pct(n_cont, tot)
        cont_s = (f"None of them is CONT for {ty}." if not n_cont else
                  f"{n_cont} of them {'is' if n_cont == 1 else 'are'} CONT for {ty} ({p_:g}%).")
        ws4.append([f"{tot} students in this CRS were coded RACC or LRCC for {ly} ({split}). {cont_s}"])
        if n_dec == tot:
            src = f"your decision on the FEC page for all {tot}."
        elif not n_dec:
            src = f"FECCheck's code for the chosen FEC stage for all {tot} (no decisions recorded on the FEC page yet)."
        else:
            src = (f"your decision on the FEC page for {n_dec}, and FECCheck's code for the chosen FEC stage "
                   f"for the other {tot - n_dec}.")
        ws4.append([f"Code for {ty}: {src}"])
    ws4.append([])
    fprogs = [p for p in progs if fl["total"].get(p, 0) > 0]
    fcols = fprogs + ["TOTAL"]
    header(ws4, [f"Code for {ty}"] + fcols)
    for c in sorted(fl["now"], key=lambda c: (c != "CONT", c != "QUAL", c)):
        ws4.append([c] + [fl["now"][c].get(p, 0) for p in fcols])
        for j, p in enumerate(fcols):   # "12 (34%)" of the column's RACC or LRCC students
            ws4.cell(row=ws4.max_row, column=j + 2).number_format = _np_format(fl["now"][c].get(p, 0), fl["total"].get(p, 0))
    ws4.append(["Total"] + [fl["total"].get(p, 0) for p in fcols])
    for c in ws4[ws4.max_row]:
        c.font = bold
    ws4.append([])
    header(ws4, [f"Code for {ly}"] + fcols)
    for c in STATS_FOLLOW_CODES:
        if c in fl["from"]:
            ws4.append([c] + [fl["from"][c].get(p, 0) for p in fcols])
            for j, p in enumerate(fcols):
                ws4.cell(row=ws4.max_row, column=j + 2).number_format = _np_format(fl["from"][c].get(p, 0), fl["total"].get(p, 0))
    ws4.column_dimensions["A"].width = 62
    for i in range(2, len(fcols) + 2):
        ws4.column_dimensions[ox_col_letter(i)].width = 11

    _stats_charts(wb, st, progs, payload.get("year", ""), header, pct, bold)

    notes = wb.create_sheet("Notes")
    for line in [
        "Department statistics from the FEC page (local copy of Fred Nicolls's feccheck). Counts only: no names or student numbers are in this workbook.",
        "Every EEE student in the loaded CRS is counted, whatever filter was on the page. The button first checks any student the page has not processed yet, so Process All is not needed. A student it cannot check is counted under Other.",
        "Standing: your decision where you made one on the FEC page, otherwise FECCheck's code for the chosen FEC stage. Combined ODR codes (DJ..) are counted with their academic code. L codes (LCNT, LECR, LRCC, LRNN) are counted as leave of absence.",
        "Credits: registered credits for the latest year on the CRS, leaving out courses cancelled by a leave of absence and 0-credit practical training. Passed credits as FECCheck counts them (50 or more, PA, UP, 50C), before supplementary and deferred results.",
        "N+1: FECCheck counts EEE years from the years on record, so a year on leave with no registration does not count. FECCheck shows N+1 but never changes a code because of it.",
        "Distinction: the 2026 EBE Handbook awards BSc(Eng) with honours or first class honours (FB9.2). Distinction applies only to BAS (FB9.1) and BSc(ConstStudies)/BSc(PropStudies) (FB9.3).",
        "RACC last year: students whose CRS year line for last year shows RACC (the RAC's concession to continue in the same faculty and programme, UCT Glossary of Higher Education Planning Terms) or LRCC (FECCheck's leave-of-absence form of RACC), counted by their code for this year: your decision where you made one on the FEC page, otherwise FECCheck's code for the chosen FEC stage. Only students in this CRS are counted, so a student coded RACC last year who is not registered this year is not included.",
        "Charts: the Charts sheet comes first, and the Chart data sheet holds the numbers behind each chart. The charts group the nine standing categories into five (qualify or continue; results pending; FEC review or concession; recommended for exclusion; leave of absence or other), in the Department's brand colours. Year of study is the academic year the CRS shows for each student.",
        "Numbers and percentages: a count shows its percentage in brackets, for example 12 (34%). In Standing and Levels it is a percentage of the programme's students, in Headlines of the base of that row (students reviewed, qualifiers, credits registered, or the students coded RACC or LRCC last year), and in RACC last year of that column's RACC or LRCC students. Each cell keeps the plain number, so sums and formulas still work.",
        "Postgraduate figures are not in the CRS undergraduate export and are not covered.",
    ]:
        notes.append([line])
    notes.column_dimensions["A"].width = 140
    for wsx in wb.worksheets:   # only the active (Charts) sheet selected, so Excel does not open with grouped sheets
        wsx.sheet_view.tabSelected = wsx is wb.active
    for wsx in wb.worksheets:
        for row in wsx.iter_rows():
            for c in row:
                if c.font is None or not c.font.bold:
                    c.font = font
                c.alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def department_stats_json(payload_json: str) -> str:
    payload = json.loads(payload_json)
    return json.dumps(_clean_for_json(department_stats(payload.get("rows", []), payload.get("lens_key", "eoy_exam"))))


def run_browser_cohort_triage(
    raw_crs_concat: str,
    phase: str = "eoy-exam",
    delta_entries_json: str = "",
) -> str:
    """
    Fast in-browser batch FEC triage over concatenated EEE student CRS blocks.
    Returns per-student progression codes, pending supps, AA flags, and summary counts
    so Programme Convenors can filter and step Next/Previous through cohorts rapidly.
    """
    if not raw_crs_concat or not raw_crs_concat.strip():
        return json.dumps({"by_id": {}, "counts": {}})

    with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="latin-1", delete=False) as tf:
        tf.write(raw_crs_concat)
        tmp_name = tf.name
    try:
        stinfo, _ = parsecrsinput(tmp_name)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)

    if delta_entries_json and delta_entries_json.strip():
        try:
            d_entries = json.loads(delta_entries_json)
            if isinstance(d_entries, list) and d_entries:
                stinfo = apply_delta_records(stinfo, d_entries)
        except Exception:
            pass

    deltas_by_cid = {
        str(r["sinfo"][1]).strip().upper(): list(r.get("applied_deltas", []))
        for r in stinfo if r.get("applied_deltas")
    }
    feco = FECCheck(stinfo, phase=phase)
    for s in getattr(feco, "stinfo", []):
        s["applied_deltas"] = deltas_by_cid.get(str(s["sinfo"][1]).strip().upper(), [])
    by_id: Dict[str, Any] = {}
    counts: Dict[str, int] = {}

    for s in getattr(feco, "stinfo", []):
        cpcs = feco.gencondprogs(s)
        pcres = feco.genfecdecision(s)
        lenses = _assemble_lenses(s, cpcs, pcres)
        code = str(pcres["pc"])
        counts[code] = counts.get(code, 0) + 1
        cid = str(s["sinfo"][1]).strip().upper()
        pcs = pcres["pcs"]
        pcsp = pcres["pcsp"]
        ystats_df = s.get("ystats")
        ayos_raw = str(ystats_df.iloc[-1]["ayosn"]) if (ystats_df is not None and not ystats_df.empty) else ""
        by_id[cid] = {
            "name": str(s["sinfo"][0]),
            "program": str(s["sinfo"][3]).strip().upper(),
            "aspect": bool(pcs["aspect"]),
            "ayos_crs": ayos_raw,
            "pc": code,
            "odr_pc": str(pcres.get("odr_pc", code)),
            "djpp_flag": bool(pcres.get("djpp_flag", False)),
            "leavf": bool(pcs.get("leavf", False)),
            "actual_pc": str(pcs["pc"]),
            "pcsp_pc": str(pcsp["pc"]),
            "pmess": str(pcres["pmess"]),
            "aa_course": str(pcres["aa_course"] or ""),
            "suppdes": list(pcres["suppdes"]),
            "suppdecr": float(pcres["suppdecr"]),
            "ccyfailed": list(pcs["ccyfailed"]),
            "cmissing": list(pcs["cmissing"]),
            "est_ayos": int(pcs["est_ayos"]),
            "eedur": int(pcs["eedur"]),
            "nstrikes": int(pcs["nstrikes"]),
            "lcrp": float(pcs["lcrp"]),
            "totalcr": float(pcs["totalcr"]),
            "rcurcr": int(pcs["rcurcr"]),
            "ccrp": float(pcs["ccrp"]),
            "gpa": round(float(pcs["gpa"]), 2),
            "np1crpy": float(pcs["np1crpy"]),
            "np2crpy": float(pcs["np2crpy"]),
            "hons": str(pcs["hons"] or ""),
            "comments": str(pcs.get("comments", "")),
            "lenses": lenses,
            "applied_deltas": list(s.get("applied_deltas", [])),
            "form_basis": _form_basis(feco, s, cpcs, pcres),
        }

    return json.dumps(_clean_for_json({
        "by_id": by_id,
        "counts": counts,
        "completed_excluded": int(getattr(feco, "completed_excluded", 0)),
    }))


def generate_fec_excel_base64(payload_json: str) -> str:
    """
    Generate a formatted, multi-sheet .xlsx Excel workbook (base64-encoded) ready for
    immediate download in the browser:
      1. `FEC_Decisions` — Active FEC Activity / Lens view with AutoFilter, frozen panes,
         colour-coded progression badges, numeric credits/GPA, and Convenor overrides/notes.
      2. `All_Stages_&_Scenarios` — Side-by-side matrix of every yearly FEC stage and
         What-If scenario (`Cleanup`, `MidYear`, `EOY_PreSupp`, `EOY_Final`, `Curr`, `PY`, `PS2`, `PsPremB`, `FsPremB`, `FsFrem`).
      3. `Legend_&_2026_Rules` — Plain-English guide to codes, columns, and 2026 EBE Handbook FB8.10 thresholds.
    """
    import base64
    import openpyxl
    from openpyxl.comments import Comment as OxComment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as ox_col_letter

    payload = json.loads(payload_json)
    rows_in: List[Dict[str, Any]] = payload.get("rows", [])
    lens_key: str = payload.get("lens_key", "eoy_exam")
    lens_label: str = payload.get("lens_label", lens_key)

    wb = openpyxl.Workbook()

    # Palette
    header_fill = PatternFill("solid", fgColor="003B5C")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    bold_font = Font(bold=True, size=10)
    fills = {
        "CONT": PatternFill("solid", fgColor="DCFCE7"),
        "POTA": PatternFill("solid", fgColor="DCFCE7"),
        "POTS": PatternFill("solid", fgColor="DCFCE7"),
        "QUAL": PatternFill("solid", fgColor="DBEAFE"),
        "QUAS": PatternFill("solid", fgColor="FEF3C7"),
        "SUPP": PatternFill("solid", fgColor="FEF3C7"),
        "FECP": PatternFill("solid", fgColor="FEF3C7"),
        "FECR": PatternFill("solid", fgColor="FFEDD5"),
        "RENN": PatternFill("solid", fgColor="FEE2E2"),
    }

    def _action_bucket(code: str) -> str:
        if code in ("CONT", "QUAL", "POTA", "POTS"):
            return "1. Auto-Clear"
        if code in ("SUPP", "QUAS"):
            return "2. Pending Supps / Prac"
        if code == "RENN":
            return "4. MANDATORY REVIEW (RENN)"
        return "3. Convenor Review (FECR/FECP)"

    # ------------------------------------------------------------------
    # Sheet 1: FEC_Decisions (Active Lens)
    # ------------------------------------------------------------------
    ws1 = wb.active
    ws1.title = "FEC_Decisions"

    headers1 = [
        ("Campus_ID", "Student UCT Campus ID"),
        ("Student_Name", "Surname, First Name"),
        ("Prog", "Academic Programme (EB009, EB011, EB022, EB809, EB811, EB822)"),
        ("ASPECT", "Yes if ever registered in 5-year ASPECT programme"),
        ("AYOS_CRS", "Academic Year of Study recorded on CRS"),
        ("Est_Yr", "Estimated year of study based on remaining credits"),
        ("EEE_Yrs", "Years registered in EEE (eedur)"),
        ("Prior_Strikes", "Count of prior FECR / RACC / RENN progression defaults"),
        ("Active_Lens", "Selected FEC Activity / What-If lens"),
        ("FECCheck_Code", f"Engine code under '{lens_label}'"),
        ("Convenor_Review", "Convenor confirmation or override entered in web app"),
        ("Final_Code", "Effective progression code (Convenor override if set, else FECCheck_Code)"),
        ("Review_Bucket", "Triage group for sorting/filtering in Excel"),
        ("Reason_Trigger", "Rule trigger / explanation under the active lens"),
        ("Lens_Yr_Cr", "Credits counted for current year under the active lens"),
        ("Actual_Yr_Cr", "Credits already passed in current year (Curr)"),
        ("Prior_Yr_Cr", "Credits passed in previous year"),
        ("Total_EEE_Cr", "Cumulative EEE credits under active lens"),
        ("Req_Deg_Cr", "Required degree credits (560 if entered >=2025, else 576)"),
        ("FEC_GPA", "Cumulative / Weighted GPA (%)"),
        ("Pending_Supps_DE", "Courses with pending S / FS / DE / OS / OSS in current year"),
        ("Failed_This_Yr", "Courses failed (F / UF) in current year"),
        ("AA_Course", "Additional Assessment candidate course (single failed exam blocking graduation)"),
        ("Missing_Reqs", "Unsatisfied Core / Elective requirements (Curr)"),
        ("N+1_Cr_Per_Yr", "Credits/year needed to finish within N+1 years"),
        ("N+2_Cr_Per_Yr", "Credits/year needed to finish within N+2 years"),
        ("Convenor_Note", "Notes recorded by Programme Convenor"),
        ("ACA52_Deltas_Applied", "Post-CRS mark overrides applied from Verona's ACA52 / FEC delta workbook"),
        ("Spec_&_Equivs", "Curriculum year spec and matched course equivalencies"),
    ]

    ws1.append([h[0] for h in headers1])
    for col_i, (_, desc) in enumerate(headers1, start=1):
        cell = ws1.cell(row=1, column=col_i)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
        cell.comment = OxComment(desc, "FECCheck")

    for r in rows_in:
        t = r.get("triage") or {}
        lenses = t.get("lenses") or {}
        ln = lenses.get(lens_key) or {
            "pc": t.get("pc", ""),
            "pmess": t.get("pmess", ""),
            "ccrp": t.get("ccrp", ""),
            "totalcr": t.get("totalcr", ""),
        }
        fec_c = str(ln.get("pc", ""))
        conv_c = str(r.get("decision", ""))
        final_c = conv_c if (conv_c and conv_c != "AGREE") else fec_c
        np1 = t.get("np1crpy")
        np2 = t.get("np2crpy")

        row_vals = [
            r.get("campusId", ""),
            r.get("name", ""),
            r.get("program", ""),
            "Yes" if t.get("aspect") else "No",
            t.get("ayos_crs", ""),
            t.get("est_ayos", ""),
            t.get("eedur", ""),
            t.get("nstrikes", ""),
            lens_label,
            fec_c,
            conv_c or "Unreviewed",
            final_c,
            _action_bucket(final_c) if final_c else "",
            ln.get("pmess", ""),
            ln.get("ccrp", ""),
            t.get("ccrp", ""),
            t.get("lcrp", ""),
            ln.get("totalcr", ""),
            t.get("rcurcr", ""),
            t.get("gpa", ""),
            ", ".join(t.get("suppdes") or []),
            ", ".join(t.get("ccyfailed") or []),
            t.get("aa_course", ""),
            ", ".join(t.get("cmissing") or []),
            ("Past N+1" if (isinstance(np1, (int, float)) and np1 >= 9000) else np1),
            ("Past N+2" if (isinstance(np2, (int, float)) and np2 >= 9000) else np2),
            r.get("note", ""),
            "; ".join(
                f"{d.get('course')}: {d.get('crs_before')}->{d.get('new_mark')}"
                for d in (t.get("applied_deltas") or [])
            ),
            t.get("comments", ""),
        ]
        ws1.append(row_vals)
        cur_r = ws1.max_row
        for c_idx, code_val in ((10, fec_c), (12, final_c)):
            c_cell = ws1.cell(row=cur_r, column=c_idx)
            c_cell.font = bold_font
            if code_val in fills:
                c_cell.fill = fills[code_val]

    ws1.freeze_panes = "D2"
    ws1.auto_filter.ref = ws1.dimensions

    # ------------------------------------------------------------------
    # Sheet 2: All_Stages_&_Scenarios
    # ------------------------------------------------------------------
    ws2 = wb.create_sheet("All_Stages_&_Scenarios")
    headers2 = [
        "Campus_ID", "Student_Name", "Prog", "EEE_Yrs", "Strikes", "GPA",
        "Cleanup_PY_Code", "Cleanup_PY_Note",
        "MidYear_PS2_Code", "MidYear_PS2_Note",
        "EOY_PreSupp_Code", "EOY_PreSupp_Note",
        "EOY_Final_Code", "EOY_Final_Note",
        "Curr_Actual", "PY_PassAll", "PS2_PassSem2", "PsPremB_Best", "FsPremB_SuppsFail", "FsFrem_Worst",
        "AA_Course", "Pending_Supps", "Convenor_Override", "Convenor_Note"
    ]
    ws2.append(headers2)
    for col_i in range(1, len(headers2) + 1):
        c_cell = ws2.cell(row=1, column=col_i)
        c_cell.fill = header_fill
        c_cell.font = header_font

    for r in rows_in:
        t = r.get("triage") or {}
        ln = t.get("lenses") or {}
        ws2.append([
            r.get("campusId", ""),
            r.get("name", ""),
            r.get("program", ""),
            t.get("eedur", ""),
            t.get("nstrikes", ""),
            t.get("gpa", ""),
            ln.get("cleanup", {}).get("pc", ""),
            ln.get("cleanup", {}).get("pmess", ""),
            ln.get("midyear", {}).get("pc", ""),
            ln.get("midyear", {}).get("pmess", ""),
            ln.get("eoy_exam", {}).get("pc", ""),
            ln.get("eoy_exam", {}).get("pmess", ""),
            ln.get("eoy_final", {}).get("pc", ""),
            ln.get("eoy_final", {}).get("pmess", ""),
            ln.get("curr", {}).get("pc", ""),
            ln.get("py", {}).get("pc", ""),
            ln.get("ps2", {}).get("pc", ""),
            ln.get("pspremb", {}).get("pc", ""),
            ln.get("fspremb", {}).get("pc", ""),
            ln.get("fsfrem", {}).get("pc", ""),
            t.get("aa_course", ""),
            ", ".join(t.get("suppdes") or []),
            r.get("decision", ""),
            r.get("note", ""),
        ])
        cur_r = ws2.max_row
        for c_idx in (7, 9, 11, 13, 15, 16, 17, 18, 19, 20):
            val = str(ws2.cell(row=cur_r, column=c_idx).value or "")
            if val in fills:
                ws2.cell(row=cur_r, column=c_idx).fill = fills[val]

    ws2.freeze_panes = "D2"
    ws2.auto_filter.ref = ws2.dimensions

    # ------------------------------------------------------------------
    # Sheet 3: Legend_&_2026_Rules
    # ------------------------------------------------------------------
    ws3 = wb.create_sheet("Legend_&_2026_Rules")
    legend_rows = [
        ["UCT EEE Progression & FEC Workbook — Guide & 2026 EBE Handbook Rules"],
        [""],
        ["YEARLY FEC ACTIVITIES (TOP-LEVEL MODES)"],
        ["1. End-of-Year Pre-FEC (Nov/Dec)", "After Sem 2 exams, before Jan supps. Compares Actual (Curr) vs Awarded Supps/DEs Passed (pcsp) -> QUAL, QUAS, CONT, SUPP, FECP, FECR, RENN, AA."],
        ["2. Post-Supp Final FEC (Jan/Feb)", "After Jan supps/DEs are resolved. Definitive QUAL, CONT, FECR, RENN (flags FECP if any OS/DE mark is still missing)."],
        ["3. Curriculum Cleanup (Feb/Mar & Aug)", "Post-registration check assuming all registered courses pass (PY). Flags POTA (April grad), POTS (Sept grad), or REG DANGER (will still FECR/RENN even if 100% passed)."],
        ["4. Mid-Year FEC (June/July)", "After Sem 1 exams, assuming blank Sem 2 courses pass (PS2 vs PsPremB). Flags mid-year QUAL/QUAS, CONT on-track, or early Mid-Year FECR/RENN risk."],
        [""],
        ["PROGRESSION CODES"],
        ["CONT", "Continue in good standing (Auto-Clear)"],
        ["QUAL", "Qualified to graduate (FCH: GPA>=75 & EEE4022>=75 in <=N yrs; HONS: GPA>=65 & EEE4022>=60 in <=N yrs)"],
        ["QUAS", "Qualify Assumed (pending Supp/DE exam or 0-credit Practical Training EEE1000X/EEE3000X)"],
        ["POTA / POTS", "Potential April / September Qualifier (if currently registered courses are passed)"],
        ["SUPP", "Requires passing awarded Supplementary/DE exam(s) to reach CONT (otherwise RENN)"],
        ["FECP", "FEC Pending: outcome changes between FECR/CONT or RENN/FECR depending on pending Supp/DE/OS"],
        ["FECR", "FEC Review / Senate Concession (1st progression default: nstrikes == 0) — Convenor review required"],
        ["RENN", "Refuse Readmission trigger (prior strike nstrikes >= 1, or 1st-yr < 66 / ASPECT < 48) — MANDATORY Convenor verification"],
        [""],
        ["2026 EBE HANDBOOK RULE FB8.10 THRESHOLDS"],
        ["4-Year Standard (EB009, EB011, EB022)", "1st-Yr Entering: >=96 CONT, 66-95 FECR, <66 RENN | Transferee Yr 1: >=96 CONT | Returning: >=112 CONT (560cr) or >=116 CONT (576cr)"],
        ["5-Year ASPECT (EB809, EB811, EB822)", "1st-Yr Entering: >=60 CONT, 48-59 FECR, <48 RENN | Transferee Yr 1: >=60 CONT | Returning: >=92 CONT (560cr) or >=96 CONT (576cr)"],
    ]
    for lr in legend_rows:
        ws3.append(lr)
    ws3.cell(row=1, column=1).font = Font(bold=True, size=12, color="003B5C")

    # Auto-width columns across all sheets
    # ------------------------------------------------------------------
    # Sheet 4 (if any deltas loaded, or always as audit record): Applied_ACA52_Deltas
    # ------------------------------------------------------------------
    ws4 = wb.create_sheet("Applied_ACA52_Deltas")
    headers4 = [
        "Campus_ID", "Student_Name", "Prog", "Course", "Year",
        "CRS_Mark_Before", "Sheet_Old_Grade", "ACA52_New_Mark", "Derived_Symbol",
        "ACA52_Doc_Status", "Delta_Reason_or_Note",
    ]
    ws4.append(headers4)
    for col_i in range(1, len(headers4) + 1):
        c_cell = ws4.cell(row=1, column=col_i)
        c_cell.fill = header_fill
        c_cell.font = header_font

    delta_row_count = 0
    for r in rows_in:
        t = r.get("triage") or {}
        for d in (t.get("applied_deltas") or []):
            delta_row_count += 1
            ws4.append([
                r.get("campusId", ""),
                r.get("name", ""),
                r.get("program", ""),
                d.get("course", ""),
                d.get("yt", ""),
                d.get("crs_before", ""),
                d.get("sheet_old_grade", ""),
                d.get("new_mark", ""),
                d.get("new_symbol", ""),
                d.get("doc_status", ""),
                d.get("note", ""),
            ])
    if delta_row_count == 0:
        ws4.append(["(No post-CRS ACA52 delta overrides were loaded for this export)", "", "", "", "", "", "", "", "", "", ""])
    ws4.freeze_panes = "A2"
    ws4.auto_filter.ref = ws4.dimensions

    for ws in (ws1, ws2, ws3, ws4):
        for col in ws.columns:
            col_letter = ox_col_letter(col[0].column)
            max_len = max((len(str(c.value or "")) for c in col[:200]), default=10)
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 10), 46)

    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def parse_fec_deltas_base64(b64_content: str, filename: str = "deltas.xlsx") -> str:
    """
    Browser/Pyodide helper: parse Verona's ACA52 / FEC delta Excel (.xlsx) or .csv file
    from base64 bytes into normalized override entries grouped by Campus ID.
    """
    import base64

    raw = base64.b64decode(b64_content)
    if str(filename).lower().endswith(".csv"):
        df = pd.read_csv(io.BytesIO(raw))
    else:
        xl = pd.ExcelFile(io.BytesIO(raw))
        sheet_to_use = xl.sheet_names[0]
        for sn in xl.sheet_names:
            if "instruction" not in sn.lower() and "legend" not in sn.lower():
                sheet_to_use = sn
                break
        df = xl.parse(sheet_to_use)

    entries = parse_delta_dataframe(df)
    by_id: Dict[str, List[Dict[str, str]]] = {}
    for e in entries:
        by_id.setdefault(e["campus_id"], []).append(e)

    return json.dumps({
        "entries": entries,
        "by_id": by_id,
        "total_overrides": len(entries),
        "affected_students": len(by_id),
    })


def generate_fec_delta_template_base64() -> str:
    """
    Generate a clean, pre-formatted CURRENT_FEC_DELTAS.xlsx template workbook (base64)
    for Verona's post-CRS ACA52 mark updates and documentation tracking.
    """
    import base64
    import openpyxl
    from openpyxl.comments import Comment as OxComment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as ox_col_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ACA52_Updates"

    header_fill = PatternFill("solid", fgColor="003B5C")
    req_fill = PatternFill("solid", fgColor="0F766E")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    example_fill = PatternFill("solid", fgColor="F1F5F9")
    example_font = Font(italic=True, color="64748B", size=10)

    cols = [
        ("Emplid", "Optional: PeopleSoft Student Number (for ACA52 form)", False),
        ("Campus ID", "REQUIRED: Student Campus ID, e.g. ABCXYZ001", True),
        ("Name", "Optional: Student Surname, First Name (for human reference)", False),
        ("Term", "Optional: PeopleSoft Term code, e.g. 2260", False),
        ("Class Nbr", "Optional: PeopleSoft Class Number (for ACA52 form)", False),
        ("Subject", "REQUIRED: 3-letter Subject prefix, e.g. EEE, MAM, CSC, MEC, PHY", True),
        ("Catalog Nbr", "REQUIRED: 5-character Catalog Number + Suffix, e.g. 4022S, 3094S, 1008F", True),
        ("Acad Prog", "Optional: Programme code, e.g. EB009, EB011, EB022", False),
        ("CurrentGrade", "Optional: Grade shown on printed CRS, e.g. OSS, DE, AB, 44", False),
        ("ACA52Change", "REQUIRED: New mark or symbol to apply, e.g. 64, 47S, PA, UP, DE, UF, DPR", True),
        ("ACA52_Submitted", "Optional tracking for Verona: e.g. Signed / Sent to Faculty / Pending", False),
        ("Reason_or_Notes", "Optional: Reason for correction / documentation reference", False),
    ]

    ws.append([c[0] for c in cols])
    for idx, (_, desc, is_req) in enumerate(cols, start=1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = req_fill if is_req else header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
        cell.comment = OxComment(desc, "FECCheck")

    # Example row (ABCXYZ001 is automatically skipped by the parser even if left in!)
    ws.append([
        "1234567", "ABCXYZ001", "EXAMPLE, STUDENT (row ignored automatically)",
        "2260", "4806", "EEE", "4022S", "EB009", "OSS", "68", "Example", "Delete or type real rows below"
    ])
    for idx in range(1, len(cols) + 1):
        c = ws.cell(row=2, column=idx)
        c.fill = example_fill
        c.font = example_font

    ws.freeze_panes = "C2"
    ws.auto_filter.ref = "A1:L2"

    ws_help = wb.create_sheet("Instructions_for_Verona")
    help_rows = [
        ["UCT EEE — Post-CRS Mark Updates & ACA52 Tracking Sheet (CURRENT_FEC_DELTAS.xlsx)"],
        [""],
        ["1. WHERE TO KEEP THIS FILE"],
        ["Save in synced OneDrive:  OneDrive - University of Cape Town -> EE Department -> FEC -> CURRENT_FEC_DELTAS.xlsx"],
        ["(Or inside the active meeting subfolder, e.g. 11 Dec 2026 UG EBE FEC.)"],
        [""],
        ["2. WHICH COLUMNS ARE REQUIRED BY THE FEC WEB APP?"],
        ["Only FOUR columns (highlighted in teal on Sheet 1) are needed by the FEC app; the rest are for your ACA52 paperwork:"],
        ["  • Col B (Campus ID): e.g. ABCDEF001"],
        ["  • Col F (Subject): e.g. EEE, MAM, MEC, CSC, PHY"],
        ["  • Col G (Catalog Nbr): e.g. 4022S, 3094S, 2045F"],
        ["  • Col J (ACA52Change): The new mark or symbol, e.g.:"],
        ["      - Numeric mark (e.g. 68 or 42): >=50 passes & updates credits + GPA; <50 records fail (F)"],
        ["      - Supplementary exam granted: e.g. 47S (sets symbol to FS so SUPP/QUAS logic triggers)"],
        ["      - Deferred exam granted: DE"],
        ["      - Unnumbered pass (e.g. vacwork EEE1000X / EEE3000X or credit): PA"],
        ["      - Supp pass: UP"],
        [""],
        ["3. HOW STAFF APPLY YOUR UPDATES IN FEC REVIEW (fec.html)"],
        ["Open https://uct-eee-department.github.io/feccheck/fec.html and click '➕ Load / Update Deltas (.xlsx)' to attach CURRENT_FEC_DELTAS.xlsx."],
        ["Only the affected students are re-evaluated (<1 second), and every overridden mark is badged '⚡ ACA52 Delta' on screen and in exported Excel sheets."],
    ]
    for hr in help_rows:
        ws_help.append(hr)
    ws_help.cell(row=1, column=1).font = Font(bold=True, size=12, color="003B5C")

    for sheet in (ws, ws_help):
        for col in sheet.columns:
            col_letter = ox_col_letter(col[0].column)
            max_len = max((len(str(c.value or "")) for c in col[:50]), default=12)
            sheet.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 55)

    buf = io.BytesIO()
    wb.save(buf)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def parse_fec_excel_decisions(b64_xlsx: str, default_lens_key: str = "eoy_exam") -> str:
    """
    Read a previously exported FEC_Decisions .xlsx workbook (even if edited directly
    in Excel by a Programme Convenor) and extract all Convenor decisions & notes so
    a session can be recovered or multiple convenor spreadsheets merged cleanly.
    """
    import base64
    from datetime import datetime, timezone
    import openpyxl

    lens_reverse = {
        "end-of-year pre-fec (before jan supps)": "eoy_exam",
        "nov / dec — end-of-year pre-fec (before jan supps)": "eoy_exam",
        "eoy_exam": "eoy_exam",
        "post-supp final fec (after supps)": "eoy_final",
        "jan / feb — post-supp final fec (after supps)": "eoy_final",
        "eoy_final": "eoy_final",
        "curriculum cleanup (post-registration)": "cleanup",
        "feb / mar & aug — curriculum cleanup (if all registered pass)": "cleanup",
        "cleanup": "cleanup",
        "mid-year fec (after sem 1 exams)": "midyear",
        "june / july — mid-year fec (sem 1 in, assume sem 2 passes)": "midyear",
        "midyear": "midyear",
        "what-if: current graded marks only (curr)": "curr",
        "curr": "curr",
        "what-if: pass all registered courses (py)": "py",
        "py": "py",
        "what-if: pass all sem 2 courses (ps2)": "ps2",
        "ps2": "ps2",
        "what-if: best case — supps & remaining pass (pspremb)": "pspremb",
        "pspremb": "pspremb",
        "what-if: supps fail, remaining blank pass (fspremb)": "fspremb",
        "fspremb": "fspremb",
        "what-if: worst case — all pending & blank fail (fsfrem)": "fsfrem",
        "fsfrem": "fsfrem",
    }
    valid_codes = {"AGREE", "CONT", "QUAL", "QUAS", "SUPP", "FECP", "FECR", "RENN", "POTA", "POTS"}

    raw_bytes = base64.b64decode(b64_xlsx)
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    ws = wb["FEC_Decisions"] if "FEC_Decisions" in wb.sheetnames else wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return json.dumps({"decisions": {}, "imported_count": 0, "total_rows": 0})

    hdr = [str(c or "").strip().lower() for c in rows[0]]

    def _col(names: List[str]) -> int:
        for nm in names:
            if nm in hdr:
                return hdr.index(nm)
        return -1

    idx_cid = _col(["campus_id", "campusid", "student_id"])
    idx_lens = _col(["active_lens", "lens"])
    idx_fec = _col(["feccheck_code", "engine_code"])
    idx_conv = _col(["convenor_review", "convenor_override", "decision"])
    idx_final = _col(["final_code"])
    idx_note = _col(["convenor_note", "note", "notes", "comments"])

    if idx_cid < 0:
        return json.dumps({"error": "Could not find 'Campus_ID' column in Excel sheet."})

    now_iso = datetime.now(timezone.utc).isoformat()
    out: Dict[str, Dict[str, str]] = {}
    total_rows = 0

    for r in rows[1:]:
        if not r or idx_cid >= len(r):
            continue
        cid = str(r[idx_cid] or "").strip().upper()
        if not cid:
            continue
        total_rows += 1

        lens_raw = str(r[idx_lens] or "").strip().lower() if (0 <= idx_lens < len(r)) else ""
        lkey = lens_reverse.get(lens_raw, default_lens_key or "eoy_exam")

        fec_c = str(r[idx_fec] or "").strip().upper() if (0 <= idx_fec < len(r)) else ""
        conv_c = str(r[idx_conv] or "").strip().upper() if (0 <= idx_conv < len(r)) else ""
        final_c = str(r[idx_final] or "").strip().upper() if (0 <= idx_final < len(r)) else ""
        note_s = str(r[idx_note] or "").strip() if (0 <= idx_note < len(r) and r[idx_note] is not None) else ""

        dec = ""
        if conv_c and conv_c not in ("UNREVIEWED", "NONE", "-"):
            if conv_c in ("REVIEWED", "CONFIRMED", "OK", "YES", "✓"):
                dec = "AGREE"
            elif conv_c in valid_codes:
                dec = conv_c
        # Also detect if the user edited Final_Code directly in Excel!
        if not dec and final_c in valid_codes and fec_c and final_c != fec_c:
            dec = final_c

        if dec or note_s:
            out[f"{lkey}::{cid}"] = {
                "decision": dec,
                "note": note_s,
                "updatedAt": now_iso,
            }

    return json.dumps({
        "decisions": out,
        "imported_count": len(out),
        "total_rows": total_rows,
    })


if __name__ == "__main__":
    main()
