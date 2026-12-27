"""Which processing stage a survey product (thick slice, 3D scene, 3D volume) was built from.

Other GPR packages ask the user to pick the input folder/stage again at resample, gridding and 3D, so results
from different stages get mixed by mistake. Here each product picks its stage itself, records it with the
settings of every line, and warns when the lines were not processed the same way. The app puts the stage
in the names of the files it exports.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Any

from gpr_analyzer.processing import ProcessingOptions

_ANALYSIS = ("dewow", "time zero", "bandpass", "background removal", "SEC gain")
STAGES: dict[str, dict[str, Any]] = {
    "raw": {"label": "raw", "steps": ()},
    "analysis": {"label": "analysis (bandpass + gain)", "steps": _ANALYSIS},
    "envelope": {"label": "Hilbert envelope", "steps": _ANALYSIS + ("Hilbert envelope",)},
    "viewpoint": {"label": "ViewPoint-like display", "steps": ("dewow", "time zero", "ViewPoint display filters")},
}
# Settings that change only display tracks, never the stages above.
DISPLAY_ONLY = {"agc_window_ns", "energy_window_ns"}


def line_settings(ln: Any) -> dict[str, Any]:
    """Processing settings the user changed on this line (defaults left out), as JSON-ready values."""
    opt = getattr(ln, "options", None) or getattr(ln.result, "options", None)
    if not is_dataclass(opt):
        return {}
    base = ProcessingOptions()
    out = {}
    for f in fields(opt):
        v = getattr(opt, f.name)
        if f.name not in DISPLAY_ONLY and v != getattr(base, f.name):
            out[f.name] = list(v) if isinstance(v, tuple) else v
    return out


def record(stage: str, lines: list[Any]) -> dict[str, Any]:
    """Stage metadata for a product built from these lines, with a warning for every mismatch."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    per_line = {ln.line_id: line_settings(ln) for ln in lines}
    groups: dict[str, list[str]] = {}
    for lid, s in per_line.items():
        groups.setdefault(repr(sorted(s.items())), []).append(lid)
    warnings = []
    if len(groups) > 1:
        parts = []
        for ids in groups.values():
            s = per_line[ids[0]]
            text = ", ".join(f"{k}={v}" for k, v in sorted(s.items())) or "ค่าอัตโนมัติ"
            parts.append(f"{', '.join(ids)}: {text}")
        warnings.append("แนวสำรวจถูกประมวลผลด้วยค่าต่างกัน ผลนี้จึงผสมข้อมูลต่าง stage: " + " | ".join(parts))
    return {"stage": stage, "label": STAGES[stage]["label"], "steps": list(STAGES[stage]["steps"]),
            "settings": next(iter(per_line.values())) if len(groups) == 1 else None,
            "line_settings": per_line, "mixed": len(groups) > 1, "warnings": warnings}

