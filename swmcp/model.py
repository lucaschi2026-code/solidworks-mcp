"""Modelling tools: new documents, sketches, features, reference geometry, assemblies.

All changes are made in memory. Nothing here saves a file; use save_as for that.
Lengths are mm and angles degrees at the tool boundary; SolidWorks wants metres/radians.
"""

from __future__ import annotations

import contextlib
import math
import os
from typing import Any

import pythoncom
import pywintypes
from win32com.client import VARIANT

from . import query
from .core import (
    S, SolidWorksError, W, abspath, activate, app, doc_for, mark_modified, m, mm, open_file, r, rad,
    require, select_many, select_ref,
)

# --------------------------------------------------------------------------- documents


def _template(kind: str) -> str:
    a = app()
    pref = {"part": S.C.swDefaultTemplatePart, "assembly": S.C.swDefaultTemplateAssembly,
            "drawing": S.C.swDefaultTemplateDrawing}[kind]
    tpl = a.GetUserPreferenceStringValue(pref)
    if not tpl or not os.path.exists(tpl):
        raise SolidWorksError(
            f"no default {kind} template is set in SolidWorks (Options > Default Templates); found {tpl!r}"
        )
    return tpl


def _new(kind: str, paper: int = 0, w: float = 0.0, h: float = 0.0):
    doc = W(app().NewDocument(_template(kind), paper, w, h), "IModelDoc2")
    if doc is None:
        raise SolidWorksError(f"SolidWorks could not create a new {kind}")
    S.opened_by_server.add(doc.GetTitle())
    return doc


def new_part():
    doc = _new("part")
    planes = [f.Name for f, _ in query.iter_features(doc) if f.GetTypeName2() == "RefPlane"][:3]
    return {
        "title": doc.GetTitle(),
        "kind": "part",
        "saved": False,
        "planes": planes,
        "note": "new unsaved part in memory; use save_as to write it to disk. "
                "Planes can also be given as front/top/right.",
    }


def new_assembly():
    doc = _new("assembly")
    return {"title": doc.GetTitle(), "kind": "assembly", "saved": False}


# --------------------------------------------------------------------------- helpers

_PLANE_ALIASES = {"front": 0, "xy": 0, "top": 1, "xz": 1, "right": 2, "yz": 2}


def resolve_ref(doc, ref):
    """Map 'front'/'top'/'right' (or xy/xz/yz) to the document's own default plane names."""
    if isinstance(ref, str) and ref.strip().lower() in _PLANE_ALIASES:
        planes = [f.Name for f, _ in query.iter_features(doc) if f.GetTypeName2() == "RefPlane"]
        idx = _PLANE_ALIASES[ref.strip().lower()]
        if len(planes) > idx:
            return planes[idx]
    return ref


def _sel(doc, ref, append, mark=0):
    select_ref(doc, resolve_ref(doc, ref), append, mark)


def _sel_many(doc, refs, mark=0, append_first=False):
    select_many(doc, [resolve_ref(doc, x) for x in refs or []], mark, append_first)


def _last_feature(doc):
    return W(doc.FeatureByPositionReverse(0), "IFeature")


def _result(doc, feat, what: str) -> dict[str, Any]:
    if feat is None:
        raise SolidWorksError(
            f"SolidWorks did not create the {what}. Check the selections (names, points) and values; "
            "get_topology lists faces/edges with points you can pick."
        )
    feat = W(feat, "IFeature")
    try:
        name, typ = feat.Name, feat.GetTypeName2()
    except pywintypes.com_error:
        # Some calls return the specific object (e.g. IRefPlane), not the Feature: take the
        # newest feature in the tree instead.
        feat = _last_feature(doc)
        name, typ = feat.Name, feat.GetTypeName2()
    mark_modified(doc)
    res: dict[str, Any] = {"document": doc.GetTitle(), "feature": name, "type": typ}
    with contextlib.suppress(Exception):
        code, warn = feat.GetErrorCode2()
        if code:
            names = [n for n in dir(S.C) if n.startswith("swFeatureError") and getattr(S.C, n) == code]
            res["rebuild_error"] = {
                "code": code, "is_warning": bool(warn), "names": names,
                "hint": "SolidWorks built the feature with a problem (e.g. pattern/mirror instances that do not "
                        "touch the body). Compare volume_mm3 with the previous step; undo if it is wrong.",
            }
    if doc.GetType() == 1:
        with contextlib.suppress(Exception):
            box = query.part_box(doc)
            if box:
                res["part_box_mm"] = {"min": mm(box[:3]), "max": mm(box[3:]),
                                      "size": [r((b - a) * 1000) for a, b in zip(box[:3], box[3:])]}
            mp = W(doc.Extension.CreateMassProperty(), "IMassProperty")
            _ = mp.Mass  # read Mass first (see query.mass_properties)
            res["volume_mm3"] = r(mp.Volume * 1e9, 2)
            res["solid_bodies"] = len(W(doc, "IPartDoc").GetBodies2(S.C.swSolidBody, True) or [])
    res["saved"] = False
    return res


def _darr(values) -> VARIANT:
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [float(v) for v in values])


def _end(name: str) -> int:
    c = S.C
    table = {
        "blind": c.swEndCondBlind, "through_all": c.swEndCondThroughAll, "through_all_both": c.swEndCondThroughAllBoth,
        "mid_plane": c.swEndCondMidPlane, "up_to_next": c.swEndCondUpToNext,
    }
    k = (name or "blind").strip().lower()
    if k not in table:
        raise SolidWorksError(f"end condition must be one of {sorted(table)}")
    return table[k]


# --------------------------------------------------------------------------- sketches


def _pt(xf, mu, p, coords: str):
    """A sketch-space point (metres) from a user point in mm."""
    if coords == "model":
        if len(p) != 3:
            raise SolidWorksError("coords='model' needs [x, y, z] points")
        mp = W(mu.CreatePoint(_darr([m(v) for v in p])), "IMathPoint")
        q = W(mp.MultiplyTransform(xf), "IMathPoint").ArrayData
        return float(q[0]), float(q[1]), 0.0
    if len(p) != 2:
        raise SolidWorksError("sketch points are [x, y] in mm (or set coords='model' and give [x, y, z])")
    return m(p[0]), m(p[1]), 0.0


def _draw(sm, e: dict, P) -> int:
    t = e.get("type", "").lower()
    if t in ("line", "centerline", "construction_line"):
        a, b = P(e["from"]), P(e["to"])
        fn = sm.CreateLine if t == "line" else sm.CreateCenterLine
        ok = fn(*a, *b)
        return 1 if ok is not None else 0
    if t in ("polyline", "polygon_points"):
        pts = [P(p) for p in e["points"]]
        if e.get("closed", True):
            pts.append(pts[0])
        n = 0
        for a, b in zip(pts, pts[1:]):
            n += sm.CreateLine(*a, *b) is not None
        return n
    if t in ("rectangle", "corner_rectangle"):
        a, b = P(e["corner1"]), P(e["corner2"])
        return len(sm.CreateCornerRectangle(*a, *b) or [])
    if t == "center_rectangle":
        cx, cy, _ = P(e["center"])
        w, h = m(e["size"][0]), m(e["size"][1])
        return len(sm.CreateCenterRectangle(cx, cy, 0.0, cx + w / 2, cy + h / 2, 0.0) or [])
    if t == "circle":
        cx, cy, cz = P(e["center"])
        rr = m(e["radius"]) if "radius" in e else m(e["diameter"]) / 2
        return 1 if sm.CreateCircleByRadius(cx, cy, cz, rr) is not None else 0
    if t == "arc":
        c0, s0, e0 = P(e["center"]), P(e["start"]), P(e["end"])
        d = -1 if str(e.get("direction", "ccw")).lower() in ("cw", "clockwise", "-1") else 1
        return 1 if sm.CreateArc(*c0, *s0, *e0, d) is not None else 0
    if t in ("3point_arc", "three_point_arc"):
        s0, e0, m0 = P(e["start"]), P(e["end"]), P(e["mid"])
        return 1 if sm.Create3PointArc(*s0, *e0, *m0) is not None else 0
    if t == "polygon":
        cx, cy, cz = P(e["center"])
        rr = m(e["radius"])
        ang = rad(e.get("rotation_deg", 0))
        return len(sm.CreatePolygon(cx, cy, cz, cx + rr * math.cos(ang), cy + rr * math.sin(ang), cz,
                                    int(e["sides"]), bool(e.get("inscribed", True))) or [])
    if t == "slot":
        a, b = P(e["start"]), P(e["end"])
        res = sm.CreateSketchSlot(S.C.swSketchSlotCreationType_line, S.C.swSketchSlotLengthType_CenterCenter,
                                  m(e["width"]), *a, *b, 0.0, 0.0, 0.0, 1, False)
        return 1 if res is not None else 0
    if t == "spline":
        flat = [c for p in e["points"] for c in P(p)]
        return 1 if sm.CreateSpline2(_darr(flat), False) is not None else 0
    if t == "point":
        return 1 if sm.CreatePoint(*P(e["at"])) is not None else 0
    raise SolidWorksError(
        f"unknown sketch entity type {t!r}; use line, centerline, polyline, rectangle, center_rectangle, "
        "circle, arc, 3point_arc, polygon, slot, spline, point"
    )


def create_sketch(on, entities: list[dict], path_or_active: str, coords: str, relations: list[dict] | None = None,
                  dimensions: list[dict] | None = None, fully_define: str = "check", name: str | None = None):
    from . import sketch as skm

    doc = doc_for(path_or_active)
    if doc.GetType() not in (1, 2):
        raise SolidWorksError("sketches can be made in parts and assemblies")
    if not entities:
        raise SolidWorksError("entities is empty")
    coords = (coords or "sketch").lower()
    activate(doc)
    doc.ClearSelection2(True)
    _sel(doc, on, False, 0)
    sm = W(doc.SketchManager, "ISketchManager")
    sm.InsertSketch(True)
    sk = W(sm.ActiveSketch, "ISketch")
    if sk is None:
        raise SolidWorksError(f"could not start a sketch on {on!r} (it must be a plane or a planar face)")
    xf = W(sk.ModelToSketchTransform, "IMathTransform")
    inv = W(xf.Inverse(), "IMathTransform").ArrayData
    mu = W(app().GetMathUtility(), "IMathUtility")
    S_ = skm.Sketch(doc, sk, xf, coords)
    created = 0
    a = app()
    ask_value = a.GetUserPreferenceToggle(S.C.swInputDimValOnCreate)
    a.SetUserPreferenceToggle(S.C.swInputDimValOnCreate, False)  # no "Modify" box per dimension
    defined: dict[str, Any] = {}
    try:
        sm.AddToDB = True  # no snapping/inference: geometry goes exactly where asked
        sm.DisplayWhenAdded = False
        for e in entities:
            before = {S_.seg_id(s) for s in S_.segments()}
            before_pts = {tuple(p.GetID()) for p in S_.points()}
            created += _draw(sm, e, lambda p: _pt(xf, mu, p, coords))
            S_.register(e.get("id"), e.get("type", "").lower(), before, before_pts)
            if e.get("construction") and e.get("id"):
                for s in S_.ents[e["id"]]:
                    s.ConstructionGeometry = True
        sm.AddToDB = False
        sm.DisplayWhenAdded = True
        joined = S_.join_points()  # connect segment ends drawn on top of each other
        for e in entities:  # standard relations/dimensions first, then the explicit ones
            if e.get("define"):
                if not e.get("id"):
                    raise SolidWorksError(f"define: true needs an id on the entity {e}")
                S_.define(e["id"], e)
        for rel in relations or []:
            S_.relation(rel["type"], rel["refs"])
        dims = [S_.dimension(d) for d in dimensions or []]
        defined = skm.finish(S_, fully_define)
        if dims:
            defined["dimensions"] = dims
    finally:
        a.SetUserPreferenceToggle(S.C.swInputDimValOnCreate, ask_value)
        sm.AddToDB = False
        sm.DisplayWhenAdded = True
        sm.InsertSketch(True)  # close the sketch
    feat = _last_feature(doc)
    if name:
        feat.Name = name
    mark_modified(doc)
    doc.ClearSelection2(True)
    if (fully_define or "check").lower() in ("check", "auto") and not defined.get("fully_defined"):
        defined["warning"] = ("the sketch is not fully defined: add relations/dimensions, or pass "
                              "fully_define='auto' to let SolidWorks dimension what is left")
    return {
        "document": doc.GetTitle(),
        "sketch": feat.Name,
        "segments_created": created,
        "entity_ids": {k: [s.GetName() for s in v] for k, v in S_.ents.items()},
        **defined,
        "sketch_frame_in_model": {
            "origin_mm": mm(inv[9:12]),
            "x_axis": [r(v, 6) for v in inv[0:3]],
            "y_axis": [r(v, 6) for v in inv[3:6]],
            "normal": [r(v, 6) for v in inv[6:9]],
        },
        "saved": False,
    }


# --------------------------------------------------------------------------- features


def extrude(sketch, depth: float, path_or_active: str, end: str, reverse: bool, both_directions: bool,
            depth2: float | None, draft_deg: float, merge: bool, cut: bool, start_offset: float = 0.0):
    doc = doc_for(path_or_active)
    require(doc, 1, "extrude")
    c = S.C
    t1 = _end(end)
    single = not both_directions
    t2 = t1 if both_directions else c.swEndCondBlind
    d1, d2 = m(depth or 0), m(depth2 if depth2 is not None else (depth or 0))
    draft = abs(draft_deg) > 1e-9
    # start offset: the feature starts this far from the sketch plane, along its normal (negative: behind it)
    t0 = c.swStartOffset if abs(start_offset or 0) > 1e-9 else c.swStartSketchPlane
    off, flip_off = m(abs(start_offset or 0)), (start_offset or 0) < 0
    doc.ClearSelection2(True)
    _sel(doc, sketch, False, 0)
    fm = W(doc.FeatureManager, "IFeatureManager")
    if cut:
        feat = fm.FeatureCut4(single, False, reverse, t1, t2, d1, d2, draft, draft and both_directions, False, False,
                              rad(draft_deg), rad(draft_deg), False, False, False, False, False, True, True, True, True,
                              False, t0, off, flip_off, False)
    else:
        feat = fm.FeatureExtrusion3(single, False, reverse, t1, t2, d1, d2, draft, draft and both_directions, False,
                                    False, rad(draft_deg), rad(draft_deg), False, False, False, False, merge, True,
                                    True, t0, off, flip_off)
    doc.ClearSelection2(True)
    return _result(doc, feat, "cut" if cut else "extrusion")


def revolve(sketch, angle_deg: float, axis, path_or_active: str, cut: bool, reverse: bool):
    doc = doc_for(path_or_active)
    require(doc, 1, "revolve")
    doc.ClearSelection2(True)
    _sel(doc, sketch, False, 0)
    if axis:
        _sel(doc, axis, True, 4)
    fm = W(doc.FeatureManager, "IFeatureManager")
    feat = fm.FeatureRevolve2(True, True, False, cut, reverse, False, S.C.swEndCondBlind, S.C.swEndCondBlind,
                              rad(angle_deg), 0.0, False, False, 0.0, 0.0, 0, 0.0, 0.0, True, True, True)
    doc.ClearSelection2(True)
    return _result(doc, feat, "revolve")


def loft(profiles: list, path_or_active: str, cut: bool, closed: bool):
    doc = doc_for(path_or_active)
    require(doc, 1, "loft")
    if len(profiles or []) < 2:
        raise SolidWorksError("a loft needs at least two profiles (sketch names, in order)")
    doc.ClearSelection2(True)
    _sel_many(doc, profiles, mark=1)
    fm = W(doc.FeatureManager, "IFeatureManager")
    if cut:
        feat = fm.InsertCutBlend(closed, True, False, 1.0, 0, 0, False, 0.0, 0.0, 0, True, True)
    else:
        feat = fm.InsertProtrusionBlend2(closed, True, False, 1.0, 0, 0, 1.0, 1.0, True, True, False, 0.0, 0.0, 0,
                                         True, True, True, 0)
    doc.ClearSelection2(True)
    return _result(doc, feat, "loft")


def sweep(profile, path, path_or_active: str, cut: bool, circular_diameter: float | None):
    doc = doc_for(path_or_active)
    require(doc, 1, "sweep")
    circ = bool(circular_diameter)
    doc.ClearSelection2(True)
    if circ:
        _sel(doc, path, False, 4)
    else:
        if not profile:
            raise SolidWorksError("give a profile sketch, or circular_diameter for a round profile")
        _sel(doc, profile, False, 1)
        _sel(doc, path, True, 4)
    fm = W(doc.FeatureManager, "IFeatureManager")
    dia = m(circular_diameter or 0)
    if cut:
        feat = fm.InsertCutSwept5(False, True, 0, False, False, 0, 0, False, 0.0, 0.0, 0, 0, True, True, 0.0, True,
                                  True, True, False, circ, dia, 0)
    else:
        feat = fm.InsertProtrusionSwept4(False, True, 0, False, False, 0, 0, False, 0.0, 0.0, 0, 0, True, True, True,
                                         0.0, True, circ, dia, 0)
    doc.ClearSelection2(True)
    return _result(doc, feat, "sweep")


def fillet(edges: list, radius: float, path_or_active: str):
    doc = doc_for(path_or_active)
    require(doc, 1, "fillet")
    if not edges:
        raise SolidWorksError("give at least one edge ({'edge': [x, y, z]}) or face")
    c = S.C
    doc.ClearSelection2(True)
    _sel_many(doc, edges, mark=1)
    fm = W(doc.FeatureManager, "IFeatureManager")
    opts = c.swFeatureFilletPropagate | c.swFeatureFilletUniformRadius
    e = VARIANT(pythoncom.VT_EMPTY, None)
    feat = fm.FeatureFillet3(opts, m(radius), 0.0, 0.0, c.swFeatureFilletType_Simple, 0, 0, e, e, e, e, e, e, e)
    doc.ClearSelection2(True)
    return _result(doc, feat, "fillet")


def chamfer(edges: list, distance: float, path_or_active: str, angle_deg: float, distance2: float | None):
    doc = doc_for(path_or_active)
    require(doc, 1, "chamfer")
    if not edges:
        raise SolidWorksError("give at least one edge ({'edge': [x, y, z]})")
    c = S.C
    doc.ClearSelection2(True)
    _sel_many(doc, edges, mark=1)
    fm = W(doc.FeatureManager, "IFeatureManager")
    if distance2 is not None:
        feat = fm.InsertFeatureChamfer(4, c.swChamferDistanceDistance, m(distance), 0.0, m(distance2), 0, 0, 0)
    else:
        feat = fm.InsertFeatureChamfer(4, c.swChamferAngleDistance, m(distance), rad(angle_deg), 0.0, 0, 0, 0)
    doc.ClearSelection2(True)
    return _result(doc, feat, "chamfer")


def shell(thickness: float, remove_faces: list, path_or_active: str, outward: bool):
    doc = doc_for(path_or_active)
    require(doc, 1, "shell")
    doc.ClearSelection2(True)
    _sel_many(doc, remove_faces or [], mark=0)
    before = _last_feature(doc).Name
    doc.InsertFeatureShell(m(thickness), outward)
    feat = _last_feature(doc)
    doc.ClearSelection2(True)
    if feat is None or feat.Name == before:
        feat = None
    return _result(doc, feat, "shell")


def mirror(features: list, plane, path_or_active: str):
    doc = doc_for(path_or_active)
    require(doc, 1, "mirror")
    doc.ClearSelection2(True)
    _sel_many(doc, features, mark=1)
    _sel(doc, plane, True, 2)
    fm = W(doc.FeatureManager, "IFeatureManager")
    feat = fm.InsertMirrorFeature2(False, False, False, False, 0)
    doc.ClearSelection2(True)
    return _result(doc, feat, "mirror")


def linear_pattern(features: list, direction, count: int, spacing: float, path_or_active: str, reverse: bool,
                   direction2, count2: int, spacing2: float, reverse2: bool):
    doc = doc_for(path_or_active)
    require(doc, 1, "linear_pattern")
    doc.ClearSelection2(True)
    _sel(doc, direction, False, 1)
    if direction2:
        _sel(doc, direction2, True, 2)
    _sel_many(doc, features, mark=4, append_first=True)
    fm = W(doc.FeatureManager, "IFeatureManager")
    feat = fm.FeatureLinearPattern5(int(count), m(spacing), int(count2 if direction2 else 1), m(spacing2 or 0),
                                    reverse, reverse2, "NULL", "NULL", False, False, False, False, False, False,
                                    False, False, False, False, 0.0, 0.0, False, False)
    doc.ClearSelection2(True)
    return _result(doc, feat, "linear pattern")


def circular_pattern(features: list, axis, count: int, angle_deg: float, path_or_active: str, reverse: bool,
                     skip: list[int] | None = None):
    doc = doc_for(path_or_active)
    require(doc, 1, "circular_pattern")
    doc.ClearSelection2(True)
    _sel(doc, axis, False, 1)
    _sel_many(doc, features, mark=4, append_first=True)
    fm = W(doc.FeatureManager, "IFeatureManager")
    feat = fm.FeatureCircularPattern5(int(count), rad(angle_deg), reverse, "NULL", False, True, False, False, False,
                                      False, 1, 0.0, "NULL", False)
    doc.ClearSelection2(True)
    if feat is not None and skip:
        # instances to leave out, numbered as SolidWorks does: the seed is 0, then on round the pattern
        f = W(feat, "IFeature")
        data = W(f.GetDefinition(), "ICircularPatternFeatureData")
        data.SkippedItemArray = VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_I4, [int(i) for i in skip])
        if not f.ModifyDefinition(data, doc, None):
            raise SolidWorksError(f"SolidWorks would not skip instances {skip}")
    return _result(doc, feat, "circular pattern")


def create_plane(reference, path_or_active: str, offset: float, angle_deg: float | None, axis, flip: bool):
    doc = doc_for(path_or_active)
    c = S.C
    doc.ClearSelection2(True)
    fm = W(doc.FeatureManager, "IFeatureManager")
    if angle_deg is not None:
        if not axis:
            raise SolidWorksError("an angled plane needs axis: a line/edge/axis it rotates about")
        _sel(doc, reference, False, 0)
        _sel(doc, axis, True, 1)
        first = c.swRefPlaneReferenceConstraint_Angle | (c.swRefPlaneReferenceConstraint_OptionFlip if flip else 0)
        feat = fm.InsertRefPlane(first, rad(angle_deg), c.swRefPlaneReferenceConstraint_Coincident, 0.0, 0, 0.0)
    else:
        _sel(doc, reference, False, 0)
        first = c.swRefPlaneReferenceConstraint_Distance | (c.swRefPlaneReferenceConstraint_OptionFlip if flip else 0)
        feat = fm.InsertRefPlane(first, m(offset), 0, 0.0, 0, 0.0)
    doc.ClearSelection2(True)
    return _result(doc, feat, "reference plane")


def create_axis(references: list, path_or_active: str):
    doc = doc_for(path_or_active)
    if not references:
        raise SolidWorksError("give two planes, or one cylindrical face / linear edge")
    doc.ClearSelection2(True)
    _sel_many(doc, references, mark=0)
    before = _last_feature(doc).Name
    ok = doc.InsertAxis2(True)
    feat = _last_feature(doc)
    doc.ClearSelection2(True)
    return _result(doc, feat if ok and feat.Name != before else None, "axis")


def delete_feature(name: str, path_or_active: str, delete_children: bool):
    doc = doc_for(path_or_active)
    c = S.C
    doc.ClearSelection2(True)
    _sel(doc, name, False, 0)
    opts = c.swDelete_Absorbed | (c.swDelete_Children if delete_children else 0)
    ok = doc.Extension.DeleteSelection2(opts)
    doc.ClearSelection2(True)
    if not ok:
        raise SolidWorksError(f"SolidWorks could not delete {name!r}")
    mark_modified(doc)
    return {"document": doc.GetTitle(), "deleted": name, "children_deleted": delete_children, "saved": False}


def rename_feature(name: str, new_name: str, path_or_active: str):
    from .core import feature_by_name

    doc = doc_for(path_or_active)
    feat = feature_by_name(doc, name)
    if feat is None:
        raise SolidWorksError(f"no feature named {name!r} in {doc.GetTitle()}")
    feat.Name = new_name
    if feat.Name != new_name:
        raise SolidWorksError(f"SolidWorks refused the name {new_name!r} (is it already used?)")
    mark_modified(doc)
    return {"document": doc.GetTitle(), "renamed": name, "to": new_name, "saved": False}


def sketch_status(sketches: list[str] | None, path_or_active: str):
    """Constrained status of the named sketches, or of every sketch in the part."""
    from . import sketch as skm

    doc = doc_for(path_or_active)
    out, seen = [], set()
    for f, _ in query.iter_features(doc, subfeatures=True):
        if f.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature") or f.Name in seen:
            continue
        seen.add(f.Name)
        if sketches and f.Name not in sketches:
            continue
        sk = W(f.GetSpecificFeature2(), "ISketch")
        st = int(sk.GetConstrainedStatus())
        out.append({"sketch": f.Name, "status": skm.STATUS.get(st, st), "fully_defined": st == skm.FULLY,
                    "segments": len(sk.GetSketchSegments() or []), "dimensions": skm.count_display_dims(f)})
    return {"document": doc.GetTitle(), "sketches": out,
            "all_fully_defined": all(s["fully_defined"] for s in out)}


def undo(steps: int, path_or_active: str):
    doc = doc_for(path_or_active)
    doc.EditUndo2(int(steps))
    mark_modified(doc)
    return {"document": doc.GetTitle(), "undone_steps": int(steps), "saved": False}


# --------------------------------------------------------------------------- assemblies


def insert_component(assembly: str, file: str, position_mm: list[float] | None, configuration: str,
                     rotation: list[list[float]] | None = None):
    adoc = doc_for(assembly)
    require(adoc, 2, "insert_component")
    p = abspath(file)
    if not os.path.exists(p):
        raise SolidWorksError(f"file not found: {p} (components must be saved files; use save_as first)")
    if os.path.splitext(p)[1].lower() not in (".sldprt", ".sldasm"):
        raise SolidWorksError("components must be .sldprt or .sldasm files; import STEP and save_as first")
    open_file(p)  # AddComponent needs the file loaded
    activate(adoc)
    x, y, z = (m(v) for v in (position_mm or [0, 0, 0]))
    comp = W(W(adoc, "IAssemblyDoc").AddComponent5(p, S.C.swAddComponentConfigOptions_CurrentSelectedConfig, "",
                                                   bool(configuration), configuration or "", x, y, z), "IComponent2")
    if comp is None:
        raise SolidWorksError(f"SolidWorks could not insert {p}")
    # AddComponent5 puts the component's bounding-box centre at (x, y, z); put its origin there,
    # turned by rotation (rows of the 3x3 matrix taking part axes to assembly axes).
    R = rotation or [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    axes = [R[i][j] for j in range(3) for i in range(3)]  # each part axis, as assembly components
    mu = W(app().GetMathUtility(), "IMathUtility")
    comp.Transform2 = W(mu.CreateTransform(_darr(axes + [x, y, z, 1, 0, 0, 0])), "IMathTransform")
    adoc.EditRebuild3()
    mark_modified(adoc)
    return {"assembly": adoc.GetTitle(), "component": comp.Name2, "file": p, **query.placement(comp), "saved": False}


_MATE = {
    "coincident": 0, "concentric": 1, "perpendicular": 2, "parallel": 3, "tangent": 4, "distance": 5, "angle": 6,
    "lock": 16,
}
_MATE_ALIGN = {"aligned": 0, "anti_aligned": 1, "closest": 2}


def add_mate(assembly: str, mate_type: str, entities: list, value: float | None, alignment: str, flip: bool,
             lock_rotation: bool = False):
    adoc = doc_for(assembly)
    require(adoc, 2, "add_mate")
    t = (mate_type or "").lower()
    if t not in _MATE:
        raise SolidWorksError(f"mate_type must be one of {sorted(_MATE)}")
    if len(entities or []) != 2:
        raise SolidWorksError("a mate needs exactly two entities, e.g. [{'face': [..]}, {'face': [..]}] in assembly mm")
    if t in ("distance", "angle") and value is None:
        raise SolidWorksError(f"a {t} mate needs value (mm or degrees)")
    activate(adoc)
    adoc.ClearSelection2(True)
    _sel_many(adoc, entities, mark=1)
    dist = m(value) if t == "distance" else 0.0
    ang = rad(value) if t == "angle" else 0.0
    a = W(adoc, "IAssemblyDoc")
    res = a.AddMate5(_MATE[t], _MATE_ALIGN.get((alignment or "closest").lower(), 2), flip, dist, dist, dist, 1.0, 1.0,
                     ang, ang, ang, False, bool(lock_rotation), 0)
    mate, err = (res if isinstance(res, tuple) else (res, None))
    adoc.ClearSelection2(True)
    if mate is None:
        names = [n for n in dir(S.C) if n.startswith("swAddMateError_") and getattr(S.C, n) == err]
        raise SolidWorksError(f"SolidWorks did not add the mate: {names or err}")
    adoc.EditRebuild3()
    mark_modified(adoc)
    name = None
    for f, _ in query.iter_features(adoc):
        if f.GetTypeName2() == "MateGroup":
            s = W(f.GetFirstSubFeature(), "IFeature")
            while s is not None:
                name = s.Name
                s = W(s.GetNextSubFeature(), "IFeature")
    return {"assembly": adoc.GetTitle(), "mate": name, "type": t, "saved": False,
            "note": "list_components shows where the solver moved the components"}
