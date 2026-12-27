"""Gridding depth slices (issue #44): automatic radii, four methods, no holes between lines, blank outside."""
from types import SimpleNamespace

import numpy as np
import pytest

from gpr_analyzer.app import gridding, scene3d
from gpr_analyzer.core import Radargram
from gpr_analyzer.processing import ProcessingOptions

SLICES = {"start_ns": 0, "end_ns": 4, "n_slices": 2, "method": "mean_abs"}


def line(lid, value, n=51):
    a = Radargram(np.full((10, n), value, dtype=np.float32), 1.0, 0.1, 0.1, {"gps": []})
    return SimpleNamespace(line_id=lid, source_file=lid, raw=a, sections=[], zones=[], options=ProcessingOptions(),
                           result=SimpleNamespace(analysis=a, envelope=a, velocity_m_per_ns=0.1))


def parallel(tmp_path, spacing=1.0):
    """Three east-west lines 5 m long, `spacing` apart, values 1, 2, 3."""
    lines = [line(f"L{k}", k + 1.0) for k in range(3)]
    j = SimpleNamespace(job_id="t", folder=tmp_path, lines=lines, info=SimpleNamespace(project="T"))
    scene3d.save_layout(j, {"lines": {f"L{k}": {"start": [0, k * spacing], "end": [5, k * spacing]} for k in range(3)}})
    return j


def value_at(r, x, y, k=0):
    g = r["grid"]
    return float(r["grids"][k][int((y - g["y0_m"]) / g["cell_m"]), int((x - g["x0_m"]) / g["cell_m"])])


def test_auto_radii_from_trace_and_line_spacing(tmp_path):
    r = gridding.radii(parallel(tmp_path), frame="local", cell_m=0.1)
    assert r["trace_spacing_m"] == pytest.approx(0.1) and r["line_spacing_m"] == pytest.approx(1.0)
    assert (r["along_m"], r["cross_m"], r["blank_m"]) == pytest.approx((0.2, 1.0, 0.6))
    assert r["heading_deg"] == pytest.approx(0.0)


@pytest.mark.parametrize("method", gridding.METHODS)
def test_no_holes_between_parallel_lines_and_blank_outside(tmp_path, method):
    r = gridding.grid_slices(parallel(tmp_path), SLICES, frame="local", cell_m=0.1, method=method, images=False)
    g, grid = r["grid"], r["grids"][0]
    x = g["x0_m"] + (np.arange(g["nx"]) + 0.5) * g["cell_m"]
    y = g["y0_m"] + (np.arange(g["ny"]) + 0.5) * g["cell_m"]
    inside = (x[None, :] >= 0) & (x[None, :] <= 5) & (y[:, None] >= 0) & (y[:, None] <= 2)
    assert np.isfinite(grid[inside]).all(), "holes between the lines"
    assert r["counts"]["kept"] == np.isfinite(grid).sum()
    # values follow the lines: 1 on L0, 3 on L2, between in the middle
    assert value_at(r, 2.55, 0.05) == pytest.approx(1, abs=0.05) and value_at(r, 2.55, 1.95) == pytest.approx(3, abs=0.05)
    assert 1.3 < value_at(r, 2.55, 0.55) < 1.7
    assert r["radii"]["source"] == {"along_m": "auto", "cross_m": "auto", "blank_m": "auto"}


def test_outside_the_survey_is_blank(tmp_path):
    j = parallel(tmp_path)
    scene3d.save_layout(j, {"lines": {"L0": {"start": [0, 0], "end": [5, 0]}, "L1": {"start": [0, 1], "end": [5, 1]},
                                      "L2": {"start": [0, 2], "end": [2.5, 2]}}})  # short third line
    r = gridding.grid_slices(j, SLICES, frame="local", cell_m=0.1, method="idw", images=False)
    assert np.isfinite(value_at(r, 2.0, 1.5))
    assert np.isnan(value_at(r, 4.55, 1.85)), "past the end of the short line is outside the hull"
    assert np.isnan(value_at(r, 4.55, 1.75)) or value_at(r, 4.55, 1.75) == pytest.approx(2, abs=0.6)


def test_wide_gap_is_blanked_with_user_radius(tmp_path):
    r = gridding.grid_slices(parallel(tmp_path, spacing=3.0), SLICES, frame="local", cell_m=0.1, method="idw",
                             cross_m=3.0, blank_m=0.5, images=False)
    assert np.isnan(value_at(r, 2.55, 1.55)) and np.isfinite(value_at(r, 2.55, 0.35))
    assert r["radii"]["blank_m"] == 0.5 and r["radii"]["source"]["blank_m"] == "user"


def test_images_scale_and_stage(tmp_path):
    r = gridding.grid_slices(parallel(tmp_path), SLICES, frame="local", cell_m=0.2)
    s = r["slices"][0]
    assert s["png"].startswith("data:image/png;base64,") and s["vmin"] < s["vmax"]
    assert len(r["colour_scale"]["stops"]) == 5 and r["stage"]["stage"] == "analysis"
