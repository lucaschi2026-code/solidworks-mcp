"""COM plumbing shared by every tool: connection, typed wrappers, document lookup, helpers.

Everything in this module must run on the single COM thread (see ``run``).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import math
import os
import sys
import winreg
from typing import Any

import pythoncom
import pywintypes
from win32com.client import VARIANT, gencache

try:  # mcp >= 2
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp.exceptions import ToolError

log = logging.getLogger("solidworks_mcp")

PROGID = "SldWorks.Application"
NATIVE_TYPES = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}
IMPORT_EXTS = {".step", ".stp", ".igs", ".iges", ".x_t", ".x_b", ".sat", ".stl", ".3mf", ".obj", ".wrl"}
KIND = {1: "part", 2: "assembly", 3: "drawing"}

_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="solidworks-com", initializer=pythoncom.CoInitialize
)


class SolidWorksError(ToolError):
    """Expected failure; the SDK passes the message to the client."""


class S:
    """State that lives on the COM thread only."""

    sw = None  # generated sldworks module
    C = None  # generated swconst constants
    app = None  # ISldWorks
    install_dir: str | None = None
    # normcase(abs source path) -> IModelDoc2 it was imported into (titles can repeat)
    imports: dict[str, Any] = {}
    opened_by_server: set[str] = set()  # titles this server opened, imported or created
    modified_by_server: set[str] = set()  # titles this server changed (dimensions, features...)


# --------------------------------------------------------------------------- connection


def _install_dir() -> str:
    env = os.environ.get("SOLIDWORKS_DIR")
    if env:
        return env
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, PROGID + r"\CLSID") as k:
        clsid = winreg.QueryValue(k, None)
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\LocalServer32") as k:
        exe = winreg.QueryValue(k, None)
    exe = exe.strip().strip('"').split('"')[0]
    if exe.lower().endswith((" /automation", " -automation")):
        exe = exe.rsplit(" ", 1)[0]
    folder = os.path.dirname(exe)
    with contextlib.suppress(Exception):
        import win32api

        folder = win32api.GetLongPathName(folder)
    return folder


def _load_typelibs() -> None:
    if S.sw is not None:
        return
    S.install_dir = _install_dir()
    mods = []
    for name in ("sldworks.tlb", "swconst.tlb"):
        path = os.path.join(S.install_dir, name)
        if not os.path.exists(path):
            raise SolidWorksError(f"{path} not found; set SOLIDWORKS_DIR to the SolidWorks install folder")
        attr = pythoncom.LoadTypeLib(path).GetLibAttr()
        with contextlib.redirect_stdout(sys.stderr):  # makepy may print; stdout is the MCP pipe
            mods.append(gencache.EnsureModule(str(attr[0]), attr[1], attr[3], attr[4]))
    S.sw, swconst = mods
    S.C = swconst.constants


def W(obj, iface: str):
    """Wrap a raw COM object in the generated early-bound class for ``iface``.

    SolidWorks exposes no runtime type info, so CastTo/EnsureDispatch cannot do this.
    """
    if obj is None:
        return None
    return getattr(S.sw, iface)(obj._oleobj_ if hasattr(obj, "_oleobj_") else obj)


def app():
    _load_typelibs()
    if S.app is not None:
        try:
            S.app.RevisionNumber()
            return S.app
        except pywintypes.com_error:
            log.info("lost SolidWorks connection; reconnecting")
            S.app = None
            S.imports.clear()
            S.opened_by_server.clear()
            S.modified_by_server.clear()
    try:
        unk = pythoncom.GetActiveObject(pywintypes.IID(PROGID))
        raw = unk.QueryInterface(pythoncom.IID_IDispatch)
        log.info("attached to running SolidWorks")
    except pywintypes.com_error:
        log.info("starting SolidWorks (this can take 30 s or more)")
        raw = pythoncom.CoCreateInstance(PROGID, None, pythoncom.CLSCTX_LOCAL_SERVER, pythoncom.IID_IDispatch)
    a = W(raw, "ISldWorks")
    a.Visible = True
    with contextlib.suppress(Exception):
        a.UserControl = True  # keep SolidWorks running when this server exits
    S.app = a
    return a


def C():
    _load_typelibs()
    return S.C


def enum_names(prefix: str, value: int, flags: bool = False) -> list[str]:
    names = [n for n in dir(S.C) if n.startswith(prefix)]
    if flags:
        return [n for n in names if getattr(S.C, n) and value & getattr(S.C, n) == getattr(S.C, n)]
    return [n for n in names if getattr(S.C, n) == value]


# --------------------------------------------------------------------------- run on the COM thread


async def run(fn, *args, **kwargs) -> str:
    loop = asyncio.get_running_loop()

    def call():
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = fn(*args, **kwargs)
        except SolidWorksError:
            raise
        except pywintypes.com_error as e:
            hr, msg, exc, _ = e.args
            detail = exc[2] if exc and len(exc) > 2 and exc[2] else msg
            raise SolidWorksError(f"SolidWorks COM error {hr:#010x}: {detail}") from None
        except Exception as e:
            log.exception("tool %s failed", getattr(fn, "__name__", fn))
            raise SolidWorksError(f"{type(e).__name__}: {e}") from None
        return result if isinstance(result, str) else json.dumps(result, indent=1)

    return await loop.run_in_executor(_executor, call)


# --------------------------------------------------------------------------- paths and documents


def abspath(path: str) -> str:
    path = os.path.expandvars(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isabs(path):
        path = os.path.join(os.environ.get("SOLIDWORKS_MCP_ROOT", os.getcwd()), path)
    return os.path.normpath(path)


def key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def open_docs() -> list:
    # Invoke GetDocuments raw: the generated wrapper asks every element for type info
    # (which SolidWorks does not provide), costing ~15 ms per loaded document.
    a = app()
    dispid = a._oleobj_.GetIDsOfNames("GetDocuments")
    raw = a._oleobj_.InvokeTypes(dispid, 0, pythoncom.DISPATCH_METHOD, (pythoncom.VT_VARIANT, 0), ())
    return [W(d, "IModelDoc2") for d in (raw or [])]


def _by_name(name: str):
    with contextlib.suppress(pywintypes.com_error):
        return W(app().GetOpenDocumentByName(name), "IModelDoc2")
    return None


def find_open(ref: str):
    """Find an open document by full path, title, or the source file it was imported from."""
    r = ref.strip().strip('"')
    p = abspath(r)
    for name in (p, r):
        d = _by_name(name)
        if d is not None:
            return d
    # Unsaved documents (imports, new parts) are not found by GetOpenDocumentByName: scan.
    mapped = S.imports.get(key(p))
    docs = open_docs()
    if mapped is not None:
        for d in docs:
            if d._oleobj_ == mapped._oleobj_:  # same COM object (IUnknown identity)
                return d
        del S.imports[key(p)]  # it was closed
    stem, ext = os.path.splitext(os.path.basename(p))
    import_titles = {f"{stem}.sldprt".lower(), f"{stem}.sldasm".lower()} if ext.lower() in IMPORT_EXTS else set()
    fallback = None
    for d in docs:
        title = d.GetTitle().lower()
        if title == r.lower():
            return d
        path = d.GetPathName()
        if path and key(path) == key(p):
            return d
        if fallback is None and not path and title in import_titles and d.Visible:
            fallback = d  # an unsaved import of this file, e.g. from an earlier session
    if fallback is not None:
        S.imports[key(p)] = fallback
    return fallback


def source_of(doc) -> str | None:
    return next((s for s, d in S.imports.items() if d._oleobj_ == doc._oleobj_), None)


def describe(doc) -> dict[str, Any]:
    path = doc.GetPathName()
    t = doc.GetType()
    info: dict[str, Any] = {
        "title": doc.GetTitle(),
        "kind": KIND.get(t, f"type {t}"),
        "path": path or None,
        "saved_on_disk": bool(path) and os.path.exists(path),
        "read_only": bool(doc.IsOpenedReadOnly()),
        "unsaved_changes": bool(doc.GetSaveFlag()),
        "visible": bool(doc.Visible),
    }
    with contextlib.suppress(Exception):
        info["configuration"] = W(doc.GetActiveConfiguration(), "IConfiguration").Name
    src = source_of(doc)
    if src:
        info["imported_from"] = src
    return info


def open_file(path: str):
    """Open a native file read-only, or import a foreign file into a new unsaved document."""
    a = app()
    p = abspath(path)
    if not os.path.exists(p):
        raise SolidWorksError(f"file not found: {p}")
    existing = find_open(p)
    if existing is not None:
        return existing, {"already_open": True}
    ext = os.path.splitext(p)[1].lower()
    c = S.C
    if ext in NATIVE_TYPES:
        doc, err, warn = a.OpenDoc6(p, NATIVE_TYPES[ext], c.swOpenDocOptions_Silent | c.swOpenDocOptions_ReadOnly, "", 0, 0)
        if doc is None:
            raise SolidWorksError(f"SolidWorks could not open {p}: errors={enum_names('swFileLoadError_', err, True) or err}")
        doc = W(doc, "IModelDoc2")
        extra: dict[str, Any] = {"opened_read_only": True}
        if warn:
            extra["load_warnings"] = enum_names("swFileLoadWarning_", warn, True) or warn
    elif ext in IMPORT_EXTS:
        imp = a.GetImportFileData(p)
        doc, err = a.LoadFile4(p, "r", imp, 0)
        if doc is None:
            raise SolidWorksError(f"SolidWorks could not import {p}: errors={enum_names('swFileLoadError_', err, True) or err}")
        doc = W(doc, "IModelDoc2")
        S.imports[key(p)] = doc
        extra = {"imported": True, "note": "imported into a new, unsaved SolidWorks document; nothing was written to disk"}
    else:
        raise SolidWorksError(f"unsupported file type {ext!r}; native: {sorted(NATIVE_TYPES)}, import: {sorted(IMPORT_EXTS)}")
    S.opened_by_server.add(doc.GetTitle())
    return doc, extra


def doc_for(path_or_active: str | None):
    """Resolve 'active'/empty to the active document; otherwise an open doc, else open it."""
    if not path_or_active or path_or_active.strip().lower() in ("active", "current"):
        d = app().ActiveDoc
        if d is None:
            raise SolidWorksError("no active document in SolidWorks; pass a path or call open_document first")
        return W(d, "IModelDoc2")
    d = find_open(path_or_active)
    return d if d is not None else open_file(path_or_active)[0]


def require(doc, kind: int, what: str):
    if doc.GetType() != kind:
        raise SolidWorksError(f"{doc.GetTitle()} is a {KIND.get(doc.GetType())}; {what} needs a {KIND[kind]}")


def activate(doc) -> None:
    a = app()
    act = W(a.ActiveDoc, "IModelDoc2")
    if act is None or act._oleobj_ != doc._oleobj_:
        a.ActivateDoc3(doc.GetTitle(), False, S.C.swDontRebuildActiveDoc, 0)


def mark_modified(doc) -> None:
    S.modified_by_server.add(doc.GetTitle())


# --------------------------------------------------------------------------- selection


def feature_by_name(doc, name: str):
    """FeatureByName lives on PartDoc/AssemblyDoc/DrawingDoc, not ModelDoc2."""
    iface = {1: "IPartDoc", 2: "IAssemblyDoc", 3: "IDrawingDoc"}.get(doc.GetType())
    if iface is None:
        return None
    return W(W(doc, iface).FeatureByName(name), "IFeature")


def select_ref(doc, ref: Any, append: bool, mark: int = 0) -> None:
    """Select a feature/plane/sketch/axis by name, or an edge/face/vertex by a point on it (mm).

    ``ref`` is a name string, or {"edge": [x, y, z]}, {"face": [...]}, {"vertex": [...]},
    all in model (or assembly) coordinates in mm.
    """
    if isinstance(ref, str):
        feat = feature_by_name(doc, ref)
        if feat is not None:
            if not feat.Select2(append, mark):
                raise SolidWorksError(f"could not select {ref!r}")
            return
        # sketch segments ("Line1@Sketch1"), components, etc.
        for typ in ("EXTSKETCHSEGMENT", "SKETCHSEGMENT", "COMPONENT", "AXIS", "PLANE"):
            if doc.Extension.SelectByID2(ref, typ, 0, 0, 0, append, mark, None, 0):
                return
        raise SolidWorksError(f"nothing named {ref!r} in {doc.GetTitle()}")
    comp = None
    if isinstance(ref, dict) and "component" in ref and len(ref) == 2:
        ref = dict(ref)
        comp = ref.pop("component")
    if isinstance(ref, dict) and len(ref) == 1:
        (kind, pt), = ref.items()
        kind = {"point": "vertex"}.get(kind.lower(), kind.lower())
        typ = {"edge": "EDGE", "face": "FACE", "vertex": "VERTEX"}.get(kind)
        if typ and isinstance(pt, (list, tuple)) and len(pt) == 3:
            x, y, z = (float(v) / 1000.0 for v in pt)
            if doc.GetType() == 1:
                _pick_part_entity(doc, kind, (x, y, z), append, mark)
                return
            if doc.GetType() == 2:
                _pick_assembly_entity(doc, kind, (x, y, z), append, mark, comp)
                return
            if not doc.Extension.SelectByID2("", typ, x, y, z, append, mark, None, 0):
                raise SolidWorksError(f"no {kind} found at {list(pt)} mm; use get_topology to find points on edges/faces")
            return
    raise SolidWorksError(f"bad reference {ref!r}: use a name, or {{'edge'|'face'|'vertex': [x, y, z]}} in mm")


PICK_TOLERANCE_M = 0.5e-3


def _nearest(bodies, kind: str, p):
    best, best_d = None, math.inf
    for b in bodies or []:
        b = W(b, "IBody2")
        ents = {"face": b.GetFaces, "edge": b.GetEdges, "vertex": b.GetVertices}[kind]() or []
        for e in ents:
            if kind == "face":
                q = W(e, "IFace2").GetClosestPointOn(*p)
            elif kind == "edge":
                q = W(e, "IEdge").GetClosestPointOn(*p)
            else:
                q = W(e, "IVertex").GetPoint()
            if q is None:
                continue
            d = math.dist(p, q[:3])
            if d < best_d:
                best, best_d = e, d
    return best, best_d


def _pick_part_entity(doc, kind: str, p, append: bool, mark: int) -> None:
    """Select the face/edge/vertex nearest to point p (metres) by searching the part's bodies.

    SelectByID2 with coordinates is unreliable for faces (it depends on the view), so search
    the geometry instead and select the entity itself.
    """
    bodies = W(doc, "IPartDoc").GetBodies2(S.C.swSolidBody, True) or []
    best, best_d = _nearest(bodies, kind, p)
    _select_entity(doc, kind, p, best, best_d, append, mark)


def comp_matrix(comp):
    """A component's placement in the top assembly (for one in a subassembly too): 9 axis
    components (each row a component axis), origin, scale."""
    t = None
    with contextlib.suppress(Exception):
        t = comp.GetTotalTransform(True)
    return W(t or comp.Transform2, "IMathTransform").ArrayData


def _to_local(comp, p):
    """Assembly point -> component frame (rows 0-8 are the component axes, then origin)."""
    a = comp_matrix(comp)
    d = [p[j] - a[9 + j] for j in range(3)]
    return tuple(sum(d[j] * a[3 * i + j] for j in range(3)) for i in range(3))


def _pick_assembly_entity(doc, kind: str, p, append: bool, mark: int, only: str | None = None) -> None:
    """Like _pick_part_entity, over every part component (or only the component named `only`,
    for faces that touch another component's). Entities reached through a component's bodies
    select in the assembly's context (with the right component)."""
    best, best_d = None, math.inf

    def visit(comps):
        nonlocal best, best_d
        for c in comps or []:
            c = W(c, "IComponent2")
            if c.IsSuppressed():
                continue
            if only and c.GetPathName().lower().endswith(".sldprt") and only not in (c.Name2, c.Name2.split("/")[-1]):
                continue
            if c.GetPathName().lower().endswith(".sldprt"):
                res = c.GetBodies3(S.C.swSolidBody)
                bodies = res[0] if isinstance(res, tuple) else res
                e, d = _nearest(bodies, kind, _to_local(c, p))
                if d < best_d:
                    best, best_d = e, d
            else:
                visit(c.GetChildren())

    visit(W(doc, "IAssemblyDoc").GetComponents(True))
    _select_entity(doc, kind, p, best, best_d, append, mark)


def _select_entity(doc, kind, p, best, best_d, append, mark) -> None:
    if best is None or best_d > PICK_TOLERANCE_M:
        near = f" (nearest is {best_d * 1000:.3f} mm away)" if best is not None else ""
        raise SolidWorksError(
            f"no {kind} within {PICK_TOLERANCE_M * 1000} mm of {[round(v * 1000, 4) for v in p]} mm{near}; "
            "use get_topology to find points on faces/edges"
        )
    sd = W(W(doc.SelectionManager, "ISelectionMgr").CreateSelectData(), "ISelectData")
    sd.Mark = mark
    if not W(best, "IEntity").Select4(append, sd):
        raise SolidWorksError(f"SolidWorks would not select the {kind} at {[round(v * 1000, 4) for v in p]} mm")


def select_many(doc, refs, mark: int = 0, append_first: bool = False) -> None:
    for i, r in enumerate(refs or []):
        select_ref(doc, r, append_first or i > 0, mark)


# --------------------------------------------------------------------------- numbers


def r(x: float, nd: int = 4) -> float:
    return round(float(x), nd)


def mm(v) -> list[float]:
    return [r(a * 1000.0) for a in v]


def m(v_mm: float) -> float:
    return float(v_mm) / 1000.0


def rad(deg: float) -> float:
    return math.radians(float(deg))


def empty_variant():
    return VARIANT(pythoncom.VT_EMPTY, None)


def snapshot(folder: str) -> dict[str, float]:
    out = {}
    with contextlib.suppress(FileNotFoundError):
        for e in os.scandir(folder):
            if e.is_file():
                out[e.path] = e.stat().st_mtime
    return out
