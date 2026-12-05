"""MCP server that drives the SolidWorks installed on this Windows PC.

It talks to SolidWorks through its COM API (pywin32, early-bound wrappers generated from the
installed sldworks.tlb / swconst.tlb). The tools live in the ``swmcp`` package; this file only
registers them.

Safety rules, enforced in code:
  * Existing files are opened read-only; STEP/IGES/... are imported into new, unsaved documents.
  * No tool saves over an existing file. ``export`` writes copies, ``save_as`` writes a new native
    file, and both refuse to overwrite. Every tool that writes says which files it wrote.
  * Modelling tools (sketches, features, mates, materials, dimensions) change documents in
    memory only.

Units everywhere: mm, g, degrees. Run:  .venv\\Scripts\\python.exe server.py   (stdio)
"""

from __future__ import annotations

import logging
import sys
from typing import Any

try:  # mcp >= 2: FastMCP was renamed MCPServer
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

try:
    from mcp_types import ToolAnnotations
except ImportError:
    try:
        from mcp.types import ToolAnnotations
    except ImportError:  # pragma: no cover
        ToolAnnotations = None

from swmcp import edit, model, output, query
from swmcp.core import run

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

# A reference to geometry: a name ("Sketch1", "Boss-Extrude1", "Front Plane", "front", "Axis1",
# "Line1@Sketch2", "block-1") or a point on an entity in mm: {"face": [x, y, z]}, {"edge": [...]},
# {"vertex": [...]}. Points are in part coordinates (assembly coordinates in an assembly).
Ref = str | dict[str, list[float]]

mcp = MCPServer(
    "solidworks",
    instructions=(
        "Drives the user's SolidWorks on Windows through COM. Files are opened read-only; STEP/IGES are "
        "imported into unsaved documents. Nothing is ever saved over an existing file: export and save_as "
        "write new files only and list them. Units: mm, g, degrees. 'path_or_active' accepts a file path, "
        "an open document's title, or empty/'active' for the active document.\n"
        "Modelling: new_part, then create_sketch on 'front'/'top'/'right' or a face, then extrude / revolve / "
        "loft / sweep (cut=true removes material), then fillet / chamfer / shell / patterns. Geometry "
        "references are names or {'face'|'edge'|'vertex': [x, y, z]} points in mm; get_topology lists "
        "faces and edges with a point on each. Every feature result reports the part's box and volume, and "
        "rebuild errors. Use undo or delete_feature to back out. The first call may take ~30 s if "
        "SolidWorks has to start."
    ),
)


def tool(title: str, read_only: bool = False):
    ann = None
    if ToolAnnotations is not None:
        ann = ToolAnnotations(title=title, readOnlyHint=read_only, destructiveHint=False, openWorldHint=False)
    return mcp.tool(annotations=ann)


# =========================================================================== inspect


@tool("Open document", True)
async def open_document(path: str) -> str:
    """Open a SolidWorks part/assembly/drawing (read-only) or import a STEP/IGES/Parasolid/STL file
    into a new unsaved document, and say what it is (kind, title, path, component or body counts).
    If the file is already open, returns that document."""
    return await run(query.open_document, path)


@tool("List open documents", True)
async def list_open_documents(include_hidden: bool = False) -> str:
    """List documents open in SolidWorks, with the SolidWorks version. Hidden documents (components
    loaded by an open assembly) are counted but only listed with include_hidden."""
    return await run(query.list_open_documents, include_hidden)


@tool("Mass properties", True)
async def get_mass_properties(path_or_active: str = "", density_kg_m3: float | None = None) -> str:
    """Mass (g), volume (mm^3), surface area, density, centre of mass (mm), inertia about the centre
    of mass (kg*mm^2) and the material. Parts without a material use 1000 kg/m^3; pass
    density_kg_m3 (e.g. 1240 for PLA) to also get the mass at that density, or use set_material."""
    return await run(query.mass_properties, path_or_active, density_kg_m3)


@tool("List features", True)
async def list_features(path_or_active: str = "", include_folders: bool = False,
                        include_subfeatures: bool = False, limit: int = 500) -> str:
    """List the FeatureManager tree (name, type, suppressed) of a part or assembly. Built-in folders
    are skipped unless include_folders; sketches under features need include_subfeatures."""
    return await run(query.list_features, path_or_active, include_folders, include_subfeatures, limit)


@tool("List components", True)
async def list_components(assembly: str = "", top_level_only: bool = False,
                          with_materials: bool = False, limit: int = 1000) -> str:
    """List an assembly's components (recursively unless top_level_only) with file, configuration,
    suppressed/hidden/fixed state and placement (origin in mm and X/Y/Z axes in the root assembly
    frame). with_materials adds each part's material."""
    return await run(query.list_components, assembly, top_level_only, with_materials, limit)


@tool("Bounding box", True)
async def get_bounding_box(path_or_active: str = "") -> str:
    """Axis-aligned bounding box (min, max, size in mm) in the document frame. Exact for parts
    (body extreme points); SolidWorks' assembly box for assemblies."""
    return await run(query.bounding_box, path_or_active)


@tool("List dimensions", True)
async def list_dimensions(path_or_active: str = "", limit: int = 500) -> str:
    """List driving dimensions with full names (e.g. 'D1@Sketch1@part.Part') and values in mm or
    degrees. Imported STEP files have none."""
    return await run(query.list_dimensions, path_or_active, limit)


@tool("Faces and edges", True)
async def get_topology(path_or_active: str = "", kinds: str = "all", max_items: int = 200) -> str:
    """List a part's faces (type, area, normal, a point on it) and edges (type, length, a point on
    it) in mm. kinds: 'all', 'faces' or 'edges'. Use the points as {'face': [x, y, z]} /
    {'edge': [x, y, z]} references in the modelling tools."""
    return await run(query.get_topology, path_or_active, max_items, kinds)


@tool("List mates", True)
async def list_mates(assembly: str = "", limit: int = 500) -> str:
    """List an assembly's mates: name, type, alignment, the two components and entity kinds, and the
    value of distance/angle mates."""
    return await run(query.list_mates, assembly, limit)


@tool("List configurations", True)
async def list_configurations(path_or_active: str = "") -> str:
    """List a part's or assembly's configurations and which one is active."""
    return await run(query.list_configurations, path_or_active)


@tool("List materials", True)
async def list_materials(search: str = "", limit: int = 50) -> str:
    """Search the installed SolidWorks material libraries by material or class name (e.g. 'ABS',
    'aluminum', 'Plastics'). Returns exact names, class, database and density for set_material;
    exact name matches come first."""
    return await run(query.list_materials, search, limit)


# =========================================================================== change (in memory)


@tool("Set dimension")
async def set_dimension(name: str, value: float, path_or_active: str = "", rebuild: bool = True) -> str:
    """Set a dimension (name like 'D1@Sketch1') to value in mm (linear) or degrees (angular) in the
    active configuration, then rebuild. In memory only: nothing is saved."""
    return await run(edit.set_dimension, name, value, path_or_active, rebuild)


@tool("Rebuild")
async def rebuild(path_or_active: str = "") -> str:
    """Force a rebuild of a document (in memory; nothing is saved)."""
    return await run(edit.rebuild, path_or_active)


@tool("Set material")
async def set_material(material: str, database: str = "solidworks materials", path_or_active: str = "",
                       all_parts: bool = False) -> str:
    """Assign a library material (exact name and database from list_materials, e.g. 'ABS') to a
    part's active configuration, or with all_parts to every part of an assembly. Returns the new
    mass. In memory only: nothing is saved."""
    return await run(edit.set_material, path_or_active, material, database, all_parts)


@tool("Activate configuration")
async def activate_configuration(name: str, path_or_active: str = "") -> str:
    """Make a configuration active (in memory)."""
    return await run(edit.activate_configuration, name, path_or_active)


@tool("Add configuration")
async def add_configuration(name: str, path_or_active: str = "") -> str:
    """Add a configuration based on the active one (in memory). Returns which configuration is now
    active."""
    return await run(edit.add_configuration, name, path_or_active)


# =========================================================================== modelling


@tool("New part")
async def new_part() -> str:
    """Create a new, unsaved part from the default template and make it active. Its planes are
    Front (XY), Top (XZ) and Right (YZ); refer to them as 'front', 'top', 'right'."""
    return await run(model.new_part)


@tool("New assembly")
async def new_assembly() -> str:
    """Create a new, unsaved assembly from the default template and make it active."""
    return await run(model.new_assembly)


@tool("Create sketch")
async def create_sketch(on: Ref, entities: list[dict[str, Any]], path_or_active: str = "",
                        coords: str = "sketch", relations: list[dict[str, Any]] | None = None,
                        dimensions: list[dict[str, Any]] | None = None, fully_define: str = "check",
                        name: str | None = None) -> str:
    """Draw a sketch on a plane ('front', 'top', 'right', a plane name) or a planar face
    ({'face': [x, y, z]}) and close it. Returns its name (e.g. 'Sketch1') and its frame in the model.

    entities, lengths in mm, each a dict with "type":
      line {from, to} | centerline {from, to} | polyline {points, closed=true}
      rectangle {corner1, corner2} | center_rectangle {center, size: [w, h]}
      circle {center, radius | diameter} | arc {center, start, end, direction: ccw|cw}
      3point_arc {start, end, mid} | polygon {center, radius, sides, rotation_deg, inscribed}
      slot {start, end, width} | spline {points} | point {at}
    coords='sketch' (default): points are [x, y] in the sketch's 2D frame. On front, x=X and y=Y;
    on top, x=X and y=-Z; on right, x=-Z and y=Y; on a face, see the returned frame.
    coords='model': points are [x, y, z] in the part frame, projected onto the sketch plane.
    Profiles for extrude/revolve/loft must be closed. Add "construction": true to draw construction geometry.

    Fully defining it: give entities an "id", then
      relations: [{"type": coincident|horizontal|vertical|concentric|tangent|equal|collinear|parallel|
                   perpendicular|midpoint|symmetric|coradial|merge|fix, "refs": [...]}]
      dimensions: [{"type": smart|horizontal|vertical|diameter|radius|angle, "refs": [...],
                    "value": mm or deg (default: as drawn), "text_at": [x, y], "name": "..."}]
      "define": true on a circle, rectangle or line adds the usual ones for it: diameter or width and
      height, and the centre/corner located from the origin (or from the entity's "from" ref).
    refs: "origin"; "c1" (entity c1); "c1.center" / ".start" / ".end"; "r1.top" / ".bottom" / ".left" /
    ".right" (rectangle sides), "r1.center" (centre rectangle); "r1.0".."r1.n"; {"at": [x, y]} nearest
    segment; {"point": [x, y]} nearest sketch point; or model geometry ("Right Plane", {"edge": [...]}).
    fully_define: 'check' (default) reports the constrained status and warns if not fully defined;
    'auto' lets SolidWorks' Fully Define Sketch dimension whatever is still free; 'off' skips both.
    name renames the sketch."""
    return await run(model.create_sketch, on, entities, path_or_active, coords, relations, dimensions,
                     fully_define, name)


@tool("Sketch status", True)
async def sketch_status(sketches: list[str] | None = None, path_or_active: str = "") -> str:
    """Whether each sketch (named, or every sketch in the part) is fully defined, with its segment
    and dimension counts."""
    return await run(model.sketch_status, sketches, path_or_active)


@tool("Rename feature")
async def rename_feature(name: str, new_name: str, path_or_active: str = "") -> str:
    """Rename a feature, sketch, plane or axis (in memory)."""
    return await run(model.rename_feature, name, new_name, path_or_active)


@tool("Extrude / cut")
async def extrude(sketch: Ref, depth: float = 10.0, cut: bool = False, end: str = "blind", reverse: bool = False,
                  both_directions: bool = False, depth2: float | None = None, draft_deg: float = 0.0,
                  merge: bool = True, start_offset: float = 0.0, path_or_active: str = "") -> str:
    """Extrude a closed sketch into a boss, or with cut=true cut it out of the solid. depth in mm.
    end: blind, through_all, through_all_both, mid_plane (depth is the total) or up_to_next.
    reverse flips direction 1; both_directions also extrudes the other way by depth2 (default
    depth). start_offset starts the feature that far from the sketch plane along its normal
    (negative: behind it). draft_deg tapers it inward. Returns the feature name, any rebuild
    error, and the part's new box and volume."""
    return await run(model.extrude, sketch, depth, path_or_active, end, reverse, both_directions, depth2, draft_deg,
                     merge, cut, start_offset)


@tool("Revolve")
async def revolve(sketch: Ref, angle_deg: float = 360.0, axis: Ref | None = None, cut: bool = False,
                  reverse: bool = False, path_or_active: str = "") -> str:
    """Revolve a closed sketch about an axis: leave axis empty to use the sketch's centerline, or
    give a sketch line ('Line1@Sketch1'), an axis feature or a linear edge ({'edge': [..]}).
    cut=true removes material."""
    return await run(model.revolve, sketch, angle_deg, axis, path_or_active, cut, reverse)


@tool("Loft")
async def loft(profiles: list[Ref], cut: bool = False, closed: bool = False, path_or_active: str = "") -> str:
    """Loft through two or more closed profile sketches, in order. Sketch them on separate planes
    (create_plane makes offset planes). cut=true removes material."""
    return await run(model.loft, profiles, path_or_active, cut, closed)


@tool("Sweep")
async def sweep(path: Ref, profile: Ref | None = None, circular_diameter: float | None = None, cut: bool = False,
                path_or_active: str = "") -> str:
    """Sweep a closed profile sketch along a path (an open sketch or sketch segment). For a round
    tube/wire, leave profile empty and give circular_diameter in mm. cut=true removes material."""
    return await run(model.sweep, profile, path, path_or_active, cut, circular_diameter)


@tool("Fillet")
async def fillet(edges: list[Ref], radius: float, path_or_active: str = "") -> str:
    """Round edges with a constant radius in mm; tangent edges are included."""
    return await run(model.fillet, edges, radius, path_or_active)


@tool("Chamfer")
async def chamfer(edges: list[Ref], distance: float, angle_deg: float = 45.0, distance2: float | None = None,
                  path_or_active: str = "") -> str:
    """Chamfer edges: distance in mm at angle_deg, or two distances with distance2."""
    return await run(model.chamfer, edges, distance, path_or_active, angle_deg, distance2)


@tool("Shell")
async def shell(thickness: float, remove_faces: list[Ref] | None = None, outward: bool = False,
                path_or_active: str = "") -> str:
    """Hollow the part with a wall thickness in mm, leaving the given faces open (none: a closed
    hollow body)."""
    return await run(model.shell, thickness, remove_faces or [], path_or_active, outward)


@tool("Mirror")
async def mirror(features: list[str], plane: Ref, path_or_active: str = "") -> str:
    """Mirror features (by name) across a plane or a planar face."""
    return await run(model.mirror, features, plane, path_or_active)


@tool("Linear pattern")
async def linear_pattern(features: list[str], direction: Ref, count: int, spacing: float, reverse: bool = False,
                         direction2: Ref | None = None, count2: int = 1, spacing2: float = 0.0,
                         reverse2: bool = False, path_or_active: str = "") -> str:
    """Repeat features along a direction (a linear edge, axis or sketch line): count instances
    including the original, spacing in mm. Optional second direction."""
    return await run(model.linear_pattern, features, direction, count, spacing, path_or_active, reverse,
                     direction2, count2, spacing2, reverse2)


@tool("Circular pattern")
async def circular_pattern(features: list[str], axis: Ref, count: int, angle_deg: float = 360.0,
                           reverse: bool = False, skip: list[int] | None = None, path_or_active: str = "") -> str:
    """Repeat features around an axis (an axis feature, or a circular edge / cylindrical face):
    count instances spread equally over angle_deg. skip leaves instances out, numbered as in
    SolidWorks: the seed is 0, then 1, 2, ... round the axis."""
    return await run(model.circular_pattern, features, axis, count, angle_deg, path_or_active, reverse, skip)


@tool("Reference plane")
async def create_plane(reference: Ref, offset: float = 0.0, angle_deg: float | None = None, axis: Ref | None = None,
                       flip: bool = False, path_or_active: str = "") -> str:
    """Make a reference plane offset from a plane or planar face by offset mm, or at angle_deg to it
    about axis (an edge or axis lying in the reference plane)."""
    return await run(model.create_plane, reference, path_or_active, offset, angle_deg, axis, flip)


@tool("Reference axis")
async def create_axis(references: list[Ref], path_or_active: str = "") -> str:
    """Make a reference axis through a cylindrical face or a linear edge, or where two planes
    intersect."""
    return await run(model.create_axis, references, path_or_active)


@tool("Delete feature")
async def delete_feature(name: str, delete_children: bool = False, path_or_active: str = "") -> str:
    """Delete a feature and its absorbed sketch (in memory). With delete_children, also delete the
    features that depend on it."""
    return await run(model.delete_feature, name, path_or_active, delete_children)


@tool("Undo")
async def undo(steps: int = 1, path_or_active: str = "") -> str:
    """Undo the last steps operations in a document (in memory)."""
    return await run(model.undo, steps, path_or_active)


# =========================================================================== assemblies


@tool("Insert component")
async def insert_component(file: str, assembly: str = "", position_mm: list[float] | None = None,
                           configuration: str = "", rotation: list[list[float]] | None = None) -> str:
    """Insert a saved part or assembly (.sldprt/.sldasm) into an assembly with its origin at
    position_mm (assembly frame). rotation is an optional 3x3 matrix (rows) taking the component's
    axes to the assembly's; default is aligned. The first component is fixed; later ones float
    until mated."""
    return await run(model.insert_component, assembly, file, position_mm, configuration, rotation)


@tool("Add mate")
async def add_mate(mate_type: str, entities: list[Ref], value: float | None = None, alignment: str = "closest",
                   flip: bool = False, assembly: str = "", lock_rotation: bool = False) -> str:
    """Mate two entities of different components. mate_type: coincident, concentric, perpendicular,
    parallel, tangent, distance (value in mm), angle (value in degrees) or lock. entities: two
    {'face'|'edge'|'vertex': [x, y, z]} points in assembly mm (add "component": "name-1" to pick on
    that component only, where faces of two components touch), or names such as
    "Front Plane@part-1@assembly". alignment: closest, aligned or anti_aligned. lock_rotation stops a
    concentric mate's spin (screws, pins). The solver moves floating components; list_components
    shows where."""
    return await run(model.add_mate, assembly, mate_type, entities, value, alignment, flip, lock_rotation)


# =========================================================================== write files


@tool("Export")
async def export(path_or_active: str, format: str, out_path: str, view: str = "isometric",
                 stl_single_file: bool = True) -> str:
    """Export a copy to a NEW file. Parts/assemblies: step, iges, parasolid, stl, 3mf, png, jpg
    (png/jpg = picture of the SolidWorks window; view: isometric, front, top, right, ..., current).
    Drawings: pdf, dxf, dwg, png, jpg. For assemblies stl_single_file merges all components into
    one STL. Refuses to overwrite; the document is not saved. Returns the files written."""
    return await run(output.export, path_or_active, format, out_path, view, stl_single_file)


@tool("Save as new file")
async def save_as(out_path: str, path_or_active: str = "", save_unsaved_components: bool = False) -> str:
    """Save a document as a NEW native file (.sldprt/.sldasm/.slddrw); refuses to overwrite. The open
    document then refers to the new file; the original file is untouched. For assemblies whose
    components are not on disk (e.g. imported from STEP), save_unsaved_components saves them as
    new files next to the assembly. Returns the files written."""
    return await run(output.save_as, path_or_active, out_path, save_unsaved_components)


@tool("Create drawing")
async def create_drawing(model_path: str = "", sheet: str = "A3", projection: str = "third",
                         isometric: bool = True, insert_dimensions: bool = True,
                         scale: float | None = None) -> str:
    """Make a new unsaved drawing of a saved part or assembly: front/top/right views (third- or
    first-angle projection), an optional isometric view, and the model's dimensions. sheet: A4..A1
    or A..D; scale e.g. 0.5 for 1:2 (default: SolidWorks picks). Then export it as pdf/dxf/dwg or
    save_as .slddrw."""
    return await run(output.create_drawing, model_path, sheet, projection, isometric, insert_dimensions, scale)


@tool("Close document")
async def close_document(path_or_title: str, discard_changes: bool = False) -> str:
    """Close an open document without saving. Refuses if it has unsaved changes (other than a
    document this server opened and never changed) unless discard_changes is true."""
    return await run(edit.close_document, path_or_title, discard_changes)


if __name__ == "__main__":
    mcp.run()
