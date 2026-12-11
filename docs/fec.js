/* UCT EEE All-Season FEC Progression & Curriculum Lifecycle App (Pyodide + Worker + .xlsx) */

const EEE_PROGS = new Set(["EB009", "EB809", "EB011", "EB811", "EB022", "EB822"]);
const DB_NAME = "uct_eee_feccheck_db";
const STORE_NAME = "crs_cache";
const DECISIONS_KEY = "uct_eee_fec_convenor_decisions_v2";
const UI_SESSION_KEY = "uct_eee_fec_ui_session_v2";
const CACHE_SCHEMA_VER = "v8_20261211elec15"; // local: carries the page version, so each update (which bumps the version) rebuilds saved plans and texts
const LOA_CODES = new Set(["LEAV", "LCNT", "LECR", "LFCC", "LECP", "LQUA", "LRCC", "LRNN", "LSUP"]);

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
  LEAV: 9,
  LCNT: 9,
  LQUA: 9,
  LECR: 9,
  LRCC: 9,
  LRNN: 9,
  LFCC: 9,
  LECP: 9,
  LSUP: 9,
  CONT: 10
};

let pyodideReady = false;
let pyodide = null;
let openpyxlLoaded = false;

async function ensureOpenpyxl() {
  if (openpyxlLoaded) return;
  try {
    await pyodide.loadPackage(["openpyxl"]);
  } catch (_) {
    await pyodide.loadPackage(["micropip"]);
    const micropip = pyodide.pyimport("micropip");
    await micropip.install("openpyxl");
  }
  openpyxlLoaded = true;
}

let parsedStudents = [];
let courseTitlesMap = {};
let triageById = {};
let baseCrsCacheKey = "";
let currentCrsCacheKey = "";
let triageRunToken = 0;

let activeDeltaState = {
  fileName: "",
  lastModified: 0,
  entries: [],
  byId: {},
  hash: "none"
};

let activeLens = "eoy_exam";
let activeCodeFilter = "ALL";
let filteredIndices = [];
let currentPos = -1;
let lastRenderedAudit = null;

let passOverrides = new Set();
let loaOverrides = new Set();   // what-if: courses cancelled under a leave of absence (CRS mark LOA)
let failOverrides = new Set();
let convenorDecisions = {};
let pendingRestoredSession = null;
let suppressSessionSave = false;
let sessionCleared = false; // local: set by clearSavedSession, stops every later save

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
  if (pc === "SUPP" || pc === "FECP" || pc === "QUAS" || LOA_CODES.has(pc)) return "amber";
  return "red";
}

function actionFraming(pc) {
  if (pc === "CONT" || pc === "POTA" || pc === "POTS") {
    return { label: "✓ AUTO-CLEAR — Meets Progression Rule", cardCls: "clear-border", chipCls: "green" };
  }
  if (pc === "QUAL") {
    return { label: "✓ AUTO-CLEAR — Qualifies to Graduate", cardCls: "clear-border", chipCls: "blue" };
  }
  if (LOA_CODES.has(pc)) {
    return { label: `🏖️ LEAVE OF ABSENCE — ${pc} Standing`, cardCls: "", chipCls: "amber" };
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

async function fetchBinaryWithFallback(paths) {
  for (const p of paths) {
    try {
      const r = await fetch(p, { cache: "no-cache" });
      if (r.ok) return new Uint8Array(await r.arrayBuffer());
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
  if (sessionCleared) return;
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
  if (sessionCleared) return;
  if (!cacheKey) return;
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      const store = tx.objectStore(STORE_NAME);
      // local: drop saved triage from older versions, so old copies of student results do not pile up
      const prefix = `triage_${CACHE_SCHEMA_VER}_`;
      const keysReq = store.getAllKeys();
      keysReq.onsuccess = () => {
        for (const k of keysReq.result || []) {
          if (typeof k === "string" && k.startsWith("triage_") && !k.startsWith(prefix)) store.delete(k);
        }
      };
      store.put(byIdObj, prefix + cacheKey);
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

async function idbPutKey(key, val) {
  if (sessionCleared) return;
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(val, key);
      tx.oncomplete = () => res();
      tx.onerror = () => res();
    });
  } catch (_) {}
}

async function idbGetKey(key) {
  try {
    const db = await openCrsDb();
    return await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get(key);
      req.onsuccess = () => res(req.result || null);
      req.onerror = () => res(null);
    });
  } catch (_) {
    return null;
  }
}

function countActiveLensDecisions() {
  const prefix = `${activeLens}::`;
  let n = 0;
  for (const [k, v] of Object.entries(convenorDecisions)) {
    if (k.startsWith(prefix) && v && v.decision) n++;
  }
  return n;
}

function countAllDecisions() {
  let n = 0;
  for (const v of Object.values(convenorDecisions)) {
    if (v && (v.decision || v.note)) n++;
  }
  return n;
}

function updateSessionSavePill(lastSavedIso) {
  const pill = document.getElementById("sessionSavePill");
  if (!pill) return;
  const totalSaved = countAllDecisions();
  let tStr = "";
  if (lastSavedIso) {
    try {
      tStr = " • " + new Date(lastSavedIso).toLocaleTimeString("en-ZA", { hour: "2-digit", minute: "2-digit" });
    } catch (_) {}
  }
  pill.textContent = `💾 Auto-Saved: ${totalSaved}${tStr}`;
  pill.className = "pill ok";
}

function persistSessionState() {
  if (suppressSessionSave || sessionCleared) return;
  const nowIso = new Date().toISOString();
  const curStudent = (currentPos >= 0 && currentPos < filteredIndices.length)
    ? parsedStudents[filteredIndices[currentPos]]?.campusId || ""
    : "";
  const uiState = {
    activeLens,
    streamFilter: document.getElementById("streamFilter")?.value || "ALL",
    sortOrder: document.getElementById("sortOrder")?.value || "ALPHA",
    activeCodeFilter,
    currentCampusId: curStudent,
    savedAt: nowIso
  };
  try {
    localStorage.setItem(DECISIONS_KEY, JSON.stringify(convenorDecisions));
    localStorage.setItem(UI_SESSION_KEY, JSON.stringify(uiState));
  } catch (_) {}
  idbPutKey("decisions_backup_v2", convenorDecisions);
  idbPutKey("ui_session_v2", uiState);
  updateSessionSavePill(nowIso);
}

async function loadConvenorDecisions() {
  let loaded = null;
  try {
    const raw = localStorage.getItem(DECISIONS_KEY);
    if (raw) loaded = JSON.parse(raw);
  } catch (_) {}
  if (!loaded || Object.keys(loaded).length === 0) {
    const idbBackup = await idbGetKey("decisions_backup_v2");
    if (idbBackup && typeof idbBackup === "object") loaded = idbBackup;
  }
  convenorDecisions = loaded || {};

  let uiLoaded = null;
  try {
    const rawUi = localStorage.getItem(UI_SESSION_KEY);
    if (rawUi) uiLoaded = JSON.parse(rawUi);
  } catch (_) {}
  if (!uiLoaded) {
    uiLoaded = await idbGetKey("ui_session_v2");
  }
  pendingRestoredSession = uiLoaded || null;

  updateSessionSavePill(uiLoaded?.savedAt || null);
  updateExportBtnLabel();
}

// local: one button that clears everything this page keeps in the browser (Robyn, 10 Dec 2026)
async function clearSavedSession() {
  const n = countAllDecisions();
  const msg = "Clear everything this page has saved in this browser?\n\n"
    + "This deletes the loaded CRS, the saved results, the resume position"
    + (n ? ` and your ${n} saved decision(s) and note(s)` : "") + ".\n"
    + (n ? "Click Cancel and use Backup (.json) first if you want to keep your decisions.\n" : "")
    + "\nAfterwards, load the CRS (and the deltas file) again.";
  if (!window.confirm(msg)) return;
  sessionCleared = true;
  suppressSessionSave = true;
  try {
    triageRunToken++;
    if (fecWorker) { fecWorker.terminate(); fecWorker = null; }
  } catch (_) {}
  try {
    localStorage.removeItem(DECISIONS_KEY);
    localStorage.removeItem(UI_SESSION_KEY);
  } catch (_) {}
  try {
    const db = await openCrsDb();
    await new Promise((res) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).clear();
      tx.oncomplete = () => res();
      tx.onerror = () => res();
      tx.onabort = () => res();
    });
    db.close();
  } catch (_) {}
  location.reload();
}

function showSessionBanner(htmlMsg) {
  const el = document.getElementById("sessionRestoreBanner");
  if (!el) return;
  if (!htmlMsg) {
    el.style.display = "none";
    return;
  }
  el.style.display = "block";
  el.innerHTML = htmlMsg;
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
  persistSessionState();
  updateExportBtnLabel();
  renderProgressionFormBox();
  const streamMatches = getCurrentStreamMatches();
  renderTriageChips(streamMatches);
  renderProgressDashboard();
  populateDropdownOnly();
}

function getStudentConvenorEntry(cid) {
  return convenorDecisions[decisionSlotKey(cid)] || { decision: "", note: "" };
}

function isStudentDecided(cid) {
  return Boolean(getStudentConvenorEntry(cid).decision);
}

function downloadSessionBackupJson() {
  const curStudent = (currentPos >= 0 && currentPos < filteredIndices.length)
    ? parsedStudents[filteredIndices[currentPos]]?.campusId || ""
    : "";
  const payload = {
    schema: "uct_eee_fec_session_v2",
    exportedAt: new Date().toISOString(),
    uiSession: {
      activeLens,
      streamFilter: document.getElementById("streamFilter")?.value || "ALL",
      sortOrder: document.getElementById("sortOrder")?.value || "ALPHA",
      activeCodeFilter,
      currentCampusId: curStudent
    },
    convenorDecisions
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `EEE_FEC_Session_Backup_${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  URL.revokeObjectURL(url);
}

async function handleRecoverFilePicked(file) {
  if (!file) return;
  showFecError("");
  const fname = file.name || "";
  try {
    if (fname.toLowerCase().endsWith(".json")) {
      const txt = await file.text();
      const parsed = JSON.parse(txt);
      const incoming = parsed.convenorDecisions || parsed.decisions || parsed;
      let merged = 0;
      if (incoming && typeof incoming === "object") {
        for (const [k, v] of Object.entries(incoming)) {
          if (k.includes("::") && v && typeof v === "object" && (v.decision || v.note)) {
            convenorDecisions[k] = v;
            merged++;
          }
        }
      }
      if (parsed.uiSession && parsed.uiSession.activeLens && LENS_INFO[parsed.uiSession.activeLens]) {
        activeLens = parsed.uiSession.activeLens;
        document.getElementById("lensSelect").value = activeLens;
        document.getElementById("lensDescriptionText").textContent = LENS_INFO[activeLens].desc;
      }
      persistSessionState();
      applyFilters(true);
      showSessionBanner(
        `<strong>✓ Session Recovered from JSON:</strong> Merged <strong>${merged}</strong> convenor decision(s)/note(s) from <code>${escapeHtml(fname)}</code>.`
      );
      return;
    }

    // Otherwise handle .xlsx Excel workbook recovery / merge
    if (!pyodideReady) {
      showFecError("Python engine is still starting up — please wait a few seconds and try importing the Excel file again.");
      return;
    }
    if (!openpyxlLoaded) {
      showSessionBanner(`<strong>⏳ Loading Excel reader…</strong> Reading <code>${escapeHtml(fname)}</code>…`);
      await ensureOpenpyxl();
    }
    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    const CHUNK = 0x8000;
    for (let i = 0; i < bytes.length; i += CHUNK) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
    }
    const b64 = btoa(binary);
    pyodide.globals.set("_js_imp_b64", b64);
    pyodide.globals.set("_js_imp_lens", activeLens);
    const resJson = await pyodide.runPythonAsync(`advise_student.parse_fec_excel_decisions(_js_imp_b64, _js_imp_lens)`);
    const res = JSON.parse(resJson);
    if (res.error) {
      showFecError(res.error);
      return;
    }
    let merged = 0;
    for (const [k, v] of Object.entries(res.decisions || {})) {
      convenorDecisions[k] = v;
      merged++;
    }
    persistSessionState();
    applyFilters(true);
    if (currentPos >= 0 && currentPos < filteredIndices.length) {
      const st = parsedStudents[filteredIndices[currentPos]];
      const saved = getStudentConvenorEntry(st.campusId);
      document.getElementById("convCodeSelect").value = saved.decision || "";
      document.getElementById("convNoteInput").value = saved.note || "";
    }
    showSessionBanner(
      `<strong>✓ Recovered / Merged from Excel:</strong> Restored <strong>${merged}</strong> convenor decision(s) &amp; note(s) across ${res.total_rows} row(s) from <code>${escapeHtml(fname)}</code>. (You can import multiple stream spreadsheets to combine them.)`
    );
  } catch (err) {
    console.error(err);
    showFecError("Failed to recover session from file: " + err.message);
  }
}

function updateExportBtnLabel() {
  const btn = document.getElementById("exportExcelBtn");
  if (!btn) return;
  btn.disabled = parsedStudents.length === 0 || !pyodideReady;
  const pf = document.getElementById("progFormBtn");
  if (pf) pf.disabled = btn.disabled;
  const il = document.getElementById("idListBtn");
  if (il) il.disabled = !(pyodideReady && parsedStudents.length);
  const ds = document.getElementById("deptStatsBtn");
  if (ds) ds.disabled = btn.disabled;
  const hr = document.getElementById("hodReportBtn");
  if (hr) hr.disabled = btn.disabled;
}

// ---------------------------------------------------------------------------
// ACA52 / Post-CRS Delta Overrides (Load, Template Download & Instant Recompute)
// ---------------------------------------------------------------------------
function computeDeltaHash(entries) {
  if (!entries || !entries.length) return "none";
  const str = entries.map((e) => `${e.campus_id}:${e.course}:${e.new_mark}`).join("|");
  let h = 5381;
  for (let i = 0; i < str.length; i++) {
    h = ((h << 5) + h) ^ str.charCodeAt(i);
  }
  return `d${entries.length}_${(h >>> 0).toString(16)}`;
}

function updateDeltaUiIndicators(extraHtml = "") {
  const pill = document.getElementById("deltasPill");
  const clearBtn = document.getElementById("clearDeltaBtn");
  const banner = document.getElementById("deltaStatusBanner");
  const nEntries = activeDeltaState.entries.length;
  const nStudents = Object.keys(activeDeltaState.byId || {}).length;

  if (pill) {
    if (nEntries > 0) {
      pill.textContent = `⚡ Deltas: ${nEntries} (${nStudents} stu)`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "Deltas: None";
      pill.className = "pill";
    }
  }
  if (clearBtn) {
    clearBtn.style.display = nEntries > 0 ? "inline-flex" : "none";
  }
  if (banner) {
    if (nEntries > 0) {
      const dt = activeDeltaState.lastModified
        ? new Date(activeDeltaState.lastModified).toLocaleString("en-ZA", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" })
        : "";
      banner.style.display = "block";
      banner.innerHTML =
        `<strong>⚡ Post-CRS ACA52 Deltas Active:</strong> <code>${escapeHtml(activeDeltaState.fileName || "CURRENT_FEC_DELTAS.xlsx")}</code>` +
        (dt ? ` (${escapeHtml(dt)})` : "") +
        ` • <strong>${nEntries}</strong> mark override(s) across <strong>${nStudents}</strong> student(s). ` +
        `<button class="secondary small" style="margin-left:0.35rem;" onclick="setCodeFilter('DELTA_APPLIED')">View ${nStudents} Delta Student(s) →</button>` +
        (extraHtml ? `<div style="margin-top:0.25rem;">${extraHtml}</div>` : "");
    } else if (extraHtml) {
      banner.style.display = "block";
      banner.innerHTML = extraHtml;
    } else {
      banner.style.display = "none";
    }
  }
}

async function loadSavedDeltasFromIdb() {
  const saved = await idbGetKey("fec_deltas_v2");
  if (saved && Array.isArray(saved.entries) && saved.entries.length > 0) {
    activeDeltaState = {
      fileName: saved.fileName || "CURRENT_FEC_DELTAS.xlsx",
      lastModified: saved.lastModified || 0,
      entries: saved.entries,
      byId: saved.byId || {},
      hash: computeDeltaHash(saved.entries)
    };
  }
  updateDeltaUiIndicators();
}

async function recomputeAffectedDeltaStudents(affectedIdSet) {
  if (!pyodideReady || !parsedStudents.length || !affectedIdSet.size) return [];
  const targets = parsedStudents.filter((s) => affectedIdSet.has(s.campusId));
  if (!targets.length) return [];

  const prevCodes = {};
  for (const s of targets) {
    prevCodes[s.campusId] = getLensCodeForStudent(s.campusId);
  }

  pyodide.globals.set("_js_delta_crs", targets.map((s) => s.rawBlock).join("\n"));
  pyodide.globals.set("_js_delta_json", JSON.stringify(activeDeltaState.entries || []));
  const res = JSON.parse(
    await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_delta_crs, "eoy-exam", _js_delta_json)`)
  );
  triageById = { ...triageById, ...(res.by_id || {}) };

  const changedSignedOff = [];
  for (const s of targets) {
    const newCode = getLensCodeForStudent(s.campusId);
    const oldCode = prevCodes[s.campusId];
    if (oldCode && newCode && oldCode !== newCode && isStudentDecided(s.campusId)) {
      changedSignedOff.push(`${s.campusId} (${oldCode} → ${newCode})`);
    }
  }
  return changedSignedOff;
}

async function handleDeltaFilePicked(file) {
  if (!file) return;
  showFecError("");
  try {
    if (!pyodideReady) {
      showFecError("Python engine is still starting up — please wait a moment and attach the delta file again.");
      return;
    }
    if (!openpyxlLoaded && !file.name.toLowerCase().endsWith(".csv")) {
      updateDeltaUiIndicators(`⏳ Loading Excel reader for <code>${escapeHtml(file.name)}</code>…`);
      await ensureOpenpyxl();
    }

    const buf = await file.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    const CHUNK = 0x8000;
    for (let i = 0; i < bytes.length; i += CHUNK) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
    }
    const b64 = btoa(binary);

    pyodide.globals.set("_js_dfile_b64", b64);
    pyodide.globals.set("_js_dfile_name", file.name);
    const parsed = JSON.parse(
      await pyodide.runPythonAsync(`advise_student.parse_fec_deltas_base64(_js_dfile_b64, _js_dfile_name)`)
    );

    const oldIds = Object.keys(activeDeltaState.byId || {});
    const newById = parsed.by_id || {};
    const newEntries = parsed.entries || [];

    activeDeltaState = {
      fileName: file.name,
      lastModified: file.lastModified || Date.now(),
      entries: newEntries,
      byId: newById,
      hash: computeDeltaHash(newEntries)
    };
    await idbPutKey("fec_deltas_v2", activeDeltaState);

    if (baseCrsCacheKey) {
      currentCrsCacheKey = `${baseCrsCacheKey}__${activeDeltaState.hash}`;
    }

    const affectedSet = new Set([...oldIds, ...Object.keys(newById)]);
    const changedSigned = await recomputeAffectedDeltaStudents(affectedSet);
    if (currentCrsCacheKey) {
      await saveTriageToIdb(currentCrsCacheKey, triageById);
    }

    const warnHtml = changedSigned.length
      ? `<strong style="color:#991b1b;">⚠ Note — Progression code changed on already signed-off student(s):</strong> <code>${escapeHtml(changedSigned.join(", "))}</code>. Please re-check their sign-off.`
      : (newEntries.length === 0
          ? `<em>File loaded cleanly, but 0 valid override rows were found (check Campus ID, Subject, Catalog Nbr, and ACA52Change columns).</em>`
          : "");
    updateDeltaUiIndicators(warnHtml);
    updateProcessAllBtn();
    applyFilters(true);
    if (currentPos >= 0 && currentPos < filteredIndices.length) {
      await runCurrentStudentAudit();
    }
  } catch (err) {
    console.error(err);
    showFecError("Failed to read ACA52 delta spreadsheet: " + err.message);
  }
}

async function clearLoadedDeltas() {
  if (!activeDeltaState.entries.length) return;
  const oldIds = new Set(Object.keys(activeDeltaState.byId || {}));
  activeDeltaState = { fileName: "", lastModified: 0, entries: [], byId: {}, hash: "none" };
  await idbPutKey("fec_deltas_v2", null);

  if (baseCrsCacheKey) {
    currentCrsCacheKey = `${baseCrsCacheKey}__none`;
  }
  await recomputeAffectedDeltaStudents(oldIds);
  if (currentCrsCacheKey) {
    await saveTriageToIdb(currentCrsCacheKey, triageById);
  }
  updateDeltaUiIndicators();
  updateProcessAllBtn();
  applyFilters(true);
  if (currentPos >= 0 && currentPos < filteredIndices.length) {
    await runCurrentStudentAudit();
  }
}

async function downloadDeltaTemplate() {
  if (!pyodideReady) {
    showFecError("Python engine is still loading — please try again in a few seconds.");
    return;
  }
  const btn = document.getElementById("downloadDeltaTplBtn");
  const orig = btn.textContent;
  try {
    if (!openpyxlLoaded) {
      btn.textContent = "⏳ Building…";
      await ensureOpenpyxl();
    }
    const b64 = await pyodide.runPythonAsync(`advise_student.generate_fec_delta_template_base64()`);
    const binStr = atob(b64);
    const bytes = new Uint8Array(binStr.length);
    for (let i = 0; i < binStr.length; i++) bytes[i] = binStr.charCodeAt(i);
    const blob = new Blob([bytes], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "CURRENT_FEC_DELTAS.xlsx";
    a.click();
    URL.revokeObjectURL(url);
  } catch (err) {
    showFecError("Could not build delta template: " + err.message);
  } finally {
    btn.textContent = orig;
  }
}

// ---------------------------------------------------------------------------
// Formatted Multi-Sheet .xlsx Excel Export
// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// Progression form fields (HONS, FCH, Distinction, concession text, Finalist, N+1, N+2)
// Local addition, 9 Dec 2026. Code used = convenor decision if made, else engine code.
// ---------------------------------------------------------------------------
const FORM_HEADERS = [
  "HONS Y/N", "FCH Y/N", "Distinction Y/N", "FECC or FECR concession text", "Concession text with a one-year plan (draft)",
  "SUPP, RENN or LRNN recommendation text",
  "Finalist Yes/No", "N+1 information when the RENN decision is made", "N+2 information when the RENN decision is made"
];

function formCodeFor(cid, engineCode) {
  const d = (getStudentConvenorEntry(cid).decision || "").toUpperCase();
  if (d && d !== "AGREE") return { code: d, source: "your decision" };
  return { code: engineCode || "", source: d === "AGREE" ? "FECCheck, confirmed by you" : "FECCheck" };
}

function renderLoaBanner(audit) {
  const loa = audit.loa_whatif;
  if (!loa) return "";
  const alt = loa.alternative || {};
  const sem = (loa.semesters_on_leave || []).map((x) => (x === "S1" ? "Semester 1" : "Semester 2")).join(" and ");
  const rule = loa.leave_rule_applied
    ? `Half-year leave rule applied (${escapeHtml(sem)} on leave): half the annual credit threshold, with an L code (convener ruling, 9 Dec 2026; matches FECCheck's leave rule).`
    : "Not a whole semester on leave, so the full annual threshold applies. The cancelled courses count as neither passed nor failed.";
  const altTxt = alt.fec_decision_pc ? ` Without the half-year rule: <strong>${escapeHtml(alt.fec_decision_pc)}</strong> (${escapeHtml(alt.fec_decision_pmess || "")}).` : "";
  return `<div class="banner warn" style="margin-top:0.4rem;"><strong>Leave of absence what-if:</strong> ${loa.courses.map((c) => `<code>${escapeHtml(c)}</code>`).join(", ")} cancelled (${loa.credits_cancelled} cr). ${rule}${altTxt}</div>`;
}

async function renderProgressionFormBox() {
  const box = document.getElementById("progFormBox");
  if (!box || !lastRenderedAudit || !pyodideReady) return;
  if (currentPos < 0 || currentPos >= filteredIndices.length) return;
  const st = parsedStudents[filteredIndices[currentPos]];
  const basis = lastRenderedAudit.form_basis;
  if (!basis) { box.innerHTML = "<em>No form data for this student.</em>"; return; }
  const engineCode = lastRenderedAudit.lenses?.[activeLens]?.pc || lastRenderedAudit.standing.fec_decision_pc;
  const { code, source } = formCodeFor(st.campusId, engineCode);
  pyodide.globals.set("_js_form_basis", JSON.stringify(basis));
  pyodide.globals.set("_js_form_code", code);
  const f = JSON.parse(await pyodide.runPythonAsync(`advise_student.progression_form_fields_json(_js_form_basis, _js_form_code)`));
  const sim = (passOverrides.size || failOverrides.size || loaOverrides.size) ? " <span class=\"badge amber\">what-if active</span>" : "";
  box.innerHTML = `
    <div style="font-size:0.8rem; color:#475569; margin-bottom:0.35rem;">Using <strong>${escapeHtml(code)}</strong> (${escapeHtml(source)})${sim}. Concession and recommendation texts are drafts for you to edit. CRS Finalist flag: ${basis.crs_finalist ? "Yes" : "No"}.</div>
    <table><tbody>${FORM_HEADERS.map((h) => `<tr><th style="width:15rem; text-align:left; vertical-align:top;">${escapeHtml(h)}</th><td>${escapeHtml(f[h] || "")}</td></tr>`).join("")}</tbody></table>`;
}

async function exportProgressionForm() {
  if (!pyodideReady || !parsedStudents.length) return;
  const btn = document.getElementById("progFormBtn");
  const origLabel = btn.textContent;
  try {
    const indicesToExport = filteredIndices.length > 0 ? filteredIndices.slice() : parsedStudents.map((_, idx) => idx);
    const missing = indicesToExport.map((i) => parsedStudents[i])
      .filter((s) => !triageById[s.campusId] || !triageById[s.campusId].lenses || !triageById[s.campusId].form_basis);
    const CHUNK = 25;
    for (let start = 0; start < missing.length; start += CHUNK) {
      btn.textContent = `⏳ Working out form fields (${Math.min(start + CHUNK, missing.length)}/${missing.length})…`;
      await new Promise((r) => setTimeout(r, 15));
      const slice = missing.slice(start, start + CHUNK);
      pyodide.globals.set("_js_pf_crs", slice.map((s) => s.rawBlock).join("\n"));
      pyodide.globals.set("_js_pf_deltas", JSON.stringify(activeDeltaState.entries || []));
      const res = JSON.parse(await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_pf_crs, "eoy-exam", _js_pf_deltas)`));
      triageById = { ...triageById, ...(res.by_id || {}) };
    }
    if (missing.length) await saveTriageToIdb(currentCrsCacheKey, triageById);
    if (!openpyxlLoaded) { btn.textContent = "⏳ Loading Excel writer…"; await ensureOpenpyxl(); }
    btn.textContent = "⏳ Building .xlsx…";
    const rows = indicesToExport.map((idx) => {
      const s = parsedStudents[idx];
      const conv = getStudentConvenorEntry(s.campusId);
      const d = (conv.decision || "").toUpperCase();
      return { campusId: s.campusId, emplId: s.emplId || "", seq: s.crsSeq, name: s.name, program: s.program, decision: d === "AGREE" ? "" : d, confirmed: d === "AGREE", triage: triageById[s.campusId] || {} };
    });
    pyodide.globals.set("_js_pf_payload", JSON.stringify({ lens_key: activeLens, rows }));
    const b64 = await pyodide.runPythonAsync(`advise_student.generate_progression_form_base64(_js_pf_payload)`);
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `EEE_Progression_Form_Fields_${document.getElementById("streamFilter")?.value || "ALL"}_${new Date().toISOString().slice(0, 10)}.xlsx`;
    a.click();
    URL.revokeObjectURL(url);
  } catch (err) {
    console.error(err);
    showFecError("Progression form export failed: " + err.message);
  } finally {
    btn.textContent = origLabel;
  }
}

// Progression form for a list of students (local addition, 10 Dec 2026): upload or paste
// campus IDs or employee IDs; the .xlsx has the Faculty form's headings, one row per ID.
async function readIdListFile(file) {
  const ext = (file.name.split(".").pop() || "").toLowerCase();
  if (ext === "xlsx" || ext === "xlsm") {
    if (!openpyxlLoaded) await ensureOpenpyxl();
    const buf = new Uint8Array(await file.arrayBuffer());
    let bin = "";
    for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
    pyodide.globals.set("_js_idl_b64", btoa(bin));
    return JSON.parse(await pyodide.runPythonAsync(`advise_student.read_id_list_xlsx_base64(_js_idl_b64)`));
  }
  pyodide.globals.set("_js_idl_txt", await file.text());
  return JSON.parse(await pyodide.runPythonAsync(`import json as _j; _j.dumps(advise_student.read_id_list(_js_idl_txt))`));
}

async function onIdListFile(ev) {
  const f = ev.target.files && ev.target.files[0];
  ev.target.value = "";
  if (!f || !pyodideReady) return;
  try {
    await exportFormForIds(await readIdListFile(f), f.name);
  } catch (err) {
    console.error(err);
    showFecError("Could not read the ID list: " + err.message);
  }
}

async function exportFormForPastedIds() {
  if (!pyodideReady) return;
  pyodide.globals.set("_js_idl_txt", document.getElementById("idListPaste").value || "");
  const ids = JSON.parse(await pyodide.runPythonAsync(`import json as _j; _j.dumps(advise_student.read_id_list(_js_idl_txt))`));
  await exportFormForIds(ids, "pasted list");
}

async function exportFormForIds(ids, label) {
  const status = document.getElementById("idListStatus");
  if (!parsedStudents.length) { showFecError("Load the CRS first."); return; }
  if (!ids.length) { status.textContent = `No campus IDs or employee numbers found in ${label}.`; return; }
  const want = new Set(ids);
  const targets = parsedStudents.filter((s) => want.has(s.campusId) || (s.emplId && want.has(String(s.emplId).toUpperCase())));
  const missing = targets.filter((s) => !triageById[s.campusId] || !triageById[s.campusId].lenses || !triageById[s.campusId].form_basis);
  const CHUNK = 25;
  for (let start = 0; start < missing.length; start += CHUNK) {
    status.textContent = `Working out form fields (${Math.min(start + CHUNK, missing.length)}/${missing.length})…`;
    await new Promise((r) => setTimeout(r, 15));
    const slice = missing.slice(start, start + CHUNK);
    pyodide.globals.set("_js_pf_crs", slice.map((s) => s.rawBlock).join("\n"));
    pyodide.globals.set("_js_pf_deltas", JSON.stringify(activeDeltaState.entries || []));
    const res = JSON.parse(await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_pf_crs, "eoy-exam", _js_pf_deltas)`));
    triageById = { ...triageById, ...(res.by_id || {}) };
  }
  if (missing.length) await saveTriageToIdb(currentCrsCacheKey, triageById);
  if (!openpyxlLoaded) { status.textContent = "Loading Excel writer…"; await ensureOpenpyxl(); }
  const rows = targets.map((s) => {
    const conv = getStudentConvenorEntry(s.campusId);
    const d = (conv.decision || "").toUpperCase();
    return { campusId: s.campusId, emplId: s.emplId || "", seq: s.crsSeq, name: s.name, program: s.program,
             decision: d === "AGREE" ? "" : d, confirmed: d === "AGREE", triage: triageById[s.campusId] || {} };
  });
  pyodide.globals.set("_js_ff_payload", JSON.stringify({ lens_key: activeLens, ids, rows }));
  const b64 = await pyodide.runPythonAsync(`advise_student.generate_faculty_form_base64(_js_ff_payload)`);
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const url = URL.createObjectURL(new Blob([bytes], { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `EEE_Progression_Form_list_${new Date().toISOString().slice(0, 10)}.xlsx`;
  a.click();
  URL.revokeObjectURL(url);
  const notFound = ids.length - new Set(rows.flatMap((r) => [r.campusId, String(r.emplId).toUpperCase()]).filter((x) => want.has(x))).size;
  status.textContent = `${ids.length} IDs read, ${rows.length} students found${notFound > 0 ? `, ${notFound} not in the CRS (marked NOT IN CRS in the sheet)` : ""}.`;
}

// Department statistics for the HoD report (counts only; no names or student numbers leave the page)
const XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";

function downloadBase64(b64, mime, fileName) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const url = URL.createObjectURL(new Blob([bytes], { type: mime }));
  const a = document.createElement("a");
  a.href = url;
  a.download = fileName;
  a.click();
  URL.revokeObjectURL(url);
}

function departmentStatsFileName() {
  return `EEE_Department_FEC_Statistics_${activeLens}_${new Date().toISOString().slice(0, 10)}.xlsx`;
}

// The Department Statistics workbook (base64), shared by the statistics and HoD report buttons
async function departmentStatsBase64(btn) {
  const all = parsedStudents.slice();
  // A saved check from an older version has no codes_by_year (needed for the RACC last year sheet): check again
  const missing = all.filter((s) => {
    const t = triageById[s.campusId];
    return !t || !t.lenses || !t.form_basis || !("codes_by_year" in t.form_basis);
  });
  const CHUNK = 25;
  for (let start = 0; start < missing.length; start += CHUNK) {
    btn.textContent = `⏳ Checking students (${Math.min(start + CHUNK, missing.length)}/${missing.length})…`;
    await new Promise((r) => setTimeout(r, 15));
    const slice = missing.slice(start, start + CHUNK);
    pyodide.globals.set("_js_ds_crs", slice.map((s) => s.rawBlock).join("\n"));
    pyodide.globals.set("_js_ds_deltas", JSON.stringify(activeDeltaState.entries || []));
    const res = JSON.parse(await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_ds_crs, "eoy-exam", _js_ds_deltas)`));
    triageById = { ...triageById, ...(res.by_id || {}) };
  }
  if (missing.length) { await saveTriageToIdb(currentCrsCacheKey, triageById); updateProcessAllBtn(); }
  if (!openpyxlLoaded) { btn.textContent = "⏳ Loading Excel writer…"; await ensureOpenpyxl(); }
  btn.textContent = "⏳ Building statistics…";
  const rows = all.map((s) => ({
    program: s.program,
    decision: (getStudentConvenorEntry(s.campusId).decision || "").toUpperCase(),
    triage: triageById[s.campusId] || {}
  }));
  const yr = Math.max(...rows.map((r) => (r.triage.form_basis && r.triage.form_basis.cyear) || 0)) || "";
  pyodide.globals.set("_js_ds_payload", JSON.stringify({ lens_key: activeLens, year: yr, rows }));
  return await pyodide.runPythonAsync(`advise_student.generate_department_stats_base64(_js_ds_payload)`);
}

async function exportDepartmentStats() {
  if (!pyodideReady || !parsedStudents.length) return;
  const btn = document.getElementById("deptStatsBtn");
  const origLabel = btn.textContent;
  try {
    const b64 = await departmentStatsBase64(btn);
    downloadBase64(b64, XLSX_MIME, departmentStatsFileName());
  } catch (err) {
    console.error(err);
    showFecError("Department statistics failed: " + err.message);
  } finally {
    btn.textContent = origLabel;
  }
}

// HoD report to the FEC (.docx), written in the browser from the Department Statistics workbook by
// hod_report.py, in the Faculty's format and the Department's brand. The script and its Word template
// load on the first click, so the page starts as before. Counts only: the report holds no identifiers.
const HOD_SETTINGS_KEY = "fec_hod_report_settings";
const HOD_FIELDS = { hodMeeting: "fec_meeting", hodHead: "head_of_department", hodPreparedBy: "prepared_by" };
let hodReportLoaded = false;

function hodReportSettings() {
  const out = {};
  for (const [id, key] of Object.entries(HOD_FIELDS)) {
    const el = document.getElementById(id);
    out[key] = el ? el.value.trim() : "";
  }
  return out;
}

function saveHodReportSettings() {
  try { localStorage.setItem(HOD_SETTINGS_KEY, JSON.stringify(hodReportSettings())); } catch (_) {}
}

function initHodReportSettings() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(HOD_SETTINGS_KEY) || "{}") || {}; } catch (_) {}
  for (const [id, key] of Object.entries(HOD_FIELDS)) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.value = saved[key] || "";
    el.addEventListener("change", saveHodReportSettings);
  }
}

async function ensureHodReport() {
  if (hodReportLoaded) return;
  const v = "?v=20261211elec15";
  const code = await fetchWithFallback(["./py/hod_report.py" + v, "../hod_report.py" + v]);
  pyodide.FS.writeFile("/app/hod_report.py", code, { encoding: "utf8" });
  const template = await fetchBinaryWithFallback(["./py/hod_report_template.docx" + v, "../hod_report_template.docx" + v]);
  pyodide.FS.writeFile("/app/hod_report_template.docx", template);
  await pyodide.runPythonAsync("import hod_report");
  hodReportLoaded = true;
}

function bytesToBase64(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

async function exportHodReport() {
  if (!pyodideReady || !parsedStudents.length) return;
  const btn = document.getElementById("hodReportBtn");
  const origLabel = btn.textContent;
  try {
    const statsB64 = await departmentStatsBase64(btn);
    if (!hodReportLoaded) { btn.textContent = "⏳ Loading report writer…"; await ensureHodReport(); }
    btn.textContent = "⏳ Writing report…";
    saveHodReportSettings();
    const settings = { ...hodReportSettings(), source: departmentStatsFileName() };
    const prevInput = document.getElementById("hodPrevStats");
    const prevFile = prevInput && prevInput.files && prevInput.files[0];
    let prevB64 = "";
    if (prevFile) {
      prevB64 = bytesToBase64(new Uint8Array(await prevFile.arrayBuffer()));
      settings.previous_source = prevFile.name;
    }
    pyodide.globals.set("_js_hod_stats", statsB64);
    pyodide.globals.set("_js_hod_settings", JSON.stringify(settings));
    pyodide.globals.set("_js_hod_prev", prevB64);
    const res = JSON.parse(await pyodide.runPythonAsync(`hod_report.build_report_json(_js_hod_stats, _js_hod_settings, _js_hod_prev)`));
    if (res.error) throw new Error(res.error);
    if (res.note) console.warn("HoD report: " + res.note);
    const day = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    downloadBase64(res.docx, DOCX_MIME, `HoD_report_FEC_${res.year}_${day}.docx`);
  } catch (err) {
    console.error(err);
    showFecError("HoD report failed: " + err.message);
  } finally {
    btn.textContent = origLabel;
  }
}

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
        pyodide.globals.set("_js_exp_deltas", JSON.stringify(activeDeltaState.entries || []));
        const res = JSON.parse(await pyodide.runPythonAsync(`advise_student.run_browser_cohort_triage(_js_exp_crs, "eoy-exam", _js_exp_deltas)`));
        triageById = { ...triageById, ...(res.by_id || {}) };
      }
      await saveTriageToIdb(currentCrsCacheKey, triageById);
      updateProcessAllBtn();
      applyFilters(true);
    }

    if (!openpyxlLoaded) {
      btn.textContent = "⏳ Loading Excel writer…";
      await ensureOpenpyxl();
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

    const v = "?v=20261211elec15";
    const files = [
      { dest: "/app/program_defs.py", urls: ["./py/program_defs.py" + v, "../program_defs.py" + v] },
      { dest: "/app/crs_parser.py", urls: ["./py/crs_parser.py" + v, "../crs_parser.py" + v] },
      { dest: "/app/fec_check.py", urls: ["./py/fec_check.py" + v, "../fec_check.py" + v] },
      { dest: "/app/advise_student.py", urls: ["./py/advise_student.py" + v, "../.agents/skills/staffadvisor/scripts/advise_student.py" + v] },
      { dest: "/app/timetable_schedule.json", urls: ["./py/timetable_schedule.json" + v, "../timetable_schedule.json" + v] }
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
    pill.textContent = "FECCheck Ready ✓ (version 20261211elec15)";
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
    if (ch === '"' && (inQuotes || cur === "")) {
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
  let lastFinalized = null;
  const cidRe = /^[A-Z]{6}[0-9]{3}$/;
  const courseRe = /^[A-Z]{3}[0-9]{4}[A-Z]$/;

  let s1Total = 0, s1Blank = 0, s2Total = 0, s2Blank = 0, suppTokens = 0;

  for (const rawLine of lines) {
    if (!rawLine.trim()) continue;
    let cleaned = rawLine.replace(/^\uFEFF/, "").replace(/""(.*?)""/g, '"$1"').trim().replace(/;+$/, "");
    if (cleaned.startsWith('"') && cleaned.endsWith('"') && !cleaned.includes('","')) {
      cleaned = cleaned.slice(1, -1);
    }
    if (!cleaned) continue;
    const row = parseCsvRow(cleaned);

    const cidIdx = (row.length > 1 && cidRe.test((row[1] || "").trim())) ? 1 : ((row.length > 2 && cidRe.test((row[2] || "").trim())) ? 2 : -1);
    if (cidIdx !== -1) {
      if (current) {
        if (!current.hasFooter) current.lines.push(",Passed:,,,,");
        allStudents.push(current);
      }
      lastFinalized = null;
      const rawSeq = parseInt((row[cidIdx + 9] || "").trim(), 10);
      current = {
        name: cidIdx === 1 ? (row[0] || "").trim() : `${(row[0] || "").trim()}, ${(row[1] || "").trim()}`,
        campusId: (row[cidIdx] || "").trim().toUpperCase(),
        emplId: (row[cidIdx + 1] || "").trim(),
        program: (row[cidIdx + 2] || "").trim().toUpperCase(),
        statusTag: (row[cidIdx + 8] || "").trim(),
        crsSeq: Number.isFinite(rawSeq) ? rawSeq : null,
        crsOrder: allStudents.length + 1,
        lastPcode: "",
        curYr: 0,
        latestYr: 0,
        yrStats: {},
        lines: [rawLine],
        hasFooter: false
      };
    } else if (!current && lastFinalized && (row[0] || "").trim().startsWith("Leave of Absence")) {
      lastFinalized.lines.push(rawLine);
    } else if (current) {
      current.lines.push(rawLine);
      if (/^[0-9]{4}$/.test((row[0] || "").trim())) {
        current.curYr = Number(row[0].trim());
        current.latestYr = Math.max(current.latestYr, current.curYr);
        if (row[2]) current.program = row[2].trim().toUpperCase();
        current.lastPcode = (row[5] || "").trim().toUpperCase();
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
        lastFinalized = current;
        current = null;
      }
    }
  }
  if (current) {
    if (!current.hasFooter) current.lines.push(",Passed:,,,,");
    allStudents.push(current);
  }

  courseTitlesMap = { ...courseTitlesMap, ...titles };
  const eeeAll = allStudents.filter((s) => EEE_PROGS.has(s.program));
  const eeeRaw = eeeAll.filter((s) => !(s.statusTag.toLowerCase().includes("completed") && s.lastPcode === "QUAL"));
  const completedExcludedCount = eeeAll.length - eeeRaw.length;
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
      emplId: s.emplId || "",
      program: s.program,
      crsSeq: s.crsSeq ?? s.crsOrder,
      crsOrder: s.crsOrder,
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
    `<strong>${parsedStudents.length}</strong> active EEE students` +
    (completedExcludedCount > 0 ? ` (${completedExcludedCount} already <code>Completed (QUAL)</code> excluded).` : `.`);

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
  const crsSeqBtn = document.getElementById("crsSeqBtn");
  if (crsSeqBtn) crsSeqBtn.disabled = false;
  updateExportBtnLabel();

  baseCrsCacheKey = `${fileName}_${lastModifiedMs || 0}_${parsedStudents.length}`;
  currentCrsCacheKey = `${baseCrsCacheKey}__${activeDeltaState.hash}`;
  const cachedTriage = await loadTriageFromIdb(currentCrsCacheKey);
  triageById = cachedTriage || {};
  updateProcessAllBtn();

  // Restore saved UI session (lens, stream, sort, filter, and exact student position) on startup
  if (pendingRestoredSession) {
    const sess = pendingRestoredSession;
    pendingRestoredSession = null;
    suppressSessionSave = true;
    try {
      if (sess.activeLens && LENS_INFO[sess.activeLens]) {
        activeLens = sess.activeLens;
        document.getElementById("lensSelect").value = activeLens;
        document.getElementById("lensDescriptionText").textContent = LENS_INFO[activeLens].desc;
      }
      if (sess.streamFilter) document.getElementById("streamFilter").value = sess.streamFilter;
      if (sess.sortOrder) document.getElementById("sortOrder").value = sess.sortOrder;
      if (sess.activeCodeFilter) activeCodeFilter = sess.activeCodeFilter;
    } finally {
      suppressSessionSave = false;
    }
    applyFilters(false, sess.currentCampusId || null);
    const totalDec = countAllDecisions();
    if (totalDec > 0 || sess.currentCampusId) {
      const resumedAt = (currentPos >= 0 && currentPos < filteredIndices.length)
        ? parsedStudents[filteredIndices[currentPos]]?.campusId
        : "";
      showSessionBanner(
        `<strong>✓ Previous Session Restored Automatically:</strong> <strong>${totalDec}</strong> saved decision(s)/note(s) loaded locally` +
        (resumedAt ? ` • Resumed at <code>${escapeHtml(resumedAt)}</code> (${currentPos + 1} / ${filteredIndices.length}).` : ".")
      );
    }
  } else {
    applyFilters(false);
  }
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
  fecWorker = new Worker("./fec-worker.js?v=20261211elec15"); // local: versioned, so a cached older worker is never reused
  fecWorker.onmessage = async (ev) => {
    const msg = ev.data || {};
    if (msg.runId !== triageRunToken) return;

    if (msg.type === "STATUS") {
      updateProcessAllBtn(`⏳ ${msg.text}`);
    } else if (msg.type === "PROGRESS") {
      triageById = { ...triageById, ...(msg.by_id || {}) };
      updateProcessAllBtn(`⏳ Processing ${msg.done} / ${msg.total}… (Stop)`);
      saveTriageToIdb(currentCrsCacheKey, triageById);
      const streamMatches = getCurrentStreamMatches();
      renderTriageChips(streamMatches);
      renderProgressDashboard();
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
    deltaEntriesJson: JSON.stringify(activeDeltaState.entries || []),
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
    renderDashboard(lastRenderedAudit, passOverrides.size > 0 || failOverrides.size > 0 || loaOverrides.size > 0);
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

function getCurrentStreamMatches() {
  const streamVal = document.getElementById("streamFilter")?.value || "ALL";
  const q = (document.getElementById("searchInput")?.value || "").trim().toUpperCase();
  const streamMatches = [];
  for (let i = 0; i < parsedStudents.length; i++) {
    const s = parsedStudents[i];
    if (!matchesStream(s.program, streamVal)) continue;
    if (q && !s.campusId.includes(q) && !s.name.toUpperCase().includes(q)) continue;
    streamMatches.push(i);
  }
  return streamMatches;
}

function computeGroupProgress(indices) {
  const stats = {
    total: indices.length,
    decided: 0,
    unrevTotal: 0,
    unrevRenn: 0,
    unrevFecr: 0,
    unrevSupp: 0,
    unrevClear: 0,
    unrevUnscanned: 0
  };
  for (const idx of indices) {
    const cid = parsedStudents[idx].campusId;
    if (isStudentDecided(cid)) {
      stats.decided++;
      continue;
    }
    stats.unrevTotal++;
    const code = getLensCodeForStudent(cid);
    if (!code) {
      stats.unrevUnscanned++;
    } else if (code === "RENN") {
      stats.unrevRenn++;
    } else if (code === "FECR" || code === "FECP") {
      stats.unrevFecr++;
    } else if (code === "SUPP" || code === "QUAS") {
      stats.unrevSupp++;
    } else if (["CONT", "QUAL", "POTA", "POTS"].includes(code) || LOA_CODES.has(code)) {
      stats.unrevClear++;
    } else {
      stats.unrevFecr++;
    }
  }
  return stats;
}

function renderProgressDashboard() {
  const card = document.getElementById("progressDashboardCard");
  if (!card) return;
  if (!parsedStudents.length) {
    card.style.display = "none";
    return;
  }
  card.style.display = "block";

  const streamSel = document.getElementById("streamFilter");
  const streamVal = streamSel?.value || "ALL";
  const streamLabel = streamSel?.options[streamSel.selectedIndex]?.text || "Selected Stream";
  const streamIndices = [];
  for (let i = 0; i < parsedStudents.length; i++) {
    if (matchesStream(parsedStudents[i].program, streamVal)) streamIndices.push(i);
  }

  const st = computeGroupProgress(streamIndices);
  const pct = st.total > 0 ? Math.round((st.decided / st.total) * 100) : 0;
  const actionableLeft = st.unrevRenn + st.unrevFecr + st.unrevSupp;

  document.getElementById("progressSummaryTitle").innerHTML =
    `📊 Convenor Grading Progress — <strong>${escapeHtml(streamLabel)}</strong>: ` +
    `<span style="color:${pct === 100 ? "#15803d" : "#0369a1"};">${st.decided} / ${st.total} Signed Off (${pct}%)</span>`;

  document.getElementById("progressSummaryRight").innerHTML =
    st.unrevUnscanned > 0
      ? `<span style="color:#0f766e;">${st.unrevUnscanned} unscanned — click "⚡ Process All" to classify all students</span>`
      : (actionableLeft === 0 && st.unrevClear === 0
          ? `<span style="color:#15803d;">✓ Stream 100% Complete! Ready to Export Excel</span>`
          : `Non-Clear Left: <strong>${actionableLeft}</strong> (RENN: ${st.unrevRenn} • FECR/P: ${st.unrevFecr} • SUPP/QUAS: ${st.unrevSupp}) • Auto-Clear Left: ${st.unrevClear}`);

  const w = (n) => (st.total > 0 ? ((n / st.total) * 100).toFixed(2) : "0");

  // 3-programme breakdown
  const progDefs = [
    ["EE_ALL", "Electrical (EB009 + EB809)"],
    ["ME_ALL", "Mechatronics (EB011 + EB811)"],
    ["EC_ALL", "Elec & Comp (EB022 + EB822)"]
  ];
  const progCardsHtml = progDefs.map(([code, title]) => {
    const pIdx = [];
    for (let i = 0; i < parsedStudents.length; i++) {
      if (matchesStream(parsedStudents[i].program, code)) pIdx.push(i);
    }
    const ps = computeGroupProgress(pIdx);
    const ppct = ps.total > 0 ? Math.round((ps.decided / ps.total) * 100) : 0;
    const pActLeft = ps.unrevRenn + ps.unrevFecr + ps.unrevSupp;
    const isSel = streamVal === code ? "active-stream" : "";
    return `<div class="stream-mini-card ${isSel}" onclick="selectProgStream('${code}')" title="Click to switch Stream filter to ${escapeHtml(title)}">
      <div style="display:flex; justify-content:space-between; font-size:0.8rem; font-weight:700; color:#0f172a;">
        <span>${escapeHtml(title)}</span>
        <span style="color:${ppct === 100 && ps.total > 0 ? "#15803d" : "#0369a1"};">${ps.decided}/${ps.total} (${ppct}%)</span>
      </div>
      <div class="prog-track" style="height:8px; margin:0.3rem 0;">
        <div class="prog-seg" style="width:${ps.total > 0 ? (ps.decided / ps.total) * 100 : 0}%; background:#16a34a;"></div>
        <div class="prog-seg" style="width:${ps.total > 0 ? (ps.unrevClear / ps.total) * 100 : 0}%; background:#86efac;"></div>
        <div class="prog-seg" style="width:${ps.total > 0 ? (ps.unrevSupp / ps.total) * 100 : 0}%; background:#fcd34d;"></div>
        <div class="prog-seg" style="width:${ps.total > 0 ? (ps.unrevFecr / ps.total) * 100 : 0}%; background:#fb923c;"></div>
        <div class="prog-seg" style="width:${ps.total > 0 ? (ps.unrevRenn / ps.total) * 100 : 0}%; background:#ef4444;"></div>
      </div>
      <div style="font-size:0.73rem; color:#475569;">
        ${ps.unrevUnscanned > 0
          ? `<span>${ps.unrevUnscanned} unscanned</span>`
          : `Review/Supp left: <strong>${pActLeft}</strong> (🔴 ${ps.unrevRenn} RENN) • Clear left: <strong>${ps.unrevClear}</strong>`}
      </div>
    </div>`;
  }).join("");

  document.getElementById("progressDashboardBody").innerHTML = `
    <div class="prog-track" title="Dark Green: Signed Off (${st.decided}) | Light Green: Unreviewed Auto-Clear (${st.unrevClear}) | Amber: Unreviewed SUPP/QUAS (${st.unrevSupp}) | Orange: Unreviewed FECR/FECP (${st.unrevFecr}) | Red: Unreviewed RENN (${st.unrevRenn})">
      <div class="prog-seg" style="width:${w(st.decided)}%; background:#16a34a;"></div>
      <div class="prog-seg" style="width:${w(st.unrevClear)}%; background:#86efac;"></div>
      <div class="prog-seg" style="width:${w(st.unrevSupp)}%; background:#fcd34d;"></div>
      <div class="prog-seg" style="width:${w(st.unrevFecr)}%; background:#fb923c;"></div>
      <div class="prog-seg" style="width:${w(st.unrevRenn)}%; background:#ef4444;"></div>
    </div>

    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:0.45rem;">
      <div style="display:flex; flex-wrap:wrap; gap:0.35rem; align-items:center;">
        <span style="font-size:0.76rem; font-weight:700; color:#334155;">Remaining Queue:</span>
        <button class="filter-chip ${activeCodeFilter === "UNREVIEWED_ALL" ? "active" : ""}" onclick="setCodeFilter('UNREVIEWED_ALL')">⏳ All Unreviewed (${st.unrevTotal})</button>
        <button class="filter-chip chip-renn ${activeCodeFilter === "UNREVIEWED_RENN" ? "active" : ""}" onclick="setCodeFilter('UNREVIEWED_RENN')">🔴 RENN Left (${st.unrevRenn})</button>
        <button class="filter-chip chip-review ${activeCodeFilter === "UNREVIEWED_FECR_FECP" ? "active" : ""}" onclick="setCodeFilter('UNREVIEWED_FECR_FECP')">🟠 FECR/FECP Left (${st.unrevFecr})</button>
        <button class="filter-chip chip-supp ${activeCodeFilter === "UNREVIEWED_SUPP_QUAS" ? "active" : ""}" onclick="setCodeFilter('UNREVIEWED_SUPP_QUAS')">⏳ SUPP/QUAS Left (${st.unrevSupp})</button>
        <button class="filter-chip chip-clear ${activeCodeFilter === "UNREVIEWED_CLEAR" ? "active" : ""}" onclick="setCodeFilter('UNREVIEWED_CLEAR')">✓ Auto-Clear Left (${st.unrevClear})</button>
        <button class="filter-chip ${activeCodeFilter === "REVIEWED" ? "active" : ""}" onclick="setCodeFilter('REVIEWED')">✅ Signed Off (${st.decided})</button>
      </div>

      <div style="display:flex; flex-wrap:wrap; gap:0.4rem;">
        <button class="secondary small" onclick="jumpToNextUnreviewed()" ${st.unrevTotal === 0 ? "disabled" : ""}>Jump to Next Unreviewed →</button>
        <button class="primary small" style="background:#15803d;" onclick="bulkConfirmAutoClear()" ${st.unrevClear === 0 ? "disabled" : ""} title="Mark all unreviewed CONT / QUAL / POTA / POTS students in ${escapeHtml(streamLabel)} as Reviewed &amp; Confirmed">✓ Bulk Sign-Off Auto-Clear (${st.unrevClear})</button>
        <button class="secondary small" style="color:#991b1b;" onclick="clearStreamDecisions()" ${st.decided === 0 ? "disabled" : ""} title="Clear saved convenor decisions for ${escapeHtml(streamLabel)} in the active view">Reset Stream Decisions</button>
      </div>
    </div>

    <div class="stream-cards-grid">${progCardsHtml}</div>
  `;
}

function selectProgStream(streamCode) {
  const sel = document.getElementById("streamFilter");
  if (!sel) return;
  sel.value = sel.value === streamCode ? "ALL" : streamCode;
  applyFilters(false);
}

function bulkConfirmAutoClear() {
  const streamSel = document.getElementById("streamFilter");
  const streamVal = streamSel?.value || "ALL";
  const streamLabel = streamSel?.options[streamSel.selectedIndex]?.text || "Selected Stream";

  const targets = [];
  for (let i = 0; i < parsedStudents.length; i++) {
    const s = parsedStudents[i];
    if (!matchesStream(s.program, streamVal)) continue;
    if (isStudentDecided(s.campusId)) continue;
    const code = getLensCodeForStudent(s.campusId);
    if (code && ["CONT", "QUAL", "POTA", "POTS"].includes(code)) {
      targets.push(s.campusId);
    }
  }
  if (!targets.length) return;
  if (!window.confirm(`Sign off all ${targets.length} unreviewed Auto-Clear (CONT / QUAL / POTA / POTS) students in "${streamLabel}" as Confirmed?`)) {
    return;
  }
  const nowIso = new Date().toISOString();
  for (const cid of targets) {
    const k = decisionSlotKey(cid);
    const prev = convenorDecisions[k] || {};
    convenorDecisions[k] = {
      decision: "AGREE",
      note: prev.note || "",
      updatedAt: nowIso
    };
  }
  persistSessionState();
  applyFilters(true);
  if (currentPos >= 0 && currentPos < filteredIndices.length) {
    const st = parsedStudents[filteredIndices[currentPos]];
    const saved = getStudentConvenorEntry(st.campusId);
    document.getElementById("convCodeSelect").value = saved.decision || "";
  }
}

function clearStreamDecisions() {
  const streamSel = document.getElementById("streamFilter");
  const streamVal = streamSel?.value || "ALL";
  const streamLabel = streamSel?.options[streamSel.selectedIndex]?.text || "Selected Stream";
  if (!window.confirm(`Clear saved convenor decisions for "${streamLabel}" under the current view (${LENS_INFO[activeLens]?.title || activeLens})?`)) {
    return;
  }
  for (const s of parsedStudents) {
    if (!matchesStream(s.program, streamVal)) continue;
    delete convenorDecisions[decisionSlotKey(s.campusId)];
  }
  persistSessionState();
  applyFilters(true);
}

function jumpToNextUnreviewed() {
  if (!filteredIndices.length) return;
  for (let offset = 1; offset <= filteredIndices.length; offset++) {
    const pos = (Math.max(currentPos, 0) + offset) % filteredIndices.length;
    const cid = parsedStudents[filteredIndices[pos]].campusId;
    if (!isStudentDecided(cid)) {
      selectFilteredPosition(pos);
      return;
    }
  }
  // If none left in current filter, switch to UNREVIEWED_ALL across the stream
  activeCodeFilter = "UNREVIEWED_ALL";
  applyFilters(false);
}

function confirmAndNextUnreviewed() {
  if (currentPos < 0 || currentPos >= filteredIndices.length) return;
  const prevPos = currentPos;
  const sel = document.getElementById("convCodeSelect");
  if (!sel.value) {
    sel.value = "AGREE";
  }
  saveConvenorDecision();

  if (activeCodeFilter.startsWith("UNREVIEWED_")) {
    applyFilters(false);
    if (filteredIndices.length > 0) {
      selectFilteredPosition(Math.min(prevPos, filteredIndices.length - 1));
    }
    return;
  }
  jumpToNextUnreviewed();
}

function matchesCodeFilter(cid, codeFilter) {
  if (codeFilter === "ALL") return true;
  if (codeFilter === "DELTA_APPLIED") {
    return Boolean(activeDeltaState.byId?.[cid]?.length || triageById[cid]?.applied_deltas?.length);
  }
  const decided = isStudentDecided(cid);
  const d = getStudentConvenorEntry(cid);
  if (codeFilter === "REVIEWED") {
    return decided;
  }
  if (codeFilter === "UNREVIEWED_ALL") {
    return !decided;
  }
  const t = triageById[cid];
  const code = getLensCodeForStudent(cid);
  if (!t || !code) return false;

  if (codeFilter === "UNREVIEWED_RENN") return !decided && code === "RENN";
  if (codeFilter === "UNREVIEWED_FECR_FECP") return !decided && (code === "FECR" || code === "FECP");
  if (codeFilter === "UNREVIEWED_SUPP_QUAS") return !decided && (code === "SUPP" || code === "QUAS");
  if (codeFilter === "UNREVIEWED_CLEAR") return !decided && (["CONT", "QUAL", "POTA", "POTS"].includes(code) || LOA_CODES.has(code));
  if (codeFilter === "LEAV") return LOA_CODES.has(code);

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
    LEAV: 0,
    AA: 0,
    DELTAS: 0,
    REVIEWED: 0
  };

  for (const idx of streamMatches) {
    const cid = parsedStudents[idx].campusId;
    if (isStudentDecided(cid)) c.REVIEWED++;
    if (activeDeltaState.byId?.[cid]?.length) c.DELTAS++;
    const t = triageById[cid];
    const code = getLensCodeForStudent(cid);
    if (!t || !code) { uncached++; continue; }
    if (["CONT", "POTA", "POTS"].includes(code)) c.AUTO_CLEAR++;
    else if (LOA_CODES.has(code)) c.LEAV++;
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
    ...(c.LEAV > 0 ? [["LEAV", `🏖️ LOA: LEAV (${c.LEAV})`, "chip-supp"]] : []),
    ["AA", `★ AA (${c.AA})`, "chip-supp"],
    ...(c.DELTAS > 0 ? [["DELTA_APPLIED", `⚡ ACA52 Deltas (${c.DELTAS})`, ""]] : []),
    ["REVIEWED", `✅ Signed Off (${c.REVIEWED})`, ""]
  ];

  chipsEl.innerHTML = hintHtml + defs.map(([key, label, extraCls]) =>
    `<button class="filter-chip ${extraCls} ${activeCodeFilter === key ? "active" : ""}" onclick="setCodeFilter('${key}')">${escapeHtml(label)}</button>`
  ).join("");
}

function toggleCrsSeqSort() {
  const sel = document.getElementById("sortOrder");
  if (!sel) return;
  sel.value = sel.value === "CRS_SEQ" ? "REVIEW_FIRST" : "CRS_SEQ";
  applyFilters(false);
}

function updateCrsSeqBtn() {
  const sel = document.getElementById("sortOrder");
  const btn = document.getElementById("crsSeqBtn");
  if (!sel || !btn) return;
  const isSeq = sel.value === "CRS_SEQ";
  btn.textContent = isSeq ? "✓ CRS Order (1→N)" : "🔢 CRS Order";
  btn.className = isSeq ? "primary small" : "secondary small";
}

function setCodeFilter(key) {
  activeCodeFilter = key;
  applyFilters(false);
}

function applyFilters(preserveCurrentIfPossible, targetCampusId = null) {
  const prevStudentIdx = (currentPos >= 0 && currentPos < filteredIndices.length) ? filteredIndices[currentPos] : null;
  const sortVal = document.getElementById("sortOrder").value;
  updateCrsSeqBtn();
  const streamMatches = getCurrentStreamMatches();

  renderTriageChips(streamMatches);
  renderProgressDashboard();

  filteredIndices = streamMatches.filter((i) => matchesCodeFilter(parsedStudents[i].campusId, activeCodeFilter));

  filteredIndices.sort((ia, ib) => {
    const a = parsedStudents[ia];
    const b = parsedStudents[ib];
    const ca = getLensCodeForStudent(a.campusId);
    const cb = getLensCodeForStudent(b.campusId);
    const ta = triageById[a.campusId];
    const tb = triageById[b.campusId];

    if (sortVal === "CRS_SEQ") {
      const sa = a.crsSeq ?? a.crsOrder ?? 999999;
      const sb = b.crsSeq ?? b.crsOrder ?? 999999;
      if (sa !== sb) return sa - sb;
      return (a.crsOrder ?? 0) - (b.crsOrder ?? 0);
    } else if (sortVal === "REVIEW_FIRST" && ca && cb) {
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
    persistSessionState();
    return;
  }

  let nextPos = 0;
  if (targetCampusId) {
    const tPos = filteredIndices.findIndex((sIdx) => parsedStudents[sIdx].campusId === targetCampusId);
    if (tPos !== -1) nextPos = tPos;
  } else if (preserveCurrentIfPossible && prevStudentIdx !== null) {
    const found = filteredIndices.indexOf(prevStudentIdx);
    if (found !== -1) nextPos = found;
  }
  selectFilteredPosition(nextPos);
}

function populateDropdownOnly() {
  const sel = document.getElementById("studentSelect");
  const sortVal = document.getElementById("sortOrder")?.value || "";
  sel.innerHTML = "";
  filteredIndices.forEach((sIdx, pos) => {
    const s = parsedStudents[sIdx];
    const t = triageById[s.campusId];
    const code = getLensCodeForStudent(s.campusId);
    const dec = getStudentConvenorEntry(s.campusId);
    const hasDelta = activeDeltaState.byId?.[s.campusId]?.length ? " ⚡" : "";
    const pcTag = code ? ` [${code}${t?.aa_course ? " • AA" : ""}]` : "";
    const decTag = dec.decision
      ? (dec.decision === "AGREE" ? " ✅" : ` ✅→${dec.decision}`)
      : (dec.note ? " 📝" : "");
    const seqPrefix = sortVal === "CRS_SEQ" && s.crsSeq ? `#${s.crsSeq} ` : "";
    const opt = document.createElement("option");
    opt.value = String(pos);
    opt.textContent = `${seqPrefix}${s.campusId} — ${s.name} (${s.program})${pcTag}${hasDelta}${decTag}`;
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
  persistSessionState();

  await runCurrentStudentAudit();
}

// ---------------------------------------------------------------------------
// Single-Student Audit & Rendering
// ---------------------------------------------------------------------------
function toggleSimCourse(code, mode) {
  if (mode === "pass") {
    failOverrides.delete(code);
    loaOverrides.delete(code);
    if (passOverrides.has(code)) passOverrides.delete(code);
    else passOverrides.add(code);
  } else if (mode === "loa") {
    passOverrides.delete(code);
    failOverrides.delete(code);
    if (loaOverrides.has(code)) loaOverrides.delete(code);
    else loaOverrides.add(code);
  } else {
    passOverrides.delete(code);
    loaOverrides.delete(code);
    if (failOverrides.has(code)) failOverrides.delete(code);
    else failOverrides.add(code);
  }
  runCurrentStudentAudit();
}

function resetWhatIf() {
  passOverrides.clear();
  failOverrides.clear();
  loaOverrides.clear();
  runCurrentStudentAudit();
}

async function runCurrentStudentAudit() {
  if (currentPos < 0 || currentPos >= filteredIndices.length || !pyodideReady) return;
  showFecError("");
  const st = parsedStudents[filteredIndices[currentPos]];

  const hasSim = passOverrides.size > 0 || failOverrides.size > 0 || loaOverrides.size > 0;
  document.getElementById("resetSimBtn").style.display = hasSim ? "inline-flex" : "none";

  pyodide.globals.set("_js_fec_req", JSON.stringify({
    excerpt: st.rawBlock,
    pass_courses: Array.from(passOverrides),
    fail_courses: Array.from(failOverrides),
    loa_courses: Array.from(loaOverrides),
    course_titles: courseTitlesMap,
    delta_entries: activeDeltaState.byId?.[st.campusId] || []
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
    delta_entries=_r["delta_entries"],
    loa_courses=_r["loa_courses"],
    apply_leave_rule=True,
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
      lenses: parsed.audit.lenses,
      applied_deltas: parsed.audit.applied_deltas || [],
      form_basis: parsed.audit.form_basis || null
    };
    populateDropdownOnly();
    renderProgressDashboard();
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
  const djppBadge = s.djpp_flag ? `<span class="badge red">⚠️ DJPP Disciplinary → ${escapeHtml(s.odr_pc || "")}</span>` : "";
  const leavBadge = s.leavf ? `<span class="badge amber">🏖️ On Leave of Absence</span>` : "";

  document.getElementById("heroIdentity").innerHTML = `
    <div style="display:flex; flex-wrap:wrap; align-items:center; gap:0.5rem; margin-bottom:0.3rem;">
      <h2 style="margin:0; font-size:1.3rem;">${escapeHtml(p.name)}</h2>
      <code style="font-size:0.95rem; font-weight:700;">${escapeHtml(p.campus_id)}</code>
      ${p.empl_id ? `<span style="color:#475569; font-size:0.82rem;">(Empl: ${escapeHtml(p.empl_id)})</span>` : ""}
      ${aspectBadge}
      ${strikeBadge}
      ${djppBadge}
      ${leavBadge}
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

  let vs1Title = "Graded Now (Curr)";
  let vs1Pc = s.actual_pc || "";
  let vs1Cr = s.ccrp;
  let vs2Title = "Supps / DE Passed (pcsp)";
  let vs2Pc = s.pcsp_pc || "";
  let vs2Cr = s.pcsp_ccrp ?? audit.lenses?.eoy_exam?.alt_ccrp ?? "-";
  if (activeLens === "cleanup" || activeLens === "py") {
    vs2Title = "Pass All Registered (PY)";
    vs2Pc = audit.lenses?.cleanup?.pc || "";
    vs2Cr = audit.lenses?.py?.ccrp ?? "-";
  } else if (activeLens === "midyear") {
    vs1Title = "Pass Sem 2 (PS2)";
    vs1Pc = audit.lenses?.ps2?.pc || "";
    vs1Cr = audit.lenses?.ps2?.ccrp ?? "-";
    vs2Title = "S2 + S1 Supps (PsPremB)";
    vs2Pc = audit.lenses?.pspremb?.pc || "";
    vs2Cr = audit.lenses?.pspremb?.ccrp ?? "-";
  } else if (activeLens === "ps2") {
    vs2Title = "Pass Sem 2 (PS2)";
    vs2Pc = audit.lenses?.ps2?.pc || "";
    vs2Cr = audit.lenses?.ps2?.ccrp ?? "-";
  }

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
          <div style="color:#475569; font-size:0.71rem; text-transform:uppercase;">${escapeHtml(vs1Title)}</div>
          <div><span class="badge ${pcBadgeClass(vs1Pc)}">${escapeHtml(vs1Pc || "-")}</span> <span style="color:#475569;">(${vs1Cr} cr)</span></div>
        </div>
        <div class="vs-box">
          <div style="color:#475569; font-size:0.71rem; text-transform:uppercase;">${escapeHtml(vs2Title)}</div>
          <div><span class="badge ${pcBadgeClass(vs2Pc)}">${escapeHtml(vs2Pc || "-")}</span> <span style="color:#475569;">(${vs2Cr} cr)</span></div>
        </div>
      </div>
    </div>
  `;

  // Hero callout alerts
  let alerts = "";
  if (s.djpp_flag) {
    alerts += `<div class="banner err" style="margin:0.4rem 0;">
      <strong>⚠️ Disciplinary Hold (<code>DJPP</code> on CRS):</strong> Per ODR standing rules, do <strong>not</strong> overwrite <code>DJPP</code> with plain <code>${escapeHtml(mainPc)}</code> — report combined code <code>${escapeHtml(s.odr_pc || mainPc)}</code> (<code>DJPP/${escapeHtml(mainPc)}</code>).
    </div>`;
  }
  if (audit.applied_deltas && audit.applied_deltas.length > 0) {
    const dItems = audit.applied_deltas.map((d) => {
      const docPart = d.doc_status ? ` [${d.doc_status}]` : "";
      return `<code>${escapeHtml(d.course)}: ${escapeHtml(d.crs_before)} → ${escapeHtml(d.new_mark)}</code>${escapeHtml(docPart)}`;
    }).join(" • ");
    alerts += `<div class="banner info" style="margin:0.4rem 0; border-color:#7c3aed; background:#f5f3ff; color:#4c1d95;">
      <strong>⚡ Post-CRS ACA52 Mark Override(s) Applied (${audit.applied_deltas.length}):</strong> ${dItems}
    </div>`;
  }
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
  document.getElementById("heroAlerts").innerHTML = alerts + renderLoaBanner(audit);
  renderProgressionFormBox();

  // 6-Metric Strip
  document.getElementById("metricsStrip").innerHTML = `
    <div class="stat-box">
      <div class="lbl">Total EEE Credits</div>
      <div class="val">${lensObj.totalcr} / ${s.rcurcr}</div>
      <div class="note">Graded now: ${s.totalcr} cr${((audit.certification?.cmissing_raw || []).length && (audit.certification.cmissing_raw.length <= 3 || s.totalcr >= s.rcurcr)) ? ` <span style="color:#991b1b;">+ core not yet passed: ${escapeHtml(audit.certification.cmissing_raw.join(", "))}</span>` : ""}</div>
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
    const deltaBadge = r.delta
      ? `<div style="font-size:0.72rem; color:#6d28d9; font-weight:700; margin-top:0.12rem;">⚡ ACA52 Delta (was ${escapeHtml(r.delta.crs_before)} on CRS)</div>`
      : "";
    return `<tr${r.delta ? ' style="background:#faf5ff;"' : ""}>
      <td><code>${escapeHtml(r.course)}</code>${attBadge}</td>
      <td>${escapeHtml(r.title)}</td>
      <td>${r.cre}/${r.crt}</td>
      <td><strong>${escapeHtml(r.perc || "-")}</strong> <span style="color:#475569;">(${escapeHtml(r.symbol || "-")})</span>${deltaBadge}</td>
      <td><span class="badge ${stCls}">${escapeHtml(r.status)}</span></td>
      <td style="white-space:nowrap;">
        <button class="secondary small ${isP ? "active-ovr" : ""}" onclick="toggleSimCourse('${r.course}','pass')">Pass</button>
        <button class="secondary small ${isF ? "active-ovr" : ""}" onclick="toggleSimCourse('${r.course}','fail')">Fail</button>
        <button class="secondary small ${loaOverrides.has(r.course) ? "active-ovr" : ""}" title="Cancel under a leave of absence (CRS mark LOA). A whole semester on leave halves the year's threshold (convener ruling)." onclick="toggleSimCourse('${r.course}','loa')">LOA</button>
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
    `<li><strong>${escapeHtml(g.label || g.id)}</strong> (${g.passed_count}/${g.required_count}): <span class="badge ${g.satisfied ? "green" : "amber"}">${g.satisfied ? "Met ✓" : "Unmet"}</span> — <code>${escapeHtml(g.evidence || "None")}</code></li>`
  ).join("");
  const ceHtml = c.cecore.map((g) =>
    `<li><strong>${escapeHtml(g.label || "48-Credit Elective Basket")}</strong> (${g.earned_credits}/${g.required_credits} cr): <span class="badge ${g.satisfied ? "green" : "amber"}">${g.satisfied ? "Met ✓" : "Unmet"}</span> — <code>${escapeHtml(g.evidence || "None")}</code></li>`
  ).join("");

  document.getElementById("gradReqsBox").innerHTML = window.renderGradReqsHtml
    ? window.renderGradReqsHtml(c.graduation_requirements, { showRules: true }) : "";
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
  initHodReportSettings();
  try { await loadConvenorDecisions(); } catch (_) {}
  try { await loadSavedDeltasFromIdb(); } catch (_) {}
  const cached = await loadCrsFromIdb();
  if (cached && cached.rawText) {
    await indexCrsForFec(cached.rawText, cached.fileName || "CURRENT_ADVISING_CRS.csv", cached.lastModified);
  }
});
