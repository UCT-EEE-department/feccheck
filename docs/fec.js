/* UCT EEE All-Season FEC Progression & Curriculum Lifecycle App (Pyodide + Worker + .xlsx) */

const EEE_PROGS = new Set(["EB009", "EB809", "EB011", "EB811", "EB022", "EB822"]);
const DB_NAME = "uct_eee_feccheck_db";
const STORE_NAME = "crs_cache";
const DECISIONS_KEY = "uct_eee_fec_convenor_decisions_v2";
const CACHE_SCHEMA_VER = "v2";

const LENS_INFO = {
  eoy_exam: {
    title: "End-of-Year Pre-FEC (Before Jan Supps)",
    desc: "Nov/Dec FEC: Compares current marks vs awarded Supps/DEs passing. Easy CONT/QUAL clear immediately; SUPP/QUAS wait on Jan exams; RENN/FECR require Convenor review."
  },
  eoy_final: {
    title: "Post-Supp Final FEC (After Supps)",
    desc: "Jan/Feb FEC: Final standing after supplementary/deferred marks are entered. Flags FECP only if a mark (OS/DE) is still unresolved."
  },
  cleanup: {
    title: "Curriculum Cleanup (Post-Registration)",
    desc: "Feb/Mar & Aug Check: Assumes 100% of registered courses pass (PY). Flags Potential April/Sept Qualifiers (POTA/POTS), missing graduation cores, or under-registered students who will STILL exclude (RENN/FECR)."
  },
  midyear: {
    title: "Mid-Year FEC (After Sem 1 Exams)",
    desc: "June/July FEC: Uses actual Sem 1 marks and assumes ungraded Sem 2 courses pass (PS2 vs PsPremB). Separates on-track CONT students from mid-year qualifiers and severe Sem 1 failures."
  },
  curr: {
    title: "What-If: Current Graded Marks Only (Curr)",
    desc: "Strict snapshot of already-graded courses only — all blank in-progress and pending Supp/DE courses count as 0 credits."
  },
  py: {
    title: "What-If: Pass All Registered Courses (PY)",
    desc: "Simulates passing every course registered in the current year (PA)."
  },
  ps2: {
    title: "What-If: Pass All Sem 2 Courses (PS2)",
    desc: "Keeps Sem 1 marks as-is and simulates passing all Sem 2 ('S' and 'C') courses."
  },
  pspremb: {
    title: "What-If: Best Case — Supps & Remaining Pass (PsPremB)",
    desc: "Simulates awarded Supps passing at 50% plus all remaining blank/OS/DE courses passing."
  },
  fspremb: {
    title: "What-If: Supps Fail, Remaining Blank Pass (FsPremB)",
    desc: "Simulates all awarded Supps/DEs failing (UF) while blank in-progress courses pass."
  },
  fsfrem: {
    title: "What-If: Worst Case — All Pending & Blank Fail (FsFrem)",
    desc: "Simulates failing every pending Supp/DE/OS and every blank in-progress course."
  }
};

const REVIEW_PRIORITY = {
  RENN: 1,
  FECR: 2,
  FECP: 3,
  SUPP: 4,
  QUAS: 5,
  POTS: 6,
  POTA: 7,
  QUAL: 8,
  CONT: 9
};

let pyodideReady = false;
let pyodide = null;
let openpyxlLoaded = false;

let parsedStudents = [];
let courseTitlesMap = {};
let triageById = {};
let currentCrsCacheKey = "";
let triageRunToken = 0;

let activeLens = "eoy_exam";
let activeCodeFilter = "ALL";
let filteredIndices = [];
let currentPos = -1;
let lastRenderedAudit = null;

let passOverrides = new Set();
let failOverrides = new Set();
let convenorDecisions = {};

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function pcBadgeClass(pc) {
  if (pc === "QUAL" || pc === "FCH" || pc === "HONS") return "blue";
  if (pc === "CONT" || pc === "POTA" || pc === "POTS" || pc === "POTA/POTS") return "green";
  if (pc === "SUPP" || pc === "FECP" || pc === "QUAS") return "amber";
  return "red";
}

function actionFraming(pc) {
  if (pc === "CONT" || pc === "POTA" || pc === "POTS") {
    return { label: "✓ AUTO-CLEAR — Meets Progression Rule", cardCls: "clear-border", chipCls: "green" };
  }
  if (pc === "QUAL") {
    return { label: "✓ AUTO-CLEAR — Qualifies to Graduate", cardCls: "clear-border", chipCls: "blue" };
  }
  if (pc === "SUPP" || pc === "QUAS") {
    return { label: "⏳ CONDITIONAL — Awaiting Pending Supp / DE / Prac", cardCls: "", chipCls: "amber" };
  }
  if (pc === "RENN") {
    return { label: "🔴 MANDATORY CONVENOR REVIEW — Exclusion Triggered", cardCls: "renn-border", chipCls: "red" };
  }
  return { label: "🟠 CONVENOR REVIEW — Concession / Borderline", cardCls: "fecr-border", chipCls: "amber" };
}

async function fetchWithFallback(paths) {
  for (const p of paths) {
    try {
      const r = await fetch(p, { cache: "no-cache" });
      if (r.ok) return await r.text();
    } catch (_) {}
  }
  throw new Error("Could not fetch asset from: " + paths.join(", "));
}

function loadScriptDynamic(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error("Failed to load " + src));
    document.head.appendChild(s);
  });
}

// ---------------------------------------------------------------------------
// IndexedDB CRS & Multi-Lens Triage Cache + LocalStorage Convenor Notes
// ---------------------------------------------------------------------------
function openCrsDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains(STORE_NAME)) {
        req.result.createObjectStore(STORE_NAME);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function saveCrsToIdb(meta) {
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(meta, "latest");
      tx.oncomplete = () => res();
      tx.onerror = () => res();
    });
  } catch (_) {}
}

async function loadCrsFromIdb() {
  try {
    const db = await openCrsDb();
    return await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get("latest");
      req.onsuccess = () => res(req.result || null);
      req.onerror = () => res(null);
    });
  } catch (_) {
    return null;
  }
}

async function saveTriageToIdb(cacheKey, byIdObj) {
  if (!cacheKey) return;
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(byIdObj, `triage_${CACHE_SCHEMA_VER}_${cacheKey}`);
      tx.oncomplete = () => res();
      tx.onerror = () => res();
    });
  } catch (_) {}
}

async function loadTriageFromIdb(cacheKey) {
  if (!cacheKey) return null;
  try {
    const db = await openCrsDb();
    return await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get(`triage_${CACHE_SCHEMA_VER}_${cacheKey}`);
      req.onsuccess = () => res(req.result || null);
      req.onerror = () => res(null);
    });
  } catch (_) {
    return null;
  }
}

function decisionSlotKey(cid) {
  return `${activeLens}::${cid}`;
}

function loadConvenorDecisions() {
  try {
    const raw = localStorage.getItem(DECISIONS_KEY);
    if (raw) convenorDecisions = JSON.parse(raw) || {};
  } catch (_) {
    convenorDecisions = {};
  }
  updateExportBtnLabel();
}

function saveConvenorDecision() {
  if (currentPos < 0 || currentPos >= filteredIndices.length) return;
  const st = parsedStudents[filteredIndices[currentPos]];
  const dec = document.getElementById("convCodeSelect").value;
  const note = document.getElementById("convNoteInput").value;
  const k = decisionSlotKey(st.campusId);

  if (!dec && !note.trim()) {
    delete convenorDecisions[k];
  } else {
    convenorDecisions[k] = {
      decision: dec,
      note: note.trim(),
      updatedAt: new Date().toISOString()
    };
  }
  try {
    localStorage.setItem(DECISIONS_KEY, JSON.stringify(convenorDecisions));
  } catch (_) {}
  updateExportBtnLabel();
  populateDropdownOnly();
}

function getStudentConvenorEntry(cid) {
  return convenorDecisions[decisionSlotKey(cid)] || { decision: "", note: "" };
}

function updateExportBtnLabel() {
  const btn = document.getElementById("exportExcelBtn");
  if (!btn) return;
  btn.disabled = parsedStudents.length === 0 || !pyodideReady;
}

// ---------------------------------------------------------------------------
// Formatted Multi-Sheet .xlsx Excel Export
// ---------------------------------------------------------------------------
async function exportExcelWorkbook() {
  if (!pyodideReady || !parsedStudents.length) return;
  const btn = document.getElementById("exportExcelBtn");
  const origLabel = btn.textContent;
  try {
    const indicesToExport = filteredIndices.length > 0
      ? filteredIndices.slice()
      : parsedStudents.map((_, idx) => idx);

    // Ensure every student in the exported slice has full triage data computed
    const missing = indicesToExport
      .map((i) => parsedStudents[i])
      .filter((s) => !triageById[s.campusId] || !triageById[s.campusId].lenses);

    if (missing.length > 0) {
      const CHUNK = 25;
      for (let start = 0; start < missing.length; start += CHUNK) {
        btn.textContent = `⏳ Preparing Excel (${Math.min(start + CHUNK, missing.length)}/${missing.length})…`;
        await new Promise((r) => setTimeout(r, 15));
        const slice = missing.slice(start, start + CHUNK);
        pyodide.globals.set("_js_exp_crs", slice.map((s) => s.rawBlock).join("\n"));
        const res = JSON.parse(await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_exp_crs, "eoy-exam")`));
        triageById = { ...triageById, ...(res.by_id || {}) };
      }
      await saveTriageToIdb(currentCrsCacheKey, triageById);
      updateProcessAllBtn();
      applyFilters(true);
    }

    if (!openpyxlLoaded) {
      btn.textContent = "⏳ Loading Excel writer…";
      await pyodide.loadPackage(["openpyxl"]);
      openpyxlLoaded = true;
    }

    btn.textContent = "⏳ Building .xlsx…";
    await new Promise((r) => setTimeout(r, 15));

    const rowsPayload = indicesToExport.map((idx) => {
      const s = parsedStudents[idx];
      const conv = getStudentConvenorEntry(s.campusId);
      return {
        campusId: s.campusId,
        name: s.name,
        program: s.program,
        decision: conv.decision || "",
        note: conv.note || "",
        triage: triageById[s.campusId] || {}
      };
    });

    const streamTag = document.getElementById("streamFilter")?.value || "ALL";
    const lensMeta = LENS_INFO[activeLens] || { title: activeLens };

    pyodide.globals.set("_js_xlsx_payload", JSON.stringify({
      lens_key: activeLens,
      lens_label: lensMeta.title,
      rows: rowsPayload
    }));

    const b64 = await pyodide.runPythonAsync(`advise_student.generate_fec_excel_base64(_js_xlsx_payload)`);
    const binStr = atob(b64);
    const bytes = new Uint8Array(binStr.length);
    for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);

    const blob = new Blob([bytes], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `EEE_FEC_${activeLens}_${streamTag}_${new Date().toISOString().slice(0, 10)}.xlsx`;
    a.click();
    URL.revokeObjectURL(url);
  } catch (err) {
    console.error(err);
    showFecError("Excel export failed: " + err.message);
  } finally {
    btn.textContent = origLabel;
  }
}

// ---------------------------------------------------------------------------
// Boot Pyodide + feccheck Modules
// ---------------------------------------------------------------------------
async function initFecEngine() {
  const pill = document.getElementById("engineStatus");
  try {
    pill.textContent = "Starting Python (1/3)…";
    if (typeof loadPyodide === "undefined") {
      await loadScriptDynamic("https://unpkg.com/pyodide@0.26.4/pyodide.js");
    }
    pyodide = await loadPyodide({
      indexURL: "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/"
    });
    pill.textContent = "Loading pandas/numpy (2/3)…";
    await pyodide.loadPackage(["numpy", "pandas"]);

    pill.textContent = "Loading FECCheck (3/3)…";
    pyodide.FS.mkdirTree("/app");

    const v = "?v=20261129e";
    const files = [
      { dest: "/app/program_defs.py", urls: ["./py/program_defs.py" + v, "../program_defs.py"] },
      { dest: "/app/crs_parser.py", urls: ["./py/crs_parser.py" + v, "../crs_parser.py"] },
      { dest: "/app/fec_check.py", urls: ["./py/fec_check.py" + v, "../fec_check.py"] },
      { dest: "/app/advise_student.py", urls: ["./py/advise_student.py" + v, "../.agents/skills/staffadvisor/scripts/advise_student.py"] },
      { dest: "/app/timetable_schedule.json", urls: ["./py/timetable_schedule.json" + v, "../timetable_schedule.json"] }
    ];
    await Promise.all(files.map(async (f) => {
      const content = await fetchWithFallback(f.urls);
      pyodide.FS.writeFile(f.dest, content, { encoding: "utf8" });
    }));

    await pyodide.runPythonAsync(`
import os, sys
os.environ["FECCHECK_DIR"] = "/app"
if "/app" not in sys.path:
    sys.path.insert(0, "/app")
import advise_student
`);

    const meta = JSON.parse(await pyodide.runPythonAsync(`advise_student.get_catalog_metadata()`));
    if (meta.titles) {
      courseTitlesMap = { ...meta.titles, ...courseTitlesMap };
    }

    pyodideReady = true;
    pill.textContent = "FECCheck Ready ✓";
    pill.className = "pill ok";
    updateExportBtnLabel();

    if (currentPos >= 0 && currentPos < filteredIndices.length) {
      await runCurrentStudentAudit();
    }
    applyFilters(true);
  } catch (err) {
    console.error(err);
    pill.textContent = "Engine Error";
    pill.className = "pill err";
    showFecError("Failed to start browser FECCheck engine: " + err.message);
  }
}

function showFecError(msg) {
  const el = document.getElementById("auditErrorBanner");
  if (!msg) { el.style.display = "none"; return; }
  el.style.display = "block";
  el.textContent = msg;
}

// ---------------------------------------------------------------------------
// Parse CRS CSV, Auto-Detect Academic Season & Manage Background Worker
// ---------------------------------------------------------------------------
function parseCsvRow(line) {
  const out = [];
  let cur = "";
  let inQuotes = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === '"') {
      if (inQuotes && line[i + 1] === '"') { cur += '"'; i++; }
      else { inQuotes = !inQuotes; }
    } else if (ch === "," && !inQuotes) {
      out.push(cur); cur = "";
    } else {
      cur += ch;
    }
  }
  out.push(cur);
  return out;
}

async function indexCrsForFec(rawText, fileName, lastModifiedMs) {
  const lines = rawText.split(/\r?\n/);
  const allStudents = [];
  const titles = {};
  let current = null;
  const cidRe = /^[A-Z]{6}[0-9]{3}$/;
  const courseRe = /^[A-Z]{3}[0-9]{4}[A-Z]$/;

  let s1Total = 0, s1Blank = 0, s2Total = 0, s2Blank = 0, suppTokens = 0;

  for (const rawLine of lines) {
    if (!rawLine.trim()) continue;
    const cleaned = rawLine.replace(/""(.*?)""/g, '"$1"').trim().replace(/;+$/, "").replace(/^"+|"+$/g, "");
    if (!cleaned) continue;
    const row = parseCsvRow(cleaned);

    if (row.length > 2 && cidRe.test((row[2] || "").trim())) {
      if (current) {
        if (!current.hasFooter) current.lines.push(",Passed:,,,,");
        allStudents.push(current);
      }
      current = {
        name: `${(row[0] || "").trim()}, ${(row[1] || "").trim()}`,
        campusId: (row[2] || "").trim().toUpperCase(),
        program: (row[4] || "").trim().toUpperCase(),
        curYr: 0,
        latestYr: 0,
        yrStats: {},
        lines: [rawLine],
        hasFooter: false
      };
    } else if (current) {
      current.lines.push(rawLine);
      if (/^[0-9]{4}$/.test((row[0] || "").trim())) {
        current.curYr = Number(row[0].trim());
        current.latestYr = Math.max(current.latestYr, current.curYr);
        if (row[2]) current.program = row[2].trim().toUpperCase();
      }
      for (const base of [1, 8]) {
        if (row.length <= base + 5) continue;
        const rawCode = (row[base] || "").trim().slice(0, 8);
        if (!courseRe.test(rawCode)) continue;
        const cperc = (row[base + 1] || "").trim();
        const csym = (row[base + 2] || "").trim();
        const cname = (row[base + 5] || "").trim();
        if (cname && !titles[rawCode]) titles[rawCode] = cname;
        if (current.curYr >= 2024) {
          if (!current.yrStats[current.curYr]) {
            current.yrStats[current.curYr] = { s1T: 0, s1B: 0, s2T: 0, s2B: 0, supps: 0 };
          }
          const st = current.yrStats[current.curYr];
          const suff = rawCode[7];
          const isBlank = cperc === "" && csym === "";
          if (suff === "F") { st.s1T++; if (isBlank) st.s1B++; }
          if (suff === "S" || suff === "C") { st.s2T++; if (isBlank) st.s2B++; }
          if (csym === "FS" || cperc === "DE" || cperc === "OS" || cperc === "OSS") st.supps++;
        }
      }
      if (rawLine.includes("Passed:")) {
        current.hasFooter = true;
        allStudents.push(current);
        current = null;
      }
    }
  }
  if (current) {
    if (!current.hasFooter) current.lines.push(",Passed:,,,,");
    allStudents.push(current);
  }

  courseTitlesMap = { ...courseTitlesMap, ...titles };
  const eeeRaw = allStudents.filter((s) => EEE_PROGS.has(s.program));
  const maxCohortYr = eeeRaw.reduce((mx, s) => Math.max(mx, s.latestYr || 0), 0);
  for (const s of eeeRaw) {
    const st = s.yrStats[maxCohortYr];
    if (!st) continue;
    s1Total += st.s1T;
    s1Blank += st.s1B;
    s2Total += st.s2T;
    s2Blank += st.s2B;
    suppTokens += st.supps;
  }

  parsedStudents = eeeRaw
    .map((s) => ({
      name: s.name,
      campusId: s.campusId,
      program: s.program,
      rawBlock: s.lines.join("\n")
    }))
    .sort((a, b) => a.name.localeCompare(b.name));

  const dateStr = lastModifiedMs
    ? new Date(lastModifiedMs).toLocaleDateString("en-ZA", { day: "2-digit", month: "short", year: "numeric" })
    : "Unknown date";

  const pill = document.getElementById("crsPill");
  pill.textContent = `CRS: ${dateStr} (${parsedStudents.length} EEE)`;
  pill.className = "pill ok";

  document.getElementById("crsSummaryText").innerHTML =
    `<strong>CRS Loaded:</strong> <code>${escapeHtml(fileName)}</code> • File date: <strong>${dateStr}</strong> • ` +
    `<strong>${parsedStudents.length}</strong> EEE students.`;

  // Detect academic cycle stage from blank S1 vs S2 ratios
  const seasonBanner = document.getElementById("seasonDetectBanner");
  const s1BlankRatio = s1Total > 0 ? s1Blank / s1Total : 0;
  const s2BlankRatio = s2Total > 0 ? s2Blank / s2Total : 0;

  if (s1BlankRatio > 0.65 && s2BlankRatio > 0.65) {
    seasonBanner.style.display = "block";
    seasonBanner.innerHTML =
      `<strong>Detected Early-Year Registration Dump:</strong> Most Sem 1 &amp; Sem 2 marks are still blank. ` +
      `<button class="secondary small" style="margin-left:0.4rem;" onclick="setLens('cleanup')">Switch View to Curriculum Cleanup (PY)</button>`;
  } else if (s1BlankRatio < 0.35 && s2BlankRatio > 0.60) {
    seasonBanner.style.display = "block";
    seasonBanner.innerHTML =
      `<strong>Detected Mid-Year CRS Dump (${dateStr}):</strong> Sem 1 marks are in, while ${Math.round(s2BlankRatio * 100)}% of Sem 2 courses are ungraded. ` +
      `(In End-of-Year mode, ungraded Sem 2 courses count as 0 cr.) ` +
      `<button class="primary small" style="margin-left:0.4rem;" onclick="setLens('midyear')">Switch View to Mid-Year FEC (Assume Sem 2 Passes)</button>`;
  } else if (suppTokens === 0 && s2BlankRatio < 0.15 && s2Total > 50) {
    seasonBanner.style.display = "block";
    seasonBanner.innerHTML =
      `<strong>Detected Post-Supp Final CRS Dump:</strong> Sem 1 &amp; Sem 2 marks resolved with 0 pending supps. ` +
      `<button class="secondary small" style="margin-left:0.4rem;" onclick="setLens('eoy_final')">Switch View to Post-Supp Final FEC</button>`;
  } else {
    seasonBanner.style.display = "none";
  }

  const warnBanner = document.getElementById("crsWarningBanner");
  if (fileName.toUpperCase().includes("GPA") || parsedStudents.length === 0) {
    warnBanner.style.display = "block";
    warnBanner.innerHTML = `<strong>Warning:</strong> <code>${escapeHtml(fileName)}</code> has ${parsedStudents.length} EEE CRS records. Please select a valid CRS CSV dump.`;
  } else {
    warnBanner.style.display = "none";
  }

  document.getElementById("searchInput").disabled = false;
  document.getElementById("studentSelect").disabled = false;
  document.getElementById("streamFilter").disabled = false;
  document.getElementById("sortOrder").disabled = false;
  updateExportBtnLabel();

  currentCrsCacheKey = `${fileName}_${lastModifiedMs || 0}_${parsedStudents.length}`;
  const cachedTriage = await loadTriageFromIdb(currentCrsCacheKey);
  triageById = cachedTriage || {};
  updateProcessAllBtn();
  applyFilters(false);
}

function handleFilePicked(file) {
  if (!file) return;
  document.getElementById("crsPill").textContent = "Reading CRS…";
  const reader = new FileReader();
  reader.onload = async (e) => {
    const rawText = e.target.result;
    await saveCrsToIdb({
      rawText,
      fileName: file.name,
      lastModified: file.lastModified
    });
    await indexCrsForFec(rawText, file.name, file.lastModified);
  };
  reader.readAsText(file, "ISO-8859-1");
}

// ---------------------------------------------------------------------------
// Background Web Worker ("⚡ Process All")
// ---------------------------------------------------------------------------
let fecWorker = null;
let isWorkerRunning = false;

function updateProcessAllBtn(progressText) {
  const btn = document.getElementById("processAllBtn");
  if (!btn) return;
  if (!parsedStudents.length) {
    btn.disabled = true;
    btn.textContent = "⚡ Process All Students";
    return;
  }
  btn.disabled = false;
  if (isWorkerRunning) {
    btn.textContent = progressText || "⏳ Processing… (Stop)";
    return;
  }
  const doneCount = parsedStudents.filter((s) => Boolean(triageById[s.campusId]?.lenses)).length;
  const rem = parsedStudents.length - doneCount;
  if (rem === 0) {
    btn.textContent = `✓ All ${parsedStudents.length} Processed (Re-run)`;
  } else {
    btn.textContent = `⚡ Process All (${rem} remaining)`;
  }
}

function ensureFecWorker() {
  if (fecWorker) return fecWorker;
  fecWorker = new Worker("./fec-worker.js?v=20261129e");
  fecWorker.onmessage = async (ev) => {
    const msg = ev.data || {};
    if (msg.runId !== triageRunToken) return;

    if (msg.type === "STATUS") {
      updateProcessAllBtn(`⏳ ${msg.text}`);
    } else if (msg.type === "PROGRESS") {
      triageById = { ...triageById, ...(msg.by_id || {}) };
      updateProcessAllBtn(`⏳ Processing ${msg.done} / ${msg.total}… (Stop)`);
      saveTriageToIdb(currentCrsCacheKey, triageById);
      const streamVal = document.getElementById("streamFilter").value;
      const q = document.getElementById("searchInput").value.trim().toUpperCase();
      const streamMatches = [];
      for (let i = 0; i < parsedStudents.length; i++) {
        const s = parsedStudents[i];
        if (!matchesStream(s.program, streamVal)) continue;
        if (q && !s.campusId.includes(q) && !s.name.toUpperCase().includes(q)) continue;
        streamMatches.push(i);
      }
      renderTriageChips(streamMatches);
      populateDropdownOnly();
    } else if (msg.type === "DONE") {
      isWorkerRunning = false;
      await saveTriageToIdb(currentCrsCacheKey, triageById);
      updateProcessAllBtn();
      applyFilters(true);
    } else if (msg.type === "ERROR") {
      isWorkerRunning = false;
      updateProcessAllBtn();
      showFecError("Background worker error: " + msg.message);
    }
  };
  return fecWorker;
}

function triggerProcessAll(forceFullIfComplete) {
  if (!parsedStudents.length) return;
  if (isWorkerRunning) {
    triageRunToken++;
    if (fecWorker) fecWorker.postMessage({ type: "CANCEL" });
    isWorkerRunning = false;
    updateProcessAllBtn();
    return;
  }

  let targets = parsedStudents.filter((s) => !triageById[s.campusId]?.lenses);
  if (targets.length === 0 && forceFullIfComplete) {
    triageById = {};
    targets = parsedStudents.slice();
  }
  if (targets.length === 0) {
    updateProcessAllBtn();
    return;
  }

  isWorkerRunning = true;
  const runId = ++triageRunToken;
  updateProcessAllBtn(`⏳ Starting (${targets.length})…`);
  const w = ensureFecWorker();
  w.postMessage({
    type: "PROCESS_ALL",
    runId,
    students: targets.map((s) => ({ campusId: s.campusId, rawBlock: s.rawBlock }))
  });
}

// ---------------------------------------------------------------------------
// Lens Selection, Cohort Filtering & Prev/Next Navigation
// ---------------------------------------------------------------------------
function setLens(lensKey) {
  if (!LENS_INFO[lensKey]) return;
  document.getElementById("lensSelect").value = lensKey;
  onLensChanged();
}

function onLensChanged() {
  activeLens = document.getElementById("lensSelect").value;
  document.getElementById("lensDescriptionText").textContent = LENS_INFO[activeLens]?.desc || "";
  activeCodeFilter = "ALL";
  applyFilters(true);
  if (lastRenderedAudit) {
    const st = parsedStudents[filteredIndices[currentPos]];
    if (st) {
      const saved = getStudentConvenorEntry(st.campusId);
      document.getElementById("convCodeSelect").value = saved.decision || "";
      document.getElementById("convNoteInput").value = saved.note || "";
    }
    renderDashboard(lastRenderedAudit, passOverrides.size > 0 || failOverrides.size > 0);
  }
}

function getLensCodeForStudent(cid) {
  const t = triageById[cid];
  if (!t) return null;
  if (t.lenses && t.lenses[activeLens]) return t.lenses[activeLens].pc;
  return t.pc || null;
}

function matchesStream(prog, filterVal) {
  if (filterVal === "ALL") return true;
  if (filterVal === "EE_ALL") return prog === "EB009" || prog === "EB809";
  if (filterVal === "ME_ALL") return prog === "EB011" || prog === "EB811";
  if (filterVal === "EC_ALL") return prog === "EB022" || prog === "EB822";
  return prog === filterVal;
}

function matchesCodeFilter(cid, codeFilter) {
  if (codeFilter === "ALL") return true;
  if (codeFilter === "REVIEWED") {
    const d = getStudentConvenorEntry(cid);
    return Boolean(d.decision || d.note);
  }
  const t = triageById[cid];
  const code = getLensCodeForStudent(cid);
  if (!t || !code) return false;

  if (codeFilter === "AUTO_CLEAR") return ["CONT", "POTA", "POTS"].includes(code);
  if (codeFilter === "MUST_REVIEW") return ["RENN", "FECR", "FECP"].includes(code);
  if (codeFilter === "FECR_FECP") return ["FECR", "FECP"].includes(code);
  if (codeFilter === "SUPP_QUAS") return ["SUPP", "QUAS"].includes(code);
  if (codeFilter === "AA") return Boolean(t.aa_course);
  return code === codeFilter;
}

function renderTriageChips(streamMatches) {
  const chipsEl = document.getElementById("triageChips");
  if (!parsedStudents.length) return;

  let uncached = 0;
  const c = {
    ALL: streamMatches.length,
    AUTO_CLEAR: 0,
    QUAL: 0,
    SUPP: 0,
    QUAS: 0,
    RENN: 0,
    FECR: 0,
    FECP: 0,
    AA: 0,
    REVIEWED: 0
  };

  for (const idx of streamMatches) {
    const cid = parsedStudents[idx].campusId;
    const d = getStudentConvenorEntry(cid);
    if (d.decision || d.note) c.REVIEWED++;
    const t = triageById[cid];
    const code = getLensCodeForStudent(cid);
    if (!t || !code) { uncached++; continue; }
    if (["CONT", "POTA", "POTS"].includes(code)) c.AUTO_CLEAR++;
    else if (c[code] !== undefined) c[code]++;
    if (t.aa_course) c.AA++;
  }

  const hintHtml = uncached > 0
    ? `<span style="font-size:0.76rem; color:#0f766e; font-weight:600; align-self:center; margin-right:0.25rem;">(${uncached} unscanned — click "⚡ Process All" above)</span>`
    : "";

  const defs = [
    ["ALL", `All (${c.ALL})`, ""],
    ["AUTO_CLEAR", `✓ Auto-Clear CONT/POTA (${c.AUTO_CLEAR})`, "chip-clear"],
    ["QUAL", `✓ QUAL (${c.QUAL})`, "chip-clear"],
    ["SUPP", `⏳ SUPP (${c.SUPP})`, "chip-supp"],
    ["QUAS", `⏳ QUAS (${c.QUAS})`, "chip-supp"],
    ["RENN", `🔴 Must Review: RENN (${c.RENN})`, "chip-renn"],
    ["FECR", `🟠 Review: FECR (${c.FECR})`, "chip-review"],
    ["FECP", `🟠 Review: FECP (${c.FECP})`, "chip-review"],
    ["AA", `★ AA (${c.AA})`, "chip-supp"],
    ["REVIEWED", `✓ Convenor Noted (${c.REVIEWED})`, ""]
  ];

  chipsEl.innerHTML = hintHtml + defs.map(([key, label, extraCls]) =>
    `<button class="filter-chip ${extraCls} ${activeCodeFilter === key ? "active" : ""}" onclick="setCodeFilter('${key}')">${escapeHtml(label)}</button>`
  ).join("");
}

function setCodeFilter(key) {
  activeCodeFilter = key;
  applyFilters(false);
}

function applyFilters(preserveCurrentIfPossible) {
  const prevStudentIdx = (currentPos >= 0 && currentPos < filteredIndices.length) ? filteredIndices[currentPos] : null;
  const streamVal = document.getElementById("streamFilter").value;
  const sortVal = document.getElementById("sortOrder").value;
  const q = document.getElementById("searchInput").value.trim().toUpperCase();

  const streamMatches = [];
  for (let i = 0; i < parsedStudents.length; i++) {
    const s = parsedStudents[i];
    if (!matchesStream(s.program, streamVal)) continue;
    if (q && !s.campusId.includes(q) && !s.name.toUpperCase().includes(q)) continue;
    streamMatches.push(i);
  }
  renderTriageChips(streamMatches);

  filteredIndices = streamMatches.filter((i) => matchesCodeFilter(parsedStudents[i].campusId, activeCodeFilter));

  filteredIndices.sort((ia, ib) => {
    const a = parsedStudents[ia];
    const b = parsedStudents[ib];
    const ca = getLensCodeForStudent(a.campusId);
    const cb = getLensCodeForStudent(b.campusId);
    const ta = triageById[a.campusId];
    const tb = triageById[b.campusId];

    if (sortVal === "REVIEW_FIRST" && ca && cb) {
      const ra = REVIEW_PRIORITY[ca] ?? 50;
      const rb = REVIEW_PRIORITY[cb] ?? 50;
      if (ra !== rb) return ra - rb;
    } else if (sortVal === "CLEAR_FIRST" && ca && cb) {
      const ra = REVIEW_PRIORITY[ca] ?? 50;
      const rb = REVIEW_PRIORITY[cb] ?? 50;
      if (ra !== rb) return rb - ra;
    } else if (sortVal === "AYOS" && ta && tb) {
      if (tb.est_ayos !== ta.est_ayos) return tb.est_ayos - ta.est_ayos;
    } else if (sortVal === "GPA_ASC" && ta && tb) {
      if (ta.gpa !== tb.gpa) return ta.gpa - tb.gpa;
    }
    return a.name.localeCompare(b.name);
  });

  populateDropdownOnly();

  if (filteredIndices.length === 0) {
    currentPos = -1;
    updateNavButtons();
    document.getElementById("fecDashboard").style.display = "none";
    return;
  }

  let nextPos = 0;
  if (preserveCurrentIfPossible && prevStudentIdx !== null) {
    const found = filteredIndices.indexOf(prevStudentIdx);
    if (found !== -1) nextPos = found;
  }
  selectFilteredPosition(nextPos);
}

function populateDropdownOnly() {
  const sel = document.getElementById("studentSelect");
  sel.innerHTML = "";
  filteredIndices.forEach((sIdx, pos) => {
    const s = parsedStudents[sIdx];
    const t = triageById[s.campusId];
    const code = getLensCodeForStudent(s.campusId);
    const dec = getStudentConvenorEntry(s.campusId);
    const pcTag = code ? ` [${code}${t?.aa_course ? " • AA" : ""}]` : "";
    const checkMark = (dec.decision || dec.note) ? " ✓" : "";
    const opt = document.createElement("option");
    opt.value = String(pos);
    opt.textContent = `${s.campusId} — ${s.name} (${s.program})${pcTag}${checkMark}`;
    sel.appendChild(opt);
  });
  if (currentPos >= 0 && currentPos < filteredIndices.length) {
    sel.value = String(currentPos);
  }
}

function onDropdownChanged() {
  const pos = Number(document.getElementById("studentSelect").value);
  if (!Number.isNaN(pos)) selectFilteredPosition(pos);
}

function stepStudent(delta) {
  const target = currentPos + delta;
  if (target >= 0 && target < filteredIndices.length) selectFilteredPosition(target);
}

function updateNavButtons() {
  const total = filteredIndices.length;
  document.getElementById("posCounter").textContent = total > 0 ? `${currentPos + 1} / ${total}` : "0 / 0";
  document.getElementById("prevBtn").disabled = currentPos <= 0;
  document.getElementById("nextBtn").disabled = currentPos < 0 || currentPos >= total - 1;
}

async function selectFilteredPosition(pos) {
  currentPos = pos;
  passOverrides.clear();
  failOverrides.clear();
  document.getElementById("studentSelect").value = String(pos);
  updateNavButtons();

  const st = parsedStudents[filteredIndices[currentPos]];
  const saved = getStudentConvenorEntry(st.campusId);
  document.getElementById("convCodeSelect").value = saved.decision || "";
  document.getElementById("convNoteInput").value = saved.note || "";

  await runCurrentStudentAudit();
}

// ---------------------------------------------------------------------------
// Single-Student Audit & Rendering
// ---------------------------------------------------------------------------
function toggleSimCourse(code, mode) {
  if (mode === "pass") {
    failOverrides.delete(code);
    if (passOverrides.has(code)) passOverrides.delete(code);
    else passOverrides.add(code);
  } else {
    passOverrides.delete(code);
    if (failOverrides.has(code)) failOverrides.delete(code);
    else failOverrides.add(code);
  }
  runCurrentStudentAudit();
}

function resetWhatIf() {
  passOverrides.clear();
  failOverrides.clear();
  runCurrentStudentAudit();
}

async function runCurrentStudentAudit() {
  if (currentPos < 0 || currentPos >= filteredIndices.length || !pyodideReady) return;
  showFecError("");
  const st = parsedStudents[filteredIndices[currentPos]];

  const hasSim = passOverrides.size > 0 || failOverrides.size > 0;
  document.getElementById("resetSimBtn").style.display = hasSim ? "inline-flex" : "none";

  pyodide.globals.set("_js_fec_req", JSON.stringify({
    excerpt: st.rawBlock,
    pass_courses: Array.from(passOverrides),
    fail_courses: Array.from(failOverrides),
    course_titles: courseTitlesMap
  }));

  const resJson = await pyodide.runPythonAsync(`
import json as _json
_r = _json.loads(_js_fec_req)
advise_student.run_browser_audit(
    _r["excerpt"],
    pass_courses=_r["pass_courses"],
    fail_courses=_r["fail_courses"],
    propose_courses=[],
    phase="eoy-exam",
    course_titles=_r["course_titles"],
)
`);
  const parsed = JSON.parse(resJson);
  if (parsed.error) {
    showFecError(parsed.error);
    return;
  }

  lastRenderedAudit = parsed.audit;

  if (!hasSim) {
    const s = parsed.audit.standing;
    const p = parsed.audit.profile;
    triageById[st.campusId] = {
      name: p.name,
      program: p.program_code,
      aspect: p.aspect,
      ayos_crs: p.crs_ayos,
      pc: s.fec_decision_pc,
      actual_pc: s.actual_pc,
      pcsp_pc: s.pcsp_pc,
      pmess: s.fec_decision_pmess,
      aa_course: s.aa_course === "None" ? "" : s.aa_course,
      suppdes: s.outstanding_supps || [],
      suppdecr: s.suppdecr || 0,
      ccyfailed: s.failed_current_year || [],
      cmissing: parsed.audit.certification?.cmissing_raw || [],
      est_ayos: p.est_ayos,
      eedur: p.eedur,
      nstrikes: p.nstrikes,
      lcrp: s.lcrp,
      totalcr: s.totalcr,
      rcurcr: s.rcurcr,
      ccrp: s.ccrp,
      gpa: s.gpa,
      np1crpy: s.np1crpy,
      np2crpy: s.np2crpy,
      hons: "",
      comments: p.comments || "",
      lenses: parsed.audit.lenses
    };
    populateDropdownOnly();
    updateProcessAllBtn();
    saveTriageToIdb(currentCrsCacheKey, triageById);
  }

  document.getElementById("fecDashboard").style.display = "block";
  renderDashboard(parsed.audit, hasSim);
}

function renderDashboard(audit, hasSim) {
  const p = audit.profile;
  const s = audit.standing;
  const c = audit.certification;
  const lensObj = audit.lenses?.[activeLens] || {
    pc: s.fec_decision_pc,
    pmess: s.fec_decision_pmess,
    ccrp: s.ccrp,
    totalcr: s.totalcr,
    alt_pc: s.pcsp_pc,
    alt_pmess: s.pcsp_pmess
  };

  const strikeBadge = p.nstrikes > 0
    ? `<span class="badge red">Prior Strikes: ${p.nstrikes}</span>`
    : `<span class="badge green">0 Prior Strikes</span>`;
  const aspectBadge = p.aspect ? `<span class="badge blue">ASPECT (N=5)</span>` : "";

  document.getElementById("heroIdentity").innerHTML = `
    <div style="display:flex; flex-wrap:wrap; align-items:center; gap:0.5rem; margin-bottom:0.3rem;">
      <h2 style="margin:0; font-size:1.3rem;">${escapeHtml(p.name)}</h2>
      <code style="font-size:0.95rem; font-weight:700;">${escapeHtml(p.campus_id)}</code>
      ${p.empl_id ? `<span style="color:#475569; font-size:0.82rem;">(Empl: ${escapeHtml(p.empl_id)})</span>` : ""}
      ${aspectBadge}
      ${strikeBadge}
    </div>
    <div style="font-size:0.88rem; color:#334155; line-height:1.6;">
      <strong>${escapeHtml(p.program_code)}</strong> — ${escapeHtml(p.program_name)}<br/>
      <strong>First EEE Reg:</strong> ${p.first_eee_reg} (First UCT: ${p.first_uct_reg}) • ${escapeHtml(p.tfer_description)}<br/>
      <strong>EEE Duration:</strong> Year <strong>${p.eedur}</strong> of N=${s.N} (Unbroken: ${p.ubdrdur} yr) •
      <strong>CRS AYOS:</strong> ${escapeHtml(p.crs_ayos || "-")} (Est. Year ${p.est_ayos})
      ${p.single_sem_reg ? ' • <span class="badge amber">Single-Sem Reg</span>' : ""}
    </div>
  `;

  const mainPc = lensObj.pc;
  const mainCls = pcBadgeClass(mainPc);
  const framing = actionFraming(mainPc);
  const lensTitle = LENS_INFO[activeLens]?.title || activeLens;

  document.getElementById("heroDecision").innerHTML = `
    <div class="decision-card ${framing.cardCls}">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:0.5rem;">
        <div>
          <div style="font-size:0.73rem; text-transform:uppercase; color:#475569; font-weight:700;">
            ${hasSim ? "Custom Course Pass/Fail Test • " : ""}${escapeHtml(lensTitle)}
          </div>
          <div style="margin-top:0.2rem;"><span class="badge ${framing.chipCls}">${escapeHtml(framing.label)}</span></div>
          <div style="font-size:0.82rem; color:#1e293b; margin-top:0.28rem; font-weight:500;">${escapeHtml(lensObj.pmess || "Meets progression requirement")}</div>
        </div>
        <span class="badge ${mainCls} big-pc">${escapeHtml(mainPc)}</span>
      </div>

      <div class="vs-row">
        <div class="vs-box">
          <div style="color:#475569; font-size:0.71rem; text-transform:uppercase;">Graded Now (Curr)</div>
          <div><span class="badge ${pcBadgeClass(s.actual_pc)}">${escapeHtml(s.actual_pc)}</span> <span style="color:#475569;">(${s.ccrp} cr)</span></div>
        </div>
        <div class="vs-box">
          <div style="color:#475569; font-size:0.71rem; text-transform:uppercase;">Pass All Registered (PY)</div>
          <div><span class="badge ${pcBadgeClass(audit.lenses?.cleanup?.pc || "")}">${escapeHtml(audit.lenses?.cleanup?.pc || "-")}</span> <span style="color:#475569;">(${audit.lenses?.py?.ccrp ?? "-"} cr)</span></div>
        </div>
      </div>
    </div>
  `;

  // Hero callout alerts
  let alerts = "";
  if (s.outstanding_supps && s.outstanding_supps.length > 0) {
    alerts += `<div class="banner warn" style="margin:0.4rem 0;">
      <strong>Pending Supplementary / Deferred / OS Exams (${s.outstanding_supps.length} course(s), ${s.suppdecr} cr):</strong>
      <code>${escapeHtml(s.outstanding_supps.join(", "))}</code>
    </div>`;
  }
  if (s.aa_course && s.aa_course !== "None") {
    alerts += `<div class="banner warn" style="margin:0.4rem 0; border-color:#d97706;">
      <strong>★ Additional Assessment Candidate:</strong> Passing single failed exam course <code>${escapeHtml(s.aa_course)}</code> allows graduation (<code>QUAL</code>)!
    </div>`;
  }
  if (s.failed_current_year && s.failed_current_year.length > 0) {
    alerts += `<div class="banner err" style="margin:0.4rem 0;">
      <strong>Failed Courses in ${p.current_year} (${s.failed_current_year.length}):</strong>
      <code>${escapeHtml(s.failed_current_year.join(", "))}</code>
    </div>`;
  }
  if (mainPc === "QUAL" || mainPc === "POTA" || mainPc === "POTS" || s.pcsp_pc === "QUAL") {
    alerts += `<div class="banner info" style="margin:0.4rem 0;">
      <strong>Graduation &amp; Honours Check:</strong> ${escapeHtml(s.honours_eligibility)} • <code>EEE4022</code> mark: <strong>${s.res4022 >= 0 ? s.res4022 + "%" : "N/A"}</strong>
    </div>`;
  }
  document.getElementById("heroAlerts").innerHTML = alerts;

  // 6-Metric Strip
  document.getElementById("metricsStrip").innerHTML = `
    <div class="stat-box">
      <div class="lbl">Total EEE Credits</div>
      <div class="val">${lensObj.totalcr} / ${s.rcurcr}</div>
      <div class="note">Graded now: ${s.totalcr} cr</div>
    </div>
    <div class="stat-box">
      <div class="lbl">${p.current_year} Credits (View)</div>
      <div class="val">${lensObj.ccrp} cr</div>
      <div class="note">Graded now: ${s.ccrp} cr${s.suppdecr > 0 ? ` (+${s.suppdecr} supp)` : ""}</div>
    </div>
    <div class="stat-box">
      <div class="lbl">Prior Year Passed</div>
      <div class="val">${s.lcrp} cr</div>
      <div class="note">Prior strikes: ${p.nstrikes}</div>
    </div>
    <div class="stat-box">
      <div class="lbl">FEC GPA</div>
      <div class="val">${s.gpa.toFixed(2)}%</div>
      <div class="note">Rounded: ${s.gpa_rounded}%</div>
    </div>
    <div class="stat-box">
      <div class="lbl">N+1 Pace (${s.N + 1} yrs)</div>
      <div class="val">${s.rem_years_np1 > 0 ? Math.ceil(s.np1crpy) + " cr/yr" : "Past N+1"}</div>
      <div class="note">${s.rem_years_np1} yr(s) left in N+1</div>
    </div>
    <div class="stat-box">
      <div class="lbl">N+2 Pace (${s.N + 2} yrs)</div>
      <div class="val">${s.rem_years_np2 > 0 ? Math.ceil(s.np2crpy) + " cr/yr" : "At/Past N+2"}</div>
      <div class="note">${s.rem_years_np2} yr(s) left in N+2</div>
    </div>
  `;

  // Current year courses
  document.getElementById("currYearHeading").textContent = `${p.current_year} Course Registrations (${audit.current_year_courses.length})`;
  const currRows = audit.current_year_courses.map((r) => {
    const stCls = r.status === "Passed" ? "green" : (r.status === "Failed" ? "red" : "amber");
    const attBadge = r.attempts >= 3
      ? ` <span class="badge red" title="Taken ${r.attempts} times">${r.attempts}×</span>`
      : (r.attempts === 2 ? ` <span class="badge amber" title="2nd attempt">2×</span>` : "");
    const isP = passOverrides.has(r.course);
    const isF = failOverrides.has(r.course);
    return `<tr>
      <td><code>${escapeHtml(r.course)}</code>${attBadge}</td>
      <td>${escapeHtml(r.title)}</td>
      <td>${r.cre}/${r.crt}</td>
      <td><strong>${escapeHtml(r.perc || "-")}</strong> <span style="color:#475569;">(${escapeHtml(r.symbol || "-")})</span></td>
      <td><span class="badge ${stCls}">${escapeHtml(r.status)}</span></td>
      <td style="white-space:nowrap;">
        <button class="secondary small ${isP ? "active-ovr" : ""}" onclick="toggleSimCourse('${r.course}','pass')">Pass</button>
        <button class="secondary small ${isF ? "active-ovr" : ""}" onclick="toggleSimCourse('${r.course}','fail')">Fail</button>
      </td>
    </tr>`;
  }).join("");
  document.getElementById("currCoursesBox").innerHTML = `
    <table>
      <thead><tr><th>Course</th><th>Title</th><th>Cr</th><th>Mark (Sym)</th><th>Status</th><th>What-If</th></tr></thead>
      <tbody>${currRows || '<tr><td colspan="6">No courses in latest year.</td></tr>'}</tbody>
    </table>
  `;

  // Yearly summary (ystats)
  const yRows = (audit.yearly_summary || []).map((y) => {
    const pc = String(y.pcode || "").trim();
    const isStrike = ["FECR", "RACC", "RENN"].includes(pc);
    const pcHtml = pc
      ? `<span class="badge ${isStrike ? "red" : (pc === "CONT" || pc === "QUAL" ? "green" : "amber")}">${escapeHtml(pc)}</span>`
      : "-";
    return `<tr>
      <td><strong>${y.yr}</strong></td>
      <td><code>${escapeHtml(y.preg)}</code></td>
      <td>${escapeHtml(y.ayosn)}</td>
      <td>${pcHtml}</td>
      <td>${y.TE ?? "-"}</td>
      <td>${y.CE ?? "-"}</td>
      <td>${y.Term != null ? Number(y.Term).toFixed(1) : "-"}</td>
      <td>${y.Cum != null ? Number(y.Cum).toFixed(1) : "-"}</td>
    </tr>`;
  }).join("");
  document.getElementById("ystatsBox").innerHTML = `
    <table>
      <thead><tr><th>Year</th><th>Prog</th><th>AYOS</th><th>PCode</th><th>TE</th><th>CE</th><th>Term%</th><th>Cum%</th></tr></thead>
      <tbody>${yRows}</tbody>
    </table>
  `;

  // Clickable Scenarios + Yearly Activities Matrix
  const rowLensMap = [
    ["eoy_exam", "Nov/Dec EOY Pre-FEC", "Current marks vs awarded Supps/DEs passing", audit.lenses.eoy_exam],
    ["cleanup", "Curriculum Cleanup (PY)", "Assumes all registered courses pass (POTA/POTS/Risk)", audit.lenses.cleanup],
    ["midyear", "June/July Mid-Year FEC", "Actual Sem 1 marks + assumes Sem 2 passes", audit.lenses.midyear],
    ["eoy_final", "Jan/Feb Post-Supp Final", "Definitive standing after Supps/DEs resolved", audit.lenses.eoy_final],
    ["curr", "Raw: Current Graded (Curr)", "Pending & blank = 0 cr", audit.lenses.curr],
    ["pspremb", "Raw: Best Case (PsPremB)", "Supps (50%) + remaining blank/OS/DE pass", audit.lenses.pspremb],
    ["fspremb", "Raw: Supps Fail, Rest Pass", "Awarded supps fail; blank in-progress pass", audit.lenses.fspremb],
    ["fsfrem", "Raw: Worst Case (FsFrem)", "All supps & blank courses fail", audit.lenses.fsfrem]
  ];

  const scRows = rowLensMap.map(([lKey, label, cond, obj]) => {
    if (!obj) return "";
    const isAct = activeLens === lKey ? "active-scen-row" : "";
    return `<tr class="${isAct}" style="cursor:pointer;" onclick="setLens('${lKey}')" title="Click to switch entire cohort view to '${escapeHtml(label)}'">
      <td><strong>${escapeHtml(label)}</strong><div style="font-size:0.73rem; color:#475569;">${escapeHtml(cond)}</div></td>
      <td><span class="badge ${pcBadgeClass(obj.pc)}">${escapeHtml(obj.pc)}</span></td>
      <td>${escapeHtml(obj.pmess || "-")}</td>
      <td>${obj.totalcr}</td>
      <td>${obj.ccrp}</td>
    </tr>`;
  }).join("");
  document.getElementById("scenariosBox").innerHTML = `
    <table>
      <thead><tr><th>FEC Activity / Scenario</th><th>Code</th><th>Trigger / Notes</th><th>Tot Cr</th><th>Yr Cr</th></tr></thead>
      <tbody>${scRows}</tbody>
    </table>
  `;

  // Certification (tcert)
  const missingCores = [...c.active_cores, ...c.outstanding_cores];
  const missHtml = missingCores.map((m) =>
    `<li><code>${escapeHtml(m.code)}</code> — ${escapeHtml(m.title)} (${m.credits} cr) • <span style="color:#92400e;">${escapeHtml(m.status)}</span></li>`
  ).join("");
  const neHtml = c.necore.map((g) =>
    `<li><strong>${g.id}</strong> (${g.passed_count}/${g.required_count}): <span class="badge ${g.satisfied ? "green" : "amber"}">${g.satisfied ? "Met ✓" : "Unmet"}</span> — <code>${escapeHtml(g.evidence || "None")}</code></li>`
  ).join("");
  const ceHtml = c.cecore.map((g) =>
    `<li><strong>48cr Basket</strong> (${g.earned_credits}/${g.required_credits} cr): <span class="badge ${g.satisfied ? "green" : "amber"}">${g.satisfied ? "Met ✓" : "Unmet"}</span> — <code>${escapeHtml(g.evidence || "None")}</code></li>`
  ).join("");

  document.getElementById("tcertBox").innerHTML = `
    <p style="margin-top:0;"><strong>Core Courses Passed:</strong> ${c.core_passed_count} / ${c.core_total_count} • <strong>Honours:</strong> ${escapeHtml(s.honours_eligibility)}</p>
    ${p.comments ? `<p style="font-size:0.8rem; color:#475569; margin:0.35rem 0;"><strong>Spec &amp; Equivalencies:</strong> ${escapeHtml(p.comments)}</p>` : ""}
    <h3>Unpassed Core Courses (${missingCores.length})</h3>
    <ul>${missHtml || "<li>All core courses satisfied!</li>"}</ul>
    <h3>Specialist &amp; Basket Electives</h3>
    <ul>${neHtml}${ceHtml}</ul>
  `;

  // Full multi-year course history
  const full = audit.full_srec || [];
  document.getElementById("fullCourseCount").textContent = String(full.length);
  const fullRows = full.map((r) => `<tr>
    <td>${r.yt}</td>
    <td><code>${escapeHtml(r.course)}</code></td>
    <td>${escapeHtml(r.coursen || courseTitlesMap[r.course] || r.course)}</td>
    <td><strong>${escapeHtml(r.perc || "-")}</strong> (${escapeHtml(r.symbol || "-")})</td>
    <td>${r.cre}/${r.crt}</td>
  </tr>`).join("");
  document.getElementById("fullHistoryBox").innerHTML = `
    <table>
      <thead><tr><th>Year</th><th>Course</th><th>Title</th><th>Mark (Symbol)</th><th>Credits</th></tr></thead>
      <tbody>${fullRows}</tbody>
    </table>
  `;
}

// ---------------------------------------------------------------------------
// Keyboard Navigation & Init
// ---------------------------------------------------------------------------
window.addEventListener("keydown", (e) => {
  const tag = (e.target?.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.key === "ArrowRight") {
    e.preventDefault();
    stepStudent(1);
  } else if (e.key === "ArrowLeft") {
    e.preventDefault();
    stepStudent(-1);
  }
});

window.addEventListener("DOMContentLoaded", async () => {
  initFecEngine();
  try { loadConvenorDecisions(); } catch (_) {}
  const cached = await loadCrsFromIdb();
  if (cached && cached.rawText) {
    await indexCrsForFec(cached.rawText, cached.fileName || "CURRENT_ADVISING_CRS.csv", cached.lastModified);
  }
});
