"""Writing files: export copies, save_as to new native files, drawings."""

from __future__ import annotations

import contextlib
import os
from typing import Any

from . import model, query
from .core import (
    S, SolidWorksError, W, abspath, activate, app, doc_for, enum_names, key, snapshot,
)

EXPORT_FORMATS = {  # format -> (allowed extensions, document kinds)
    "step": ((".step", ".stp"), (1, 2)),
    "iges": ((".igs", ".iges"), (1, 2)),
    "parasolid": ((".x_t",), (1, 2)),
    "stl": ((".stl",), (1, 2)),
    "3mf": ((".3mf",), (1, 2)),
    "png": ((".png",), (1, 2, 3)),
    "jpg": ((".jpg", ".jpeg"), (1, 2, 3)),
    "pdf": ((".pdf",), (3,)),
    "dxf": ((".dxf",), (3,)),
    "dwg": ((".dwg",), (3,)),
}
ALIASES = {"stp": "step", "x_t": "parasolid", "jpeg": "jpg", "igs": "iges", "screenshot": "png"}
IMAGE_FORMATS = {"png", "jpg"}
NAMED_VIEWS = {
    "isometric": "*Isometric", "trimetric": "*Trimetric", "dimetric": "*Dimetric",
    "front": "*Front", "back": "*Back", "top": "*Top", "bottom": "*Bottom",
    "left": "*Left", "right": "*Right",
}


def _check_new(out: str) -> None:
    if os.path.exists(out):
        raise SolidWorksError(f"refusing to overwrite existing file: {out}")
    if not os.path.isdir(os.path.dirname(out)):
        raise SolidWorksError(f"output folder does not exist: {os.path.dirname(out)}")


def _written(before: dict, folder: str) -> list[str]:
    after = snapshot(folder)
    # "~$name" files are SolidWorks' lock files for open documents; it deletes them on close.
    return sorted(p for p, t in after.items()
                  if (p not in before or before[p] != t) and not os.path.basename(p).startswith("~$"))


def export(path_or_active: str, fmt: str, out_path: str, view: str, stl_single_file: bool):
    fmt = fmt.strip().lower().lstrip(".")
    fmt = ALIASES.get(fmt, fmt)
    if fmt not in EXPORT_FORMATS:
        raise SolidWorksError(f"unsupported format {fmt!r}; supported: {sorted(EXPORT_FORMATS)}")
    exts, kinds = EXPORT_FORMATS[fmt]
    out = abspath(out_path)
    if os.path.splitext(out)[1].lower() not in exts:
        raise SolidWorksError(f"out_path must end in {' or '.join(exts)} for format {fmt!r}")
    _check_new(out)
    a = app()
    c = S.C
    doc = doc_for(path_or_active)
    title = doc.GetTitle()
    if doc.GetType() not in kinds:
        raise SolidWorksError(f"{fmt} export is for {', '.join({1: 'parts', 2: 'assemblies', 3: 'drawings'}[k] for k in kinds)}")
    if not doc.Visible:
        raise SolidWorksError(f"{title} is loaded but not shown in a window (a component of an open assembly); open it with open_document first")
    notes = []
    # Some exporters (STL, images) work on the active document, whatever SaveAs3 is called on.
    prev = W(a.ActiveDoc, "IModelDoc2")
    activate(doc)
    if fmt in IMAGE_FORMATS and doc.GetType() != 3:
        v = view.strip().lower()
        if v != "current":
            if v not in NAMED_VIEWS:
                raise SolidWorksError(f"unknown view {view!r}; use 'current' or one of {sorted(NAMED_VIEWS)}")
            doc.ShowNamedView2(NAMED_VIEWS[v], -1)
            doc.ViewZoomtofit2()
            notes.append(f"view set to {v} and zoomed to fit (display only)")
    folder = os.path.dirname(out)
    before = snapshot(folder)
    restore = None
    if fmt == "stl" and doc.GetType() == 2:
        restore = a.GetUserPreferenceToggle(c.swSTLComponentsIntoOneFile)
        a.SetUserPreferenceToggle(c.swSTLComponentsIntoOneFile, bool(stl_single_file))
    try:
        ok, err, warn = doc.Extension.SaveAs3(out, c.swSaveAsCurrentVersion,
                                             c.swSaveAsOptions_Silent | c.swSaveAsOptions_Copy, None, None, 0, 0)
    finally:
        if restore is not None:
            a.SetUserPreferenceToggle(c.swSTLComponentsIntoOneFile, restore)
        if prev is not None and prev._oleobj_ != doc._oleobj_ and fmt not in IMAGE_FORMATS:
            with contextlib.suppress(Exception):
                activate(prev)
    written = _written(before, folder)
    if not ok or not written:
        raise SolidWorksError(
            f"export failed: ok={ok}, errors={enum_names('swFileSaveError_', err, True) or err}, "
            f"warnings={enum_names('swFileSaveWarning_', warn, True) or warn}, files written={written}"
        )
    res: dict[str, Any] = {
        "document": title,
        "format": fmt,
        "wrote": [{"path": p, "bytes": os.path.getsize(p)} for p in written],
        "document_unchanged_on_disk": True,
    }
    if key(out) not in {key(p) for p in written}:
        res["warning"] = f"{out} itself was not written; SolidWorks wrote the files listed instead"
    if warn:
        res["save_warnings"] = enum_names("swFileSaveWarning_", warn, True) or warn
    if restore is not None:
        notes.append(f"STL 'components into one file' was set to {bool(stl_single_file)} for this export and restored to {bool(restore)}")
    if notes:
        res["notes"] = notes
    return res


# --------------------------------------------------------------------------- save_as


def _saveas_native(doc, out: str) -> None:
    c = S.C
    ok, err, warn = doc.Extension.SaveAs3(out, c.swSaveAsCurrentVersion, c.swSaveAsOptions_Silent, None, None, 0, 0)
    if not ok or not os.path.exists(out):
        raise SolidWorksError(
            f"saving {doc.GetTitle()} to {out} failed: errors={enum_names('swFileSaveError_', err, True) or err}, "
            f"warnings={enum_names('swFileSaveWarning_', warn, True) or warn}"
        )


def save_as(path_or_active: str, out_path: str, save_unsaved_components: bool):
    doc = doc_for(path_or_active)
    t = doc.GetType()
    want = {1: ".sldprt", 2: ".sldasm", 3: ".slddrw"}[t]
    out = abspath(out_path)
    if os.path.splitext(out)[1].lower() != want:
        raise SolidWorksError(f"a {query.KIND[t]} must be saved as {want}")
    _check_new(out)
    folder = os.path.dirname(out)
    old_path = doc.GetPathName() or None
    plan: list[tuple[Any, str]] = []
    if t == 2:
        # Components whose files are not on disk (e.g. from a STEP import) would otherwise be
        # written to their virtual paths, wherever those point. Save them next to the assembly.
        unsaved: dict[str, Any] = {}
        order: list[tuple[int, str]] = []
        for comp, depth in query.iter_components(doc):
            p = comp.GetPathName()
            if p and os.path.exists(p):
                continue
            cdoc = W(comp.GetModelDoc2(), "IModelDoc2")
            if cdoc is None:
                raise SolidWorksError(f"component {comp.Name2} is not loaded and has no file; resolve it first")
            k = cdoc.GetTitle()
            if k not in unsaved:
                unsaved[k] = cdoc
                order.append((depth, k))
        if unsaved and not save_unsaved_components:
            raise SolidWorksError(
                f"{len(unsaved)} component documents are not saved on disk (e.g. {sorted(unsaved)[:5]}); "
                "pass save_unsaved_components=true to save them next to the assembly"
            )
        for _depth, k in sorted(order, key=lambda x: -x[0]):  # deepest first
            cdoc = unsaved[k]
            ext = {1: ".SLDPRT", 2: ".SLDASM"}[cdoc.GetType()]
            target = os.path.join(folder, os.path.splitext(k)[0] + ext)
            _check_new(target)
            plan.append((cdoc, target))
        if len({key(p) for _, p in plan} | {key(out)}) != len(plan) + 1:
            raise SolidWorksError("two components would be saved to the same file name; save them individually")
    before = snapshot(folder)
    wrote_components = []
    for cdoc, target in plan:
        _saveas_native(cdoc, target)
        wrote_components.append(target)
    _saveas_native(doc, out)
    written = _written(before, folder)
    return {
        "document": doc.GetTitle(),
        "saved_to": out,
        "previous_path": old_path,
        "previous_file_unchanged": True,
        "components_saved": wrote_components,
        "wrote": [{"path": p, "bytes": os.path.getsize(p)} for p in written],
        "note": "the open document now refers to the new file; the original file (if any) was not touched",
    }


# --------------------------------------------------------------------------- drawings

_SHEETS = {  # name -> (swDwgPaperSizes_e attribute, width m, height m)
    "A4": ("swDwgPaperA4size", 0.297, 0.210), "A3": ("swDwgPaperA3size", 0.420, 0.297),
    "A2": ("swDwgPaperA2size", 0.594, 0.420), "A1": ("swDwgPaperA1size", 0.841, 0.594),
    "A": ("swDwgPaperAsize", 0.2794, 0.2159), "B": ("swDwgPaperBsize", 0.4318, 0.2794),
    "C": ("swDwgPaperCsize", 0.5588, 0.4318), "D": ("swDwgPaperDsize", 0.8636, 0.5588),
}


def create_drawing(model_path: str, sheet: str, projection: str, isometric: bool, insert_dimensions: bool,
                   scale: float | None):
    mdoc = doc_for(model_path)
    if mdoc.GetType() not in (1, 2):
        raise SolidWorksError("drawings are made from parts or assemblies")
    path = mdoc.GetPathName()
    if not path or not os.path.exists(path):
        raise SolidWorksError(f"{mdoc.GetTitle()} is not saved on disk; a drawing needs a saved model: use save_as first")
    s = sheet.strip().upper()
    if s not in _SHEETS:
        raise SolidWorksError(f"sheet must be one of {sorted(_SHEETS)}")
    attr, w, h = _SHEETS[s]
    paper = getattr(S.C, attr)
    ddoc = model._new("drawing", paper, w, h)
    dd = W(ddoc, "IDrawingDoc")
    if projection.lower().startswith("first"):
        ok = dd.Create1stAngleViews2(path)
    else:
        ok = dd.Create3rdAngleViews2(path)
    if not ok:
        raise SolidWorksError("SolidWorks could not create the standard views")
    views = []
    if isometric:
        v = dd.CreateDrawViewFromModelView3(path, "*Isometric", w * 0.78, h * 0.72, 0)
        if v is not None:
            views.append("isometric")
    if scale:
        with contextlib.suppress(Exception):
            sh = W(dd.GetCurrentSheet(), "ISheet")
            sh.SetScale(1.0, float(scale), False, False)
    dims = 0
    if insert_dimensions:
        with contextlib.suppress(Exception):
            ann = dd.InsertModelAnnotations3(S.C.swImportModelItemsFromEntireModel, S.C.swInsertDimensionsMarkedForDrawing,
                                             True, False, False, True)
            dims = len(ann or [])
    ddoc.ForceRebuild3(False)
    ddoc.ViewZoomtofit2()
    names = []
    v = W(dd.GetFirstView(), "IView")  # the sheet itself
    v = W(v.GetNextView(), "IView") if v is not None else None
    while v is not None:
        names.append(v.Name)
        v = W(v.GetNextView(), "IView")
    return {
        "drawing": ddoc.GetTitle(),
        "model": path,
        "sheet": s,
        "projection": "first angle" if projection.lower().startswith("first") else "third angle",
        "views": names,
        "annotations_inserted": dims,
        "saved": False,
        "note": "unsaved drawing in memory: export it as pdf/dxf/dwg, or save_as .slddrw",
    }
