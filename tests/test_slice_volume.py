"""3D volume from gridded depth slices (issue #45) and its VTK export."""
import base64

import numpy as np

from gpr_analyzer.app import slice_volume
from tests.test_gridding import SLICES, parallel


def test_volume_matches_grids_and_viewer_schema(tmp_path):
    v = slice_volume.slice_volume(parallel(tmp_path), SLICES, frame="local", cell_m=0.1, method="linear")
    g = v["grid"]
    assert v["schema"] == "gpr-analyzer/volume3d/1" and v["source"] == "depth_slices" and g["nz"] == 2
    # two 2 ns windows at 0.1 m/ns: middle depths 0.05 m and 0.15 m
    assert np.allclose(g["depth_m"], [0.05, 0.15]) and np.isclose(g["dz_m"], 0.1)
    code = np.frombuffer(base64.b64decode(v["volume_b64"]), np.uint8).reshape(g["nz"], g["ny"], g["nx"])
    kind = np.frombuffer(base64.b64decode(v["cells_b64"]), np.uint8).reshape(g["ny"], g["nx"])
    assert ((code[0] > 0) == np.isfinite(v["values"][0])).all()
    assert ((kind > 0) == np.isfinite(v["values"][0])).all() and (kind == 2).any() and (kind == 1).any()
    assert code[0].max() == 255 and v["counts"]["measured"] == int((kind == 2).sum())
    assert {ln["line_id"] for ln in v["lines"]} == {"L0", "L1", "L2"} and v["lines"][0]["tracks"]


def test_vtk_header_and_values(tmp_path):
    v = slice_volume.slice_volume(parallel(tmp_path), SLICES, frame="local", cell_m=0.1)
    data = slice_volume.vtk(v)
    head, _, body = data.partition(b"LOOKUP_TABLE default\n")
    g = v["grid"]
    assert b"DIMENSIONS %d %d 2" % (g["nx"], g["ny"]) in head and b"SPACING 0.100000 0.100000 0.100000" in head
    vals = np.frombuffer(body, ">f4").reshape(2, g["ny"], g["nx"])
    np.testing.assert_array_equal(vals[0], v["values"][1].astype(np.float32))  # deepest first (z up)
