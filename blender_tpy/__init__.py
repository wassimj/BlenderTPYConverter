import hashlib
import json
import base64
import math
import subprocess
import tempfile
import zlib
from pathlib import Path

import bpy
from bpy.props import StringProperty
from bpy.types import AddonPreferences, Operator, Panel
from bpy_extras.io_utils import ExportHelper, ImportHelper

BRIDGE = Path(__file__).resolve().parent / "tpy_bridge.py"
SYSTEM_PROPERTIES = {"tpy_role", "tpy_id", "tpy_graph_path", "tpy_fingerprint",
                     "tpy_preservation", "tpy_dictionary", "tpy_dictionary_key_map"}
_install_process = None
_install_log = None


def addon_preferences(context):
    return context.preferences.addons[__package__].preferences


def python_executable(context):
    path = bpy.path.abspath(addon_preferences(context).python_executable).strip()
    if not path or not Path(path).is_file():
        raise ValueError("Set a valid Python executable in TPY Converter preferences")
    return path


def probe_python(path):
    script = ("import importlib.util, importlib.metadata, json, sys; "
              "print(json.dumps({'python':sys.version.split()[0], "
              "'topologicpy':importlib.metadata.version('topologicpy') if importlib.util.find_spec('topologicpy') else None, "
              "'pythonocc':bool(importlib.util.find_spec('OCC')), "
              "'tpy_format':getattr(__import__('topologicpy.io.tpy',fromlist=['_VERSION']),'_VERSION',None) if importlib.util.find_spec('topologicpy') else None}))")
    result = subprocess.run([path, "-c", script], capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-400:])
    return json.loads(result.stdout.strip().splitlines()[-1])


def compatible_dependency(info):
    import re
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", info.get("topologicpy") or "")
    return bool(match and tuple(map(int, match.groups())) >= (0, 9, 94) and info.get("tpy_format") == 3)


class TPYPreferences(AddonPreferences):
    bl_idname = __package__

    python_executable: StringProperty(name="TopologicPy Python", subtype="FILE_PATH",
                                      description="Python executable in an environment containing TopologicPy and pythonocc-core")
    dependency_status: StringProperty(name="Dependency status", default="Select a Python environment, then check it")

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "python_executable")
        row = layout.row(align=True)
        row.operator("tpy.check_dependency", icon="FILE_REFRESH")
        row.operator("tpy.install_dependency", icon="IMPORT")
        layout.label(text=self.dependency_status)
        layout.label(text="Recommended: select a Conda environment with pythonocc-core")
        layout.operator("wm.url_open", text="Website: syntopy.io", icon="URL").url = "https://syntopy.io"
        layout.operator("wm.url_open", text="Feedback: info@syntopy.io", icon="URL").url = "mailto:info@syntopy.io"
        layout.label(text="Maintainer: Wassim Jabi (wassim@syntopy.io)")


class TPY_OT_check_dependency(Operator):
    bl_idname = "tpy.check_dependency"
    bl_label = "Check TopologicPy"
    bl_description = "Check TopologicPy and pythonocc-core in the selected external Python environment"

    def execute(self, context):
        try:
            info = probe_python(python_executable(context))
            version = info["topologicpy"]
            if not version:
                message = "TopologicPy is missing; click Install TopologicPy"
            elif not compatible_dependency(info):
                message = f"TopologicPy {version} / TPY {info.get('tpy_format')} is incompatible; install 0.9.94 or newer (TPY v3)"
            elif not info["pythonocc"]:
                message = f"TopologicPy {version} found; pythonocc-core is missing (use Conda)"
            else:
                message = f"Ready: TopologicPy {version}, pythonocc-core, Python {info['python']}"
            addon_preferences(context).dependency_status = message
            self.report({"INFO" if compatible_dependency(info) and info["pythonocc"] else "WARNING"}, message)
            return {"FINISHED"}
        except Exception as exc:
            addon_preferences(context).dependency_status = f"Check failed: {str(exc)[:160]}"
            self.report({"ERROR"}, addon_preferences(context).dependency_status)
            return {"CANCELLED"}


def poll_install():
    global _install_process, _install_log
    if _install_process is None:
        return None
    status = _install_process.poll()
    if status is None:
        return 1.0
    preferences = bpy.context.preferences.addons.get(__package__)
    if preferences:
        prefs = preferences.preferences
        if status:
            prefs.dependency_status = f"Install failed (exit {status}); see {_install_log}"
        else:
            try:
                info = probe_python(bpy.path.abspath(prefs.python_executable))
                prefs.dependency_status = (f"Installed TopologicPy {info['topologicpy']} with pythonocc-core"
                                           if compatible_dependency(info) and info["pythonocc"] else
                                           f"Installed TopologicPy {info['topologicpy']}; check TPY v3 and pythonocc-core compatibility")
            except Exception as exc:
                prefs.dependency_status = f"Install completed; check failed: {str(exc)[:120]}"
    _install_process = None
    return None


class TPY_OT_install_dependency(Operator):
    bl_idname = "tpy.install_dependency"
    bl_label = "Install TopologicPy"
    bl_description = "Install or upgrade TopologicPy in the selected Python environment using pip"

    def execute(self, context):
        global _install_process, _install_log
        if _install_process is not None and _install_process.poll() is None:
            self.report({"WARNING"}, "TopologicPy installation is already running")
            return {"CANCELLED"}
        if not getattr(bpy.app, "online_access", True):
            self.report({"ERROR"}, "Enable Online Access in Blender preferences to install TopologicPy")
            return {"CANCELLED"}
        try:
            path = python_executable(context)
            log = Path(tempfile.gettempdir()) / "blender_tpy_install.log"
            with log.open("w", encoding="utf-8") as stream:
                _install_process = subprocess.Popen(
                    [path, "-m", "pip", "install", "--upgrade", "topologicpy==0.9.94"],
                    stdout=stream, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _install_log = str(log)
            addon_preferences(context).dependency_status = f"Installing TopologicPy; log: {log}"
            bpy.app.timers.register(poll_install, first_interval=1.0)
            self.report({"INFO"}, "TopologicPy installation started")
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc)[:250])
            return {"CANCELLED"}


def bridge(scene, command, input_path, output_path):
    result = subprocess.run([python_executable(bpy.context), str(BRIDGE), command, str(input_path), str(output_path)],
                            capture_output=True, text=True, timeout=1800)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-1500:])
    return result.stdout.strip()


def local_geometry(obj):
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    mesh = obj.data
    return {"vertices": [list(v.co) for v in mesh.vertices],
            "edges": [list(e.vertices) for e in mesh.edges],
            "faces": [list(p.vertices) for p in mesh.polygons]}


def world_geometry(obj):
    geometry = local_geometry(obj)
    geometry["vertices"] = [list(obj.matrix_world @ obj.data.vertices[i].co)
                            for i in range(len(obj.data.vertices))]
    return geometry


def evaluated_world_geometry(obj, depsgraph):
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        return {"vertices": [list(evaluated.matrix_world @ vertex.co) for vertex in mesh.vertices],
                "edges": [list(edge.vertices) for edge in mesh.edges],
                "faces": [list(face.vertices) for face in mesh.polygons]}
    finally:
        evaluated.to_mesh_clear()


def property_value(value):
    """Convert Blender ID properties to JSON-compatible TPY dictionary values."""
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "items"):
        return {str(k): property_value(v) for k, v in value.items() if not str(k).startswith("_")}
    if hasattr(value, "to_list"):
        value = value.to_list()
    if isinstance(value, (list, tuple)) or (hasattr(value, "__iter__") and not isinstance(value, (str, bytes))):
        return [property_value(v) for v in value]
    return str(value)


def custom_properties(data):
    return {str(key): property_value(data[key]) for key in data.keys()
            if str(key) not in SYSTEM_PROPERTIES and not str(key).startswith("_")}


def put_dictionary_properties(obj, dictionary):
    """Store original TPY keys losslessly through Blender-safe aliases."""
    aliases = {}
    encoded = []
    keys = {str(key) for key in dictionary}
    used = set(str(key) for key in obj.keys()) | SYSTEM_PROPERTIES | keys
    assigned = set()
    for key, value in dictionary.items():
        original = str(key)
        name = original
        if (not name or name.startswith("_") or "\x00" in name
                or name in SYSTEM_PROPERTIES or len(name.encode("utf-8")) > 63
                or name in assigned):
            # Keep a readable prefix and a stable digest; never split UTF-8.
            prefix = name.replace("\x00", "_").encode("utf-8")[:40].decode("utf-8", errors="ignore")
            if not prefix or prefix.startswith("_"):
                prefix = "TPY " + prefix
            prefix = prefix.encode("utf-8")[:40].decode("utf-8", errors="ignore")
            counter = 0
            while True:
                token = hashlib.sha256((original + "\x00" + str(counter)).encode("utf-8")).hexdigest()[:16]
                name = prefix + "~" + token
                if name not in used and name not in assigned:
                    break
                counter += 1
            aliases[name] = original
        assigned.add(name)
        # Nested IDProperty groups have the same key length limit. JSON also
        # preserves nulls, mixed arrays, booleans and nested dictionary keys.
        if isinstance(value, (dict, list, tuple)) or value is None or isinstance(value, bool):
            obj[name] = json.dumps(value, ensure_ascii=False, allow_nan=False)
            encoded.append(name)
        else:
            try:
                obj[name] = value
            except (TypeError, ValueError, OverflowError, RuntimeError):
                obj[name] = json.dumps(value, ensure_ascii=False, allow_nan=False)
                encoded.append(name)
    obj["tpy_dictionary_key_map"] = json.dumps({"aliases": aliases, "json": encoded}, ensure_ascii=False)



def dictionary_properties(obj):
    mapping = json.loads(obj.get("tpy_dictionary_key_map", "{}"))
    aliases = mapping.get("aliases", {})
    encoded = set(mapping.get("json", []))
    result = {}
    for key, value in custom_properties(obj).items():
        if key in encoded:
            try:
                value = json.loads(value)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid JSON in custom property {key}: {exc}") from exc
        result[aliases.get(key, key)] = value
    return result


def put_element_dictionaries(mesh, mapping, root):
    for kind in ("face", "edge", "vertex"):
        values = {identifier.rsplit("/", 1)[1]: record["dictionary"]
                  for identifier, record in mapping.get(kind, {}).items() if record["dictionary"]}
        mesh["TPY " + kind.title() + " Dictionaries"] = json.dumps(values, ensure_ascii=False)


def read_element_dictionaries(mesh, prefix, source):
    edits = {}
    for kind in ("face", "edge", "vertex"):
        label = "TPY " + kind.title() + " Dictionaries"
        value = json.loads(mesh.get(label, "{}"))
        if not isinstance(value, dict) or any(not isinstance(d, dict) for d in value.values()):
            raise ValueError(f"{label} must be JSON mapping element indices to dictionaries")
        old = source.get(kind, {})
        for index in set(value) | {key.rsplit("/", 1)[1] for key in old}:
            key = f"{prefix}/{kind}/{index}"
            dictionary = value.get(index, {})
            if dictionary != old.get(key, {}).get("dictionary", {}):
                edits[key] = dictionary
    return edits


def color_value(value):
    return [round(float(v), 6) for v in value[:3]]


def mesh_metadata(obj):
    """Collect source mesh properties, named attributes and displayed colours."""
    mesh = obj.data
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    attributes = {}
    for attr in mesh.attributes:
        if (attr.name.startswith(("tpy_", ".")) or attr.name in {"position", "material_index", "sharp_face", "crease_edge"}
                or attr.domain not in {"POINT", "EDGE", "FACE", "CORNER"}):
            continue
        values = []
        for item in attr.data:
            if hasattr(item, "color"):
                values.append(color_value(item.color))
            elif hasattr(item, "value"):
                values.append(property_value(item.value))
            elif hasattr(item, "vector"):
                values.append(property_value(item.vector))
            else:
                values.append(None)
        attributes[attr.name] = {"domain": attr.domain, "values": values,
                                 "color": attr.data_type in {"FLOAT_COLOR", "BYTE_COLOR"}}
    faces = []
    for polygon in mesh.polygons:
        face = {}
        material = mesh.materials[polygon.material_index] if polygon.material_index < len(mesh.materials) else None
        if material:
            face["material"] = material.name
            face["color"] = color_value(material.diffuse_color)
        for name, attr in attributes.items():
            if not attr["color"]:
                continue
            if attr["domain"] == "FACE":
                colors = [attr["values"][polygon.index]]
            elif attr["domain"] == "POINT":
                colors = [attr["values"][i] for i in polygon.vertices]
            elif attr["domain"] == "CORNER":
                colors = [attr["values"][i] for i in polygon.loop_indices]
            else:
                continue
            if colors:
                face["color"] = [round(sum(c[i] for c in colors) / len(colors), 6) for i in range(3)]
                break
        faces.append(face)
    return {"properties": custom_properties(obj), "mesh_properties": custom_properties(mesh),
            "attributes": attributes, "faces": faces}


def digest(data):
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode("utf-8")).hexdigest()


def identity_matrix(matrix):
    return all(abs(matrix[i][j] - (1.0 if i == j else 0.0)) < 1e-8
               for i in range(4) for j in range(4))


def create_mesh(name, geometry, collection):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(geometry["vertices"], geometry["edges"], geometry["faces"])
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    collection.objects.link(obj)
    return obj


def coord(point):
    return tuple(round(float(v), 6) for v in point)


def assign_ids(obj, converted):
    source = converted["geometry"]
    ids = converted["ids"]
    src_coords = [coord(v) for v in source["vertices"]]
    dst_coords = [coord(v.co) for v in obj.data.vertices]
    keysets = {
        "vertex": (src_coords, dst_coords),
        "edge": ([tuple(sorted((src_coords[e[0]], src_coords[e[1]]))) for e in source["edges"]],
                 [tuple(sorted((dst_coords[e.vertices[0]], dst_coords[e.vertices[1]]))) for e in obj.data.edges]),
        "face": ([tuple(sorted(src_coords[i] for i in face)) for face in source["faces"]],
                 [tuple(sorted(dst_coords[i] for i in face.vertices)) for face in obj.data.polygons]),
    }
    for kind, (old_keys, new_keys) in keysets.items():
        lookup = {}
        for key, number in zip(old_keys, ids[kind]):
            lookup.setdefault(key, set()).add(number)
        attr = obj.data.attributes.new(name="tpy_" + kind + "_id", type="INT",
                                       domain={"vertex": "POINT", "edge": "EDGE", "face": "FACE"}[kind])
        for slot, key in zip(attr.data, new_keys):
            candidates = lookup.get(key, set())
            slot.value = next(iter(candidates)) if len(candidates) == 1 else 0


def face_rgb(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value):
        return None
    if all(0 <= v <= 1 for v in value):
        return tuple(float(v) for v in value)
    if all(0 <= v <= 255 for v in value):
        return tuple(float(v) / 255 for v in value)
    return None


def face_material(name, rgb):
    material = bpy.data.materials.new(name)
    material.diffuse_color = (*rgb, 1.0)
    material.use_nodes = True
    material.node_tree.nodes.get("Principled BSDF").inputs["Base Color"].default_value = (*rgb, 1.0)
    return material


def apply_face_colors(obj, snapshot, edits=None):
    mapping = snapshot["mapping"].get("face", {})
    root = snapshot["root"]
    ids = obj.data.attributes.get("tpy_face_id")
    if ids is None:
        return
    edits = edits or {}
    colors = []
    for slot in ids.data:
        identifier = f"{root}/face/{slot.value - 1}"
        record = mapping.get(identifier) if slot.value > 0 else None
        dictionary = edits.get(identifier, record.get("dictionary", {})) if record else {}
        colors.append(face_rgb(dictionary.get("color")))
    obj.data.materials.clear()
    if not any(color is not None for color in colors):
        return
    obj.data.materials.append(face_material("TPY Default", (0.8, 0.8, 0.8)))
    slots = {}
    for polygon, color in zip(obj.data.polygons, colors):
        if color is None:
            polygon.material_index = 0
            continue
        if color not in slots:
            slots[color] = len(obj.data.materials)
            obj.data.materials.append(face_material("TPY Face Color", color))
        polygon.material_index = slots[color]
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type == "VIEW_3D":
                for space in area.spaces:
                    if space.type == "VIEW_3D" and space.shading.type == "SOLID":
                        space.shading.color_type = "MATERIAL"


def snapshot_data():
    root = bpy.data.objects.get(bpy.context.scene.tpy_root)
    if root is None or "tpy_preservation" not in root:
        raise ValueError("TPY preservation record is missing from this .blend")
    return json.loads(zlib.decompress(base64.b85decode(root["tpy_preservation"])))


class TPY_OT_open(Operator, ImportHelper):
    bl_idname = "tpy.open"
    bl_label = "Import TPY as mesh"
    filename_ext = ".tpy"
    filter_glob: StringProperty(default="*.tpy", options={"HIDDEN"})

    def execute(self, context):
        try:
            with tempfile.TemporaryDirectory() as tmp:
                converted_file = Path(tmp) / "converted.json"
                bridge(context.scene, "convert", self.filepath, converted_file)
                data = json.loads(converted_file.read_text(encoding="utf-8"))
            scene = context.scene
            old_root = bpy.data.objects.get(scene.tpy_root)
            if old_root and old_root.mode == "EDIT":
                bpy.ops.object.mode_set(mode="OBJECT")
            old = bpy.data.collections.get("TPY Model")
            if old:
                for obj in list(old.all_objects):
                    bpy.data.objects.remove(obj, do_unlink=True)
                bpy.data.collections.remove(old)
            collection = bpy.data.collections.new("TPY Model")
            scene.collection.children.link(collection)
            root = create_mesh("TPY Geometry", data["geometry"], collection)
            root["tpy_role"] = "root"
            assign_ids(root, data)
            put_dictionary_properties(root, data["snapshot"].get("root_dictionary", {}))
            put_element_dictionaries(root.data, data["snapshot"].get("mapping", {}), data["snapshot"]["root"])
            apply_face_colors(root, data["snapshot"])
            root["tpy_fingerprint"] = digest(local_geometry(root))
            for child in data["children"]:
                obj = create_mesh(child["type"] + " " + child["id"], child["geometry"], collection)
                obj["tpy_role"] = "child"
                obj["tpy_id"] = child["id"]
                put_dictionary_properties(obj, child["dictionary"])
                obj["tpy_fingerprint"] = digest(local_geometry(obj))
                obj.parent = root
            for index, graph in enumerate(data.get("graphs", [])):
                obj = create_mesh(f"TPY Graph {index + 1}", graph["geometry"], collection)
                obj["tpy_role"] = "graph"
                obj["tpy_graph_path"] = json.dumps(graph["path"], separators=(",", ":"))
                graph_record = next((g for g in data["snapshot"].get("graphs", []) if g["path"] == graph["path"]), None)
                if graph_record:
                    put_dictionary_properties(obj, graph_record.get("dictionary", {}))
                    for kind in ("vertex", "edge"):
                        obj.data["TPY " + kind.title() + " Dictionaries"] = json.dumps(
                            {str(i): d for i, d in enumerate(graph_record.get(kind + "_dictionaries", [])) if d},
                            ensure_ascii=False)
                obj["tpy_fingerprint"] = digest(local_geometry(obj))
                obj.parent = root
                obj.display_type = "WIRE"
                obj.show_in_front = True
                for kind, domain, elements in (("vertex", "POINT", obj.data.vertices),
                                               ("edge", "EDGE", obj.data.edges)):
                    attribute = obj.data.attributes.new(name="tpy_graph_" + kind + "_id", type="INT", domain=domain)
                    for number, slot in enumerate(attribute.data, 1):
                        slot.value = number
            root["tpy_preservation"] = base64.b85encode(zlib.compress(
                json.dumps(data["snapshot"], separators=(",", ":")).encode("utf-8"))).decode("ascii")
            scene.tpy_source = self.filepath
            scene.tpy_root = root.name
            scene.tpy_report = ""
            bpy.ops.object.select_all(action="DESELECT")
            root.select_set(True)
            context.view_layer.objects.active = root
            self.report({"INFO"}, f"Imported mesh, {len(data.get('graphs', []))} graphs and {len(data['children'])} child objects")
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc)[:300])
            return {"CANCELLED"}


class TPY_OT_export(Operator, ExportHelper):
    bl_idname = "tpy.export"
    bl_label = "Export TPY"
    bl_description = "Export selected Blender meshes, preserving TPY records when the imported model is selected"
    filename_ext = ".tpy"
    filter_glob: StringProperty(default="*.tpy", options={"HIDDEN"})

    def invoke(self, context, event):
        selected = [obj for obj in context.selected_objects if obj.type == "MESH"]
        imported = [obj for obj in selected if obj.get("tpy_role") in {"root", "child", "graph"}]
        if imported and context.scene.tpy_source:
            source = Path(context.scene.tpy_source)
            self.filepath = str(source.with_name(source.stem + "_edited.tpy"))
        else:
            self.filepath = str(Path(bpy.path.abspath("//")) / "selected_meshes.tpy")
        return super().invoke(context, event)

    def execute(self, context):
        try:
            scene = context.scene
            selected = [obj for obj in context.selected_objects if obj.type == "MESH"]
            if not selected:
                raise ValueError("Select at least one mesh object")
            imported = [obj for obj in selected if obj.get("tpy_role") in {"root", "child", "graph"}]
            if not imported:
                depsgraph = context.evaluated_depsgraph_get()
                objects = [{"name": obj.name, "geometry": evaluated_world_geometry(obj, depsgraph),
                            "source_geometry": world_geometry(obj), "metadata": mesh_metadata(obj)}
                           for obj in selected]
                with tempfile.TemporaryDirectory() as tmp:
                    request = Path(tmp) / "selected.json"
                    request.write_text(json.dumps({"objects": objects}), encoding="utf-8")
                    report = bridge(scene, "export_selection", request, self.filepath)
                scene.tpy_report = report
                self.report({"INFO"}, f"Exported {len(selected)} mesh object(s): {self.filepath}")
                return {"FINISHED"}
            if len(imported) != len(selected) or len({obj if obj.get("tpy_role") == "root" else obj.parent for obj in imported}) != 1:
                raise ValueError("Select one imported TPY model or only ordinary Blender meshes")
            root = next((obj if obj.get("tpy_role") == "root" else obj.parent for obj in imported), None)
            if root is None or "tpy_preservation" not in root:
                raise ValueError("Imported TPY preservation record is missing")
            if scene.tpy_root != root.name:
                scene.tpy_root = root.name
            if Path(self.filepath).resolve() == Path(scene.tpy_source).resolve():
                raise ValueError("Choose another filename to preserve the original")
            snapshot = snapshot_data()
            edits = {}
            root_dictionary = dictionary_properties(root)
            if root_dictionary != snapshot.get("root_dictionary", {}):
                edits[snapshot["root"]] = root_dictionary
            edits.update(read_element_dictionaries(root.data, snapshot["root"], snapshot.get("mapping", {})))
            children = []
            for obj in bpy.data.objects:
                if obj.get("tpy_role") != "child" or obj.parent != root:
                    continue
                changed = digest(local_geometry(obj)) != obj.get("tpy_fingerprint") or not identity_matrix(obj.matrix_basis)
                dictionary = dictionary_properties(obj)
                if dictionary != snapshot.get("child_dictionaries", {}).get(obj["tpy_id"], {}):
                    edits[obj["tpy_id"]] = dictionary
                children.append({"id": obj["tpy_id"], "changed": changed,
                                 "geometry": world_geometry(obj) if changed else None})
            graphs = []
            for obj in bpy.data.objects:
                if obj.get("tpy_role") != "graph" or obj.parent != root:
                    continue
                path = json.loads(obj["tpy_graph_path"])
                graph_record = next((g for g in snapshot.get("graphs", []) if g["path"] == path), None)
                key = "graph:" + json.dumps(path, separators=(",", ":"))
                if graph_record:
                    dictionary = dictionary_properties(obj)
                    if dictionary != graph_record.get("dictionary", {}):
                        edits[key] = dictionary
                    for kind in ("vertex", "edge"):
                        label = "TPY " + kind.title() + " Dictionaries"
                        values = json.loads(obj.data.get(label, "{}"))
                        if not isinstance(values, dict) or any(not isinstance(d, dict) for d in values.values()):
                            raise ValueError(f"{label} must map indices to dictionaries")
                        originals = graph_record.get(kind + "_dictionaries", [])
                        for index in set(values) | {str(i) for i in range(len(originals))}:
                            old = originals[int(index)] if index.isdigit() and int(index) < len(originals) else {}
                            if values.get(index, {}) != old:
                                edits[f"{key}/{kind}/{index}"] = values.get(index, {})
                graphs.append({"path": path,
                               "changed": digest(local_geometry(obj)) != obj.get("tpy_fingerprint") or not identity_matrix(obj.matrix_basis),
                               "geometry": world_geometry(obj),
                               "vertex_ids": [v.value for v in obj.data.attributes["tpy_graph_vertex_id"].data],
                               "edge_ids": [v.value for v in obj.data.attributes["tpy_graph_edge_id"].data]})
            mesh = local_geometry(root)
            changed = digest(mesh) != root.get("tpy_fingerprint")
            geometry = world_geometry(root)
            ids = {kind: [v.value for v in root.data.attributes["tpy_" + kind + "_id"].data]
                   for kind in ("face", "edge", "vertex")}
            payload = {"snapshot": snapshot, "geometry": geometry, "local_geometry": mesh, "ids": ids,
                       "geometry_changed": changed, "matrix_changed": not identity_matrix(root.matrix_world),
                       "matrix": [list(row) for row in root.matrix_world], "children": children,
                       "graphs": graphs,
                        "dictionaries": edits}
            with tempfile.TemporaryDirectory() as tmp:
                request = Path(tmp) / "request.json"
                request.write_text(json.dumps(payload), encoding="utf-8")
                report = bridge(scene, "export_converted", request, self.filepath)
            scene.tpy_report = report
            self.report({"INFO"}, f"Exported with preservation report: {report}")
            return {"FINISHED"}
        except Exception as exc:
            self.report({"ERROR"}, str(exc)[:300])
            return {"CANCELLED"}


def menu_export(self, context):
    self.layout.operator(TPY_OT_export.bl_idname, text="TPY (.tpy)")


class TPY_PT_panel(Panel):
    bl_label = "TPY Converter"
    bl_idname = "TPY_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "TPY"

    def draw(self, context):
        scene = context.scene
        layout = self.layout
        prefs = addon_preferences(context)
        if not prefs.python_executable:
            layout.label(text="Set TopologicPy Python in Add-on Preferences", icon="ERROR")
        else:
            layout.label(text=prefs.dependency_status, icon="INFO")
        layout.operator("tpy.check_dependency", icon="FILE_REFRESH")
        layout.operator("tpy.open", icon="IMPORT")
        layout.operator("tpy.export", icon="EXPORT")
        if not scene.tpy_root:
            return
        if scene.tpy_report:
            layout.label(text=Path(scene.tpy_report).name, icon="TEXT")


CLASSES = (TPYPreferences, TPY_OT_check_dependency, TPY_OT_install_dependency,
            TPY_OT_open, TPY_OT_export,
            TPY_PT_panel)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_export.append(menu_export)
    bpy.types.Scene.tpy_source = StringProperty()
    bpy.types.Scene.tpy_root = StringProperty()
    bpy.types.Scene.tpy_report = StringProperty()


def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(menu_export)
    for name in ("tpy_source", "tpy_root", "tpy_report"):
        delattr(bpy.types.Scene, name)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
