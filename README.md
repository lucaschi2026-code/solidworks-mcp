# SolidWorks MCP server

An [MCP](https://modelcontextprotocol.io) server that lets Claude Code (or any MCP client)
drive the SolidWorks installed on a Windows PC. It can open, inspect and export CAD files,
model parts from scratch (sketches, extrude, cut, revolve, loft, sweep, fillet, chamfer,
shell, mirror, patterns, reference geometry), build assemblies with mates, set materials
and configurations, save new files and make drawings exported to PDF/DXF.

It talks to SolidWorks through its COM API with `pywin32`, and to the client through the
official `mcp` Python SDK (`MCPServer`, called FastMCP before mcp 2.0).

Tested on Windows 11 with SOLIDWORKS 2026 SP4.1 (API revision 34.4.1), Python 3.12,
mcp 2.3.0 and pywin32 312.

## Architecture

```mermaid
flowchart TB
    client["MCP client<br/>(Claude Code, Claude Desktop, ...)"]

    subgraph server["solidworks-mcp (Python 3.12)"]
        direction TB
        entry["server.py<br/>MCPServer / FastMCP<br/>tool registration"]
        subgraph tools["swmcp tool modules"]
            direction LR
            query["query.py<br/>inspect"]
            edit["edit.py<br/>dimensions, materials,<br/>configurations"]
            model["model.py<br/>sketches, features,<br/>assemblies"]
            sketch["sketch.py<br/>relations, dimensions,<br/>fully defined check"]
            output["output.py<br/>export, save_as,<br/>drawings"]
        end
        core["core.py<br/>single COM thread,<br/>document lookup, geometric picking"]
        entry --> tools
        model --> sketch
        tools --> core
    end

    subgraph win["Windows"]
        direction LR
        pywin32["pywin32<br/>COM wrappers generated<br/>from sldworks.tlb / swconst.tlb"]
        sw["SOLIDWORKS<br/>SldWorks.Application"]
        files[("Files on disk<br/>read-only inputs,<br/>new outputs only")]
        pywin32 -->|COM| sw
        sw --> files
    end

    client <-->|"MCP over stdio<br/>(JSON-RPC)"| entry
    core --> pywin32
```

Each tool call is an async MCP handler. It hands its work to `core.run`, which queues it on
a single worker thread that owns the COM connection (`CoInitialize` once, one call at a
time). SolidWorks exposes no runtime type information, so the server builds typed wrappers
from SolidWorks' type libraries with `win32com.client.gencache` and casts each object to
the interface it needs.

### Tech stack

| Layer | Technology | Role |
|---|---|---|
| Protocol | [Model Context Protocol](https://modelcontextprotocol.io), stdio transport | How the client lists and calls tools |
| Server framework | `mcp` Python SDK 2.x (`MCPServer`; `FastMCP` on 1.x) | Tool schemas from type hints, tool annotations, async handlers |
| Language | Python 3.12, `asyncio` | Server runtime |
| Concurrency | `concurrent.futures.ThreadPoolExecutor(max_workers=1)` | One COM thread, so calls never overlap |
| COM bridge | `pywin32` (`win32com`, `pythoncom`) | Calls the SolidWorks API |
| CAD | SOLIDWORKS 2026 API (`sldworks.tlb`, `swconst.tlb`) | Modelling, mates, mass properties, import and export |
| Platform | Windows (tested on 11) | Required by COM and SolidWorks |
| Tests | `tests/smoke_test.py` over the MCP stdio client | End-to-end check against a real SolidWorks |

## Safety

- Existing native files (`.sldprt`, `.sldasm`, `.slddrw`) are opened **read-only**. Foreign
  files (STEP, IGES, Parasolid, STL...) are imported into new, **unsaved** documents.
- **No tool saves over an existing file.** `export` writes a copy to a new path, `save_as`
  writes a new native file, and both refuse if the target exists. Every tool that writes
  lists the files it wrote.
- Modelling tools (sketches, features, mates, materials, configurations, dimensions)
  change documents **in memory only**. Nothing reaches disk until you call `save_as` with
  a new path.
- `close_document` never saves, and it refuses to drop unsaved changes unless you pass
  `discard_changes=true`. The exception is a document this server opened and never changed.

## Install

```powershell
cd C:\path\to\solidworks-mcp
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On first use the server generates pywin32 wrappers from the installed `sldworks.tlb` and
`swconst.tlb` (cached in `%TEMP%\gen_py`). It finds the SolidWorks folder through the
`SldWorks.Application` COM registration. Set `SOLIDWORKS_DIR` to override that.

## Register with Claude Code

User scope (every project on this PC), with absolute paths:

```powershell
claude mcp add --scope user solidworks -- "C:\path\to\solidworks-mcp\.venv\Scripts\python.exe" "C:\path\to\solidworks-mcp\server.py"
```

Or add it to a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "solidworks": {
      "type": "stdio",
      "command": "C:\\path\\to\\solidworks-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\solidworks-mcp\\server.py"]
    }
  }
}
```

Check it with `claude mcp list` or `/mcp` in a session. Relative paths given to the tools
are resolved against the server's working directory (normally the project folder), or
against `SOLIDWORKS_MCP_ROOT` if that is set. Absolute paths always work.

The first tool call attaches to a running SolidWorks or starts one (about 30 s), makes it
visible, and leaves it running when the server exits.

## Test

With SolidWorks installed:

```powershell
.venv\Scripts\python.exe tests\smoke_test.py
```

It starts the server over stdio with the MCP client, builds a drilled and filleted plate in
a new part, checks the volume after every feature, sets ABS, exports STEP, PNG and a
drawing PDF, saves a native copy, checks that overwriting is refused, and closes what it
opened. Files go to a new temporary folder.

## Conventions

- `path_or_active` (and `assembly`) accept a file path, the title of an open document
  (`Part1`, `bracket.SLDPRT`), or empty / `active` for the active document. A path that
  isn't open yet is opened first (read-only, or imported).
- Units: mm, g, mm², mm³, degrees, kg·mm². Coordinates are in the document's frame as
  SolidWorks sees it.
- **Geometry references** are either a name (`"Sketch1"`, `"Boss-Extrude1"`,
  `"Front Plane"`, `"front"`/`"top"`/`"right"`, `"Axis1"`, `"Line1@Sketch2"`) or a point on
  the entity in mm: `{"face": [x, y, z]}`, `{"edge": [...]}` or `{"vertex": [...]}`. The
  server picks the entity nearest the point by searching the bodies (within 0.5 mm), so it
  doesn't depend on the view. In assemblies the point is in assembly coordinates, and the
  pick knows which component it belongs to. `get_topology` lists faces and edges with a
  point on each.
- Every feature tool returns the feature name, any rebuild error, and the part's new
  bounding box and volume, so the caller can check the result.

## Tools

### Inspect (read-only)

| Tool | What it does |
|---|---|
| `open_document(path)` | Opens a part, assembly or drawing read-only, or imports STEP/IGES/Parasolid/STL. Reports kind, title, path, and body or component counts. |
| `list_open_documents(include_hidden)` | SolidWorks version and open documents (title, kind, path, read-only, unsaved changes, active). |
| `get_mass_properties(path_or_active, density_kg_m3)` | Mass, volume, area, density, centre of mass, inertia about the CoM, and material. `density_kg_m3` adds the mass at that density. |
| `list_features(...)` | The FeatureManager tree: name, type, suppressed. |
| `list_components(assembly, ...)` | Components with file, configuration, state and placement (origin plus X/Y/Z axes in the root frame). |
| `get_bounding_box(path_or_active)` | Axis-aligned min/max/size. Exact for parts; SolidWorks' own box for assemblies. |
| `list_dimensions(path_or_active)` | Driving dimensions with full names and values. |
| `get_topology(path_or_active, kinds)` | A part's faces (type, area, normal, point) and edges (type, length, point). |
| `list_mates(assembly)` | Mates: type, alignment, components, entity kinds, and distance/angle values. |
| `list_configurations(path_or_active)` | Configurations, and which one is active. |
| `list_materials(search)` | Searches the installed material libraries: exact name, class, database, density. |

### Change (in memory)

| Tool | What it does |
|---|---|
| `set_dimension(name, value, ...)` | Sets a dimension (mm or degrees) and rebuilds. |
| `rebuild(path_or_active)` | Forces a rebuild. |
| `set_material(material, database, path_or_active, all_parts)` | Assigns a library material to a part, or to every part of an assembly, and returns the new mass. |
| `activate_configuration(name, ...)` / `add_configuration(name, ...)` | Switches or adds configurations. |

### Model

| Tool | What it does |
|---|---|
| `new_part()` / `new_assembly()` | New unsaved document from the default template. |
| `create_sketch(on, entities, path_or_active, coords, relations, dimensions, fully_define, name)` | Sketch on a plane or planar face: line, centerline, polyline, rectangle, center_rectangle, circle, arc, 3point_arc, polygon, slot, spline, point. Points are 2D sketch coordinates, or 3D model coordinates with `coords="model"`. Entities can carry an `id`; `relations` and `dimensions` refer to them (`"c1"`, `"c1.center"`, `"r1.top"`, `"origin"`, ...), and `define: true` adds a circle's or rectangle's usual dimensions. Reports whether the sketch is fully defined; `fully_define="auto"` lets SolidWorks dimension what is left. Returns the sketch name, entity names and its frame. |
| `sketch_status(sketches, path_or_active)` | Whether each sketch is fully defined. |
| `rename_feature(name, new_name, path_or_active)` | Rename a feature, sketch, plane or axis. |
| `extrude(sketch, depth, cut, end, ...)` | Boss or cut: blind, through_all, through_all_both, mid_plane or up_to_next; reverse, both directions and draft. |
| `revolve(sketch, angle_deg, axis, cut)` | About a sketch centerline, sketch line, axis or edge. |
| `loft(profiles, cut, closed)` | Through two or more profiles. |
| `sweep(path, profile, circular_diameter, cut)` | A profile along a path, or a round section of the given diameter. |
| `fillet(edges, radius)` / `chamfer(edges, distance, angle_deg, distance2)` | Edge treatments. |
| `shell(thickness, remove_faces, outward)` | Hollows the part. |
| `mirror(features, plane)` | Mirrors features across a plane or face. |
| `linear_pattern(...)` / `circular_pattern(...)` | Pattern features along one or two directions, or around an axis. |
| `create_plane(reference, offset, angle_deg, axis)` / `create_axis(references)` | Reference geometry. |
| `delete_feature(name, delete_children)` / `undo(steps)` | Back out a change. |

### Assemblies

| Tool | What it does |
|---|---|
| `insert_component(file, assembly, position_mm, configuration)` | Inserts a saved part or assembly with its origin at `position_mm`. |
| `add_mate(mate_type, entities, value, alignment, flip, assembly)` | coincident, concentric, perpendicular, parallel, tangent, distance, angle or lock between two picked entities. Returns the mate's name. |

### Write files

| Tool | What it does |
|---|---|
| `export(path_or_active, format, out_path, view, stl_single_file)` | Copy to a new file. Parts and assemblies: `step`, `iges`, `parasolid`, `stl`, `3mf`, `png`, `jpg`. Drawings: `pdf`, `dxf`, `dwg`, `png`, `jpg`. |
| `save_as(out_path, path_or_active, save_unsaved_components)` | New native file. The open document then points at it, and the original file is untouched. For assemblies, unsaved components (e.g. from a STEP import) can be saved next to it. |
| `create_drawing(model_path, sheet, projection, isometric, insert_dimensions, scale)` | New drawing of a saved model: three standard views, an isometric view and the model dimensions. |
| `close_document(path_or_title, discard_changes)` | Closes without saving. |

## Verified on SolidWorks 2026

- **Inspection:** STEP part and assembly import (a 44-component arm assembly), mass
  properties, bounding boxes, components and placements, features, dimensions,
  `set_dimension`, `rebuild`, `close_document`.
- **Export:** STEP, IGES, Parasolid, STL (part and single-file assembly), 3MF, PNG and JPG.
  For drawings: PDF, DXF and PNG.
- **Modelling:** sketches with every entity type in both coordinate modes, and sketches on
  planes and on faces. Extrude, cut through all, revolve, loft, sweep (with a profile and
  round), fillet, chamfer, shell, mirror, linear and circular patterns, offset and angled
  planes, axes, `delete_feature` and `undo`.
- **Materials and configurations:** list/set material (ABS → mass = volume × 1020 kg/m³),
  list/add/activate configurations.
- **Assemblies:** `new_assembly`, `insert_component` placement, face picking in assembly
  coordinates, distance and coincident mates, and `list_mates`.
- **Files:** `save_as` for a part, an assembly and a drawing, refusal to overwrite,
  `create_drawing` (4 views, model dimensions).

Not exercised yet: DWG export, cut variants of loft/sweep/revolve, mate types other than
distance and coincident, and `save_as` with `save_unsaved_components` on an imported
assembly.

## Known quirks

- **No material in STEP files.** Imported parts have none, so SolidWorks uses 1000 kg/m³.
  Use `set_material` or `density_kg_m3`.
- **Frames.** A Z-up STEP comes in rotated into SolidWorks' Y-up frame, and reported
  coordinates are SolidWorks' coordinates. The default planes are Front = XY, Top = XZ and
  Right = YZ. Sketch coordinates on Top are (X, −Z) and on Right (−Z, Y). Use
  `coords="model"` to avoid thinking about this.
- **Drawings need a saved model.** Use `save_as` on a new part first.
- **Imported assembly components** get virtual paths that don't exist on disk
  (`file_on_disk: false`). `save_as` asks before writing them.
- **Images** capture the SolidWorks window at its current size.
- **Duplicate titles.** SolidWorks can hold several unsaved imports with the same title,
  but closes only the first by name. `close_document` refuses rather than close the wrong
  one.
- **One COM thread.** All calls run one at a time, so a long rebuild or export blocks the
  other tools until it finishes.
- **Mass quirk.** In SolidWorks 2026, reading `IMassProperty.Volume` before `Mass` makes it
  compute with a density of 1 kg/m³. The server always reads `Mass` first.
- **API quirks handled in code:**
  - `AddComponent5` places the component's bounding-box centre at the given point, so the
    server then sets the component transform.
  - `InsertRefPlane` returns an `IRefPlane`, not a feature.
  - `SelectByID2` with coordinates misses faces depending on the view, so the server
    picks entities geometrically instead.

## Layout

- `server.py`: tool registration (MCP layer only).
- `swmcp/core.py`: COM connection, the single COM thread, document lookup and selection.
- `swmcp/query.py`: read-only tools.
- `swmcp/edit.py`: dimensions, materials, configurations, closing.
- `swmcp/model.py`: sketches, features and assemblies.
- `swmcp/sketch.py`: sketch relations, dimensions and the fully-defined check.
- `swmcp/output.py`: export, save_as and drawings.
- `tests/smoke_test.py`: end-to-end test over MCP stdio.
