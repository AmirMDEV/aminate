"""Convert a local rig to a reference while retaining shot animation nodes."""

import math
import os

import maya.cmds as cmds


def _reference_path(path, namespace):
    return '|'.join(namespace + ':' + part if part else '' for part in path.split('|'))


def _animation_source(source):
    node = source.split('.', 1)[0]
    history = [node] + (cmds.listHistory(node, pruneDagObjects=True) or [])
    return any(cmds.nodeType(item).startswith(('animCurveT', 'animBlendNode')) for item in history)


def _shot_connections(nodes):
    result = []
    for node in nodes:
        pairs = cmds.listConnections(node, source=True, destination=False,
                                     plugs=True, connections=True) or []
        for target, source in zip(pairs[::2], pairs[1::2]):
            if not _animation_source(source):
                continue
            outgoing = cmds.listConnections(target, source=False, destination=True,
                                            plugs=True, connections=True) or []
            memberships = [destination for _, destination in zip(outgoing[::2], outgoing[1::2])
                           if cmds.nodeType(destination.split('.', 1)[0]) == 'animLayer']
            result.append((target, source, memberships))
    return result


def _samples(target, source):
    node = source.split('.', 1)[0]
    history = [node] + (cmds.listHistory(node, pruneDagObjects=True) or [])
    times = set()
    for item in history:
        if cmds.nodeType(item).startswith('animCurveT'):
            times.update(cmds.keyframe(item, query=True, timeChange=True) or [])
    ordered = sorted(times)
    times.update((left + right) / 2.0 for left, right in zip(ordered, ordered[1:]))
    if not times:
        times.add(cmds.currentTime(query=True))
    return [(time, cmds.getAttr(target, time=time)) for time in sorted(times)]


def _same_value(left, right):
    if isinstance(left, (tuple, list)) and isinstance(right, (tuple, list)):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right))
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, rel_tol=1e-8, abs_tol=1e-8)
    return left == right


def convert_rig(root, reference_path, checkpoint_path):
    """Convert one local hierarchy in the current scene, keeping a recovery scene."""
    paths = [os.path.abspath(reference_path), os.path.abspath(checkpoint_path)]
    if paths[0] == paths[1] or any(os.path.exists(path) for path in paths):
        raise ValueError('Choose new, distinct paths for the rig and the recovery scene.')
    roots = cmds.ls(root, long=True, type='transform') or []
    if len(roots) != 1 or cmds.referenceQuery(roots[0], isNodeReferenced=True):
        raise ValueError('Select one unreferenced rig root.')
    root = roots[0]
    parents = cmds.listRelatives(root, parent=True, fullPath=True) or []
    if parents and cmds.objExists('|' + root.rsplit('|', 1)[-1]):
        raise ValueError('A top-level object has the same name as this rig. Rename it before conversion.')
    nodes = [root] + (cmds.listRelatives(root, allDescendents=True, fullPath=True) or [])
    connections = _shot_connections(nodes)
    samples = {target: _samples(target, source) for target, source, _ in connections}
    original_scene = cmds.file(query=True, sceneName=True)
    was_modified = cmds.file(query=True, modified=True)
    try:
        cmds.file(rename=paths[1])
        cmds.file(save=True, type='mayaAscii' if paths[1].lower().endswith('.ma') else 'mayaBinary')
    finally:
        cmds.file(rename=original_scene or (paths[1] + '.working.ma'))
        cmds.file(modified=was_modified)
    detached = []
    export_root = root
    temporarily_unparented = False
    try:
        try:
            for target, source, _memberships in connections:
                cmds.disconnectAttr(source, target)
                detached.append((source, target))
            if parents:
                export_root = cmds.parent(root, world=True, relative=True)[0]
                temporarily_unparented = True
            cmds.select(export_root, replace=True)
            cmds.file(paths[0], type='mayaAscii' if paths[0].lower().endswith('.ma') else 'mayaBinary',
                      exportSelected=True, channels=False, constraints=True, expressions=True,
                      constructionHistory=True, shader=True)
        finally:
            try:
                if temporarily_unparented:
                    cmds.parent(export_root, parents[0], relative=True)
            finally:
                for source, target in detached:
                    if not cmds.isConnected(source, target):
                        cmds.connectAttr(source, target, force=True)
    except Exception:
        cmds.file(paths[1], open=True, force=True)
        raise
    namespace = 'aminateRig'
    number = 1
    while cmds.namespace(exists=namespace):
        namespace = 'aminateRig{}'.format(number)
        number += 1
    try:
        cmds.file(paths[0], reference=True, namespace=namespace)
        root_leaf = root.rsplit('|', 1)[-1]
        reference_root = _reference_path('|' + root_leaf, namespace)
        if parents:
            cmds.parent(reference_root, parents[0], relative=True)
        mapping = {}
        animated_nodes = set()
        for target, _source, _memberships in connections:
            old_node = target.rsplit('.', 1)[0]
            matches = cmds.ls(old_node, long=True) or []
            if len(matches) != 1:
                raise RuntimeError('Could not uniquely identify animated node: ' + old_node)
            animated_nodes.add(matches[0])
        for node in animated_nodes:
            relative_path = node[len(root):]
            parts = [root_leaf] + [part for part in relative_path.split('|') if part]
            new_path = (parents[0] if parents else '') + '|' + '|'.join(namespace + ':' + part for part in parts)
            matches = cmds.ls(new_path, long=True) or []
            if len(matches) != 1:
                raise RuntimeError('Could not uniquely match rig node: ' + node)
            mapping[node] = matches[0]
        for target, source, memberships in connections:
            old_node, attribute = target.rsplit('.', 1)
            old_long = (cmds.ls(old_node, long=True) or [old_node])[0]
            new_target = mapping[old_long] + '.' + attribute
            for destination in memberships:
                cmds.disconnectAttr(target, destination)
                cmds.connectAttr(new_target, destination)
            cmds.disconnectAttr(source, target)
            cmds.connectAttr(source, new_target, force=True)
            for sample_time, expected in samples[target]:
                if not _same_value(expected, cmds.getAttr(new_target, time=sample_time)):
                    raise RuntimeError('Animation differs on {} at frame {}'.format(target, sample_time))
            for destination in memberships:
                if not cmds.isConnected(new_target, destination):
                    raise RuntimeError('Animation layer membership was not restored: ' + target)
        cmds.delete(root)
        for target, _source, _memberships in connections:
            old_node, attribute = target.rsplit('.', 1)
            matches = [node for node in mapping if node == old_node or node.endswith('|' + old_node)]
            if len(matches) != 1:
                raise RuntimeError('Could not recheck animated node: ' + old_node)
            new_target = mapping[matches[0]] + '.' + attribute
            for sample_time, expected in samples[target]:
                if not _same_value(expected, cmds.getAttr(new_target, time=sample_time)):
                    raise RuntimeError('Animation differs after conversion on {} at frame {}'.format(target, sample_time))
    except Exception:
        cmds.file(paths[1], open=True, force=True)
        raise
    return {'reference': paths[0], 'checkpoint': paths[1], 'namespace': namespace,
            'animated_attributes': len(connections)}
