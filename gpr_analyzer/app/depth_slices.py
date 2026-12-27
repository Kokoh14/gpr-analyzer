"""Depth slices per line: one value per trace for each time window, windows may overlap (issue #43).

This is the "resample" step before gridding. Windows are set in two-way time from each line's time zero,
because the time grid is what was measured; depth in metres is shown beside it from each line's own
velocity and antenna separation (core.depth_from_time), so lines with different velocities share the same
time windows but not exactly the same depths.

Window k (k = 0..n-1) is [start + k*step, start + k*step + thickness) ns with step = thickness*(1 - overlap);
the last window also takes a sample lying exactly on its bottom. A sample i belongs to a window when its time
(i - zero) * dt falls inside. Values per trace and window:

* mean_abs: mean |a| of the analysis track
* rms: sqrt(mean a^2) of the analysis track
* max: max |a| of the analysis track
* envelope: mean Hilbert envelope (envelope track)

A window that runs past the end of a line's record is NaN for that line, not a value from fewer samples.
"""
from __future__ import annotations

import csv
import io
import math
from typing import Any

import numpy as np

from gpr_analyzer.app import stage as stages
from gpr_analyzer.core import depth_from_time

METHODS = ("mean_abs", "rms", "max", "envelope")
OVERLAPS = (0.0, 0.25, 0.5)
MAX_SLICES = 200


def _num(name: str, v: Any) -> float:
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        raise ValueError(f"{name} must be a number")
    return float(v)


def windows(start_ns: float, end_ns: float, n_slices: int | None = None, thickness_ns: float | None = None,
            overlap: float = 0.0) -> list[tuple[float, float]]:
    """(top_ns, bottom_ns) per slice. Give n_slices (thickness fills start..end) or thickness_ns (as many as fit)."""
    start_ns, end_ns, overlap = _num("start", start_ns), _num("end", end_ns), _num("overlap", overlap)
    if not 0 <= start_ns < end_ns:
        raise ValueError("need 0 <= start < end")
    if overlap not in OVERLAPS:
        raise ValueError("overlap must be 0, 0.25 or 0.5")
    if (n_slices is None) == (thickness_ns is None):
        raise ValueError("give either the number of slices or the slice thickness")
    span, keep = end_ns - start_ns, 1 - overlap
    if n_slices is not None:
        if not isinstance(n_slices, int) or isinstance(n_slices, bool) or not 1 <= n_slices <= MAX_SLICES:
            raise ValueError(f"number of slices must be a whole number from 1 to {MAX_SLICES}")
        thickness_ns = span / (1 + (n_slices - 1) * keep)
    else:
        thickness_ns = _num("thickness", thickness_ns)
        if not 0 < thickness_ns <= span:
            raise ValueError("thickness must be above 0 and at most end - start")
        n_slices = int(math.floor((span - thickness_ns) / (thickness_ns * keep) + 1e-9)) + 1
        if n_slices > MAX_SLICES:
            raise ValueError(f"more than {MAX_SLICES} slices; use a thicker slice or a shorter window")
    step = thickness_ns * keep
    return [(start_ns + k * step, start_ns + k * step + thickness_ns) for k in range(n_slices)]


def ns_from_samples(job: Any, sample_start: int, sample_end: int) -> tuple[float, float]:
    """Sample numbers counted from time zero -> ns; only when every line has the same sample interval."""
    dts = {ln.result.analysis.dt_ns for ln in job.lines}
    if len(dts) != 1:
        raise ValueError("lines have different sample intervals; set the window in ns instead of samples")
    dt = dts.pop()
    return _num("sample start", sample_start) * dt, _num("sample end", sample_end) * dt


def _zero(ln: Any) -> int | None:
    a = ln.result.analysis
    if not getattr(getattr(ln, "options", None), "time_zero", True) and not a.metadata.get("zero_level_sample"):
        return None
    return int(a.metadata.get("zero_level_sample") or 0)


def slice_rows(ln: Any, wins: list[tuple[float, float]]) -> list[tuple[int, int]]:
    """(first_sample, last_sample) of each window on this line; (-1, -1) when it runs past the record."""
    a = ln.result.analysis
    t = (np.arange(a.n_samples) - (_zero(ln) or 0)) * a.dt_ns
    eps = 1e-9 * a.dt_ns
    rows = []
    for k, (top, bottom) in enumerate(wins):
        last = k == len(wins) - 1
        inside = np.flatnonzero((t >= top - eps) & ((t <= bottom + eps) if last else (t < bottom - eps)))
        if not len(inside):
            raise ValueError(f"slice {k + 1} holds no sample; thickness must be at least the sample interval "
                             f"{a.dt_ns:g} ns")
        rows.append((-1, -1) if t[-1] < bottom - eps else (int(inside[0]), int(inside[-1])))
    return rows


def line_slices(ln: Any, wins: list[tuple[float, float]], method: str) -> tuple[np.ndarray, list[tuple[int, int]]]:
    """(values (n_slices, n_traces), slice_rows); NaN for a window past the record."""
    rows = slice_rows(ln, wins)
    src = ln.result.envelope.data if method == "envelope" else ln.result.analysis.data
    data = np.nan_to_num(np.asarray(src, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    out = np.full((len(wins), data.shape[1]), np.nan)
    for k, (first, last) in enumerate(rows):
        if first < 0:
            continue
        block = data[first:last + 1]
        if method == "rms":
            out[k] = np.sqrt(np.mean(block ** 2, axis=0))
        elif method == "max":
            out[k] = np.max(np.abs(block), axis=0)
        else:  # mean_abs, envelope
            out[k] = np.mean(np.abs(block), axis=0)
    return out, rows


def build(job: Any, start_ns: float, end_ns: float, n_slices: int | None = None, thickness_ns: float | None = None,
          overlap: float = 0.0, method: str = "envelope", with_values: bool = True) -> dict:
    """Slice table and per-line slice values (numpy, under "values"; left out when with_values is False) for
    every line with a known time zero."""
    if method not in METHODS:
        raise ValueError("method must be one of " + ", ".join(METHODS))
    wins = windows(start_ns, end_ns, n_slices, thickness_ns, overlap)
    lines, values, excluded, used = [], {}, [], []
    for ln in job.lines:
        if _zero(ln) is None:
            excluded.append({"line_id": ln.line_id, "reason": "surface time zero unknown"})
            continue
        if with_values:
            values[ln.line_id], rows = line_slices(ln, wins, method)
        else:
            rows = slice_rows(ln, wins)
        a = ln.result.analysis
        v, sep = ln.result.velocity_m_per_ns, a.metadata.get("antenna_separation_m") or 0.0
        depth = depth_from_time(np.array(wins), v, sep)
        lines.append({"line_id": ln.line_id, "n_traces": int(a.n_traces), "dt_ns": a.dt_ns,
                      "velocity_m_per_ns": v, "antenna_separation_m": sep,
                      "samples": [list(r) for r in rows], "depth_m": depth.round(4).tolist(),
                      "outside_record": [k + 1 for k, r in enumerate(rows) if r[0] < 0]})
        used.append(ln)
    if not used:
        raise ValueError("no line has a known surface time zero")
    v_ref = float(np.median([x["velocity_m_per_ns"] for x in lines]))
    sep_ref = float(np.median([x["antenna_separation_m"] for x in lines]))
    table = []
    for k, (top, bottom) in enumerate(wins):
        d_top, d_bottom = depth_from_time(np.array([top, bottom]), v_ref, sep_ref).tolist()
        table.append({"slice": k + 1, "top_ns": round(top, 4), "bottom_ns": round(bottom, 4),
                      "thickness_ns": round(bottom - top, 4), "top_m": round(d_top, 4), "bottom_m": round(d_bottom, 4),
                      "thickness_m": round(d_bottom - d_top, 4)})
    return {"schema": "gpr-analyzer/depth-slices/1", "method": method, "overlap": overlap,
            "start_ns": wins[0][0], "end_ns": wins[-1][1], "n_slices": len(wins),
            "thickness_ns": round(wins[0][1] - wins[0][0], 4),
            "depth_reference": {"velocity_m_per_ns": v_ref, "antenna_separation_m": sep_ref,
                                "note": "table depths use the median line velocity; each line's own depths are in lines[]"},
            "stage": stages.record("envelope" if method == "envelope" else "analysis", used),
            "table": table, "lines": lines, "excluded": excluded, **({"values": values} if with_values else {})}


def table_csv(result: dict) -> str:
    buf = io.StringIO()
    cols = ["slice", "top_ns", "bottom_ns", "thickness_ns", "top_m", "bottom_m", "thickness_m"]
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols + ["overlap", "method", "stage"])
    for row in result["table"]:
        w.writerow([row[c] for c in cols] + [result["overlap"], result["method"], result["stage"]["stage"]])
    return buf.getvalue()
