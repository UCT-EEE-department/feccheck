/* Background Web Worker for Full-Cohort FECCheck Processing (Zero UI Freeze) */

let pyodide = null;
let readyPromise = null;

async function fetchWithFallback(paths) {
  for (const p of paths) {
    try {
      const r = await fetch(p, { cache: "no-cache" });
      if (r.ok) return await r.text();
    } catch (_) {}
  }
  throw new Error("Worker could not fetch: " + paths.join(", "));
}

async function ensureWorkerPyodide() {
  if (pyodide) return pyodide;
  if (readyPromise) return readyPromise;

  readyPromise = (async () => {
    try {
      importScripts("https://cdn.jsdelivr.net/pyodide/v0.26.4/full/pyodide.js");
    } catch (_) {
      importScripts("https://unpkg.com/pyodide@0.26.4/pyodide.js");
    }
    const py = await loadPyodide({
      indexURL: "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/"
    });
    await py.loadPackage(["numpy", "pandas"]);
    py.FS.mkdirTree("/app");

    const v = "?v=20261210yunus2";
    const files = [
      { dest: "/app/program_defs.py", urls: ["./py/program_defs.py" + v, "../program_defs.py" + v] },
      { dest: "/app/crs_parser.py", urls: ["./py/crs_parser.py" + v, "../crs_parser.py" + v] },
      { dest: "/app/fec_check.py", urls: ["./py/fec_check.py" + v, "../fec_check.py" + v] },
      { dest: "/app/advise_student.py", urls: ["./py/advise_student.py" + v, "../.agents/skills/staffadvisor/scripts/advise_student.py" + v] },
      { dest: "/app/timetable_schedule.json", urls: ["./py/timetable_schedule.json" + v, "../timetable_schedule.json" + v] }
    ];
    await Promise.all(files.map(async (f) => {
      const content = await fetchWithFallback(f.urls);
      py.FS.writeFile(f.dest, content, { encoding: "utf8" });
    }));

    await py.runPythonAsync(`
import os, sys
os.environ["FECCHECK_DIR"] = "/app"
if "/app" not in sys.path:
    sys.path.insert(0, "/app")
import advise_student
`);
    pyodide = py;
    return py;
  })();

  return readyPromise;
}

let activeRunId = 0;

self.onmessage = async (ev) => {
  const msg = ev.data || {};
  if (msg.type === "CANCEL") {
    activeRunId++;
    return;
  }
  if (msg.type === "PROCESS_ALL") {
    const runId = msg.runId;
    activeRunId = runId;
    const students = msg.students || [];
    const deltaEntriesJson = msg.deltaEntriesJson || "";
    const total = students.length;

    try {
      self.postMessage({ type: "STATUS", runId, text: "Starting background worker…" });
      const py = await ensureWorkerPyodide();
      if (activeRunId !== runId) return;

      const CHUNK = 25;
      for (let start = 0; start < total; start += CHUNK) {
        if (activeRunId !== runId) return;
        const slice = students.slice(start, start + CHUNK);
        const concat = slice.map((s) => s.rawBlock).join("\n");
        py.globals.set("_w_crs", concat);
        py.globals.set("_w_deltas", deltaEntriesJson);
        const resJson = await py.runPythonAsync(`advise_student.run_browser_cohort_triage(_w_crs, "eoy-exam", _w_deltas)`);
        const res = JSON.parse(resJson);
        if (activeRunId !== runId) return;

        self.postMessage({
          type: "PROGRESS",
          runId,
          done: Math.min(start + CHUNK, total),
          total,
          by_id: res.by_id || {}
        });
      }

      if (activeRunId === runId) {
        self.postMessage({ type: "DONE", runId, total });
      }
    } catch (err) {
      self.postMessage({ type: "ERROR", runId, message: err.message || String(err) });
    }
  }
};
