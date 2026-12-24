import os
import threading

from ..model.tools.armature_rolls import pending_bones

import bpy

from bpy.types import Panel, Operator
from bpy.props import StringProperty

from ..rig.create_animation_rig import armature_has_animation_rig, armature_has_ik, find_target_armature as find_anim_rig_armature

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..anim.anim_data import SUB_PG_sub_anim_data

def _section(layout, idname, text, icon='NONE', default_closed=True):
    """Flat native collapsible sub-section; returns its body, or None when closed."""
    header, body = layout.panel(idname, default_closed=default_closed)
    header.label(text=text, icon=icon)
    return body


def _bone_picker_row(layout, ssp, arm_obj, prop, text):
    row = layout.row(align=True)
    row.prop_search(ssp, prop, arm_obj.data, "bones", text=text)
    row.operator("sub.bulk_ik_pick_bone", text="", icon='EYEDROPPER').target_property = prop


class SUB_PT_rig_tools(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Animation Rig & IK'

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_scene_properties', None) is not None

    def draw(self, context):
        self.layout.use_property_decorate = False
        ssp: SUB_PG_sub_anim_data = context.scene.sub_scene_properties

        layout = self.layout
        layout.use_property_split = False

        editor = context.scene.sub_component_editor
        if editor.is_open:
            # The component editor takes over the whole panel while it is open.
            layout.operator("sub.custom_components", text="Custom Components", icon="TRIA_DOWN")
            from ..rig.components.custom_components import draw_editor
            draw_editor(layout.box(), context)
            layout.operator("sub.custom_components", text="Back to Animation Rig & IK", icon="BACK")
            return

        row = layout.row(align=True)
        row.scale_y = 1.15
        row.prop(ssp, "rig_panel_mode", expand=True)
        layout.separator(factor=0.5)

        arm = find_anim_rig_armature(context)
        if ssp.rig_panel_mode == 'IK':
            self._draw_ik_tools(layout, context, ssp, arm)
        else:
            self._draw_anim_rig(layout, context, ssp, arm)

    @staticmethod
    def _draw_anim_rig(layout, context, ssp, arm):
        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator("sub.create_animation_rig", text="Create Animation Rig", icon="OUTLINER_OB_ARMATURE")
        row.operator("sub.remove_animation_rig", text="", icon="X")
        layout.prop(ssp, "clean_keyframes_after_rig", text="Clean keyframes after creation")
        layout.operator("sub.custom_components", text="Make Custom Components", icon="PREFERENCES")

        from ..rig.anim_rig_extras import draw_anim_rig_extras
        draw_anim_rig_extras(layout, context, arm)

        from ..rig.finger_sliders import has_finger_sliders, finger_sliders_are_enabled
        if arm is not None and has_finger_sliders(arm):
            layout.label(text="Fingers", icon="HAND")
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
            layout.separator()
            layout.operator("sub.bake_and_remove_rig", text="Bake & Remove Rig", icon="ACTION")

    @staticmethod
    def _draw_ik_tools(layout, context, ssp, arm):
        if context.mode not in {'OBJECT', 'POSE'}:
            layout.label(text="Switch to Object or Pose Mode for IK tools.", icon="INFO")
            return

        layout.label(text="Create IK Controls", icon="CON_KINEMATIC")
        col = layout.column(align=True)
        big = col.row(align=True)
        big.scale_y = 1.3
        big.operator("sub.create_ik_bones", text="Arms + Legs", icon="CON_KINEMATIC")
        row = col.row(align=True)
        row.operator("sub.create_arm_ik", text="Arms Only")
        row.operator("sub.create_foot_ik", text="Legs Only")

        if arm is not None and armature_has_ik(arm):
            from ..rig.anim_rig_extras import _draw_ik_fk_switch_rows
            layout.separator(factor=0.5)
            _draw_ik_fk_switch_rows(layout.column(), arm)

        layout.separator(factor=0.5)
        layout.label(text="Bake & Influence", icon="ACTION")
        row = layout.row(align=True)
        row.operator("sub.apply_ik_animation", text="Bake & Remove IK")
        row.operator("sub.toggle_ik_influence", text="Toggle Influence")
        if hasattr(bpy.types, 'SUB_OP_advanced_ik_fk_control'):
            layout.operator("sub.advanced_ik_fk_control", text="Advanced IK/FK Control")

        layout.separator(factor=0.5)
        body = _section(layout, "sub_rig_custom_ik", "Custom IK Bones", icon="BONE_DATA")
        if body is not None:
            from ..rig.ik import custom_ik
            custom_ik.draw(body, context, arm, flat=True)

        if arm is not None and hasattr(arm, 'sub_floor_contact'):
            body = _section(layout, "sub_rig_floor_contact", "Live Floor Contact", icon="CON_FLOOR")
            if body is not None:
                from ..rig.ik import ik_floor_contact
                ik_floor_contact.draw(body, context, arm, flat=True)

        if arm is not None and arm.type == 'ARMATURE':
            body = _section(layout, "sub_rig_pin", "Pin in Place", icon="PINNED")
            if body is not None:
                from ..rig.ik import ik_pin
                ik_pin.draw(body, context, arm, flat=True)

        body = _section(layout, "sub_rig_bulk_ik", "Bulk IK (All Animations)", icon="RENDER_ANIMATION")
        if body is not None:
            arm_obj = context.object
            if arm_obj and arm_obj.type == 'ARMATURE':
                col = body.column(align=True)
                for side, suffix in (("Left Leg", "l"), ("Right Leg", "r")):
                    col.label(text=side)
                    _bone_picker_row(col, ssp, arm_obj, f"bulk_ik_leg_{suffix}", "Leg")
                    _bone_picker_row(col, ssp, arm_obj, f"bulk_ik_knee_{suffix}", "Knee")
                    _bone_picker_row(col, ssp, arm_obj, f"bulk_ik_foot_{suffix}", "Foot")
                    col.separator()
                col = body.column(align=True)
                col.operator("sub.bulk_ik_match_all", text="Run Bulk IK on All Animations", icon='RENDER_ANIMATION')
                col.operator("sub.bulk_ik_bake_all", text="Bulk Bake & Remove IK on All", icon='EXPORT')
            else:
                body.label(text="Select an armature to configure Bulk IK", icon='INFO')

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_PT_animation_tools(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Poses, Mirror & Utilities'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_scene_properties', None) is not None

    def draw(self, context):
        self.layout.use_property_decorate = False
        ssp: SUB_PG_sub_anim_data = context.scene.sub_scene_properties

        layout = self.layout
        layout.use_property_split = False

        # Quick actions
        row = layout.row(align=True)
        row.scale_y = 1.2
        row.operator("sub.mirror_action", text="Mirror Anim", icon="MOD_MIRROR")
        row.operator("sub.rotate_animation", text="Rotate Anim", icon="DRIVER_ROTATIONAL_DIFFERENCE")

        layout.separator(factor=0.5)
        layout.label(text="Poses", icon="POSE_HLT")
        layout.row(align=True).prop(ssp, "pose_panel_mode", expand=True)
        if ssp.pose_panel_mode == 'USER':
            self._draw_user_poses(layout.column(), ssp)
        else:
            self._draw_idle_library(layout.column(), ssp)

        layout.separator(factor=0.5)
        body = _section(layout, "sub_anim_mirror_options", "Mirror Options", icon="MOD_MIRROR")
        if body is not None:
            self._draw_mirror_options(body, ssp)

        # Animation Layers (only when that addon is enabled and the integration is on)
        from ..anim.layers import anim_layers_compat
        if anim_layers_compat.integration_enabled():
            from ..anim.layers import data_layers
            header, body = layout.panel("sub_anim_layers", default_closed=True)
            title = (
                anim_layers_compat.layers_summary(context.object)
                if body is None
                else "Animation Layers"
            )
            header.label(text=title, icon="NLA")
            if body is not None:
                data_layers.draw_layers_section(
                    body,
                    context,
                    context.object,
                    show_tools=True,
                    expanded_prop="anim_layers_panel_expanded",
                    flat=True,
                )
            elif data_layers.out_of_sync_reasons(context.object):
                row = layout.row(align=True)
                row.alert = True
                row.label(text="Data layers out of sync", icon="ERROR")
                row.operator(data_layers.SUB_OP_sync_data_layers.bl_idname, text="Sync", icon="FILE_REFRESH")

        body = _section(layout, "sub_anim_utilities", "Animation Utilities", icon="TOOL_SETTINGS")
        if body is not None:
            self._draw_utilities(body, context)

        body = _section(layout, "sub_anim_objects", "Animation Objects", icon="OBJECT_DATA")
        if body is not None:
            self._draw_anim_objects(body, context, ssp)

    @staticmethod
    def _draw_idle_library(layout, ssp):
        from ..anim.tools.idle_pose_library import SUB_MT_idle_pose_folders, effective_idle_pose_folder
        idle_folder = effective_idle_pose_folder(ssp)
        if idle_folder or len(ssp.animation_import_folders) > 0:
            layout.menu(
                SUB_MT_idle_pose_folders.bl_idname,
                text=f"Folder: {idle_folder}" if idle_folder else "Folder: (Select)",
                icon="FILE_FOLDER",
            )
        else:
            layout.label(text='No active animation folder', icon='FILE_FOLDER')
        row = layout.row(align=True)
        row.prop(ssp, "idle_pose_include_trans", text="Trans Bone", toggle=True)
        row.prop(ssp, "idle_pose_mirrored", text="Mirrored", toggle=True)
        row.prop(ssp, "idle_pose_180_rotate", text="180°", toggle=True)
        layout.template_list("UI_UL_list", "idle_pose_list", ssp, "idle_pose_list", ssp, "idle_pose_list_index", rows=3)
        row = layout.row(align=True)
        row.operator("sub.store_idle_pose", text="Store Custom", icon="ADD")
        apply = row.row(align=True)
        apply.enabled = bool(ssp.idle_pose_list) and ssp.idle_pose_list_index < len(ssp.idle_pose_list)
        apply.operator("sub.apply_idle_pose_from_list", text="Apply Selected Pose", icon="CHECKMARK")

    @staticmethod
    def _draw_user_poses(layout, ssp):
        row = layout.row()
        row.template_list("UI_UL_list", "user_pose_list", ssp, "user_pose_list", ssp, "user_pose_list_index", rows=3)
        side = row.column(align=True)
        side.operator("sub.user_pose_add", text="", icon='ADD')
        side.operator("sub.user_pose_remove", text="", icon='REMOVE')
        layout.prop(ssp, "user_pose_apply_only_selected", text="Apply to only selected bones")
        apply = layout.row(align=True)
        apply.enabled = bool(ssp.user_pose_list) and ssp.user_pose_list_index < len(ssp.user_pose_list)
        apply.operator("sub.user_pose_apply_selected", text="Apply to Current Frame", icon="CHECKMARK")

    @staticmethod
    def _draw_mirror_options(layout, ssp):
        col = layout.column(align=True)
        col.prop(ssp, "mirror_space", text="Space")
        col.prop(ssp, "mirror_smash_y_anim_flip", text="Smash Y Anim Flip")
        col.prop(ssp, "mirror_include_fingers", text="Include Fingers")

        layout.operator("sub.find_custom_mirror_bones", text="Find Custom Bones", icon="VIEWZOOM")
        if ssp.mirror_custom_bones:
            included = sum(1 for item in ssp.mirror_custom_bones if item.include)
            layout.label(text=f"Custom bones: {included}/{len(ssp.mirror_custom_bones)} set to mirror")
            layout.template_list(
                "SUB_UL_mirror_custom_bones",
                "",
                ssp,
                "mirror_custom_bones",
                ssp,
                "mirror_custom_bones_index",
                rows=6,
            )
            row = layout.row(align=True)
            row.operator("sub.mirror_custom_bones_set_all", text="Check All").include = True
            row.operator("sub.mirror_custom_bones_set_all", text="Uncheck All").include = False
        else:
            layout.label(text="Scan the armature to list extra bones")
        layout.operator("sub.mirror_all_actions", text="Mirror All Loaded Animations", icon='RENDER_ANIMATION')

    @staticmethod
    def _draw_utilities(layout, context):
        col = layout.column(align=True)
        col.operator("sub.transfer_hip_animation", text="Transfer Hip Animation to Trans")
        col.operator("sub.reset_bone_locations", text="Reset Bone Locations")
        col.operator("sub.ground_character", text="Ground Character")

        row = col.row(align=True)
        if context.mode == 'POSE' and context.selected_pose_bones:
            row.operator("sub.invert_rotation_values", text="Invert Positive and Negative")
        else:
            row.enabled = False
            hint = "Pose Mode Only" if context.mode != 'POSE' else "Select Bones"
            row.operator("sub.invert_rotation_values", text=f"Invert Positive and Negative ({hint})")

        col.operator("sub.remove_swing_bone_animation", text="Remove Animation from Swing Bones")
        col.operator("sub.clear_center_bones", text='Remove Keyframes from "C" Bones')
        col.operator("sub.gif_or_photo", text="GIF or Photo", icon="RENDER_ANIMATION")

    @staticmethod
    def _draw_anim_objects(layout, context, ssp):
        from ..core.addon_preferences import get_addon_preferences
        from ..anim import anim_preview_objects

        layout.prop(ssp, "auto_load_anim_objects", text="Load related object to animation")
        prefs = get_addon_preferences(context)
        if prefs is not None:
            layout.prop(prefs, "game_dump_folder", text="Game Dump")
        row = layout.row(align=True)
        row.prop(ssp, "anim_preview_load_items", toggle=True)
        row.prop(ssp, "anim_preview_load_throws", toggle=True)
        if ssp.anim_preview_load_items:
            layout.prop(ssp, "anim_preview_swing_item", text="Swing")
            layout.prop(ssp, "anim_preview_shoot_item", text="Shoot")
        if ssp.anim_preview_load_throws:
            layout.prop(ssp, "anim_preview_victim_fighter", text="Victim")
            anim_row = layout.row(align=True)
            override_raw = getattr(ssp, "anim_preview_victim_anim", "") or ""
            override_label = os.path.basename(override_raw) if override_raw else "Auto (Match Animation)"
            anim_row.operator("sub.pick_victim_anim", text=f"Victim Anim: {override_label}", icon="ANIM")
            if override_raw:
                anim_row.operator("sub.clear_victim_anim", text="", icon="X")
            layout.operator(
                "sub.load_victim_on_current_anim",
                text="Load Victim on Current Animation",
                icon="ARMATURE_DATA",
            )
            active_obj = getattr(context, "active_object", None)
            if active_obj is not None and active_obj.type == "ARMATURE" and not anim_preview_objects.is_preview_object(active_obj):
                from ..anim import throw_preview
                throw_preview.draw(layout, active_obj)
        btn_row = layout.row(align=True)
        btn_row.operator("sub.refresh_anim_preview_objects", text="Refresh", icon="FILE_REFRESH")
        btn_row.operator("sub.clear_anim_preview_objects", text="Clear", icon="TRASH")
        note = anim_preview_objects.get_status_note()
        if not note and ssp.auto_load_anim_objects and (
            prefs is None or not anim_preview_objects.resolve_dump_roots(prefs.game_dump_folder)
        ):
            note = "Select your Smash Ultimate Game Dump folder."
        if note:
            layout.label(text=note, icon="INFO")

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)

_stale_model_tools_override = None


def clear_model_tools_tab_override():
    global _stale_model_tools_override
    _stale_model_tools_override = None


def model_tools_tab(context):
    """Model Tools tab: follows the active object's type unless the user picked a
    tab while this same object was active."""
    global _stale_model_tools_override
    ssp = context.scene.sub_scene_properties
    active = context.active_object
    scene_name = getattr(getattr(context, "scene", None), "name", "")
    if active is not None and active.type in {'MESH', 'ARMATURE'}:
        if active.name != ssp.model_tools_tab_object:
            if ssp.model_tools_tab_object:
                _stale_model_tools_override = (scene_name, ssp.model_tools_tab_object)
            return active.type
        if _stale_model_tools_override == (scene_name, active.name):
            return active.type
    return ssp.model_tools_mode


class SUB_OT_model_tools_tab(Operator):
    bl_idname = "sub.model_tools_tab"
    bl_label = "Model Tools Tab"
    bl_description = "Show the Model Tools for meshes or for armatures"
    bl_options = {'INTERNAL'}

    tab: bpy.props.EnumProperty(items=(('MESH', 'Mesh', ''), ('ARMATURE', 'Armature', '')))

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        ssp.model_tools_mode = self.tab
        active = context.active_object
        ssp.model_tools_tab_object = active.name if active is not None else ""
        clear_model_tools_tab_override()
        return {'FINISHED'}


class SUB_PT_model_tools(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Model Tools'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_scene_properties', None) is not None

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        ssp = context.scene.sub_scene_properties

        tab = model_tools_tab(context)
        row = layout.row(align=True)
        row.scale_y = 1.15
        for value, text, icon in (('MESH', 'Mesh', 'MESH_DATA'), ('ARMATURE', 'Armature', 'ARMATURE_DATA')):
            row.operator(SUB_OT_model_tools_tab.bl_idname, text=text, icon=icon, depress=tab == value).tab = value

        if tab == 'ARMATURE':
            SUB_PT_model_tools._draw_armature_tools(layout, context, ssp)
        else:
            SUB_PT_model_tools._draw_mesh_tools(layout, context, ssp)

    @staticmethod
    def _group(layout, title, ready, ready_text, need_text):
        """Group heading that says once what its tools need."""
        layout.separator(factor=0.5)
        row = layout.row()
        row.label(text=title)
        status = row.row()
        status.alignment = 'RIGHT'
        status.active = ready
        status.label(text=ready_text if ready else need_text, icon='CHECKMARK' if ready else 'INFO')
        return layout.column(align=True)

    @staticmethod
    def _draw_mesh_tools(layout, context, ssp):
        selected = context.selected_objects or []
        active = context.active_object
        has_mesh = any(obj.type == 'MESH' for obj in selected) or bool(active and active.type == 'MESH')
        object_mode = context.mode == 'OBJECT'
        can_unstack = has_mesh and context.mode not in {'POSE', 'EDIT_ARMATURE'}
        need = "Object Mode" if has_mesh else "Select a mesh"

        col = SUB_PT_model_tools._group(layout, "Weights & Groups", has_mesh, "Mesh selected", "Select a mesh")
        col.operator("sub.limit_weights", text="Limit Weights to 4")
        sub = col.row(align=True)
        sub.enabled = object_mode
        sub.operator(
            "sub.mirror_vertex_groups",
            text="Mirror Vertex Groups" if object_mode else "Mirror Vertex Groups (Object Mode)",
        )

        geo_ready = has_mesh and (object_mode or can_unstack)
        col = SUB_PT_model_tools._group(layout, "Geometry", geo_ready, "Ready", need)
        sub = col.row(align=True)
        sub.enabled = object_mode
        sub.operator(
            "sub.mirror_mesh_as_separate_object",
            text="Mirror as Separate Object" if object_mode else "Mirror as Separate Object (Object Mode)",
        )
        sub = col.row(align=True)
        sub.enabled = can_unstack
        sub.operator("sub.unstack_uv_islands", text="Unstack UV Islands")

        edit_mesh_mode = context.mode == 'EDIT_MESH'
        edit_mesh = context.edit_object if edit_mesh_mode else active
        has_shape_keys = bool(
            edit_mesh
            and edit_mesh.type == 'MESH'
            and edit_mesh.data
            and edit_mesh.data.shape_keys
            and len(edit_mesh.data.shape_keys.key_blocks) >= 2
        )
        shape_keys_ready = has_mesh and (object_mode or (edit_mesh_mode and has_shape_keys))
        sk_need = (
            "Select a mesh"
            if not has_mesh
            else ("Add shape keys" if edit_mesh_mode and not has_shape_keys else "Object or Edit Mode")
        )
        col = SUB_PT_model_tools._group(layout, "Shape Keys", shape_keys_ready, "Ready", sk_need)
        sub = col.column(align=True)
        sub.enabled = object_mode
        split = sub.split(factor=0.3, align=True)
        split.alignment = 'RIGHT'
        split.label(text="Prefix")
        split.prop(ssp, "shape_keys_prefix", text="")
        sub.separator(factor=0.5)
        sub.operator(
            "sub.convert_shape_keys_to_meshes",
            text="Convert Shape Keys to Meshes" if object_mode else "Convert Shape Keys to Meshes (Object Mode)",
        )
        col.separator(factor=0.5)
        sub = col.row(align=True)
        sub.enabled = edit_mesh_mode and has_shape_keys
        sub.operator(
            "sub.bulk_blend_from_shape",
            text="Bulk Blend from Shape" if edit_mesh_mode else "Bulk Blend from Shape (Edit Mode)",
        )

    @staticmethod
    def _draw_armature_tools(layout, context, ssp):
        selected = context.selected_objects or []
        active = context.active_object
        has_armature = bool(
            (active and active.type == 'ARMATURE')
            or any(obj.type == 'ARMATURE' for obj in selected)
            or (active and active.type == 'MESH' and active.find_armature())
        )
        bone_mode = context.mode in {'EDIT_ARMATURE', 'POSE'}
        edit_bones = context.selected_bones if context.mode == 'EDIT_ARMATURE' else None
        pose_bones = context.selected_pose_bones if context.mode == 'POSE' else None
        has_bones = bool(edit_bones or pose_bones)
        need = "Select bones" if bone_mode else ("Edit or Pose Mode" if has_armature else "Select an armature")

        col = SUB_PT_model_tools._group(layout, "Selected Bones", has_bones, "Bones selected", need)
        sub = col.row(align=True)
        sub.enabled = bool(edit_bones)
        sub.operator(
            "sub.mirror_bone",
            text="Mirror Selected Bones" if context.mode == 'EDIT_ARMATURE' else "Mirror Selected Bones (Edit Mode)",
        )
        row = col.row(align=True)
        sub = row.row(align=True)
        sub.enabled = has_bones
        sub.operator("sub.connect_bone_chain", text="Connect Chain")
        sub = row.row(align=True)
        sub.enabled = bone_mode
        sub.operator("sub.remove_selected_bones", text="Remove Bones")

        col = SUB_PT_model_tools._group(layout, "Whole Armature", has_armature, "Armature selected", "Select an armature")
        sub = col.row(align=True)
        sub.enabled = has_armature
        sub.operator("sub.delete_unweighted_bones", text="Delete Unweighted Bones")
        col.operator("sub.set_armature_rolls", text="Set Roll Values")
        sub = layout.row()
        sub.enabled = bone_mode
        sub.prop(ssp, "armature_roll_selected_only", text="Only selected bones")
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

        layout.operator("sub.apply_pose_as_rest_pose")
        layout.separator(factor=0.5)
        body = _section(layout, "sub_model_roll_copier", "Roll Value Copier", icon="BONE_DATA")
        if body is not None:
            col = body.column()
            for prop, text in (("roll_copy_source", "Source"), ("roll_copy_target", "Target")):
                split = col.split(factor=0.3, align=True)
                split.alignment = 'RIGHT'
                split.label(text=text)
                split.prop(ssp, prop, text="")
            col.prop(ssp, "roll_copy_selected_only", text="Selected target bones only")
            source = ssp.roll_copy_source
            target = ssp.roll_copy_target
            row = col.row()
            row.enabled = (
                source is not None
                and target is not None
                and source != target
                and source.type == "ARMATURE"
                and target.type == "ARMATURE"
            )
            row.operator("sub.copy_bone_rolls", text="Copy Matching Roll Values", icon="DUPLICATE")
            col.label(text="Matches bone names exactly.", icon="INFO")
            col.label(text="Only roll values change.", icon="BLANK1")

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

class SUB_PT_eye_look(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Eye Look'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_scene_properties', None) is not None

    _STEPS = (('SETUP', 'Set Up', 'ready'), ('BONES', 'Add Bones', 'bones'),
              ('AIM', 'Aim', 'aimed'), ('BAKE', 'Bake', 'baked'))

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        ssp = context.scene.sub_scene_properties

        from ..rig.facial.eye_rig import eye_look_status
        arma = context.object if (context.object and context.object.type == 'ARMATURE') else None
        status = eye_look_status(arma)

        # Step rail: the workflow order, with a check on every finished step.
        rail = layout.row(align=True)
        rail.scale_y = 1.3
        for number, (step, label, key) in enumerate(self._STEPS, start=1):
            done = status[key]
            rail.prop_enum(ssp, "eye_look_step", step,
                           text=label if done else f"{number}  {label}",
                           icon='CHECKMARK' if done else 'NONE')

        if arma is None:
            layout.label(text="Select an armature.", icon='INFO')
            return

        col = layout.column()
        step = ssp.eye_look_step
        if step == 'SETUP':
            self._draw_setup(col, status)
        elif step == 'BONES':
            self._draw_bones(col, status)
        elif step == 'AIM':
            self._draw_aim(col, ssp, status)
        else:
            self._draw_bake(col, status)

        if status['baked'] and not status['bones']:
            layout.separator(factor=0.5)
            layout.label(text="Eye look is baked and will export.", icon='CHECKMARK')
        elif status['bones']:
            layout.separator(factor=0.5)
            row = layout.row()
            row.alert = True
            row.label(text="Not baked yet. Bake before exporting.", icon='ERROR')

    @staticmethod
    def _hint(layout, *lines, alert=False):
        col = layout.column(align=True)
        col.alert = alert
        for index, line in enumerate(lines):
            col.label(text=line, icon=('ERROR' if alert else 'INFO') if index == 0 else 'BLANK1')

    @staticmethod
    def _state(layout, title, icon, done, done_text, todo_text):
        row = layout.row()
        row.label(text=title, icon=icon)
        sub = row.row()
        sub.alignment = 'RIGHT'
        sub.label(text=done_text if done else todo_text, icon='CHECKMARK' if done else 'NONE')

    def _draw_setup(self, layout, status):
        self._state(layout, "Eye material", 'DRIVER', status['ready'], "Ready", "Not set up")
        self._hint(layout, "Adds CustomVector31 to EyeL and EyeR", "so the eyes have something to aim.")
        row = layout.row()
        row.scale_y = 1.4
        row.operator("sub.setup_eye_cv31", text="Set Up Again" if status['ready'] else "Set Up Eye Look",
                     icon='DRIVER')
        row = layout.row()
        row.enabled = status['ready']
        row.operator("sub.eye_material_custom_vector_31_modal", text="Aim Eyes with Mouse", icon='MOUSE_MOVE')

    def _draw_bones(self, layout, status):
        self._state(layout, "Control bones", 'BONE_DATA', status['bones'], "Added", "None yet")
        if not status['ready']:
            self._hint(layout, "Set up the eye material first,", "or aiming will do nothing.", alert=True)
        row = layout.row()
        row.scale_y = 1.4
        row.enabled = status['ready']
        row.operator("sub.add_eye_look_control", text="Add Control Bones", icon='BONE_DATA')
        layout.operator("sub.match_eye_look_from_material", text="Match Bones to Material", icon='KEYINGSET')
        self._hint(layout, "Move BL_EyeLook to aim both eyes,", "or BL_EyeLookL / R to offset one.")

    def _draw_aim(self, layout, ssp, status):
        if not status['bones']:
            self._hint(layout, "Add the control bones first.", alert=True)
        layout.prop(ssp, "eye_look_live_preview", text="Live Preview in Viewport")
        layout.row(align=True).prop(ssp, "eye_look_mode", expand=True)
        row = layout.row(align=True)
        if ssp.eye_look_mode == 'LOOK_AT':
            row.prop(ssp, "eye_look_gain", text="Gain X")
            row.prop(ssp, "eye_look_gain_y", text="Gain Y")
        else:
            row.prop(ssp, "eye_look_sensitivity", text="Sens X")
            row.prop(ssp, "eye_look_sensitivity_y", text="Sens Y")
        layout.prop(ssp, "eye_look_clamp")
        row = layout.row(align=True)
        row.prop(ssp, "eye_look_invert_x", toggle=True)
        row.prop(ssp, "eye_look_invert_y", toggle=True)

        body = _section(layout, "sub_eye_look_pupil", "Pupil Size", icon='HIDE_OFF')
        if body is not None:
            body.prop(ssp, "eye_look_pupil_from_scale", text="Size From Bone Scale")
            if ssp.eye_look_pupil_from_scale:
                sub = body.column()
                sub.separator(factor=0.25)
                sub.prop(ssp, "eye_look_scale_about_pupil")
                if ssp.eye_look_scale_about_pupil:
                    sub.prop(ssp, "eye_pupil_centre_auto")
                    if not ssp.eye_pupil_centre_auto:
                        sub.prop(ssp, "eye_pupil_centre", text="Centre UV")
                    sub.operator("sub.measure_pupil_centre", icon="EYEDROPPER")
                self._hint(sub, "Scale the control bone (S):", "a smaller bone makes a smaller pupil.")

        layout.separator(factor=0.5)
        layout.prop_enum(ssp, "eye_look_step", 'BAKE', text="Done Aiming", icon='FORWARD')

    def _draw_bake(self, layout, status):
        self._state(layout, "Bake for export", 'KEYFRAME', status['baked'], "Baked", "Not baked")
        self._hint(layout, "Export reads keyframes, not drivers.",
                   "Baking keys CustomVector31 and", "removes the control bones.")
        row = layout.row()
        row.scale_y = 1.4
        row.enabled = status['bones']
        row.operator("sub.bake_eye_look", text="Bake Again" if status['baked'] else "Bake Eye Look", icon='KEYFRAME')
        if not status['bones']:
            self._hint(layout, "Add control bones to bake a new look.")

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_PT_misc_utilities(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Smash Viewport & Utilities'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return getattr(getattr(context, 'scene', None), 'sub_scene_properties', None) is not None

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
    bpy.utils.register_class(SUB_PT_rig_tools)
    bpy.utils.register_class(SUB_PT_animation_tools)
    bpy.utils.register_class(SUB_PT_eye_look)
    bpy.utils.register_class(SUB_OT_model_tools_tab)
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
    bpy.utils.unregister_class(SUB_OT_model_tools_tab)
    bpy.utils.unregister_class(SUB_PT_eye_look)
    bpy.utils.unregister_class(SUB_PT_animation_tools)
    bpy.utils.unregister_class(SUB_PT_rig_tools)


