"""3D volume from gridded depth slices (issue #45), in the same form as 3D mode 2 (app/volume3d.py) so the
existing viewer shows it: horizontal slice per depth slice, east / north cuts, voxels above a dB level.

Depth of slice k is the middle of its window at the median line velocity (depth_slices.build). Values are
the gridded slice values in dB relative to the 99.5th percentile of all filled cells, down to FLOOR_DB.
Unlike mode 2 this reference is common to all lines, and slice values are not normalised per line.

vtk() writes the volume as a VTK legacy STRUCTURED_POINTS file (ParaView, VisIt, Voxler and others):
x = east, y = north, z = -depth (up positive), blank cells NaN.
"""
from __future__ import annotations

import base64
from typing import Any

import numpy as np

from gpr_analyzer.app import gridding
from gpr_analyzer.app.scene3d import read_layout
from gpr_analyzer.app.volume3d import _tracks, survey_zones

FLOOR_DB = -40.0
REF_PERCENTILE = 99.5


def _b64(a: np.ndarray) -> str:
    return base64.b64encode(np.ascontiguousarray(a, dtype=np.uint8).tobytes()).decode("ascii")


def slice_volume(job: Any, slices: dict, frame: str = "gps", cell_m: float = 0.1, method: str = "idw",
                 along_m: float | None = None, cross_m: float | None = None, blank_m: float | None = None) -> dict:
    g = gridding.grid_slices(job, slices, frame, cell_m, method, along_m, cross_m, blank_m, images=False)
    grids, kind = g.pop("grids"), g.pop("cell_kind")
    xy_by_line = g.pop("positions")
    depth = np.array([(s["top_m"] + s["bottom_m"]) / 2 for s in g["slices"]])
    dz = float(np.median(np.diff(depth))) if len(depth) > 1 else float(g["slices"][0]["thickness_m"])
    fin = grids[np.isfinite(grids)]
    ref = float(np.percentile(np.abs(fin), REF_PERCENTILE)) if len(fin) else 1.0
    with np.errstate(invalid="ignore", divide="ignore"):
        db = 20 * np.log10(np.maximum(np.abs(grids) / (ref or 1.0), 10 ** (FLOOR_DB / 20)))
    code = np.where(np.isfinite(grids), 1 + np.round((np.clip(db, FLOOR_DB, 0) - FLOOR_DB) / -FLOOR_DB * 254), 0)
    lines_by_id = {ln.line_id: ln for ln in job.lines}
    lines = []
    for lid in g["lines"]:
        ln, xy = lines_by_id[lid], xy_by_line[lid]
        a = ln.result.analysis
        lines.append({"line_id": lid, "source_file": getattr(ln, "source_file", lid),
                      "velocity_m_per_ns": ln.result.velocity_m_per_ns,
                      "velocity_source": getattr(ln.result, "velocity_source_code", None),
                      "antenna_separation_m": a.metadata.get("antenna_separation_m") or 0,
                      "max_depth_m": round(float(depth[-1]), 4), "positioned_traces": int(np.isfinite(xy).all(axis=1).sum()),
                      "n_traces": int(a.n_traces), "tracks": _tracks(xy)})
    n_meas, n_est = int((kind == 2).sum()), int((kind == 1).sum())
    return {
        "schema": "gpr-analyzer/volume3d/1", "source": "depth_slices", "job_id": job.job_id,
        "title": getattr(job.info, "project", ""), "frame": frame, "origin_wgs84": g["origin_wgs84"],
        "surface": "relative level surface z=0 m; no terrain correction", "stage": g["stage"],
        "grid": {**g["grid"], "dz_m": round(dz, 6), "nz": len(depth), "depth_m": depth.round(6).tolist()},
        "parameters": {"max_gap_m": g["radii"]["blank_m"], "max_gap_source": "blanking radius", "floor_db": FLOOR_DB,
                       "reference": f"{REF_PERCENTILE} percentile of all gridded cells = 0 dB", "method": method,
                       "radii": g["radii"], "slice_parameters": g["slice_parameters"], "line_spacing_m": g["radii"]["auto"]["line_spacing_m"]},
        "slices": [{k: s[k] for k in ("slice", "top_ns", "bottom_ns", "top_m", "bottom_m")} for s in g["slices"]],
        "volume_b64": _b64(code), "cells_b64": _b64(kind),
        "counts": {"measured": n_meas, "interpolated": n_est, "empty": int(kind.size) - n_meas - n_est},
        "lines": lines, "excluded": g["excluded"], "layout": read_layout(job), "zones": survey_zones(job, frame)["zones"],
        "values": grids,  # numpy (nz, ny, nx), for vtk(); not sent to the browser
        "limitations": g["limitations"] + ["Depths at the median line velocity; one value per slice window"],
    }


def vtk(v: dict) -> bytes:
    """VTK legacy binary STRUCTURED_POINTS of the gridded values (z up, deepest slice first)."""
    g, vals = v["grid"], v["values"]
    depth = np.asarray(g["depth_m"])
    header = (f"# vtk DataFile Version 3.0\ngpr-analyzer depth slices {v['stage']['stage']} {v['parameters']['method']}\n"
              f"BINARY\nDATASET STRUCTURED_POINTS\nDIMENSIONS {g['nx']} {g['ny']} {g['nz']}\n"
              f"ORIGIN {g['x0_m'] + g['cell_m'] / 2:.6f} {g['y0_m'] + g['cell_m'] / 2:.6f} {-depth[-1]:.6f}\n"
              f"SPACING {g['cell_m']:.6f} {g['cell_m']:.6f} {g['dz_m']:.6f}\n"
              f"POINT_DATA {g['nx'] * g['ny'] * g['nz']}\nSCALARS amplitude float 1\nLOOKUP_TABLE default\n")
    return header.encode("ascii") + np.ascontiguousarray(vals[::-1], dtype=">f4").tobytes()
