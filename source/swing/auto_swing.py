"""Auto Swing: find physics values, collisions and connections for swing chains by playing the animations.

The work happens in the native library, on its own threads. This module describes the model to it,
and writes what it found into the armature's swing data.
"""
import json
from math import radians
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

import bpy
from bpy.props import EnumProperty, IntProperty, StringProperty
from bpy.types import Operator
from mathutils import Matrix, Vector
import numpy as np

from ..core.param_labels import deferred_hash_labels
from ..core.progress import SHOW_PROGRESS, BatchOperator, Progress
from ..model.tools import create_meshes
from . import live_physics, operators, swing_native
from .swing_motion import _playing_animation
from .swing_types import SWING_TYPES, detect_type


_ROOT_BONE_NAMES = frozenset(('trans', 'rot', 'object', 'object2', 'throw', 'legc'))
_SHAPES = {'SPHERE': 'spheres', 'OVAL': 'ovals', 'ELLIPSOID': 'ellipsoids', 'CAPSULE': 'capsules', 'PLANE': 'planes'}
_ACTIVE = {kind: f'active_{kind.lower()}_index' for kind in _SHAPES}
# Longest part of the current animation that is tested. The library uses as many frames of a file.
_MAX_FRAMES = 150
# Counts the runs on an armature, so that undoing a run also takes its report away.
_RUN = 'sub_auto_swing_run'
_REPORTS = {}


class NothingToSwing(ValueError):
    """Raised before Auto Swing changes anything."""


def swing_bone_names(arm_data):
    names = set()
    for chain in arm_data.sub_swing_data.swing_bone_chains:
        for swing_bone in chain.swing_bones:
            bone = arm_data.bones.get(swing_bone.name)
            if bone is not None:
                names.add(bone.name)
                names.update(child.name for child in bone.children_recursive)
    return names


def mesh_objects(scene, arm_obj):
    # Hidden meshes are usually alternate expressions or props that aren't on screen.
    return sorted(
        (obj for obj in scene.objects if obj.type == 'MESH' and obj.visible_get()
         and not obj.data.sub_swing_data_linked_mesh.is_swing_mesh
         and any(mod.type == 'ARMATURE' and mod.object == arm_obj for mod in obj.modifiers)),
        key=lambda obj: obj.name,
    )


def _anchor_bone(arm_data, bone, swing_names):
    """Body bone a chain hangs from, or the nearest non-swing body bone when the chain is detached."""
    if bone is None:
        return None
    if bone.parent is not None and bone.parent.name not in swing_names:
        return bone.parent
    candidates = [b for b in arm_data.bones
                  if b.name not in swing_names and not b.name.startswith(('BL_', 'H_'))
                  and b.name.lower() not in _ROOT_BONE_NAMES]
    if not candidates:
        candidates = [b for b in arm_data.bones if b.name not in swing_names]
    if not candidates:
        return None
    return min(candidates, key=lambda b: ((b.head_local - bone.head_local).length, b.name))


def chain_groups(ssd, only_group=None, disabled=False):
    """{chain index: group} for the enabled groups (or just one, or all), in group order."""
    index_of = {chain.name: i for i, chain in enumerate(ssd.swing_bone_chains)}
    result = {}
    for group_index, group in enumerate(ssd.swing_groups):
        if only_group is not None and group_index != only_group:
            continue
        if only_group is None and not disabled and not group.enabled:
            continue
        for item in group.chains:
            index = index_of.get(item.name)
            if index is not None and index not in result:
                result[index] = group
    return result


def detect_groups(arm_data):
    """Put every chain that isn't in a group yet into a group for its detected type; returns chains added."""
    ssd = arm_data.sub_swing_data
    swing_names = swing_bone_names(arm_data)
    grouped = {item.name for group in ssd.swing_groups for item in group.chains}
    added = 0
    for chain in ssd.swing_bone_chains:
        if chain.name in grouped:
            continue
        first = arm_data.bones.get(chain.swing_bones[0].name) if len(chain.swing_bones) else None
        anchor = _anchor_bone(arm_data, first, swing_names)
        parent = anchor.name if anchor is not None else ''
        swing_type = detect_type(chain.name, chain.start_bone_name, parent)
        group = next((g for g in ssd.swing_groups if g.swing_type == swing_type), None)
        if group is None:
            group = ssd.swing_groups.add()
            group.name = SWING_TYPES[swing_type].label.split(' /')[0]
        group.chains.add().name = chain.name
        # Setting the type refreshes the defaults that depend on the group's chains.
        group.swing_type = swing_type
        grouped.add(chain.name)
        added += 1
    return added


class _Words:
    """Numbers for the library in one buffer; a request names them by start and count."""

    def __init__(self):
        self._parts, self._size = [], 0

    def add(self, values, dtype):
        values = np.ascontiguousarray(values, dtype=dtype).ravel()
        span = (self._size, int(values.size))
        self._parts.append(values.tobytes())
        self._size += values.size
        return span

    def data(self):
        return b''.join(self._parts)


def _describe_mesh(obj, to_game, bone_index, words):
    mesh = obj.data
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get('co', co)
    transform = np.array(to_game @ obj.matrix_world)
    points = co.reshape(-1, 3) @ transform[:3, :3].T + transform[:3, 3]
    mesh.calc_loop_triangles()
    triangles = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
    mesh.loop_triangles.foreach_get('vertices', triangles)
    bones = [bone_index.get(group.name, -1) for group in obj.vertex_groups]
    influences = [(vertex.index, bones[element.group], element.weight)
                  for vertex in mesh.vertices for element in vertex.groups
                  if element.group < len(bones) and bones[element.group] >= 0 and element.weight > 0.0]
    weights = np.empty((len(influences), 3), dtype='<u4')
    if influences:
        vertex, bone, weight = zip(*influences)
        weights[:, 0], weights[:, 1] = vertex, bone
        weights[:, 2] = np.array(weight, dtype='<f4').view('<u4')
    return dict(name=re.sub(r'\.\d{3}$', '', obj.name), positions=words.add(points, '<f4'),
                triangles=words.add(triangles, '<u4'), weights=words.add(weights, '<u4'))


def _chain_bones(arm_data, chain, bone_index):
    """Skeleton indices of a chain from root to tip, or None if the skeleton doesn't match it."""
    found = []
    for swing_bone in chain.swing_bones:
        bone = arm_data.bones.get(swing_bone.name)
        index = bone_index.get(swing_bone.name)
        if index is None or (found and bone_index.get(bone.parent.name if bone.parent else '') != found[-1]):
            return None
        found.append(index)
    return found or None


def _animation_files(arm_obj):
    from ..anim.import_anim import anim_folder_for_armature
    folder = anim_folder_for_armature(arm_obj)
    folder = Path(bpy.path.abspath(folder)) if folder else None
    if folder is None or not folder.is_dir():
        return []
    return sorted((path for path in folder.iterdir() if path.suffix.lower() == '.nuanmb'),
                  key=lambda path: path.name.lower())


def _current_animation(context, arm_obj):
    """(name, first frame, last frame) of what plays on the armature, or None."""
    action, _key, strip = _playing_animation(arm_obj, float(context.scene.frame_current_final))
    if action is None:
        return None
    source = action.get('sub_anim_source_path', '')
    name = Path(source).stem if source else re.sub(r'\.\d{3}$', '', action.name)
    name = name.lower().removesuffix('.nuanmb').removesuffix('.rawanim')
    start, end = live_physics._playback_range(context.scene)
    first, last = (strip.frame_start, strip.frame_end) if strip is not None else action.frame_range
    if max(start, first) <= min(end, last):
        start, end = max(start, round(first)), min(end, round(last))
    return name, start, min(end, start + _MAX_FRAMES - 1)


def _sample_frames(context, arm_obj, names, start, end, progress):
    """Poses of the scene's animation without swing physics, relative to the armature."""
    from ..viewport import smash_viewport as vp
    scene = context.scene
    frame, subframe = scene.frame_current, scene.frame_subframe
    poses = []
    with live_physics.suspend(arm_obj):
        try:
            for at in range(start, end + 1):
                scene.frame_set(at)
                evaluated = arm_obj.evaluated_get(context.evaluated_depsgraph_get())
                order = {bone.name: i for i, bone in enumerate(evaluated.pose.bones)}
                matrices = vp.smash_bone_matrices(evaluated.pose, Matrix.Identity(4))
                poses.append(matrices[[order[name] for name in names]])
                progress.set_fraction(0.05 * (at - start + 1) / (end - start + 1))
                yield
                if progress.cancel_requested:
                    return None
        finally:
            scene.frame_set(frame, subframe=subframe)
    return np.stack(poses)


def _describe_chains(arm_data, groups, bone_index):
    """The chains of a run, and their indices in the swing data."""
    ssd = arm_data.sub_swing_data
    sets = {}
    chains, indices = [], []
    for index, group in sorted(groups.items()):
        bones = _chain_bones(arm_data, ssd.swing_bone_chains[index], bone_index)
        if bones is None:
            continue
        kind = SWING_TYPES[group.swing_type].kind
        chains.append(dict(bones=bones, kind=kind, set=sets.setdefault(group.as_pointer(), len(sets)),
                           keep_physics=kind is None or not group.use_vanilla_physics,
                           keep_links=not group.connect_chains))
        indices.append(index)
    return chains, indices


def _hash(name):
    return operators._collision_name_hash(name)


def run_steps(context, arm_obj, progress, only_group=None):
    """Auto Swing in short steps for a BatchOperator. Returns the report, or None after Esc."""
    from ..viewport import smash_viewport as vp
    arm_data = arm_obj.data
    ssd = arm_data.sub_swing_data
    groups = chain_groups(ssd, only_group)
    if not groups:
        raise NothingToSwing('No swing chains are in an included Auto Swing group')
    names, definition = live_physics._skeleton(arm_obj)
    bone_index = {name: i for i, name in enumerate(names)}
    chains, indices = _describe_chains(arm_data, groups, bone_index)
    if not chains:
        raise NothingToSwing('The bones of these swing chains are not in the skeleton')
    meshes = mesh_objects(context.scene, arm_obj)
    if not meshes:
        raise NothingToSwing('Auto Swing needs the model: no visible mesh follows this armature')
    progress.update(0.0, 'Reading the model')
    yield SHOW_PROGRESS

    words = _Words()
    to_game = vp._Z_UP_TO_Y_UP @ arm_obj.matrix_world.inverted()
    request = dict(bones=definition, chains=chains,
                   meshes=[_describe_mesh(obj, to_game, bone_index, words) for obj in meshes],
                   taken=[shape.name for field in _SHAPES.values() for shape in getattr(ssd, field)])
    files = _animation_files(arm_obj)
    current = _current_animation(context, arm_obj)
    if current is not None:
        name, start, end = current
        poses = yield from _sample_frames(context, arm_obj, names, start, end, progress)
        if poses is None:
            return None
        # What is in the scene may be newer than its file.
        files = [path for path in files if path.stem.lower() != name]
        request['poses'] = [dict(name=name, matrices=words.add(poses, '<f4'))]
    request['animations'] = [str(path) for path in files]

    with TemporaryDirectory(prefix='sub-auto-swing-') as folder:
        swing_path = Path(folder) / 'swing.prc'
        operators.build_swing_prc(arm_data).save(str(swing_path))
        helpers = arm_data.sub_helper_bone_data
        if len(helpers.aim_constraints) or len(helpers.orient_constraints):
            from ..model.export_model import create_and_save_nuhlpb
            path = Path(folder) / 'model.nuhlpb'
            create_and_save_nuhlpb(path, arm_obj)
            request['helpers'] = str(path)
        run = swing_native.AutoRun(request, words.data(), swing_path.read_bytes())
        try:
            while True:
                fraction, step = run.poll()
                if step is None:
                    break
                progress.set_fraction(0.05 + 0.95 * fraction, step)
                yield SHOW_PROGRESS
                if progress.cancel_requested:
                    return None
                if bpy.app.background:
                    time.sleep(0.01)
            result = run.result()
        finally:
            run.close()

    # Before the result is written, because that may change the order of the chains.
    detached = _detached(arm_data, indices)
    apply_result(context, arm_obj, indices, result)
    report = dict(groups=result['groups'], animations=result['animations'], detached=detached)
    arm_data[_RUN] = arm_data.get(_RUN, 0) + 1
    _REPORTS[arm_data.session_uid] = (arm_data[_RUN], report)
    return report


def _detached(arm_data, indices):
    names = []
    for index in indices:
        chain = arm_data.sub_swing_data.swing_bone_chains[index]
        bone = arm_data.bones.get(chain.start_bone_name)
        if bone is not None and bone.parent is None:
            names.append(bone.name)
    return names


def last_report(arm_data):
    """What the last run did, unless it was undone or the file was opened since."""
    run, report = _REPORTS.get(arm_data.session_uid, (None, None))
    return report if report is not None and arm_data.get(_RUN) == run else None


def _auto_shape_filter(arm_data):
    """A test for shapes that an earlier run made."""
    bones = {bone.name.lower() for bone in arm_data.bones}
    hashes = None

    def is_auto(name):
        nonlocal hashes
        match = re.fullmatch(r'auto_(.+)_(?:capsule|ellipsoid)\d*', name)
        if match:
            return match[1] in bones
        # Names from before the native library did the work.
        if name.endswith('_auto'):
            return name.removesuffix('_auto').removesuffix('_lift') in bones
        if name.startswith('0x'):
            if hashes is None:
                hashes = {_hash(f'auto_{bone}_{kind}{number}') for bone in bones
                          for kind in ('capsule', 'ellipsoid') for number in ('', *range(2, 20))}
            return _hash(name) in hashes
        return False
    return is_auto


def _remove_unused_shapes(arm_data):
    ssd = arm_data.sub_swing_data
    is_auto = _auto_shape_filter(arm_data)
    used = {(ref.collision_type, ref.collision_index) for chain in ssd.swing_bone_chains
            for swing_bone in chain.swing_bones for ref in swing_bone.collisions}
    for kind, field in _SHAPES.items():
        shapes, active = getattr(ssd, field), _ACTIVE[kind]
        selected = getattr(ssd, active)
        for index in range(len(shapes) - 1, -1, -1):
            if (kind, index) not in used and is_auto(shapes[index].name):
                operators._remove_preview_object(shapes[index].blender_object)
                setattr(ssd, active, index)
                operators.remove_active_collision_from_collection(kind, ssd)
                selected -= index < selected
        setattr(ssd, active, max(0, min(selected, len(shapes) - 1)))


def _remove_connection(ssd, index):
    operators._remove_preview_object(ssd.connections[index].blender_object)
    ssd.connections.remove(index)
    operators._sync_linked_shape_indices(ssd.connections)
    ssd.active_connection_index = max(0, min(ssd.active_connection_index, len(ssd.connections) - 1))


def _to_blender(vector):
    """Smash bones point along X, Blender bones along Y."""
    x, y, z = vector
    return Vector((-y, x, z))


def apply_result(context, arm_obj, indices, result):
    """Write a finished run. `indices` are the swing data chains of the request, in its order."""
    arm_data = arm_obj.data
    ssd = arm_data.sub_swing_data
    chains = ssd.swing_bone_chains
    bone_of = {_hash(bone.name.lower()): bone.name for bone in arm_data.bones}
    for group in result['groups']:
        group['chain_names'] = [chains[indices[i]].name for i in group['chains']]
        for trouble in group['worst']:
            for key in ('bone', 'part'):
                trouble[key] = bone_of.get(_hash(trouble[key]), trouble[key])
    if not result['chains']:
        return
    selected = chains[ssd.active_swing_bone_chain_index].name if (
        0 <= ssd.active_swing_bone_chain_index < len(chains)) else ''
    keep_links = {chains[index].name for index, group in chain_groups(ssd, None, True).items()
                  if not group.connect_chains}

    with deferred_hash_labels():
        for found in result['chains']:
            chain = chains[indices[found['input']]]
            chain.is_skirt = found['is_skirt']
            chain.rotate_order = max(0, found['rotate_order'])
            chain.curve_rotate_x = bool(found['curve_rotate_x'])
            for swing_bone, values in zip(chain.swing_bones, found['params']):
                for name in ('air_resistance', 'water_resistance', 'friction_rate', 'goal_strength', 'inertial_mass',
                             'local_gravity', 'fall_speed_scale', 'ground_hit', 'wind_affect', 'collision_size'):
                    setattr(swing_bone, name, values[name])
                swing_bone.angle_z = [radians(angle) for angle in values['angle_z']]
                swing_bone.angle_y = [radians(angle) for angle in values['angle_y']]

        # Keep what the chains use by name: the indices change when shapes go.
        kept = {(found['input'], i): values['collisions'] for found in result['chains']
                for i, values in enumerate(found['params'])}
        wanted = {_hash(name) for names in kept.values() for name in names}
        for found in result['chains']:
            for swing_bone in chains[indices[found['input']]].swing_bones:
                for i in range(len(swing_bone.collisions) - 1, -1, -1):
                    ref = swing_bone.collisions[i]
                    shapes = getattr(ssd, _SHAPES[ref.collision_type])
                    stays = (0 <= ref.collision_index < len(shapes)
                             and _hash(shapes[ref.collision_index].name) in wanted)
                    if not stays:
                        swing_bone.collisions.remove(i)
        _remove_unused_shapes(arm_data)

        master = operators.get_swing_mesh_master_collection(context, arm_obj).sub_swing_collection_props
        name_of = {_hash(name): name for name in result['names']}
        for shape in result['capsules']:
            new = ssd.capsules.add()
            new.name = name_of.get(_hash(shape['name']), shape['name'])
            new.start_bone_name, new.end_bone_name = (bone_of[_hash(bone)] for bone in shape['bones'])
            new.start_offset, new.end_offset = _to_blender(shape['start_offset']), _to_blender(shape['end_offset'])
            new.start_radius, new.end_radius = shape['start_radius'], shape['end_radius']
            operators._add_collision_preview(arm_obj, new, 'CAPSULE', len(ssd.capsules) - 1, master)
        for shape in result['ellipsoids']:
            new = ssd.ellipsoids.add()
            new.name = name_of.get(_hash(shape['name']), shape['name'])
            new.bone_name = bone_of[_hash(shape['bone'])]
            new.offset, new.rotation = _to_blender(shape['offset']), _to_blender(shape['rotation'])
            x, y, z = shape['scale']
            new.scale = (y, x, z)
            operators._add_collision_preview(arm_obj, new, 'ELLIPSOID', len(ssd.ellipsoids) - 1, master)

        shape_of = {}
        for kind, field in _SHAPES.items():
            for index, shape in enumerate(getattr(ssd, field)):
                shape_of.setdefault(_hash(shape.name), (kind, index))
        for found in result['chains']:
            for i, swing_bone in enumerate(chains[indices[found['input']]].swing_bones):
                swing_bone.collisions.clear()
                for name in kept.get((found['input'], i), ()):
                    if _hash(name) in shape_of:
                        ref = swing_bone.collisions.add()
                        ref.collision_type, ref.collision_index = shape_of[_hash(name)]
                swing_bone.active_collision_index = 0

        _apply_connections(arm_obj, [chains[indices[found['input']]] for found in result['chains']],
                           keep_links, result['connections'], bone_of, master)
    _order_chains(arm_data, [tuple(bone_of.get(_hash(bone), '') for bone in pair) for pair in result['order']])
    ssd.active_swing_bone_chain_index = max(0, chains.find(selected))


def _apply_connections(arm_obj, done, keep_links, connections, bone_of, master):
    ssd = arm_obj.data.sub_swing_data
    replaced = {bone.name for chain in done if chain.name not in keep_links for bone in chain.swing_bones}
    fixed = {bone.name for chain in done if chain.name in keep_links for bone in chain.swing_bones}
    for index in range(len(ssd.connections) - 1, -1, -1):
        ends = {ssd.connections[index].start_bone_name, ssd.connections[index].end_bone_name}
        if ends & replaced and not ends & fixed:
            _remove_connection(ssd, index)
    have = {frozenset((c.start_bone_name, c.end_bone_name)) for c in ssd.connections}
    for link in connections:
        names = [bone_of[_hash(bone)] for bone in link['bones']]
        ends = [arm_obj.data.bones[name] for name in names]
        if frozenset(names) in have or not all(bone.children for bone in ends):
            continue
        have.add(frozenset(names))
        new = ssd.connections.add()
        new.start_bone_name, new.end_bone_name = names
        new.radius, new.length = link['radius'], link['length']
        obj = create_meshes.make_connection_obj(' -> '.join(names), new.radius, *ends)
        new.blender_object = obj
        operators.parent_swing_child_to_parent_obj_armature_deform(
            arm_obj, obj, 'CONNECTION', len(ssd.connections) - 1)
        master.connections_collection.objects.link(obj)
        for name in names:
            operators.add_hash_to_param_labels(name.lower(), name.lower())


def chain_order(count, units, pairs):
    """Order of `count` chains so that the first of every pair comes before the second.

    `units[i]` is the number of the first chain connected to chain i: the game moves connected chains
    at once, so they stay together. Pairs that would close a circle are left out."""
    pairs = [(units[a], units[b]) for a, b in pairs]
    after = {}

    def reaches(start, end):
        open_, seen = [start], set()
        while open_:
            at = open_.pop()
            if at == end:
                return True
            if at not in seen:
                seen.add(at)
                open_.extend(after.get(at, ()))
        return False

    for a, b in pairs:
        if a != b and not reaches(b, a):
            after.setdefault(a, set()).add(b)
    if all(a < b for a, others in after.items() for b in others):
        return list(range(count))
    left = [i for i in range(count) if units[i] == i]
    order = []
    while left:
        blocked = {b for a in left for b in after.get(a, ())}
        unit = next((u for u in left if u not in blocked), left[0])
        left.remove(unit)
        order.extend(i for i in range(count) if units[i] == unit)
    return order


def _order_chains(arm_data, wanted):
    """The game moves chains in file order, so one that rests on another has to come later."""
    ssd = arm_data.sub_swing_data
    chains = ssd.swing_bone_chains
    owner = {bone.name: i for i, chain in enumerate(chains) for bone in chain.swing_bones}
    units = list(range(len(chains)))
    for link in ssd.connections:
        ends = [owner.get(link.start_bone_name), owner.get(link.end_bone_name)]
        if None not in ends:
            low, high = sorted(units[end] for end in ends)
            units = [low if unit == high else unit for unit in units]
    first = {chain.swing_bones[0].name: i for i, chain in reversed(list(enumerate(chains))) if len(chain.swing_bones)}
    pairs = [(first[a], first[b]) for a, b in wanted if a in first and b in first]
    # Chains that already rest on each other keep their order.
    hangs_on = {}
    for kind, fields in {'SPHERE': ('bone',), 'OVAL': ('start_bone_name', 'end_bone_name'), 'ELLIPSOID': ('bone_name',),
                         'CAPSULE': ('start_bone_name', 'end_bone_name'), 'PLANE': ('bone_name',)}.items():
        for index, shape in enumerate(getattr(ssd, _SHAPES[kind])):
            hangs_on[kind, index] = {owner[getattr(shape, field)] for field in fields if getattr(shape, field) in owner}
    current = set()
    for i, chain in enumerate(chains):
        for swing_bone in chain.swing_bones:
            for ref in swing_bone.collisions:
                for other in hangs_on.get((ref.collision_type, ref.collision_index), ()):
                    low, high = sorted((units[i], units[other]))
                    current.add((low, high))
    order = chain_order(len(chains), units, pairs + sorted(current))
    at = list(range(len(chains)))
    for target, chain in enumerate(order):
        index = at.index(chain)
        if index != target:
            chains.move(index, target)
            at.insert(target, at.pop(index))
    if order != sorted(order):
        for ci, chain in enumerate(chains):
            for bi, swing_bone in enumerate(chain.swing_bones):
                bone = arm_data.bones.get(swing_bone.name)
                if bone is not None:
                    bone.sub_swing_blender_bone_data.swing_bone_chain_index = ci
                    bone.sub_swing_blender_bone_data.swing_bone_index = bi
        operators._sync_linked_chain_indices(ssd)


def _active_group(ssd):
    index = ssd.active_swing_group_index
    return ssd.swing_groups[index] if 0 <= index < len(ssd.swing_groups) else None


def _move_chain_to_group(ssd, chain_name, group):
    for other in ssd.swing_groups:
        index = other.chains.find(chain_name)
        if index != -1:
            other.chains.remove(index)
            other.active_chain_index = max(0, min(other.active_chain_index, len(other.chains) - 1))
    group.chains.add().name = chain_name
    group.active_chain_index = len(group.chains) - 1


class _ArmaturePoll:
    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj is not None and obj.type == 'ARMATURE' and obj.mode != 'EDIT'


class SUB_OT_swing_group_add(Operator, _ArmaturePoll):
    bl_idname = 'sub.swing_group_add'
    bl_label = 'Add Swing Group'
    bl_description = 'Add a group; the chain selected in Swing Bone Chains is put in it and its type is detected'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        arm_data = context.object.data
        ssd = arm_data.sub_swing_data
        group = ssd.swing_groups.add()
        chains = ssd.swing_bone_chains
        chain = chains[ssd.active_swing_bone_chain_index] if 0 <= ssd.active_swing_bone_chain_index < len(chains) else None
        swing_type = 'CUSTOM'
        if chain is not None:
            first = arm_data.bones.get(chain.swing_bones[0].name) if len(chain.swing_bones) else None
            anchor = _anchor_bone(arm_data, first, swing_bone_names(arm_data))
            parent = anchor.name if anchor is not None else ''
            swing_type = detect_type(chain.name, chain.start_bone_name, parent)
        group.name = SWING_TYPES[swing_type].label.split(' /')[0]
        if chain is not None:
            _move_chain_to_group(ssd, chain.name, group)
        group.swing_type = swing_type
        ssd.active_swing_group_index = len(ssd.swing_groups) - 1
        return {'FINISHED'}


class SUB_OT_swing_group_remove(Operator, _ArmaturePoll):
    bl_idname = 'sub.swing_group_remove'
    bl_label = 'Remove Swing Group'
    bl_description = 'Remove the selected group. Its chains and their settings are kept'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ssd = context.object.data.sub_swing_data
        if _active_group(ssd) is None:
            return {'CANCELLED'}
        ssd.swing_groups.remove(ssd.active_swing_group_index)
        ssd.active_swing_group_index = max(0, min(ssd.active_swing_group_index, len(ssd.swing_groups) - 1))
        return {'FINISHED'}


class SUB_OT_swing_group_detect(Operator, _ArmaturePoll):
    bl_idname = 'sub.swing_group_detect'
    bl_label = 'Detect Groups'
    bl_description = ('Sort every chain that is not in a group yet into groups by what it looks like '
                      '(skirt, cape, hair, ...), from its name and the bone it hangs from')
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        added = detect_groups(context.object.data)
        self.report({'INFO'}, f'Sorted {added} chain(s) into groups' if added else 'Every chain is already in a group')
        return {'FINISHED'}


class SUB_OT_swing_group_chain_add(Operator, _ArmaturePoll):
    bl_idname = 'sub.swing_group_chain_add'
    bl_label = 'Add Chains to Group'
    bl_description = 'Move chains into the selected group (a chain belongs to one group)'
    bl_options = {'REGISTER', 'UNDO'}

    source: EnumProperty(items=(
        ('ACTIVE', 'Active Chain', 'The chain selected in Swing Bone Chains'),
        ('SELECTED', 'Selected Bones', 'Every chain with a selected bone in the viewport'),
    ), default='ACTIVE')

    def execute(self, context):
        arm_data = context.object.data
        ssd = arm_data.sub_swing_data
        group = _active_group(ssd)
        if group is None:
            self.report({'WARNING'}, 'Add a group first')
            return {'CANCELLED'}
        chains = ssd.swing_bone_chains
        if self.source == 'ACTIVE':
            index = ssd.active_swing_bone_chain_index
            picked = [chains[index]] if 0 <= index < len(chains) else []
        else:
            selected = {bone.name for bone in arm_data.bones if bone.select}
            picked = [chain for chain in chains if any(b.name in selected for b in chain.swing_bones)]
        picked = [chain for chain in picked if group.chains.find(chain.name) == -1]
        if not picked:
            self.report({'WARNING'}, 'No new chains to add')
            return {'CANCELLED'}
        for chain in picked:
            _move_chain_to_group(ssd, chain.name, group)
        return {'FINISHED'}


class SUB_OT_swing_group_chain_remove(Operator, _ArmaturePoll):
    bl_idname = 'sub.swing_group_chain_remove'
    bl_label = 'Remove Chain from Group'
    bl_description = 'Take the selected chain out of this group. The chain itself is kept'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        group = _active_group(context.object.data.sub_swing_data)
        if group is None or not 0 <= group.active_chain_index < len(group.chains):
            return {'CANCELLED'}
        group.chains.remove(group.active_chain_index)
        group.active_chain_index = max(0, min(group.active_chain_index, len(group.chains) - 1))
        return {'FINISHED'}


def verdict(group):
    """What a run did to one piece of cloth or hair, in words."""
    if group['skipped']:
        return f'Left alone: {group["skipped"]}'
    if group['kept']:
        return 'Left alone: found nothing clearly better'
    before, after = group['before'], group['after']
    if after is None:
        return 'No mesh follows these bones, so they only got vanilla values'
    if before is None:
        return 'Done. The old values could not be tested to compare'
    clean = 0.01
    if after['clipping'] < clean:
        return 'No clipping, like before' if before['clipping'] < clean else 'No clipping left'
    change = round((after['clipping'] / max(before['clipping'], 1e-4) - 1.0) * 100.0)
    if change <= -3:
        return f'{-change}% less clipping'
    if change >= 3:
        return f'{min(change, 999)}% more clipping, but better cover or movement'
    return 'As much clipping as before'


class SUB_OT_swing_auto_swing(BatchOperator, Operator):
    bl_idname = 'sub.swing_auto_swing'
    bl_label = 'Auto Swing'
    bl_description = ('Start each group from a similar vanilla fighter or from its own values, play the fighter\'s '
                      'animations, and fit physics, limits, collisions and connections until the cloth stays out of '
                      'the body. Groups that are already good are left alone')
    bl_options = {'REGISTER', 'UNDO'}

    scope: EnumProperty(name='Groups', items=(
        ('ALL', 'All Groups', 'Every included group'),
        ('ACTIVE', 'Selected Group', 'Only the group selected in the list'),
    ), default='ALL', options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        obj = context.object
        return (obj is not None and obj.type == 'ARMATURE' and obj.mode != 'EDIT'
                and len(obj.data.sub_swing_data.swing_bone_chains) > 0)

    def batch_steps(self, context):
        arm_obj = context.object
        ssd = arm_obj.data.sub_swing_data
        detected = not ssd.swing_groups and detect_groups(arm_obj.data) > 0
        # CANCELLED skips the undo push, so keep it for runs that changed nothing.
        unchanged = {'FINISHED'} if detected else {'CANCELLED'}
        only_group = None
        if self.scope == 'ACTIVE':
            if _active_group(ssd) is None:
                self.report({'WARNING'}, 'Select a group first')
                return unchanged
            only_group = ssd.active_swing_group_index
        try:
            with Progress(context, label='Auto Swing', cancellable=True, modal=True, cursor_badge=False) as progress:
                report = yield from run_steps(context, arm_obj, progress, only_group)
        except (NothingToSwing, swing_native.SwingPhysicsError) as error:
            self.report({'ERROR'}, str(error))
            return unchanged
        if report is None:
            self.report({'INFO'}, 'Auto Swing was cancelled')
            return unchanged
        groups = report['groups']
        alone = sum(bool(group['kept'] or group['skipped']) for group in groups)
        message = f'Set up {len(groups) - alone} of {len(groups)} group(s)'
        if report['animations']:
            message += f', tested with {report["animations"]} animation(s)'
        if alone:
            message += f'. {alone} left alone'
        if report['detached']:
            message += f'. Chain(s) without a parent bone: {", ".join(report["detached"])}'
        if not report['animations']:
            message += '. There was no animation to test with: import one, or set the model\'s animation folder'
        self.report({'INFO'} if report['animations'] else {'WARNING'}, message)
        return {'FINISHED'}


class SUB_OT_swing_auto_swing_show(Operator):
    bl_idname = 'sub.swing_auto_swing_show'
    bl_label = 'Show Clipping'
    bl_description = 'Load this animation and go to the moment with the most clipping left. Turn on Live Swing to see it'
    bl_options = {'REGISTER', 'UNDO'}

    animation: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    frame: IntProperty(options={'HIDDEN', 'SKIP_SAVE'})

    poll = _ArmaturePoll.__dict__['poll']

    def execute(self, context):
        arm_obj, scene = context.object, context.scene
        current = _current_animation(context, arm_obj)
        if current is not None and current[0] == self.animation:
            start = current[1]
        else:
            path = next((path for path in _animation_files(arm_obj) if path.stem.lower() == self.animation), None)
            if path is None:
                self.report({'WARNING'}, f'{self.animation} is not in the animation folder any more')
                return {'CANCELLED'}
            from ..anim.import_anim import import_model_anim
            start = scene.frame_start
            import_model_anim(context, str(path), True, True, True, start, arm_obj)
        # Start a little earlier, so that the cloth is moving when it gets there.
        scene.frame_set(max(start, start + self.frame - 20))
        return {'FINISHED'}
