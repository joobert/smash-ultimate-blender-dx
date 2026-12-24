"""Bulk Animation Files: folder edits, backups, and the Prep panel."""
from math import cos, sin
from pathlib import Path

import numpy

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
import anim_layers_fixture as F

ssbh = importlib.import_module(MODULE + '.dependencies.ssbh_data_py')
core = importlib.import_module(MODULE + '.source.anim.bulk.core')
math3 = importlib.import_module(MODULE + '.source.anim.bulk.transforms')
ui = importlib.import_module(MODULE + '.source.anim.bulk.ui')
api, skel = ssbh.anim_data, ssbh.skel_data
state = bpy.context.window_manager.sub_bulk_anim
ssp = bpy.context.scene.sub_scene_properties
Job = core.Job
PARENTS = {'Trans': None, 'LegC': 'Trans', 'LegL': 'LegC', 'KneeL': 'LegL', 'S_Tail': 'LegC'}


def spin(angle):
    return [0.0, 0.0, sin(angle / 2), cos(angle / 2)]


def key(x=0.0, angle=0.0, scale=1.0):
    return api.Transform([scale] * 3, spin(angle), [float(x), 0.0, 0.0])


def animation(frames, groups):
    anim = api.AnimData()
    anim.final_frame_index = float(frames - 1)
    for kind, nodes in groups.items():
        group = api.GroupData(getattr(api.GroupType, kind))
        for name, tracks in nodes.items():
            node = api.NodeData(name)
            for track_name, values in tracks.items():
                track = api.TrackData(track_name)
                track.values = values
                node.tracks.append(track)
            group.nodes.append(node)
        anim.groups.append(group)
    return anim


def bones(**tracks):
    return {'Transform': {name: {'Transform': values} for name, values in tracks.items()}}


def tracks(anim, kind='BONE'):
    return {node.name: node.tracks[0] for node in core._nodes(anim, kind)}


def write_skeleton(path):
    data, names = skel.SkelData(), list(PARENTS)
    for number, (name, parent) in enumerate(PARENTS.items()):
        rest = math3.compose([1.0, number * 0.5, 0.0], spin(0.2 * number), [1.0] * 3)
        stored = numpy.array(rest, dtype=numpy.float32).T.copy()
        data.bones.append(skel.BoneData(name, stored, None if parent is None else names.index(parent)))
    data.save(str(path))


def world(anim, skeleton, name, frame):
    """World matrix from the file alone, following the game's scale rules."""
    found = tracks(anim)
    result = math3.IDENTITY
    chain = []
    while name is not None:
        chain.append(name)
        name = PARENTS[name]
    for bone in reversed(chain):
        track, parent = found.get(bone), found.get(PARENTS[bone])
        if track is None:
            result = math3.multiply(result, skeleton.rests[bone])
            continue
        value = math3.at(list(track.values), frame)
        scale = (1.0, 1.0, 1.0)
        if track.compensate_scale and parent is not None:
            scale = math3.at(list(parent.values), frame).scale
        result = math3.multiply(result, math3.compose(value.translation, value.rotation, value.scale, scale))
    return result


def check_remove(root):
    path = root / 'model.nusktb'
    write_skeleton(path)
    skeleton = math3.read_skeleton(path)

    def source():
        anim = animation(3, bones(
            LegC=[key(1, 0.1 * f, 1 + 0.2 * f) for f in range(3)], LegL=[key(2, 0.3 * f) for f in range(3)]))
        tracks(anim)['LegL'].compensate_scale = True
        return anim

    before = source()
    for channels in (core.CHANNELS, ('rotation',), ('translation', 'scale')):
        anim = source()
        job = Job('BONE', 'REMOVE', names=frozenset({'LegC'}), channels=frozenset(channels), keep_children=True)
        assert core.edit_animation(anim, job, None, skeleton) == (1, []), channels
        found = tracks(anim)
        assert ('LegC' in found) == (len(channels) < 3), channels
        # Children stay, and the game keeps driving the swing bone.
        assert 'LegL' in found and 'S_Tail' not in found and 'KneeL' not in found
        for frame in range(3):
            for bone in ('LegL', 'KneeL'):
                shift = math3.difference(world(before, skeleton, bone, frame), world(anim, skeleton, bone, frame))
                assert shift < 1e-4, (channels, bone, frame, shift)
        if len(channels) < 3:
            rest = skeleton.rest_transform('LegC')
            for frame in range(3):
                new, old = (math3.at(list(tracks(a)['LegC'].values), frame) for a in (anim, before))
                for channel in core.CHANNELS:
                    wanted = getattr(rest if channel in channels else old, channel)
                    assert all(abs(a - b) < 1e-5 for a, b in zip(getattr(new, channel), wanted)), channel

    anim = source()
    core.edit_animation(anim, Job('BONE', 'REMOVE', names=frozenset({'LegC'})), None, None)
    assert list(tracks(anim)) == ['LegL'] and list(tracks(anim)['LegL'].values)[1].translation[0] == 2.0

    # Removing an unknown bone with Keep Children in Place warns instead of silently skipping.
    unknown = animation(2, bones(Extra=[key(1, 0.2), key(2, 0.3)]))
    count, notes = core.edit_animation(
        unknown, Job('BONE', 'REMOVE', names=frozenset({'Extra'}), keep_children=True), None, skeleton)
    assert count == 1 and any('Extra is not in the skeleton' in note for note in notes), (count, notes)


def check_flags_and_copy():
    anim = animation(2, bones(HaveL=[key()], HaveR=[key()]))
    tracks(anim)['HaveL'].transform_flags = api.TransformFlags(override_rotation=True)
    job = Job('BONE', 'FLAGS', names=frozenset({'HaveL', 'HaveR'}), flags={'override_scale': True})
    assert core.edit_animation(anim, job) == (2, [])
    assert core._flag_values(tracks(anim)['HaveL']) == (False, False, True, True, False)
    assert core.edit_animation(anim, job)[0] == 0, 'An unchanged file should not be written'

    source = animation(2, {**bones(HaveL=[key(5, 0.5), key(6, 0.5)]),
                           'Material': {'EyeL': {'CustomFloat0': [0.1, 0.2]}},
                           'Visibility': {'laugh': {'Visibility': [True, False]}}})
    tracks(source)['HaveL'].compensate_scale = True
    tracks(source)['HaveL'].transform_flags = api.TransformFlags(override_translation=True)

    def target():
        return animation(4, bones(HaveL=[key(1, 0.1)], Trans=[key()]))

    anim = target()
    job = Job('BONE', 'COPY', pairs={'HaveL': 'HaveNew'})
    assert core.edit_animation(anim, job, source) == (1, [])
    assert list(tracks(anim)) == ['HaveL', 'HaveNew', 'Trans']
    new = tracks(anim)['HaveNew']
    assert [v.translation[0] for v in new.values] == [5, 6, 6, 6]
    assert core._flag_values(new) == (True, True, False, False, False)

    anim = target()
    job = Job('BONE', 'COPY', pairs={'HaveL': 'HaveL'}, channels=frozenset({'rotation'}))
    core.edit_animation(anim, job, source)
    value = tracks(anim)['HaveL'].values[0]
    assert value.translation[0] == 1 and abs(value.rotation[2] - sin(0.25)) < 1e-6
    assert core._flag_values(tracks(anim)['HaveL']) == (False,) * 5

    job.replace = False
    assert core.edit_animation(target(), job, source)[0] == 0
    job.replace, job.fit_length = True, False
    count, notes = core.edit_animation(target(), job, source)
    assert count == 0 and 'length differs' in notes[0]

    anim = target()
    assert core.edit_animation(anim, Job('MAT', 'COPY', pairs={'EyeL': 'EyeR'}), source) == (1, [])
    assert [round(v, 3) for v in tracks(anim, 'MAT')['EyeR'].values] == [0.1, 0.2, 0.2, 0.2]
    assert len(tracks(source, 'MAT')['EyeL'].values) == 2, 'Source material track must not be mutated in place'
    assert core.edit_animation(anim, Job('VIS', 'COPY', pairs={'laugh': 'c_laugh'}), source) == (1, [])
    assert list(tracks(anim, 'VIS')['c_laugh'].values) == [True, False, False, False]
    assert core.edit_animation(anim, Job('VIS', 'REMOVE', names=frozenset({'c_laugh'}))) == (1, [])
    assert not any(group.group_type.name == 'Visibility' for group in anim.groups)


def set_rows(rows, names):
    for row in rows:
        row.selected = row.name in names


def draw():
    log = F.draw_panel(ui.PANEL_ID)
    for name, args, _kwargs in log:
        if name in {'prop', 'prop_search', 'prop_enum'} and len(args) >= 2:
            assert args[1] in args[0].bl_rna.properties, args[1]
        elif name == 'operator':
            category, _, operator = args[0].partition('.')
            assert hasattr(getattr(bpy.ops, category), operator), args[0]
    return ' | '.join(str(kwargs.get('text', '')) for _name, _args, kwargs in log)


def check_panel(root):
    motion, model = root / 'motion/body/c02', root / 'model/body/c00'
    motion.mkdir(parents=True)
    model.mkdir(parents=True)
    write_skeleton(model / 'model.nusktb')
    for name in ('a00wait1', 'c00attack11', 'j00win1'):
        groups = bones(LegC=[key(1, 0.4)], LegL=[key(2)]) if name != 'j00win1' else bones(LegL=[key(2)])
        groups['Visibility'] = {'face': {'Visibility': [True]}, 'laugh': {'Visibility': [False]}}
        animation(2, groups).save(str(motion / f'{name}.nuanmb'))
    (motion / 'broken.nuanmb').write_bytes(b'not an animation')
    originals = {path.name: path.read_bytes() for path in motion.glob('*.nuanmb')}

    def changed():
        return {name.split('.')[0] for name, data in originals.items() if (motion / name).read_bytes() != data}

    # The folder that came with the model is used without asking for it.
    ssp.animation_import_folder_path = str(motion)
    state.panel_expanded = True
    assert 'Reading animations' in draw() and bpy.app.timers.is_registered(ui._scan_tick)
    while ui._scan_tick() is not None:
        pass
    assert len(state.files) == 3 and [e.name for e in state.bone.entries] == ['LegC', 'LegL']
    assert Path(state.skeleton_path) == model / 'model.nusktb', state.skeleton_path
    text = draw()
    assert '1 file could not be read.' in text and 'Nothing to Change' in text

    assert bpy.ops.sub.bulk_anim_select(where='ENTRIES', mode='CENTER') == {'FINISHED'}
    state.show_preview = True
    assert "Deletes the bone's entry" in draw() and 'Remove From 2 Files' in draw()
    state.remove_channels.scale = False
    assert 'Resets Location and Rotation to rest only.' in draw()
    state.remove_channels.scale = True

    # Leaving a file out leaves it alone, and undo restores the exact bytes.
    state.file_search = 'attack'
    bpy.ops.sub.bulk_anim_select(where='FILES', mode='ONLY')
    assert state.bone.entries['LegC'].count == 1
    assert bpy.ops.sub.bulk_anim_apply() == {'FINISHED'}, state.result
    assert changed() == {'c00attack11'} and state.result == '1 file written', state.result
    assert 'LegC' not in tracks(api.read_anim(str(motion / 'c00attack11.nuanmb')))
    assert 'Undo Last Edit (1 File)' in draw()

    # Edits stack, and each undo steps back once.
    state.file_search = ''
    bpy.ops.sub.bulk_anim_select(where='FILES', mode='ALL')
    state.kind, state.action = 'VIS', 'RENAME'
    state.vis.entries['face'].new_name = 'laugh'
    assert 'Two tracks would be named laugh' in draw()
    try:
        bpy.ops.sub.bulk_anim_apply()
        raise AssertionError('A name conflict was written')
    except RuntimeError as error:
        assert 'Two tracks' in str(error)
    state.vis.entries['face'].new_name = ' '
    assert state.vis.entries['face'].new_name == 'face'
    state.find, state.replace = 'FA', 'hero_fa'
    bpy.ops.sub.bulk_anim_names(mode='REPLACE')
    assert bpy.ops.sub.bulk_anim_apply() == {'FINISHED'}
    assert changed() == {'a00wait1', 'c00attack11', 'j00win1'}
    assert [e.name for e in state.vis.entries] == ['hero_face', 'laugh']
    assert bpy.ops.sub.bulk_anim_undo() == {'FINISHED'} and changed() == {'c00attack11'}
    assert bpy.ops.sub.bulk_anim_undo() == {'FINISHED'} and not changed()
    assert not (motion / core.BACKUP_FOLDER).exists() and not state.backup_path

    # Another folder can be edited without changing the Animation I/O folder,
    # and pending renames / selections do not leak across folders.
    state.vis.entries['face'].new_name = 'stale_name'
    state.vis.entries['face'].selected = True
    other = root / 'other'
    other.mkdir()
    animation(1, {'Visibility': {'hero_laugh': {'Visibility': [True]}, 'face': {'Visibility': [True]}}}).save(
        str(other / 'a00wait1.nuanmb'))
    bpy.ops.sub.bulk_anim_choose_folder(directory=str(other))
    ui.read_folders_now(bpy.context)
    assert [e.name for e in state.vis.entries] == ['face', 'hero_laugh']
    assert ssp.animation_import_folder_path == str(motion)
    assert state.vis.entries['face'].new_name == 'face' and not state.vis.entries['face'].selected

    assert bpy.ops.sub.bulk_anim_open() == {'FINISHED'}
    assert (state.kind, state.action, ssp.ui_hub_tab) == ('VIS', 'COPY', 'PREP')
    state.source_folder = str(motion)
    ui.read_folders_now(bpy.context)
    assert [(p.name, p.target) for p in state.vis.pairs] == [('face', 'face'), ('laugh', 'laugh')]
    bpy.ops.sub.bulk_anim_names(mode='MATCH')
    assert state.vis.pairs['laugh'].target == 'hero_laugh'
    set_rows(state.vis.pairs, {'laugh'})
    assert '1 of 1 files match by name.' in draw()
    state.save_to = 'OTHER'
    assert 'Choose an output folder' in draw()
    state.output_folder = str(motion)
    assert 'source folder' in draw()
    state.output_folder = str(root / 'out')
    before = (other / 'a00wait1.nuanmb').read_bytes()
    assert bpy.ops.sub.bulk_anim_apply() == {'FINISHED'}
    # Writing again into Other Folder replaces without leaving hidden _bulk_backups there.
    assert bpy.ops.sub.bulk_anim_apply() == {'FINISHED'}
    assert not (root / 'out' / core.BACKUP_FOLDER).exists()
    assert (other / 'a00wait1.nuanmb').read_bytes() == before
    written = api.read_anim(str(root / 'out/a00wait1.nuanmb'))
    assert list(tracks(written, 'VIS')['hero_laugh'].values) == [False]

    # Partial-channel Bone Copy exposes skeleton_path and warns when all channels are off.
    state.kind, state.action = 'BONE', 'COPY'
    state.copy_channels.scale = False
    log = F.draw_panel(ui.PANEL_ID)
    assert any(c[0] == 'prop' and len(c[1]) >= 2 and c[1][1] == 'skeleton_path' for c in log)
    state.copy_channels.translation = state.copy_channels.rotation = False
    assert 'Pick at least one channel.' in draw()
    state.copy_channels.translation = state.copy_channels.rotation = state.copy_channels.scale = True

    # poll() tolerates minimal contexts without window_manager.
    from types import SimpleNamespace
    panel_cls = bpy.types.Panel.bl_rna_get_subclass_py(ui.PANEL_ID)
    assert panel_cls.poll(SimpleNamespace(scene=bpy.context.scene))

    for kind in core.GROUPS:
        state.kind = kind
        for action in ('REMOVE', 'RENAME', 'COPY') + (('FLAGS',) if kind == 'BONE' else ()):
            state.action = action
            draw()
    state.kind, state.action = 'BONE', 'FLAGS'
    state.kind = 'MAT'
    assert state.action == 'REMOVE'

    bpy.ops.sub.bulk_anim_use_folder(folder=str(motion))
    assert not state.folder_override
    ssp.animation_import_folder_path = str(root / 'missing')
    ui.read_folders_now(bpy.context)
    assert 'does not exist' in draw()


with tempfile.TemporaryDirectory() as folder:
    check_remove(Path(folder))
    check_flags_and_copy()
    check_panel(Path(folder))
addon_utils.disable(MODULE, default_set=False)
assert not hasattr(bpy.types.WindowManager, 'sub_bulk_anim')
assert not ui._indexes and not ui._errors and not core._track_cache
print('BULK ANIMATION TEST PASSED')
