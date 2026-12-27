"""Gridding depth slices into plan-view maps (issue #44).

Input: the per-trace slice values of app/depth_slices.py and each trace's east/north position
(volume3d.positions: GPS interpolated between fixes, or the user's straight local layout). Traces of one line
that fall in the same grid cell are averaged first (one point per line per cell).

Search area: an ellipse with the along-line radius in the survey direction and the cross-line radius across
it. The survey direction is the axial mean of the line headings (lines run either way). Automatic radii come
from the measured spacing: along = 2 x trace spacing (at least one cell), cross = line spacing, so a cell
between two neighbouring lines sees both; blanking = 0.6 x line spacing, so the middle between lines
(0.5 x spacing from data) is kept.

Methods (values from the points inside the search ellipse, distance d scaled so the ellipse edge is d = 1):

* idw: weights 1 / r^2, r the distance in metres
* gaussian: weights exp(-d^2 / (2 * 0.4^2)), so the weights follow the ellipse
* linear: linear interpolation on the Delaunay triangulation of the points
* natural_neighbor: discrete Sibson interpolation (Park et al. 2006): every cell hands the value of its nearest
  point to all cells within its distance to that point; a cell's value is the mean it receives.

Blanking (all methods): a cell is left empty unless a point lies inside it (within half its diagonal), or it is
inside the convex hull of the points and at most the blanking radius from the nearest point. Nothing is
extrapolated past the outer lines or the ends of lines.
"""
from __future__ import annotations

import base64
import io
import math
from typing import Any

import numpy as np
from PIL import Image
from scipy import sparse
from scipy.interpolate import LinearNDInterpolator
from scipy.spatial import Delaunay, QhullError, cKDTree

from gpr_analyzer.app import depth_slices as ds
from gpr_analyzer.app.scene3d import read_layout
from gpr_analyzer.app.volume3d import _check, _origin, line_spacing, positions

METHODS = ("idw", "natural_neighbor", "linear", "gaussian")
MAX_CELLS = 1_000_000
GAUSS_SIGMA = 0.4
# Colour scale: dark blue (weak) -> cyan -> yellow -> red (strong); the browser draws the same stops.
SCALE = np.array([[0x1b, 0x2a, 0x6b], [0x1f, 0x9e, 0xd1], [0x8b, 0xe0, 0x5a], [0xf7, 0xd0, 0x3c], [0xd6, 0x28, 0x28]], float)


def positioned_lines(job: Any, frame: str) -> tuple[list[tuple[Any, np.ndarray]], list[dict], dict | None]:
    if frame not in ("gps", "local"):
        raise ValueError("frame must be gps or local")
    layout, origin = read_layout(job), _origin(job, frame)
    used, excluded = [], []
    for ln in job.lines:
        xy, reason = positions(ln, frame, origin, layout)
        if reason:
            excluded.append({"line_id": ln.line_id, "reason": reason})
        else:
            used.append((ln, xy))
    return used, excluded, origin


def survey_heading(tracks: list[np.ndarray]) -> float:
    """Axial mean direction (radians from east) of the lines, first to last positioned trace."""
    c = s = 0.0
    for xy in tracks:
        p = xy[np.isfinite(xy).all(axis=1)]
        if len(p) < 2:
            continue
        d = p[-1] - p[0]
        length = float(np.hypot(*d))
        a = math.atan2(d[1], d[0])
        c, s = c + length * math.cos(2 * a), s + length * math.sin(2 * a)
    return 0.5 * math.atan2(s, c) if c or s else 0.0


def trace_spacing(tracks: list[np.ndarray]) -> float | None:
    steps = [np.hypot(*np.diff(xy, axis=0).T) for xy in tracks if len(xy) > 1]
    steps = np.concatenate(steps) if steps else np.array([])
    steps = steps[np.isfinite(steps) & (steps > 0)]
    return float(np.median(steps)) if len(steps) else None


def auto_radii(tracks: list[np.ndarray], cell_m: float) -> dict:
    """Radii from the measured trace and line spacing (see module docstring)."""
    dx, spacing = trace_spacing(tracks), line_spacing(tracks)
    along = max(2 * (dx or cell_m), cell_m)
    cross = spacing if spacing else along
    blank = 0.6 * spacing if spacing else along
    r = lambda v: round(float(v), 3)
    return {"along_m": r(along), "cross_m": r(max(cross, along)), "blank_m": r(max(blank, cell_m)),
            "trace_spacing_m": r(dx) if dx else None, "line_spacing_m": r(spacing) if spacing else None,
            "heading_deg": r(math.degrees(survey_heading(tracks)))}


def radii(job: Any, frame: str = "gps", cell_m: float = 0.1) -> dict:
    used, excluded, _ = positioned_lines(job, frame)
    if not used:
        raise ValueError("no positioned lines in this frame; supply GPS or a local layout")
    return {**auto_radii([xy for _, xy in used], _check("cell_m", cell_m, 0.01, 10.0)), "excluded": excluded}


def _points(used: list[tuple[Any, np.ndarray]], values: dict[str, np.ndarray], lo: np.ndarray, cell_m: float, nx: int):
    """One point per (line, cell): mean position and mean slice values of that line's traces in the cell."""
    xy_all, v_all = [], []
    for ln, xy in used:
        v = values[ln.line_id]  # (n_slices, n_traces)
        good = np.flatnonzero(np.isfinite(xy).all(axis=1))
        ij = np.floor((xy[good] - lo) / cell_m + 1e-9).astype(int)
        _, inv = np.unique(ij[:, 1] * nx + ij[:, 0], return_inverse=True)
        count = np.bincount(inv).astype(float)
        mxy = np.column_stack([np.bincount(inv, xy[good, 0]), np.bincount(inv, xy[good, 1])]) / count[:, None]
        vals = v[:, good].T
        ok = np.isfinite(vals)
        tot = np.zeros((len(count), vals.shape[1]))
        cnt = np.zeros_like(tot)
        np.add.at(tot, inv, np.where(ok, vals, 0.0))
        np.add.at(cnt, inv, ok)
        with np.errstate(invalid="ignore", divide="ignore"):
            v_all.append(np.where(cnt > 0, tot / cnt, np.nan))
        xy_all.append(mxy)
    return np.concatenate(xy_all), np.concatenate(v_all)


def _weights(pts: np.ndarray, cells: np.ndarray, heading: float, along: float, cross: float, method: str):
    """Sparse (cells x points) normalised weights inside the search ellipse."""
    rot = np.array([[math.cos(heading), math.sin(heading)], [-math.sin(heading), math.cos(heading)]])
    scale = np.array([along, cross])
    sp, sc = (pts @ rot.T) / scale, (cells @ rot.T) / scale
    pairs = cKDTree(sp).query_ball_point(sc, 1.0 + 1e-9)
    rows = np.repeat(np.arange(len(cells)), [len(p) for p in pairs])
    cols = np.fromiter((j for p in pairs for j in p), dtype=np.int64, count=len(rows))
    if method == "idw":
        w = 1.0 / np.maximum(np.hypot(*(cells[rows] - pts[cols]).T), 1e-4) ** 2
    else:
        w = np.exp(-np.hypot(*(sc[rows] - sp[cols]).T) ** 2 / (2 * GAUSS_SIGMA ** 2))
    return sparse.csr_matrix((w, (rows, cols)), shape=(len(cells), len(pts)))


def _natural_neighbor(pts: np.ndarray, vals: np.ndarray, cells: np.ndarray, nx: int, ny: int, cell_m: float,
                      reach_m: float) -> np.ndarray:
    dist, near = cKDTree(pts).query(cells)
    r = dist / cell_m
    big = int(math.ceil(min(r.max(), reach_m / cell_m)))
    filled = np.where(np.isfinite(vals), vals, 0.0)[near].reshape(ny, nx, -1)
    known = np.isfinite(vals)[near].reshape(ny, nx, -1).astype(float)
    r = r.reshape(ny, nx)
    tot = np.zeros_like(filled)
    cnt = np.zeros_like(filled)
    for dy in range(-big, big + 1):
        for dx in range(-big, big + 1):
            reach = math.hypot(dx, dy)
            if reach > big:
                continue
            src = r >= reach - 1e-9
            # target (y + dy, x + dx) receives from source (y, x)
            ys, yt = slice(max(0, -dy), min(ny, ny - dy)), slice(max(0, dy), min(ny, ny + dy))
            xs, xt = slice(max(0, -dx), min(nx, nx - dx)), slice(max(0, dx), min(nx, nx + dx))
            m = src[ys, xs][..., None]
            tot[yt, xt] += np.where(m, filled[ys, xs], 0.0)
            cnt[yt, xt] += np.where(m, known[ys, xs], 0.0)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, tot / cnt, np.nan).reshape(ny * nx, -1)


def _png(grid: np.ndarray, vmin: float, vmax: float) -> str:
    f = np.clip((grid - vmin) / ((vmax - vmin) or 1.0), 0, 1)
    pos = np.linspace(0, 1, len(SCALE))
    rgb = np.stack([np.interp(f, pos, SCALE[:, c]) for c in range(3)], axis=-1)
    rgba = np.zeros(grid.shape + (4,), np.uint8)
    rgba[..., :3] = np.nan_to_num(rgb).round().astype(np.uint8)
    rgba[..., 3] = np.where(np.isfinite(grid), 255, 0)
    buf = io.BytesIO()
    Image.fromarray(rgba[::-1]).save(buf, format="PNG")  # north up
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def grid_slices(job: Any, slices: dict, frame: str = "gps", cell_m: float = 0.1, method: str = "idw",
                along_m: float | None = None, cross_m: float | None = None, blank_m: float | None = None,
                images: bool = True) -> dict:
    """slices: the keyword arguments of depth_slices.build (start_ns, end_ns, n_slices or thickness_ns, ...).
    Radii left as None are set automatically. Returns grids (numpy, (n_slices, ny, nx), NaN = blank)."""
    if method not in METHODS:
        raise ValueError("method must be one of " + ", ".join(METHODS))
    cell_m = _check("cell_m", cell_m, 0.01, 10.0)
    used, excluded, origin = positioned_lines(job, frame)
    sl = ds.build(job, **slices)
    used = [(ln, xy) for ln, xy in used if ln.line_id in sl["values"]]
    excluded += [e for e in sl["excluded"] if e["line_id"] not in {x["line_id"] for x in excluded}]
    if not used:
        raise ValueError("no positioned line with a known time zero; supply GPS or a local layout")
    tracks = [xy for _, xy in used]
    auto = auto_radii(tracks, cell_m)
    given = {"along_m": along_m, "cross_m": cross_m, "blank_m": blank_m}
    rad = {k: (auto[k] if v is None else _check(k, v, cell_m / 2, 100.0)) for k, v in given.items()}

    allxy = np.concatenate([xy[np.isfinite(xy).all(axis=1)] for xy in tracks])
    lo = np.floor(allxy.min(axis=0) / cell_m) * cell_m
    nx, ny = (np.floor((allxy.max(axis=0) - lo) / cell_m + 1e-9).astype(int) + 1).tolist()
    if nx * ny > MAX_CELLS:
        raise ValueError(f"grid of {nx}×{ny} cells is too large; use a larger cell")
    pts, vals = _points(used, sl["values"], lo, cell_m, nx)
    jj, ii = np.mgrid[0:ny, 0:nx]
    cells = np.column_stack([ii.ravel(), jj.ravel()]) * cell_m + lo + cell_m / 2

    if method in ("idw", "gaussian"):
        W = _weights(pts, cells, math.radians(auto["heading_deg"]), rad["along_m"], rad["cross_m"], method)
        ok = np.isfinite(vals)
        with np.errstate(invalid="ignore", divide="ignore"):
            out = (W @ np.where(ok, vals, 0.0)) / (W @ ok.astype(float))
    elif method == "linear":
        try:
            out = LinearNDInterpolator(pts, vals)(cells)
        except QhullError:
            raise ValueError("linear interpolation needs points that are not all on one straight line") from None
    else:
        out = _natural_neighbor(pts, vals, cells, nx, ny, cell_m, max(rad["cross_m"], rad["blank_m"]))

    dist, near = cKDTree(pts).query(cells)
    try:
        inside = Delaunay(pts).find_simplex(cells) >= 0
    except QhullError:  # one straight line: no area between lines
        inside = np.zeros(len(cells), bool)
    holds = dist <= cell_m * math.sqrt(0.5) + 1e-9  # a point lies in the cell
    keep = holds | (inside & (dist <= rad["blank_m"] + 1e-9))
    # A cell holding a point always has a value (linear interpolation leaves cells just past the hull empty).
    own = holds[:, None] & ~np.isfinite(out)
    out = np.where(own, vals[near], out)
    out = np.where(keep[:, None], out, np.nan)
    grids = out.T.reshape(-1, ny, nx).astype(np.float32)

    slices_out = []
    for k, row in enumerate(sl["table"]):
        g = grids[k]
        fin = g[np.isfinite(g)]
        vmin, vmax = (np.percentile(fin, [2, 98]).tolist() if len(fin) else [0.0, 0.0])
        item = {**row, "vmin": vmin, "vmax": vmax, "filled_cells": int(len(fin))}
        if images:
            item["png"] = _png(g, vmin, vmax)
        slices_out.append(item)
    n_keep = int(np.isfinite(grids[0]).sum())
    return {"schema": "gpr-analyzer/grid-slices/1", "frame": frame, "origin_wgs84": origin, "method": method,
            "grid": {"x0_m": float(lo[0]), "y0_m": float(lo[1]), "cell_m": cell_m, "nx": nx, "ny": ny},
            "radii": {**rad, "source": {k: "user" if v is not None else "auto" for k, v in given.items()},
                      "auto": auto},
            "slice_parameters": {k: sl[k] for k in ("method", "overlap", "start_ns", "end_ns", "n_slices", "thickness_ns")},
            "stage": sl["stage"], "depth_reference": sl["depth_reference"],
            "colour_scale": {"stops": ["#%02x%02x%02x" % tuple(int(c) for c in s) for s in SCALE],
                             "range": "per slice, 2nd to 98th percentile of filled cells"},
            "counts": {"cells": nx * ny, "kept": n_keep, "blank": nx * ny - n_keep, "points": int(len(pts))},
            "lines": [ln.line_id for ln, _ in used], "excluded": excluded, "slices": slices_out, "grids": grids,
            # 2 = a trace lies in the cell, 1 = estimated from points around it, 0 = blank (per (north, east) cell)
            "cell_kind": np.where(holds, 2, np.where(keep, 1, 0)).astype(np.uint8).reshape(ny, nx),
            "positions": {ln.line_id: xy for ln, xy in used},
            "limitations": ["Slice values are not normalised between lines; lines gained differently can show as stripes",
                            "One survey direction for the search ellipse; crossing line sets are gridded with that one",
                            "Cells within the blanking radius inside the convex hull are estimates, not measurements"]}
