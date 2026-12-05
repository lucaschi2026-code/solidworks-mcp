"""End-to-end smoke test: start server.py over stdio with the official MCP client and build a part.

Needs SolidWorks installed (it is started if it is not running). It makes a new unsaved part,
models a drilled, filleted plate, checks the geometry after each step, exports STEP and PNG,
saves a native copy and checks that a second save to the same path is refused. Every file goes
into a new temporary folder (or the folder given as the first argument, which must be empty).

Run:  .venv\\Scripts\\python.exe tests\\smoke_test.py [out_folder]
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import time

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "server.py")

failures: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        failures.append(what)


async def main(out: str) -> None:
    params = StdioServerParameters(command=sys.executable, args=[SERVER], cwd=ROOT)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = {t.name for t in (await s.list_tools()).tools}
        print(f"{len(names)} tools")
        check(len(names) == 41, "server lists all 41 tools")

        async def call(tool: str, expect_error: bool = False, **args):
            t = time.time()
            res = await s.call_tool(tool, args)
            text = "\n".join(c.text for c in res.content if hasattr(c, "text"))
            err = bool(getattr(res, "is_error", getattr(res, "isError", False)))
            print(f"\n{tool} ({time.time() - t:.1f} s){' ERROR' if err else ''}: {text[:400]}")
            check(err == expect_error, f"{tool} {'refused' if expect_error else 'succeeded'}")
            if err or expect_error:
                return {"error": text}
            return json.loads(text)

        part = (await call("new_part"))["title"]
        P = dict(path_or_active=part)

        # 60 x 40 plate on the top plane, 10 mm thick (+Y)
        sk = await call("create_sketch", on="top", entities=[{"type": "center_rectangle", "id": "plate", "center": [0, 0],
                                                              "size": [60, 40], "define": True}], **P)
        check(sk.get("fully_defined") is True, "plate sketch is fully defined")
        ext = await call("extrude", sketch=sk["sketch"], depth=10, **P)
        check(ext.get("part_box_mm", {}).get("size") == [60.0, 10.0, 40.0], "plate is 60 x 10 x 40 mm")
        check(abs(ext.get("volume_mm3", 0) - 24000) < 1, "plate volume 24000 mm^3")

        # hole drawn on the top face in model coordinates, cut through
        sk2 = await call("create_sketch", on={"face": [20, 10, 0]}, coords="model",
                         entities=[{"type": "circle", "center": [20, 10, 0], "diameter": 8}], **P)
        cut = await call("extrude", sketch=sk2["sketch"], cut=True, end="through_all", **P)
        hole = math.pi * 16 * 10
        check(abs(cut.get("volume_mm3", 0) - (24000 - hole)) < 1, "hole removed pi*4^2*10 mm^3")

        st = await call("sketch_status", **P)
        check(st.get("all_fully_defined") is False and len(st.get("sketches", [])) == 2,
              "sketch_status: the plate sketch is defined, the hole sketch is not")
        ren = await call("rename_feature", name=cut["feature"], new_name="Hole", **P)
        check(ren.get("to") == "Hole", "cut renamed to Hole")
        cut["feature"] = "Hole"

        mir = await call("mirror", features=[cut["feature"]], plane="right", **P)
        check(abs(mir.get("volume_mm3", 0) - (24000 - 2 * hole)) < 1, "mirrored hole removed the same again")

        topo = await call("get_topology", kinds="faces", **P)
        cyl = [f for f in topo.get("faces", []) if "cyl" in str(f.get("type", "")).lower()]
        check(len(cyl) == 2, "topology shows two cylindrical faces")

        before = mir.get("volume_mm3", 0)
        fil = await call("fillet", edges=[{"edge": [30, 5, 20]}, {"edge": [-30, 5, 20]}], radius=3, **P)
        check(0 < before - fil.get("volume_mm3", before) < 40, "two corner fillets removed a little material")

        before = fil.get("volume_mm3", 0)
        ch = await call("chamfer", edges=[{"edge": [0, 10, -20]}], distance=1, **P)
        check(abs((before - ch.get("volume_mm3", before)) - 30) < 1, "1 mm chamfer on a 60 mm edge removed 30 mm^3")

        await call("create_axis", references=[{"face": [24, 5, 0]}], **P)
        feats = await call("list_features", **P)
        check([f["name"] for f in feats.get("features", [])][-1:] == ["Axis1"], "Axis1 is the last feature")

        mat = await call("set_material", material="ABS", database="solidworks materials", **P)
        check(abs(mat.get("mass_g", 0) - ch.get("volume_mm3", 0) * 1.02e-3) < 0.01, "ABS mass = volume x 1020 kg/m^3")

        bad = await call("extrude", expect_error=True, sketch="NoSuchSketch", depth=5, **P)
        check("NoSuchSketch" in bad.get("error", ""), "a bad reference gives a clear error")

        step = os.path.join(out, "plate.step")
        await call("export", path_or_active=part, format="step", out_path=step)
        check(os.path.exists(step) and os.path.getsize(step) > 1000, "STEP written")
        await call("export", path_or_active=part, format="png", out_path=os.path.join(out, "plate.png"), view="isometric")
        await call("export", expect_error=True, path_or_active=part, format="step", out_path=step)

        native = os.path.join(out, "plate.SLDPRT")
        sv = await call("save_as", out_path=native, **P)
        check(os.path.exists(native), "native part saved to a new file")
        check(not any(os.path.basename(x["path"]).startswith("~$") for x in sv.get("wrote", [])), "no lock files listed")
        await call("save_as", expect_error=True, out_path=native, path_or_active="plate.SLDPRT")

        dwg = await call("create_drawing", model_path=native, sheet="A3")
        if "drawing" in dwg:
            await call("export", path_or_active=dwg["drawing"], format="pdf", out_path=os.path.join(out, "plate.pdf"))
            check(os.path.exists(os.path.join(out, "plate.pdf")), "drawing PDF written")
            await call("close_document", path_or_title=dwg["drawing"], discard_changes=True)
        await call("close_document", path_or_title="plate.SLDPRT")


if __name__ == "__main__":
    out = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="swmcp_smoke_")
    os.makedirs(out, exist_ok=True)
    if os.listdir(out):
        sys.exit(f"{out} is not empty")
    print("output folder:", out)
    asyncio.run(main(out))
    print(f"\n{'PASSED' if not failures else f'{len(failures)} FAILED: ' + '; '.join(failures)}")
    sys.exit(1 if failures else 0)
