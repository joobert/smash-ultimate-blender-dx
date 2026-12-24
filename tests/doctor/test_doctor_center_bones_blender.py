"""Export Doctor finds animations that move LegC / ClavicleC and fixes them.

python tests/run_blender_test.py --blender /path/to/blender tests/doctor/test_doctor_center_bones_blender.py
"""
from pathlib import Path

helpers = Path(__file__).resolve().parents[1] / 'anim' / 'test_clear_center_bones_blender.py'
__file__ = str(helpers)
exec(compile(helpers.read_text(encoding='utf-8').split('# Rotated and moved')[0], str(helpers), 'exec'))

import importlib
from types import SimpleNamespace

core = importlib.import_module(MODULE + '.source.doctor.core')
ui = importlib.import_module(MODULE + '.source.doctor.ui')
compat = importlib.import_module(MODULE + '.source.core.blender_compat')
state = scene.sub_doctor
scene.frame_start, scene.frame_end = 1, 12


def assign(rig, action):
    compat.assign_action(rig.animation_data, action)
    scene.frame_set(1)


def new_action(rig, name, centers):
    if rig.animation_data is not None:
        rig.animation_data.action = None
    for bone in rig.pose.bones:
        bone.matrix_basis = Matrix.Identity(4)
    animate(rig, centers)
    rig.animation_data.action.name = name
    return rig.animation_data.action


def flagged():
    return {entry.sub_target: index for index, entry in enumerate(state.results)
            if entry.check_id == 'center_bone_keys'}


rig = make_rig('DoctorRig')
bad = new_action(rig, 'bad', True)
other = new_action(rig, 'other', True)
clean = new_action(rig, 'clean', False)
rest = new_action(rig, 'rest', False)
for name in CENTERS:  # What a vanilla import looks like: keyed, but at rest.
    key(rig, name, 1)
rig.pose.bones['LegC'].rotation_quaternion = (-1, 0, 0, 0)
rig.pose.bones['LegC'].keyframe_insert('rotation_quaternion', frame=6)

# A batch export warns about the bad ones only, and does not stop.
reports = []
operator = SimpleNamespace(report=lambda level, text: reports.append((level, text)))
assert ui.preflight(context, operator, 'ANIM', actions=[bad, other, clean, rest])
assert set(flagged()) == {'bad', 'other'}, [entry.message for entry in state.results]
entry = state.results[flagged()['bad']]
assert entry.severity == core.WARNING and entry.fix_id and not entry.fix_is_safe and not entry.blocking
assert 'LegC' in entry.message and 'ClavicleC' in entry.message
assert reports

# Fix an animation that is not the current one, from an unrelated leftover pose.
assign(rig, bad)
for bone in rig.pose.bones:
    bone.matrix_basis = Matrix.Identity(4)
before = sample(rig)
assign(rig, clean)
clean_keys = {name: keys(rig, name) for name in rig.pose.bones.keys()}
rig.pose.bones['S_Cape2'].location.x = 3
rig.pose.bones['S_Cape1'].rotation_quaternion = (.7, .7, 0, 0)
leftover = rig.pose.bones['S_Cape2'].location.copy()
assert bpy.ops.sub.doctor_fix_result(index=flagged()['bad']) == {'FINISHED'}
assert rig.animation_data.action == clean and rig.pose.bones['S_Cape2'].location == leftover
assert clean_keys == {name: keys(rig, name) for name in rig.pose.bones.keys()}
assert set(flagged()) == {'other'}, 'the rest of the batch stays listed'

assign(rig, bad)
for bone in rig.pose.bones:
    bone.matrix_basis = Matrix.Identity(4)
scene.frame_set(2)
assert not keys(rig, 'LegC') and not keys(rig, 'ClavicleC')
assert_preserved(rig, before)

# The current animation, through the panel's own run.
assign(rig, other)
assert bpy.ops.sub.doctor_run(scope='ANIM') == {'FINISHED'}
assert set(flagged()) == {'other'}
assert bpy.ops.sub.doctor_fix_result(index=flagged()['other']) == {'FINISHED'}
assert not flagged()

# A layered animation cannot be fixed one action at a time.
stacked = new_action(rig, 'stacked', True)
assign(rig, stacked)
track = rig.animation_data.nla_tracks.new()
track.strips.new('clean', 1, clean)
assert bpy.ops.sub.doctor_run(scope='ANIM') == {'FINISHED'}
stored = keys(rig, 'LegC')
try:
    bpy.ops.sub.doctor_fix_result(index=flagged()['stacked'])
except RuntimeError as exc:
    assert 'Merge' in str(exc), exc
else:
    raise AssertionError('the fix should refuse a layered animation')
assert stored == keys(rig, 'LegC')
print('PASS doctor center bones')
