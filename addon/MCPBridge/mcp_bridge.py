"""XML-RPC bridge that lets the FreeCAD MCP server drive a running FreeCAD.

Listens on 127.0.0.1 only. In the GUI, every call is run on the Qt main
thread (FreeCAD is not thread-safe); in FreeCADCmd it runs directly.
"""

import base64
import contextlib
import io
import os
import queue
import tempfile
import threading
import traceback
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

import FreeCAD as App

DEFAULT_PORT = int(os.environ.get("FREECAD_MCP_PORT", "9875"))

_server = None
_thread = None
_tasks = queue.Queue()
_timer = None


def _has_gui():
    return bool(App.GuiUp)


def _gui():
    import FreeCADGui

    return FreeCADGui


# ---------------------------------------------------------------- conversion


def to_plain(value, depth=0):
    """Convert FreeCAD values into XML-RPC friendly data."""
    if depth > 4:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, App.Vector):
        return [round(value.x, 6), round(value.y, 6), round(value.z, 6)]
    if isinstance(value, App.Placement):
        rot = value.Rotation
        return {
            "Base": to_plain(value.Base),
            "Rotation": {"Axis": to_plain(rot.Axis), "Angle": round(rot.Angle * 180 / 3.141592653589793, 6)},
        }
    if isinstance(value, App.Rotation):
        return {"Axis": to_plain(value.Axis), "Angle": round(value.Angle * 180 / 3.141592653589793, 6)}
    if isinstance(value, App.Units.Quantity):
        return round(value.Value, 6)
    if isinstance(value, App.DocumentObject):
        return value.Name
    if isinstance(value, (list, tuple)):
        return [to_plain(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {str(k): to_plain(v, depth + 1) for k, v in value.items()}
    if hasattr(value, "ShapeType") and hasattr(value, "isNull"):
        return shape_summary(value)
    return str(value)


def shape_summary(shape):
    if shape is None or shape.isNull():
        return None
    bb = shape.BoundBox
    info = {
        "ShapeType": shape.ShapeType,
        "IsValid": shape.isValid(),
        "BoundBox": {
            "Min": [round(bb.XMin, 4), round(bb.YMin, 4), round(bb.ZMin, 4)],
            "Max": [round(bb.XMax, 4), round(bb.YMax, 4), round(bb.ZMax, 4)],
            "Size": [round(bb.XLength, 4), round(bb.YLength, 4), round(bb.ZLength, 4)],
        },
        "Solids": len(shape.Solids),
        "Faces": len(shape.Faces),
        "Edges": len(shape.Edges),
    }
    try:
        info["Volume"] = round(shape.Volume, 4)
        info["Area"] = round(shape.Area, 4)
    except Exception:
        pass
    return info


def _make_placement(value):
    if isinstance(value, App.Placement):
        return value
    base = App.Vector(*value.get("Base", [0, 0, 0]))
    rot = value.get("Rotation", {})
    if "Axis" in rot or "Angle" in rot:
        rotation = App.Rotation(App.Vector(*rot.get("Axis", [0, 0, 1])), rot.get("Angle", 0))
    elif {"Yaw", "Pitch", "Roll"} & set(rot):
        rotation = App.Rotation(rot.get("Yaw", 0), rot.get("Pitch", 0), rot.get("Roll", 0))
    else:
        rotation = App.Rotation()
    return App.Placement(base, rotation)


def _convert_for(obj, prop, value):
    """Convert plain input into the type the property expects."""
    doc = obj.Document
    ptype = obj.getTypeIdOfProperty(prop) if prop in obj.PropertiesList else ""
    if "Placement" in ptype and isinstance(value, dict):
        return _make_placement(value)
    if ("Vector" in ptype or "Position" in ptype or "Direction" in ptype) and isinstance(value, (list, tuple)):
        return App.Vector(*value)
    if ptype in ("App::PropertyLink", "App::PropertyLinkChild", "App::PropertyLinkGlobal") and isinstance(value, str):
        target = doc.getObject(value) or _by_label(doc, value)
        if target is None:
            raise ValueError(f"Linked object '{value}' not found")
        return target
    if ptype.startswith("App::PropertyLinkList") and isinstance(value, (list, tuple)):
        out = []
        for v in value:
            target = doc.getObject(v) or _by_label(doc, v)
            if target is None:
                raise ValueError(f"Linked object '{v}' not found")
            out.append(target)
        return out
    if ptype.startswith("App::PropertyLinkSub") and isinstance(value, (list, tuple)) and len(value) == 2:
        target = doc.getObject(value[0]) or _by_label(doc, value[0])
        subs = value[1] if isinstance(value[1], (list, tuple)) else [value[1]]
        return (target, subs)
    return value


def _by_label(doc, label):
    found = doc.getObjectsByLabel(label)
    return found[0] if found else None


def _set_properties(obj, props):
    for key, value in (props or {}).items():
        if key not in obj.PropertiesList:
            raise ValueError(f"{obj.Name} ({obj.TypeId}) has no property '{key}'")
        setattr(obj, key, _convert_for(obj, key, value))


def _set_view_properties(obj, props):
    if not props or not _has_gui() or obj.ViewObject is None:
        return
    vo = obj.ViewObject
    for key, value in props.items():
        if isinstance(value, list):
            value = tuple(value)
        setattr(vo, key, value)


# ---------------------------------------------------------------- helpers


def _doc(name=None):
    if name:
        doc = App.getDocument(name) if name in App.listDocuments() else None
        if doc is None:
            for d in App.listDocuments().values():
                if d.Label == name:
                    doc = d
        if doc is None:
            raise ValueError(f"Document '{name}' not found. Open: {list(App.listDocuments())}")
        return doc
    doc = App.ActiveDocument
    if doc is None:
        raise ValueError("No active document. Create one with create_document.")
    return doc


def _obj(doc, name):
    obj = doc.getObject(name) or _by_label(doc, name)
    if obj is None:
        raise ValueError(f"Object '{name}' not found in {doc.Name}")
    return obj


def _object_info(obj, full=False):
    info = {
        "Name": obj.Name,
        "Label": obj.Label,
        "TypeId": obj.TypeId,
        "Valid": obj.isValid(),
    }
    if hasattr(obj, "Placement"):
        info["Placement"] = to_plain(obj.Placement)
    if hasattr(obj, "Shape"):
        info["Shape"] = shape_summary(obj.Shape)
    parents = [p.Name for p in obj.InList]
    if parents:
        info["UsedBy"] = parents
    if _has_gui() and obj.ViewObject is not None:
        info["Visible"] = bool(obj.ViewObject.Visibility)
    if full:
        props = {}
        for p in obj.PropertiesList:
            if p in ("Shape", "Proxy", "ExpressionEngine", "Label2", "Visibility"):
                continue
            try:
                props[p] = to_plain(getattr(obj, p))
            except Exception as exc:
                props[p] = f"<unreadable: {exc}>"
        info["Properties"] = props
    return info


def _result(**kwargs):
    kwargs.setdefault("ok", True)
    return kwargs


# ---------------------------------------------------------------- commands


def ping():
    return _result(version=".".join(App.Version()[:3]), gui=_has_gui())


def execute_code(code):
    out = io.StringIO()
    ns = {"App": App, "FreeCAD": App, "__name__": "__mcp__"}
    if _has_gui():
        ns["Gui"] = ns["FreeCADGui"] = _gui()
    try:
        import Part

        ns["Part"] = Part
    except ImportError:
        pass
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            exec(compile(code, "<mcp>", "exec"), ns)
        if App.ActiveDocument:
            App.ActiveDocument.recompute()
        res = ns.get("result")
        return _result(output=out.getvalue(), result=to_plain(res) if res is not None else None)
    except Exception:
        return _result(ok=False, output=out.getvalue(), error=traceback.format_exc(limit=5))


def list_documents():
    return _result(
        documents=[
            {"Name": d.Name, "Label": d.Label, "FileName": d.FileName, "Objects": len(d.Objects)}
            for d in App.listDocuments().values()
        ],
        active=App.ActiveDocument.Name if App.ActiveDocument else None,
    )


def create_document(name):
    doc = App.newDocument(name)
    if _has_gui():
        _gui().ActiveDocument.ActiveView.viewIsometric()
    return _result(Name=doc.Name)


def open_document(path):
    doc = App.openDocument(os.path.expanduser(path))
    return _result(Name=doc.Name, Objects=len(doc.Objects))


def save_document(doc_name=None, path=None):
    doc = _doc(doc_name)
    if path:
        doc.saveAs(os.path.expanduser(path))
    elif doc.FileName:
        doc.save()
    else:
        raise ValueError("Document was never saved; provide a path")
    return _result(FileName=doc.FileName)


def close_document(doc_name):
    doc = _doc(doc_name)
    App.closeDocument(doc.Name)
    return _result()


def list_objects(doc_name=None):
    doc = _doc(doc_name)
    return _result(document=doc.Name, objects=[_object_info(o) for o in doc.Objects])


def get_object(doc_name, name):
    doc = _doc(doc_name)
    return _result(object=_object_info(_obj(doc, name), full=True))


def create_object(doc_name, type_id, name=None, properties=None, view_properties=None):
    doc = _doc(doc_name)
    obj = doc.addObject(type_id, name or type_id.split("::")[-1])
    try:
        _set_properties(obj, properties)
        _set_view_properties(obj, view_properties)
    except Exception:
        doc.removeObject(obj.Name)
        raise
    doc.recompute()
    # Hide inputs of boolean-like features so the result is visible.
    if _has_gui():
        for link in obj.OutList:
            if obj.TypeId.startswith(("Part::Cut", "Part::Fuse", "Part::Common", "Part::MultiFuse", "Part::MultiCommon")):
                link.ViewObject.Visibility = False
    return _result(object=_object_info(obj))


def edit_object(doc_name, name, properties=None, view_properties=None):
    doc = _doc(doc_name)
    obj = _obj(doc, name)
    _set_properties(obj, properties)
    _set_view_properties(obj, view_properties)
    doc.recompute()
    return _result(object=_object_info(obj))


def delete_object(doc_name, name):
    doc = _doc(doc_name)
    obj = _obj(doc, name)
    doc.removeObject(obj.Name)
    doc.recompute()
    return _result()


def export_objects(doc_name, names, path):
    doc = _doc(doc_name)
    objs = [_obj(doc, n) for n in names] if names else [o for o in doc.Objects if hasattr(o, "Shape") and not o.InList]
    path = os.path.expanduser(path)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".stl", ".obj", ".ply", ".amf", ".3mf"):
        import Mesh

        Mesh.export(objs, path)
    elif ext in (".step", ".stp", ".iges", ".igs", ".brep", ".brp"):
        import Import

        if ext in (".brep", ".brp"):
            import Part

            Part.export(objs, path)
        else:
            Import.export(objs, path)
    else:
        raise ValueError(f"Unsupported export format '{ext}'")
    return _result(path=path, objects=[o.Name for o in objs], bytes=os.path.getsize(path))


def get_view(view="isometric", width=800, height=600, doc_name=None):
    if not _has_gui():
        raise RuntimeError("Screenshots need the FreeCAD GUI")
    Gui = _gui()
    if doc_name:
        Gui.getDocument(_doc(doc_name).Name).activeView()
        App.setActiveDocument(_doc(doc_name).Name)
    gdoc = Gui.ActiveDocument
    if gdoc is None:
        raise ValueError("No active document")
    av = gdoc.ActiveView
    views = {
        "isometric": "viewIsometric",
        "front": "viewFront",
        "back": "viewRear",
        "top": "viewTop",
        "bottom": "viewBottom",
        "left": "viewLeft",
        "right": "viewRight",
        "dimetric": "viewDimetric",
        "trimetric": "viewTrimetric",
    }
    if view != "current":
        # Camera animation would leave the snapshot mid-turn.
        animated = av.isAnimationEnabled() if hasattr(av, "isAnimationEnabled") else False
        if animated:
            av.setAnimationEnabled(False)
        try:
            getattr(av, views.get(view, "viewIsometric"))()
            av.fitAll()
        finally:
            if animated:
                av.setAnimationEnabled(True)
    for _ in range(3):
        Gui.updateGui()
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        av.saveImage(path, int(width), int(height), "Current")
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
    finally:
        os.unlink(path)
    return _result(png_base64=data)


def recompute(doc_name=None):
    doc = _doc(doc_name)
    doc.recompute()
    invalid = [o.Name for o in doc.Objects if not o.isValid()]
    return _result(invalid=invalid)


COMMANDS = {
    f.__name__: f
    for f in (
        ping,
        execute_code,
        list_documents,
        create_document,
        open_document,
        save_document,
        close_document,
        list_objects,
        get_object,
        create_object,
        edit_object,
        delete_object,
        export_objects,
        get_view,
        recompute,
    )
}


# ---------------------------------------------------------------- dispatch


def _safe_call(func, args):
    try:
        return func(*args)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc(limit=3)}


class _Dispatcher:
    def _dispatch(self, method, params):
        func = COMMANDS.get(method)
        if func is None:
            return {"ok": False, "error": f"Unknown method {method}"}
        if not _has_gui():
            return _safe_call(func, params)
        done = threading.Event()
        box = {}

        def job():
            box["r"] = _safe_call(func, params)
            done.set()

        _tasks.put(job)
        if not done.wait(120):
            return {"ok": False, "error": "Timed out waiting for FreeCAD main thread"}
        return box["r"]


def _process_queue():
    while True:
        try:
            job = _tasks.get_nowait()
        except queue.Empty:
            return
        job()


class _Handler(SimpleXMLRPCRequestHandler):
    rpc_paths = ("/RPC2", "/")

    def log_message(self, *args):
        pass


def _make_server(port):
    server = SimpleXMLRPCServer(("127.0.0.1", port), requestHandler=_Handler, allow_none=True, logRequests=False)
    server.register_instance(_Dispatcher())
    return server


def start(port=DEFAULT_PORT):
    """Start the bridge in the background (GUI mode)."""
    global _server, _thread, _timer
    if _server is not None:
        return
    from PySide import QtCore

    _server = _make_server(port)
    _thread = threading.Thread(target=_server.serve_forever, daemon=True)
    _thread.start()
    _timer = QtCore.QTimer()
    _timer.timeout.connect(_process_queue)
    _timer.start(30)
    App.Console.PrintMessage(f"MCP bridge listening on 127.0.0.1:{port}\n")


def stop():
    global _server, _thread, _timer
    if _server is None:
        return
    _server.shutdown()
    _server.server_close()
    if _timer:
        _timer.stop()
    _server = _thread = _timer = None
    App.Console.PrintMessage("MCP bridge stopped\n")


def is_running():
    return _server is not None


def serve_forever(port=DEFAULT_PORT):
    """Blocking server for headless use (FreeCADCmd)."""
    server = _make_server(port)
    print(f"MCP bridge (headless) listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever()
