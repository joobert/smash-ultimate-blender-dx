"""Open files from Ultimate Studio and send them back, with a socket standing in for Studio.

The parts that need a real model run on the first folder in SUB_TEST_MODEL_DIRS
(game files can't be committed). Everything is done on a copy of it.
"""
from pathlib import Path
import importlib
import json
import os
import shutil
import sys
import tempfile
from types import SimpleNamespace

link_dir = tempfile.TemporaryDirectory(prefix='sub_link_test_')
os.environ['SMASH_LINK_DIR'] = link_dir.name

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

protocol = importlib.import_module(MODULE + '.source.link.protocol')
receive = importlib.import_module(MODULE + '.source.link.receive')
send = importlib.import_module(MODULE + '.source.link.send')
anim_state = importlib.import_module(MODULE + '.source.link.anim_state')
state = importlib.import_module(MODULE + '.source.core.user_state')
context = bpy.context
ssp = context.scene.sub_scene_properties

# Background Blender must not listen or claim the user's record.
assert receive._listener is None and not protocol.read_record('blender')

for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj)
assert send.subject(context) is None and send.subjects(context) == [] and not bpy.ops.sub.link_send.poll()


class Layout:
    """Records the buttons a draw function makes."""

    def __init__(self):
        self.texts = []

    def row(self, **_):
        return self

    def separator(self):
        pass

    def menu(self, name, **_):
        self.texts.append(name)

    def operator(self, idname, text='', **_):
        self.texts.append(text)
        return SimpleNamespace()


def drawn(draw, alignment='RIGHT'):
    layout = Layout()
    draw(SimpleNamespace(layout=layout), SimpleNamespace(
        scene=context.scene, view_layer=context.view_layer, region=SimpleNamespace(alignment=alignment)))
    return layout.texts


assert drawn(send.draw_top_bar) == [], 'nothing to open: no button'

# What was extracted from a data.arc is never written to.
game_files = importlib.import_module(MODULE + '.source.core.game_files')
assert send.is_read_only(str(game_files.cache_folder() / 'arc/fighter/x/model/body/c00'), context)
assert not send.is_read_only(link_dir.name, context)

folders = [Path(p) for p in os.environ.get('SUB_TEST_MODEL_DIRS', '').split(os.pathsep) if p.strip()]
if not folders:
    print('LINK MODEL TEST SKIPPED: set SUB_TEST_MODEL_DIRS to a model folder')
    sys.exit(0)

work = tempfile.TemporaryDirectory(prefix='sub_link_model_')
mod = Path(work.name) / 'mod' / 'fighter' / 'x' / 'model' / 'body' / 'c00'
shutil.copytree(folders[0], mod)
before = {p.name: p.read_bytes() for p in mod.iterdir()}


def armatures():
    return [o for o in bpy.data.objects if o.type == 'ARMATURE']


def open_from_studio(items, existing='KEEP'):
    return bpy.ops.sub.link_open('EXEC_DEFAULT', request=json.dumps({'items': items}), existing=existing)


def fails(operation, reason):
    try:
        operation()
    except RuntimeError as error:
        assert reason in str(error), error
    else:
        raise AssertionError(f'expected: {reason}')


model = {'kind': 'model', 'path': str(mod)}
fails(lambda: open_from_studio([{'kind': 'model', 'path': str(mod / 'gone')}, {'kind': 'exe', 'path': __file__}]),
      'no longer there')

# A mod folder with only some files borrows the rest: each model file from exactly where
# Studio found it, and the textures from the folder it names.
ssbh = importlib.import_module(MODULE + '.dependencies.ssbh_data_py')
partial, elsewhere = Path(work.name) / 'partial' / 'c01', Path(work.name) / 'elsewhere'
partial.mkdir(parents=True)
elsewhere.mkdir()
shutil.copy(mod / 'model.numatb', partial)
skel = ssbh.skel_data.read_skel(str(mod / 'model.nusktb'))
skel.bones.append(ssbh.skel_data.BoneData('OnlyElsewhere', skel.bones[0].transform, 0))
skel.save(str(elsewhere / 'model.nusktb'))
assert open_from_studio([{'kind': 'model', 'path': str(partial), 'fallback': str(mod), 'inherited': [
    str(elsewhere / 'model.nusktb'), str(mod / 'model.numshb'), str(mod / 'model.numdlb')]}]) == {'FINISHED'}
borrowed = receive.armature_for_folder(context, str(partial))
assert any(child.type == 'MESH' for child in borrowed.children) and 'OnlyElsewhere' in borrowed.data.bones
assert ssp.model_import_nusktb_file_name == '' and list(partial.iterdir()) == [partial / 'model.numatb']
assert not list(mod.glob('*.nutexb')) or any(image.has_data or image.size[0] > 4 for image in bpy.data.images)
receive._remove_model(borrowed)
assert not armatures()

assert open_from_studio([model]) == {'FINISHED'}
rig, = armatures()
assert ssp.ui_hub_tab == 'MODEL' and context.view_layer.objects.active == rig
assert receive.armature_for_folder(context, str(mod).upper() if os.name == 'nt' else str(mod)) == rig

# Keep, copy and replace.
rig['mine'] = 1
assert open_from_studio([model]) == {'FINISHED'} and armatures() == [rig]
assert open_from_studio([model], 'COPY') == {'FINISHED'} and len(armatures()) == 2
for obj in [o for o in armatures() if 'mine' not in o]:
    receive._remove_model(obj)
objects = len(bpy.data.objects)
assert open_from_studio([model], 'REPLACE') == {'FINISHED'}
rig, = armatures()
assert 'mine' not in rig and len(bpy.data.objects) == objects

context.view_layer.objects.active = rig

# Send it back: a listener plays Ultimate Studio.
studio = protocol.Listener(protocol.STUDIO, sys.executable)
assert send.subject(context) == ('MODEL', rig, 'c00')
assert drawn(send.draw_top_bar) == ['Open c00 in Studio', 'SUB_MT_link'] and not drawn(send.draw_top_bar, 'TOP')
vanilla = (ssp.model_export_arma, ssp.vanilla_nusktb, ssp.last_model_export_dir)
assert bpy.ops.sub.link_send('EXEC_DEFAULT', folder=str(mod)) == {'FINISHED'}
sent = studio.requests.get_nowait()
assert sent['paths'] == [str(mod)] and sent['model'] == str(mod) and sent['kind'] == 'model', sent
assert (ssp.model_export_arma, ssp.vanilla_nusktb, ssp.last_model_export_dir) == vanilla
Path(work.name, 'old.nusktb').write_bytes(before['model.nusktb'])
bones = [[b.name for b in ssbh.skel_data.read_skel(str(p)).bones]
         for p in (Path(work.name, 'old.nusktb'), mod / 'model.nusktb')]
assert bones[0] == bones[1], 'bone order must follow the original file'
assert (mod / 'model.numshb').read_bytes() != b'' and not list(mod.glob('.*.tmp'))
for name, data in before.items():
    if name.endswith('.nutexb'):
        assert (mod / name).read_bytes() == data, f'{name} rewritten without asking'

# The game dump is never written to, whether set here or in Ultimate Studio.
record = protocol.read_record('studio')
protocol._write_json(protocol.link_folder() / 'studio.json', {**record, 'read_only': [str(mod.parent)]})
stamp = (mod / 'model.numshb').stat().st_mtime_ns
assert send.target_folder('MODEL', rig, context) == ''
fails(lambda: bpy.ops.sub.link_send('EXEC_DEFAULT', folder=str(mod)), 'game dump')
fails(lambda: bpy.ops.sub.link_send('EXEC_DEFAULT'), 'Choose an export folder')
assert (mod / 'model.numshb').stat().st_mtime_ns == stamp and studio.requests.empty()
studio.claim()

# Exporting somewhere new remembers it, and Studio sending that folder back finds the same rig.
other = Path(work.name) / 'mod2' / 'c03'
assert bpy.ops.sub.link_send('EXEC_DEFAULT', folder=str(other), textures=True, remember=True) == {'FINISHED'}
assert studio.requests.get_nowait()['paths'] == [str(other)]
assert list(other.glob('*.nutexb')) and state.load_state()['link_folders']
assert send.target_folder('MODEL', rig, context) == str(other)
assert receive.armature_for_folder(context, str(other)) == rig
assert bpy.ops.sub.link_ask_again() == {'FINISHED'} and 'link_folders' not in state.load_state()

# Animations: a renamed action gets its own file, an imported one keeps its file name.
action = bpy.data.actions.new('a00wait1')
rig.animation_data_create().action = action
bone = rig.pose.bones[0]
for frame, x in ((1, 0.0), (10, 1.0)):
    bone.location.x = x
    bone.keyframe_insert('location', frame=frame)
context.scene.frame_start, context.scene.frame_end = 1, 10
motion = Path(work.name) / 'motion'
assert send.subject(context)[0] == 'MODEL' and send.subject(context, 'ANIM')[2] == 'a00wait1'
assert not anim_state.unchanged_file(context, rig), 'never exported'
assert bpy.ops.sub.link_send('EXEC_DEFAULT', kind='ANIM', folder=str(motion)) == {'FINISHED'}
assert send.subject(context)[0] == 'ANIM', 'the button follows what was sent last'
assert drawn(send.SUB_MT_link.draw)[:2] == ['c03  (Model)', 'a00wait1  (Animation)']
sent = studio.requests.get_nowait()
clip = motion / 'a00wait1.nuanmb'
assert sent == {'action': 'open', 'kind': 'anim', 'paths': [str(clip)], 'model': str(other)}, sent
assert bpy.ops.sub.link_send('EXEC_DEFAULT', mode='LAST') == {'FINISHED'}
assert studio.requests.get_nowait()['paths'] == [str(clip)]

# The clip goes onto the matching rig even while something else is active.
rig.animation_data.action = None
context.view_layer.objects.active = None
ssp.ui_hub_tab = 'MODEL'
assert open_from_studio([{'kind': 'anim', 'path': str(clip), 'model': str(mod)}]) == {'FINISHED'}
assert len(armatures()) == 1 and rig.animation_data.action is not None and ssp.ui_hub_tab == 'ANIM'
assert send._anim_file_name(rig) == 'a00wait1.nuanmb'
assert send.subject(context)[0] == 'ANIM'

# Without changes the clip's own file opens, and nothing is written; an edit exports it again.
stamp = clip.stat().st_mtime_ns


def press():
    assert bpy.ops.sub.link_send('EXEC_DEFAULT') == {'FINISHED'}
    assert studio.requests.get_nowait()['paths'] == [str(clip)]


def keys():
    return next(c for c in anim_state.get_all_action_fcurves(rig.animation_data.action) if len(c.keyframe_points) > 1)


unchanged = lambda: anim_state.unchanged_file(context, rig) == str(clip)
assert unchanged()
for frame in (3, 10, 1):
    context.scene.frame_set(frame)
keys().update()
bpy.ops.object.mode_set(mode='POSE')
bpy.ops.object.mode_set(mode='OBJECT')
assert unchanged(), 'looking around is not an edit'
press()
assert clip.stat().st_mtime_ns == stamp
value = keys().keyframe_points[1].co.y
keys().keyframe_points[1].co.y = value + 0.25
assert not unchanged()
keys().keyframe_points[1].co.y = value
assert unchanged(), 'undone by hand'
for change, undo in (
        (lambda: setattr(keys(), 'mute', True), lambda: setattr(keys(), 'mute', False)),
        (lambda: keys().modifiers.new('NOISE'), lambda: keys().modifiers.remove(keys().modifiers[0])),
        (lambda: setattr(context.scene, 'frame_end', 7), lambda: setattr(context.scene, 'frame_end', 10)),
        (lambda: rig.pose.bones[1].constraints.new('COPY_ROTATION'),
         lambda: rig.pose.bones[1].constraints.remove(rig.pose.bones[1].constraints[-1])),
        (lambda: setattr(rig.animation_data.nla_tracks.new().strips.new('up', 1, bpy.data.actions.new('up')), 'mute', False),
         lambda: rig.animation_data.nla_tracks.remove(rig.animation_data.nla_tracks[0]))):
    change()
    assert not unchanged(), change
    undo()
    assert unchanged(), undo

keys().keyframe_points[1].co.y = value + 0.25
press()
assert clip.stat().st_mtime_ns != stamp and unchanged(), 'exported once, then unchanged again'
moved = clip.with_name('moved.nuanmb')
clip.rename(moved)
assert not unchanged(), 'the file is gone'
moved.rename(clip)

# It survives saving the .blend and opening it again.
blend = Path(work.name) / 'scene.blend'
name = rig.name
bpy.ops.wm.save_as_mainfile(filepath=str(blend))
bpy.ops.wm.open_mainfile(filepath=str(blend))
context, rig = bpy.context, bpy.data.objects[name]
ssp = context.scene.sub_scene_properties
assert unchanged() and send.subject(context)[0] == 'ANIM'

# A changed clip from a second import still exports over its own file, not "a00wait1.001".
assert open_from_studio([{'kind': 'anim', 'path': str(clip), 'model': str(mod)}]) == {'FINISHED'}
names = {action.name for action in bpy.data.actions if anim_state.SAVED_KEY in action}
assert names == {'a00wait1', 'a00wait1.001'} and send._anim_file_name(rig) == 'a00wait1.nuanmb'
for name in sorted(names):
    rig.animation_data.action = bpy.data.actions[name]
    assert send._anim_file_name(rig) == 'a00wait1.nuanmb', name
rig.animation_data.action.name = 'my wait'
assert send._anim_file_name(rig) == 'my wait.nuanmb'

# With Ultimate Studio closed, the files go on its command line, model first.
studio.close()
launched = []
send._launch = lambda exe, paths: launched.append((exe, paths))
rig.animation_data.action = bpy.data.actions['a00wait1']
assert bpy.ops.sub.link_send('EXEC_DEFAULT', mode='LAST') == {'FINISHED'}
assert launched == [(sys.executable, [str(other), str(clip)])], launched

print('LINK TEST PASSED')
