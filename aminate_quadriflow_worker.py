"""Run Blender's bundled QuadriFlow on an OBJ in an isolated Blender process."""

import sys

import bmesh
import bpy


def main():
    source, destination, target = sys.argv[sys.argv.index("--") + 1:]
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.wm.obj_import(filepath=source, forward_axis='Y', up_axis='Z')
    obj = bpy.context.selected_objects[0]
    bpy.context.view_layer.objects.active = obj
    with_mesh = bmesh.new()
    try:
        with_mesh.from_mesh(obj.data)
        bmesh.ops.recalc_face_normals(with_mesh, faces=list(with_mesh.faces))
        with_mesh.to_mesh(obj.data)
    finally:
        with_mesh.free()
    result = bpy.ops.object.quadriflow_remesh(
        mode='FACES', target_faces=int(target), use_preserve_boundary=True,
    )
    if 'FINISHED' not in result or not obj.data.polygons:
        raise RuntimeError("QuadriFlow did not produce a mesh.")
    if any(len(face.vertices) != 4 for face in obj.data.polygons):
        raise RuntimeError("QuadriFlow did not produce an all-quad mesh.")
    bpy.ops.wm.obj_export(
        filepath=destination, forward_axis='Y', up_axis='Z',
        export_materials=False, export_normals=False, export_uv=False,
    )


if __name__ == "__main__":
    main()
