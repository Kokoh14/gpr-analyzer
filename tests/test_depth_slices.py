"""Depth slices with overlap (issue #43): windows, sample membership and values checked by hand."""
from types import SimpleNamespace

import numpy as np
import pytest

from gpr_analyzer.app import depth_slices as ds
from gpr_analyzer.core import Radargram, depth_from_time
from gpr_analyzer.processing import ProcessingOptions


def line(lid="A", data=None, dt=1.0, velocity=0.1, zero=None, time_zero=True):
    data = np.arange(1, 13, dtype=np.float32).reshape(12, 1) * [1, -1] if data is None else data
    meta = {"zero_level_sample": zero} if zero else {}
    a = Radargram(np.asarray(data, dtype=np.float32), dt, 0.1, velocity, meta)
    env = Radargram(np.abs(a.data) * 2, dt, 0.1, velocity, meta)
    return SimpleNamespace(line_id=lid, result=SimpleNamespace(analysis=a, envelope=env, velocity_m_per_ns=velocity),
                           options=ProcessingOptions(time_zero=time_zero))


def test_windows_by_count_and_by_thickness():
    assert ds.windows(0, 8, n_slices=4) == [(0, 2), (2, 4), (4, 6), (6, 8)]
    # 50 % overlap, 3 slices over 8 ns: thickness = 8 / (1 + 2 * 0.5) = 4, step 2
    assert ds.windows(0, 8, n_slices=3, overlap=0.5) == [(0, 4), (2, 6), (4, 8)]
    # 25 % overlap: thickness 4 -> step 3; slices at 0, 3 fit (3 + 4 = 7 <= 10), 6 + 4 = 10 fits too
    assert ds.windows(0, 10, thickness_ns=4, overlap=0.25) == [(0, 4), (3, 7), (6, 10)]
    for bad in ({"n_slices": 2, "thickness_ns": 1}, {}, {"n_slices": 2, "overlap": 0.3}, {"thickness_ns": 20}):
        with pytest.raises(ValueError):
            ds.windows(0, 8, **bad)


def test_values_match_hand_calculation():
    # trace 0 samples are 1..12 at t = 0..11 ns; trace 1 is the negative of trace 0
    ln = line()
    wins = ds.windows(0, 8, n_slices=3, overlap=0.5)  # (0,4) (2,6) (4,8]
    v, rows = ds.line_slices(ln, wins, "mean_abs")
    assert rows == [(0, 3), (2, 5), (4, 8)]  # last window keeps the sample on its bottom (t = 8)
    np.testing.assert_allclose(v[:, 0], [(1 + 2 + 3 + 4) / 4, (3 + 4 + 5 + 6) / 4, (5 + 6 + 7 + 8 + 9) / 5])
    np.testing.assert_allclose(v[:, 1], v[:, 0])  # absolute values
    np.testing.assert_allclose(ds.line_slices(ln, wins, "rms")[0][0, 1], np.sqrt((1 + 4 + 9 + 16) / 4))
    np.testing.assert_allclose(ds.line_slices(ln, wins, "max")[0][:, 1], [4, 6, 9])
    np.testing.assert_allclose(ds.line_slices(ln, wins, "envelope")[0][0, 0], 2 * 2.5)  # envelope track = 2|a|


def test_time_zero_offset_and_window_past_record():
    ln = line(zero=2)  # samples 0, 1 are above the surface
    v, rows = ds.line_slices(ln, ds.windows(0, 12, n_slices=3), "max")
    assert rows[0] == (2, 5) and v[0, 0] == 6  # t = 0..3 ns are samples 2..5 (values 3..6)
    assert rows[2] == (-1, -1) and np.isnan(v[2]).all()  # 8..12 ns needs t = 12, record ends at t = 9


def test_slice_thinner_than_sample_interval_is_refused():
    with pytest.raises(ValueError, match="sample interval"):
        ds.line_slices(line(dt=2.0), ds.windows(0.5, 1.4, n_slices=1), "rms")


def test_build_table_depths_stage_and_csv():
    job = SimpleNamespace(lines=[line("A", velocity=0.1), line("B", velocity=0.12), line("C", time_zero=False)])
    r = ds.build(job, 0, 8, n_slices=4, method="rms")
    assert [t["slice"] for t in r["table"]] == [1, 2, 3, 4] and r["thickness_ns"] == 2
    assert r["table"][1]["top_m"] == pytest.approx(float(depth_from_time(2, 0.11)), abs=1e-4)  # median velocity
    assert r["lines"][1]["depth_m"][1][0] == pytest.approx(float(depth_from_time(2, 0.12)), abs=1e-4)
    assert r["excluded"] == [{"line_id": "C", "reason": "surface time zero unknown"}]
    assert r["stage"]["stage"] == "analysis" and set(r["values"]) == {"A", "B"}
    assert ds.build(job, 0, 8, n_slices=4, method="envelope")["stage"]["stage"] == "envelope"
    light = ds.build(job, 0, 8, n_slices=4, method="rms", with_values=False)
    assert "values" not in light and light["table"] == r["table"] and light["lines"] == r["lines"]
    csv = ds.table_csv(r).splitlines()
    assert csv[0].startswith("slice,top_ns,bottom_ns") and csv[1] == "1,0.0,2.0,2.0,0.0,0.11,0.11,0.0,rms,analysis"
    assert ds.ns_from_samples(job, 4, 10) == (4.0, 10.0)


def test_api_on_demo_lines(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    from fastapi.testclient import TestClient

    from gpr_analyzer.app.demo import write_demo_files
    from gpr_analyzer.app.server import create_app

    client = TestClient(create_app(tmp_path / "jobs", background=False))
    up = [("files", (p.name, p.read_bytes())) for p in write_demo_files(tmp_path / "in")]
    jid = client.post("/api/jobs", files=up).json()["job_id"]
    body = {"start_ns": 0, "end_ns": 40, "n_slices": 5, "overlap": 0.25, "method": "envelope"}
    r = client.post(f"/api/jobs/{jid}/depth-slices", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["n_slices"] == 5 and len(out["lines"]) == 2 and "values" not in out
    c = client.post(f"/api/jobs/{jid}/depth-slices.csv", json=body)
    assert 'filename="depth-slices_envelope.csv"' in c.headers["content-disposition"]
    assert len(c.text.splitlines()) == 6
    assert client.post(f"/api/jobs/{jid}/depth-slices", json={**body, "overlap": 0.3}).status_code == 400
    s = client.post(f"/api/jobs/{jid}/depth-slices", json={"sample_start": 0, "sample_end": 200, "n_slices": 2})
    assert s.status_code == 200, s.text
