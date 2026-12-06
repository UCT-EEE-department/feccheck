import csv, io, re, os
from typing import List, Dict, Tuple, Any, Union, Optional
import pandas as pd
import numpy as np


YSTATS_HEADERS = ['yr', 'tt', 'preg', 'pnam', 'ayosn', 'pcode', 'progc', 'JT', 'JE', 'ST', 'SE', 'TT', 'TE', 'CE', 'Wghtd', 'Term', 'Cum']
SREC_HEADERS = ['course', 'yt', 'perc', 'symbol', 'cre', 'crt', 'coursen']

StudentInfo = Dict[str, Union[Any, pd.DataFrame]]
CourseInfo = List[Tuple[str, str, str]]


def parsecrsinput(
    fname: str,
    maxrec: float = float('inf'),
    enc: str = 'latin-1',
    delim: str = ',',
    ufname: str = ''
) -> Tuple[List[StudentInfo], CourseInfo]:
    """
    Load student CRS info from a custom multi-line, report-like CSV file.
    
    Equivalent to: function [stinfo,cinfo] = parsecrsinput(fname,maxrec,delim,ufname)

    Args:
        fname: Path to the input CSV file.
        maxrec: Maximum number of records to read (inf by default).
        delim: Delimiter character (default is ',').
        ufname: Path to the update file.

    Returns:
        A tuple: (stinfo, cinfo)
        stinfo: List of student record dictionaries.
        cinfo: List of course info tuples.
    """

    stinfo: List[StudentInfo] = []
    cinfo: CourseInfo = []
    
    reccount = 0
    in_record = False
    current_year = 0

    stinfo_curr: StudentInfo = {}

    current_ystats_data: List[List[Any]] = []
    current_srec_data: List[List[Any]] = []

    with open(fname, 'r', newline='', encoding=enc) as f:
        for line in f:
            line = line.lstrip('\ufeff')
            if line.startswith('ï»¿'):
                line = line[3:]
            if not line.strip(): continue

            cleaned_line = re.sub(r'""(.*?)""', r'"\1"', line)  # double quotes to single
            cleaned_line = cleaned_line.strip().rstrip(';')  # strip trailing semicolon
            if cleaned_line.startswith('"') and cleaned_line.endswith('"') and '","' not in cleaned_line:
                cleaned_line = cleaned_line[1:-1]  # drop whole-line wrapper quotes without eating field-0 quote
            if not cleaned_line:  continue

            row_delim = ';' if (delim == ',' and cleaned_line.count(',') == 0 and cleaned_line.count(';') >= 4) else delim
            f_obj = io.StringIO(cleaned_line)
            line_reader = csv.reader(f_obj, delimiter=row_delim, quotechar='"')
            row = next(line_reader)

            if len(row) >= 1 and row[0].strip().startswith('Leave of Absence'):
                if stinfo_curr:
                    leav_msg = ' '.join(x.strip() for x in row if x.strip())
                    stinfo_curr['leavmess'] = leav_msg
                continue

            if len(row)<=2:  continue

            cid_re = r'^[A-Z]{6}[0-9]{3}$'
            if re.match(cid_re, row[1].strip()):
                row = [row[0].strip()] + row[1:]
                reccount += 1
                stinfo_curr = {'sinfo': row}
                current_ystats_data = []
                current_srec_data = []
                sreco = []
                in_record = True
            elif re.match(cid_re, row[2].strip()):
                #print("Located start of record " + row[2])

                # Sometimes the name is split in two?
                combined_field = f"{row[0]},{row[1]}" 
                row = [combined_field] + row[2:]

                reccount += 1
                stinfo_curr = {'sinfo': row}
                current_ystats_data = []
                current_srec_data = []
                sreco = []
                in_record = True

            if in_record is False:  continue

            if re.match(r'[0-9]{4}$', row[0]):
                cyear = int(row[0])
                while len(row)<21: row.append('')
                stats_slice = row[11:21]

                ystatsd = []
                for val in stats_slice:
                    try:  ystatsd.append(float(val))
                    except: ystatsd.append(float('nan'))
                ystatsd_cleaned = [0.0 if str(val) == 'nan' else val for val in ystatsd]
                new_stats_row = [cyear] + row[1:7] + ystatsd_cleaned
                current_ystats_data.append(new_stats_row)

                continue

            if len(row)>1 and row[1]=='Passed:':
                ystats_df = pd.DataFrame(current_ystats_data, columns=YSTATS_HEADERS)
                stinfo_curr['ystats'] = ystats_df
                srec_df = pd.DataFrame(current_srec_data, columns=SREC_HEADERS)
                
                # Drop duplicate courses in the same year (caused by dual-program registration printouts)
                srec_df = srec_df.drop_duplicates(subset=['course', 'yt'], keep='first')
                
                stinfo_curr['srec'] = srec_df
                
                stinfo.append(stinfo_curr)
                reccount = len(stinfo)
                inrecf = False
                cyear = 0

                if reccount>=maxrec:  break  # Exit the 'for row in reader:' loop entirely
                continue # Skip the rest of the loop and move to the next 'row'

            course_pattern = r'[A-Z]{3}[0-9]{4}.'
            if len(row)>=7 and len(row[1])>=8 and re.match(course_pattern, row[1]):
                try:  ce = float(row[4])
                except ValueError:  ce = 0.0
                try:  cc = float(row[5])
                except ValueError:  cc = 0.0
                    
                new_srec_row = [row[1][:8], cyear, row[2], row[3], ce, cc, row[6]]
                current_srec_data.append(new_srec_row)

            if len(row)>=14 and len(row[8])>=8 and re.match(course_pattern, row[8]):
                try:  ce = float(row[11])
                except ValueError:  ce = 0.0
                try:  cc = float(row[12])
                except ValueError:  cc = 0.0
                    
                new_srec_row = [row[8][:8], cyear, row[9], row[10], ce, cc, row[13]]
                current_srec_data.append(new_srec_row)

    if ufname!='':
        stinfo = apply_update(stinfo, ufname)
    #cinfo = getcinfo(stinfo,cinfo)  
    cinfo = None
            
    return stinfo, cinfo


def _clean_mark_token(raw_val: Any) -> str:
    """Normalise an Excel mark/grade cell (e.g. float 53.0 -> '53', ' 46s ' -> '46S')."""
    if raw_val is None or (isinstance(raw_val, float) and np.isnan(raw_val)):
        return ""
    if isinstance(raw_val, (int, np.integer)):
        return str(int(raw_val))
    if isinstance(raw_val, (float, np.floating)):
        if float(raw_val).is_integer():
            return str(int(round(float(raw_val))))
        return f"{float(raw_val):.2f}".rstrip("0").rstrip(".")
    s = str(raw_val).strip().upper()
    if not s or s in {"NAN", "NONE", "<NA>"}:
        return ""
    if re.match(r"^[0-9]+\.0+$", s):
        return s.split(".")[0]
    return s


def _derive_symbol_and_pass(perc_str: str) -> Tuple[str, bool, Optional[float]]:
    """
    Map a normalized CRS/ACA52 result string to (symbol, is_passing, numeric_mark_for_gpa).
    Ensures FECCheck's symbol checks ('FS' for supps, 'F' for fails, 'PA'/'SP' for passes)
    and GPA updates remain 100% consistent.
    """
    val = perc_str.strip().upper()
    if val in {"PA", "CR", "EX", "CX"}:
        return val, True, None
    if val == "UP":
        return "SP", True, 50.0
    if val.endswith("C") and len(val) > 1:
        num_c = pd.to_numeric(val[:-1], errors="coerce")
        return "PA", True, (float(num_c) if pd.notna(num_c) else 50.0)
    if re.match(r"^[0-9]+(?:\.[0-9]+)?S$", val):
        return "FS", False, float(val[:-1])
    if val == "FS":
        return "FS", False, None
    if val == "SF":
        return "SF", False, None
    if val in {"DE", "OS", "OSS", "INC", "LOA", "GIP"}:
        return val, False, None
    if val == "DPR":
        return "DPR", False, None
    if val in {"UF", "F", "AB"}:
        return "F", False, (0.0 if val in {"UF", "AB"} else None)

    num = pd.to_numeric(val, errors="coerce")
    if pd.notna(num):
        fnum = float(num)
        if fnum >= 50.0:
            return "PA", True, fnum
        return "F", False, fnum

    return val, False, None


def _extract_numeric_gpa_mark(perc_str: str) -> Optional[float]:
    """Return numeric mark if a course row contributes to CRS Term/Cum GPA, else None."""
    s = str(perc_str or "").strip().upper()
    if not s:
        return None
    if re.match(r"^[0-9]+(?:\.[0-9]+)?[SC]?$", s):
        num = pd.to_numeric(s.rstrip("SC"), errors="coerce")
        if pd.notna(num):
            return float(num)
    if s in {"UF", "AB"}:
        return 0.0
    return None


def parse_delta_dataframe(df: pd.DataFrame) -> List[Dict[str, str]]:
    """
    Parse an ACA52 / FEC delta DataFrame into normalized override dictionaries:
      [{"campus_id": ..., "course": ..., "old_grade": ..., "new_mark": ..., "doc_status": ..., "note": ...}, ...]
    Supports both the canonical 10-column ACA52 layout (Col B=Campus ID, Col F=Subject,
    Col G=Catalog Nbr, Col I=CurrentGrade, Col J=ACA52Change/Final Mark) and named columns.
    """
    if df is None or df.empty:
        return []

    raw_cols = [str(c or "").strip() for c in df.columns]
    low_cols = [c.lower() for c in raw_cols]

    def _find_col(candidates: List[str], default_idx: Optional[int] = None) -> Optional[int]:
        for cand in candidates:
            for idx, lc in enumerate(low_cols):
                if lc == cand or (len(cand) >= 5 and cand in lc):
                    return idx
        if default_idx is not None and default_idx < len(raw_cols):
            return default_idx
        return None

    cid_col = _find_col(["campus id", "campus_id", "campusid", "student number", "student_id"], 1)
    course_full_col = _find_col(["course code", "course_code", "course"], None)
    subj_col = _find_col(["subject", "subj"], 5 if course_full_col is None else None)
    cat_col = _find_col(["catalog nbr", "catalog", "cat nbr", "catalog_nbr"], 6 if course_full_col is None else None)
    old_col = _find_col(["currentgrade", "current grade", "old mark", "crs mark", "old_grade"], 8)
    new_col = _find_col(["aca52change", "aca52 change", "final mark", "new mark", "updated mark", "override", "new_mark"], 9)
    doc_col = _find_col(["aca52 status", "aca52_submitted", "doc status", "documentation", "submitted"], 10)
    note_col = _find_col(["reason", "notes", "comment", "comments", "explanation"], 11)

    cid_re = re.compile(r"^[A-Z]{6}[0-9]{3}$")
    course_re = re.compile(r"^[A-Z]{3}[0-9]{4}[A-Z]?$")
    entries: List[Dict[str, str]] = []

    for _, row in df.iterrows():
        vals = list(row.values)
        if cid_col is None or cid_col >= len(vals):
            continue
        cid = _clean_mark_token(vals[cid_col]).replace(" ", "")
        if not cid_re.match(cid) or cid == "ABCXYZ001":
            # Skip blank, header, or example placeholder rows
            continue

        ccode = ""
        if course_full_col is not None and course_full_col < len(vals):
            ccode = _clean_mark_token(vals[course_full_col]).replace(" ", "")
        if not ccode and subj_col is not None and subj_col < len(vals):
            subj = _clean_mark_token(vals[subj_col]).replace(" ", "")
            cat = _clean_mark_token(vals[cat_col]).replace(" ", "") if (cat_col is not None and cat_col < len(vals)) else ""
            ccode = f"{subj}{cat}"
        if not ccode or not course_re.match(ccode):
            continue

        new_mark = _clean_mark_token(vals[new_col]) if (new_col is not None and new_col < len(vals)) else ""
        if not new_mark:
            continue

        old_grade = _clean_mark_token(vals[old_col]) if (old_col is not None and old_col < len(vals)) else ""
        doc_status = str(vals[doc_col]).strip() if (doc_col is not None and doc_col < len(vals) and pd.notna(vals[doc_col])) else ""
        note_str = str(vals[note_col]).strip() if (note_col is not None and note_col < len(vals) and pd.notna(vals[note_col])) else ""

        entries.append({
            "campus_id": cid,
            "course": ccode,
            "old_grade": old_grade,
            "new_mark": new_mark,
            "doc_status": doc_status,
            "note": note_str,
        })

    return entries


def apply_delta_records(stinfo: List[StudentInfo], delta_entries: List[Dict[str, str]]) -> List[StudentInfo]:
    """
    Apply parsed ACA52/FEC delta entries onto `stinfo`, updating `srec` (`perc`, `symbol`, `cre`),
    recording audit metadata on `record['applied_deltas']`, and updating `ystats` (`TE`, `CE`, `Term`, `Cum`).
    """
    if not delta_entries:
        return stinfo

    try:
        from program_defs import COURSE_CREDITS as _COURSE_CREDITS
    except Exception:
        _COURSE_CREDITS = {}

    by_cid: Dict[str, List[Dict[str, str]]] = {}
    for d in delta_entries:
        cid = str(d.get("campus_id", "")).strip().upper()
        if cid:
            by_cid.setdefault(cid, []).append(d)

    for record in stinfo:
        student_id = str(record["sinfo"][1]).strip().upper()
        if student_id not in by_cid:
            continue

        srec_df: pd.DataFrame = record.get("srec", pd.DataFrame()).copy(deep=True)
        ystats_df: pd.DataFrame = record.get("ystats", pd.DataFrame()).copy(deep=True)
        cyear = int(ystats_df["yr"].max()) if (ystats_df is not None and not ystats_df.empty) else 2026

        # Snapshot pre-delta GPA points & credits per year so we can update ystats accurately
        pre_yr_stats: Dict[int, Tuple[float, float, float]] = {}
        if not srec_df.empty:
            for yr_val, grp in srec_df.groupby("yt"):
                pts, g_cr, e_cr = 0.0, 0.0, float(grp["cre"].sum())
                for _, gr in grp.iterrows():
                    nm = _extract_numeric_gpa_mark(str(gr["perc"]))
                    crt_v = float(gr["crt"])
                    if nm is not None and crt_v > 0:
                        pts += nm * crt_v
                        g_cr += crt_v
                pre_yr_stats[int(yr_val)] = (pts, g_cr, e_cr)

        applied_list: List[Dict[str, Any]] = list(record.get("applied_deltas", []))

        for item in by_cid[student_id]:
            ccode = str(item["course"]).strip().upper()
            newres_str = _clean_mark_token(item["new_mark"])
            if not ccode or not newres_str:
                continue

            new_sym, is_passing, _ = _derive_symbol_and_pass(newres_str)
            default_crt = float(_COURSE_CREDITS.get(ccode, _COURSE_CREDITS.get(ccode[:7], 16.0)))

            match_indices = srec_df[srec_df["course"].astype(str).str.contains(re.escape(ccode), na=False)].index if not srec_df.empty else []
            if len(match_indices) == 0:
                cre_val = default_crt if is_passing else 0.0
                crs_prev = "UNREG"
                target_yr = cyear
                new_row = pd.DataFrame([{
                    "course": ccode,
                    "yt": target_yr,
                    "perc": newres_str,
                    "symbol": new_sym,
                    "cre": cre_val,
                    "crt": default_crt,
                    "coursen": "ACA52 Added Course",
                }])
                srec_df = pd.concat([srec_df, new_row[srec_df.columns]], ignore_index=True)
            else:
                ii = max(match_indices)
                crs_prev = str(srec_df.loc[ii, "perc"]).strip() or str(srec_df.loc[ii, "symbol"]).strip() or "BLANK"
                target_yr = int(srec_df.loc[ii, "yt"])
                crt_existing = float(srec_df.loc[ii, "crt"])
                if crt_existing <= 0 and default_crt > 0:
                    crt_existing = default_crt
                    srec_df.loc[ii, "crt"] = crt_existing
                srec_df.loc[ii, "perc"] = newres_str
                if "symbol" in srec_df.columns:
                    srec_df.loc[ii, "symbol"] = new_sym
                srec_df.loc[ii, "cre"] = crt_existing if is_passing else 0.0

            applied_list.append({
                "course": ccode,
                "yt": target_yr,
                "crs_before": crs_prev,
                "sheet_old_grade": item.get("old_grade", ""),
                "new_mark": newres_str,
                "new_symbol": new_sym,
                "doc_status": item.get("doc_status", ""),
                "note": item.get("note", ""),
            })

        # Update ystats TE, CE, Term, Cum using exact credit-weighted mark deltas
        if ystats_df is not None and not ystats_df.empty and not srec_df.empty:
            post_yr_stats: Dict[int, Tuple[float, float, float]] = {}
            for yr_val, grp in srec_df.groupby("yt"):
                pts, g_cr, e_cr = 0.0, 0.0, float(grp["cre"].sum())
                for _, gr in grp.iterrows():
                    nm = _extract_numeric_gpa_mark(str(gr["perc"]))
                    crt_v = float(gr["crt"])
                    if nm is not None and crt_v > 0:
                        pts += nm * crt_v
                        g_cr += crt_v
                post_yr_stats[int(yr_val)] = (pts, g_cr, e_cr)

            cum_cre_delta = 0.0
            all_pts = 0.0
            all_gcr = 0.0
            seen_yrs: set = set()

            for r_idx in ystats_df.index:
                yr_i = int(ystats_df.loc[r_idx, "yr"])
                pre_pts, pre_gcr, pre_ecr = pre_yr_stats.get(yr_i, (0.0, 0.0, 0.0))
                post_pts, post_gcr, post_ecr = post_yr_stats.get(yr_i, (0.0, 0.0, 0.0))
                if yr_i not in seen_yrs:
                    seen_yrs.add(yr_i)
                    d_ecr = post_ecr - pre_ecr
                    cum_cre_delta += d_ecr
                    all_pts += post_pts
                    all_gcr += post_gcr
                    if abs(d_ecr) > 1e-6:
                        ystats_df.loc[r_idx, "TE"] = max(0.0, float(ystats_df.loc[r_idx, "TE"]) + d_ecr)
                    if abs(post_pts - pre_pts) > 1e-6 or abs(post_gcr - pre_gcr) > 1e-6:
                        ystats_df.loc[r_idx, "Term"] = round(post_pts / post_gcr, 2) if post_gcr > 0 else 0.0
                if abs(cum_cre_delta) > 1e-6:
                    ystats_df.loc[r_idx, "CE"] = max(0.0, float(ystats_df.loc[r_idx, "CE"]) + cum_cre_delta)
                if any(
                    abs(post_yr_stats.get(y, (0, 0, 0))[0] - pre_yr_stats.get(y, (0, 0, 0))[0]) > 1e-6
                    or abs(post_yr_stats.get(y, (0, 0, 0))[1] - pre_yr_stats.get(y, (0, 0, 0))[1]) > 1e-6
                    for y in seen_yrs
                ):
                    if all_gcr > 0:
                        new_cum = round(all_pts / all_gcr, 2)
                        ystats_df.loc[r_idx, "Cum"] = new_cum
                        ystats_df.loc[r_idx, "Wghtd"] = new_cum

        record["srec"] = srec_df
        record["ystats"] = ystats_df
        record["applied_deltas"] = applied_list

    return stinfo


def apply_update(stinfo, ufname):
    """
    Reads an ACA52 / FEC update Excel or CSV file and applies the new course results
    to the existing student records in `stinfo`.
    """
    if not ufname or not os.path.exists(ufname):
        print(f"Update file '{ufname}' not found or path is empty. Skipping update.")
        return stinfo

    try:
        if str(ufname).lower().endswith(".csv"):
            A = pd.read_csv(ufname)
        else:
            xl = pd.ExcelFile(ufname)
            sheet_to_use = xl.sheet_names[0]
            for sn in xl.sheet_names:
                if "instruction" not in sn.lower() and "legend" not in sn.lower():
                    sheet_to_use = sn
                    break
            A = xl.parse(sheet_to_use)
    except Exception as e:
        print(f"Error reading update file {ufname}: {e}")
        return stinfo

    entries = parse_delta_dataframe(A)
    return apply_delta_records(stinfo, entries)


def getcinfo(stinfo: Dict[int, StudentInfo], cinfo: Optional[CourseInfo] = None) -> CourseInfo:
    """
    Extracts unique course and credit information from all student records 
    and identifies courses with inconsistent credit counts.

    Args:
        stinfo (dict): The main dictionary holding all student records.
        cinfo (optional): Placeholder for general course info (not fully used here).

    Returns:
        dict: The updated cinfo (or a dictionary containing the extracted data).
    """
    
    all_srec_dataframes = []
    for record in stinfo:
        srec_df = record.get('srec')
        if isinstance(srec_df, pd.DataFrame) and not srec_df.empty:
            all_srec_dataframes.append(srec_df)

    if not all_srec_dataframes:  return []

    df = pd.concat(all_srec_dataframes, ignore_index=True)
    
    exclusion_values = {'CX', 'CR', 'EX'}
    perc_mask = ~df['perc'].isin(exclusion_values)
    length_mask = df['course'].astype(str).str.len() == 8
    df_filtered = df[perc_mask & length_mask].copy()

    unique_cols = ['course', 'yt', 'crt']
    df_filtered_unique = df_filtered.drop_duplicates(subset=unique_cols, keep='first')
    df_final = df_filtered_unique[unique_cols].copy()
    print(df_final)

    inconsistent_credits_check = df_final.groupby(['course']).agg(
        unique_credit_counts=('crt', 'nunique')
    ).reset_index()
    inconsistent_keys = inconsistent_credits_check.query('unique_credit_counts > 1')
    inconsistent_rows_credits = pd.merge(
        df_final, 
        inconsistent_keys[['course']], 
        on=['course'], 
        how='inner'
    ).sort_values(by=['course', 'yt', 'crt'])

    print("## Courses with Inconsistent Credit Counts ('crt') Across Years ##")
    print("These courses have the same code but were recorded with different credit values.")
    print(inconsistent_rows_credits)

    cinfo = df_final.values.tolist()
    return cinfo



if __name__ == '__main__':
    input_crs = "/Users/nicolls/proj/eleceng_matlab/feccheck/2024/CSV Electrical Engineering_20240214.csv"
    ufname = "/Users/nicolls/proj/eleceng/feccheck/fec2025_updates.xlsx"

    stinfo, cinfo = parsecrsinput(input_crs)
    stinfo2 = apply_update(stinfo, ufname)
    print(".")
