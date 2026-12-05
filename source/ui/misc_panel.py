import os
import threading

from ..model.tools.armature_rolls import pending_bones

import bpy

from bpy.types import Panel, Operator
from bpy.props import StringProperty

from ..model.material.convert_smash_material import find_target_armature as find_material_armature, armature_has_converted_smash_materials, armature_has_unconverted_smash_materials
from ..rig.create_animation_rig import armature_has_animation_rig, armature_has_ik, find_target_armature as find_anim_rig_armature

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..anim.anim_data import SUB_PG_sub_anim_data

class SUB_PT_animation_tools(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Animation Tools'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        modes = ['POSE', 'OBJECT', 'EDIT_ARMATURE']  # Allow panel in all these modes
        return context.mode in modes or bool(context.scene.sub_shape_edit_object)

    def draw(self, context):
        self.layout.use_property_decorate = False
        ssp: SUB_PG_sub_anim_data = context.scene.sub_scene_properties

        layout = self.layout
        layout.use_property_split = False

        row = layout.row(align=True)
        row.scale_y = 1.0
        row.operator("sub.create_animation_rig", text="Create Animation Rig", icon="OUTLINER_OB_ARMATURE")
        row.operator("sub.remove_animation_rig", text="", icon="X")
        editor = context.scene.sub_component_editor
        layout.operator("sub.custom_components", text="Custom Components" if editor.is_open else "Make Custom Components",
                        icon="TRIA_DOWN" if editor.is_open else "TRIA_RIGHT")
        if editor.is_open:
            from ..rig.components.custom_components import draw_editor
            draw_editor(layout.box(), context)
            layout.operator("sub.custom_components", text="Back to Animation Tools", icon="BACK")
            return
        layout.prop(ssp, "clean_keyframes_after_rig", text="Clean keyframes after creation")

        arm = find_anim_rig_armature(context)
        from ..rig.anim_rig_extras import draw_anim_rig_extras, _draw_ik_fk_switch_rows
        draw_anim_rig_extras(layout, context, arm)

        from ..rig.finger_sliders import has_finger_sliders, finger_sliders_are_enabled
        if arm is not None and has_finger_sliders(arm):
            row = layout.row(align=True)
            row.label(text="Fingers")
            both = bool(arm.data.get("sub_finger_show_both", False))
            sliders = finger_sliders_are_enabled(arm)
            row = layout.row(align=True)
            for label, enabled, show_both in (("Circles", False, False), ("Sliders", True, False), ("Both", True, True)):
                active = both if show_both else (not both and sliders == enabled)
                op = row.operator("sub.toggle_finger_sliders", text=label, depress=active)
                op.set_enabled = True
                op.enable_sliders = enabled
                op.show_both = show_both

        if arm is not None and armature_has_animation_rig(arm):
            layout.operator("sub.bake_and_remove_rig", text="Bake and Remove Rig", icon="ACTION")

        layout.operator("sub.rotate_animation", icon="DRIVER_ROTATIONAL_DIFFERENCE")
        layout.separator()

        # Add IK Tools collapsible section (similar to Idle Pose Library)
        box = layout.box()

        # Collapsible header with toggle
        header_row = box.row()
        header_row.prop(ssp, "ik_tools_expanded",
                       icon="TRIA_DOWN" if ssp.ik_tools_expanded else "TRIA_RIGHT",
                       icon_only=True, emboss=False)
        header_row.label(text="IK Tools")

        # Only show content if expanded
        if ssp.ik_tools_expanded:
            if context.mode != 'EDIT_ARMATURE':
                # IK Setup section (using OG operators)
                col = box.column(align=True)
                col.label(text="Create IK Controls", icon="BONE_DATA")
                col.operator("sub.create_ik_bones", text="Create IK Bones (Arms + Legs)")
                col.operator("sub.create_arm_ik", text="Create Arm IK Bones")
                col.operator("sub.create_foot_ik", text="Create Foot IK Bones")
                from ..rig.ik import custom_ik
                custom_ik.draw(box, context, find_anim_rig_armature(context))
                col.separator()

                # Same IK/FK switches + Match as Animation Rig
                arm_ik = find_anim_rig_armature(context)
                if arm_ik is not None and armature_has_ik(arm_ik):
                    box_ik = box.box()
                    _draw_ik_fk_switch_rows(box_ik, arm_ik)
                    col = box.column(align=True)
                    col.separator()

                # Animation Tools section
                from ..rig.ik import ik_floor_contact
                ik_floor_contact.draw(box, context, arm_ik)
                from ..rig.ik import ik_pin
                ik_pin.draw(box, context, arm_ik)

                col.label(text="Bake IK", icon="ACTION")
                col.operator("sub.apply_ik_animation", text="Bake & Remove IK/FK")
                col.separator()

                # Legacy influence toggle
                col.label(text="Advanced Controls")
                if hasattr(bpy.types, 'SUB_OP_advanced_ik_fk_control'):
                    col.operator("sub.advanced_ik_fk_control", text="Advanced IK/FK Control")
                col.operator("sub.toggle_ik_influence", text="Toggle IK Influence")

                # Bulk IK sub-section
                bulk_box = box.box()
                bulk_header = bulk_box.row()
                bulk_header.prop(ssp, "bulk_ik_expanded",
                                 icon="TRIA_DOWN" if ssp.bulk_ik_expanded else "TRIA_RIGHT",
                                 icon_only=True, emboss=False)
                bulk_header.label(text="Bulk IK")

                if ssp.bulk_ik_expanded:
                    arm_obj = context.object
                    if arm_obj and arm_obj.type == 'ARMATURE':
                        bulk_col = bulk_box.column(align=True)
                        bulk_col.label(text="Left Leg:")
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_leg_l", arm_obj.data, "bones", text="Leg")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_leg_l"
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_knee_l", arm_obj.data, "bones", text="Knee")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_knee_l"
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_foot_l", arm_obj.data, "bones", text="Foot")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_foot_l"

                        bulk_col.separator()
                        bulk_col.label(text="Right Leg:")
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_leg_r", arm_obj.data, "bones", text="Leg")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_leg_r"
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_knee_r", arm_obj.data, "bones", text="Knee")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_knee_r"
                        row = bulk_col.row(align=True)
                        row.prop_search(ssp, "bulk_ik_foot_r", arm_obj.data, "bones", text="Foot")
                        op = row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER')
                        op.target_property = "bulk_ik_foot_r"

                        bulk_col.separator()
                        bulk_col.operator("sub.bulk_ik_match_all", text="Run Bulk IK on All Animations", icon='RENDER_ANIMATION')
                        bulk_col.operator("sub.bulk_ik_bake_all", text="Bulk Bake & Remove IK on All Animations", icon='EXPORT')
                    else:
                        bulk_box.label(text="Select an armature to configure Bulk IK", icon='INFO')


        # Add idle pose library (moved to top)
        box = layout.box()

        # Collapsible header with toggle
        header_row = box.row()
        header_row.prop(ssp, "idle_pose_library_expanded",
                       icon="TRIA_DOWN" if ssp.idle_pose_library_expanded else "TRIA_RIGHT",
                       icon_only=True, emboss=False)
        header_row.label(text="Idle Pose Library")

        # Only show content if expanded
        if ssp.idle_pose_library_expanded:
            from ..anim.tools.idle_pose_library import SUB_MT_idle_pose_folders, effective_idle_pose_folder
            idle_folder = effective_idle_pose_folder(ssp)
            if idle_folder or len(ssp.animation_import_folders) > 0:
                folder_row = box.row()
                folder_row.menu(
                    SUB_MT_idle_pose_folders.bl_idname,
                    text=f"Folder: {idle_folder}" if idle_folder else "Folder: (Select)",
                )
            else:
                box.label(text='No active animation folder', icon='FILE_FOLDER')
            # Checkboxes
            row = box.row(align=True)
            row.prop(ssp, "idle_pose_include_trans", text="Include Trans Bone")

            row = box.row(align=True)
            row.prop(ssp, "idle_pose_mirrored", text="Mirrored")
            row.prop(ssp, "idle_pose_180_rotate", text="180 Rotate")

            # Store custom pose button (moved above dropdown)
            row = box.row(align=True)
            row.operator("sub.store_idle_pose", text="Store Custom Pose")

            # Dropdown for pose selection using template_list
            row = box.row()
            row.template_list("UI_UL_list", "idle_pose_list", ssp, "idle_pose_list", ssp, "idle_pose_list_index")

            # Apply button for selected pose
            row = box.row(align=True)
            if ssp.idle_pose_list and ssp.idle_pose_list_index < len(ssp.idle_pose_list):
                row.operator("sub.apply_idle_pose_from_list", text="Apply Selected Pose")
            else:
                row.enabled = False
                row.operator("sub.apply_idle_pose_from_list", text="Apply Selected Pose (None Selected)")

        layout.separator()

        # User Poses section (below Idle Pose Library)
        box = layout.box()

        header_row = box.row()
        header_row.prop(ssp, "user_poses_expanded",
                        icon="TRIA_DOWN" if ssp.user_poses_expanded else "TRIA_RIGHT",
                        icon_only=True, emboss=False)
        header_row.label(text="User Poses")

        if ssp.user_poses_expanded:
            # Controls above list
            controls = box.row(align=True)
            controls.operator("sub.user_pose_add", text="Save Pose", icon='ADD')
            controls.operator("sub.user_pose_remove", text="Remove Pose", icon='REMOVE')

            # List
            row = box.row()
            row.template_list("UI_UL_list", "user_pose_list", ssp, "user_pose_list", ssp, "user_pose_list_index")

            # Options and Apply below list
            box.prop(ssp, "user_pose_apply_only_selected", text="Apply to only selected bones")

            apply_row = box.row(align=True)
            if ssp.user_pose_list and ssp.user_pose_list_index < len(ssp.user_pose_list):
                apply_row.operator("sub.user_pose_apply_selected", text="Apply to Current Frame")
            else:
                apply_row.enabled = False
                apply_row.operator("sub.user_pose_apply_selected", text="Apply to Current Frame (None Selected)")

        # Mirror Animation section
        layout.separator()
        box = layout.box()

        # Collapsible header with toggle
        ssp = context.scene.sub_scene_properties
        header_row = box.row()
        header_row.prop(ssp, "mirror_animation_expanded",
                       icon="TRIA_DOWN" if ssp.mirror_animation_expanded else "TRIA_RIGHT",
                       icon_only=True, emboss=False)
        header_row.label(text="Mirror Animation")

        # Only show content if expanded
        if ssp.mirror_animation_expanded:
            col = box.column(align=True)

            # Add some spacing
            col.separator()

            # Mirror space option
            col.prop(ssp, "mirror_space", text="Space")
            col.prop(ssp, "mirror_include_fingers", text="Include Fingers")

            col.separator()
            col.operator("sub.find_custom_mirror_bones", text="Find Custom Bones")
            if ssp.mirror_custom_bones:
                included = sum(1 for item in ssp.mirror_custom_bones if item.include)
                col.label(text=f"Custom bones: {included}/{len(ssp.mirror_custom_bones)} set to mirror")
                col.template_list(
                    "SUB_UL_mirror_custom_bones",
                    "",
                    ssp,
                    "mirror_custom_bones",
                    ssp,
                    "mirror_custom_bones_index",
                    rows=6,
                )
                row = col.row(align=True)
                op_all = row.operator("sub.mirror_custom_bones_set_all", text="Check All")
                op_all.include = True
                op_none = row.operator("sub.mirror_custom_bones_set_all", text="Uncheck All")
                op_none.include = False
            else:
                col.label(text="Scan the armature to list extra bones")

            # Add spacing between dropdown and button
            col.separator()

            # Mirror Animation button
            col.operator("sub.mirror_action", text="Mirror Animation")
            col.operator("sub.mirror_all_actions", text="Mirror All Loaded Animations", icon='RENDER_ANIMATION')

            # Add bottom spacing
            col.separator()
        else:
            # Show simple button when collapsed
            row = box.row(align=True)
            row.operator("sub.mirror_action", text="Mirror Animation")

        # Animation Layers (only when that addon is enabled and the integration is on)
        from ..anim.layers import anim_layers_compat
        if anim_layers_compat.integration_enabled():
            from ..anim.layers import data_layers
            layout.separator()
            data_layers.draw_layers_section(layout, context, context.object)

        # Misc Anim Stuff
        layout.separator()
        misc_box = layout.box()
        misc_header = misc_box.row()
        misc_header.prop(
            ssp,
            "misc_anim_stuff_expanded",
            icon="TRIA_DOWN" if ssp.misc_anim_stuff_expanded else "TRIA_RIGHT",
            icon_only=True,
            emboss=False,
        )
        misc_header.label(text="Animation Utilities")
        if ssp.misc_anim_stuff_expanded:
            col = misc_box.column(align=True)
            col.operator("sub.transfer_hip_animation", text="Transfer Hip Animation to Trans")
            col.operator("sub.reset_bone_locations", text="Reset Bone Locations")
            col.operator("sub.ground_character", text="Ground Character")

            row = col.row(align=True)
            if context.mode == 'POSE' and context.selected_pose_bones:
                row.operator("sub.invert_rotation_values", text="Invert Positive and Negative")
            else:
                row.enabled = False
                if context.mode != 'POSE':
                    row.operator(
                        "sub.invert_rotation_values",
                        text="Invert Positive and Negative (Pose Mode Only)",
                    )
                else:
                    row.operator(
                        "sub.invert_rotation_values",
                        text="Invert Positive and Negative (Select Bones)",
                    )

            col.operator("sub.remove_swing_bone_animation", text="Remove Animation from Swing Bones")
            col.operator("sub.gif_or_photo", text="GIF or Photo", icon="RENDER_ANIMATION")

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

class SUB_PT_model_tools(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Model Tools'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        modes = ['POSE', 'OBJECT', 'EDIT_ARMATURE', 'EDIT_MESH']
        return context.mode in modes

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        ssp = context.scene.sub_scene_properties

        row = layout.row(align=True)
        row.operator("sub.limit_weights", text="Limit Weights to 4")

        row = layout.row()
        row.enabled = bool(context.mode == 'EDIT_ARMATURE' and context.selected_bones)
        row.operator("sub.mirror_bone", text="Mirror Selected Bones")

        row = layout.row(align=True)
        if context.mode == 'OBJECT':
            row.operator("sub.mirror_vertex_groups", text="Mirror Vertex Groups")
        else:
            row.enabled = False
            row.operator("sub.mirror_vertex_groups", text="Mirror Vertex Groups (Object Mode Only)")

        row = layout.row(align=True)
        if context.mode == 'OBJECT':
            row.operator("sub.mirror_mesh_as_separate_object", text="Mirror Mesh as Separate Object")
        else:
            row.enabled = False
            row.operator("sub.mirror_mesh_as_separate_object", text="Mirror Mesh as Separate Object (Object Mode Only)")

        row = layout.row(align=True)
        selected_objects = context.selected_objects or []
        if context.mode not in {'POSE', 'EDIT_ARMATURE'} and (
            (context.active_object and context.active_object.type == 'MESH')
            or any(obj.type == 'MESH' for obj in selected_objects)
        ):
            row.operator("sub.unstack_uv_islands", text="Unstack UV Islands")
        else:
            row.enabled = False
            row.operator("sub.unstack_uv_islands", text="Unstack UV Islands (Select a Mesh)")

        row = layout.row(align=True)
        if context.mode == 'OBJECT':
            row.label(text="Shape Keys Prefix:")
            row.prop(ssp, "shape_keys_prefix", text="")
        else:
            row.enabled = False
            row.label(text="Shape Keys Prefix (Object Mode Only)")

        row = layout.row(align=True)
        if context.mode == 'OBJECT':
            row.operator("sub.convert_shape_keys_to_meshes", text="Convert Shape Keys to Meshes")
        else:
            row.enabled = False
            row.operator("sub.convert_shape_keys_to_meshes", text="Convert Shape Keys to Meshes (Object Mode Only)")

        row = layout.row(align=True)
        if context.mode in {'EDIT_ARMATURE', 'POSE'}:
            row.operator("sub.remove_selected_bones")
        else:
            row.enabled = False
            row.operator("sub.remove_selected_bones", text="Remove Bones (Edit or Pose Mode)")

        row = layout.row(align=True)
        selected_bones = context.selected_bones if context.mode == 'EDIT_ARMATURE' else None
        selected_pose_bones = context.selected_pose_bones if context.mode == 'POSE' else None
        if (context.mode == 'EDIT_ARMATURE' and selected_bones) or (
            context.mode == 'POSE' and selected_pose_bones
        ):
            row.operator("sub.connect_bone_chain", text="Connect Bone Chain")
        else:
            row.enabled = False
            row.operator("sub.connect_bone_chain", text="Connect Bone Chain (Select Bones)")

        row = layout.row(align=True)
        selected_objects = context.selected_objects or []
        active = context.active_object
        has_armature = bool(
            (active and active.type == 'ARMATURE')
            or any(obj.type == 'ARMATURE' for obj in selected_objects)
            or (active and active.type == 'MESH' and active.find_armature())
        )
        if has_armature:
            row.operator("sub.delete_unweighted_bones", text="Delete Unweighted Bones")
        else:
            row.enabled = False
            row.operator("sub.delete_unweighted_bones", text="Delete Unweighted Bones (Select Armature)")

        row = layout.row(align=True)
        row.operator("sub.set_armature_rolls")
        sel_col = row.row(align=True)
        sel_col.enabled = context.mode in {'EDIT_ARMATURE', 'POSE'}
        sel_col.prop(ssp, "armature_roll_selected_only")
        if active and active.type == 'ARMATURE':
            unmatched = pending_bones(active.data)
            if unmatched:
                box = layout.box()
                box.label(text=f"Roll not set automatically ({len(unmatched)}):", icon="INFO")
                max_preview = 8
                for name in unmatched[:max_preview]:
                    box.label(text=name)
                if len(unmatched) > max_preview:
                    box.label(text=f"... and {len(unmatched) - max_preview} more")
                actions = box.row(align=True)
                actions.operator("sub.set_unmatched_rolls")
                actions.operator("sub.clear_unmatched_rolls", text="", icon="X")

        col = layout.column(align=True)
        col.separator()
        col.label(text="Roll Value Copier", icon="BONE_DATA")
        col.prop(ssp, "roll_copy_source")
        col.prop(ssp, "roll_copy_target")
        col.prop(ssp, "roll_copy_selected_only")
        button_row = layout.row()
        source = ssp.roll_copy_source
        target = ssp.roll_copy_target
        button_row.enabled = (
            source is not None
            and target is not None
            and source != target
            and source.type == "ARMATURE"
            and target.type == "ARMATURE"
        )
        button_row.operator("sub.copy_bone_rolls", icon="DUPLICATE")
        help_box = layout.box()
        help_box.label(text="Matches bone names exactly (case-sensitive).", icon="INFO")
        help_box.label(text="Only roll values are changed.")

        header, body = layout.panel('sub_model_exo_skel', default_closed=True)
        header.label(text='Magic Exo Skel Maker', icon='ARMATURE_DATA')
        if body is not None:
            if context.mode in {'OBJECT', 'EDIT_ARMATURE', 'POSE'}:
                from ..model.exo.magic_exo_skel import draw_exo_skel
                draw_exo_skel(body, context)
            else:
                body.label(text='Switch to Object, Pose, or Armature Edit Mode.', icon='INFO')

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

class SUB_PT_misc_utilities(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Misc.'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        modes = ['POSE', 'OBJECT', 'EDIT_ARMATURE']  # Allow panel in all these modes
        return context.mode in modes

    def draw_header(self, context):
        from ..rig.ik.ik_rig_upgrade import pending_rigs
        if pending_rigs(context.scene):
            self.layout.label(icon='ERROR')

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False

        from ..rig.ik.ik_rig_upgrade import draw_update_box
        if draw_update_box(layout, context):
            layout.separator()
        layout.operator("sub.append_param_labels", text="Append New Hashes", icon="FILE_TICK")
        ssp = context.scene.sub_scene_properties

        layout.separator()
        from ..viewport.smash_viewport import draw_smash_viewport_ui
        viewport_box = layout.box()
        header = viewport_box.row()
        header.prop(ssp, "smash_viewport_expanded", icon="TRIA_DOWN" if ssp.smash_viewport_expanded else "TRIA_RIGHT", icon_only=True, emboss=False)
        header.label(text="Smash Viewport", icon="SHADING_RENDERED")
        if ssp.smash_viewport_expanded:
            draw_smash_viewport_ui(viewport_box, context)
            from . import performance_probe
            performance_probe.draw(viewport_box)
        layout.separator()
        eye_box = layout.box()
        header = eye_box.row()
        header.prop(ssp, "eye_look_expanded", icon="TRIA_DOWN" if ssp.eye_look_expanded else "TRIA_RIGHT", icon_only=True, emboss=False)
        header.label(text="Eye Look", icon="HIDE_OFF")
        if ssp.eye_look_expanded:
            eye_box.operator("sub.setup_eye_cv31", icon="DRIVER")
            eye_box.operator("sub.eye_material_custom_vector_31_modal", icon="MOUSE_MOVE")

            arma = context.object if (context.object and context.object.type == 'ARMATURE') else None
            if arma is not None:
                sap = arma.data.sub_anim_properties
                ready = any(
                    (t := sap.mat_tracks.get(n)) is not None
                    and t.properties.get('CustomVector31') is not None
                    for n in ('EyeL', 'EyeR')
                )
                if not ready:
                    warn = eye_box.box()
                    warn.alert = True
                    warn.label(text="No EyeL/EyeR CustomVector31 yet -", icon="ERROR")
                    warn.label(text="aiming will do nothing. Run Set Up first.")

            eye_box.separator()
            eye_box.label(text="Look Control Rig", icon="BONE_DATA")
            eye_box.operator("sub.add_eye_look_control", icon="BONE_DATA")
            eye_box.operator("sub.match_eye_look_from_material", icon="KEYINGSET")
            eye_box.operator("sub.bake_eye_look", icon="KEYFRAME")
            eye_box.prop(ssp, "eye_look_live_preview")
            eye_box.prop(ssp, "eye_look_mode")
            rowlc = eye_box.row(align=True)
            if ssp.eye_look_mode == 'LOOK_AT':
                rowlc.prop(ssp, "eye_look_gain", text="Gain X")
                rowlc.prop(ssp, "eye_look_gain_y", text="Gain Y")
            else:
                rowlc.prop(ssp, "eye_look_sensitivity", text="Sens X")
                rowlc.prop(ssp, "eye_look_sensitivity_y", text="Sens Y")
            eye_box.prop(ssp, "eye_look_clamp")
            rowinv = eye_box.row(align=True)
            rowinv.prop(ssp, "eye_look_invert_x", toggle=True)
            rowinv.prop(ssp, "eye_look_invert_y", toggle=True)
            eye_box.prop(ssp, "eye_look_pupil_from_scale")
            if ssp.eye_look_pupil_from_scale:
                eye_box.prop(ssp, "eye_look_scale_about_pupil")
                if ssp.eye_look_scale_about_pupil:
                    eye_box.prop(ssp, "eye_pupil_centre_auto")
                    if not ssp.eye_pupil_centre_auto:
                        eye_box.prop(ssp, "eye_pupil_centre", text="Centre UV")
                    eye_box.operator("sub.measure_pupil_centre", icon="EYEDROPPER")
                pupil_box = eye_box.box()
                pupil_box.label(text="Scale the control bone (S) to resize", icon="INFO")
                pupil_box.label(text="the pupil. Smaller bone = smaller pupil.")
            hint = eye_box.box()
            hint.label(text="Move BL_EyeLook for both eyes, or", icon="INFO")
            hint.label(text="BL_EyeLookL/R to offset each eye.")
            hint.label(text="Bake Eyes so the look exports")
            hint.label(text="and the control bones are removed.")
            hint.label(text="Live preview alone won't export -")
            hint.label(text="export reads keyframes, not drivers.")
            hint.label(text="Turn on Live Preview for Solid Texture")
            hint.label(text="and Material look, including imported")
            hint.label(text="EyeL/EyeR material anims. Turn it off when done.")

        layout.separator()
        box = layout.box()
        box.label(text="Armature Materials", icon="MATERIAL")
        armature = find_material_armature(context)
        if armature is None:
            row = box.row()
            row.enabled = False
            row.operator("sub.convert_armature_smash_materials", text="Convert All to Principled BSDF", icon="MATERIAL")
            box.label(text="Select an armature.")
        elif armature_has_converted_smash_materials(armature):
            box.operator(
                "sub.revert_armature_smash_materials",
                text="Revert to Smash Material",
                icon="LOOP_BACK",
            )
        else:
            row = box.row()
            row.enabled = armature_has_unconverted_smash_materials(armature)
            row.operator(
                "sub.convert_armature_smash_materials",
                text="Convert All to Principled BSDF",
                icon="MATERIAL",
            )

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_OP_mirror_vertex_groups(bpy.types.Operator):
    bl_idname = "sub.mirror_vertex_groups"
    bl_label = "Mirror Vertex Groups"
    bl_description = "Swap left and right vertex group names, including custom groups such as SwordL"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj and obj.type == 'MESH' and context.mode == 'OBJECT'

    def execute(self, context):
        from ..model.tools.mirror_bone import mirrored_vertex_group_map

        obj = context.active_object
        vgs = obj.vertex_groups
        armature = obj.find_armature()
        bone_names = armature.data.bones.keys() if armature is not None else ()
        rename_map = mirrored_vertex_group_map((vg.name for vg in vgs), bone_names)
        groups = [(vgs[old], new) for old, new in rename_map.items()]
        for index, (group, _) in enumerate(groups):
            group.name = f"__sub_mirror_weight_{index}__"
        for group, name in groups:
            group.name = name

        self.report({'INFO'}, f"Renamed {len(rename_map)} vertex groups.")
        return {'FINISHED'}


def _mirror_mesh_geometry_x(mesh):
    from mathutils import Matrix

    matrix = Matrix.Diagonal((-1.0, 1.0, 1.0, 1.0))
    try:
        mesh.transform(matrix, shape_keys=True)
    except TypeError:
        mesh.transform(matrix)
        if mesh.shape_keys:
            for key_block in mesh.shape_keys.key_blocks:
                for point in key_block.data:
                    point.co.x *= -1
    mesh.flip_normals()
    mesh.update()


def _flipped_mesh_name(name):
    vis_suffix = "_VIS_O_OBJShape"
    vis_index = name.find(vis_suffix)
    if vis_index != -1:
        return f"{name[:vis_index]}FLIP{name[vis_index:]}"
    return f"{name}FLIP"


class SUB_OP_mirror_mesh_as_separate_object(bpy.types.Operator):
    bl_idname = "sub.mirror_mesh_as_separate_object"
    bl_label = "Mirror Mesh as Separate Object"
    bl_description = "Duplicate the selected mesh as a new object that contains only the mirrored geometry"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        sources = [obj for obj in context.selected_objects if obj.type == 'MESH']
        if not sources:
            self.report({'ERROR'}, "Select a mesh object.")
            return {'CANCELLED'}

        created = []

        for obj in sources:
            new_mesh = obj.data.copy()
            new_obj = obj.copy()
            new_obj.data = new_mesh

            collections = list(obj.users_collection)
            if collections:
                for col in collections:
                    col.objects.link(new_obj)
            else:
                context.collection.objects.link(new_obj)

            flipped_name = _flipped_mesh_name(obj.name)
            new_obj.name = flipped_name
            new_obj.data.name = flipped_name

            _mirror_mesh_geometry_x(new_mesh)
            created.append(new_obj)

        for selected in list(context.selected_objects):
            selected.select_set(False)
        for new_obj in created:
            new_obj.select_set(True)
        context.view_layer.objects.active = created[-1]

        self.report({'INFO'}, f"Created {len(created)} mirrored mesh object(s).")
        return {'FINISHED'}


class SUB_OP_convert_shape_keys_to_meshes(bpy.types.Operator):
    bl_idname = "sub.convert_shape_keys_to_meshes"
    bl_label = "Convert Shape Keys to Meshes"
    bl_description = "Convert all shape keys to separate meshes with the specified prefix and VIS_O_OBJShape suffix"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj and obj.type == 'MESH' and context.mode == 'OBJECT' and obj.data.shape_keys

    def execute(self, context):
        obj = context.active_object
        ssp = context.scene.sub_scene_properties
        prefix = ssp.shape_keys_prefix

        if not prefix:
            self.report({'ERROR'}, "Please enter a prefix for the shape keys.")
            return {'CANCELLED'}

        if not obj.data.shape_keys or not obj.data.shape_keys.key_blocks:
            self.report({'ERROR'}, "No shape keys found on this mesh.")
            return {'CANCELLED'}

        # Create new meshes for each shape key
        created_meshes = 0
        for shape_key in obj.data.shape_keys.key_blocks:
            # Skip Basis
            if shape_key.name == "Basis":
                continue

            # Create a copy of the mesh
            new_mesh_obj = obj.copy()
            new_mesh_obj.data = obj.data.copy()

            # Create the new name: Prefix_ShapeKeyName_VIS_O_OBJShape
            new_name = f"{prefix}_{shape_key.name}_VIS_O_OBJShape"
            new_mesh_obj.name = new_name
            new_mesh_obj.data.name = new_name

            # Set the shape key as active and "show only shape key"
            new_mesh_obj.show_only_shape_key = True
            new_mesh_obj.active_shape_key_index = new_mesh_obj.data.shape_keys.key_blocks.find(shape_key.name)

            # Add a combined key from the mix
            new_mesh_obj.shape_key_add(name="_temp_combined_key", from_mix=True)

            # Remove all shape keys
            for sk in list(new_mesh_obj.data.shape_keys.key_blocks):
                new_mesh_obj.shape_key_remove(sk)

            # Add to the scene
            context.collection.objects.link(new_mesh_obj)
            created_meshes += 1

        self.report({'INFO'}, f"Created {created_meshes} meshes from shape keys.")
        return {'FINISHED'}


class SUB_OT_add_param_labels_path(Operator):
    bl_idname = "sub.add_param_labels_path"
    bl_label = "Add ParamLabels File"
    bl_description = "Choose an additional ParamLabels CSV file to receive generated hashes"

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.csv", options={"HIDDEN"})

    def invoke(self, context, _event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        from ..core.addon_preferences import get_addon_preferences

        if not self.filepath:
            return {"CANCELLED"}
        prefs = get_addon_preferences(context)
        if prefs is None:
            self.report({"ERROR"}, "Could not access add-on preferences")
            return {"CANCELLED"}
        item = prefs.param_labels_paths.add()
        item.path = self.filepath
        item.name = os.path.basename(self.filepath)
        prefs.param_labels_paths_index = len(prefs.param_labels_paths) - 1
        return {"FINISHED"}


class SUB_OT_remove_param_labels_path(Operator):
    bl_description = 'Remove the selected labels file from the plugin configuration; keep the file on disk'
    bl_idname = "sub.remove_param_labels_path"
    bl_label = "Remove ParamLabels File"

    def execute(self, context):
        from ..core.addon_preferences import get_addon_preferences

        prefs = get_addon_preferences(context)
        if prefs is None or not prefs.param_labels_paths:
            return {"CANCELLED"}
        index = min(prefs.param_labels_paths_index, len(prefs.param_labels_paths) - 1)
        prefs.param_labels_paths.remove(index)
        prefs.param_labels_paths_index = max(0, index - 1)
        return {"FINISHED"}


class SUB_OT_append_param_labels(Operator):
    bl_idname = "sub.append_param_labels"
    bl_label = "Append New Hashes"
    bl_description = (
        "Append lowercase bone, bone collision, and child mesh hashes to ParamLabels.csv "
        "and any additional files configured in the add-on preferences"
    )

    _thread = None
    _timer = None
    _result = None
    _bone_count = 0
    _mesh_label_count = 0

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "ARMATURE"

    def execute(self, context):
        from ..core.addon_preferences import get_addon_preferences
        from ..core.param_labels import batch_add_hash_labels, ensure_param_labels

        armature = context.active_object
        labels = []
        for bone in armature.data.bones:
            name = bone.name.lower()
            labels.extend((name, name + "col"))

        mesh_labels = []
        for child in armature.children_recursive:
            if child.type != "MESH":
                continue
            name = child.name.lower()
            mesh_labels.append(name)
            suffix = "_vis_o_objshape"
            if name.endswith(suffix):
                mesh_labels.append(name[:-len(suffix)])
        labels.extend(mesh_labels)

        prefs = get_addon_preferences(context)
        extra_paths = tuple(item.path for item in prefs.param_labels_paths if item.path) if prefs else ()
        # Creation/download and all bpy access must happen on Blender's main thread.
        ensure_param_labels()
        self._bone_count = len(armature.data.bones)
        self._mesh_label_count = len(mesh_labels)
        self._result = None

        def worker():
            self._result = batch_add_hash_labels(labels, extra_paths)

        self._thread = threading.Thread(target=worker, name="SUB ParamLabels", daemon=True)
        self._thread.start()
        self._timer = context.window_manager.event_timer_add(0.05, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type != "TIMER" or self._result is None:
            return {"RUNNING_MODAL"}
        context.window_manager.event_timer_remove(self._timer)
        self._timer = None
        added, skipped, file_count, error = self._result
        if error:
            self.report({"ERROR"}, f"Could not append ParamLabels hashes: {error}")
            return {"CANCELLED"}
        source_count = self._bone_count * 2 + self._mesh_label_count
        self.report(
            {"INFO"},
            f"Processed {source_count} labels across {file_count} file(s): "
            f"{added} added, {skipped} already present.",
        )
        return {"FINISHED"}

    def cancel(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


def register():
    bpy.utils.register_class(SUB_PT_animation_tools)
    bpy.utils.register_class(SUB_PT_model_tools)
    bpy.utils.register_class(SUB_PT_misc_utilities)
    bpy.utils.register_class(SUB_OP_mirror_vertex_groups)
    bpy.utils.register_class(SUB_OP_mirror_mesh_as_separate_object)
    bpy.utils.register_class(SUB_OP_convert_shape_keys_to_meshes)
    bpy.utils.register_class(SUB_OT_add_param_labels_path)
    bpy.utils.register_class(SUB_OT_remove_param_labels_path)
    bpy.utils.register_class(SUB_OT_append_param_labels)


def unregister():
    bpy.utils.unregister_class(SUB_OT_append_param_labels)
    bpy.utils.unregister_class(SUB_OT_remove_param_labels_path)
    bpy.utils.unregister_class(SUB_OT_add_param_labels_path)
    bpy.utils.unregister_class(SUB_OP_convert_shape_keys_to_meshes)
    bpy.utils.unregister_class(SUB_OP_mirror_mesh_as_separate_object)
    bpy.utils.unregister_class(SUB_OP_mirror_vertex_groups)
    bpy.utils.unregister_class(SUB_PT_misc_utilities)
    bpy.utils.unregister_class(SUB_PT_model_tools)
    bpy.utils.unregister_class(SUB_PT_animation_tools)


