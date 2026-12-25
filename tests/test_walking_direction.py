"""The same ground walked in the opposite direction must give the same zones at the same places."""

import numpy as np
import pytest

from gpr_analyzer.app.demo import demo_lines, write_fence_demo_files, write_volume_demo_files
from gpr_analyzer.detect import analyze_line
from gpr_analyzer.io import read
from gpr_analyzer.processing import run_pipeline


def zones(rg, mirrored=False):
    n = rg.n_traces
    if mirrored:
        rg = rg.copy_with(data=rg.data[:, ::-1].copy())
    res = run_pipeline(rg, tracks={"analysis"})
    found = analyze_line(res.analysis, velocity_m_per_ns=res.velocity_m_per_ns).zones
    return sorted((*((n - 1 - z.trace_end, n - 1 - z.trace_start) if mirrored else (z.trace_start, z.trace_end)),
                   z.sample_start, z.sample_end, z.suspected_type.value, z.confidence.value) for z in found)


@pytest.mark.parametrize("name", ["DEMO_LINE01", "DEMO_LINE02"])
def test_line_with_stripes_a_cavity_and_pipes(name):
    # line 1 has several stripes two or three traces apart beside its cavity
    rg = dict(demo_lines())[name]
    assert zones(rg) == zones(rg, mirrored=True)


@pytest.mark.parametrize("make, name", [(write_fence_demo_files, "SYNTHETIC_GRID_03"),
                                        (write_volume_demo_files, "SYNTHETIC_VOLUME_05")])
def test_line_whose_length_does_not_divide_into_equal_parts(tmp_path, make, name):
    # 161 traces with ringing: the ringing check looks at five parts of the line
    make(tmp_path)
    rg = read(tmp_path / f"{name}.iprh")[0]
    assert zones(rg) == zones(rg, mirrored=True)


def test_target_under_a_stripe():
    rg = dict(demo_lines())["DEMO_LINE02"]
    peak = np.abs(rg.data).max()
    data = rg.data.copy()
    data[:, 120] += 0.1 * peak * np.random.default_rng(3).standard_normal(rg.n_samples)  # on the pipe at 6 m
    rg = rg.copy_with(data=data)
    assert zones(rg) == zones(rg, mirrored=True)
