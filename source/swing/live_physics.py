"""Live native swing physics simulation on the evaluated Blender pose."""
from contextlib import contextmanager
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, FloatVectorProperty, StringProperty
from mathutils import Matrix
import numpy as np

from . import live_overlay, swing_native
from .swing_motion import motion_cache_key, motion_source


_TAG = 'sub_live_swing_preview'
_CONSTRAINT = 'SUB Live Swing'
_STATES = {}
_RNA_FIELDS = {}
_busy = False
_sampling = False
_updating = False
_capture_playing = False
_suspended = 0
_draw_handler = None
_CONFIG_FIELDS = ('swing_bone_chains', 'spheres', 'ovals', 'ellipsoids', 'capsules',
                  'planes', 'connections')
_CONV_CACHE = None


def _conv_matrices():
    global _CONV_CACHE
    if _CONV_CACHE is None:
        from ..viewport import smash_viewport as vp
        _CONV_CACHE = (
            np.array(vp._Z_UP_TO_Y_UP, dtype=np.float32),
            np.array(vp._Y_MAJOR_TO_X_MAJOR, dtype=np.float32),
            np.array(vp._Y_UP_TO_Z_UP, dtype=np.float32),
            np.array(vp._X_MAJOR_TO_Y_MAJOR, dtype=np.float32),
        )
    return _CONV_CACHE


def _rna_spec(group):
    key = group.bl_rna.identifier
    spec = _RNA_FIELDS.get(key)
    if spec is None:
        spec = tuple(
            (prop.identifier, prop.type == 'COLLECTION', bool(getattr(prop, 'is_array', False)))
            for prop in group.bl_rna.properties
            if prop.identifier != 'rna_type' and prop.type != 'POINTER'
            and not prop.identifier.startswith('active_')
        )
        _RNA_FIELDS[key] = spec
    return spec


def _fields(group):
    """Read only exported data. UI selections and overlay object pointers are irrelevant."""
    values = []
    for name, is_collection, is_array in _rna_spec(group):
        value = getattr(group, name)
        if is_collection:
            value = tuple(_fields(item) for item in value)
        elif is_array:
            value = tuple(value)
        values.append(value)
    return tuple(values)


def _flatten(matrix):
    return [component for column in matrix.col for component in column]


def _skeleton(armature):
    from ..viewport import smash_viewport as vp
    # Use the same bone basis as Smash Viewport. The source file's inverse bind
    # correction is only for skinning meshes loaded from disk.
    bones = [bone for bone in armature.data.bones if not bone.name.startswith('BL_')]
    names = tuple(bone.name for bone in bones)
    indices = {name: index for index, name in enumerate(names)}
    rest = {bone.name: vp._Z_UP_TO_Y_UP @ bone.matrix_local @ vp._Y_MAJOR_TO_X_MAJOR for bone in bones}
    definition = []
    for bone in bones:
        parent = bone.parent
        while parent and parent.name not in indices:
            parent = parent.parent
        transform = rest[bone.name]
        if parent:
            transform = rest[parent.name].inverted() @ transform
        definition.append(dict(name=bone.name, parent_index=indices[parent.name] if parent else None,
                               transform=_flatten(transform)))
    return names, definition


def _configuration(armature):
    data = armature.data.sub_swing_data
    return tuple(tuple(_fields(row) for row in getattr(data, field)) for field in _CONFIG_FIELDS)


def _source_file(armature):
    if armature.sub_live_swing_source != 'FILE':
        return None
    raw = armature.sub_live_swing_prc.strip()
    if not raw:
        raise swing_native.SwingPhysicsError('Choose a Swing PRC to preview')
    path = Path(bpy.path.abspath(raw))
    if path.suffix.lower() != '.prc':
        raise swing_native.SwingPhysicsError('Choose a .prc file to preview')
    if not path.is_file():
        raise swing_native.SwingPhysicsError(f'Swing PRC file not found: {path.name}')
    return path


def _create_session(armature, definition, blend, path):
    if path is not None:
        return swing_native.Session(definition, path.read_bytes(), blend)
    from .operators import build_swing_prc
    with TemporaryDirectory(prefix='sub-live-swing-') as folder:
        path = Path(folder) / 'swing.prc'
        build_swing_prc(armature.data).save(str(path))
        return swing_native.Session(definition, path.read_bytes(), blend)


def _animated(context, armature, names):
    from ..viewport import smash_viewport as vp
    evaluated = armature.evaluated_get(context.evaluated_depsgraph_get())
    indices = {bone.name: i for i, bone in enumerate(evaluated.pose.bones)}
    matrices = vp.smash_bone_matrices(evaluated.pose, evaluated.matrix_world)
    return matrices[[indices[name] for name in names]]


def _mat3_to_quat(rot):
    """Vectorized 3x3 rotation matrix batch (K, 3, 3) -> unit quaternions (K, 4) as (w, x, y, z)."""
    k = rot.shape[0]
    q = np.empty((k, 4), dtype=np.float32)
    r00, r01, r02 = rot[:, 0, 0], rot[:, 0, 1], rot[:, 0, 2]
    r10, r11, r12 = rot[:, 1, 0], rot[:, 1, 1], rot[:, 1, 2]
    r20, r21, r22 = rot[:, 2, 0], rot[:, 2, 1], rot[:, 2, 2]
    tr = r00 + r11 + r22

    m0 = tr > 0.0
    m1 = (~m0) & (r00 > r11) & (r00 > r22)
    m2 = (~m0) & (~m1) & (r11 > r22)
    m3 = (~m0) & (~m1) & (~m2)

    if np.any(m0):
        s = np.sqrt(np.maximum(tr[m0] + 1.0, 1e-12)) * 2.0
        q[m0, 0] = 0.25 * s
        q[m0, 1] = (r21[m0] - r12[m0]) / s
        q[m0, 2] = (r02[m0] - r20[m0]) / s
        q[m0, 3] = (r10[m0] - r01[m0]) / s
    if np.any(m1):
        s = np.sqrt(np.maximum(1.0 + r00[m1] - r11[m1] - r22[m1], 1e-12)) * 2.0
        q[m1, 0] = (r21[m1] - r12[m1]) / s
        q[m1, 1] = 0.25 * s
        q[m1, 2] = (r01[m1] + r10[m1]) / s
        q[m1, 3] = (r02[m1] + r20[m1]) / s
    if np.any(m2):
        s = np.sqrt(np.maximum(1.0 + r11[m2] - r00[m2] - r22[m2], 1e-12)) * 2.0
        q[m2, 0] = (r02[m2] - r20[m2]) / s
        q[m2, 1] = (r01[m2] + r10[m2]) / s
        q[m2, 2] = 0.25 * s
        q[m2, 3] = (r12[m2] + r21[m2]) / s
    if np.any(m3):
        s = np.sqrt(np.maximum(1.0 + r22[m3] - r00[m3] - r11[m3], 1e-12)) * 2.0
        q[m3, 0] = (r10[m3] - r01[m3]) / s
        q[m3, 1] = (r02[m3] + r20[m3]) / s
        q[m3, 2] = (r12[m3] + r21[m3]) / s
        q[m3, 3] = 0.25 * s

    norms = np.linalg.norm(q, axis=1, keepdims=True)
    q /= np.maximum(norms, 1e-12)
    return q


def _quat_to_mat3(q):
    """Vectorized unit quaternions (K, 4) as (w, x, y, z) -> rotation matrices (K, 3, 3)."""
    w, x, y, z = q[:, 0], q[:, 1], q[:, 2], q[:, 3]
    xx, yy, zz = x * x, y * y, z * z
    xy, xz, yz = x * y, x * z, y * z
    wx, wy, wz = w * x, w * y, w * z
    rot = np.empty((q.shape[0], 3, 3), dtype=np.float32)
    rot[:, 0, 0] = 1.0 - 2.0 * (yy + zz)
    rot[:, 0, 1] = 2.0 * (xy - wz)
    rot[:, 0, 2] = 2.0 * (xz + wy)
    rot[:, 1, 0] = 2.0 * (xy + wz)
    rot[:, 1, 1] = 1.0 - 2.0 * (xx + zz)
    rot[:, 1, 2] = 2.0 * (yz - wx)
    rot[:, 2, 0] = 2.0 * (xz - wy)
    rot[:, 2, 1] = 2.0 * (yz + wx)
    rot[:, 2, 2] = 1.0 - 2.0 * (xx + yy)
    return rot


def _decompose_trs(mats):
    """Decompose affine (K, 4, 4) row-major matrices into (trans, scale, quat)."""
    trans = mats[:, :3, 3]
    a = mats[:, :3, :3]
    scale = np.linalg.norm(a, axis=1)
    det = np.linalg.det(a)
    neg = det < 0.0
    if np.any(neg):
        scale = scale.copy()
        scale[neg, 0] = -scale[neg, 0]
    safe = np.where(np.abs(scale) > 1e-8, scale, 1.0)
    rot = a / safe[:, None, :]
    quat = _mat3_to_quat(rot)
    return trans, scale, quat


class _PoseInterpolator:
    """Interpolate Smash-space bone world matrices in local TRS space for sub-ticks."""

    def __init__(self, prev_flat, curr_flat, plan):
        n = prev_flat.shape[0]
        w0 = prev_flat.reshape(n, 4, 4).transpose(0, 2, 1)
        w1 = curr_flat.reshape(n, 4, 4).transpose(0, 2, 1)
        l0 = w0.copy()
        l1 = w1.copy()
        if plan.skel_has_parent.any():
            up = plan.skel_unique_parents
            inv_idx = plan.skel_parent_inv_idx
            has_p = plan.skel_has_parent
            l0[has_p] = np.linalg.inv(w0[up])[inv_idx] @ w0[has_p]
            l1[has_p] = np.linalg.inv(w1[up])[inv_idx] @ w1[has_p]
        moved = np.max(np.abs(l1 - l0), axis=(1, 2)) > 1e-6
        self._base_local = l0
        self._moved = moved
        self._skel_parents = plan.skel_parents
        self._skel_levels = plan.skel_levels
        self._count = n
        self._fallback = prev_flat
        if np.any(moved):
            t0, s0, q0 = _decompose_trs(l0[moved])
            t1, s1, q1 = _decompose_trs(l1[moved])
            dot = np.sum(q0 * q1, axis=1)
            flip = dot < 0.0
            if np.any(flip):
                q1 = q1.copy()
                q1[flip] = -q1[flip]
                dot = np.abs(dot)
            self._t0, self._t1 = t0, t1
            self._s0, self._s1 = s0, s1
            self._q0, self._q1 = q0, q1
            self._dot = np.clip(dot, -1.0, 1.0)
            self._omega = np.arccos(self._dot)
            self._sin_omega = np.sin(self._omega)

    def evaluate(self, alpha):
        if not np.any(self._moved):
            return self._fallback
        local = self._base_local.copy()
        t = np.float32(alpha)
        omt = np.float32(1.0 - alpha)
        tm = omt * self._t0 + t * self._t1
        sm = omt * self._s0 + t * self._s1
        # Slerp where angle is non-trivial, nlerp where nearly identical.
        linear = self._sin_omega < 1e-4
        w0 = np.where(linear, omt, np.sin(omt * self._omega) / np.where(linear, 1.0, self._sin_omega))
        w1 = np.where(linear, t, np.sin(t * self._omega) / np.where(linear, 1.0, self._sin_omega))
        qm = w0[:, None] * self._q0 + w1[:, None] * self._q1
        qm /= np.maximum(np.linalg.norm(qm, axis=1, keepdims=True), 1e-12)
        rot = _quat_to_mat3(qm)
        lm = np.broadcast_to(np.eye(4, dtype=np.float32), (tm.shape[0], 4, 4)).copy()
        lm[:, :3, :3] = rot * sm[:, None, :]
        lm[:, :3, 3] = tm
        local[self._moved] = lm
        world = local
        for lvl in self._skel_levels[1:]:
            world[lvl] = world[self._skel_parents[lvl]] @ local[lvl]
        return np.ascontiguousarray(world.transpose(0, 2, 1).reshape(self._count, 16))


class _PosePlan:
    """Cached rig hierarchy metadata for zero-mute animated pose reconstruction."""

    __slots__ = (
        'bone_count', 'sel_idx', 'parents', 'rel_rest', 'connected', 'has_connected',
        'levels', 'can_fast', 'skel_parents', 'skel_levels', 'skel_has_parent',
        'skel_unique_parents', 'skel_parent_inv_idx', 'raw_mat', 'raw_basis',
        'affected_constraints',
    )

    def __init__(self, armature, names, targets):
        bones = list(armature.data.bones)
        n = len(bones)
        name_to_idx = {b.name: i for i, b in enumerate(bones)}
        parents = np.full(n, -1, dtype=np.int32)
        rel_rest = np.empty((n, 4, 4), dtype=np.float32)
        connected = np.zeros(n, dtype=bool)
        for i, bone in enumerate(bones):
            connected[i] = bool(bone.use_connect)
            if bone.parent is not None:
                p = name_to_idx[bone.parent.name]
                parents[i] = p
                rel_rest[i] = np.array(bone.parent.matrix_local.inverted() @ bone.matrix_local, dtype=np.float32)
            else:
                rel_rest[i] = np.array(bone.matrix_local, dtype=np.float32)

        sel_idx = np.array([name_to_idx[name] for name in names], dtype=np.int32)

        # Build parent & depth levels for the filtered Smash skeleton (for sub-tick interpolation).
        skel_name_to_idx = {name: i for i, name in enumerate(names)}
        skel_parents = np.full(len(names), -1, dtype=np.int32)
        for i, name in enumerate(names):
            parent = bones[name_to_idx[name]].parent
            while parent is not None and parent.name not in skel_name_to_idx:
                parent = parent.parent
            if parent is not None:
                skel_parents[i] = skel_name_to_idx[parent.name]
        skel_depth = {}
        for i in range(len(names)):
            d = 0
            p = skel_parents[i]
            while p >= 0:
                d += 1
                p = skel_parents[p]
            skel_depth.setdefault(d, []).append(i)
        skel_levels = [np.array(skel_depth[d], dtype=np.int32) for d in sorted(skel_depth)]

        # Find all bones overridden by our constraints plus their descendants.
        override_names = set(targets)
        affected = set()
        affected_names = set()
        if override_names:
            for i, bone in enumerate(bones):
                p = parents[i]
                if bone.name in override_names or (p >= 0 and p in affected):
                    affected.add(i)
                    affected_names.add(bone.name)

        # Determine whether analytical reconstruction matches muted-constraint evaluation exactly.
        can_fast = True
        affected_constraints = []
        pose_bones = armature.pose.bones
        if affected:
            for i in affected:
                bone = bones[i]
                if (not bone.use_inherit_rotation or bone.inherit_scale != 'FULL'
                        or not bone.use_local_location):
                    can_fast = False
                    break
                pb = pose_bones[i]
                own_con = targets.get(bone.name)
                own_con = own_con[0] if own_con is not None else None
                expected = 1 if own_con is not None else 0
                if len(pb.constraints) != expected or (own_con is not None and pb.constraints[0] != own_con):
                    can_fast = False
                    break
                affected_constraints.append((i, expected))
            if can_fast:
                # Ensure no non-affected bone depends on an affected bone via a constraint.
                for i, pb in enumerate(pose_bones):
                    if i in affected or not pb.constraints:
                        continue
                    for con in pb.constraints:
                        if con.mute or con.influence <= 0.0:
                            continue
                        if getattr(con, 'target', None) == armature:
                            sub = getattr(con, 'subtarget', '')
                            if sub in affected_names:
                                can_fast = False
                                break
                        if con.type == 'IK':
                            chain_len = con.chain_count
                            cur = pb.parent
                            steps = 1
                            while cur is not None and (chain_len == 0 or steps < chain_len):
                                if cur.name in affected_names:
                                    can_fast = False
                                    break
                                cur = cur.parent
                                steps += 1
                    if not can_fast:
                        break

        # Group affected bones by topological depth for batched numpy forward kinematics.
        depth_groups = {}
        for i in sorted(affected):
            d = 0
            p = parents[i]
            while p >= 0 and p in affected:
                d += 1
                p = parents[p]
            depth_groups.setdefault(d, []).append(i)
        levels = []
        for d in sorted(depth_groups):
            lvl = np.array(depth_groups[d], dtype=np.int32)
            p_idx = parents[lvl]
            levels.append((lvl, p_idx, bool(np.all(p_idx >= 0))))

        affected_connected = np.zeros(n, dtype=bool)
        if affected:
            for i in affected:
                if connected[i]:
                    affected_connected[i] = True

        self.bone_count = n
        self.sel_idx = sel_idx
        self.parents = parents
        self.rel_rest = rel_rest
        self.connected = affected_connected
        self.has_connected = bool(affected_connected.any())
        self.levels = levels
        self.can_fast = can_fast
        self.skel_parents = skel_parents
        self.skel_levels = skel_levels
        skel_has_parent = skel_parents >= 0
        self.skel_has_parent = skel_has_parent
        if np.any(skel_has_parent):
            up, inv_idx = np.unique(skel_parents[skel_has_parent], return_inverse=True)
            self.skel_unique_parents = up
            self.skel_parent_inv_idx = inv_idx
        else:
            self.skel_unique_parents = np.empty(0, dtype=np.int32)
            self.skel_parent_inv_idx = np.empty(0, dtype=np.int32)
        self.raw_mat = np.empty(n * 16, dtype=np.float32)
        self.raw_basis = np.empty(n * 16, dtype=np.float32)
        self.affected_constraints = tuple(affected_constraints)


def _animated_fast(context, armature, plan):
    """Read animated Smash-space bone matrices without muting constraints or rebuilding depsgraph."""
    if armature.mode == 'EDIT' or armature.data.pose_position == 'REST':
        return None
    evaluated = armature.evaluated_get(context.evaluated_depsgraph_get())
    pose_bones = evaluated.pose.bones
    if len(pose_bones) != plan.bone_count:
        return None
    z2y, y2x, _, _ = _conv_matrices()
    pose_bones.foreach_get('matrix', plan.raw_mat)
    m = plan.raw_mat.reshape(plan.bone_count, 4, 4).transpose(0, 2, 1)
    if plan.levels:
        m = m.copy()
        pose_bones.foreach_get('matrix_basis', plan.raw_basis)
        b = plan.raw_basis.reshape(plan.bone_count, 4, 4).transpose(0, 2, 1)
        if plan.has_connected:
            b = b.copy()
            b[plan.connected, :3, 3] = 0.0
        for lvl, p_idx, all_have_parent in plan.levels:
            if all_have_parent:
                m[lvl] = m[p_idx] @ plan.rel_rest[lvl] @ b[lvl]
            else:
                for idx, p in zip(lvl, p_idx):
                    if p >= 0:
                        m[idx] = m[p] @ plan.rel_rest[idx] @ b[idx]
                    else:
                        m[idx] = plan.rel_rest[idx] @ b[idx]
    left = z2y @ np.array(evaluated.matrix_world, dtype=np.float32)
    smash = left @ m[plan.sel_idx] @ y2x
    return np.ascontiguousarray(smash.transpose(0, 2, 1).reshape(len(plan.sel_idx), 16))


def _collection(scene):
    collection = next((child for child in scene.collection.children if child.get(_TAG)), None)
    if collection is None:
        collection = bpy.data.collections.new('Live Swing Preview')
        collection[_TAG] = True
        scene.collection.children.link(collection)
    return collection


def _helper(collection, view_layer, name, bone):
    target = bpy.data.objects.new(name, None)
    target[_TAG] = bone
    target.hide_select = target.hide_render = True
    collection.objects.link(target)
    target.hide_set(True, view_layer=view_layer)
    return target


class _State:
    def __init__(self, scene, view_layer, armature):
        self.scene = scene
        self.view_layer = view_layer
        self.armature = armature
        self.session = None
        self.targets = {}
        self.root = None
        self.names = ()
        self.definition = None
        self.raw_bone_count = -1
        self.skeleton_dirty = True
        self.configuration = None
        self.blend = None
        self.animation = None
        self.previous = None
        self.previous_animated = None
        self.fraction = 0.
        self.held_frame_time = None
        self.status = {}
        self.error = ''
        self.binding_error = ''
        self.attempted = None
        self.dirty = True
        self.animation_dirty = False
        self.last_check = float('-inf')
        self.last_disk_check = float('-inf')
        self.last_overlay_check = float('-inf')
        self.motion_anim_key = None
        self.motion_cache = None
        self.overlay = None
        self.wire = []
        self.collider_names = ()
        self.hidden_colliders = set()
        self.path = None
        self._wanted = ()
        self._override_indices = None
        self._target_objects = ()
        self._last_applied = None
        self._pose_plan = None

    def invalidate_plan(self):
        self._pose_plan = None

    def ensure_plan(self):
        if self._pose_plan is None and self.names:
            self._pose_plan = _PosePlan(self.armature, self.names, self.targets)
        return self._pose_plan

    def detach(self):
        for constraint, target in self.targets.values():
            try:
                owner = next((bone for bone in self.armature.pose.bones
                              if bone.constraints.get(constraint.name) == constraint), None)
                if owner is not None:
                    owner.constraints.remove(constraint)
            except (ReferenceError, RuntimeError):
                pass
            try:
                bpy.data.objects.remove(target, do_unlink=True)
            except (ReferenceError, RuntimeError):
                pass
        self.targets.clear()
        self._wanted = ()
        self._override_indices = None
        self._target_objects = ()
        self._last_applied = None
        self._pose_plan = None
        if self.root is not None:
            try:
                bpy.data.objects.remove(self.root, do_unlink=True)
            except ReferenceError:
                pass
            self.root = None
        self.wire = []
        self.dirty = True
        _remove_empty_collections()

    def close(self):
        self.detach()
        if self.overlay is not None:
            layer, hidden = self.overlay
            try:
                layer.hide_viewport = hidden
            except ReferenceError:
                pass
        if self.session is not None:
            self.session.close()
            self.session = None

    def bind(self, context, names, definition, configuration, blend, path, motion, frame, duration):
        session = _create_session(self.armature, definition, blend, path)
        try:
            with _without_outputs(context, (self,)):
                pose = _animated(context, self.armature, names)
                session.sample(pose, frame, duration, motion)
            status = session.status()
        except Exception:
            session.close()
            raise
        if self.session is not None:
            self.session.close()
        self.session = session
        self.names = names
        self.definition = definition
        self.raw_bone_count = len(self.armature.data.bones)
        self.skeleton_dirty = False
        self.configuration = configuration
        self.blend = blend
        if self.path != path:
            self.hidden_colliders.clear()
            self.collider_names = ()
            self.path = path
        self.previous = None
        self.previous_animated = None
        self.status = status
        self._pose_plan = None
        self._last_applied = None
        self.dirty = True

    def sync_overlays(self, view_layer, now=None, force=False):
        if self.overlay is None:
            if not force and now is not None and now - self.last_overlay_check < 0.5:
                return
            if now is not None:
                self.last_overlay_check = now

            def find(layer):
                if layer.collection.sub_swing_collection_props.linked_object == self.armature:
                    return layer
                return next((result for child in layer.children if (result := find(child))), None)

            layer = find(view_layer.layer_collection)
            if layer is not None:
                self.overlay = layer, layer.hide_viewport
        if self.overlay is not None:
            try:
                hidden = (not self.armature.sub_live_swing_show_collisions
                          or self.path is not None)
                if self.overlay[0].hide_viewport != hidden:
                    self.overlay[0].hide_viewport = hidden
            except ReferenceError:
                self.overlay = None

    def apply(self, context, matrices, *, redraw=True):
        global _updating
        from ..viewport import smash_viewport as vp
        overrides = self.status['overrides']
        wanted = tuple(self.names[index] for index in overrides)
        rebuilt = False
        if wanted != self._wanted:
            self.detach()
            if wanted:
                collection = _collection(self.scene)
                self.root = _helper(collection, context.view_layer, 'Live Swing Pose', '')
                for name in wanted:
                    target = _helper(collection, context.view_layer, 'Swing ' + name, name)
                    target.parent = self.root
                    constraint = self.armature.pose.bones[name].constraints.new('COPY_TRANSFORMS')
                    constraint.name = _CONSTRAINT
                    constraint.target = target
                    constraint.owner_space = constraint.target_space = 'WORLD'
                    constraint.remove_target_shear = False
                    self.targets[name] = (constraint, target)
            self._wanted = wanted
            self._override_indices = np.array(overrides, dtype=np.int32) if wanted else None
            self._target_objects = tuple(target for _, target in self.targets.values())
            self._last_applied = None
            self._pose_plan = None
            rebuilt = True
        if not self._target_objects:
            return
        _, _, y2z, x2y = _conv_matrices()
        selected = matrices[self._override_indices].reshape(-1, 4, 4).transpose(0, 2, 1)
        blender_mats = y2z @ selected @ x2y
        prev = self._last_applied
        if not rebuilt and prev is not None and prev.shape == blender_mats.shape:
            diffs = np.max(np.abs(blender_mats - prev), axis=(1, 2))
            changed = diffs > 1e-7
            if not np.any(changed):
                return
            changed_idx = np.flatnonzero(changed)
            for idx, mat in zip(changed_idx.tolist(), blender_mats[changed_idx].tolist()):
                self._target_objects[idx].matrix_parent_inverse = Matrix(mat)
        else:
            for target, mat in zip(self._target_objects, blender_mats.tolist()):
                target.matrix_parent_inverse = Matrix(mat)
        self._last_applied = blender_mats.copy()
        _updating = True
        try:
            context.view_layer.update()
        finally:
            _updating = False
        vp.invalidate_pose_state(redraw=redraw)


def _remove_empty_collections():
    for collection in tuple(getattr(bpy.data, 'collections', ())):
        if collection.get(_TAG) and not collection.objects:
            bpy.data.collections.remove(collection)


@contextmanager
def _without_outputs(context, states):
    global _updating
    previous = [(constraint, constraint.mute) for state in states
                for constraint, _ in state.targets.values()]
    for constraint, _ in previous:
        constraint.mute = True
    if previous:
        _updating = True
        try:
            context.view_layer.update()
        finally:
            _updating = False
    try:
        yield
    finally:
        for constraint, muted in previous:
            try:
                constraint.mute = muted
            except ReferenceError:
                pass


@contextmanager
def suspend(armature=None):
    """Sample original animation during export without advancing the preview."""
    global _suspended
    _suspended += 1
    try:
        states = [state for state in _STATES.values() if state.targets
                  and (armature is None or state.armature == armature)]
        for state in states:
            state.detach()
        if states and bpy.context.view_layer is not None:
            bpy.context.view_layer.update()
        yield
    finally:
        _suspended -= 1


def _playback_range(scene):
    if scene.use_preview_range:
        return scene.frame_preview_start, scene.frame_preview_end
    return scene.frame_start, scene.frame_end


def _clock(scene, previous, target, playing, fraction, held_seconds=0.):
    """Return 1-tick-per-frame scene samples, interpolation, and seek/reset state.

    Matches Smash Ultimate and Ultimate Studio: each timeline frame advances one
    fixed 1/60 s solver tick regardless of viewport playback FPS.
    """
    if previous is None:
        return [], 0., True
    delta = target - previous
    held = abs(delta) < 1e-8
    if held and not held_seconds:
        return [], fraction, False
    if not playing:
        return [], 0., True
    start, end = _playback_range(scene)
    length = end - start + 1
    # Only a backwards jump across the playback range is a forward loop.
    jump = max(1, scene.frame_step)
    wrap = delta < 0 and previous >= end - jump + 1 and target <= start + jump - 1
    if wrap:
        delta += length
    ticks = held_seconds * 60. if held else delta
    if ticks < 0 or ticks > 15:
        return [], 0., True
    total = fraction + ticks
    count = math.floor(total + 1e-7)
    fraction = max(0., total - count)
    if held:
        return [target] * count, fraction, False
    samples = [target - (fraction + i) for i in range(count - 1, -1, -1)]
    if wrap:
        samples = [start + (sample - start) % length for sample in samples]
    return samples, fraction, False


def _set_frame(scene, frame):
    integer = math.floor(frame)
    scene.frame_set(integer, subframe=frame - integer)


def is_sampling():
    return _sampling


def is_updating():
    return _updating


def _resolve_motion(scene, state, path, now, force_disk=False):
    key = motion_cache_key(scene, state.armature, path)
    if (not force_disk and state.motion_cache is not None
            and key == state.motion_anim_key and now - state.last_disk_check < 0.5):
        return state.motion_cache
    result = motion_source(scene, state.armature, path)
    state.motion_anim_key = key
    state.motion_cache = result
    state.last_disk_check = now
    return result


def _advance(context, state, *, playing=False, command='', redraw=True):
    global _sampling
    armature = state.armature
    scene = context.scene
    frame = float(scene.frame_current) + float(scene.frame_subframe)
    now = monotonic()
    paused = armature.sub_live_swing_paused
    start, end = _playback_range(scene)
    # A one-frame loop plays without changing Blender's frame number.
    held_seconds = 0.
    if playing and not paused and start == end == frame:
        if state.held_frame_time is not None:
            held_seconds = now - state.held_frame_time
        state.held_frame_time = now
    else:
        state.held_frame_time = None
    same_frame = not command and not state.dirty and state.previous == frame and not held_seconds
    if same_frame and now - state.last_check < .25:
        return
    path = _source_file(armature)
    check_config = (command == 'RESET' or state.session is None
                    or state.skeleton_dirty or now - state.last_check >= .25)
    motion, blend, animation, clip_frame, duration = _resolve_motion(
        scene, state, path, now, force_disk=(command == 'RESET' or state.session is None)
    )
    if check_config or blend != state.blend:
        state.last_check = now
        need_skel = (command == 'RESET' or state.session is None or state.skeleton_dirty
                     or state.definition is None or len(armature.data.bones) != state.raw_bone_count)
        if need_skel:
            names, definition = _skeleton(armature)
            state.skeleton_dirty = False
            state.raw_bone_count = len(armature.data.bones)
            if names != state.names or definition != state.definition:
                state.invalidate_plan()
        else:
            names, definition = state.names, state.definition
        if path is None:
            settings = _configuration(armature)
        else:
            stat = path.stat()
            settings = (str(path), stat.st_mtime_ns, stat.st_size)
        config = (definition, settings)
        if state.session is None or config != state.configuration or blend != state.blend or command == 'RESET':
            attempt = (config, blend)
            if command == 'RESET' or state.attempted != attempt or state.session is None:
                state.attempted = attempt
                try:
                    state.bind(context, names, definition, config, blend, path, motion,
                               clip_frame(frame), duration)
                    state.binding_error = ''
                except (OSError, RuntimeError, ValueError) as error:
                    if state.session is None or state.configuration[0] != definition:
                        raise
                    state.binding_error = str(error)
            elif state.binding_error and state.configuration[0] != definition:
                raise swing_native.SwingPhysicsError(state.binding_error)
        elif state.binding_error:
            state.binding_error = ''

    state.sync_overlays(context.view_layer, now=now, force=(command == 'RESET' or state.dirty))
    if same_frame and not state.dirty and state.previous == frame and state.animation == animation:
        return

    prev_frame = state.previous
    frames, fraction, reset = _clock(scene, prev_frame, frame, playing, state.fraction, held_seconds)
    if state.animation != animation or state.animation_dirty:
        frames, fraction, reset = [], 0., True
    if paused:
        frames = []
        if not reset:
            fraction = state.fraction
    state.animation = animation
    state.previous = frame
    state.fraction = fraction
    x, y, z = armature.sub_live_swing_wind
    # Blender is Z-up; Smash game space and the solver use Y-up axes.
    wind = (x, z, -y) if armature.sub_live_swing_wind_axes == 'BLENDER' else (x, y, z)

    def sample(at, animated_pose, mode):
        state.session.sample(animated_pose, clip_frame(at), duration, motion, mode, wind)

    plan = state.ensure_plan()
    fast_animated = _animated_fast(context, armature, plan) if (plan is not None and plan.can_fast) else None

    if fast_animated is not None:
        animated = fast_animated
        if frames:
            prev_anim = state.previous_animated
            interpolator = None
            length = end - start + 1
            span = (frame - prev_frame) if prev_frame is not None else 0.0
            if span < 0.0 and length > 0:
                span += length
            for at in frames:
                if abs(at - frame) <= 1e-6 or prev_anim is None or prev_anim.shape != animated.shape or span <= 1e-7:
                    sample(at, animated, swing_native.STEP)
                else:
                    if interpolator is None:
                        interpolator = _PoseInterpolator(prev_anim, animated, plan)
                    offset = at - prev_frame
                    if offset < 0.0 and length > 0:
                        offset += length
                    t = max(0.0, min(1.0, offset / span))
                    sample(at, interpolator.evaluate(t), swing_native.STEP)
        if reset:
            sample(frame, animated, swing_native.SEEK)
        elif not frames and command != 'STEP':
            sample(frame, animated, swing_native.REFRESH)
        if command == 'STEP':
            sample(frame, animated, swing_native.SINGLE_STEP)
        if not state.status:
            state.status = state.session.status()
        alpha = 1. if armature.sub_live_swing_whole_frames else fraction
        matrices = state.session.pose(animated, alpha, paused)
        state.previous_animated = animated
    else:
        with _without_outputs(context, (state,)):
            if frames:
                original = (scene.frame_current, scene.frame_subframe)
                _sampling = True
                try:
                    for at in frames:
                        if abs(at - scene.frame_current - scene.frame_subframe) > 1e-7:
                            _set_frame(scene, at)
                        sample(at, _animated(context, armature, state.names), swing_native.STEP)
                finally:
                    try:
                        if original != (scene.frame_current, scene.frame_subframe):
                            scene.frame_set(original[0], subframe=original[1])
                    finally:
                        _sampling = False
            animated = _animated(context, armature, state.names)
            if reset:
                sample(frame, animated, swing_native.SEEK)
            elif not frames and command != 'STEP':
                sample(frame, animated, swing_native.REFRESH)
            if command == 'STEP':
                sample(frame, animated, swing_native.SINGLE_STEP)
            if not state.status:
                state.status = state.session.status()
            alpha = 1. if armature.sub_live_swing_whole_frames else fraction
            matrices = state.session.pose(animated, alpha, paused)
            state.previous_animated = animated

    state.apply(context, matrices, redraw=redraw)
    if state.path is not None and armature.sub_live_swing_show_collisions:
        colliders = state.session.colliders(matrices)
        state.collider_names = tuple(dict.fromkeys(row[0] for row in colliders))
        state.wire = live_overlay.vertices(row[1:] for row in colliders if row[0] not in state.hidden_colliders)
    else:
        state.wire = []
    state.dirty = False
    state.animation_dirty = False
    state.error = ''


def _state(context, armature):
    key = armature.as_pointer()
    state = _STATES.get(key)
    if state and (state.scene != context.scene or state.view_layer != context.view_layer):
        _STATES.pop(key).close()
    if key not in _STATES:
        _STATES[key] = _State(context.scene, context.view_layer, armature)
    return _STATES[key]


def _update(context, state, **options):
    try:
        _advance(context, state, **options)
    except (OSError, ValueError, RuntimeError, ReferenceError, KeyError) as error:
        state.error = str(error)
        state.detach()
        state.previous = None
        state.previous_animated = None


def _playback_active(context):
    return bool(_capture_playing or (context.screen and context.screen.is_animation_playing))


def begin_capture(context):
    """Enable forward physics stepping for offline frame-by-frame capture (e.g. GIF recording).

    Returns True when at least one armature in the scene has live swing enabled.
    """
    global _capture_playing
    scene = getattr(context, 'scene', None)
    view_layer = getattr(context, 'view_layer', None)
    objects = getattr(scene, 'objects', None) if scene is not None else None
    if view_layer is None or objects is None:
        return False
    enabled = [obj for obj in objects if _is_enabled_armature(obj, view_layer)]
    if not enabled:
        return False
    for armature in enabled:
        state = _state(context, armature)
        state.previous = None
        state.previous_animated = None
        state.fraction = 0.0
        state.held_frame_time = None
        state.dirty = True
    _capture_playing = True
    return True


def end_capture():
    """Restore normal playback detection after offline capture finishes or cancels."""
    global _capture_playing
    _capture_playing = False


def _is_enabled_armature(obj, view_layer):
    return (obj.type == 'ARMATURE' and obj.sub_live_swing_enabled
            and obj.mode != 'EDIT' and obj.data.pose_position != 'REST'
            and obj.name in view_layer.objects and obj.is_editable and obj.data.is_editable)


def sync_frame(scene):
    """Advance active live swing states for the current frame without scanning the whole scene."""
    global _busy
    if not _STATES or _busy or _sampling or _suspended or bpy.app.is_job_running('RENDER'):
        return
    context = bpy.context
    if context.scene != scene or context.view_layer is None:
        return
    view_layer = context.view_layer
    playing = _playback_active(context)
    _busy = True
    try:
        for key, state in list(_STATES.items()):
            try:
                armature = state.armature
                valid = (state.scene == scene and state.view_layer == view_layer
                         and armature.name in scene.objects and _is_enabled_armature(armature, view_layer))
            except ReferenceError:
                valid = False
            if not valid:
                _STATES.pop(key, None)
                if state is not None:
                    state.close()
                continue
            _update(context, state, playing=playing, redraw=False)
    finally:
        _busy = False


def _timer():
    global _busy
    if _busy or _suspended or bpy.app.is_job_running('RENDER'):
        return .05
    context = bpy.context
    scene = context.scene
    if scene is None or context.view_layer is None:
        return .2
    view_layer = context.view_layer
    enabled = {obj.as_pointer(): obj for obj in scene.objects if _is_enabled_armature(obj, view_layer)}
    _busy = True
    try:
        for key, state in list(_STATES.items()):
            if key not in enabled or state.scene != scene or state.view_layer != view_layer:
                _STATES.pop(key).close()
        playing = _playback_active(context)
        for armature in enabled.values():
            _update(context, _state(context, armature), playing=playing, redraw=True)
    finally:
        _busy = False
    if not enabled:
        return .2
    start, end = _playback_range(scene)
    if playing and start != end:
        # frame_change_post drives every playback frame; keep timer low-frequency for config checks.
        return .1
    return 1. / 60.


@persistent
def _frame_changed(scene, _depsgraph=None):
    if _STATES and not _sampling and scene == bpy.context.scene:
        sync_frame(scene)


def _clear():
    global _capture_playing
    _capture_playing = False
    for state in tuple(_STATES.values()):
        state.close()
    _STATES.clear()


@persistent
def _save_pre(_):
    for state in _STATES.values():
        state.detach()
        if state.overlay is not None:
            layer, hidden = state.overlay
            try:
                layer.hide_viewport = hidden
            except ReferenceError:
                pass


@persistent
def _reload_pre(_):
    _clear()


@persistent
def _reload_post(_):
    # Undo and older in-memory Blender snapshots can reintroduce temporary IDs.
    for obj in tuple(bpy.data.objects):
        if obj.type == 'ARMATURE':
            for bone in obj.pose.bones:
                for constraint in list(bone.constraints):
                    if constraint.name.startswith(_CONSTRAINT) and getattr(constraint, 'target', None) is not None:
                        if constraint.target.get(_TAG) is not None:
                            bone.constraints.remove(constraint)
    for obj in tuple(bpy.data.objects):
        if obj.get(_TAG) is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
    _remove_empty_collections()


def _enable_changed(armature, context):
    if not armature.sub_live_swing_enabled:
        state = _STATES.pop(armature.as_pointer(), None)
        if state:
            state.close()
    elif context is not None and context.scene is not None and context.view_layer is not None:
        if _is_enabled_armature(armature, context.view_layer):
            _state(context, armature)


def _settings_changed(armature, _context):
    state = _STATES.get(armature.as_pointer())
    if state:
        state.dirty = True


@persistent
def _mark_dirty(_scene, depsgraph):
    if _busy or _suspended or _updating or not _STATES:
        return
    playing = _playback_active(bpy.context)
    for update in depsgraph.updates:
        data = update.id.original
        if isinstance(data, bpy.types.Object):
            state = _STATES.get(data.as_pointer())
            if state:
                state.dirty = True
                if not playing:
                    state.invalidate_plan()
        elif isinstance(data, (bpy.types.Action, bpy.types.Armature)):
            for state in _STATES.values():
                try:
                    affects_pose = isinstance(data, bpy.types.Action) or state.armature.data == data
                except ReferenceError:
                    continue
                if affects_pose:
                    state.dirty = True
                    if isinstance(data, bpy.types.Action):
                        state.animation_dirty = True
                    else:
                        state.skeleton_dirty = True
                        state.invalidate_plan()


def _draw_collisions():
    context = bpy.context
    if not context.space_data.overlay.show_overlays:
        return
    for state in _STATES.values():
        if state.scene != context.scene or not state.wire:
            continue
        try:
            if state.armature.visible_get(view_layer=context.view_layer, viewport=context.space_data):
                live_overlay.draw(state.wire)
        except ReferenceError:
            continue


class SUB_OP_live_swing_browse_prc(bpy.types.Operator):
    bl_idname = 'sub.live_swing_browse_prc'
    bl_label = 'Select Swing PRC'
    bl_description = 'Browse for a Swing .prc file to preview'
    bl_options = {'INTERNAL'}

    filter_glob: StringProperty(default='*.prc', options={'HIDDEN'})
    filepath: StringProperty(subtype='FILE_PATH')

    @classmethod
    def poll(cls, context):
        obj = context.object
        return bool(obj and obj.type == 'ARMATURE')

    def invoke(self, context, _event):
        armature = context.object
        ssp = context.scene.sub_scene_properties
        current = armature.sub_live_swing_prc.strip()
        if current:
            self.filepath = bpy.path.abspath(current)
        elif ssp.last_swing_directory:
            self.filepath = str(Path(ssp.last_swing_directory) / 'swing.prc')
        elif ssp.last_imported_model_path:
            model_str = str(Path(ssp.last_imported_model_path))
            if '/model/' in model_str or '\\model\\' in model_str:
                motion_dir = Path(model_str.replace('/model/', '/motion/').replace('\\model\\', '\\motion\\'))
                self.filepath = str(motion_dir / 'swing.prc') if motion_dir.exists() else 'swing.prc'
            else:
                self.filepath = 'swing.prc'
        else:
            self.filepath = 'swing.prc'
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        path = Path(bpy.path.abspath(self.filepath))
        if path.suffix.lower() != '.prc':
            self.report({'ERROR'}, 'Choose a .prc file')
            return {'CANCELLED'}
        if not path.is_file():
            self.report({'ERROR'}, f'File not found: {path.name}')
            return {'CANCELLED'}
        context.object.sub_live_swing_prc = str(path)
        context.scene.sub_scene_properties.last_swing_directory = str(path.parent)
        return {'FINISHED'}


class SUB_OP_live_swing_command(bpy.types.Operator):
    bl_idname = 'sub.live_swing_command'
    bl_label = 'Live Swing Physics'
    bl_description = 'Reset the swing simulation or advance one 60 Hz step at the current pose'
    bl_options = {'INTERNAL'}

    command: EnumProperty(items=(('RESET', 'Reset', ''), ('STEP', 'Step 1/60', '')))

    @classmethod
    def poll(cls, context):
        obj = context.object
        if not obj or obj.type != 'ARMATURE' or not obj.sub_live_swing_enabled:
            return False
        if obj.mode == 'EDIT':
            cls.poll_message_set('Exit Edit Mode to preview live swing physics')
            return False
        if obj.data.pose_position == 'REST':
            cls.poll_message_set('Switch armature to Pose Position to preview live swing physics')
            return False
        return True

    def execute(self, context):
        global _busy
        state = _state(context, context.object)
        _busy = True
        try:
            _update(context, state, command=self.command)
        finally:
            _busy = False
        if state.error or state.binding_error:
            self.report({'WARNING'}, state.error or state.binding_error)
            return {'CANCELLED'}
        return {'FINISHED'}


class SUB_OP_live_swing_collider_visibility(bpy.types.Operator):
    bl_idname = 'sub.live_swing_collider_visibility'
    bl_label = 'Toggle Swing Collider'
    bl_options = {'INTERNAL'}

    collider: StringProperty()

    def execute(self, context):
        armature = context.object
        state = _STATES.get(armature.as_pointer()) if armature else None
        if state is None or self.collider not in state.collider_names:
            return {'CANCELLED'}
        state.hidden_colliders.symmetric_difference_update((self.collider,))
        state.dirty = True
        return {'FINISHED'}


def draw(layout, context):
    armature = context.object
    box = layout.box()
    box.prop(armature, 'sub_live_swing_enabled')
    if not armature.sub_live_swing_enabled:
        return
    if armature.mode == 'EDIT':
        box.label(text='Exit Edit Mode to preview live swing', icon='INFO')
    elif armature.data.pose_position == 'REST':
        box.label(text='Switch armature to Pose Position to preview', icon='INFO')
    box.prop(armature, 'sub_live_swing_source')
    if armature.sub_live_swing_source == 'FILE':
        row = box.row(align=True)
        row.prop(armature, 'sub_live_swing_prc')
        row.operator(SUB_OP_live_swing_browse_prc.bl_idname, text='', icon='FILEBROWSER')
    elif len(armature.data.sub_swing_data.swing_bone_chains) == 0:
        box.label(text='No swing chains on this rig yet', icon='INFO')
    row = box.row(align=True)
    row.prop(armature, 'sub_live_swing_paused', toggle=True)
    row.operator(SUB_OP_live_swing_command.bl_idname, text='Reset').command = 'RESET'
    row.operator(SUB_OP_live_swing_command.bl_idname, text='Step 1/60 s').command = 'STEP'
    box.prop(armature, 'sub_live_swing_wind_axes')
    box.prop(armature, 'sub_live_swing_wind')
    box.prop(armature, 'sub_live_swing_show_collisions')
    box.prop(armature, 'sub_live_swing_whole_frames')
    state = _STATES.get(armature.as_pointer())
    if state:
        if armature.sub_live_swing_show_collisions and state.collider_names and state.path is not None:
            expanded = armature.sub_live_swing_collider_list
            box.prop(armature, 'sub_live_swing_collider_list', icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT',
                     emboss=False)
            if expanded:
                from ...dependencies import pyprc
                for name in state.collider_names:
                    icon = 'HIDE_ON' if name in state.hidden_colliders else 'HIDE_OFF'
                    label = str(pyprc.hash(int(name, 16))) or name
                    box.operator(SUB_OP_live_swing_collider_visibility.bl_idname, text=label,
                                 icon=icon, emboss=False).collider = name
        if state.error:
            box.label(text=state.error, icon='ERROR')
        elif state.binding_error:
            box.label(text='Using the previous swing source. ' + state.binding_error, icon='ERROR')
        for warning in state.status.get('warnings', ()):
            box.label(text=warning, icon='INFO')


_HANDLERS = (('save_pre', _save_pre), ('load_pre', _reload_pre), ('load_post', _reload_post),
             ('undo_pre', _reload_pre), ('undo_post', _reload_post),
             ('redo_pre', _reload_pre), ('redo_post', _reload_post),
             ('depsgraph_update_post', _mark_dirty), ('frame_change_post', _frame_changed))


def register():
    global _draw_handler
    bpy.utils.register_class(SUB_OP_live_swing_browse_prc)
    bpy.utils.register_class(SUB_OP_live_swing_command)
    bpy.utils.register_class(SUB_OP_live_swing_collider_visibility)
    bpy.types.Object.sub_live_swing_enabled = BoolProperty(
        name='Live Swing Physics', description='Preview the armature’s swing simulation during playback',
        update=_enable_changed)
    bpy.types.Object.sub_live_swing_paused = BoolProperty(
        name='Pause Physics', description='Freeze swing dynamics while animation continues',
        update=_settings_changed)
    bpy.types.Object.sub_live_swing_wind = FloatVectorProperty(
        name='Wind', description='Preview wind force in the selected world axes',
        size=3, subtype='XYZ', update=_settings_changed)
    bpy.types.Object.sub_live_swing_wind_axes = EnumProperty(
        name='Wind Axes',
        items=(('BLENDER', 'Blender', 'Use Blender world axes with Z up'),
               ('GAME', 'Smash (Y-Up)', 'Enter wind XYZ values in Smash game-space axes with Y up')),
        default='BLENDER', update=_settings_changed)
    bpy.types.Object.sub_live_swing_show_collisions = BoolProperty(
        name='Show Collisions', description='Show the swing collision overlays during live preview',
        update=_settings_changed)
    bpy.types.Object.sub_live_swing_whole_frames = BoolProperty(
        name='Whole Frames', description='Display complete physics steps without interpolation',
        update=_settings_changed)
    bpy.types.Object.sub_live_swing_source = EnumProperty(
        name='Source', items=(('RIG', 'Editable Swing Data', 'Preview the armature’s swing settings'),
                              ('FILE', 'Swing PRC File', 'Preview a Swing PRC without changing the armature’s swing settings')),
        update=_settings_changed)
    bpy.types.Object.sub_live_swing_prc = StringProperty(
        name='Swing PRC', description='Path to a Swing .prc file to preview', update=_settings_changed)
    bpy.types.Object.sub_live_swing_collider_list = BoolProperty(name='Collision Shapes')
    for name, handler in _HANDLERS:
        getattr(bpy.app.handlers, name).append(handler)
    bpy.app.timers.register(_timer, first_interval=.2, persistent=True)
    if not bpy.app.background:
        _draw_handler = bpy.types.SpaceView3D.draw_handler_add(_draw_collisions, (), 'WINDOW', 'POST_VIEW')


def unregister():
    global _draw_handler
    if _draw_handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handler, 'WINDOW')
        _draw_handler = None
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    _clear()
    for name, handler in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        if handler in handlers:
            handlers.remove(handler)
    for name in ('sub_live_swing_collider_list', 'sub_live_swing_prc', 'sub_live_swing_source', 'sub_live_swing_whole_frames',
                 'sub_live_swing_show_collisions', 'sub_live_swing_wind_axes', 'sub_live_swing_wind',
                 'sub_live_swing_paused', 'sub_live_swing_enabled'):
        if hasattr(bpy.types.Object, name):
            delattr(bpy.types.Object, name)
    if SUB_OP_live_swing_browse_prc.is_registered:
        bpy.utils.unregister_class(SUB_OP_live_swing_browse_prc)
    if SUB_OP_live_swing_command.is_registered:
        bpy.utils.unregister_class(SUB_OP_live_swing_command)
    if SUB_OP_live_swing_collider_visibility.is_registered:
        bpy.utils.unregister_class(SUB_OP_live_swing_collider_visibility)
