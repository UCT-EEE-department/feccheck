/* UCT EEE Programme Convenor Pre-FEC Review App (Pyodide + Shared IndexedDB) */

const EEE_PROGS = new Set(["EB009", "EB809", "EB011", "EB811", "EB022", "EB822"]);
const DB_NAME = "uct_eee_feccheck_db";
const STORE_NAME = "crs_cache";
const DECISIONS_KEY = "uct_eee_fec_convenor_decisions_v1";

const RISK_RANK = {
  RENN: 1,
  FECR: 2,
  FECP: 3,
  SUPP: 4,
  QUAS: 5,
  QUAL: 6,
  CONT: 7
};

let pyodideReady = false;
let pyodide = null;
let parsedStudents = []; // EEE students extracted from CRS
let courseTitlesMap = {};
let triageById = {};     // { [campusId]: { pc, actual_pc, pcsp_pc, pmess, aa_course, suppdes, ... } }
let activeCodeFilter = "ALL";
let filteredIndices = []; // indices into parsedStudents
let currentPos = -1;      // index into filteredIndices

let passOverrides = new Set();
let failOverrides = new Set();
let convenorDecisions = {}; // { [campusId]: { decision, note, updatedAt } }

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

async function fetchWithFallback(paths) {
  for (const p of paths) {
    try {
      const r = await fetch(p, { cache: "no-cache" });
      if (r.ok) return await r.text();
    } catch (_) {}
  }
  throw new Error("Could not fetch asset from: " + paths.join(", "));
}

// ---------------------------------------------------------------------------
// Shared IndexedDB CRS Cache + LocalStorage Convenor Decisions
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
    await new Promise((res, rej) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(meta, "latest");
      tx.oncomplete = () => res();
      tx.onerror = () => rej(tx.error);
    });
  } catch (_) {}
}

async function loadCrsFromIdb() {
  try {
    const db = await openCrsDb();
    return await new Promise((res, rej) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get("latest");
      req.onsuccess = () => res(req.result || null);
      req.onerror = () => rej(req.error);
    });
  } catch (_) {
    return null;
  }
}

function loadConvenorDecisions() {
  try {
    const raw = localStorage.getItem(DECISIONS_KEY);
    if (raw) convenorDecisions = JSON.parse(raw) || {};
  } catch (_) {
    convenorDecisions = {};
  }
  updateExportBtnVisibility();
}

function saveConvenorDecision() {
  if (currentPos < 0 || currentPos >= filteredIndices.length) return;
  const st = parsedStudents[filteredIndices[currentPos]];
  const dec = document.getElementById("convCodeSelect").value;
  const note = document.getElementById("convNoteInput").value;
  if (!dec && !note.trim()) {
    delete convenorDecisions[st.campusId];
  } else {
    convenorDecisions[st.campusId] = {
      name: st.name,
      program: st.program,
      feccheck_pc: triageById[st.campusId]?.pc || "",
      decision: dec,
      note: note.trim(),
      updatedAt: new Date().toISOString()
    };
  }
  try {
    localStorage.setItem(DECISIONS_KEY, JSON.stringify(convenorDecisions));
  } catch (_) {}
  updateExportBtnVisibility();
  populateDropdownOnly();
}

function updateExportBtnVisibility() {
  const btn = document.getElementById("exportDecisionsBtn");
  if (!btn) return;
  const hasStudents = parsedStudents.length > 0;
  btn.disabled = !hasStudents;
  const notedCount = Object.keys(convenorDecisions).length;
  btn.textContent = notedCount > 0 ? `Export Decisions .csv (${notedCount} noted)` : "Export Decisions (.csv)";
}

function exportConvenorDecisionsCsv() {
  const indicesToExport = filteredIndices.length > 0
    ? filteredIndices
    : parsedStudents.map((_, idx) => idx);

  const rows = [[
    "Campus_ID", "Name", "Program", "FECCheck_Code", "Worst_Case_Now",
    "If_Supps_Pass", "Convenor_Review", "Final_Code", "Pending_Supps",
    "AA_Course", "Total_Cr", "Year_Cr", "GPA", "Note"
  ]];

  for (const idx of indicesToExport) {
    const s = parsedStudents[idx];
    const t = triageById[s.campusId] || {};
    const d = convenorDecisions[s.campusId] || {};
    const fecCode = t.pc || "";
    const convChoice = d.decision || "";
    const finalCode = (convChoice && convChoice !== "AGREE") ? convChoice : fecCode;
    rows.push([
      s.campusId,
      s.name,
      s.program,
      fecCode,
      t.actual_pc || "",
      t.pcsp_pc || "",
      convChoice || "Unreviewed",
      finalCode,
      (t.suppdes || []).join(" "),
      t.aa_course || "",
      t.totalcr ?? "",
      t.ccrp ?? "",
      t.gpa ?? "",
      d.note || ""
    ]);
  }

  const streamTag = document.getElementById("streamFilter")?.value || "ALL";
  const csvContent = rows.map((r) =>
    r.map((cell) => `"${String(cell).replace(/"/g, '""')}"`).join(",")
  ).join("\n");

  const blob = new Blob([csvContent], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `EEE_FEC_Decisions_${streamTag}_${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

// ---------------------------------------------------------------------------
// Boot Pyodide + feccheck Modules
// ---------------------------------------------------------------------------
let currentCrsCacheKey = "";
let triageRunToken = 0;

function loadScriptDynamic(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error("Failed to load " + src));
    document.head.appendChild(s);
  });
}

async function saveTriageToIdb(cacheKey, byIdObj) {
  if (!cacheKey) return;
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(byIdObj, "triage_" + cacheKey);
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
      const req = tx.objectStore(STORE_NAME).get("triage_" + cacheKey);
      req.onsuccess = () => res(req.result || null);
      req.onerror = () => res(null);
    });
  } catch (_) {
    return null;
  }
}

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

    const v = "?v=20261129d";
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

    // Render currently selected student IMMEDIATELY (~80ms) with zero cohort blocking!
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
// Parse CRS CSV & Run Batch Cohort Triage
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
        lines: [rawLine],
        hasFooter: false
      };
    } else if (current) {
      current.lines.push(rawLine);
      if (/^[0-9]{4}$/.test((row[0] || "").trim()) && row[2]) {
        current.program = row[2].trim().toUpperCase();
      }
      for (let k = 0; k + 5 < row.length; k += 8) {
        const ccode = (row[k] || "").trim();
        const cname = (row[k + 2] || "").trim();
        if (courseRe.test(ccode) && cname && !titles[ccode]) {
          titles[ccode] = cname;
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
  parsedStudents = allStudents
    .filter((s) => EEE_PROGS.has(s.program))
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
    `<strong>${parsedStudents.length}</strong> EEE students ready for FEC review.`;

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
  updateExportBtnVisibility();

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
    btn.textContent = progressText || "⏳ Processing… (Click to Stop)";
    return;
  }
  const doneCount = parsedStudents.filter((s) => Boolean(triageById[s.campusId])).length;
  const rem = parsedStudents.length - doneCount;
  if (rem === 0) {
    btn.textContent = `✓ All ${parsedStudents.length} Processed (Re-run)`;
  } else {
    btn.textContent = `⚡ Process All (${rem} remaining)`;
  }
}

function ensureFecWorker() {
  if (fecWorker) return fecWorker;
  fecWorker = new Worker("./fec-worker.js?v=20261129d");
  fecWorker.onmessage = async (ev) => {
    const msg = ev.data || {};
    if (msg.runId !== triageRunToken) return;

    if (msg.type === "STATUS") {
      updateProcessAllBtn(`⏳ ${msg.text}`);
    } else if (msg.type === "PROGRESS") {
      triageById = { ...triageById, ...(msg.by_id || {}) };
      updateProcessAllBtn(`⏳ Processing ${msg.done} / ${msg.total}… (Stop)`);
      saveTriageToIdb(currentCrsCacheKey, triageById);
      // Update chip counts & dropdown badges without losing current student position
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
      showFecError("Background batch worker error: " + msg.message);
    }
  };
  return fecWorker;
}

function triggerProcessAll(forceFullIfComplete) {
  if (!parsedStudents.length) return;
  if (isWorkerRunning) {
    // Toggle pause/stop
    triageRunToken++;
    if (fecWorker) fecWorker.postMessage({ type: "CANCEL" });
    isWorkerRunning = false;
    updateProcessAllBtn();
    return;
  }

  let targets = parsedStudents.filter((s) => !triageById[s.campusId]);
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
  updateProcessAllBtn(`⏳ Starting (${targets.length} students)…`);
  const w = ensureFecWorker();
  w.postMessage({
    type: "PROCESS_ALL",
    runId,
    students: targets.map((s) => ({ campusId: s.campusId, rawBlock: s.rawBlock }))
  });
}

// ---------------------------------------------------------------------------
// Cohort Filtering, Sorting & Next/Previous Navigation
// ---------------------------------------------------------------------------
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
    return Boolean(convenorDecisions[cid]);
  }
  const t = triageById[cid];
  if (!t) return false;
  if (codeFilter === "ATTENTION") {
    return ["RENN", "FECR", "FECP", "SUPP"].includes(t.pc) || Boolean(t.aa_course);
  }
  if (codeFilter === "AA") {
    return Boolean(t.aa_course);
  }
  return t.pc === codeFilter;
}

function renderTriageChips(streamMatches) {
  const chipsEl = document.getElementById("triageChips");
  if (!parsedStudents.length) return;

  let uncached = 0;
  const counts = { ALL: streamMatches.length, CONT: 0, QUAL: 0, QUAS: 0, SUPP: 0, FECP: 0, FECR: 0, RENN: 0, ATTENTION: 0, AA: 0, REVIEWED: 0 };
  for (const idx of streamMatches) {
    const cid = parsedStudents[idx].campusId;
    const t = triageById[cid];
    if (convenorDecisions[cid]) counts.REVIEWED++;
    if (!t) { uncached++; continue; }
    counts[t.pc] = (counts[t.pc] || 0) + 1;
    if (["RENN", "FECR", "FECP", "SUPP"].includes(t.pc) || t.aa_course) counts.ATTENTION++;
    if (t.aa_course) counts.AA++;
  }

  const hintHtml = uncached > 0
    ? `<span style="font-size:0.76rem; color:#0f766e; font-weight:600; align-self:center; margin-right:0.25rem;">(${uncached} unscanned — click "⚡ Process All" above to populate all counts)</span>`
    : "";

  const defs = [
    ["ALL", `All (${counts.ALL})`],
    ["CONT", `CONT (${counts.CONT})`],
    ["QUAL", `QUAL (${counts.QUAL})`],
    ["QUAS", `QUAS (${counts.QUAS})`],
    ["SUPP", `SUPP (${counts.SUPP})`],
    ["FECP", `FECP (${counts.FECP})`],
    ["FECR", `FECR (${counts.FECR})`],
    ["RENN", `RENN (${counts.RENN})`],
    ["ATTENTION", `⚠ Needs Review (${counts.ATTENTION})`],
    ["AA", `AA Eligible (${counts.AA})`],
    ["REVIEWED", `✓ Noted (${counts.REVIEWED})`]
  ];

  chipsEl.innerHTML = hintHtml + defs.map(([key, label]) =>
    `<button class="filter-chip ${activeCodeFilter === key ? "active" : ""}" onclick="setCodeFilter('${key}')">${escapeHtml(label)}</button>`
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

  // First filter by stream + search for chip counts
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
    const ta = triageById[a.campusId];
    const tb = triageById[b.campusId];
    if (sortVal === "RISK" && ta && tb) {
      const ra = RISK_RANK[ta.pc] ?? 99;
      const rb = RISK_RANK[tb.pc] ?? 99;
      if (ra !== rb) return ra - rb;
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
    const dec = convenorDecisions[s.campusId];
    const pcTag = t ? ` [${t.pc}${t.aa_course ? " • AA" : ""}]` : "";
    const checkMark = dec ? " ✓" : "";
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
  if (!Number.isNaN(pos)) {
    selectFilteredPosition(pos);
  }
}

function stepStudent(delta) {
  const target = currentPos + delta;
  if (target >= 0 && target < filteredIndices.length) {
    selectFilteredPosition(target);
  }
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
  const saved = convenorDecisions[st.campusId] || { decision: "", note: "" };
  document.getElementById("convCodeSelect").value = saved.decision || "";
  document.getElementById("convNoteInput").value = saved.note || "";

  await runCurrentStudentAudit();
}

// ---------------------------------------------------------------------------
// Single-Student High-Density Audit Execution & Rendering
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

  if (!hasSim) {
    const s = parsed.audit.standing;
    const p = parsed.audit.profile;
    triageById[st.campusId] = {
      pc: s.fec_decision_pc,
      actual_pc: s.actual_pc,
      pcsp_pc: s.pcsp_pc,
      pmess: s.fec_decision_pmess,
      aa_course: s.aa_course === "None" ? "" : s.aa_course,
      suppdes: s.outstanding_supps || [],
      suppdecr: s.suppdecr || 0,
      est_ayos: p.est_ayos,
      eedur: p.eedur,
      nstrikes: p.nstrikes,
      totalcr: s.totalcr,
      rcurcr: s.rcurcr,
      ccrp: s.ccrp,
      gpa: s.gpa,
      hons: ""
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

  const mainCls = pcBadgeClass(s.fec_decision_pc);
  document.getElementById("heroDecision").innerHTML = `
    <div class="decision-card">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:0.5rem;">
        <div>
          <div style="font-size:0.74rem; text-transform:uppercase; color:#475569; font-weight:700;">
            ${hasSim ? "Simulated What-If FEC Code" : "Recommended EOY FEC Code"}
          </div>
          <div style="font-size:0.82rem; color:#334155; margin-top:0.2rem;">${escapeHtml(s.fec_decision_pmess || "Normal Progression")}</div>
        </div>
        <span class="badge ${mainCls} big-pc">${escapeHtml(s.fec_decision_pc)}</span>
      </div>

      <div class="vs-row">
        <div class="vs-box">
          <div style="color:#475569; font-size:0.72rem; text-transform:uppercase;">Worst Case Now (Curr)</div>
          <div><span class="badge ${pcBadgeClass(s.actual_pc)}">${escapeHtml(s.actual_pc)}</span> <span style="color:#475569;">${escapeHtml(s.actual_pmess || "OK")}</span></div>
        </div>
        <div class="vs-box">
          <div style="color:#475569; font-size:0.72rem; text-transform:uppercase;">If Awarded Supps/DE Pass</div>
          <div><span class="badge ${pcBadgeClass(s.pcsp_pc)}">${escapeHtml(s.pcsp_pc)}</span> <span style="color:#475569;">${escapeHtml(s.pcsp_pmess || "OK")}</span></div>
        </div>
      </div>
    </div>
  `;

  // Hero callout alerts (Pending Supps/DEs, Failed Courses, Additional Assessment, Honours)
  let alerts = "";
  if (s.outstanding_supps && s.outstanding_supps.length > 0) {
    alerts += `<div class="banner warn" style="margin:0.4rem 0;">
      <strong>Pending Supplementary / Deferred / OS Exams (${s.outstanding_supps.length} course(s), ${s.suppdecr} cr):</strong>
      <code>${escapeHtml(s.outstanding_supps.join(", "))}</code>
    </div>`;
  }
  if (s.aa_course && s.aa_course !== "None") {
    alerts += `<div class="banner warn" style="margin:0.4rem 0; border-color:#d97706;">
      <strong>★ Additional Assessment Eligible:</strong> Passing single failed exam course <code>${escapeHtml(s.aa_course)}</code> allows graduation (<code>QUAL</code>)!
    </div>`;
  }
  if (s.failed_current_year && s.failed_current_year.length > 0) {
    alerts += `<div class="banner err" style="margin:0.4rem 0;">
      <strong>Failed Courses in ${p.current_year} (${s.failed_current_year.length}):</strong>
      <code>${escapeHtml(s.failed_current_year.join(", "))}</code>
    </div>`;
  }
  if (s.fec_decision_pc === "QUAL" || s.pcsp_pc === "QUAL") {
    alerts += `<div class="banner info" style="margin:0.4rem 0;">
      <strong>Graduation &amp; Honours Check:</strong> ${escapeHtml(s.honours_eligibility)} • <code>EEE4022</code> mark: <strong>${s.res4022 >= 0 ? s.res4022 + "%" : "N/A"}</strong>
    </div>`;
  }
  document.getElementById("heroAlerts").innerHTML = alerts;

  // 6-Metric Strip
  document.getElementById("metricsStrip").innerHTML = `
    <div class="stat-box">
      <div class="lbl">Total EEE Credits</div>
      <div class="val">${s.totalcr} / ${s.rcurcr}</div>
      <div class="note">${Math.max(0, s.rcurcr - s.totalcr)} cr remaining</div>
    </div>
    <div class="stat-box">
      <div class="lbl">${p.current_year} Passed (ccrp)</div>
      <div class="val">${s.ccrp} cr</div>
      <div class="note">${s.suppdecr > 0 ? `+ ${s.suppdecr} cr pending supp/DE` : "0 cr pending supp/DE"}</div>
    </div>
    <div class="stat-box">
      <div class="lbl">Prior Year Passed (lcrp)</div>
      <div class="val">${s.lcrp} cr</div>
      <div class="note">2-yr sum: ${s.ccrp + s.lcrp} cr</div>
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
  document.getElementById("currYearHeading").textContent = `${p.current_year} Course Results (${audit.current_year_courses.length})`;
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

  // 8 Progression scenarios
  const scRows = audit.scenarios.map((sc) => `<tr>
    <td><strong>${escapeHtml(sc.scenario)}</strong><div style="font-size:0.74rem; color:#475569;">${escapeHtml(sc.conditions)}</div></td>
    <td><span class="badge ${pcBadgeClass(sc.pc)}">${escapeHtml(sc.pc)}</span></td>
    <td>${escapeHtml(sc.pmess || "-")}</td>
    <td>${sc.totalcr}</td>
    <td>${sc.ccrp}</td>
    <td>${sc.gpa.toFixed(1)}%</td>
  </tr>`).join("");
  document.getElementById("scenariosBox").innerHTML = `
    <table>
      <thead><tr><th>Scenario</th><th>Code</th><th>Trigger / Reason</th><th>Tot Cr</th><th>Yr Cr</th><th>GPA</th></tr></thead>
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
// Keyboard Navigation (Left / Right Arrow keys) & Init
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
