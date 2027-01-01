"""Open what is in the scene in Ultimate Studio, exporting it first when that is needed."""
import os
import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, StringProperty
from bpy.types import Menu, Operator
from bpy.utils import previews

from ..core.addon_preferences import (
    configured_model_export_folder, get_addon_preferences, model_export_folder, model_source_folder,
)
from ..core.game_files import is_extracted
from ..core.progress import finish_steps
from ..core.user_state import load_state, update_state
from . import protocol, window_focus
from .anim_state import ITEM_KEY, remember_item, saved_name, unchanged_file
from .receive import EXPORT_FOLDER_KEY, _view_context

NOTHING = 'Open a Smash model, animation or stage light first'

MODEL_FILES = ('model.numdlb', 'model.numshb', 'model.numshexb', 'model.nusktb', 'model.numatb', 'model.nuhlpb')

_KINDS = (
    ('MODEL', 'Model', ''), ('ANIM', 'Animation', ''), ('SWING', 'Swing Physics', ''),
    ('LIGHT', 'Stage Lights', ''), ('SHPC', 'SHPC Grid', ''),
)


# -- what would be sent ------------------------------------------------------

def _armature(context):
    from ..core.drag_drop import _drop_target
    obj = _drop_target(context, [])
    return obj if obj is not None and obj.type == 'ARMATURE' else None


def _action(obj):
    from ..anim.export_anim import _export_action
    return _export_action(obj) if obj is not None else None


def _animated(context):
    from ..core.drag_drop import _drop_target
    obj = _drop_target(context, [])
    return obj if _action(obj) is not None else None


def subjects(context):
    """[(kind, datablock, label)] for everything in the scene that Ultimate Studio can open."""
    from ..stage.light_nuanmb import find_stage_light_collection
    from ..stage.shpcanim import find_shpc_root

    found = []
    armature = _armature(context)
    if armature is not None:
        found.append(('MODEL', armature, _model_label(armature)))
    animated = _animated(context)
    if animated is not None:
        found.append(('ANIM', animated, _anim_file_name(animated)[:-len('.nuanmb')]))
    if armature is not None and armature.data.sub_swing_data.swing_bone_chains:
        found.append(('SWING', armature, 'swing.prc'))
    lights = find_stage_light_collection(context)
    if lights is not None:
        found.append(('LIGHT', lights, os.path.basename(lights.get('sub_stage_light_source', '') or 'light00.nuanmb')))
    root = find_shpc_root(context)
    if root is not None:
        found.append(('SHPC', root, os.path.basename(root.get('sub_shpc_source', '') or 'grid.shpcanim')))
    return found


def subject(context, kind=''):
    """The ``kind`` item, or without one the item opened or sent last; None if it isn't there."""
    found = subjects(context)
    wanted = kind or context.scene.get(ITEM_KEY, '')
    item = next((item for item in found if item[0] == wanted), None)
    return item if item is not None or kind else next(iter(found), None)


def _model_label(armature):
    folder = armature.get(EXPORT_FOLDER_KEY, '') or model_source_folder(armature)
    return os.path.basename(os.path.normpath(folder)) if folder else armature.name


def _anim_file_name(obj):
    """The clip's own file name, unless the action was renamed since it was imported."""
    from ..anim.export_anim import ensure_nuanmb_filename, sanitize_filename, strip_nuanmb_suffix
    saved = saved_name(obj)
    if saved:
        return saved
    action = _action(obj)
    name = strip_nuanmb_suffix(action.name)
    source = os.path.basename(action.get('sub_anim_source_path', '') or '')
    if source.lower().endswith('.nuanmb') and strip_nuanmb_suffix(source).lower() == name.lower():
        return source
    return sanitize_filename(ensure_nuanmb_filename(name))


# -- where it goes -----------------------------------------------------------

def _swing_folder(armature, context):
    model = _model_folder(armature, context)
    if model:
        # fighter/<name>/model/body/c00 keeps its swing.prc in fighter/<name>/motion/body/c00.
        parts = os.path.normpath(model).split(os.sep)
        for index in range(len(parts) - 1, 0, -1):
            if parts[index].lower() == 'model':
                motion = os.sep.join([*parts[:index], 'motion', *parts[index + 1:]])
                if os.path.isdir(motion):
                    return motion
                break
        if os.path.isfile(os.path.join(model, 'swing.prc')):
            return model
    return context.scene.sub_scene_properties.last_swing_directory or model


def _model_folder(armature, context):
    return (armature.get(EXPORT_FOLDER_KEY, '') or configured_model_export_folder(armature, context)
            or model_source_folder(armature) or model_export_folder(armature, context))


def target_folder(kind, block, context):
    """The folder ``block`` exports to by default, or '' when the user has to pick one."""
    ssp = context.scene.sub_scene_properties
    if kind == 'MODEL':
        folder = _model_folder(block, context)
    elif kind == 'ANIM':
        source = _action(block).get('sub_anim_source_path', '') or ''
        from ..anim.export_anim import effective_anim_export_folder
        folder = (ssp.animation_export_folder_path or os.path.dirname(source)
                  or effective_anim_export_folder(ssp))
    elif kind == 'SWING':
        folder = block.get('sub_link_swing_folder', '') or _swing_folder(block, context)
    else:
        source = block.get('sub_shpc_source' if kind == 'SHPC' else 'sub_stage_light_source', '') or ''
        folder = block.get(EXPORT_FOLDER_KEY, '') or os.path.dirname(source)
    folder = os.path.normpath(bpy.path.abspath(folder)) if folder else ''
    return '' if is_read_only(folder, context) else folder


def set_target_folder(kind, block, folder, context):
    if kind == 'ANIM':
        context.scene.sub_scene_properties.animation_export_folder_path = folder
    elif kind == 'SWING':
        block['sub_link_swing_folder'] = folder
    else:
        block[EXPORT_FOLDER_KEY] = folder


def is_read_only(folder, context):
    """True inside the game dump set here or in Ultimate Studio, or what was extracted from a data.arc.

    Those are never written to.
    """
    if is_extracted(folder):
        return True
    prefs = get_addon_preferences(context)
    dumps = [bpy.path.abspath(prefs.game_dump_folder)] if prefs is not None and prefs.game_dump_folder else []
    studio = protocol.read_record(protocol.STUDIO).get('read_only')
    if isinstance(studio, list):
        dumps += [path for path in studio if isinstance(path, str)]
    return any(protocol.is_inside(folder, dump) for dump in dumps)


def output_files(kind, block):
    if kind == 'MODEL':
        return list(MODEL_FILES)
    if kind == 'ANIM':
        return [_anim_file_name(block)]
    if kind == 'SWING':
        return ['swing.prc']
    source = block.get('sub_shpc_source' if kind == 'SHPC' else 'sub_stage_light_source', '') or ''
    return [os.path.basename(source) or ('grid.shpcanim' if kind == 'SHPC' else 'light00.nuanmb')]


def _has_textures(folder):
    try:
        return any(name.lower().endswith('.nutexb') for name in os.listdir(folder))
    except OSError:
        return False


# -- exporting ---------------------------------------------------------------

class _Reports:
    """Pass an exporter's reports on, remembering whether any was an error."""

    def __init__(self, operator):
        self.operator = operator
        self.failed = False

    def __call__(self, level, message):
        self.failed = self.failed or bool(level & {'ERROR', 'ERROR_INVALID_INPUT', 'ERROR_INVALID_CONTEXT'})
        # An ERROR report aborts a scripted operator before it can finish cleanly.
        self.operator.report(level, message)


def _operator_settings(cls, **values):
    """A stand-in for an export operator, carrying the options last used in its dialog."""
    settings = SimpleNamespace(_batch_timer=None)
    last = bpy.context.window_manager.operator_properties_last(cls.bl_idname)
    for name in cls.__annotations__:
        if last is not None and hasattr(last, name):
            setattr(settings, name, getattr(last, name))
    settings.__dict__.update(values)
    return settings


@contextmanager
def _export_references(ssp, armature, folders):
    """Point the model exporter at ``armature``, keeping the bone order of the files it came from."""
    saved = {name: getattr(ssp, name) for name in
             ('model_export_arma', 'vanilla_nusktb', 'vanilla_update_prc', 'vanilla_flip_prc', 'last_model_export_dir')}
    if ssp.model_export_arma != armature:
        ssp.model_export_arma = armature  # clears the references, which belonged to another model
    if not os.path.isfile(ssp.vanilla_nusktb):
        ssp.vanilla_nusktb = next((path for folder in folders if folder
                                   for path in [os.path.join(folder, 'model.nusktb')] if os.path.isfile(path)), '')
    try:
        yield bool(ssp.vanilla_nusktb)
    finally:
        # The armature first: changing it clears the references.
        for name, value in saved.items():
            if name == 'model_export_arma' and getattr(ssp, name) == value:
                continue
            setattr(ssp, name, value)


def _export_model(operator, context, armature, folder, textures):
    from ..doctor import material_conversion_candidates
    from ..model.export_model import SUB_OP_model_exporter as exporter
    reports = _Reports(operator)
    ssp = context.scene.sub_scene_properties
    with _export_references(ssp, armature, (folder, model_source_folder(armature))) as referenced:
        settings = _operator_settings(
            exporter, directory=os.path.join(folder, ''), report=reports, use_debug_timer=False,
            include_numdlb=True, include_numshb=True, include_numshexb=True, include_nusktb=True,
            include_numatb=True, include_nuhlpb=True, include_nutexb=textures,
            convert_materials=context.scene.sub_doctor.auto_convert_materials,
            material_count=len(material_conversion_candidates(context)))
        if not referenced:
            settings.linked_nusktb_settings = 'NO_LINK'
        elif settings.linked_nusktb_settings == 'NO_LINK':
            settings.linked_nusktb_settings = 'ORDER_ONLY'
        result = exporter.execute(settings, context)
    return result == {'FINISHED'} and not reports.failed


def _export_anim(operator, context, obj, path):
    from ..anim.export_anim import SUB_OP_anim_export as exporter, ensure_override_bone_list_populated
    reports = _Reports(operator)
    ssp = context.scene.sub_scene_properties
    ensure_override_bone_list_populated(context)
    settings = _operator_settings(exporter, filepath=path, report=reports,
                                  first_blender_frame=context.scene.frame_start,
                                  last_blender_frame=context.scene.frame_end)
    if ssp.anim_preset_force_override_translation:
        settings.transform_override_translation = True
    result = finish_steps(exporter.export_steps(settings, context))
    return result == {'FINISHED'} and not reports.failed


def export(operator, context, kind, block, folder, textures):
    """Export ``block``; True only when every file was written."""
    from ..core.drag_drop import _ensure_object_mode, _make_active
    _ensure_object_mode(context)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, output_files(kind, block)[0])
    if kind in {'MODEL', 'ANIM', 'SWING'}:
        _make_active(context, block)
    if kind == 'MODEL':
        return _export_model(operator, context, block, folder, textures)
    if kind == 'ANIM':
        return _export_anim(operator, context, block, path)
    if kind == 'SWING':
        from ..swing.operators import swing_prc_export
        reports = _Reports(operator)
        swing_prc_export(SimpleNamespace(report=reports), context, path)
        return not reports.failed
    if kind == 'LIGHT':
        from ..stage.light_nuanmb import export_stage_light
        export_stage_light(context, path)
    else:
        from ..stage.shpcanim import export_shpcanim
        export_shpcanim(context, path, block)
    return True


# -- handing over ------------------------------------------------------------

def studio_path():
    """Where Ultimate Studio is: the user's choice, else the copy that ran last."""
    for path in (load_state().get('link_studio_path'), protocol.read_record(protocol.STUDIO).get('exe')):
        if isinstance(path, str) and os.path.isfile(path):
            return path
    return ''


def _launch(executable, paths):
    options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
    if sys.platform == 'win32':
        options['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options['start_new_session'] = True
    subprocess.Popen([executable, *paths], **options)


def hand_over(kind, block, path, context):
    """Open ``path`` in Ultimate Studio; returns a message to report."""
    label = _model_label(block) if kind == 'MODEL' else os.path.basename(path)
    model = ''
    if kind == 'MODEL':
        model = path
    elif isinstance(block, bpy.types.Object) and block.type == 'ARMATURE':
        model = _model_folder(block, context)
    model = os.path.abspath(bpy.path.abspath(model)) if model and os.path.isdir(bpy.path.abspath(model)) else ''
    paths = [path]
    window_focus.allow(protocol.read_record(protocol.STUDIO).get('pid'))
    try:
        protocol.send(protocol.STUDIO, {'action': 'open', 'kind': kind.lower(), 'paths': paths, 'model': model})
        return f'Opened {label} in Ultimate Studio'
    except protocol.NotRunning:
        _launch(studio_path(), [*([model] if model and model not in paths else []), *paths])
        return f'Starting Ultimate Studio with {label}'


class SUB_OP_link_send(Operator):
    bl_idname = 'sub.link_send'
    bl_label = 'Open in Ultimate Studio'
    bl_options = {'REGISTER'}

    mode: EnumProperty(items=(('OPEN', 'Open', ''), ('EXPORT', 'Export and Open', ''),
                              ('LAST', 'Open Without Exporting', '')),
                       options={'HIDDEN', 'SKIP_SAVE'})
    kind: EnumProperty(items=(('CURRENT', 'Current', ''), *_KINDS), options={'HIDDEN', 'SKIP_SAVE'})
    folder: StringProperty(name='Folder', description='Folder the files are exported to',
                           options={'SKIP_SAVE'})
    textures: BoolProperty(name='Export textures', description='Also write a .nutexb for every texture on the model',
                           options={'SKIP_SAVE'})
    remember: BoolProperty(name="Don't ask again for this folder", options={'SKIP_SAVE'},
                           description='Next time, export here and open Ultimate Studio straight away')

    @classmethod
    def description(cls, _context, properties):
        if properties.mode == 'LAST':
            return 'Open the files already on disk in Ultimate Studio, without exporting'
        if properties.mode == 'EXPORT':
            return 'Export this again, even if it has no changes, and open it in Ultimate Studio'
        return ('Open this in Ultimate Studio, or reload it if it is already open there. '
                'An animation without changes opens from its own file; anything else is exported first')

    @classmethod
    def poll(cls, context):
        if getattr(context.scene, 'sub_scene_properties', None) is None:
            return False
        found = subject(context) is not None
        if not found:
            cls.poll_message_set(NOTHING)
        return found

    def _subject(self, context):
        return subject(context, '' if self.kind == 'CURRENT' else self.kind)

    def invoke(self, context, event):
        item = self._subject(context)
        if item is None:
            self.report({'ERROR'}, NOTHING)
            return {'CANCELLED'}
        kind, block, _label = item
        self.kind = kind  # the scene may change while the dialog is open
        if not studio_path():
            return bpy.ops.sub.link_locate_studio('INVOKE_DEFAULT')
        if self.mode == 'OPEN' and kind == 'ANIM' and not self.folder and unchanged_file(context, block):
            return self.execute(context)
        if not self.folder:
            self.folder = target_folder(kind, block, context)
        if self.mode == 'LAST':
            return self.execute(context)
        remembered = load_state().get('link_folders', {}).get(self._state_key(kind))
        if self.folder and isinstance(remembered, dict):
            self.textures = bool(remembered.get('textures'))
            return self.execute(context)
        self.textures = kind == 'MODEL' and not _has_textures(self.folder)
        return context.window_manager.invoke_props_dialog(self, width=420, confirm_text='Export and Open')

    def _state_key(self, kind):
        return f'{kind}|{os.path.normcase(os.path.normpath(self.folder))}'

    def draw(self, context):
        item = self._subject(context)
        layout = self.layout
        if item is None:
            layout.label(text=NOTHING)
            return
        kind, block, label = item
        layout.label(text=f'Export {label} to:', translate=False)
        layout.prop(self, 'folder', text='')
        if not self.folder:
            box = layout.box()
            box.label(text='Choose a folder in your mod to export to.', icon='INFO')
            box.label(text='Files in the game dump are never overwritten.')
            return
        if is_read_only(self.folder, context):
            box = layout.box()
            box.alert = True
            box.label(text='This is the game dump, which is never overwritten.', icon='ERROR')
            return
        existing = [name for name in output_files(kind, block) if os.path.isfile(os.path.join(self.folder, name))]
        if existing:
            box = layout.box()
            box.label(text='These files will be replaced:', icon='ERROR')
            grid = box.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
            for name in existing:
                grid.label(text=name, translate=False)
        if kind == 'MODEL':
            layout.prop(self, 'textures', text='Export textures too, replacing the ones there'
                        if _has_textures(self.folder) else 'Export textures too')
        layout.prop(self, 'remember')

    def execute(self, context):
        item = self._subject(context)
        if item is None:
            self.report({'ERROR'}, NOTHING)
            return {'CANCELLED'}
        kind, block, label = item
        if self.mode == 'OPEN' and kind == 'ANIM' and not self.folder:
            path = unchanged_file(context, block)
            if path:
                return self._hand_over(context, kind, block, path)
        folder = self.folder.strip() or target_folder(kind, block, context)
        if not folder:
            self.report({'ERROR'}, 'Choose an export folder first')
            return {'CANCELLED'}
        folder = os.path.abspath(bpy.path.abspath(folder))
        if self.mode == 'LAST':
            missing = [name for name in output_files(kind, block)[:1] if not os.path.isfile(os.path.join(folder, name))]
            if missing:
                self.report({'ERROR'}, f'{missing[0]} has not been exported to {folder} yet')
                return {'CANCELLED'}
        else:
            if is_read_only(folder, context):
                self.report({'ERROR'}, 'That folder is inside the game dump, which is never overwritten')
                return {'CANCELLED'}
            try:
                # The top bar has no 3D View, which some exporters expect.
                with context.temp_override(**(_view_context() or {})):
                    exported = export(self, bpy.context, kind, block, folder, self.textures)
            except (OSError, ValueError, RuntimeError) as error:
                self.report({'ERROR'}, f'Export failed: {error}')
                exported = False
            if not exported:
                self.report({'ERROR'}, f'{label} was not opened in Ultimate Studio because the export had errors')
                return {'CANCELLED'}
            if folder != target_folder(kind, block, context):
                set_target_folder(kind, block, folder, context)
            if self.remember:
                self.folder = folder
                update_state(link_folders={**load_state().get('link_folders', {}),
                                           self._state_key(kind): {'textures': self.textures}})
        path = folder if kind == 'MODEL' else os.path.join(folder, output_files(kind, block)[0])
        return self._hand_over(context, kind, block, path)

    def _hand_over(self, context, kind, block, path):
        remember_item(context, kind)
        try:
            self.report({'INFO'}, hand_over(kind, block, path, context))
        except (OSError, protocol.Refused) as error:
            self.report({'ERROR'}, f'Could not open Ultimate Studio: {error}')
            return {'CANCELLED'}
        return {'FINISHED'}


class SUB_OP_link_export_folder(Operator):
    bl_idname = 'sub.link_export_folder'
    bl_label = 'Use This Folder'
    bl_description = 'Choose the folder this is exported to before it opens in Ultimate Studio'

    directory: StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE'})
    filter_folder: BoolProperty(default=True, options={'HIDDEN'})

    poll = SUB_OP_link_send.poll

    def invoke(self, context, _event):
        kind, block, _label = subject(context)
        folder = target_folder(kind, block, context)
        if folder:
            self.directory = os.path.join(folder, '')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        kind, block, label = subject(context)
        folder = os.path.normpath(bpy.path.abspath(self.directory))
        if is_read_only(folder, context):
            self.report({'ERROR'}, 'That folder is inside the game dump, which is never overwritten')
            return {'CANCELLED'}
        set_target_folder(kind, block, folder, context)
        self.report({'INFO'}, f'{label} exports to {folder}')
        return {'FINISHED'}


class SUB_OP_link_ask_again(Operator):
    bl_idname = 'sub.link_ask_again'
    bl_label = 'Ask Before Replacing Files Again'
    bl_description = "Forget every folder marked \"Don't ask again\""

    @classmethod
    def poll(cls, _context):
        return bool(load_state().get('link_folders'))

    def execute(self, _context):
        update_state(link_folders=None)
        self.report({'INFO'}, 'Exports to Ultimate Studio ask before replacing files again')
        return {'FINISHED'}


class SUB_OP_link_locate_studio(Operator):
    bl_idname = 'sub.link_locate_studio'
    bl_label = 'Use This Program'
    bl_description = 'Choose the Ultimate Studio program to open files with'

    filepath: StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: StringProperty(default='*.exe' if sys.platform == 'win32' else '*', options={'HIDDEN'})

    def invoke(self, context, _event):
        self.filepath = studio_path()
        self.report({'INFO'}, 'Choose the Ultimate Studio program, then press Open in Ultimate Studio again')
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, _context):
        path = bpy.path.abspath(self.filepath)
        if not os.path.isfile(path):
            self.report({'ERROR'}, 'Choose the Ultimate Studio program file')
            return {'CANCELLED'}
        update_state(link_studio_path=path)
        self.report({'INFO'}, f'Files will open in {os.path.basename(path)}')
        return {'FINISHED'}


class SUB_MT_link(Menu):
    bl_idname = 'SUB_MT_link'
    bl_label = 'Ultimate Studio'

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        for kind, _block, label in subjects(context):
            name = next(text for key, text, _tip in _KINDS if key == kind)
            entry = layout.operator('sub.link_send', text=f'{label}  ({name})', icon=_ICONS[kind], translate=False)
            entry.kind, entry.mode = kind, 'OPEN'
        layout.separator()
        layout.operator('sub.link_send', text='Export and Open').mode = 'EXPORT'
        layout.operator('sub.link_send', text='Open Without Exporting').mode = 'LAST'
        layout.separator()
        layout.operator('sub.link_export_folder', text='Change Export Folder...')
        layout.operator('sub.link_ask_again')
        layout.operator('sub.link_locate_studio', text='Change Ultimate Studio Location...')


_ICONS = {'MODEL': 'ARMATURE_DATA', 'ANIM': 'ACTION', 'SWING': 'FORCE_WIND', 'LIGHT': 'LIGHT_SUN',
          'SHPC': 'LIGHTPROBE_VOLUME'}
_previews = None


def load_icon():
    global _previews
    if bpy.app.background or _previews is not None:
        return
    _previews = previews.new()
    icon = _previews.load('studio', os.path.join(os.path.dirname(__file__), 'ultimate_studio.png'), 'IMAGE')
    # Buttons draw a 32 px copy of the image, which Blender leaves empty with some startup files.
    width, height = icon.image_size
    size = 32
    if width % size or height % size or not width or not height:
        return
    pixels = np.empty(width * height * 4, np.float32)
    icon.image_pixels_float.foreach_get(pixels)
    blocks = pixels.reshape(size, height // size, size, width // size, 4)
    icon.icon_size = (size, size)
    icon.icon_pixels_float.foreach_set(blocks.mean(axis=(1, 3)).ravel())


def free_icon():
    global _previews
    if _previews is not None:
        previews.remove(_previews)
        _previews = None


def _elide(text, limit=28):
    return text if len(text) <= limit else text[:limit - 1] + '\u2026'


def draw_top_bar(self, context):
    """The button at the right end of Blender's top bar; hidden while there is nothing to open."""
    if context.region.alignment != 'RIGHT' or getattr(context.scene, 'sub_scene_properties', None) is None:
        return
    item = subject(context)
    if item is None:
        return
    row = self.layout.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    icon = {'icon_value': _previews['studio'].icon_id} if _previews else {'icon': 'WINDOW'}
    row.operator('sub.link_send', text=f'Open {_elide(item[2])} in Studio', translate=False, **icon).mode = 'OPEN'
    row.menu('SUB_MT_link', text='', icon='DOWNARROW_HLT')


classes = (SUB_OP_link_send, SUB_OP_link_export_folder, SUB_OP_link_ask_again, SUB_OP_link_locate_studio, SUB_MT_link)
