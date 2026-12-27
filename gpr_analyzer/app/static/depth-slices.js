"use strict";
// Depth slice preview (issue #41): the slice table comes from the server (app/depth_slices.py), so the lines
// drawn on the radargram panes and the table are the same numbers. Uses app.js globals (S, $, post, line).
const DS = { result: null, sel: null, timer: null, seq: 0 };
const DS_COLOURS = ["#ffd43b", "#63e6be", "#ff8787", "#74c0fc"];

function dsBody() {
  const b = { start_ns: +$("#dsStart").value, end_ns: +$("#dsEnd").value, overlap: +$("#dsOverlap").value, method: $("#dsMethod").value };
  if ($("#dsBy").value === "count") b.n_slices = Math.round(+$("#dsCount").value); else b.thickness_ns = +$("#dsThick").value;
  return b;
}

// Pane time of a slice time: panes start at the record's row 0, slices at the line's time zero.
function dsOffset(l) { return l.options?.time_zero === false ? (l.metadata?.zero_level_sample || 0) * l.dt_ns : 0; }

window.sliceOverlay = (l) => {
  const r = DS.result;
  if (!r || !$("#dsShow").checked || $("#dsliceCard").classList.contains("ws-closed")) return "";
  const T = l.time_window_ns, off = dsOffset(l);
  return r.table.map((row, k) => {
    const top = (row.top_ns + off) / T * 100, h = (row.bottom_ns - row.top_ns) / T * 100;
    if (top >= 100) return "";
    // Overlapping slices alternate colours and label positions so each one can be told apart.
    return `<div class="dslice ${DS.sel === row.slice ? "sel" : ""}" style="--c:${DS_COLOURS[k % DS_COLOURS.length]};top:${top}%;height:${h}%">
      <span class="lbl" style="left:${(k % 4) * 26 + 4}px">${row.slice}</span></div>`;
  }).join("");
};

function dsTable() {
  const r = DS.result, l = line();
  if (!r) { $("#dsTable").textContent = ""; return; }
  const mine = r.lines.find((x) => x.line_id === S.line);
  const rows = r.table.map((t, k) => {
    const smp = mine ? mine.samples[k] : null, dm = mine ? mine.depth_m[k] : null;
    return `<tr data-slice="${t.slice}" class="${DS.sel === t.slice ? "sel" : ""}"><td>${t.slice}</td><td>${t.top_ns.toFixed(2)}–${t.bottom_ns.toFixed(2)}</td>
      <td>${t.top_m.toFixed(3)}–${t.bottom_m.toFixed(3)}</td><td>${t.thickness_ns.toFixed(2)} ns / ${t.thickness_m.toFixed(3)} m</td>
      <td>${smp == null ? "" : smp[0] < 0 ? "เกินความยาวข้อมูล" : `${smp[0]}–${smp[1]}`}</td><td>${dm ? `${dm[0].toFixed(3)}–${dm[1].toFixed(3)}` : ""}</td></tr>`;
  }).join("");
  $("#dsTable").innerHTML = `<table><thead><tr><th>ชั้น</th><th>เวลา (ns)</th><th>ลึก (m)</th><th>ความหนา</th>
    <th>sample เส้น ${esc(S.line || "")}</th><th>ลึกเส้นนี้ (m)</th></tr></thead><tbody>${rows}</tbody></table>`;
  const v = r.depth_reference.velocity_m_per_ns;
  $("#dsStatus").textContent = `${r.n_slices} ชั้น · หนา ${r.thickness_ns} ns · overlap ${r.overlap * 100}% · ${r.method} · stage: ${r.stage.label}`
    + ` · ลึกในตารางใช้ v ${v.toFixed(3)} m/ns` + (l ? ` · เส้นนี้ v ${l.velocity_m_per_ns.toFixed(3)}` : "")
    + (r.excluded.length ? ` · เว้น ${r.excluded.length} แนว (ไม่รู้ time zero)` : "") + r.stage.warnings.map((w) => ` · ⚠ ${w}`).join("");
}

async function dsUpdate() {
  if (!S.job) return;
  const seq = ++DS.seq, context = S.job;
  try {
    const r = await post(`/api/jobs/${context.job_id}/depth-slices`, dsBody());
    if (seq !== DS.seq || S.job !== context) return;
    DS.result = r;
    if (DS.sel && !r.table.some((t) => t.slice === DS.sel)) DS.sel = null;
  } catch (e) {
    if (seq !== DS.seq) return;
    DS.result = null; $("#dsStatus").textContent = e.message;
  }
  dsTable(); refreshOverlays();
}
function dsSchedule() { clearTimeout(DS.timer); DS.timer = setTimeout(dsUpdate, 120); }

for (const id of ["dsStart", "dsEnd", "dsCount", "dsThick", "dsOverlap", "dsMethod"]) $("#" + id).addEventListener("input", dsSchedule);
$("#dsBy").addEventListener("change", () => {
  const count = $("#dsBy").value === "count";
  $("#dsCountL").hidden = !count; $("#dsThickL").hidden = count; dsSchedule();
});
$("#dsShow").addEventListener("change", () => refreshOverlays());
$("#dsliceCard").addEventListener("toggle", () => { if ($("#dsliceCard").open && !DS.result) dsUpdate(); });
$("#dsTable").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-slice]"); if (!tr) return;
  DS.sel = DS.sel === +tr.dataset.slice ? null : +tr.dataset.slice; dsTable(); refreshOverlays();
});
$("#dsCsv").addEventListener("click", async () => {
  if (!S.job) return;
  const res = await fetch(`/api/jobs/${S.job.job_id}/depth-slices.csv`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dsBody()) });
  if (!res.ok) { $("#dsStatus").textContent = (await res.json()).detail || res.statusText; return; }
  const name = /filename="([^"]+)"/.exec(res.headers.get("content-disposition") || "")?.[1] || "depth-slices.csv";
  const url = URL.createObjectURL(await res.blob()), a = document.createElement("a"); a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
let dsJob = "";
window.addEventListener("gpr:job", () => {
  const revision = JSON.stringify([S.job?.job_id, S.job?.lines.map((l) => [l.line_id, l.revision, l.options])]);
  if (revision !== dsJob) { dsJob = revision; DS.result = null; if ($("#dsliceCard").open) dsUpdate(); else { dsTable(); } }
  else dsTable();  // line switch: the per-line columns follow the selected line
});
