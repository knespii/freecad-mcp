# After every document save, export its solids as STL + STEP into one folder
# (default ~/Documents/3D prints, override with FREECAD_EXPORT_DIR).
# Files named <project>.stl / <project>.step lying next to the .FCStd are moved
# there first, so the project folder stays clean; the fresh export then
# overwrites them with the current geometry.
import os
import shutil

import FreeCAD

EXPORT_DIR = os.path.expanduser(
    os.environ.get("FREECAD_EXPORT_DIR", "~/Documents/3dmodely")
)
_observer = None


def _top_level_solids(doc):
    out = []
    for o in doc.Objects:
        shape = getattr(o, "Shape", None)
        if shape is None or shape.isNull() or not shape.Solids:
            continue
        if not getattr(o, "Visibility", True):
            continue
        # skip features owned by another shape (Body members, Cut inputs...)
        if any(hasattr(p, "Shape") for p in o.InList):
            continue
        out.append(o)
    return out


def export_document(doc):
    if not doc.FileName:
        return
    base = os.path.splitext(os.path.basename(doc.FileName))[0]
    src_dir = os.path.dirname(doc.FileName)
    os.makedirs(EXPORT_DIR, exist_ok=True)

    for ext in (".stl", ".step"):
        sibling = os.path.join(src_dir, base + ext)
        if os.path.isfile(sibling) and os.path.realpath(src_dir) != os.path.realpath(EXPORT_DIR):
            shutil.move(sibling, os.path.join(EXPORT_DIR, base + ext))

    objs = _top_level_solids(doc)
    if not objs:
        FreeCAD.Console.PrintMessage(f"AutoExport: {doc.Name} has no solids, nothing exported\n")
        return

    import Import
    import Mesh

    stl = os.path.join(EXPORT_DIR, base + ".stl")
    step = os.path.join(EXPORT_DIR, base + ".step")
    Mesh.export(objs, stl)
    Import.export(objs, step)
    FreeCAD.Console.PrintMessage(f"AutoExport: {stl}, {step}\n")


class _SaveObserver:
    def slotFinishSaveDocument(self, doc, filename):
        try:
            export_document(doc)
        except Exception as exc:
            FreeCAD.Console.PrintError(f"AutoExport failed: {exc}\n")


def install():
    global _observer
    if _observer is None:
        _observer = _SaveObserver()
        FreeCAD.addDocumentObserver(_observer)


def uninstall():
    global _observer
    if _observer is not None:
        FreeCAD.removeDocumentObserver(_observer)
        _observer = None
