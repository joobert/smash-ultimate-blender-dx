"""Bake "Exo" helper bones (H_Exo_*) to keyframes.

Exo bones get their pose from the helper-bone (hlpb) constraints Blender
builds from ``sub_helper_bone_data``. Those are per-axis Copy Rotation
constraints, usually at partial influence, so keying their visual pose and
leaving them live would apply them a second time on top of the keys. After a
bake the constraints stay on the bones but muted; nothing in the hlpb data
changes, and Refresh Helper Bone Constraints rebuilds them unmuted.
"""
import bpy

EXO_PREFIX = 'H_Exo_'


def exo_bone_names(obj):
    if obj is None or obj.type != 'ARMATURE':
        return []
    return [bone.name for bone in obj.data.bones if bone.name.startswith(EXO_PREFIX)]


def has_exo_bones(obj):
    return bool(exo_bone_names(obj))


def bake_exo_bones(context, obj, start, end, mute_constraints=True, *, strict=False, live_nla=False, strips=(),
                   preserve_subframes=False):
    """Key the evaluated pose of every exo bone from ``start`` to ``end``.

    Returns the number of bone-frames keyed.
    """
    from ..anim.layers import anim_layers_compat
    from . import create_animation_rig as rig
    from ..anim.fcurve_bulk import PoseKeyWriter

    names = exo_bone_names(obj)
    if not names:
        return 0
    scene = context.scene
    original = (scene.frame_current, scene.frame_subframe)
    writer = PoseKeyWriter(obj, continuous_euler=strict)
    from contextlib import nullcontext
    from .ik.ik_channels import sample_times, set_sample_frame
    session = nullcontext() if live_nla else anim_layers_compat.layer_edit_session(
        obj, context, frame_range=(start, end), strict=strict, preserve_subframes=preserve_subframes)
    try:
        with rig._disable_autokey(context), session:
            step = 4 if preserve_subframes else 1
            frames = sample_times(obj, start, end, strips=strips, step=step) if strict else range(int(start), int(end) + 1)
            for frame in frames:
                set_sample_frame(scene, frame)
                context.view_layer.update()
                for name in names:
                    pb = obj.pose.bones[name]
                    # Visual keying: the constrained pose, in the bone's local
                    # space relative to its (also evaluated) parent.
                    basis = obj.convert_space(
                        pose_bone=pb, matrix=pb.matrix, from_space='POSE', to_space='LOCAL')
                    writer.stash_matrix_basis(pb, frame, basis)
            writer.flush(strict=strict)
    finally:
        scene.frame_set(original[0], subframe=original[1])
    if mute_constraints:
        mute_exo_constraints(obj)
    context.view_layer.update()
    return len(frames) * len(names)


def mute_exo_constraints(obj):
    for name in exo_bone_names(obj):
        for constraint in obj.pose.bones[name].constraints:
            constraint.mute = True


def draw_exo_toggle(layout, operator, obj):
    """Show the Exo Bones toggle only when the armature has exo bones."""
    if has_exo_bones(obj):
        layout.prop(operator, 'bake_exo')
