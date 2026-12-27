# Local app (upload and review)

The review page also has [3D แบบที่ 1 — survey fence view](3d-mode-1.md): positioned scan tracks,
radargram curtains, a depth-strip slider, per-line visibility and PNG/scene JSON export. It uses
the same processed data. The separate synthetic 3D demo contains eight parallel/crossing passes.
[3D แบบที่ 2 — volume grid](3d-mode-2.md) grids several positioned lines into a volume (depth slice,
sections, voxels, zones in 3D) and labels every cell measured, interpolated or empty.

```bash
pip install -e .[app]
gpr-analyzer-app            # opens http://127.0.0.1:8765/ in the browser
gpr-analyzer-app --workdir D:/gpr-jobs --port 8800 --no-browser
```

A small FastAPI server on the user's own computer plus one HTML/JS page (`gpr_analyzer/app/static/`).
Nothing is uploaded anywhere else. It answers the "desktop app or web app" question with both: it is
started like a program, and the screen is a web page.

Flow: choose the data folder (system folder dialog, or the in-page browser `/api/fs`) → completeness check
(`app/folders.py`, headers and side files only: pairs present, whole traces, LAST TRACE, GPS coverage, gaps and
length, markers) with a rough map of the tracks → tick lines and optionally a distance range per line → the job
reads the files in place (nothing is copied). Dropping files still works (they are copied into `uploads/`).

Processing runs in a background thread, one line after another. The page polls `/api/jobs/<id>/progress` and
shows each file's stage (read, each processing step, detection, checkpoint); `log.txt` in the job folder gets a
line per stage and a summary per line (zones by type, suspicious void-like zones with position and depth).
Each finished line is pickled to `checkpoints/<line>.pkl` (raw, display tracks, automatic zones), so reopening
a job needs no reprocessing, and a job cut off by a crash or power failure shows as interrupted and continues
with the unfinished files (`/resume`). A checkpoint is redone if its source file changed. With a distance range
only those traces are processed; trace numbers on screen count from the start of the range, distances in
metres (axis, zones, report, reference matching) from the start of the line.

Lines are processed several at a time in worker processes (one per spare CPU core, at most 4,
`jobs.line_workers`). Each line gives exactly the result it gives on its own; if the workers cannot start,
the lines are processed one by one as before.

Older flow, still supported: drop several files (pairs such as `.iprh + .iprb`, `.rad + .rd3`, `.HD + .DT1`, plus `.txt` with the
same name) → each line is read, processed (`processing.run_pipeline`) and scanned (`detect.analyze_line`)
automatically → review screen.

Review screen:
- views of the same line on one grid: grey (amplitude-preserving, used for scoring), high gain (AGC,
  display only), envelope colour with a dB legend and the note "red = strong reflection, not a void", and the
  ViewPoint-style screen (`processing/viewpoint.py`, off by default, tick it to compare with the unit's software);
- zoom shared by every view: mouse wheel (Shift = distance axis only), drag to pan, drag a zoom box, double-click
  for the whole line; the axes follow the zoom;
- depth range shown (ช่วงความลึกที่แสดง, metres): one setting for every view and every line, kept in the browser.
  "Whole line" and opening another line return to this range; ทั้งหมด shows the whole time window again;
- scroll bars along the line (under each view) and in depth (right of each view): drag the thumb, click the
  track to move one window, or turn the wheel over a bar. All views move together;
- zone boxes coloured by suspected type, hatched artifact regions, time/depth/trace/distance read-out;
- zone cards with ✓ / ✗ / ⚠ evidence, confidence (high/medium/low, never %), suggested action level;
- accept / edit (form or re-draw the box) / reject / reset, and drawing new zones the detector missed;
- the processing recipe (every step, value and reason) and a form to override velocity, band, background,
  gain, AGC window, time-zero, migration for one line, then reprocess;
- exports: one-click report package (see below), report PDF / Word / HTML (draft until the job is confirmed),
  zones CSV, survey JSON,
  processed data per line as SEG-Y or CSV, and `labels.jsonl`.

After all lines are processed (and after a reprocess), unreviewed suspicious zones are checked against
the neighbouring lines by GPS: each gets one cross-line reason, and a void-like / scattered zone that a
neighbour passes over without showing is lowered by one level (see docs/detect.md, Cross-line check).

`labels.jsonl` (in the job folder) gets one record per decision: the automatic proposal, the zone before and
after, reviewer, processing options and velocity. This is the label set for later calibration / training.

Jobs are saved to `<workdir>/<job>/state.json` after every change (info, per-line options, zones and reviews,
comparison data). The start page lists earlier jobs; opening one re-reads its uploads, reprocesses with the
saved options and puts the zones and reviews back. Reprocessing a line clears its reviews (they stay in the
labels file).

## Workspace (โต๊ะทำงาน, `static/workspace.js`)

The start page uses the same frame: the rail opens and closes previous jobs (cards on the left), the data folder
check with its map (centre), dropping files, job info and the synthetic demos (right), with the start button and
its three steps always on the right. Which parts are open is kept in the browser. The processing page shows the
file table and the log side by side. Page files are served with `Cache-Control: no-cache`, and the Windows
launcher stops an app that is still running an older version before starting the newly unpacked one.

The review page is one workspace. An icon rail on the left opens and closes each panel: confirm mode (queue +
decision 1–4), lines, zone cards, map, the queue strip along the line, the radargram pictures (high gain,
envelope, flat layers, automatic filters, ViewPoint), 3D, thick slice, comparison, workflow A/B and the processing
parameters. Every panel has ⤢ (maximise, Esc returns) and ✕ (close). The ผัง menu in the top bar opens a set of
panels at once: ตรวจจุดเสี่ยง (confirm mode + map + strip), วิเคราะห์ละเอียด, เทียบซอฟต์แวร์, 3D + แผนที่.
Exports are folded into one ส่งออก ▾ menu.

Before processing starts (เริ่มวิเคราะห์ / เริ่มประมวลผล) a dialog asks for the layout and, per panel, one of
**ทำเลยและเปิด** (`now`), **ทำเมื่อกดเปิด** (`open`) or **ไม่ใช้** (`off`, not on the rail). Only the three optional
pictures cost processing time for every line (`viewpoint`, `autodisplay`, `layers`, `jobs.OPTIONAL_VIEWS`): a picture
not set to `now` is left out of `run_pipeline` and made for one line the first time it is shown
(`LineState.ensure_view`, also for the 3D ViewPoint track). The analysis track and the zones are the same either way
(`tests/test_app_workspace.py`). The choice is sent with the job (`workspace` form field / JSON key), kept in
`state.json`, returned by `GET /api/jobs/<id>`, and updated by `PUT /api/jobs/<id>/workspace` when panels are opened
or closed, so a reopened job comes back with the same panels. Jobs without a workspace keep every picture.

The queue strip (คิวตรวจตามแนวระยะ) draws every queue item of the current line (`queue.json`) along its length in
km (risk-point sections) or metres, coloured by level / audit / decided, with the part of the line shown on screen
outlined. Clicking an item goes to it (in confirm mode it becomes the current item); clicking elsewhere moves the
pictures there.

## Confirm mode (โหมดตรวจยืนยัน)

Button **โหมดตรวจยืนยัน** in the top bar. One screen for checking a whole job place by place, laid out for long
review sessions: the queue on the left, one large radargram in the middle with the map under it, the decision on
the right. The queue comes from `/api/jobs/<id>/queue.json` (`app/triage.py`) and covers every line of the job:

- **zones** from the detector (not artifacts, not in excluded sections), ordered by action level (E, 1, 2, 3),
  then confidence; layers after the other zones;
- **target screen "ความชื้นสูง"**: stretches where the energy at 0.6–1.8 m divided by the energy at 0.15–0.6 m is at
  least 3 dB (and 2 × MAD) below the line's own median over at least 3 m (wet or clayey ground, fouled ballast).
  Relative to the same line, so it needs no calibration per instrument. Medium confidence from 6 dB over 10 m;
- **random audit**: 10 % of the windows where nothing was found (10 m windows, shorter on short lines, at most 5
  per line, the same picks every time), so the reviewer also checks what the program calls normal.

Filter chips choose the target (โพรง / ช่องอากาศ, ความชื้นสูง, ท่อ / วัตถุ, ดินหลวม / ถูกรบกวน = scattered,
ชั้นดิน, สุ่มตรวจ) and **ฟิลเตอร์แสดงผล** picks the view: automatic = high gain for voids and pipes, envelope for
moisture, automatic display filters for loose ground and audits. Contrast and brightness sliders change the
picture only.

Opening an item switches line if needed, zooms to the item with some ground around it (⤢ กว้างขึ้น for more) and
centres the map on it. Every item with GPS is a dot on the map (filled = still to check); click a dot to go there.

Decisions: **1** ยืนยันผิดปกติ, **2** ไม่ผิดปกติ, **3** แก้ไขกรอบ / วาดโซน (drag a box), **4** ภาพใช้ไม่ได้, then
**Enter** saves and opens the next item still to check; ← → move without deciding. For zones these are the normal
review actions (accept, reject with the note "ไม่ผิดปกติ" or "ภาพใช้ไม่ได้", edit with the new box), so the report
rules do not change. Screen and audit items are not zones: their decisions are kept in `state.json`
(`screen_reviews`) and `labels.jsonl` (action `screen`); a box drawn on one of them becomes a reviewer zone with a
note and goes through the normal review.

## Before the report

- **Sections not used**: drag on a radargram (✂) to mark a distance range whose results are not used (bad data,
  parked car, outside the survey area) with a reason. Zones whose centre falls inside are left out of the report,
  and the range is hatched in the figures as "section excluded by the reviewer". Undo by removing the section.
- **Line status**: pending / approved (use in the report) / needs reprocessing, with a note.
  On the summary page, **อนุมัติเส้นที่ตรวจโซนครบแล้วทั้งหมด** approves every waiting line whose zones (outside
  excluded sections) are all reviewed; lines marked for reprocessing are left as they are. Each approval is
  logged like a click.
- **KMZ / KML (ใช้ภายใน)** in the top bar: ViewPoint-style Google Earth file for comparing with ViewPoint. It
  includes unreviewed zones. For the client, use `zones.kmz` in the report package.
- **Reprocessing keeps the review**: zones drawn by the reviewer stay, and an accept / reject / edit on an old
  automatic zone moves to the new zone covering the same place (box overlap ≥ 0.5). Unmatched decisions are
  listed in the `reprocess` label record.
- **Summary before the report** (`/api/jobs/<id>/summary`): what is still open (unreviewed zones, lines not
  approved, default velocity, no GPS, missing job info, unfinished processing), job info, the zones that need
  action (levels E / 1 / 2) with distance, depth and coordinates, and a table per line; report buttons on the
  same page. All of these decisions go to `labels.jsonl`.

## Confirmed report (one click)

**รายงานครบชุด ZIP** (`/api/jobs/<id>/report-package`) writes one ZIP from the same records:
`report.pdf`, `report.docx`, `zones.csv`, `zones.kmz` (Google Earth: tracks + zones), `survey.json`,
`labels.jsonl` and `manifest.json` (SHA-256 of every file in the ZIP and of every input data file, status,
reviewer, draft reasons).

The report is **confirmed** only when every zone outside excluded sections is accepted, edited or rejected,
every line is approved, processing finished without failed files, the data files are unchanged since they were
processed, and a reviewer name is set. Otherwise it is a watermarked draft that lists the reasons on page 1
(files named `DRAFT_report.*`, ZIP `report-package-DRAFT.zip`); the single PDF / Word / HTML exports use the
same rule. Rejected zones are left out of the zone table, counts, map, KMZ and recommendations, and are listed
with the reviewer's note in section 8 (review record), next to per-line decisions and input file hashes.

The report also gets an overview map of the GPS tracks with zones coloured by action level (no basemap, so it
works offline) and any images captured with **ใส่ภาพนี้ในรายงาน** in the 3D view (stored in
`<job>/snapshots/`, listed and deletable on the summary page, printed with a note that the 3D view is built
from measured 2D lines).

## Processing stage of survey products (`app/stage.py`)

The thick slice, 3D mode 1 and 3D mode 2 each choose their input stage themselves (slice and volume:
Hilbert envelope of the analysis track; mode 1: analysis, envelope or ViewPoint as picked), so the user
never picks a stage or folder again for the next step. Every result carries `stage`: the stage name, its
steps, the processing settings of every line it used, and `warnings` when the lines were processed with
different settings (for example one line migrated or re-banded). Display-only settings (AGC, energy
window) do not count. The app shows the stage and warnings beside the result and in the PNG header, and
exported file names end in the stage, e.g. `survey-3d-mode-2_envelope.json`.

## Depth slices with overlap (`app/depth_slices.py`)

`POST /api/jobs/{id}/depth-slices` cuts every line into time windows from its own time zero and returns
the slice table; `.../depth-slices.csv` downloads the table as `depth-slices_<stage>.csv`. Body:
`start_ns`/`end_ns` (or `sample_start`/`sample_end` counted from time zero, only when all lines share one
sample interval), either `n_slices` or `thickness_ns`, `overlap` 0 / 0.25 / 0.5, and `method`
`mean_abs` / `rms` / `max` (analysis track) or `envelope` (mean Hilbert envelope). Slice k covers
[start + k·step, start + k·step + thickness) with step = thickness·(1 − overlap); the last slice also takes
the sample on its bottom. Table depths use the median line velocity; each line's own depths are listed per
line. A slice past the end of a record is empty (NaN) for that line, not averaged over fewer samples.

The **Depth slice** panel (rail icon "ชั้นลึก", `static/depth-slices.js`) asks the server for this table on
every change (120 ms debounce) and draws each slice on every radargram pane of the selected line: solid top
line, dashed bottom line, slice number; overlapping slices alternate colour and label position. Clicking a
table row fills that slice on the panes. The pointer readout shows trace, sample, time and depth.

**Gridding** (`app/gridding.py`, same panel): `POST .../depth-slices/grid` with the slice body plus
`grid_method` (`idw`, `natural_neighbor`, `linear`, `gaussian`), `cell_m`, `frame` and optional `along_m`,
`cross_m`, `blank_m`; `.../depth-slices/radii` returns the automatic radii (the "คำนวณรัศมีอัตโนมัติ"
button): along = 2 × trace spacing, cross = line spacing, blanking = 0.6 × line spacing. The search area is
an ellipse aligned with the survey direction. A cell keeps a value only if a trace lies in it, or it is
inside the convex hull of the data and within the blanking radius, so nothing is extrapolated past the
outer lines or line ends. Each slice comes back as a PNG with its own 2–98 percentile colour scale. Slice
values are not normalised between lines. See the module docstring for the exact rules.

**3D mode 3** (`app/slice_volume.py`, "แบบที่ 3 · ปริมาตรจาก depth slice" in the 3D panel): stacks the
gridded slices into the mode 2 volume format, using the slice, grid method and radius settings of the
Depth slice panel, so the existing viewer gives the horizontal plane slice by slice (the depth readout names
the slice), east and north cuts, and voxels above a dB level (the iso-volume threshold). "B-scan ในปริมาตร"
places the envelope sections of every line inside the volume. `.../depth-slices/volume.vtk` (button
"ส่งออก volume (.vtk)") writes a VTK legacy STRUCTURED_POINTS file for ParaView, VisIt or Voxler: x east,
y north, z = −depth, blank cells NaN. dB is relative to the 99.5th percentile of all gridded cells.

## Map (top view)

`gpr_analyzer/app/geo.py`, laid out after IDS AiMaps. When a line has a `.cor` GPS file, every trace gets a
position (interpolated between fixes) and the map shows:

- every line of the job (click one to open it), start/end points and `.mrk` markers;
- the open line coloured by a top-view energy slice: for the chosen depth band, the strongest Hilbert envelope
  per trace in dB below the line's maximum, with a hide-below threshold and Jet / Hot / grey colours. This is
  relative energy for finding things on the map, not a probability; confidence stays high/medium/low;
- or, with "แสดง: ค่า dielectric (εr)", the dielectric points of all lines: every accepted hyperbola fit at its
  apex position, coloured by εr = (c / v)² on a log scale 1–81. A fit's velocity is the average from the ground
  surface to its apex. Fits deeper than the depth slider are hidden, fits in the chosen band are large, shallower
  ones faded. Nothing is interpolated between fits. Each track is coloured by the velocity the line was processed
  with (grey dashed when it was a default or header value, not measured). Fits in excluded sections are left out;
- zones along the track (dashed until reviewed), clickable to select them.

The depth slider stands vertically to the right of the map, ground level (0 m) at the top.

Clicking the map moves the radargrams to that trace; clicking a radargram picks the slice depth and shows the
point on the map. Zones in the report and CSV get WGS84 start/end coordinates from the same track.

Basemaps are online tiles: Esri World Imagery (satellite) and OpenStreetMap, with their attribution on the map.
Without internet the tracks, slice and scale bar still show on a blank background. Leaflet 1.9.4 (BSD-2) is
bundled in `static/vendor/leaflet/` so the page needs no CDN.

## Comparing with reference software (ViewPoint, GeoLitix)

`gpr_analyzer/app/compare.py`. The licensed programs are black-box references: we only use what the user
exports or reads off their screens. Per line the user can

- attach reference images (screenshots or exported pictures) shown beside our views;
- import reference picks from a CSV/TXT export. Columns are found by name in English or Thai, with units in
  brackets (`Distance [m]`, `Depth (cm)`, `time_ns`); a row is a box (start/end, top/bottom) or a point.
  `,` `;` tab and `|` separators, decimal commas and cp874 (Thai Windows) files are accepted. A template is at
  `/api/compare/template.csv`;
- add picks by typing numbers, or by drawing a box on our radargram where the reference program marked
  something (stored in traces / ns, so no velocity conversion);
- type the line facts the reference shows (trace count, time window, length, velocity, max depth). Mismatches
  point at reader bugs; the velocity is also used to convert that program's depths before matching.

Matching: a pick pairs with at most one of our zones that is not rejected and not an artifact, when the gaps in
distance and depth are within the tolerance (default 1.0 m and 0.3 m, editable). Each row gets an automatic
status (match / we missed it / we found extra) and the reviewer can override it (match, partial, missed,
unsure; for our extras: probably real, false alarm), force a pairing and add a note. Recall = (match +
partial) / reference picks; precision counts extras not yet judged as false alarms.

Exports: `comparison.csv` (row per pick or extra zone), `comparison_lines.csv`, `features.csv` per job, and
for every saved job at once `/api/compare/export/comparison_all.csv`, `comparison_lines_all.csv`,
`features_all.csv`. All CSVs have a BOM so Excel shows Thai. Comparison actions are logged to `labels.jsonl`
too (`reference_pick`, `reference_import`, `compare_verdict`).

## Windows

`START-GPR-ANALYZER.bat` (double-click) runs `windows/launch.ps1`: finds Python 3.10+ (installs 3.12 per
user with winget if missing), creates `%LOCALAPPDATA%\GPR-Analyzer\venv`, installs `.[app]` there, reinstalls
only when the program files change, adds a desktop shortcut, and starts the app with jobs in
`Documents\GPR-Analyzer-jobs`. `-SmokeTest` is used by `.github/workflows/windows.yml`. User guide in Thai:
`docs/windows-testing.md`.
