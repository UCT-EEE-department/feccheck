// Outstanding requirements for graduation (local addition, 10 Dec 2026).
// Shared by BACKSEAT (app.js), the FEC page (fec.js) and the student planner
// (student.js). Renders audit.certification.graduation_requirements.
(function () {
  const esc = (s) => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const BADGE = {
    met: ["green", "Done"],
    registered: ["blue", "Registered this year"],
    planned: ["blue", "In the plan"],
    outstanding: ["red", "Not done"],
  };
  function badge(st) {
    const b = BADGE[st] || ["amber", st];
    return `<span class="badge ${b[0]}" style="white-space:nowrap;">${b[1]}</span>`;
  }
  function renderGradReqsHtml(gr, opts) {
    if (!gr || !gr.items) return "";
    const o = opts || {};
    const items = gr.items;
    const by = (g) => items.filter((i) => i.group === g);
    const row = (i) => `<tr><td>${esc(i.label)}</td><td>${badge(i.status)}</td><td style="font-size:0.82rem;">${esc(i.detail || "")}</td></tr>`;
    let html = `<p style="margin:0 0 0.4rem;"><strong>${esc(gr.summary)}</strong></p>`;

    // Credits, complementary studies, vacation work, electives: every item
    const basic = ["Credits", "Complementary studies", "Vacation work", "Electives"].flatMap(by);
    // Core courses: one line, not-done only
    const core = by("Core courses");
    const coreLine = core.length
      ? `<tr><td>Core courses not yet passed (${core.length})</td><td>${badge(core.every((c) => c.status !== "outstanding") ? "registered" : "outstanding")}</td><td style="font-size:0.82rem;">${core.map((c) => esc(c.id) + (c.status === "registered" ? " (registered)" : c.status === "planned" ? " (planned)" : "")).join(", ")}</td></tr>`
      : `<tr><td>Core courses</td><td>${badge("met")}</td><td></td></tr>`;
    html += `<table><thead><tr><th>Requirement</th><th>Status</th><th>Detail</th></tr></thead><tbody>${by("Credits").map(row).join("")}${coreLine}${by("Complementary studies").map(row).join("")}${by("Vacation work").map(row).join("")}${by("Electives").map(row).join("")}</tbody></table>`;

    const gas = by("Graduate attributes");
    if (gas.length) {
      const notDone = gas.filter((g) => g.status !== "met").length;
      html += `<h3 style="margin:0.8rem 0 0.3rem;">Graduate attributes (${gas.length - notDone} of ${gas.length} done)</h3>`;
      if (gr.ga_rules_draft) html += `<p style="margin:0 0 0.3rem;"><span class="badge amber">Draft GA rules</span> <span style="font-size:0.8rem;">Not yet confirmed for this programme. See the note below.</span></p>`;
      html += `<table><thead><tr><th>GA</th><th>Status</th><th>Detail</th>${o.showRules ? "<th>Rule</th>" : ""}</tr></thead><tbody>${gas.map((g) =>
        `<tr><td>${esc(g.label)}</td><td>${badge(g.status)}</td><td style="font-size:0.82rem;">${esc(g.detail || "")}</td>${o.showRules ? `<td style="font-size:0.76rem; color:#475569;">${esc(g.rule || "")}</td>` : ""}</tr>`).join("")}</tbody></table>`;
    }
    html += `<p style="font-size:0.76rem; color:#475569; margin:0.35rem 0 0;">${esc(gr.ga_source || "")} "Registered this year" means the course is still awaiting a result; it counts once passed.</p>`;
    return html;
  }
  window.renderGradReqsHtml = renderGradReqsHtml;
})();
