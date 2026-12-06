# feccheck

Python code for "estimating" student progression status under various scenarios.

This tool is specifically designed for the Electrical Engineering department (EEE) to automate and simulate Faculty Examination Committee (FEC) progression decisions.

## System Overview

The codebase is divided into three primary modules:

1. **`fec_check.py` (Core Logic & Output)**
   - Defines the `FECCheck` class.
   - Manages the entire data flow: taking parsed student records, determining if they have satisfied core requirements (`gentcert`), and simulating multiple progression scenarios.
   - Runs "What-If" scenarios (e.g., what happens to a student's status if they pass all their current courses, or if they pass/fail their supplementary exams).
   - Outputs an Excel file with separate sheets for each simulated scenario (e.g., `Curr`, `PY`, `PS2`, `PsPremB`, `FsFrem`) and a final legacy output table.

2. **`crs_parser.py` (Data Ingestion)**
   - Responsible for parsing the raw multi-line CSV dumps from the university's CRS (Course Record System).
   - Extracts basic student info (`sinfo`), yearly summary statistics (`ystats`), and granular course records (`srec`).
   - Includes an `apply_update` / `apply_delta_records` feature to overlay manual/updated ACA52 marks from an Excel file (e.g., `CURRENT_FEC_DELTAS.xlsx`) onto the existing student records before processing, updating `symbol`, `cre`, and `ystats` GPA/credits.
   - Captures `Leave of Absence as of` lines into `leavmess`.

3. **`program_defs.py` (Curriculum Rules)**
   - Contains the hardcoded curriculum rules for programs: Mechatronics (`EB011`), Electrical (`EB009`), and Electrical and Computer Engineering (`EB022`).
   - Defines core courses (`CORE`), elective courses by number (`NECORE`), and elective courses by credit total (`CECORE`).
   - Provides a comprehensive `COURSE_EQUIVALENCIES` list (e.g., mapping old course codes to new ones, or listing acceptable alternatives like `MAM1020F` vs `MAM1000W`).

## Student Advising Web App, Agent Skills & Prompts

In addition to batch simulation, the codebase supports interactive advising across three layers:

### Browser Advising, Registration & FEC Apps (`docs/` — GitHub Pages)
* **Web Tools Hub** — `https://uct-eee-department.github.io/feccheck/`: Directory page linking all UCT EEE browser tools.
* **FEC & Curriculum Lifecycle Review** — `https://uct-eee-department.github.io/feccheck/fec.html`: Single-page all-season FEC & curriculum review covering **Nov/Dec End-of-Year Pre-FEC**, **Jan/Feb Post-Supp Final FEC**, **Feb/Mar & Aug Curriculum Cleanup** (`POTA`/`POTS` vs `RENN`/`FECR`), **June/July Mid-Year FEC**, and direct What-If scenario lenses (`Curr`, `PY`, `PS2`, `PsPremB`, `FsPremB`, `FsFrem`), with a live Convenor Grading Progress Dashboard, session recovery, **ACA52 post-CRS delta overrides** (`CURRENT_FEC_DELTAS.xlsx` + downloadable template), `DJPP` combined ODR code alerts, `LEAV` handling, **Previous / Next** navigation, inline course What-If toggles, and formatted multi-sheet **Excel (`.xlsx`)** export.
* **Staff Advisor App (`BACKSEAT`)** — `https://uct-eee-department.github.io/feccheck/backseat.html`: Browser-Assisted Curriculum, Student Enrolment & Advising Tool against local OneDrive `CURRENT_ADVISING_CRS.csv` (cached locally in browser `IndexedDB`, never uploaded), deterministic `FECCheck` audit, 2027 timetable & prerequisite verifier, printable PeopleSoft Provisional Registration PDF, and POPIA-redacted AI handoff.
* **Student Self-Service Planner** — `https://uct-eee-department.github.io/feccheck/student.html`: Student-facing curriculum checklist & PeopleSoft transcript paste-importer with prominent non-official planning disclaimers, live prerequisite & 2027 clash checker, printable Advisor Prep Sheet, and free AI study planner handoff.
* Powered 100% locally in the browser via Pyodide (WebAssembly Python) using `program_defs.py`, `crs_parser.py`, `fec_check.py`, and `advise_student.py`.

### Antigravity Skills (`.agents/skills/`)
* **[`staffadvisor`](.agents/skills/staffadvisor/SKILL.md)**: Staff-facing advising & FEC triage skill backed deterministically by `scripts/advise_student.py` (`fec_check.py`, `crs_parser.py`, `program_defs.py`, `query_timetable.py`, and `handbook/*.pdf`).
* **[`studentadvisor`](.agents/skills/studentadvisor/SKILL.md)**: Student-facing advising skill enforcing second-person empathetic guidance, prominent EBE Handbook/FEC non-official disclaimers, and `--student-mode` single-student privacy guardrails.

### Standalone Web / Custom Gem System Prompts
* **[uct_ee_staffadvisor.md](uct_ee_staffadvisor.md)**: System prompt for a custom GPT/Gemini to prime a session to help staff advisors provide curriculum advice to students.
* **[uct_ee_studentadvisor.md](uct_ee_studentadvisor.md)**: A student-facing equivalent of the staff advising prompt. It presents itself as a supportive, empathetic assistant directly addressing the student and includes a disclaimer that the information generated is not official or definitive.
* **[uct_ee_genadvisors.md](uct_ee_genadvisors.md)**: Prompt/instructions for developer agents to regenerate or align the staff-facing and student-facing system prompts when the underlying curriculum rules in Python change.
* **[advising_workflow_guide.md](advising_workflow_guide.md)**: Practical workflow guide for department advisors on configuring and executing the AI-advising process.

## Key Concepts & Scenarios

The system checks various thresholds (e.g., N+1, N+2 rules, total credits, GPA) to assign progression codes:
* **CONT**: Continue (Good standing)
* **QUAL**: Qualify (Graduating)
* **RENN / FECR**: Progression defaults (Academic exclusion / FEC Review required)
* **SUPP / FECP / QUAS**: Conditional states depending on the outcome of Supplementary/Deferred exams.

The simulations generated in the Excel output include:
* `Curr`: Current progression status.
* `PY`: Assumes all current year courses are passed.
* `PS2`: Assumes all second-semester courses are passed.
* `PsPremB` / `PsPremW`: Best/worst case scenarios if supplementary/deferred exams are passed.
* `FsPremB` / `FsFrem`: Scenarios if supplementary exams are failed.

## Notes for Developers and AI Assistants

**Before making changes, please read the [.agents/AGENTS.md](.agents/AGENTS.md) file!**

* **MATLAB Legacy**: This codebase is a port of a legacy MATLAB script. You may notice artifacts of this history, such as 1-based indexing comments, variables named similarly to MATLAB cell arrays/structs, and certain logic patterns preserved to maintain strict output parity with the old system.
* **Primary Data Structure (`stinfo`)**: Data is heavily passed around as a list of dictionaries (`stinfo`). Each student record typically contains:
  - `sinfo`: Basic array of student metadata (ID, Name, Academic Program).
  - `ystats`: A `pandas.DataFrame` containing yearly aggregations (GPA, Term Credits, Cum Credits).
  - `srec`: A `pandas.DataFrame` detailing every course registration, mark (`perc`), symbol, and credits earned.
* **Data Modification**: Helper methods in `FECCheck` (like `flagsuppspassed` or `flagpassedwithmark`) create deep copies of a student's `ystats` and `srec` DataFrames, mutate them to simulate outcomes, and recalculate intermediate statistics like Term/Cumulative GPAs.
* **Dependencies**: Heavy reliance on `pandas` for tabular data manipulation, and `openpyxl` for formatted Excel reporting with header comments.
