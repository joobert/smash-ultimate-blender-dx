"""Clear LegC / ClavicleC animation without moving the bones parented to them."""

from math import ceil, floor

import bpy
from bpy_extras import anim_utils
from mathutils import Matrix

from ...core.blender_compat import playable_action_slot
from ..layers import anim_layers_compat as layers
from ...rig.create_animation_rig import find_target_armature
from .idle_pose_library import is_engine_fixed_bone

_TRANSFORMS = (
    'location', 'rotation_quaternion', 'rotation_axis_angle', 'rotation_euler', 'scale',
    'rotation_mode',
)
# Swing and helper bones are driven by the game: never give them their first keys.
_GAME_DRIVEN_PREFIXES = ('S_', 'H_')
_UNCHANGED = 1e-5
# Bones that end up further than this from where they were get reported.
_VISIBLE_SHIFT = 1e-3
# Imported animations key these bones at rest, give or take rounding.
_REST_TOLERANCE = 1e-3


def _rotation_property(bone):
    if bone.rotation_mode == 'QUATERNION':
        return 'rotation_quaternion'
    if bone.rotation_mode == 'AXIS_ANGLE':
        return 'rotation_axis_angle'
    return 'rotation_euler'


def _center_bones(rig):
    """The C bones, parents first."""
    bones = [bone for bone in rig.pose.bones if is_engine_fixed_bone(bone.name)]
    return sorted(bones, key=lambda bone: len(bone.parent_recursive))


def displaced_center_bones(rig, action):
    """Names of the C bones that the action's keys move away from rest.

    Most vanilla animations key LegC and ClavicleC at rest. Those keys are
    harmless, so they do not count.
    """
    slot = playable_action_slot(action, rig)
    bag = anim_utils.action_get_channelbag_for_slot(action, slot) if slot is not None else None
    if bag is None:
        return []
    channels = {}
    for bone in _center_bones(rig):
        for prop in ('location', _rotation_property(bone), 'scale'):
            channels[bone.path_from_id(prop)] = (bone.name, prop)
    found = set()
    for curve in bag.fcurves:
        if curve.mute or curve.data_path not in channels:
            continue
        name, prop = channels[curve.data_path]
        if prop == 'rotation_axis_angle' and curve.array_index != 0:
            continue  # The axis means nothing without an angle.
        is_w = prop == 'rotation_quaternion' and curve.array_index == 0
        rest = 1.0 if is_w or prop == 'scale' else 0.0
        for key in curve.keyframe_points:
            # A quaternion and its negative are the same rotation.
            value = abs(key.co.y) if is_w else key.co.y
            if abs(value - rest) > _REST_TOLERANCE:
                found.add(name)
                break
    return sorted(found)


def _set_frame(scene, frame):
    whole = floor(frame)
    scene.frame_set(whole, subframe=frame - whole)


def _to_pose(bone, matrix, parent_matrix, invert=False):
    """Convert between local and armature space, honoring inheritance flags."""
    space = {} if bone.parent is None else {
        'parent_matrix': parent_matrix, 'parent_matrix_local': bone.parent.bone.matrix_local,
    }
    return bone.bone.convert_local_to_pose(matrix, bone.bone.matrix_local, invert=invert, **space)


def _differs(first, second, tolerance):
    return any(abs(a - b) > tolerance for a, b in zip(first, second))


def _matrix_shift(first, second):
    return max(abs(a - b) for row, other in zip(first, second) for a, b in zip(row, other))


def _reset(bone):
    bone.matrix_basis = Matrix.Identity(4)


def _sample_children(centers, children, previous):
    """{(child, property): (new value, old value)} at the current frame."""
    cleared = {}
    for bone in centers:
        parent = bone.parent
        parent_matrix = None if parent is None else cleared.get(parent.name, parent.matrix)
        cleared[bone.name] = _to_pose(bone, Matrix.Identity(4), parent_matrix)
    result = {}
    for bone in children:
        # Work on the local channels, before constraints, so IK and copy
        # constraints still evaluate once on the result.
        pose = _to_pose(bone, bone.matrix_basis, bone.parent.matrix)
        basis = _to_pose(bone, pose, cleared[bone.parent.name], invert=True)
        location, quaternion, scale = basis.decompose()
        if bone.bone.use_connect:
            location = bone.location.copy()  # Blender ignores it on connected bones.
        rotation_path = _rotation_property(bone)
        old_rotation = getattr(bone, rotation_path)
        prior = previous.get(bone.name, old_rotation)
        if bone.rotation_mode == 'QUATERNION':
            quaternion.make_compatible(prior)
            rotation = quaternion
        elif bone.rotation_mode == 'AXIS_ANGLE':
            axis, angle = quaternion.to_axis_angle()
            rotation = (angle, *axis)
        else:
            rotation = quaternion.to_euler(bone.rotation_mode, prior)
        previous[bone.name] = rotation
        for path, new, old in (
            ('location', location, bone.location),
            (rotation_path, rotation, old_rotation),
            ('scale', scale, bone.scale),
        ):
            result[bone.name, path] = (tuple(new), tuple(old))
    return result


def clear_center_bones(context, rig, action=None):
    """Return (cleared bone names, names of bones that could not be preserved).

    Edits ``action``, or the current one, in place. Every check that can fail
    runs before the first change.
    """
    centers = _center_bones(rig)
    if not centers:
        raise ValueError('This armature has no LegC or ClavicleC bone.')
    current, slot = layers.viewport_driving_action(rig)
    is_current = action is None or action == current
    if is_current:
        action = current
    if action is not None and (not is_current or slot is None):
        slot = playable_action_slot(action, rig)
    if action is None or slot is None:
        raise ValueError('Assign an animation to the armature first.')
    if layers.needs_stack_eval(rig):
        stack = layers.stack_actions(rig, contributing_only=True)
        if action in stack and len(stack) > 1:
            raise ValueError('Merge the Animation Layers first. This edits a single action.')
    if not action.is_editable:
        raise ValueError(f'{action.name} is linked from another file and cannot be edited.')
    constrained = [bone.name for bone in centers if any(not con.mute for con in bone.constraints)]
    if constrained:
        raise ValueError(f'Remove the constraints on {", ".join(constrained)} first.')

    center_names = {bone.name for bone in centers}
    children = [bone for bone in rig.pose.bones
                if bone.parent is not None and bone.parent.name in center_names
                and bone.name not in center_names]
    center_paths = {bone.path_from_id(name) for bone in centers for name in _TRANSFORMS}
    scene = context.scene

    with layers.isolated_action(rig, context, action, slot) as anim:
        if not is_current:
            # Bones this action does not key must not inherit the current pose.
            for bone in rig.pose.bones:
                _reset(bone)
        bag = anim_utils.animdata_get_channelbag_for_assigned_slot(anim)
        curves = list(bag.fcurves) if bag is not None else []
        center_curves = [curve for curve in curves if curve.data_path in center_paths]
        keyed_paths = {curve.data_path for curve in curves}
        following = {
            bone.name for bone in children if bone.name.startswith(_GAME_DRIVEN_PREFIXES)
            and not any(bone.path_from_id(name) in keyed_paths for name in _TRANSFORMS)
        }
        children = [bone for bone in children if bone.name not in following]
        # These move with the C bone on purpose, so they are not reported.
        unchecked = center_names | following | {
            bone.name for bone in rig.pose.bones
            if any(parent.name in following for parent in bone.parent_recursive)
        }
        child_paths = {
            bone.path_from_id(name): (bone.name, name)
            for bone in children for name in ('location', _rotation_property(bone), 'scale')
        }
        bounds = [curve.range() for curve in curves if not curve.is_empty]
        frames = {float(scene.frame_current)}
        if bounds:
            low, high = min(b[0] for b in bounds), max(b[1] for b in bounds)
            frames = {low, high, *map(float, range(ceil(low), floor(high) + 1))}
            # Keep keys that sit between whole frames.
            frames.update(key.co.x for curve in curves
                          if curve.data_path in center_paths or curve.data_path in child_paths
                          for key in curve.keyframe_points)
        frames = sorted(frames)

        moved = set()
        previous, samples, before = {}, {}, {}
        for frame in frames:
            _set_frame(scene, frame)
            moved.update(bone.name for bone in centers
                         if _matrix_shift(bone.matrix_basis, Matrix.Identity(4)) > 1e-6)
            for key, value in _sample_children(centers, children, previous).items():
                samples.setdefault(key, []).append(value)
            before[frame] = {bone.name: bone.matrix.copy() for bone in rig.pose.bones
                             if bone.name not in unchecked}
        if not center_curves and not moved:
            return [], []

        # Channels that come out identical keep their original keys.
        changed = {key: [new for new, _ in values] for key, values in samples.items()
                   if moved and any(_differs(new, old, _UNCHANGED) for new, old in values)}
        rewritten = [curve for curve in curves if child_paths.get(curve.data_path) in changed]
        for curve in center_curves + rewritten:
            if any(not modifier.mute for modifier in curve.modifiers):
                raise ValueError(f'Bake the F-Curve modifiers first. {curve.data_path}')

        affected = {curve.data_path.split('"')[1] for curve in center_curves} | moved
        for curve in center_curves + rewritten:
            bag.fcurves.remove(curve)
        for bone in centers:
            _reset(bone)
        if changed and bag is None:
            bag = anim_utils.action_ensure_channelbag_for_slot(action, slot)
        for (name, prop), values in changed.items():
            path = rig.pose.bones[name].path_from_id(prop)
            for index in range(len(values[0])):
                curve = bag.fcurves.new(path, index=index, group_name=name)
                curve.keyframe_points.add(len(frames))
                for key, frame, value in zip(curve.keyframe_points, frames, values):
                    key.co = (frame, value[index])
                    key.interpolation = 'LINEAR'
                curve.update()

        shifted = {}
        for frame in frames if moved else ():
            _set_frame(scene, frame)
            for name, matrix in before[frame].items():
                if _matrix_shift(rig.pose.bones[name].matrix, matrix) > _VISIBLE_SHIFT:
                    shifted[name] = True

    # Leaving the isolated evaluation puts the old unkeyed pose back.
    if is_current:
        for bone in centers:
            _reset(bone)
    context.view_layer.update()
    return sorted(affected), list(shifted)


def describe_result(cleared, shifted):
    names = ', '.join(cleared)
    if not shifted:
        return f'Cleared {names}. The rest of the pose is unchanged'
    listed = ', '.join(shifted[:5]) + (f' and {len(shifted) - 5} more' if len(shifted) > 5 else '')
    return f'Cleared {names}, but these bones could not be fully preserved: {listed}'


class SUB_OP_clear_center_bones(bpy.types.Operator):
    bl_idname = 'sub.clear_center_bones'
    bl_label = 'Remove Keyframes from "C" Bones'
    bl_description = (
        'Return LegC and ClavicleC to rest on every frame of the current animation. '
        'Their child bones are re-keyed so the pose stays the same'
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode in {'POSE', 'OBJECT'} and find_target_armature(context) is not None

    def execute(self, context):
        try:
            cleared, shifted = clear_center_bones(context, find_target_armature(context))
        except (RuntimeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        if not cleared:
            self.report({'INFO'}, 'LegC and ClavicleC are already clean')
            return {'CANCELLED'}
        self.report({'WARNING'} if shifted else {'INFO'}, describe_result(cleared, shifted))
        return {'FINISHED'}
