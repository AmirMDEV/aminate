"""Private Maya DG node for stable quad subdivision of an animated mesh."""

from maya.api import OpenMaya as om


def maya_useNewAPI():
    pass


class RetopologySurface(om.MPxNode):
    name = "aminateRetopologySurface"
    # Private Aminate node ID in Autodesk's internal-use range.
    type_id = om.MTypeId(0x62A71)
    source = template = output = samples = None

    def __init__(self):
        super().__init__()
        self.layout = None
        self.sample_text = None
        self.mapping = None

    @staticmethod
    def initialize():
        typed = om.MFnTypedAttribute()
        node = RetopologySurface
        node.source = typed.create("sourceMesh", "src", om.MFnData.kMesh)
        node.addAttribute(node.source)
        node.template = typed.create("templateMesh", "tmp", om.MFnData.kMesh)
        node.addAttribute(node.template)
        node.samples = typed.create("indexedSamples", "ids", om.MFnData.kString)
        node.addAttribute(node.samples)
        node.output = typed.create("outputMesh", "out", om.MFnData.kMesh)
        typed.writable = False
        typed.storable = False
        node.addAttribute(node.output)
        node.attributeAffects(node.source, node.output)
        node.attributeAffects(node.template, node.output)
        node.attributeAffects(node.samples, node.output)

    def compute(self, plug, block):
        if plug != self.output:
            return om.kUnknownParameter
        from maya_retopology_sector_surface import source_frame, source_layout

        source = om.MFnMesh(block.inputValue(self.source).asMesh())
        base = block.inputValue(self.template).asMesh()
        # A persistent template supplies fixed face indices, cuts and edge
        # properties. Each evaluation reads the current native diagonal and UVs.
        data = om.MFnMeshData().create()
        mesh = om.MFnMesh(om.MFnMesh().copy(base, data))
        sample_text = block.inputValue(self.samples).asString()
        if sample_text:
            import json
            from maya_retopology_indexed_surface import apply_indexed_frame
            if sample_text != self.sample_text:
                self.mapping = json.loads(sample_text)
                self.sample_text = sample_text
            apply_indexed_frame(mesh, source, self.mapping)
        else:
            from maya_retopology_sector_validation import copy_sector_normals

            if self.layout is None:
                self.layout = source_layout(source)
            frame = source_frame(source, self.layout)
            mesh.setPoints([om.MPoint(*p) for p in frame.points])
            for name, coords in frame.uv_coordinates.items():
                if coords:
                    u, v = zip(*coords)
                    mesh.setUVs(u, v, name)
            copy_sector_normals(source, mesh, self.layout, frame)
        block.outputValue(self.output).setMObject(data)
        block.setClean(plug)


def initializePlugin(obj):
    fn = om.MFnPlugin(obj, "Aminate", "1.0", "Any")
    fn.registerNode(RetopologySurface.name, RetopologySurface.type_id,
                    RetopologySurface, RetopologySurface.initialize)


def uninitializePlugin(obj):
    om.MFnPlugin(obj).deregisterNode(RetopologySurface.type_id)
