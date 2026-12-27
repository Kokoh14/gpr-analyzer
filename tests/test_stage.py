"""Processing stage recorded on survey products, with a warning when lines were processed differently."""
from types import SimpleNamespace

import numpy as np

from gpr_analyzer.app import scene3d, stage, thick_slice, volume3d
from gpr_analyzer.core import Radargram
from gpr_analyzer.processing import ProcessingOptions


def line(lid, **opt):
    d = np.full((60, 11), 0.01, dtype=np.float32)
    d[20] = 10
    a = Radargram(d, 0.5, 0.2, 0.1, {"gps": []})
    result = SimpleNamespace(analysis=a, envelope=a, viewpoint=a, velocity_m_per_ns=0.1, velocity_source_code="user")
    return SimpleNamespace(line_id=lid, source_file=f"{lid}.iprb", raw=a, result=result, sections=[], zones=[],
                           options=ProcessingOptions(**opt))


def job(tmp_path, lines):
    j = SimpleNamespace(job_id="t", folder=tmp_path, lines=lines, info=SimpleNamespace(project="Test"))
    scene3d.save_layout(j, {"lines": {ln.line_id: {"start": [0, i], "end": [2, i]} for i, ln in enumerate(lines)}})
    return j


def test_same_settings_give_one_stage_and_no_warning():
    r = stage.record("envelope", [line("A", gain_max_db=50), line("B", gain_max_db=50, agc_window_ns=20)])
    # AGC only changes the display track, so it is not a different stage.
    assert r["stage"] == "envelope" and not r["mixed"] and r["warnings"] == []
    assert r["settings"] == {"gain_max_db": 50} and "Hilbert envelope" in r["steps"]


def test_different_settings_are_named_in_the_warning():
    r = stage.record("envelope", [line("A"), line("B", band_mhz=(100, 600)), line("C")])
    assert r["mixed"] and r["settings"] is None
    assert r["line_settings"]["B"] == {"band_mhz": [100, 600]}
    assert "A, C: ค่าอัตโนมัติ" in r["warnings"][0] and "B: band_mhz=[100, 600]" in r["warnings"][0]


def test_every_survey_product_carries_its_stage(tmp_path):
    j = job(tmp_path, [line("A"), line("B", migration="stolt")])
    products = {"volume": volume3d.survey_volume(j, frame="local"),
                "slice": thick_slice.render(j, 0, 1, frame="local"),
                "scene": scene3d.survey_scene(j, frame="local", track="grey")}
    assert products["volume"]["stage"]["stage"] == products["slice"]["stage"]["stage"] == "envelope"
    assert products["scene"]["stage"]["stage"] == "analysis"
    assert all(p["stage"]["mixed"] for p in products.values())

