"""Which files are one line and which are different lines: same names in several folders, the two frequency
files of a dual-channel unit, IDS zones (every zone's first file is LI010001.dt)."""

from gpr_analyzer.app.demo import write_demo_files
from gpr_analyzer.app.files import sort_files
from gpr_analyzer.app.folders import scan_folder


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
