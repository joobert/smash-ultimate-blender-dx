"""Bake evaluated visual transforms, with isolated Blender processes per batch.

No Blender RNA or dependency graph is accessed by Python worker threads.
Every clip starts from rest and writes complete transforms, including rest keys,
unless ``skip_unkeyed`` asks for sparse clips (bones the source never keys and
that stay at rest get no curves).
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

import bpy
import numpy as np
from mathutils import Matrix, Quaternion

from ..fcurve_compat import (
    _get_or_create_channelbag,
    action_frame_range_safe,
    ensure_fcurve_for_datablock,
)
from ...core.blender_compat import (
    assign_action,
    ensure_action_slot,
    slot_display_name,
    slot_id_type,
    uses_legacy_action_fcurves,
)

# Only pay subprocess startup + snapshot save cost when bulk work justifies it.
_PARALLEL_MIN_ACTIONS = 28
_PARALLEL_MIN_TOTAL_FRAMES = 4200
_CONST_CHANNEL_EPS = 1e-6
_REST_CHANNEL_EPS = 1e-5
_TRANSFORM_PROPS = frozenset((
    'location', 'scale', 'rotation_euler', 'rotation_quaternion', 'rotation_axis_angle',
))
_BONE_PATH_RE = re.compile(r'^pose\.bones\["((?:[^"\\]|\\.)+)"\]\.(\w+)$')

_INTERP_ENUM_CACHE: dict[str, int | None] = {}
_ADDON_ROOT_PREFIX = (
    __package__.rsplit('.source.anim.retargeting', 1)[0] + '.'
    if __package__ and '.source.anim.retargeting' in __package__
    else ''
)


def _interpolation_enum_value(identifier: str) -> int | None:
    if identifier in _INTERP_ENUM_CACHE:
        return _INTERP_ENUM_CACHE[identifier]
    try:
        val = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items[identifier].value
    except (AttributeError, KeyError, TypeError):
        val = None
    _INTERP_ENUM_CACHE[identifier] = val
    return val


@contextmanager
def _suspend_addon_handlers():
    """Temporarily pause this add-on's frame/depsgraph handlers during baking.

    Matches the isolated ``--factory-startup`` worker environment and prevents
    UI/viewport/IK-visibility handlers from firing on every sampled frame,
    while leaving third-party handlers and SourceObjectBakeLock untouched.
    """
    if not _ADDON_ROOT_PREFIX or getattr(bpy, 'app', None) is None:
        yield
        return
    handlers_ns = getattr(bpy.app, 'handlers', None)
    if handlers_ns is None:
        yield
        return
    saved: list[tuple[list, list]] = []
    try:
        for attr in ('frame_change_pre', 'frame_change_post', 'depsgraph_update_pre', 'depsgraph_update_post'):
            hlist = getattr(handlers_ns, attr, None)
            if not hlist:
                continue
            removed = [
                fn for fn in hlist
                if (getattr(fn, '__module__', '') or '').startswith(_ADDON_ROOT_PREFIX)
                and getattr(fn, '__name__', '') != '_source_object_bake_lock_handler'
            ]
            if removed:
                saved.append((hlist, removed))
                for fn in removed:
                    try:
                        hlist.remove(fn)
                    except ValueError:
                        pass
        yield
    finally:
        for hlist, removed in saved:
            for fn in removed:
                if fn not in hlist:
                    hlist.append(fn)


def load_baked_action(armature, action):
    if armature is None or action is None or armature.type != 'ARMATURE':
        return False
    armature.animation_data_create()
    _reset_pose(armature)
    assign_action(armature.animation_data, action)
    sap = bpy.data.actions.get(f"{armature.name} {action.name} SAP Data")
    if sap is not None:
        armature.data.animation_data_create()
        assign_action(armature.data.animation_data, sap)
    try:
        from . import guided
        guided._invalidate_smash_viewport()
    except (ImportError, AttributeError):
        pass
    bpy.context.view_layer.update()
    return True


def _driving_slot(source, action, slot_handle=None):
    slots = getattr(action, 'slots', ())
    slot = next((s for s in slots if s.handle == slot_handle), None)
    if slot is None:
        object_slots = [s for s in slots if slot_id_type(s) == 'OBJECT']
        populated = []
        for candidate in object_slots:
            if any(
                bag is not None and len(bag.fcurves) > 0
                for layer in action.layers for strip in layer.strips
                for bag in [strip.channelbag(candidate, ensure=False)]
            ):
                populated.append(candidate)
        # Imported legacy clips may have an unrelated slot name, plus an empty owner slot.
        candidates = populated or object_slots
        slot = next((s for s in candidates if slot_display_name(s) == source.name),
                    candidates[0] if candidates else None)
    return slot


def _assign_driving_action(source, action, slot_handle=None):
    source.animation_data_create()
    source.animation_data.action = action
    if action is None:
        return
    slot = _driving_slot(source, action, slot_handle)
    if slot is not None:
        source.animation_data.action_slot = slot
    else:
        assign_action(source.animation_data, action)


def _reset_pose(armature):
    # Reset all rotation representations: actions may use a different one.
    # Preserve bones with the "_RET" suffix: these are the retarget helper
    # bones users can manually tweak (pose offsets / constraints) and those
    # tweaks must survive every baked clip, not just the first one.
    for bone in armature.pose.bones:
        if bone.name.endswith("_RET"):
            continue
        bone.location = (0.0, 0.0, 0.0)
        bone.rotation_euler = (0.0, 0.0, 0.0)
        bone.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        bone.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
        bone.scale = (1.0, 1.0, 1.0)


def _decompose_sequence(matrices, mode):
    n = len(matrices)
    locations = np.empty((n, 3), dtype=np.float32)
    scales = np.empty((n, 3), dtype=np.float32)
    if mode == 'QUATERNION':
        rotations = np.empty((n, 4), dtype=np.float32)
        pw = px = py = pz = 0.0
        for i, matrix in enumerate(matrices):
            loc, quat, scale = matrix.decompose()
            w, x, y, z = quat.w, quat.x, quat.y, quat.z
            if i > 0 and (w * pw + x * px + y * py + z * pz) < 0.0:
                w, x, y, z = -w, -x, -y, -z
            pw, px, py, pz = w, x, y, z
            locations[i, 0] = loc.x
            locations[i, 1] = loc.y
            locations[i, 2] = loc.z
            rotations[i, 0] = w
            rotations[i, 1] = x
            rotations[i, 2] = y
            rotations[i, 3] = z
            scales[i, 0] = scale.x
            scales[i, 1] = scale.y
            scales[i, 2] = scale.z
        return locations, rotations, scales
    if mode == 'AXIS_ANGLE':
        rotations = np.empty((n, 4), dtype=np.float32)
        for i, matrix in enumerate(matrices):
            loc, quat, scale = matrix.decompose()
            axis, angle = quat.to_axis_angle()
            locations[i, 0] = loc.x
            locations[i, 1] = loc.y
            locations[i, 2] = loc.z
            rotations[i, 0] = angle
            rotations[i, 1] = axis.x
            rotations[i, 2] = axis.y
            rotations[i, 3] = axis.z
            scales[i, 0] = scale.x
            scales[i, 1] = scale.y
            scales[i, 2] = scale.z
        return locations, rotations, scales
    rotations = np.empty((n, 3), dtype=np.float32)
    previous = None
    for i, matrix in enumerate(matrices):
        loc, quat, scale = matrix.decompose()
        rot = quat.to_euler(mode, previous) if previous is not None else quat.to_euler(mode)
        previous = rot
        locations[i, 0] = loc.x
        locations[i, 1] = loc.y
        locations[i, 2] = loc.z
        rotations[i, 0] = rot.x
        rotations[i, 1] = rot.y
        rotations[i, 2] = rot.z
        scales[i, 0] = scale.x
        scales[i, 1] = scale.y
        scales[i, 2] = scale.z
    return locations, rotations, scales


def _decompose_basis_batch(Bmat: np.ndarray):
    """Vectorized decompose of ``(K, F, 4, 4)`` float64 affine matrices.

    Returns ``(locs_f32, quats_f64, scales_f32, sheared_mask)`` where
    ``sheared_mask`` flags any ``(k, f)`` entry whose upper-3x3 columns are not
    orthogonal (or degenerate) so the caller can fall back to Blender's exact
    ``Matrix.decompose()`` only for those entries.
    """
    K, F = Bmat.shape[:2]
    locs = Bmat[:, :, :3, 3].astype(np.float32)
    R3 = Bmat[:, :, :3, :3]
    c0_v = R3[:, :, :, 0]
    c1_v = R3[:, :, :, 1]
    c2_v = R3[:, :, :, 2]
    sx = np.linalg.norm(c0_v, axis=-1)
    sy = np.linalg.norm(c1_v, axis=-1)
    sz = np.linalg.norm(c2_v, axis=-1)
    dets = np.linalg.det(R3)
    sx = np.where(dets < 0.0, -sx, sx)
    scales = np.stack((sx, sy, sz), axis=-1).astype(np.float32)

    degenerate = (np.abs(sx) <= 1e-10) | (np.abs(sy) <= 1e-10) | (np.abs(sz) <= 1e-10)
    safe_sx = np.where(np.abs(sx) > 1e-10, sx, 1.0)
    safe_sy = np.where(np.abs(sy) > 1e-10, sy, 1.0)
    safe_sz = np.where(np.abs(sz) > 1e-10, sz, 1.0)
    R = np.empty_like(R3)
    R[:, :, :, 0] = c0_v / safe_sx[:, :, None]
    R[:, :, :, 1] = c1_v / safe_sy[:, :, None]
    R[:, :, :, 2] = c2_v / safe_sz[:, :, None]

    # Detect non-orthogonal (sheared) upper-3x3 blocks so mathutils.Matrix.decompose
    # handles polar decomposition identically to Blender.
    d01 = np.abs(np.einsum('kfi,kfi->kf', R[:, :, :, 0], R[:, :, :, 1]))
    d02 = np.abs(np.einsum('kfi,kfi->kf', R[:, :, :, 0], R[:, :, :, 2]))
    d12 = np.abs(np.einsum('kfi,kfi->kf', R[:, :, :, 1], R[:, :, :, 2]))
    sheared = degenerate | (d01 > 1e-4) | (d02 > 1e-4) | (d12 > 1e-4)

    r00, r01, r02 = R[:, :, 0, 0], R[:, :, 0, 1], R[:, :, 0, 2]
    r10, r11, r12 = R[:, :, 1, 0], R[:, :, 1, 1], R[:, :, 1, 2]
    r20, r21, r22 = R[:, :, 2, 0], R[:, :, 2, 1], R[:, :, 2, 2]
    tr = r00 + r11 + r22
    q = np.empty((K, F, 4), dtype=np.float64)
    m0 = tr > 0.0
    m1 = (~m0) & (r00 >= r11) & (r00 >= r22)
    m2 = (~m0) & (~m1) & (r11 >= r22)
    m3 = (~m0) & (~m1) & (~m2)
    if np.any(m0):
        s = np.sqrt(np.maximum(tr[m0] + 1.0, 1e-20)) * 2.0
        q[m0, 0] = 0.25 * s
        q[m0, 1] = (r21[m0] - r12[m0]) / s
        q[m0, 2] = (r02[m0] - r20[m0]) / s
        q[m0, 3] = (r10[m0] - r01[m0]) / s
    if np.any(m1):
        s = np.sqrt(np.maximum(1.0 + r00[m1] - r11[m1] - r22[m1], 1e-20)) * 2.0
        q[m1, 0] = (r21[m1] - r12[m1]) / s
        q[m1, 1] = 0.25 * s
        q[m1, 2] = (r01[m1] + r10[m1]) / s
        q[m1, 3] = (r02[m1] + r20[m1]) / s
    if np.any(m2):
        s = np.sqrt(np.maximum(1.0 + r11[m2] - r00[m2] - r22[m2], 1e-20)) * 2.0
        q[m2, 0] = (r02[m2] - r20[m2]) / s
        q[m2, 1] = (r01[m2] + r10[m2]) / s
        q[m2, 2] = 0.25 * s
        q[m2, 3] = (r12[m2] + r21[m2]) / s
    if np.any(m3):
        s = np.sqrt(np.maximum(1.0 + r22[m3] - r00[m3] - r11[m3], 1e-20)) * 2.0
        q[m3, 0] = (r10[m3] - r01[m3]) / s
        q[m3, 1] = (r02[m3] + r20[m3]) / s
        q[m3, 2] = (r12[m3] + r21[m3]) / s
        q[m3, 3] = 0.25 * s
    qn = np.linalg.norm(q, axis=-1, keepdims=True)
    q /= np.where(qn > 1e-12, qn, 1.0)
    return locs, q, scales, sheared


def _collect_eval_dependencies(source, dest):
    """Collect minimal object set needed to evaluate ``dest`` driven by ``source``.

    Returns ``(objects, uses_scene_driver)``. When ``uses_scene_driver`` is
    True, callers should fall back to evaluating on the original scene so any
    scene-targeted drivers still read the active scene.
    """
    needed = set()
    uses_scene_driver = False
    queue = [obj for obj in (source, dest) if obj is not None]
    while queue:
        obj = queue.pop()
        if obj is None or obj in needed:
            continue
        needed.add(obj)
        if getattr(obj, 'parent', None) is not None:
            queue.append(obj.parent)
        for con in getattr(obj, 'constraints', ()):
            for attr in ('target', 'pole_target', 'object', 'space_object'):
                t = getattr(con, attr, None)
                if isinstance(t, bpy.types.Object):
                    queue.append(t)
            for ct in getattr(con, 'targets', ()):
                t = getattr(ct, 'target', None)
                if isinstance(t, bpy.types.Object):
                    queue.append(t)
        pose = getattr(obj, 'pose', None)
        if pose is not None:
            for pb in pose.bones:
                for con in pb.constraints:
                    for attr in ('target', 'pole_target', 'object', 'space_object'):
                        t = getattr(con, attr, None)
                        if isinstance(t, bpy.types.Object):
                            queue.append(t)
                    for ct in getattr(con, 'targets', ()):
                        t = getattr(ct, 'target', None)
                        if isinstance(t, bpy.types.Object):
                            queue.append(t)
        if getattr(obj, 'type', None) != 'ARMATURE':
            for mod in getattr(obj, 'modifiers', ()):
                for attr in ('object', 'target', 'mirror_object', 'origin'):
                    t = getattr(mod, attr, None)
                    if isinstance(t, bpy.types.Object):
                        queue.append(t)
        for id_block in (obj, getattr(obj, 'data', None)):
            ad = getattr(id_block, 'animation_data', None)
            if ad is None:
                continue
            for fc in getattr(ad, 'drivers', ()):
                drv = getattr(fc, 'driver', None)
                if drv is None:
                    continue
                for var in getattr(drv, 'variables', ()):
                    for tgt in getattr(var, 'targets', ()):
                        tid = getattr(tgt, 'id', None)
                        if isinstance(tid, bpy.types.Scene) or getattr(tgt, 'id_type', None) == 'SCENE':
                            uses_scene_driver = True
                        elif isinstance(tid, bpy.types.Object):
                            queue.append(tid)
    return needed, uses_scene_driver


@contextmanager
def _evaluation_scene(context, source, dest):
    """Evaluate armatures in a lightweight scene without unrelated skinned meshes.

    Never holds ``context.temp_override(scene=tmp_scene, view_layer=tmp_vl)``
    across yields: callers such as ``bake_visual_actions`` run progress badge
    redraws (``bpy.ops.wm.redraw_timer``) between yielded clips, and nesting a
    window override inside a temporary scene override crashes Blender 5.2 in
    ``deg_update_eval_copy_datablock``. Falls back cleanly to ``context.scene``
    when a driver targets a Scene datablock or when the scene has no extra
    objects.
    """
    orig_scene = context.scene
    deps, uses_scene_driver = _collect_eval_dependencies(source, dest)
    if uses_scene_driver or len(orig_scene.objects) <= len(deps):
        yield orig_scene, context.view_layer, context.evaluated_depsgraph_get
        return

    tmp_scene = bpy.data.scenes.new('__ultimate_bake_eval')
    try:
        tmp_scene.render.fps = orig_scene.render.fps
        tmp_scene.render.fps_base = orig_scene.render.fps_base
        tmp_scene.frame_step = orig_scene.frame_step
        for obj in deps:
            tmp_scene.collection.objects.link(obj)
        tmp_vl = tmp_scene.view_layers[0]

        def _get_dg():
            if context.scene == tmp_scene and context.view_layer == tmp_vl:
                return context.evaluated_depsgraph_get()
            with context.temp_override(scene=tmp_scene, view_layer=tmp_vl):
                return context.evaluated_depsgraph_get()

        yield tmp_scene, tmp_vl, _get_dg
    finally:
        try:
            bpy.data.scenes.remove(tmp_scene, do_unlink=True)
        except Exception:
            pass


class _RigSamplePlan:
    """Precomputed rest-pose constants and bone metadata reused across all clips."""

    __slots__ = (
        'names', 'n_bones', 'modes', 'in_order', 'parent_idx',
        'rest_inv', 'rest_rel_inv', 'rest_rel_np', 'fast_ok', 'has_parent',
        'active_indices', 'active_fast_roots', 'active_fast_children',
        'active_fast_child_parents', 'active_fast_uniq_parents',
        'active_fast_parent_inv_map', 'active_fast_all', 'active_slow',
        'quat_indices', 'aa_indices', 'aa_identity',
        'use_foreach_matrix',
    )

    def __init__(self, source, dest, names):
        self.names = list(names)
        self.n_bones = len(self.names)
        pose_bones = dest.pose.bones
        data_bones = dest.data.bones
        self.modes = [pose_bones[n].rotation_mode for n in self.names]
        self.in_order = (
            len(pose_bones) == self.n_bones
            and all(pb.name == n for pb, n in zip(pose_bones, self.names))
        )
        bone_idx = {n: i for i, n in enumerate(self.names)}
        self.parent_idx = [-1] * self.n_bones
        self.rest_inv = [None] * self.n_bones
        self.rest_rel_inv = [None] * self.n_bones
        self.fast_ok = [False] * self.n_bones

        for bi, n in enumerate(self.names):
            b = data_bones[n]
            ml = b.matrix_local
            ml_det = abs(ml.determinant())
            ml_inv = ml.inverted_safe()
            self.rest_inv[bi] = ml_inv
            parent = b.parent
            if parent is not None and parent.name in bone_idx:
                pi = bone_idx[parent.name]
                self.parent_idx[bi] = pi
                self.rest_rel_inv[bi] = ml_inv @ parent.matrix_local
                self.fast_ok[bi] = (
                    b.inherit_scale == 'FULL'
                    and b.use_inherit_rotation
                    and b.use_local_location
                    and ml_det > 1e-12
                    and abs(parent.matrix_local.determinant()) > 1e-12
                )
            else:
                self.rest_rel_inv[bi] = ml_inv
                self.fast_ok[bi] = (parent is None and ml_det > 1e-12)

        self.rest_rel_np = (
            np.array([np.array(m, dtype=np.float64) for m in self.rest_rel_inv], dtype=np.float64)
            if self.n_bones else np.empty((0, 4, 4), dtype=np.float64)
        )
        self.has_parent = dest.parent is not None

        # Determine which bones can ever deviate from identity local basis.
        can_skip_rest = False
        if source != dest:
            ad = getattr(dest, 'animation_data', None)
            data_ad = getattr(dest.data, 'animation_data', None)
            has_nla = bool(ad and ad.use_nla and len(ad.nla_tracks) > 0)
            has_pose_drivers = bool(
                (ad and any('pose.bones[' in (fc.data_path or '') for fc in ad.drivers))
                or (data_ad and len(data_ad.drivers) > 0)
            )
            can_skip_rest = not has_nla and not has_pose_drivers

        if can_skip_rest:
            active_set = set()
            for bi, n in enumerate(self.names):
                pb = pose_bones[n]
                if self.parent_idx[bi] < 0 or not self.fast_ok[bi] or n.endswith('_RET') or len(pb.constraints) > 0:
                    active_set.add(bi)
                for con in pb.constraints:
                    ctype = getattr(con, 'type', '')
                    if ctype in {'IK', 'SPLINE_IK'}:
                        chain = int(getattr(con, 'chain_count', 0) or 0)
                        cur = self.parent_idx[bi]
                        steps = 0
                        while cur >= 0 and (chain == 0 or steps < chain):
                            active_set.add(cur)
                            cur = self.parent_idx[cur]
                            steps += 1
            self.active_indices = sorted(active_set)
        else:
            self.active_indices = list(range(self.n_bones))

        fast_roots = [bi for bi in self.active_indices if self.fast_ok[bi] and self.parent_idx[bi] < 0]
        fast_children = [bi for bi in self.active_indices if self.fast_ok[bi] and self.parent_idx[bi] >= 0]
        self.active_fast_roots = np.array(fast_roots, dtype=np.intp)
        self.active_fast_children = np.array(fast_children, dtype=np.intp)
        self.active_fast_child_parents = np.array(
            [self.parent_idx[bi] for bi in fast_children], dtype=np.intp
        )
        if len(fast_children):
            uniq_p, inv_map = np.unique(self.active_fast_child_parents, return_inverse=True)
            self.active_fast_uniq_parents = uniq_p
            self.active_fast_parent_inv_map = inv_map
        else:
            self.active_fast_uniq_parents = np.empty(0, dtype=np.intp)
            self.active_fast_parent_inv_map = np.empty(0, dtype=np.intp)
        self.active_fast_all = np.array(
            [bi for bi in self.active_indices if self.fast_ok[bi]], dtype=np.intp
        )
        self.active_slow = [bi for bi in self.active_indices if not self.fast_ok[bi]]

        self.quat_indices = [i for i, m in enumerate(self.modes) if m == 'QUATERNION']
        self.aa_indices = [i for i, m in enumerate(self.modes) if m == 'AXIS_ANGLE']
        axis, angle = Quaternion().to_axis_angle()
        self.aa_identity = (float(angle), float(axis.x), float(axis.y), float(axis.z))
        # PoseBones.foreach_get('matrix', ...) is a single C memcpy in Blender 4.x/5.x
        # when names match dest.pose.bones in order and we have fast-path bones.
        self.use_foreach_matrix = (
            self.in_order
            and len(self.active_fast_all) > 0
            and hasattr(pose_bones, 'foreach_get')
        )


def run_bake_steps(steps):
    """Drain the same bake synchronously for scripts, workers and background Blender."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def _sample_action_packed(*args, **kwargs):
    return run_bake_steps(_sample_steps(*args, **kwargs))


_DELTA_DEFAULTS = {
    'delta_location': (0, 0, 0), 'delta_scale': (1, 1, 1),
    'delta_rotation_euler': (0, 0, 0), 'delta_rotation_quaternion': (1, 0, 0, 0),
}


def _action_slot_fcurves(obj, action):
    from ..fcurve_compat import get_all_action_fcurves

    slot = _driving_slot(obj, action)
    if slot is None:
        yield from get_all_action_fcurves(action, id_type='OBJECT')
        return
    for layer in action.layers:
        for strip in layer.strips:
            bag = strip.channelbag(slot, ensure=False)
            if bag is not None:
                yield from bag.fcurves


def _placement_curves(obj, actions):
    from ..fcurve_compat import get_fcurves_for_assigned_slot

    anim = getattr(obj, 'animation_data', None)
    if anim is None:
        return
    yield from anim.drivers
    yield from get_fcurves_for_assigned_slot(obj)
    if anim.use_nla:
        for track in anim.nla_tracks:
            if track.mute:
                continue
            for strip in track.strips:
                if not strip.mute and strip.action is not None:
                    yield from _action_slot_fcurves(obj, strip.action)
    # A pose-only action leaves object channels at the last evaluated value
    # of the previous clip. Use the same slots the sampler will actually bind.
    for action in actions:
        if action == anim.action:
            continue
        yield from _action_slot_fcurves(obj, action)


def _curve_has_data(curve) -> bool:
    if getattr(curve, 'driver', None) is not None:
        return True
    return bool(len(curve.keyframe_points) or len(curve.sampled_points) or len(curve.modifiers))


def _object_channels(obj, *, static=False, actions=()):
    """Snapshot individual channels so a zero scale never loses the rotation."""
    channels = {path: list(getattr(obj, path)) for path in (*_TRANSFORM_PROPS, *_DELTA_DEFAULTS)}
    if static:
        # Animated components belong to the clip, not the rig placement.
        # Leave unkeyed axes alone, including offsets on partially keyed rigs.
        for curve in _placement_curves(obj, actions):
            path, i = curve.data_path, curve.array_index
            if path in channels and not curve.mute and _curve_has_data(curve) and 0 <= i < len(channels[path]):
                channels[path][i] = obj.bl_rna.properties[path].default_array[i]
    return channels


def _set_channels(obj, channels):
    for path, values in channels.items():
        setattr(obj, path, values)


def _sample_steps(
    eval_scene,
    eval_view_layer,
    get_depsgraph,
    source,
    dest,
    action,
    plan: _RigSamplePlan,
    source_basis,
    dest_basis,
    slot_handle=None,
    interactive=False,
):
    """Sample LOCAL basis from the evaluated hierarchy into compact float32 arrays.

    Returns ``(frames_f32, modes, locs, rots, scales)`` where:
    - ``locs`` has shape ``(n_bones, n_frames, 3)``
    - ``rots`` has shape ``(n_bones, n_frames, 4)`` (3 cols used for Euler)
    - ``scales`` has shape ``(n_bones, n_frames, 3)``
    """
    assign_action(source.animation_data, None)
    if source != dest:
        assign_action(dest.animation_data, None)
    _reset_pose(source)
    if source != dest:
        _reset_pose(dest)
    if source != dest:
        _set_channels(source, source_basis)
    _set_channels(dest, dest_basis)
    # Delta transforms are evaluated into the roots and removed after baking.
    _set_channels(dest, _DELTA_DEFAULTS)
    placement_inv = dest.matrix_basis.inverted_safe()
    for path in _DELTA_DEFAULTS:
        setattr(dest, path, dest_basis[path])
    _assign_driving_action(source, action, slot_handle)

    start, end = action_frame_range_safe(action)
    start, end = int(np.floor(start)), int(np.ceil(end))
    end = max(start, end)
    n_frames = end - start + 1
    frames_int = range(start, end + 1)
    frames_f32 = np.arange(start, end + 1, dtype=np.float32)

    n_bones = plan.n_bones
    locs = np.zeros((n_bones, n_frames, 3), dtype=np.float32)
    rots = np.zeros((n_bones, n_frames, 4), dtype=np.float32)
    scales = np.ones((n_bones, n_frames, 3), dtype=np.float32)
    if plan.quat_indices:
        rots[plan.quat_indices, :, 0] = 1.0
    if plan.aa_indices:
        rots[plan.aa_indices, :, :] = plan.aa_identity

    # Flush newly assigned action once before the frame loop in case start == frame_current.
    eval_view_layer.update()

    names = plan.names
    modes = plan.modes
    in_order = plan.in_order
    has_parent = plan.has_parent
    # Keep the armature at its original placement. Move the evaluated pose into
    # that space once, so Trans and independent roots (e.g. IK targets) follow
    # object motion without applying it again to ordinary child channels.

    def pose_offset(evaluated):
        local = (evaluated.matrix_parent_inverse.inverted_safe() @ evaluated.matrix_local
                 if has_parent else evaluated.matrix_world)
        return placement_inv @ local

    frame_set = eval_scene.frame_set

    needs_override = (eval_scene != bpy.context.scene or eval_view_layer != bpy.context.view_layer)
    def scene_override():
        return (bpy.context.temp_override(scene=eval_scene, view_layer=eval_view_layer)
                if needs_override else nullcontext())

    # Never suspend with a temporary scene active: UI redraws can crash Blender.
    def frame_batches():
        deadline = time.perf_counter() + 0.04
        frames = enumerate(frames_int)
        while True:
            with scene_override():
                for fi, frame in frames:
                    yield fi, frame
                    if interactive and fi + 1 < n_frames and time.perf_counter() >= deadline:
                        break
                else:
                    return
            yield fi, None
            deadline = time.perf_counter() + 0.04

    if plan.use_foreach_matrix:
        raw_all = np.empty((n_frames, n_bones, 16), dtype=np.float32)
        active_slow = plan.active_slow
        slow_mats = [[None] * n_frames for _ in active_slow] if active_slow else None
        offsets = np.empty((n_frames, 4, 4), dtype=np.float64)

        with closing(frame_batches()) as frames:
            for fi, frame in frames:
                if frame is None:
                    yield None, (fi + 1) / n_frames
                    continue
                frame_set(frame)
                evaluated = dest.evaluated_get(get_depsgraph())
                ev_bones = evaluated.pose.bones
                ev_bones.foreach_get('matrix', raw_all[fi].ravel())
                offset = pose_offset(evaluated)
                offsets[fi] = offset
                if active_slow:
                    for si, bi in enumerate(active_slow):
                        bone = ev_bones[bi]
                        kwargs = {}
                        if bone.parent is not None:
                            kwargs = dict(
                                parent_matrix=offset @ bone.parent.matrix,
                                parent_matrix_local=bone.parent.bone.matrix_local,
                            )
                        slow_mats[si][fi] = bone.bone.convert_local_to_pose(
                            offset @ bone.matrix, bone.bone.matrix_local, invert=True, **kwargs)

        # Blender's PoseBones.foreach_get('matrix', ...) writes column-major 4x4
        # floats; transpose the last two axes into standard row-major mathutils order.
        M = raw_all.reshape(n_frames, n_bones, 4, 4).transpose(0, 1, 3, 2).astype(np.float64)

        # Compute basis matrices for all active fast-path bones in batched NumPy.
        fast_all = plan.active_fast_all
        n_fast = len(fast_all)
        if n_fast:
            # Map bone index -> compact fast slot index
            basis_fast = np.empty((n_frames, n_fast, 4, 4), dtype=np.float64)
            slot_of = {int(bi): idx for idx, bi in enumerate(fast_all)}
            fast_roots = plan.active_fast_roots
            if len(fast_roots):
                root_slots = np.array([slot_of[int(bi)] for bi in fast_roots], dtype=np.intp)
                basis_fast[:, root_slots] = (
                    plan.rest_rel_np[None, fast_roots] @ offsets[:, None] @ M[:, fast_roots]
                )
            fast_children = plan.active_fast_children
            if len(fast_children):
                child_slots = np.array([slot_of[int(bi)] for bi in fast_children], dtype=np.intp)
                parent_mats = M[:, plan.active_fast_uniq_parents]
                try:
                    parent_invs = np.linalg.inv(parent_mats)
                except np.linalg.LinAlgError:
                    # Handle any singular parent matrix gracefully with pseudoinverse.
                    parent_invs = np.linalg.pinv(parent_mats)
                basis_fast[:, child_slots] = (
                    plan.rest_rel_np[None, fast_children]
                    @ parent_invs[:, plan.active_fast_parent_inv_map]
                    @ M[:, fast_children]
                )

            Bmat = basis_fast.transpose(1, 0, 2, 3)  # (n_fast, n_frames, 4, 4)
            f_locs, f_quats, f_scales, sheared = _decompose_basis_batch(Bmat)

            # Exact mathutils fallback for any sheared or degenerate matrix.
            if np.any(sheared):
                for ki, fi in zip(*np.nonzero(sheared)):
                    loc, quat, scl = Matrix(Bmat[ki, fi]).decompose()
                    f_locs[ki, fi] = (loc.x, loc.y, loc.z)
                    f_quats[ki, fi] = (quat.w, quat.x, quat.y, quat.z)
                    f_scales[ki, fi] = (scl.x, scl.y, scl.z)

            locs[fast_all] = f_locs
            scales[fast_all] = f_scales

            # Store rotations according to each bone's rotation_mode.
            fast_quat_pos = [ki for ki, bi in enumerate(fast_all) if modes[int(bi)] == 'QUATERNION']
            if fast_quat_pos:
                q_pos = np.array(fast_quat_pos, dtype=np.intp)
                q_bones = fast_all[q_pos]
                q = f_quats[q_pos]
                if n_frames > 1:
                    dots = np.einsum('qfi,qfi->qf', q[:, :-1], q[:, 1:])
                    flips = np.cumprod(np.where(dots < 0.0, -1.0, 1.0), axis=1)
                    q[:, 1:] *= flips[:, :, None]
                rots[q_bones] = q.astype(np.float32)

            for ki, bi_np in enumerate(fast_all):
                bi = int(bi_np)
                mode = modes[bi]
                if mode == 'QUATERNION':
                    continue
                if mode == 'AXIS_ANGLE':
                    for fi in range(n_frames):
                        axis, angle = Quaternion(f_quats[ki, fi]).to_axis_angle()
                        rots[bi, fi] = (angle, axis.x, axis.y, axis.z)
                else:
                    prev = None
                    for fi in range(n_frames):
                        q_m = Quaternion(f_quats[ki, fi])
                        eu = q_m.to_euler(mode, prev) if prev is not None else q_m.to_euler(mode)
                        prev = eu
                        rots[bi, fi, 0] = eu.x
                        rots[bi, fi, 1] = eu.y
                        rots[bi, fi, 2] = eu.z

        if active_slow:
            for si, bi in enumerate(active_slow):
                sl, sr, ss = _decompose_sequence(slow_mats[si], modes[bi])
                locs[bi] = sl
                rots[bi, :, :sr.shape[1]] = sr
                scales[bi] = ss

        return frames_f32, plan.modes, locs, rots, scales

    # Fallback path when bone order doesn't match or no fast bones exist.
    parent_idx = plan.parent_idx
    rest_inv = plan.rest_inv
    rest_rel_inv = plan.rest_rel_inv
    fast_ok = plan.fast_ok
    active_indices = plan.active_indices
    prev_euler = [None] * n_bones
    read_all = len(active_indices) == n_bones
    if not read_all:
        read_set = set(active_indices)
        for bi in active_indices:
            pi = parent_idx[bi]
            if pi >= 0:
                read_set.add(pi)
        read_indices = sorted(read_set)

    with closing(frame_batches()) as frames:
        for fi, frame in frames:
            if frame is None:
                yield None, (fi + 1) / n_frames
                continue
            frame_set(frame)
            evaluated = dest.evaluated_get(get_depsgraph())
            ev_bones = evaluated.pose.bones

            if read_all:
                raw = [pb.matrix for pb in ev_bones] if in_order else [ev_bones[n].matrix for n in names]
            else:
                raw = [None] * n_bones
                if in_order:
                    for idx in read_indices:
                        raw[idx] = ev_bones[idx].matrix
                else:
                    for idx in read_indices:
                        raw[idx] = ev_bones[names[idx]].matrix

            offset = pose_offset(evaluated)
            raw_inv = [None] * n_bones
            for bi in active_indices:
                pi = parent_idx[bi]
                if pi < 0:
                    root_mat = offset @ raw[bi]
                    if fast_ok[bi]:
                        mat = rest_inv[bi] @ root_mat
                    else:
                        bone = ev_bones[bi] if in_order else ev_bones[names[bi]]
                        kwargs = {}
                        if bone.parent is not None:
                            kwargs = dict(
                                parent_matrix=offset @ bone.parent.matrix,
                                parent_matrix_local=bone.parent.bone.matrix_local,
                            )
                        mat = bone.bone.convert_local_to_pose(
                            root_mat, bone.bone.matrix_local, invert=True, **kwargs)
                elif fast_ok[bi]:
                    pinv = raw_inv[pi]
                    if pinv is None:
                        pinv = raw_inv[pi] = raw[pi].inverted_safe()
                    mat = rest_rel_inv[bi] @ pinv @ raw[bi]
                else:
                    bone = ev_bones[bi] if in_order else ev_bones[names[bi]]
                    mat = bone.bone.convert_local_to_pose(
                        raw[bi],
                        bone.bone.matrix_local,
                        parent_matrix=raw[pi],
                        parent_matrix_local=bone.parent.bone.matrix_local,
                        invert=True,
                    )

                loc, quat, scl = mat.decompose()
                locs[bi, fi, 0] = loc.x
                locs[bi, fi, 1] = loc.y
                locs[bi, fi, 2] = loc.z
                scales[bi, fi, 0] = scl.x
                scales[bi, fi, 1] = scl.y
                scales[bi, fi, 2] = scl.z
                mode = modes[bi]
                if mode == 'QUATERNION':
                    rots[bi, fi, 0] = quat.w
                    rots[bi, fi, 1] = quat.x
                    rots[bi, fi, 2] = quat.y
                    rots[bi, fi, 3] = quat.z
                elif mode == 'AXIS_ANGLE':
                    axis, angle = quat.to_axis_angle()
                    rots[bi, fi, 0] = angle
                    rots[bi, fi, 1] = axis.x
                    rots[bi, fi, 2] = axis.y
                    rots[bi, fi, 3] = axis.z
                else:
                    prev = prev_euler[bi]
                    eu = quat.to_euler(mode, prev) if prev is not None else quat.to_euler(mode)
                    prev_euler[bi] = eu
                    rots[bi, fi, 0] = eu.x
                    rots[bi, fi, 1] = eu.y
                    rots[bi, fi, 2] = eu.z

    if n_frames > 1 and plan.quat_indices:
        q = rots[plan.quat_indices]
        dots = np.einsum('qfi,qfi->qf', q[:, :-1], q[:, 1:])
        flips = np.cumprod(np.where(dots < 0.0, -1.0, 1.0), axis=1).astype(np.float32)
        q[:, 1:] *= flips[:, :, None]
        rots[plan.quat_indices] = q

    return frames_f32, plan.modes, locs, rots, scales


def _unpack_packed_result(frames, modes, locs, rots, scales):
    """Convert compact (N, F, C) arrays to the (frames, modes, channels) tuple."""
    channels = []
    for i, mode in enumerate(modes):
        rot_width = 4 if mode in ('QUATERNION', 'AXIS_ANGLE') else 3
        channels.append((locs[i], rots[i, :, :rot_width], scales[i]))
    return frames, modes, channels


def _sample_action(context, source, dest, action, names, source_basis, dest_basis, slot_handle=None):
    """Sample LOCAL basis from the evaluated hierarchy, without mutating it."""
    plan = _RigSamplePlan(source, dest, names)
    with _evaluation_scene(context, source, dest) as (eval_scene, eval_vl, get_dg):
        packed = _sample_action_packed(
            eval_scene, eval_vl, get_dg, source, dest, action, plan,
            source_basis, dest_basis, slot_handle,
        )
    return _unpack_packed_result(*packed)


def _write_channel(action, dest, path, axis, frames, values, group, interpolation):
    curve = ensure_fcurve_for_datablock(action, dest, path, index=axis,
                                      action_group=group, id_type='OBJECT')
    n = len(frames)
    kp = curve.keyframe_points
    kp.add(n)
    coords = np.empty(n * 2, dtype=np.float32)
    coords[0::2] = np.asarray(frames, dtype=np.float32)
    coords[1::2] = np.asarray(values, dtype=np.float32)
    kp.foreach_set('co', coords)
    interp_val = _interpolation_enum_value(interpolation)
    if interp_val is not None:
        kp.foreach_set('interpolation', np.full(n, interp_val, dtype=np.int32))
    else:
        for point in kp:
            point.interpolation = interpolation
    if interpolation != 'LINEAR':
        curve.update()


_DEFAULT_WRITE_CHANNEL = _write_channel


def _build_bone_write_specs(dest, names):
    """Precompute (group, loc_path, rot_paths_by_mode, scale_path) once per batch."""
    specs = []
    for name in names:
        prefix = dest.pose.bones[name].path_from_id() + '.'
        specs.append((name, prefix + 'location', prefix, prefix + 'scale'))
    return specs


def _action_keyed_bones(action) -> set[str]:
    """Source pose bones with transform animation."""
    from ..fcurve_compat import get_all_action_fcurves

    bones: set[str] = set()
    if action is None:
        return bones
    for fc in get_all_action_fcurves(action, id_type='OBJECT'):
        if not (len(fc.keyframe_points) or len(fc.sampled_points) or len(fc.modifiers)):
            continue
        path = fc.data_path or ''
        match = _BONE_PATH_RE.match(path)
        if match is not None and match.group(2) in _TRANSFORM_PROPS:
            bones.add(match.group(1).replace('\\"', '"').replace('\\\\', '\\'))
    return bones


def _build_dest_source_bone_map(source, dest) -> dict[str, set[str]]:
    """Map each dest pose bone name -> source pose bone names directly driving it."""
    if source == dest:
        return {pb.name: {pb.name} for pb in dest.pose.bones}
    mapping: dict[str, set[str]] = {}
    src_bones = source.data.bones if source and getattr(source, 'data', None) else None
    for pb in dest.pose.bones:
        drivers: set[str] = set()
        for con in pb.constraints:
            if getattr(con, 'mute', False):
                continue
            subtargets = []
            if getattr(con, 'target', None) == source:
                sub = getattr(con, 'subtarget', '') or ''
                if sub:
                    subtargets.append(sub)
            if getattr(con, 'pole_target', None) == source:
                psub = getattr(con, 'pole_subtarget', '') or ''
                if psub:
                    subtargets.append(psub)
            for ct in getattr(con, 'targets', ()):
                if getattr(ct, 'target', None) == source:
                    sub = getattr(ct, 'subtarget', '') or ''
                    if sub:
                        subtargets.append(sub)
            for sub in subtargets:
                drivers.add(sub)
                # Expy Kit binds dest bones to `<bone>_RET` helpers parented to
                # the real animated bone on `source`.
                if sub.endswith('_RET') and src_bones is not None and sub in src_bones:
                    parent = src_bones[sub].parent
                    if parent is not None:
                        drivers.add(parent.name)
        if drivers:
            mapping[pb.name] = drivers
    return mapping


def _channel_is_rest(mode: str, loc, rot, scale, tol: float = _REST_CHANNEL_EPS) -> bool:
    loc_arr = np.asarray(loc, dtype=np.float64)
    rot_arr = np.asarray(rot, dtype=np.float64)
    scl_arr = np.asarray(scale, dtype=np.float64)
    if loc_arr.size and float(np.max(np.abs(loc_arr))) > tol:
        return False
    if scl_arr.size and float(np.max(np.abs(scl_arr - 1.0))) > tol:
        return False
    if rot_arr.size:
        if mode == 'QUATERNION':
            if float(np.max(np.abs(np.abs(rot_arr[:, 0]) - 1.0))) > tol:
                return False
            if float(np.max(np.abs(rot_arr[:, 1:]))) > tol:
                return False
        elif mode == 'AXIS_ANGLE':
            if float(np.max(np.abs(rot_arr[:, 0]))) > tol:
                return False
        else:
            if float(np.max(np.abs(rot_arr))) > tol:
                return False
    return True


def _write_action(dest, name, names, result, fake_user, interpolation, write_specs=None,
                  keyed_bones=None, live_helpers=()):
    frames, modes, channels = result
    action = bpy.data.actions.new(name)
    try:
        ensure_action_slot(action, dest)
        action.use_fake_user = fake_user
        if write_specs is None:
            write_specs = _build_bone_write_specs(dest, names)

        selected = list(zip(write_specs, modes, channels))
        if keyed_bones is not None:
            selected = [(spec, mode, ch) for spec, mode, ch in selected
                        if spec[0] in keyed_bones or not _channel_is_rest(mode, *ch)]

        if live_helpers:
            # The solver must evaluate from the control keys, not a second
            # set of keys copied from its own evaluated output.
            selected = [entry for entry in selected if entry[0][0] not in live_helpers]

        if _write_channel is not _DEFAULT_WRITE_CHANNEL:
            # Preserve monkeypatch hook used by rollback tests.
            for (group, loc_path, prefix, scl_path), mode, (loc, rot, scale) in selected:
                rot_path = prefix + ('rotation_quaternion' if mode == 'QUATERNION' else
                                     'rotation_axis_angle' if mode == 'AXIS_ANGLE' else 'rotation_euler')
                for path, values in ((loc_path, loc), (rot_path, rot), (scl_path, scale)):
                    for axis in range(values.shape[1]):
                        _write_channel(action, dest, path, axis, frames, values[:, axis],
                                       group, interpolation)
            return action

        # Fast bulk path: direct O(1) F-curve creation on a brand-new action,
        # contiguous float32/int32 foreach_set, no premature action assignment.
        is_legacy = uses_legacy_action_fcurves(action)
        if is_legacy:
            fcurves_new = action.fcurves.new
        else:
            fcurves_new = _get_or_create_channelbag(
                action, id_type='OBJECT', ensure=True, slot_name=dest.name
            ).fcurves.new

        n_frames = len(frames)
        frames_f32 = frames if (isinstance(frames, np.ndarray) and frames.dtype == np.float32) else np.asarray(frames, dtype=np.float32)
        coords_buf = np.empty(n_frames * 2, dtype=np.float32)
        coords_buf[0::2] = frames_f32
        interp_val = _interpolation_enum_value(interpolation)
        interps_i32 = np.full(n_frames, interp_val, dtype=np.int32) if interp_val is not None else None
        needs_update = interpolation != 'LINEAR'
        can_compress_const = n_frames > 2
        if can_compress_const:
            const_coords = np.empty(4, dtype=np.float32)
            const_coords[0] = frames_f32[0]
            const_coords[2] = frames_f32[-1]
            const_interps = np.full(2, interp_val, dtype=np.int32) if interp_val is not None else None

        for (group, loc_path, prefix, scl_path), mode, (loc, rot, scale) in selected:
            rot_path = prefix + ('rotation_quaternion' if mode == 'QUATERNION' else
                                 'rotation_axis_angle' if mode == 'AXIS_ANGLE' else 'rotation_euler')
            loc_f32 = loc if (isinstance(loc, np.ndarray) and loc.dtype == np.float32) else np.asarray(loc, dtype=np.float32)
            rot_f32 = rot if (isinstance(rot, np.ndarray) and rot.dtype == np.float32) else np.asarray(rot, dtype=np.float32)
            scl_f32 = scale if (isinstance(scale, np.ndarray) and scale.dtype == np.float32) else np.asarray(scale, dtype=np.float32)
            for path, vals in ((loc_path, loc_f32), (rot_path, rot_f32), (scl_path, scl_f32)):
                for axis in range(vals.shape[1]):
                    curve = (
                        fcurves_new(path, index=axis, action_group=group)
                        if is_legacy else
                        fcurves_new(path, index=axis, group_name=group)
                    )
                    kp = curve.keyframe_points
                    col = vals[:, axis]
                    if can_compress_const and float(col.max() - col.min()) <= _CONST_CHANNEL_EPS:
                        kp.add(2)
                        const_coords[1] = col[0]
                        const_coords[3] = col[-1]
                        kp.foreach_set('co', const_coords)
                        if const_interps is not None:
                            kp.foreach_set('interpolation', const_interps)
                        else:
                            for point in kp:
                                point.interpolation = interpolation
                    else:
                        kp.add(n_frames)
                        coords_buf[1::2] = col
                        kp.foreach_set('co', coords_buf)
                        if interps_i32 is not None:
                            kp.foreach_set('interpolation', interps_i32)
                        else:
                            for point in kp:
                                point.interpolation = interpolation
                    if needs_update:
                        curve.update()
    except BaseException:
        bpy.data.actions.remove(action, do_unlink=True)
        raise
    return action


def _open_worker_output(path):
    # Windows can briefly deny shared reads immediately after a worker publishes a file.
    for delay in (0.02, 0.05, 0.1, 0.2, 0.4):
        try:
            return path.open('rb')
        except PermissionError:
            time.sleep(delay)
    return path.open('rb')


def _worker_ik_properties():
    """Mirror the registered driver inputs without loading UI callbacks in workers."""
    if not hasattr(bpy, 'types'):
        return {}
    return {
        owner.__name__: {
            prop.identifier: (prop.type, prop.default)
            for prop in owner.bl_rna.properties
            if prop.identifier.startswith(('sub_use_ik', 'sub_ik_'))
            and prop.type in {'FLOAT', 'BOOLEAN'} and not prop.is_array
        }
        for owner in (bpy.types.Armature, bpy.types.Bone)
    }


def _parallel_samples(context, source, dest, actions, names, bases, slots, progress, cancelled=lambda: False, interactive=False):
    """Yield sampled arrays; subprocesses each own an independent dependency graph.

    Returning early (on ``cancelled``) terminates the workers; clips they had
    not finished are simply never produced.
    """
    worker = Path(__file__).with_name('bake_worker.py')
    cpu_count = os.cpu_count() or 2
    # Cap at 4 workers so Windows process creation and snapshot I/O stay lean.
    workers = min(len(actions), max(1, cpu_count // 3), 4)
    with tempfile.TemporaryDirectory(prefix='ultimate-bake-') as directory:
        directory = Path(directory)
        snapshot = directory / 'preview.blend'
        # This leaves the user's current filename and saved project untouched.
        # Uncompressed save avoids burning CPU on ZSTD compression for a temp file.
        try:
            bpy.ops.wm.save_as_mainfile(
                filepath=str(snapshot), copy=True, check_existing=False, compress=False)
        except TypeError:
            bpy.ops.wm.save_as_mainfile(filepath=str(snapshot), copy=True, check_existing=False)
        ik_properties = _worker_ik_properties()
        jobs = []
        try:
            for index in range(workers):
                indices = list(range(index, len(actions), workers))
                manifest = dict(source=source.name, dest=dest.name, bones=names, interactive=interactive,
                                snapshot=str(snapshot), ik_properties=ik_properties,
                                bases=bases, scene=context.scene.name,
                                view_layer=context.view_layer.name,
                                actions=[dict(index=i, name=actions[i].name, slot=slots[i]) for i in indices])
                config = directory / f'job-{index}.json'
                config.write_text(json.dumps(manifest), encoding='utf-8')
                log = open(directory / f'worker-{index}.log', 'w', encoding='utf-8')
                command = [bpy.app.binary_path, '--background', '--threads',
                           str(max(1, cpu_count // workers)),
                           '--factory-startup', '--python-exit-code', '1', '--python', str(worker),
                           '--', str(config)]
                try:
                    process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                except BaseException:
                    log.close()
                    raise
                jobs.append((process, log))
            pending = set(range(len(actions)))
            partial = {}
            while pending:
                if cancelled():
                    return
                # Poll before scanning outputs. A worker can publish its final
                # file and exit between the scan and a later poll; checking for
                # missing clips against that later status races with publication.
                all_exited = True
                for process, log in jobs:
                    code = process.poll()
                    all_exited = all_exited and code is not None
                    if code not in (None, 0):
                        log.flush()
                        detail = Path(log.name).read_text(encoding='utf-8', errors='replace')[-3000:]
                        raise RuntimeError(f'Blender bake worker failed ({code}): {detail}')
                produced_any = False
                for index in sorted(pending):
                    output = directory / f'result-{index}.npz'
                    if not output.exists():
                        continue
                    try:
                        stream = _open_worker_output(output)
                    except PermissionError as error:
                        raise RuntimeError(f'Cannot read bake result for {actions[index].name}: {error}') from error
                    with stream, np.load(stream, allow_pickle=False) as data:
                        modes = data['modes'].tolist()
                        frames = data['frames']
                        if 'locs' in data:
                            result = _unpack_packed_result(
                                frames, modes, data['locs'], data['rots'], data['scales'])
                        else:
                            channels = [(data[f'loc{i}'], data[f'rot{i}'], data[f'scale{i}'])
                                        for i in range(len(modes))]
                            result = (frames, modes, channels)
                    produced_any = True
                    pending.remove(index)
                    partial.pop(index, None)
                    yield index, result
                    progress((len(actions) - len(pending) + sum(partial.values())) / len(actions))
                if pending and all_exited:
                    details = []
                    for process, log in jobs:
                        log.flush()
                        detail = Path(log.name).read_text(encoding='utf-8', errors='replace')[-3000:]
                        details.append(f'{Path(log.name).name} (exit {process.returncode}): {detail}')
                    missing = ', '.join(actions[i].name for i in sorted(pending))
                    raise RuntimeError(f'Bake workers exited without producing clips: {missing}\n'
                                       + '\n'.join(details))
                if pending and not produced_any:
                    # Keeps the badge current while the workers run.
                    if interactive:
                        for worker_index in range(workers):
                            path = directory / f'job-{worker_index}.progress'
                            try:
                                index_text, fraction_text = path.read_text(encoding='ascii').split()
                                index, fraction = int(index_text), float(fraction_text)
                            except (OSError, ValueError):
                                continue  # A worker may still be writing this update.
                            if index in pending and 0 < fraction < 1:
                                partial[index] = max(partial.get(index, 0), fraction)
                        yield None, sum(partial.values())
                    else:
                        progress((len(actions) - len(pending)) / len(actions))
                        time.sleep(0.01)
            for process, _ in jobs:
                while interactive and process.poll() is None:
                    yield None, None
                if process.wait() != 0:
                    raise RuntimeError('Blender bake worker failed during shutdown')
        finally:
            for process, log in jobs:
                if process.poll() is None:
                    process.terminate()
                process.wait()
                log.close()


def _should_use_workers(actions, parallel: bool) -> bool:
    if not parallel or len(actions) < _PARALLEL_MIN_ACTIONS:
        return False
    total_frames = 0
    for action in actions:
        start, end = action_frame_range_safe(action)
        total_frames += max(1, int(np.ceil(end)) - int(np.floor(start)) + 1)
        if total_frames >= _PARALLEL_MIN_TOTAL_FRAMES:
            return True
    return False


def _live_samples(context, source, dest, actions, names, bases, slots, interactive=False):
    """Yield sampled arrays in-process using a shared plan and lightweight eval scene."""
    plan = _RigSamplePlan(source, dest, names)
    with _evaluation_scene(context, source, dest) as (eval_scene, eval_vl, get_dg):
        for i, action in enumerate(actions):
            packed = yield from _sample_steps(
                eval_scene, eval_vl, get_dg, source, dest, action, plan,
                bases[0], bases[1], slots[i], interactive=interactive,
            )
            yield i, _unpack_packed_result(*packed)


def is_rig_ik_constraint(armature, owner, constraint):
    """Keep the rig's solver and outputs, never the links to the motion source."""
    if owner == armature:
        return False
    if constraint.type == 'LIMIT_LOCATION' and owner.name.startswith('BL_SUB_IK_'):
        return True
    target = getattr(constraint, 'target', None)
    rig_owned = target == armature or (target is not None and target.get('sub_floor_owner') == armature)
    if not rig_owned:
        return False
    if constraint.name == 'SUB Floor Body Height':
        return True
    # Bulk IK accepts arbitrary FK names. Its rotation outputs are identified
    # by the control on this rig, not by the name of the constrained bone.
    if constraint.type == 'COPY_ROTATION' and re.fullmatch(r'(?:Foot|Hand)IK[LR]\d*(?:\.\d{3})?', constraint.subtarget):
        return True
    return (owner.name.startswith('BL_SUB_IK_') or constraint.name.startswith('SUB IK ')
            or constraint.type in {'IK', 'SPLINE_IK'}
            or getattr(constraint, 'subtarget', '').startswith('BL_SUB_IK_'))


def _stored_ik_prop_info(armature):
    """Return (data_path_set, [(pose_bone, prop_name), ...]) for matched Smash IK custom properties."""
    from ...rig.ik import ik_channels
    paths = set()
    props = []
    for pb in armature.pose.bones:
        owner = ik_channels.store_owner(armature, pb)
        if owner is not None:
            for _attr, _size, prop in ik_channels.stored_channels(pb):
                paths.add(owner.path_from_id() + '["' + bpy.utils.escape_identifier(prop) + '"]')
                props.append((owner, prop))
        if ik_channels.POLE_ANGLE_PROP in pb:
            paths.add(pb.path_from_id() + '["' + ik_channels.POLE_ANGLE_PROP + '"]')
            props.append((pb, ik_channels.POLE_ANGLE_PROP))
    return paths, props


def _copy_fcurves(src_action, dst_action, dest, data_paths):
    """Copy matching F-curves (e.g. stored Smash IK properties) onto a baked action."""
    if not data_paths:
        return
    is_legacy = uses_legacy_action_fcurves(dst_action)
    if is_legacy:
        dst_fcurves = dst_action.fcurves
    else:
        dst_fcurves = _get_or_create_channelbag(
            dst_action, id_type='OBJECT', ensure=True, slot_name=dest.name
        ).fcurves
    for src_fc in _action_slot_fcurves(dest, src_action):
        if src_fc.data_path not in data_paths or not _curve_has_data(src_fc):
            continue
        points = src_fc.keyframe_points
        if not points:
            continue
        dst_fc = dst_fcurves.new(data_path=src_fc.data_path, index=src_fc.array_index)
        n = len(points)
        dst_fc.keyframe_points.add(n)
        coords = np.empty(n * 2, dtype=np.float32)
        points.foreach_get('co', coords)
        dst_fc.keyframe_points.foreach_set('co', coords)
        interps = np.empty(n, dtype=np.int32)
        points.foreach_get('interpolation', interps)
        dst_fc.keyframe_points.foreach_set('interpolation', interps)
        dst_fc.update()


def bake_visual_actions(*args, **kwargs):
    return run_bake_steps(bake_visual_steps(*args, **kwargs))


def bake_visual_steps(context, source, dest, actions, fake_user_new=True,
                        clear_users_old=True, bone_names=None, interp_name='LINEAR',
                        parallel=True, log_label='Bake Visual', use_retarget_clean=True,
                        skip_unkeyed=False, interactive=False, keep_ik_bones=False):
    """Both UI bake modes share this transactional, complete visual bake."""
    del use_retarget_clean, bone_names
    actions = list(dict.fromkeys(actions))
    if not actions:
        return []
    # Full hierarchy, including helpers: any bone may influence a user constraint.
    names = [bone.name for bone in dest.pose.bones]
    live_helpers = {name for name in names if keep_ik_bones and name.startswith('BL_SUB_IK_')}
    stored_ik_paths, stored_ik_props = _stored_ik_prop_info(dest) if (keep_ik_bones and source == dest) else (set(), [])
    saved_ik_prop_values = [(owner, prop, list(owner[prop]) if hasattr(owner[prop], '__len__') and not isinstance(owner[prop], str) else owner[prop])
                            for owner, prop in stored_ik_props if prop in owner]
    if not names:
        raise RuntimeError('Destination armature has no pose bones')
    for obj in {source, dest}:
        obj.animation_data_create()
    objects = list(dict.fromkeys((source, dest)))
    states = [(obj, obj.animation_data.action, getattr(obj.animation_data, 'action_slot', None),
               _object_channels(obj), [pb.matrix_basis.copy() for pb in obj.pose.bones]) for obj in objects]
    frame, subframe = context.scene.frame_current, context.scene.frame_subframe
    source_base = _object_channels(source, static=True, actions=actions)
    bases = [source_base, source_base if source == dest else _object_channels(dest, static=True)]
    write_specs = _build_bone_write_specs(dest, names)
    if skip_unkeyed:
        dest_source_map = _build_dest_source_bone_map(source, dest)
        action_keyed_meta = []
        for act in actions:
            src_bones = _action_keyed_bones(act)
            dest_keyed = {
                dest_name for dest_name, drivers in dest_source_map.items()
                if drivers & src_bones
            }
            action_keyed_meta.append(dest_keyed)
    else:
        # Complete clips: every bone is written, rest keys included.
        action_keyed_meta = [None] * len(actions)
    original_names = [action.name for action in actions]
    original_fake = [action.use_fake_user for action in actions]
    slots = [getattr(source.animation_data, 'action_slot_handle', None)
             if source.animation_data.action == action else None for action in actions]
    has_floor_contact = bool(getattr(getattr(dest, 'sub_floor_contact', None), 'enabled', False))
    use_workers = (not has_floor_contact) and _should_use_workers(actions, parallel)
    baked = {}
    success = False
    cancelled = False
    from ...core.progress import Progress
    badge = Progress(context, total=len(actions), label=log_label, cancellable=True, modal=interactive)
    badge.__enter__()
    try:
        with _suspend_addon_handlers():
            # Free every original name before evaluation starts. Never normalize real
            # names (e.g. a legitimate .001); only our temporary suffix is removed.
            for action, name in zip(actions, original_names):
                action.name = name + '_old'
                action.use_fake_user = True
            if interactive:
                badge.update(0, 'Starting workers' if use_workers else original_names[0])
                yield badge
                if badge.cancel_requested:
                    return []
            progress = badge.set_fraction
            if use_workers:
                samples = _parallel_samples(context, source, dest, actions, names, bases, slots, progress,
                                            lambda: badge.cancel_requested, interactive=interactive)
            else:
                samples = _live_samples(context, source, dest, actions, names, bases, slots, interactive=interactive)
            try:
                for index, result in samples:
                    if index is None:
                        if result is not None:
                            item = 'Sampling actions' if use_workers else original_names[len(baked)]
                            badge.update(len(baked) + result, item)
                        yield badge
                        if badge.cancel_requested:
                            break
                        continue
                    baked[index] = _write_action(
                        dest, original_names[index], names, result,
                        fake_user_new, interp_name, write_specs=write_specs,
                        keyed_bones=action_keyed_meta[index],
                        live_helpers=live_helpers,
                    )
                    if stored_ik_paths:
                        _copy_fcurves(actions[index], baked[index], dest, stored_ik_paths)
                    badge.update(max(badge.done, len(baked)), original_names[index])
                    if interactive:
                        yield badge
                    # Esc keeps every clip already baked and stops before the next.
                    if badge.cancel_requested:
                        break
            finally:
                close = getattr(samples, 'close', None)
                if close:
                    close()
            cancelled = badge.cancel_requested and len(baked) < len(actions)
            # Nothing finished before the cancel: roll back exactly as on failure.
            success = bool(baked)
    finally:
        badge.__exit__(None, None, None)
        if success and cancelled:
            # Unbaked originals get their names back, as if never touched.
            for index, (action, name, fake) in enumerate(zip(actions, original_names, original_fake)):
                if index not in baked:
                    action.name = name
                    action.use_fake_user = fake
        if not success:
            for action in baked.values():
                bpy.data.actions.remove(action, do_unlink=True)
            for action, name, fake in zip(actions, original_names, original_fake):
                action.name = name
                action.use_fake_user = fake
        for obj, action, slot, basis, pose in states:
            assign_action(obj.animation_data, action)
            if slot is not None and action is not None:
                obj.animation_data.action_slot = slot
            _set_channels(obj, basis)
            for bone, matrix in zip(obj.pose.bones, pose):
                bone.matrix_basis = matrix
        for owner, prop, value in saved_ik_prop_values:
            owner[prop] = value
        if success and not cancelled:
            _set_channels(dest, bases[1])
            _set_channels(dest, _DELTA_DEFAULTS)
            if clear_users_old and source != dest:
                assign_action(source.animation_data, None)
                _reset_pose(source)
            assign_action(dest.animation_data, baked[min(baked)])
            # The evaluated result already includes these contributions. Keep
            # constraints available for inspection when the UI doesn't delete
            # them, but never apply them a second time over the baked keys.
            for owner in [dest, *dest.pose.bones]:
                for constraint in owner.constraints:
                    if keep_ik_bones and is_rig_ik_constraint(dest, owner, constraint):
                        continue
                    constraint.mute = True
            dest.animation_data.use_nla = False
            for driver in dest.animation_data.drivers:
                if keep_ik_bones and driver.data_path.startswith('pose.bones["BL_SUB_IK_'):
                    continue
                if driver.data_path.rsplit('.', 1)[-1] in {
                    'location', 'rotation_euler', 'rotation_quaternion',
                    'rotation_axis_angle', 'scale', 'delta_location',
                    'delta_rotation_euler', 'delta_rotation_quaternion', 'delta_scale',
                }:
                    driver.mute = True
        context.scene.frame_set(frame, subframe=subframe)
        context.view_layer.update()
    print(f'{log_label}: baked {len(baked)} actions using ' + ('Blender worker processes' if use_workers else 'live evaluation')
          + (f' (cancelled, {len(actions) - len(baked)} not baked)' if cancelled else ''))
    return [(actions[i], baked[i]) for i in sorted(baked)]


def bake_visible_actions(context, source_armature, dest_armature, actions_to_bake,
                         fake_user_new=True, clear_users_old=True, keep_ik_bones=True,
                         skip_unkeyed=False):
    pairs = bake_visual_actions(context, source_armature, dest_armature, actions_to_bake,
                                fake_user_new=fake_user_new, clear_users_old=clear_users_old,
                                log_label='Bake Visible', skip_unkeyed=skip_unkeyed, keep_ik_bones=keep_ik_bones)
    return len(pairs)


def bake_constrained_actions(context, source, dest, actions, bone_names=None,
                             fake_user_new=True, clear_users_old=True):
    return bake_visual_actions(context, source, dest, actions, fake_user_new=fake_user_new,
                               clear_users_old=clear_users_old, log_label='Bake Constrained')
