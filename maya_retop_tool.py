"""Aminate's automatic and guided retopology workflows."""

from collections import Counter
from math import isfinite
import os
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


def import_quad_obj(filename, name):
    points, faces = read_quad_obj(filename)
    cmds.undoInfo(openChunk=True, chunkName="Retop Tool")
    try:
        result = cmds.createNode("transform", name=name)
        parents = om.MSelectionList()
        parents.add(result)
        try:
            shape = om.MFnMesh().create(
                [om.MPoint(*point) for point in points], [4] * len(faces),
                [index for face in faces for index in face], parent=parents.getDependNode(0),
            )
            path = om.MFnDagNode(shape).fullPathName()
            cmds.sets(path, edit=True, forceElement="initialShadingGroup")
            cmds.select(result, replace=True)
        except Exception:
            cmds.delete(result)
            raise
    finally:
        cmds.undoInfo(closeChunk=True)
    return len(faces)


def blender_executable():
    found = shutil.which("blender")
    if found:
        return found
    root = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Blender Foundation"
    return str(next(iter(sorted(root.glob("Blender */blender.exe"), reverse=True)), ""))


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


def quad_arguments(source, output, target):
    return ["--background", "--factory-startup", "--python-exit-code", "1", "--python",
            str(Path(__file__).with_name("aminate_quadriflow_worker.py")), "--",
            str(source), str(output), str(target)]


class RetopPanel(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("aminateRetopTool")
        self.job = None
        self.guided_job = None
        self.process = QtCore.QProcess(self)
        self.process.finished.connect(self.finish_auto)
        self.process.errorOccurred.connect(self.process_error)
        layout = QtWidgets.QVBoxLayout(self)
        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)

        automatic, form = self.group("Instant Retop · QuadriFlow")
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
        if self.job:
            return
        try:
            work, source, name, uuid = self.prepare()
            executable = self.executable("blender", "Blender", blender_executable())
            if not executable:
                return
            output = source.with_name("result.obj")
            self.job = (work, output, name, uuid)
            self.auto_button.setEnabled(False)
            self.status.setText("QuadriFlow is running…")
            self.process.start(executable, quad_arguments(source, output, self.target.value()))
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

    def process_error(self, error):
        if error == QtCore.QProcess.ProcessError.FailedToStart:
            self.job = None
            self.auto_button.setEnabled(True)
            self.status.setText(self.process.errorString())

    def finish_auto(self, code, exit_status):
        job, self.job = self.job, None
        self.auto_button.setEnabled(True)
        if not job:
            return
        try:
            _, output, name, uuid = job
            if code or exit_status != QtCore.QProcess.ExitStatus.NormalExit or not output.is_file():
                raise ValueError("QuadriFlow could not remesh this input. Check for non-manifold edges and inconsistent normals.")
            self.require_source(uuid)
            count = import_quad_obj(output, name + "_instantRetop")
            self.status.setText(f"Created a separate mesh with {count:,} quads.")
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(str(exc))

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


def build_panel(parent):
    return RetopPanel(parent)
