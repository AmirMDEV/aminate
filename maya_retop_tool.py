"""Aminate's automatic and guided retopology workflows."""

from collections import Counter
from math import isfinite
from pathlib import Path
import shutil
import tempfile

import maya.api.OpenMaya as om
from maya import cmds
from PySide6 import QtCore, QtWidgets


def selected_mesh():
    selection = om.MGlobal.getActiveSelectionList()
    if selection.length() != 1:
        raise ValueError("Select one polygon mesh.")
    path = selection.getDagPath(0)
    if path.hasFn(om.MFn.kTransform):
        shapes = cmds.listRelatives(
            path.fullPathName(), shapes=True, noIntermediate=True, fullPath=True, type="mesh",
        ) or []
        if len(shapes) != 1:
            raise ValueError("Select a transform with one visible mesh.")
        mesh_selection = om.MSelectionList()
        mesh_selection.add(shapes[0])
        path = mesh_selection.getDagPath(0)
    if not path.hasFn(om.MFn.kMesh):
        raise ValueError("Select one polygon mesh.")
    return om.MFnMesh(path)


def select_component_loop(*, faces=False):
    selection = om.MGlobal.getActiveSelectionList()
    message = "Select one polygon edge to set the loop direction."
    if selection.length() != 1:
        raise ValueError(message)
    try:
        path, component = selection.getComponent(0)
    except TypeError as exc:
        raise ValueError(message) from exc
    if not component.hasFn(om.MFn.kMeshEdgeComponent):
        raise ValueError(message)
    indices = om.MFnSingleIndexedComponent(component).getElements()
    if len(indices) != 1:
        raise ValueError(message)
    shape = path.fullPathName()
    seed = indices[0]
    if faces:
        ring = set(cmds.polySelect(shape, edgeRing=seed, noSelection=True) or ())
        edge_iterator = om.MItMeshEdge(path)
        polygon = om.MItMeshPolygon(path)
        candidates = set()
        for edge in ring:
            edge_iterator.setIndex(edge)
            candidates.update(edge_iterator.getConnectedFaces())
        components = []
        for face in sorted(candidates):
            polygon.setIndex(face)
            edges = polygon.getEdges()
            if len(edges) == 4 and (
                (edges[0] in ring and edges[2] in ring) or
                (edges[1] in ring and edges[3] in ring)
            ):
                components.append(f"{shape}.f[{face}]")
    else:
        loop = cmds.polySelect(shape, edgeLoop=seed, noSelection=True) or ()
        components = [f"{shape}.e[{edge}]" for edge in dict.fromkeys(loop)]
    if not components:
        raise ValueError("No loop follows the selected edge. Try an edge on a quad strip.")
    cmds.select(components, replace=True)
    return len(components)


def write_obj(filename, mesh):
    _, triangles = mesh.getTriangles()
    with filename.open("w", encoding="ascii") as stream:
        for point in mesh.getPoints(om.MSpace.kWorld):
            stream.write(f"v {point.x:.17g} {point.y:.17g} {point.z:.17g}\n")
        vertices = iter(triangles)
        for a, b, c in zip(vertices, vertices, vertices):
            stream.write(f"f {a + 1} {b + 1} {c + 1}\n")


def validate_input(mesh):
    _, indices = mesh.getTriangles()
    corners = iter(indices)
    edges = Counter()
    for a, b, c in zip(corners, corners, corners):
        for start, end in ((a, b), (b, c), (c, a)):
            edges[min(start, end), max(start, end)] += 1
    if not edges:
        raise ValueError("The selected mesh has no faces.")
    nonmanifold = sum(count > 2 for count in edges.values())
    if nonmanifold:
        raise ValueError(
            f"The input has {nonmanifold:,} edges shared by more than two faces. "
            "Clean up non-manifold geometry before running Retop Tool."
        )


def read_quad_obj(filename):
    points, faces = [], []
    with Path(filename).open(encoding="utf-8-sig") as stream:
        for line in stream:
            keys = line.partition("#")[0].split()
            if keys[:1] == ["v"]:
                points.append(tuple(map(float, keys[1:4])))
            elif keys[:1] == ["f"]:
                ids = [int(key.split("/")[0]) for key in keys[1:]]
                if 0 in ids:
                    raise ValueError("OBJ vertex indices start at 1.")
                faces.append([i - 1 if i > 0 else len(points) + i for i in ids])
    if any(len(point) != 3 or not all(map(isfinite, point)) for point in points):
        raise ValueError("OBJ vertices must have three finite coordinates.")
    if not faces or any(len(set(face)) != 4 or len(face) != 4 or
                        min(face) < 0 or max(face) >= len(points) for face in faces):
        raise ValueError("The selected OBJ must contain a non-empty all-quad mesh.")
    return points, faces


def create_mesh(name, points, counts, indices):
    result = cmds.createNode("transform", name=name, skipSelect=True)
    try:
        parents = om.MSelectionList()
        parents.add(result)
        shape = om.MFnMesh().create(
            points, counts, indices, parent=parents.getDependNode(0),
        )
        cmds.sets(om.MFnDagNode(shape).fullPathName(), edit=True, forceElement="initialShadingGroup")
    except Exception:
        cmds.delete(result)
        raise
    return result


def import_quad_obj(filename, name):
    points, faces = read_quad_obj(filename)
    cmds.undoInfo(openChunk=True, chunkName="Retop Tool")
    try:
        result = create_mesh(name, [om.MPoint(*point) for point in points],
                             [4] * len(faces), [index for face in faces for index in face])
        cmds.select(result, replace=True)
    finally:
        cmds.undoInfo(closeChunk=True)
    return len(faces)


def transfer_appearance(source, result, transform):
    from maya_guided_quadrangulation import (
        _copy_texture_uv_links, _mesh, _project_face_materials, _uv_layout,
    )
    from maya_retopology_uv import restore_uv_cuts

    _project_face_materials(source, result)
    source_sets = [name for name in source.getUVSetNames() if source.numUVs(name)]
    if not source_sets:
        return []

    cmds.transferAttributes(
        source.fullPathName(), result.fullPathName(), transferUVs=2,
        transferPositions=0, transferNormals=0, transferColors=0,
        sampleSpace=0, searchMethod=3,
    )
    cmds.delete(transform, constructionHistory=True)
    result = _mesh(transform)
    output_shape = result.fullPathName()
    review = []
    for name in source_sets:
        if name not in result.getUVSetNames() or not result.numUVs(name):
            review.append(name)
            continue
        restore_uv_cuts(source, result, name)
        mapped, islands, _ = _uv_layout(result, name)
        _, source_islands, _ = _uv_layout(source, name)
        if mapped < result.numPolygons or islands != source_islands:
            review.append(name)
    if source.currentUVSetName() in result.getUVSetNames():
        cmds.polyUVSet(output_shape, currentUVSet=True, uvSet=source.currentUVSetName())
    _copy_texture_uv_links(source, output_shape)
    return review


def run_instant_retop(target, progress=None, *, report=None):
    from maya_guided_quadrangulation import _mesh

    if progress is not None:
        progress("Checking the selected mesh…", 0, 5)
    mesh = selected_mesh()
    validate_input(mesh)
    name = mesh.name().rsplit("|", 1)[-1].rsplit(":", 1)[-1]
    selection = om.MGlobal.getActiveSelectionList()
    source_transform = mesh.fullPathName().rsplit("|", 1)[0]
    rotate_pivot = cmds.xform(source_transform, query=True, worldSpace=True, rotatePivot=True)
    scale_pivot = cmds.xform(source_transform, query=True, worldSpace=True, scalePivot=True)
    hard_pairs = {
        tuple(sorted(mesh.getEdgeVertices(edge))) for edge in range(mesh.numEdges)
        if not mesh.isEdgeSmooth(edge)
    }
    if progress is not None:
        progress("Preparing a separate mesh…", 1, 5)
    cmds.undoInfo(openChunk=True, chunkName="Instant Retop")
    try:
        _, indices = mesh.getTriangles()
        result = create_mesh(name + "_instantRetop", mesh.getPoints(om.MSpace.kWorld),
                             [3] * (len(indices) // 3), indices)
        try:
            working = _mesh(result)
            edges = list(range(working.numEdges))
            working.setEdgeSmoothings(edges, [
                tuple(sorted(working.getEdgeVertices(edge))) not in hard_pairs for edge in edges
            ])
            working.cleanupEdgeSmoothing()
            working.updateSurface()
            if progress is not None:
                progress("Maya is remeshing…", 2, 5)
            cmds.polyRetopo(
                result, constructionHistory=True, replaceOriginal=True,
                targetFaceCount=target, targetFaceCountTolerance=20,
                preserveHardEdges=bool(hard_pairs), preprocessMesh=True,
            )
            if progress is not None:
                progress("Checking the quad result…", 3, 5)
            cmds.delete(result, constructionHistory=True)
            output = _mesh(result)
            counts, _ = output.getVertices()
            if not len(counts) or set(counts) != {4}:
                raise ValueError("Maya did not produce an all-quad mesh.")
            if progress is not None:
                progress("Transferring UVs, materials and pivots…", 4, 5)
            review = transfer_appearance(mesh, output, result)
            cmds.xform(result, worldSpace=True, preserve=True, rotatePivot=rotate_pivot)
            cmds.xform(result, worldSpace=True, preserve=True, scalePivot=scale_pivot)
            cmds.select(result, replace=True)
            if report is not None:
                report["uv_review"] = review
            if progress is not None:
                progress("Quad mesh ready.", 5, 5)
            return len(counts)
        except Exception:
            cmds.delete(result)
            om.MGlobal.setActiveSelectionList(selection)
            raise
    finally:
        cmds.undoInfo(closeChunk=True)


def instant_meshes_executable():
    tools = Path(cmds.internalVar(userScriptDir=True)) / "AminateRetopTool"
    candidate = tools / "Instant Meshes.exe"
    if candidate.is_file():
        return str(candidate)
    local = QtCore.QStandardPaths.writableLocation(
        QtCore.QStandardPaths.StandardLocation.GenericDataLocation,
    )
    if local:
        candidate = Path(local) / "Aminate" / "RetopTool" / "Instant Meshes.exe"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("Instant Meshes") or shutil.which("instant-meshes") or ""


class RetopPanel(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("aminateRetopTool")
        self.guided_job = None
        layout = QtWidgets.QVBoxLayout(self)
        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)

        automatic, form = self.group("Instant Retop · Maya")
        self.target = QtWidgets.QSpinBox()
        self.target.setRange(16, 500000)
        self.target.setValue(5000)
        form.addRow("Target faces", self.target)
        self.auto_button = QtWidgets.QPushButton("Run Instant Retop")
        self.auto_button.clicked.connect(self.run_auto)
        form.addRow(self.auto_button)
        layout.addWidget(automatic)

        guided, form = self.group("Guided Retop · Instant Meshes")
        instructions = QtWidgets.QLabel(
            "Use Orientation Comb to brush edge directions, then solve Position. "
            "In Export mesh, enable Pure quad mesh, click Extract mesh and save as OBJ."
        )
        instructions.setWordWrap(True)
        form.addRow(instructions)
        launch = QtWidgets.QPushButton("Open Guided Retop")
        launch.clicked.connect(self.open_guided)
        form.addRow(launch)
        collect = QtWidgets.QPushButton("Import Guided Result")
        collect.clicked.connect(self.import_guided)
        form.addRow(collect)
        discard = QtWidgets.QPushButton("Discard Guided Handoff")
        discard.clicked.connect(self.discard_guided)
        form.addRow(discard)
        layout.addWidget(guided)

        loops, form = self.group("Loop Selection")
        hint = QtWidgets.QLabel("Select one edge to set the loop direction.")
        hint.setWordWrap(True)
        form.addRow(hint)
        edge_loop = QtWidgets.QPushButton("Select Edge Loop")
        edge_loop.clicked.connect(lambda: self.select_loop(faces=False))
        form.addRow(edge_loop)
        face_loop = QtWidgets.QPushButton("Select Face Loop")
        face_loop.clicked.connect(lambda: self.select_loop(faces=True))
        form.addRow(face_loop)
        layout.addWidget(loops)

        layout.addWidget(self.status)
        layout.addStretch()

    def group(self, title):
        group = QtWidgets.QGroupBox(title)
        return group, QtWidgets.QFormLayout(group)

    def executable(self, key, label, detected=""):
        settings = QtCore.QSettings("Aminate", "Retop Tool")
        existing = settings.value(key, "", type=str)
        if existing and Path(existing).is_file():
            return existing
        if detected and Path(detected).is_file():
            return detected
        filename, _ = QtWidgets.QFileDialog.getOpenFileName(self, f"Locate {label}", filter="Applications (*.exe);;All files (*)")
        if filename:
            settings.setValue(key, filename)
        return filename

    def prepare(self):
        mesh = selected_mesh()
        validate_input(mesh)
        name = mesh.name().rsplit("|", 1)[-1].rsplit(":", 1)[-1]
        work = tempfile.TemporaryDirectory(prefix="aminate-retop-")
        source = Path(work.name) / "source.obj"
        write_obj(source, mesh)
        uuid = om.MFnDependencyNode(mesh.object()).uuid().asString()
        return work, source, name, uuid

    @staticmethod
    def require_source(uuid):
        if not cmds.ls(uuid):
            raise ValueError("The original mesh is no longer in the scene.")

    def run_auto(self):
        if not self.auto_button.isEnabled():
            return
        self.auto_button.setEnabled(False)
        try:
            from maya_aminate_ui import OperationProgress

            self.status.clear()
            target = self.target.value()
            details = {}
            with OperationProgress.for_operation(
                self, "Instant Retop", "Checking the selected mesh…",
            ) as report:
                count = run_instant_retop(target, progress=report, report=details)
            message = f"Created a separate mesh with {count:,} quads."
            if details["uv_review"]:
                message += " Check UV seams or missing UVs in " + ", ".join(details["uv_review"]) + "."
            self.status.setText(message)
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))
        finally:
            self.auto_button.setEnabled(True)

    def open_guided(self):
        try:
            if self.guided_job:
                raise ValueError("Import the current guided result or discard the current handoff first.")
            work, source, name, uuid = self.prepare()
            executable = self.executable("instantMeshes", "Instant Meshes", instant_meshes_executable())
            if not executable:
                return
            # Windows locks the child process's working directory until it exits.
            started, _ = QtCore.QProcess.startDetached(
                executable, [str(source)], str(Path(executable).parent),
            )
            if not started:
                raise ValueError("Instant Meshes could not be opened.")
            self.guided_job = (work, name, uuid)
            self.status.setText("Save the result as an OBJ in Instant Meshes, then import it here.")
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def import_guided(self):
        try:
            if not self.guided_job:
                raise ValueError("Open Guided Retop for the selected mesh first.")
            work, name, uuid = self.guided_job
            self.require_source(uuid)
            filename, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Import Instant Meshes result", work.name, "Wavefront OBJ (*.obj)",
            )
            if filename:
                count = import_quad_obj(filename, name + "_guidedRetop")
                self.guided_job = None
                self.status.setText(f"Created a separate mesh with {count:,} quads.")
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def discard_guided(self):
        self.guided_job = None
        self.status.setText("Guided handoff cleared.")

    def select_loop(self, *, faces):
        try:
            count = select_component_loop(faces=faces)
        except (ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))
        else:
            self.status.setText(f"Selected {count:,} {'faces' if faces else 'edges'}.")


def build_panel(parent):
    return RetopPanel(parent)
