"""MCP server for OrcaSlicer (command-line slicing, no GUI automation).

OrcaSlicer ships its vendor profiles in a packed format the CLI cannot resolve
`inherits` against, so slicing is template based: a template is any project
.3mf saved from the OrcaSlicer GUI (printer + process + filament, fully
resolved). For each job the template's mesh is swapped for the given STL
models, settings are patched, and the CLI slices the result.

Env: ORCA_CMD (default "flatpak run com.orcaslicer.OrcaSlicer"),
ORCA_DATADIR (OrcaSlicer config dir), ORCA_MCP_HOME (templates + job dirs).
"""

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

ORCA_CMD = shlex.split(os.environ.get("ORCA_CMD", "flatpak run com.orcaslicer.OrcaSlicer"))
DATADIR = Path(
    os.environ.get(
        "ORCA_DATADIR",
        "~/.var/app/com.orcaslicer.OrcaSlicer/config/OrcaSlicer",
    )
).expanduser()
HOME = Path(os.environ.get("ORCA_MCP_HOME", "~/.local/share/orca-mcp")).expanduser()
TEMPLATES = HOME / "templates"
JOBS = HOME / "jobs"

# Bambu dual-nozzle printers (H2D...): filament_map 1 = left nozzle, 2 = right.
NOZZLES = {"left": "1", "right": "2"}

SUMMARY_KEYS = [
    "printer_settings_id", "print_settings_id", "filament_settings_id", "filament_type",
    "layer_height", "wall_loops", "sparse_infill_pattern", "sparse_infill_density",
    "top_shell_layers", "bottom_shell_layers", "enable_support", "brim_type",
    "nozzle_temperature", "filament_map", "filament_map_mode",
]

mcp = MCPServer(
    name="orcaslicer",
    instructions=(
        "Slice models with OrcaSlicer from the command line. Units are mm. "
        "Slicing needs a template: a project .3mf the user saved from the OrcaSlicer GUI "
        "with the right printer, process and filament (add one with save_template). "
        "Typical flow: list_templates -> slice(models=[...stl], template=..., "
        "overrides={'wall_loops': '3', 'sparse_infill_pattern': 'gyroid', "
        "'sparse_infill_density': '40%'}, nozzle='left') -> open_in_orca. "
        "Setting names are OrcaSlicer config keys (see get_settings). Values are strings; "
        "per-filament or per-extruder keys are lists. The models are placed flat as they "
        "are in the STL (orient=False), so export them from CAD in print orientation. "
        "Nothing is ever sent to a printer: the user prints from the OrcaSlicer GUI."
    ),
)


class OrcaError(ToolError):
    pass


def dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- templates

def _template_path(name: str) -> Path:
    if not re.fullmatch(r"[\w .+-]+", name):
        raise OrcaError(f"Bad template name {name!r}: use letters, digits, space, . + - _")
    return TEMPLATES / f"{name}.3mf"


def _read_project(path: Path) -> tuple[dict, str]:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if "Metadata/project_settings.config" not in names:
            raise OrcaError(f"{path} has no Metadata/project_settings.config - save it as a "
                            "project from OrcaSlicer (File > Save Project).")
        cfg = json.loads(z.read("Metadata/project_settings.config"))
        model_settings = z.read("Metadata/model_settings.config").decode()
        objs = [n for n in names if n.startswith("3D/Objects/") and n.endswith(".model")]
        if not objs:
            raise OrcaError(f"{path} contains no object - put any model on the plate before "
                            "saving the template.")
    return cfg, model_settings


def _plate_nozzle(model_settings: str) -> str | None:
    m = re.search(r'key="filament_maps" value="([^"]*)"', model_settings)
    mode = re.search(r'key="filament_map_mode" value="([^"]*)"', model_settings)
    if not m:
        return None
    return f"{m.group(1)} ({mode.group(1) if mode else '?'})"


def _summary(cfg: dict) -> dict:
    out = {k: cfg.get(k) for k in SUMMARY_KEYS if k in cfg}
    return out


@mcp.tool()
def list_templates() -> str:
    """List saved slicing templates with their printer, process, filament and key settings."""
    TEMPLATES.mkdir(parents=True, exist_ok=True)
    res = []
    for p in sorted(TEMPLATES.glob("*.3mf")):
        try:
            cfg, ms = _read_project(p)
            res.append({"name": p.stem, **_summary(cfg), "plate_filament_maps": _plate_nozzle(ms)})
        except Exception as exc:  # noqa: BLE001
            res.append({"name": p.stem, "error": str(exc)})
    return dump({"templates_dir": str(TEMPLATES), "templates": res})


@mcp.tool()
def save_template(name: str, project_path: str) -> str:
    """Store a project .3mf saved from the OrcaSlicer GUI as a reusable template.
    The project must contain at least one object (its mesh is replaced on each slice)."""
    src = Path(project_path).expanduser()
    if not src.is_file():
        raise OrcaError(f"No such file: {src}")
    cfg, ms = _read_project(src)
    dst = _template_path(name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return dump({"saved": str(dst), **_summary(cfg), "plate_filament_maps": _plate_nozzle(ms)})


@mcp.tool()
def template_from_presets(
    name: str,
    base: str,
    printer: str,
    process: str,
    filament: str,
    bed_type: str | None = None,
) -> str:
    """Create a template for another printer/process/filament from OrcaSlicer's system
    preset names, without the GUI. `base` is any existing template (only its file
    structure is reused). Names must match OrcaSlicer exactly, e.g. printer
    "Bambu Lab P1S 0.4 nozzle", process "0.20mm Standard @BBL X1C", filament
    "Generic PETG" or "Bambu PETG Basic @BBL X1C". bed_type e.g. "Textured PEI Plate",
    "High Temp Plate", "Cool Plate", "Engineering Plate".
    The CLI fills every value from those presets when slicing; check the first slice's
    report (printer_settings_id, filament_type, temperatures) to confirm the names."""
    src = _template_path(base)
    if not src.is_file():
        raise OrcaError(f"Template {base!r} not found")
    with zipfile.ZipFile(src) as z:
        files = {n: z.read(n) for n in z.namelist()}
    cfg = json.loads(files["Metadata/project_settings.config"])
    n_fil = len(cfg.get("filament_settings_id") or [1])
    cfg["printer_settings_id"] = printer
    cfg["print_settings_id"] = process
    cfg["filament_settings_id"] = [filament] * n_fil
    # The CLI checks these against the process preset's compatible printers.
    cfg["printer_model"] = re.sub(r"\s+\d+(\.\d+)? nozzle$", "", printer)
    cfg["print_compatible_printers"] = [printer]
    cfg["upward_compatible_machine"] = []
    cfg["default_print_profile"] = process
    cfg["inherits_group"] = [""] * len(cfg.get("inherits_group") or ["", "", ""])
    # Nothing differs from the system presets: every value comes from them.
    cfg["different_settings_to_system"] = [""] * len(
        cfg.get("different_settings_to_system") or ["", "", ""])
    cfg["filament_map"] = ["1"] * n_fil
    if bed_type:
        cfg["curr_bed_type"] = bed_type
    files["Metadata/project_settings.config"] = json.dumps(cfg, indent=4).encode()
    ms = files["Metadata/model_settings.config"].decode()
    ms = re.sub(r'key="filament_maps" value="[^"]*"',
                f'key="filament_maps" value="{" ".join(["1"] * n_fil)}"', ms)
    files["Metadata/model_settings.config"] = ms.encode()
    dst = _template_path(name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    return dump({"saved": str(dst), "printer": printer, "process": process,
                 "filament": filament, "bed_type": bed_type,
                 "note": "Slice once and check the report to confirm the preset names resolved."})


@mcp.tool()
def get_settings(template: str, keys: list[str] | None = None, search: str | None = None) -> str:
    """Read setting values from a template. Give exact `keys`, or `search` (substring,
    e.g. 'infill' or 'support') to discover key names. With neither, returns a summary."""
    cfg, _ = _read_project(_template_path(template))
    if keys:
        return dump({k: cfg.get(k, "<missing>") for k in keys})
    if search:
        s = search.lower()
        hits = {k: v for k, v in cfg.items() if s in k.lower()}
        return dump(dict(list(hits.items())[:80]))
    return dump(_summary(cfg))


# ------------------------------------------------------------------- meshes

def _read_stl(path: Path) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    data = path.read_bytes()
    tris: list[tuple] = []
    is_ascii = data[:5].lower() == b"solid" and b"facet" in data[:1000]
    if not is_ascii and len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + n * 50 != len(data):
            is_ascii = data[:5].lower() == b"solid"
    if is_ascii:
        pts = [tuple(map(float, m)) for m in
               re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)]
        tris = [tuple(pts[i:i + 3]) for i in range(0, len(pts) - 2, 3)]
    else:
        n = struct.unpack_from("<I", data, 80)[0]
        for i in range(n):
            v = struct.unpack_from("<12f", data, 84 + i * 50)
            tris.append((v[3:6], v[6:9], v[9:12]))
    if not tris:
        raise OrcaError(f"{path}: no triangles found")
    index: dict[tuple, int] = {}
    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    for tri in tris:
        ids = []
        for p in tri:
            key = tuple(round(c, 5) for c in p)
            if key not in index:
                index[key] = len(verts)
                verts.append(key)
            ids.append(index[key])
        if len(set(ids)) == 3:
            faces.append(tuple(ids))
    return verts, faces


def _uuid() -> str:
    return str(uuid.uuid4())


_NS = ('xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
       'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
       'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
       'requiredextensions="p"')


def _object_xml(oid: int, verts, faces) -> str:
    v = "\n".join(f'     <vertex x="{x:.6g}" y="{y:.6g}" z="{z:.6g}"/>' for x, y, z in verts)
    t = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" {_NS}>\n'
            f' <metadata name="BambuStudio:3mfVersion">1</metadata>\n <resources>\n'
            f'  <object id="{oid}" p:UUID="{_uuid()}" type="model">\n   <mesh>\n    <vertices>\n{v}\n'
            f'    </vertices>\n    <triangles>\n{t}\n    </triangles>\n   </mesh>\n  </object>\n'
            f' </resources>\n <build/>\n</model>\n')


def _build_job(template: Path, models: list[Path], copies: list[int], cfg: dict,
               nozzle_map: str | None, out: Path) -> None:
    with zipfile.ZipFile(template) as z:
        files = {n: z.read(n) for n in z.namelist()}
    root = files["3D/3dmodel.model"].decode()
    ms = files["Metadata/model_settings.config"].decode()
    plate = re.search(r"<plate>.*?</plate>", ms, flags=re.S).group(0)
    plate = re.sub(r"\s*<model_instance>.*?</model_instance>", "", plate, flags=re.S)
    if nozzle_map is not None:
        plate = re.sub(r'key="filament_map_mode" value="[^"]*"',
                       'key="filament_map_mode" value="Manual"', plate)
        plate = re.sub(r'key="filament_maps" value="[^"]*"',
                       f'key="filament_maps" value="{nozzle_map}"', plate)

    # drop template objects / caches of the old slice
    for n in list(files):
        if n.startswith("3D/Objects/") or re.match(r"Metadata/(plate_\d+\.(gcode|json|png)|"
                                                  r"top_\d+\.png|pick_\d+\.png|"
                                                  r"plate_no_light_\d+\.png|plate_\d+_small\.png)", n):
            del files[n]

    bed = cfg.get("printable_area") or ["0x0", "200x200"]
    xs = [float(p.split("x")[0]) for p in bed]
    ys = [float(p.split("x")[1]) for p in bed]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2

    res_xml, build_xml, rels, objs_cfg, inst_cfg, asm = [], [], [], [], [], []
    ident = 100
    for i, (path, n) in enumerate(zip(models, copies)):
        verts, faces = _read_stl(path)
        mn = [min(v[k] for v in verts) for k in range(3)]
        mx = [max(v[k] for v in verts) for k in range(3)]
        c = [(mn[k] + mx[k]) / 2 for k in range(3)]
        verts = [(x - c[0], y - c[1], z - c[2]) for x, y, z in verts]
        half_h = (mx[2] - mn[2]) / 2
        mesh_id, obj_id = 2 * i + 1, 2 * i + 2
        part = f"3D/Objects/{re.sub(r'[^\w.-]', '_', path.stem)}_{i + 1}.model"
        files[part] = _object_xml(mesh_id, verts, faces).encode()
        rels.append(f' <Relationship Target="/{part}" Id="rel-{i + 1}" '
                    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>')
        res_xml.append(
            f'  <object id="{obj_id}" p:UUID="{_uuid()}" type="model">\n   <components>\n'
            f'    <component p:path="/{part}" objectid="{mesh_id}" p:UUID="{_uuid()}" '
            'transform="1 0 0 0 1 0 0 0 1 0 0 0"/>\n   </components>\n  </object>')
        name = path.name
        objs_cfg.append(
            f'  <object id="{obj_id}">\n    <metadata key="name" value="{name}"/>\n'
            f'    <metadata key="extruder" value="1"/>\n'
            f'    <part id="{mesh_id}" subtype="normal_part">\n'
            f'      <metadata key="name" value="{name}"/>\n'
            '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
            f'      <metadata key="source_file" value="{name}"/>\n'
            '    </part>\n  </object>')
        for k in range(n):
            build_xml.append(
                f'  <item objectid="{obj_id}" p:UUID="{_uuid()}" '
                f'transform="1 0 0 0 1 0 0 0 1 {cx:.3f} {cy:.3f} {half_h:.4f}" printable="1"/>')
            inst_cfg.append(
                f'    <model_instance>\n      <metadata key="object_id" value="{obj_id}"/>\n'
                f'      <metadata key="instance_id" value="{k}"/>\n'
                f'      <metadata key="identify_id" value="{ident}"/>\n    </model_instance>')
            asm.append(f'   <assemble_item object_id="{obj_id}" instance_id="{k}" '
                       f'transform="1 0 0 0 1 0 0 0 1 0 0 {half_h:.4f}" offset="0 0 0" />')
            ident += 1

    root = re.sub(r"<resources>.*?</resources>",
                  "<resources>\n" + "\n".join(res_xml) + "\n </resources>", root, flags=re.S)
    root = re.sub(r"(<build[^>]*>).*?</build>",
                  r"\1\n" + "\n".join(build_xml).replace("\\", "\\\\") + "\n </build>",
                  root, flags=re.S)
    files["3D/3dmodel.model"] = root.encode()
    files["3D/_rels/3dmodel.model.rels"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships '
        'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        + "\n".join(rels) + "\n</Relationships>\n").encode()
    plate = plate.replace("</plate>", "\n".join(inst_cfg) + "\n  </plate>")
    files["Metadata/model_settings.config"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + "\n".join(objs_cfg) + "\n  "
        + plate + "\n  <assemble>\n" + "\n".join(asm) + "\n  </assemble>\n</config>\n").encode()
    files["Metadata/project_settings.config"] = json.dumps(cfg, indent=4).encode()

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)


# ------------------------------------------------------------------ slicing

def _apply_overrides(cfg: dict, overrides: dict[str, Any]) -> None:
    changed = set()
    for k, v in overrides.items():
        if k not in cfg:
            raise OrcaError(f"Unknown setting {k!r} (not in template). Use get_settings(search=...).")
        old = cfg[k]
        if isinstance(old, list) and not isinstance(v, list):
            v = [str(v)] * len(old)
        elif isinstance(v, list):
            v = [str(x) for x in v]
        elif isinstance(v, bool):
            v = "1" if v else "0"
        else:
            v = str(v)
        cfg[k] = v
        changed.add(k)
    # Orca rebuilds the project from system presets + this list, so overrides
    # that are not listed here get silently dropped.
    diff = cfg.get("different_settings_to_system")
    if isinstance(diff, list) and diff:
        keys = set(filter(None, diff[0].split(";"))) | changed
        diff[0] = ";".join(sorted(keys))


def _gcode_report(gcode: str) -> dict:
    head = {}
    for line in gcode.splitlines():
        if line.startswith("; ") and " = " in line:
            k, _, v = line[2:].partition(" = ")
            head.setdefault(k.strip(), v.strip())
    rep = {k: head[k] for k in SUMMARY_KEYS if k in head}
    m = re.search(r"; model printing time: ([^;]+); total estimated time: (.+)", gcode)
    if m:
        rep["model_printing_time"], rep["total_estimated_time"] = m.group(1).strip(), m.group(2).strip()
    for k in ("filament used [g]", "filament used [mm]", "total filament weight [g]"):
        if k in head:
            rep[k] = head[k]
    heated = sorted(set(re.findall(r"^M104 S\d+ T(\d+) ; rise", gcode, flags=re.M)))
    if heated:
        phys = head.get("physical_extruder_map")
        rep["heated_hotends"] = heated
        if phys == "1,0":  # Bambu H2D: physical T1 = left, T0 = right
            rep["heated_nozzle"] = ["left" if h == "1" else "right" for h in heated]
    return rep


@mcp.tool()
def slice(
    models: list[str],
    template: str,
    overrides: dict[str, Any] | None = None,
    nozzle: str | None = None,
    copies: list[int] | None = None,
    output: str | None = None,
    orient: bool = False,
) -> str:
    """Slice STL models with a template and return the verified settings, print time
    and filament use, read back from the generated G-code.

    models: STL paths (one plate, auto-arranged). copies: instances per model.
    overrides: OrcaSlicer setting keys -> values, e.g. {"wall_loops": "3",
      "sparse_infill_pattern": "gyroid", "sparse_infill_density": "40%",
      "enable_support": "1"}.
    nozzle: "left" or "right" on dual-nozzle Bambu printers (H2D) - pins the filament
      to that nozzle (Manual map). None keeps the template's mapping.
    output: path of the sliced .gcode.3mf (default next to the first model).
    orient: let Orca auto-rotate parts (default False keeps the STL orientation)."""
    paths = [Path(m).expanduser() for m in models]
    for p in paths:
        if not p.is_file():
            raise OrcaError(f"No such file: {p}")
        if p.suffix.lower() != ".stl":
            raise OrcaError(f"{p.name}: only STL is supported")
    copies = copies or [1] * len(paths)
    if len(copies) != len(paths):
        raise OrcaError("copies must have one entry per model")
    tpl = _template_path(template)
    if not tpl.is_file():
        raise OrcaError(f"Template {template!r} not found. Use list_templates / save_template.")

    cfg, _ = _read_project(tpl)
    _apply_overrides(cfg, overrides or {})
    nozzle_map = None
    if nozzle is not None:
        if nozzle not in NOZZLES:
            raise OrcaError("nozzle must be 'left' or 'right'")
        n_fil = len(cfg.get("filament_settings_id") or [1])
        cfg["filament_map"] = [NOZZLES[nozzle]] * n_fil
        cfg["filament_map_mode"] = "Manual"
        nozzle_map = " ".join([NOZZLES[nozzle]] * n_fil)
        _apply_overrides(cfg, {})

    job = JOBS / time.strftime("%Y%m%d-%H%M%S")
    job.mkdir(parents=True, exist_ok=True)
    src = job / "input.3mf"
    _build_job(tpl, paths, copies, cfg, nozzle_map, src)

    out = Path(output).expanduser() if output else paths[0].with_suffix(".gcode.3mf")
    cmd = ORCA_CMD + ["--datadir", str(DATADIR), "--arrange", "1",
                      "--orient", "1" if orient else "0", "--slice", "0",
                      "--outputdir", str(job), "--export-3mf", "sliced.gcode.3mf", str(src)]
    try:
        proc = subprocess.run(cmd, cwd=job, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        raise OrcaError("OrcaSlicer timed out after 15 min") from None
    result = {}
    if (job / "result.json").is_file():
        result = json.loads((job / "result.json").read_text())
    if proc.returncode != 0 or result.get("return_code", 0) != 0:
        tail = "\n".join(l for l in (proc.stdout + proc.stderr).splitlines()
                         if "bus" not in l.lower() and l.strip())[-1500:]
        raise OrcaError(f"Slicing failed: {result.get('error_string', proc.returncode)}\n{tail}")

    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(job / "sliced.gcode.3mf", out)
    gcode_files = sorted(job.glob("plate_*.gcode"))
    report = _gcode_report(gcode_files[0].read_text(errors="replace")) if gcode_files else {}
    warnings = [w for p in result.get("sliced_plates", []) for w in [p.get("warning_message")] if w]
    shutil.rmtree(job, ignore_errors=True)
    return dump({"output": str(out), "settings_in_gcode": report,
                 "warnings": warnings + result.get("warnings", [])})


@mcp.tool()
def open_in_orca(path: str) -> str:
    """Open a model or (sliced) project in the OrcaSlicer GUI so the user can check it and print."""
    p = Path(path).expanduser()
    if not p.exists():
        raise OrcaError(f"No such file: {p}")
    subprocess.Popen(ORCA_CMD + [str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return dump({"opened": str(p)})


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
