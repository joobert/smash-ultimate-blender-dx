"""Read, plan and edit folders of .nuanmb files. No UI and no bpy.data access."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ....dependencies import ssbh_data_py
from ..visibility_port import _copy_visibility
from .transforms import CHANNELS, merge_channels, preserve_children

GROUPS = {'BONE': 'Transform', 'VIS': 'Visibility', 'MAT': 'Material'}
FLAGS = ('compensate_scale', 'override_translation', 'override_rotation',
         'override_scale', 'override_compensate_scale')
# LegC and ClavicleC must stay at rest: animating them breaks flip.prc.
CENTER_BONES = frozenset({'legc', 'legcl', 'legcr', 'claviclec', 'claviclecl', 'claviclecr'})
BACKUP_FOLDER = '_bulk_backups'
_MANIFEST = 'files.json'


# ---------------------------------------------------------------------------
# Reading folders
# ---------------------------------------------------------------------------


@dataclass
class FolderIndex:
    # {file name: {kind: {track name: flag values for bones, else None}}}
    files: dict = field(default_factory=dict)
    unreadable: dict = field(default_factory=dict)

    def names(self, kind):
        """{track name: number of files that have it}, sorted by name."""
        counts = {}
        for tracks in self.files.values():
            for name in tracks[kind]:
                counts[name] = counts.get(name, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: item[0].casefold()))


_track_cache = {}  # {path: ((mtime, size), tracks)}


def clear_cache():
    _track_cache.clear()


def cache_animation(path, animation):
    """Record a freshly saved animation in the track cache so it is not re-parsed."""
    try:
        _track_cache[str(path)] = (_stamp(Path(path)), _describe(animation))
    except OSError:
        _track_cache.pop(str(path), None)


def _nodes(animation, kind):
    return [node for group in animation.groups if group.group_type.name == GROUPS[kind] for node in group.nodes]


def _transform_track(node):
    return next((track for track in node.tracks if track.name == 'Transform' and len(track.values)), None)


def _flag_values(track):
    return (track.compensate_scale, *(getattr(track.transform_flags, flag) for flag in FLAGS[1:]))


def _describe(animation):
    tracks = {kind: {node.name: None for node in _nodes(animation, kind)} for kind in GROUPS}
    for node in _nodes(animation, 'BONE'):
        track = _transform_track(node)
        if track is not None:
            tracks['BONE'][node.name] = _flag_values(track)
    return tracks


def index_folder(folder):
    """Generator: yields (done, total) per file and returns a FolderIndex.

    Files that did not change since they were last read are not read again.
    """
    index = FolderIndex()
    paths = sorted(
        (path for path in Path(folder).iterdir() if path.suffix.casefold() == '.nuanmb' and path.is_file()),
        key=lambda path: path.name.casefold())
    for number, path in enumerate(paths, 1):
        try:
            stamp = _stamp(path)
            cached = _track_cache.get(str(path))
            if cached is None or cached[0] != stamp:
                cached = (stamp, _describe(ssbh_data_py.anim_data.read_anim(str(path))))
                _track_cache[str(path)] = cached
            index.files[path.name] = cached[1]
        except Exception as error:
            index.unreadable[path.name] = str(error)
        yield number, len(paths)
    return index


def find_skeleton(folder):
    """Guess the model.nusktb that goes with a motion folder, or return ''."""
    folder = Path(folder)
    candidates = [folder / 'model.nusktb']
    parts = list(folder.parts)
    for i in range(len(parts) - 1, -1, -1):
        if parts[i].casefold() == 'motion':
            model = Path(*parts[:i], 'model', *parts[i + 1:])
            # A costume can have its own motions but share c00's model.
            candidates += [model / 'model.nusktb', model.parent / 'c00' / 'model.nusktb']
            break
    return next((str(path) for path in candidates if path.is_file()), '')


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


@dataclass
class Job:
    """One edit, applied to many files."""

    kind: str  # a key of GROUPS
    action: str  # REMOVE, RENAME, COPY or FLAGS
    names: frozenset = frozenset()
    renames: dict = field(default_factory=dict)
    pairs: dict = field(default_factory=dict)  # {source name: target name}
    channels: frozenset = frozenset(CHANNELS)
    keep_children: bool = False
    replace: bool = True
    fit_length: bool = True
    flags: dict = field(default_factory=dict)  # {flag name: bool}

    @property
    def all_channels(self):
        return self.channels == frozenset(CHANNELS)

    @property
    def needs_skeleton(self):
        return self.kind == 'BONE' and self.action == 'REMOVE' and (self.keep_children or not self.all_channels)


def count_changes(job, file_tracks, source_tracks=None):
    """How many tracks ``job`` edits in a file, from the folder index alone."""
    tracks = file_tracks[job.kind]
    if job.action == 'REMOVE':
        return sum(name in tracks for name in job.names) if job.channels else 0
    if job.action == 'RENAME':
        return sum(name in tracks for name in job.renames)
    if job.action == 'FLAGS':
        wanted = [(FLAGS.index(flag), value) for flag, value in job.flags.items()]
        return sum(
            any(tracks[name][i] != value for i, value in wanted)
            for name in job.names if tracks.get(name) is not None)
    if source_tracks is None or (job.kind == 'BONE' and not job.channels):
        return 0
    available = {name.casefold() for name in source_tracks[job.kind]}
    existing = set() if job.replace else {name.casefold() for name in tracks}
    return sum(old.casefold() in available and new.casefold() not in existing for old, new in job.pairs.items())


def rename_conflicts(job, files):
    """New names that would leave two tracks with one name in the same file."""
    conflicts = set()
    for file_tracks in files:
        tracks = file_tracks[job.kind]
        renamed = {job.renames[name] for name in tracks if name in job.renames}
        if not renamed:
            continue
        seen = {}
        for name in tracks:
            key = job.renames.get(name, name).casefold()
            seen[key] = seen.get(key, 0) + 1
        conflicts.update(name for name in renamed if seen[name.casefold()] > 1)
    return conflicts


# ---------------------------------------------------------------------------
# Editing one animation
# ---------------------------------------------------------------------------


def _drop_nodes(animation, kind, names):
    """Remove tracks by name, and the group once it is empty."""
    groups = []
    for group in animation.groups:
        if group.group_type.name == GROUPS[kind]:
            group.nodes = [node for node in group.nodes if node.name not in names]
            if not len(group.nodes):
                continue
        groups.append(group)
    animation.groups = groups


def _add_node(animation, kind, node):
    api = ssbh_data_py.anim_data
    group = next((group for group in animation.groups if group.group_type.name == GROUPS[kind]), None)
    if group is None:
        group = api.GroupData(getattr(api.GroupType, GROUPS[kind]))
        animation.groups.append(group)
    nodes = [*group.nodes, node]
    # Bones are stored in name order.
    group.nodes = sorted(nodes, key=lambda entry: entry.name) if kind == 'BONE' else nodes


def _add_bone(animation, name, values, compensate_scale=False, flags=None):
    api = ssbh_data_py.anim_data
    track = api.TrackData('Transform')
    track.compensate_scale = compensate_scale
    track.transform_flags = flags if flags is not None else api.TransformFlags()
    track.values = list(values)
    node = api.NodeData(name)
    node.tracks = [track]
    _add_node(animation, 'BONE', node)


def _remove_bones(animation, job, skeleton):
    nodes = {node.name: node for node in _nodes(animation, 'BONE')}
    tracks = {name: track for name, node in nodes.items() if (track := _transform_track(node)) is not None}
    chosen = [name for name in nodes if name in job.names]
    notes, removed, reset = [], set(), {}
    if job.all_channels:
        removed = set(chosen)
        if job.keep_children and skeleton is not None:
            for name in chosen:
                if name not in skeleton:
                    notes.append(f'{name} is not in the skeleton')
    else:
        for name in chosen:
            if name not in skeleton:
                notes.append(f'{name} is not in the skeleton')
            elif name in tracks:
                reset[name] = merge_channels(
                    list(tracks[name].values), [skeleton.rest_transform(name)], job.channels)
    preserved = {}
    if job.keep_children and (removed or reset):
        preserved, inexact = preserve_children(skeleton, tracks, removed, reset)
        if inexact:
            notes.append(f'could not keep {", ".join(inexact)} exactly in place')
    for name, values in reset.items():
        tracks[name].values = values
    _drop_nodes(animation, 'BONE', removed | preserved.keys())
    for name, (values, compensate_scale) in preserved.items():
        _add_bone(animation, name, values, compensate_scale)
    return len(removed) + len(reset), notes


def _fit(values, frames):
    """Trim or hold per-frame values. A single value already covers any length."""
    values = list(values)
    if len(values) <= 1:
        return values
    return values[:frames] + [values[-1]] * (frames - len(values))


def _copy_bones(animation, job, skeleton, pairs):
    api = ssbh_data_py.anim_data
    frames = int(animation.final_frame_index) + 1
    existing = {node.name.casefold(): node for node in _nodes(animation, 'BONE')}
    copied, notes = 0, []
    for node, target_name in pairs:
        track = _transform_track(node)
        if track is None:
            continue
        values, flags, compensate = _fit(track.values, frames), track.transform_flags, track.compensate_scale
        old = existing.get(target_name.casefold())
        if old is not None:
            target_name = old.name
        if not job.all_channels:
            target = None if old is None else _transform_track(old)
            if target is not None:
                base, flags, compensate = list(target.values), target.transform_flags, target.compensate_scale
            elif skeleton is not None and target_name in skeleton:
                base, flags, compensate = [skeleton.rest_transform(target_name)], api.TransformFlags(), False
            else:
                notes.append(f'{target_name} has no track to add to and is not in the skeleton')
                continue
            # The override flag decides whether a channel's values are used at all.
            for channel in job.channels:
                setattr(flags, f'override_{channel}', getattr(track.transform_flags, f'override_{channel}'))
            values = merge_channels(base, values, job.channels)
        _drop_nodes(animation, 'BONE', {target_name})
        _add_bone(animation, target_name, values, compensate, flags)
        copied += 1
    return copied, notes


def _copy_materials(animation, pairs):
    api = ssbh_data_py.anim_data
    frames = int(animation.final_frame_index) + 1
    existing = {node.name.casefold(): node for node in _nodes(animation, 'MAT')}
    copied = 0
    for node, target_name in pairs:
        if not node.tracks:
            continue
        copied_tracks = []
        for track in node.tracks:
            new_track = api.TrackData(track.name)
            new_track.values = _fit(track.values, frames)
            copied_tracks.append(new_track)
        old = existing.get(target_name.casefold())
        if old is not None:
            old.tracks = copied_tracks
        else:
            new = api.NodeData(target_name)
            new.tracks = copied_tracks
            _add_node(animation, 'MAT', new)
        copied += 1
    return copied, []


def _copy_tracks(animation, source, job, skeleton):
    if animation.final_frame_index != source.final_frame_index and not job.fit_length:
        return 0, [f'skipped, length differs ({int(source.final_frame_index) + 1} and '
                   f'{int(animation.final_frame_index) + 1} frames)']
    wanted = {old.casefold(): new for old, new in job.pairs.items()}
    if not job.replace:
        existing = {node.name.casefold() for node in _nodes(animation, job.kind)}
        wanted = {old: new for old, new in wanted.items() if new.casefold() not in existing}
    if job.kind == 'VIS':
        names, _reason = _copy_visibility(source, animation, wanted, True)
        return len(names), []
    pairs = [(node, wanted[node.name.casefold()])
             for node in _nodes(source, job.kind) if node.name.casefold() in wanted]
    if job.kind == 'MAT':
        return _copy_materials(animation, pairs)
    return _copy_bones(animation, job, skeleton, pairs)


def _set_flags(animation, job):
    changed = 0
    for node in _nodes(animation, 'BONE'):
        track = _transform_track(node) if node.name in job.names else None
        if track is None:
            continue
        before = _flag_values(track)
        flags = track.transform_flags
        for flag, value in job.flags.items():
            setattr(track if flag == 'compensate_scale' else flags, flag, value)
        track.transform_flags = flags
        changed += _flag_values(track) != before
    return changed, []


def _rename(animation, job):
    renamed = [node for node in _nodes(animation, job.kind) if node.name in job.renames]
    for node in renamed:
        node.name = job.renames[node.name]
    if renamed and job.kind == 'BONE':
        for group in animation.groups:
            if group.group_type.name == 'Transform':
                group.nodes = sorted(group.nodes, key=lambda entry: entry.name)
    return len(renamed), []


def edit_animation(animation, job, source=None, skeleton=None):
    """Apply ``job`` in place. Returns (tracks changed, notes for the user)."""
    if job.action == 'COPY':
        return _copy_tracks(animation, source, job, skeleton)
    if job.action == 'FLAGS':
        return _set_flags(animation, job)
    if job.action == 'RENAME':
        return _rename(animation, job)
    if job.kind == 'BONE':
        return _remove_bones(animation, job, skeleton)
    before = len(_nodes(animation, job.kind))
    _drop_nodes(animation, job.kind, job.names)
    return before - len(_nodes(animation, job.kind)), []


# ---------------------------------------------------------------------------
# Writing and undoing
# ---------------------------------------------------------------------------


def _stamp(path):
    stat = path.stat()
    return [stat.st_mtime_ns, stat.st_size]


class Writer:
    """Saves files one at a time, keeping what each one replaced."""

    def __init__(self, folder, backup):
        self.folder = Path(folder)
        self.written = {}
        self.backup = None
        if backup:
            root = self.folder / BACKUP_FOLDER
            name = datetime.now().strftime('%Y-%m-%d_%H%M%S')
            number, self.backup = 1, root / name
            while self.backup.exists():
                number += 1
                self.backup = root / f'{name}_{number}'

    def save(self, animation, name):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / name
        # Write beside the original first, so a failed save never leaves half a file.
        staged = self.folder / f'{name}.tmp'
        backed_up = None
        try:
            animation.save(str(staged))
            if self.backup is not None and path.exists():
                self.backup.mkdir(parents=True, exist_ok=True)
                # Not named .nuanmb, so folder scans never list backups as animations.
                backed_up = self.backup / f'{name}.bak'
                shutil.copy2(path, backed_up)
            os.replace(staged, path)
            if backed_up is not None:
                self.written[name] = _stamp(path)
                (self.backup / _MANIFEST).write_text(json.dumps(self.written), encoding='utf-8')
                backed_up = None
        finally:
            if backed_up is not None:
                backed_up.unlink(missing_ok=True)
            staged.unlink(missing_ok=True)


def latest_backup(folder):
    """The newest backup that can be restored, or None."""
    root = Path(folder) / BACKUP_FOLDER
    if not root.is_dir():
        return None
    runs = [path / _MANIFEST for path in root.iterdir() if (path / _MANIFEST).is_file()]
    return max(runs, key=lambda path: path.stat().st_mtime_ns).parent if runs else None


def backup_files(backup):
    """({file name: backup path}, [files that changed again after the edit])."""
    backup = Path(backup)
    folder = backup.parent.parent
    written = json.loads((backup / _MANIFEST).read_text(encoding='utf-8'))
    files = {path.name.removesuffix('.bak'): path for path in sorted(backup.glob('*.bak'))}
    changed = [name for name in files
               if (folder / name).exists() and _stamp(folder / name) != written.get(name)]
    return files, changed


def restore_backup(backup):
    """Put back every file in ``backup``, then delete it. Returns the file count."""
    backup = Path(backup)
    folder = backup.parent.parent
    files, _changed = backup_files(backup)
    for name, path in files.items():
        staged = folder / f'{name}.tmp'
        try:
            shutil.copy2(path, staged)
            os.replace(staged, folder / name)
        finally:
            staged.unlink(missing_ok=True)
    shutil.rmtree(backup)
    if not any(backup.parent.iterdir()):
        backup.parent.rmdir()
    return len(files)
