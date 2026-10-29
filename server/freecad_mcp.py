"""MCP server for FreeCAD.

Talks to the MCPBridge addon running inside FreeCAD over XML-RPC
(127.0.0.1:9875 by default, override with FREECAD_MCP_PORT).
"""

import base64
import json
import os
import xmlrpc.client
from typing import Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

PORT = int(os.environ.get("FREECAD_MCP_PORT", "9875"))
URL = f"http://127.0.0.1:{PORT}/RPC2"

mcp = MCPServer(
    name="freecad",
    instructions=(
        "Control a running FreeCAD instance. Units are millimetres and degrees. "
        "Typical flow: list_documents / create_document, then create_object with Part "
        "primitives (Part::Box, Part::Cylinder, Part::Sphere, Part::Cone, Part::Torus) "
        "and booleans (Part::Cut with Base/Tool, Part::Fuse, Part::Common, "
        "Part::MultiFuse with Shapes). Use execute_code for anything else "
        "(Sketcher, PartDesign, fillets, arrays...). Check the result with "
        "get_view (screenshot) and list_objects (sizes, volumes, validity)."
    ),
)


class FreeCADError(ToolError):
    pass


def call(method: str, *args: Any) -> dict:
    proxy = xmlrpc.client.ServerProxy(URL, allow_none=True)
    try:
        result = getattr(proxy, method)(*args)
    except ConnectionRefusedError:
        raise FreeCADError(
            f"FreeCAD is not reachable on 127.0.0.1:{PORT}. Start FreeCAD with the "
            "MCPBridge addon installed (or run `import mcp_bridge; mcp_bridge.start()` "
            "in its Python console)."
        ) from None
    if not result.get("ok", False):
        msg = result.get("error", "unknown error")
        if result.get("output"):
            msg += "\n--- output ---\n" + result["output"]
        raise FreeCADError(msg)
    result.pop("ok", None)
    return result


def dump(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


@mcp.tool()
def ping() -> str:
    """Check that FreeCAD is running and reachable. Returns version and whether the GUI is up."""
    return dump(call("ping"))


@mcp.tool()
def list_documents() -> str:
    """List open FreeCAD documents and which one is active."""
    return dump(call("list_documents"))


@mcp.tool()
def create_document(name: str) -> str:
    """Create a new empty document and make it active."""
    return dump(call("create_document", name))


@mcp.tool()
def open_document(path: str) -> str:
    """Open an .FCStd file from disk."""
    return dump(call("open_document", path))


@mcp.tool()
def save_document(doc: str | None = None, path: str | None = None) -> str:
    """Save a document. Give `path` (ending in .FCStd) for a new file or Save As."""
    return dump(call("save_document", doc, path))


@mcp.tool()
def close_document(doc: str) -> str:
    """Close a document without saving."""
    return dump(call("close_document", doc))


@mcp.tool()
def list_objects(doc: str | None = None) -> str:
    """List objects in a document (active one if omitted) with type, placement,
    bounding box, volume and validity."""
    return dump(call("list_objects", doc))


@mcp.tool()
def get_object(name: str, doc: str | None = None) -> str:
    """Get all properties of one object (by Name or Label)."""
    return dump(call("get_object", doc, name))


@mcp.tool()
def create_object(
    type_id: str,
    name: str | None = None,
    properties: dict[str, Any] | None = None,
    view_properties: dict[str, Any] | None = None,
    doc: str | None = None,
) -> str:
    """Create an object, e.g. type_id="Part::Box" with properties
    {"Length": 20, "Width": 10, "Height": 5,
     "Placement": {"Base": [0, 0, 0], "Rotation": {"Axis": [0, 0, 1], "Angle": 45}}}.

    Links take object names: Part::Cut -> {"Base": "Box", "Tool": "Cylinder"},
    Part::MultiFuse -> {"Shapes": ["A", "B"]}.
    view_properties example: {"ShapeColor": [0.8, 0.2, 0.2], "Transparency": 50}.
    """
    return dump(call("create_object", doc, type_id, name, properties or {}, view_properties or {}))


@mcp.tool()
def edit_object(
    name: str,
    properties: dict[str, Any] | None = None,
    view_properties: dict[str, Any] | None = None,
    doc: str | None = None,
) -> str:
    """Change properties of an existing object (same formats as create_object)."""
    return dump(call("edit_object", doc, name, properties or {}, view_properties or {}))


@mcp.tool()
def delete_object(name: str, doc: str | None = None) -> str:
    """Delete an object from a document."""
    return dump(call("delete_object", doc, name))


@mcp.tool()
def execute_code(code: str) -> str:
    """Run Python inside FreeCAD. Available names: App/FreeCAD, Gui/FreeCADGui (GUI only), Part.
    print() output is returned; assign to `result` to return a value.
    The active document is recomputed afterwards."""
    return dump(call("execute_code", code))


@mcp.tool()
def recompute(doc: str | None = None) -> str:
    """Recompute a document and report objects that failed."""
    return dump(call("recompute", doc))


@mcp.tool()
def export_objects(path: str, names: list[str] | None = None, doc: str | None = None) -> str:
    """Export objects to STEP/IGES/BREP/STL/OBJ/3MF, chosen by file extension.
    With no `names`, exports all top-level shapes. Use a path in your home folder
    (FreeCAD runs as a Flatpak, so /tmp is private to it)."""
    return dump(call("export_objects", doc, names or [], path))


@mcp.tool()
def get_view(
    view: str = "isometric", width: int = 800, height: int = 600, doc: str | None = None
) -> Image:
    """Screenshot of the 3D view. view: isometric, front, back, top, bottom, left,
    right, dimetric, trimetric, or current (keep the user's camera)."""
    data = call("get_view", view, width, height, doc)
    return Image(data=base64.b64decode(data["png_base64"]), format="png")


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
