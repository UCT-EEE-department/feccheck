import pandas as pd
import numpy as np
from typing import Dict, Any, List, Tuple, Union, Optional

try:
    from openpyxl.comments import Comment
    from openpyxl.utils import get_column_letter
except ImportError:
    Comment = None  # type: ignore[assignment]
    get_column_letter = None  # type: ignore[assignment]

from program_defs import PROGRAM_SPECS, COURSE_EQUIVALENCIES, NON_CURRICULUM_COURSES
from crs_parser import parsecrsinput

StudentInfo = Dict[str, Union[Any, pd.DataFrame]]
InputType = Union[str, List[StudentInfo]]

EEE_PROGS = {'EB009', 'EB809', 'EB011', 'EB811', 'EB022', 'EB822'}

# Combined ODR academic/disciplinary standing codes when DJPP is on the current CRS row
DJPP_CODE_MAP = {
    'CONT': 'DJPC',
    'FECR': 'DJCR',
    'FECC': 'DJPF',
    'FECF': 'DJPM',
    'FECP': 'DJPB',
    'POTA': 'DJPH',
    'POTS': 'DJPJ',
    'QUAL': 'DJPQ',
    'QUAS': 'DJQS',
    'RENN': 'DJPR',
    'SUPP': 'DJPS',
    'LEAV': 'DJPL',
}

# Concatenated ODR Leave-of-Absence standing codes per ODR YEP Academic Standing Codes
LEAV_CODE_MAP = {
    'CONT': 'LCNT',
    'FECC': 'LFCC',
    'FECP': 'LECP',
    'FECR': 'LECR',
    'QUAL': 'LQUA',
    'RACC': 'LRCC',
    'RENN': 'LRNN',
    'SUPP': 'LSUP',
}
PRIOR_LOA_CODES = set(LEAV_CODE_MAP.values())

def is_completed_record(record: Dict[str, Any]) -> bool:
    """Return True if the CRS record is already marked Completed (this Term) with QUAL standing."""
    sinfo = record.get('sinfo') or []
    status_tag = str(sinfo[9]).strip().lower() if len(sinfo) > 9 else ''
    if 'completed' not in status_tag:
        return False
    ys = record.get('ystats')
    if ys is None or ys.empty:
        return False
    last_pcode = str(ys.iloc[-1].get('pcode', '')).strip().upper()
    return last_pcode == 'QUAL'


# Local change (Dec 2026): result symbols that count as a fail in the current year,
# from UCT's "Explanation of Codes and Symbols Used" (G26): F, FS->SF, A SF, UF SM,
# DPR, AB and INC count as fails; EXA converts to AB. Fred's check used only symbol F
# or mark UF, so an SF, AB, DPR or INC row was not listed as failed.
FAIL_SYMBOLS = {'F', 'SF', 'A SF', 'DPR', 'AB', 'INC', 'UF', 'SM', 'UF SM', 'EXA'}
NOT_FAILED_YET = {'FS', 'DE', 'OS', 'OSS', 'GIP', 'LOA', 'ATT', 'EXC'}


def current_year_failed_mask(srec_df, cyear):
    perc = srec_df['perc'].astype(str).str.strip().str.upper()
    sym = srec_df['symbol'].astype(str).str.strip().str.upper()
    num = pd.to_numeric(perc, errors='coerce')
    pending = sym.isin(NOT_FAILED_YET) | perc.isin(NOT_FAILED_YET) | perc.str.match(r'^[0-9.]+S$', na=False)
    failed = sym.isin(FAIL_SYMBOLS) | perc.isin(FAIL_SYMBOLS) | ((num < 50) & ~pending)
    return (srec_df['yt'] == cyear) & failed & ~pending

class FECCheck:
    def __init__(self, data_or_fname: InputType, ufname: Optional[str] = None, phase: str = 'eoy-exam', include_completed: bool = False):
        """
        FECCHECK: Construct FEC check object.
        Initializes the programme definitions and filters student records.
        """
        self.phase = phase
        self.include_completed = include_completed
        self.completed_excluded = 0
        self.pdefs: Dict[str, Any] = {}
        stinfo: List[Dict[str, Any]] = []

        if isinstance(data_or_fname, list):
            stinfo = data_or_fname
            cinfo = None

        elif isinstance(data_or_fname, str):
            crsfname = data_or_fname
            stinfo, cinfo = parsecrsinput(crsfname, ufname=ufname)

        if not stinfo:
            return
        
        # Filter out students where the srec element is empty
        stinfo = [record for record in stinfo if record.get('srec') is not None and (not isinstance(record.get('srec'), pd.DataFrame) or not record.get('srec').empty)]

        # Filter students whose current academic program (sinfo[3]) is in EEE
        eeflag = [s['sinfo'][3] in EEE_PROGS for s in stinfo]
        stinfo = [stinfo[i] for i, flag in enumerate(eeflag) if flag]

        # Exclude already-graduated "Completed (this Term)" QUAL records from active FEC cohorts unless requested
        if not include_completed:
            active_stinfo = []
            for s in stinfo:
                if is_completed_record(s):
                    self.completed_excluded += 1
                else:
                    active_stinfo.append(s)
            stinfo = active_stinfo

        self.stinfo = stinfo
        if not self.stinfo:  return

        # Programme definitions
        pgs = PROGRAM_SPECS
        for pg in pgs:
            cclist = list(pg.get('core', []))
            for item in pg.get('necore', []):  # add courses from necore
                cclist.extend(item[1:])
            for item in pg.get('cecore', []):  # add courses from cecore
                cclist.extend(item[1:])
            # Ensure only one canonical variant of the complementary/dynamics courses is in cclist for lookup
            if any(c in cclist for c in ['ASL1200S', 'AXL1200S']):
                if 'AXL1200S' in cclist: cclist.remove('AXL1200S')
                if 'ASL1200S' not in cclist: cclist.append('ASL1200S')
            if any(c in cclist for c in ['CON2026S', 'MEC2026S']):
                if 'MEC2026S' in cclist: cclist.remove('MEC2026S')
                if 'CON2026S' not in cclist: cclist.append('CON2026S')
            pg['cclist'] = sorted(list(set(cclist)))  # store unique
        cequivs = COURSE_EQUIVALENCIES
        pdefs = {'pgs': pgs, 'cequivs': cequivs, 'cinfo': cinfo}
        self.pdefs = pdefs


    def process(self, ofname: str):

        # Main process loop
        for i, strec in enumerate(self.stinfo):
            print(f"{strec['sinfo'][1]}")  # print campusid
            
            # Get conditional progressions
            cpcs = self.gencondprogs(strec)
            
            # Add to stinfo structure
            pcres = self.genfecdecision(strec)
            
            self.stinfo[i]['cpcs'] = cpcs
            self.stinfo[i]['pcres'] = pcres

        # Generaate output xlsx sheet
        self.writenotes(ofname)
        self.writesummarytable(self.stinfo, ofname, 'Summary')
        self.writeprogtable(self.stinfo, 'pcs_curr', ofname, 'Curr')
        self.writeprogtable(self.stinfo, 'pcs_pY', ofname, 'PY')
        self.writeprogtable(self.stinfo, 'pcs_pS2', ofname, 'PS2')
        self.writeprogtable(self.stinfo, 'pcs_pspremb', ofname, 'PsPremB')
        self.writeprogtable(self.stinfo, 'pcs_pspremw', ofname, 'PsPremW')
        self.writeprogtable(self.stinfo, 'pcs_fspremb', ofname, 'FsPremB')
        self.writeprogtable(self.stinfo, 'pcs_fsfrem', ofname, 'FsFrem')
        self.writeoutputtable(self.stinfo, ofname, 'Legacy')

    def _parse_crs_input(self, fname: str, maxrec: float) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Placeholder for reading the CRS input file."""
        # This function would be implemented externally to read and convert
        # the CRS data (likely CSV/TSV) into the stinfo and cinfo structures.
        return [], {}
    
    def genstrecp(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generate synthetic student record with all supps/DE/OSS passed (100% mark).
        This synthetic record is used to determine the BEST CASE progression (pcsp).
        """
        ystats_df = strec['ystats'].copy()
        srec_df = strec['srec'].copy()
        cyear = ystats_df['yr'].max()

        # Identify courses to change in current year: Supps, OSS, DE, OS
        srecr = srec_df['perc'].astype(str)
        pipS = srecr.str.contains(r'[0-9].*S', regex=True, na=False)
        pipOSS = srecr.str.contains('OSS', regex=False, na=False)
        pipDE = srecr == 'DE'
        pipOS = srecr == 'OS'
        
        pip = (srec_df['yt'] == cyear) & (pipS | pipOSS | pipDE | pipOS)

        # Modify: Set 'perc' to 'PA' and 'cre' (credits earned) to 'crt' (credit total)
        srec_df.loc[pip, 'perc'] = 'PA'
        srec_df.loc[pip, 'cre'] = srec_df.loc[pip, 'crt']

        # Simple update to ystats for credit totals
        numscr = srec_df.loc[pip, 'crt'].sum()
        ystats_df.iloc[-1, ystats_df.columns.get_loc('TE')] += numscr
        ystats_df.iloc[-1, ystats_df.columns.get_loc('CE')] += numscr
        
        # Simple addition to force vacwork passed (often required for QUAL)
        # Note: If these courses aren't already in the srec, we must append them.
        vac_courses = [('EEE1000X', cyear), ('EEE3000X', cyear)]
        
        for course_code, year in vac_courses:
            if not ((srec_df['course'] == course_code) & (srec_df['yt'] == year)).any():
                # Create a new row (using a structure that matches the DataFrame schema)
                new_row = {'course': course_code, 'yt': year, 'perc': 'PA', 'symbol': 'PA', 'cre': 0, 'crt': 0, 'title': 'Practical Training'}
                srec_df = pd.concat([srec_df, pd.DataFrame([new_row])], ignore_index=True)

        strecp = strec.copy()
        strecp['srec'] = srec_df
        strecp['ystats'] = ystats_df
        return strecp
    


    # NOTE: These methods belong within the FECCheck class

    def gencondprogs(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """Generates conditional progression outcomes for various scenarios."""

        #if strec['sinfo'][1]=='STMKAY002':  print('hehre')
        
        # Current progression
        pcs_curr = self.getprogressioninfo(strec)
        
        # Progression assuming all courses in current year passed (100% mark implied by PA/UP)
        strec_pY = self.flagyearpassed(strec)
        pcs_pY = self.getprogressioninfo(strec_pY)
        
        # Progression assuming all S2 courses in current year passed
        strec_pS2 = self.flagsem2passed(strec)
        pcs_pS2 = self.getprogressioninfo(strec_pS2)
        
        # Supps passed OS/DE 100% and rest in current year passed 100% (Best Case)
        strec_ps = self.flagsuppspassed(strec) # supps passed at 50%
        strec_psvp = self.flagvacworkpassed(strec_ps)
        strec_pspremb = self.flagpassedwithmark(strec_psvp, {'', 'OS', 'DE'}, 100)
        pcs_pspremb = self.getprogressioninfo(strec_pspremb)
        
        # Supps passed OS/DE 50% and rest in current year passed 50% (Worst Case Pass)
        strec_ps = self.flagsuppspassed(strec) # supps passed at 50%
        strec_pspremw = self.flagpassedwithmark(strec_ps, {'', 'OS', 'DE'}, 50)
        pcs_pspremw = self.getprogressioninfo(strec_pspremw)
        
        # Supps failed OS/DE UF and rest in current year passed 100%
        strec_fs = self.flagsuppsfailed(strec)
        strec_fsde = self.flagfaileduf(strec_fs, {'OS', 'DE'}) # Set OS/DE to UF
        strec_fspremb = self.flagpassedwithmark(strec_fsde, {''}, 100) # Pass remaining non-OS/DE
        pcs_fspremb = self.getprogressioninfo(strec_fspremb)

        # Supps failed OS/DE UF and rest in year failed UF
        strec_fs = self.flagsuppsfailed(strec)
        strec_fsde = self.flagfaileduf(strec_fs, {'OS', 'DE'}) # Set OS/DE to UF
        strec_fsfrem = self.flagfaileduf(strec_fsde, {''})
        pcs_fsfrem = self.getprogressioninfo(strec_fsfrem)
        
        # Store instances
        cpcs = {
            'pcs_curr': pcs_curr,
            'pcs_pY': pcs_pY,
            'pcs_pS2': pcs_pS2,
            'pcs_pspremb': pcs_pspremb,
            'pcs_pspremw': pcs_pspremw,
            'pcs_fspremb': pcs_fspremb,
            'pcs_fsfrem': pcs_fsfrem
        }
        return cpcs

    # ----------------------------------------------------------------
    #   Generate synthetic records for various scenarios
    # ----------------------------------------------------------------

    @staticmethod
    def _one_project_pass(srec_df, pip):
        """Local change: pass at most one EEE4022 row in a scenario.
        An EEE4022F that is not complete (GIP or not passed) and the
        EEE4022S that continues it can both sit in the current year;
        passing both would count the 40-credit project twice. Keep a row
        already passed, else the last (S) row."""
        proj = pip & srec_df['course'].astype(str).str.contains('EEE4022', na=False)
        if proj.sum() <= 1:
            return pip
        pip = pip.copy()
        recs = srec_df['perc'].astype(str)
        already = proj & ((pd.to_numeric(recs, errors='coerce') >= 50) | recs.isin(['PA', 'UP', '50C']))
        keep = already[already].index[-1] if already.any() else proj[proj].index[-1]
        pip.loc[proj & (pip.index != keep)] = False
        return pip

    def flagyearpassed(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """All courses for current year PA (Pass)"""
        srec_df = strec['srec'].copy(deep=True)

        cyear = strec['ystats']['yr'].max()
        # Courses cancelled under a leave of absence (LOA) cannot be passed
        pip = (srec_df['yt'] == cyear) & (srec_df['symbol'].astype(str).str.strip() != 'LOA')
        pip = self._one_project_pass(srec_df, pip)
        
        srec_df.loc[pip, 'perc'] = 'PA'
        srec_df.loc[pip, 'symbol'] = 'PA'
        srec_df.loc[pip, 'cre'] = srec_df.loc[pip, 'crt']
        
        strecp = strec.copy() 
        strecp['srec'] = srec_df
        return strecp

    def flagsem2passed(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """All S2 courses for current year PA (Pass)"""
        srec_df = strec['srec'].copy(deep=True)
        
        cyear = strec['ystats']['yr'].max()
        pip = srec_df['yt'] == cyear
        course_suffixes = srec_df['course'].str[7]
        pip = pip & course_suffixes.isin(['S', 'C']) & (srec_df['symbol'].astype(str).str.strip() != 'LOA')
        pip = self._one_project_pass(srec_df, pip)
        
        srec_df.loc[pip, 'perc'] = 'PA'
        srec_df.loc[pip, 'symbol'] = 'PA'
        srec_df.loc[pip, 'cre'] = srec_df.loc[pip, 'crt']
        
        strecp = strec.copy()
        strecp['srec'] = srec_df
        return strecp

    def flagsuppspassed(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """All supps passed for current year (at 50% mark)"""
        srec_df = strec['srec'].copy(deep=True) 
        ystats_df = strec['ystats'].copy(deep=True)
        
        # Supps for year
        cyear = strec['ystats']['yr'].max()
        ia = (srec_df['yt'] == cyear) & (srec_df['symbol'] == 'FS')
        if not ia.any():
            return strec.copy()
    
        crsv = srec_df.loc[ia, 'crt']  # credits
        
        # Original mark (stripping 'S' if present)
        ressv_str = srec_df.loc[ia, 'perc'].str.rstrip('S')
        try:
            psv_orig = pd.to_numeric(ressv_str)
        except:
            psv_orig = 49  # no idea what to do here
        
        # New mark: 50% (standard pass mark for a supp)
        mark_new = 50
        
        # --- Update srec (course record) ---
        srec_df.loc[ia, 'perc'] = 'UP' # Unofficial Pass (Supp)
        srec_df.loc[ia, 'symbol'] = 'SP' # Supp Pass
        srec_df.loc[ia, 'cre'] = srec_df.loc[ia, 'crt'] # Earned full credits
        
        # --- Update ystats (GPA/Credit record) ---
        
        # Find the row index (ri) corresponding to the start of the current year (Term 1)
        ri = ystats_df[ystats_df['yr'] == cyear].index.min()
        
        # Term GPA Update
        G_term = ystats_df.loc[ri, 'Term'] # weighted GPA for term
        W_term_orig = ystats_df.loc[ri, 'TE'] # Term Credit Total (TE)
        
        # The MATLAB logic: G_new = (G_orig * W_orig - sum(crsv * psv_orig) + sum(crsv * mark_new)) / (W_orig)
        # However, the MATLAB code for W is incorrect: W = ystats{ri,{'TE'}} + sum(crsv);
        # A more standard weighted average update (assuming TE is already total credits for the term *including* failed ones):
        # The change in cumulative grade points (CGP): sum(crsv * (mark_new - psv_orig))
        
        # MATLAB Term Fix (replicated):
        W_term_new = W_term_orig + crsv.sum()
        if W_term_new != 0:
            G_term_new = (W_term_orig * G_term - (crsv * psv_orig).sum() + (crsv * mark_new).sum()) / W_term_new
        else:
            G_term_new = 0.0
        ystats_df.loc[ri, 'Term'] = G_term_new
        ystats_df.loc[ri, 'TE'] = W_term_new
        
        # Cumulative GPA Fix (for first entry of the year)
        G_cum = ystats_df.loc[ri, 'Cum']
        W_cum_orig = ystats_df.loc[ri, 'CE'] # Cumulative Credit Total (CE)
        
        # MATLAB Cumulative Fix (replicated):
        W_cum_new = W_cum_orig + crsv.sum()
        if W_cum_new != 0:
            G_cum_new = (W_cum_orig * G_cum - (crsv * psv_orig).sum() + (crsv * mark_new).sum()) / W_cum_new
        else:
            G_cum_new = 0.0
        ystats_df.loc[ri, 'Cum'] = G_cum_new
        ystats_df.loc[ri, 'CE'] = W_cum_new
        
        # Propagate change forward if required (i.e., if there is a Term 2 entry)
        rv = ystats_df[ystats_df['yr'] == cyear].index
        if len(rv) == 2:
            # Term 2 entry is rv[1]
            ri_t2 = rv[1]
            G_t2 = ystats_df.loc[ri_t2, 'Term']
            W_t2 = ystats_df.loc[ri_t2, 'TE']
            
            # New cumulative CGP: (CE_T1_new * Cum_T1_new) + (TE_T2_orig * Term_T2_orig)
            cs_new = ystats_df.loc[ri, 'CE'] * ystats_df.loc[ri, 'Cum'] + W_t2 * G_t2
            
            # New cumulative denominator
            W_cum_t2_new = ystats_df.loc[ri, 'CE'] + W_t2
            
            if W_cum_t2_new != 0:
                ystats_df.loc[ri_t2, 'Cum'] = cs_new / W_cum_t2_new
            else:
                ystats_df.loc[ri_t2, 'Cum'] = 0.0
            ystats_df.loc[ri_t2, 'CE'] = W_cum_t2_new # Must also update CE for Term 2 entry

        strecp = strec.copy()
        strecp['ystats'] = ystats_df
        strecp['srec'] = srec_df
        return strecp

    def flagsuppsfailed(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """All supps failed for current year (Symbol set to SF)."""
        srec_df = strec['srec'].copy(deep=True)
        
        # Supps for year: Symbol is 'FS' (Fail-Supp eligible)
        cyear = strec['ystats']['yr'].max()
        ia = (srec_df['yt'] == cyear) & (srec_df['symbol'] == 'FS')
        
        if ia.any():
            # Strip the 'S' off the percentage/result code (e.g., '45S' -> '45')
            srec_df.loc[ia, 'perc'] = srec_df.loc[ia, 'perc'].str.replace('S', '', regex=False)
            srec_df.loc[ia, 'symbol'] = 'SF' # Supp Fail
            # Credits earned ('cre') remains 0 for fails

        strecp = strec.copy()
        strecp['srec'] = srec_df
        return strecp

    def flagpassedwithmark(self, strec: Dict[str, Any], cvalc: List[str], mark: int) -> Dict[str, Any]:
        """Replace matching course codes (cvalc) with 'mark' in current year."""
        srec_df = strec['srec'].copy(deep=True)
        ystats_df = strec['ystats'].copy(deep=True)
        
        # Entries to change: Current year and 'perc' value in the target list
        cyear = strec['ystats']['yr'].max()
        ia = (srec_df['yt'] == cyear) & (srec_df['perc'].isin(cvalc))
        if not ia.any():
            return strec.copy()
        
        # Credits and marks for the change
        crsv = srec_df.loc[ia, 'crt']
        psv = mark * np.ones(crsv.shape)
        
        # --- Update srec (course record) ---
        srec_df.loc[ia, 'perc'] = str(mark)
        srec_df.loc[ia, 'symbol'] = 'PA'
        srec_df.loc[ia, 'cre'] = srec_df.loc[ia, 'crt']
        
        # --- Update ystats (GPA/Credit record) ---
        
        # Find the row index (ri) corresponding to the start of the current year (Term 1)
        ri = ystats_df[ystats_df['yr'] == cyear].index.min()
        
        # Term GPA Update
        G_term = ystats_df.loc[ri, 'Term']
        W_term_orig = ystats_df.loc[ri, 'TE']
        
        W_term_new = W_term_orig + crsv.sum()
        if W_term_new != 0:
            G_term_new = (W_term_orig * G_term + (crsv * psv).sum()) / W_term_new
        else:
            G_term_new = 0.0
        ystats_df.loc[ri, 'Term'] = G_term_new
        ystats_df.loc[ri, 'TE'] = W_term_new

        # Cumulative GPA Fix (for first entry of the year)
        G_cum = ystats_df.loc[ri, 'Cum']
        W_cum_orig = ystats_df.loc[ri, 'CE']
        
        W_cum_new = W_cum_orig + crsv.sum()
        if W_cum_new != 0:
            G_cum_new = (W_cum_orig * G_cum + (crsv * psv).sum()) / W_cum_new
        else:
            G_cum_new = 0.0
        ystats_df.loc[ri, 'Cum'] = G_cum_new
        ystats_df.loc[ri, 'CE'] = W_cum_new

        # Propagate change forward if required (Term 2 entry)
        rv = ystats_df[ystats_df['yr'] == cyear].index
        if len(rv) == 2:
            ri_t2 = rv[1]
            G_t2 = ystats_df.loc[ri_t2, 'Term']
            W_t2 = ystats_df.loc[ri_t2, 'TE']
            
            cs_new = ystats_df.loc[ri, 'CE'] * ystats_df.loc[ri, 'Cum'] + W_t2 * G_t2
            W_cum_t2_new = ystats_df.loc[ri, 'CE'] + W_t2
            
            if W_cum_t2_new != 0:
                ystats_df.loc[ri_t2, 'Cum'] = cs_new / W_cum_t2_new
            else:
                ystats_df.loc[ri_t2, 'Cum'] = 0.0
            ystats_df.loc[ri_t2, 'CE'] = W_cum_t2_new

        strecp = strec.copy()
        strecp['ystats'] = ystats_df
        strecp['srec'] = srec_df
        return strecp

    def flagfaileduf(self, strec: Dict[str, Any], cvalc: List[str]) -> Dict[str, Any]:
        """Replace matching course codes (cvalc) with 'UF' (Ungraded Fail) in current year."""
        srec_df = strec['srec'].copy(deep=True)
        
        # Entries to change
        cyear = strec['ystats']['yr'].max()
        ia = (srec_df['yt'] == cyear) & (srec_df['perc'].isin(cvalc))
        
        srec_df.loc[ia, 'perc'] = 'UF'
        srec_df.loc[ia, 'symbol'] = 'F' # Assuming UF implies a fail symbol
        srec_df.loc[ia, 'cre'] = 0 # Earned credits is zero
        
        strecp = strec.copy()
        strecp['srec'] = srec_df
        return strecp
    
    def flagvacworkpassed(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        # Flag vacwork passed, appending if necessary
        srec_df = strec['srec'].copy(deep=True)
        
        vac_courses = ['EEE1000X', 'EEE3000X']
        current_year = srec_df['yt'].max() 
        new_rows_to_add = []
        courses_updated = []
        
        for course_code in vac_courses:
            course_mask = (srec_df['course'] == course_code) & (srec_df['yt'] == current_year)
        
            if course_mask.any():
                srec_df.loc[course_mask, 'perc'] = 'PA'
                srec_df.loc[course_mask, 'symbol'] = 'PA'
                courses_updated.append(course_code)
                
            else:
                is_passed_anywhere = (srec_df['course'] == course_code) & (srec_df['perc'] == 'PA')
                
                if not is_passed_anywhere.any():
                    new_record = {
                        'course': course_code, 
                        'yt': current_year, 
                        'perc': 'PA', 
                        'symbol': 'PA', 
                        'cre': 0.0, 
                        'crt': 0.0, 
                        'coursen': 'Practical Training'
                    }
                    new_rows_to_add.append(new_record)


        if new_rows_to_add:
            new_df = pd.DataFrame(new_rows_to_add)
            final_cols = list(srec_df.columns)
            srec_df = pd.concat([srec_df, new_df[final_cols]], ignore_index=True)
            #print(f"Appended 'PA' status for {len(new_rows_to_add)} vacation work courses.")
        if courses_updated:
            pass
            #print(f"Updated existing records in the current year to 'PA' for {', '.join(courses_updated)}.")
        
        strecp = strec.copy()
        strecp['srec'] = srec_df
        return strecp
    
    # ----------------------------------------------------------------
    #   Utilities to identify student status
    # ----------------------------------------------------------------
    def vacworkpassed(self, srec_df: pd.DataFrame) -> bool:
        """Vacation work passed?"""
        # Checks if EEE1000X and EEE3000X are passed ('PA')
        courses_to_check = ['EEE1000X', 'EEE3000X']
        
        for course in courses_to_check:
            ii = srec_df[srec_df['course'].str.contains(course, na=False)]
            # If the course is in the record, check if it was ever marked 'PA'
            if not ii.empty and not (ii['perc'] == 'PA').any():
                return False
        return True

    def aspectstudent(self, strec: Dict[str, Any]) -> bool:
        """Student on aspect if now or ever on aspect programme code (8 in 3rd position)."""
        preg = strec['ystats']['preg']
        aspect = (preg.str[2] == '8').any()
        
        return aspect

    def credpassed(self, strec: Dict[str, Any], cyear: int) -> float:
        """Calculate total credits passed for a specific year."""
        srec_df: pd.DataFrame = strec['srec']
        
        # Passed indicators: mark >= 50 OR is 'PA'/'UP'/'50C'
        srecr = srec_df['perc'].astype(str)
        pip50 = pd.to_numeric(srecr, errors='coerce') >= 50
        pipPA = srecr == 'PA'
        pipUP = srecr == 'UP'
        pipCon = srecr == '50C'
        
        pip = pip50 | pipPA | pipUP | pipCon
        is_recognised = ~srec_df['course'].astype(str).str.strip().isin(NON_CURRICULUM_COURSES)
        
        # Sum credits earned (cre) for the target year (cyear), excluding non-curriculum courses
        crp = srec_df[(srec_df['yt'] == cyear) & pip & is_recognised]['cre'].sum()
        return crp

    def getsrecp(self, srec_df: pd.DataFrame) -> Tuple[pd.DataFrame, np.ndarray]:
        """Flags for courses passed and returns passed records (srecp) and index map (pipmap)."""
        
        srecr = srec_df['perc'].astype(str)
        pip50 = pd.to_numeric(srecr, errors='coerce') >= 50
        pipPA = srecr == 'PA'
        pipUP = srecr == 'UP'
        pipCon = srecr == '50C'
        pipCX = srecr == 'CX'
        pipEX = srecr == 'EX'
        pipCR = srecr == 'CR'
        
        # Courses in record passed
        pip = pip50 | pipPA | pipUP | pipCon | pipCX | pipEX | pipCR
        
        # pipmap: 1-based index (for MATLAB compatibility, but we'll use 0-based index here)
        pipmap = srec_df.index[pip].values + 1
        srecp_df = srec_df[pip]  # passed
        
        return srecp_df, pipmap

    def getqualinfo(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """Gathers all information required to check for qualification."""
        ystats_df = strec['ystats']
        srec_df = strec['srec']
        
        # Aspect
        aspect = self.aspectstudent(strec)
        
        # Certificate for core completed
        tcert = self.gentcert(strec)
        
        # Identify years registered in EEE
        ia = ystats_df['preg'].isin(EEE_PROGS)
        eee_years = ystats_df[ia]['yr'].unique()
        
        # Credits count if taken during EEE years and recognised for the degree
        is_ee_year = srec_df['yt'].isin(eee_years)
        is_recognised = ~srec_df['course'].astype(str).str.strip().isin(NON_CURRICULUM_COURSES)
        
        # Total credits passed towards current degree
        totalcr = srec_df.loc[is_ee_year & is_recognised, 'cre'].sum()
        
        # GPA
        fyreg = ystats_df['yr'].min()
        wgpa = ystats_df.iloc[-1]['Wghtd'] # weighted GPA
        cgpa = ystats_df.iloc[-1]['Cum'] # cumulative GPA
        
        gpa = cgpa
        if fyreg < 2016:
            gpa = wgpa

        # Number of credits in curriculum for student
        yfdreg = self.firstdeptreg(strec)
        if yfdreg>=2025:  rcurcr = 560
        else:  rcurcr = 576
            
        # Duration
        cyear = ystats_df['yr'].max()
        
        # Number of years registered in department (eedur)
        ia = ystats_df['preg'].isin(EEE_PROGS)
        eeyrs = ystats_df[ia]['yr']
        eedur = eeyrs.nunique()
        
        # Get 4022 pass mark
        res4022 = -1
        # Passed indicators
        srecr = srec_df['perc'].astype(str)
        pip50 = pd.to_numeric(srecr, errors='coerce') >= 50
        pipPA = srecr == 'PA'
        pipUP = srecr == 'UP'
        pipCon = srecr == '50C'
        pip = pip50 | pipPA | pipUP | pipCon
        
        ii = srec_df['course'].str.contains('EEE4022', na=False) & pip
        
        if ii.sum() == 1:
            res4022 = pd.to_numeric(srec_df[ii]['perc'].iloc[0], errors='coerce')
        elif ii.sum() > 1:
            # Local change: use the best passing mark (was left at -1)
            res4022 = pd.to_numeric(srec_df[ii]['perc'], errors='coerce').max()
        
        # Return object with results
        qres = {
            'aspect': aspect,
            'tcert': tcert,
            'rcurcr': rcurcr,
            'totalcr': totalcr,
            'gpa': gpa,
            'eedur': eedur,
            'res4022': res4022
        }
        return qres
    

    # NOTE: These methods belong within the FECCheck class

    # ----------------------------------------------------------------
    #   Utilities to support getprogressioninfo()
    # ----------------------------------------------------------------
    
    def isqual(self, qres: Dict[str, Any]) -> Tuple[bool, str]:
        """Student is qualifier (and honours)?"""
        qualf = False
        hons = ''
        
        tcert_df: pd.DataFrame = qres.get('tcert')
        
        # Return if not qualifier
        # 1. Not all core requirements satisfied (tcert.Sat is False for any row)
        # 2. Total credits passed is less than rcurcr
        if tcert_df is None or not tcert_df['Sat'].all() or qres['totalcr'] < qres['rcurcr']:
            return qualf, hons
            
        qualf = True
        
        # Required minimum time for honours
        mtime = 5 if qres['aspect'] else 4
        
        # First class honours
        gpa_rounded = round(qres['gpa'])
        if gpa_rounded >= 75 and qres['res4022'] >= 75 and qres['eedur'] <= mtime:
            hons = 'FCH'
            return qualf, hons
            
        # Honours
        if gpa_rounded >= 65 and qres['res4022'] >= 60 and qres['eedur'] <= mtime:
            hons = 'HONS'
            return qualf, hons
            
        return qualf, hons
    
    def getnumstrikes(self, strec: Dict[str, Any]) -> int:
        """Calculate number of previous progression defaults."""
        ystats_df: pd.DataFrame = strec.get('ystats')
        if ystats_df is None or ystats_df.empty: return 0
        
        STRIKE_CODES = {'FECR', 'RACC', 'RENN', 'LECR', 'LRCC', 'LRNN', 'DJCR', 'DJPN', 'DJPR', 'RUSR'}
        
        ia = ystats_df['preg'].isin(EEE_PROGS)
        
        ee_ystats = ystats_df[ia]
        ib = ee_ystats['pcode'].isin(STRIKE_CODES)
        
        num = ib.sum()
        return int(num)
        
    def transferstudent(self, strec: Dict[str, Any]) -> int:
        """Student transferred into department? (0 no, 1 internal, 2 external, 3 problem)"""
        tfer = -1
        srec_df: pd.DataFrame = strec.get('srec')
        ystats_df: pd.DataFrame = strec.get('ystats')
        
        if srec_df is None or ystats_df is None or ystats_df.empty: return -1
        if ystats_df.iloc[-1]['preg'] not in EEE_PROGS:  return -1  # not currently in EEE

        eee_reg_mask = ystats_df['preg'].isin(EEE_PROGS)
        eee_registrations = ystats_df[eee_reg_mask]
        first_eee_index = eee_registrations.index.min()
        last_eee_index = eee_registrations.index.max()
        middle_registrations = ystats_df.loc[first_eee_index:last_eee_index]

        # Student left department then returned?
        if not middle_registrations['preg'].isin(EEE_PROGS).all():
            return 3 
        
        # Started at UCT in different department
        is_internal_transfer = (eee_registrations['yr'].min() > ystats_df['yr'].min())
        if is_internal_transfer:
            return 1
        
        # External transfers have block credits ('CR', 'CX', 'EX') in first year at UCT
        first_eee_year = eee_registrations['yr'].min()
        srec_first_year = srec_df[srec_df['yt'] == first_eee_year]
        if srec_first_year['perc'].isin(['CR', 'CX', 'EX']).any():
            return 2
        
        # First registration is EEE and no transfer detected
        return 0
        
    def onesemesterreg(self, strec: Dict[str, Any]) -> bool:
        """Current registration for single semester? (Semester 1 only or Semester 2 only)"""
        srec_df: pd.DataFrame = strec.get('srec')
        ystats_df: pd.DataFrame = strec.get('ystats')
        
        if srec_df is None or ystats_df is None or ystats_df.empty: return False
        
        cyear = ystats_df['yr'].max()
        s_cy = srec_df[srec_df['yt'] == cyear]
        if s_cy.empty: return False
        # Ignore LOA-cancelled courses and 0-credit practical training when detecting active single-semester reg
        s_active = s_cy[(s_cy['symbol'].astype(str).str.strip() != 'LOA') & (~s_cy['course'].isin(['EEE1000X', 'EEE3000X']))]
        lycreg = s_active['course'] if not s_active.empty else s_cy['course']
        if lycreg.empty: return False
        
        # Extract the 8th character (index 7) of the course code for the suffix
        csuff = lycreg.str[7]
        
        fflag = csuff.isin(['F', 'A']).any() # F = Sem 1, A = Full Year
        sflag = csuff.isin(['S', 'C']).any() # S = Sem 2, C = Full Year
        wflag = csuff.isin(['W']).any() # Winter Term
        
        # Single semester registration logic
        if (fflag and not sflag and not wflag) or (not fflag and sflag and not wflag):
            return True
            
        return False
    
    def firstdeptreg(self, strec: Dict[str, Any]) -> int:
        ystats_df: pd.DataFrame = strec.get('ystats')

        ia = ystats_df['preg'].isin(EEE_PROGS)
        ee_registrations = ystats_df[ia]
        yfdreg = ee_registrations['yr'].min()
        
        return yfdreg
    
    def firstdeptprogcode(self, strec: Dict[str, Any]) -> str:
        ystats_df: pd.DataFrame = strec.get('ystats')

        ia = ystats_df['preg'].isin(EEE_PROGS)
        ee_registrations = ystats_df[ia]
        first_year = ee_registrations['yr'].min()
        ri = ystats_df[ystats_df['yr'] == first_year].index.min()
        first_pcode = ystats_df.loc[ri, 'pcode']
        
        return str(first_pcode)
    
    def unbrokendeptreg(self, strec: Dict[str, Any]) -> bool:
        ystats_df: pd.DataFrame = strec.get('ystats')

        ia = ystats_df['preg'].isin(EEE_PROGS)
        ee_registrations = ystats_df[ia].copy()
        reg_years = ee_registrations['yr'].unique()
        year_diffs = np.diff(reg_years)
        is_unbroken = (year_diffs == 1).all()

        return is_unbroken
    
    def unbrokendeptregdur(self, strec: Dict[str, Any]) -> int:
        ystats_df: pd.DataFrame = strec.get('ystats')

        ia = ystats_df['preg'].isin(EEE_PROGS)
        ee_registrations = ystats_df[ia].copy()
        years = ee_registrations['yr'].dropna().unique().astype(int)
        years.sort()
        
        current_year = years[-1]
        duration = 0
        for year in reversed(years):
            expected_year = current_year - duration
            
            if year == expected_year:  duration += 1
            else:  break
            
        return duration
        
    # ----------------------------------------------------------------
    #   Primary method for determining progression
    # ----------------------------------------------------------------
    
    def getprogressioninfo(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """Core logic for determining the student's progression status."""

        ystats_df = strec['ystats']
        srec_df = strec['srec']
        cyear = ystats_df['yr'].max()

        #if strec['sinfo'][1]=='STMKAY002':  print('hehre')

        # Important student info
        aspect = self.aspectstudent(strec)
        tfer = self.transferstudent(strec)
        nstrikes = self.getnumstrikes(strec)
        yfreg = ystats_df['yr'].min()  # first UCT registration
        yfdreg = self.firstdeptreg(strec)  # first departmental registration
        ubdreg = self.unbrokendeptreg(strec)
        ssreg = self.onesemesterreg(strec)
        
        leavf = False
        if strec.get('leavmess'):
            leavf = True
            
        # Get qualifier status and stats
        qres = self.getqualinfo(strec)
        qualf, hons = self.isqual(qres)
        eedur = qres['eedur']
        ubdrdur = self.unbrokendeptregdur(strec)

        # First progression code in department
        fdpcode = self.firstdeptprogcode(strec) 
        
        # Previous progression code
        lpcode = 'NONE'
        prev_year_stats = ystats_df[ystats_df['yr'] == cyear - 1]
        if not prev_year_stats.empty:
            lpcode = prev_year_stats.iloc[0]['pcode']
            
        # Credits earned in current and previous year
        ccrp = self.credpassed(strec, cyear)
        lcrp = self.credpassed(strec, cyear - 1)
        
        # Calculate N+1 and N+2 credit requirements
        N = 5 if aspect else 4
        creds_needed = max(0, qres['rcurcr'] - qres['totalcr'])
        
        # N+1
        rem_years_np1 = (N + 1) - eedur
        if rem_years_np1 > 0:
            np1crpy = round(creds_needed / rem_years_np1, 1)
        else:
            np1crpy = 9999.0 if creds_needed > 0 else 0.0
            
        # N+2
        rem_years_np2 = (N + 2) - eedur
        if rem_years_np2 > 0:
            np2crpy = round(creds_needed / rem_years_np2, 1)
        else:
            np2crpy = 9999.0 if creds_needed > 0 else 0.0

        # Calculate estimated AYOS
        expected_duration = 5 if aspect else 4
        credits_per_year = qres['rcurcr'] / expected_duration
        years_to_finish = int(np.ceil(creds_needed / credits_per_year)) if credits_per_year > 0 else 0
        est_ayos = max(1, min(4, 5 - years_to_finish))

        # Limits for decisions
        # Define thresholds for Normal (4-year) versus Aspect (5-year) students
        if not aspect:
            ret_limit = 116 if qres['rcurcr'] >= 576 else 112
            limits = {
                'FU_RENN': 66,
                'FU_FECR': 96,
                'TU_FECR': 96,
                'RET_FECR': ret_limit,
            }
        else:
            ret_limit = 96 if qres['rcurcr'] >= 576 else 92
            limits = {
                'FU_RENN': 48,   # First year entering RENN limit
                'FU_FECR': 60,   # First year entering FECR limit
                'TU_FECR': 60,   # First year transferee FECR limit
                'RET_FECR': ret_limit,  # Returning FECR limit
            }

        last_pcode_up = str(ystats_df.iloc[-1].get('pcode', '')).strip().upper() if (ystats_df is not None and not ystats_df.empty) else ''
        rloa_single_sem = (last_pcode_up == 'RLOA') and ssreg
        if rloa_single_sem:
            limits = {k: v * 0.5 for k, v in limits.items()}

        # Check if the only unsatisfied requirements are EEE1000X and/or EEE3000X
        is_quas_practical = False
        quas_hons = ''
        tcert_df = qres.get('tcert')
        if tcert_df is not None:
            unsat_reqs = tcert_df[~tcert_df['Sat']]['Req'].tolist()
            if unsat_reqs and all(r in ['EEE1000X', 'EEE3000X'] for r in unsat_reqs):
                if qres['totalcr'] >= qres['rcurcr']:
                    qres_copy = qres.copy()
                    tcert_copy = tcert_df.copy()
                    tcert_copy.loc[tcert_copy['Req'].isin(['EEE1000X', 'EEE3000X']), 'Sat'] = True
                    qres_copy['tcert'] = tcert_copy
                    _, quas_hons = self.isqual(qres_copy)
                    is_quas_practical = True

        # Progression code decision tree
        pc = 'CONT' # Default to CONT
        pmess = ''
        
        if qualf:
            pc = 'QUAL'
            pmess = hons
        elif is_quas_practical:
            pc = 'QUAS'
            pmess = f"Outstanding Practical Training; {quas_hons}" if quas_hons else "Outstanding Practical Training"
        elif leavf:
            last_pcode_up = str(ystats_df.iloc[-1].get('pcode', '')).strip().upper() if (ystats_df is not None and not ystats_df.empty) else ''
            if last_pcode_up in PRIOR_LOA_CODES:
                pc = last_pcode_up
                pmess = f"Prior {last_pcode_up}; {strec['leavmess']}"
            else:
                # Check if student attempted non-LOA courses in current year (e.g. Sem 1 before Sem 2 LOA)
                s_cyear = srec_df[srec_df['yt'] == cyear] if not srec_df.empty else srec_df
                non_loa = s_cyear[(s_cyear['symbol'].astype(str).str.strip() != 'LOA') & (~s_cyear['course'].isin(['EEE1000X', 'EEE3000X']))] if not s_cyear.empty else s_cyear
                if non_loa.empty:
                    pc = 'LCNT'
                    pmess = f"Full-year / prior-reg LOA ({strec['leavmess']})"
                else:
                    # Pro-rata 0.5x threshold for single-semester assessment before S2 LOA
                    if yfreg == cyear:
                        r_lim, f_lim = limits['FU_RENN'] * 0.5, limits['FU_FECR'] * 0.5
                        if ccrp < r_lim:
                            base_pc, pmess = 'RENN', f"{ccrp:.0f}<{r_lim:.0f} (S1 pro-rata, first year; {strec['leavmess']})"
                        elif ccrp < f_lim:
                            base_pc, pmess = 'FECR', f"{ccrp:.0f}<{f_lim:.0f} (S1 pro-rata, first year; {strec['leavmess']})"
                        else:
                            base_pc, pmess = 'CONT', f"{ccrp:.0f}>={f_lim:.0f} (S1 pro-rata, first year; {strec['leavmess']})"
                    elif (tfer in [1, 2]) and (eedur == 1):
                        t_lim = limits['TU_FECR'] * 0.5
                        if ccrp < t_lim:
                            base_pc = 'FECR' if nstrikes == 0 else 'RENN'
                            pmess = f"{ccrp:.0f}<{t_lim:.0f} (S1 pro-rata, transf; {strec['leavmess']})"
                        else:
                            base_pc, pmess = 'CONT', f"{ccrp:.0f}>={t_lim:.0f} (S1 pro-rata, transf; {strec['leavmess']})"
                    else:
                        ret_lim = limits['RET_FECR'] * 0.5
                        if ccrp < ret_lim:
                            base_pc = 'FECR' if nstrikes == 0 else 'RENN'
                            pmess = f"{ccrp:.0f}<{ret_lim:.0f} (S1 pro-rata, ret; {strec['leavmess']})"
                        else:
                            base_pc, pmess = 'CONT', f"{ccrp:.0f}>={ret_lim:.0f} (S1 pro-rata, ret; {strec['leavmess']})"
                    pc = LEAV_CODE_MAP.get(base_pc, 'LEAV')
        
        # First Year Checks
        elif yfreg == cyear:
            if ccrp < limits['FU_RENN']:
                pc = 'RENN'
                pmess = f"{ccrp:.0f}<{limits['FU_RENN']:.0f} (first year)"
            elif ccrp < limits['FU_FECR']:
                pc = 'FECR'
                pmess = f"{ccrp:.0f}<{limits['FU_FECR']:.0f} (first year)"
            else: # ccrp >= fulim
                pc = 'CONT'
                pmess = f"{ccrp:.0f}>={limits['FU_FECR']:.0f} (first year)"
        
        # Returning/Transfer Checks (96/60 transferee rule applies only in first EEE year, eedur == 1)
        elif (tfer in [1, 2]) and (eedur == 1):
            if ccrp < limits['TU_FECR']:
                if nstrikes == 0:
                    pc = 'FECR'
                    pmess = f"{ccrp:.0f}<{limits['TU_FECR']:.0f} (transf, first default)"
                else:
                    pc = 'RENN'
                    pmess = f"{ccrp:.0f}<{limits['TU_FECR']:.0f} (transf, previous defaults)"
            else: # ccrp >= tulim
                pc = 'CONT'
                pmess = f"{ccrp:.0f}>={limits['TU_FECR']:.0f} (transf)"

        else:
            if ccrp < limits['RET_FECR']:
                if nstrikes == 0:
                    pc = 'FECR'
                    pmess = f"{ccrp:.0f}<{limits['RET_FECR']:.0f} (ret, first default)"
                else:
                    pc = 'RENN'
                    pmess = f"{ccrp:.0f}<{limits['RET_FECR']:.0f} (ret, previous defaults)"
            else: # ccrp >= tulim
                pc = 'CONT'
                pmess = f"{ccrp:.0f}>={limits['RET_FECR']:.0f} (ret)"
                
        # Flag supps and others outstanding
        srecr = srec_df['perc'].astype(str)
        pipS = srecr.str.contains(r'[0-9].*S', regex=True, na=False)
        pipOSS = srecr.str.contains('OSS', regex=False, na=False)
        pipDE = srecr == 'DE'
        pipOS = srecr == 'OS'
        
        pip = (srec_df['yt'] == cyear) & (pipS | pipOSS | pipDE | pipOS)
        
        suppdes = srec_df[pip]['course'].tolist()
        suppdecr = srec_df[pip]['crt'].sum()
        
        # Missing core
        ii = (qres['tcert']['Sat'] == False)
        cmissing = qres['tcert'][ii]['Req'].tolist()
        
        # Courses failed current year (symbol 'F' or percentage 'UF')
        pip_failed = current_year_failed_mask(srec_df, cyear)
        nfcy = pip_failed.sum()
        ccyfailed = srec_df[pip_failed]['course'].tolist()
        
        # Determine curriculum version applied and across-variant registrations
        if yfdreg >= 2027:
            cur_label = "2027 spec"
        elif yfdreg == 2026:
            cur_label = "2026 spec"
        elif yfdreg == 2025:
            cur_label = "2025 spec"
        else:
            cur_label = f"2018-2024 spec (entered {yfdreg})"
            
        comments_list = [f"Curriculum: {cur_label}"]
        
        tcert_df = qres.get('tcert')
        if tcert_df is not None and not tcert_df.empty:
            av_matches = []
            for _, row in tcert_df.iterrows():
                req = row['Req']
                sat = row['Sat']
                satev = row['Satev']
                if sat and satev:
                    # Ignore elective rows (ECcred or ECnum)
                    if not req.startswith(('ECnum', 'ECcred')):
                        ev_courses = []
                        for ev in satev.split(','):
                            code_part = ev.split('(')[0].strip()
                            if code_part:
                                ev_courses.append(code_part)
                        
                        is_across_variant = False
                        for ev_c in ev_courses:
                            if ev_c != req:
                                is_across_variant = True
                                break
                        
                        if is_across_variant:
                            av_matches.append(f"{req} satisfied by {satev}")
            if av_matches:
                comments_list.append("Across-variant: " + "; ".join(av_matches))

        last_pcode = str(ystats_df.iloc[-1].get('pcode', '')).strip().upper() if (ystats_df is not None and not ystats_df.empty) else ''
        djpp_flag = (last_pcode == 'DJPP') or last_pcode.startswith('DJP')
        odr_pc = DJPP_CODE_MAP.get(pc, pc) if djpp_flag else pc
        if rloa_single_sem and pc in ('CONT', 'FECR', 'RENN'):
            pmess = f"{pmess} [RLOA single-sem 0.5x]"
            comments_list.append("Single-semester RLOA: 0.5x readmission threshold applied")
        if djpp_flag:
            comments_list.append(f"DJPP on CRS: report combined ODR code {odr_pc} (DJPP/{pc}) — do not overwrite DJPP with plain {pc}")
        if NON_CURRICULUM_COURSES and not srec_df.empty:
            non_curr_taken = sorted(set(srec_df.loc[(srec_df['yt'] == cyear) & srec_df['course'].astype(str).str.strip().isin(NON_CURRICULUM_COURSES), 'course'].astype(str).str.strip()))
            if non_curr_taken:
                comments_list.append(f"Excluded non-curriculum course(s) from credit count: {', '.join(non_curr_taken)}")
        if pc == 'RENN' and len(cmissing) == 1:
            comments_list.append(f"Finalist: only {cmissing[0]} outstanding (consider FECC)")
                
        comments_str = ". ".join(comments_list)
        
        # Store results
        pcs = {
            'qualf': qualf, 'hons': hons,
            'pc': pc, 'pmess': pmess,
            'djpp_flag': djpp_flag, 'odr_pc': odr_pc,
            'aspect': aspect, 'tfer': tfer,
            'nstrikes': nstrikes, 'yfreg': yfreg, 'yfdreg': yfdreg, 'ubdreg': ubdreg,
            'ssreg': ssreg, 'leavf': leavf,
            'ccrp': ccrp, 'lcrp': lcrp, 'totalcr': qres['totalcr'], 'rcurcr': qres['rcurcr'],
            'np1crpy': np1crpy, 'np2crpy': np2crpy,
            'est_ayos': est_ayos,
            'gpa': qres['gpa'], 'eedur': qres['eedur'], 'res4022': qres['res4022'],
            'tcert': qres['tcert'],
            'suppdes': suppdes, 'suppdecr': suppdecr,
            'cmissing': cmissing,
            'nfcy': int(nfcy), 'ccyfailed': ccyfailed,
            'comments': comments_str
        }
        return pcs
        
    def genfecdecision(self, strec: Dict[str, Any]) -> Dict[str, Any]:
        """Generates the final FEC progression decision based on current and best-case scenarios."""
        srec_df: pd.DataFrame = strec.get('srec')
        ystats_df: pd.DataFrame = strec.get('ystats')
        if srec_df is None or ystats_df is None or srec_df.empty:
            return {'pc': 'ERR', 'pmess': 'No records', 'suppdecr': 0, 'cmissing': [], 'nfcy': 0, 'cfcy': ''}
            
        cyear = ystats_df['yr'].max()
        
        # Current progression code with message (worst case)
        pcs = self.getprogressioninfo(strec)
        
        # Process pseudo record for all passed (best case)
        strecp = self.genstrecp(strec)
        pcsp = self.getprogressioninfo(strecp)
        
        # Flag supps and others outstanding (for current record) - Replicated for output fields
        srecr = srec_df['perc'].astype(str)
        pipS = srecr.str.contains(r'[0-9].*S', regex=True, na=False)
        pipOSS = srecr.str.contains('OSS', regex=False, na=False)
        pipDE = srecr == 'DE'
        pipOS = srecr == 'OS'
        pip = (srec_df['yt'] == cyear) & (pipS | pipOSS | pipDE | pipOS)
        
        suppdes = srec_df[pip]['course'].tolist()
        suppdecr = srec_df[pip]['crt'].sum()
        
        # Complex coding if supp outcomes important (Worst vs Best Case)
        pc = pcs['pc']
        pmess = pcs['pmess']
        
        if pcs['pc'] != pcsp['pc']:
            if pcsp['pc'] == 'QUAL':
                pc = 'QUAS' # Qualify assuming Supps/DE passed
                pmess = pcsp['hons']
            elif pcs['pc'] == 'RENN' and pcsp['pc'] == 'CONT':
                pc = 'SUPP' # Requires supplement to continue
                pmess = f"RENN ({pcs['pmess']}) OR CONT({pcsp['pmess']})"
            elif pcs['pc'] == 'FECR' and pcsp['pc'] == 'CONT': 
                pc = 'FECP' # Possible to continue with passing supps
                pmess = f"FECR ({pcs['pmess']}) OR CONT({pcsp['pmess']})"
            elif pcs['pc'] == 'RENN' and pcsp['pc'] == 'FECR': 
                pc = 'SUPP' # Must appeal in case supps fail (cannot exclude from FECP)
                pmess = f"RENN ({pcs['pmess']}) OR FECR({pcsp['pmess']})"
            else:
                # Debugging hook
                print(f"Decision logic mismatch: {pcs['pc']} vs {pcsp['pc']}")
                
        # Missing core
        tcert_df: pd.DataFrame = pcs['tcert']
        ii = (tcert_df['Sat'] == False)
        cmissing = tcert_df[ii]['Req'].tolist()
        
        # Courses failed current year
        pip_failed = current_year_failed_mask(srec_df, cyear)
        
        nfcy = pip_failed.sum()
        cfcy = ','.join(srec_df[pip_failed]['course'].tolist())

        # --- Stage 1: Snapshot ---
        cur_code = pcs['pc']
        cur_message = pcs['pmess']
        
        # --- Stage 2: Cleanup ---
        cleanup_code = 'CONT'
        cleanup_message = "Normal Progression"
        if pcsp['pc'] == 'QUAL':
            registered_this_year = srec_df[srec_df['yt'] == cyear]
            has_s2_courses = registered_this_year['course'].str.endswith(('S', 'W')).any()
            if has_s2_courses:
                cleanup_code = 'POTA'
                cleanup_message = f"Potential April Qualifier ({pcsp['hons']})" if pcsp['hons'] else "Potential April Qualifier"
            else:
                cleanup_code = 'POTS'
                cleanup_message = f"Potential September Qualifier ({pcsp['hons']})" if pcsp['hons'] else "Potential September Qualifier"
        elif pcsp['pc'] in ['RENN', 'FECR']:
            cleanup_code = pcsp['pc']
            cleanup_message = f"Registration Risk: will exclude ({pcsp['pmess']})"
            
        # --- Stage 3: Mid-Year Exam ---
        midyear_exam_code = pcs['pc']
        midyear_exam_message = pcs['pmess']
        if pcs['pc'] == 'QUAL':
            midyear_exam_code = 'QUAL'
            midyear_exam_message = pcs['pmess']
        elif pcs['pc'] != pcsp['pc'] and pcsp['pc'] == 'QUAL':
            midyear_exam_code = 'QUAS'
            midyear_exam_message = "Qualify Assumed (S1 Supps/DE)"
            
        # --- Stage 4: Mid-Year Supp ---
        midyear_supp_code = pcs['pc']
        midyear_supp_message = pcs['pmess']
        
        # --- Stage 5: EOY Exam ---
        eoy_exam_code = pcs['pc']
        eoy_exam_message = pcs['pmess']
        if pcs['pc'] == 'QUAL':
            eoy_exam_code = 'QUAL'
            eoy_exam_message = pcs['pmess']
        elif pcs['pc'] != pcsp['pc'] and pcsp['pc'] == 'QUAL':
            eoy_exam_code = 'QUAS'
            eoy_exam_message = "Qualify Assumed"
        elif pcs['pc'] == 'RENN' and pcsp['pc'] == 'CONT':
            eoy_exam_code = 'SUPP'
            eoy_exam_message = f"RENN ({pcs['pmess']}) OR CONT ({pcsp['pmess']})"
        elif pcs['pc'] == 'FECR' and pcsp['pc'] == 'CONT':
            eoy_exam_code = 'FECP'
            eoy_exam_message = f"FECR ({pcs['pmess']}) OR CONT ({pcsp['pmess']})"
        elif pcs['pc'] == 'RENN' and pcsp['pc'] == 'FECR':
            eoy_exam_code = 'SUPP'
            eoy_exam_message = f"RENN ({pcs['pmess']}) OR FECR ({pcsp['pmess']})"
            
        # --- Stage 6: EOY Final ---
        eoy_final_code = pcs['pc']
        eoy_final_message = pcs['pmess']
        if pcs['pc'] != pcsp['pc']:
            eoy_final_code = 'FECP'
            eoy_final_message = f"FEC Pending: {pcs['pc']} vs {pcsp['pc']}"

        # --- Additional Assessment ---
        midyear_aa_course = ""
        eoy_aa_course = ""
        
        # S1 Check: Check S1 failed courses in simulated PY record if PY record does not qualify yet
        # S1 Check: Check S1 failed courses in simulated PS2 record (with S2 courses and S1 supps assumed passed)
        strec_midyear_sim = self.flagsem2passed(strec)
        srec_sim = strec_midyear_sim['srec'].copy()
        srecr = srec_sim['perc'].astype(str)
        pipS = srecr.str.contains(r'[0-9].*S', regex=True, na=False)
        pipOSS = srecr.str.contains('OSS', regex=False, na=False)
        pipDE = srecr == 'DE'
        pipOS = srecr == 'OS'
        pip_supp = (srec_sim['yt'] == cyear) & (pipS | pipOSS | pipDE | pipOS)
        srec_sim.loc[pip_supp, 'perc'] = 'PA'
        srec_sim.loc[pip_supp, 'symbol'] = 'PA'
        srec_sim.loc[pip_supp, 'cre'] = srec_sim.loc[pip_supp, 'crt']
        
        ystats_sim = strec_midyear_sim['ystats'].copy()
        numscr = srec_sim.loc[pip_supp, 'crt'].sum()
        if numscr > 0:
            ystats_sim.iloc[-1, ystats_sim.columns.get_loc('TE')] += numscr
            ystats_sim.iloc[-1, ystats_sim.columns.get_loc('CE')] += numscr
        strec_midyear_sim['srec'] = srec_sim
        strec_midyear_sim['ystats'] = ystats_sim

        has_aa, aa_c = self.check_additional_assessment(strec_midyear_sim, simulated=True)
        if has_aa:
            midyear_aa_course = aa_c
                
        # EOY Check: Check failed courses in actual record if actual record does not qualify yet
        if pcs['pc'] != 'QUAL':
            has_aa, aa_c = self.check_additional_assessment(strec)
            if has_aa:
                eoy_aa_course = aa_c

        # Combine Additional Assessment courses into a single field
        aa_course = ""
        if eoy_aa_course:
            aa_course = eoy_aa_course
        elif midyear_aa_course:
            aa_course = f"{midyear_aa_course} (S1)"
        
        djpp_flag = bool(pcs.get('djpp_flag', False))
        odr_pc = DJPP_CODE_MAP.get(pc, pc) if djpp_flag else pc

        pcres = {
            'pc': pc,
            'odr_pc': odr_pc,
            'djpp_flag': djpp_flag,
            'pmess': pmess,
            'suppdes': suppdes,
            'suppdecr': suppdecr,
            'cmissing': cmissing,
            'nfcy': int(nfcy),
            'cfcy': cfcy,
            'pcs': pcs,
            'pcsp': pcsp,
            'cur_code': cur_code,
            'cur_message': cur_message,
            'cleanup_code': cleanup_code,
            'cleanup_message': cleanup_message,
            'midyear_exam_code': midyear_exam_code,
            'midyear_exam_message': midyear_exam_message,
            'midyear_supp_code': midyear_supp_code,
            'midyear_supp_message': midyear_supp_message,
            'eoy_exam_code': eoy_exam_code,
            'eoy_exam_message': eoy_exam_message,
            'eoy_final_code': eoy_final_code,
            'eoy_final_message': eoy_final_message,
            'aa_course': aa_course
        }
        return pcres

    def check_additional_assessment(self, strec: Dict[str, Any], simulated: bool = False) -> Tuple[bool, Optional[str]]:
        """
        Check if student is eligible for Additional Assessment (AA) / last-course supplementary.
        Eligible if they did NOT qualify under current results, but simulating a pass
        for exactly one failed course in their transcript allows them to qualify.
        """
        srec_df = strec['srec']
        cyear = strec['ystats']['yr'].max()
        
        # 1. Determine passed courses
        srecr = srec_df['perc'].astype(str)
        pip50 = pd.to_numeric(srecr, errors='coerce') >= 50
        pipPA = srecr == 'PA'
        pipUP = srecr == 'UP'
        pipCon = srecr == '50C'
        pip_passed = pip50 | pipPA | pipUP | pipCon
        
        # 2. Treat practical training EEE1000X and EEE3000X as passed for AA check
        is_prac = srec_df['course'].isin(['EEE1000X', 'EEE3000X'])
        
        # 3. Check baseline: does student qualify if we only treat practical training as passed?
        srec_baseline = srec_df.copy()
        srec_baseline.loc[is_prac, 'perc'] = 'PA'
        srec_baseline.loc[is_prac, 'symbol'] = 'PA'
        srec_baseline.loc[is_prac, 'cre'] = srec_baseline.loc[is_prac, 'crt']
        
        strec_baseline = {
            'sinfo': strec['sinfo'],
            'ystats': strec['ystats'],
            'srec': srec_baseline
        }
        
        qres_baseline = self.getqualinfo(strec_baseline)
        baseline_qualf, _ = self.isqual(qres_baseline)
        if baseline_qualf:
            # Student already qualifies (or only lacks practical training), no AA needed
            return False, None

        # Exact mathematical fast-path: passing 1 exam course (max <= 24 cr, satisfies at most
        # 1 core + 1 necore + 1 cecore = 3 tcert rows) cannot qualify a student who is > 36 cr
        # short of rcurcr or missing > 3 tcert rows.
        unmet_tcert_rows = int((~qres_baseline['tcert']['Sat']).sum())
        if (qres_baseline['totalcr'] + 36 < qres_baseline['rcurcr']) or (unmet_tcert_rows > 3):
            return False, None

        # 4. Determine in-progress courses (blank marks and symbols)
        srecr_clean = srec_df['perc'].astype(str).str.strip()
        symbolr_clean = srec_df['symbol'].astype(str).str.strip()
        
        is_perc_blank = (srecr_clean == '') | (srecr_clean == 'nan') | (srecr_clean == '<NA>') | (srec_df['perc'].isna())
        is_sym_blank = (symbolr_clean == '') | (symbolr_clean == 'nan') | (symbolr_clean == '<NA>') | (srec_df['symbol'].isna())
        is_in_progress = is_perc_blank & is_sym_blank
        # Local change: GIP (multi-year course, result in a later year), LOA, ATT and EXC are not fails
        _nf = {'GIP', 'LOA', 'ATT', 'EXC'}
        is_in_progress = is_in_progress | srecr_clean.str.upper().isin(_nf) | symbolr_clean.str.upper().isin(_nf)
        
        # 5. Failed mask: not passed, not practical, and not in progress
        failed_mask = ~pip_passed & ~is_prac & ~is_in_progress
        
        # S1 check filter (if simulated midyear): only consider courses ending in F, H, C, Z
        if simulated:
            failed_mask &= srec_df['course'].str.endswith(('F', 'H', 'C', 'Z', 'X'))
            
        failed_courses_raw = srec_df[failed_mask]['course'].unique().tolist()
        
        # Get courses that are currently in progress or already passed (directly or via equivalents)
        in_progress_courses = srec_df[is_in_progress]['course'].unique().tolist()
        passed_courses = srec_df[pip_passed]['course'].unique().tolist()
        
        # Helper to get all equivalent course codes
        def get_equivalent_courses(course_code):
            equiv_courses = {course_code}
            for equiv_list in self.pdefs['cequivs']:
                flat_equiv = []
                for item in equiv_list:
                    if isinstance(item, list):
                        flat_equiv.extend(item)
                    else:
                        flat_equiv.append(item)
                if course_code in flat_equiv:
                    equiv_courses.update(flat_equiv)
            return equiv_courses
            
        # Helper to check if a course or any of its equivalents is passed
        def is_course_or_equiv_passed(course_code):
            equivs = get_equivalent_courses(course_code)
            return any(c in passed_courses for c in equivs)
            
        # Exclude any course that is currently in progress or has been passed/satisfied
        failed_courses = [c for c in failed_courses_raw if c not in in_progress_courses and not is_course_or_equiv_passed(c)]
        
        # 5. Get currently awarded supps/DE exams in current year
        pipS = srecr.str.contains(r'[0-9].*S', regex=True, na=False)
        pipOSS = srecr.str.contains('OSS', regex=False, na=False)
        pipDE = srecr == 'DE'
        pipOS = srecr == 'OS'
        pip_supp = (srec_df['yt'] == cyear) & (pipS | pipOSS | pipDE | pipOS)
        awarded_supps = srec_df[pip_supp]['course'].unique().tolist()
        
        candidates = []
        for course in failed_courses:
            # --- Additional Assessment Exclusions ---
            # Rule 1: We do not grant AA for EEE4022 (capstone project)
            if 'EEE4022' in course:
                continue
            # Rule 2: We do not grant AA for courses that do not have exams (C, X, L, Z suffixes)
            suffix = course[-1]
            if suffix in ['C', 'X', 'L', 'Z']:
                continue
            # Rule 3: We do not grant AA for a course if they already have an awarded supp for it
            if course in awarded_supps:
                continue
            # Rule 4: We do not grant AA for a course if the student got DP Refused (DPR) for it in the current year
            has_dpr = not srec_df[(srec_df['course'] == course) & (srec_df['yt'] == cyear) & ((srec_df['symbol'].astype(str).str.strip() == 'DPR') | (srec_df['perc'].astype(str).str.strip() == 'DPR'))].empty
            if has_dpr:
                continue
                
            # Create a copy and simulate passing this course
            srec_copy = srec_df.copy()
            idx = srec_copy['course'] == course
            srec_copy.loc[idx, 'perc'] = '50'
            srec_copy.loc[idx, 'symbol'] = 'PA'
            srec_copy.loc[idx, 'cre'] = srec_copy.loc[idx, 'crt']
            
            # Treat practical training as passed
            srec_copy.loc[is_prac, 'perc'] = 'PA'
            srec_copy.loc[is_prac, 'symbol'] = 'PA'
            srec_copy.loc[is_prac, 'cre'] = srec_copy.loc[is_prac, 'crt']
            
            strec_copy = {
                'sinfo': strec['sinfo'],
                'ystats': strec['ystats'],
                'srec': srec_copy
            }
            
            qres_copy = self.getqualinfo(strec_copy)
            qualf, _ = self.isqual(qres_copy)
            if qualf:
                candidates.append(course)
                
        if len(candidates) == 1:
            return True, candidates[0]
        return False, None

    def writesummarytable(self, stinfo: List[Dict[str, Any]], fname: str, shname: str) -> None:
        """Write central FEC summary sheet with phase progression codes and AA flags."""
        output_data = []
        for strec in stinfo:
            pcres = strec.get('pcres')
            if pcres is None: continue
            
            pcs = pcres['pcs']
            
            output_data.append({
                'campusid': strec['sinfo'][1],
                'name': strec['sinfo'][0],
                'acadprog': strec['sinfo'][3],
                # Stage 1: Snapshot
                'cur_code': pcres['cur_code'],
                'cur_message': pcres['cur_message'],
                # Stage 2: Cleanup
                'cleanup_code': pcres['cleanup_code'],
                'cleanup_message': pcres['cleanup_message'],
                # Stage 3: Mid-Year Exam
                'midyear_exam_code': pcres['midyear_exam_code'],
                'midyear_exam_message': pcres['midyear_exam_message'],
                # Stage 4: Mid-Year Supp
                'midyear_supp_code': pcres['midyear_supp_code'],
                'midyear_supp_message': pcres['midyear_supp_message'],
                # Stage 5: EOY Exam
                'eoy_exam_code': pcres['eoy_exam_code'],
                'eoy_exam_message': pcres['eoy_exam_message'],
                # Stage 6: EOY Final
                'eoy_final_code': pcres['eoy_final_code'],
                'eoy_final_message': pcres['eoy_final_message'],
                # Additional Assessment
                'aa_course': pcres['aa_course'],
                # Missing core & comments
                'missing_core': ','.join(pcres['cmissing']),
                'outstanding_supps': ','.join(pcres['suppdes']),
                'comments': pcs.get('comments', '')
            })
            
        otab = pd.DataFrame(output_data)
        
        try:
            with pd.ExcelWriter(fname, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                otab.to_excel(writer, sheet_name=shname, index=False)
                worksheet = writer.sheets[shname]
                
                # Define column comments to explain what they mean and how they are used
                header_comments = {
                    'campusid': "Student's unique UCT campus ID (e.g. ABCXYZ001).",
                    'name': "Student's full name.",
                    'acadprog': "Academic Program code (e.g. EB009, EB011, EB022, EB809).",
                    'cur_code': "Stage 1 (Snapshot): Actual current progression code based on current worst-case marks.",
                    'cur_message': "Explanatory message / academic exclusion rules triggered under the current worst-case snapshot.",
                    'cleanup_code': "Stage 2 (Registration Cleanup): Indicates if student is expected to graduate (POTA/POTS) or if their registration will lead to academic exclusion even if they pass everything.",
                    'cleanup_message': "Notes/Warnings for Stage 2 registration cleanup (e.g., Potential September/April Qualifier, or registration risk).",
                    'midyear_exam_code': "Stage 3 (Mid-Year Exams): Progression code after S1 exams. Shows early QUAL or QUAS (Qualify Assumed pending S1 supps).",
                    'midyear_exam_message': "Explanatory message for Stage 3 mid-year exam standing.",
                    'midyear_supp_code': "Stage 4 (Mid-Year Supps): Progression code after S1 supplementaries/deferreds are resolved.",
                    'midyear_supp_message': "Explanatory message for Stage 4 mid-year supp standing.",
                    'eoy_exam_code': "Stage 5 (End-of-Year Exams): Progression code after S2 regular exams. Shows QUAL, QUAS (assumes supps passed), SUPP (alert to prepare RAC appeal), or FECP (borderline).",
                    'eoy_exam_message': "Explanatory message for Stage 5 EOY exam standing.",
                    'eoy_final_code': "Stage 6 (End-of-Year Final): Definitive progression standing after all regular and supplementary/deferred exams are completed.",
                    'eoy_final_message': "Explanatory message for Stage 6 EOY final standing.",
                    'aa_course': "Course for which the student is eligible for an Additional Assessment (Supplementary). Suffix '(S1)' indicates a first-semester course eligibility predicted during mid-year simulation. (Excludes capstones and non-exam courses).",
                    'missing_core': "List of outstanding core courses from the student's curriculum specification.",
                    'outstanding_supps': "List of outstanding supplementary or deferred exams currently on the student's record.",
                    'comments': "Curriculum specification applied and a trace of all across-variant course equivalencies matched."
                }
                
                # Apply comments to header cells
                for col_idx, col_name in enumerate(otab.columns, start=1):
                    if col_name in header_comments:
                        cell = worksheet.cell(row=1, column=col_idx)
                        cell.comment = Comment(text=header_comments[col_name], author="FECCheck")
                
                # Autofit column widths
                for col in worksheet.columns:
                    max_len = max(len(str(cell.value or '')) for cell in col)
                    col_letter = get_column_letter(col[0].column)
                    worksheet.column_dimensions[col_letter].width = max(max_len + 2, 10)
                    
            print(f"Summary table written to {fname}.")
        except Exception as e:
            print(f"Failed to write summary table to Excel: {e}")

    def gentcert(self, strec: Dict[str, Any]) -> pd.DataFrame:
        """Determines if core degree requirements have been completed (Certificate)."""
        srec_df: pd.DataFrame = strec['srec']
        srecp_df, pipmap = self.getsrecp(srec_df) # Passed records
        
        pdefs = self.pdefs
        pgs = pdefs['pgs']
        cequivs = pdefs['cequivs']
        
        bprog = strec['sinfo'][3] # acadprog (col 4 in MATLAB)
        bprogb = bprog[:2] + '0' + bprog[3:] # Standardize to non-Aspect for lookup
        
        yfdreg = self.firstdeptreg(strec)
        pg_list = [p for p in pgs if p.get('code') == bprogb and p.get('start_year', 0) <= yfdreg <= p.get('end_year', 9999)]
        if not pg_list:
            # Fallback to code only if no year-specific spec matches
            pg_list = [p for p in pgs if p.get('code') == bprogb]
            
        if not pg_list:
            return pd.DataFrame({'Req': [], 'Sat': [], 'Satev': []})
        pg = pg_list[0]
        cclist = pg['cclist']
        
        # Course index in cclist that has been passed
        cclist_passed_mask = np.zeros(len(cclist), dtype=bool)
        # Map from cclist index to srecp (passed course) index
        
        tcert_data = []

        passed_ev_by_course: Dict[str, List[str]] = {}
        if not srecp_df.empty:
            for c_val, yt_val in zip(srecp_df['course'].tolist(), srecp_df['yt'].tolist()):
                passed_ev_by_course.setdefault(c_val, []).append(f"{c_val}({int(yt_val)})")

        # --- Helper for checking a core requirement (direct or equivalent) ---
        def check_course_satisfied(req_course):
            direct = passed_ev_by_course.get(req_course)
            if direct:
                return True, ','.join(direct)

            for equiv_list in cequivs:
                if equiv_list[0] == req_course:
                    for item in equiv_list[1:]:
                        if isinstance(item, (list, tuple)):
                            combined_ev = []
                            all_satisfied = True
                            for sub_course in item:
                                sub_ev = passed_ev_by_course.get(sub_course)
                                if sub_ev:
                                    combined_ev.extend(sub_ev)
                                else:
                                    all_satisfied = False
                                    break
                            if all_satisfied:
                                return True, ','.join(combined_ev)
                        else:
                            alt_ev = passed_ev_by_course.get(item)
                            if alt_ev:
                                return True, ','.join(alt_ev)

            return False, ''

        # --- Check Core ---
        core = list(pg['core'])
        yfdreg = self.firstdeptreg(strec)
        if yfdreg < 2025:
            # For backward compatibility, pre-2025 students must complete ASL1200S and CON2026S (MEC2026S) equivalents
            # Only append if neither variant is already in the core list to prevent double-reporting
            if 'ASL1200S' not in core and 'AXL1200S' not in core:
                core.append('ASL1200S')
            if 'CON2026S' not in core and 'MEC2026S' not in core:
                core.append('CON2026S')
        
        for core_req in core:
            is_satisfied, sat_evidence = check_course_satisfied(core_req)
            if not is_satisfied and core_req == 'ASL1200S' and 'COMPSTUD' in core:
                comp_equiv = next((eq[1:] for eq in cequivs if eq and eq[0] == 'COMPSTUD'), [])
                comp_passed = [
                    passed_ev_by_course[c][0]
                    for c in comp_equiv
                    if not isinstance(c, (list, tuple)) and c in passed_ev_by_course
                ]
                if len(comp_passed) >= 2:
                    is_satisfied = True
                    sat_evidence = f"{comp_passed[1]} [replaces discontinued ASL1200S]"
            tcert_data.append([core_req, is_satisfied, sat_evidence])
            
            # Update the cclist_passed_mask for use in elective checks later
            if is_satisfied and core_req in cclist:
                 cclist_passed_mask[cclist.index(core_req)] = True

        # --- Check Elective Core (by Number of Courses) ---
        for i, item in enumerate(pg.get('necore', [])):
            required_num = item[0]
            clist = item[1:]
            
            passed_count = 0
            sat_evidence = []
            
            # Use a set to prevent counting the same passed course multiple times if listed in multiple necore items
            passed_courses_in_list = set()
            
            for req_course in clist:
                is_satisfied, evidence = check_course_satisfied(req_course)
                if is_satisfied:
                    # We need to track the unique courses that satisfied the requirement
                    # The evidence string contains course(year), we'll parse the course code.
                    course_code = req_course # Simplified tracking, assuming no equivs here for count
                    if course_code not in passed_courses_in_list:
                        passed_courses_in_list.add(course_code)
                        sat_evidence.append(evidence) # Add evidence string. Note: This can lead to comma-separated evidence strings
            
            passed_count = len(passed_courses_in_list)
            satf = passed_count >= required_num
            tcert_data.append([f"ECnum{i+1}", satf, ','.join(sat_evidence)])

        # --- Check Elective Core (by Credits) ---
        for i, item in enumerate(pg.get('cecore', [])):
            required_credits = item[0]
            clist = item[1:]
            
            # Expand clist to include equivalent courses
            expanded_clist = set(clist)
            for c in clist:
                for equiv_list in cequivs:
                    if equiv_list[0] == c:
                        for eq_item in equiv_list[1:]:
                            if isinstance(eq_item, (list, tuple)):
                                expanded_clist.update(eq_item)
                            else:
                                expanded_clist.add(eq_item)

            # Filter passed records for those in the elective core list
            sreci_df = srecp_df[srecp_df['course'].isin(expanded_clist)]
            
            nce = sreci_df['cre'].sum()  # number of credits earned
            
            sat_evidence = []
            for _, row in sreci_df.iterrows():
                sat_evidence.append(f"{row['course']}({int(row['yt'])})")
                
            satf = nce >= required_credits
            tcert_data.append([f"ECcred{i+1}", satf, ','.join(sat_evidence)])
            
        tcert_df = pd.DataFrame(tcert_data, columns=['Req', 'Sat', 'Satev'])
        return tcert_df
    
    # NOTE: These methods belong within the FECCheck class

    # ----------------------------------------------------------------
    #   Output results to Excel sheets
    # ----------------------------------------------------------------
    
    header_comments_map = {
        'pc': "Progression code to be reported",
        'pmess': "Message explaining reported progression code",
        'comments': "Curriculum version applied and explanations of across-variant course matches",
        'aspect': "At some stage student was registered under ASPECT code",
        'ayosn': "Student AYOS number from CRS",
        'eayosn': "Estimated AYOS based on credits remaining",
        'tfer': "Transferring student (0 no, 1 internal, 2 external, 3 problem)",
        'eedur': "Number of years registered in department", 
        'ubdreg': "Unbroken registration in department since entering department",
        'nstrikes': "Number of strikes already received", 
        'ssreg': "Last year of registration was just for single semester", 
        'leavf': "Currently on LOA",
        'crpp': "Number of credits passed previous (last) year", 
        'crpc': "Number of credits passed current (this) year", 
        'totcr': "Total number of credits passed", 
        'rcurcr': "Required number of credits in programme",
        'gpa': "Current GPA",
        'coresat': "Flag for all core degree requirements met",
        'res4022': "Result (percentage) for EEE4022 (-1 if not complete)",
        'supp/decr': "Total OS/Supp/DE credits outstanding",
        'supp/des': "List of courses for which OS/Supp/DE outstanding",
        'cmissing': "List of courses/requirements outstanding",
        'nfcy': "Number of courses failed current year",
        'cfcy': "List of courses failed current year",
        'np1crpy': "Avg credits/year to finish in N+1 years",
        'np2crpy': "Avg credits/year to finish in N+2 years"
    }
        
    def _parse_ayosn(self, ayosn_str: Any) -> Union[int, str]:
        """Convert text AYOS representation to numeric (1-6)."""
        if not isinstance(ayosn_str, str):
            return ayosn_str
        s = ayosn_str.lower()
        if 'first' in s: return 1
        if 'second' in s: return 2
        if 'third' in s: return 3
        if 'fourth' in s: return 4
        if 'fifth' in s: return 5
        if 'sixth' in s: return 6
        return ayosn_str

    def _adjust_column_widths(self, worksheet, dataframe: pd.DataFrame):
        """Autofit column widths for an openpyxl worksheet, with exceptions."""
        for i, column_name in enumerate(dataframe.columns):
            column_letter = get_column_letter(i + 1)
            
            if column_name in ['name', 'cmissing']:
                worksheet.column_dimensions[column_letter].width = 25
                continue

            # Calculate max length of the column content
            max_length = 0
            # Check header length
            if len(str(column_name)) > max_length:
                max_length = len(str(column_name))
            
            # Check data length if dataframe is not empty
            if not dataframe.empty:
                col_max_len = dataframe[column_name].map(lambda x: len(str(x)) if pd.notna(x) else 0).max()
                if pd.notna(col_max_len) and col_max_len > max_length:
                    max_length = int(col_max_len)

            adjusted_width = max_length + 2
            worksheet.column_dimensions[column_letter].width = adjusted_width

    def writenotes(self, fname: str) -> None:
        """Write notes sheet to Excel"""

        notes_data = [
            "Sheets:", "Curr - current record", "PY - all current year courses PA",
            "PS2 - all second (S2) semester courses PA", 
            "PsPremB - Passed supps (OS/DE 100%) and passed remaining (100%) - best case pass",
            "PsPremW - Passed supps (OS/DE 50%) and and passed remaining (50%) - worst case pass",
            "FsPremB - Failed supps (DE/OS UF) and best case passes for current year",
            "FsFrem - Failed supps (OS/DE UF) and rest in year failed (UF)"
            "Legacy - original output before disaggregation",
            "", "Fields:"
        ]

        for key, value in self.header_comments_map.items():
            notes_data.append(f"{key}: {value}")

        notes_df = pd.DataFrame({'Notes': notes_data})

        try:
            with pd.ExcelWriter(fname, engine='openpyxl') as writer:
                notes_df.to_excel(writer, sheet_name='Notes', index=False)
                worksheet = writer.sheets['Notes']
                max_len = notes_df['Notes'].astype(str).map(len).max()
                header_len = len(notes_df.columns[0])
                final_width = max(max_len, header_len) + 2
                worksheet.column_dimensions['A'].width = final_width
            print(f"Notes sheet written to {fname}.")
        except Exception as e:
             print(f"Failed to write notes sheet to Excel: {e}")
        pass

    def writeprogtable(self, stinfo: List[Dict[str, Any]], sfname: str, fname: str, shname: str) -> None:
        """Write progression instance to sheet"""

        output_data = []
        for strec in stinfo:
            if 'cpcs' in strec and sfname in strec['cpcs']:
                pcs = strec['cpcs'][sfname]
                
                # Coresat is a flag: True if all elements in pcs['tcert']['Sat'] are True
                coresat = pcs['tcert']['Sat'].all() if pcs['tcert'] is not None else False

                # Extract AYOS number from ystats DataFrame
                ystats_df = strec.get('ystats')
                ayosn_raw = ystats_df.iloc[-1]['ayosn'] if ystats_df is not None and len(ystats_df) > 0 else ''
                ayosn = self._parse_ayosn(ayosn_raw)

                output_data.append({
                    'campusid': strec['sinfo'][1],
                    'name': strec['sinfo'][0],
                    'acadprog': strec['sinfo'][3],
                    'pc': pcs['pc'],
                    'pmess': pcs['pmess'],
                    'aspect': pcs['aspect'],
                    'ayosn': ayosn,
                    'eayosn': pcs['est_ayos'],
                    'tfer': pcs['tfer'],
                    'eedur': pcs['eedur'],
                    'ubdreg': pcs['ubdreg'],
                    'nstrikes': pcs['nstrikes'],
                    'ssreg': pcs['ssreg'],
                    'leavf': pcs['leavf'],
                    'crpp': pcs['lcrp'],
                    'crpc': pcs['ccrp'],
                    'totcr': pcs['totalcr'],
                    'rcurcr': pcs['rcurcr'],
                    'gpa': pcs['gpa'],
                    'coresat': 1.0 if coresat else 0.0,
                    'res4022': pcs['res4022'],
                    'supp/decr': pcs['suppdecr'],
                    'supp/des': ','.join(pcs['suppdes']),
                    'cmissing': ','.join(pcs['cmissing']),
                    'nfcy': pcs['nfcy'],
                    'cfcy': ','.join(pcs['ccyfailed']),
                    'np1crpy': pcs['np1crpy'],
                    'np2crpy': pcs['np2crpy'],
                    'comments': pcs.get('comments', ''),
                })
        
        otab = pd.DataFrame(output_data)
        column_order = list(otab.columns)
        
        try:
            with pd.ExcelWriter(fname, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                otab.to_excel(writer, sheet_name=shname, index=False)
                worksheet = writer.sheets[shname]

                for i, header_key in enumerate(column_order):
                    col_letter = get_column_letter(i + 1)
                    cell_address = f'{col_letter}1'
                    description = self.header_comments_map.get(header_key)
                            
                    if description:
                        comment_text = f"{description}"
                        header_comment = Comment(text=comment_text, author="Progression Report")
                        worksheet[cell_address].comment = header_comment

                # Adjust column widths
                self._adjust_column_widths(worksheet, otab)

            print(f"Progression table for {shname} written to {fname}.")
        except Exception as e:
             print(f"Failed to write progression table for {shname} to Excel: {e}")
        pass


    def writeoutputtable(self, stinfo: List[Dict[str, Any]], fname: str, shname: str) -> None:
        """Write final progression (pcres) to sheet (legacy)"""
        
        output_data = []
        for strec in stinfo:
            pcres = strec.get('pcres')
            if pcres is None: continue
            
            # Format suppnames
            suppnames = ','.join(pcres['suppdes'])
            
            # Format cmissingstr
            cmissing = pcres['cmissing']
            if len(cmissing) > 4:
                cmissingstr = 'More than 4'
            else:
                cmissingstr = ','.join(cmissing)

            # Coresat is a flag: True if all elements in pcs['tcert']['Sat'] are True
            coresat = pcres['pcs']['tcert']['Sat'].all() if pcres['pcs']['tcert'] is not None else False

            # Extract AYOS number from ystats DataFrame
            ystats_df = strec.get('ystats')
            ayosn_raw = ystats_df.iloc[-1]['ayosn'] if ystats_df is not None and len(ystats_df) > 0 else ''
            ayosn = self._parse_ayosn(ayosn_raw)

            output_data.append({
                'campusid': strec['sinfo'][1],
                'name': strec['sinfo'][0],
                'acadprog': strec['sinfo'][3],
                'pc': pcres['pc'],
                'pmess': pcres['pmess'],
                'aspect': pcres['pcs']['aspect'],
                'ayosn': ayosn,
                'eayosn': pcres['pcs']['est_ayos'],
                'tfer': pcres['pcs']['tfer'],
                'ubdreg': pcres['pcs']['ubdreg'],
                'eedur': pcres['pcs']['eedur'],
                'nstrikes': pcres['pcs']['nstrikes'],
                'ssreg': pcres['pcs']['ssreg'],
                'leavf': pcres['pcs']['leavf'],
                'crpp': pcres['pcs']['lcrp'],
                'crpc': pcres['pcs']['ccrp'],
                'totcr': pcres['pcs']['totalcr'],
                'rcurcr': pcres['pcs']['rcurcr'],
                'gpa': pcres['pcs']['gpa'],
                'coresat': 1.0 if coresat else 0.0,
                'res4022': pcres['pcs']['res4022'],
                'supp/decr': pcres['suppdecr'],
                'supp/des': suppnames,
                'cmissing': cmissingstr,
                'cfcy': pcres['cfcy'],
                'np1crpy': pcres['pcs']['np1crpy'],
                'np2crpy': pcres['pcs']['np2crpy'],
                'comments': pcres['pcs'].get('comments', ''),
            })
        
        otab = pd.DataFrame(output_data)
        #print(otab)
        
        try:
            with pd.ExcelWriter(fname, engine='openpyxl', mode='a', if_sheet_exists='replace') as writer:
                otab.to_excel(writer, sheet_name=shname, index=False)
                worksheet = writer.sheets[shname]
                
                # Adjust column widths
                self._adjust_column_widths(worksheet, otab)
            print(f"Final output table for {shname} written to {fname}.")
        except Exception as e:
             print(f"Failed to write final output table for {shname} to Excel: {e}")
        pass


if __name__ == '__main__':
    crsname = '/Users/nicolls/proj/eleceng_matlab/feccheck/2024/CSV Electrical Engineering_20240214.csv'
    FECCheck(crsname, 15)