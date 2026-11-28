"""Run TPY operations in the TopologicPy Python environment, outside Blender."""
import argparse
import json
import os
import sys
import tempfile
import zipfile
import hashlib
import base64
from copy import deepcopy
from collections import Counter
from pathlib import Path


def coord(point):
    return tuple(round(float(x), 6) for x in point)


def geometry_keys(geometry):
    vertices = [coord(v) for v in geometry.get("vertices", [])]
    return {
        "vertex": vertices,
        "edge": [tuple(sorted((vertices[e[0]], vertices[e[1]]))) for e in geometry.get("edges", [])],
        "face": [tuple(sorted(vertices[i] for i in f)) for f in geometry.get("faces", [])],
    }


def unique_index(keys):
    result = {}
    duplicates = set()
    for index, key in enumerate(keys, 1):
        if key in result:
            duplicates.add(key)
        else:
            result[key] = index
    for key in duplicates:
        result.pop(key, None)
    return result


def triangle_contains_points(triangle, points, tolerance=1e-5):
    """Only accept a child wholly within one unchanged planar triangle."""
    if len(triangle) != 3 or not points:
        return False
    a, b, c = triangle
    u = [b[i] - a[i] for i in range(3)]
    v = [c[i] - a[i] for i in range(3)]
    uu = sum(x*x for x in u)
    uv = sum(u[i]*v[i] for i in range(3))
    vv = sum(x*x for x in v)
    den = uu*vv - uv*uv
    if abs(den) < 1e-16:
        return False
    for p in points:
        w = [p[i] - a[i] for i in range(3)]
        wu = sum(w[i]*u[i] for i in range(3))
        wv = sum(w[i]*v[i] for i in range(3))
        s = (wu*vv - wv*uv) / den
        t = (wv*uu - wu*uv) / den
        closest = [a[i] + s*u[i] + t*v[i] for i in range(3)]
        if max(abs(p[i] - closest[i]) for i in range(3)) > tolerance:
            return False
        if s < -tolerance or t < -tolerance or s+t > 1+tolerance:
            return False
    return True


def collection_members(value, path=()):
    """Visit TPY collection members without confusing graph dictionaries with containers."""
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from collection_members(item, path + (index,))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from collection_members(item, path + (key,))
    else:
        yield path, value


def replace_member(value, path, replacement):
    if not path:
        return replacement
    head, *tail = path
    if isinstance(value, dict):
        copied = dict(value)
        copied[head] = replace_member(copied[head], tail, replacement)
        return copied
    copied = list(value)
    copied[head] = replace_member(copied[head], tail, replacement)
    return tuple(copied) if isinstance(value, tuple) else copied


def graph_geometry(graph):
    from topologicpy.TGraph import TGraph
    vertices = TGraph.Vertices(graph) or []
    edges = TGraph.Edges(graph) or []
    geometry = {"vertices": [], "edges": [], "faces": []}
    for vertex in vertices:
        dictionary = vertex.get("dictionary", {})
        geometry["vertices"].append([float(dictionary.get(axis, 0.0)) for axis in ("x", "y", "z")])
    for edge in edges:
        src, dst = edge.get("src"), edge.get("dst")
        if isinstance(src, int) and isinstance(dst, int) and 0 <= src < len(vertices) and 0 <= dst < len(vertices):
            geometry["edges"].append([src, dst])
    return geometry, vertices, edges


def mesh_components(geometry):
    """Partition a Blender mesh by connected vertices, including loose edges/points."""
    vertices = geometry["vertices"]
    parent = list(range(len(vertices)))

    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def join(indices):
        if indices:
            first = root(indices[0])
            for index in indices[1:]:
                parent[root(index)] = first

    for edge in geometry["edges"]:
        join(edge)
    for face in geometry["faces"]:
        join(face)
    groups = {}
    for index in range(len(vertices)):
        groups.setdefault(root(index), []).append(index)
    result = []
    for indices in groups.values():
        old_to_new = {old: new for new, old in enumerate(indices)}
        result.append({"vertices": [vertices[i] for i in indices],
                       "edges": [[old_to_new[i] for i in edge] for edge in geometry["edges"] if all(i in old_to_new for i in edge)],
                       "faces": [[old_to_new[i] for i in face] for face in geometry["faces"] if all(i in old_to_new for i in face)]})
    return result


def closed_manifold_faces(component):
    """Require every surface edge to have two faces and one face fan at each vertex."""
    from collections import defaultdict
    faces = component["faces"]
    if not faces:
        return False
    edge_faces = defaultdict(list)
    vertex_faces = defaultdict(set)
    for face_index, face in enumerate(faces):
        if len(set(face)) < 3:
            return False
        for vertex in face:
            vertex_faces[vertex].add(face_index)
        for i, a in enumerate(face):
            b = face[(i + 1) % len(face)]
            if a == b:
                return False
            edge_faces[tuple(sorted((a, b)))].append(face_index)
    if any(len(owners) != 2 or owners[0] == owners[1] for owners in edge_faces.values()):
        return False
    if len(vertex_faces) != len(component["vertices"]):
        return False
    if any(tuple(sorted(edge)) not in edge_faces for edge in component["edges"]):
        return False
    neighboring = defaultdict(set)
    for (a, b), owners in edge_faces.items():
        for vertex in (a, b):
            neighboring[(vertex, owners[0])].add(owners[1])
            neighboring[(vertex, owners[1])].add(owners[0])
    for vertex, incident in vertex_faces.items():
        seen = set()
        stack = [next(iter(incident))]
        while stack:
            face = stack.pop()
            if face not in seen:
                seen.add(face)
                stack.extend(neighboring[(vertex, face)] - seen)
        if seen != incident:
            return False
    return True


def topology_from_component(component, report):
    from topologicpy.Topology import Topology
    if not component["faces"]:
        kind = "Wire" if component["edges"] else "Vertex"
        result = Topology.ByGeometry(**component, topologyType=kind)
        if result is None:
            raise ValueError(f"Could not build {kind} from edited mesh component")
        return result
    if closed_manifold_faces(component):
        cell = Topology.ByGeometry(**component, topologyType="Cell")
        if cell is not None:
            from topologicpy.Cell import Cell
            from OCC.Core.BRepCheck import BRepCheck_Analyzer
            shape = Topology.OCCTShape(cell, silent=True)
            if (shape is not None and BRepCheck_Analyzer(shape).IsValid()
                    and len(Topology.SubTopologies(cell, subTopologyType="Shell", silent=True) or []) == 1
                    and abs(Cell.Volume(cell, silent=True) or 0) > 1e-9):
                return cell
        report["warnings"].append("A closed component failed solid validation; exported as Shell")
    else:
        report["warnings"].append("An open or nonmanifold component was exported as Shell")
    shell = Topology.ByGeometry(**component, topologyType="Shell")
    if shell is None:
        raise ValueError("Edited surface cannot form a Shell; export cancelled")
    if Topology.TypeAsString(shell) == "Face":
        from topologicpy.Shell import Shell
        shell = Shell.ByFaces([shell], silent=True)
    if shell is None or Topology.TypeAsString(shell) != "Shell":
        raise ValueError("Edited surface cannot form a Shell; export cancelled")
    return shell


def topology_from_edited_mesh(geometry, requested_type, report):
    from topologicpy.Topology import Topology
    from topologicpy.Cluster import Cluster
    components = mesh_components(geometry)
    if not components:
        raise ValueError("The edited mesh is empty")
    if len(components) == 1 and requested_type == "CellComplex":
        complex_result = Topology.ByGeometry(**components[0], topologyType="CellComplex")
        if complex_result is not None:
            return complex_result
    members = [topology_from_component(component, report) for component in components]
    if len(members) == 1:
        return members[0]
    result = Cluster.ByTopologies(*members, silent=True)
    if result is None:
        raise ValueError("Could not build a Cluster from disconnected components")
    report["changed"].append(f"Separated mesh into a Cluster of {len(members)} components")
    report["component_types"] = [Topology.TypeAsString(member) for member in members]
    return result


def source_mesh_dictionaries(entry, report):
    """Index Blender metadata by world-space geometry for TPY subtopologies."""
    source = entry.get("source_geometry", entry["geometry"])
    metadata = entry.get("metadata", {})
    keys = geometry_keys(source)
    result = {"vertex": {}, "edge": {}, "face": {}}
    for kind, domain in (("vertex", "POINT"), ("edge", "EDGE"), ("face", "FACE")):
        for index, key in enumerate(keys[kind]):
            dictionary = {}
            if kind == "face" and index < len(metadata.get("faces", [])):
                dictionary.update(metadata["faces"][index])
            for name, attr in metadata.get("attributes", {}).items():
                if attr.get("domain") == domain and index < len(attr.get("values", [])):
                    value = attr["values"][index]
                    if value is not None:
                        dictionary[name] = value
            if dictionary:
                result[kind].setdefault(key, []).append(dictionary)
    return result


def apply_source_metadata(member, entry, lookup, report):
    from topologicpy.Topology import Topology
    from topologicpy.Dictionary import Dictionary
    metadata = entry.get("metadata", {})
    object_dictionary = {"name": entry["name"]}
    object_dictionary.update(metadata.get("properties", {}))
    object_dictionary.update({"mesh_" + key: value for key, value in metadata.get("mesh_properties", {}).items()})
    Topology.SetDictionary(member, Dictionary.ByPythonDictionary(object_dictionary), silent=True)
    applied = Counter()
    for kind in ("Face", "Edge", "Vertex"):
        for item in Topology.SubTopologies(member, subTopologyType=kind, silent=True) or []:
            geometry = Topology.Geometry(item, triangulate=False)
            item_keys = geometry_keys(geometry)[kind.lower()]
            if len(item_keys) != 1:
                continue
            matches = lookup[kind.lower()].get(item_keys[0], [])
            if len(matches) != 1 and kind == "Face":
                # A TopologicPy face may be a triangle inside one Blender polygon.
                corners = set(item_keys[0])
                matches = [values[0] for key, values in lookup["face"].items()
                           if len(values) == 1 and corners.issubset(set(key))]
            if len(matches) == 1 and matches[0]:
                Topology.SetDictionary(item, Dictionary.ByPythonDictionary(matches[0]), silent=True)
                applied[kind.lower()] += 1
    if applied:
        report.setdefault("metadata", {}).setdefault(entry["name"], {}).update(applied)


def export_selection(payload, output):
    """Convert Blender-selected meshes without requiring an imported TPY archive."""
    from topologicpy.Topology import Topology
    from topologicpy.Cluster import Cluster
    report = {"export": str(output), "objects": [], "component_types": [], "warnings": []}
    members = []
    for entry in payload["objects"]:
        name = entry["name"]
        geometry = entry["geometry"]
        if not geometry.get("vertices"):
            report["warnings"].append(f"Skipped empty mesh: {name}")
            continue
        components = mesh_components(geometry)
        lookup = source_mesh_dictionaries(entry, report)
        types = []
        for component in components:
            member = topology_from_component(component, report)
            apply_source_metadata(member, entry, lookup, report)
            members.append(member)
            kind = Topology.TypeAsString(member)
            types.append(kind)
            report["component_types"].append(kind)
        report["objects"].append({"name": name, "components": len(components), "types": types})
    if not members:
        raise ValueError("Selected meshes contain no exportable geometry")
    result = members[0] if len(members) == 1 else Cluster.ByTopologies(*members, silent=True)
    if result is None:
        raise ValueError("Could not group selected mesh components into a Cluster")
    if not Topology.ExportToTPY(result, output, overwrite=True, silent=True):
        raise ValueError("TopologicPy could not export the selected meshes")
    report["root_type"] = Topology.TypeAsString(result)
    report_path = str(Path(output).with_suffix(".report.json"))
    Path(report_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report_path


def save_collection_with_fallback(value, output, report):
    """Work around TPY's Cluster + TGraph subshape-path serialization failure."""
    from topologicpy.Topology import Topology
    from topologicpy.TGraph import TGraph
    if Topology.ExportToTPY(value, output, overwrite=True, silent=True):
        return
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not Topology.IsInstance(value[0], "Topology") or not isinstance(value[1], TGraph)):
        raise ValueError("Could not export edited TPY collection")
    with tempfile.TemporaryDirectory() as tmp:
        native_path = Path(tmp) / "native.tpy"
        graph_path = Path(tmp) / "graph.tpy"
        if not Topology.ExportToTPY(value[0], native_path, overwrite=True, silent=True):
            raise ValueError("Could not export the edited topology")
        if not Topology.ExportToTPY(value[1], graph_path, overwrite=True, silent=True):
            raise ValueError("Could not export the edited graph")
        manifest = read_archive(native_path)
        graph_manifest = read_archive(graph_path)
        if (len(graph_manifest["objects"]) != 1 or graph_manifest["objects"][0]["type"] != "TGraph"):
            raise ValueError("Graph has additional native references; safe archive merge is unavailable")
        next_number = max(int(o["id"].split("_")[-1]) for o in manifest["objects"]) + 1
        graph_id = f"obj_{next_number:06d}"
        collection_id = f"obj_{next_number + 1:06d}"
        graph_record = deepcopy(graph_manifest["objects"][0])
        graph_record["id"] = graph_id
        native_id = manifest["rootObject"]
        manifest["objects"].extend((graph_record, {
            "id": collection_id, "type": "Collection",
            "value": [{"__tpy_type__": "reference", "object": native_id},
                      {"__tpy_type__": "reference", "object": graph_id}],
        }))
        manifest["rootObject"] = collection_id
        write_archive(native_path, output, manifest)
    loaded = Topology.Load(output)
    if (not isinstance(loaded, (list, tuple)) or len(loaded) != 2
            or Topology.TypeAsString(loaded[0]) != Topology.TypeAsString(value[0])
            or not isinstance(loaded[1], TGraph)):
        raise ValueError("The combined Cluster and graph archive did not load correctly")
    report["warnings"].append("Used TPY archive merge for Cluster and graph")


def convert_collection(source, output, value, manifest):
    from topologicpy.Topology import Topology
    from topologicpy.TGraph import TGraph
    members = list(collection_members(value))
    native = [(path, item) for path, item in members if Topology.IsInstance(item, "Topology")]
    graphs = [(path, item) for path, item in members if isinstance(item, TGraph)]
    if len(native) > 1:
        raise ValueError("This TPY contains multiple native topologies; import each as a separate TPY for editing")
    if not native and not graphs:
        raise ValueError("This TPY collection contains no geometry or graph")
    archive_bytes = Path(source).read_bytes()
    geometry = {"vertices": [], "edges": [], "faces": []}
    assignments = {kind: [] for kind in ("vertex", "edge", "face")}
    mapping = {kind: {} for kind in ("cell", "face", "edge", "vertex")}
    root_id = None
    root_type = None
    root_dictionary = {}
    native_path = None
    if native:
        native_path, topology = native[0]
        geometry = Topology.Geometry(topology, triangulate=True) or geometry
        geometry = {k: geometry.get(k, []) for k in ("vertices", "edges", "faces")}
        keys = geometry_keys(geometry)
        lookup = {kind: unique_index(values) for kind, values in keys.items()}
        assignments = {kind: [0] * len(keys[kind]) for kind in keys}
        native_record = next((record for record in manifest["objects"] if record.get("geometry")), None)
        if native_record is None:
            raise ValueError("Could not locate the native topology in the TPY manifest")
        root_id = native_record["id"]
        root_type = native_record["type"]
        root_dictionary = decode(native_record.get("dictionary", {}))
        records = subrecords({"objects": [native_record]})
        for kind in ("Cell", "Face", "Edge", "Vertex"):
            for index, item in enumerate(Topology.SubTopologies(topology, subTopologyType=kind, silent=True) or []):
                item_keys = geometry_keys(Topology.Geometry(item, triangulate=True))
                identifier = f"{root_id}/{kind.lower()}/{index}"
                record = records.get((root_id, kind.lower(), index), {})
                mapping[kind.lower()][identifier] = {
                    "keys": [list(key) for key in item_keys["face" if kind == "Cell" else kind.lower()]],
                    "dictionary": decode(record.get("dictionary", {}))}
                if kind.lower() in assignments:
                    target = kind.lower()
                    for key in item_keys[target]:
                        number = lookup[target].get(key)
                        if number:
                            assignments[target][number - 1] = index + 1
    graph_data = []
    for path, graph in graphs:
        g, vertices, edges = graph_geometry(graph)
        graph_data.append({"path": list(path), "geometry": g, "dictionary": TGraph.Dictionary(graph),
                           "vertex_dictionaries": [v.get("dictionary", {}) for v in vertices],
                           "edge_dictionaries": [e.get("dictionary", {}) for e in edges]})
    snapshot = {"source_name": Path(source).name, "source_sha256": hashlib.sha256(archive_bytes).hexdigest(),
                "archive": base64.b85encode(archive_bytes).decode("ascii"), "collection": True,
                "native_path": list(native_path) if native_path is not None else None,
                "root": root_id or manifest["rootObject"], "root_type": root_type,
                "root_dictionary": root_dictionary, "mapping": mapping, "graphs": graph_data}
    Path(output).write_text(json.dumps({"geometry": geometry, "ids": assignments, "children": [],
                                        "graphs": graph_data, "snapshot": snapshot}, separators=(",", ":")), encoding="utf-8")


def convert(source, output):
    """Convert once. Numeric IDs on Blender mesh resolve against this snapshot."""
    from topologicpy.Topology import Topology
    manifest = read_archive(source)
    topology = Topology.Load(source)
    if topology is None:
        raise ValueError("TopologicPy could not load the TPY archive")
    from topologicpy.TGraph import TGraph
    if isinstance(topology, (list, tuple, dict, TGraph)):
        return convert_collection(source, output, topology, manifest)
    geometry = Topology.Geometry(topology, triangulate=True)
    geometry = {k: geometry.get(k, []) for k in ("vertices", "edges", "faces")}
    keys = geometry_keys(geometry)
    lookup = {kind: unique_index(values) for kind, values in keys.items()}
    root = manifest["rootObject"]
    records = subrecords(manifest)
    mapping = {kind: {} for kind in ("cell", "face", "edge", "vertex")}
    assignments = {kind: [0] * len(keys[kind]) for kind in keys}
    for kind in ("Cell", "Face", "Edge", "Vertex"):
        for index, item in enumerate(Topology.SubTopologies(topology, subTopologyType=kind, silent=True) or []):
            g = Topology.Geometry(item, triangulate=True)
            item_keys = geometry_keys(g)
            record = records.get((root, kind.lower(), index), {})
            identifier = f"{root}/{kind.lower()}/{index}"
            mapping[kind.lower()][identifier] = {
                "keys": [list(key) for key in item_keys[kind.lower() if kind != "Cell" else "face"]],
                "dictionary": decode(record.get("dictionary", {})),
            }
            if kind.lower() in assignments:
                target = kind.lower()
                for key in item_keys[target]:
                    number = lookup[target].get(key)
                    if number:
                        assignments[target][number - 1] = index + 1
    # The original archive is embedded in the .blend so moving it does not break export.
    archive_bytes = Path(source).read_bytes()
    snapshot = {"source_name": Path(source).name, "source_sha256": hashlib.sha256(archive_bytes).hexdigest(),
                "archive": base64.b85encode(archive_bytes).decode("ascii"),
                "root": root, "root_type": Topology.TypeAsString(topology),
                "geometry": geometry, "mapping": mapping,
                "root_dictionary": decode(next(o for o in manifest["objects"] if o["id"] == root).get("dictionary", {})),
                "child_dictionaries": {o["id"]: decode(o.get("dictionary", {})) for o in manifest["objects"] if o["id"] != root}}
    children = []
    with zipfile.ZipFile(source) as archive:
        for obj in manifest["objects"]:
            if obj["id"] == root:
                continue
            child = Topology.ByBREPString(archive.read(obj["geometry"]["path"]).decode("utf-8"), silent=True)
            if child is None:
                continue
            g = Topology.Geometry(child, triangulate=True)
            children.append({"id": obj["id"], "type": obj["type"], "dictionary": decode(obj.get("dictionary", {})),
                             "geometry": {k: g.get(k, []) for k in ("vertices", "edges", "faces")}})
    Path(output).write_text(json.dumps({"geometry": geometry, "ids": assignments,
                                        "children": children, "snapshot": snapshot}, separators=(",", ":")), encoding="utf-8")


def restored_dictionary_records(result, source_mapping, payload, report):
    """Restore faces by Blender provenance IDs and other entities by exact geometry."""
    from topologicpy.Topology import Topology
    from topologicpy.Dictionary import Dictionary
    keys = geometry_keys(payload["geometry"])
    ids = payload.get("ids", {})
    face_key_ids = {}
    for key, number in zip(keys["face"], ids.get("face", [])):
        face_key_ids.setdefault(key, set()).add(number)
    retained = {}
    for kind in ("face", "edge", "vertex"):
        values = ids.get(kind, [])
        retained[kind] = {}
        for i, key in enumerate(keys[kind]):
            if i < len(values) and values[i] > 0:
                retained[kind].setdefault(values[i], []).append(key)
    applied = {}
    edits = payload.get("dictionaries", {})
    for kind in ("Cell", "Face", "Edge", "Vertex"):
        original = source_mapping.get(kind.lower(), {})
        source_by_key = {}
        for identifier, info in original.items():
            item_keys = tuple(sorted(tuple(tuple(v) if isinstance(v, list) else v for v in k) for k in info["keys"]))
            if item_keys:
                source_by_key.setdefault(item_keys, []).append((identifier, info))
        used = set()
        matches = {}
        split = set()
        identified_faces = {}
        for index, item in enumerate(Topology.SubTopologies(result, subTopologyType=kind, silent=True) or []):
            g = Topology.Geometry(item, triangulate=True)
            item_kind = kind.lower() if kind != "Cell" else "face"
            item_keys = tuple(sorted(geometry_keys(g)[item_kind]))
            if kind == "Face" and item_keys:
                provenance = [face_key_ids.get(key, set()) for key in item_keys]
                if all(len(values) == 1 and next(iter(values)) > 0 for values in provenance):
                    numbers = {next(iter(values)) for values in provenance}
                    if len(numbers) == 1:
                        identifier = f"{payload['snapshot']['root']}/face/{numbers.pop() - 1}"
                        info = original.get(identifier)
                        if info is not None:
                            dictionary = edits.get(identifier, info["dictionary"])
                            if dictionary:
                                Topology.SetDictionary(item, Dictionary.ByPythonDictionary(dictionary), silent=True)
                            used.add(identifier)
                            identified_faces.setdefault(identifier, []).append(index)
                            report["faces_by_blender_id"] = report.get("faces_by_blender_id", 0) + 1
                            continue
            candidates = source_by_key.get(item_keys, [])
            if len(candidates) != 1 or candidates[0][0] in used:
                # A source face can become several Blender triangles. Transfer its
                # dictionary only when an identified triangle survived exactly.
                if kind != "Face" or len(item_keys) != 1:
                    continue
                triangle = item_keys[0]
                face_ids = {number for number, fragments in retained["face"].items() if triangle in fragments}
                if len(face_ids) != 1:
                    continue
                source_id = f"{payload['snapshot']['root']}/face/{next(iter(face_ids)) - 1}"
                info = original.get(source_id)
                if info is None or triangle not in [tuple(tuple(p) for p in k) for k in info["keys"]]:
                    continue
                dictionary = edits.get(source_id, info["dictionary"])
                if dictionary:
                    Topology.SetDictionary(item, Dictionary.ByPythonDictionary(dictionary), silent=True)
                split.add(source_id)
                continue
            identifier, info = candidates[0]
            # A surviving ID guards against matching an unrelated replacement at the same location.
            if kind.lower() in retained and not all(k in retained[kind.lower()].get(int(identifier.rsplit('/', 1)[1]) + 1, []) for k in item_keys):
                continue
            dictionary = edits.get(identifier, info["dictionary"])
            if dictionary:
                Topology.SetDictionary(item, Dictionary.ByPythonDictionary(dictionary), silent=True)
            used.add(identifier)
            matches[identifier] = index
        if kind == "Face":
            for identifier, indices in identified_faces.items():
                if len(indices) == 1:
                    matches[identifier] = indices[0]
                else:
                    matches.pop(identifier, None)
                    split.add(identifier)
        applied[kind.lower()] = matches
        missing = sorted(set(original) - used - split)
        report["remapped"][kind.lower()] = len(used)
        if split:
            report.setdefault("subdivided", []).extend(sorted(split))
        report["unmapped"].extend({"entity": identifier, "reason": "deleted, modified or ambiguous"} for identifier in missing)
    return applied


def export_collection(payload, output):
    from topologicpy.Topology import Topology
    from topologicpy.TGraph import TGraph
    snapshot = payload["snapshot"]
    archive_bytes = base64.b85decode(snapshot["archive"])
    if hashlib.sha256(archive_bytes).hexdigest() != snapshot["source_sha256"]:
        raise ValueError("The embedded TPY preservation record is damaged")
    report = {"source": snapshot["source_name"], "export": output, "geometry_changed": payload["geometry_changed"],
              "preserved": [], "changed": [], "remapped": {}, "unmapped": [], "warnings": []}
    provided = {tuple(g["path"]): g for g in payload.get("graphs", [])}
    originals = {tuple(g["path"]): g for g in snapshot["graphs"]}
    changed_graphs = any(g.get("changed") for g in provided.values()) or set(provided) != set(originals)
    edits = payload.get("dictionaries", {})
    if not payload["geometry_changed"] and not payload.get("matrix_changed") and not changed_graphs and not edits:
        Path(output).write_bytes(archive_bytes)
        report["preserved"].append("Original TPY archive byte for byte, including graph")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.tpy"
            source.write_bytes(archive_bytes)
            value = Topology.Load(source)
            native_path = snapshot.get("native_path")
            if native_path is not None:
                native = next(item for path, item in collection_members(value) if list(path) == native_path)
                if payload["geometry_changed"]:
                    g = payload.get("local_geometry", payload["geometry"])
                    replacement = topology_from_edited_mesh(g, snapshot["root_type"], report)
                    if Topology.TypeAsString(replacement) != snapshot["root_type"]:
                        report["warnings"].append(f"Topology type changed: {snapshot['root_type']} to {Topology.TypeAsString(replacement)}")
                    restored_dictionary_records(replacement, snapshot["mapping"], payload, report)
                    root_dictionary = edits.get(snapshot["root"], snapshot["root_dictionary"])
                    if root_dictionary:
                        Topology.SetDictionary(replacement, root_dictionary, silent=True)
                    report["changed"].append("Rebuilt native topology from mesh")
                else:
                    replacement = native
                    if snapshot["root"] in edits:
                        Topology.SetDictionary(replacement, edits[snapshot["root"]], silent=True)
                    for key, dictionary in edits.items():
                        if not key.startswith(snapshot["root"] + "/"):
                            continue
                        try:
                            _, kind, number = key.rsplit("/", 2)
                            item = (Topology.SubTopologies(replacement, subTopologyType=kind, silent=True) or [])[int(number)]
                            Topology.SetDictionary(item, dictionary, silent=True)
                        except (ValueError, IndexError):
                            report["unmapped"].append({"entity": key, "reason": "subtopology no longer exists"})
                if payload.get("matrix_changed"):
                    replacement = Topology.Transform(replacement, payload["matrix"])
                    if replacement is None:
                        raise ValueError("Could not transform native topology")
                    report["changed"].append("Transformed native topology")
                value = replace_member(value, native_path, replacement)
            for path, original in originals.items():
                graph_payload = provided.get(path)
                if graph_payload is None:
                    report["changed"].append(f"Deleted graph at {list(path)}")
                    value = replace_member(value, path, None)
                    continue
                key = "graph:" + json.dumps(list(path), separators=(",", ":"))
                graph_edits = any(k == key or k.startswith(key + "/") for k in edits)
                if (not graph_payload.get("changed") and not graph_edits
                        and not payload.get("matrix_changed") and not payload["geometry_changed"]):
                    continue
                vertices = graph_payload["geometry"]["vertices"]
                edges = graph_payload["geometry"]["edges"]
                vertex_ids = graph_payload.get("vertex_ids", [])
                edge_ids = graph_payload.get("edge_ids", [])
                vertex_counts = Counter(vertex_ids)
                edge_counts = Counter(edge_ids)
                vertex_dicts = []
                for index, xyz in enumerate(vertices):
                    number = vertex_ids[index] - 1 if index < len(vertex_ids) and vertex_counts[vertex_ids[index]] == 1 else -1
                    old = original["vertex_dictionaries"][number] if 0 <= number < len(original["vertex_dictionaries"]) else {}
                    d = dict(edits.get(f"{key}/vertex/{number}", old))
                    d.update(zip(("x", "y", "z"), xyz))
                    vertex_dicts.append(d)
                edge_dicts = []
                for index, edge in enumerate(edges):
                    number = edge_ids[index] - 1 if index < len(edge_ids) and edge_counts[edge_ids[index]] == 1 else -1
                    old = original["edge_dictionaries"][number] if 0 <= number < len(original["edge_dictionaries"]) else {}
                    edge_dicts.append(dict(edits.get(f"{key}/edge/{number}", old)))
                graph = TGraph.ByMeshData(vertices, edges, vertexDictionaries=vertex_dicts,
                                          edgeDictionaries=edge_dicts, ontology=False)
                if graph is None:
                    raise ValueError(f"Could not rebuild graph at {list(path)}")
                graph.SetDictionary(edits.get(key, original["dictionary"]))
                value = replace_member(value, path, graph)
                report["changed"].append(f"Rebuilt graph at {list(path)}: {len(vertices)} vertices, {len(edges)} edges")
                report["warnings"].append("Rebuilt graph retains matched dictionaries but may lose original originator and representation references")
            save_collection_with_fallback(value, output, report)
    report_path = str(Path(output).with_suffix(".report.json"))
    Path(report_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report_path


def export_converted(payload, output):
    """Best effort export with explicit evidence for every discarded association."""
    from topologicpy.Topology import Topology
    from topologicpy.io.tpy import _make_locator
    snapshot = payload["snapshot"]
    if snapshot.get("collection"):
        return export_collection(payload, output)
    archive_bytes = base64.b85decode(snapshot["archive"])
    if hashlib.sha256(archive_bytes).hexdigest() != snapshot["source_sha256"]:
        raise ValueError("The embedded TPY preservation record is damaged")
    report = {"source": snapshot["source_name"], "export": output, "geometry_changed": payload["geometry_changed"],
              "remapped": {}, "unmapped": [], "preserved": [], "changed": [], "not_preserved": [], "warnings": []}
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "original.tpy"
        source.write_bytes(archive_bytes)
        original = read_archive(source)
        children = {c["id"]: c for c in payload.get("children", [])}
        original_children = {o["id"]: o for o in original["objects"] if o["id"] != original["rootObject"]}
        if not payload["geometry_changed"]:
            if payload.get("matrix_changed"):
                manifest = transform_archive(source, output, original, payload["matrix"], report)
            else:
                Path(output).write_bytes(archive_bytes)
                manifest = read_archive(output)
                report["preserved"].append("Original root BREP and TPY metadata")
            matched = {"face": {f"{original['rootObject']}/face/{i}": i for i, _ in enumerate(
                Topology.SubTopologies(Topology.Load(output), subTopologyType="Face", silent=True) or [])}}
        else:
            g = payload.get("local_geometry", payload["geometry"])
            result = topology_from_edited_mesh(g, snapshot["root_type"], report)
            if Topology.TypeAsString(result) != snapshot["root_type"]:
                report["warnings"].append(f"Root topology changed from {snapshot['root_type']} to {Topology.TypeAsString(result)}")
            matched = restored_dictionary_records(result, snapshot["mapping"], payload, report)
            root_dictionary = payload.get("dictionaries", {}).get(original["rootObject"], snapshot["root_dictionary"])
            if root_dictionary:
                from topologicpy.Dictionary import Dictionary
                Topology.SetDictionary(result, Dictionary.ByPythonDictionary(root_dictionary), silent=True)
            if payload.get("matrix_changed"):
                result = Topology.Transform(result, payload["matrix"])
                if result is None:
                    raise ValueError("Could not transform the edited root")
            if not Topology.ExportToTPY(result, output, overwrite=True):
                raise ValueError("Could not serialize edited root geometry")
            manifest = read_archive(output)
            report["changed"].append("Rebuilt root topology from edited Blender mesh")
        if not payload["geometry_changed"]:
            for key, value in payload.get("dictionaries", {}).items():
                if key == original["rootObject"] or key.startswith(original["rootObject"] + "/"):
                    patch_dictionary(manifest, key.replace(original["rootObject"], manifest["rootObject"], 1),
                                     value, report["warnings"], output)
                    report["changed"].append(f"Dictionary: {key}")
        original_relations = list(manifest.get("relations", [])) if not payload["geometry_changed"] else original.get("relations", [])
        manifest["relations"] = []
        # Retain unchanged children, reconstruct edited children, and remove deleted children.
        extras = {}
        for child_id, child in children.items():
            if child_id not in original_children:
                continue
            record = deepcopy(next((o for o in manifest["objects"] if o["id"] == child_id), original_children[child_id])) if not payload["geometry_changed"] else deepcopy(original_children[child_id])
            if child_id in payload.get("dictionaries", {}):
                record["dictionary"] = encode(payload["dictionaries"][child_id])
            if child.get("changed"):
                from topologicpy.io.tpy import _brep_data, _signature
                g = child["geometry"]
                rebuilt = Topology.ByGeometry(vertices=g["vertices"], edges=g["edges"], faces=g["faces"],
                                              topologyType=record["type"])
                if rebuilt is None:
                    report["unmapped"].append({"entity": child_id, "reason": "edited child could not be rebuilt"})
                    continue
                brep, digest = _brep_data(rebuilt)
                record["geometry"]["sha256"] = digest
                record["signature"] = _signature(rebuilt)
                if record.get("subtopologies"):
                    record["subtopologies"] = []
                    report["unmapped"].append({"entity": child_id, "reason": "child subtopology metadata changed with geometry"})
                extras[record["geometry"]["path"]] = brep.encode("utf-8")
                report["changed"].append(f"Rebuilt child {child_id}")
            if not any(o["id"] == child_id for o in manifest["objects"]):
                manifest["objects"].append(record)
                if not child.get("changed"):
                    with zipfile.ZipFile(source) as z:
                        extras[record["geometry"]["path"]] = z.read(record["geometry"]["path"])
            else:
                manifest["objects"] = [record if o["id"] == child_id else o for o in manifest["objects"]]
        manifest["objects"] = [o for o in manifest["objects"] if o["id"] == manifest["rootObject"] or o["id"] in children]
        for child_id in original_children.keys() - children.keys():
            report["changed"].append(f"Deleted child {child_id}")
        output_root = manifest["rootObject"]
        output_faces = Topology.SubTopologies(Topology.Load(output), subTopologyType="Face", silent=True) or []
        triangle_hosts = {}
        if payload["geometry_changed"]:
            for index, face in enumerate(output_faces):
                triangles = geometry_keys(Topology.Geometry(face, triangulate=True))["face"]
                if len(triangles) == 1:
                    triangle_hosts.setdefault(triangles[0], []).append(index)
        child_points = {}
        source_faces = snapshot["mapping"].get("face", {})
        valid_children = {o["id"] for o in manifest["objects"]}
        unresolved_relations = []
        with zipfile.ZipFile(source) as source_zip:
            for relation in original_relations:
                child_id = relation["childObject"]
                if child_id not in valid_children:
                    continue
                if children[child_id].get("changed"):
                    report["unmapped"].append({"entity": child_id, "reason": "edited child host relationship requires review"})
                    unresolved_relations.append(relation)
                    continue
                relation = deepcopy(relation)
                locator = relation.get("hostLocator")
                if locator and payload["geometry_changed"]:
                    source_id = f"{original['rootObject']}/face/{locator['index']}"
                    mapped_index = matched.get("face", {}).get(source_id)
                    if mapped_index is None and locator.get("type", "").lower() == "face":
                        if child_id not in child_points:
                            record = original_children[child_id]
                            child_topology = Topology.ByBREPString(source_zip.read(record["geometry"]["path"]).decode("utf-8"), silent=True)
                            child_points[child_id] = (Topology.Geometry(child_topology, triangulate=True).get("vertices", [])
                                                      if child_topology else [])
                        candidates = []
                        for triangle in source_faces.get(source_id, {}).get("keys", []):
                            key = tuple(tuple(p) for p in triangle)
                            for index in triangle_hosts.get(key, []):
                                if triangle_contains_points(key, child_points[child_id]):
                                    candidates.append(index)
                        if len(set(candidates)) == 1:
                            mapped_index = candidates[0]
                            report.setdefault("triangle_hosted", []).append(child_id)
                    if mapped_index is None:
                        report["unmapped"].append({"entity": child_id, "reason": f"host face {source_id} changed or spans multiple triangles"})
                        unresolved_relations.append(relation)
                        continue
                    relation["hostLocator"] = _make_locator("face", mapped_index, output_faces[mapped_index])
                relation["hostObject"] = output_root
                manifest.setdefault("relations", []).append(relation)
        if payload["geometry_changed"]:
            unresolved_dictionaries = {key: value["dictionary"] for kind in snapshot["mapping"].values()
                                       for key, value in kind.items()
                                       if value["dictionary"] and key in {r["entity"] for r in report["unmapped"] if "entity" in r}}
            manifest["blenderTPYPreservation"] = {
                "sourceSha256": snapshot["source_sha256"],
                "unresolvedRelations": unresolved_relations,
                "unresolvedDictionaries": unresolved_dictionaries,
            }
            report["preserved"].append(f"{len(unresolved_relations)} unresolved links retained as archive metadata")
        with tempfile.TemporaryDirectory() as staging:
            patched = Path(staging) / "patched.tpy"
            write_archive(output, patched, manifest, extras)
            os.replace(patched, output)
    report["preserved"].append(f"{len(manifest.get('relations', []))} valid child relationships")
    report_path = str(Path(output).with_suffix(".report.json"))
    Path(report_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report_path


def read_archive(path):
    from topologicpy.io.tpy import TPYCodec, _MAX_MANIFEST_BYTES
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate TPY archive members")
        info = archive.getinfo("manifest.json")
        if info.file_size > _MAX_MANIFEST_BYTES:
            raise ValueError(f"TPY manifest is {info.file_size:,} bytes; limit is {_MAX_MANIFEST_BYTES:,}")
        with archive.open(info) as stream:
            data = stream.read(_MAX_MANIFEST_BYTES + 1)
        if len(data) > _MAX_MANIFEST_BYTES:
            raise ValueError("TPY manifest exceeds the permitted size")
        manifest = json.loads(data)
        if not isinstance(manifest, dict) or manifest.get("format") != "topologicpy.tpy" or manifest.get("formatVersion") != 3:
            raise ValueError("TPY Converter 0.3.5 requires TPY format 3. Regenerate older TPY files using TopologicPy 0.9.94 or newer.")
        TPYCodec._ValidateGraphManifest(manifest, names)
    return manifest


def decode(value):
    if isinstance(value, dict) and value.get("__tpy_type__") == "mapping":
        return {str(k): decode(v) for k, v in value["items"]}
    if isinstance(value, dict) and value.get("__tpy_type__") in ("tuple", "list"):
        return [decode(v) for v in value["items"]]
    if isinstance(value, list):
        return [decode(v) for v in value]
    return value


def encode(value):
    if isinstance(value, dict):
        return {"__tpy_type__": "mapping", "items": [[str(k), encode(v)] for k, v in value.items()]}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"Unsupported dictionary value: {type(value).__name__}")


def subrecords(manifest):
    return {(obj["id"], s["locator"]["type"].lower(), s["locator"]["index"]): s
            for obj in manifest["objects"] for s in obj.get("subtopologies", [])}


def nodes(path, topology, manifest):
    from topologicpy.Topology import Topology
    from topologicpy.Dictionary import Dictionary
    root = manifest["rootObject"]
    saved = subrecords(manifest)
    result = []
    for kind in ("CellComplex", "Cell", "Shell", "Face", "Wire", "Edge", "Vertex", "Cluster"):
        items = Topology.SubTopologies(topology, subTopologyType=kind, silent=True) or []
        if Topology.TypeAsString(topology, silent=True).lower() == kind.lower():
            items = [topology] + [x for x in items if x is not topology]
        for index, item in enumerate(items):
            if item is topology:
                record = next(o for o in manifest["objects"] if o["id"] == root)
                key = root
            else:
                record = saved.get((root, kind.lower(), index), {})
                key = f"{root}/{kind.lower()}/{index}"
            dictionary = decode(record.get("dictionary", {}))
            if not dictionary and item is not topology:
                d = Topology.Dictionary(item, silent=True)
                dictionary = Dictionary.PythonDictionary(d) if d else {}
            result.append({"key": key, "type": kind, "index": index, "dictionary": dictionary})
    for obj in manifest["objects"]:
        if obj["id"] != root:
            result.append({"key": obj["id"], "type": obj["type"], "index": -1,
                           "dictionary": decode(obj.get("dictionary", {}))})
    return result


def inspect(path, output):
    from topologicpy.Topology import Topology
    manifest = read_archive(path)
    topology = Topology.Load(path)
    if topology is None:
        raise ValueError("TopologicPy could not load this TPY file")
    geometry = Topology.Geometry(topology, triangulate=True)
    data = {"root": manifest["rootObject"], "root_type": Topology.TypeAsString(topology),
            "geometry": {k: geometry.get(k, []) for k in ("vertices", "edges", "faces")},
            "nodes": nodes(path, topology, manifest),
            "relations": [{k: r.get(k) for k in ("kind", "hostObject", "childObject", "hostLocator")}
                          for r in manifest.get("relations", [])]}
    Path(output).write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")


def entity(path, key, output):
    from topologicpy.Topology import Topology
    manifest = read_archive(path)
    root = manifest["rootObject"]
    if key == root:
        selected = Topology.Load(path)
    elif key.startswith(root + "/"):
        _, kind, index = key.rsplit("/", 2)
        selected = (Topology.SubTopologies(Topology.Load(path), subTopologyType=kind, silent=True) or [])[int(index)]
    else:
        from topologicpy.io.tpy import TPYCodec
        obj = next(o for o in manifest["objects"] if o["id"] == key)
        # The archived BREP is read through a temporary standalone TPY archive.
        with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as tmp:
            standalone = Path(tmp) / "object.tpy"
            m = dict(manifest, rootObject=key, objects=[obj], relations=[])
            with zipfile.ZipFile(standalone, "w", zipfile.ZIP_DEFLATED) as dest:
                from topologicpy.io.tpy import _manifest_bytes
                dest.writestr("manifest.json", _manifest_bytes(m))
                dest.writestr(obj["geometry"]["path"], z.read(obj["geometry"]["path"]))
            selected = TPYCodec.load(standalone)
    if selected is None:
        raise ValueError("Could not resolve selected entity")
    g = Topology.Geometry(selected, triangulate=True)
    Path(output).write_text(json.dumps({k: g.get(k, []) for k in ("vertices", "edges", "faces")}), encoding="utf-8")


def patch_dictionary(manifest, key, value, warnings, source):
    objects = {o["id"]: o for o in manifest["objects"]}
    if key in objects:
        objects[key]["dictionary"] = encode(value)
        return
    root, kind, index = key.rsplit("/", 2)
    if root not in objects:
        warnings.append(f"Dictionary target {key} is absent")
        return
    matches = [s for s in objects[root].setdefault("subtopologies", [])
               if s["locator"]["type"].lower() == kind and s["locator"]["index"] == int(index)]
    if matches:
        matches[0]["dictionary"] = encode(value)
    else:
        objects[root]["subtopologies"].append({"locator": locator_for(source, key), "dictionary": encode(value)})


def write_archive(source, target, manifest, extras=None):
    from topologicpy.io.tpy import TPYCodec, _manifest_bytes
    extras = extras or {}
    if manifest.get("format") != "topologicpy.tpy" or manifest.get("formatVersion") != 3:
        raise ValueError("Only TPY format 3 can be written")
    # TPY v3 rejects unreferenced members. Copy only geometry explicitly
    # referenced by the final object table, including any edited children.
    geometry_names = {o["geometry"]["path"] for o in manifest["objects"] if "geometry" in o}
    TPYCodec._ValidateGraphManifest(manifest, geometry_names | {"manifest.json"})
    encoded = _manifest_bytes(manifest)
    target = Path(target)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tpy", delete=False) as stream:
            temporary = Path(stream.name)
        with zipfile.ZipFile(source) as original, zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as out:
            checksums = {o["geometry"]["path"]: o["geometry"]["sha256"] for o in manifest["objects"] if "geometry" in o}
            for name in sorted(geometry_names):
                data = extras[name] if name in extras else original.read(name)
                if hashlib.sha256(data).hexdigest() != checksums[name]:
                    raise ValueError(f"Geometry checksum mismatch: {name}")
                out.writestr(name, data)
            out.writestr("manifest.json", encoded)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def locator_for(path, key):
    from topologicpy.Topology import Topology
    from topologicpy.io.tpy import _make_locator, TPYCodec
    root, kind, index = key.rsplit("/", 2)
    topology = Topology.Load(path)
    candidates = Topology.SubTopologies(topology, subTopologyType=kind, silent=True) or []
    item = candidates[int(index)]
    shape = Topology.OCCTShape(item, silent=True)
    paths = TPYCodec._NativePaths(topology)
    found = [p for s, p in paths.get(hash(shape), []) if s.IsSame(shape)] if shape else []
    return _make_locator(kind, int(index), item, native_path=found[0] if len(found) == 1 else None)


def new_child(source, mesh, kind, manifest, extras):
    from topologicpy.Topology import Topology
    vertices, edges, faces = mesh["vertices"], mesh["edges"], mesh["faces"]
    child = Topology.ByGeometry(vertices=vertices, edges=edges, faces=faces,
                                topologyType=mesh.get("topologyType") or ("Face" if faces else "Wire" if edges else "Vertex"))
    if child is None:
        raise ValueError("The selected mesh could not form a TopologicPy entity")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "child.tpy"
        if not Topology.ExportToTPY(child, path):
            raise ValueError("TopologicPy could not serialize the new entity")
        with zipfile.ZipFile(path) as archive:
            m = json.loads(archive.read("manifest.json"))
            record = m["objects"][0]
            new_id = f"obj_{max(int(o['id'][4:]) for o in manifest['objects']) + 1:06d}"
            new_path = f"geometry/{new_id}.brep"
            extras[new_path] = archive.read(record["geometry"]["path"])
            record["id"] = new_id
            record["geometry"]["path"] = new_path
            manifest["objects"].append(record)
    return new_id


def transform_archive(source, output, original_manifest, matrix, report):
    """Transform all archived BREPs and rebind their original relationships."""
    from topologicpy.Topology import Topology
    from topologicpy.io.tpy import _brep_data, _make_locator, _signature
    root_id = original_manifest["rootObject"]
    root = Topology.Transform(Topology.Load(source), matrix)
    if root is None or not Topology.ExportToTPY(root, output, overwrite=True, includeContents=False, includeApertures=False):
        raise ValueError("TopologicPy could not export the object transformation")
    transformed_manifest = read_archive(output)
    transformed_root = transformed_manifest["rootObject"]
    records = {o["id"]: o for o in transformed_manifest["objects"]}
    records[transformed_root]["id"] = root_id
    transformed_manifest["rootObject"] = root_id
    transformed = {root_id: root}
    geometry = {}
    with zipfile.ZipFile(source) as archive:
        for original in original_manifest["objects"]:
            if original["id"] == root_id:
                continue
            item = Topology.ByBREPString(archive.read(original["geometry"]["path"]).decode("utf-8"), silent=True)
            if item is None:
                raise ValueError(f"Could not load archived entity {original['id']}")
            item = Topology.Transform(item, matrix)
            brep, digest = _brep_data(item)
            if brep is None:
                raise ValueError(f"Could not transform archived entity {original['id']}")
            record = deepcopy(original)
            record["geometry"]["sha256"] = digest
            record["signature"] = _signature(item)
            geometry[record["geometry"]["path"]] = brep.encode("utf-8")
            transformed_manifest["objects"].append(record)
            transformed[record["id"]] = item
    locator_cache = {}
    for original in original_manifest.get("relations", []):
        relation = deepcopy(original)
        old_locator = relation.get("hostLocator")
        if old_locator:
            host_id = relation["hostObject"]
            kind = old_locator["type"]
            index = old_locator["index"]
            key = (host_id, kind, index)
            if key not in locator_cache:
                host = transformed[host_id]
                candidates = Topology.SubTopologies(host, subTopologyType=kind, silent=True) or []
                if index >= len(candidates):
                    raise ValueError(f"Transformed host entity is missing: {key}")
                locator_cache[key] = _make_locator(kind, index, candidates[index],
                                                   native_path=old_locator.get("nativePath"))
            relation["hostLocator"] = locator_cache[key]
        transformed_manifest.setdefault("relations", []).append(relation)
    with tempfile.TemporaryDirectory() as tmp:
        patched = Path(tmp) / "patched.tpy"
        write_archive(output, patched, transformed_manifest, geometry)
        os.replace(patched, output)
    report["preserved"].append(f"Root and {len(original_manifest['objects']) - 1} archived child BREPs transformed")
    report["preserved"].append(f"All {len(original_manifest.get('relations', []))} aperture/content relationships rebound")
    report["preserved"].append("Root and child dictionaries and subtopology metadata")
    return transformed_manifest


def apply_relations(manifest, source, additions, removals, report, extras):
    objects = {o["id"]: o for o in manifest["objects"]}
    def is_aperture(record):
        d = decode(record.get("dictionary", {}))
        value = d.get("type") if isinstance(d, dict) else None
        return isinstance(value, str) and value.casefold() == "aperture"
    for removal in removals:
        before = len(manifest["relations"])
        child = removal["child"]
        kind = removal["kind"]
        manifest["relations"] = [r for r in manifest["relations"]
            if not (r["childObject"] == child and r["kind"] == "content" and
                    (kind == "content" or (kind == "aperture" and is_aperture(objects[child]))))]
        report["changed"].append(f"Removed {before - len(manifest['relations'])} {kind} relationships for {child}")
    for addition in additions:
        kind = addition["kind"]
        if kind not in ("content", "aperture"):
            raise ValueError(f"Unsupported relationship: {kind}")
        child = addition.get("child") or new_child(source, addition["mesh"], kind, manifest, extras)
        objects = {o["id"]: o for o in manifest["objects"]}
        if child not in objects:
            raise ValueError(f"Unknown child entity {child}")
        if kind == "aperture":
            dictionary = decode(objects[child].get("dictionary", {}))
            if not isinstance(dictionary, dict):
                raise ValueError("Aperture dictionary must be a mapping")
            dictionary["type"] = "aperture"
            objects[child]["dictionary"] = encode(dictionary)
        host = addition["host"]
        host_locator = locator_for(source, host) if "/" in host else None
        relation = {"kind": "content", "hostObject": host.split("/")[0],
                    "childObject": child, "context": [0.5, 0.5, 0.5]}
        if host_locator:
            relation["hostLocator"] = host_locator
        if relation not in manifest.setdefault("relations", []):
            manifest["relations"].append(relation)
        report["changed"].append(f"Assigned {kind} {child} to {host}")


def export(payload, output):
    from topologicpy.Topology import Topology
    source = payload["source"]
    manifest = read_archive(source)
    root = manifest["rootObject"]
    report = {"source": source, "export": output, "geometry_changed": payload["geometry_changed"],
              "preserved": [], "changed": [], "not_preserved": [], "affected_entities": [], "warnings": []}
    edits = payload.get("dictionaries", {})
    additions = payload.get("additions", [])
    removals = payload.get("remove_relations", [])
    if payload["geometry_changed"] and payload.get("mesh_unchanged"):
        transformed_manifest = transform_archive(source, output, manifest, payload["matrix"], report)
        for key, value in edits.items():
            if key == root:
                key = transformed_manifest["rootObject"]
            elif key.startswith(root + "/"):
                key = transformed_manifest["rootObject"] + key[len(root):]
            patch_dictionary(transformed_manifest, key, value, report["warnings"], output)
            report["changed"].append(f"Dictionary: {key}")
        extras = {}
        apply_relations(transformed_manifest, output, additions, removals, report, extras)
        with tempfile.TemporaryDirectory() as tmp:
            patched = Path(tmp) / "patched.tpy"
            write_archive(output, patched, transformed_manifest, extras)
            os.replace(patched, output)
        original_counts = Counter(s["locator"]["type"] for o in manifest["objects"] for s in o.get("subtopologies", []))
        transformed_counts = Counter(s["locator"]["type"] for o in transformed_manifest["objects"] for s in o.get("subtopologies", []))
        report["preserved"].append(f"Root and subtopology dictionaries: {dict(transformed_counts)}")
        if original_counts != transformed_counts:
            report["not_preserved"].append(f"Dictionary counts changed: {dict(original_counts)} -> {dict(transformed_counts)}")
    elif payload["geometry_changed"]:
        g = payload["geometry"]
        result = Topology.ByGeometry(vertices=g["vertices"], edges=g["edges"], faces=g["faces"],
                                     topologyType=payload["root_type"])
        if result is None:
            result = Topology.ByGeometry(vertices=g["vertices"], edges=g["edges"], faces=g["faces"])
            if result is None:
                raise ValueError("The edited mesh has no exportable TopologicPy geometry")
        result_type = Topology.TypeAsString(result)
        if result_type != payload["root_type"]:
            report["not_preserved"].append(f"Root topology type changed: {payload['root_type']} -> {result_type}")
        root_record = next(o for o in manifest["objects"] if o["id"] == root)
        root_dict = decode(root_record.get("dictionary", {}))
        root_dict = edits.get(root, root_dict)
        Topology.SetDictionary(result, root_dict, silent=True)
        if not Topology.ExportToTPY(result, output, overwrite=True):
            raise ValueError("TopologicPy could not write the edited geometry")
        report["topology_counts"] = {
            "source": manifest["objects"][0].get("signature", {}).get("counts", {}),
            "export": {kind.lower() + "s": len(Topology.SubTopologies(result, subTopologyType=kind, silent=True) or [])
                       for kind in ("Cell", "Face", "Edge", "Vertex")},
        }
        counts = Counter(s["locator"]["type"] for o in manifest["objects"] for s in o.get("subtopologies", []))
        report["preserved"].append("Root dictionary")
        report["not_preserved"].append(f"Subtopology dictionaries: {dict(counts)}; source entity identity and associations cannot be inferred from a triangulated mesh")
        report["not_preserved"].append(f"Aperture/content relationships: {dict(Counter(r['kind'] for r in manifest.get('relations', [])))}")
        report["not_preserved"].append(f"Detached aperture/content objects: {len(manifest['objects']) - 1}")
        report["affected_entities"] = ([{"entity": f"{o['id']}/{s['locator']['type']}/{s['locator']['index']}",
                                         "reason": "subtopology mapping not established"}
                                        for o in manifest["objects"] for s in o.get("subtopologies", [])]
                                       + [{"child": r["childObject"], "host": r["hostObject"],
                                           "host_locator": r.get("hostLocator"),
                                           "reason": r["kind"] + " relationship not restored"}
                                          for r in manifest.get("relations", [])])
        for key in edits:
            if key != root:
                report["not_preserved"].append(f"Edited dictionary: {key}")
        for addition in additions:
            report["not_preserved"].append(f"Requested {addition['kind']} addition to {addition['host']}")
    else:
        extras = {}
        for key, value in edits.items():
            if not isinstance(value, dict):
                raise ValueError(f"Dictionary {key} must be a JSON object")
            patch_dictionary(manifest, key, value, report["warnings"], source)
            report["changed"].append(f"Dictionary: {key}")
        apply_relations(manifest, source, additions, removals, report, extras)
        write_archive(source, output, manifest, extras)
        report["preserved"].append("Original BREP geometry and unchanged TPY archive entries")
    report_path = str(Path(output).with_suffix(".report.json"))
    Path(report_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report_path


def require_tpy_v3():
    from importlib.metadata import version
    from topologicpy.io import tpy
    import re
    installed = version("topologicpy")
    parts = re.match(r"^(\d+)\.(\d+)\.(\d+)", installed)
    if not parts or tuple(map(int, parts.groups())) < (0, 9, 94) or getattr(tpy, "_VERSION", None) != 3:
        raise RuntimeError(f"TPY Converter requires TopologicPy >= 0.9.94 with TPY format 3; found {installed}, format {getattr(tpy, '_VERSION', 'unknown')}")


def main():
    require_tpy_v3()
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("inspect", "entity", "export", "convert", "export_converted", "export_selection"))
    parser.add_argument("input")
    parser.add_argument("output")
    parser.add_argument("--key")
    args = parser.parse_args()
    if args.command == "inspect":
        inspect(args.input, args.output)
    elif args.command == "entity":
        entity(args.input, args.key, args.output)
    elif args.command == "convert":
        convert(args.input, args.output)
    elif args.command == "export_converted":
        print(export_converted(json.loads(Path(args.input).read_text(encoding="utf-8")), args.output))
    elif args.command == "export_selection":
        print(export_selection(json.loads(Path(args.input).read_text(encoding="utf-8")), args.output))
    else:
        print(export(json.loads(Path(args.input).read_text(encoding="utf-8")), args.output))


if __name__ == "__main__":
    main()
