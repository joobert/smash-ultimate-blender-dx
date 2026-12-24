"""Auto Swing: set up swing chain groups from vanilla presets, then fix where their mesh clips into the body."""
from dataclasses import dataclass, field
import math

import bpy
from bpy.props import EnumProperty, FloatProperty, IntProperty
from bpy.types import Operator
from mathutils import Vector
from mathutils.bvhtree import BVHTree
import numpy as np

from . import live_physics, operators, swing_native
from .swing_motion import motion_source
from ..core.progress import Progress
from ..model.tools import create_meshes
from .sub_swing_data import connection_rest_length
from .swing_types import SWING_TYPES, bone_values, detect_type, region_allows


AUTO_SUFFIX = '_auto'
_INFLUENCES = 8
# Vertices with at least this share of swing-bone weight are the swing-driven mesh (skirt, cape, hair...).
_CLOTH_SHARE = 0.5
# Vertices with less than this share are the other meshes the swing-driven mesh must not enter.
_BODY_SHARE = 0.05
# Penetration shallower than this (beyond how deep the vertex already sits at rest) is surface contact.
_CLIP_DEPTH = 0.05
# Shapes may grow to this multiple of the mesh fit while fixing remaining clipping.
_MAX_GROWTH = 1.5
# The rest pose is clip-free, so shapes shrink until the bones using them are clear at rest, but not below
# this share of the mesh fit; bones that would need a smaller shape don't use it.
_MIN_REST_SCALE = 0.6
# A swing bone's collision radius never exceeds this share of its length.
_MAX_RADIUS_SHARE = 0.75
_SAMPLES = (0.0, 0.25, 0.5, 0.75, 1.0)
# A bone within this angle of its X/Z limit is pinned there; limits apply after collisions and can undo them.
_PINNED = math.radians(0.5)
_LIMIT_STEP = math.radians(20.0)
_LIMIT_PROPS = ('angle_z', 'angle_y')
# Armature data property listing the connections Auto Swing made, as "start|end" pairs.
AUTO_CONNECTIONS = 'sub_auto_connections'
_MAX_CONNECTIONS = 2
_MIN_CONNECTION_RADIUS = 0.1
# Vanilla fighters use spheres for the torso and head, and capsules from joint to child joint for limbs.
_SPHERE_PARTS = ('hip', 'waist', 'pelvis', 'bust', 'spine', 'chest', 'head')
# Thickness of fitted shapes, as a percentile of the part's vertices: the thick end of vanilla's range
# (their leg capsules run 0.86-1.0x of this), which left the least clipping when tested on real rigs.
_LIMB_PERCENTILE = 95
# Torso and head spheres sit inside clothing/hair; a slightly tighter percentile avoids outlying hair,
# hood or crotch vertices inflating the sphere and swallowing swing bone roots at rest.
_SPHERE_PERCENTILE = 85
# Minimum centerline clearance for limb capsules; limb capsules never shrink below mesh fit (1.0).
_MIN_LIMB_CENTERLINE = 0.85
# Maximum stretch ratio allowed when relaxing a taut connection that pulls a clipping bone into the body
# (matches vanilla skirt/coat slack such as Zelda 1.37x, Ganon 1.31x, Peach 1.26x).
_MAX_CONNECTION_SLACK = 1.45
# Non-deform root/helper bone prefixes ignored when finding the nearest body bone for detached chains.
_ROOT_BONE_NAMES = frozenset(('trans', 'rot', 'object', 'object2', 'throw', 'legc'))


class NothingToSwing(ValueError):
    """Raised before Auto Swing changes anything."""


@dataclass
class Skin:
    names: tuple  # skeleton bone names, matching the solver order
    points: np.ndarray  # rest positions in armature space
    weights: np.ndarray  # (N, _INFLUENCES) normalized
    bones: np.ndarray  # (N, _INFLUENCES) indices into names
    cloth: np.ndarray  # vertex indices of the swing-driven mesh
    cloth_bone: np.ndarray  # dominant swing bone per cloth vertex
    body: np.ndarray  # bool mask of vertices on the other meshes
    body_triangles: np.ndarray
    triangle_owner: np.ndarray  # dominant non-swing bone per body triangle


@dataclass
class Fit:
    kind: str
    bone: str
    end_bone: str
    start: Vector
    end: Vector
    start_radius: float
    end_radius: float
    scale: float = 1.0
    max_scale: float = _MAX_GROWTH
    end_scale: float = 1.0
    end_max_scale: float = _MAX_GROWTH


@dataclass
class Clipping:
    frames: int = 0
    # (swing bone, body bone) -> {cloth vertex index: deepest penetration}
    contacts: dict = field(default_factory=dict)
    frame_counts: dict = field(default_factory=dict)
    # swing bone -> {(limit property, 0 low / 1 high): frames it clipped while pinned there}
    pinned: dict = field(default_factory=dict)
    # swing bone -> clipping vertices summed over frames
    amount: dict = field(default_factory=dict)
    # (start_bone, end_bone) -> frames the connection was taut while an endpoint bone clipped
    taut: dict = field(default_factory=dict)

    def total(self):
        return sum(self.amount.values())


@dataclass
class Report:
    created: int = 0
    assigned: int = 0
    widened: int = 0
    limits: int = 0
    physics: int = 0
    connections: int = 0
    lengths: int = 0
    grown: int = 0
    removed: int = 0
    tested_frames: int = 0
    clipping_before: int = -1
    clipping_frames: int = -1
    amount_before: int = 0
    amount: int = 0
    worst: tuple = ()
    detached: tuple = ()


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


def build_skin(arm_obj, objects, names, swing_names):
    index = {name: i for i, name in enumerate(names)}
    is_swing = np.array([name in swing_names for name in names] + [False])
    to_armature = arm_obj.matrix_world.inverted()
    points, weights, bones, triangles = [], [], [], []
    offset = 0
    for obj in objects:
        mesh = obj.data
        count = len(mesh.vertices)
        co = np.empty(count * 3, dtype=np.float64)
        mesh.vertices.foreach_get('co', co)
        transform = np.array(to_armature @ obj.matrix_world)
        points.append(co.reshape(-1, 3) @ transform[:3, :3].T + transform[:3, 3])
        group_bones = [index.get(group.name, -1) for group in obj.vertex_groups]
        w = np.zeros((count, _INFLUENCES))
        b = np.full((count, _INFLUENCES), len(names), dtype=np.int64)
        for vertex in mesh.vertices:
            influences = sorted(((element.weight, group_bones[element.group]) for element in vertex.groups
                                 if element.group < len(group_bones) and group_bones[element.group] >= 0
                                 and element.weight > 0.0), reverse=True)[:_INFLUENCES]
            for k, (weight, bone) in enumerate(influences):
                w[vertex.index, k], b[vertex.index, k] = weight, bone
        weights.append(w)
        bones.append(b)
        mesh.calc_loop_triangles()
        tris = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int64)
        mesh.loop_triangles.foreach_get('vertices', tris)
        triangles.append(tris.reshape(-1, 3) + offset)
        offset += count
    if not points:
        return None
    points, weights, bones = np.concatenate(points), np.concatenate(weights), np.concatenate(bones)
    triangles = np.concatenate(triangles)
    total = weights.sum(axis=1, keepdims=True)
    weights = np.divide(weights, total, out=np.zeros_like(weights), where=total > 0)
    swing_weight = np.where(is_swing[bones], weights, 0.0)
    share = swing_weight.sum(axis=1)
    rows = np.arange(len(points))
    cloth = np.flatnonzero(share >= _CLOTH_SHARE)
    body = (share < _BODY_SHARE) & (total[:, 0] > 0)
    body_owner = bones[rows, np.where(is_swing[bones], -1.0, weights).argmax(axis=1)]
    body_triangles = triangles[body[triangles].all(axis=1)]
    corner = body_owner[body_triangles]
    # A triangle belongs to the bone owning most of its corners (first corner on ties).
    owner = np.where(corner[:, 1] == corner[:, 2], corner[:, 1], corner[:, 0])
    return Skin(tuple(names), points, weights, bones, cloth,
                bones[cloth, swing_weight[cloth].argmax(axis=1)], body, body_triangles, owner)


class Poser:
    """Skin the meshes with the solver's game-space bone matrices, like Blender's armature modifier."""

    def __init__(self, arm_obj, skin):
        z_to_y, y_to_x, _, _ = live_physics._conv_matrices()
        self.left = np.linalg.inv(np.array(z_to_y, dtype=np.float64) @ np.array(arm_obj.matrix_world))
        self.right = np.linalg.inv(np.array(y_to_x, dtype=np.float64))
        rest = np.array([np.array(arm_obj.data.bones[name].matrix_local) for name in skin.names])
        # The extra identity row is where padding influences point.
        self.inverse_rest = np.concatenate((np.linalg.inv(rest), np.eye(4)[None]))
        self.skin = skin
        self.used = np.flatnonzero(skin.body)
        self.used = np.union1d(self.used, skin.cloth)
        self.homogeneous = np.concatenate((skin.points[self.used], np.ones((len(self.used), 1))), axis=1)

    def pose(self, matrices):
        game = matrices.reshape(-1, 4, 4).transpose(0, 2, 1).astype(np.float64)
        armature = np.concatenate((self.left @ game @ self.right, np.eye(4)[None]))
        deform = armature @ self.inverse_rest
        points = self.skin.points.copy()
        posed = np.zeros((len(self.used), 3))
        for k in range(_INFLUENCES):
            weight = self.skin.weights[self.used, k]
            if not weight.any():
                break
            moved = np.einsum('nij,nj->ni', deform[self.skin.bones[self.used, k]], self.homogeneous)[:, :3]
            posed += weight[:, None] * moved
        points[self.used] = posed
        return points


def _body_tree(skin, points):
    if not len(skin.body_triangles):
        return None
    return BVHTree.FromPolygons(points.tolist(), skin.body_triangles.tolist(), all_triangles=True)


def _depths(tree, points):
    """Depth of each point inside the body mesh (0 outside) and the triangle it is nearest to.

    Open mesh boundaries (like a leg mesh ending at the pelvis or a torso cut where cloth starts)
    produce false negative dot products for points outside in open air. Shooting a ray deeper in
    the inward direction verifies that the point actually sits inside an enclosed volume (hitting
    the opposite inner wall from inside) rather than behind an open rim.
    """
    depth = np.zeros(len(points))
    face = np.full(len(points), -1, dtype=np.int64)
    for i, point in enumerate(points.tolist()):
        point = Vector(point)
        location, normal, index, distance = tree.find_nearest(point)
        if location is None or (point - location).dot(normal) >= 0.0:
            continue
        inward = point - location
        if inward.length < 1e-6:
            continue
        inward.normalize()
        hit_loc, hit_normal, _, _ = tree.ray_cast(point + inward * 1e-4, inward)
        if hit_loc is not None and inward.dot(hit_normal) > 0.0:
            depth[i], face[i] = distance, index
    return depth, face


def _local_angles(matrices, animated, index, parent):
    """Swing angles (Z, Y) of a solved bone relative to its animated pose, the frame its limits use."""
    solved = matrices.reshape(-1, 4, 4).transpose(0, 2, 1)
    posed = animated.reshape(-1, 4, 4).transpose(0, 2, 1)
    if parent is None:
        delta = np.linalg.inv(posed[index]) @ solved[index]
    else:
        delta = np.linalg.inv(np.linalg.inv(posed[parent]) @ posed[index]) @ (np.linalg.inv(solved[parent]) @ solved[index])
    x = delta[:3, 0]
    return math.atan2(x[1], x[0]), math.atan2(x[2], x[0])


def find_clipping(context, arm_obj, skin, frames, progress=None, swing_bones=None):
    """Simulate the frames and record where the swing-driven mesh goes into the other meshes."""
    scene = context.scene
    names, definition = live_physics._skeleton(arm_obj)
    try:
        motion, blend, _, clip_frame, duration = motion_source(scene, arm_obj)
    except swing_native.SwingPhysicsError:
        motion, blend, clip_frame, duration = 0, None, (lambda frame: frame - frames[0]), float(len(frames))
    poser = Poser(arm_obj, skin)
    rest_tree = _body_tree(skin, skin.points)
    if rest_tree is None or not len(skin.cloth):
        return Clipping()
    result = Clipping()
    parents = {name: definition[i]['parent_index'] for i, name in enumerate(names)}
    index_of = {name: i for i, name in enumerate(names)}
    counted = np.ones(len(skin.cloth), dtype=bool)
    if swing_bones is not None:
        # Only mesh driven by the chains being worked on counts, including their end (_null) bones.
        def driven(index):
            while index is not None and index >= 0:
                if names[index] in swing_bones:
                    return True
                index = definition[index]['parent_index']
            return False
        owners = {int(bone): driven(int(bone)) for bone in np.unique(skin.cloth_bone)}
        counted = np.array([owners[int(bone)] for bone in skin.cloth_bone], dtype=bool)
    # Depth queries are the slow part, so only the counted cloth vertices are tested.
    tested = np.flatnonzero(counted)
    if not len(tested):
        return result
    # Layered clothing can already sit slightly inside another mesh at rest; only count deeper clipping.
    rest_depth = _depths(rest_tree, skin.points[skin.cloth[tested]])[0]
    conn_info = []
    for conn in arm_obj.data.sub_swing_data.connections:
        a, b = arm_obj.data.bones.get(conn.start_bone_name), arm_obj.data.bones.get(conn.end_bone_name)
        if a is not None and b is not None and a.children and b.children:
            ia, ib = index_of.get(a.children[0].name), index_of.get(b.children[0].name)
            if ia is not None and ib is not None and conn.length > 1e-4:
                conn_info.append((conn.start_bone_name, conn.end_bone_name, ia, ib, conn.length))
    z_to_y, y_to_x, _, _ = live_physics._conv_matrices()
    left = np.linalg.inv(np.array(z_to_y, dtype=np.float64) @ np.array(arm_obj.matrix_world))
    right = np.linalg.inv(np.array(y_to_x, dtype=np.float64))
    session = live_physics._create_session(arm_obj, definition, blend, None)
    original = (scene.frame_current, scene.frame_subframe)
    try:
        with live_physics.suspend(arm_obj):
            for number, frame in enumerate(frames):
                if progress is not None:
                    progress(number)
                scene.frame_set(frame)
                animated = live_physics._animated(context, arm_obj, names)
                mode = swing_native.SEEK if number == 0 else swing_native.STEP
                session.sample(animated, clip_frame(float(frame)), duration, motion, mode)
                matrices = session.pose(animated, 1.0, False)
                points = poser.pose(matrices)
                tree = _body_tree(skin, points)
                tested_depth, tested_face = _depths(tree, points[skin.cloth[tested]])
                tested_depth -= rest_depth
                # Indices stay positions in skin.cloth, which the stages below look vertices up by.
                depth = np.zeros(len(skin.cloth))
                face = np.full(len(skin.cloth), -1, dtype=np.int64)
                depth[tested], face[tested] = tested_depth, tested_face
                clipped = tested[(tested_depth > _CLIP_DEPTH) & (tested_face >= 0)]
                pairs = set()
                for i in clipped.tolist():
                    name = names[int(skin.cloth_bone[i])]
                    result.amount[name] = result.amount.get(name, 0) + 1
                    owner = int(skin.triangle_owner[face[i]])
                    if owner >= len(names):
                        continue
                    key = (names[int(skin.cloth_bone[i])], names[owner])
                    pairs.add(key)
                    vertices = result.contacts.setdefault(key, {})
                    vertices[i] = max(vertices.get(i, 0.0), float(depth[i]))
                for key in pairs:
                    result.frame_counts[key] = result.frame_counts.get(key, 0) + 1
                clipping_bones = {swing for swing, _ in pairs}
                for swing_name in sorted(clipping_bones):
                    swing_bone = (swing_bones or {}).get(swing_name, (None,))[0]
                    if swing_bone is None or swing_name not in index_of:
                        continue
                    angles = _local_angles(matrices, animated, index_of[swing_name], parents.get(swing_name))
                    pinned = result.pinned.setdefault(swing_name, {})
                    for prop, angle in zip(_LIMIT_PROPS, angles):
                        low, high = getattr(swing_bone, prop)
                        for side, bound in ((0, low), (1, high)):
                            if abs(angle - bound) <= _PINNED:
                                pinned[(prop, side)] = pinned.get((prop, side), 0) + 1
                if clipping_bones and conn_info:
                    game = matrices.reshape(-1, 4, 4).transpose(0, 2, 1).astype(np.float64)
                    armature = left @ game @ right
                    for sa, sb, ia, ib, clen in conn_info:
                        if sa in clipping_bones or sb in clipping_bones:
                            if float(np.linalg.norm(armature[ia, :3, 3] - armature[ib, :3, 3])) >= 0.96 * clen:
                                result.taut[(sa, sb)] = result.taut.get((sa, sb), 0) + 1
                result.frames += bool(pairs)
    finally:
        session.close()
        scene.frame_set(original[0], subframe=original[1])
    return result


def _tip(bone):
    return bone.children[0].head_local if bone.children else bone.tail_local


def _segment_distance(point, start, end):
    axis = end - start
    length_sq = axis.length_squared
    t = 0.0 if length_sq < 1e-12 else max(0.0, min(1.0, (point - start).dot(axis) / length_sq))
    return (point - (start + axis * t)).length, t


def fit_shape(arm_data, bone_name, points, swing_names, margin):
    """Shapes built like vanilla ones: a sphere for torso parts, a joint-to-joint capsule for limbs."""
    bone = arm_data.bones[bone_name]
    head = bone.head_local
    if any(part in bone_name.lower() for part in _SPHERE_PARTS) or len(points) < 3:
        center = Vector(points.mean(axis=0)) if len(points) else Vector(head)
        distance = np.linalg.norm(points - np.array(center), axis=1)
        radius = float(np.percentile(distance, _SPHERE_PERCENTILE)) + margin if len(points) else margin
        return Fit('SPHERE', bone.name, bone.name, center, center, radius, radius)
    centered = points - points.mean(axis=0)
    axis = Vector(np.linalg.svd(centered, full_matrices=False)[2][0]) if len(points) >= 3 else Vector((0, 0, 1))
    children = [child for child in bone.children
                if child.name not in swing_names and (child.head_local - head).length > 1e-4]
    preferred = [child for child in children if not child.name.startswith('H_')] or children

    def alignment(child):
        direction = (child.head_local - head).normalized()
        return abs(direction.dot(axis)), (child.head_local - head).length, child.name

    end_bone = max(preferred, key=alignment, default=None)
    if end_bone is not None and alignment(end_bone)[0] >= 0.7:
        start, end = Vector(head), Vector(end_bone.head_local)
        joint_start, direction = np.array(start), np.array(end - start)
        t = np.clip((points - joint_start) @ direction / (direction @ direction), 0.0, 1.0)
        radial = np.linalg.norm(points - (joint_start + t[:, None] * direction), axis=1)
        overall = float(np.percentile(radial, _LIMB_PERCENTILE))

        def thickness(mask):
            return float(np.percentile(radial[mask], _LIMB_PERCENTILE)) if mask.any() else overall
        return Fit('CAPSULE', bone.name, end_bone.name, start, end,
                   thickness(t <= 0.5) + margin, thickness(t > 0.5) + margin)
    center = Vector(points.mean(axis=0))
    radius = float(np.percentile(np.linalg.norm(points - np.array(center), axis=1), _SPHERE_PERCENTILE)) + margin
    return Fit('SPHERE', bone.name, bone.name, center, center, radius, radius)


def _shape_reach(fit, point):
    distance, t = _segment_distance(point, fit.start, fit.end)
    if fit.kind == 'CAPSULE':
        r0, r1 = fit.start_radius * fit.scale, fit.end_radius * fit.end_scale
        return distance, r0 + (r1 - r0) * t
    return distance, fit.start_radius * fit.scale


def _bone_radius(swing_bone, t):
    size = swing_bone.collision_size
    return size[0] + (size[1] - size[0]) * t


def rest_clearance(fit, swing_bone, bone):
    """Largest shape scale that leaves this swing bone (with its radius) clear of the shape at rest."""
    scale = math.inf
    for t in _SAMPLES:
        distance, shape_t = _segment_distance(bone.head_local.lerp(_tip(bone), t), fit.start, fit.end)
        radius = fit.start_radius + (fit.end_radius - fit.start_radius) * shape_t
        if radius > 1e-6:
            scale = min(scale, (distance - _bone_radius(swing_bone, t)) / radius)
    return scale


def _centerline_clearance(fit, bone):
    """Largest shape scale (overall, start half, end half) that leaves this bone's centerline clear at rest."""
    overall, start_half, end_half = math.inf, math.inf, math.inf
    for t in _SAMPLES:
        distance, shape_t = _segment_distance(bone.head_local.lerp(_tip(bone), t), fit.start, fit.end)
        radius = fit.start_radius + (fit.end_radius - fit.start_radius) * shape_t
        if radius > 1e-6:
            scale = distance / radius
            overall = min(overall, scale)
            if shape_t <= 0.5:
                start_half = min(start_half, scale)
            else:
                end_half = min(end_half, scale)
    return overall, start_half, end_half


def write_radii(shape, fit):
    if fit.kind == 'CAPSULE':
        shape.start_radius, shape.end_radius = fit.start_radius * fit.scale, fit.end_radius * fit.end_scale
    else:
        shape.radius = fit.start_radius * fit.scale


def apply_fit(context, arm_obj, fit, name=None):
    """Create or update the auto shape for a body bone; returns (type, index, created)."""
    ssd = arm_obj.data.sub_swing_data
    bones = arm_obj.data.bones
    name = name or f'{fit.bone.lower()}{AUTO_SUFFIX}'
    collection = ssd.capsules if fit.kind == 'CAPSULE' else ssd.spheres
    other = ssd.spheres if fit.kind == 'CAPSULE' else ssd.capsules
    if other.find(name) != -1:
        # The part changed shape type since the last run; rename the old one so it is cleaned up as unused.
        other[other.find(name)].name = operators._unique_collision_name(ssd, f'{fit.bone.lower()}_old{AUTO_SUFFIX}')
    index = collection.find(name)
    created = index == -1
    shape = collection.add() if created else collection[index]
    if created:
        shape.name = name
        index = len(collection) - 1
    if fit.kind == 'CAPSULE':
        shape.start_bone_name, shape.end_bone_name = fit.bone, fit.end_bone
        shape.start_offset = bones[fit.bone].matrix_local.inverted() @ fit.start
        shape.end_offset = bones[fit.end_bone].matrix_local.inverted() @ fit.end
    else:
        shape.bone = fit.bone
        shape.offset = bones[fit.bone].matrix_local.inverted() @ fit.start
    write_radii(shape, fit)
    if shape.blender_object is None:
        if fit.kind == 'CAPSULE':
            obj = create_meshes.make_capsule_object(
                shape.name, shape.start_radius, shape.end_radius, Vector(shape.start_offset),
                Vector(shape.end_offset), bones[fit.bone], bones[fit.end_bone])
        else:
            obj = create_meshes.make_sphere_object_2(shape.name, shape.radius, shape.offset, bones[fit.bone])
        shape.blender_object = obj
        operators.parent_swing_child_to_parent_obj_armature_deform(arm_obj, obj, fit.kind, index)
        master = operators.get_swing_mesh_master_collection(context, arm_obj).sub_swing_collection_props
        target = master.capsules_collection if fit.kind == 'CAPSULE' else master.spheres_collection
        target.objects.link(obj)
    for label in {shape.name, fit.bone.lower(), fit.end_bone.lower()}:
        operators.add_hash_to_param_labels(label, label)
    return fit.kind, index, created


def _is_auto(shape):
    return shape.name.endswith(AUTO_SUFFIX)


def clear_auto_assignments(ssd, chain_indices):
    """Drop earlier Auto Swing assignments so a rerun replaces them instead of piling up."""
    for chain_index in chain_indices:
        for swing_bone in ssd.swing_bone_chains[chain_index].swing_bones:
            for i in range(len(swing_bone.collisions) - 1, -1, -1):
                ref = swing_bone.collisions[i]
                shapes = {'CAPSULE': ssd.capsules, 'SPHERE': ssd.spheres}.get(ref.collision_type)
                if shapes is not None and 0 <= ref.collision_index < len(shapes) and _is_auto(shapes[ref.collision_index]):
                    swing_bone.collisions.remove(i)
            swing_bone.active_collision_index = max(0, min(swing_bone.active_collision_index, len(swing_bone.collisions) - 1))


def remove_unused_auto_shapes(ssd):
    used = {(ref.collision_type, ref.collision_index) for chain in ssd.swing_bone_chains
            for swing_bone in chain.swing_bones for ref in swing_bone.collisions}
    removed = 0
    for kind, collection, active in (('CAPSULE', ssd.capsules, 'active_capsule_index'),
                                     ('SPHERE', ssd.spheres, 'active_sphere_index')):
        for index in range(len(collection) - 1, -1, -1):
            if _is_auto(collection[index]) and (kind, index) not in used:
                operators._remove_preview_object(collection[index].blender_object)
                setattr(ssd, active, index)
                operators.remove_active_collision_from_collection(kind, ssd)
                removed += 1
    return removed


def chain_neighbors(arm_data, chain_indices):
    """Pairs of chain indices that sit side by side (like skirt panels), from their rest root positions."""
    ssd = arm_data.sub_swing_data
    members = []
    for index in chain_indices:
        chain = ssd.swing_bone_chains[index]
        first = arm_data.bones.get(chain.swing_bones[0].name) if len(chain.swing_bones) else None
        if first is not None:
            members.append((index, first.head_local))
    pairs = set()
    for members in ([members] if len(members) >= 2 else []):
        center = sum((head for _, head in members), Vector()) / len(members)
        ring = sorted(members, key=lambda item: (math.atan2(item[1].y - center.y, item[1].x - center.x), item[0]))
        steps = [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring) if len(ring) > 2 else 1)]
        gaps = sorted((a[1] - b[1]).length for a, b in steps)
        typical = gaps[len(gaps) // 2]
        for a, b in steps:
            # A much wider gap is an opening (like the front of a cape), not neighbouring panels.
            if (a[1] - b[1]).length <= 2.0 * typical:
                pairs.add((min(a[0], b[0]), max(a[0], b[0])))
    return sorted(pairs)


def _auto_connection_pairs(arm_data):
    return [tuple(item.split('|', 1)) for item in arm_data.get(AUTO_CONNECTIONS, ()) if '|' in item]


def _remove_connection(ssd, index):
    operators._remove_preview_object(ssd.connections[index].blender_object)
    ssd.connections.remove(index)
    operators._sync_linked_shape_indices(ssd.connections)
    ssd.active_connection_index = max(0, min(ssd.active_connection_index, len(ssd.connections) - 1))


def clear_auto_connections(arm_data, bone_names):
    """Remove connections an earlier run made between these bones, so a rerun replaces them."""
    ssd = arm_data.sub_swing_data
    made = set(_auto_connection_pairs(arm_data))
    for index in range(len(ssd.connections) - 1, -1, -1):
        pair = (ssd.connections[index].start_bone_name, ssd.connections[index].end_bone_name)
        if pair in made and (pair[0] in bone_names or pair[1] in bone_names):
            _remove_connection(ssd, index)
            made.discard(pair)
    arm_data[AUTO_CONNECTIONS] = [f'{a}|{b}' for a, b in sorted(made)]


def add_auto_connection(context, arm_obj, start_name, end_name, radius):
    ssd = arm_obj.data.sub_swing_data
    result = bpy.ops.sub.swing_data_connection_add(
        start_bone_name=start_name, end_bone_name=end_name, radius=radius,
        length=connection_rest_length(arm_obj.data, start_name, end_name))
    if result != {'FINISHED'}:
        return None
    arm_obj.data[AUTO_CONNECTIONS] = list(arm_obj.data.get(AUTO_CONNECTIONS, ())) + [f'{start_name}|{end_name}']
    return ssd.connections[len(ssd.connections) - 1]


# Positive angle_z swings toward the Smash bone's +Y (Blender bone -X); positive angle_y toward +Z.
_OUTWARD_AXES = (('angle_z', 1.0, Vector((-1.0, 0.0, 0.0))), ('angle_z', -1.0, Vector((1.0, 0.0, 0.0))),
                 ('angle_y', 1.0, Vector((0.0, 0.0, 1.0))), ('angle_y', -1.0, Vector((0.0, 0.0, -1.0))))


def outward_axis(bone, center, flat):
    """Which limit, and which side of it, swings this bone away from the body center."""
    outward = bone.head_local - center
    if flat:
        outward.z = 0.0
    if outward.length < 1e-4:
        return 'angle_z', 1.0
    outward.normalize()
    rotation = bone.matrix_local.to_3x3()
    prop, sign, _ = max(_OUTWARD_AXES, key=lambda item: ((rotation @ item[2]).dot(outward), item[0], item[1]))
    return prop, sign


def outward_components(bone, center, flat):
    """Normalized (dz, dy) components of the away-from-body direction in the bone's (angle_z, angle_y) plane."""
    outward = bone.head_local - center
    if flat:
        outward.z = 0.0
    if outward.length < 1e-4:
        return 1.0, 0.0
    outward.normalize()
    rotation = bone.matrix_local.to_3x3()
    dz = (rotation @ Vector((-1.0, 0.0, 0.0))).dot(outward)
    dy = (rotation @ Vector((0.0, 0.0, 1.0))).dot(outward)
    mag = math.hypot(dz, dy)
    if mag < 1e-4:
        return 1.0, 0.0
    return dz / mag, dy / mag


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


def group_center(arm_data, chain_indices):
    """The point a group hangs around: the bones its chains hang from (Hip for skirts, Head for hair)."""
    ssd = arm_data.sub_swing_data
    swing_names = swing_bone_names(arm_data)
    points = []
    for index in chain_indices:
        chain = ssd.swing_bone_chains[index]
        first = arm_data.bones.get(chain.swing_bones[0].name) if len(chain.swing_bones) else None
        if first is not None:
            anchor = _anchor_bone(arm_data, first, swing_names)
            points.append(anchor.head_local if anchor is not None else first.head_local)
    return sum(points, Vector()) / len(points) if points else Vector()


def apply_vanilla_physics(arm_data, chain, swing_type, center):
    """Set every bone of the chain from the vanilla preset, with limits turned to face away from the body."""
    flat = SWING_TYPES[swing_type].flat
    count = len(chain.swing_bones)
    for position, swing_bone in enumerate(chain.swing_bones):
        values = bone_values(swing_type, position, count)
        for name in ('air_resistance', 'water_resistance', 'friction_rate', 'goal_strength', 'inertial_mass',
                     'local_gravity', 'fall_speed_scale', 'wind_affect'):
            setattr(swing_bone, name, getattr(values, name))
        swing_bone.ground_hit = values.ground_hit
        swing_bone.collision_size = values.collision_size
        inward, outward = (math.radians(angle) for angle in values.angle_z)
        sideways = tuple(math.radians(angle) for angle in values.angle_y)
        bone = arm_data.bones.get(swing_bone.name)
        dz, dy = outward_components(bone, center, flat) if bone is not None else (1.0, 0.0)

        def axis_limits(component):
            if component > 0.25:
                return (inward, outward)
            if component < -0.25:
                return (-outward, -inward)
            return sideways

        swing_bone.angle_z = axis_limits(dz)
        swing_bone.angle_y = axis_limits(dy)


def connect_ring(context, arm_obj, chain_indices, radius, report):
    """Connect neighbouring chains bone by bone at their rest distance, like vanilla skirts and capes."""
    arm_data = arm_obj.data
    ssd = arm_data.sub_swing_data
    for a, b in chain_neighbors(arm_data, chain_indices):
        chain_a, chain_b = ssd.swing_bone_chains[a], ssd.swing_bone_chains[b]
        for bone_a, bone_b in zip(chain_a.swing_bones, chain_b.swing_bones):
            existing = next((c for c in ssd.connections
                             if {c.start_bone_name, c.end_bone_name} == {bone_a.name, bone_b.name}), None)
            rest = connection_rest_length(arm_data, bone_a.name, bone_b.name)
            if not rest:
                continue
            if existing is not None:
                # Shorter than the rest distance pulls the chains together, into the body.
                if existing.length < rest - 1e-3:
                    existing.length = rest
                    report.lengths += 1
                continue
            if add_auto_connection(context, arm_obj, bone_a.name, bone_b.name, min(radius, 0.15 * rest)) is not None:
                report.connections += 1


def chain_groups(ssd, only_group=None):
    """{chain index: group} for the enabled groups (or just one), in group order."""
    index_of = {chain.name: i for i, chain in enumerate(ssd.swing_bone_chains)}
    result = {}
    for group_index, group in enumerate(ssd.swing_groups):
        if only_group is not None and group_index != only_group:
            continue
        if only_group is None and not group.enabled:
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


def _snapshot(ssd):
    bones = {swing_bone.name: (tuple(swing_bone.collision_size), tuple(swing_bone.angle_y), tuple(swing_bone.angle_z),
                               [(ref.collision_type, ref.collision_index) for ref in swing_bone.collisions])
             for chain in ssd.swing_bone_chains for swing_bone in chain.swing_bones}
    capsules = {shape.name: (shape.start_radius, shape.end_radius) for shape in ssd.capsules if _is_auto(shape)}
    spheres = {shape.name: shape.radius for shape in ssd.spheres if _is_auto(shape)}
    connections = {(c.start_bone_name, c.end_bone_name): (c.radius, c.length) for c in ssd.connections}
    return bones, capsules, spheres, connections


def _restore(ssd, snapshot):
    bones, capsules, spheres, connections = snapshot
    arm_data = ssd.id_data
    for index in range(len(ssd.connections) - 1, -1, -1):
        pair = (ssd.connections[index].start_bone_name, ssd.connections[index].end_bone_name)
        if pair not in connections:
            _remove_connection(ssd, index)
            arm_data[AUTO_CONNECTIONS] = [item for item in arm_data.get(AUTO_CONNECTIONS, ()) if item != '|'.join(pair)]
        else:
            ssd.connections[index].radius, ssd.connections[index].length = connections[pair]
    for chain in ssd.swing_bone_chains:
        for swing_bone in chain.swing_bones:
            if swing_bone.name not in bones:
                continue
            swing_bone.collision_size, swing_bone.angle_y, swing_bone.angle_z, refs = bones[swing_bone.name]
            swing_bone.collisions.clear()
            for kind, index in refs:
                ref = swing_bone.collisions.add()
                ref.collision_type, ref.collision_index = kind, index
            swing_bone.active_collision_index = 0
    for shape in ssd.capsules:
        if shape.name in capsules:
            shape.start_radius, shape.end_radius = capsules[shape.name]
    for shape in ssd.spheres:
        if shape.name in spheres:
            shape.radius = spheres[shape.name]


def auto_swing(context, arm_obj, margin=0.05, passes=4, frames=None, progress=None, only_group=None):
    arm_data = arm_obj.data
    ssd = arm_data.sub_swing_data
    groups = chain_groups(ssd, only_group)
    if not groups:
        raise NothingToSwing('No swing chains are in an included Auto Swing group')
    swing_names = swing_bone_names(arm_data)
    names, _ = live_physics._skeleton(arm_obj)
    skin = build_skin(arm_obj, mesh_objects(context.scene, arm_obj), names, swing_names)
    if skin is None or not len(skin.cloth):
        raise NothingToSwing('No visible mesh is weighted to the swing bones')
    if frames is None:
        start, end = live_physics._playback_range(context.scene)
        frames = list(range(start, end + 1))
    report = Report(tested_frames=len(frames))
    swing_bones = {swing_bone.name: (swing_bone, arm_data.bones.get(swing_bone.name))
                   for chain_index in groups for swing_bone in ssd.swing_bone_chains[chain_index].swing_bones}
    swing_type_of = {swing_bone.name: groups[chain_index].swing_type
                     for chain_index in groups for swing_bone in ssd.swing_bone_chains[chain_index].swing_bones}
    detached = []
    for chain_index in sorted(groups):
        chain = ssd.swing_bone_chains[chain_index]
        first = arm_data.bones.get(chain.swing_bones[0].name) if len(chain.swing_bones) else None
        if first is not None and first.parent is None:
            detached.append(chain.swing_bones[0].name)
    report.detached = tuple(detached)
    # The solver only pushes a bone's tip, so the bones above it must keep its root out of the shape.
    above = {}
    chain_avg_length = {}
    for chain in ssd.swing_bone_chains:
        chain_names = [swing_bone.name for swing_bone in chain.swing_bones]
        lengths = [(_tip(arm_data.bones[n]) - arm_data.bones[n].head_local).length
                   for n in chain_names if n in arm_data.bones]
        avg_len = sum(lengths) / len(lengths) if lengths else 0.0
        for pos_idx, name in enumerate(chain_names):
            above[name] = chain_names[:pos_idx][::-1]
            chain_avg_length[name] = avg_len
    clear_auto_assignments(ssd, sorted(groups))
    clear_auto_connections(arm_data, set(swing_bones))
    members = {}
    for chain_index, group in groups.items():
        members.setdefault(id(group), (group, []))[1].append(chain_index)
    neighbors = {}
    bone_center = {}
    for group, chain_indices in members.values():
        center = group_center(arm_data, chain_indices)
        flat = SWING_TYPES[group.swing_type].flat
        for chain_index in chain_indices:
            for swing_bone in ssd.swing_bone_chains[chain_index].swing_bones:
                bone_center[swing_bone.name] = (center, flat)
        if group.use_vanilla_physics and group.swing_type != 'CUSTOM':
            for chain_index in chain_indices:
                apply_vanilla_physics(arm_data, ssd.swing_bone_chains[chain_index], group.swing_type, center)
                report.physics += 1
        if group.connect_chains:
            connect_ring(context, arm_obj, chain_indices, SWING_TYPES[group.swing_type].connection_radius, report)
            for a, b in chain_neighbors(arm_data, chain_indices):
                neighbors.setdefault(a, []).append(b)
                neighbors.setdefault(b, []).append(a)
    position = {swing_bone.name: (chain_index, bone_index)
                for chain_index, chain in enumerate(ssd.swing_bone_chains)
                for bone_index, swing_bone in enumerate(chain.swing_bones)}

    def link_count(name):
        return sum(name in (c.start_bone_name, c.end_bone_name) for c in ssd.connections)

    def find_connection(a, b):
        return next((c for c in ssd.connections if {c.start_bone_name, c.end_bone_name} == {a, b}), None)

    fits, shapes = {}, {}
    index_of = {name: i for i, name in enumerate(names)}

    def fit_for(body_bone):
        if body_bone not in fits:
            owner = index_of[body_bone]
            vertices = np.unique(skin.body_triangles[skin.triangle_owner == owner])
            fits[body_bone] = fit_shape(arm_data, body_bone, skin.points[vertices], swing_names, margin)
        return fits[body_bone]

    def sync_radii(body_bone):
        if body_bone in shapes:
            kind, index = shapes[body_bone]
            write_radii((ssd.capsules if kind == 'CAPSULE' else ssd.spheres)[index], fits[body_bone])

    def shape_for(body_bone):
        if body_bone not in shapes:
            kind, index, created = apply_fit(context, arm_obj, fit_for(body_bone))
            shapes[body_bone] = (kind, index)
            report.created += created
        return shapes[body_bone]

    def assigned(swing_bone, shape):
        return any((ref.collision_type, ref.collision_index) == shape for ref in swing_bone.collisions)

    def rest_gap(fit, swing_bone, bone):
        """Smallest gap between the bone (with its collision size) and the shape at rest."""
        return min(_shape_reach(fit, bone.head_local.lerp(_tip(bone), t))[0]
                   - _shape_reach(fit, bone.head_local.lerp(_tip(bone), t))[1] - _bone_radius(swing_bone, t)
                   for t in _SAMPLES)

    def pre_assign():
        """Like vanilla, give bones the nearby body shapes up front, so motions the test animation lacks are covered."""
        owners = np.bincount(skin.triangle_owner, minlength=len(names) + 1)
        parts = [name for i, name in enumerate(names) if owners[i] >= 8 and name not in swing_names]
        for swing_name, (swing_bone, bone) in sorted(swing_bones.items()):
            reach = SWING_TYPES[swing_type_of[swing_name]].reach
            if bone is None or reach <= 0.0:
                continue
            length = max((_tip(bone) - bone.head_local).length, chain_avg_length.get(swing_name, 0.0))
            for body_name in parts:
                if not region_allows(swing_type_of[swing_name], body_name):
                    continue
                fit = fit_for(body_name)
                clearance = rest_clearance(fit, swing_bone, bone)
                if fit.kind == 'SPHERE':
                    # Vanilla almost never gives a bone a shape it already sits inside.
                    if clearance < _MIN_REST_SCALE or rest_gap(fit, swing_bone, bone) > reach * length:
                        continue
                    fit.max_scale = min(fit.max_scale, clearance)
                    if fit.scale > fit.max_scale:
                        fit.scale = fit.max_scale
                else:
                    overall, start_half, end_half = _centerline_clearance(fit, bone)
                    if overall < _MIN_LIMB_CENTERLINE or clearance < 0.45 or rest_gap(fit, swing_bone, bone) > reach * length:
                        continue
                    # Never shrink limb capsules below mesh fit (1.0); track each end's growth room separately.
                    fit.max_scale = min(fit.max_scale, max(1.0, start_half))
                    fit.end_max_scale = min(fit.end_max_scale, max(1.0, end_half))
                shape = shape_for(body_name)
                sync_radii(body_name)
                if not assigned(swing_bone, shape):
                    report.assigned += operators.add_collision_to_bones([swing_bone], *shape)

    pre_assign()

    eval_count = 0
    progress_cap = len(frames) * (passes + 1)

    def evaluate():
        nonlocal eval_count
        offset = eval_count * len(frames)
        eval_count += 1
        cb = None if progress is None else (lambda number: progress(min(offset + number, progress_cap)))
        return find_clipping(context, arm_obj, skin, frames, cb, swing_bones)

    def capture_state():
        fit_state = {name: (fit.scale, fit.max_scale, fit.end_scale, fit.end_max_scale)
                     for name, fit in fits.items()}
        counts = {key: getattr(report, key)
                  for key in ('assigned', 'widened', 'limits', 'grown', 'connections', 'lengths')}
        return _snapshot(ssd), fit_state, counts

    def restore_state(state):
        snap, fit_state, counts = state
        _restore(ssd, snap)
        for name, (s0, m0, s1, m1) in fit_state.items():
            if name in fits:
                fits[name].scale, fits[name].max_scale = s0, m0
                fits[name].end_scale, fits[name].end_max_scale = s1, m1
        for key, value in counts.items():
            setattr(report, key, value)

    def score(clipping):
        return (clipping.total(), clipping.frames)

    def stage_assign(clipping):
        changed = False
        for (swing_name, body_name), _vertices in sorted(clipping.contacts.items()):
            swing_bone, bone = swing_bones.get(swing_name, (None, None))
            if swing_bone is None or bone is None or not region_allows(swing_type_of[swing_name], body_name):
                continue
            fit = fit_for(body_name)
            if fit.kind == 'SPHERE':
                clearance = rest_clearance(fit, swing_bone, bone)
                if clearance < _MIN_REST_SCALE:
                    continue
                fit.max_scale = min(fit.max_scale, clearance)
                if fit.scale > fit.max_scale:
                    fit.scale = fit.max_scale
            else:
                overall, start_half, end_half = _centerline_clearance(fit, bone)
                if overall < _MIN_LIMB_CENTERLINE:
                    continue
                fit.max_scale = min(fit.max_scale, max(1.0, start_half))
                fit.end_max_scale = min(fit.end_max_scale, max(1.0, end_half))
            shape = shape_for(body_name)
            sync_radii(body_name)
            if not assigned(swing_bone, shape):
                report.assigned += operators.add_collision_to_bones([swing_bone], *shape)
                changed = True
            for upper_name in above.get(swing_name, ()):
                upper, upper_bone = swing_bones[upper_name]
                if upper_bone is None or assigned(upper, shape):
                    continue
                if fit.kind == 'SPHERE':
                    upper_scale = rest_clearance(fit, upper, upper_bone)
                    if upper_scale < _MIN_REST_SCALE:
                        break
                    fit.max_scale = min(fit.max_scale, upper_scale)
                    if fit.scale > fit.max_scale:
                        fit.scale = fit.max_scale
                        sync_radii(body_name)
                elif _centerline_clearance(fit, upper_bone)[0] < _MIN_LIMB_CENTERLINE:
                    break
                report.assigned += operators.add_collision_to_bones([upper], *shape)
                changed = True
        return changed

    def stage_clamp_inward(clipping):
        """Clamp wide-open skirt/coat limits that let bones invert inside the body or flip upside-down."""
        changed = False
        clamped_bones = set()
        for swing_name, _body_name in sorted(clipping.contacts):
            if swing_name not in swing_bones or swing_type_of.get(swing_name) not in ('SKIRT', 'COAT', 'SHIRTTAIL'):
                continue
            chain_index, bone_index = position[swing_name]
            chain = ssd.swing_bone_chains[chain_index]
            for pos in range(bone_index + 1):
                member = chain.swing_bones[pos]
                if member.name in clamped_bones:
                    continue
                bone = arm_data.bones.get(member.name)
                if bone is None:
                    continue
                center, flat = bone_center.get(member.name, (Vector(), True))
                dz, dy = outward_components(bone, center, flat)
                in_thresh = math.radians(25.0) if pos == bone_index else math.radians(45.0)
                in_target = math.radians(10.0)
                out_thresh = math.radians(135.0)
                out_cap = math.radians(75.0 if pos == 0 else 100.0)
                bone_changed = False
                for prop, comp in (('angle_z', dz), ('angle_y', dy)):
                    if abs(comp) <= 0.25:
                        continue
                    low, high = getattr(member, prop)
                    if comp > 0.25:
                        if low < -in_thresh:
                            low = -in_target
                            bone_changed = True
                        if high > out_thresh:
                            high = out_cap
                            bone_changed = True
                    else:
                        if high > in_thresh:
                            high = in_target
                            bone_changed = True
                        if low < -out_thresh:
                            low = -out_cap
                            bone_changed = True
                    if bone_changed:
                        setattr(member, prop, (low, high))
                if bone_changed:
                    clamped_bones.add(member.name)
                    report.limits += 1
                    changed = True
        return changed

    def stage_limits(clipping):
        """Open pinned outward or sideways limits, never inward toward the body; keep per-bone wins."""
        nonlocal cur_clipping
        before_state = capture_state()
        before_score = score(clipping)
        trials = {}
        leg_clipping = {swing for swing, body in clipping.contacts
                        if any(part in body.lower() for part in ('leg', 'thigh'))}
        for swing_name, pushed in sorted(clipping.pinned.items()):
            if swing_name not in swing_bones:
                continue
            swing_bone, bone = swing_bones[swing_name]
            if bone is None or not any(ref.collision_type in ('CAPSULE', 'SPHERE') for ref in swing_bone.collisions):
                continue
            center, flat = bone_center.get(swing_name, (Vector(), True))
            dz, dy = outward_components(bone, center, flat)
            is_skirt = swing_type_of.get(swing_name) in ('SKIRT', 'COAT', 'SHIRTTAIL')
            is_root = position[swing_name][1] == 0
            old = {prop: tuple(getattr(swing_bone, prop)) for prop in _LIMIT_PROPS}
            for (prop, side), _ in sorted(pushed.items()):
                comp = dz if prop == 'angle_z' else dy
                signed = comp if side == 1 else -comp
                # Never open limits inward toward the body/legs.
                if signed < -0.25:
                    continue
                low, high = getattr(swing_bone, prop)
                if signed > 0.25:
                    step = math.radians(35.0)
                    cap = math.radians(75.0) if (is_skirt and is_root) else (math.radians(120.0) if is_skirt else math.radians(150.0))
                else:
                    # Keep sideways limits tight on skirt chains hitting legs so they lift over instead of splitting.
                    step = _LIMIT_STEP
                    cap = math.radians(25.0) if (is_skirt and swing_name in leg_clipping) else math.radians(90.0)
                if side == 0:
                    low = max(-cap, min(low, low - step))
                else:
                    high = min(cap, max(high, high + step))
                setattr(swing_bone, prop, (low, high))
            if any(tuple(getattr(swing_bone, prop)) != old[prop] for prop in _LIMIT_PROPS):
                trials[swing_name] = (old, clipping.amount.get(swing_name, 0))
                report.limits += 1
        if not trials:
            return False
        new_clip = evaluate()
        reverted = 0
        for swing_name, (old_limits, amount_before) in sorted(trials.items()):
            if new_clip.amount.get(swing_name, 0) > amount_before:
                swing_bone = swing_bones[swing_name][0]
                for prop, value in old_limits.items():
                    setattr(swing_bone, prop, value)
                report.limits -= 1
                reverted += 1
        if reverted == len(trials):
            restore_state(before_state)
            return False
        if reverted > 0:
            new_clip = evaluate()
        if score(new_clip) < before_score:
            cur_clipping = new_clip
            return True
        restore_state(before_state)
        return False

    def stage_widen_bones(clipping):
        per_bone = {}
        for (swing_name, body_name), vertices in sorted(clipping.contacts.items()):
            if swing_name in swing_bones and body_name in fits:
                per_bone.setdefault(swing_name, ([], []))[0].extend(vertices)
                per_bone[swing_name][1].append(fits[body_name])
        changed = False
        for swing_name, (vertices, body_fits) in sorted(per_bone.items()):
            swing_bone, bone = swing_bones[swing_name]
            if bone is None:
                continue
            head, tip = bone.head_local, _tip(bone)
            start, end = swing_bone.collision_size
            for i in set(vertices):
                distance, t = _segment_distance(Vector(skin.points[skin.cloth[i]]), head, tip)
                if t < 0.5:
                    start = max(start, distance)
                else:
                    end = max(end, distance)
            limit = _MAX_RADIUS_SHARE * (tip - head).length
            for fit in body_fits:
                for t in _SAMPLES:
                    point = head.lerp(tip, t)
                    distance, radius = _shape_reach(fit, point)
                    room = distance - radius
                    if t < 0.5:
                        start = min(start, max(room, swing_bone.collision_size[0]))
                    else:
                        end = min(end, max(room, swing_bone.collision_size[1]))
            start, end = min(start, limit), min(end, limit)
            if start > swing_bone.collision_size[0] + 1e-4 or end > swing_bone.collision_size[1] + 1e-4:
                swing_bone.collision_size = (max(start, swing_bone.collision_size[0]), max(end, swing_bone.collision_size[1]))
                report.widened += 1
                changed = True
        return changed

    def do_conn_slack(clipping):
        changed = False
        # Always raise connections shorter than rest length for clipping bones.
        for swing_name in sorted({swing for swing, _ in clipping.contacts}):
            if swing_name not in swing_bones or position[swing_name][0] not in neighbors:
                continue
            for connection in ssd.connections:
                if swing_name not in (connection.start_bone_name, connection.end_bone_name):
                    continue
                rest = connection_rest_length(arm_data, connection.start_bone_name, connection.end_bone_name)
                if rest and connection.length < rest - 1e-3:
                    connection.length = rest
                    report.lengths += 1
                    changed = True
        # Relax connections that stayed taut while pulling a clipping bone back into the body.
        for (start_name, end_name), _count in sorted(clipping.taut.items()):
            connection = find_connection(start_name, end_name)
            if connection is None:
                continue
            rest = connection_rest_length(arm_data, connection.start_bone_name, connection.end_bone_name)
            if not rest:
                continue
            max_len = rest * _MAX_CONNECTION_SLACK
            if connection.length < max_len - 1e-3:
                connection.length = min(max_len, max(rest, connection.length * 1.2))
                report.lengths += 1
                changed = True
        return changed

    def do_conn_radius(clipping):
        per_bone = {}
        for (swing_name, body_name), vertices in sorted(clipping.contacts.items()):
            if swing_name in swing_bones and body_name in fits:
                per_bone.setdefault(swing_name, []).extend(vertices)
        changed = False
        active_fits = [fits[body_name] for body_name in shapes]
        for swing_name, vertices in sorted(per_bone.items()):
            chain_index, bone_index = position[swing_name]
            candidates = [ssd.swing_bone_chains[other].swing_bones[bone_index].name
                          for other in neighbors.get(chain_index, ())
                          if bone_index < len(ssd.swing_bone_chains[other].swing_bones)]
            for other_name in sorted(candidates):
                bone_a, bone_b = arm_data.bones.get(swing_name), arm_data.bones.get(other_name)
                if bone_a is None or bone_b is None:
                    continue
                tip_a, tip_b = _tip(bone_a), _tip(bone_b)
                need = 0.0
                for i in set(vertices):
                    point = Vector(skin.points[skin.cloth[i]])
                    own, _ = _segment_distance(point, bone_a.head_local, tip_a)
                    between, _ = _segment_distance(point, tip_a, tip_b)
                    if between < own:
                        need = max(need, between)
                if need <= 0.0:
                    continue
                room = min((min(_shape_reach(fit, tip_a.lerp(tip_b, t))[0] - _shape_reach(fit, tip_a.lerp(tip_b, t))[1]
                                for t in _SAMPLES) for fit in active_fits), default=need)
                rest = connection_rest_length(arm_data, swing_name, other_name) or 1.0
                radius = max(_MIN_CONNECTION_RADIUS, min(need + 0.05, room, 0.35 * rest))
                connection = find_connection(swing_name, other_name)
                if connection is None:
                    if link_count(swing_name) >= _MAX_CONNECTIONS or link_count(other_name) >= _MAX_CONNECTIONS:
                        continue
                    if add_auto_connection(context, arm_obj, swing_name, other_name, radius) is not None:
                        report.connections += 1
                        changed = True
                elif radius > connection.radius + 1e-3:
                    connection.radius = radius
                    changed = True
        return changed

    def do_grow_shapes(clipping):
        body_depth = {}
        for (swing_name, body_name), vertices in sorted(clipping.contacts.items()):
            if swing_name not in swing_bones or body_name not in shapes:
                continue
            swing_bone, _ = swing_bones[swing_name]
            if not assigned(swing_bone, shapes[body_name]):
                continue
            fit = fits[body_name]
            d0, d1 = body_depth.get(body_name, (0.0, 0.0))
            for vi, vd in vertices.items():
                _, shape_t = _segment_distance(Vector(skin.points[skin.cloth[vi]]), fit.start, fit.end)
                if shape_t <= 0.5:
                    d0 = max(d0, vd)
                else:
                    d1 = max(d1, vd)
            body_depth[body_name] = (d0, d1)
        changed = False
        for body_name, (d0, d1) in sorted(body_depth.items()):
            fit = fits[body_name]
            if fit.kind == 'CAPSULE':
                g0 = min(fit.scale + min(d0 * 0.6 / max(fit.start_radius, 1e-6), 0.15), min(fit.max_scale, 1.25))
                g1 = min(fit.end_scale + min(d1 * 0.6 / max(fit.end_radius, 1e-6), 0.18), min(fit.end_max_scale, 1.35))
                if g0 > fit.scale + 1e-4 or g1 > fit.end_scale + 1e-4:
                    fit.scale, fit.end_scale = g0, g1
                    sync_radii(body_name)
                    report.grown += 1
                    changed = True
            else:
                depth = max(d0, d1)
                previous = fit.scale
                fit.scale = min(fit.scale + min(depth * 0.5 / max(fit.start_radius, 1e-6), 0.12), fit.max_scale)
                if fit.scale > previous + 1e-4:
                    sync_radii(body_name)
                    report.grown += 1
                    changed = True
        return changed

    lift_tried = False

    def stage_front_lift(clipping):
        """For front skirt/coat chains still clipping a lifting thigh, try rigid back-shifted thigh capsules.

        Shifting a thigh-rigid capsule (start == end == leg bone) behind the thigh while increasing its
        radius by the same shift keeps the front surface identical at rest (no idle puffing) while ensuring
        its contact normal pushes front cloth up and forward over the raised thigh instead of behind it.
        """
        nonlocal lift_tried
        if lift_tried:
            return False
        lift_tried = True
        leg_contacts = {}
        for (swing_name, body_name), vertices in sorted(clipping.contacts.items()):
            if swing_name not in swing_bones or body_name not in shapes:
                continue
            if swing_type_of.get(swing_name) not in ('SKIRT', 'COAT', 'SHIRTTAIL'):
                continue
            if fits[body_name].kind != 'CAPSULE' or not any(part in body_name.lower() for part in ('leg', 'thigh')):
                continue
            leg_contacts.setdefault(body_name, set()).add(swing_name)
        if not leg_contacts:
            return False
        changed = False
        for body_name, hit_swings in sorted(leg_contacts.items()):
            leg_fit = fits[body_name]
            leg_shape = shapes[body_name]
            leg_axis = leg_fit.end - leg_fit.start
            if leg_axis.length < 1e-4:
                continue
            leg_axis.normalize()
            # Front direction: from leg centerline toward the clipping skirt bones at rest.
            front = Vector()
            for swing_name in sorted(hit_swings):
                bone = swing_bones[swing_name][1]
                if bone is None:
                    continue
                center, _ = bone_center.get(swing_name, (Vector(), True))
                out = bone.head_local - center
                out.z = 0.0
                if out.length > 1e-4:
                    front += out.normalized()
            if front.length < 1e-4:
                continue
            front.normalize()
            back = -front
            back = back - leg_axis * back.dot(leg_axis)
            if back.length < 1e-4:
                continue
            back.normalize()
            r0 = leg_fit.start_radius
            r1 = leg_fit.end_radius
            # Only swap on front-facing skirt chains that already collide with this leg.
            target_chains = set()
            for chain_index in groups:
                chain = ssd.swing_bone_chains[chain_index]
                if not len(chain.swing_bones):
                    continue
                first_sb = chain.swing_bones[0]
                if swing_type_of.get(first_sb.name) not in ('SKIRT', 'COAT', 'SHIRTTAIL'):
                    continue
                first_bone = arm_data.bones.get(first_sb.name)
                if first_bone is None:
                    continue
                center, _ = bone_center.get(first_sb.name, (Vector(), True))
                out = first_bone.head_local - center
                out.z = 0.0
                if out.length < 1e-4 or out.normalized().dot(front) < 0.45:
                    continue
                if any(assigned(sb, leg_shape) for sb in chain.swing_bones):
                    target_chains.add(chain_index)
            if not target_chains:
                continue
            # Choose the largest shift up to 0.9 * radius that keeps all target front bones clear at rest.
            shift = 0.9 * max(r0, r1)
            lift_fit = None
            for factor in (1.0, 0.75, 0.5):
                cand_shift = shift * factor
                cand = Fit(
                    'CAPSULE', body_name, body_name,
                    leg_fit.start + back * cand_shift,
                    leg_fit.start.lerp(leg_fit.end, 0.95) + back * cand_shift,
                    r0 + cand_shift, r1 + cand_shift,
                )
                clear = min(
                    (_centerline_clearance(cand, arm_data.bones[sb.name])[0]
                     for ci in target_chains
                     for sb in ssd.swing_bone_chains[ci].swing_bones
                     if assigned(sb, leg_shape) and sb.name in arm_data.bones),
                    default=1.0,
                )
                if clear >= 0.95:
                    lift_fit = cand
                    break
            if lift_fit is None:
                continue
            lift_name = f'{body_name.lower()}_lift{AUTO_SUFFIX}'
            kind, idx, created = apply_fit(context, arm_obj, lift_fit, name=lift_name)
            lift_shape = (kind, idx)
            report.created += created
            for chain_index in sorted(target_chains):
                for sb in ssd.swing_bone_chains[chain_index].swing_bones:
                    if not assigned(sb, leg_shape):
                        continue
                    for ref_i in range(len(sb.collisions) - 1, -1, -1):
                        ref = sb.collisions[ref_i]
                        if (ref.collision_type, ref.collision_index) == leg_shape:
                            sb.collisions.remove(ref_i)
                    if not assigned(sb, lift_shape):
                        report.assigned += operators.add_collision_to_bones([sb], *lift_shape)
                    changed = True
        return changed

    def stage_push_and_give(clipping):
        c1 = do_conn_slack(clipping)
        c2 = do_conn_radius(clipping)
        c3 = do_grow_shapes(clipping)
        return c1 or c2 or c3

    def try_stage(fn):
        nonlocal cur_clipping
        before_state = capture_state()
        before_score = score(cur_clipping)
        if not fn(cur_clipping):
            return False
        new_clip = evaluate()
        if score(new_clip) < before_score:
            cur_clipping = new_clip
            return True
        restore_state(before_state)
        return False

    cur_clipping = evaluate()
    report.clipping_before, report.amount_before = cur_clipping.frames, cur_clipping.total()
    for _round in range(passes):
        if not cur_clipping.frames:
            break
        any_kept = False
        if try_stage(stage_assign):
            any_kept = True
        if cur_clipping.frames and try_stage(stage_clamp_inward):
            any_kept = True
        if cur_clipping.frames and stage_limits(cur_clipping):
            any_kept = True
        if cur_clipping.frames and try_stage(stage_widen_bones):
            any_kept = True
        if cur_clipping.frames:
            if try_stage(stage_push_and_give):
                any_kept = True
            else:
                for sub_fn in (do_conn_slack, do_grow_shapes, do_conn_radius):
                    if cur_clipping.frames and try_stage(sub_fn):
                        any_kept = True
                        break
        if cur_clipping.frames and try_stage(stage_front_lift):
            any_kept = True
        if not any_kept:
            break

    report.amount = cur_clipping.total()
    report.clipping_frames = cur_clipping.frames
    report.worst = tuple(sorted(cur_clipping.frame_counts.items(), key=lambda item: (-item[1], item[0]))[:3])
    report.removed = remove_unused_auto_shapes(ssd)
    return report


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


class SUB_OT_swing_auto_swing(Operator):
    bl_idname = 'sub.swing_auto_swing'
    bl_label = 'Auto Swing'
    bl_description = ('Set up each group from vanilla chains of its type, then play the animation with swing '
                      'physics and add collisions wherever the mesh still goes into the body')
    bl_options = {'REGISTER', 'UNDO'}

    margin: FloatProperty(name='Margin', description='Extra radius added around the body mesh',
                          default=0.05, min=0.0, soft_max=1.0, subtype='DISTANCE')
    passes: IntProperty(name='Passes', default=4, min=1, max=8,
                        description='How many times to replay the animation and fix the remaining clipping')
    scope: EnumProperty(name='Groups', items=(
        ('ALL', 'All Groups', 'Every included group'),
        ('ACTIVE', 'Selected Group', 'Only the group selected in the list'),
    ), default='ALL')

    @classmethod
    def poll(cls, context):
        obj = context.object
        return (obj is not None and obj.type == 'ARMATURE' and obj.mode != 'EDIT'
                and len(obj.data.sub_swing_data.swing_bone_chains) > 0)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout.column()
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(self, 'margin')
        layout.prop(self, 'passes')
        start, end = live_physics._playback_range(context.scene)
        layout.label(text=f'Tests frames {start}-{end}', icon='TIME')

    def execute(self, context):
        arm_obj = context.object
        ssd = arm_obj.data.sub_swing_data
        if not (swing_native.library_path() and swing_native.library_path().is_file()):
            self.report({'ERROR'}, 'The live swing library is missing, so the animation cannot be simulated')
            return {'CANCELLED'}
        detected = not ssd.swing_groups and detect_groups(arm_obj.data) > 0
        only_group = None
        if self.scope == 'ACTIVE':
            if _active_group(ssd) is None:
                self.report({'WARNING'}, 'Select a group first')
                return {'CANCELLED'}
            only_group = ssd.active_swing_group_index
        start, end = live_physics._playback_range(context.scene)
        total = (end - start + 1) * (self.passes + 1)
        try:
            with Progress(context, total=total, label='Auto Swing', cursor_badge=False) as progress:
                report = auto_swing(context, arm_obj, self.margin, self.passes,
                                    progress=progress.update, only_group=only_group)
        except (ValueError, RuntimeError, swing_native.SwingPhysicsError) as error:
            self.report({'ERROR'}, str(error))
            # CANCELLED skips the undo push, so keep it for failures that changed nothing.
            return {'CANCELLED'} if isinstance(error, NothingToSwing) and not detected else {'FINISHED'}
        message = (f'Clipping frames: {report.clipping_before} -> {report.clipping_frames} of {report.tested_frames}, '
                   f'clipping vertices: {report.amount_before} -> {report.amount}. '
                   f'{report.physics} chain(s) set from vanilla, '
                   f'{report.created} shape(s) created, {report.assigned} assignment(s), '
                   f'{report.widened} bone radius change(s), {report.grown} shape(s) enlarged')
        if report.limits:
            message += f', {report.limits} X/Z limit(s) widened'
        if report.connections:
            message += f', {report.connections} connection(s) added between chains'
        if report.lengths:
            message += f', {report.lengths} connection length(s) relaxed'
        if report.removed:
            message += f', {report.removed} unused auto shape(s) removed'
        if report.detached:
            message += f'. Note: detached chain(s) without a parent bone: {", ".join(report.detached)}'
        if report.clipping_frames > 0 and report.worst:
            message += '. Still clipping: ' + ', '.join(
                f'{swing} into {body} ({count} frames)' for (swing, body), count in report.worst)
        self.report({'WARNING'} if report.clipping_frames > 0 else {'INFO'}, message)
        return {'FINISHED'}
