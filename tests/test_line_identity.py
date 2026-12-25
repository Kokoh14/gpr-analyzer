"""Which files are one line and which are different lines: same names in several folders, the two frequency
files of a dual-channel unit, IDS zones (every zone's first file is LI010001.dt)."""

from types import SimpleNamespace

import numpy as np
import pytest
from test_ids import make_zone

from gpr_analyzer.app import kml
from gpr_analyzer.app.demo import write_demo_files
from gpr_analyzer.app.files import sort_files
from gpr_analyzer.app.folders import folder_files, scan_folder
from gpr_analyzer.app.jobs import JobStore


def load(tmp_path, folder):
    job = JobStore(tmp_path / "jobs").new()
    job.load(folder_files(folder, recursive=True))
    assert job.problems == []
    return job


def dual_pass(folder, name, lat_shift=0.0):
    """One pass of a dual-channel unit: <name>_0 (high), <name>_1 (low frequency) and the GPS both share.
    The first 11 m of the demo line, which hold its pipe at 6 m."""
    src = folder.parent / "demo"
    write_demo_files(src)
    folder.mkdir(exist_ok=True)
    for ch in "01":
        (folder / f"{name}_{ch}.iprh").write_bytes((src / "DEMO_LINE02.iprh").read_bytes())
        (folder / f"{name}_{ch}.iprb").write_bytes((src / "DEMO_LINE02.iprb").read_bytes()[:220 * 512 * 4])
    rows = [r.split("\t") for r in (src / "DEMO_LINE02.cor").read_text().splitlines()[:22]]
    (folder / f"{name}.cor").write_text(
        "\n".join("\t".join([*r[:3], f"{float(r[3]) + lat_shift:.8f}", *r[4:]]) for r in rows) + "\n")


def cross_line(job, line_id):
    """{zone id: the cross-line reason} of one line."""
    return {z.zone_id: e for z in job.line(line_id).zones for e in z.evidence if e.code.startswith("cross_line")}


def test_same_file_name_in_two_folders_is_two_lines(tmp_path):
    # one folder per day, or a GSSI unit that starts every project at FILE____001
    names = ("A.iprh", "A.iprb", "A.cor", "A.txt")
    s = sort_files([tmp_path / day / n for day in ("Day1", "Day2") for n in names])
    assert [g.primary for g in s.groups] == [tmp_path / "Day1" / "A.iprh", tmp_path / "Day2" / "A.iprh"]
    for g in s.groups:
        assert {p.parent for p in g.members + g.companions} == {g.primary.parent}
        assert len(g.members + g.companions) == 4
    assert s.unassigned == []


def test_note_in_another_folder_still_goes_to_the_line_it_is_named_after(tmp_path):
    s = sort_files([tmp_path / "A.iprh", tmp_path / "A.iprb", tmp_path / "notes" / "A.txt"])
    assert [p.name for p in s.groups[0].companions] == ["A.txt"]


def test_folder_check_lists_both_lines_of_the_same_name(tmp_path):
    for day in ("Day1", "Day2"):
        write_demo_files(tmp_path / day)
    r = scan_folder(tmp_path, recursive=True)
    assert r["summary"]["lines"] == 4
    assert {ln["folder"] for ln in r["lines"]} == {str(tmp_path / "Day1"), str(tmp_path / "Day2")}


def test_other_frequency_file_of_the_same_pass_is_not_a_neighbouring_line(tmp_path):
    dual_pass(tmp_path / "survey", "LINE_0057")
    job = load(tmp_path, tmp_path / "survey")
    assert [ln.source_file for ln in job.lines] == ["LINE_0057_0.iprh", "LINE_0057_1.iprh"]
    for line_id in ("L1", "L2"):
        reasons = cross_line(job, line_id)
        assert reasons and {e.kind for e in reasons.values()} == {"not_assessed"}, \
            [e.text for e in reasons.values()]


def test_neighbouring_pass_is_compared_channel_by_channel(tmp_path):
    dual_pass(tmp_path / "survey", "LINE_0057")
    dual_pass(tmp_path / "survey", "LINE_0058", lat_shift=0.5 / 111_320)
    job = load(tmp_path, tmp_path / "survey")
    high = {ln.line_id for ln in job.lines if ln.source_file.endswith("_0.iprh")}
    for ln in job.lines:
        others = (high if ln.line_id in high else {x.line_id for x in job.lines} - high) - {ln.line_id}
        for e in cross_line(job, ln.line_id).values():
            assert e.kind == "present" and all(o in e.text for o in others), e.text
            assert not any(x.line_id in e.text for x in job.lines if x.line_id not in others), e.text


@pytest.mark.parametrize("a, b, same", [
    ("impulseradar|/s/X_0.iprb", "impulseradar|/s/X_1.iprb", True),
    ("impulseradar|/s/X_0.iprb", "impulseradar|/t/X_1.iprb", False),
    ("ids|/s/N.ZON/LI010001.dt", "ids|/s/N.ZON/LI020001.dt", True),
    ("ids|/s/N.ZON/LI010001.dt", "ids|/s/S.ZON/LI010001.dt", False),
    ("gssi_dzt|/s/X_0.DZT", "gssi_dzt|/s/X_1.DZT", False),  # only ImpulseRadar ends the name with the frequency
])
def test_pass_of_a_line(a, b, same):
    def key(spec):
        fmt, path = spec.split("|")
        return kml.pass_key(SimpleNamespace(source_file=path.rsplit("/", 1)[1],
                                            raw=SimpleNamespace(metadata={"format": fmt, "source": path})))
    assert (key(a) == key(b)) is same


@pytest.fixture()
def two_zones(tmp_path):
    make_zone(tmp_path / "JOB.MIS" / "North.ZON")
    make_zone(tmp_path / "JOB.MIS" / "South.ZON")
    return load(tmp_path, tmp_path / "JOB.MIS")


def test_every_ids_zone_gets_its_own_track_in_google_earth(two_zones):
    profiles, _ = kml.job_profiles(two_zones.lines)
    assert [p.name for p in profiles] == ["North", "South"]
    assert all(len(p.track) > 2 for p in profiles)


def test_same_line_name_in_two_folders_keeps_both_tracks_and_pictures_in_google_earth(tmp_path):
    for day in ("Day1", "Day2"):
        for p in write_demo_files(tmp_path / "survey" / day):
            if p.stem == "DEMO_LINE01":
                p.unlink()
    job = load(tmp_path, tmp_path / "survey")
    profiles, shots = kml.job_profiles(job.lines)
    assert [p.name for p in profiles] == ["DEMO_LINE02", "DEMO_LINE02"] and all(p.zones for p in profiles)
    zones = [z for p in profiles for z in p.zones]
    assert len({z.image for z in zones}) == len(zones)  # one picture each, not another line's
    for p in profiles:
        for z in p.zones:
            line, _, _ = shots[z.image]
            assert dict(z.extra)["Zone"].split()[0] == line.line_id


def test_two_sections_of_one_file_both_have_their_track_in_google_earth(tmp_path):
    files = write_demo_files(tmp_path / "in")
    mrk = tmp_path / "in" / "DEMO_LINE01.mrk"  # a field marker in each section
    mrk.write_text("".join(f"{t}\t100\tAPWA\t#EE3023\t2\t\t13.7386\tN\t100.531\tE\t2.1\tM\t4\tN\t\n" for t in (50, 450)))
    primary = str(tmp_path / "in" / "DEMO_LINE01.iprh")
    km = [[0, 10.0], [554, 10.0277]]  # [trace, railway km]
    job = JobStore(tmp_path / "jobs").new()
    job.plan_files(files, None, {primary}, {primary: [
        {"range_m": [1, 8], "chainage": km, "label": "A"}, {"range_m": [18, 26], "chainage": km, "label": "B"}]})
    job.run_plan()
    profiles, _ = kml.job_profiles(job.lines)
    assert [p.name for p in profiles] == ["DEMO_LINE01 กม. 10+001–10+008", "DEMO_LINE01 กม. 10+018–10+026"]
    for p, ln in zip(profiles, job.lines):
        lat, lon = ln.positions()
        ends = [(lat[0], lon[0]), (lat[-1], lon[-1])]
        assert np.allclose([p.track[0], p.track[-1]], ends, atol=1e-5)  # about 1 m: the fix just outside each end
        assert {dict(z.extra)["Zone"].split()[0] for z in p.zones} == {ln.line_id}
        assert len(p.marks) == 1
    assert [m["line_id"] for m in kml.map_marks(job.lines, None)["field"]] == ["L1", "L2"]
