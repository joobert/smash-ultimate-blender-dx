import math

import bpy
import mathutils
from mathutils import Vector

from ...core.progress import BatchOperator, Progress
from ...core.blender_compat import assign_action, assign_bone_to_collection, ensure_bone_collection
from ...anim.fcurve_compat import collect_actions_for_armatures
from ...anim.layers import anim_layers_compat
from .bake_transaction import BakeTransaction, validate_switch_slot
from .apply_ik_animation import (
    action_bake_frame_range,
    bake_action_visual,
    collect_fk_bone_names,
    delete_ik_bones_from_armature,
    get_ik_bone_names,
    remove_constraints_from_bones,
    remove_ik_fcurves_from_action,
)

def _leg_bone_names(ssp):
    return {
        "L": {
            "leg": ssp.bulk_ik_leg_l,
            "knee": ssp.bulk_ik_knee_l,
            "foot": ssp.bulk_ik_foot_l,
        },
        "R": {
            "leg": ssp.bulk_ik_leg_r,
            "knee": ssp.bulk_ik_knee_r,
            "foot": ssp.bulk_ik_foot_r,
        },
    }


def _validate_leg_bones(armature_data, bone_names):
    missing = []
    for side, roles in bone_names.items():
        for role, name in roles.items():
            if not name:
                missing.append(f"{role} ({side})")
            elif name not in armature_data.bones:
                missing.append(name)
    return missing


def _leg_ik_exists(armature_data):
    for side in ("L", "R"):
        if f"FootIK{side}" not in armature_data.bones or f"KneeIK{side}" not in armature_data.bones:
            return False
    return True


def ensure_leg_ik_rig(armature_object, bone_names):
    """Create foot/knee IK bones and constraints using custom FK bone names."""
    with anim_layers_compat.anim_layers_paused():
        return _ensure_leg_ik_rig_impl(armature_object, bone_names)


def _ensure_leg_ik_rig_impl(armature_object, bone_names):
    """Create foot/knee IK bones and constraints using custom FK bone names."""
    if _leg_ik_exists(armature_object.data):
        return True

    armature = armature_object.data
    ik_scale_factor = 1.5
    created_any = False

    bpy.ops.object.mode_set(mode="EDIT")

    for side in ("L", "R"):
        names = bone_names[side]
        leg_bone = armature.edit_bones.get(names["leg"])
        knee_bone = armature.edit_bones.get(names["knee"])
        foot_bone = armature.edit_bones.get(names["foot"])

        if not all([leg_bone, knee_bone, foot_bone]):
            continue

        fk_knee_pos = knee_bone.head
        char_forward_local = Vector((0.0, -1.0, 0.0))
        thigh_vec = leg_bone.tail - leg_bone.head
        thigh_dir = thigh_vec.normalized() if thigh_vec.length > 0.001 else Vector((0, 0, 1))

        pole_dir_initial = char_forward_local - char_forward_local.project(thigh_dir)
        if pole_dir_initial.length < 0.01:
            char_up_local = Vector((0.0, 0.0, 1.0))
            pole_dir_initial = char_up_local - char_up_local.project(thigh_dir)
            if pole_dir_initial.length < 0.01:
                char_right_local = Vector((1.0, 0.0, 0.0))
                pole_dir_initial = char_right_local - char_right_local.project(thigh_dir)

        if pole_dir_initial.length > 0.001:
            pole_dir_initial.normalize()
        else:
            pole_dir_initial = Vector((0.0, -1.0, 0.0))

        pole_distance_factor = 0.75
        actual_pole_distance = leg_bone.length * pole_distance_factor
        if actual_pole_distance < 0.1:
            actual_pole_distance = 0.5

        knee_ik_bone = armature.edit_bones.new(f"KneeIK{side}")
        knee_ik_bone.head = fk_knee_pos + pole_dir_initial * actual_pole_distance
        pole_bone_length = max(leg_bone.length * 0.2, 0.2) * ik_scale_factor
        knee_ik_bone.tail = knee_ik_bone.head + pole_dir_initial * pole_bone_length
        if pole_dir_initial.length > 0.001:
            knee_ik_bone.align_roll(pole_dir_initial)

        foot_ik_bone = armature.edit_bones.new(f"FootIK{side}")
        foot_ik_bone.head = knee_bone.tail
        foot_ik_length = foot_bone.length if foot_bone.length > 0.01 else leg_bone.length * 0.3
        foot_ik_length *= ik_scale_factor
        if foot_ik_length < 0.1:
            foot_ik_length = 0.3
        foot_fk_dir = (
            (foot_bone.tail - foot_bone.head).normalized()
            if foot_bone.length > 0.001
            else Vector((0, 0, -1))
        )
        foot_ik_bone.tail = foot_ik_bone.head + foot_fk_dir * foot_ik_length
        foot_ik_bone.roll = math.radians(90.0)
        created_any = True

    bpy.ops.object.mode_set(mode="POSE")

    if not created_any:
        return False

    for side in ("L", "R"):
        names = bone_names[side]
        knee_pose = armature_object.pose.bones.get(names["knee"])
        foot_pose = armature_object.pose.bones.get(names["foot"])
        foot_ik_target = armature_object.pose.bones.get(f"FootIK{side}")
        knee_pole_target = armature_object.pose.bones.get(f"KneeIK{side}")

        if not all([knee_pose, foot_pose, foot_ik_target, knee_pole_target]):
            continue

        if not any(c.type == "IK" for c in knee_pose.constraints):
            knee_ik_constraint = knee_pose.constraints.new("IK")
            knee_ik_constraint.name = "IK_Constraint"
            knee_ik_constraint.target = armature_object
            knee_ik_constraint.subtarget = foot_ik_target.name
            knee_ik_constraint.pole_target = armature_object
            knee_ik_constraint.pole_subtarget = knee_pole_target.name
            knee_ik_constraint.chain_count = 2
            knee_ik_constraint.pole_angle = 0.0

        if not any(c.type == "COPY_ROTATION" for c in foot_pose.constraints):
            foot_rot_constraint = foot_pose.constraints.new("COPY_ROTATION")
            foot_rot_constraint.target = armature_object
            foot_rot_constraint.subtarget = foot_ik_target.name

        foot_ik_bone = armature_object.pose.bones.get(f"FootIK{side}")
        foot_fk = armature_object.pose.bones.get(names["foot"])
        if foot_ik_bone and foot_fk:
            foot_ik_bone.matrix = foot_fk.matrix.copy()

    for bone in armature.bones:
        if "IK" in bone.name:
            bone.color.palette = "THEME01"

    ik_bone_collection = ensure_bone_collection(armature, "FootIK Bones")
    for bone in armature.bones:
        if "IK" in bone.name:
            assign_bone_to_collection(ik_bone_collection, bone)

    return True


def get_armature_actions(armature_object):
    """Return pose actions for this armature, excluding SAP/_old backups."""
    return collect_actions_for_armatures([armature_object])


def _bake_jobs(obj, actions):
    """Prefer actual bindings over slot names, including non-active NLA clips."""
    from ...core.blender_compat import slot_has_channels, slot_id_type
    validate_switch_slot(obj.data)
    anim = obj.animation_data
    bindings = {}
    if anim:
        if anim.action and anim.action.slots and anim.action_slot is None:
            raise RuntimeError(f"Select an action slot for {anim.action.name} before baking")
        for source in [anim, *(strip for track in anim.nla_tracks for strip in track.strips)]:
            if source.action and source.action_slot:
                bindings.setdefault(source.action, {})[source.action_slot.identifier] = source.action_slot
    for action in actions:
        if action in bindings:
            for slot in bindings[action].values():
                yield action, slot
            continue
        keyed = [s for s in action.slots if slot_id_type(s) == 'OBJECT' and slot_has_channels(action, s)]
        if len(keyed) > 1:
            raise RuntimeError(f"Select an action slot for {action.name} before baking")
        if keyed:
            yield action, keyed[0]
            continue
        fitting = [s for s in action.slots if slot_id_type(s) == 'OBJECT']
        if len(fitting) > 1:
            raise RuntimeError(f"Select an action slot for {action.name} before baking")
        yield action, fitting[0] if fitting else None


def _draw_bulk_ik_bone_pickers(layout, context, ssp):
    box = layout.box()
    box.label(text="Left Leg Bones:")
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_leg_l", context.object.data, "bones", text="Leg")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_leg_l"
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_knee_l", context.object.data, "bones", text="Knee")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_knee_l"
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_foot_l", context.object.data, "bones", text="Foot")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_foot_l"

    box = layout.box()
    box.label(text="Right Leg Bones:")
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_leg_r", context.object.data, "bones", text="Leg")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_leg_r"
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_knee_r", context.object.data, "bones", text="Knee")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_knee_r"
    row = box.row(align=True)
    row.prop_search(ssp, "bulk_ik_foot_r", context.object.data, "bones", text="Foot")
    op = row.operator(SUB_OP_bulk_ik_pick_bone.bl_idname, text="", icon="EYEDROPPER")
    op.target_property = "bulk_ik_foot_r"


class SUB_OP_bulk_ik_pick_bone(bpy.types.Operator):
    bl_idname = "sub.bulk_ik_pick_bone"
    bl_label = "Pick Bone"
    bl_description = "Assign the selected pose/edit bone to this Bulk IK slot"
    bl_options = {"REGISTER", "UNDO"}

    target_property: bpy.props.StringProperty(options={"SKIP_SAVE"})

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        active_obj = context.active_object
        if not active_obj or active_obj.type != "ARMATURE":
            self.report({"ERROR"}, "Active object must be an armature")
            return {"CANCELLED"}

        selected_bone_name = None
        if context.mode == "POSE":
            if context.active_pose_bone:
                selected_bone_name = context.active_pose_bone.name
            else:
                selected = [bone for bone in active_obj.pose.bones if bone.bone.select]
                if selected:
                    selected_bone_name = selected[0].name
        elif context.mode == "EDIT_ARMATURE":
            if context.active_bone:
                selected_bone_name = context.active_bone.name
            else:
                selected = [bone for bone in active_obj.data.edit_bones if bone.select]
                if selected:
                    selected_bone_name = selected[0].name

        if not selected_bone_name:
            self.report({"ERROR"}, "No bone selected in pose or edit mode")
            return {"CANCELLED"}

        if not hasattr(ssp, self.target_property):
            return {"CANCELLED"}

        setattr(ssp, self.target_property, selected_bone_name)
        self.report({"INFO"}, f"Assigned '{selected_bone_name}'")
        return {"FINISHED"}


class SUB_OP_bulk_ik_match_all(BatchOperator, bpy.types.Operator):
    """Create leg IK and match FK to IK for every loaded animation on the armature"""
    bl_description = 'Create leg IK and match FK to IK for every loaded animation on the armature'
    bl_idname = "sub.bulk_ik_match_all"
    bl_label = "Run Bulk IK"
    bl_options = {"REGISTER", "UNDO"}

    remove_knee_frames: bpy.props.BoolProperty(
        name="Delete Knee/Leg FK Keyframes",
        description="Permanently delete Knee/Leg keys after matching. Leave off so the original FK animation is kept (muted while IK is on)",
        default=False,
    )

    reference_frame: bpy.props.EnumProperty(
        name="Reference Frame",
        items=(
            ("FIRST", "Keep First Frame", "Keep only the first frame's keys"),
            ("LAST", "Keep Last Frame", "Keep only the last frame's keys"),
        ),
        default="LAST",
    )

    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj and obj.type == "ARMATURE" and context.mode in {"OBJECT", "POSE"}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        ssp = context.scene.sub_scene_properties
        actions = get_armature_actions(context.object) if context.object else []
        layout.label(text=f"Will process {len(actions)} animation(s)")
        layout.prop(self, "remove_knee_frames")
        if self.remove_knee_frames:
            layout.prop(self, "reference_frame")
        _draw_bulk_ik_bone_pickers(layout, context, ssp)

    def batch_steps(self, context):
        armature_object = context.object
        ssp = context.scene.sub_scene_properties
        bone_names = _leg_bone_names(ssp)

        missing = _validate_leg_bones(armature_object.data, bone_names)
        if missing:
            self.report({"ERROR"}, f"Missing bones: {', '.join(missing)}")
            return {"CANCELLED"}

        actions = get_armature_actions(armature_object)
        if not actions:
            self.report({"ERROR"}, "No animations found for this armature")
            return {"CANCELLED"}

        original_action = None
        if armature_object.animation_data:
            original_action = armature_object.animation_data.action
        original_slot = armature_object.animation_data.action_slot if armature_object.animation_data else None
        original_frame = context.scene.frame_current
        original_frame_start = context.scene.frame_start
        original_frame_end = context.scene.frame_end

        if not armature_object.animation_data:
            armature_object.animation_data_create()

        context.view_layer.objects.active = armature_object
        armature_object.select_set(True)

        if not ensure_leg_ik_rig(armature_object, bone_names):
            self.report({"ERROR"}, "Failed to create leg IK bones")
            return {"CANCELLED"}

        if context.mode != "POSE":
            bpy.ops.object.mode_set(mode="POSE")

        total_actions = len(actions)
        badge = Progress(context, total=total_actions, label='Bulk IK', cancellable=True,
                         modal=getattr(self, '_batch_timer', None) is not None)
        badge.__enter__()
        cancelled_at = None

        processed = 0
        try:
            for action_index, action in enumerate(actions):
                if not (yield from badge.before_item(action_index, action.name)):
                    cancelled_at = action_index
                    break

                assign_action(armature_object.animation_data, action)
                fr_start, fr_end = action_bake_frame_range(
                    action, context.scene, armature_object.animation_data.action_slot)
                context.scene.frame_start = fr_start
                context.scene.frame_end = fr_end

                result = bpy.ops.sub.fk_to_ik_transfer(
                    "EXEC_DEFAULT",
                    entire_animation=True,
                    auto_keyframe=True,
                    cleanup_mode="LEGS",
                    remove_knee_frames=self.remove_knee_frames,
                    remove_arm_frames=False,
                    reference_frame=self.reference_frame,
                    reset_foot_bones=False,
                    show_progress=False,
                    custom_leg_bone_l=ssp.bulk_ik_leg_l,
                    custom_knee_bone_l=ssp.bulk_ik_knee_l,
                    custom_foot_bone_l=ssp.bulk_ik_foot_l,
                    custom_leg_bone_r=ssp.bulk_ik_leg_r,
                    custom_knee_bone_r=ssp.bulk_ik_knee_r,
                    custom_foot_bone_r=ssp.bulk_ik_foot_r,
                )
                if "FINISHED" not in result:
                    self.report({"WARNING"}, f"Skipped or failed on action: {action.name}")
                    continue
                processed += 1

            if cancelled_at is None:
                badge.update(total_actions)
            if cancelled_at is not None:
                self.report({"WARNING"}, f"Bulk IK cancelled at {cancelled_at}/{total_actions}: {processed} animations converted")
                return {"CANCELLED"}
            self.report({"INFO"}, f"Bulk IK complete: {processed}/{total_actions} animations")
            return {"FINISHED"}

        except Exception as exc:
            self.report({"ERROR"}, f"Bulk IK failed: {exc}")
            return {"CANCELLED"}

        finally:
            badge.__exit__(None, None, None)
            context.scene.frame_start = original_frame_start
            context.scene.frame_end = original_frame_end
            if original_action and armature_object.animation_data:
                assign_action(armature_object.animation_data, original_action)
                if original_slot is not None:
                    armature_object.animation_data.action_slot = original_slot
            context.scene.frame_set(original_frame)


class SUB_OP_bulk_ik_bake_all(BatchOperator, bpy.types.Operator):
    """Bake IK to FK for every loaded animation, then remove the IK rig"""
    bl_description = 'Bake IK to FK for every loaded animation, then remove the IK rig'
    bl_idname = "sub.bulk_ik_bake_all"
    bl_label = "Bulk Bake & Remove IK"
    bl_options = {"REGISTER", "UNDO"}

    bake_exo: bpy.props.BoolProperty(
        name="Exo Bones",
        description="Key the helper-constraint pose of the H_Exo_ bones, then mute those constraints",
        default=False,
    )
    preserve_subframes: bpy.props.BoolProperty(
        name="Preserve Subframes",
        description="Insert subframe keys for slow-motion, motion blur, or scaled NLA playback (slower; not needed for .nuanmb export)",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        obj = context.object
        return obj and obj.type == "ARMATURE" and context.mode in {"OBJECT", "POSE"}

    def invoke(self, context, event):
        from ..exo_bake import has_exo_bones
        self.bake_exo = self.bake_exo and has_exo_bones(context.object)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        from ..exo_bake import draw_exo_toggle
        layout = self.layout
        ssp = context.scene.sub_scene_properties
        actions = get_armature_actions(context.object) if context.object else []
        layout.label(text=f"Will bake {len(actions)} animation(s) to FK bones")
        layout.label(text="IK bones and constraints are removed after all bakes finish")
        layout.prop(self, "preserve_subframes")
        draw_exo_toggle(layout, self, context.object)
        _draw_bulk_ik_bone_pickers(layout, context, ssp)

    def batch_steps(self, context):
        armature_object = context.object
        ssp = context.scene.sub_scene_properties
        bone_names = _leg_bone_names(ssp)

        actions = get_armature_actions(armature_object)
        if not actions:
            self.report({"ERROR"}, "No animations found for this armature")
            return {"CANCELLED"}

        if not get_ik_bone_names(armature_object.data):
            self.report({"ERROR"}, "No IK bones found. Run Bulk IK or create IK bones first.")
            return {"CANCELLED"}

        original_action = None
        if armature_object.animation_data:
            original_action = armature_object.animation_data.action
        original_slot = armature_object.animation_data.action_slot if armature_object.animation_data else None
        original_frame = context.scene.frame_current
        original_frame_start = context.scene.frame_start
        original_frame_end = context.scene.frame_end

        if not armature_object.animation_data:
            armature_object.animation_data_create()

        context.view_layer.objects.active = armature_object
        armature_object.select_set(True)

        if context.mode != "POSE":
            bpy.ops.object.mode_set(mode="POSE")

        if armature_object.data.get("sub_independent_ik"):
            from . import ik_channels
            ik_bone_names = list(ik_channels.ik_bone_names(armature_object))
        else:
            ik_bone_names = get_ik_bone_names(armature_object.data)
        fk_bone_names = collect_fk_bone_names(armature_object, bone_names)
        from .. import exo_bake
        bake_exo = self.bake_exo and exo_bake.has_exo_bones(armature_object)
        try:
            jobs = list(_bake_jobs(armature_object, actions))
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        total_actions = len(jobs)
        cancelled_at = None

        # Action assignment only evaluates keyed channels. Reset sparse clips
        # to the user's pose instead of inheriting the preceding clip's values.
        from ..facial.face_picker import snapshot_pose_channels
        initial_pose = {pb.name: snapshot_pose_channels(pb) for pb in armature_object.pose.bones}
        controls = {pb.name: {key: value.to_list() if hasattr(value, 'to_list') else value
                              for key, value in pb.items() if key.startswith('_IK ')}
                    for pb in armature_object.pose.bones}
        original_subframe = context.scene.frame_subframe

        def restore_pose():
            for name, channels in initial_pose.items():
                pb = armature_object.pose.bones.get(name)
                if pb:
                    for prop, value in channels.items():
                        setattr(pb, prop, value)
                    for key, value in controls[name].items():
                        if hasattr(pb[key], 'to_list'):
                            pb[key][:] = value
                        else:
                            pb[key] = value

        data = armature_object.data
        had_data_animation = data.animation_data is not None
        data.animation_data_create()
        data_action, data_slot = data.animation_data.action, data.animation_data.action_slot
        data_nla = data.animation_data.use_nla
        data_values = {name: getattr(data, name) for name in (
            'sub_use_ik', 'sub_use_ik_arms', 'sub_use_ik_legs',
            'sub_ik_stretch_arms', 'sub_ik_stretch_legs',
            'sub_ik_stretch_chain_arms', 'sub_ik_stretch_chain_legs',
            'sub_ik_progressive_scale_arms', 'sub_ik_progressive_scale_legs',
            'sub_ik_stretch_follow_arms', 'sub_ik_stretch_follow_legs')}
        processed = 0
        removed_fcurves_total = 0
        badge = Progress(context, total=total_actions, label='Baking IK to FK', cancellable=True,
                         modal=getattr(self, '_batch_timer', None) is not None)
        badge.__enter__()
        try:
            with BakeTransaction() as transaction, anim_layers_compat.layer_edit_session(armature_object, context):
                completed = []
                for action_index, (action, bound_slot) in enumerate(jobs):
                    if not (yield from badge.before_item(action_index, action.name)):
                        cancelled_at = action_index
                        break

                    # Watch before assign_action so any newly created OBJECT slot
                    # is also removed if the batch fails or is cancelled.
                    transaction.watch(action, bound_slot)
                    assign_action(armature_object.animation_data, action)
                    # Switch animation and its keyed IK/FK settings together.
                    if bound_slot:
                        armature_object.animation_data.action_slot = bound_slot
                    slot = armature_object.animation_data.action_slot
                    restore_pose()
                    for name, value in data_values.items():
                        setattr(data, name, value)
                    data.animation_data.use_nla = False
                    sap_action = bpy.data.actions.get(f'{armature_object.name} {action.name} SAP Data')
                    if sap_action is None and action == original_action and data_action is not None:
                        sap_action = data_action
                    assign_action(data.animation_data, sap_action)
                    if data_slot and data.animation_data.action == data_action:
                        data.animation_data.action_slot = data_slot
                    validate_switch_slot(data)
                    fr_start, fr_end = action_bake_frame_range(
                        action, context.scene, armature_object.animation_data.action_slot)
                    context.scene.frame_start = fr_start
                    context.scene.frame_end = fr_end

                    # Each action must see exactly the same live rig. A non-destructive
                    # bake disables its outputs, so restore them before the next clip.
                    states = [(con, con.mute) for pb in armature_object.pose.bones for con in pb.constraints]
                    try:
                        if bake_exo:
                            # Muted once every animation is keyed, not per clip.
                            exo_bake.bake_exo_bones(context, armature_object, fr_start, fr_end,
                                                    mute_constraints=False, strict=True,
                                                    preserve_subframes=self.preserve_subframes)
                        bake_action_visual(context, armature_object, fr_start, fr_end,
                                           bone_names=fk_bone_names, clear_constraints=False,
                                           preserve_subframes=self.preserve_subframes)
                    finally:
                        for con, mute in states:
                            con.mute = mute
                    completed.append((action, slot))
                    processed += 1

                # A cancelled run keeps the IK rig: the animations not baked yet still need it.
                if cancelled_at is None:
                    for action, slot in completed:
                        removed_fcurves_total += remove_ik_fcurves_from_action(action, ik_bone_names, slot)
                    if bake_exo:
                        exo_bake.mute_exo_constraints(armature_object)
                    remove_constraints_from_bones(armature_object, fk_bone_names)
                    delete_ik_bones_from_armature(armature_object)
                    transaction.commit()
            if cancelled_at is None:
                badge.update(total_actions)
            if cancelled_at is not None:
                self.report(
                    {"WARNING"},
                    f"Bulk bake cancelled at {cancelled_at}/{total_actions}. Original clips restored.",
                )
                return {"CANCELLED"}
            self.report(
                {"INFO"},
                f"Bulk bake complete: {processed}/{total_actions} animations, "
                f"removed {removed_fcurves_total} IK channels",
            )
            return {"FINISHED"}

        except Exception as exc:
            self.report({"ERROR"}, f"Bulk bake failed: {exc}")
            return {"CANCELLED"}

        finally:
            badge.__exit__(None, None, None)
            restore_pose()
            if not transaction.committed:
                for name, value in data_values.items():
                    setattr(data, name, value)
            assign_action(data.animation_data, data_action)
            if data_action is not None:
                data.animation_data.action_slot = data_slot
            data.animation_data.use_nla = data_nla
            if not had_data_animation:
                data.animation_data_clear()
            context.scene.frame_start = original_frame_start
            context.scene.frame_end = original_frame_end
            if armature_object.animation_data:
                assign_action(armature_object.animation_data, original_action)
                if original_action is not None:
                    armature_object.animation_data.action_slot = original_slot
            context.scene.frame_set(original_frame, subframe=original_subframe)


def register():
    bpy.utils.register_class(SUB_OP_bulk_ik_pick_bone)
    bpy.utils.register_class(SUB_OP_bulk_ik_match_all)
    bpy.utils.register_class(SUB_OP_bulk_ik_bake_all)


def unregister():
    bpy.utils.unregister_class(SUB_OP_bulk_ik_bake_all)
    bpy.utils.unregister_class(SUB_OP_bulk_ik_match_all)
    bpy.utils.unregister_class(SUB_OP_bulk_ik_pick_bone)
