"""Fully defined sketches: named entities, relations, dimensions and a constrained-status check.

A sketch is drawn exactly where asked (no snapping), then pinned down the way a designer would:
relations (coincident, horizontal, concentric, ...) and driving dimensions. ``define: true`` on an
entity adds the usual ones for its type (a circle's diameter and centre position, a rectangle's
width, height and corner position). Whatever is still free at the end can be dimensioned by
SolidWorks' own Fully Define Sketch (``fully_define='auto'``), and the result reports the sketch's
constrained status, so an under-defined sketch never goes unnoticed.

Entity references inside a sketch (``refs``):
  "origin"                   the part origin
  "c1"                       the entity with id c1 (its only segment, e.g. a circle or line)
  "c1.center" / ".start" / ".end"     a point of entity c1 (arcs, circles, lines)
  "r1.top" / ".bottom" / ".left" / ".right"   a side of rectangle r1; "r1.center" for a centre rectangle
  "r1.0" ... "r1.3"          the n-th segment entity r1 created
  {"at": [x, y]}             the sketch segment nearest this point (sketch mm, or model mm with coords='model')
  {"point": [x, y]}          the sketch point nearest this point
  "Right Plane", {"edge": [x, y, z]}, ...   model geometry outside the sketch (part mm)
"""

from __future__ import annotations

import contextlib
import math
from typing import Any

from .core import S, SolidWorksError, W, app, m, mm, r, rad, select_ref

STATUS = {1: "unknown", 2: "under defined", 3: "fully defined", 4: "over defined", 5: "no solution",
          6: "invalid solution", 7: "autosolve off"}
FULLY = 3

RELATIONS = {
    "coincident": "sgCOINCIDENT", "horizontal": "sgHORIZONTAL2D", "vertical": "sgVERTICAL2D",
    "concentric": "sgCONCENTRIC", "tangent": "sgTANGENT", "equal": "sgSAMELENGTH", "collinear": "sgCOLINEAR",
    "parallel": "sgPARALLEL", "perpendicular": "sgPERPENDICULAR", "midpoint": "sgATMIDDLE",
    "symmetric": "sgSYMMETRIC", "fix": "sgFIXED", "coradial": "sgCORADIAL", "merge": "sgMERGEPOINTS",
}
POINT_RELATIONS = {"horizontal": "sgHORIZONTALPOINTS2D", "vertical": "sgVERTICALPOINTS2D"}
EPS = 1e-9  # m


class Sketch:
    """An open sketch being drawn: its entities by id, and the transforms to and from the model."""

    def __init__(self, doc, sk, xf, coords: str):
        self.doc, self.sk, self.coords = doc, sk, coords
        self.xf = xf
        self.inv = W(xf.Inverse(), "IMathTransform")
        self.mu = W(app().GetMathUtility(), "IMathUtility")
        self.ents: dict[str, list] = {}       # id -> [ISketchSegment, ...] in creation order
        self.kinds: dict[str, str] = {}       # id -> entity type
        self.extra_pts: dict[str, Any] = {}   # id -> ISketchPoint created with it (centre of a centre rectangle)
        self.n_dims = 0
        self.n_rels = 0

    # ------------------------------------------------------------ coordinates

    def to_sketch(self, p) -> tuple[float, float, float]:
        """User point (mm; [x, y] sketch or [x, y, z] model) -> sketch metres."""
        if self.coords == "model":
            if len(p) != 3:
                raise SolidWorksError("coords='model' needs [x, y, z] points")
            q = self._xform([m(v) for v in p], self.xf)
            return q[0], q[1], 0.0
        if len(p) != 2:
            raise SolidWorksError("sketch points are [x, y] in mm (or set coords='model' and give [x, y, z])")
        return m(p[0]), m(p[1]), 0.0

    def to_model(self, x: float, y: float) -> list[float]:
        return self._xform([x, y, 0.0], self.inv)

    def _xform(self, p, xf):
        from .model import _darr
        mp = W(self.mu.CreatePoint(_darr(p)), "IMathPoint")
        return [float(v) for v in W(mp.MultiplyTransform(xf), "IMathPoint").ArrayData[:3]]

    # ------------------------------------------------------------ bookkeeping

    def segments(self) -> list:
        return [W(s, "ISketchSegment") for s in (self.sk.GetSketchSegments() or [])]

    def points(self) -> list:
        return [W(p, "ISketchPoint") for p in (self.sk.GetSketchPoints2() or [])]

    @staticmethod
    def seg_id(seg) -> tuple:
        return seg.GetName()

    def join_points(self) -> int:
        """Merge sketch points that sit on top of each other (segment ends drawn separately, as a
        polyline's are with inference off), so contours are connected. Returns how many merges."""
        n = 0
        for _ in range(10000):
            groups: dict[tuple, list] = {}
            for p in self.points():
                groups.setdefault((round(p.X, 7), round(p.Y, 7)), []).append(p)
            dup = next((g for g in groups.values() if len(g) > 1), None)
            if dup is None:
                return n
            self.doc.ClearSelection2(True)
            for i, p in enumerate(dup[:2]):
                p.Select4(i > 0, None)
            self.doc.SketchAddConstraints("sgMERGEPOINTS")
            self.doc.ClearSelection2(True)
            n += 1
            if len(self.points()) >= sum(len(g) for g in groups.values()):
                raise SolidWorksError(f"could not merge the sketch points at {mm((dup[0].X, dup[0].Y))}")
        return n

    def register(self, eid: str | None, kind: str, before: set, before_pts: set):
        new = [s for s in self.segments() if self.seg_id(s) not in before]
        if eid:
            if eid in self.ents:
                raise SolidWorksError(f"two entities have the id {eid!r}")
            self.ents[eid] = new
            self.kinds[eid] = kind
            if kind == "center_rectangle":
                pts = [p for p in self.points() if tuple(p.GetID()) not in before_pts]
                used = {tuple(q.GetID()) for s in new for q in _ends(s)}
                lone = [p for p in pts if tuple(p.GetID()) not in used]
                if lone:
                    self.extra_pts[eid] = lone[0]
        return new

    # ------------------------------------------------------------ references

    def _entity(self, eid: str) -> list:
        if eid not in self.ents:
            raise SolidWorksError(f"no sketch entity with id {eid!r}; ids so far: {sorted(self.ents)}")
        return self.ents[eid]

    def resolve(self, ref) -> tuple[str, Any]:
        """('seg', ISketchSegment) / ('pt', ISketchPoint) / ('origin', None) / ('model', ref)."""
        if isinstance(ref, dict) and len(ref) == 1:
            (k, v), = ref.items()
            if k == "at":
                return "seg", self._nearest_segment(self.to_sketch(v))
            if k == "point":
                return "pt", self._nearest_point(self.to_sketch(v))
            return "model", ref
        if not isinstance(ref, str):
            raise SolidWorksError(f"bad sketch reference {ref!r}")
        if ref.lower() == "origin":
            return "origin", None
        eid, _, part = ref.partition(".")
        if eid not in self.ents:
            return "model", ref  # a plane, axis or other feature by name
        segs = [s for s in self._entity(eid) if not s.ConstructionGeometry] or self._entity(eid)
        if not part:
            if len(segs) != 1:
                raise SolidWorksError(f"{eid!r} has {len(segs)} segments; name one, e.g. {eid}.top or {eid}.0")
            return "seg", segs[0]
        if part.isdigit():
            return "seg", self._entity(eid)[int(part)]
        if part in ("top", "bottom", "left", "right"):
            lines = [s for s in segs if s.GetType() == 0]
            def mid(s):
                a, b = _ends(s)
                return (a.X + b.X) / 2, (a.Y + b.Y) / 2
            key = {"top": lambda s: -mid(s)[1], "bottom": lambda s: mid(s)[1],
                   "left": lambda s: mid(s)[0], "right": lambda s: -mid(s)[0]}[part]
            return "seg", min(lines, key=key)
        if part == "center":
            if eid in self.extra_pts:
                return "pt", self.extra_pts[eid]
            if segs[0].GetType() == 1:
                return "pt", W(W(segs[0], "ISketchArc").GetCenterPoint2(), "ISketchPoint")
        if part in ("start", "end") and len(segs) == 1:
            a, b = _ends(segs[0])
            return "pt", a if part == "start" else b
        raise SolidWorksError(f"can't resolve {ref!r}")

    def _nearest_point(self, q):
        best = min(self.points(), key=lambda p: math.hypot(p.X - q[0], p.Y - q[1]), default=None)
        if best is None or math.hypot(best.X - q[0], best.Y - q[1]) > 1e-4:
            raise SolidWorksError(f"no sketch point within 0.1 mm of {mm(q[:2])}")
        return best

    def _nearest_segment(self, q):
        best, bd = None, math.inf
        for s in self.segments():
            d = _seg_dist(s, q)
            if d < bd:
                best, bd = s, d
        if best is None or bd > 1e-4:
            raise SolidWorksError(f"no sketch segment within 0.1 mm of {mm(q[:2])}")
        return best

    def select(self, refs: list, mark: int = 0) -> list[tuple[float, float]]:
        """Select refs in order; returns a sketch-space point (m) for each, for placing dimension text."""
        self.doc.ClearSelection2(True)
        where = []
        for i, ref in enumerate(refs):
            kind, obj = self.resolve(ref)
            ok = True
            if kind == "seg":
                ok = obj.Select4(i > 0, None)
                where.append(_seg_mid(obj))
            elif kind == "pt":
                ok = obj.Select4(i > 0, None)
                where.append((obj.X, obj.Y))
            elif kind == "origin":
                ok = self.doc.Extension.SelectByID2("Point1@Origin", "EXTSKETCHPOINT", 0, 0, 0, i > 0, mark, None, 0)
                where.append((0.0, 0.0) if self.coords != "model" else tuple(self.to_sketch([0, 0, 0])[:2]))
            else:
                from .model import resolve_ref
                select_ref(self.doc, resolve_ref(self.doc, obj), i > 0, mark)
                where.append(None)
            if not ok:
                raise SolidWorksError(f"could not select {ref!r}")
        return where

    # ------------------------------------------------------------ relations and dimensions

    def relation(self, kind: str, refs: list):
        k = kind.lower()
        if k not in RELATIONS:
            raise SolidWorksError(f"relation must be one of {sorted(RELATIONS)}")
        resolved = [self.resolve(x)[0] for x in refs]
        token = RELATIONS[k]
        if k in POINT_RELATIONS and len(refs) > 1 and all(t in ("pt", "origin") for t in resolved):
            token = POINT_RELATIONS[k]
        self.select(refs)
        self.doc.SketchAddConstraints(token)
        self.doc.ClearSelection2(True)
        self.n_rels += 1

    def dimension(self, spec: dict) -> dict:
        refs = spec.get("refs") or []
        if not refs:
            raise SolidWorksError(f"dimension {spec} has no refs")
        kind = (spec.get("type") or "smart").lower()
        if self.status() == FULLY:
            raise SolidWorksError(f"the sketch is already fully defined; dimension {spec} would over-define it")
        where = [w for w in self.select(refs) if w is not None] or [(0.0, 0.0)]
        if "text_at" in spec:
            tx, ty, _ = self.to_sketch(spec["text_at"])
        else:
            tx = sum(w[0] for w in where) / len(where)
            ty = sum(w[1] for w in where) / len(where)
            off = m(spec.get("offset", 6.0))
            if kind == "horizontal":
                ty += off
            elif kind == "vertical":
                tx += off
            else:
                tx, ty = tx + off * 0.7, ty + off * 0.7
        x, y, z = self.to_model(tx, ty)
        fn = {"smart": self.doc.AddDimension2, "horizontal": self.doc.AddHorizontalDimension2,
              "vertical": self.doc.AddVerticalDimension2, "diameter": self.doc.AddDiameterDimension2,
              "radius": self.doc.AddRadialDimension2, "angle": self.doc.AddDimension2}.get(kind)
        if fn is None:
            raise SolidWorksError("dimension type must be smart, horizontal, vertical, diameter, radius or angle")
        disp = W(fn(x, y, z), "IDisplayDimension")
        self.doc.ClearSelection2(True)
        if disp is None:
            raise SolidWorksError(f"SolidWorks did not add the dimension {spec}")
        dim = W(disp.GetDimension2(0), "IDimension")
        angular = dim.GetType() == 1 if hasattr(dim, "GetType") else kind == "angle"
        if "value" in spec:
            v = rad(spec["value"]) if angular else m(spec["value"])
        else:  # keep what was drawn, cleaned of float noise
            v = dim.SystemValue
            v = rad(round(math.degrees(v), 4)) if angular else m(round(v * 1000, 4))
        dim.SetSystemValue3(v, S.C.swSetValue_InThisConfiguration, None)
        if spec.get("name"):
            with contextlib.suppress(Exception):
                dim.Name = spec["name"]
        self.n_dims += 1
        return {"name": dim.FullName, "value": r(math.degrees(v) if angular else v * 1000)}

    def status(self) -> int:
        return int(self.sk.GetConstrainedStatus())

    # ------------------------------------------------------------ standard definitions per entity

    def define(self, eid: str, e: dict) -> None:
        """Relations and dimensions a designer would add for this entity's type."""
        kind = self.kinds[eid]
        segs = [s for s in self.ents[eid] if not s.ConstructionGeometry]
        if kind == "circle":
            arc = W(segs[0], "ISketchArc")
            c = W(arc.GetCenterPoint2(), "ISketchPoint")
            self.dimension({"type": "diameter", "refs": [eid], "offset": e.get("dim_offset", 4.0)})
            self.place_point(f"{eid}.center", c.X, c.Y, e)
        elif kind in ("rectangle", "corner_rectangle", "center_rectangle"):
            self.dimension({"type": "horizontal", "refs": [f"{eid}.top"], "offset": e.get("dim_offset", 5.0)})
            self.dimension({"type": "vertical", "refs": [f"{eid}.right"], "offset": e.get("dim_offset", 5.0)})
            if kind == "center_rectangle" and eid in self.extra_pts:
                p = self.extra_pts[eid]
                self.place_point(f"{eid}.center", p.X, p.Y, e)
            else:
                a, _ = _ends(self.resolve(f"{eid}.bottom")[1])
                b, _ = _ends(self.resolve(f"{eid}.left")[1])
                ox = min(a.X, _ends(self.resolve(f"{eid}.bottom")[1])[1].X)
                oy = min(b.Y, _ends(self.resolve(f"{eid}.left")[1])[1].Y)
                self.place_point({"point": self._user_pt(ox, oy)}, ox, oy, e)
        elif kind in ("line", "centerline"):
            seg = segs[0] if segs else self.ents[eid][0]
            a, b = _ends(seg)
            if abs(a.Y - b.Y) < EPS:
                self.relation("horizontal", [eid])
            elif abs(a.X - b.X) < EPS:
                self.relation("vertical", [eid])
        else:
            raise SolidWorksError(f"define: true is not supported for {kind}; give relations and dimensions")

    def _user_pt(self, x, y):
        return list(mm((x, y))) if self.coords != "model" else mm(self.to_model(x, y))

    def place_point(self, ref, x: float, y: float, e: dict) -> None:
        """Locate a sketch point from the origin (or e['from']): coincident, aligned, or dimensioned."""
        base = e.get("from", "origin")
        if base == "origin":
            bx, by = (0.0, 0.0) if self.coords != "model" else self.to_sketch([0, 0, 0])[:2]
        else:
            _, bp = self.resolve(base)
            bx, by = bp.X, bp.Y
        dx, dy = x - bx, y - by
        if abs(dx) < EPS and abs(dy) < EPS:
            self.relation("coincident", [ref, base])
            return
        if abs(dx) < EPS:
            self.relation("vertical", [ref, base])
        else:
            self.dimension({"type": "horizontal", "refs": [base, ref], "offset": -4.0})
        if abs(dy) < EPS:
            self.relation("horizontal", [ref, base])
        else:
            self.dimension({"type": "vertical", "refs": [base, ref], "offset": -4.0})


def _ends(seg):
    t = seg.GetType()
    if t == 0:
        ln = W(seg, "ISketchLine")
        return W(ln.GetStartPoint2(), "ISketchPoint"), W(ln.GetEndPoint2(), "ISketchPoint")
    if t == 1:
        a = W(seg, "ISketchArc")
        return W(a.GetStartPoint2(), "ISketchPoint"), W(a.GetEndPoint2(), "ISketchPoint")
    return ()


def _seg_mid(seg) -> tuple[float, float]:
    if seg.GetType() == 1:
        a = W(seg, "ISketchArc")
        c = W(a.GetCenterPoint2(), "ISketchPoint")
        rr = a.GetRadius()
        s, e = _ends(seg)
        if math.hypot(s.X - e.X, s.Y - e.Y) < EPS:  # full circle: a point on it at 45 degrees
            return c.X + rr * 0.7071, c.Y + rr * 0.7071
        ang = (math.atan2(s.Y - c.Y, s.X - c.X) + math.atan2(e.Y - c.Y, e.X - c.X)) / 2
        return c.X + rr * math.cos(ang), c.Y + rr * math.sin(ang)
    ends = _ends(seg)
    if len(ends) == 2:
        a, b = ends
        return (a.X + b.X) / 2, (a.Y + b.Y) / 2
    return 0.0, 0.0


def _seg_dist(seg, q) -> float:
    t = seg.GetType()
    if t == 0:
        a, b = _ends(seg)
        ax, ay, bx, by = a.X, a.Y, b.X, b.Y
        L2 = (bx - ax) ** 2 + (by - ay) ** 2
        u = 0.0 if L2 == 0 else max(0.0, min(1.0, ((q[0] - ax) * (bx - ax) + (q[1] - ay) * (by - ay)) / L2))
        return math.hypot(ax + u * (bx - ax) - q[0], ay + u * (by - ay) - q[1])
    if t == 1:
        a = W(seg, "ISketchArc")
        c = W(a.GetCenterPoint2(), "ISketchPoint")
        return abs(math.hypot(q[0] - c.X, q[1] - c.Y) - a.GetRadius())
    return math.inf


def _fully_define(sk: Sketch):
    c = S.C
    mask = sum(getattr(c, n) for n in dir(c) if n.startswith("swSketchFullyDefineRelationType_"))
    sm = W(sk.doc.SketchManager, "ISketchManager")
    sk.doc.ClearSelection2(True)
    res = sm.FullyDefineSketch(True, True, mask, True, c.swAutodimSchemeBaseline, None,
                               c.swAutodimSchemeBaseline, None, c.swAutodimHorizontalPlacementBelow,
                               c.swAutodimVerticalPlacementLeft)
    sk.doc.ClearSelection2(True)
    return res


def finish(sk: Sketch, fully_define: str) -> dict[str, Any]:
    """Fully define what is left (if asked) and report the sketch's state."""
    mode = (fully_define or "check").lower()
    before = sk.status()
    auto = None
    if before != FULLY and mode == "auto":
        _fully_define(sk)
        anchored = False
        if sk.status() != FULLY:
            # Fully Define Sketch does nothing until some point is located: locate the first
            # vertex from the origin, as a designer would, and run it again.
            p0 = sk.points()[0]
            sk.place_point({"point": sk._user_pt(p0.X, p0.Y)}, p0.X, p0.Y, {})
            anchored = True
            if sk.status() != FULLY:
                _fully_define(sk)
        auto = {"status_before": STATUS.get(before, before), "first_point_located": anchored}
    st = sk.status()
    out: dict[str, Any] = {"status": STATUS.get(st, st), "fully_defined": st == FULLY,
                           "relations_added": sk.n_rels, "dimensions_added": sk.n_dims}
    if auto:
        out["fully_define_sketch"] = auto
    return out


def count_display_dims(feat) -> int:
    n = 0
    d = W(feat.GetFirstDisplayDimension(), "IDisplayDimension")
    while d is not None:
        n += 1
        d = W(feat.GetNextDisplayDimension(d), "IDisplayDimension")
    return n
