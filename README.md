# TPY Converter

Blender 4.3 add-on for converting TPY v2 geometry to an editable Blender mesh, while carrying the original TPY archive and entity dictionaries for best-effort export. TopologicPy runs in the configured external Python environment; it is not installed into Blender's Python.

## Install and use

Download `dist/TPY-Converter-0.3.3.zip` (or the attached ZIP from a GitHub Release). Install it using **Edit > Preferences > Get Extensions > Install from Disk** and enable **TPY Converter**. In the add-on's preferences, select an external **TopologicPy Python** executable. Use **Check TopologicPy** to verify it, or **Install TopologicPy** to install or upgrade it in that Python environment. Installation runs in the background and reports its status in preferences. Enable Blender's **Online Access** for the install action. The selected Python environment must be writable and have `pip`.

For the recommended geometry backend, first create an environment with `conda create -n blender-tpy -c conda-forge topologicpy`, then select that environment's Python executable. The add-on's install button uses `pip install --upgrade topologicpy`; PyPI does not supply the recommended `pythonocc-core` backend automatically. The check warns if that backend is missing. The extension includes its own Blender code but uses the selected external environment for TPY processing.

Open the **TPY** tab in the 3D View sidebar (press **N**) and click **Import TPY as mesh**. Website: https://syntopy.io. Feedback: info@syntopy.io. Maintainer: Wassim Jabi (wassim@syntopy.io).

To start with Blender geometry, select one or more mesh objects and choose **TPY > Export selected meshes to TPY** or **File > Export > Selected Meshes to TPY (.tpy)**. Evaluated modifiers and object transforms are included. Each watertight manifold component becomes a Cell; open components become Shells. Multiple components become a Cluster. The adjacent `.report.json` lists the resulting types and any skipped empty meshes. This is geometry conversion, so arbitrary Blender materials and custom properties do not become TPY dictionaries. Use **Export TPY and report** instead when editing an imported TPY and retaining its dictionaries and relationships.

The main model becomes one Blender mesh named **TPY Geometry**. Original face, edge and vertex indices are stored as integer mesh attributes (`tpy_face_id`, `tpy_edge_id`, `tpy_vertex_id`). Zero means that an element has no unique source identity. Archived apertures and content become separate Blender objects parented to the main mesh, so they follow object transforms. Select directly in the viewport or Outliner; there is no slow entity list or per-selection Python subprocess.

Faces with a `color` dictionary entry containing three RGB values use that colour in Blender's Solid material-colour viewport and in material rendering. RGB values may be in the 0–255 or 0–1 range. Triangles from the same source face share its colour. Faces without a valid colour use Blender's normal grey. Applying a face dictionary edit updates its displayed colour.

TPY collections containing a topology and a TGraph import the graph as a separate **TPY Graph** mesh. Select it in the Outliner and press **Tab** to edit its graph vertices and edges. An isolated graph vertex is visible in Edit Mode. Its graph and element dictionaries can be edited with the same dictionary buttons. Export rebuilds an edited graph from the mesh and retains dictionaries for elements whose IDs remain unique. Original graph originator and representation references may not survive rebuilding; the report flags this.

On export, each disconnected mesh component is classified separately. A closed manifold component becomes a Cell after solid validation; an open component becomes a Shell. Separate components are grouped in a Cluster. For a TPY collection containing a Cluster and a graph, the exporter combines their archives when TopologicPy's collection writer cannot resolve the Cluster's native subshape path.

Select the root object to edit its dictionary, a child object to edit its dictionary, or select one face, edge or vertex in Edit Mode and click **Edit selected dictionary**. Edit the JSON in Blender's Text Editor, return to the 3D View, and click **Apply selected dictionary**. These edits are staged for export.

Click **Export TPY and report**. The default filename has an `_edited` suffix. The adjacent `.report.json` explains which entities and relationships survived and which became ambiguous. The original TPY archive is compressed into a property on the imported root object, so a saved `.blend` can be reopened without the source file.

## Export behaviour

- With an unchanged mesh, the original root BREP and dictionaries are retained. Dictionary edits and removal of deleted child objects are applied.
- A whole-object transform uses TopologicPy's native transform for the root and archived children.
- After a mesh edit, the root topology is rebuilt. A surviving Blender `tpy_face_id` restores the original face dictionary to every resulting triangle, including triangles whose vertices moved. Unidentified or ambiguous faces remain unresolved. Other entities are matched by their surviving IDs and geometry. The report records face subdivision.
- A deleted child object is omitted. A modified child object is rebuilt if possible, but its host relation is left unresolved for review.
- Aperture and content host relations are restored only when the original host face has a unique corresponding face, or the child fits wholly inside one surviving triangle of that face. The child geometry itself and unresolved relations and dictionaries are retained in the TPY archive's `blenderTPYPreservation` metadata for later review.

Blender mesh editing may split faces, change topology and remove exact BREP geometry. A face with holes can become several triangles. The exporter reports unresolved cell/face dictionaries and host relations instead of assigning them to a guessed entity. Do not use an edited TPY for downstream analysis until its report and geometry have been reviewed.

## Development and licence

The source files are in `blender_tpy/`. To rebuild the extension with Blender 4.3 or newer, run `blender --command extension build --source-dir blender_tpy --output-filepath dist/TPY-Converter-0.3.3.zip` from this repository folder. The add-on is licensed under GNU LGPL v3.0 only. See `LICENSE` for the LGPL terms and `COPYING` for the incorporated GPL v3.0 terms. TopologicPy is installed separately in the user's chosen Python environment.
