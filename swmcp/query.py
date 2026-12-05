"""Read-only tools: open, list, mass properties, features, components, box, dimensions,
topology, mates, configurations, materials."""

from __future__ import annotations

import contextlib
import math
import os
import xml.etree.ElementTree as ET
from typing import Any

from .core import KIND, NATIVE_TYPES, S, SolidWorksError, W, app, describe, doc_for, mm, open_docs, open_file, r, require


def open_document(path: str):
    doc, extra = open_file(path)
    info = describe(doc)
    info.update(extra)
    if doc.GetType() == 2:
        a = W(doc, "IAssemblyDoc")
        info["components_top_level"] = len(a.GetComponents(True) or [])
        info["components_total"] = len(a.GetComponents(False) or [])
    elif doc.GetType() == 1:
        info["solid_bodies"] = len(W(doc, "IPartDoc").GetBodies2(S.C.swSolidBody, False) or [])
    return info


def list_open_documents(include_hidden: bool):
    a = app()
    active = a.ActiveDoc
    active_title = W(active, "IModelDoc2").GetTitle() if active is not None else None
    docs, hidden = [], 0
    for d in open_docs():
        if not include_hidden and not d.Visible:
            hidden += 1
            continue
        info = describe(d)
        info["active"] = info["title"] == active_title
        docs.append(info)
    return {
        "solidworks": {"revision": a.RevisionNumber(), "install_dir": S.install_dir},
        "documents": docs,
        "hidden_documents_not_listed": hidden,
    }


def material_of(doc, config: str = "") -> str | None:
    if doc is None or doc.GetType() != 1:
        return None
    name, _db = W(doc, "IPartDoc").GetMaterialPropertyName2(config, "")
    return name or None


def mass_properties(path_or_active: str, density_kg_m3: float | None):
    doc = doc_for(path_or_active)
    mp = W(doc.Extension.CreateMassProperty(), "IMassProperty")
    if mp is None:
        raise SolidWorksError("SolidWorks returned no mass properties (empty document?)")
    # Read Mass before anything else: on SolidWorks 2026 reading Volume first makes the
    # mass-property object compute with a density of 1 kg/m^3.
    mass = mp.Mass
    density = mp.Density
    vol = mp.Volume
    res: dict[str, Any] = {
        "document": doc.GetTitle(),
        "kind": KIND.get(doc.GetType()),
        "mass_g": r(mass * 1000.0),
        "volume_mm3": r(vol * 1e9, 2),
        "surface_area_mm2": r(mp.SurfaceArea * 1e6, 2),
        "density_kg_m3": r(density, 2),
        "centre_of_mass_mm": mm(mp.CenterOfMass),
    }
    if doc.GetType() == 1 and vol > 0 and abs(mass - vol * density) > 1e-6 * max(mass, 1e-9):
        res["warning"] = "mass != volume x density; SolidWorks result may be inconsistent"
    with contextlib.suppress(Exception):
        mi = mp.GetMomentOfInertia(S.C.swMassPropertyMomentAboutCenterOfMass)
        res["inertia_about_com_kg_mm2"] = [[r(mi[3 * i + j] * 1e6, 3) for j in range(3)] for i in range(3)]
    if doc.GetType() == 1:
        mat = material_of(doc)
        res["material"] = mat
        if not mat:
            res["note"] = "no material set; SolidWorks uses its default density (1000 kg/m^3). Use set_material."
    else:
        res["note"] = "assembly mass uses each component's own material/density; see list_components(with_materials=true)"
    if density_kg_m3:
        res["mass_at_given_density_g"] = r(vol * density_kg_m3 * 1000.0)
        res["given_density_kg_m3"] = density_kg_m3
    res["frame"] = "document origin, SolidWorks axes"
    return res


FOLDER_TYPES = {
    "CommentsFolder", "FavoriteFolder", "HistoryFolder", "SelectionSetFolder", "SensorFolder",
    "DocsFolder", "DetailCabinet", "SurfaceBodyFolder", "SolidBodyFolder", "EnvFolder",
    "InkMarkupFolder", "EqnFolder", "MaterialFolder", "ProfileFeature_FOLDER", "MateGroup",
    "BlockFolder", "CutListFolder", "RefAxisFolder", "LiveSectionFolder",
}


def iter_features(doc, subfeatures: bool = False):
    f = W(doc.FirstFeature(), "IFeature")
    while f is not None:
        yield f, 0
        if subfeatures:
            s = W(f.GetFirstSubFeature(), "IFeature")
            while s is not None:
                yield s, 1
                s = W(s.GetNextSubFeature(), "IFeature")
        f = W(f.GetNextFeature(), "IFeature")


def list_features(path_or_active: str, include_folders: bool, include_subfeatures: bool, limit: int):
    doc = doc_for(path_or_active)
    out: list[dict[str, Any]] = []
    truncated = False
    for f, depth in iter_features(doc, False):
        if len(out) >= limit:
            truncated = True
            break
        tn = f.GetTypeName2()
        if not include_folders and tn in FOLDER_TYPES:
            continue
        item: dict[str, Any] = {"name": f.Name, "type": tn}
        if f.IsSuppressed():
            item["suppressed"] = True
        if include_subfeatures:
            subs = []
            s = W(f.GetFirstSubFeature(), "IFeature")
            while s is not None:
                subs.append({"name": s.Name, "type": s.GetTypeName2()})
                s = W(s.GetNextSubFeature(), "IFeature")
            if subs:
                item["subfeatures"] = subs
        out.append(item)
    return {"document": doc.GetTitle(), "features": out, "truncated": truncated}


def placement(comp) -> dict[str, Any]:
    tr = W(comp.Transform2, "IMathTransform")
    if tr is None:
        return {}
    a = tr.ArrayData
    return {
        "origin_mm": mm(a[9:12]),
        "x_axis": [r(v, 6) for v in a[0:3]],
        "y_axis": [r(v, 6) for v in a[3:6]],
        "z_axis": [r(v, 6) for v in a[6:9]],
        **({"scale": r(a[12], 6)} if abs(a[12] - 1.0) > 1e-9 else {}),
    }


def iter_components(adoc, top_level_only: bool = False):
    def visit(comps, depth):
        for c in comps or []:
            c = W(c, "IComponent2")
            yield c, depth
            if not top_level_only:
                yield from visit(c.GetChildren(), depth + 1)

    yield from visit(W(adoc, "IAssemblyDoc").GetComponents(True), 0)


def list_components(assembly: str, top_level_only: bool, with_materials: bool, limit: int):
    doc = doc_for(assembly)
    require(doc, 2, "list_components")
    out: list[dict[str, Any]] = []
    for c, depth in iter_components(doc, top_level_only):
        if len(out) >= limit:
            break
        path = c.GetPathName()
        item: dict[str, Any] = {
            "name": c.Name2,
            "depth": depth,
            "kind": KIND.get(NATIVE_TYPES.get(os.path.splitext(path)[1].lower(), 0), "unknown"),
            "file": path,
            "file_on_disk": bool(path) and os.path.exists(path),
            "configuration": c.ReferencedConfiguration,
        }
        if c.IsSuppressed():
            item["suppressed"] = True
        if c.IsHidden(False):
            item["hidden"] = True
        if c.IsFixed():
            item["fixed"] = True
        item.update(placement(c))
        if with_materials and item["kind"] == "part":
            with contextlib.suppress(Exception):
                item["material"] = material_of(W(c.GetModelDoc2(), "IModelDoc2"), c.ReferencedConfiguration)
        out.append(item)
    return {
        "assembly": doc.GetTitle(),
        "placement_note": "origin_mm and x/y/z_axis give each component's frame in the root assembly frame",
        "components": out,
        "truncated": len(out) >= limit,
    }


def part_box(doc) -> list[float]:
    bodies = W(doc, "IPartDoc").GetBodies2(S.C.swSolidBody, True) or []
    lo = [math.inf] * 3
    hi = [-math.inf] * 3
    for b in bodies:
        b = W(b, "IBody2")
        for i in range(3):
            d = [0, 0, 0]
            d[i] = 1
            hi[i] = max(hi[i], b.GetExtremePoint(*d)[1 + i])
            d[i] = -1
            lo[i] = min(lo[i], b.GetExtremePoint(*d)[1 + i])
    return lo + hi if bodies else []


def bounding_box(path_or_active: str):
    doc = doc_for(path_or_active)
    t = doc.GetType()
    if t == 1:
        box = part_box(doc)
        method = "exact: extreme points of visible solid bodies"
        if not box:
            box, method = list(W(doc, "IPartDoc").GetPartBox(True)), "PartDoc.GetPartBox (no solid bodies)"
    elif t == 2:
        box, method = list(W(doc, "IAssemblyDoc").GetBox(0)), "AssemblyDoc.GetBox (solids, SolidWorks' own box)"
    else:
        raise SolidWorksError("bounding box is only available for parts and assemblies")
    if all(abs(v) < 1e-12 for v in box):
        raise SolidWorksError("SolidWorks returned an empty box (empty model, or graphics not ready: retry)")
    mn, mx = box[:3], box[3:]
    return {
        "document": doc.GetTitle(),
        "min_mm": mm(mn),
        "max_mm": mm(mx),
        "size_mm": [r((b - a) * 1000.0) for a, b in zip(mn, mx)],
        "method": method,
        "frame": "document origin, SolidWorks axes",
    }


def dim_info(dim) -> dict[str, Any]:
    c = S.C
    t = dim.GetType()
    v = dim.SystemValue
    info: dict[str, Any] = {"name": dim.FullName}
    if t == c.swDimensionParamTypeDoubleLinear:
        info.update(value=r(v * 1000.0, 6), units="mm")
    elif t == c.swDimensionParamTypeDoubleAngular:
        info.update(value=r(math.degrees(v), 6), units="deg")
    else:
        info.update(value=v, units="")
    if dim.DrivenState == c.swDimensionDriven:
        info["driven"] = True
    return info


def list_dimensions(path_or_active: str, limit: int):
    doc = doc_for(path_or_active)
    out, seen = [], set()
    for f, _ in iter_features(doc, True):
        dd = W(f.GetFirstDisplayDimension(), "IDisplayDimension")
        while dd is not None and len(out) < limit:
            dim = W(dd.GetDimension2(0), "IDimension")
            if dim is not None and dim.FullName not in seen:
                seen.add(dim.FullName)
                info = dim_info(dim)
                info["feature"] = f.Name
                out.append(info)
            dd = W(f.GetNextDisplayDimension(dd), "IDisplayDimension")
        if len(out) >= limit:
            break
    return {"document": doc.GetTitle(), "dimensions": out, "truncated": len(out) >= limit}


# --------------------------------------------------------------------------- topology


def _face_info(face) -> dict[str, Any]:
    surf = W(face.GetSurface(), "ISurface")
    info: dict[str, Any] = {"area_mm2": r(face.GetArea() * 1e6, 3)}
    u0, u1, v0, v1 = face.GetUVBounds()
    p = surf.Evaluate((u0 + u1) / 2, (v0 + v1) / 2, 0, 0)
    on = face.GetClosestPointOn(p[0], p[1], p[2])
    info["point_mm"] = mm(on[:3])
    if surf.IsPlane():
        n = list(face.Normal)  # outward normal of the (planar) face
        info.update(type="plane", normal=[r(v, 6) + 0.0 for v in n])
    elif surf.IsCylinder():
        cp = surf.CylinderParams  # origin xyz, axis xyz, radius
        info.update(type="cylinder", axis_point_mm=mm(cp[:3]), axis=[r(v, 6) for v in cp[3:6]], radius_mm=r(cp[6] * 1000))
    elif surf.IsCone():
        info["type"] = "cone"
    elif surf.IsSphere():
        sp = surf.SphereParams
        info.update(type="sphere", centre_mm=mm(sp[:3]), radius_mm=r(sp[3] * 1000))
    elif surf.IsTorus():
        info["type"] = "torus"
    else:
        info["type"] = "other"
    return info


def _edge_info(edge) -> dict[str, Any]:
    curve = W(edge.GetCurve(), "ICurve")
    cp = edge.GetCurveParams2()  # start xyz, end xyz, tstart, tend, ...
    t0, t1 = cp[6], cp[7]
    mid = curve.Evaluate2((t0 + t1) / 2, 0)
    info: dict[str, Any] = {"point_mm": mm(mid[:3]), "start_mm": mm(cp[0:3]), "end_mm": mm(cp[3:6])}
    if curve.IsLine():
        info["type"] = "line"
        info["length_mm"] = r(math.dist(cp[0:3], cp[3:6]) * 1000)
    elif curve.IsCircle():
        cc = curve.CircleParams  # centre xyz, axis xyz, radius
        full = math.dist(cp[0:3], cp[3:6]) < 1e-9
        info.update(type="circle" if full else "arc", centre_mm=mm(cc[:3]), axis=[r(v, 6) for v in cc[3:6]], radius_mm=r(cc[6] * 1000))
    else:
        info["type"] = "curve"
    return info


def get_topology(path_or_active: str, max_items: int, kinds: str):
    doc = doc_for(path_or_active)
    require(doc, 1, "get_topology")
    bodies = W(doc, "IPartDoc").GetBodies2(S.C.swSolidBody, True) or []
    faces: list[dict] = []
    edges: list[dict] = []
    want_f = kinds in ("all", "faces")
    want_e = kinds in ("all", "edges")
    for bi, b in enumerate(bodies):
        b = W(b, "IBody2")
        if want_f:
            for f in b.GetFaces() or []:
                if len(faces) >= max_items:
                    break
                with contextlib.suppress(Exception):
                    faces.append({"body": bi, **_face_info(W(f, "IFace2"))})
        if want_e:
            for e in b.GetEdges() or []:
                if len(edges) >= max_items:
                    break
                with contextlib.suppress(Exception):
                    edges.append({"body": bi, **_edge_info(W(e, "IEdge"))})
    res: dict[str, Any] = {
        "document": doc.GetTitle(),
        "solid_bodies": len(bodies),
        "note": "pass point_mm as {'face': [...]} or {'edge': [...]} to modelling tools to pick that face/edge",
    }
    if want_f:
        res["faces"] = faces
    if want_e:
        res["edges"] = edges
    res["truncated"] = len(faces) >= max_items or len(edges) >= max_items
    return res


# --------------------------------------------------------------------------- mates


_MATE_TYPES = {
    0: "coincident", 1: "concentric", 2: "perpendicular", 3: "parallel", 4: "tangent", 5: "distance",
    6: "angle", 7: "unknown", 8: "symmetric", 9: "cam_follower", 10: "gear", 11: "width",
    12: "lock_to_sketch", 13: "rack_pinion", 14: "max_mates", 15: "path", 16: "lock", 17: "screw",
    18: "linear_coupler", 19: "universal_joint", 20: "coordinate", 21: "slot", 22: "hinge",
    23: "slider", 24: "profile_center", 25: "magnetic",
}
_ALIGN = {0: "aligned", 1: "anti_aligned", 2: "closest"}
_ENTITY_TYPES = {  # MateEntity2.ReferenceType2 is a swSelectType_e
    1: "edge", 2: "face", 3: "vertex", 4: "plane", 5: "axis", 11: "point", 20: "component",
}


def list_mates(assembly: str, limit: int):
    doc = doc_for(assembly)
    require(doc, 2, "list_mates")
    out: list[dict[str, Any]] = []
    for f, _ in iter_features(doc, False):
        if f.GetTypeName2() != "MateGroup":
            continue
        s = W(f.GetFirstSubFeature(), "IFeature")
        while s is not None and len(out) < limit:
            item: dict[str, Any] = {"name": s.Name, "feature_type": s.GetTypeName2()}
            if s.IsSuppressed():
                item["suppressed"] = True
            with contextlib.suppress(Exception):
                mate = W(s.GetSpecificFeature2(), "IMate2")
                item["type"] = _MATE_TYPES.get(mate.Type, mate.Type)
                item["alignment"] = _ALIGN.get(mate.Alignment, mate.Alignment)
                ents = []
                for i in range(mate.GetMateEntityCount()):
                    me = W(mate.MateEntity(i), "IMateEntity2")
                    comp = W(me.ReferenceComponent, "IComponent2")
                    ents.append({"component": comp.Name2 if comp is not None else None,
                                 "entity_type": _ENTITY_TYPES.get(me.ReferenceType2, me.ReferenceType2)})
                item["entities"] = ents
            with contextlib.suppress(Exception):
                dd = W(s.GetFirstDisplayDimension(), "IDisplayDimension")
                if dd is not None:
                    item["value"] = dim_info(W(dd.GetDimension2(0), "IDimension"))
            out.append(item)
            s = W(s.GetNextSubFeature(), "IFeature")
    return {"assembly": doc.GetTitle(), "mates": out, "truncated": len(out) >= limit}


# --------------------------------------------------------------------------- configurations


def list_configurations(path_or_active: str):
    doc = doc_for(path_or_active)
    active = W(doc.GetActiveConfiguration(), "IConfiguration").Name
    return {"document": doc.GetTitle(), "active": active, "configurations": list(doc.GetConfigurationNames() or [])}


# --------------------------------------------------------------------------- materials


def _material_dbs() -> list[str]:
    dbs = list(app().GetMaterialDatabases() or [])
    return [d for d in dbs if d and os.path.exists(d)]


def list_materials(query: str, limit: int):
    q = query.strip().lower()
    out: list[dict[str, Any]] = []
    for path in _material_dbs():
        db = os.path.splitext(os.path.basename(path))[0]
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        for cls in root.iter():
            if not cls.tag.endswith("classification"):
                continue
            for mat in cls:
                if not mat.tag.endswith("material"):
                    continue
                name = mat.get("name", "")
                if q and q not in name.lower() and q not in cls.get("name", "").lower():
                    continue
                item: dict[str, Any] = {"name": name, "classification": cls.get("name"), "database": db}
                for el in mat.iter():
                    if el.tag.endswith("DENS") and el.get("value"):
                        with contextlib.suppress(ValueError):
                            item["density_kg_m3"] = float(el.get("value"))
                        break
                out.append(item)
    # exact name matches first, then names starting with the query, then the rest
    out.sort(key=lambda it: (it["name"].lower() != q, not it["name"].lower().startswith(q), q not in it["name"].lower()))
    return {"materials": out[:limit], "truncated": len(out) > limit,
            "databases": sorted({os.path.splitext(os.path.basename(p))[0] for p in _material_dbs()})}
