"""Open what Ultimate Studio sends: models, animations, swing.prc, stage lights and SHPC grids."""
import json
import os

import bpy
from bpy.props import EnumProperty, StringProperty
from bpy.types import Operator

from ..core.addon_preferences import model_source_folder
from ..core.drop_plan import DropPlan
from ..core.progress import BatchOperator, Progress, operation_in_progress
from . import protocol, window_focus
from .anim_state import remember_item

# Where a model was last sent, when that is not the folder it was imported from.
EXPORT_FOLDER_KEY = 'sub_link_export_folder'

POLL_SECONDS = 0.25

_listener = None
_waiting = []

_HUB_TABS = {'model': 'MODEL', 'anim': 'ANIM', 'swing': 'RIG', 'light': 'STAGE', 'shpc': 'STAGE'}


def request_items(request):
    """The request's usable items: known kinds whose path is on disk."""
    items = request.get('items')
    result = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict) or item.get('kind') not in _HUB_TABS:
            continue
        path = item.get('path')
        if isinstance(path, str) and (os.path.isdir(path) if item['kind'] == 'model' else os.path.isfile(path)):
            result.append(item)
    return result


def armature_for_folder(context, folder):
    """The armature in this scene that came from, or was last sent to, ``folder``."""
    if not folder:
        return None
    matches = [obj for obj in context.view_layer.objects if obj.type == 'ARMATURE' and (
        protocol.same_path(model_source_folder(obj), folder)
        or protocol.same_path(obj.get(EXPORT_FOLDER_KEY, ''), folder))]
    active = context.view_layer.objects.active
    return active if active in matches else (matches[-1] if matches else None)


def _model_folder(item):
    return item['path'] if item['kind'] == 'model' else item.get('model') or ''


def _remove_model(armature):
    objects = [armature, *armature.children_recursive]
    datas = {obj.data for obj in objects if obj.data is not None}
    bpy.data.batch_remove(objects)
    bpy.data.batch_remove([data for data in datas if data.users == 0])


class SUB_OP_link_open(BatchOperator, Operator):
    bl_idname = 'sub.link_open'
    bl_label = 'Open from Ultimate Studio'
    bl_description = 'Import the files Ultimate Studio sent'
    bl_options = {'INTERNAL', 'UNDO'}

    request: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    existing: EnumProperty(items=(('KEEP', 'Keep', ''), ('REPLACE', 'Replace', ''), ('COPY', 'Copy', '')),
                           options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, _event):
        return self.execute(context)

    def batch_steps(self, context):
        from ..core.drag_drop import SUB_OP_drop_import, _ensure_object_mode, _import_model_folder, _make_active

        items = request_items(json.loads(self.request))
        if not items:
            self.report({'ERROR'}, 'Ultimate Studio sent files that are no longer there')
            return {'CANCELLED'}
        _ensure_object_mode(context)

        models = {}
        for item in items:
            folder = _model_folder(item)
            key = os.path.normcase(os.path.normpath(folder)) if folder else ''
            entry = models.setdefault(key, {'folder': folder, 'fallback': '', 'inherited': [], 'wanted': False,
                                            'plan': DropPlan(), 'names': []})
            if item['kind'] == 'model':
                entry['wanted'] = True
            if not entry['fallback'] and not entry['inherited']:
                entry['fallback'] = item.get('fallback') or ''
                entry['inherited'] = [path for path in item.get('inherited') or () if os.path.isfile(path)]
            bucket = {'anim': 'animations', 'swing': 'swing_files', 'light': 'stage_lights',
                      'shpc': 'shpc_files'}.get(item['kind'])
            if bucket:
                getattr(entry['plan'], bucket).append(item['path'])

        done = failed = False
        for entry in models.values():
            plan = entry['plan']
            armature = armature_for_folder(context, entry['folder'])
            if entry['folder'] and (entry['wanted'] or plan.needs_armature):
                keep = armature is not None and (self.existing == 'KEEP' or not entry['wanted'])
                if keep:
                    done = True
                else:
                    old = armature if self.existing == 'REPLACE' else None
                    with Progress(context, total=1, label='Opening from Ultimate Studio',
                                  modal=getattr(self, '_batch_timer', None) is not None) as progress:
                        yield from progress.before_item(0, os.path.basename(entry['folder']))
                        # Import first, so a file that can't be read costs nothing.
                        armature = _import_model_folder(self, context, entry['folder'], entry['fallback'],
                                                        entry['inherited'])
                    if armature is None:
                        self.report({'ERROR'}, f"Could not open the model in '{entry['folder']}'")
                        failed = True
                        continue
                    done = True
                    if old is not None:
                        _remove_model(old)
                for obj in context.selected_objects:
                    obj.select_set(False)
                _make_active(context, armature)
            if not plan.is_empty():
                total = bool(plan.swing_files) + len(plan.stage_lights) + len(plan.shpc_files) + bool(plan.animations)
                with Progress(context, total=total, label='Opening from Ultimate Studio',
                              modal=getattr(self, '_batch_timer', None) is not None, cancellable=True) as progress:
                    result = yield from SUB_OP_drop_import._import_plan(self, context, plan, progress)
                if result == {'FINISHED'}:
                    done = True
                else:
                    failed = True

        context.scene.sub_scene_properties.ui_hub_tab = _HUB_TABS[items[-1]['kind']]
        remember_item(context, items[-1]['kind'].upper())
        if done and not failed:
            self.report({'INFO'}, f'Opened {describe(items)} from Ultimate Studio')
        return {'FINISHED'} if done else {'CANCELLED'}


class SUB_OP_link_choose(Operator):
    """Ask what to do about a model that is already in the scene."""
    bl_idname = 'sub.link_choose'
    bl_label = 'Model Already Open'
    bl_description = 'Choose what happens to the model that is already in this scene'
    bl_options = {'INTERNAL'}

    request: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    model: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    choice: EnumProperty(
        name='Existing Model',
        items=(
            ('KEEP', 'Keep mine', 'Select the model that is already here, with your edits'),
            ('REPLACE', 'Replace it', 'Remove the model here and import it again from the files on disk'),
            ('COPY', 'Add a copy', 'Leave the model alone and import a second one'),
        ),
        default='KEEP',
        options={'SKIP_SAVE'},
    )

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, width=360, confirm_text='Open')

    def draw(self, _context):
        layout = self.layout
        layout.label(text=f"'{self.model}' is already in this scene.", translate=False)
        layout.column().prop(self, 'choice', expand=True)
        note = {'KEEP': 'Any animation Ultimate Studio sent still loads onto it.',
                'REPLACE': 'Your unexported edits to it, and its animation, are lost.',
                'COPY': ''}[self.choice]
        layout.label(text=note)

    def execute(self, _context):
        return bpy.ops.sub.link_open('INVOKE_DEFAULT', request=self.request, existing=self.choice)


def describe(items):
    names = [os.path.basename(os.path.normpath(item['path'])) for item in items]
    return ' and '.join(names) if len(names) < 3 else f'{names[0]} and {len(names) - 1} more'


def _view_context():
    """Overrides that make operators run as if started from the largest 3D Viewport."""
    window = bpy.context.window or next(iter(bpy.context.window_manager.windows), None)
    if window is None:
        return None
    areas = [(w, area) for w in bpy.context.window_manager.windows for area in w.screen.areas
             if area.type == 'VIEW_3D']
    if not areas:
        return {'window': window}
    window, area = max(areas, key=lambda pair: pair[1].width * pair[1].height)
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)
    return {'window': window, 'area': area, 'region': region}


def open_request(request):
    override = _view_context()
    if override is None:
        return False
    with bpy.context.temp_override(**override):
        context = bpy.context
        if getattr(context.scene, 'sub_scene_properties', None) is None:
            return False
        data = json.dumps(request)
        if request.get('copy'):
            bpy.ops.sub.link_open('INVOKE_DEFAULT', request=data, existing='COPY')
            return True
        present = next((armature for item in request_items(request) if item['kind'] == 'model'
                        for armature in [armature_for_folder(context, item['path'])] if armature), None)
        if present is not None:
            bpy.ops.sub.link_choose('INVOKE_DEFAULT', request=data, model=present.name)
        else:
            bpy.ops.sub.link_open('INVOKE_DEFAULT', request=data)
    return True


def _poll():
    if _listener is None:
        return None
    try:
        while not _listener.requests.empty():
            _waiting.append(_listener.requests.get_nowait())
        # A running import or export owns the scene until it finishes.
        if _waiting and not operation_in_progress():
            window_focus.raise_own_window()
            if open_request(_waiting[0]):
                _waiting.pop(0)
    except Exception as error:
        _waiting[:1] = []
        print(f'Ultimate Studio link: could not open the files sent: {error}')
    return POLL_SECONDS


classes = (SUB_OP_link_open, SUB_OP_link_choose)


def start():
    """Listen for Ultimate Studio. Background Blender (renders, scripts) never does."""
    global _listener
    if _listener is not None or bpy.app.background:
        return
    try:
        _listener = protocol.Listener(protocol.BLENDER, bpy.app.binary_path)
        request = protocol.take_inbox()
        if request is not None:
            _waiting.append(request)
    except OSError as error:
        print(f'Ultimate Studio link: not available: {error}')
        return
    bpy.app.timers.register(_poll, first_interval=0.5, persistent=True)


def stop():
    global _listener
    if _listener is None:
        return
    _listener.close()
    _listener = None
    _waiting.clear()
    if bpy.app.timers.is_registered(_poll):
        bpy.app.timers.unregister(_poll)
