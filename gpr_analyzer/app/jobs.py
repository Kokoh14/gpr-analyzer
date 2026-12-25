"""Jobs held by the local app: uploaded files → processed lines → zones under review.

One job = one survey = one report. Each line keeps its ProcessingResult (all tracks) and its
zones as report.schema.Zone records, so the review screen, the report and the CSV all read the
same objects. Every review decision is appended to labels.jsonl in the job folder: those
records are the training/calibration data the project plans to collect.
"""

from __future__ import annotations

import hashlib
import io
import json
import multiprocessing
import os
import pickle
import queue
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field, fields
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

import numpy as np

from gpr_analyzer.app import compare as cmp
from gpr_analyzer.app import geo, gps_lag, kml, triage
from gpr_analyzer.app.chainage import fmt_km, km_at_trace
from gpr_analyzer.app.files import InputGroup, preview_text, safe_name, sort_files
from gpr_analyzer.core import Radargram, crop_metadata, crop_to_range
from gpr_analyzer.detect import analyze_line, to_report_records
from gpr_analyzer.detect import crossline
from gpr_analyzer.io import read as read_file
from gpr_analyzer.io import ids_ballast
from gpr_analyzer.io.ids import is_ids_dt, read_ids_header, zone_parts
from gpr_analyzer.processing import ProcessingOptions, ProcessingResult, run_pipeline
from gpr_analyzer.report import write_report
from gpr_analyzer.report.compose import Signoff
from gpr_analyzer.report.i18n import Translator
from gpr_analyzer.report.rules import suggest_action
from gpr_analyzer.report.schema import (ACTION_LEVELS, CONFIDENCE_LEVELS, SURFACE_USES, ZONE_TYPES, ArtifactRegion,
                                        Evidence, LineResult, ProcessingStep, SurveyInfo, SurveyResult, Zone)

APP_VERSION = "0.1"
VIEWS = ("grey", "high_gain", "envelope", "viewpoint", "autodisplay", "layers")
OPTIONAL_VIEWS = ("viewpoint", "autodisplay", "layers")  # tracks an old checkpoint may not have
LINE_TRACKS = frozenset({"analysis", "envelope", "display", *OPTIONAL_VIEWS})
WORKSPACE_STATES = ("now", "open", "off")  # compute at processing / compute when the panel is opened / not used
EDITABLE = ("trace_start", "trace_end", "time_top_ns", "time_bottom_ns", "suspected_type", "confidence", "action",
            "note")
# All processing fields must survive imported workflows and checkpoints.
OPTION_FIELDS = tuple(f.name for f in fields(ProcessingOptions))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_options(d: dict[str, Any] | None) -> ProcessingOptions:
    """ProcessingOptions from the form; blank values mean 'automatic'."""
    from gpr_analyzer.processing.workflows import options_from_dict

    if d is not None and not isinstance(d, dict):
        raise ValueError("options must be an object")
    clean = {}
    strings = {"background", "background_statistic", "time_zero_source", "migration"}
    for key, value in (d or {}).items():
        if value in (None, "", []):
            continue
        if key not in OPTION_FIELDS:
            raise ValueError(f"unknown processing option: {key}")
        if key == "band_mhz":
            try:
                value = [float(x) for x in value]
            except (TypeError, ValueError):
                raise ValueError("band_mhz needs [low, high]") from None
        elif key not in strings | {"time_zero", "estimate_velocity"}:
            try:
                value = float(value)
            except (ValueError, TypeError):
                raise ValueError(f"invalid {key}") from None
        clean[key] = value
    return options_from_dict(clean)


def options_dict(opt: ProcessingOptions) -> dict[str, Any]:
    """Only the fields the user changed from the automatic defaults."""
    base = ProcessingOptions()
    return {f.name: getattr(opt, f.name) for f in fields(opt)
            if f.name in OPTION_FIELDS and getattr(opt, f.name) != getattr(base, f.name)}


@dataclass
class LineState:
    line_id: str
    source_file: str
    channel: int | None
    raw: Radargram
    companions: list[dict[str, Any]] = field(default_factory=list)
    options: ProcessingOptions = field(default_factory=ProcessingOptions)
    result: ProcessingResult | None = None
    zones: list[Zone] = field(default_factory=list)
    artifact_regions: list[ArtifactRegion] = field(default_factory=list)
    auto_zones: dict[str, dict[str, Any]] = field(default_factory=dict)  # as proposed, for the labels
    trace_offset: int = 0  # first trace of the processed range in the file (0 = whole line)
    # reviewer decisions about the line as a whole
    sections: list[dict[str, Any]] = field(default_factory=list)  # trace ranges whose results are not used
    status: str = "pending"  # pending | approved | redo (see LINE_STATUS)
    status_note: str = ""
    _cache: dict[str, Any] = field(default_factory=dict, repr=False)  # PNGs and GPS positions
    revision: str = field(default_factory=lambda: uuid.uuid4().hex)
    skip_tracks: tuple[str, ...] = ()  # optional views left out of processing, made when first shown

    # ------------------------------------------------------------------ processing
    def process(self, progress: Callable[[str], None] | None = None, pool: "LinePool | None" = None) -> None:
        out = None
        if pool is not None:
            try:
                out = pool.run(self.raw, self.options, self.line_id, progress, self.skip_tracks)
            except BrokenProcessPool:  # a worker died (e.g. out of memory): do this line here instead
                out = None
        res, zones, regions = out or process_line(self.raw, self.options, self.line_id, progress, self.skip_tracks)
        self.result = res
        off = self.offset_m
        self.zones = [Zone.from_dict({**z, **({"distance_start_m": z["distance_start_m"] + off,
                                               "distance_end_m": z["distance_end_m"] + off}
                                            if off and z.get("distance_start_m") is not None else {})}) for z in zones]
        self.artifact_regions = [ArtifactRegion(**a) for a in regions]
        self.auto_zones = {z.zone_id: z.to_dict() for z in self.zones}
        self._cache.clear()
        self.revision = uuid.uuid4().hex

    @property
    def offset_m(self) -> float:
        """Distance of the first processed trace along the whole line (distances in zones are absolute)."""
        return self.trace_offset * (self.raw.dx_m or 0.0)

    def km(self, trace: float) -> float | None:
        """Railway km of a trace of this range (from the chosen-section chainage), else None."""
        return km_at_trace(self.raw.metadata.get("chainage"), trace + self.trace_offset)

    def km_text(self) -> str:
        """' กม. 36+000–39+100' for a line cut to a railway section, else ''."""
        k0, k1 = self.km(0), self.km(self.raw.n_traces - 1)
        return f" กม. {fmt_km(k0)}–{fmt_km(k1)}" if k0 is not None and k1 is not None else ""

    @property
    def analysis(self) -> Radargram:
        assert self.result is not None
        return self.result.analysis

    def excluded(self, z: Zone) -> str | None:
        """Id of the excluded section holding the zone's centre, or None."""
        c = (z.trace_start + z.trace_end) / 2
        return next((s["section_id"] for s in self.sections if s["trace_start"] <= c <= s["trace_end"]), None)

    def zone(self, zone_id: str) -> Zone:
        for z in self.zones:
            if z.zone_id == zone_id:
                return z
        raise KeyError(zone_id)

    # ------------------------------------------------------------------ images
    def views(self) -> list[str]:
        return [v for v in VIEWS if v not in OPTIONAL_VIEWS or getattr(self.result, v) is not None]

    def lazy_views(self) -> list[str]:
        """Optional views not processed yet; ensure_view() makes one when it is first shown."""
        return [v for v in OPTIONAL_VIEWS if getattr(self.result, v) is None]

    def ensure_view(self, view: str) -> None:
        """Process one optional view that was left out. The pipeline is deterministic, so the other tracks of
        a fresh run are identical to the ones kept; only the new track and its log steps are taken from it."""
        if view not in OPTIONAL_VIEWS or getattr(self.result, view) is not None:
            return
        extra = run_pipeline(self.raw, self.options, tracks={"analysis", view})
        known = {s.step for s in self.result.log}
        self.result = dc_replace(self.result, **{view: getattr(extra, view)},
                               log=list(self.result.log) + [s for s in extra.log if s.step not in known])

    def positions(self) -> tuple[np.ndarray, np.ndarray] | None:
        """(lat, lon) per trace from the .cor GPS, or None."""
        if "positions" not in self._cache:
            self._cache["positions"] = geo.trace_positions(self.raw.metadata.get("gps"), self.analysis.n_traces)
        return self._cache["positions"]

    def with_coords(self, z: Zone) -> Zone:
        """Zone with WGS84 start/end coordinates from the GPS track, when the line has one."""
        pos = self.positions()
        if pos is None or z.coord_start is not None:
            return z
        lat, lon = pos
        n = len(lat) - 1
        i0, i1 = min(max(z.trace_start, 0), n), min(max(z.trace_end, 0), n)
        out = _replace(z, coord_start=(float(lon[i0]), float(lat[i0])), coord_end=(float(lon[i1]), float(lat[i1])),
                       datum="WGS84")
        # Altitude is needed for Condor's GPS Z. Never substitute depth or zero for a missing altitude.
        heights = {}
        for g in self.raw.metadata.get("gps") or []:
            try:
                tr, height = float(g["trace"]), float(g["elevation"])
                if np.isfinite([tr, height]).all() and g.get("quality") != 0:
                    heights.setdefault(tr, height)
            except (KeyError, TypeError, ValueError):
                continue
        if len(heights) >= 2:
            traces = sorted(heights)
            if traces[0] <= i0 <= i1 <= traces[-1]:
                out = _replace(out, surface_elevation_start_m=float(np.interp(i0, traces, [heights[t] for t in traces])),
                               surface_elevation_end_m=float(np.interp(i1, traces, [heights[t] for t in traces])))
        return out

    def png(self, view: str) -> bytes:
        self.ensure_view(view)
        if view not in self.views():
            raise KeyError(view)
        if view not in self._cache:
            self._cache[view] = render_png(self.result, view)
        return self._cache[view]

    def line_result(self) -> LineResult:
        res = self.result
        return LineResult(
            line_id=self.line_id, source_file=self.source_file + (
                f" ({self.offset_m:.1f}–{self.offset_m + res.analysis.n_traces * (res.analysis.dx_m or 0):.1f} m)"
                if self.trace_offset else "") + self.km_text(), n_traces=res.analysis.n_traces,
            n_samples=res.analysis.n_samples, dt_ns=res.analysis.dt_ns, trace_spacing_m=res.analysis.dx_m,
            velocity_m_per_ns=res.velocity_m_per_ns, velocity_source=res.velocity_source_code,
            processing=[ProcessingStep(**s) for s in res.report_steps()],
            zones=[self.with_coords(z) for z in self.zones if not self.excluded(z)],
            artifact_regions=list(self.artifact_regions) + [
                ArtifactRegion(trace_start=s["trace_start"], trace_end=s["trace_end"], reason="excluded_by_reviewer")
                for s in self.sections], radargram=res.analysis,
            figure_cache=self._cache.setdefault("report_figures", {}))

    def to_json(self, surface_use: str) -> dict[str, Any]:
        res = self.result
        a = res.analysis
        zones = []
        for z in self.zones:
            d = z.to_dict()
            d["suggested_action"] = suggest_action(z, surface_use)
            d["manual"] = z.zone_id not in self.auto_zones
            d["excluded"] = self.excluded(z)
            d["km_start"], d["km_end"] = self.km(z.trace_start), self.km(z.trace_end)
            zones.append(d)
        return {
            "line_id": self.line_id, "revision": self.revision, "source_file": self.source_file, "channel": self.channel,
            "n_traces": a.n_traces, "n_samples": a.n_samples, "dt_ns": a.dt_ns, "dx_m": a.dx_m,
            "time_window_ns": a.n_samples * a.dt_ns, "views": self.views(), "lazy_views": self.lazy_views(),
            "trace_offset": self.trace_offset, "crop": self.raw.metadata.get("crop"),
            "ids_ballast": self.raw.metadata.get("ids_ballast"),
            "km_from": self.km(0), "km_to": self.km(a.n_traces - 1),
            "has_gps": self.positions() is not None,
            "velocity_m_per_ns": res.velocity_m_per_ns, "velocity_source": res.velocity_source,
            "velocity_source_code": res.velocity_source_code,
            "hyperbola_fits": len(res.hyperbola_fits),
            "metadata": {k: v for k, v in self.raw.metadata.items() if isinstance(v, (str, int, float, bool))},
            "companions": self.companions,
            "steps": [s.to_dict() for s in res.log],
            "options": options_dict(self.options),
            "zones": zones,
            "artifact_regions": [asdict(r) for r in self.artifact_regions],
            "review": review_counts(self.zones),
            "sections": self.sections, "status": self.status, "status_note": self.status_note,
        }


def process_line(raw: Radargram, options: ProcessingOptions, line_id: str,
                 progress: Callable[[str], None] | None = None,
                 skip: tuple[str, ...] = ()) -> tuple[ProcessingResult, list[dict], list[dict]]:
    """Processing tracks and automatic zones of one line. Module level so a worker process can run it.
    skip: optional views (OPTIONAL_VIEWS) to leave out; they never change the analysis track or the zones."""
    res = run_pipeline(raw, options, progress=progress, tracks=set(LINE_TRACKS - set(skip)))
    if progress:
        progress("detect")
    det = analyze_line(res.analysis, velocity_m_per_ns=res.velocity_m_per_ns,
                       velocity_source=res.velocity_source_code)
    zones, regions = to_report_records(det, line_id=line_id)
    return res, zones, regions


def _process_line_in_worker(raw: Radargram, options: ProcessingOptions, line_id: str,
                            steps: Any, skip: tuple[str, ...] = ()) -> tuple[ProcessingResult, list[dict], list[dict]]:
    return process_line(raw, options, line_id, steps.put, skip)


def line_workers(n_lines: int) -> int:
    """Lines processed at the same time: one per spare CPU core, at most 4 (each takes a few hundred MB)."""
    return max(1, min(n_lines, 4, (os.cpu_count() or 1) - 1))


class LinePool:
    """Worker processes for whole lines. Each line gives the same result as process_line in this process;
    only the wall time changes. Steps come back through a queue so the progress table still shows them."""

    def __init__(self, workers: int) -> None:
        ctx = multiprocessing.get_context("spawn")  # same on Windows and Linux; fork is unsafe with threads
        self._manager = ctx.Manager()
        self._pool = ProcessPoolExecutor(workers, mp_context=ctx)

    def run(self, raw: Radargram, options: ProcessingOptions, line_id: str,
            progress: Callable[[str], None] | None,
            skip: tuple[str, ...] = ()) -> tuple[ProcessingResult, list[dict], list[dict]]:
        steps = self._manager.Queue()
        fut = self._pool.submit(_process_line_in_worker, raw, options, line_id, steps, skip)
        while True:
            try:
                step = steps.get(timeout=0.2)
            except queue.Empty:
                if fut.done():
                    break
                continue
            if progress:
                progress(step)
        return fut.result()

    def close(self) -> None:
        self._pool.shutdown()
        self._manager.shutdown()


def review_counts(zones: list[Zone]) -> dict[str, int]:
    out = {"auto": 0, "accepted": 0, "edited": 0, "rejected": 0}
    for z in zones:
        out[z.review] += 1
    return out


def render_png(res: ProcessingResult, view: str) -> bytes:
    """Bare image, one pixel per sample and trace. Axes and zone boxes are drawn by the page."""
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import colormaps
    from matplotlib.image import imsave

    if view == "grey":
        d = res.analysis.data
        c = float(np.percentile(np.abs(d), 99.0)) or 1.0
        img, cmap, lo, hi = d, "gray", -c, c
    elif view == "viewpoint":
        n = res.analysis.n_samples  # same time zero as the analysis track; match its rows so boxes line up
        d = res.viewpoint.data[:n]
        if d.shape[0] < n:
            d = np.vstack([d, np.zeros((n - d.shape[0], d.shape[1]), dtype=d.dtype)])
        c = float(np.percentile(np.abs(d), 98.0)) or 1.0
        img, cmap, lo, hi = d, "gray", -c, c
    elif view == "autodisplay":
        d = res.autodisplay.data
        c = res.autodisplay.metadata["display_clip"]
        img, cmap, lo, hi = d, "gray", -c, c
    elif view == "layers":
        d = res.layers.data
        c = float(np.percentile(np.abs(d[d.shape[0] // 8:]), 99.0)) or 1.0  # below the direct wave
        img, cmap, lo, hi = d, "gray", -c, c
    elif view == "high_gain":
        d = res.display.data
        c = float(np.percentile(np.abs(d), 95.0)) or 1.0
        img, cmap, lo, hi = d, "seismic", -c, c
    else:
        env = np.abs(res.envelope.data).astype(np.float64)
        ref = env.max() if env.size and env.max() > 0 else 1.0
        img = 20.0 * np.log10(np.maximum(env / ref, 10 ** (-30.0 / 20.0)))
        cmap, lo, hi = "turbo", -30.0, 0.0
    buf = io.BytesIO()
    # zlib level 3: same pixels, about 3x faster to write than the default level for ~15% more bytes
    imsave(buf, np.asarray(img, dtype=np.float64), cmap=colormaps[cmap], vmin=lo, vmax=hi, format="png",
           pil_kwargs={"compress_level": 3})
    return buf.getvalue()


@dataclass
class Job:
    job_id: str
    folder: Path
    info: SurveyInfo = field(default_factory=SurveyInfo)
    lang: str = "bi"
    reviewer: str = ""
    lines: list[LineState] = field(default_factory=list)
    problems: list[dict[str, str]] = field(default_factory=list)  # files that could not be read
    unassigned: list[dict[str, Any]] = field(default_factory=list)
    created: str = field(default_factory=_now)
    comparison: dict[str, Any] = field(default_factory=cmp.new_state)  # see compare.py
    source_folder: str = ""  # survey read in place from this folder ("" = files uploaded into uploads/)
    ids_ballast_dir: str = ""  # folder of IDS automatic ballast CSVs shown under IDS lines ("" = none)
    structures_kml: str = ""  # bridges/culverts KML that sets the GPS lag of each IDS zone ("" = no correction)
    plan: list[dict[str, Any]] = field(default_factory=list)
    screen_reviews: dict[str, dict[str, Any]] = field(default_factory=dict)  # "line/item" -> decision (triage.py)
    # review workspace chosen before processing: {"layout": str, "panels": {panel: "now" | "open" | "off"}}
    workspace: dict[str, Any] = field(default_factory=dict)
    progress: dict[str, Any] = field(default_factory=lambda: {"state": "done"})
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)
    _log_tail: list[str] = field(default_factory=list, repr=False)
    _pending_lines: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _ballast_idx: dict[Path, dict[tuple[int, int], Path]] | None = field(default=None, repr=False)
    _lags: dict[str, tuple | None] = field(default_factory=dict, repr=False)  # gps_lag.zone_lag() by zone folder
    _hash_cache: dict[tuple, str] = field(default_factory=dict, repr=False)  # input file SHA-256 by (path, size, mtime)

    @property
    def upload_dir(self) -> Path:
        return self.folder / "uploads"

    @property
    def labels_path(self) -> Path:
        return self.folder / "labels.jsonl"

    @property
    def ref_dir(self) -> Path:
        return self.folder / "reference"

    def line(self, line_id: str) -> LineState:
        for ln in self.lines:
            if ln.line_id == line_id:
                return ln
        raise KeyError(line_id)

    # ------------------------------------------------------------------ loading and processing
    # A job first gets a plan (one entry per data file, with an optional distance range), then the plan is
    # processed line by line, in a background thread in the app. Every finished line is written to
    # checkpoints/<line>.pkl and state.json, and each stage goes to log.txt, so a job cut off by a power
    # failure or crash reopens with the finished lines and continues with the rest (resume()).
    def load(self, paths: list[Path], ranges: dict[str, list[float]] | None = None,
             include: set[str] | None = None) -> None:
        """Plan and process synchronously (tests, old jobs). The app uses plan_files() + start()."""
        self.plan_files(paths, ranges, include)
        self.run_plan()

    def plan_files(self, paths: list[Path], ranges: dict[str, list[float]] | None = None,
                   include: set[str] | None = None, windows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        """ranges / include / windows are keyed by the primary file's full path (as scan_folder reports it).

        windows (chainage.plan_windows) gives a line several ranges, each its own plan entry with a label
        and the [[trace, km]] that turns its traces into railway km.
        """
        s = sort_files(paths)
        groups = sorted(s.groups, key=lambda g: str(g.primary).lower())
        if include is not None:
            groups = [g for g in groups if str(g.primary) in include]
        self.plan = []
        for g in groups:
            r = (ranges or {}).get(str(g.primary))
            if r is not None:
                lo, hi = (None if v in (None, "") else float(v) for v in r)
                r = None if lo is None and hi is None else [lo, hi]
            name = g.stem if g.family == "ids" else g.primary.name
            for w in (windows or {}).get(str(g.primary)) or [None]:
                self.plan.append({"index": len(self.plan), "primary": str(g.primary),
                                  "name": f"{name} {w['label']}" if w else name,
                                  "family": g.family, "companions": [str(c) for c in g.companions],
                                  "range_m": list(w["range_m"]) if w else r,
                                  "state": "waiting", "step": "", "line_ids": [], "error": None,
                                  **({"chainage": w["chainage"], "sections": w.get("sections", [])} if w else {})})
        self.unassigned = [_companion(p) for p in s.unassigned]
        self.problems = [{"file": p.name, "error": "unknown_format"} for p in s.unassigned
                         if p.suffix.lower() not in {".txt", ".csv", ".cor", ".gps", ".xml", ".ini", ".json", ".log",
                                                      ".mrk", ".time", ".tmf", ".mis"}]
        if not self.plan and not self.problems:
            self.problems.append({"file": "", "error": "no_files"})
        self.progress = {"state": "waiting", "started": None, "finished": None}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Process the plan entries that are not done yet, in a background thread."""
        if self.running:
            return
        self._thread = threading.Thread(target=self.run_plan, name=f"job-{self.job_id}", daemon=True)
        self._thread.start()

    def run_plan(self) -> None:
        """Process the plan. Call it without holding self.lock: the threads that process lines take it."""
        todo = [e for e in self.plan if e["state"] != "done"]
        resumed = len(todo) < len(self.plan)
        with self.lock:
            self.progress.update(state="processing", started=_now(), finished=None)
            self.save()
        self.log(("ทำต่อ: เหลือ " if resumed else "เริ่มประมวลผล ") + f"{len(todo)} จาก {len(self.plan)} ไฟล์"
                 + (f" (อ่านจากโฟลเดอร์ {self.source_folder})" if self.source_folder else ""))
        t0 = time.monotonic()
        pool = None
        workers = line_workers(len(todo))
        if workers > 1:
            try:
                pool = LinePool(workers)
            except Exception as ex:  # noqa: BLE001 - e.g. a script without a __main__ guard: do the lines one by one
                self.log(f"ประมวลผลทีละเส้น (เปิดหลายเส้นพร้อมกันไม่ได้: {type(ex).__name__})")
        if pool is not None:
            try:
                with ThreadPoolExecutor(workers) as threads:
                    list(threads.map(lambda e: self._process_entry(e, pool), todo))
            finally:
                pool.close()
        else:
            for e in todo:
                self._process_entry(e)
        self.apply_cross_line()
        with self.lock:
            self.progress.update(state="done", finished=_now())
            if not self.lines and not self.problems:
                self.problems.append({"file": "", "error": "no_files"})
            self.save()
        n_err = sum(e["state"] == "error" for e in self.plan)
        self.log(f"เสร็จ: {len(self.lines)} เส้น ใช้เวลา {time.monotonic() - t0:.0f} วินาที"
                 + (f" · อ่านไม่ได้ {n_err} ไฟล์" if n_err else ""))

    def _step(self, e: dict[str, Any], step: str) -> None:
        e["step"] = step
        e["steps_done"] = e.get("steps_done", 0) + 1

    def _process_entry(self, e: dict[str, Any], pool: LinePool | None = None) -> None:
        primary = Path(e["primary"])
        e.update(state="reading", step="read", steps_done=0, error=None)
        self.log(f"[{e['index'] + 1}/{len(self.plan)}] {e['name']}: อ่านไฟล์")
        try:
            rgs = read_file(primary, range_m=e["range_m"]) if e["range_m"] else read_file(primary)
        except Exception as ex:  # noqa: BLE001 - reported to the user per file
            self._entry_failed(e, f"{type(ex).__name__}: {ex}")
            return
        comps = [_companion(Path(c)) for c in e["companions"] if Path(c).exists()]
        lag = self._gps_lag(primary) if e["family"] == "ids" and self.structures_kml else None
        chain = e.get("chainage")
        if lag and chain:
            chain = [[t - lag[0], k] for t, k in chain]
        ids = []
        for ch, rg in enumerate(rgs):
            if lag:  # the zone's shifted fixes, cropped like the data (keeps the anchors past both ends)
                c = rg.metadata.get("crop")
                gps = crop_metadata({"gps": lag[1]}, c["trace_start"], c["trace_end"], c["n_traces_file"],
                                    rg.dx_m or 0.0)["gps"] if c else lag[1]
                rg.metadata.update(gps=gps, gps_lag_traces=lag[0])
            line_id = f"L{e['index'] + 1}" if len(rgs) == 1 else f"L{e['index'] + 1}-ch{ch + 1}"
            offset = rg.metadata.get("crop", {}).get("trace_start", 0)
            if e["family"] == "ids" and self.ids_ballast_dir:
                self._attach_ids_ballast(primary, rg, offset)
            if chain:
                rg.metadata.update(chainage=chain, sections=", ".join(e.get("sections", [])))
            ln = LineState(line_id=line_id, source_file=primary.name, channel=ch + 1 if len(rgs) > 1 else None,
                           raw=rg, companions=comps, trace_offset=offset, skip_tracks=self.skip_tracks())
            saved = self._pending_lines.get(line_id)
            if saved and saved.get("source_file") == ln.source_file:
                ln.options = parse_options(saved.get("options"))
            e.update(state="processing")
            try:
                ln.process(progress=lambda step: self._step(e, step), pool=pool)
                if saved and saved.get("source_file") == ln.source_file:
                    carry_reviews(ln, [Zone.from_dict(z) for z in saved.get("zones", [])], set(saved.get("auto_zones", {})))
                    ln.sections = saved.get("sections", [])
                    ln.status, ln.status_note = saved.get("status", "pending"), saved.get("status_note", "")
            except Exception as ex:  # noqa: BLE001
                self._entry_failed(e, f"processing failed: {type(ex).__name__}: {ex}")
                return
            e.update(state="saving", step="checkpoint")
            self.write_checkpoint(ln, e)
            with self.lock:
                self.lines = sorted([x for x in self.lines if x.line_id != line_id] + [ln], key=_line_order)
                self._pending_lines.pop(line_id, None)
            ids.append(line_id)
            self.log(line_summary(ln))
        with self.lock:
            e.update(state="done", step="", line_ids=ids)
            self.save()

    def _gps_lag(self, primary: Path) -> tuple[int, list[dict[str, Any]]] | None:
        """(GPS lag in traces, the zone's shifted GPS rows) of the IDS zone holding primary, measured once per zone."""
        key = str(primary.parent)
        if key not in self._lags:
            self.log(f"{primary.parent.name}: วัดค่าเลื่อน GPS จากตำแหน่งสะพาน")
            try:
                self._lags[key] = gps_lag.zone_lag(primary, gps_lag.read_points(self.structures_kml))
            except Exception as ex:  # noqa: BLE001 - the correction is optional; say why it is missing
                self.log(f"{primary.parent.name}: วัดค่าเลื่อน GPS ไม่ได้ ({type(ex).__name__}: {ex})")
                self._lags[key] = None
                return None
            r = self._lags[key]
            dx = read_ids_header(primary).get("dx_m") or 0.0
            self.log(f"{primary.parent.name}: เลื่อนตำแหน่ง GPS กลับ {r[0] * dx:.1f} ม. (วัดจากสะพาน {r[1]} แห่ง)" if r else
                     f"{primary.parent.name}: พบสะพานตรงกันไม่ถึง {gps_lag.MIN_MATCHES} แห่ง จึงไม่เลื่อนตำแหน่ง GPS")
        r = self._lags[key]
        return (r[0], r[2]) if r else None

    def _attach_ids_ballast(self, primary: Path, rg: Radargram, offset: int) -> None:
        """The IDS automatic ballast classes of this channel, per trace range of this line."""
        try:
            if self._ballast_idx is None:
                self._ballast_idx = ids_ballast.index(self.ids_ballast_dir)
            ch = int(rg.metadata.get("channel") or 1)
            parts = zone_parts(primary.parent).get(ch) or []
            counts = [read_ids_header(p)["n_traces"] for p in parts]
            rows, folder = ids_ballast.zone_rows(self._ballast_idx, ch, counts, rg.dx_m or 0.0)
        except Exception as ex:  # noqa: BLE001 - the reference is optional; say why it is missing
            self.log(f"{primary.parent.name} ช่อง {rg.metadata.get('channel')}: อ่าน Ballast CSV ของ IDS ไม่ได้ ({ex})")
            return
        if folder is None:
            self.log(f"{primary.parent.name} ช่อง {ch}: ไม่พบ Ballast CSV ของ IDS ที่ตรงกับเส้นนี้")
            return
        rg.metadata["ids_ballast"] = ids_ballast.crop_rows(rows, offset, offset + rg.n_traces - 1)
        rg.metadata["ids_ballast_folder"] = str(folder)

    def _entry_failed(self, e: dict[str, Any], msg: str) -> None:
        with self.lock:
            e.update(state="error", error=msg)
            self.problems.append({"file": e["name"], "error": msg})
            self.save()
        self.log(f"{e['name']}: ผิดพลาด: {msg}")

    def log(self, text: str) -> None:
        """One line of progress to log.txt (open it with Notepad while the job runs) and to the page."""
        line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {text}"
        with self.lock:  # lines are processed in parallel threads
            self._log_tail.append(line)
            del self._log_tail[:-300]
            with (self.folder / "log.txt").open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def checkpoint_path(self, line_id: str) -> Path:
        return self.folder / "checkpoints" / f"{line_id}.pkl"

    def write_checkpoint(self, ln: LineState, e: dict[str, Any]) -> None:
        """Processed line (all display tracks, automatic zones) so reopening needs no reprocessing."""
        d = self.checkpoint_path(ln.line_id)
        d.parent.mkdir(exist_ok=True)
        res = ln.result
        slim = ProcessingResult(**{**{f.name: getattr(res, f.name) for f in fields(res)}, "energy": None,
                                   "log": list(res.log)})
        rec = {"version": CHECKPOINT_VERSION, "app_version": APP_VERSION, "processing_revision": PROCESSING_REVISION, "source": e["primary"],
               "source_stamp": _stamp(Path(e["primary"])), "range_m": e["range_m"],
               "options": options_dict(ln.options),
               "line": {"line_id": ln.line_id, "source_file": ln.source_file, "channel": ln.channel, "raw": ln.raw,
                        "companions": ln.companions, "options": ln.options, "result": slim,
                        "zones": [z.to_dict() for z in ln.zones], "auto_zones": ln.auto_zones,
                        "artifact_regions": [asdict(r) for r in ln.artifact_regions], "trace_offset": ln.trace_offset}}
        e["source_stamp"] = rec["source_stamp"]  # the report checks the files are still the ones processed
        tmp = d.with_suffix(".tmp")
        with tmp.open("wb") as f:
            pickle.dump(rec, f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(d)

    def read_checkpoint(self, e: dict[str, Any], line_id: str) -> LineState | None:
        """The saved line for the same source dependencies, range and processing revision; else None."""
        p = self.checkpoint_path(line_id)
        if not p.is_file():
            return None
        try:
            with p.open("rb") as f:
                rec = pickle.load(f)  # our own file, written by write_checkpoint
        except Exception:  # noqa: BLE001 - a half-written or old file is simply redone
            return None
        if (rec.get("version") != CHECKPOINT_VERSION or rec.get("processing_revision") != PROCESSING_REVISION
                or rec.get("source") != e["primary"]
                or rec.get("range_m") != e["range_m"] or rec.get("source_stamp") != _stamp(Path(e["primary"]))):
            return None
        d = rec["line"]
        ln = LineState(line_id=d["line_id"], source_file=d["source_file"], channel=d["channel"], raw=d["raw"],
                       companions=d["companions"], options=d["options"], result=d["result"],
                       zones=[Zone.from_dict(z) for z in d["zones"]], auto_zones=d["auto_zones"],
                       artifact_regions=[ArtifactRegion(**a) for a in d["artifact_regions"]],
                       trace_offset=d["trace_offset"], skip_tracks=self.skip_tracks())
        return ln

    def progress_json(self) -> dict[str, Any]:
        total = len(self.plan)
        frac = 0.0
        for e in self.plan:
            if e["state"] in ("done", "error"):
                frac += 1
            elif e["state"] != "waiting":
                frac += min(e.get("steps_done", 0) / STEPS_PER_LINE, 0.95)
        state = self.progress.get("state", "done")
        if state == "processing" and not self.running and any(e["state"] not in ("done", "error") for e in self.plan):
            state = "interrupted"
        return {**self.progress, "state": state, "running": self.running, "total": total,
                "done": sum(e["state"] == "done" for e in self.plan), "fraction": round(frac / total, 3) if total else 1.0,
                "entries": [{k: e.get(k) for k in ("index", "name", "state", "step", "line_ids", "error", "range_m")}
                            for e in self.plan],
                "log": self._log_tail[-60:]}

    # ------------------------------------------------------------------ review
    def review(self, line_id: str, zone_id: str, action: str, changes: dict[str, Any] | None = None,
               note: str | None = None) -> Zone:
        """accept | reject | edit | reset. Returns the zone after the change and logs a label."""
        ln = self.line(line_id)
        z = ln.zone(zone_id)
        before = z.to_dict()
        if action == "accept":
            new = _replace(z, review="accepted")
        elif action == "reject":
            new = _replace(z, review="rejected")
        elif action == "reset":
            if zone_id not in ln.auto_zones:
                raise ValueError("a zone drawn by the reviewer has no automatic version; delete it instead")
            new = Zone.from_dict(ln.auto_zones[zone_id])
        elif action == "edit":
            new = _replace(z, review="edited", **_clean_changes(changes or {}, ln))
        else:
            raise ValueError(f"unknown review action {action!r}")
        if note is not None:
            new = _replace(new, note=str(note))
        ln.zones[ln.zones.index(z)] = new
        self._label(action, ln, zone_id, before, new.to_dict())
        return new

    def screen_review(self, line_id: str, item_id: str, decision: str, note: str = "",
                      item: dict[str, Any] | None = None) -> None:
        """Decision on a screen / audit item of the confirm queue (triage.py). Not a zone; logged as a label."""
        if decision not in triage.DECISIONS:
            raise ValueError(f"unknown decision {decision!r}")
        ln = self.line(line_id)
        key = f"{line_id}/{item_id}"
        before = self.screen_reviews.get(key)
        if decision == "reset":
            self.screen_reviews.pop(key, None)
            after = None
        else:
            after = {"decision": decision, "note": str(note or ""), "time": _now(), "reviewer": self.reviewer,
                     "item": {k: (item or {}).get(k) for k in ("kind", "target", "trace_start", "trace_end",
                                                               "time_top_ns", "time_bottom_ns", "drop_db")}}
            self.screen_reviews[key] = after
        res = ln.result
        rec = {"time": _now(), "app_version": APP_VERSION, "job_id": self.job_id, "reviewer": self.reviewer,
               "action": "screen", "line_id": line_id, "source_file": ln.source_file, "item_id": item_id,
               "before": before, "after": after,
               "processing": {"options": options_dict(ln.options), "velocity_m_per_ns": res.velocity_m_per_ns,
                              "velocity_source": res.velocity_source_code}}
        with self.labels_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.save()

    def add_zone(self, line_id: str, values: dict[str, Any]) -> Zone:
        """Zone drawn by the reviewer (something the detector missed)."""
        ln = self.line(line_id)
        used = {z.zone_id for z in ln.zones}
        k = 1
        while f"M{k}" in used:
            k += 1
        res = ln.result
        base = {"zone_id": f"M{k}", "line_id": line_id, "velocity_m_per_ns": res.velocity_m_per_ns,
                "antenna_separation_m": ln.analysis.metadata.get("antenna_separation_m") or 0.0,
                "velocity_source": res.velocity_source_code, "suspected_type": "unknown", "confidence": "low",
                "review": "edited", "evidence": [{"kind": "present", "code": "manual",
                                                  "text": "วาดเพิ่มโดยผู้ตรวจทาน",
                                                  "params": {"text_en": "drawn by the reviewer"}}]}
        base.update(_clean_changes(values, ln))
        for key in ("trace_start", "trace_end", "time_top_ns", "time_bottom_ns"):
            if key not in base:
                raise ValueError(f"{key} is required")
        if ln.analysis.dx_m is not None:
            base["distance_start_m"] = (base["trace_start"] + ln.trace_offset) * ln.analysis.dx_m
            base["distance_end_m"] = (base["trace_end"] + ln.trace_offset) * ln.analysis.dx_m
        z = Zone.from_dict(base)
        ln.zones.append(z)
        self._label("add", ln, z.zone_id, None, z.to_dict())
        return z

    def delete_zone(self, line_id: str, zone_id: str) -> None:
        ln = self.line(line_id)
        if zone_id in ln.auto_zones:
            raise ValueError("automatic zones are rejected, not deleted, so the decision is kept")
        z = ln.zone(zone_id)
        ln.zones.remove(z)
        cmp.move_zones(cmp.line_state(self.comparison, line_id), {x.zone_id: x.zone_id for x in ln.zones})
        self._label("delete", ln, zone_id, z.to_dict(), None)

    def reprocess(self, line_id: str, options: dict[str, Any]) -> LineState:
        ln = self.line(line_id)
        opt = parse_options(options)
        old, old_auto = list(ln.zones), set(ln.auto_zones)
        previous = ln.options
        ln.options = opt
        try:
            ln.process()
        except Exception:
            ln.options = previous
            raise
        carried, dropped = carry_reviews(ln, old, old_auto)
        cmp.move_zones(cmp.line_state(self.comparison, line_id), {z.zone_id: _same_place(z, ln.zones) for z in old})
        self.apply_cross_line()
        if ln.status == "redo":
            ln.status = "pending"
        e = next((e for e in self.plan if ln.line_id in e["line_ids"]), None)
        if e is not None:
            self.write_checkpoint(ln, e)
        self.log(f"ประมวลผลใหม่ {ln.line_id} ด้วยค่าที่ผู้ใช้ตั้ง {options_dict(opt) or '(อัตโนมัติ)'}")
        self.log(line_summary(ln))
        self._label("reprocess", ln, None, {"reviewed_zones_discarded": dropped},
                    {"options": options_dict(opt), "reviews_carried": carried})
        return ln

    def apply_cross_line(self) -> int:
        """Check unreviewed suspicious zones against the neighbouring lines (detect.crossline).

        Adds one cross-line reason to each and lowers void-like / scattered / unknown zones by one level
        when a neighbour passes over them without showing anything. Repeatable: the reason from an earlier
        run is replaced and the level it changed is put back first. Reviewed zones are left as they are.
        Returns the number of zones whose level changed.
        """
        with self.lock:
            lines = list(self.lines)
        pos = [(ln, ln.positions()) for ln in lines if ln.result is not None]
        origin = next(((p[0][0], p[1][0]) for _, p in pos if p is not None), None)
        tracks = []
        for ln, p in pos:
            a = ln.analysis
            xy = crossline.local_xy(p[0], p[1], *origin) if p is not None else None
            ok = xy is not None and crossline.gps_length_ok(xy, a.n_traces * (a.dx_m or 0) or None,
                                                            crossline.CrossLineParams().max_length_mismatch)
            ln.zones = [_without_cross_line(z) if z.review == "auto" else z for z in ln.zones]
            tracks.append(crossline.LineTrack(
                line_id=ln.line_id, source=str(kml.pass_key(ln)), channel=ln.raw.metadata.get("channel"), xy=xy,
                dx_m=a.dx_m, gps_ok=ok,
                rtk_fixed=crossline.all_rtk_fixed(ln.raw.metadata.get("gps")),
                zones=[z for z in ln.zones if z.review != "rejected" and not ln.excluded(z)],
                excluded=[(sc["trace_start"], sc["trace_end"]) for sc in ln.sections]))
        results = crossline.check_lines(tracks)
        changed = 0
        for ln, _ in pos:
            new = []
            for z in ln.zones:
                r = results.get((ln.line_id, z.zone_id))
                if r is not None and z.review == "auto":
                    ev = {"kind": r.kind, "code": r.code, "text": r.text_th,
                          "params": {"text_en": r.text_en, "base_confidence": z.confidence}}
                    z = _replace(z, evidence=[e.__dict__ for e in z.evidence] + [ev],
                                 confidence=r.new_confidence or z.confidence)
                    changed += r.new_confidence is not None
                    ln.auto_zones[z.zone_id] = z.to_dict()
                new.append(z)
            ln.zones = new
            ln._cache.pop("report_figures", None)
        if changed:
            self.log(f"ตรวจข้ามแนวด้วย GPS: ลดระดับ {changed} โซนที่แนวข้างเคียงผ่านแต่ไม่พบ")
        return changed

    # ------------------------------------------------------------------ line-level review
    def add_section(self, line_id: str, d: dict[str, Any]) -> dict[str, Any]:
        """Do not use the results between two traces (bad data, obstacle, outside the survey area...)."""
        ln = self.line(line_id)
        n = ln.analysis.n_traces
        t0, t1 = sorted(int(min(max(round(float(d[k])), 0), n - 1)) for k in ("trace_start", "trace_end"))
        if t1 - t0 < 1:
            raise ValueError("the section must cover at least two traces")
        used = {s["section_id"] for s in ln.sections}
        k = 1
        while f"S{k}" in used:
            k += 1
        dx = ln.analysis.dx_m
        sec = {"section_id": f"S{k}", "trace_start": t0, "trace_end": t1, "reason": str(d.get("reason", ""))[:300],
               "distance_start_m": round((t0 + ln.trace_offset) * dx, 2) if dx else None,
               "distance_end_m": round((t1 + ln.trace_offset) * dx, 2) if dx else None}
        ln.sections.append(sec)
        self._label("exclude_section", ln, None, None, sec)
        self.log(f"{ln.line_id}: ไม่ใช้ผลช่วง {sec['section_id']} trace {t0}–{t1}" + (f" ({sec['reason']})" if sec["reason"] else ""))
        return sec

    def delete_section(self, line_id: str, section_id: str) -> None:
        ln = self.line(line_id)
        sec = next((s for s in ln.sections if s["section_id"] == section_id), None)
        if sec is None:
            raise KeyError(section_id)
        ln.sections.remove(sec)
        self._label("restore_section", ln, None, sec, None)

    def set_line_status(self, line_id: str, status: str, note: str | None = None) -> None:
        ln = self.line(line_id)
        if status not in LINE_STATUS:
            raise ValueError(f"status must be one of {', '.join(LINE_STATUS)}")
        before = {"status": ln.status, "note": ln.status_note}
        ln.status = status
        if note is not None:
            ln.status_note = str(note)[:500]
        self._label("line_status", ln, None, before, {"status": ln.status, "note": ln.status_note})

    def approve_reviewed_lines(self) -> list[str]:
        """Approve every waiting line whose zones (outside excluded sections) have all been reviewed.

        Lines marked for reprocessing stay as they are. Each approval is recorded like a click on "ผ่าน".
        """
        done = []
        for ln in self.lines:
            if ln.result is not None and ln.status == "pending" and not any(
                    z.review == "auto" for z in ln.zones if not ln.excluded(z)):
                self.set_line_status(ln.line_id, "approved")
                done.append(ln.line_id)
        if done:
            self.log(f"อนุมัติเส้นที่ตรวจโซนครบแล้ว {len(done)} เส้น: {', '.join(done)}")
        return done

    def summary(self) -> dict[str, Any]:
        """Key facts to check before the report: per line, the findings that need action, and warnings."""
        su = self.info.surface_use
        lines, findings, warn = [], [], []
        for ln in self.lines:
            a, res = ln.analysis, ln.result
            used = [z for z in ln.zones if not ln.excluded(z)]
            by_type: dict[str, int] = {}
            for z in used:
                if z.review != "rejected":
                    by_type[z.suspected_type] = by_type.get(z.suspected_type, 0) + 1
            rc = review_counts(used)
            length = a.n_traces * a.dx_m if a.dx_m else None
            lines.append({
                "line_id": ln.line_id, "source_file": ln.source_file, "crop": ln.raw.metadata.get("crop"),
                "length_m": round(length, 2) if length else None, "has_gps": ln.positions() is not None,
                "velocity_m_per_ns": res.velocity_m_per_ns, "velocity_source": res.velocity_source_code,
                "options": options_dict(ln.options), "zones": len(used), "by_type": by_type, "review": rc,
                "excluded_zones": len(ln.zones) - len(used), "sections": ln.sections,
                "status": ln.status, "status_note": ln.status_note})
            for z in used:
                act = suggest_action(z, su)
                if z.review != "rejected" and act in ("E", "1", "2"):
                    zz = ln.with_coords(z)
                    findings.append({"line_id": ln.line_id, "zone_id": z.zone_id, "suspected_type": z.suspected_type,
                                     "confidence": z.confidence, "action": act, "review": z.review,
                                     "distance_start_m": z.distance_start_m, "distance_end_m": z.distance_end_m,
                                     "depth_top_m": round(z.depth_top_m, 2), "depth_bottom_m": round(z.depth_bottom_m, 2),
                                     "coord": list(zz.coord_start) if zz.coord_start else None})
            if rc["auto"]:
                warn.append({"line_id": ln.line_id, "code": "unreviewed", "n": rc["auto"]})
            if res.velocity_source_code == "default":
                warn.append({"line_id": ln.line_id, "code": "default_velocity"})
            if ln.positions() is None:
                warn.append({"line_id": ln.line_id, "code": "no_gps"})
            if ln.status != "approved":
                warn.append({"line_id": ln.line_id, "code": "redo" if ln.status == "redo" else "not_approved"})
        order = {"E": 0, "1": 1, "2": 2}
        findings.sort(key=lambda f: (order[f["action"]], f["line_id"], f["zone_id"]))
        pr = self.progress_json()
        if pr["state"] != "done":
            warn.insert(0, {"line_id": None, "code": "processing_" + pr["state"], "n": pr["total"] - pr["done"]})
        for f in ("project", "site", "survey_date"):
            if not getattr(self.info, f):
                warn.append({"line_id": None, "code": "missing_info", "field": f})
        if self.problems:
            warn.append({"line_id": None, "code": "unreadable_files", "n": len(self.problems)})
        zs = [z for ln in self.lines for z in ln.zones if not ln.excluded(z)]
        return {"info": asdict(self.info), "lang": self.lang, "reviewer": self.reviewer, "lines": lines,
                "findings": findings, "warnings": warn, "ready": not warn,
                "final": not self.draft_reasons(), "draft_reasons": self.draft_reason_texts(),
                "snapshots": self.snapshots(),
                "totals": {"lines": len(self.lines), "approved": sum(ln.status == "approved" for ln in self.lines),
                           "length_m": round(sum(x["length_m"] or 0 for x in lines), 1),
                           "zones": len(zs), "review": review_counts(zs),
                           "sections": sum(len(ln.sections) for ln in self.lines)}}

    def _label(self, action: str, ln: LineState, zone_id: str | None, before: Any, after: Any) -> None:
        res = ln.result
        rec = {
            "time": _now(), "app_version": APP_VERSION, "job_id": self.job_id, "reviewer": self.reviewer,
            "action": action, "line_id": ln.line_id, "source_file": ln.source_file, "zone_id": zone_id,
            "auto": ln.auto_zones.get(zone_id) if zone_id else None, "before": before, "after": after,
            "processing": {"options": options_dict(ln.options), "velocity_m_per_ns": res.velocity_m_per_ns,
                           "velocity_source": res.velocity_source_code},
        }
        with self.labels_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.save()

    # ------------------------------------------------------------------ output
    def survey(self) -> SurveyResult:
        return SurveyResult(info=self.info, lines=[ln.line_result() for ln in self.lines])

    def save(self) -> None:
        (self.folder / "survey.json").write_text(self.survey().to_json(), encoding="utf-8")
        comp = self.comparison_json()
        zones = [z for ln in self.lines for z in ln.zones]
        state = {
            "version": 2, "job_id": self.job_id, "created": self.created, "saved": _now(), "info": asdict(self.info),
            "lang": self.lang, "reviewer": self.reviewer, "source_folder": self.source_folder,
            "ids_ballast_dir": self.ids_ballast_dir, "structures_kml": self.structures_kml,
            "plan": self.plan, "progress": self.progress, "problems": self.problems, "unassigned": self.unassigned,
            "lines": [{"line_id": ln.line_id, "source_file": ln.source_file, "options": options_dict(ln.options),
                       "zones": [z.to_dict() for z in ln.zones], "auto_zones": ln.auto_zones, "sections": ln.sections,
                       "status": ln.status, "status_note": ln.status_note} for ln in self.lines],
            "pending_lines": self._pending_lines,
            "screen_reviews": self.screen_reviews,
            "workspace": self.workspace,
            "comparison": self.comparison,
            # read by the job list and the all-jobs comparison export without reprocessing
            "summary": {"n_lines": len(self.lines), "files": sorted({ln.source_file for ln in self.lines}),
                        "n_planned": len(self.plan), "n_done": sum(e["state"] == "done" for e in self.plan),
                        "review": review_counts(zones), "compare": comp["total"]},
            "compare_lines": [{"line_id": k, **{x: v[x] for x in ("source_file", "summary", "meta_check")}}
                              for k, v in comp["lines"].items()],
            "compare_rows": self.comparison_rows(comp),
        }
        tmp = self.folder / "state.json.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(self.folder / "state.json")

    @classmethod
    def restore(cls, folder: Path) -> "Job":
        """Reopen a job saved by an earlier run.

        Lines come back from their checkpoints; a line without one (the run was cut off, or the job is from
        an older version) is processed again: synchronously for old jobs, by resume() for unfinished ones.
        Then the saved options, zones and reviews are put back.
        """
        st = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        job = cls(job_id=st["job_id"], folder=folder, created=st.get("created", _now()))
        job.info = SurveyInfo(**{k: v for k, v in st.get("info", {}).items() if k in {f.name for f in fields(SurveyInfo)}})
        job.lang, job.reviewer = st.get("lang", "bi"), st.get("reviewer", "")
        job.comparison = cmp.upgrade_state(st.get("comparison") or cmp.new_state())
        job.source_folder = st.get("source_folder", "")
        job.screen_reviews = st.get("screen_reviews", {})
        job.workspace = st.get("workspace", {})
        job.ids_ballast_dir = st.get("ids_ballast_dir", "")
        job.structures_kml = st.get("structures_kml", "")
        if "plan" not in st:  # version 1: no plan or checkpoints yet
            job.load(sorted(p for p in job.upload_dir.iterdir() if p.is_file()))
        else:
            job.plan, job.progress = st["plan"], st.get("progress", {"state": "done"})
            job.problems, job.unassigned = st.get("problems", []), st.get("unassigned", [])
            for e in job.plan:
                if e["state"] != "done":
                    if e["state"] != "error":
                        e.update(state="waiting", step="")
                    continue
                lines = [job.read_checkpoint(e, lid) for lid in e["line_ids"]]
                if all(lines):
                    job.lines.extend(lines)
                else:
                    e.update(state="waiting", step="", line_ids=[])  # checkpoint missing or stale: redo
            job.lines.sort(key=_line_order)
            pending = [e for e in job.plan if e["state"] == "waiting"]
            if pending and job.progress.get("state") == "done":
                job.progress["state"] = "processing"  # shown as "interrupted" until resumed
            if pending:
                job.log(f"เปิดงานอีกครั้ง: เสร็จแล้ว {len(job.plan) - len(pending)} ไฟล์ ค้าง {len(pending)} ไฟล์ (กด 'ทำต่อ')")
        saved = {d["line_id"]: d for d in st.get("lines", [])}
        saved = {**st.get("pending_lines", {}), **saved}
        loaded = {ln.line_id for ln in job.lines}
        job._pending_lines = {lid: d for lid, d in saved.items() if lid not in loaded}
        for ln in job.lines:
            d = saved.get(ln.line_id)
            if not d or d.get("source_file") != ln.source_file:
                continue
            if d.get("options") and d["options"] != options_dict(ln.options):
                ln.options = parse_options(d["options"])
                ln.process()
            ln.zones = [Zone.from_dict(z) for z in d.get("zones", [])]
            ln.auto_zones = d.get("auto_zones", ln.auto_zones)
            ln.sections = d.get("sections", [])
            ln.status, ln.status_note = d.get("status", "pending"), d.get("status_note", "")
        return job

    def _reset_failed(self) -> bool:
        if not any(e["state"] != "done" for e in self.plan) or self.running:
            return False
        for e in self.plan:
            if e["state"] == "error":
                e.update(state="waiting", error=None)
        self.problems = [p for p in self.problems if p.get("error") == "unknown_format"]
        return True

    def resume(self) -> None:
        """Continue an interrupted job (and retry files that failed) in the background."""
        if self._reset_failed():
            self.start()

    def resume_now(self) -> None:
        if self._reset_failed():
            self.run_plan()

    def export(self, name: str) -> Path:
        """Write report.pdf/.docx/.html, zones.csv or survey.json into the job folder."""
        out = self.folder / "exports"
        out.mkdir(exist_ok=True)
        allowed = {"report.pdf", "report.docx", "report.html", "zones.csv", "survey.json",
                   "zones.cnf", "zones.pobj", "zones.lobj", "zones-condor.zip"}
        if name in ("survey.kml", "survey.kmz"):
            return self.export_kml(out / name)
        if name not in allowed:
            raise KeyError(name)
        if name == "zones-condor.zip":
            from gpr_analyzer.report.exports import condor_zip
            return condor_zip(self.survey(), out / name)
        survey = self.survey()
        return write_report(survey, out / name, lang=self.lang,
                            signoff=self.signoff(survey) if name.startswith("report.") else None)

    # ------------------------------------------------------------------ confirmed report
    def draft_reasons(self) -> list[tuple[str, dict[str, Any]]]:
        """Why the report would still be a draft; empty = every result was confirmed by a person."""
        out: list[tuple[str, dict[str, Any]]] = []
        auto = [(ln.line_id, z) for ln in self.lines for z in ln.zones if z.review == "auto" and not ln.excluded(z)]
        if auto:
            out.append(("unreviewed", {"n": len(auto), "lines": ", ".join(dict.fromkeys(lid for lid, _ in auto))}))
        pending = [ln.line_id for ln in self.lines if ln.status == "pending"]
        if pending:
            out.append(("not_approved", {"lines": ", ".join(pending)}))
        redo = [ln.line_id for ln in self.lines if ln.status == "redo"]
        if redo:
            out.append(("redo", {"lines": ", ".join(redo)}))
        left = [e for e in self.plan if e["state"] not in ("done", "error")]
        if left:
            out.append(("processing", {"n": len(left)}))
        failed = [e for e in self.plan if e["state"] == "error"]
        if failed:
            out.append(("failed", {"n": len(failed), "files": ", ".join(e["name"] for e in failed)}))
        def unchanged(e: dict[str, Any]) -> bool:
            try:
                return _stamp(Path(e["primary"])) == e["source_stamp"]
            except OSError:  # folder gone
                return False

        changed = [e["name"] for e in self.plan if e["state"] == "done" and "source_stamp" in e and not unchanged(e)]
        if changed:
            out.append(("inputs_changed", {"files": ", ".join(changed)}))
        if not self.lines:
            out.append(("no_lines", {}))
        if not self.reviewer.strip():
            out.append(("no_reviewer", {}))
        return out

    def draft_reason_texts(self) -> list[str]:
        tr = Translator("th")
        return [tr.t("draft_" + c, **p) for c, p in self.draft_reasons()]

    def input_files(self) -> list[dict[str, Any]]:
        """Name, size and SHA-256 of every data file the processed lines were read from."""
        cache = self._hash_cache
        out = []
        for e in self.plan:
            if e["state"] != "done":
                continue
            prim = Path(e["primary"])
            deps = [prim.parent / d["name"] for d in _stamp(prim)] if prim.parent.is_dir() else [prim]
            for p in dict.fromkeys([prim, *deps, *(Path(c) for c in e.get("companions", []))]):
                try:
                    st = p.stat()
                except OSError:
                    out.append({"name": p.name, "size": 0, "sha256": "file not found"})
                    continue
                key = (str(p), st.st_size, st.st_mtime_ns)
                if key not in cache:
                    h = hashlib.sha256()
                    with p.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            h.update(chunk)
                    cache[key] = h.hexdigest()
                out.append({"name": p.name, "size": st.st_size, "sha256": cache[key]})
        return out

    def tracks(self, max_points: int = 500) -> dict[str, list[tuple[float, float]]]:
        """(lon, lat) along each line with GPS, thinned to at most max_points (ends kept)."""
        out = {}
        for ln in self.lines:
            pos = ln.positions()
            if pos is None:
                continue
            lat, lon = pos
            idx = np.unique(np.linspace(0, len(lat) - 1, min(len(lat), max_points)).round().astype(int))
            out[ln.line_id] = [(float(lon[i]), float(lat[i])) for i in idx]
        return out

    @property
    def snapshot_dir(self) -> Path:
        return self.folder / "snapshots"

    def snapshots(self) -> list[dict[str, Any]]:
        p = self.snapshot_dir / "index.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else []

    def add_snapshot(self, data: bytes, caption: str = "", source: str = "other") -> dict[str, Any]:
        """A PNG captured in the app (e.g. the 3D view) to print in the report."""
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("snapshot must be a PNG image")
        if len(data) > 15 * 1024 * 1024:
            raise ValueError("snapshot is larger than 15 MB")
        items = self.snapshots()
        k = 1
        while any(x["snapshot_id"] == f"P{k}" for x in items):
            k += 1
        self.snapshot_dir.mkdir(exist_ok=True)
        rec = {"snapshot_id": f"P{k}", "file": f"P{k}.png", "caption": str(caption)[:300],
               "source": source if source in ("3d", "map", "other") else "other",
               "created": datetime.now().astimezone().isoformat(timespec="seconds")}
        (self.snapshot_dir / rec["file"]).write_bytes(data)
        items.append(rec)
        (self.snapshot_dir / "index.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        return rec

    def snapshot_path(self, snapshot_id: str) -> Path:
        rec = next((x for x in self.snapshots() if x["snapshot_id"] == snapshot_id), None)
        if rec is None:
            raise KeyError(snapshot_id)
        return self.snapshot_dir / rec["file"]

    def delete_snapshot(self, snapshot_id: str) -> None:
        path = self.snapshot_path(snapshot_id)
        items = [x for x in self.snapshots() if x["snapshot_id"] != snapshot_id]
        (self.snapshot_dir / "index.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        path.unlink(missing_ok=True)

    def signoff(self, survey: SurveyResult | None = None) -> Signoff:
        """Review record for the report: decisions, input file hashes, overview map and snapshots."""
        from gpr_analyzer.report.figures import render_overview_map

        survey = survey or self.survey()
        su = self.info.surface_use
        tracks = {ln.line_id: ln.positions() for ln in self.lines if ln.positions() is not None}
        zones = [(z, suggest_action(z, su)) for z in survey.zones if z.review != "rejected" and not z.is_artifact]
        return Signoff(
            draft_reasons=self.draft_reasons(), reviewer=self.reviewer,
            generated_at=datetime.now().astimezone().isoformat(timespec="seconds"), app_version=APP_VERSION,
            lines=[{"line_id": ln.line_id, "status": ln.status, "status_note": ln.status_note, "sections": ln.sections,
                    "n_manual": sum(1 for z in ln.zones if z.zone_id not in ln.auto_zones and not ln.excluded(z))}
                   for ln in self.lines],
            inputs=self.input_files(), map_png=render_overview_map(tracks, zones),
            snapshots=[{**x, "png": (self.snapshot_dir / x["file"]).read_bytes()} for x in self.snapshots()
                       if (self.snapshot_dir / x["file"]).is_file()])

    def report_package(self) -> Path:
        """ZIP with the PDF/Word report, zones.csv, zones.kmz, survey.json, labels.jsonl and manifest.json."""
        from gpr_analyzer.report.package import write_package

        out = self.folder / "exports"
        out.mkdir(exist_ok=True)
        survey = self.survey()
        so = self.signoff(survey)
        extra = {"labels.jsonl": self.labels_path.read_bytes()} if self.labels_path.exists() else {}
        name = "report-package.zip" if not so.draft_reasons else "report-package-DRAFT.zip"
        path, _ = write_package(survey, out / name, lang=self.lang, signoff=so, tracks=self.tracks(), extra=extra)
        return path

    def export_kml(self, path: Path) -> Path:
        """Google Earth file in ViewPoint's layout: tracks, field markers (.mrk) and our zones (kml.py)."""
        profiles, shots = kml.job_profiles(self.lines)
        text = kml.build_kml(profiles)
        if path.suffix == ".kml":
            path.write_bytes(text.encode("utf-8"))
        else:
            images = {img: kml.snapshot_jpg(*args) for img, args in shots.items()}
            stem = safe_name(self.info.project or self.job_id)
            path.write_bytes(kml.build_kmz(f"{stem}.kml", text, images, kml.logo_png()))
        return path

    def import_ref_kml(self, data: bytes, replace: bool = True) -> dict[str, Any]:
        """ViewPoint KML/KMZ markers as reference picks (the "answer key"), on every line of the same profile.

        A marker goes to the trace nearest its position on our GPS track and to its target depth.
        Picks from an earlier KML import are replaced. The profiles are kept for the map.
        """
        profiles = kml.parse(data)
        by_name = {p.name: p for p in profiles}
        added, unmatched = 0, []
        for ln in self.lines:
            p = by_name.get(kml.profile_name(ln.source_file))
            ls = cmp.line_state(self.comparison, ln.line_id)
            if replace:
                cmp.drop_picks(ls, [q for q in ls["picks"] if q["note"].startswith(kml.KML_NOTE)])
            if p is None:
                continue
            pos = ln.positions()
            for m in p.marks:
                if pos is None or m.depth_m is None:
                    unmatched.append(f"{ln.line_id} {m.name}")
                    continue
                c = kml.mark_trace(m, pos, ln.raw.metadata.get("markers"))
                pick = cmp.clean_pick({"source": "viewpoint", "x_start": c, "x_unit": "trace", "top": m.depth_m,
                                       "y_unit": "m", "label": m.name, "ref_type": m.information or m.type_name,
                                       "note": f"{kml.KML_NOTE} {m.type_name} {m.standard}:{m.index}".strip()},
                                      cmp.next_ref_id(ls["picks"]))
                ls["picks"].append(pick)
                added += 1
        self.comparison["kml"] = [{"name": p.name, "track": p.track, "marks": [
            {"name": m.name, "lat": m.lat, "lon": m.lon, "depth_m": m.depth_m, "type": m.type_name,
             "information": m.information, "colour": kml.mark_colour(m)} for m in p.marks]} for p in profiles]
        self.save()
        lines_hit = {kml.profile_name(ln.source_file) for ln in self.lines}
        return {"added": added, "profiles": len(profiles), "marks": sum(len(p.marks) for p in profiles),
                "profiles_not_in_job": sorted(set(by_name) - lines_hit), "unmatched": unmatched}

    def export_line(self, line_id: str, fmt: str) -> Path:
        """Processed (analysis-track) data of one line as SEG-Y or CSV."""
        ln = self.line(line_id)
        out = self.folder / "exports"
        out.mkdir(exist_ok=True)
        a = ln.analysis.copy_with(velocity_m_per_ns=ln.result.velocity_m_per_ns)
        if fmt == "sgy":
            from gpr_analyzer.io import write_segy
            path = out / f"{line_id}_processed.sgy"
            write_segy(a, path)
        elif fmt == "csv":
            path = out / f"{line_id}_processed.csv"
            x = a.distance_axis() + ln.offset_m
            head = "time_ns\\" + ("distance_m" if a.dx_m is not None else "trace")
            with path.open("w", encoding="utf-8") as f:
                f.write(head + "," + ",".join(f"{v:g}" for v in x) + "\n")
                for t, row in zip(a.time_axis(), a.data):
                    f.write(f"{t:.4f}," + ",".join(f"{v:.6g}" for v in row) + "\n")
        else:
            raise KeyError(fmt)
        return path

    def to_json(self) -> dict[str, Any]:
        zones = [z for ln in self.lines for z in ln.zones]
        return {
            "job_id": self.job_id, "created": self.created, "info": asdict(self.info), "lang": self.lang,
            "source_folder": self.source_folder, "progress": self.progress_json(),
            "reviewer": self.reviewer, "problems": self.problems, "unassigned": self.unassigned,
            "workspace": self.workspace,
            "review": review_counts(zones),
            "draft": bool(self.draft_reasons()), "draft_reasons": self.draft_reason_texts(),
            "snapshots": self.snapshots(),
            "lines": [ln.to_json(self.info.surface_use) for ln in self.lines],
            "comparison": {**self.comparison_json(), "tolerance": self.comparison["tolerance"],
                           "features": self.comparison["features"]},
            "choices": {"suspected_type": ZONE_TYPES, "confidence": [c for c in CONFIDENCE_LEVELS if c != "confirmed"],
                        "action": ACTION_LEVELS, "surface_use": SURFACE_USES, "ref_source": cmp.SOURCES,
                        "ref_verdict": cmp.REF_VERDICTS, "zone_verdict": cmp.ZONE_VERDICTS,
                        "meta_fields": cmp.META_FIELDS, "feature_rating": cmp.FEATURE_RATINGS},
        }

    # ------------------------------------------------------------------ comparison with reference software
    def geom(self, ln: LineState) -> cmp.LineGeom:
        a = ln.analysis
        return cmp.LineGeom(n_traces=a.n_traces, dx_m=a.dx_m, time_window_ns=a.n_samples * a.dt_ns,
                            velocity_m_per_ns=ln.result.velocity_m_per_ns, offset_traces=ln.trace_offset,
                            antenna_separation_m=a.metadata.get("antenna_separation_m") or 0.0)

    def comparison_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for ln in self.lines:
            ls = cmp.line_state(self.comparison, ln.line_id)
            zs, geom = [z.to_dict() for z in ln.zones], self.geom(ln)
            key = json.dumps([ls, zs, asdict(geom), self.comparison["tolerance"]], sort_keys=True, default=str)
            cached = ln._cache.get("comparison")
            if cached is None or cached[0] != key:
                cached = (key, cmp.compare_line(ls, zs, geom, self.comparison["tolerance"]))
                ln._cache["comparison"] = cached
            res = cached[1]
            out[ln.line_id] = {"source_file": ln.source_file, "picks": ls["picks"], "images": ls["images"],
                               "meta": ls["meta"], **res}
        total = cmp.add_summaries([v["summary"] for v in out.values() if v["picks"]]) if out else None
        return {"lines": out, "total": total}

    def comparison_rows(self, comp: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        comp = comp or self.comparison_json()
        return [{"job_id": self.job_id, "project": self.info.project, "line_id": k, "source_file": v["source_file"], **r}
                for k, v in comp["lines"].items() for r in v["rows"] if v["picks"] or r["verdict_by_user"]]

    def _ref_line(self, line_id: str) -> tuple[LineState, dict[str, Any]]:
        ln = self.line(line_id)
        return ln, cmp.line_state(self.comparison, line_id)

    def add_ref_pick(self, line_id: str, d: dict[str, Any]) -> dict[str, Any]:
        ln, ls = self._ref_line(line_id)
        p = cmp.clean_pick(d, cmp.next_ref_id(ls["picks"]))
        ls["picks"].append(p)
        self._label("reference_pick", ln, None, None, p)
        return p

    def update_ref_pick(self, line_id: str, ref_id: str, d: dict[str, Any]) -> dict[str, Any]:
        ln, ls = self._ref_line(line_id)
        i = next((i for i, p in enumerate(ls["picks"]) if p["ref_id"] == ref_id), None)
        if i is None:
            raise KeyError(ref_id)
        new = cmp.clean_pick({**ls["picks"][i], **d}, ref_id)
        before, ls["picks"][i] = ls["picks"][i], new
        self._label("reference_pick_edit", ln, None, before, new)
        return new

    def delete_ref_pick(self, line_id: str, ref_id: str) -> None:
        ln, ls = self._ref_line(line_id)
        p = next((p for p in ls["picks"] if p["ref_id"] == ref_id), None)
        if p is None:
            raise KeyError(ref_id)
        cmp.drop_picks(ls, [p])
        self._label("reference_pick_delete", ln, None, p, None)

    def import_ref_csv(self, line_id: str, data: bytes, source: str, replace: bool = False) -> dict[str, Any]:
        ln, ls = self._ref_line(line_id)
        raw, warnings = cmp.parse_picks_csv(data, source)
        if replace:
            cmp.drop_picks(ls, [p for p in ls["picks"] if p["source"] == source])
        added = []
        for d in raw:
            p = cmp.clean_pick(d, cmp.next_ref_id(ls["picks"]))
            ls["picks"].append(p)
            added.append(p)
        self._label("reference_import", ln, None, None, {"source": source, "picks": added})
        return {"added": len(added), "warnings": warnings}

    def set_ref_meta(self, line_id: str, source: str, d: dict[str, Any]) -> None:
        if source not in cmp.SOURCES:
            raise ValueError("unknown reference source")
        _, ls = self._ref_line(line_id)
        ls["meta"][source] = cmp.clean_meta(d)
        self.save()

    def set_verdict(self, line_id: str, key: str, verdict: str | None, note: str | None = None) -> None:
        ln, ls = self._ref_line(line_id)
        kind, _, ident = key.partition(":")
        allowed = cmp.REF_VERDICTS if kind == "ref" else cmp.ZONE_VERDICTS if kind == "zone" else None
        if allowed is None or not ident:
            raise ValueError("verdict key must be ref:<id> or zone:<id>")
        if verdict not in (None, "", *allowed):
            raise ValueError(f"verdict must be one of {', '.join(allowed)}")
        cur = ls["verdicts"].get(key, {})
        new = {"verdict": verdict or None, "note": cur.get("note", "") if note is None else str(note)[:500]}
        if new["verdict"] is None and not new["note"]:
            ls["verdicts"].pop(key, None)
        else:
            ls["verdicts"][key] = new
        self._label("compare_verdict", ln, ident if kind == "zone" else None, {"key": key, **cur}, {"key": key, **new})

    def add_ref_image(self, line_id: str, source: str, name: str, data: bytes) -> dict[str, Any]:
        if source not in cmp.SOURCES:
            raise ValueError("unknown reference source")
        ext = Path(name).suffix.lower()
        if ext not in IMAGE_TYPES:
            raise ValueError("reference images must be PNG, JPG, GIF, BMP or WEBP")
        _, ls = self._ref_line(line_id)
        d = self.ref_dir / line_id
        d.mkdir(parents=True, exist_ok=True)
        fname = f"{uuid.uuid4().hex[:8]}_{safe_name(name)}"
        (d / fname).write_bytes(data)
        img = {"file": fname, "name": safe_name(name), "source": source}
        ls["images"].append(img)
        self.save()
        return img

    def ref_image_path(self, line_id: str, fname: str) -> Path:
        _, ls = self._ref_line(line_id)
        if not any(i["file"] == fname for i in ls["images"]):
            raise KeyError(fname)
        return self.ref_dir / line_id / fname

    def delete_ref_image(self, line_id: str, fname: str) -> None:
        p = self.ref_image_path(line_id, fname)
        _, ls = self._ref_line(line_id)
        ls["images"] = [i for i in ls["images"] if i["file"] != fname]
        p.unlink(missing_ok=True)
        self.save()

    def set_compare_settings(self, d: dict[str, Any]) -> None:
        if "tolerance" in d:
            tol = dict(self.comparison["tolerance"])
            for k in cmp.DEFAULT_TOLERANCE:
                v = d["tolerance"].get(k)
                if v not in (None, ""):
                    if float(v) <= 0:
                        raise ValueError(f"tolerance {k} must be positive")
                    tol[k] = float(v)
            self.comparison["tolerance"] = tol
        if "features" in d:
            feats = []
            for f in d["features"][:100]:
                if not str(f.get("feature", "")).strip():
                    continue
                if f.get("rating") not in cmp.FEATURE_RATINGS or f.get("source") not in cmp.SOURCES:
                    raise ValueError("feature rows need a known rating and source")
                feats.append({"feature": str(f["feature"])[:120], "source": f["source"], "rating": f["rating"],
                              "note": str(f.get("note", ""))[:500]})
            self.comparison["features"] = feats
        self.save()

    def export_comparison(self, name: str) -> Path:
        out = self.folder / "exports"
        out.mkdir(exist_ok=True)
        path = out / name
        if name == "comparison.csv":
            text = cmp.rows_to_csv(self.comparison_rows(), cmp.COMPARE_COLUMNS)
        elif name == "comparison_lines.csv":
            text = cmp.rows_to_csv(line_summary_rows(self.job_id, self.info.project, self.comparison_json()),
                                   LINE_SUMMARY_COLUMNS)
        elif name == "features.csv":
            text = cmp.rows_to_csv([{"job_id": self.job_id, **f} for f in self.comparison["features"]],
                                   ("job_id", "feature", "source", "rating", "note"))
        else:
            raise KeyError(name)
        path.write_text(text, encoding="utf-8", newline="")  # text already has \r\n line ends
        return path

    def skip_tracks(self) -> tuple[str, ...]:
        """Optional views the workspace does not want made during processing (see set_workspace)."""
        panels = self.workspace.get("panels", {})
        return tuple(v for v in OPTIONAL_VIEWS if panels.get(v, "now") != "now")

    def set_workspace(self, d: dict[str, Any]) -> None:
        """Layout and panel choices of the review workspace. Panels: "now" = made while processing and open,
        "open" = made when first opened, "off" = not offered. Only the optional views change processing."""
        if not isinstance(d, dict):
            raise ValueError("workspace must be an object")
        panels = d.get("panels", {})
        if not isinstance(panels, dict) or any(v not in WORKSPACE_STATES for v in panels.values()):
            raise ValueError(f"panel states must be one of {WORKSPACE_STATES}")
        self.workspace = {"layout": str(d.get("layout", ""))[:40], "panels": {str(k)[:40]: v for k, v in panels.items()},
                          "open": [str(x)[:40] for x in d.get("open", [])][:40] if isinstance(d.get("open"), list) else []}
        skip = self.skip_tracks()
        for ln in self.lines:
            ln.skip_tracks = skip
        self.save()

    def set_info(self, d: dict[str, Any]) -> None:
        known = {f.name for f in fields(SurveyInfo)}
        cur = asdict(self.info)
        cur.update({k: v for k, v in d.items() if k in known})
        if cur.get("frequency_mhz") in ("", None):
            cur["frequency_mhz"] = None
        else:
            cur["frequency_mhz"] = float(cur["frequency_mhz"])
        self.info = SurveyInfo(**cur)
        if d.get("lang") in ("th", "en", "bi"):
            self.lang = d["lang"]
        if "reviewer" in d:
            self.reviewer = str(d["reviewer"])[:80]
        self.save()


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".bmp": "image/bmp", ".webp": "image/webp"}
LINE_SUMMARY_COLUMNS = ("job_id", "project", "line_id", "source_file", "n_ref", "n_ours", "match", "partial", "missed",
                        "extra", "extra_real", "extra_false", "unsure", "recall", "precision", "mean_abs_dx_m",
                        "mean_abs_ddepth_m", "meta_checked", "meta_mismatch")


def line_summary_rows(job_id: str, project: str, comp: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per line: the counts, plus how many reference line facts disagree with ours."""
    rows = []
    for k, v in comp["lines"].items():
        if not v["picks"] and not v["meta_check"]:
            continue
        rows.append({"job_id": job_id, "project": project, "line_id": k, "source_file": v["source_file"], **v["summary"],
                     "meta_checked": len(v["meta_check"]), "meta_mismatch": sum(m["ok"] is False for m in v["meta_check"])})
    return rows


LINE_STATUS = ("pending", "approved", "redo")
CHECKPOINT_VERSION = 1
PROCESSING_REVISION = 3  # 3: surface-change artifacts + layers track; independent of UI or package releases


def _iou(a: Zone, b: Zone) -> float:
    """Overlap of two zone boxes in (trace, time), 0..1."""
    w = min(a.trace_end, b.trace_end) - max(a.trace_start, b.trace_start) + 1
    h = min(a.time_bottom_ns, b.time_bottom_ns) - max(a.time_top_ns, b.time_top_ns)
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    area = lambda z: (z.trace_end - z.trace_start + 1) * max(z.time_bottom_ns - z.time_top_ns, 1e-9)  # noqa: E731
    return inter / (area(a) + area(b) - inter)


def _same_place(z: Zone, zones: list[Zone], min_iou: float = 0.5) -> str | None:
    """Id of the zone covering most of z's box, or None when none covers enough of it (as carry_reviews)."""
    best = max(zones, key=lambda x: _iou(z, x), default=None)
    return best.zone_id if best is not None and _iou(z, best) >= min_iou else None


def carry_reviews(ln: LineState, old: list[Zone], old_auto: set[str], min_iou: float = 0.5
                  ) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """After reprocessing, keep the reviewer's work: zones they drew stay, and a decision on an old automatic zone
    moves to the new zone that covers the same place (box overlap >= min_iou). Returns (carried, dropped)."""
    carried, dropped, taken = [], [], set()
    for oz in old:
        if oz.zone_id not in old_auto:  # drawn by the reviewer
            ln.zones.append(_replace(oz, velocity_m_per_ns=ln.result.velocity_m_per_ns,
                                     velocity_source=ln.result.velocity_source_code,
                                     antenna_separation_m=ln.analysis.metadata.get("antenna_separation_m") or 0.0))
            carried.append({"from": oz.zone_id, "to": oz.zone_id})
            continue
        if oz.review == "auto":
            continue
        cands = [(i, _iou(oz, nz)) for i, nz in enumerate(ln.zones) if nz.zone_id in ln.auto_zones and i not in taken]
        best = max(cands, key=lambda c: c[1], default=(None, 0.0))
        if best[0] is None or best[1] < min_iou:
            dropped.append(oz.to_dict())
            continue
        i = best[0]
        nz = ln.zones[i]
        keep = {"review": oz.review, "note": oz.note, "ground_truth": oz.ground_truth}
        if oz.ground_truth:
            keep["confidence"] = oz.confidence
        if oz.review == "edited":
            keep.update({k: getattr(oz, k) for k in ("trace_start", "trace_end", "time_top_ns", "time_bottom_ns",
                                                      "distance_start_m", "distance_end_m", "suspected_type",
                                                      "confidence", "action")})
        ln.zones[i] = _replace(nz, **keep)
        taken.add(i)
        carried.append({"from": oz.zone_id, "to": nz.zone_id})
    return carried, dropped
STEPS_PER_LINE = 15  # run_pipeline steps + detection, for the progress bar


def _stamp(p: Path) -> list[dict[str, Any]]:
    """Data/header plus channel-specific and shared navigation dependencies, with their names."""
    out = []
    if is_ids_dt(p):  # an IDS line is every LIccpppp.dt part plus the GPS files of its folder
        for q in sorted(p.parent.iterdir()):
            if is_ids_dt(q) or (q.suffix.lower() == ".gps" and q.stem.upper().startswith("LI")):
                st = q.stat()
                out.append({"name": q.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
        return out
    stems = {p.stem.lower()}
    if p.stem.endswith(("_0", "_1")):
        stems.add(p.stem[:-2].lower())
    for q in sorted(p.parent.iterdir()):
        if q.stem.lower() in stems and q.suffix.lower() in (
                ".iprh", ".iprb", ".rad", ".rd3", ".rd7", ".hd", ".dt1", ".dzt", ".sgy", ".segy", ".cor", ".mrk", ".time"):
            st = q.stat()
            out.append({"name": q.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    return out


def _line_order(ln: LineState) -> tuple[int, str]:
    head = ln.line_id[1:].split("-")[0]
    return (int(head) if head.isdigit() else 10**9, ln.line_id)


STEP_TH = {"read": "อ่านไฟล์", "center_frequency": "หาความถี่", "dewow": "Dewow", "time_zero": "Time-zero",
           "bandpass": "Bandpass", "background_removal": "ลบพื้นหลัง", "gain": "Gain", "velocity": "หาความเร็วคลื่น",
           "migration": "Migration", "envelope": "Envelope", "agc": "AGC", "viewpoint_display": "ภาพแบบ ViewPoint",
           "display_qc": "ตรวจ trace (แสดงผล)", "display_bandpass": "Bandpass อัตโนมัติ (แสดงผล)",
           "display_background": "ลบพื้นหลังอัตโนมัติ (แสดงผล)", "display_gain": "Gain อัตโนมัติ (แสดงผล)",
           "display_contrast": "Contrast อัตโนมัติ (แสดงผล)", "detect": "ค้นหาโซนผิดปกติ", "checkpoint": "บันทึก checkpoint"}
TYPE_TH = {"void_like": "คล้ายโพรง", "pipe_point": "ท่อ/วัตถุจุด", "layer": "ชั้นดิน", "scattered": "สะท้อนกระจัดกระจาย",
           "artifact": "artifact", "unknown": "ไม่ระบุ"}
CONF_TH = {"high": "สูง", "medium": "กลาง", "low": "ต่ำ", "confirmed": "ยืนยัน"}


def line_summary(ln: LineState) -> str:
    """What one processed line gave, for log.txt: size, velocity, zone counts and the suspicious ones."""
    a, res = ln.analysis, ln.result
    length = f"{a.n_traces * a.dx_m:.1f} m" if a.dx_m else "ไม่ทราบระยะ"
    rng = f" ช่วง {ln.offset_m:.1f}–{ln.offset_m + a.n_traces * (a.dx_m or 0):.1f} m" if ln.trace_offset else ""
    rng += ln.km_text()
    counts: dict[str, int] = {}
    for z in ln.zones:
        counts[z.suspected_type] = counts.get(z.suspected_type, 0) + 1
    txt = (f"{ln.line_id} {ln.source_file}{rng}: {a.n_traces} trace, {length}, v {res.velocity_m_per_ns:.3f} m/ns "
           f"({res.velocity_source_code}) → {len(ln.zones)} โซน"
           + (": " + ", ".join(f"{TYPE_TH.get(k, k)} {v}" for k, v in sorted(counts.items())) if counts else ""))
    for z in ln.zones:
        if z.suspected_type == "void_like" and z.confidence in ("high", "medium"):
            where = (f"{z.distance_start_m:.1f}–{z.distance_end_m:.1f} m" if z.distance_start_m is not None
                     else f"trace {z.trace_start}–{z.trace_end}")
            if ln.km(z.trace_start) is not None:
                where += f" (กม. {fmt_km(ln.km(z.trace_start))})"
            txt += (f"\n    ⚠ น่าสงสัย {z.zone_id}: {TYPE_TH[z.suspected_type]} เชื่อมั่น{CONF_TH[z.confidence]} ที่ {where}"
                    f" ลึก {z.depth_top_m:.2f}–{z.depth_bottom_m:.2f} m")
    return txt


def _companion(p: Path) -> dict[str, Any]:
    return {"name": p.name, "size": p.stat().st_size, "text": preview_text(p)}


def _without_cross_line(z: Zone) -> Zone:
    """The zone as detect proposed it: an earlier cross-line reason removed, its level put back."""
    old = [e for e in z.evidence if e.code.startswith("cross_line")]
    if not old:
        return z
    base = old[0].params.get("base_confidence", z.confidence)
    return _replace(z, evidence=[e.__dict__ for e in z.evidence if not e.code.startswith("cross_line")],
                    confidence=base)


def _replace(z: Zone, **changes: Any) -> Zone:
    d = z.to_dict()
    d.update(changes)
    return Zone.from_dict(d)


def _clean_changes(changes: dict[str, Any], ln: LineState) -> dict[str, Any]:
    a = ln.analysis
    out: dict[str, Any] = {}
    for k, v in changes.items():
        if k not in EDITABLE:
            continue
        if k in ("trace_start", "trace_end"):
            out[k] = int(min(max(int(round(float(v))), 0), a.n_traces - 1))
        elif k in ("time_top_ns", "time_bottom_ns"):
            out[k] = float(min(max(float(v), 0.0), a.n_samples * a.dt_ns))
        elif k == "action":
            out[k] = None if v in ("", None, "auto") else str(v)
        elif k == "confidence" and v == "confirmed":
            raise ValueError("'confirmed' needs a dig/drill result; keep high/medium/low until then")
        else:
            out[k] = str(v)
    for lo, hi in (("trace_start", "trace_end"), ("time_top_ns", "time_bottom_ns")):
        if lo in out and hi in out and out[hi] < out[lo]:
            out[lo], out[hi] = out[hi], out[lo]
    if a.dx_m is not None:
        if "trace_start" in out:
            out["distance_start_m"] = (out["trace_start"] + ln.trace_offset) * a.dx_m
        if "trace_end" in out:
            out["distance_end_m"] = (out["trace_end"] + ln.trace_offset) * a.dx_m
    return out


class JobStore:
    """Jobs in memory; files, survey.json and labels.jsonl on disk under `root`."""

    def __init__(self, root: Path, max_cached_jobs: int = 3) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs: WeakValueDictionary[str, Job] = WeakValueDictionary()
        self._recent: OrderedDict[str, Job] = OrderedDict()
        self._max_cached_jobs = max(1, max_cached_jobs)
        self._lock = threading.RLock()

    def _remember(self, job: Job) -> Job:
        self.jobs[job.job_id] = job
        self._recent[job.job_id] = job
        self._recent.move_to_end(job.job_id)
        while len(self._recent) > self._max_cached_jobs:
            self._recent.popitem(last=False)
        # Active requests and worker threads keep their own strong reference. The weak index
        # reuses that exact object even after LRU eviction, so concurrent edits cannot fork it.
        return job

    def new(self) -> Job:
        jid = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        job = Job(job_id=jid, folder=self.root / jid)
        job.upload_dir.mkdir(parents=True)
        with self._lock:
            return self._remember(job)

    def get(self, job_id: str) -> Job:
        with self._lock:
            cached = self.jobs.get(job_id)
            if cached is not None:
                return self._remember(cached)
            folder = self.root / job_id
            if "/" in job_id or "\\" in job_id or job_id.startswith(".") or not (folder / "state.json").is_file():
                raise KeyError(job_id)
            return self._remember(Job.restore(folder))

    def states(self) -> list[dict[str, Any]]:
        """Saved state of every job in the work folder, newest first (read from disk, nothing reprocessed)."""
        out = []
        for f in sorted(self.root.glob("*/state.json"), reverse=True):
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def summaries(self) -> list[dict[str, Any]]:
        def state(s: dict[str, Any]) -> str:
            j = self.jobs.get(s["job_id"])
            if j is not None:
                return j.progress_json()["state"]
            st = s.get("progress", {}).get("state", "done")
            return "interrupted" if st in ("processing", "waiting") else st
        return [{"job_id": s["job_id"], "created": s.get("created"), "saved": s.get("saved"), "state": state(s),
                 "project": s.get("info", {}).get("project", ""), "site": s.get("info", {}).get("site", ""),
                 **s.get("summary", {})} for s in self.states()]

    def export_all(self, name: str) -> str:
        """Comparison of every saved job in one sheet, for many real lines tested over several sessions."""
        states = self.states()
        if name == "comparison_all.csv":
            return cmp.rows_to_csv([r for s in states for r in s.get("compare_rows", [])], cmp.COMPARE_COLUMNS)
        if name == "comparison_lines_all.csv":
            rows = [{"job_id": s["job_id"], "project": s.get("info", {}).get("project", ""), **ln, **ln["summary"],
                     "meta_checked": len(ln["meta_check"]), "meta_mismatch": sum(m["ok"] is False for m in ln["meta_check"])}
                    for s in states for ln in s.get("compare_lines", []) if ln["summary"]["n_ref"] or ln["meta_check"]]
            return cmp.rows_to_csv(rows, LINE_SUMMARY_COLUMNS)
        if name == "features_all.csv":
            rows = [{"job_id": s["job_id"], **f} for s in states for f in s.get("comparison", {}).get("features", [])
                    if f.get("rating") != "untested" or f.get("note")]
            return cmp.rows_to_csv(rows, ("job_id", "feature", "source", "rating", "note"))
        raise KeyError(name)
