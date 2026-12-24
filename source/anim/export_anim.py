import bpy
import mathutils
import math
import re
import numpy as np
import time
import cProfile
import pstats
import os
import stat
import tempfile

from mathutils import Euler, Matrix, Quaternion
from bpy.types import Menu, Operator, Panel, Context, UIList
from bpy.props import IntProperty, StringProperty, BoolProperty, CollectionProperty, PointerProperty, BoolVectorProperty

from pathlib import Path

from ...dependencies import ssbh_data_py
from ..core.progress import BatchOperator, SHOW_PROGRESS, finish_steps
from .import_anim import get_hierarchy_order
from .fcurve_compat import get_all_action_fcurves, get_fcurves, get_fcurves_for_assigned_slot
from .raw_anim import (
    ensure_fighter_raw_anim_directory,
    ensure_rawanim_filename,
    ensure_rawanim_filepath,
    export_raw_animation,
    get_anim_folder_path,
    get_suggested_raw_anim_directory,
    normalize_anim_stem,
    resolve_raw_anim_export_path,
    strip_rawanim_suffix,
)
from .visibility_tracks import merge_exported_visibility_values

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .anim_data import SUB_PG_vis_track_entry, SUB_PG_sub_anim_data, SUB_PG_mat_track, SUB_PG_mat_track_property
    CustomVector = list[int]
    CustomFloat = float
    CustomBool = bool
    PatternIndex = int
    TextureTransform = ssbh_data_py.anim_data.UvTransform
    pose_bone: bpy.types.PoseBone # Workaround for typechecking, remove if obsolete
    fcurve: bpy.types.FCurve # Workaround for typechecking, remove if obsolete
    from ..core.blender_property_extensions import SubSceneProperties

# Bone override list items used to filter which bones receive transform flags
class SUB_PG_bone_override_item(bpy.types.PropertyGroup):
    name: StringProperty(name="Bone Name", description='Bone included in the transform override filter')

class SUB_UL_bone_override_list(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            layout.label(text=item.name)
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            layout.label(text=item.name)

_victim_preset_snapshot: dict | None = None


def _is_preview_victim(obj) -> bool:
    """Return True if ``obj`` is a victim armature loaded via Animation Objects in Misc."""
    return bool(
        obj is not None
        and obj.type == 'ARMATURE'
        and obj.get('sub_anim_preview_managed')
        and obj.get('sub_anim_preview_role') == 'victim'
    )


def apply_override_preset_thrown(ssp, arma: bpy.types.Object) -> tuple[list[str], list[str]]:
    """Apply the Thrown export preset to ``ssp`` for ``arma`` and return ``(kept, removed)``."""
    ssp.anim_override_use_exclude_list = False
    ssp.anim_override_bone_list.clear()
    kept = []
    removed = []
    for bone in arma.data.bones:
        if bone.name.lower() not in THROWN_KEEP_BONES:
            removed.append(bone.name)
        else:
            kept.append(bone.name)
    for name in sorted(kept):
        item = ssp.anim_override_bone_list.add()
        item.name = name
    ssp.anim_override_bone_list_index = 0
    ssp.anim_override_armature_name = arma.name
    ssp.anim_export_keep_list_only = True
    ssp.anim_preset_force_override_translation = False
    return kept, removed


def _snapshot_override_settings(ssp) -> dict:
    return {
        'use_exclude_list': bool(ssp.anim_override_use_exclude_list),
        'keep_list_only': bool(ssp.anim_export_keep_list_only),
        'armature_name': str(getattr(ssp, 'anim_override_armature_name', '')),
        'bone_names': [item.name for item in ssp.anim_override_bone_list],
        'bone_list_index': int(getattr(ssp, 'anim_override_bone_list_index', 0)),
        'force_override_translation': bool(getattr(ssp, 'anim_preset_force_override_translation', False)),
    }


def _restore_override_settings(ssp, snapshot: dict | None) -> None:
    if snapshot is None or ssp is None:
        return
    ssp.anim_override_use_exclude_list = snapshot['use_exclude_list']
    ssp.anim_export_keep_list_only = snapshot['keep_list_only']
    ssp.anim_override_armature_name = snapshot['armature_name']
    ssp.anim_override_bone_list.clear()
    for name in snapshot['bone_names']:
        item = ssp.anim_override_bone_list.add()
        item.name = name
    if len(ssp.anim_override_bone_list) > 0:
        ssp.anim_override_bone_list_index = min(
            max(0, snapshot['bone_list_index']),
            len(ssp.anim_override_bone_list) - 1,
        )
    else:
        ssp.anim_override_bone_list_index = 0
    ssp.anim_preset_force_override_translation = snapshot['force_override_translation']


def _apply_victim_thrown_preset(context: bpy.types.Context) -> bool:
    """Auto-enable the Thrown preset when exporting a preview victim from Animation Objects."""
    global _victim_preset_snapshot
    obj = getattr(context, 'active_object', None)
    if not _is_preview_victim(obj):
        return False
    ssp = context.scene.sub_scene_properties
    if _victim_preset_snapshot is None:
        _victim_preset_snapshot = _snapshot_override_settings(ssp)
    apply_override_preset_thrown(ssp, obj)
    return True


def _restore_victim_thrown_preset(context: bpy.types.Context) -> bool:
    """Restore scene export settings saved before auto-applying the victim Thrown preset."""
    global _victim_preset_snapshot
    if _victim_preset_snapshot is None:
        return False
    snapshot = _victim_preset_snapshot
    _victim_preset_snapshot = None
    scene = getattr(context, 'scene', None)
    ssp = getattr(scene, 'sub_scene_properties', None) if scene is not None else None
    _restore_override_settings(ssp, snapshot)
    return True


def ensure_override_bone_list_populated(context: bpy.types.Context):
    ssp = context.scene.sub_scene_properties
    obj = context.active_object
    if not obj or obj.type != 'ARMATURE':
        return
    # Populate if empty or if switching to a different armature than last time
    if (len(ssp.anim_override_bone_list) == 0 and not ssp.anim_export_keep_list_only) or getattr(ssp, 'anim_override_armature_name', '') != obj.name:
        # Perform changes outside of draw; this function is called from invoke
        ssp.anim_override_bone_list.clear()
        for bone in obj.data.bones:
            if ssp.anim_export_keep_list_only and bone.name.lower() not in THROWN_KEEP_BONES:
                continue
            item = ssp.anim_override_bone_list.add()
            item.name = bone.name
        ssp.anim_override_armature_name = obj.name

class SUB_OP_add_selected_bones_to_override(Operator):
    bl_idname = 'sub.add_selected_bones_to_override'
    bl_label = 'Add Selected Bones'
    bl_description = 'Add currently selected pose bones to the override bone list'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        arma = context.active_object if context.active_object and context.active_object.type == 'ARMATURE' else None
        if arma is None:
            self.report({'WARNING'}, 'Select an Armature first.')
            return {'CANCELLED'}
        selected_names = set()
        # Prefer explicit context collections for reliability
        if context.mode == 'POSE' and getattr(context, 'selected_pose_bones', None):
            selected_names = {b.name for b in context.selected_pose_bones}
        elif context.mode == 'EDIT_ARMATURE' and getattr(context, 'selected_bones', None):
            selected_names = {b.name for b in context.selected_bones}
        else:
            # Fallback: scan pose bones for selected flag
            selected_names = {b.name for b in arma.pose.bones if getattr(b.bone, 'select', False)}
        if not selected_names:
            self.report({'WARNING'}, 'No bones selected. Enter Pose Mode and select bones to add.')
            return {'CANCELLED'}
        existing = {i.name for i in ssp.anim_override_bone_list}
        for name in sorted(selected_names):
            if name not in existing:
                item = ssp.anim_override_bone_list.add()
                item.name = name
        return {'FINISHED'}

class SUB_OP_remove_active_bone_from_override(Operator):
    bl_idname = 'sub.remove_active_bone_from_override'
    bl_label = 'Remove Selected Entry'
    bl_description = 'Remove the active entry from the override bone list'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        idx = ssp.anim_override_bone_list_index
        if 0 <= idx < len(ssp.anim_override_bone_list):
            ssp.anim_override_bone_list.remove(idx)
            ssp.anim_override_bone_list_index = min(idx, len(ssp.anim_override_bone_list) - 1)
        return {'FINISHED'}

class SUB_OP_clear_bone_override_list(Operator):
    bl_idname = 'sub.clear_bone_override_list'
    bl_label = 'Clear List'
    bl_description = 'Clear the override bone list'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        ssp.anim_override_bone_list.clear()
        return {'FINISHED'}

class SUB_OP_populate_override_from_armature(Operator):
    bl_idname = 'sub.populate_override_from_armature'
    bl_label = 'Populate From Armature'
    bl_description = 'Fill the override list with all bones from the active armature'
    bl_options = {'REGISTER', 'UNDO'}
    clear_existing: BoolProperty(name='Clear Existing', default=True,
        description='Replace the current override list instead of adding to it')

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        arma = context.active_object if context.active_object and context.active_object.type == 'ARMATURE' else None
        if arma is None:
            self.report({'WARNING'}, 'Select an Armature first.')
            return {'CANCELLED'}
        if self.clear_existing:
            ssp.anim_override_bone_list.clear()
        existing = {i.name for i in ssp.anim_override_bone_list}
        for bone in arma.data.bones:
            if bone.name not in existing:
                item = ssp.anim_override_bone_list.add()
                item.name = bone.name
        ssp.anim_override_armature_name = arma.name
        return {'FINISHED'}

# Exact common-body names: helpers, fingers, and character extras stay out.
THROWN_KEEP_BONES = frozenset({'hip', 'waist', 'bust', 'neck', 'head'} | {
    part + side
    for part in ('clavicle', 'shoulder', 'arm', 'elbow', 'wrist', 'hand', 'leg', 'knee', 'foot', 'toe')
    for side in ('l', 'r')
})


class SUB_OP_apply_override_preset_thrown(Operator):
    bl_idname = 'sub.apply_override_preset_thrown'
    bl_label = 'Apply Preset: Thrown'
    bl_description = 'Export only keep-list rotation and scale; remove every location channel and all other bone tracks'
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        arma = context.active_object if context.active_object and context.active_object.type == 'ARMATURE' else None
        if arma is None:
            # Try to restore the previous armature used for the list
            prev_name = getattr(ssp, 'anim_override_armature_name', '')
            arma = bpy.data.objects.get(prev_name) if prev_name else None
        if arma is None:
            self.report({'WARNING'}, 'Select an Armature first.')
            return {'CANCELLED'}

        kept, removed = apply_override_preset_thrown(ssp, arma)
        self.report({'INFO'}, f"Applied 'Thrown' preset: removed {len(removed)}; kept {len(kept)} in Include List")
        return {'FINISHED'}

# Action item for the batch export list
class SUB_PG_anim_action_item(bpy.types.PropertyGroup):
    name: StringProperty(name="Name", description='Animation filename used for this batch export entry')
    action: PointerProperty(type=bpy.types.Action, description='Blender action to sample for this animation')
    export: BoolProperty(name="Export", default=False, description='Include this animation in the next batch export')

# UI List for displaying available actions
class SUB_UL_action_export_list(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        from .selection import visible_list_indices
        visible = ','.join(map(str, visible_list_indices(self, data.action_export_list)))
        layout.operator_context = 'INVOKE_DEFAULT'
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            layout.prop(item, "export", text="")
            op = layout.operator(
                SUB_OP_toggle_action_export_selection.bl_idname,
                text=item.name,
                icon='ACTION',
                depress=item.export,
            )
            op.index = index
            op.visible_indices = visible
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            op = layout.operator(
                SUB_OP_toggle_action_export_selection.bl_idname,
                text=item.name,
                depress=item.export,
            )
            op.index = index
            op.visible_indices = visible


class SUB_OP_toggle_action_export_selection(Operator):
    bl_idname = 'sub.toggle_action_export_selection'
    bl_label = 'Select Animation'
    bl_description = 'Click to select one; Ctrl-click toggles; Shift-click selects a range'
    bl_options = {'INTERNAL'}

    index: IntProperty(options={'HIDDEN'})
    visible_indices: StringProperty(options={'HIDDEN'})
    toggle: BoolProperty(default=False, options={'HIDDEN'})

    def invoke(self, context, event):
        ssp = context.scene.sub_scene_properties
        items = ssp.action_export_list
        if self.index < 0 or self.index >= len(items):
            return {'CANCELLED'}

        from .selection import select_range
        ssp.action_export_selection_anchor = select_range(
            items, 'export', self.index, ssp.action_export_selection_anchor,
            visible_indices=[int(i) for i in self.visible_indices.split(',') if i] or None,
            shift=event.shift, toggle=event.ctrl or event.oskey or (self.toggle and not event.shift),
        )
        ssp.action_export_list_index = self.index
        return {'FINISHED'}

    def execute(self, context):
        from .selection import select_range
        ssp = context.scene.sub_scene_properties
        if not 0 <= self.index < len(ssp.action_export_list):
            return {'CANCELLED'}
        ssp.action_export_selection_anchor = select_range(
            ssp.action_export_list, 'export', self.index, ssp.action_export_selection_anchor, toggle=self.toggle)
        ssp.action_export_list_index = self.index
        return {'FINISHED'}

def effective_anim_export_folder(ssp) -> str:
    """Return the active export folder, defaulting to the active import folder."""
    if ssp is None:
        return ""
    for candidate in (
        getattr(ssp, 'animation_export_folder_path', ''),
        getattr(ssp, 'animation_import_folder_path', ''),
        getattr(ssp, 'last_anim_import_dir', ''),
        getattr(ssp, 'last_anim_export_dir', ''),
    ):
        if candidate:
            return candidate
    return ""


def available_anim_export_folders(ssp) -> list[str]:
    """Return all loaded animation folders available to pick for export."""
    if ssp is None:
        return []
    paths = []
    seen = set()

    def _add(folder):
        if not folder:
            return
        key = os.path.normcase(os.path.normpath(str(folder)))
        if key not in seen:
            seen.add(key)
            paths.append(str(folder))

    for item in getattr(ssp, 'animation_import_folders', ()):
        _add(item.path)
    _add(getattr(ssp, 'animation_import_folder_path', ''))
    _add(getattr(ssp, 'animation_export_folder_path', ''))
    return paths


class SUB_MT_animation_export_folders(Menu):
    bl_idname = 'SUB_MT_animation_export_folders'
    bl_label = 'Animation Export Folders'

    def draw(self, context):
        ssp = context.scene.sub_scene_properties
        active_export = effective_anim_export_folder(ssp)
        active_key = os.path.normcase(os.path.normpath(active_export)) if active_export else ''
        for path in available_anim_export_folders(ssp):
            is_active = bool(active_key) and os.path.normcase(os.path.normpath(path)) == active_key
            op = self.layout.operator(
                SUB_OP_switch_animation_export_folder.bl_idname,
                text=path,
                icon='CHECKMARK' if is_active else 'FILE_FOLDER',
            )
            op.folder = path


class SUB_OP_switch_animation_export_folder(Operator):
    bl_description = 'Switch the default destination folder for Animation Exporter without changing Animation Importer'
    bl_idname = 'sub.switch_animation_export_folder'
    bl_label = 'Switch Animation Export Folder'
    bl_options = {'UNDO'}

    folder: StringProperty(subtype='DIR_PATH')

    def execute(self, context):
        from .import_anim import (
            active_import_armature,
            bind_anim_folder_to_armature,
            remember_animation_folder,
            sync_anim_importer_to_active,
        )
        sync_anim_importer_to_active(context)
        ssp = context.scene.sub_scene_properties
        folder = os.path.normpath(bpy.path.abspath(str(self.folder))) if self.folder else ''
        ssp.animation_export_folder_path = folder
        if folder:
            remember_animation_folder(ssp, folder)
        bind_anim_folder_to_armature(active_import_armature(context), ssp.animation_import_folder_path, ssp)
        return {'FINISHED'}


def _is_object_selected(obj, context) -> bool:
    if obj is None:
        return False
    try:
        return bool(obj.select_get(view_layer=context.view_layer))
    except (RuntimeError, TypeError):
        try:
            return bool(obj.select_get())
        except RuntimeError:
            return False


def draw_export_anim_ui(layout, context: bpy.types.Context):
    layout.use_property_split = False

    if context.mode not in {'OBJECT', 'POSE'}:
        layout.label(text="Switch to Object or Pose Mode to export animations.", icon='INFO')
        return

    obj: bpy.types.Object = context.active_object
    row = layout.row()
    if obj is None or not _is_object_selected(obj, context):
        row.label(text="Click on an Armature or Camera.")
    elif obj.type == 'ARMATURE' or obj.type == 'CAMERA':
        if obj.animation_data is None:
            row.label(text=f'The selected {obj.type.lower()} has no animation data!', icon='ERROR')
        elif _export_action(obj) is None:
            row.label(text=f'The selected {obj.type.lower()} has no action!', icon='ERROR')
        else:
            ssp = context.scene.sub_scene_properties
            row.operator(SUB_OP_anim_export.bl_idname, icon='EXPORT', text='Export Current Animation')

            export_folder = effective_anim_export_folder(ssp)
            if export_folder or len(ssp.animation_import_folders) > 0:
                folder_row = layout.row()
                folder_row.menu(
                    SUB_MT_animation_export_folders.bl_idname,
                    text=f"Folder: {export_folder}" if export_folder else "Folder: (Select)",
                )

            if obj.type == 'ARMATURE':
                layout.prop(ssp, 'anim_include_raw_animation', text='Also Export Raw Animation')

            # Add collapsible batch export section
            box = layout.box()
            header_row = box.row()
            header_row.prop(ssp, "batch_export_actions_expanded",
                           icon="TRIA_DOWN" if ssp.batch_export_actions_expanded else "TRIA_RIGHT",
                           icon_only=True, emboss=False)
            header_row.label(text="Batch Export Actions")

            # Only show content if expanded
            if ssp.batch_export_actions_expanded:
                # Refresh actions button
                row = box.row()
                row.operator(SUB_OP_refresh_actions.bl_idname, icon='FILE_REFRESH', text="Refresh Action List")

                # Action list
                row = box.row()
                row.template_list("SUB_UL_action_export_list", "", ssp, "action_export_list",
                                 ssp, "action_export_list_index", rows=5)

                box.label(text="Drag checkboxes to include or exclude")
                help_row = box.row()
                help_row.scale_y = 0.8
                help_row.label(text="Name: select  Ctrl: toggle  Shift: range", icon='INFO')

                # Select/deselect all actions
                row = box.row(align=True)
                row.operator(SUB_OP_select_all_actions.bl_idname, text="Select All")
                row.operator(SUB_OP_deselect_all_actions.bl_idname, text="Deselect All")
                from .layers import anim_layers_compat as layers
                if layers.anim_layers_enabled(obj):
                    box.prop(ssp, 'anim_batch_apply_layers')

                # Batch export button
                row = box.row()
                row.scale_y = 1.0
                selected_count = sum(1 for item in ssp.action_export_list if item.export)
                row.operator(
                    SUB_OP_batch_export_anim.bl_idname,
                    icon='EXPORT',
                    text=f'Export Selected Animations ({selected_count})',
                )
    else:
        row.label(text=f'The selected {obj.type.lower()} is not an armature or a camera.')


class SUB_OP_refresh_actions(Operator):
    bl_idname = 'sub.refresh_actions'
    bl_label = 'Refresh Actions'
    bl_description = 'Refresh the list of available actions'
    
    @classmethod
    def poll(cls, context):
        return context.active_object and (context.active_object.type == 'ARMATURE' or context.active_object.type == 'CAMERA')
    
    def execute(self, context):
        # Clear current list
        ssp = context.scene.sub_scene_properties
        ssp.action_export_list.clear()
        
        # Add available actions to the list, filtering out those with "SAP" or "_old" in their names
        for action in bpy.data.actions:
            # Skip actions with "SAP" or "_old" in their names
            if "SAP" in action.name or "_old" in action.name:
                continue
                
            item = ssp.action_export_list.add()
            item.name = action.name
            item.action = action
            item.export = False
            
        return {'FINISHED'}

class SUB_OP_select_all_actions(Operator):
    bl_idname = 'sub.select_all_actions'
    bl_label = 'Select All Actions'
    bl_description = 'Select all actions for export'
    
    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        for action in ssp.action_export_list:
            action.export = True
        return {'FINISHED'}

class SUB_OP_deselect_all_actions(Operator):
    bl_idname = 'sub.deselect_all_actions'
    bl_label = 'Deselect All Actions'
    bl_description = 'Deselect all actions for export'
    
    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        for action in ssp.action_export_list:
            action.export = False
        return {'FINISHED'}

class AnimationExport:
    """Single exports run synchronously. Batches share the same restoration guard."""

    def execute(self, context):
        return finish_steps(self.batch_steps(context))

    def batch_steps(self, context):
        obj = context.active_object
        scene = context.scene
        frame = (scene.frame_current, scene.frame_subframe)
        actions = []
        for owner in (obj, obj.data):
            anim = owner.animation_data
            actions.append((owner, anim is not None, anim.action if anim else None,
                            getattr(anim, 'action_slot', None) if anim else None))
        auto_key = scene.tool_settings.use_keyframe_insert_auto
        scene.tool_settings.use_keyframe_insert_auto = False
        try:
            return (yield from self.export_steps(context)) or {'FINISHED'}
        finally:
            # Attempt every restoration even when a datablock was removed or a
            # generator finalizer fails. There is no persistent export job state.
            errors = []
            def restore(callback):
                try:
                    callback()
                except Exception as exc:
                    errors.append(exc)
            for owner, had_animation, action, slot in actions:
                def restore_action():
                    if had_animation:
                        anim = owner.animation_data
                        if anim.action != action:
                            anim.action = action
                        if slot is not None and anim.action_slot != slot:
                            anim.action_slot = slot
                    elif owner.animation_data:
                        owner.animation_data_clear()
                restore(restore_action)
            restore(lambda: scene.frame_set(frame[0], subframe=frame[1]))
            restore(lambda: setattr(scene.tool_settings, 'use_keyframe_insert_auto', auto_key))
            for error in errors:
                self.report({'WARNING'}, f'Could not restore animation state: {error}')


class SUB_OP_batch_export_anim(BatchOperator, AnimationExport, Operator):
    bl_idname = 'sub.batch_export_anim'
    bl_label = 'Batch Export Animations'
    bl_description = 'Export the selected actions as .nuanmb animation files'
    
    filter_glob: StringProperty(
        default='*.nuanmb',
        options={'HIDDEN'}
    )
    
    include_transform_track: BoolProperty(
        name='Include Transform',
        description='Include Transform Track',
        default=True,
    )
    include_material_track: BoolProperty(
        name='Include Material',
        description='Include Material Track',
        default=True,
    )
    include_visibility_track: BoolProperty(
        name='Include Visibility',
        description='Include Visibility Track',
        default=True,
    )
    # Transform flags
    transform_compensate_scale: BoolProperty(
        name='Compensate Scale',
        description='Enable compensate scale on Transform tracks',
        default=False,
    )
    transform_override_translation: BoolProperty(
        name='Override Translation',
        description='Force overriding translation on Transform tracks',
        default=False,
    )
    transform_override_rotation: BoolProperty(
        name='Override Rotation',
        description='Force overriding rotation on Transform tracks',
        default=False,
    )
    transform_override_scale: BoolProperty(
        name='Override Scale',
        description='Force overriding scale on Transform tracks',
        default=False,
    )
    transform_override_compensate_scale: BoolProperty(
        name='Override Compensate Scale',
        description='Force overriding compensate scale on Transform tracks',
        default=False,
    )
    first_blender_frame: IntProperty(
        name='Start Frame',
        description='First Exported Frame',
        default=1,
    )
    use_debug_timer: BoolProperty(
        name='Debug timing stats',
        description='Print advance import timing info to the console',
        default=False,
    )
    use_auto_range: BoolProperty(
        name='Auto-Detect Range',
        description='Automatically detect the frame range for each animation based on its keyframes',
        default=True,
    )
    
    directory: StringProperty(subtype="DIR_PATH", description='Destination folder for exported animations and the starting point for motion-list detection')
    
    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (obj and 
                (obj.type == 'ARMATURE' or obj.type == 'CAMERA') and 
                obj.animation_data and
                any(item.export for item in context.scene.sub_scene_properties.action_export_list))
    
    def invoke(self, context, event):
        ssp = context.scene.sub_scene_properties
        
        # Set initial values
        self.first_blender_frame = context.scene.frame_start
        
        # Set initial directory, preferring the selected export folder then importer folder
        export_dir = effective_anim_export_folder(ssp)
        if export_dir:
            self.directory = export_dir
        
        # Auto-enable the Thrown preset when exporting a preview victim loaded via Animation Objects
        applied_victim_preset = False
        try:
            applied_victim_preset = _apply_victim_thrown_preset(context)
        except Exception:
            applied_victim_preset = False
        if not applied_victim_preset:
            _restore_victim_thrown_preset(context)
            try:
                ensure_override_bone_list_populated(context)
            except Exception:
                pass
            # Apply preset-driven overrides
            if getattr(ssp, 'anim_preset_force_override_translation', False):
                self.transform_override_translation = True

        # Open file browser
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        result = BatchOperator.execute(self, context)
        if 'CANCELLED' in result:
            _restore_victim_thrown_preset(context)
        return result

    def cancel(self, context):
        BatchOperator.cancel(self, context)
        _restore_victim_thrown_preset(context)
    
    def draw(self, context):
        layout = self.layout
        layout.prop(self, "include_transform_track")
        layout.prop(self, "include_material_track")
        layout.prop(self, "include_visibility_track")
        # Bone filter controls
        ssp = context.scene.sub_scene_properties
        # Reflect preset-driven flags immediately in the UI
        if getattr(ssp, 'anim_preset_force_override_translation', False) and not self.transform_override_translation:
            self.transform_override_translation = True
        box = layout.box()
        row = box.row()
        row.label(text="Transform Keep List" if ssp.anim_export_keep_list_only else "Transform Override Bone Filter")
        if hasattr(ssp, "anim_override_use_exclude_list"):
            use_exclude = getattr(ssp, "anim_override_use_exclude_list", True)
            row.prop(ssp, "anim_override_use_exclude_list", text=("Exclude List" if use_exclude else "Include List"))
        else:
            row.label(text="(reload addon to enable toggle)")
        row = box.row()
        if hasattr(ssp, "anim_override_bone_list") and hasattr(ssp, "anim_override_bone_list_index"):
            row.template_list("SUB_UL_bone_override_list", "", ssp, "anim_override_bone_list", ssp, "anim_override_bone_list_index", rows=6)
            col = row.column(align=True)
            col.operator(SUB_OP_add_selected_bones_to_override.bl_idname, text="Add Select")
            col.operator(SUB_OP_populate_override_from_armature.bl_idname, text="Populate")
            col.operator(SUB_OP_remove_active_bone_from_override.bl_idname, text="Remove")
            col.operator(SUB_OP_clear_bone_override_list.bl_idname, text="Clear")
            # Presets
            row = box.row(align=True)
            row.label(text="Presets")
            row.operator(SUB_OP_apply_override_preset_thrown.bl_idname, text="Thrown")
            box.prop(ssp, "anim_export_keep_list_only")
        else:
            row.label(text="(reload addon to enable list)")
        # Transform Flags
        col = layout.column(align=True)
        col.enabled = self.include_transform_track
        col.label(text="Transform Flags")
        col.prop(self, "transform_compensate_scale")
        col.prop(self, "transform_override_translation")
        col.prop(self, "transform_override_rotation")
        col.prop(self, "transform_override_scale")
        col.prop(self, "transform_override_compensate_scale")
        layout.prop(self, "first_blender_frame")
        layout.prop(self, "use_auto_range", text="Auto-Detect Frame Range")
        layout.prop(self, "use_debug_timer")
    
    def find_last_keyframe(self, action):
        last_frame = 1
        fcurves = get_fcurves(action)
        if fcurves:
            for fcurve in fcurves:
                if fcurve.keyframe_points:
                    for point in reversed(fcurve.keyframe_points):
                        if math.isfinite(point.co.x):
                            last_frame = max(last_frame, int(point.co.x))
                            break
        return max(last_frame, 1)  # Ensure we always have at least 1 frame
    
    def export_steps(self, context):
        had_victim_snapshot = _victim_preset_snapshot is not None
        auto_applied_victim = (not had_victim_snapshot) and _apply_victim_thrown_preset(context)
        try:
            return (yield from SUB_OP_batch_export_anim._export_steps_impl(self, context))
        finally:
            if had_victim_snapshot or auto_applied_victim:
                _restore_victim_thrown_preset(context)

    def _export_steps_impl(self, context):
        ssp = context.scene.sub_scene_properties
        obj = context.active_object

        # Collect the actions selected for export before the preflight, so the
        # doctor checks exactly those and never every action in the file.
        selected_actions = [item for item in ssp.action_export_list if item.export]

        # Store current action
        current_action = None
        if obj.animation_data:
            current_action = obj.animation_data.action
        
        # Store current frame
        current_frame = context.scene.frame_current

        total_count = len(selected_actions)
        
        if total_count == 0:
            self.report({'WARNING'}, "No actions selected for export")
            return {'CANCELLED'}
        
        start_time = time.perf_counter()
        
        export_count = 0
        cancelled_at = None
        from ..core.progress import Progress
        from contextlib import nullcontext
        from .layers import anim_layers_compat as layers, data_layers
        from . import data_overlay
        layered = layers.anim_layers_enabled(obj)
        apply_layers = bool(getattr(context.scene.sub_scene_properties, 'anim_batch_apply_layers', False))
        nla = obj.animation_data is not None and layers.unmuted_track_count(obj.animation_data) > 0
        # Layered objects get every NLA/AL field restored after the batch.
        native_overlays = data_overlay.overlay_tracks(obj.data.animation_data)
        guard = layers.snapshot(obj, context) if (layered or nla or native_overlays) else nullcontext()
        modal = getattr(self, '_batch_timer', None) is not None
        with Progress(context, total=total_count, label='Exporting animations', cancellable=True, modal=modal) as progress, guard:
            doctor_state = getattr(context.scene, 'sub_doctor', None)
            if doctor_state is not None and doctor_state.run_before_export:
                progress.update(0, 'Checking actions')
                yield SHOW_PROGRESS
                if progress.cancel_requested:
                    self.report({'WARNING'}, "Batch export cancelled during preflight checks")
                    return {'CANCELLED'}
            actions = [item.action for item in selected_actions]
            if modal:
                from ..doctor.ui import preflight_steps
                ready = yield from preflight_steps(context, self, 'ANIM', actions, progress)
            else:
                from ..doctor import preflight
                ready = preflight(context, self, 'ANIM', actions=actions)
            if not ready:
                return {'CANCELLED'}
            ssp.last_anim_export_dir = self.directory
            self.report({'INFO'}, f"Starting batch export of {total_count} animations...")
            if not apply_layers:
                for track in native_overlays:
                    track.mute = True
                if native_overlays:
                    data_overlay.mute_defaults(obj.data.animation_data)
            for index, item in enumerate(selected_actions):
                if not item.export:
                    continue
                # Esc stops between animations: every file already written stays.
                if not (yield from progress.before_item(index, item.name)):
                    cancelled_at = index
                    break

                action_name = item.name
                # Set the action on the object (the base layer with Animation Layers).
                if layered:
                    layers.set_layer_action(obj, 0, item.action)
                    for track_index, track in enumerate(obj.animation_data.nla_tracks):
                        if track_index > 0 and not apply_layers:
                            track.mute = True
                else:
                    obj.animation_data.action = item.action
                    if nla and not apply_layers:
                        obj.animation_data.use_nla = False

                # --- SAP Data Sync: Set the SAP action to match this animation ---
                expected_sap_action_name = f"{obj.name} {action_name} SAP Data"
                expected_sap_action = bpy.data.actions.get(expected_sap_action_name)
                if layered and data_layers.managed(obj):
                    data_layers.set_layer_data_action(obj, 0, expected_sap_action)
                    if expected_sap_action is None:
                        data_layers.set_base_muted(obj, True)
                elif native_overlays:
                    data_overlay.set_base_action(obj.data.animation_data, expected_sap_action)
                elif expected_sap_action or obj.data.animation_data:
                    # Clear a previous clip's SAP action when this clip has none.
                    # Ensure animation_data exists on the armature data
                    if obj.data.animation_data is None:
                        obj.data.animation_data_create()
                    obj.data.animation_data.action = expected_sap_action
                # --------------------------------------------------------------
            
                # Create export path with sanitized filename
                safe_name = ensure_nuanmb_filename(sanitize_filename(action_name))
                filepath = os.path.join(self.directory, safe_name)
            
                # Determine last keyframe for this action if auto-range is enabled
                if self.use_auto_range:
                    last_blender_frame = self.find_last_keyframe(item.action)
                    self.report({'INFO'}, f"Auto-detected frame range for {action_name}: {self.first_blender_frame}-{last_blender_frame}")
                else:
                    # Use scene frame range if auto-range is disabled
                    last_blender_frame = context.scene.frame_end
            
                try:
                    if obj.type == 'ARMATURE':
                        if ssp.anim_include_raw_animation:
                            raw_path = resolve_raw_anim_export_path(filepath, ssp)
                            export_raw_animation_for_object(context, self, obj, raw_path, self.first_blender_frame, last_blender_frame)
                        yield from export_model_anim_fast_steps(
                            context, self, obj, filepath,
                            self.include_transform_track, self.include_material_track,
                            self.include_visibility_track, self.first_blender_frame,
                            last_blender_frame,
                            self.transform_compensate_scale,
                            self.transform_override_translation,
                            self.transform_override_rotation,
                            self.transform_override_scale,
                            self.transform_override_compensate_scale,
                            [i.name for i in ssp.anim_override_bone_list],
                            ssp.anim_override_use_exclude_list,
                            transform_keep_bone_names=([i.name for i in ssp.anim_override_bone_list]
                                if ssp.anim_export_keep_list_only else None),
                            strip_translation=ssp.anim_export_keep_list_only)
                    else:
                        # Camera export
                        yield from export_camera_anim_steps(context, self, obj, filepath,
                            self.first_blender_frame, last_blender_frame,
                            self.transform_compensate_scale,
                            self.transform_override_translation,
                            self.transform_override_rotation,
                            self.transform_override_scale,
                            self.transform_override_compensate_scale)
                
                    export_count += 1
                
                except Exception as e:
                    self.report({'ERROR'}, f"Failed to export {safe_name}: {str(e)}")
        
            if cancelled_at is None:
                progress.update(total_count)

        # Clear transient preset flags
        ssp.anim_preset_force_override_translation = False

        # Restore original action and frame
        if layered:
            data_layers.sync(obj, force=True)
        elif current_action and not nla and not native_overlays:
            obj.animation_data.action = current_action
        context.scene.frame_set(current_frame)
        
        end_time = time.perf_counter()
        if cancelled_at is not None:
            self.report({'WARNING'}, f"Cancelled at {cancelled_at}/{total_count}: exported {export_count} animations in {end_time - start_time:.2f} seconds")
            return {'CANCELLED'}
        self.report({'INFO'}, f"Successfully exported {export_count}/{total_count} animations in {end_time - start_time:.2f} seconds")
        
        return {'FINISHED'} if export_count == total_count else {'CANCELLED'}

# Add this function to sanitize filenames - place it before the SUB_OP_anim_export class
def sanitize_filename(filename):
    """
    Replace invalid Windows filename characters with underscores.
    Invalid characters include slash, backslash, colon, asterisk, question
    mark, quote, angle brackets, and pipe.
    """
    # Characters not allowed in Windows filenames
    invalid_chars = ['\\', '/', ':', '*', '?', '"', '<', '>', '|']
    
    # Replace each invalid character with an underscore
    for char in invalid_chars:
        filename = filename.replace(char, '_')
        
    return filename


def strip_nuanmb_suffix(name):
    """Remove .nuanmb, .rawanim, and Blender duplicate suffixes from a name."""
    return normalize_anim_stem(name)


def ensure_nuanmb_filename(filename):
    """Return a filename with exactly one .nuanmb suffix."""
    return strip_nuanmb_suffix(filename) + '.nuanmb'


def ensure_nuanmb_filepath(filepath):
    directory, filename = os.path.split(filepath)
    filename = ensure_nuanmb_filename(filename)
    if directory:
        return os.path.join(directory, filename)
    return filename


def export_raw_animation_for_object(
    context: Context,
    operator: Operator,
    obj: bpy.types.Object,
    filepath: str,
    frame_start: int,
    frame_end: int,
) -> bool:
    if obj.type != 'ARMATURE':
        operator.report({'WARNING'}, 'Raw animation export is only supported for armatures.')
        return False
    if obj.animation_data is None or obj.animation_data.action is None:
        operator.report({'ERROR'}, 'No action to export as raw animation.')
        return False

    raw_filepath = ensure_rawanim_filepath(filepath)
    action = obj.animation_data.action
    assigned = get_fcurves_for_assigned_slot(obj)
    if not export_raw_animation(
        obj,
        action,
        raw_filepath,
        frame_start,
        frame_end,
        operator,
        transform_keep_bone_names=([i.name for i in context.scene.sub_scene_properties.anim_override_bone_list]
            if context.scene.sub_scene_properties.anim_export_keep_list_only else None),
        strip_translation=context.scene.sub_scene_properties.anim_export_keep_list_only,
    ):
        return False

    curve_hint = len(assigned) if assigned else "all-slots"
    operator.report(
        {'INFO'},
        f"Successfully exported raw animation to {os.path.basename(raw_filepath)} "
        f"(source curves: {curve_hint})",
    )
    return True


class SUB_OP_raw_anim_export(Operator):
    bl_idname = 'sub.raw_anim_export'
    bl_label = 'Export Raw Animation'
    bl_description = 'Export pose bone keyframes without baking every frame (.rawanim)'

    filter_glob: StringProperty(
        default='*.rawanim',
        options={'HIDDEN'}
    )
    first_blender_frame: IntProperty(
        name='Start Frame',
        description='First exported frame',
        default=1,
    )
    last_blender_frame: IntProperty(
        name='End Frame',
        description='Last exported frame',
        default=1,
    )
    filepath: StringProperty(subtype="FILE_PATH")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (
            obj is not None
            and obj.type == 'ARMATURE'
            and obj.animation_data is not None
            and obj.animation_data.action is not None
        )

    def invoke(self, context: Context, _event):
        action_name = strip_rawanim_suffix(context.active_object.animation_data.action.name)
        safe_name = sanitize_filename(ensure_rawanim_filename(action_name))
        self.first_blender_frame = context.scene.frame_start
        self.last_blender_frame = context.scene.frame_end

        ssp = context.scene.sub_scene_properties
        raw_dir = get_suggested_raw_anim_directory(ssp)
        if raw_dir:
            ensure_fighter_raw_anim_directory(raw_dir)
            self.filepath = os.path.join(raw_dir, safe_name)
        else:
            base_dir = get_anim_folder_path(ssp)
            if base_dir:
                self.filepath = os.path.join(base_dir, safe_name)
            else:
                self.filepath = safe_name

        if not _is_preview_victim(context.active_object):
            _restore_victim_thrown_preset(context)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "first_blender_frame")
        layout.prop(self, "last_blender_frame")

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        raw_filepath = ensure_rawanim_filepath(self.filepath)
        ssp.last_anim_export_dir = os.path.dirname(raw_filepath)

        obj = context.active_object
        auto_applied_victim = (_victim_preset_snapshot is None) and _apply_victim_thrown_preset(context)
        try:
            if not export_raw_animation_for_object(
                context,
                self,
                obj,
                raw_filepath,
                self.first_blender_frame,
                self.last_blender_frame,
            ):
                return {'CANCELLED'}
            return {'FINISHED'}
        finally:
            if auto_applied_victim:
                _restore_victim_thrown_preset(context)


class SUB_OP_anim_export(AnimationExport, Operator):
    bl_idname = 'sub.anim_export'
    bl_label = 'Export Anim'
    bl_description = 'Export the active action as a .nuanmb animation file'

    filter_glob: StringProperty(
        default='*.nuanmb',
        options={'HIDDEN'}
    )

    include_transform_track: BoolProperty(
        name='Include Transform',
        description='Include Transform Track',
        default=True,
    )
    include_material_track: BoolProperty(
        name='Include Material',
        description='Include Material Track',
        default=True,
    )
    include_visibility_track: BoolProperty(
        name='Include Visibility',
        description='Include Visibility Track',
        default=True,
    )
    # Transform flags
    transform_compensate_scale: BoolProperty(
        name='Compensate Scale',
        description='Enable compensate scale on Transform tracks',
        default=False,
    )
    transform_override_translation: BoolProperty(
        name='Override Translation',
        description='Force overriding translation on Transform tracks',
        default=False,
    )
    transform_override_rotation: BoolProperty(
        name='Override Rotation',
        description='Force overriding rotation on Transform tracks',
        default=False,
    )
    transform_override_scale: BoolProperty(
        name='Override Scale',
        description='Force overriding scale on Transform tracks',
        default=False,
    )
    transform_override_compensate_scale: BoolProperty(
        name='Override Compensate Scale',
        description='Force overriding compensate scale on Transform tracks',
        default=False,
    )
    first_blender_frame: IntProperty(
        name='Start Frame',
        description='First Exported Frame',
        default=1,
    )
    last_blender_frame: IntProperty(
        name='End Frame',
        description='Last Exported Frame',
        default=1,
    )
    use_debug_timer: BoolProperty(
        name='Debug timing stats',
        description='Print advance import timing info to the console',
        default=False,
    )

    filepath: bpy.props.StringProperty(subtype="FILE_PATH")

    @classmethod
    def poll(cls, context):
        obj: bpy.types.Object = context.active_object
        if obj is None:
            return False
        if obj.type != 'ARMATURE' and obj.type != 'CAMERA':
            return False
        if obj.animation_data is None:
            return False
        if _export_action(obj) is None:
            return False
        return True

    def invoke(self, context: Context, _event):
        # Imported actions are already named *.nuanmb; do not add the suffix twice.
        action_name = ensure_nuanmb_filename(_export_action(context.active_object).name)
        safe_name = sanitize_filename(action_name)
        
        # Set filepath
        self.filepath = safe_name
        
        # Set frame ranges
        self.first_blender_frame = context.scene.frame_start
        self.last_blender_frame = context.scene.frame_end

        # Set initial directory from exporter selection (or fall back to importer)
        ssp = context.scene.sub_scene_properties
        base_dir = effective_anim_export_folder(ssp)
        if base_dir:
            self.filepath = os.path.join(base_dir, safe_name)
        
        # Auto-enable the Thrown preset when exporting a preview victim loaded via Animation Objects
        applied_victim_preset = False
        try:
            applied_victim_preset = _apply_victim_thrown_preset(context)
        except Exception:
            applied_victim_preset = False
        if not applied_victim_preset:
            _restore_victim_thrown_preset(context)
            try:
                ensure_override_bone_list_populated(context)
            except Exception:
                pass
            # Apply preset-driven overrides
            if getattr(ssp, 'anim_preset_force_override_translation', False):
                self.transform_override_translation = True

        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        _restore_victim_thrown_preset(context)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "include_transform_track")
        layout.prop(self, "include_material_track")
        layout.prop(self, "include_visibility_track")
        # Bone filter controls
        ssp = context.scene.sub_scene_properties
        if context.object and context.object.type == 'ARMATURE':
            layout.prop(ssp, "anim_include_raw_animation", text="Also Export Raw Animation")
            layout.label(text="Use .rawanim to retain subframe keys in Blender.")
        # Reflect preset-driven flags immediately in the UI
        if getattr(ssp, 'anim_preset_force_override_translation', False) and not self.transform_override_translation:
            self.transform_override_translation = True
        box = layout.box()
        row = box.row()
        row.label(text="Transform Keep List" if ssp.anim_export_keep_list_only else "Transform Override Bone Filter")
        if hasattr(ssp, "anim_override_use_exclude_list"):
            use_exclude = getattr(ssp, "anim_override_use_exclude_list", True)
            row.prop(ssp, "anim_override_use_exclude_list", text=("Exclude List" if use_exclude else "Include List"))
        else:
            row.label(text="(reload addon to enable toggle)")
        row = box.row()
        if hasattr(ssp, "anim_override_bone_list") and hasattr(ssp, "anim_override_bone_list_index"):
            row.template_list("SUB_UL_bone_override_list", "", ssp, "anim_override_bone_list", ssp, "anim_override_bone_list_index", rows=6)
            col = row.column(align=True)
            col.operator(SUB_OP_add_selected_bones_to_override.bl_idname, text="Add Select")
            col.operator(SUB_OP_populate_override_from_armature.bl_idname, text="Populate")
            col.operator(SUB_OP_remove_active_bone_from_override.bl_idname, text="Remove")
            col.operator(SUB_OP_clear_bone_override_list.bl_idname, text="Clear")
            # Presets
            row = box.row(align=True)
            row.label(text="Presets")
            row.operator(SUB_OP_apply_override_preset_thrown.bl_idname, text="Thrown")
            box.prop(ssp, "anim_export_keep_list_only")
        else:
            row.label(text="(reload addon to enable list)")
        # Transform Flags
        col = layout.column(align=True)
        col.enabled = self.include_transform_track
        col.label(text="Transform Flags")
        col.prop(self, "transform_compensate_scale")
        col.prop(self, "transform_override_translation")
        col.prop(self, "transform_override_rotation")
        col.prop(self, "transform_override_scale")
        col.prop(self, "transform_override_compensate_scale")
        layout.prop(self, "first_blender_frame")
        layout.prop(self, "last_blender_frame")

    def export_steps(self, context):
        had_victim_snapshot = _victim_preset_snapshot is not None
        auto_applied_victim = (not had_victim_snapshot) and _apply_victim_thrown_preset(context)
        try:
            return (yield from SUB_OP_anim_export._export_steps_impl(self, context))
        finally:
            if had_victim_snapshot or auto_applied_victim:
                _restore_victim_thrown_preset(context)

    def _export_steps_impl(self, context):
        ssp = context.scene.sub_scene_properties

        # Ensure filepath has exactly one .nuanmb extension
        filepath = ensure_nuanmb_filepath(self.filepath)

        # Get the filename part without path
        filename = os.path.basename(filepath)
        
        # Sanitize the filename (in case it was modified in the file browser)
        safe_filename = sanitize_filename(filename)
        if safe_filename != filename:
            # If the filename changed, update the path
            filepath = os.path.join(os.path.dirname(filepath), safe_filename)
            
        obj: bpy.types.Object = context.active_object

        # Preflight gates the whole operation, so it has to clear before
        # anything is written. The raw capture below cannot be undone -- it is
        # a second file on disk -- so a preflight that runs after it would
        # leave that file behind on a cancelled export.
        # Only the action being exported belongs in scope.
        from .layers import anim_layers_compat as layers
        if layers.needs_stack_eval(obj):
            scope = layers.stack_actions(obj, contributing_only=True)
        else:
            active_action = obj.animation_data.action if obj.animation_data is not None else None
            scope = [active_action] if active_action is not None else []
        from ..doctor import preflight
        if not preflight(context, self, 'ANIM', actions=scope):
            return {'CANCELLED'}

        # ...but only then capture the raw data, and still before the regular
        # exporter prepares its bake: export_model_anim_fast_steps wraps the
        # rig in temporary_rig_bake, and capturing inside that would record the
        # baked result instead of the editable animation.
        if ssp.anim_include_raw_animation and obj.type == 'ARMATURE':
            raw_filepath = resolve_raw_anim_export_path(filepath, ssp)
            if not export_raw_animation_for_object(
                context,
                self,
                obj,
                raw_filepath,
                self.first_blender_frame,
                self.last_blender_frame,
            ):
                return {'CANCELLED'}

        ssp.last_anim_export_dir = os.path.dirname(self.filepath)
        ssp.anim_preset_force_override_translation = False

        if obj.type == 'ARMATURE':
            yield from export_model_anim_fast_steps(
            context, self, obj, filepath,
                self.include_transform_track, self.include_material_track,
                self.include_visibility_track, self.first_blender_frame,
                self.last_blender_frame,
                self.transform_compensate_scale,
                self.transform_override_translation,
                self.transform_override_rotation,
                self.transform_override_scale,
                self.transform_override_compensate_scale,
                [i.name for i in ssp.anim_override_bone_list],
                ssp.anim_override_use_exclude_list,
                transform_keep_bone_names=([i.name for i in ssp.anim_override_bone_list]
                    if ssp.anim_export_keep_list_only else None),
                strip_translation=ssp.anim_export_keep_list_only)
        else:
        # Camera export
            yield from export_camera_anim_steps(context, self, obj, filepath,
                self.first_blender_frame, self.last_blender_frame,
                self.transform_compensate_scale,
                self.transform_override_translation,
                self.transform_override_rotation,
                self.transform_override_scale,
                self.transform_override_compensate_scale)  

        self.report({'INFO'}, f"Successfully exported animation to {os.path.basename(filepath)}")

        return {'FINISHED'}
           
def _curve_samples(curve, frames, key_times):
    # Baked clips commonly have one key on each integer frame. Verify every
    # timestamp before skipping Blender's interpolation and extrapolation.
    points = curve.keyframe_points
    if len(points) == len(frames) and not curve.modifiers and not curve.sampled_points:
        coords = np.empty((len(frames), 2), dtype=np.float32)
        points.foreach_get('co', coords.ravel())
        if np.array_equal(coords[:, 0], key_times):
            return coords[:, 1].tolist()
    return list(map(curve.evaluate, frames))


def _curve_transforms(channels, mode, count):
    """Combine component curves, sharing defaults for unkeyed axes."""
    zeros = [0.0] * count
    ones = [1.0] * count
    def vectors(prop, defaults):
        return zip(*(channels.get((prop, i), default) for i, default in enumerate(defaults)))

    locations = vectors('location', (zeros, zeros, zeros))
    scales = vectors('scale', (ones, ones, ones))
    props = {prop for prop, axis in channels}
    if 'rotation_euler' in props and (mode not in {'QUATERNION', 'AXIS_ANGLE'}
                                      or 'rotation_quaternion' not in props):
        order = mode if mode not in {'QUATERNION', 'AXIS_ANGLE'} else 'XYZ'
        rotations = (Euler(v, order) for v in vectors('rotation_euler', (zeros, zeros, zeros)))
    else:
        rotations = map(Quaternion, vectors('rotation_quaternion', (ones, zeros, zeros, zeros)))
    return zip(locations, rotations, scales)


_Y_UP_TO_Z_UP = Matrix.Rotation(math.radians(90.0), 4, 'X')
_X_MAJOR_TO_Y_MAJOR = Matrix.Rotation(math.radians(-90.0), 4, 'Z')


_AXIS_CHANGE = Matrix(((0, 1, 0, 0), (-1, 0, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1)))
_AXIS_CHANGE_INV = _AXIS_CHANGE.inverted()


def get_smash_transform(m) -> Matrix:
    return _AXIS_CHANGE @ m @ _AXIS_CHANGE_INV


def get_smash_root_matrix(blender_pose_matrix) -> Matrix:
    """Inverse of anim import: bone.matrix = RotX(90) @ smash @ RotZ(-90)."""
    return _Y_UP_TO_Z_UP.inverted() @ blender_pose_matrix @ _X_MAJOR_TO_Y_MAJOR.inverted()

def _snap_transform_values(values):
    """Remove tiny changes from constant channels before compression."""
    if len(values) <= 1:
        return
    close = math.isclose
    first = values[0]
    scale, rotation, translation = first.scale, first.rotation, first.translation
    for axis, value in enumerate(scale):
        if close(value, 1, abs_tol=0.00001):
            scale[axis] = 1
    for current in values[1:]:
        # Quaternion components must be snapped as a unit.
        q = current.rotation
        for axis in range(4):
            if not close(q[axis], rotation[axis], abs_tol=0.00001):
                break
        else:
            current.rotation = rotation
        s, t = current.scale, current.translation
        for axis in range(3):
            if close(s[axis], scale[axis], abs_tol=0.00001):
                s[axis] = scale[axis]
            if close(t[axis], translation[axis], abs_tol=0.00001):
                t[axis] = translation[axis]


def save_ssbh_anim_data(ssbh_anim_data, filepath, operator=None, action=None):
    """Validate optional motion edits before export, then commit after saving."""
    from .motion_list_ui import prepare, commit
    settings = getattr(bpy.context.scene, 'sub_motion_list', None)
    prepared = prepare(settings, filepath, action) if settings else None
    saved_path = _save_ssbh_anim_data(ssbh_anim_data, filepath, operator)
    if os.path.abspath(saved_path) == os.path.abspath(filepath):
        commit(prepared, operator)
    elif prepared is not None and operator is not None:
        operator.report({'WARNING'}, 'Motion list unchanged because animation was saved under an alternate filename')
    return saved_path


def _save_ssbh_anim_data(ssbh_anim_data, filepath, operator=None):
    """Write a .nuanmb, recovering from Windows file locks when possible."""
    filepath = os.path.abspath(os.fspath(filepath))
    directory = os.path.dirname(filepath)
    if directory:
        os.makedirs(directory, exist_ok=True)

    def _is_access_denied(exc):
        text = str(exc).lower()
        if "access is denied" in text or "os error 5" in text:
            return True
        return int(getattr(exc, "winerror", 0) or getattr(exc, "errno", 0) or 0) == 5

    try:
        if os.path.isfile(filepath):
            try:
                os.chmod(filepath, stat.S_IWRITE | stat.S_IREAD)
            except Exception:
                pass
        ssbh_anim_data.save(filepath)
        return filepath
    except Exception as exc:
        if not _is_access_denied(exc):
            raise

    fd, tmp_path = tempfile.mkstemp(prefix="smash_anim_", suffix=".nuanmb", dir=directory or None)
    os.close(fd)
    try:
        ssbh_anim_data.save(tmp_path)
        try:
            os.replace(tmp_path, filepath)
            return filepath
        except Exception:
            pass
        base, ext = os.path.splitext(filepath)
        alt = filepath
        for index in range(1, 50):
            alt = f"{base}_{index}{ext}"
            if not os.path.exists(alt):
                break
        try:
            os.replace(tmp_path, alt)
            if operator is not None:
                operator.report(
                    {'WARNING'},
                    f"Could not overwrite {filepath} because Windows locked it. Saved as {os.path.basename(alt)} instead. Close SSBH Editor or the game and try again if you need the original name.",
                )
            return alt
        except Exception:
            pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    message = (
        f"Access denied writing {filepath}. Close any program using that file "
        "(SSBH Editor, Smash, Explorer preview) and export again."
    )
    if operator is not None:
        operator.report({'ERROR'}, message)
    raise PermissionError(message)


def uv_transform_equality(a: ssbh_data_py.anim_data.UvTransform, b: ssbh_data_py.anim_data.UvTransform) -> bool:
    if a.rotation != b.rotation:
        return False
    if a.scale_u != b.scale_u:
        return False
    if a.scale_v != b.scale_v:
        return False
    if a.translate_u != b.translate_u:
        return False
    if a.translate_v != b.translate_v:
        return False
    return True

def _export_action(obj):
    """The action an export is named after: the assigned one, or with NLA /
    Animation Layers the base layer's."""
    from .layers.anim_layers_compat import base_action
    return base_action(obj)


def does_armature_data_have_fcurves(arma: bpy.types.Object) -> bool:
    if arma.data.animation_data is None:
        return False
    if arma.data.animation_data.action is None:
        return False
    
    return len(get_all_action_fcurves(arma.data.animation_data.action)) > 0

def export_model_anim_fast(*args, **kwargs):
    for _ in export_model_anim_fast_steps(*args, **kwargs):
        pass


def export_model_anim_fast_steps(context, operator: bpy.types.Operator, arma: bpy.types.Object, filepath, include_transform_track, include_material_track, include_visibility_track, first_blender_frame, last_blender_frame, transform_compensate_scale: bool = False, transform_override_translation: bool = False, transform_override_rotation: bool = False, transform_override_scale: bool = False, transform_override_compensate_scale: bool = False, override_bone_names: list[str] | None = None, use_exclude_list: bool = True, transform_keep_bone_names: list[str] | None = None, strip_translation: bool = False):
    from ..rig.rig_export import rig_export_steps
    from .layers import data_layers, anim_layers_compat as layers
    from ..swing.live_physics import suspend
    from .throw_preview import without_link
    data_layers.sync(arma)
    if include_transform_track and layers.needs_stack_eval(arma):
        # The stack bake copies the base action, where the exporter warns about
        # object-level keys itself; upper layers are checked here.
        base = layers.base_action(arma)
        for action in layers.stack_actions(arma, contributing_only=True):
            if action is base:
                continue
            if any(re.match(r'^location$|^scale$|^rotation_quaternion$|^rotation_euler$', fc.data_path)
                   for fc in get_all_action_fcurves(action)):
                operator.report(type={'WARNING'}, message=f"The Armature's \"Object Mode\" location/rotation/scale was keyframed on layer action \"{action.name}\", this will not be exported! Keyframe a bone's location/rotation/scale in Pose Mode instead!")
                break
    include_sap = include_material_track or include_visibility_track
    with suspend(arma), without_link(context, arma):
        sampled_transforms = {}
        write = _export_model_anim_fast_steps(context, operator, arma, filepath, include_transform_track, include_material_track, include_visibility_track, first_blender_frame, last_blender_frame, transform_compensate_scale, transform_override_translation, transform_override_rotation, transform_override_scale, transform_override_compensate_scale, override_bone_names, use_exclude_list, transform_keep_bone_names, strip_translation, sampled_transforms)
        if include_transform_track or include_sap:
            yield from rig_export_steps(context, arma, first_blender_frame, last_blender_frame,
                                        include_transform_track, include_material_track, include_sap, write,
                                        sampling_steps=getattr(operator, '_batch_timer', None) is not None,
                                        sampled_transforms=sampled_transforms)
        else:
            yield from write


def _export_model_anim_fast_steps(context, operator: bpy.types.Operator, arma: bpy.types.Object, filepath, include_transform_track, include_material_track, include_visibility_track, first_blender_frame, last_blender_frame, transform_compensate_scale: bool = False, transform_override_translation: bool = False, transform_override_rotation: bool = False, transform_override_scale: bool = False, transform_override_compensate_scale: bool = False, override_bone_names: list[str] | None = None, use_exclude_list: bool = True, transform_keep_bone_names: list[str] | None = None, strip_translation: bool = False, sampled_transforms=None):
    if last_blender_frame < first_blender_frame:
        raise ValueError('End frame must be greater than or equal to start frame')
    from ..rig.rig_export import export_bone_names
    export_names = set(export_bone_names(arma))
    transform_keep_names = (set(transform_keep_bone_names)
                            if transform_keep_bone_names is not None else None)
    # SSBH Anim Setup
    ssbh_anim_data =  ssbh_data_py.anim_data.AnimData()
    final_frame_index = last_blender_frame - first_blender_frame
    ssbh_anim_data.final_frame_index = final_frame_index

    # Gather Groups
    if include_transform_track:
        frames = range(first_blender_frame, last_blender_frame + 1)
        key_times = np.arange(frames.start, frames.stop, dtype=np.float32)
        channels = {}
        sampled = sampled_transforms or {}
        animated_pose_bones = {arma.pose.bones[name] for name in sampled
                               if transform_keep_names is None or name in transform_keep_names}
        reordered_pose_bones = [
            bone for bone in get_hierarchy_order(list(arma.pose.bones))
            if bone.name in export_names
        ]
        yield 0.5

        from ..rig.ik import ik_channels
        stored_ik_paths = set()
        for pose_bone in arma.pose.bones:
            owner = ik_channels.store_owner(arma, pose_bone)
            if owner is not None:
                stored_ik_paths.update(
                    owner.path_from_id() + '["' + bpy.utils.escape_identifier(prop) + '"]'
                    for _attr, _size, prop in ik_channels.stored_channels(pose_bone))
            if ik_channels.POLE_ANGLE_PROP in pose_bone:
                stored_ik_paths.add(pose_bone.path_from_id() + '["' + ik_channels.POLE_ANGLE_PROP + '"]')

        object_level_transform_reported = False
        curves = get_all_action_fcurves(arma.animation_data.action)
        for curve_index, fcurve in enumerate(curves):
            yield 0.55 + 0.15 * curve_index / len(curves)
            # Skip empty fcurves (no keyframes, sampled points, or modifiers) so
            # bones without keyframes are never exported.
            if not (len(fcurve.keyframe_points) or len(fcurve.sampled_points) or len(fcurve.modifiers)):
                continue
            # Stored IK channels already contribute through the visual FK bake.
            if fcurve.data_path in stored_ik_paths:
                continue
            regex = r'pose\.bones\[\"(.*)\"\]\.(.*)'
            matches = re.match(regex, fcurve.data_path)
            if matches is None: # A fcurve in the action that isn't a bone transform, such as the user keyframing the Armature Object itself.
                object_level_transfrom_data_path_regex = r'^location$|^scale$|^rotation_quaternion$|^rotation_euler$'
                if re.match(object_level_transfrom_data_path_regex, fcurve.data_path):
                    if object_level_transform_reported == False:
                        operator.report(type={'WARNING'}, message=f"The Armature's \"Object Mode\" location/rotation/scale was keyframed, this will not be exported! Make sure to enter Pose Mode, and keyframe a bone's location/rotation/scale instead!")
                        object_level_transform_reported = True
                    continue
                operator.report(type={'WARNING'}, message=f"The fcurve with data path {fcurve.data_path} will not be exported, since it didn't match the pattern of a bone fcurve.")
                continue
            if len(matches.groups()) != 2: # TODO: Is this possible?
                operator.report(type={'WARNING'}, message=f"The fcurve with data path {fcurve.data_path} will not be exported, its format only partially matched the expected pattern of a bone fcurve.")
                continue
            bone_name = matches.groups()[0]
            if bone_name not in export_names:
                continue
            if transform_keep_names is not None and bone_name not in transform_keep_names:
                continue
            transform_subtype = matches.groups()[1]
            if strip_translation and transform_subtype == 'location':
                continue
            if transform_subtype not in {'location', 'rotation_quaternion', 'rotation_euler', 'scale'}:
                continue
            # One checkpoint per curve, not per component per frame.
            values = _curve_samples(fcurve, frames, key_times)
            channels.setdefault(bone_name, {})[transform_subtype, fcurve.array_index] = values
            animated_pose_bones.add(arma.pose.bones[bone_name])

        zero_scale_reported = False
        # Create SSBH Transform Group
        trans_group = ssbh_data_py.anim_data.GroupData(ssbh_data_py.anim_data.GroupType.Transform)
        ssbh_anim_data.groups.append(trans_group)

        # Create ssbh nodes for the animated bones, no values just yet tho. Also, its normal for smash anims to skip some un-animated bones.
        # Prepare bone name filter
        override_name_set = set(override_bone_names) if override_bone_names else set()

        for bone in animated_pose_bones:
            yield
            node = ssbh_data_py.anim_data.NodeData(bone.name)
            track = ssbh_data_py.anim_data.TrackData('Transform')
            # Determine if overrides should apply to this bone
            apply_overrides = True
            if override_name_set:
                if use_exclude_list:
                    apply_overrides = bone.name not in override_name_set
                else:
                    apply_overrides = bone.name in override_name_set
            if apply_overrides:
                track.compensate_scale = transform_compensate_scale
                track.transform_flags = ssbh_data_py.anim_data.TransformFlags(
                    override_translation=transform_override_translation,
                    override_rotation=transform_override_rotation,
                    override_scale=transform_override_scale,
                    override_compensate_scale=transform_override_compensate_scale
                )
            if strip_translation:
                flags = track.transform_flags
                flags.override_translation = True
                track.transform_flags = flags
            node.tracks.append(track)
            trans_group.nodes.append(node)

        # Convenience dict for later node access
        node_name_to_node = {node.name:node for node in trans_group.nodes}

        # Parent poses cancel in parent space. Avoid inverting the accumulated
        # scale of an entire chain (which can underflow even after clamping).
        for bone_index, bone in enumerate(reordered_pose_bones):
            yield 0.75 + 0.2 * bone_index / len(reordered_pose_bones)
            node = node_name_to_node.get(bone.name)
            if node is None:
                continue
            has_export_parent = bone.parent is not None and bone.parent.name in export_names
            rest = bone.bone.matrix_local
            if has_export_parent:
                rest = bone.parent.bone.matrix_local.inverted_safe() @ rest
            transforms = sampled.get(bone.name)
            if transforms is None:
                transforms = _curve_transforms(channels[bone.name], bone.rotation_mode, len(frames))
            values = node.tracks[0].values
            previous = None
            for index, (location, rotation, scale) in enumerate(transforms):
                if index and index % 256 == 0:
                    yield
                if any(v <= 0.00001 for v in scale):
                    frame = first_blender_frame + index
                    negative = {axis for axis, v in zip('XYZ', scale) if v < 0}
                    if negative:
                        operator.report({'ERROR'}, f"Negative Scale Detected! Bone {bone.name}, frame {frame}, axes {negative}")
                        raise ValueError('Animation contains unsupported negative scale')
                    if not zero_scale_reported:
                        operator.report({'INFO'}, f"Clamped scale values of `0` to `0.001` for export on bone {bone.name} at frame {frame}.")
                        zero_scale_reported = True
                    scale = tuple(0.001 if v <= 0.00001 else v for v in scale)
                if isinstance(rotation, Quaternion):
                    if rotation.magnitude > 1e-8:
                        rotation.normalize()
                    else:
                        rotation = Quaternion()
                if strip_translation:
                    location = (0.0, 0.0, 0.0)
                basis = Matrix.Translation(location) @ rotation.to_matrix().to_4x4() @ Matrix.Diagonal((*scale, 1.0))
                blender_pose = rest @ basis
                if not has_export_parent:
                    smash_rel_matrix = get_smash_root_matrix(blender_pose)
                else:
                    smash_rel_matrix = get_smash_transform(blender_pose)
                t, q, s = smash_rel_matrix.decompose()
                if previous is not None and previous.dot(q) < 0:
                    q.negate()
                previous = q
                values.append(ssbh_data_py.anim_data.Transform(
                    [s.x, s.y, s.z], [q.x, q.y, q.z, q.w],
                    [0.0, 0.0, 0.0] if strip_translation else [t.x, t.y, t.z]))
            _snap_transform_values(values)
        # Vanilla anims sort the nodes alphabetically. 
        # Without this, certain anims will behave incorrectly, such as the Trans bone motion not working in-game.
        trans_group.nodes.sort(key=lambda node: node.name)

    if include_visibility_track and does_armature_data_have_fcurves(arma):
        # Convenience variable for the sub_anim_properties
        sap: SUB_PG_sub_anim_data = arma.data.sub_anim_properties
        
        # First gather the values
        vis_track_index_to_name: dict[int, str] = {}
        vis_track_index_to_values: dict[int, list[bool]] = {}
        fcurve: bpy.types.FCurve
        for fcurve in get_all_action_fcurves(arma.data.animation_data.action):
            yield
            regex = r'.*\[(\d*)\]\.value'
            matches = re.match(regex, fcurve.data_path)
            if matches is None: # Not a visibility fcurve, its probably a material track fcurve
                continue
            if not fcurve.data_path.startswith('sub_anim_properties.vis_track_entries'):
                continue
            vis_track_index = int(matches.groups()[0])
            if vis_track_index >= len(sap.vis_track_entries): # this can happen if the user removes entries manually but not the fcurves
                operator.report(type={'WARNING'}, message=f'The fcurve with data path {fcurve.data_path} will be skipped, its index was out of bounds.')
                continue
            vis_track_index_to_name[vis_track_index] = sap.vis_track_entries[vis_track_index].name
            vis_track_index_to_values[vis_track_index] = [bool(fcurve.evaluate(frame)) for frame in range(first_blender_frame, last_blender_frame+1)]

        named_values = [
            (vis_track_index_to_name[index], vis_track_index_to_values[index])
            for index in sorted(vis_track_index_to_values)
        ]
        named_values = merge_exported_visibility_values(arma, named_values)

        # Create Vis Group
        vis_group = ssbh_data_py.anim_data.GroupData(ssbh_data_py.anim_data.GroupType.Visibility)
        ssbh_anim_data.groups.append(vis_group)

        # Create nodes
        for vis_track_name, values in named_values:
            yield
            node = ssbh_data_py.anim_data.NodeData(vis_track_name)
            track = ssbh_data_py.anim_data.TrackData('Visibility')
            track.values = values.copy()
            node.tracks.append(track)
            vis_group.nodes.append(node)

    if include_material_track and does_armature_data_have_fcurves(arma):
        # Convenience variable for the sub_anim_properties
        sap: SUB_PG_sub_anim_data = arma.data.sub_anim_properties

        # Gather the Values
        # Not every CustomVector, CustomBool, etc will be animated, so only the animated ones should be exported.
        # In addition, fcurves may only exist for a few indices of a CustomVector or TextureTransform, since the user may not have animated them all
        # Example: mat_name_prop_name_to_values['EyeL']['CustomVector31'] -> [[1.0,1.0,1.0,1.0], ...]
        mat_name_prop_name_to_values: dict[str, dict[str, list[CustomVector|CustomFloat|CustomBool|PatternIndex|TextureTransform]]] = {}
        for fcurve in get_all_action_fcurves(arma.data.animation_data.action):
            yield
            regex = r"sub_anim_properties\.mat_tracks\[(\d+)\]\.properties\[(\d+)\](\.\w+)"
            matches = re.match(regex, fcurve.data_path)
            if matches is None: # The vis and mat track fcurves are in the same action, so its normal to not match every fcurve
                continue
            if len(matches.groups()) != 3: # TODO: Is this possible?
                operator.report(type={'WARNING'}, message=f"The fcurve with data path {fcurve.data_path} will not be exported, its format only partially matched the expected pattern of a mat track.")
                continue
            # The material index may be out of bounds, this can happen due to improper removal of the MatTrack from the sub_anim_properties.
            # This should however not happen when removed properly through the implemented operators
            material_index = int(matches.groups()[0])
            if material_index >= len(sap.mat_tracks):
                operator.report(type={'WARNING'}, message=f'The fcurve with data path {fcurve.data_path} will be skipped, its material index was out of bounds.')
                continue
            # Now that the material index is validated, can grab the coresponding MatTrack
            mat_track: SUB_PG_mat_track = sap.mat_tracks[material_index]
            material_name = mat_track.name
            # This dict won't exist yet for the first fcurve belonging to a material, so we add it now.
            if mat_name_prop_name_to_values.get(material_name) is None: 
                mat_name_prop_name_to_values[material_name] = {}
            # The property index may be out of bounds, this can happen due to improper removal of the MatTrackProperty from the MatTrack.
            # This should however not happen when removed properly through the implemented operators
            property_index = int(matches.groups()[1])
            if property_index >= len(mat_track.properties):
                operator.report(type={'WARNING'}, message=f'The fcurve with data path {fcurve.data_path} will be skipped, its property index was out of bounds.')
                continue
            # Now that the property index is validated, can grab the coresponding MatTrackProperty
            mat_track_property: SUB_PG_mat_track_property = mat_track.properties[property_index]
            property_name = mat_track_property.name
            # This dict won't exist yet for the first fcurve belonging to a material's property, so we add it now.
            # If it didn't exist, then the default values also didn't exist yet so nows a good time to add them.
            # The default values need to be filled out because an fcurve for each array_index may not exist.
            # This only applies to the CustomVector and TextureTransforms, all others only have one fcurve for the property.  
            if mat_name_prop_name_to_values.get(material_name).get(property_name) is None:
                if mat_track_property.sub_type == 'VECTOR':
                    cv = mat_track_property.custom_vector
                    # Use numpy as this one line takes way to long
                    #mat_name_prop_name_to_values[material_name][property_name] = [[cv[0], cv[1], cv[2], cv[3]] for _ in range(0, final_frame_index+1)]
                    #mat_name_prop_name_to_values[material_name][property_name] = np.full((final_frame_index+1, 4), [cv[0], cv[1], cv[2], cv[3]]).tolist()
                    # Nevermind it seems like the numpy array needs to be converted back into a list before being saved
                    mat_name_prop_name_to_values[material_name][property_name] = [[cv[0], cv[1], cv[2], cv[3]] for _ in range(0, final_frame_index+1)]
                elif mat_track_property.sub_type == 'TEXTURE':
                    tt = mat_track_property.texture_transform
                    mat_name_prop_name_to_values[material_name][property_name] = [ssbh_data_py.anim_data.UvTransform(tt[0], tt[1], tt[2], tt[3], tt[4]) for _ in range(0, final_frame_index+1)]
                else: # Bools, Floats, PatternIndex have only one fcurve, so any default value filled here would get replaced anyways
                    mat_name_prop_name_to_values[material_name][property_name] = []
            # Finally can add the values at each frame
            for index, frame in enumerate(range(first_blender_frame, last_blender_frame+1)):
                yield
                if mat_track_property.sub_type == 'VECTOR':
                    mat_name_prop_name_to_values[material_name][property_name][index][fcurve.array_index] = fcurve.evaluate(frame)
                elif mat_track_property.sub_type == 'BOOL':
                    mat_name_prop_name_to_values[material_name][property_name].append(bool(fcurve.evaluate(frame)))
                elif mat_track_property.sub_type == 'TEXTURE':
                    if fcurve.array_index == 0:
                        mat_name_prop_name_to_values[material_name][property_name][index].scale_u = fcurve.evaluate(frame)
                    elif fcurve.array_index == 1:
                        mat_name_prop_name_to_values[material_name][property_name][index].scale_v = fcurve.evaluate(frame)
                    elif fcurve.array_index == 2:
                        mat_name_prop_name_to_values[material_name][property_name][index].rotation = fcurve.evaluate(frame)
                    elif fcurve.array_index == 3:
                        mat_name_prop_name_to_values[material_name][property_name][index].translate_u = fcurve.evaluate(frame)
                    elif fcurve.array_index == 4:
                        mat_name_prop_name_to_values[material_name][property_name][index].translate_v = fcurve.evaluate(frame)
                else:
                    mat_name_prop_name_to_values[material_name][property_name].append(fcurve.evaluate(frame))
                
        # Now we can finally process the data
        # Create the material group
        mat_group = ssbh_data_py.anim_data.GroupData(ssbh_data_py.anim_data.GroupType.Material)
        ssbh_anim_data.groups.append(mat_group)
        # Create the nodes and tracks
        for mat_name in mat_name_prop_name_to_values:
            yield
            node = ssbh_data_py.anim_data.NodeData(mat_name)
            mat_group.nodes.append(node)
            for prop_name in mat_name_prop_name_to_values[mat_name]:
                yield
                track = ssbh_data_py.anim_data.TrackData(prop_name)
                node.tracks.append(track)
                track.values.extend(mat_name_prop_name_to_values[mat_name][prop_name])
        # Sort the nodes and tracks by their user-defined position
        mat_group.nodes.sort(key= lambda x: sap.mat_tracks.find(x.name))
        for node in mat_group.nodes:
            yield
            node.tracks.sort(key= lambda x: sap.mat_tracks[node.name].properties.find(x.name))

    # Pre-Saving Optimizations
    for group in ssbh_anim_data.groups:
        yield
        for node in group.nodes:
            yield
            for track in node.tracks:
                yield
                if type(track.values[0]) == ssbh_data_py.anim_data.UvTransform:
                    if all(uv_transform_equality(value, track.values[0]) for value in track.values):
                        track.values = [track.values[0]]
                elif all(value == track.values[0] for value in track.values):
                    track.values = [track.values[0]]
    
    # Done!
    save_ssbh_anim_data(ssbh_anim_data, filepath, operator,
                        action=arma.animation_data.action if arma.animation_data else None)
                
def export_camera_anim(*args, **kwargs):
    for _ in export_camera_anim_steps(*args, **kwargs):
        pass


def export_camera_anim_steps(context, operator, camera: bpy.types.Object, filepath, first_blender_frame, last_blender_frame, *args, **kwargs):
    """Camera export; layered cameras are sampled with every unmuted layer live."""
    from .layers import anim_layers_compat as layers, data_layers
    data_layers.sync(camera)
    if not (layers.needs_stack_eval(camera) or layers.needs_stack_eval(camera.data)):
        yield from _export_camera_anim_steps(context, operator, camera, filepath, first_blender_frame, last_blender_frame, *args, **kwargs)
        return
    with layers.snapshot(camera, context), layers.stack_live((camera, camera.data)):
        yield from _export_camera_anim_steps(context, operator, camera, filepath, first_blender_frame, last_blender_frame, *args, **kwargs)


def _export_camera_anim_steps(context, operator, camera: bpy.types.Object, filepath, first_blender_frame, last_blender_frame, transform_compensate_scale: bool = False, transform_override_translation: bool = False, transform_override_rotation: bool = False, transform_override_scale: bool = False, transform_override_compensate_scale: bool = False):
    if last_blender_frame < first_blender_frame:
        raise ValueError('End frame must be greater than or equal to start frame')
    ssbh_anim_data = ssbh_data_py.anim_data.AnimData()
    ssbh_anim_data.final_frame_index = last_blender_frame - first_blender_frame
    
    transform_group = ssbh_data_py.anim_data.GroupData(ssbh_data_py.anim_data.GroupType.Transform)
    transform_group.nodes.append(ssbh_data_py.anim_data.NodeData('gya_camera'))
    transform_group.nodes[0].tracks.append(ssbh_data_py.anim_data.TrackData('Transform'))

    camera_group = ssbh_data_py.anim_data.GroupData(ssbh_data_py.anim_data.GroupType.Camera)
    camera_group.nodes.append(ssbh_data_py.anim_data.NodeData('gya_cameraShape'))
    camera_group.nodes[0].tracks.append(ssbh_data_py.anim_data.TrackData('FarClip'))
    camera_group.nodes[0].tracks.append(ssbh_data_py.anim_data.TrackData('FieldOfView'))
    camera_group.nodes[0].tracks.append(ssbh_data_py.anim_data.TrackData('NearClip'))

    track_name_to_track = {track.name : track for track in camera_group.nodes[0].tracks}
    trans_track = transform_group.nodes[0].tracks[0]
    # Apply flags to the camera transform track as well
    trans_track.compensate_scale = transform_compensate_scale
    trans_track.transform_flags = ssbh_data_py.anim_data.TransformFlags(
        override_translation=transform_override_translation,
        override_rotation=transform_override_rotation,
        override_scale=transform_override_scale,
        override_compensate_scale=transform_override_compensate_scale
    )
    scene = context.scene
    for index, frame in enumerate(range(first_blender_frame, last_blender_frame + 1)):
        yield index / (last_blender_frame - first_blender_frame + 1)
        scene.frame_set(frame)
        if camera.data.type == 'PERSP':
            render = scene.render
            projection = camera.calc_matrix_camera(
                context.evaluated_depsgraph_get(), x=render.resolution_x, y=render.resolution_y,
                scale_x=render.pixel_aspect_x, scale_y=render.pixel_aspect_y,
            )
            vertical_fov = 2 * math.atan(1 / projection[1][1])
        else:
            vertical_fov = camera.data.angle_y
        track_name_to_track['FieldOfView'].values.append(vertical_fov)
        track_name_to_track['FarClip'].values.append(camera.data.clip_end)
        track_name_to_track['NearClip'].values.append(camera.data.clip_start)
        fixed_matrix = camera.matrix_local.copy()
        axis_correction = Matrix.Rotation(math.radians(90), 4, 'X') 
        original_matrix = axis_correction.inverted() @ fixed_matrix

        mt, mq, ms = original_matrix.decompose()
        new_ssbh_transform = ssbh_data_py.anim_data.Transform(
            [ms[0], ms[1], ms[2]], 
            [mq.x, mq.y, mq.z, mq.w],
            [mt[0], mt[1], mt[2]]
        )
        trans_track.values.append(new_ssbh_transform)
        # Check for quaternion interpolation issues
        if index > 0:
            pq = mathutils.Quaternion(trans_track.values[index-1].rotation)
            cq = mathutils.Quaternion(trans_track.values[index].rotation)
            if pq.dot(cq) < 0:
                trans_track.values[index].rotation = [-c for c in trans_track.values[index].rotation]

    ssbh_anim_data.groups.append(transform_group)
    ssbh_anim_data.groups.append(camera_group)

    from .layers.anim_layers_compat import base_action
    save_ssbh_anim_data(ssbh_anim_data, filepath, operator, action=base_action(camera))
