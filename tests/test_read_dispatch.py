import struct

import numpy as np
import pytest

from gpr_analyzer import Radargram
from gpr_analyzer.io import SUPPORTED_EXTENSIONS, read, read_file, write, write_segy


def test_dispatch_by_extension_case_insensitive(tmp_path):
    r = Radargram(np.ones((8, 3)), dt_ns=0.1)
    write_segy(r, tmp_path / "LINE.SGY")
    (back,) = read(tmp_path / "LINE.SGY")
    assert back.data.shape == (8, 3)
    assert read_file is read


def test_unknown_extension(tmp_path):
    p = tmp_path / "x.unknownfmt"
    p.write_bytes(b"\x00" * 10)
    with pytest.raises(ValueError, match="unsupported"):
        read(p)


def test_supported_list():
    assert {".iprb", ".dzt", ".rd3", ".dt1", ".sgy"} <= set(SUPPORTED_EXTENSIONS)


@pytest.mark.parametrize("ext", [".dzt", ".dt1", ".sgy", ".iprb", ".rd3"])
def test_file_without_a_whole_trace_says_so(tmp_path, ext):
    r = Radargram(np.arange(24.0).reshape(8, 3), dt_ns=0.1, dx_m=0.05)
    p = write(r, tmp_path / f"LINE{ext}")
    header = {".dzt": 1024, ".sgy": 3600}.get(ext, 0)
    for size in (header, header + 5):
        p.write_bytes(write(r, tmp_path / f"FULL{ext}").read_bytes()[:size])
        with pytest.raises(ValueError, match=f"LINE{ext}.*trace"):
            read(p)


@pytest.mark.parametrize("ext, header, line, values", [
    (".iprb", ".iprh", "\nDISTANCE INTERVAL: 0.050000", ("0.000000", "", "nan", "inf", "-0.05")),
    (".rd3", ".rad", "\nDISTANCE INTERVAL: 0.050000", ("0.000000", "", "nan", "inf", "-0.05")),
    (".dt1", ".hd", "STEP SIZE USED     = 0.050000", ("0.000000", "", "nan"))])
def test_text_header_without_a_usable_trace_step_still_opens(tmp_path, ext, header, line, values):
    r = Radargram(np.arange(320.0).reshape(32, 10), dt_ns=0.1, dx_m=0.05)
    for value in values:
        p = write(r.copy_with(), tmp_path / f"LINE{ext}")
        h = p.with_suffix(header)
        text = h.read_text().replace("USER DISTANCE INTERVAL: 0.050000\n", "")
        assert line in text
        h.write_text(text.replace(line, line.replace("0.050000", value)))
        if ext == ".dt1":  # no positions in the trace headers either
            raw = np.frombuffer(p.read_bytes(), np.uint8).reshape(10, -1).copy()
            raw[:, 4:8] = 0
            p.write_bytes(raw.tobytes())
        (back,) = read(p)
        assert back.dx_m is None and back.data.shape == (32, 10), value


@pytest.mark.parametrize("scans_per_m", [0.0, float("nan"), float("inf"), -20.0])
def test_dzt_without_a_usable_trace_step_still_opens(tmp_path, scans_per_m):
    p = write(Radargram(np.ones((8, 5)), dt_ns=0.1, dx_m=0.05), tmp_path / "a.dzt")
    raw = bytearray(p.read_bytes())
    struct.pack_into("<f", raw, 14, scans_per_m)
    p.write_bytes(raw)
    assert read(p)[0].dx_m is None


def test_segy_without_a_usable_trace_step_still_opens(tmp_path):
    write_segy(Radargram(np.ones((8, 5)), dt_ns=0.1), tmp_path / "no_positions.sgy")
    p = tmp_path / "same_position.sgy"
    write_segy(Radargram(np.ones((8, 5)), dt_ns=0.1, dx_m=0.05), p)
    raw = bytearray(p.read_bytes())
    for i in range(5):  # stationary, or a program that writes the start point into every trace
        struct.pack_into(">ii", raw, 3600 + i * (240 + 32) + 180, 700000, 1500000)
    p.write_bytes(raw)
    for name in ("no_positions.sgy", "same_position.sgy"):
        (back,) = read(tmp_path / name)
        assert back.dx_m is None and back.data.shape == (8, 5)
