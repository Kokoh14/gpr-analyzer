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
