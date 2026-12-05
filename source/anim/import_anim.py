import math
import bpy
import mathutils
import re
import collections
import time
import numpy as np
import cProfile
import pstats
import json
import os
from pathlib import Path

from ...dependencies import ssbh_data_py
from bpy_extras.io_utils import ImportHelper
from bpy.props import CollectionProperty, IntProperty, StringProperty, BoolProperty, FloatProperty, EnumProperty
from bpy.types import Operator, Panel, Menu
from mathutils import Matrix, Quaternion, Vector
from ..core.import_paths import walk_import_folders
from ..model.import_model import get_blender_transform
from ..core.blender_compat import assign_action, draw_progress, ensure_action_slot
from ..core.addon_preferences import format_animation_name_on_import
from contextlib import contextmanager
from .fcurve_compat import (
    collapse_material_groups, find_fcurve, make_fcurve_creator, new_fcurve,
    style_material_fcurve, style_visibility_fcurve,
)
from .visibility_tracks import merge_imported_visibility_nodes, visibility_name_from_mesh
from . import data_overlay
from .raw_anim import (
    RAW_ANIM_EXTENSION,
    import_raw_animation,
    is_fighter_motion_body_path,
    refresh_raw_animation_import_list,
    schedule_raw_animation_list_refresh,
    get_raw_anim_import_directory,
)

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .anim_data import SUB_PG_sub_anim_data, SUB_PG_mat_track, SUB_PG_mat_track_property
    from bpy.types import ShaderNodeGroup, Material
    from ..model.material.sub_matl_data import SUB_PG_sub_matl_data
    from ..core.blender_property_extensions import SubSceneProperties

ANIM_FOLDER_KEY = "sub_anim_import_folder"
ANIM_EXPORT_FOLDER_KEY = "sub_anim_export_folder"
ANIM_IDLE_POSE_FOLDER_KEY = "sub_idle_pose_folder"
_last_anim_sync_ptr = 0
_anim_sync_busy = False
_anim_import_depth = 0


def is_importing_anim() -> bool:
    return _anim_import_depth > 0


@contextmanager
def _importing_anim_scope():
    global _anim_import_depth
    _anim_import_depth += 1
    try:
        yield
    finally:
        _anim_import_depth -= 1


def animation_browser(context, overlay):
    ssp = context.scene.sub_scene_properties
    return ssp.data_overlay_browser if overlay else ssp


def remember_animation_folder(ssp, folder):
    if not folder:
        return
    folder = os.path.normpath(bpy.path.abspath(str(folder)))
    key = os.path.normcase(folder)
    if not any(os.path.normcase(item.path) == key for item in ssp.animation_import_folders):
        item = ssp.animation_import_folders.add()
        item.path = folder


def fill_animation_import_list(ssp, folder):
    remember_animation_folder(ssp, ssp.animation_import_folder_path)
    remember_animation_folder(ssp, folder)
    ssp.animation_import_files.clear()
    ssp.animation_import_files_index = 0
    ssp.animation_import_selection_anchor = ''
    if not folder or not os.path.isdir(folder):
        ssp.animation_import_folder_path = folder or ""
        return 0
    ssp.animation_import_folder_path = folder
    count = 0
    try:
        names = sorted(
            (name for name in os.listdir(folder) if name.lower().endswith(".nuanmb")),
            key=str.casefold,
        )
    except OSError:
        return 0
    for anim_file in names:
        anim_item = ssp.animation_import_files.add()
        anim_item.name = os.path.splitext(anim_file)[0]
        anim_item.path = str(Path(folder) / anim_file)
        anim_item.selected = False
        count += 1
    ssp.animation_import_files_index = 0
    return count


def active_import_armature(context):
    obj = context.view_layer.objects.active
    if obj and obj.type == 'ARMATURE':
        return obj
    if obj and obj.type == 'MESH':
        return obj.find_armature()
    return None


def related_motion_folder(model):
    parts = list(Path(model).parts)
    for index in range(len(parts) - 1, -1, -1):
        if parts[index].lower() == 'model':
            parts[index] = 'motion'
            folder = str(Path(*parts))
            return folder if os.path.isdir(folder) else ''
    return ''


def bind_anim_folder_to_armature(armature, folder, ssp=None):
    if armature is None:
        return
    try:
        armature[ANIM_FOLDER_KEY] = folder or ''
        export_folder = getattr(ssp, 'animation_export_folder_path', '') if ssp is not None else ''
        idle_folder = getattr(ssp, 'idle_pose_folder_path', '') if ssp is not None else ''
        if ssp is not None:
            armature[ANIM_EXPORT_FOLDER_KEY] = export_folder or ''
            armature[ANIM_IDLE_POSE_FOLDER_KEY] = idle_folder or ''
            paths = [item.path for item in ssp.animation_import_folders]
        else:
            try:
                paths = list(json.loads(armature.get('sub_anim_import_folders', '[]')))
            except (TypeError, ValueError):
                paths = []
        for candidate in (folder, export_folder, idle_folder):
            if candidate and candidate not in paths:
                paths.append(candidate)
        armature['sub_anim_import_folders'] = json.dumps(paths)
    except Exception:
        pass


def anim_export_folder_for_armature(armature):
    if armature is None:
        return ""
    folder = armature.get(ANIM_EXPORT_FOLDER_KEY, "") or ""
    if folder:
        return folder
    data = getattr(armature, "data", None)
    if data is not None:
        return data.get(ANIM_EXPORT_FOLDER_KEY, "") or ""
    return ""


def idle_pose_folder_for_armature(armature):
    if armature is None:
        return ""
    folder = armature.get(ANIM_IDLE_POSE_FOLDER_KEY, "") or ""
    if folder:
        return folder
    data = getattr(armature, "data", None)
    if data is not None:
        return data.get(ANIM_IDLE_POSE_FOLDER_KEY, "") or ""
    return ""


def anim_folder_for_armature(armature):
    if armature is None:
        return ""
    folder = armature.get(ANIM_FOLDER_KEY, "") or ""
    if folder:
        return folder
    data = getattr(armature, "data", None)
    if data is not None:
        folder = data.get(ANIM_FOLDER_KEY, "") or ""
        if folder:
            return folder
    smash = armature.get("sub_smash_model_folder", "") or ""
    if data is not None and not smash:
        smash = data.get("sub_smash_model_folder", "") or ""
    return related_motion_folder(smash) if smash else ""


def save_visible_animation_folders(context):
    owner = getattr(context.scene, 'sub_anim_folder_owner', None)
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    if owner is not None and ssp is not None:
        bind_anim_folder_to_armature(owner, ssp.animation_import_folder_path, ssp)


def sync_anim_importer_to_active(context=None, force=False, armature=None):
    global _last_anim_sync_ptr, _anim_sync_busy
    context = context or bpy.context
    obj = armature if armature is not None else active_import_armature(context)
    if obj is None or _anim_sync_busy:
        return
    try:
        ptr = int(obj.as_pointer())
    except Exception:
        ptr = 0
    scene = context.scene
    key = (int(scene.as_pointer()), ptr)
    if key == _last_anim_sync_ptr and not force and scene.sub_anim_folder_owner == obj:
        return
    ssp = getattr(scene, "sub_scene_properties", None)
    if ssp is None:
        return
    try:
        _anim_sync_busy = True
        if scene.sub_anim_folder_owner != obj:
            save_visible_animation_folders(context)
        folder = anim_folder_for_armature(obj)
        export_folder = anim_export_folder_for_armature(obj)
        idle_folder = idle_pose_folder_for_armature(obj)
        try:
            paths = json.loads(obj.get('sub_anim_import_folders', '[]'))
        except (TypeError, ValueError):
            paths = []
        scene.sub_anim_folder_owner = None
        ssp.animation_import_folders.clear()
        ssp.animation_import_folder_path = ''
        ssp.animation_export_folder_path = export_folder
        ssp.idle_pose_folder_path = idle_folder
        for path in paths:
            remember_animation_folder(ssp, path)
        for extra in (export_folder, idle_folder):
            if extra:
                remember_animation_folder(ssp, extra)
        fill_animation_import_list(ssp, folder)
        ssp.raw_animation_import_folder_path = ''
        refresh_raw_animation_import_list(ssp)
        scene.sub_anim_folder_owner = obj
        _last_anim_sync_ptr = key
        for area in context.screen.areas if context.screen else ():
            if area.type == 'VIEW_3D':
                area.tag_redraw()
    finally:
        _anim_sync_busy = False


def animation_folder_selection_timer():
    try:
        if bpy.context.mode in {'OBJECT', 'POSE'}:
            sync_anim_importer_to_active()
    except (ReferenceError, RuntimeError, AttributeError):
        pass
    return 0.2


def register_folder_sync():
    bpy.types.Scene.sub_anim_folder_owner = bpy.props.PointerProperty(type=bpy.types.Object)
    if not bpy.app.timers.is_registered(animation_folder_selection_timer):
        bpy.app.timers.register(animation_folder_selection_timer, persistent=True)


def unregister_folder_sync():
    if bpy.app.timers.is_registered(animation_folder_selection_timer):
        bpy.app.timers.unregister(animation_folder_selection_timer)
    if hasattr(bpy.types.Scene, 'sub_anim_folder_owner'):
        del bpy.types.Scene.sub_anim_folder_owner


def import_animation_file(
    context: bpy.types.Context,
    operator: bpy.types.Operator,
    obj: bpy.types.Object,
    filepath: str,
    include_transform: bool,
    include_material: bool,
    include_visibility: bool,
    first_frame: int,
) -> bool:
    def refresh_smash_viewport():
        # Action assignment can update Blender at the current frame without a
        # frame-change event. Make the native Smash model consume that pose on
        # its very next draw instead of waiting for playback to start.
        try:
            from ..viewport.smash_viewport import invalidate_animation_state
            invalidate_animation_state()
        except Exception:
            pass

    from contextlib import nullcontext
    from .layers import data_layers
    from . import throw_preview
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    layer_target = getattr(ssp, 'anim_import_layer_target', 'BASE')

    def import_one(target, path):
        is_model_anim = target.type == 'ARMATURE' and path.lower().endswith('.nuanmb')
        link = throw_preview.without_link(context, target) if is_model_anim else nullcontext()
        with link, data_layers.layered_import(context, target, layer_target):
            return _import_animation_file(context, operator, target, path, include_transform,
                                          include_material, include_visibility, first_frame,
                                          refresh_smash_viewport)

    if include_transform and obj.type == 'ARMATURE':
        return throw_preview.import_with_pair(context, operator, obj, filepath, import_one)
    return import_one(obj, filepath)


def _import_animation_file(context, operator, obj, filepath, include_transform,
                           include_material, include_visibility, first_frame,
                           refresh_smash_viewport):
    is_raw = filepath.lower().endswith(RAW_ANIM_EXTENSION)
    if obj.type != 'ARMATURE':
        if is_raw:
            operator.report({'ERROR'}, 'Raw animation import requires an armature.')
            return False
        with _importing_anim_scope():
            import_camera_anim(operator, context, filepath, first_frame, camera=obj)
        refresh_smash_viewport()
        return True

    from ..rig import create_animation_rig as rig
    ik_kinds = [kind for kind in ('ARMS', 'LEGS') if rig.armature_has_ik(obj, kind)]
    active_limbs = []
    if ik_kinds:
        context.view_layer.update()
        evaluated = obj.evaluated_get(context.evaluated_depsgraph_get())
        active_limbs = [kind for kind in ik_kinds if rig.armature_ik_is_enabled(evaluated, kind)]
    old_mode = obj.mode
    old_auto_key = context.scene.tool_settings.use_keyframe_insert_auto
    try:
        with _importing_anim_scope():
            context.scene.tool_settings.use_keyframe_insert_auto = False
            if is_raw and obj.mode != 'POSE':
                bpy.ops.object.mode_set(mode='POSE', toggle=False)
            if is_raw:
                success = import_raw_animation(context, obj, filepath, operator)
            else:
                import_model_anim(
                    context, filepath, include_transform, include_material,
                    include_visibility, first_frame, armature_object=obj,
                )
                success = True
            if success and active_limbs and (is_raw or include_transform):
                if obj.mode != 'POSE':
                    bpy.ops.object.mode_set(mode='POSE', toggle=False)
                action = obj.animation_data.action if obj.animation_data else None
                already_matched = not is_raw and bool(action and action.get('sub_rig_import_matched'))
                _refresh_imported_ik(context, obj, active_limbs, preserve_controls=is_raw,
                                     already_matched=already_matched)
        if success:
            refresh_smash_viewport()
            if not is_importing_anim():
                try:
                    from . import motion_list_ui
                    motion_list_ui.auto_sync_active_action(context)
                except Exception:
                    pass
        return success
    finally:
        context.scene.tool_settings.use_keyframe_insert_auto = old_auto_key
        if obj.mode != old_mode:
            bpy.ops.object.mode_set(mode=old_mode, toggle=False)


def _refresh_imported_ik(context, obj, active_limbs, *, preserve_controls=False, already_matched=False):
    """Match new FK motion for enabled limbs without overwriting raw IK edits."""
    from ..rig import create_animation_rig as rig
    from ..rig.ik import ik_channels, ik_floor_contact
    from .layers import anim_layers_compat
    from .fcurve_compat import get_fcurves_for_assigned_slot

    paths = {fc.data_path for fc in get_fcurves_for_assigned_slot(obj)} if preserve_controls else set()
    with anim_layers_compat.anim_layers_paused():
        wanted = []
        for kind in active_limbs:
            controls = tuple(obj.pose.bones[name].path_from_id() + '.'
                             for _, _, target, pole in ik_channels.chains(obj, kind)
                             for name in (target, pole))
            if paths and controls and any(path.startswith(controls) for path in paths):
                # Raw clips carry their own IK controls and switch animation.
                continue
            wanted.append(kind)
        if wanted:
            if not already_matched:
                with ik_floor_contact.suspended(context, obj):
                    ik_channels.match(context, obj,
                                      'BOTH' if len(wanted) > 1 else wanted[0],
                                      entire=True, key=True, _batch=True)
            for kind in wanted:
                rig._key_use_ik(obj, context.scene.frame_start, limbs=kind, enabled=True)
                rig._set_ik_enabled(context, obj, True, limbs=kind)
        context.scene.frame_set(context.scene.frame_current)
        context.view_layer.update()


def import_animation_paths(context, operator, filepaths, succeeded=None):
    """Import multiple animation paths in name order and leave the last one active.

    ``succeeded``, when given, receives the resolved path of every file that
    imported successfully."""
    supported = ('.nuanmb', RAW_ANIM_EXTENSION)
    paths = sorted(
        {
            Path(filepath).resolve()
            for filepath in filepaths
            if filepath and Path(filepath).suffix.lower() in supported
        },
        key=lambda path: path.name.casefold(),
    )
    if not paths:
        operator.report({'ERROR'}, 'No animation files selected.')
        return 0, 0

    ssp = context.scene.sub_scene_properties
    obj = context.object
    include_transform = ssp.anim_include_transform
    include_material = ssp.anim_include_material
    include_visibility = ssp.anim_include_visibility
    old_auto_key = context.scene.tool_settings.use_keyframe_insert_auto
    old_mode = context.mode
    imported = 0
    failed = 0
    context.scene.tool_settings.use_keyframe_insert_auto = False
    from ..core.progress import Progress
    progress = Progress(context, total=len(paths), label='Importing animations', cancellable=True)
    progress.__enter__()
    try:
        with _importing_anim_scope():
            for index, path in enumerate(paths):
                if progress.cancel_requested:
                    operator.report({'WARNING'}, f'Cancelled at {index}/{len(paths)}; animations already imported are kept.')
                    break
                progress.update(index, path.name)
                if not path.is_file():
                    operator.report({'WARNING'}, f'Animation file not found: {path}')
                    failed += 1
                    continue
                try:
                    if import_animation_file(
                        context,
                        operator,
                        obj,
                        str(path),
                        include_transform,
                        include_material,
                        include_visibility,
                        1,
                    ):
                        imported += 1
                        ssp.last_anim_import_dir = str(path.parent)
                        if succeeded is not None:
                            succeeded.append(path)
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    operator.report({'ERROR'}, f"Failed to import '{path.name}': {exc}")
    finally:
        progress.__exit__(None, None, None)
        context.scene.tool_settings.use_keyframe_insert_auto = old_auto_key
        if obj.type == 'ARMATURE' and context.mode != old_mode:
            try:
                bpy.ops.object.mode_set(mode=old_mode, toggle=False)
            except Exception:
                pass
        if imported > 0:
            try:
                from . import motion_list_ui
                motion_list_ui.auto_sync_active_action(context)
            except Exception:
                pass
    return imported, failed


class SUB_UL_animation_import_list(bpy.types.UIList):
    def filter_items(self, _context, data, propname):
        from .anim_search import list_filter
        flags, order, _ = list_filter(self, getattr(data, propname))
        return flags, order

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        from .anim_search import list_filter
        _, _, visible = list_filter(self, data.animation_import_files)
        visible = ','.join(map(str, visible))
        layout.operator_context = 'INVOKE_DEFAULT'
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            layout.prop(item, "selected", text="")
            op = layout.operator(
                SUB_OP_toggle_animation_import_selection.bl_idname,
                text=item.name,
                icon='ACTION',
                depress=item.selected,
            )
            op.index = index
            op.visible_indices = visible
            op.overlay = data == animation_browser(context, True)
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            op = layout.operator(
                SUB_OP_toggle_animation_import_selection.bl_idname,
                text=item.name,
                depress=item.selected,
            )
            op.index = index
            op.visible_indices = visible
            op.overlay = data == animation_browser(context, True)


class SUB_OP_toggle_animation_import_selection(Operator):
    bl_idname = 'sub.toggle_animation_import_selection'
    bl_label = 'Select Animation'
    bl_description = 'Click to select one; Ctrl-click toggles; Shift-click selects a range'
    bl_options = {'INTERNAL'}

    index: IntProperty(options={'HIDDEN'})
    visible_indices: StringProperty(options={'HIDDEN'})
    toggle: BoolProperty(default=False, options={'HIDDEN'})
    overlay: BoolProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        ssp = animation_browser(context, self.overlay)
        items = ssp.animation_import_files
        if self.index < 0 or self.index >= len(items):
            return {'CANCELLED'}

        from .selection import select_range
        ssp.animation_import_selection_anchor = select_range(
            items, 'selected', self.index, ssp.animation_import_selection_anchor,
            visible_indices=[int(i) for i in self.visible_indices.split(',') if i] or None,
            shift=event.shift, toggle=event.ctrl or event.oskey or (self.toggle and not event.shift),
        )
        ssp.animation_import_files_index = self.index
        return {'FINISHED'}

    def execute(self, context):
        from .selection import select_range
        ssp = animation_browser(context, self.overlay)
        if not 0 <= self.index < len(ssp.animation_import_files):
            return {'CANCELLED'}
        ssp.animation_import_selection_anchor = select_range(
            ssp.animation_import_files, 'selected', self.index, ssp.animation_import_selection_anchor, toggle=self.toggle)
        ssp.animation_import_files_index = self.index
        return {'FINISHED'}


class SUB_OP_select_all_animation_imports(Operator):
    bl_idname = 'sub.select_all_animation_imports'
    bl_label = 'Select All Animations'
    bl_description = 'Select every animation in the folder list'
    bl_options = {'INTERNAL'}

    select: BoolProperty(default=True, options={'HIDDEN'})
    overlay: BoolProperty(options={'HIDDEN'})

    def execute(self, context):
        for item in animation_browser(context, self.overlay).animation_import_files:
            item.selected = self.select
        return {'FINISHED'}


class SUB_UL_raw_animation_import_list(bpy.types.UIList):
    def filter_items(self, _context, data, propname):
        from .anim_search import list_filter
        flags, order, _ = list_filter(self, getattr(data, propname))
        return flags, order

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            layout.label(text=item.name)
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            layout.label(text=item.name)

class SUB_OP_import_all_animations(bpy.types.Operator):
    bl_description = 'Import every animation from the selected animation folder as Blender actions'
    bl_idname = 'sub.import_all_animations'
    bl_label = 'Import All Animations'
    bl_options = {'REGISTER', 'UNDO'}

    # Choice of range to import
    import_mode: EnumProperty(
        name="Import Range",
        description="Choose whether to import all animations or start from the selected one",
        items=(
            ('ALL', "All Animations", "Import every animation in the list"),
            ('FROM_SELECTED', "From Selected Onward", "Start importing at the selected animation and continue to the end"),
        ),
        default='ALL'
    )

    @classmethod
    def poll(cls, context):
        obj: bpy.types.Object = context.object
        if obj is None:
            return False
        elif obj.type != 'ARMATURE' and obj.type != 'CAMERA':
            return False
        
        ssp = context.scene.sub_scene_properties
        return len(ssp.animation_import_files) > 0
    
    # Progress tracking properties
    progress: bpy.props.FloatProperty(default=0.0, min=0.0, max=1.0)
    progress_text: bpy.props.StringProperty(default="")
    is_importing: bpy.props.BoolProperty(default=False)
    current_animation_index: bpy.props.IntProperty(default=0)
    imported_count: bpy.props.IntProperty(default=0)
    
    def invoke(self, context, event):
        ssp = context.scene.sub_scene_properties
        anim_count = len(ssp.animation_import_files)
        self.progress = 0.0
        self.progress_text = f"Ready to import {anim_count} animations"
        self.is_importing = False
        self.current_animation_index = 0
        self.imported_count = 0
        return context.window_manager.invoke_props_dialog(self, width=450)
    
    def draw(self, context):
        layout = self.layout
        ssp = context.scene.sub_scene_properties
        anim_count = len(ssp.animation_import_files)
        
        if not self.is_importing:
            # Confirmation phase
            layout.label(text=f"Choose what to import ({anim_count} found):")
            layout.prop(self, "import_mode", expand=True)
            if self.import_mode == 'FROM_SELECTED' and 0 <= ssp.animation_import_files_index < anim_count:
                sel_name = ssp.animation_import_files[ssp.animation_import_files_index].name
                layout.label(text=f"Starting from: {sel_name}")
        else:
            # Progress phase
            layout.label(text=self.progress_text)
            draw_progress(layout, self.progress)
            layout.label(text=f"Imported: {self.imported_count}/{anim_count}")
            
    def modal(self, context, event):
        if event.type == 'TIMER':
            # Check if we're still importing to prevent multiple calls
            if self.is_importing:
                self.import_next_animation(context)
                return {'RUNNING_MODAL'}
            else:
                # Import is finished, clean up and exit
                return {'FINISHED'}
        elif event.type == 'ESC':
            # Cancel the import process
            self.cancel_import(context)
            return {'FINISHED'}
        return {'PASS_THROUGH'}
            
    def execute(self, context):
        if not self.is_importing:
            # Start the import process
            self.is_importing = True
            self.imported_count = 0
            
            # Setup for modal operation
            ssp = context.scene.sub_scene_properties
            
            # Use scene properties instead of operator properties
            self.include_transform = ssp.anim_include_transform
            self.include_material = ssp.anim_include_material  
            self.include_visibility = ssp.anim_include_visibility
            self.first_frame = 1
            # Determine starting index
            total_animations = len(ssp.animation_import_files)
            if self.import_mode == 'FROM_SELECTED' and total_animations > 0:
                start_index = max(0, min(ssp.animation_import_files_index, total_animations - 1))
            else:
                start_index = 0
            self.current_animation_index = start_index
            
            # Save current auto-keyframe setting and disable it
            self.use_keyframe_insert_auto = context.scene.tool_settings.use_keyframe_insert_auto
            context.scene.tool_settings.use_keyframe_insert_auto = False
            
            # Set to pose mode if needed
            self.old_mode = context.mode
            obj = context.object
            if obj.type == 'ARMATURE' and self.old_mode != 'POSE':
                bpy.ops.object.mode_set(mode='POSE', toggle=False)
            
            from ..core.progress import Progress
            self._badge = Progress(context, total=max(1, total_animations - start_index),
                                   label='Importing animations', cancellable=True)
            self._badge_start = start_index
            self._badge.__enter__()

            # Start timer for processing animations (short interval avoids 100ms idle gaps per clip)
            self._timer = context.window_manager.event_timer_add(0.005, window=context.window)
            context.window_manager.modal_handler_add(self)
            return {'RUNNING_MODAL'}
        else:
            return {'FINISHED'}
    
    def import_next_animation(self, context):
        ssp = context.scene.sub_scene_properties
        total_animations = len(ssp.animation_import_files)
        
        if self.current_animation_index >= total_animations:
            # Import complete - only finish if we're still importing
            if self.is_importing:
                self.finish_import(context)
            return
        
        # Import a small time-bounded slice per timer tick so fast clips don't stall on UI redraws.
        deadline = time.perf_counter() + 0.05
        obj = context.object
        badge = getattr(self, '_badge', None)
        with _importing_anim_scope():
            while self.current_animation_index < total_animations:
                anim_item = ssp.animation_import_files[self.current_animation_index]
                self.progress_text = f"Importing: {anim_item.name}"
                self.progress = self.current_animation_index / total_animations
                if badge is not None:
                    badge.update(self.current_animation_index - self._badge_start, anim_item.name)

                if not Path(anim_item.path).exists():
                    self.report({"WARNING"}, f"Animation file not found: {anim_item.path}")
                else:
                    try:
                        import_animation_file(
                            context,
                            self,
                            obj,
                            anim_item.path,
                            self.include_transform,
                            self.include_material,
                            self.include_visibility,
                            self.first_frame,
                        )
                        self.imported_count += 1
                    except Exception as e:
                        self.report({"ERROR"}, f"Failed to import animation '{anim_item.name}': {str(e)}")

                self.current_animation_index += 1
                if time.perf_counter() >= deadline:
                    break

        # Force UI update once per slice
        for area in context.screen.areas:
            area.tag_redraw()
        if self.current_animation_index >= total_animations and self.is_importing:
            try:
                from . import motion_list_ui
                motion_list_ui.auto_sync_active_action(context)
            except Exception:
                pass
            self.finish_import(context)
    
    def _end_badge(self):
        badge = getattr(self, '_badge', None)
        if badge is not None:
            badge.__exit__(None, None, None)
            self._badge = None

    def cancel_import(self, context):
        self._end_badge()
        # Clean up
        if hasattr(self, '_timer'):
            context.window_manager.event_timer_remove(self._timer)
            delattr(self, '_timer')
        
        # Restore original mode
        obj = context.object
        if obj.type == 'ARMATURE' and self.old_mode != 'POSE':
            bpy.ops.object.mode_set(mode=self.old_mode, toggle=False)
        
        # Restore auto-keyframe setting
        context.scene.tool_settings.use_keyframe_insert_auto = self.use_keyframe_insert_auto
        
        # Mark as finished to prevent multiple reports
        self.is_importing = False
        
        # Report cancellation
        ssp = context.scene.sub_scene_properties
        total_animations = len(ssp.animation_import_files)
        self.report({"WARNING"}, f"Bulk import cancelled. Imported {self.imported_count}/{total_animations} animations")
        
        # Force UI update
        for area in context.screen.areas:
            area.tag_redraw()
    
    def finish_import(self, context):
        self._end_badge()
        # Clean up
        if hasattr(self, '_timer'):
            context.window_manager.event_timer_remove(self._timer)
            delattr(self, '_timer')
        
        # Restore original mode
        obj = context.object
        if obj.type == 'ARMATURE' and self.old_mode != 'POSE':
            bpy.ops.object.mode_set(mode=self.old_mode, toggle=False)
        
        # Restore auto-keyframe setting
        context.scene.tool_settings.use_keyframe_insert_auto = self.use_keyframe_insert_auto
        
        # Final progress update
        ssp = context.scene.sub_scene_properties
        total_animations = len(ssp.animation_import_files)
        self.progress = 1.0
        self.progress_text = f"Complete! Imported {self.imported_count}/{total_animations} animations"
        
        # Force final UI update
        for area in context.screen.areas:
            area.tag_redraw()
        
        # Mark as finished to prevent multiple reports
        self.is_importing = False
        
        self.report({"INFO"}, f"Successfully imported {self.imported_count}/{total_animations} animations")
        return {'FINISHED'}

class SUB_OP_import_selected_anim(bpy.types.Operator):
    bl_idname = 'sub.import_selected_anim'
    bl_label = 'Import Selected Animations'
    bl_description = 'Import every animation selected in the folder list'
    bl_options = {'UNDO'}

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
    first_blender_frame: IntProperty(
        name='Start Frame',
        description='What frame to start importing the track on',
        default=1,
    )
    use_debug_timer: BoolProperty(
        name='Debug timing stats',
        description='Print advance import timing info to the console',
        default=False,
    )

    @classmethod
    def poll(cls, context):
        obj: bpy.types.Object = context.object
        if obj is None:
            return False
        elif obj.type != 'ARMATURE' and obj.type != 'CAMERA':
            return False
        
        ssp = context.scene.sub_scene_properties
        return any(item.selected for item in ssp.animation_import_files)
    
    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        paths = [item.path for item in ssp.animation_import_files if item.selected]
        succeeded = []
        imported, failed = import_animation_paths(context, self, paths, succeeded)
        # Deselect what imported; anything that failed stays selected to retry.
        done = set(succeeded)
        for item in ssp.animation_import_files:
            if item.selected and item.path and Path(item.path).resolve() in done:
                item.selected = False
        if imported == 0:
            return {'CANCELLED'}
        message = f'Imported {imported} selected animation(s)'
        if failed:
            message += f'; {failed} failed'
        self.report({'WARNING'} if failed else {'INFO'}, message)
        return {'FINISHED'}


class SUB_OP_browse_raw_animation_folder(Operator):
    bl_idname = 'sub.browse_raw_animation_folder'
    bl_label = 'Browse Raw Animation Folder'
    bl_description = 'Choose a folder containing raw animation files'
    bl_options = {'UNDO'}

    directory: StringProperty(subtype="DIR_PATH")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE' and obj.select_get()

    def invoke(self, context, _event):
        ssp = context.scene.sub_scene_properties
        if ssp.raw_animation_import_folder_path:
            self.directory = ssp.raw_animation_import_folder_path
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        folder_path = refresh_raw_animation_import_list(ssp, self.directory)
        if folder_path and os.path.isdir(folder_path):
            count = len(ssp.raw_animation_import_files)
            self.report({'INFO'}, f'Found {count} raw animation(s) in: {folder_path}')
        elif folder_path:
            self.report({'INFO'}, f'Raw animation folder not found yet: {folder_path}')
        else:
            self.report({'INFO'}, 'No raw animation folder selected.')
        return {'FINISHED'}


class SUB_OP_import_raw_anim_file(Operator, ImportHelper):
    bl_idname = 'sub.import_raw_anim_file'
    bl_label = 'Import Raw Animation File'
    bl_description = 'Import a single .rawanim onto the selected armature'
    bl_options = {'UNDO'}

    filter_glob: StringProperty(default='*.rawanim', options={'HIDDEN'})
    filename_ext = '.rawanim'

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE' and obj.select_get()

    def invoke(self, context, event):
        ssp = context.scene.sub_scene_properties
        folder = get_raw_anim_import_directory(ssp)
        if folder and os.path.isdir(folder):
            self.filepath = os.path.join(folder, '')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        obj = context.active_object
        filepath = self.filepath
        if not filepath or not os.path.isfile(filepath):
            self.report({'ERROR'}, 'No raw animation file selected.')
            return {'CANCELLED'}
        if not filepath.lower().endswith(RAW_ANIM_EXTENSION):
            self.report({'ERROR'}, 'Selected file is not a .rawanim.')
            return {'CANCELLED'}
        use_keyframe_insert_auto = context.scene.tool_settings.use_keyframe_insert_auto
        context.scene.tool_settings.use_keyframe_insert_auto = False
        try:
            ok = import_animation_file(
                context, self, obj, filepath, True, False, False, 1
            )
        finally:
            context.scene.tool_settings.use_keyframe_insert_auto = use_keyframe_insert_auto
        if not ok:
            return {'CANCELLED'}
        folder = os.path.dirname(filepath)
        if folder:
            refresh_raw_animation_import_list(context.scene.sub_scene_properties, folder)
        self.report({'INFO'}, f"Imported raw animation: {os.path.basename(filepath)}")
        return {'FINISHED'}


class SUB_OP_refresh_raw_animation_list(Operator):
    bl_description = 'Scan the raw animation folder again and refresh its file list'
    bl_idname = 'sub.refresh_raw_animation_list'
    bl_label = 'Refresh Raw Animation List'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE' and obj.select_get()

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        folder_path = refresh_raw_animation_import_list(ssp)
        count = len(ssp.raw_animation_import_files)
        if folder_path:
            self.report({'INFO'}, f'Found {count} raw animation(s) in: {folder_path}')
        else:
            self.report({'INFO'}, 'No raw animation folder detected.')
        return {'FINISHED'}


class SUB_OP_import_selected_raw_anim(Operator):
    bl_description = 'Import checked raw animations from the file list onto the selected armature'
    bl_idname = 'sub.import_selected_raw_anim'
    bl_label = 'Import Selected Raw Animation'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != 'ARMATURE':
            return False
        ssp = context.scene.sub_scene_properties
        return (
            len(ssp.raw_animation_import_files) > 0
            and ssp.raw_animation_import_files_index < len(ssp.raw_animation_import_files)
        )

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        selected_anim = ssp.raw_animation_import_files[ssp.raw_animation_import_files_index]
        if not Path(selected_anim.path).exists():
            self.report({'ERROR'}, f"Raw animation file not found: {selected_anim.path}")
            return {'CANCELLED'}

        obj = context.active_object
        use_keyframe_insert_auto = context.scene.tool_settings.use_keyframe_insert_auto
        context.scene.tool_settings.use_keyframe_insert_auto = False
        import_animation_file(context, self, obj, selected_anim.path, True, False, False, 1)
        context.scene.tool_settings.use_keyframe_insert_auto = use_keyframe_insert_auto
        self.report({'INFO'}, f"Imported raw animation: {selected_anim.name}")
        return {'FINISHED'}


class SUB_OP_import_all_raw_anims(Operator):
    bl_description = 'Import all raw animations from the chosen folder onto the selected armature'
    bl_idname = 'sub.import_all_raw_anims'
    bl_label = 'Import All Raw Animations'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != 'ARMATURE':
            return False
        ssp = context.scene.sub_scene_properties
        return len(ssp.raw_animation_import_files) > 0

    def execute(self, context):
        ssp = context.scene.sub_scene_properties
        obj = context.active_object
        use_keyframe_insert_auto = context.scene.tool_settings.use_keyframe_insert_auto
        context.scene.tool_settings.use_keyframe_insert_auto = False

        imported_count = 0
        for anim_item in ssp.raw_animation_import_files:
            if not Path(anim_item.path).exists():
                self.report({'WARNING'}, f"Raw animation file not found: {anim_item.path}")
                continue
            try:
                import_animation_file(context, self, obj, anim_item.path, True, False, False, 1)
                imported_count += 1
            except Exception as exc:
                self.report({'ERROR'}, f"Failed to import raw animation '{anim_item.name}': {exc}")

        context.scene.tool_settings.use_keyframe_insert_auto = use_keyframe_insert_auto
        self.report({'INFO'}, f"Imported {imported_count}/{len(ssp.raw_animation_import_files)} raw animations")
        return {'FINISHED'}


def _import_data_overlay(context, filepath, start_frame):
    from .anim_data import mark_sap_sync_known
    obj = context.object
    action = _import_model_anim(context, filepath, False, True, True, start_frame, obj, data_only_layer=True)
    try:
        data_overlay.install(obj.data, action, start_frame)
    except Exception:
        if not action.users:
            bpy.data.actions.remove(action)
        raise
    mark_sap_sync_known(obj)


def _refresh_data_overlay(context):
    from ..viewport import smash_viewport
    context.scene.frame_set(context.scene.frame_current, subframe=context.scene.frame_subframe)
    smash_viewport.invalidate_animation_state()


class SUB_OP_import_animation_data_layer(Operator, ImportHelper):
    bl_idname = 'sub.import_animation_data_layer'
    bl_label = 'Import Material and Visibility Layer'
    bl_description = 'Add material and visibility animation from a file as a new layer'
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = '.nuanmb'
    filter_glob: StringProperty(default='*.nuanmb', options={'HIDDEN'})
    start_frame: IntProperty(name='Start Frame', default=1)

    @classmethod
    def poll(cls, context):
        obj = context.object
        return context.mode in {'OBJECT', 'POSE'} and obj is not None and obj.type == 'ARMATURE'

    def execute(self, context):
        try:
            _import_data_overlay(context, self.filepath, self.start_frame)
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        _refresh_data_overlay(context)
        return {'FINISHED'}


class SUB_OP_import_selected_data_overlays(Operator):
    bl_idname = 'sub.import_selected_data_overlays'
    bl_label = 'Import Selected as Layers'
    bl_description = 'Add each checked file as a separate material and visibility layer at the chosen frame'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return SUB_OP_import_animation_data_layer.poll(context)

    def execute(self, context):
        browser = animation_browser(context, True)
        imported = 0
        errors = []
        for item in browser.animation_import_files:
            if item.selected:
                try:
                    _import_data_overlay(context, item.path, browser.start_frame)
                    imported += 1
                except Exception as error:
                    errors.append(f'{item.name}: {error}')
        if errors:
            self.report({'WARNING'} if imported else {'ERROR'}, '\n'.join(errors))
        if not imported:
            return {'CANCELLED'}
        _refresh_data_overlay(context)
        self.report({'INFO'}, f'Imported {imported} material and visibility layer(s)')
        return {'FINISHED'}


class SUB_OP_remove_data_overlay(Operator):
    bl_idname = 'sub.remove_data_overlay'
    bl_label = 'Remove Material and Visibility Layer'
    bl_options = {'INTERNAL', 'UNDO'}

    track_name: StringProperty(options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        return SUB_OP_import_animation_data_layer.poll(context)

    def execute(self, context):
        if not data_overlay.remove(context.object.data, self.track_name):
            return {'CANCELLED'}
        _refresh_data_overlay(context)
        return {'FINISHED'}


class SUB_PT_import_anim(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Animation Importer'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        if context.mode == "POSE" or context.mode == "OBJECT":
            return True
        return False
    
    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        obj: bpy.types.Object = context.active_object
        ssp = context.scene.sub_scene_properties
        
        if obj is not None and obj.type == 'ARMATURE':
            from . import throw_preview
            throw_preview.draw(layout, obj)

        # Show browse button
        row = layout.row()
        if obj is None:
            row.label(text="Click on an Armature or Camera.")
        elif obj.select_get() is False:
            row.label(text="Click on an Armature or Camera.")
        elif obj.type == 'ARMATURE' or obj.type == 'CAMERA':
            row.operator(SUB_OP_import_anim.bl_idname, icon='IMPORT', text='Browse .NUANMB Files')
        else:
            row.label(text=f'The selected {obj.type.lower()} is not an armature or a camera.')
        if obj is not None and obj.select_get() and obj.type in {'ARMATURE', 'CAMERA'}:
            from .layers import data_layers
            data_layers.draw_layers_section(layout, context, obj, import_target=True)
            
        # Show animations from imported model
        if obj and obj.select_get() and (obj.type == 'ARMATURE' or obj.type == 'CAMERA'):
            # Add button to browse for an animation folder
            row = layout.row()
            row.operator(SUB_OP_select_animation_folder.bl_idname, icon='ZOOM_ALL', text='Add Animation Folder')
            
            if ssp.animation_import_folder_path or len(ssp.animation_import_folders) > 0:
                # Collapsible Related Animations section
                box = layout.box()
                header_row = box.row()
                header_row.prop(ssp, "related_animations_expanded", 
                               icon="TRIA_DOWN" if ssp.related_animations_expanded else "TRIA_RIGHT",
                               icon_only=True, emboss=False)
                header_row.label(text="Related Animations:")
                
                # Only show content if expanded
                if ssp.related_animations_expanded:
                    # Collapsible Import Options section
                    header_row = box.row()
                    header_row.prop(ssp, "import_options_expanded", 
                                   icon="TRIA_DOWN" if ssp.import_options_expanded else "TRIA_RIGHT",
                                   icon_only=True, emboss=False)
                    header_row.label(text="Import Options:")
                    
                    # Only show import options if expanded
                    if ssp.import_options_expanded:
                        row = box.row()
                        col = row.column()
                        col.prop(ssp, "anim_include_transform", text="Include Transform")
                        col.prop(ssp, "anim_include_material", text="Include Material")  
                        col.prop(ssp, "anim_include_visibility", text="Include Visibility")
                    
                    if ssp.animation_import_folder_path:
                        row = box.row()
                        row.menu(SUB_MT_animation_folders.bl_idname, text=f"Folder: {ssp.animation_import_folder_path}")
                    
                    row = box.row()
                    row.template_list(
                        "SUB_UL_animation_import_list",
                        "",
                        ssp,
                        "animation_import_files",
                        ssp,
                        "animation_import_files_index",
                        rows=5,
                    )

                    box.label(text="Drag checkboxes to include or exclude")
                    help_row = box.row()
                    help_row.scale_y = 0.8
                    help_row.label(text="Name: select  Ctrl: toggle  Shift: range", icon='INFO')

                    row = box.row(align=True)
                    op = row.operator(SUB_OP_select_all_animation_imports.bl_idname, text="Select All")
                    op.select = True
                    op = row.operator(SUB_OP_select_all_animation_imports.bl_idname, text="Deselect All")
                    op.select = False
                    
                    row = box.row()
                    row.scale_y = 1.0
                    selected_count = sum(1 for item in ssp.animation_import_files if item.selected)
                    row.operator(
                        SUB_OP_import_selected_anim.bl_idname,
                        icon='IMPORT',
                        text=f"Import Selected Animations ({selected_count})",
                    )
                    
                    # Add batch import button
                    row = box.row()
                    row.operator(SUB_OP_import_all_animations.bl_idname, text="Import All Animations")

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_PT_data_overlays(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_parent_id = 'SUB_PT_import_anim'
    bl_label = 'Material and Visibility Layers'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return SUB_OP_import_animation_data_layer.poll(context)

    def draw(self, context):
        layout = self.layout
        browser = animation_browser(context, True)
        layout.prop(browser, 'start_frame')
        op = layout.operator(SUB_OP_import_animation_data_layer.bl_idname, icon='IMPORT', text='Browse .NUANMB Files')
        op.start_frame = browser.start_frame
        op = layout.operator(SUB_OP_select_animation_folder.bl_idname, icon='FILE_FOLDER')
        op.overlay = True
        if browser.animation_import_folder_path:
            folder = Path(browser.animation_import_folder_path)
            layout.menu(SUB_MT_data_overlay_folders.bl_idname, text=folder.name or str(folder))
            layout.template_list(
                'SUB_UL_animation_import_list', 'data_overlays', browser, 'animation_import_files',
                browser, 'animation_import_files_index', rows=4)
            row = layout.row(align=True)
            for label, selected in (('Select All', True), ('Deselect All', False)):
                op = row.operator(SUB_OP_select_all_animation_imports.bl_idname, text=label)
                op.select = selected
                op.overlay = True
            row = layout.row()
            row.enabled = any(item.selected for item in browser.animation_import_files)
            row.operator(SUB_OP_import_selected_data_overlays.bl_idname, icon='IMPORT')
        tracks = data_overlay.overlay_tracks(context.object.data.animation_data)
        if tracks:
            box = layout.box()
            for track in reversed(tracks):
                row = box.row(align=True)
                row.prop(track, 'mute', text='', icon='HIDE_ON' if track.mute else 'HIDE_OFF', emboss=False)
                row.label(text=track.name.removeprefix(data_overlay.OVERLAY_PREFIX))
                op = row.operator(SUB_OP_remove_data_overlay.bl_idname, text='', icon='X')
                op.track_name = track.name


class SUB_PT_raw_animations(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Raw Animations'
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return context.mode in {"POSE", "OBJECT"}

    def draw(self, context):
        self.layout.use_property_decorate = False
        layout = self.layout
        layout.use_property_split = False
        ssp = context.scene.sub_scene_properties
        obj = context.active_object

        help_box = layout.box()
        help_box.label(text="What are Raw Animations?", icon='INFO')
        col = help_box.column(align=True)
        col.scale_y = 0.9
        col.label(text="Sparse .rawanim files for animator round-trips.")
        col.label(text="They keep pose/IK keys without baking every frame,")
        col.label(text="unlike game .nuanmb exports.")

        if obj is None or not obj.select_get() or obj.type != 'ARMATURE':
            layout.label(text="Select an armature to import or export raw anims.")
            return

        if (
            not ssp.raw_animation_import_folder_path
            and is_fighter_motion_body_path(ssp.animation_import_folder_path)
        ):
            schedule_raw_animation_list_refresh(context)

        import_box = layout.box()
        import_box.label(text="Import", icon='IMPORT')

        row = import_box.row()
        row.operator(
            SUB_OP_browse_raw_animation_folder.bl_idname,
            icon='ZOOM_ALL',
            text='Browse Raw Animation Folder',
        )
        row.operator(SUB_OP_refresh_raw_animation_list.bl_idname, icon='FILE_REFRESH', text='')

        row = import_box.row()
        row.operator(
            SUB_OP_import_raw_anim_file.bl_idname,
            icon='IMPORT',
            text='Import Raw Animation File',
        )

        display_raw_folder = get_raw_anim_import_directory(ssp)
        if display_raw_folder:
            row = import_box.row()
            row.label(text=f"Folder: {display_raw_folder}")

        if len(ssp.raw_animation_import_files) > 0:
            row = import_box.row()
            row.template_list(
                "SUB_UL_raw_animation_import_list",
                "",
                ssp,
                "raw_animation_import_files",
                ssp,
                "raw_animation_import_files_index",
                rows=3,
            )
            row = import_box.row()
            row.operator(
                SUB_OP_import_selected_raw_anim.bl_idname,
                text="Import Selected Raw Animation",
            )
            row = import_box.row()
            row.operator(
                SUB_OP_import_all_raw_anims.bl_idname,
                text="Import All Raw Animations",
            )
        elif display_raw_folder:
            row = import_box.row()
            row.label(text="No .rawanim files found in this folder.", icon='INFO')

        export_box = layout.box()
        export_box.label(text="Export", icon='EXPORT')
        export_box.prop(ssp, "anim_include_raw_animation", text="Include Raw with .NUANMB Export")
        row = export_box.row()
        row.scale_y = 1.0
        row.operator('sub.raw_anim_export', icon='EXPORT', text='Export Raw Animation')

    def draw_header_preset(self, context):
        from ..core.ui_help import draw_panel_help
        draw_panel_help(self.layout, self)


class SUB_OP_import_anim(Operator):
    bl_idname = 'sub.import_anim'
    bl_label = 'Import Animations'
    bl_description = 'Import one or more selected .nuanmb files'
    bl_options = {'UNDO'}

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
    first_blender_frame: IntProperty(
        name='Start Frame',
        description='What frame to start importing the track on',
        default=1,
    )
    use_debug_timer: BoolProperty(
        name='Debug timing stats',
        description='Print advance import timing info to the console',
        default=False,
    )

    filepath: StringProperty(subtype="FILE_PATH")
    directory: StringProperty(subtype="DIR_PATH")
    files: CollectionProperty(type=bpy.types.OperatorFileListElement)

    @classmethod
    def poll(cls, context):
        obj: bpy.types.Object = context.object
        if obj is None:
            return False
        elif obj.type != 'ARMATURE' and obj.type != 'CAMERA':
            return False
        return True
    
    def invoke(self, context, event):
        self.first_blender_frame = context.scene.frame_start
        last_directory = context.scene.sub_scene_properties.last_anim_import_dir
        if last_directory and os.path.isdir(last_directory):
            self.filepath = os.path.join(last_directory, '')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if self.files:
            folder = Path(self.directory or self.filepath).parent if not self.directory else Path(self.directory)
            paths = [folder / entry.name for entry in self.files]
        elif self.filepath and not Path(self.filepath).is_dir():
            paths = [Path(self.filepath)]
        else:
            paths = []
        invalid_paths = [path for path in paths if path.suffix.lower() != '.nuanmb']
        paths = [path for path in paths if path.suffix.lower() == '.nuanmb']
        if invalid_paths:
            self.report(
                {'WARNING'},
                f"Skipped {len(invalid_paths)} non-.nuanmb file(s); use Raw Animations for .rawanim files",
            )
        if not paths:
            self.report({"ERROR"}, "No animation files selected!")
            return {'CANCELLED'}
        imported, failed = import_animation_paths(context, self, paths)
        if imported == 0:
            return {'CANCELLED'}
        message = f'Imported {imported} animation(s)'
        if failed:
            message += f'; {failed} failed'
        self.report({'WARNING'} if failed else {'INFO'}, message)
        return {'FINISHED'}
  
def poll_cameras(self, obj):
    return obj.type == 'CAMERA'

# Smash is Y-up / X-major, Blender is Z-up / Y-major. These never change, so
# build them once instead of once per root-bone keyframe.
_Y_UP_TO_Z_UP = Matrix.Rotation(math.radians(90), 4, 'X')
_X_MAJOR_TO_Y_MAJOR = Matrix.Rotation(math.radians(-90), 4, 'Z')
_Q_X_MAJOR_TO_Y_MAJOR = np.array(_X_MAJOR_TO_Y_MAJOR.to_quaternion(), dtype=np.float64)


def hierarchy_order(bone, reordered):
        if bone not in reordered:
            reordered.append(bone)
        for child in bone.children:
            hierarchy_order(child, reordered)

def get_hierarchy_order(bone_list: list[bpy.types.PoseBone]) -> list[bpy.types.PoseBone]:
    bone_set = set(bone_list)
    children_by_parent: dict[bpy.types.PoseBone | None, list[bpy.types.PoseBone]] = {}
    for bone in bone_list:
        parent = bone.parent if bone.parent in bone_set else None
        children_by_parent.setdefault(parent, []).append(bone)
    ordered: list[bpy.types.PoseBone] = []
    roots = children_by_parent.get(None, ())
    # Match previous ordering: all roots first, then descendants depth-first per root.
    ordered.extend(roots)
    for root in roots:
        stack = list(reversed(children_by_parent.get(root, ())))
        while stack:
            curr = stack.pop()
            ordered.append(curr)
            kids = children_by_parent.get(curr)
            if kids:
                stack.extend(reversed(kids))
    return ordered

class BoneTranslationFCurves():
    # Keyframe values are stashed as one flat [frame, value, frame, value, ...]
    # list per channel, which is exactly what FCurve.foreach_set('co') wants.
    # Building per-keyframe pair lists and flattening them at the end allocated
    # millions of tiny lists on a full-length animation.
    def __init__(self, action, bone_name, values_length):
        self.data_path = f'pose.bones["{bone_name}"].location'
        self.x: bpy.types.FCurve = create_fcurve(action, 'OBJECT', self.data_path, 0, f'{bone_name}')
        self.y: bpy.types.FCurve = create_fcurve(action, 'OBJECT', self.data_path, 1, f'{bone_name}')
        self.z: bpy.types.FCurve = create_fcurve(action, 'OBJECT', self.data_path, 2, f'{bone_name}')
        self.values_length = values_length
        self.x_stashed_values = [0.0] * (values_length * 2)
        self.y_stashed_values = [0.0] * (values_length * 2)
        self.z_stashed_values = [0.0] * (values_length * 2)
    def get_translation_matrix(self, index: int):
        if index >= len(self.x.keyframe_points):
            index = 0
        offset = index * 2 + 1
        return Matrix.Translation([self.x_stashed_values[offset],
                                   self.y_stashed_values[offset],
                                   self.z_stashed_values[offset]])
    def stash_keyframe_set_from_vector(self, index, frame, translation_vector: Vector):
        x, y, z = translation_vector
        offset = index * 2
        xs = self.x_stashed_values
        ys = self.y_stashed_values
        zs = self.z_stashed_values
        xs[offset] = frame
        xs[offset + 1] = x
        ys[offset] = frame
        ys[offset + 1] = y
        zs[offset] = frame
        zs[offset + 1] = z
    def set_keyframe_values_from_stash(self):
        count = self.values_length
        self.x.keyframe_points.add(count=count)
        self.y.keyframe_points.add(count=count)
        self.z.keyframe_points.add(count=count)
        self.x.keyframe_points.foreach_set('co', self.x_stashed_values)
        self.y.keyframe_points.foreach_set('co', self.y_stashed_values)
        self.z.keyframe_points.foreach_set('co', self.z_stashed_values)

class BoneRotationFCurves():
    def __init__(self, action, base_data_path, bone_name, values_length):
        self.w: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.rotation_quaternion', 0, f'{bone_name}')
        self.x: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.rotation_quaternion', 1, f'{bone_name}')
        self.y: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.rotation_quaternion', 2, f'{bone_name}')
        self.z: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.rotation_quaternion', 3, f'{bone_name}')
        self.values_length = values_length
        self.w_stashed_values = [0.0] * (values_length * 2)
        self.x_stashed_values = [0.0] * (values_length * 2)
        self.y_stashed_values = [0.0] * (values_length * 2)
        self.z_stashed_values = [0.0] * (values_length * 2)
    def get_rotation_matrix(self, index: int):
        if index >= len(self.w.keyframe_points):
            index = 0
        offset = index * 2 + 1
        q = Quaternion([self.w_stashed_values[offset],
                        self.x_stashed_values[offset],
                        self.y_stashed_values[offset],
                        self.z_stashed_values[offset]])
        return Matrix.Rotation(q.angle, 4, q.axis)
    def stash_keyframe_values_from_quaternion(self, index, frame, quaternion: Quaternion):
        w, x, y, z = quaternion
        offset = index * 2
        ws = self.w_stashed_values
        xs = self.x_stashed_values
        ys = self.y_stashed_values
        zs = self.z_stashed_values
        ws[offset] = frame
        ws[offset + 1] = w
        xs[offset] = frame
        xs[offset + 1] = x
        ys[offset] = frame
        ys[offset + 1] = y
        zs[offset] = frame
        zs[offset + 1] = z
    def set_keyframe_values_from_stash(self):
        count = self.values_length
        self.w.keyframe_points.add(count=count)
        self.x.keyframe_points.add(count=count)
        self.y.keyframe_points.add(count=count)
        self.z.keyframe_points.add(count=count)
        self.w.keyframe_points.foreach_set('co', self.w_stashed_values)
        self.x.keyframe_points.foreach_set('co', self.x_stashed_values)
        self.y.keyframe_points.foreach_set('co', self.y_stashed_values)
        self.z.keyframe_points.foreach_set('co', self.z_stashed_values)

class BoneScaleFCurves():
    def __init__(self, action, base_data_path, bone_name, values_length):
        self.x: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.scale', 0, f'{bone_name}')
        self.y: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.scale', 1, f'{bone_name}')
        self.z: bpy.types.FCurve = create_fcurve(action, 'OBJECT', f'{base_data_path}.scale', 2, f'{bone_name}')
        self.values_length = values_length
        self.x_stashed_values = [0.0] * (values_length * 2)
        self.y_stashed_values = [0.0] * (values_length * 2)
        self.z_stashed_values = [0.0] * (values_length * 2)
    def get_scale_matrix(self, index: int):
        if index >= len(self.x.keyframe_points):
            index = 0
        offset = index * 2 + 1
        return Matrix.Diagonal([self.x_stashed_values[offset],
                                self.y_stashed_values[offset],
                                self.z_stashed_values[offset],
                                1.0])
    def stash_keyframe_set_from_vector(self, index, frame, scale_vector: Vector):
        x, y, z = scale_vector
        offset = index * 2
        xs = self.x_stashed_values
        ys = self.y_stashed_values
        zs = self.z_stashed_values
        xs[offset] = frame
        xs[offset + 1] = x
        ys[offset] = frame
        ys[offset + 1] = y
        zs[offset] = frame
        zs[offset + 1] = z
    def set_keyframe_values_from_stash(self):
        count = self.values_length
        self.x.keyframe_points.add(count=count)
        self.y.keyframe_points.add(count=count)
        self.z.keyframe_points.add(count=count)
        self.x.keyframe_points.foreach_set('co', self.x_stashed_values)
        self.y.keyframe_points.foreach_set('co', self.y_stashed_values)
        self.z.keyframe_points.foreach_set('co', self.z_stashed_values)

class BoneFCurves():
    def __init__(self, bone_name, action, values_length):
        self.bone_name: str = bone_name
        self.base_data_path: str = f'pose.bones["{bone_name}"]'
        self.translation = BoneTranslationFCurves(action, bone_name, values_length)
        self.rotation = BoneRotationFCurves(action, self.base_data_path, bone_name, values_length)
        self.scale = BoneScaleFCurves(action, self.base_data_path, bone_name, values_length)
    def get_matrix_basis(self, index):
        tm = self.translation.get_translation_matrix(index)
        rm = self.rotation.get_rotation_matrix(index)
        sm = self.scale.get_scale_matrix(index)
        return Matrix(tm @ rm @ sm)
    def stash_keyframe_set_from_matrix(self, index, frame, matrix: Matrix):
        t, r, s = matrix.decompose()
        self.translation.stash_keyframe_set_from_vector(index, frame, t)
        self.rotation.stash_keyframe_values_from_quaternion(index, frame, r)
        self.scale.stash_keyframe_set_from_vector(index, frame, s)
    def stash_keyframe_set_from_components(self, index, frame, t, r, s):
        self.translation.stash_keyframe_set_from_vector(index, frame, t)
        self.rotation.stash_keyframe_values_from_quaternion(index, frame, r)
        self.scale.stash_keyframe_set_from_vector(index, frame, s)
    def set_keyframe_values_from_stash(self):
        self.translation.set_keyframe_values_from_stash()
        self.rotation.set_keyframe_values_from_stash()
        self.scale.set_keyframe_values_from_stash()


def reset_bones_to_rest_pose(armature):
    """Reset all bones in the armature to their rest pose."""
    if armature.type != 'ARMATURE':
        return
    
    # Store current mode
    old_mode = bpy.context.mode
    
    # Switch to pose mode if needed
    if old_mode != 'POSE':
        bpy.ops.object.mode_set(mode='POSE', toggle=False)
    
    # Reset all bones to rest pose
    for bone in armature.pose.bones:
        bone.matrix_basis = Matrix.Identity(4)
    
    # Restore original mode
    if old_mode != 'POSE':
        bpy.ops.object.mode_set(mode=old_mode, toggle=False)


def remove_visibility_drivers(context):
    remove_visibility_drivers_for_armature(context.object)


def remove_visibility_drivers_for_armature(armature_object):
    if armature_object is None:
        return
    mesh_children = [child for child in armature_object.children if child.type == 'MESH']
    for mesh in mesh_children:
        if not mesh.animation_data:
            continue
        drivers = mesh.animation_data.drivers
        for driver in list(drivers):
            if driver.data_path in {'hide_viewport', 'hide_render'}:
                drivers.remove(driver)


# How close basis_constant @ M has to stay to what Blender itself produces before
# the shortcut is trusted. Blender keeps pose matrices in single precision, so a
# small residual is expected on deep bone chains; anything larger means the rig
# does not satisfy the assumption.
_BASIS_SHORTCUT_TOLERANCE = 1e-3


def _basis_constants(animated) -> dict | None:
    """Per-bone constant mapping an anim transform to a pose bone's matrix_basis.

    Blender composes a pose as ``pose = parent_pose @ offs_bone @ basis`` where
    ``offs_bone`` comes from the rest pose. The importer wants
    ``pose = parent_pose @ M``, so ``basis = offs_bone**-1 @ M`` and the parent's
    animated pose cancels out entirely. Probing each bone once with ``M`` set to
    the identity recovers ``offs_bone**-1``, after which every keyframe is a single
    matrix multiply instead of a write and two reads across the Blender API.

    That identity does not hold for bones that disable rotation inheritance or use
    a non-default inherit_scale, so each bone is checked against Blender's own
    answer and None is returned if any bone disagrees, leaving the caller on the
    original path.
    """
    constants = {}
    for bone, _values, _count, _parent_values, _flags, _fcurves, parent in animated:
        if parent is None:
            bone.matrix = Matrix.Identity(4)
        else:
            bone.matrix = parent.matrix
        constants[bone] = bone.matrix_basis.copy()

    # Verify with a transform that exercises rotation, translation and scale
    # rather than the identity the constants were read from.
    probe = Matrix.Translation((0.25, -0.5, 0.75)) @ Matrix.Rotation(0.7, 4, 'Y') @ Matrix.Diagonal((1.3, 0.8, 1.1, 1.0))
    for bone, _values, _count, _parent_values, _flags, _fcurves, parent in animated:
        if parent is None:
            bone.matrix = probe
        else:
            bone.matrix = parent.matrix @ probe
        expected = bone.matrix_basis
        predicted = constants[bone] @ probe
        for row in range(4):
            for column in range(4):
                if abs(expected[row][column] - predicted[row][column]) > _BASIS_SHORTCUT_TOLERANCE:
                    return None

    return constants


def _qmul_left_np(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    """Multiply constant WXYZ quaternion q1 (4,) by array q2 (N, 4)."""
    w1, x1, y1, z1 = q1
    w2, x2, y2, z2 = q2[:, 0], q2[:, 1], q2[:, 2], q2[:, 3]
    out = np.empty_like(q2)
    out[:, 0] = w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2
    out[:, 1] = w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2
    out[:, 2] = w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2
    out[:, 3] = w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2
    return out


def _qmul_right_np(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    """Multiply array q1 (N, 4) by constant WXYZ quaternion q2 (4,)."""
    w1, x1, y1, z1 = q1[:, 0], q1[:, 1], q1[:, 2], q1[:, 3]
    w2, x2, y2, z2 = q2
    out = np.empty_like(q1)
    out[:, 0] = w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2
    out[:, 1] = w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2
    out[:, 2] = w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2
    out[:, 3] = w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2
    return out


def _is_rigid_matrix(m: Matrix) -> bool:
    s = m.to_scale()
    return (
        abs(s[0] - 1.0) <= 1e-4
        and abs(s[1] - 1.0) <= 1e-4
        and abs(s[2] - 1.0) <= 1e-4
        and m.determinant() > 0.0
    )


def _analytical_basis_constants(animated) -> dict | None:
    """Compute per-bone offs_bone**-1 directly from rest-pose Bone.matrix_local.

    Avoids touching pose_bone.matrix or resetting the armature when every
    animated bone uses standard Blender transform inheritance (the common case).
    Returns None if any bone uses non-standard inheritance or a singular rest matrix.
    """
    constants = {}
    for bone, _values, _count, _parent_values, _flags, _parent in animated:
        rest = bone.bone
        if (
            not rest.use_inherit_rotation
            or rest.inherit_scale != 'FULL'
            or not rest.use_local_location
        ):
            return None
        try:
            inv_local = rest.matrix_local.inverted()
        except ValueError:
            return None
        if bone.parent is None:
            bc = inv_local
        else:
            bc = inv_local @ bone.parent.bone.matrix_local
        if not _is_rigid_matrix(bc):
            return None
        constants[bone] = bc
    return constants


def _write_vector_fcurves(new_fc, data_path: str, group_name: str, frames: np.ndarray,
                          values_2d: np.ndarray, channels: int, co_buf: np.ndarray):
    count = len(frames)
    for idx in range(channels):
        fc = new_fc(data_path, index=idx, action_group=group_name)
        fc.keyframe_points.add(count=count)
        co_buf[:, 1] = values_2d[:, idx]
        fc.keyframe_points.foreach_set('co', co_buf.ravel())


def _import_transforms_vectorized(animated, basis_constants, bone_action, frame_start: int,
                                  frame_count: int) -> None:
    new_fc = make_fcurve_creator(bone_action, id_type='OBJECT')
    frames_cache: dict[int, tuple[np.ndarray, np.ndarray]] = {}

    def get_frame_bufs(n: int):
        entry = frames_cache.get(n)
        if entry is None:
            fr = np.arange(frame_start, frame_start + n, dtype=np.float32)
            buf = np.empty((n, 2), dtype=np.float32)
            buf[:, 0] = fr
            entry = (fr, buf)
            frames_cache[n] = entry
        return entry

    for bone, values, value_count, parent_values, flags, parent in animated:
        n = min(value_count, frame_count)
        if n <= 0:
            continue
        frames, co_buf = get_frame_bufs(n)
        bc = basis_constants[bone]
        bone_name = bone.name
        base_path = f'pose.bones["{bone_name}"]'
        sub_values = values if n == value_count else values[:n]

        # Extract raw arrays once across the PyO3 boundary.
        need_t = not flags.override_translation
        need_r = parent is None or not flags.override_rotation
        need_s = parent is None or not flags.override_scale

        # Check whether we can take the shear-free vectorized fast path.
        use_exact_4x4 = False
        p_scale_uniform = None
        if parent_values is not None and len(parent_values) > 0:
            p_len = len(parent_values)
            if p_len == 1:
                ps0 = parent_values[0].scale
                if abs(ps0[0] - ps0[1]) <= 1e-6 and abs(ps0[0] - ps0[2]) <= 1e-6 and ps0[0] > 0.0:
                    p_scale_uniform = np.full((n, 1), 1.0 / ps0[0], dtype=np.float64)
                else:
                    use_exact_4x4 = True
            else:
                ps_arr = np.array(
                    [parent_values[i if i < p_len else 0].scale for i in range(n)],
                    dtype=np.float64,
                )
                if (
                    np.all(ps_arr > 0.0)
                    and np.all(np.abs(ps_arr[:, 0] - ps_arr[:, 1]) <= 1e-6)
                    and np.all(np.abs(ps_arr[:, 0] - ps_arr[:, 2]) <= 1e-6)
                ):
                    p_scale_uniform = (1.0 / ps_arr[:, 0:1])
                else:
                    use_exact_4x4 = True

        s_raw = None
        if not use_exact_4x4 and (need_s or need_r):
            s_raw = np.array([v.scale for v in sub_values], dtype=np.float64)
            if np.any(s_raw <= 0.0):
                use_exact_4x4 = True

        if not use_exact_4x4 and not _is_rigid_matrix(bc):
            use_exact_4x4 = True

        if use_exact_4x4:
            t_out = np.empty((n, 3), dtype=np.float64) if need_t else None
            r_out = np.empty((n, 4), dtype=np.float64)
            s_out = np.empty((n, 3), dtype=np.float64)
            for idx in range(n):
                raw_matrix = get_raw_matrix(sub_values[idx], parent_values, idx)
                if parent is None:
                    mb = bc @ _Y_UP_TO_Z_UP @ raw_matrix @ _X_MAJOR_TO_Y_MAJOR
                    tv, rq, sv = mb.decompose()
                else:
                    mb = bc @ get_blender_transform(raw_matrix).transposed()
                    tv, rq, sv = apply_transform_flags_components(mb, flags)
                if t_out is not None:
                    t_out[idx] = tv
                r_out[idx] = rq
                s_out[idx] = sv
        else:
            if parent is None:
                A = bc @ _Y_UP_TO_Z_UP
                if need_t:
                    t_raw = np.array([v.translation for v in sub_values], dtype=np.float64)
                    Ra = np.array(A.to_3x3(), dtype=np.float64)
                    ta = np.array(A.to_translation(), dtype=np.float64)
                    t_out = t_raw @ Ra.T + ta
                else:
                    t_out = None
                r_raw = np.array([v.rotation for v in sub_values], dtype=np.float64)
                q_in = np.empty((n, 4), dtype=np.float64)
                q_in[:, 0] = r_raw[:, 3]
                q_in[:, 1] = r_raw[:, 0]
                q_in[:, 2] = r_raw[:, 1]
                q_in[:, 3] = r_raw[:, 2]
                qa = np.array(A.to_quaternion(), dtype=np.float64)
                r_out = _qmul_right_np(_qmul_left_np(qa, q_in), _Q_X_MAJOR_TO_Y_MAJOR)
                norms = np.linalg.norm(r_out, axis=1, keepdims=True)
                norms[norms == 0.0] = 1.0
                r_out /= norms
                s_out = np.empty((n, 3), dtype=np.float64)
                s_out[:, 0] = s_raw[:, 1]
                s_out[:, 1] = s_raw[:, 0]
                s_out[:, 2] = s_raw[:, 2]
                if p_scale_uniform is not None:
                    s_out *= p_scale_uniform
            else:
                if need_t:
                    t_raw = np.array([v.translation for v in sub_values], dtype=np.float64)
                    Rc = np.array(bc.to_3x3(), dtype=np.float64)
                    tc = np.array(bc.to_translation(), dtype=np.float64)
                    t_prime = np.empty((n, 3), dtype=np.float64)
                    t_prime[:, 0] = -t_raw[:, 1]
                    t_prime[:, 1] = t_raw[:, 0]
                    t_prime[:, 2] = t_raw[:, 2]
                    t_out = t_prime @ Rc.T + tc
                else:
                    t_out = None
                if need_r:
                    r_raw = np.array([v.rotation for v in sub_values], dtype=np.float64)
                    q_prime = np.empty((n, 4), dtype=np.float64)
                    q_prime[:, 0] = r_raw[:, 3]
                    q_prime[:, 1] = -r_raw[:, 1]
                    q_prime[:, 2] = r_raw[:, 0]
                    q_prime[:, 3] = r_raw[:, 2]
                    qc = np.array(bc.to_quaternion(), dtype=np.float64)
                    r_out = _qmul_left_np(qc, q_prime)
                    norms = np.linalg.norm(r_out, axis=1, keepdims=True)
                    norms[norms == 0.0] = 1.0
                    r_out /= norms
                else:
                    r_out = np.zeros((n, 4), dtype=np.float64)
                    r_out[:, 0] = 1.0
                if need_s:
                    s_out = np.empty((n, 3), dtype=np.float64)
                    s_out[:, 0] = s_raw[:, 1]
                    s_out[:, 1] = s_raw[:, 0]
                    s_out[:, 2] = s_raw[:, 2]
                    if p_scale_uniform is not None:
                        s_out *= p_scale_uniform
                else:
                    s_out = np.ones((n, 3), dtype=np.float64)

        if t_out is not None:
            _write_vector_fcurves(new_fc, f'{base_path}.location', bone_name, frames, t_out, 3, co_buf)
        _write_vector_fcurves(new_fc, f'{base_path}.rotation_quaternion', bone_name, frames, r_out, 4, co_buf)
        _write_vector_fcurves(new_fc, f'{base_path}.scale', bone_name, frames, s_out, 3, co_buf)


def import_model_anim(context, filepath, include_transform_track, include_material_track,
                      include_visibility_track, first_blender_frame, armature_object=None):
    from ..rig.rig_import_match import import_with_matching
    return import_with_matching(
        _import_model_anim, context, filepath, include_transform_track,
        include_material_track, include_visibility_track, first_blender_frame,
        armature_object,
    )


def _import_model_anim(context: bpy.types.Context, filepath: str,
                      include_transform_track, include_material_track,
                      include_visibility_track, first_blender_frame,
                      armature_object: bpy.types.Object | None = None, *, data_only_layer=False):
    # Load the anim data first with ssbh_data_py since blender setup relies on data from it
    ssbh_anim_data = ssbh_data_py.anim_data.read_anim(filepath)
    name_to_group_dict = {group.group_type.name: group for group in ssbh_anim_data.groups}
    if data_only_layer and not any(
        group.nodes for name, group in name_to_group_dict.items() if name in {'Visibility', 'Material'}
    ):
        raise ValueError('The animation has no material or visibility tracks')
    # Blender Action setup
    arma: bpy.types.Object = armature_object or context.object
    if arma is None or arma.type != 'ARMATURE':
        raise ValueError("import_model_anim requires an armature object")
    if context.view_layer.objects.active != arma:
        for scene_obj in context.view_layer.objects:
            scene_obj.select_set(scene_obj == arma)
        context.view_layer.objects.active = arma
    if not data_only_layer and arma.animation_data is None: # For the bones
        arma.animation_data_create()
    if not data_only_layer:
        data_anim = arma.data.animation_data_create()
        if data_anim.use_tweak_mode:
            data_anim.use_tweak_mode = False

    action_name = format_animation_name_on_import(Path(filepath).stem, '.nuanmb', context)
    bone_action = None if data_only_layer else bpy.data.actions.new(action_name)
    sap_name = action_name if data_only_layer else f"{arma.name} {bone_action.name} SAP Data"
    sap_action = bpy.data.actions.new(sap_name)
    try:
        source_path = str(Path(filepath).resolve())
    except OSError:
        source_path = filepath
    sap_action["sub_anim_source_path"] = source_path
    ensure_action_slot(sap_action, arma.data)
    if bone_action is not None:
        bone_action["sub_anim_source_path"] = source_path
        ensure_action_slot(bone_action, arma)
        assign_action(arma.animation_data, bone_action)

    # Blender frame range setup
    scene = context.scene
    # Ensure we're using integers for frame calculation
    frame_count = int(ssbh_anim_data.final_frame_index + 1)
    if data_only_layer:
        sap_action.use_frame_range = True
        sap_action.frame_start = first_blender_frame
        sap_action.frame_end = first_blender_frame + max(frame_count - 1, 0.1)
    else:
        scene.frame_start = first_blender_frame
        scene.frame_end = scene.frame_start + frame_count - 1
    # Transform group import stuff
    transform_group = name_to_group_dict.get('Transform') if include_transform_track else None
    if transform_group:
        bones: list[bpy.types.PoseBone] = arma.pose.bones
        bone_to_node = {bones[n.name]:n for n in transform_group.nodes if n.name in bones}
        reordered: list[bpy.types.PoseBone] = get_hierarchy_order(list(bones)) # Do this to gaurantee we never process a child before its parent

        # Hoist everything that doesn't change per frame out of the inner loop.
        # `node.tracks[0].values` crosses the ssbh_data_py boundary on every access,
        # and this loop runs once per animated bone per frame.
        animated_meta: list[tuple] = []
        for bone in reordered:
            node = bone_to_node.get(bone)
            # Some bones may not be animated, but their children may be.
            if node is None:
                continue
            track = node.tracks[0]
            values = track.values
            flags = track.transform_flags
            parent_values = None
            if track.compensate_scale and bone.parent is not None:
                parent_node = bone_to_node.get(bone.parent)
                if parent_node is not None:
                    parent_values = parent_node.tracks[0].values
            animated_meta.append((
                bone,
                values,
                len(values),
                parent_values,
                flags,
                bone.parent,
            ))

        basis_constants = _analytical_basis_constants(animated_meta)

        if basis_constants is not None:
            _import_transforms_vectorized(
                animated_meta, basis_constants, bone_action,
                scene.frame_start, frame_count,
            )
        else:
            # Non-standard bone inheritance or singular rest matrix: probe Blender directly.
            bone_to_fcurves = {
                b: BoneFCurves(b.name, bone_action, len(n.tracks[0].values))
                for b, n in bone_to_node.items()
            }
            animated = [
                (bone, values, value_count, parent_values, flags, bone_to_fcurves[bone], parent)
                for bone, values, value_count, parent_values, flags, parent in animated_meta
            ]
            reset_bones_to_rest_pose(arma)
            probed_constants = _basis_constants(animated)

            if probed_constants is None:
                # Rest-pose shortcut rejected for this rig; drive the pose through
                # Blender one bone-frame at a time as before.
                for index, frame in enumerate(range(scene.frame_start, scene.frame_end + 1)): # +1 because range() excludes the final value
                    for bone, values, value_count, parent_values, flags, bone_fcurves, parent in animated:
                        # Bones either have a value on the first frame or every frame.
                        if index >= value_count:
                            continue

                        raw_matrix = get_raw_matrix(values[index], parent_values, index)

                        if parent is None:
                            # The root bone
                            bone.matrix = _Y_UP_TO_Z_UP @ raw_matrix @ _X_MAJOR_TO_Y_MAJOR

                            bone_fcurves.stash_keyframe_set_from_matrix(index, frame, bone.matrix_basis)
                        else:
                            # The anim transform is relative to the parent bone's animated world transform.
                            bone.matrix = parent.matrix @ get_blender_transform(raw_matrix).transposed()

                            matrix_basis = apply_transform_flags(bone.matrix_basis, flags)

                            bone_fcurves.stash_keyframe_set_from_matrix(index, frame, matrix_basis)
                for bone, bone_fcurves in bone_to_fcurves.items():
                    bone_fcurves.set_keyframe_values_from_stash()
                from .fcurve_compat import get_all_action_fcurves, remove_fcurve
                no_location = {b.path_from_id('location') for b, n in bone_to_node.items()
                               if n.tracks[0].transform_flags.override_translation}
                if no_location:
                    for fc in list(get_all_action_fcurves(bone_action)):
                        if fc.data_path in no_location:
                            remove_fcurve(bone_action, fc)
            else:
                # Probed constants succeeded: reuse vectorized importer (and discard temporary BoneFCurves).
                from .fcurve_compat import get_all_action_fcurves, remove_fcurve
                for fc in list(get_all_action_fcurves(bone_action)):
                    remove_fcurve(bone_action, fc)
                _import_transforms_vectorized(
                    animated_meta, probed_constants, bone_action,
                    scene.frame_start, frame_count,
                )
                reset_bones_to_rest_pose(arma)

        # Sparse, translation-free exports must stay sparse after rig matching.
        bone_action['sub_sparse_transform_import'] = bool(bone_to_node) and all(
            n.tracks[0].transform_flags.override_translation
            and all(all(v == 0.0 for v in value.translation) for value in n.tracks[0].values)
            for n in bone_to_node.values())


    visibility_group = name_to_group_dict.get('Visibility') if include_visibility_track else None
    material_group = name_to_group_dict.get('Material') if include_material_track else None
    visibility_tracks = (
        merge_imported_visibility_nodes(arma, visibility_group.nodes)
        if visibility_group
        else []
    )

    if visibility_group:
        sap: SUB_PG_sub_anim_data = arma.data.sub_anim_properties
        entries_by_case = {entry.name.casefold(): entry for entry in sap.vis_track_entries}
        for track_name, _values in visibility_tracks:
            sub_vis_track_entry = entries_by_case.get(track_name.casefold())
            if sub_vis_track_entry is None:
                sub_vis_track_entry = sap.vis_track_entries.add()
                sub_vis_track_entry.name = track_name
                entries_by_case[track_name.casefold()] = sub_vis_track_entry

    # Material group import stuff
    if material_group:
        sap: SUB_PG_sub_anim_data = arma.data.sub_anim_properties
        # Initial Setup
        for node in material_group.nodes:
            mat_track: SUB_PG_mat_track = sap.mat_tracks.get(node.name)
            if mat_track is None:
                mat_track = sap.mat_tracks.add()
                mat_track.name = node.name
            for track in node.tracks:
                prop: SUB_PG_mat_track_property = mat_track.properties.get(track.name)
                if prop is None:
                    prop = mat_track.properties.add()
                    prop.name = track.name
                prop.name = track.name
                if 'CustomBoolean' in track.name:
                    prop.sub_type = 'BOOL'
                elif 'CustomFloat' in track.name:
                    prop.sub_type = 'FLOAT'
                elif 'CustomVector' in track.name:
                    prop.sub_type = 'VECTOR'
                elif 'PatternIndex' in track.name:
                    prop.sub_type = 'PATTERN'
                elif 'Texture' in track.name:
                    prop.sub_type = 'TEXTURE'
                elif track.name == 'DiffuseUVTransform':
                    prop.sub_type = 'DIFFUSE_UV'
                else:
                    raise TypeError(f'Unsupported track name {track.name}')

    # Bind the SAP action before writing visibility/material keys so Blender 5
    # routes keyframe_insert/create_fcurve to the correct action slot.
    if not data_only_layer and (visibility_group or material_group):
        assign_action(arma.data.animation_data, sap_action)

    sap_new_fc = make_fcurve_creator(sap_action, id_type='ARMATURE') if (visibility_group or material_group) else None

    if visibility_group:
        from .fcurve_compat import _keyframe_enum_value
        const_interp = _keyframe_enum_value('interpolation', 'CONSTANT')
        sap = arma.data.sub_anim_properties
        entry_indices_by_case = {
            entry.name.casefold(): index
            for index, entry in enumerate(sap.vis_track_entries)
        }
        vis_start_frame = first_blender_frame if data_only_layer else scene.frame_start
        for track_name, values in visibility_tracks:
            entry_index = entry_indices_by_case.get(track_name.casefold(), -1)
            if entry_index < 0:
                continue
            data_path = f'sub_anim_properties.vis_track_entries[{entry_index}].value'
            flat_co = []
            previous = None
            for index, value in enumerate(values):
                bool_value = bool(value)
                if bool_value != previous:
                    flat_co.append(float(vis_start_frame + index))
                    flat_co.append(1.0 if bool_value else 0.0)
                    previous = bool_value
            if not data_only_layer and previous is not None:
                sap.vis_track_entries[entry_index].value = previous
            if not flat_co and not data_only_layer:
                continue
            curve = sap_new_fc(data_path, index=0, action_group='Visibility')
            n_keys = len(flat_co) // 2
            if n_keys:
                curve.keyframe_points.add(count=n_keys)
                curve.keyframe_points.foreach_set('co', flat_co)
                if const_interp is not None:
                    curve.keyframe_points.foreach_set('interpolation', [const_interp] * n_keys)
                else:
                    for key in curve.keyframe_points:
                        key.interpolation = 'CONSTANT'
            curve.update_autoflags(arma.data)
            style_visibility_fcurve(curve)
            curve.update()

    if material_group:
        sap = arma.data.sub_anim_properties
        mat_track_indices = {mt.name: idx for idx, mt in enumerate(sap.mat_tracks)}
        mat_frames_cache: dict[int, np.ndarray] = {}

        def write_mat_curve(data_path: str, group_name: str, vals_1d, index: int = 0, autoflags: bool = False):
            count = len(vals_1d)
            fcurve = sap_new_fc(data_path, index=index, action_group=group_name)
            if count:
                co = mat_frames_cache.get(count)
                if co is None:
                    co = np.empty((count, 2), dtype=np.float32)
                    co[:, 0] = np.arange(first_blender_frame, first_blender_frame + count, dtype=np.float32)
                    mat_frames_cache[count] = co
                co[:, 1] = vals_1d
                fcurve.keyframe_points.add(count=count)
                fcurve.keyframe_points.foreach_set('co', co.ravel())
            if autoflags:
                fcurve.update_autoflags(arma.data)
            style_material_fcurve(fcurve)
            fcurve.update()

        for node in material_group.nodes:
            mat_track_index = mat_track_indices.get(node.name)
            if mat_track_index is None:
                continue
            mat_track = sap.mat_tracks[mat_track_index]
            prop_indices = {p.name: idx for idx, p in enumerate(mat_track.properties)}
            group_name = f'Material ({mat_track.name})'
            for track in node.tracks:
                prop_index = prop_indices.get(track.name)
                if prop_index is None:
                    continue
                prop = mat_track.properties[prop_index]
                values = track.values
                if prop.sub_type == 'VECTOR':
                    data_path = f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_vector'
                    arr = np.asarray(values, dtype=np.float64)
                    for ch in (0, 1, 2, 3):
                        write_mat_curve(data_path, group_name, arr[:, ch] if len(arr) else (), index=ch)
                elif prop.sub_type == 'FLOAT':
                    data_path = f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_float'
                    write_mat_curve(data_path, group_name, values)
                elif prop.sub_type == 'BOOL':
                    data_path = f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_bool'
                    write_mat_curve(data_path, group_name, [1.0 if v else 0.0 for v in values], autoflags=True)
                elif prop.sub_type == 'PATTERN':
                    data_path = f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].pattern_index'
                    write_mat_curve(data_path, group_name, values, autoflags=True)
                elif prop.sub_type == 'TEXTURE':
                    data_path = f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].texture_transform'
                    channels = (
                        [u.scale_u for u in values],
                        [u.scale_v for u in values],
                        [u.rotation for u in values],
                        [u.translate_u for u in values],
                        [u.translate_v for u in values],
                    )
                    for ch, ch_vals in enumerate(channels):
                        write_mat_curve(data_path, group_name, ch_vals, index=ch)
                elif prop.sub_type == 'DIFFUSE_UV':
                    # TODO: implement support for diffuse UV transforms
                    pass

    if visibility_group:
        setup_visibility_drivers(arma)
    if material_group:
        setup_material_drivers(arma)
        collapse_material_groups(sap_action)

    if data_only_layer:
        from .fcurve_compat import get_all_action_fcurves
        if not get_all_action_fcurves(sap_action, 'ARMATURE'):
            bpy.data.actions.remove(sap_action)
            raise ValueError('The animation has no usable material or visibility tracks')
        return sap_action

    # Assign actions (and slots on Blender 4.4+ / 5.x).
    assign_action(arma.animation_data, bone_action)
    from .layers.anim_layers_compat import in_plain_scope
    if in_plain_scope(arma):
        assign_action(arma.data.animation_data, sap_action)
    else:
        data_overlay.set_base_action(arma.data.animation_data, sap_action)

    from .anim_data import mark_sap_sync_known
    mark_sap_sync_known(arma)
    try:
        from ..rig.facial.eye_rig import ensure_eye_live_preview
        ensure_eye_live_preview(scene)
    except Exception:
        pass
    # Solid view: faces must keep armature deform after vis tracks load
    try:
        from ..viewport.smash_viewport import heal_solid_view_deform_after_anim
        heal_solid_view_deform_after_anim()
    except Exception:
        pass


def get_raw_matrix(value, parent_values, index: int) -> Matrix:
    """Build the Smash-space matrix for one transform track value.

    `parent_values` is the parent bone's track values when scale compensation
    applies and None otherwise, so the common no-compensation path skips both
    the lookup and an identity matrix multiply.
    """
    translation = value.translation
    rotation = value.rotation
    scale = value.scale

    tm = Matrix.Translation(translation)
    qr = Quaternion([rotation[3], rotation[0], rotation[1], rotation[2]])
    rm = Matrix.Rotation(qr.angle, 4, qr.axis)
    # Blender doesn't have this built in for some reason.
    scale_matrix = Matrix.Diagonal((scale[0], scale[1], scale[2], 1.0))

    if parent_values is None:
        return tm @ rm @ scale_matrix

    scale_compensation = get_scale_compensation(parent_values, index)
    return tm @ scale_compensation @ rm @ scale_matrix


def get_scale_compensation(parent_values, frame):
    # Scale compensation "compensates" the effect of the immediate parent's scale.
    try:
        # The parent may not have the same frame count.
        # Handle the case where the parent has only one frame.
        if frame >= len(parent_values):
            parent_scale = parent_values[0].scale
        else:
            parent_scale = parent_values[frame].scale
        return Matrix.Diagonal((1.0 / parent_scale[0], 1.0 / parent_scale[1], 1.0 / parent_scale[2], 1.0))
    except IndexError:
        # TODO: Handle the case when the parent has no animation track?
        return Matrix.Identity(4)


def apply_transform_flags(matrix_basis: Matrix, transform_flags: ssbh_data_py.anim_data.TransformFlags):
    mbtv, mbrq, mbsv = apply_transform_flags_components(matrix_basis, transform_flags)

    mbtm = Matrix.Translation(mbtv)
    mbrm = Matrix.Rotation(mbrq.angle, 4, mbrq.axis)
    mbsm = Matrix.Diagonal((mbsv[0], mbsv[1], mbsv[2], 1.0))

    return mbtm @ mbrm @ mbsm


def apply_transform_flags_components(matrix_basis: Matrix, transform_flags: ssbh_data_py.anim_data.TransformFlags):
    """The translation / rotation / scale the f-curves want, without the round trip.

    The caller only ever needs these three components, so recomposing them into a
    matrix here just to decompose it again on the way into the keyframe stash is
    wasted work on every bone of every frame.
    """
    # Some tracks override parts of the anim transform.
    # This allows bones like swing bones to be animated in other ways.
    mbtv, mbrq, mbsv = matrix_basis.decompose()

    if transform_flags.override_translation:
        mbtv = Vector((0.0, 0.0, 0.0))
    if transform_flags.override_rotation:
        mbrq = Quaternion([1,0,0,0])
    if transform_flags.override_scale:
        mbsv = Vector((1.0, 1.0, 1.0))

    return mbtv, mbrq, mbsv


def keyframe_insert_camera_locrotscale(camera, frame):
    for parameter in ['location', 'rotation_quaternion', 'scale']:
        camera.keyframe_insert(
            data_path=f'{parameter}',
            frame=frame,
            group='Transform',
            #options={'INSERTKEY_NEEDED'}, started causing errors errors in 4.1
        ) 

def uvtransform_to_list(uvtransform) -> list[float]:
    scale_u = uvtransform.scale_u
    scale_v = uvtransform.scale_v
    rotation = uvtransform.rotation
    translate_u = uvtransform.translate_u
    translate_v = uvtransform.translate_v
    return [scale_u, scale_v, rotation, translate_u, translate_v]

def setup_material_drivers(arma: bpy.types.Object):
    from ..model.export_model import trim_name
    sub_anim_data: SUB_PG_sub_anim_data = arma.data.sub_anim_properties
    mesh_children = [child for child in arma.children if child.type == 'MESH']
    materials: set[Material] = {material_slot.material for mesh in mesh_children for material_slot in mesh.material_slots if material_slot.material and material_slot.material.node_tree}
    trimmed_material_name_to_material: dict[str, Material] = {trim_name(material.name) : material for material in materials}
    
    for track_index, mat_track in enumerate(sub_anim_data.mat_tracks):
        for property_index, mat_track_property in enumerate(mat_track.properties):
            if mat_track_property.sub_type == 'VECTOR':
                for axis_index, axis in enumerate(['X', 'Y', 'Z', 'W']):
                    material = trimmed_material_name_to_material.get(mat_track.name)
                    if material is None:
                        continue
                    value_node: bpy.types.ShaderNodeValue = material.node_tree.nodes.get(f"{mat_track_property.name}_{axis}")
                    if value_node is None:
                        continue
                    # Remove Existing Driver
                    value_node.outputs[0].driver_remove('default_value')
                    # Setup Driver
                    driver_fcurve: bpy.types.FCurve = value_node.outputs[0].driver_add('default_value')
                    var = driver_fcurve.driver.variables.new()
                    var.name = "var"
                    target = var.targets[0]
                    target.id_type = 'ARMATURE'
                    target.id = arma.data
                    target.data_path = f'sub_anim_properties.mat_tracks[{track_index}].properties[{property_index}].custom_vector[{axis_index}]'
                    driver_fcurve.driver.expression = f'{var.name}'

def do_material_stuff(context, material_group, index, frame):
    arma = context.scene.sub_scene_properties.anim_import_arma
    sap = arma.data.sub_anim_properties
    for node in material_group.nodes:
        mat_track = sap.mat_tracks.get(node.name)
        mat_track_index = sap.mat_tracks.find(mat_track.name)
        for track in node.tracks:
            try:
                track.values[index]
            except IndexError:
                continue
            value = track.values[index]
            prop = mat_track.properties.get(track.name)
            prop_index = mat_track.properties.find(prop.name)
            if prop.sub_type == 'VECTOR':
                prop.custom_vector = value
                arma.data.keyframe_insert(data_path=f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_vector', frame=frame, group=f'Material ({mat_track.name})', options={'INSERTKEY_NEEDED'})
            elif prop.sub_type == 'FLOAT':
                prop.custom_float = value
                arma.data.keyframe_insert(data_path=f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_float', frame=frame,  group=f'Material ({mat_track.name})', options={'INSERTKEY_NEEDED'})
            elif prop.sub_type == 'BOOL':
                prop.custom_bool = value
                arma.data.keyframe_insert(data_path=f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].custom_bool', frame=frame,  group=f'Material ({mat_track.name})', options={'INSERTKEY_NEEDED'})
            elif prop.sub_type == 'PATTERN':
                prop.pattern_index = value
                arma.data.keyframe_insert(data_path=f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].pattern_index', frame=frame,  group=f'Material ({mat_track.name})', options={'INSERTKEY_NEEDED'})
            elif prop.sub_type == 'TEXTURE':
                prop.texture_transform = [value.scale_u, value.scale_v, value.rotation, value.translate_u, value.translate_v]
                arma.data.keyframe_insert(data_path=f'sub_anim_properties.mat_tracks[{mat_track_index}].properties[{prop_index}].texture_transform', frame=frame,  group=f'Material ({mat_track.name})', options={'INSERTKEY_NEEDED'})

def setup_sap_material_properties(context, material_group):
    arma = context.scene.sub_scene_properties.anim_import_arma
    sap = arma.data.sub_anim_properties
    # Setup
    for node in material_group.nodes:
        mat_track = sap.mat_tracks.get(node.name, None)
        if mat_track is None:
            mat_track = sap.mat_tracks.add()
            mat_track.name = node.name
        for track in node.tracks:
            prop = mat_track.properties.get(track.name, None)
            if prop is None:
                prop = mat_track.properties.add()
                prop.name = track.name
                if 'CustomBoolean' in track.name:
                    prop.sub_type = 'BOOL'
                elif 'CustomFloat' in track.name:
                    prop.sub_type = 'FLOAT'
                elif 'CustomVector' in track.name:
                    prop.sub_type = 'VECTOR'
                elif 'PatternIndex' in track.name:
                    prop.sub_type = 'PATTERN'
                elif 'Texture' in track.name:
                    prop.sub_type = 'TEXTURE'
                else:
                    raise TypeError(f'Unsupported track name {track.name}')         
            

def setup_visibility_drivers(arma:bpy.types.Object, *, meshes=None):
    # Setup Vis Drivers
    vis_track_entries = arma.data.sub_anim_properties.vis_track_entries
    entry_indices_by_case = {
        entry.name.casefold(): index
        for index, entry in enumerate(vis_track_entries)
    }
    mesh_children = meshes if meshes is not None else [child for child in arma.children if child.type == 'MESH']
    for mesh in mesh_children:
        true_mesh_name = visibility_name_from_mesh(mesh.name)
        entries_index = entry_indices_by_case.get(true_mesh_name.casefold())
        if entries_index is not None:
            for property in ['hide_viewport', 'hide_render']:
                # driver_add() returns the existing driver, so without this every
                # animation import piled another duplicate variable onto the same
                # driver. Match how setup_material_drivers rebuilds its drivers.
                mesh.driver_remove(property)
                driver_handle = mesh.driver_add(property)
                var = driver_handle.driver.variables.new()
                var.name = "var"
                target = var.targets[0]
                target.id_type = 'ARMATURE'
                target.id = arma.data
                target.data_path = f'sub_anim_properties.vis_track_entries[{entries_index}].value'
                driver_handle.driver.expression = f'1 - {var.name}'

def do_visibility_stuff(context, visibility_group, index, frame):
    for node in visibility_group.nodes:
        try:
            node.tracks[0].values[index]
        except IndexError: # Not every vis track entry will have values on every frame. Many only have the first frame.
            continue
        value = node.tracks[0].values[index]

        arma = context.scene.sub_scene_properties.anim_import_arma
        entries = arma.data.sub_anim_properties.vis_track_entries
        sub_vis_track_entry = entries.get(node.name, None)
        if sub_vis_track_entry is None:
            sub_vis_track_entry = entries.add()
            sub_vis_track_entry.name = node.name
        sub_vis_track_entry.value = value
        entry_index = entries.find(sub_vis_track_entry.name)
        arma.data.keyframe_insert(data_path=f'sub_anim_properties.vis_track_entries[{entry_index}].value', frame=frame, group='Visibility', options={'INSERTKEY_NEEDED'})

'''
Typical SSBH Camera Layout.
Group: 'Transform'
    Node: 'gya_camera'
        Track: 'Transform'
Group: 'Camera'
    Node: 'gya_cameraShape'
        Track: 'FarClip'
        Track: 'FieldOfView'
        Track: 'NearClip'
'''
# TODO: Stages use additional anim layouts.
def import_camera_anim(operator, context: bpy.types.Context, filepath, first_blender_frame, *, camera=None):
    camera = camera if camera is not None else context.object
    ssbh_anim_data = ssbh_data_py.anim_data.read_anim(filepath)
    groups = {group.group_type.name: group.nodes for group in ssbh_anim_data.groups}
    transform_nodes = groups.get('Transform', [])
    transform_node = next((node for node in transform_nodes if node.name == 'gya_camera'),
                          transform_nodes[0] if transform_nodes else None)
    transform = []
    if transform_node is not None:
        tracks = transform_node.tracks
        track = next((track for track in tracks if track.name == 'Transform'), tracks[0] if tracks else None)
        if track is not None:
            transform = track.values
        if not transform:
            operator.report({'WARNING'}, f'Camera node {transform_node.name} has no transform samples.')
    camera_nodes = groups.get('Camera', [])
    camera_node = next((node for node in camera_nodes if node.name == 'gya_cameraShape'),
                       camera_nodes[0] if camera_nodes else None)
    camera_tracks = {}
    if camera_node is not None:
        for track in camera_node.tracks:
            if track.name in {'FieldOfView', 'NearClip', 'FarClip'}:
                values = track.values
                if values:
                    camera_tracks[track.name] = values
            else:
                operator.report({'WARNING'}, f'Unsupported camera track {track.name}, skipping.')

    frame_count = int(ssbh_anim_data.final_frame_index + 1)
    scene = context.scene
    scene.frame_start = first_blender_frame
    scene.frame_end = scene.frame_start + frame_count - 1
    scene.frame_set(scene.frame_start)

    context.view_layer.objects.active = camera
    imported_name = format_animation_name_on_import(Path(filepath).stem, '.nuanmb', context)
    action_name = camera.name + ' ' + imported_name
    if camera.animation_data is None:
        camera.animation_data_create()
    action = bpy.data.actions.new(action_name)
    ensure_action_slot(action, camera)
    assign_action(camera.animation_data, action)
    if transform:
        camera.rotation_mode = 'QUATERNION'
    if camera_tracks:
        camera_data_animation = camera.data.animation_data_create()
        previous = camera_data_animation.action
        if previous is not None and previous.is_editable:
            previous.use_fake_user = True
        camera_action = bpy.data.actions.new(f'{action.name} Camera Data')
        ensure_action_slot(camera_action, camera.data)
        assign_action(camera_data_animation, camera_action)
    if 'FieldOfView' in camera_tracks:
        camera.data.sensor_fit = 'VERTICAL'

    start_f = scene.frame_start
    if camera_tracks:
        cam_new_fc = make_fcurve_creator(camera_action, id_type='CAMERA')
        for name, attribute, key_path in (
            ('FieldOfView', 'angle_y', 'lens'),
            ('NearClip', 'clip_start', 'clip_start'),
            ('FarClip', 'clip_end', 'clip_end'),
        ):
            values = camera_tracks.get(name)
            if values is None:
                continue
            n = min(len(values), frame_count)
            if n <= 0:
                continue
            if name == 'FieldOfView':
                # Let Blender convert angle_y -> lens using its exact sensor_fit/aspect rules
                # without triggering per-frame scene.frame_set() depsgraph evaluations.
                y_vals = np.empty(n, dtype=np.float64)
                for idx in range(n):
                    camera.data.angle_y = values[idx]
                    y_vals[idx] = camera.data.lens
            else:
                y_vals = np.asarray(values[:n], dtype=np.float64)
            co = np.empty((n, 2), dtype=np.float32)
            co[:, 0] = np.arange(start_f, start_f + n, dtype=np.float32)
            co[:, 1] = y_vals
            fc = cam_new_fc(key_path, index=0)
            fc.keyframe_points.add(count=n)
            fc.keyframe_points.foreach_set('co', co.ravel())
            fc.update()

    if transform:
        obj_new_fc = make_fcurve_creator(action, id_type='OBJECT')
        n = frame_count
        t_len = len(transform)
        t_out = np.empty((n, 3), dtype=np.float64)
        r_out = np.empty((n, 4), dtype=np.float64)
        s_out = np.empty((n, 3), dtype=np.float64)
        axis_corr = _Y_UP_TO_Z_UP
        for idx in range(n):
            val = transform[idx if idx < t_len else t_len - 1]
            tm = Matrix.Translation(val.translation)
            q = Quaternion([val.rotation[3], val.rotation[0], val.rotation[1], val.rotation[2]])
            rm = Matrix.Rotation(q.angle, 4, q.axis)
            sm = Matrix.Diagonal((val.scale[0], val.scale[1], val.scale[2], 1.0))
            tv, rq, sv = (axis_corr @ tm @ rm @ sm).decompose()
            t_out[idx] = tv
            r_out[idx] = rq
            s_out[idx] = sv
        frames = np.arange(start_f, start_f + n, dtype=np.float32)
        co_buf = np.empty((n, 2), dtype=np.float32)
        co_buf[:, 0] = frames
        _write_vector_fcurves(obj_new_fc, 'location', 'Transform', frames, t_out, 3, co_buf)
        _write_vector_fcurves(obj_new_fc, 'rotation_quaternion', 'Transform', frames, r_out, 4, co_buf)
        _write_vector_fcurves(obj_new_fc, 'scale', 'Transform', frames, s_out, 3, co_buf)
        from .fcurve_compat import get_all_action_fcurves
        for fc in get_all_action_fcurves(action, id_type='OBJECT'):
            fc.update()

    scene.frame_set(scene.frame_current)


def update_camera_transforms(camera: bpy.types.Object, value, frame):
    translation =  Matrix.Translation(value.translation)
    quaternion = Quaternion([value.rotation[3], value.rotation[0], value.rotation[1], value.rotation[2]])
    rotation = Matrix.Rotation(quaternion.angle, 4, quaternion.axis)
    # Blender doesn't have this built in for some reason.
    scale = Matrix.Diagonal((value.scale[0], value.scale[1], value.scale[2], 1.0))
    axis_correction = Matrix.Rotation(math.radians(90), 4, 'X')   
    camera.matrix_local = axis_correction @ translation @ rotation @ scale
    keyframe_insert_camera_locrotscale(camera, frame)

class SUB_MT_animation_folders(Menu):
    bl_idname = 'SUB_MT_animation_folders'
    bl_label = 'Animation Folders'

    def draw(self, context):
        _draw_animation_folders(self.layout, context, False)


class SUB_MT_data_overlay_folders(Menu):
    bl_idname = 'SUB_MT_data_overlay_folders'
    bl_label = 'Material and Visibility Layer Folders'

    def draw(self, context):
        _draw_animation_folders(self.layout, context, True)


def _draw_animation_folders(layout, context, overlay):
    ssp = animation_browser(context, overlay)
    paths = [item.path for item in ssp.animation_import_folders]
    if ssp.animation_import_folder_path and ssp.animation_import_folder_path not in paths:
        paths.append(ssp.animation_import_folder_path)
    for path in paths:
        op = layout.operator(
            SUB_OP_switch_animation_folder.bl_idname, text=path,
            icon='CHECKMARK' if path == ssp.animation_import_folder_path else 'FILE_FOLDER')
        op.folder = path
        op.overlay = overlay


class SUB_OP_switch_animation_folder(Operator):
    bl_description = 'Switch the animation browser to this folder and refresh its file list'
    bl_idname = 'sub.switch_animation_folder'
    bl_label = 'Switch Animation Folder'
    bl_options = {'UNDO'}

    folder: StringProperty(subtype='DIR_PATH')
    overlay: BoolProperty(options={'HIDDEN'})

    def execute(self, context):
        if not self.overlay:
            sync_anim_importer_to_active(context)
        ssp = animation_browser(context, self.overlay)
        fill_animation_import_list(ssp, self.folder)
        if not self.overlay:
            bind_anim_folder_to_armature(active_import_armature(context), self.folder, ssp)
        return {'FINISHED'}


class SUB_OP_select_animation_folder(Operator):
    bl_idname = 'sub.ssbh_animation_folder_selector'
    bl_label = 'Add Animation Folder'
    bl_description = 'Add a folder, including linked folders, containing .nuanmb animations'
    bl_options = {'UNDO'}

    filter_glob: StringProperty(default='*', options={'HIDDEN'})
    directory: StringProperty(subtype='DIR_PATH')
    overlay: BoolProperty(options={'HIDDEN'})

    def invoke(self, context, _event):
        self.directory = (animation_browser(context, self.overlay).animation_import_folder_path
                          or animation_browser(context, False).animation_import_folder_path)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        if not self.overlay:
            sync_anim_importer_to_active(context)
        ssp = animation_browser(context, self.overlay)
        folder = os.path.normpath(bpy.path.abspath(self.directory))
        if not os.path.isdir(folder):
            self.report({'ERROR'}, f'Animation directory not found: {folder}')
            return {'CANCELLED'}
        folders = []
        for root, dirs, files in walk_import_folders(folder):
            if any(name.lower().endswith('.nuanmb') for name in files):
                folders.append(root)
                if root == folder:
                    break
        for path in folders or [folder]:
            remember_animation_folder(ssp, path)
        count = fill_animation_import_list(ssp, folders[0] if folders else folder)
        if not self.overlay:
            refresh_raw_animation_import_list(ssp)
            bind_anim_folder_to_armature(
                active_import_armature(context), ssp.animation_import_folder_path, ssp)
        self.report({'INFO'}, f'Added {len(folders) or 1} folder(s); {count} animations in selected folder')
        return {'FINISHED'}


def create_fcurve(action, id_type: str, data_path: str, index: int = 0, action_group: str = '') -> bpy.types.FCurve:
    return new_fcurve(action, data_path, index=index, action_group=action_group, id_type=id_type)
