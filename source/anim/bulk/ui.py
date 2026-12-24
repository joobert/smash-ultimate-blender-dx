"""Panel, lists and operators for Bulk Animation Files (Prep tab).

The state lives on the WindowManager: it describes files on disk, so it must
not be saved into the .blend or rolled back by undo. Folders are read in short
slices from a timer, so the panel fills itself without a Load button.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import Menu, Operator, Panel, PropertyGroup, UIList

from ....dependencies import ssbh_data_py
from ...core.progress import BatchOperator, Progress, operation_in_progress
from ..visibility_tracks import is_excluded_visibility_name
from . import core
from .transforms import CHANNELS, read_skeleton

PANEL_ID = 'SUB_PT_bulk_animation'
NOUNS = {'BONE': ('bone', 'bones'), 'VIS': ('track', 'tracks'), 'MAT': ('material', 'materials')}
_PREVIEW_ROWS = 12

_indexes: dict[str, core.FolderIndex] = {}
_errors: dict[str, str] = {}
_index_generation = 0
_draw_cache = {'key': None, 'problem': '', 'marked': set(), 'plan': []}
_scan = None  # (folder, generator)
_scan_progress = (0, 0)
_filling = False


def _clear_caches():
    global _index_generation, _scan, _scan_progress
    _indexes.clear()
    _errors.clear()
    _index_generation += 1
    _draw_cache['key'] = None
    _scan = None
    _scan_progress = (0, 0)
    core.clear_cache()


@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    _clear_caches()


def _key(folder):
    return os.path.normcase(folder)


def _plural(count, nouns):
    return f'{count} {nouns[count != 1]}'


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def _files_changed(_self, context):
    if not _filling:
        _recount(context.window_manager.sub_bulk_anim)


def _new_name_changed(self, _context):
    if not self.new_name.strip():
        self.new_name = self.name


def _kind_changed(self, _context):
    if self.kind != 'BONE' and self.action == 'FLAGS':
        self.action = 'REMOVE'


class SUB_PG_bulk_file(PropertyGroup):
    selected: BoolProperty(name='Edit This File', default=True, update=_files_changed)


class SUB_PG_bulk_entry(PropertyGroup):
    selected: BoolProperty(name='Select', default=False)
    new_name: StringProperty(name='New Name', description='Name to give this track', update=_new_name_changed)
    count: IntProperty()


def _target_names(_self, context, _text):
    return [entry.name for entry in context.window_manager.sub_bulk_anim.tracks.entries]


class SUB_PG_bulk_pair(PropertyGroup):
    selected: BoolProperty(name='Copy', default=False)
    target: StringProperty(
        name='Target', description='Name to copy this track to',
        search=_target_names, search_options={'SUGGESTION'})


class SUB_PG_bulk_kind(PropertyGroup):
    entries: CollectionProperty(type=SUB_PG_bulk_entry)
    entry_index: IntProperty()
    pairs: CollectionProperty(type=SUB_PG_bulk_pair)
    pair_index: IntProperty()


class SUB_PG_bulk_channels(PropertyGroup):
    translation: BoolProperty(name='Location', default=True)
    rotation: BoolProperty(name='Rotation', default=True)
    scale: BoolProperty(name='Scale', default=True)

    def chosen(self):
        return frozenset(channel for channel in CHANNELS if getattr(self, channel))


def _flag_property(name, description):
    return EnumProperty(name=name, description=description, default='KEEP', items=(
        ('KEEP', 'Keep', 'Leave this flag as it is in each file'),
        ('ON', 'On', 'Turn this flag on'),
        ('OFF', 'Off', 'Turn this flag off'),
    ))


class SUB_PG_bulk_anim(PropertyGroup):
    panel_expanded: BoolProperty(default=False)
    folder_override: StringProperty()
    filled_folder: StringProperty()
    filled_source: StringProperty()
    files: CollectionProperty(type=SUB_PG_bulk_file)
    file_index: IntProperty()
    file_search: StringProperty(name='Filter Files', options={'TEXTEDIT_UPDATE'})

    kind: EnumProperty(name='Tracks', update=_kind_changed, items=(
        ('BONE', 'Bones', 'Bone transforms', 'BONE_DATA', 0),
        ('VIS', 'Visibility', 'Mesh visibility tracks', 'HIDE_OFF', 1),
        ('MAT', 'Materials', 'Material parameter tracks', 'MATERIAL', 2),
    ))
    action: EnumProperty(name='Edit', items=(
        ('REMOVE', 'Remove', 'Remove tracks from the files'),
        ('RENAME', 'Rename', 'Rename tracks in the files'),
        ('COPY', 'Copy', 'Copy tracks from the files with the same name in another folder'),
        ('FLAGS', 'Flags', 'Change compensate scale and the override flags of bones'),
    ))
    bone: PointerProperty(type=SUB_PG_bulk_kind)
    vis: PointerProperty(type=SUB_PG_bulk_kind)
    mat: PointerProperty(type=SUB_PG_bulk_kind)
    search: StringProperty(name='Filter Tracks', options={'TEXTEDIT_UPDATE'})

    remove_channels: PointerProperty(type=SUB_PG_bulk_channels)
    copy_channels: PointerProperty(type=SUB_PG_bulk_channels)
    keep_children: BoolProperty(
        name='Keep Children in Place', default=True,
        description='Re-key direct children so they stay where they were when their parent goes back to rest')
    skeleton_path: StringProperty(
        name='Skeleton', subtype='FILE_PATH', description="The character's model.nusktb, used for rest poses")

    find: StringProperty(name='Find')
    replace: StringProperty(name='Replace')

    source_folder: StringProperty(
        name='From', subtype='DIR_PATH',
        description='Folder with the animations to copy from. Files are matched by name')
    if_exists: EnumProperty(name='If It Exists', default='REPLACE', items=(
        ('REPLACE', 'Replace', 'Replace tracks the target file already has'),
        ('SKIP', 'Skip', 'Leave tracks the target file already has'),
    ))
    fit_length: BoolProperty(
        name='Hold or Trim to Target Length', default=True,
        description='Hold the last frame for longer animations and trim shorter ones. '
                    'When off, files with a different length are skipped')

    compensate_scale: _flag_property('Compensate Scale', "Cancel out the parent bone's scale")
    override_translation: _flag_property('Override Translation', "Use the model's rest location instead")
    override_rotation: _flag_property('Override Rotation', "Use the model's rest rotation instead")
    override_scale: _flag_property('Override Scale', "Use the model's rest scale instead")
    override_compensate_scale: _flag_property('Override Comp. Scale', 'Ignore Compensate Scale')

    save_to: EnumProperty(name='Save To', items=(
        ('SAME', 'Same Folder', 'Replace the animations in their own folder'),
        ('OTHER', 'Other Folder', 'Write the changed animations to another folder'),
    ))
    output_folder: StringProperty(name='Output Folder', subtype='DIR_PATH')
    backup: BoolProperty(
        name='Back Up Originals First', default=True,
        description='Keep a copy of every replaced file so the edit can be undone from this panel')
    show_preview: BoolProperty(name='List Files to Change', description='List the files that would change')

    result: StringProperty()
    result_failed: BoolProperty()
    backup_path: StringProperty()
    backup_count: IntProperty()

    @property
    def tracks(self):
        return getattr(self, self.kind.lower())


def _absolute(folder):
    return os.path.normpath(bpy.path.abspath(folder)) if folder.strip() else ''


def loaded_folder(context):
    """The motion folder that came with the active model."""
    ssp = getattr(context.scene, 'sub_scene_properties', None)
    return _absolute(ssp.animation_import_folder_path) if ssp is not None else ''


def current_folder(context, state):
    return _absolute(state.folder_override) or loaded_folder(context)


def _wanted_folders(context, state):
    folders = [current_folder(context, state)]
    if state.action == 'COPY':
        folders.append(_absolute(state.source_folder))
    return [folder for folder in folders if folder]


def _recount(state):
    """Show how many of the chosen files have each track."""
    index = _indexes.get(state.filled_folder)
    if index is None:
        return
    chosen = [index.files[item.name] for item in state.files if item.selected and item.name in index.files]
    for kind in core.GROUPS:
        counts = {}
        for tracks in chosen:
            for name in tracks[kind]:
                counts[name] = counts.get(name, 0) + 1
        for entry in getattr(state, kind.lower()).entries:
            entry.count = counts.get(entry.name, 0)


# ---------------------------------------------------------------------------
# Reading folders in the background
# ---------------------------------------------------------------------------


def _guess_skeleton(context, state, folder):
    found = core.find_skeleton(folder)
    if not found and not state.folder_override:
        ssp = context.scene.sub_scene_properties
        model_dir = _absolute(ssp.model_import_folder_path)
        if model_dir:
            path = Path(model_dir) / 'model.nusktb'
            found = str(path) if path.is_file() else ''
    return found


def _fill_folder(context, state, folder):
    index = _indexes.get(_key(folder), core.FolderIndex())
    changed_folder = state.filled_folder != _key(folder)
    skipped = set() if changed_folder else {item.name for item in state.files if not item.selected}
    state.files.clear()
    for name in index.files:
        item = state.files.add()
        item.name = name
        item.selected = name not in skipped
    for kind in core.GROUPS:
        entries = getattr(state, kind.lower()).entries
        before = {} if changed_folder else {entry.name: (entry.selected, entry.new_name) for entry in entries}
        entries.clear()
        for name in index.names(kind):
            entry = entries.add()
            entry.name = name
            entry.selected, entry.new_name = before.get(name, (False, name))
    if changed_folder:
        state.skeleton_path = _guess_skeleton(context, state, folder)
        state.result = ''
        state.result_failed = False
    state.filled_folder = _key(folder)
    _recount(state)
    _refresh_backup(state, folder)


def _refresh_backup(state, folder):
    state.backup_path, state.backup_count = '', 0
    try:
        backup = core.latest_backup(folder) if folder else None
        if backup is not None:
            state.backup_count = len(core.backup_files(backup)[0])
            state.backup_path = str(backup)
    except (OSError, ValueError):
        pass


def _match(name, targets, fuzzy):
    """The target track that goes with a source track, or the source's own name."""
    lowered = {target.casefold(): target for target in targets}
    if name.casefold() in lowered:
        return lowered[name.casefold()]
    if fuzzy:
        # Costumes often add a prefix or suffix: "laugh" and "captain_laugh".
        close = [target for key, target in lowered.items()
                 if min(len(key), len(name)) > 2 and (key in name.casefold() or name.casefold() in key)]
        if len(close) == 1:
            return close[0]
    return name


def _fill_source(state, source):
    index = _indexes.get(_key(source), core.FolderIndex())
    for kind in core.GROUPS:
        tracks = getattr(state, kind.lower())
        targets = [entry.name for entry in tracks.entries]
        before = {pair.name: (pair.selected, pair.target) for pair in tracks.pairs}
        tracks.pairs.clear()
        for name in index.names(kind):
            if kind == 'VIS' and is_excluded_visibility_name(name):
                continue
            pair = tracks.pairs.add()
            pair.name = name
            pair.selected, pair.target = before.get(name, (False, _match(name, targets, False)))
    state.filled_source = _source_key(state, source)


def _source_key(state, source):
    return f'{state.filled_folder}|{_key(source)}'


def _stale(context, state):
    folder = current_folder(context, state)
    if any(_key(wanted) not in _indexes for wanted in _wanted_folders(context, state)):
        return True
    if state.filled_folder != _key(folder):
        return True
    return state.action == 'COPY' and state.filled_source != _source_key(
        state, _absolute(state.source_folder))


def _fill(context, state):
    global _filling
    _filling = True
    try:
        folder = current_folder(context, state)
        if state.filled_folder != _key(folder):
            _fill_folder(context, state, folder)
        source = _absolute(state.source_folder)
        if state.action == 'COPY' and state.filled_source != _source_key(state, source):
            _fill_source(state, source)
    finally:
        _filling = False


def _index_steps(folder):
    """Read a folder into ``_indexes``, yielding (done, total)."""
    global _index_generation
    key = _key(folder)
    _errors.pop(key, None)
    try:
        if not os.path.isdir(folder):
            raise FileNotFoundError('This folder does not exist.')
        _indexes[key] = yield from core.index_folder(folder)
    except OSError as error:
        _indexes[key] = core.FolderIndex()
        _errors[key] = error.strerror or str(error)
    finally:
        _index_generation += 1
        _draw_cache['key'] = None


def _redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


def _scan_tick():
    """Timer: read files for a moment, then give Blender its time back."""
    global _scan, _scan_progress
    context = bpy.context
    state = getattr(context.window_manager, 'sub_bulk_anim', None)
    if state is None or context.scene is None:
        _scan = None
        return None
    if operation_in_progress():
        return 0.25
    wanted = _wanted_folders(context, state)
    if _scan is not None and _scan[0] not in wanted:
        _scan = None
    if _scan is None:
        folder = next((folder for folder in wanted if _key(folder) not in _indexes), None)
        if folder is None:
            if _stale(context, state):
                _fill(context, state)
            _redraw()
            return None
        _scan, _scan_progress = (folder, _index_steps(folder)), (0, 0)
    deadline = time.perf_counter() + 0.03
    try:
        while time.perf_counter() < deadline:
            _scan_progress = next(_scan[1])
    except StopIteration:
        _scan = None
    _redraw()
    return 0.01


def _schedule_scan():
    if not bpy.app.timers.is_registered(_scan_tick):
        bpy.app.timers.register(_scan_tick, first_interval=0.0)


def read_folders_now(context, refresh=False):
    """Bring the lists up to date without the timer."""
    for _step in _read_steps(context, refresh):
        pass


def _read_steps(context, refresh):
    state = context.window_manager.sub_bulk_anim
    for folder in _wanted_folders(context, state):
        if refresh or _key(folder) not in _indexes:
            yield from _index_steps(folder)
    if refresh:
        _refill(context, state)
    else:
        _fill(context, state)


def _refill(context, state):
    """Rebuild the lists from the index, keeping what the user picked."""
    global _filling
    _filling = True
    try:
        _fill_folder(context, state, current_folder(context, state))
        if state.action == 'COPY':
            _fill_source(state, _absolute(state.source_folder))
    finally:
        _filling = False


# ---------------------------------------------------------------------------
# Turning the panel into a job
# ---------------------------------------------------------------------------


def build_job(state):
    action, tracks = state.action, state.tracks
    job = core.Job(kind=state.kind, action=action)
    if action in {'REMOVE', 'FLAGS'}:
        job.names = frozenset(entry.name for entry in tracks.entries if entry.selected)
    if action == 'REMOVE' and state.kind == 'BONE':
        job.channels = state.remove_channels.chosen()
        job.keep_children = state.keep_children
    elif action == 'RENAME':
        job.renames = {
            entry.name: entry.new_name.strip() for entry in tracks.entries if entry.new_name.strip() != entry.name}
    elif action == 'FLAGS':
        job.flags = {flag: getattr(state, flag) == 'ON' for flag in core.FLAGS if getattr(state, flag) != 'KEEP'}
    elif action == 'COPY':
        job.pairs = {pair.name: pair.target.strip() for pair in tracks.pairs if pair.selected}
        job.replace = state.if_exists == 'REPLACE'
        job.fit_length = state.fit_length
        if state.kind == 'BONE':
            job.channels = state.copy_channels.chosen()
    return job


def build_plan(context, state, job):
    """[(file name, source file name or None, number of tracks)] that would change."""
    index = _indexes.get(_key(current_folder(context, state)))
    if index is None:
        return []
    source_index, sources = None, {}
    if job.action == 'COPY':
        source_index = _indexes.get(_key(_absolute(state.source_folder)), core.FolderIndex())
        sources = {name.casefold(): name for name in source_index.files}
    plan = []
    for item in state.files:
        if not item.selected or item.name not in index.files:
            continue
        source = sources.get(item.name.casefold())
        count = core.count_changes(
            job, index.files[item.name], source_index.files[source] if source is not None else None)
        if count:
            plan.append((item.name, source, count))
    return plan


def find_problem(context, state, job):
    """(message, {names to mark red}) for the first thing that blocks this job."""
    folder = current_folder(context, state)
    if job.action == 'RENAME':
        index = _indexes.get(_key(folder), core.FolderIndex())
        chosen = [index.files[item.name] for item in state.files if item.selected and item.name in index.files]
        conflicts = core.rename_conflicts(job, chosen)
        if conflicts:
            return f'Two tracks would be named {sorted(conflicts)[0]}', conflicts
    elif job.action == 'COPY':
        targets = [target.casefold() for target in job.pairs.values()]
        if '' in targets:
            return 'A selected row has no target name', {''}
        repeated = {target for target in job.pairs.values() if targets.count(target.casefold()) > 1}
        if repeated:
            return f'Two rows are copied to {sorted(repeated)[0]}', repeated
    if job.names and job.needs_skeleton and job.channels:
        path = _absolute(state.skeleton_path)
        if not path or not os.path.isfile(path):
            return 'Choose the model.nusktb for these animations', set()
    if state.save_to == 'OTHER':
        output = _absolute(state.output_folder)
        if not output:
            return 'Choose an output folder', set()
        if _key(output) == _key(folder):
            return 'The output folder is the same folder', set()
        if job.action == 'COPY' and _key(output) == _key(_absolute(state.source_folder)):
            return 'The output folder is the source folder', set()
    return '', set()


def _cached_plan(context, state, job):
    """Memoize problem + plan across 3D View redraws while state is unchanged."""
    folder = current_folder(context, state)
    source = _absolute(state.source_folder) if job.action == 'COPY' else ''
    cache_key = (
        _index_generation,
        _key(folder),
        _key(source),
        state.save_to,
        _key(_absolute(state.output_folder)) if state.save_to == 'OTHER' else '',
        _absolute(state.skeleton_path) if (job.needs_skeleton or (job.action == 'COPY' and job.kind == 'BONE' and not job.all_channels)) else '',
        tuple(item.name for item in state.files if item.selected),
        job.kind,
        job.action,
        job.names,
        tuple(sorted(job.renames.items())),
        tuple(sorted(job.pairs.items())),
        job.channels,
        job.keep_children,
        job.replace,
        job.fit_length,
        tuple(sorted(job.flags.items())),
    )
    if _draw_cache['key'] != cache_key:
        problem, marked = find_problem(context, state, job)
        plan = build_plan(context, state, job)
        _draw_cache['key'] = cache_key
        _draw_cache['problem'] = problem
        _draw_cache['marked'] = marked
        _draw_cache['plan'] = plan
    return _draw_cache['problem'], _draw_cache['marked'], _draw_cache['plan']


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


class SUB_OP_bulk_anim_choose_folder(Operator):
    bl_idname = 'sub.bulk_anim_choose_folder'
    bl_label = 'Choose Folder'
    bl_description = 'Edit the animations in a different folder. The Animation I/O folder does not change'

    directory: StringProperty(subtype='DIR_PATH')
    filter_glob: StringProperty(default='*.nuanmb', options={'HIDDEN'})

    def invoke(self, context, _event):
        self.directory = current_folder(context, context.window_manager.sub_bulk_anim)
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        folder = _absolute(self.directory)
        if not os.path.isdir(folder):
            self.report({'ERROR'}, f'Folder not found: {folder}')
            return {'CANCELLED'}
        _use_folder(context, folder)
        return {'FINISHED'}


class SUB_OP_bulk_anim_use_folder(Operator):
    bl_idname = 'sub.bulk_anim_use_folder'
    bl_label = 'Use Folder'
    bl_description = 'Edit the animations in this folder'
    bl_options = {'INTERNAL'}

    folder: StringProperty()

    def execute(self, context):
        _use_folder(context, self.folder)
        return {'FINISHED'}


def _use_folder(context, folder):
    state = context.window_manager.sub_bulk_anim
    # Without an override the panel follows the active model.
    state.folder_override = '' if _key(folder) == _key(loaded_folder(context)) else folder
    state.result = ''


class SUB_OP_bulk_anim_refresh(Operator):
    bl_idname = 'sub.bulk_anim_refresh'
    bl_label = 'Refresh'
    bl_description = 'Read the folder again'

    def execute(self, context):
        read_folders_now(context, refresh=True)
        return {'FINISHED'}


def _shown(name, search):
    return search.strip().casefold() in name.casefold()


class SUB_OP_bulk_anim_select(Operator):
    bl_idname = 'sub.bulk_anim_select'
    bl_label = 'Select'
    bl_options = {'INTERNAL'}

    where: EnumProperty(items=(('FILES', 'Files', ''), ('ENTRIES', 'Tracks', ''), ('PAIRS', 'Pairs', '')))
    mode: EnumProperty(items=(
        ('ALL', 'All', ''), ('NONE', 'None', ''), ('INVERT', 'Invert', ''), ('ONLY', 'Only', ''),
        ('CENTER', '"C" Bones', ''),
    ))

    @classmethod
    def description(cls, _context, properties):
        return {
            'ALL': 'Select every row in the list. Uses the filter',
            'NONE': 'Deselect every row in the list. Uses the filter',
            'INVERT': 'Invert the rows in the list. Uses the filter',
            'ONLY': 'Select the rows in the list and deselect everything the filter hides',
            'CENTER': 'Also select LegC and ClavicleC, which must not be animated',
        }[properties.mode]

    def execute(self, context):
        global _filling
        state = context.window_manager.sub_bulk_anim
        rows, search = {
            'FILES': (state.files, state.file_search),
            'ENTRIES': (state.tracks.entries, state.search),
            'PAIRS': (state.tracks.pairs, state.search),
        }[self.where]
        _filling = True
        try:
            for row in rows:
                if self.mode == 'CENTER':
                    row.selected = row.selected or row.name.casefold() in core.CENTER_BONES
                elif _shown(row.name, search):
                    row.selected = {'NONE': False, 'INVERT': not row.selected}.get(self.mode, True)
                elif self.mode == 'ONLY':
                    row.selected = False
        finally:
            _filling = False
        if self.where == 'FILES':
            _recount(state)
        return {'FINISHED'}


class SUB_OP_bulk_anim_names(Operator):
    bl_idname = 'sub.bulk_anim_names'
    bl_label = 'Edit Names'
    bl_options = {'INTERNAL'}

    mode: EnumProperty(items=(('REPLACE', 'Replace', ''), ('CLEAR', 'Clear', ''), ('MATCH', 'Auto Match', '')))

    @classmethod
    def description(cls, _context, properties):
        return {
            'REPLACE': 'Replace the text in every name in the list, in any case. Uses the filter',
            'CLEAR': 'Go back to the original names',
            'MATCH': 'Pair every row with the target track of the same name. '
                     'Visibility and material tracks also match when only one name contains the other',
        }[properties.mode]

    def execute(self, context):
        state = context.window_manager.sub_bulk_anim
        tracks = state.tracks
        if self.mode == 'MATCH':
            targets = [entry.name for entry in tracks.entries]
            for pair in tracks.pairs:
                pair.target = _match(pair.name, targets, state.kind != 'BONE')
            return {'FINISHED'}
        for entry in tracks.entries:
            if self.mode == 'CLEAR':
                entry.new_name = entry.name
            elif state.find and _shown(entry.name, state.search):
                entry.new_name = re.sub(
                    re.escape(state.find), lambda _match: state.replace, entry.new_name, flags=re.IGNORECASE)
        return {'FINISHED'}


class SUB_OP_bulk_anim_apply(BatchOperator, Operator):
    bl_idname = 'sub.bulk_anim_apply'
    bl_label = 'Edit Animation Files'
    bl_description = 'Write the changes to the animation files on disk'

    def invoke(self, context, event):
        state = context.window_manager.sub_bulk_anim
        if state.save_to == 'SAME' and not state.backup:
            return context.window_manager.invoke_confirm(
                self, event, title='Edit Files Without a Backup?',
                message='The original animations will be overwritten. This cannot be undone.',
                confirm_text='Overwrite', icon='WARNING')
        if state.save_to == 'OTHER':
            output = _absolute(state.output_folder)
            if output and os.path.isdir(output):
                plan = build_plan(context, state, build_job(state))
                existing = sum((Path(output) / name).exists() for name, _src, _cnt in plan)
                if existing:
                    return context.window_manager.invoke_confirm(
                        self, event, title='Overwrite Files in Output Folder?',
                        message=f'{_plural(existing, ("file", "files"))} already exist in the output folder '
                                f'and will be replaced.',
                        confirm_text='Overwrite', icon='WARNING')
        return self.execute(context)

    def batch_steps(self, context):
        state = context.window_manager.sub_bulk_anim
        state.result = ''
        # Files can have changed since the lists were filled. Unchanged ones are not read again.
        for _step in _read_steps(context, True):
            yield
        job = build_job(state)
        problem, _marked = find_problem(context, state, job)
        plan = build_plan(context, state, job)
        if problem or not plan:
            self.report({'ERROR'} if problem else {'WARNING'}, problem or 'No file needs this change')
            return {'CANCELLED'}

        folder = Path(current_folder(context, state))
        source_folder = Path(_absolute(state.source_folder))
        same_folder = state.save_to == 'SAME'
        output = folder if same_folder else Path(_absolute(state.output_folder))
        skeleton = None
        skeleton_path = _absolute(state.skeleton_path)
        if job.needs_skeleton or (job.action == 'COPY' and job.kind == 'BONE' and os.path.isfile(skeleton_path)):
            try:
                skeleton = read_skeleton(skeleton_path)
            except Exception as error:
                self.report({'ERROR'}, f'Could not read the skeleton: {error}')
                return {'CANCELLED'}

        read = ssbh_data_py.anim_data.read_anim
        writer = core.Writer(output, state.backup if same_folder else False)
        written, failed, notes, stopped = 0, 0, [], False
        with Progress(context, total=len(plan), label='Editing animations', cancellable=True,
                      modal=getattr(self, '_batch_timer', None) is not None) as progress:
            for number, (name, source_name, _count) in enumerate(plan):
                if not (yield from progress.before_item(number, name)):
                    stopped = True
                    break
                try:
                    animation = read(str(folder / name))
                    source = read(str(source_folder / source_name)) if source_name is not None else None
                    changed, file_notes = core.edit_animation(animation, job, source, skeleton)
                    if changed:
                        writer.save(animation, name)
                        if same_folder:
                            core.cache_animation(output / name, animation)
                        written += 1
                    notes.extend(f'{name}: {note}' for note in file_notes)
                except Exception as error:
                    failed += 1
                    notes.append(f'{name}: not saved, {error}')

        if job.action == 'RENAME' and not failed and not stopped:
            for entry in state.tracks.entries:
                entry.new_name = entry.name
        # Already cached every written animation above, so refresh is instant and non-cancellable.
        read_folders_now(context, refresh=True)

        summary = f'{_plural(written, ("file", "files"))} written'
        if failed:
            summary += f', {failed} failed'
        if stopped:
            summary += f', stopped before the other {len(plan) - written - failed}'
        for note in notes:
            print(f'Bulk Animation Files: {note}')
        state.result = '\n'.join([summary, *notes])
        state.result_failed = bool(failed)
        self.report({'WARNING'} if notes or stopped else {'INFO'}, summary)
        return {'FINISHED'}


class SUB_OP_bulk_anim_undo(Operator):
    bl_idname = 'sub.bulk_anim_undo'
    bl_label = 'Undo Last Edit'
    bl_description = 'Put back the files that the last bulk edit replaced in this folder'

    @classmethod
    def poll(cls, context):
        return bool(context.window_manager.sub_bulk_anim.backup_path)

    def invoke(self, context, event):
        state = context.window_manager.sub_bulk_anim
        try:
            files, changed = core.backup_files(state.backup_path)
        except (OSError, ValueError) as error:
            self.report({'ERROR'}, f'Could not read the backup: {error}')
            return {'CANCELLED'}
        message = f'{_plural(len(files), ("file", "files"))} will go back to how they were before the edit.'
        if changed:
            message += f' {len(changed)} of them changed again since then, and those changes will be lost.'
        return context.window_manager.invoke_confirm(
            self, event, title='Undo Last Edit?', message=message, confirm_text='Undo',
            icon='WARNING' if changed else 'QUESTION')

    def execute(self, context):
        state = context.window_manager.sub_bulk_anim
        try:
            count = core.restore_backup(state.backup_path)
        except (OSError, ValueError) as error:
            self.report({'ERROR'}, f'Could not restore the backup: {error}')
            return {'CANCELLED'}
        read_folders_now(context, refresh=True)
        state.result = ''
        self.report({'INFO'}, f'Restored {_plural(count, ("file", "files"))}')
        return {'FINISHED'}


class SUB_OP_bulk_anim_dismiss(Operator):
    bl_idname = 'sub.bulk_anim_dismiss'
    bl_label = 'Dismiss'
    bl_options = {'INTERNAL'}

    def execute(self, context):
        context.window_manager.sub_bulk_anim.result = ''
        return {'FINISHED'}


class SUB_OP_bulk_anim_open(Operator):
    bl_idname = 'sub.bulk_anim_open'
    bl_label = 'Port Visibility Animation'
    bl_description = 'Copy visibility tracks between folders with Bulk Animation Files (Ultimate > Prep)'

    def execute(self, context):
        state = context.window_manager.sub_bulk_anim
        state.panel_expanded = True
        state.kind, state.action = 'VIS', 'COPY'
        context.scene.sub_scene_properties.ui_hub_tab = 'PREP'
        found_view = False
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                if area.type != 'VIEW_3D':
                    continue
                found_view = True
                area.spaces.active.show_region_ui = True
                for region in area.regions:
                    if region.type == 'UI':
                        try:
                            region.active_panel_category = 'Ultimate'
                        except (TypeError, ValueError, AttributeError):
                            pass  # The sidebar was closed and has no tabs yet.
                area.tag_redraw()
        if not found_view:
            self.report({'INFO'}, 'Opened Bulk Animation Files on Ultimate > Prep (open a 3D Viewport sidebar to view it).')
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------


class _BulkList:
    """Rows filtered by the panel's own search field."""

    search_property = 'search'

    def filter_items(self, context, data, propname):
        search = getattr(context.window_manager.sub_bulk_anim, self.search_property)
        return [self.bitflag_filter_item if _shown(item.name, search) else 0
                for item in getattr(data, propname)], []

    def draw_filter(self, context, layout):
        layout.label(text='Use the filter above the list')


class SUB_UL_bulk_files(_BulkList, UIList):
    search_property = 'file_search'

    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname):
        row = layout.row(align=True)
        row.prop(item, 'selected', text='')
        row.label(text=item.name.removesuffix('.nuanmb'))


class SUB_UL_bulk_entries(_BulkList, UIList):
    def draw_item(self, _context, layout, _data, item, _icon, _active_data, _active_propname):
        row = layout.row(align=True)
        row.prop(item, 'selected', text='')
        row.label(text=item.name)
        count = row.row()
        count.alignment = 'RIGHT'
        count.active = False
        count.label(text=str(item.count))


class SUB_UL_bulk_renames(_BulkList, UIList):
    def draw_item(self, context, layout, _data, item, _icon, _active_data, _active_propname):
        split = layout.split(factor=0.48)
        name = split.row()
        name.active = item.new_name != item.name
        name.label(text=item.name)
        new = split.row(align=True)
        new.alert = item.new_name.strip() in _marked_names
        new.label(text='', icon='FORWARD')
        new.prop(item, 'new_name', text='')


class SUB_UL_bulk_pairs(_BulkList, UIList):
    def draw_item(self, context, layout, _data, item, _icon, _active_data, _active_propname):
        split = layout.split(factor=0.48)
        name = split.row(align=True)
        name.prop(item, 'selected', text='')
        name.label(text=item.name)
        target = split.row(align=True)
        target.active = item.selected
        target.alert = item.selected and item.target.strip() in _marked_names
        target.label(text='', icon='FORWARD')
        target.prop(item, 'target', text='')


# Names the lists draw in red, set by the panel just before they draw.
_marked_names: set[str] = set()


def _short_path(folder):
    parts = Path(folder).parts
    return folder if len(parts) <= 5 else os.path.join('…', *parts[-4:])


class SUB_MT_bulk_anim_folders(Menu):
    bl_idname = 'SUB_MT_bulk_anim_folders'
    bl_label = 'Animation Folder'

    def draw(self, context):
        layout = self.layout
        current = _key(current_folder(context, context.window_manager.sub_bulk_anim))
        loaded = loaded_folder(context)
        folders = [loaded] if loaded else []
        for item in context.scene.sub_scene_properties.animation_import_folders:
            folder = _absolute(item.path)
            if folder and _key(folder) not in map(_key, folders):
                folders.append(folder)
        for folder in folders:
            layout.operator(
                SUB_OP_bulk_anim_use_folder.bl_idname,
                text=f'{folder}  (loaded)' if folder == loaded else folder,
                icon='CHECKMARK' if _key(folder) == current else 'FILE_FOLDER',
            ).folder = folder
        if folders:
            layout.separator()
        layout.operator(SUB_OP_bulk_anim_choose_folder.bl_idname, text='Choose Folder...', icon='FILEBROWSER')


def _select_buttons(layout, where, modes):
    row = layout.row(align=True)
    for mode, text in modes:
        op = row.operator(SUB_OP_bulk_anim_select.bl_idname, text=text)
        op.where, op.mode = where, mode


def _labelled_row(layout, state, name):
    split = layout.split(factor=0.3)
    split.label(text=state.bl_rna.properties[name].name)
    split.row(align=True).prop(state, name, expand=True)


class SUB_PT_bulk_animation(Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Ultimate'
    bl_label = 'Bulk Animation Files'
    bl_idname = PANEL_ID
    bl_options = {'HIDE_HEADER'}

    @classmethod
    def poll(cls, context):
        wm = getattr(context, 'window_manager', None) or getattr(bpy.context, 'window_manager', None)
        return getattr(wm, 'sub_bulk_anim', None) is not None

    def draw(self, context):
        self.layout.use_property_decorate = False
        state = context.window_manager.sub_bulk_anim
        header, body = self.layout.panel_prop(state, 'panel_expanded')
        header.label(text=self.bl_label)
        self._draw_help(header)
        if body is not None:
            self._draw_contents(body, context, state)

    def _draw_help(self, layout):
        from ...core.ui_help import draw_panel_help
        draw_panel_help(layout, self)

    def draw_header_preset(self, _context):
        # Only drawn if another add-on brings the hidden header back.
        self._draw_help(self.layout)

    def _draw_contents(self, layout, context, state):
        global _marked_names
        layout.use_property_split = False
        folder = current_folder(context, state)
        row = layout.row(align=True)
        row.menu(SUB_MT_bulk_anim_folders.bl_idname,
                 text=_short_path(folder) if folder else 'Choose an Animation Folder', icon='FILE_FOLDER')
        row.operator(SUB_OP_bulk_anim_refresh.bl_idname, text='', icon='FILE_REFRESH')
        if not folder:
            layout.label(text='Import a model to use its motion folder.', icon='INFO')
            return
        if _stale(context, state):
            _schedule_scan()
            done, total = _scan_progress
            layout.label(text=f'Reading animations, {done} of {total}' if total else 'Reading animations',
                         icon='TIME')
            if state.filled_folder != _key(folder):
                return
        if _key(folder) in _errors:
            layout.label(text=_errors[_key(folder)], icon='ERROR')
            return
        index = _indexes.get(_key(folder))
        if index is None:
            return
        if index.unreadable:
            layout.label(text=f'{_plural(len(index.unreadable), ("file", "files"))} could not be read.', icon='ERROR')
        if not index.files:
            layout.label(text='No .nuanmb files in this folder.', icon='INFO')
            self._draw_undo(layout, state)
            return

        job = build_job(state)
        problem, _marked_names, plan = _cached_plan(context, state, job)

        self._draw_files(layout, state)
        layout.row(align=True).prop(state, 'kind', expand=True)
        actions = layout.row(align=True)
        for action in ('REMOVE', 'RENAME', 'COPY') + (('FLAGS',) if state.kind == 'BONE' else ()):
            actions.prop_enum(state, 'action', action)
        getattr(self, f'_draw_{state.action.lower()}')(layout, context, state)
        layout.separator(factor=0.5)
        self._draw_apply(layout, state, job, plan, problem)
        self._draw_undo(layout, state)

    @staticmethod
    def _draw_files(layout, state):
        chosen = sum(item.selected for item in state.files)
        header, body = layout.panel('sub_bulk_anim_files', default_closed=True)
        total = len(state.files)
        header.label(text=f'Files: all {total}' if chosen == total else f'Files: {chosen} of {total}')
        if body is None:
            return
        body.prop(state, 'file_search', text='', icon='VIEWZOOM')
        body.template_list('SUB_UL_bulk_files', '', state, 'files', state, 'file_index', rows=5)
        _select_buttons(body, 'FILES', (('ALL', 'All Shown'), ('NONE', 'None Shown'), ('ONLY', 'Only Shown')))

    @staticmethod
    def _draw_track_list(layout, state):
        tracks = state.tracks
        row = layout.row(align=True)
        row.prop(state, 'search', text='', icon='VIEWZOOM')
        count = row.row()
        count.alignment = 'RIGHT'
        count.label(text=f'{sum(entry.selected for entry in tracks.entries)} selected')
        layout.template_list('SUB_UL_bulk_entries', '', tracks, 'entries', tracks, 'entry_index', rows=8)
        modes = [('ALL', 'All'), ('NONE', 'None'), ('INVERT', 'Invert')]
        if state.kind == 'BONE':
            modes.append(('CENTER', '"C"'))
        _select_buttons(layout, 'ENTRIES', modes)

    @staticmethod
    def _draw_channels(layout, channels):
        row = layout.row(align=True)
        for channel in CHANNELS:
            row.prop(channels, channel, toggle=True)

    def _draw_remove(self, layout, _context, state):
        self._draw_track_list(layout, state)
        if state.kind != 'BONE':
            return
        self._draw_channels(layout, state.remove_channels)
        chosen = state.remove_channels.chosen()
        if len(chosen) == len(CHANNELS):
            text = "Deletes the bone's entry from the file."
        elif chosen:
            names = [state.remove_channels.bl_rna.properties[c].name for c in CHANNELS if c in chosen]
            text = f'Resets {" and ".join(names)} to rest only.'
        else:
            text = 'Pick at least one channel.'
        layout.label(text=text, icon='INFO')
        layout.prop(state, 'keep_children')
        if state.keep_children or len(chosen) != len(CHANNELS):
            layout.prop(state, 'skeleton_path')

    def _draw_flags(self, layout, _context, state):
        self._draw_track_list(layout, state)
        col = layout.box().column(align=True)
        for flag in core.FLAGS:
            split = col.split(factor=0.55)
            split.label(text=state.bl_rna.properties[flag].name)
            split.row(align=True).prop(state, flag, expand=True)

    @staticmethod
    def _draw_active_name(layout, rows, index, name):
        """The active row at full width, since long names don't fit in the list."""
        if 0 <= index < len(rows):
            col = layout.column(align=True)
            col.label(text=rows[index].name)
            col.prop(rows[index], name, text='', icon='FORWARD')

    def _draw_rename(self, layout, _context, state):
        tracks = state.tracks
        row = layout.row(align=True)
        row.prop(state, 'find', text='', placeholder='Find')
        row.prop(state, 'replace', text='', placeholder='Replace')
        button = row.row(align=True)
        button.enabled = bool(state.find)
        button.operator(SUB_OP_bulk_anim_names.bl_idname, text='Replace').mode = 'REPLACE'
        layout.prop(state, 'search', text='', icon='VIEWZOOM')
        layout.template_list('SUB_UL_bulk_renames', '', tracks, 'entries', tracks, 'entry_index', rows=8)
        self._draw_active_name(layout, tracks.entries, tracks.entry_index, 'new_name')
        layout.operator(SUB_OP_bulk_anim_names.bl_idname, text='Clear Renames').mode = 'CLEAR'

    def _draw_copy(self, layout, _context, state):
        tracks = state.tracks
        layout.prop(state, 'source_folder')
        source = _absolute(state.source_folder)
        if not source:
            layout.label(text='Choose the folder to copy tracks from.', icon='INFO')
            return
        if _key(source) in _errors:
            layout.label(text=_errors[_key(source)], icon='ERROR')
            return
        names = {name.casefold() for name in _indexes.get(_key(source), core.FolderIndex()).files}
        matched = sum(item.name.casefold() in names for item in state.files)
        layout.label(text=f'{matched} of {len(state.files)} files match by name.', icon='INFO')
        layout.prop(state, 'search', text='', icon='VIEWZOOM')
        layout.template_list('SUB_UL_bulk_pairs', '', tracks, 'pairs', tracks, 'pair_index', rows=8)
        self._draw_active_name(layout, tracks.pairs, tracks.pair_index, 'target')
        row = layout.row(align=True)
        _select_buttons(row, 'PAIRS', (('ALL', 'All'), ('NONE', 'None')))
        row.operator(SUB_OP_bulk_anim_names.bl_idname, text='Auto Match').mode = 'MATCH'
        if state.kind == 'BONE':
            self._draw_channels(layout, state.copy_channels)
            chosen = state.copy_channels.chosen()
            if not chosen:
                layout.label(text='Pick at least one channel.', icon='INFO')
            elif len(chosen) != len(CHANNELS):
                layout.prop(state, 'skeleton_path')
        _labelled_row(layout, state, 'if_exists')
        layout.prop(state, 'fit_length')

    @staticmethod
    def _draw_apply(layout, state, job, plan, problem):
        _labelled_row(layout, state, 'save_to')
        if state.save_to == 'SAME':
            layout.prop(state, 'backup')
        else:
            layout.prop(state, 'output_folder', text='')
        if problem:
            row = layout.row()
            row.alert = True
            row.label(text=problem, icon='ERROR')
        button = layout.row()
        button.scale_y = 1.3
        button.enabled = bool(plan) and not problem
        verb = {'REMOVE': 'Remove From', 'RENAME': 'Rename In', 'COPY': 'Copy Into', 'FLAGS': 'Set Flags In'}
        button.operator(
            SUB_OP_bulk_anim_apply.bl_idname, icon='CHECKMARK',
            text=f'{verb[job.action]} {_plural(len(plan), ("File", "Files"))}' if plan else 'Nothing to Change')
        layout.prop(state, 'show_preview')
        if state.show_preview:
            col = layout.box().column(align=True)
            for name, _source, count in plan[:_PREVIEW_ROWS]:
                row = col.row()
                row.label(text=name.removesuffix('.nuanmb'))
                right = row.row()
                right.alignment = 'RIGHT'
                right.label(text=_plural(count, NOUNS[job.kind]))
            if len(plan) > _PREVIEW_ROWS:
                col.label(text=f'and {len(plan) - _PREVIEW_ROWS} more')
            elif not plan:
                col.label(text='No file would change.')

    @staticmethod
    def _draw_undo(layout, state):
        if state.result:
            lines = state.result.split('\n')
            col = layout.box().column(align=True)
            row = col.row()
            row.alert = state.result_failed
            row.label(text=lines[0], icon='ERROR' if state.result_failed else 'CHECKMARK')
            row.operator(SUB_OP_bulk_anim_dismiss.bl_idname, text='', icon='X', emboss=False)
            for line in lines[1:6]:
                col.label(text=line)
            if len(lines) > 6:
                col.label(text=f'and {len(lines) - 6} more in the console')
            col.label(text='Import an animation again to see its changes.', icon='INFO')
        if state.backup_path:
            layout.operator(
                SUB_OP_bulk_anim_undo.bl_idname, icon='LOOP_BACK',
                text=f'Undo Last Edit ({_plural(state.backup_count, ("File", "Files"))})')


classes = (
    SUB_PG_bulk_file,
    SUB_PG_bulk_entry,
    SUB_PG_bulk_pair,
    SUB_PG_bulk_kind,
    SUB_PG_bulk_channels,
    SUB_PG_bulk_anim,
    SUB_OP_bulk_anim_choose_folder,
    SUB_OP_bulk_anim_use_folder,
    SUB_OP_bulk_anim_refresh,
    SUB_OP_bulk_anim_select,
    SUB_OP_bulk_anim_names,
    SUB_OP_bulk_anim_apply,
    SUB_OP_bulk_anim_undo,
    SUB_OP_bulk_anim_dismiss,
    SUB_OP_bulk_anim_open,
    SUB_UL_bulk_files,
    SUB_UL_bulk_entries,
    SUB_UL_bulk_renames,
    SUB_UL_bulk_pairs,
    SUB_MT_bulk_anim_folders,
    SUB_PT_bulk_animation,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.sub_bulk_anim = PointerProperty(type=SUB_PG_bulk_anim)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)


def unregister():
    if bpy.app.timers.is_registered(_scan_tick):
        bpy.app.timers.unregister(_scan_tick)
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    _clear_caches()
    if hasattr(bpy.types.WindowManager, 'sub_bulk_anim'):
        del bpy.types.WindowManager.sub_bulk_anim
    for cls in reversed(classes):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass
