import numpy as np
import pytest
from detect_synth import Line

from gpr_analyzer.detect import detect_artifacts, find_zones
from gpr_analyzer.detect.models import ArtifactFlag
from gpr_analyzer.detect.zones import artifact_mask, bridge_narrow_artifacts, long_reflectors


def boxes(zones):
    return [(z.trace_start, z.trace_end, z.time_start_ns, z.time_end_ns) for z in zones]


def contains(z, x, t):
    return z.trace_start <= x <= z.trace_end and z.time_start_ns <= t <= z.time_end_ns


def test_point_target_zone_with_geometry():
    r = Line(v=0.1, dx_m=0.05).direct_wave().point(150, 40, amp=2.0).noise(0.03).radargram()
    zones = find_zones(r)
    assert len(zones) == 1
    z = zones[0]
    assert contains(z, 150, 40.5)
    # depth = v * t / 2
    assert z.depth_top_m == pytest.approx(0.1 * z.time_start_ns / 2)
    assert z.depth_bottom_m == pytest.approx(0.1 * z.time_end_ns / 2)
    assert z.width_m == pytest.approx((z.trace_end - z.trace_start + 1) * 0.05)
    assert z.distance_start_m == pytest.approx(z.trace_start * 0.05)
    assert z.id == "A"


def test_quiet_line_has_no_zones():
    assert find_zones(Line().direct_wave().noise(0.05).radargram()) == []


def test_separate_targets_get_separate_zones_in_trace_order():
    r = (Line().direct_wave().point(60, 30, 2).void(180, 230, 50, 65)
         .noise(0.03).radargram())
    zones = find_zones(r)
    assert [z.id for z in zones] == ["A", "B"]
    assert contains(zones[0], 60, 30.5)
    assert contains(zones[1], 205, 50.5)


def test_stripe_does_not_become_a_zone_but_is_noted():
    line = Line().direct_wave().void(100, 150, 45, 60).stripe(160, 168).noise(0.03)
    r = line.radargram()
    arts = detect_artifacts(r)
    zones = find_zones(r, artifacts=arts)
    record = r.n_samples * r.dt_ns
    for z in zones:
        assert not (z.trace_start >= 158 and z.trace_end <= 170)  # nothing made of the stripe alone
        assert z.time_end_ns - z.time_start_ns < 0.6 * record
    main = [z for z in zones if contains(z, 125, 45.5)]
    assert len(main) == 1 and main[0].trace_end < 160
    stripes = {a.id for a in arts if a.kind == "vertical_stripe"}
    assert stripes & set(main[0].nearby_artifacts)


def test_velocity_override_changes_depth_only():
    r = Line().direct_wave().point(150, 40, 2).noise(0.03).radargram()
    z1 = find_zones(r)[0]
    z2 = find_zones(r, velocity_m_per_ns=0.135)[0]
    assert z1.time_start_ns == z2.time_start_ns
    assert z2.depth_top_m == pytest.approx(z1.depth_top_m * 1.35)
    assert z2.velocity_m_per_ns == 0.135


def test_stripes_close_together_are_bridged_from_clean_traces():
    # traces 13 and 16-17 are stripes and bleed one trace each side; everything else is flat ground
    c = np.ones((4, 30))
    c[:, 12:19] = 50.0
    stripes = [ArtifactFlag("a1", "vertical_stripe", 13, 13, 0, 1, "", ""),
               ArtifactFlag("a2", "vertical_stripe", 16, 17, 0, 1, "", "")]
    for order in (stripes, stripes[::-1]):
        np.testing.assert_allclose(bridge_narrow_artifacts(c, order, 5), 1.0)


def test_many_stripes_close_together_are_a_wide_band_and_masked():
    # 13 stripes every 3 traces: bridged as one, a 10-trace object at the edge would be 32 traces long
    c = np.ones((60, 200))
    c[25:30, 60:70] = 8.0
    stripes = [ArtifactFlag(f"a{x}", "vertical_stripe", x, x, 0, 1, "", "") for x in range(71, 110, 3)]
    for s in stripes:
        c[:, s.trace_start - 1:s.trace_start + 2] = 30.0
    assert np.array_equal(bridge_narrow_artifacts(c, stripes, 5), c)
    assert np.flatnonzero(artifact_mask(200, stripes, 5)).tolist() == list(range(71, 108))
    assert not artifact_mask(200, stripes[:2], 5).any()  # two of them are narrow enough to bridge
    assert np.flatnonzero(artifact_mask(200, stripes)).tolist() == list(range(71, 110, 3))  # the flagged traces only


def test_long_reflectors_are_the_same_walked_the_other_way():
    rng = np.random.default_rng(0)
    m = rng.random((90, 300)) < 0.05
    for s0, dip in ((20, 0.013), (40, -0.021), (60, 0.0)):
        rows = np.round(s0 + dip * np.arange(300)).astype(int)
        m[rows, np.arange(300)] = m[rows + 1, np.arange(300)] = True
    back = long_reflectors(m[:, ::-1], 150, 0.3)[:, ::-1]
    assert np.array_equal(long_reflectors(m, 150, 0.3), back)
