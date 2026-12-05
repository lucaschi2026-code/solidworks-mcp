"""In-memory edits: dimensions, rebuild, materials, configurations, closing documents."""

from __future__ import annotations

import math
from typing import Any

from . import query
from .core import S, SolidWorksError, W, app, doc_for, enum_names, find_open, mark_modified, open_docs


def set_dimension(name: str, value: float, path_or_active: str, rebuild: bool):
    c = S.C
    doc = doc_for(path_or_active)
    dim = W(doc.Parameter(name), "IDimension")
    if dim is None:
        raise SolidWorksError(f"no dimension named {name!r} in {doc.GetTitle()}; use list_dimensions to see names like 'D1@Sketch1'")
    if dim.DrivenState == c.swDimensionDriven:
        raise SolidWorksError(f"{name} is a driven (reference) dimension and cannot be set")
    before = query.dim_info(dim)
    t = dim.GetType()
    sysval = (value / 1000.0 if t == c.swDimensionParamTypeDoubleLinear
              else math.radians(value) if t == c.swDimensionParamTypeDoubleAngular else value)
    status = dim.SetSystemValue3(sysval, c.swSetValue_InThisConfiguration, None)
    if status != c.swSetValue_Successful:
        raise SolidWorksError(f"SolidWorks refused the value: {enum_names('swSetValue_', status) or status}")
    mark_modified(doc)
    res: dict[str, Any] = {"document": doc.GetTitle(), "before": before, "after": query.dim_info(dim)}
    if rebuild:
        res["rebuild_ok"] = bool(doc.ForceRebuild3(False))
    res["saved"] = False
    return res


def rebuild(path_or_active: str):
    doc = doc_for(path_or_active)
    return {"document": doc.GetTitle(), "rebuild_ok": bool(doc.ForceRebuild3(False)), "saved": False}


def _set_mat(pdoc, material: str, database: str, config: str) -> None:
    W(pdoc, "IPartDoc").SetMaterialPropertyName2(config, database, material)
    got, _db = W(pdoc, "IPartDoc").GetMaterialPropertyName2(config, "")
    if (got or "").lower() != material.lower():
        raise SolidWorksError(
            f"SolidWorks did not apply material {material!r} from database {database!r} "
            f"(now {got!r}); use list_materials for exact names and databases"
        )
    mark_modified(pdoc)


def set_material(path_or_active: str, material: str, database: str, all_parts: bool):
    doc = doc_for(path_or_active)
    t = doc.GetType()
    if t == 1:
        cfg = W(doc.GetActiveConfiguration(), "IConfiguration").Name
        _set_mat(doc, material, database, cfg)
        mp = query.mass_properties(doc.GetTitle(), None)
        return {"document": doc.GetTitle(), "material": material, "database": database, "configuration": cfg,
                "mass_g": mp["mass_g"], "density_kg_m3": mp["density_kg_m3"], "saved": False}
    if t == 2:
        if not all_parts:
            raise SolidWorksError("this is an assembly: pass all_parts=true to set the material on every part in it")
        done, seen = [], set()
        for comp, _ in query.iter_components(doc):
            pdoc = W(comp.GetModelDoc2(), "IModelDoc2")
            if pdoc is None or pdoc.GetType() != 1:
                continue
            k = pdoc.GetTitle()
            if k in seen:
                continue
            seen.add(k)
            _set_mat(pdoc, material, database, comp.ReferencedConfiguration)
            done.append(k)
        mark_modified(doc)
        mp = query.mass_properties(doc.GetTitle(), None)
        return {"assembly": doc.GetTitle(), "material": material, "parts_changed": done, "mass_g": mp["mass_g"],
                "saved": False, "note": "set in each part document in memory; nothing was saved"}
    raise SolidWorksError("materials apply to parts and assemblies")


def activate_configuration(name: str, path_or_active: str):
    doc = doc_for(path_or_active)
    names = list(doc.GetConfigurationNames() or [])
    if name not in names:
        raise SolidWorksError(f"no configuration {name!r}; configurations: {names}")
    if not doc.ShowConfiguration2(name):
        raise SolidWorksError(f"SolidWorks could not activate {name!r}")
    return {"document": doc.GetTitle(), "active": name, "saved": False}


def add_configuration(name: str, path_or_active: str):
    doc = doc_for(path_or_active)
    if name in list(doc.GetConfigurationNames() or []):
        raise SolidWorksError(f"configuration {name!r} already exists")
    cfg = W(doc.AddConfiguration3(name, "", "", 0), "IConfiguration")
    if cfg is None:
        raise SolidWorksError(f"SolidWorks could not add configuration {name!r}")
    mark_modified(doc)
    return {"document": doc.GetTitle(), "added": name, "active": W(doc.GetActiveConfiguration(), "IConfiguration").Name,
            "saved": False}


def close_document(path_or_title: str, discard_changes: bool):
    doc = find_open(path_or_title)
    if doc is None:
        raise SolidWorksError(f"no open document matches {path_or_title!r}")
    title = doc.GetTitle()
    dirty = bool(doc.GetSaveFlag())
    ours_untouched = title in S.opened_by_server and title not in S.modified_by_server
    if dirty and not ours_untouched and not discard_changes:
        raise SolidWorksError(
            f"{title} has unsaved changes (made in SolidWorks or by modelling tools). "
            "Save it with save_as or in SolidWorks, or call again with discard_changes=true to drop them."
        )
    # CloseDoc works by title and closes the first match; unsaved docs can share a title
    # (IModelDoc2.Close/Quit are "not implemented"), so only close if ours is that first match.
    same = [d for d in open_docs() if d.GetTitle() == title]
    if same and same[0]._oleobj_ != doc._oleobj_:
        raise SolidWorksError(
            f"{len(same)} open documents are titled {title!r} and SolidWorks can only close the first by name; "
            "close this one in SolidWorks"
        )
    for k in [k for k, v in S.imports.items() if v._oleobj_ == doc._oleobj_]:
        del S.imports[k]
    app().CloseDoc(title)
    S.opened_by_server.discard(title)
    S.modified_by_server.discard(title)
    return {"closed": title, "discarded_unsaved_changes": dirty, "saved": False}
