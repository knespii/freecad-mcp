# Auto-start the MCP bridge when the FreeCAD GUI starts.
# Set FREECAD_MCP_AUTOSTART=0 to disable; control it manually from the
# Python console with:  import mcp_bridge; mcp_bridge.start() / mcp_bridge.stop()
import os


def _start_mcp_bridge():
    import FreeCAD

    try:
        import mcp_bridge

        mcp_bridge.start()
    except Exception as exc:
        FreeCAD.Console.PrintError(f"MCP bridge failed to start: {exc}\n")


if os.environ.get("FREECAD_MCP_AUTOSTART", "1") != "0":
    from PySide import QtCore

    QtCore.QTimer.singleShot(1000, _start_mcp_bridge)
