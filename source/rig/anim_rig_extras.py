"""Add / remove Animation Rig extras (IK, eyes, fingers) after Create.

Also re-match IK to a newly loaded animation.
"""

from __future__ import annotations

import bpy
from bpy.types import Operator

from .create_animation_rig import (
    ProgressCursor,
    _activate_armature,
    _ensure_extra_arm_ik,
    _ik_fk_props,
    apply_eye_look_shape,
    apply_eye_option_shapes,
    armature_has_ik,
    finalize_ik_controls,
    find_target_armature,
)
from ..anim.layers import anim_layers_compat
from .ik import apply_ik_animation
from .facial import eye_rig
from . import finger_sliders
from .ik import fk_to_ik

def _current_anim_action(armature_obj):
    """Track the action driving the viewport, including NLA-only actions."""
    return anim_layers_compat.viewport_driving_action(armature_obj)[0]


def mark_ik_matched(armature_obj, limbs="BOTH"):
    from .ik.ik_channels import mark_matched
    mark_matched(armature_obj, _current_anim_action(armature_obj), limbs)


def animation_needs_ik_match(armature_obj):
    from .ik.ik_channels import unmatched
    return bool(armature_obj and unmatched(armature_obj, _current_anim_action(armature_obj)))


def has_eye_look(armature_obj):
    return eye_rig.has_eye_look_controls(armature_obj)


def has_finger_controls(armature_obj):
    return finger_sliders.has_finger_sliders(armature_obj)


_LABEL_FACTOR = 0.3


def _labeled_row(column, text=''):
    """Row whose label sits in a fixed-width first column, so every row in
    the IK / FK section lines up. Returns the value area."""
    split = column.row(align=True).split(factor=_LABEL_FACTOR, align=True)
    split.label(text=text)
    return split.row(align=True)


def _pull_label(pole_name):
    """'ArmIKL' / 'KneeIKL' -> 'Pull L'; other pole names are kept as they are."""
    for prefix in ('ArmIK', 'KneeIK'):
        if pole_name.startswith(prefix) and len(pole_name) > len(prefix):
            return 'Pull ' + pole_name[len(prefix):]
    return pole_name + ' Pull'


def _draw_ik_stretch_rows(layout, arm, has_arms=None, has_legs=None):
    if arm is None or not arm.data.get('sub_independent_ik'):
        return
    has_arms = armature_has_ik(arm, 'ARMS') if has_arms is None else has_arms
    has_legs = armature_has_ik(arm, 'LEGS') if has_legs is None else has_legs
    if not (has_arms or has_legs):
        return
    from .ik.ik_channels import PULL_PROPERTIES, chains
    layout.label(text='Stretch', icon='CON_STRETCHTO')
    for kind, label, present in (('ARMS', 'Arms', has_arms), ('LEGS', 'Legs', has_legs)):
        if not present:
            continue
        suffix = kind.lower()
        stretch = getattr(arm.data, 'sub_ik_stretch_' + suffix)
        chain = getattr(arm.data, 'sub_ik_stretch_chain_' + suffix)
        values = _labeled_row(layout.column(align=True), label)
        values.operator('sub.key_ik_stretch', text='Stretch', depress=stretch).limbs = kind
        values.prop(arm.data, 'sub_ik_stretch_chain_' + suffix, text='Chain', toggle=True)
        # Sliders need the full width to show their names.
        column = layout.column(align=True)
        if chain:
            column.prop(arm.data, 'sub_ik_stretch_follow_' + suffix, slider=True)
        column.prop(arm.data, 'sub_ik_progressive_scale_' + suffix, text='Progressive Scale', slider=True)
        poles = [arm.pose.bones[pole] for _kind, _names, _target, pole in chains(arm, kind)
                 if pole in arm.pose.bones]
        if poles:
            pulls = column.row(align=True)
            # ArmIK Pull acts independently; KneeIK Pull stays gated on Stretch and Chain.
            pulls.enabled = True if kind == 'ARMS' else (stretch and chain)
            for pole in poles:
                pulls.prop(pole.bone, PULL_PROPERTIES[kind], text=_pull_label(pole.name), slider=True)


def _draw_ik_fk_switch_rows(layout, arm):
    """Shared Arms/Legs/Both IK/FK mode rows and stretch settings
    (Animation Rig + IK Tools). The current mode is shown pressed."""
    if arm is None or not armature_has_ik(arm):
        return
    from .create_animation_rig import armature_ik_is_enabled

    # Read the evaluated constraints: animated data properties on the original
    # datablock can lag behind the pose currently displayed by the dependency graph.
    evaluated = arm.evaluated_get(bpy.context.evaluated_depsgraph_get())

    def ik_enabled(kind):
        if arm.data.get("sub_independent_ik"):
            from .ik.ik_channels import outputs
            influences = [con.influence for _, con, _ in outputs(evaluated, kind) if not con.mute]
            if influences:
                return max(influences) > 0.5
        return armature_ik_is_enabled(evaluated, kind)

    has_arms = armature_has_ik(arm, "ARMS")
    has_legs = armature_has_ik(arm, "LEGS")
    modes = {kind: ik_enabled(kind) for kind, present in (("ARMS", has_arms), ("LEGS", has_legs)) if present}
    if has_arms and has_legs:
        # Pressed only when arms and legs agree.
        modes["BOTH"] = modes["ARMS"] if modes["ARMS"] == modes["LEGS"] else None

    layout.label(text='Mode', icon='CON_KINEMATIC')
    column = layout.column(align=True)
    for kind, label in (("ARMS", "Arms"), ("LEGS", "Legs"), ("BOTH", "Both")):
        if kind not in modes:
            continue
        values = _labeled_row(column, label)
        for to_ik, text in ((True, "IK"), (False, "FK")):
            op = values.operator("sub.anim_rig_toggle_ik_fk", text=text,
                                 depress=modes[kind] is to_ik)
            op.limbs = kind
            op.set_enabled = True
            op.enable_ik = to_ik
    if arm.data.get('sub_independent_ik'):
        layout.separator(factor=0.5)
        _draw_ik_stretch_rows(layout, arm, has_arms, has_legs)
    if animation_needs_ik_match(arm):
        layout.separator(factor=0.5)
        layout.operator(
            "sub.match_ik_to_animation",
            text="Match IK to Current Animation",
            icon="CON_ARMATURE",
        )


def draw_anim_rig_extras(layout, context, arm):
    """UI under Create Animation Rig: detect missing/present extras."""
    from .create_animation_rig import armature_has_animation_rig

    from .components.component_workflow import has_components
    if arm is None or not (armature_has_animation_rig(arm) or has_components(arm)):
        return

    has_ik = armature_has_ik(arm)
    has_eyes = has_eye_look(arm)
    has_fingers = has_finger_controls(arm)

    box = layout.box()
    box.label(text="Rig Extras", icon="MODIFIER")

    # IK
    row = box.row(align=True)
    row.label(text="IK")
    if has_ik:
        row.label(text="Added", icon="CHECKMARK")
        row.operator("sub.anim_rig_remove_ik", text="Bake & Remove", icon="ACTION").bake = True
        row.operator("sub.anim_rig_remove_ik", text="", icon="X").bake = False
    else:
        row.label(text="Missing")
        row.operator("sub.anim_rig_add_ik", text="Add IK", icon="CON_KINEMATIC")

    # Eyes
    row = box.row(align=True)
    row.label(text="Eyes")
    if has_eyes:
        row.label(text="Added", icon="CHECKMARK")
        row.operator("sub.anim_rig_remove_eyes", text="Bake & Remove", icon="ACTION").bake = True
        row.operator("sub.anim_rig_remove_eyes", text="", icon="X").bake = False
    else:
        row.label(text="Missing")
        row.operator("sub.anim_rig_add_eyes", text="Add Eyes", icon="HIDE_OFF")

    # Fingers
    row = box.row(align=True)
    row.label(text="Fingers")
    if has_fingers:
        row.label(text="Added", icon="CHECKMARK")
        row = box.row(align=True)
        row.operator("sub.anim_rig_match_fingers", text="Match Animation", icon="CON_ACTION")
        row = box.row(align=True)
        row.operator("sub.anim_rig_remove_fingers", text="Bake & Remove", icon="ACTION").bake = True
        row.operator("sub.anim_rig_remove_fingers", text="", icon="X").bake = False
    else:
        row.label(text="Missing")
        row.operator("sub.anim_rig_add_fingers", text="Add Fingers", icon="DRIVER")

    from .components.component_workflow import has_components
    row = box.row(align=True)
    row.label(text='Custom Components')
    if has_components(arm):
        row = box.row(align=True)
        row.operator('sub.components_match', text='Match Animation', icon='CON_ACTION')
        row = box.row(align=True)
        row.operator('sub.components_bake_remove', text='Bake & Remove', icon='ACTION').bake = True
        row.operator('sub.components_bake_remove', text='', icon='X').bake = False
    else:
        row.operator('sub.custom_components', text='Add Components')
    from .components.component_workflow import draw_isolated_switches
    draw_isolated_switches(box, arm)
    from .facial.face_components import draw_rig_expressions
    draw_rig_expressions(box,arm)


class SUB_OP_match_ik_to_animation(Operator):
    """Re-run FK→IK matching for the current / entire animation (dialog)."""

    bl_idname = "sub.match_ik_to_animation"
    bl_label = "Match IK to Current Animation"
    bl_description = (
        "Match IK controllers to the FK pose for this animation "
        "(current frame or entire range — same dialog as Create IK)"
    )
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and armature_has_ik(arm)

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None or not armature_has_ik(arm):
            self.report({"ERROR"}, "No IK bones on this armature.")
            return {"CANCELLED"}
        _activate_armature(context, arm)
        if context.mode != "POSE":
            bpy.ops.object.mode_set(mode="POSE")
        has_arms = armature_has_ik(arm, "ARMS")
        has_legs = armature_has_ik(arm, "LEGS")
        if has_arms and not has_legs:
            mode = "ARMS"
        elif has_legs and not has_arms:
            mode = "LEGS"
        else:
            # Both present — dialog defaults to Legs; user can pick Arms/Both
            mode = "LEGS"
        fk_to_ik.invoke_position_match_dialog(cleanup_mode=mode)
        return {"FINISHED"}


class SUB_OP_anim_rig_add_ik(Operator):
    bl_idname = "sub.anim_rig_add_ik"
    bl_label = "Add IK"
    bl_description = "Create arm + leg IK bones on this armature and open the match dialog"
    bl_options = {"REGISTER", "UNDO"}

    match_position: bpy.props.BoolProperty(name="Match IK to FK", default=True)

    limbs: bpy.props.EnumProperty(name="Limbs", items=(('LEGS', "Legs", ""), ('ARMS', "Arms", ""), ('BOTH', "Arms and Legs", "")), default='BOTH')

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and not armature_has_ik(arm)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        with anim_layers_compat.anim_layers_paused():
            from .ik.ik_channels import create_controls
            result = {"FINISHED"} if create_controls(context, arm, self.limbs) else {"CANCELLED"}
            if result != {"FINISHED"} and not armature_has_ik(arm):
                self.report({"ERROR"}, "Could not create IK bones.")
                return {"CANCELLED"}
            if context.mode != "POSE":
                bpy.ops.object.mode_set(mode="POSE")
            finalize_ik_controls(arm, context)
        if self.match_position:
            fk_to_ik.invoke_position_match_dialog(cleanup_mode=self.limbs)
        self.report({"INFO"}, f"Added IK to {arm.name}.")
        return {"FINISHED"}


class SUB_OP_anim_rig_remove_ik(Operator):
    bl_idname = "sub.anim_rig_remove_ik"
    bl_label = "Remove IK"
    bl_description = "Remove IK bones (optionally bake FK visuals first)"
    bl_options = {"REGISTER", "UNDO"}

    bake: bpy.props.BoolProperty(name="Bake first", default=True, options={"SKIP_SAVE"})

    limbs: bpy.props.EnumProperty(name="Limbs", items=(("BOTH", "All present IK", ""), ("LEGS", "Legs only", ""), ("ARMS", "Arms only", "")), default="BOTH")
    preserve_subframes: bpy.props.BoolProperty(
        name="Preserve Subframes",
        description="Insert subframe keys for slow-motion, motion blur, or scaled NLA playback (slower; not needed for .nuanmb export)",
        default=False,
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "bake")
        layout.prop(self, "limbs")
        if self.bake:
            layout.prop(self, "preserve_subframes")

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and armature_has_ik(arm)

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        with anim_layers_compat.anim_layers_paused():
            if self.bake:
                with ProgressCursor(context, "Removing IK") as progress:
                    progress.update(0.15)
                    try:
                        apply_ik_animation.bake_and_clean_current_action(
                            context, arm, remove_ik_rig=True, limbs=self.limbs,
                            preserve_subframes=self.preserve_subframes,
                        )
                    except RuntimeError as exc:
                        self.report({'ERROR'}, str(exc))
                        return {'CANCELLED'}
                    progress.update(1.0)
                msg = "Baked and removed IK"
            elif arm.data.get("sub_independent_ik"):
                from .ik.ik_channels import remove
                remove(context, arm, self.limbs)
                msg = "Removed IK (no bake)"
            else:
                from .create_animation_rig import (
                    _remove_ik_influence_drivers,
                    _remove_ik_fk_switch_keys,
                    unmute_all_ik_fk_fcurves,
                )
                unmute_all_ik_fk_fcurves(arm)
                fk_names = apply_ik_animation.collect_fk_bone_names(arm)
                apply_ik_animation.remove_constraints_from_bones(arm, fk_names)
                apply_ik_animation.delete_ik_bones_from_armature(arm)
                _remove_ik_influence_drivers(arm)
                _remove_ik_fk_switch_keys(arm)
                unmute_all_ik_fk_fcurves(arm)
                if context.mode not in {"POSE", "OBJECT"}:
                    bpy.ops.object.mode_set(mode="POSE")
                msg = "Removed IK (no bake)"
        self.report({"INFO"}, f"{msg} on {arm.name}.")
        return {"FINISHED"}


class SUB_OP_anim_rig_add_eyes(Operator):
    bl_idname = "sub.anim_rig_add_eyes"
    bl_label = "Add Eye Look"
    bl_description = "Add the eye look control bone and shapes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and not has_eye_look(arm)

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        if context.mode != "POSE":
            bpy.ops.object.mode_set(mode="POSE")
        ssp = getattr(context.scene, "sub_scene_properties", None)
        try:
            eye_rig.setup_eye_cv31_tracks(arm, context)
        except Exception:
            pass
        ok, message = eye_rig.add_eye_look_control_bone(
            arm, include_invert_sliders=True, material_anim="MATCH"
        )
        if not ok:
            self.report({"ERROR"}, message or "Could not add eye look.")
            return {"CANCELLED"}
        apply_eye_look_shape(context, arm)
        apply_eye_option_shapes(context, arm, ssp)
        if ssp is not None:
            ssp.eye_look_mode = "OFFSET"
            eye_rig.ensure_eye_live_preview(context.scene)
        self.report({"INFO"}, message)
        return {"FINISHED"}


class SUB_OP_anim_rig_remove_eyes(Operator):
    bl_idname = "sub.anim_rig_remove_eyes"
    bl_label = "Remove Eye Look"
    bl_description = "Remove eye look control (optionally bake CustomVector31 first)"
    bl_options = {"REGISTER", "UNDO"}

    bake: bpy.props.BoolProperty(name="Bake first", default=True, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return has_eye_look(find_target_armature(context))

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        if context.mode != "POSE":
            bpy.ops.object.mode_set(mode="POSE")
        if self.bake:
            baked = eye_rig.bake_eye_look_keys(context, arm)
            eye_rig.remove_eye_look_control_bone(arm)
            self.report({"INFO"}, f"Baked {baked} eye keys and removed eye look.")
        else:
            eye_rig.remove_eye_look_control_bone(arm)
            self.report({"INFO"}, "Removed eye look (no bake).")
        return {"FINISHED"}


def match_existing_finger_animation(context, arm):
    from ..anim.layers import anim_layers_compat
    from .components import component_matching
    if anim_layers_compat.viewport_driving_action(arm)[0] is None:
        return False
    component_matching.match_animation(context, arm, context.scene.frame_start,
        context.scene.frame_end, include_fingers=True, match_ik=False, fingers_only=True)
    return True


class SUB_OP_anim_rig_match_fingers(Operator):
    bl_idname = "sub.anim_rig_match_fingers"
    bl_label = "Match Finger Controls to Animation"
    bl_description = "Match the scene frame range using sliders for shared curl and circles for individual joint motion"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and has_finger_controls(arm) and arm.animation_data is not None and arm.animation_data.action is not None

    def execute(self, context):
        arm = find_target_armature(context)
        try:
            match_existing_finger_animation(context, arm)
        except (ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, 'Matched animation to finger sliders and circles.')
        return {'FINISHED'}


class SUB_OP_anim_rig_add_fingers(Operator):
    bl_idname = "sub.anim_rig_add_fingers"
    bl_label = "Add Finger Sliders"
    bl_description = "Build finger slider controls on this armature"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        arm = find_target_armature(context)
        return arm is not None and not has_finger_controls(arm)

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        count = finger_sliders.build_finger_sliders(context, arm)
        if count:
            match_existing_finger_animation(context, arm)
        self.report({"INFO"}, f"Added {count} finger controls. Animation matched.")
        return {"FINISHED"}


class SUB_OP_anim_rig_remove_fingers(Operator):
    bl_idname = "sub.anim_rig_remove_fingers"
    bl_label = "Remove Finger Sliders"
    bl_description = "Remove finger sliders (optionally bake finger poses first)"
    bl_options = {"REGISTER", "UNDO"}

    bake: bpy.props.BoolProperty(name="Bake first", default=True, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return has_finger_controls(find_target_armature(context))

    def execute(self, context):
        arm = find_target_armature(context)
        if arm is None:
            return {"CANCELLED"}
        _activate_armature(context, arm)
        if self.bake:
            keyed = finger_sliders.bake_finger_slider_keys(context, arm)
            finger_sliders.remove_finger_sliders(context, arm)
            self.report({"INFO"}, f"Baked {keyed} finger keys and removed sliders.")
        else:
            finger_sliders.remove_finger_sliders(context, arm)
            self.report({"INFO"}, "Removed finger sliders (no bake).")
        return {"FINISHED"}
