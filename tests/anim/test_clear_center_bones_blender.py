"""Clearing LegC / ClavicleC keys must leave every other bone where it was.

python tests/run_blender_test.py --blender /path/to/blender tests/anim/test_clear_center_bones_blender.py
"""
from pathlib import Path

from mathutils import Euler, Matrix

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

context, scene = bpy.context, bpy.context.scene
CENTERS = ('LegC', 'ClavicleC')
BONES = (
    ('Trans', None, (0, 0, 0)), ('Hip', 'Trans', (0, 0, 5)),
    ('LegC', 'Hip', (0, 0, 5)), ('LegL', 'LegC', (1, 0, 5)), ('KneeL', 'LegL', (1, -.2, 3)),
    ('FootL', 'KneeL', (1, 0, 1)), ('LegR', 'LegC', (-1, 0, 5)), ('KneeR', 'LegR', (-1, 0, 3)),
    ('Bust', 'Hip', (0, 0, 8)), ('ClavicleC', 'Bust', (0, 0, 9)),
    ('ClavicleL', 'ClavicleC', (.5, 0, 9)), ('ClavicleR', 'ClavicleC', (-.5, 0, 9)),
    ('ArmL', 'ClavicleL', (2, 0, 9)), ('FootIKL', 'Trans', (1, 0, 1)),
    ('S_Cape1', 'ClavicleC', (0, 1, 9)), ('S_Cape2', 'S_Cape1', (0, 1, 8)),
)


def make_rig(name):
    if context.object is not None and context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.select_all(action='DESELECT')
    rig = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    scene.collection.objects.link(rig)
    context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    for bone_name, parent, head in BONES:
        bone = rig.data.edit_bones.new(bone_name)
        bone.head, bone.tail = head, (head[0] + .3, head[1], head[2] - .8)
        bone.roll = len(bone_name) * .4
        if parent:
            bone.parent = rig.data.edit_bones[parent]
    bpy.ops.object.mode_set(mode='POSE')
    ik = rig.pose.bones['KneeL'].constraints.new('IK')
    ik.target, ik.subtarget, ik.chain_count = rig, 'FootIKL', 2
    rig.pose.bones['LegR'].rotation_mode = 'XYZ'
    rig.pose.bones['ClavicleR'].rotation_mode = 'AXIS_ANGLE'
    return rig


def key(rig, name, frame, rotation=(0, 0, 0), location=(0, 0, 0)):
    bone = rig.pose.bones[name]
    bone.matrix_basis = Matrix.LocRotScale(location, Euler(rotation), None)
    path = {'QUATERNION': 'rotation_quaternion', 'AXIS_ANGLE': 'rotation_axis_angle'}.get(
        bone.rotation_mode, 'rotation_euler')
    bone.keyframe_insert(path, frame=frame)
    bone.keyframe_insert('location', frame=frame)


def animate(rig, centers=True):
    for frame, t in ((1, 0.2), (6, 1.0), (12, -0.6)):
        key(rig, 'Hip', frame, (.2 * t, .1, .3 * t), (0, t, 0))
        key(rig, 'Bust', frame, (0, .3 * t, .1))
        for name in ('LegL', 'LegR', 'ClavicleL', 'ClavicleR', 'ArmL', 'KneeR'):
            key(rig, name, frame, (.5 * t, .2, -.3 * t))
        key(rig, 'FootIKL', frame, location=(.3 * t, .2 * t, 0))
        for name in CENTERS if centers else ():
            key(rig, name, frame, (.4 * t, -.5 * t, .3), (.2 * t, .1, 0))


def sample(rig, frames=range(1, 13)):
    result = {}
    for frame in frames:
        scene.frame_set(frame)
        result[frame] = {b.name: b.matrix.copy() for b in rig.pose.bones}
    return result


def assert_preserved(rig, before):
    after = sample(rig, before)
    for frame, bones in before.items():
        for name, matrix in bones.items():
            if name in CENTERS or name.startswith('S_'):
                continue
            shift = max(abs(a - b) for r, s in zip(matrix, after[frame][name]) for a, b in zip(r, s))
            assert shift < 1e-3, (frame, name, shift)


def keys(rig, name):
    bag = rig.animation_data.action.layers[0].strips[0].channelbag(rig.animation_data.action_slot)
    return {(c.data_path, c.array_index): [tuple(k.co) for k in c.keyframe_points]
            for c in bag.fcurves if f'"{name}"' in c.data_path}


# Rotated and moved C bones: cleared, the rest of the rig stays put.
rig = make_rig('Rig')
animate(rig)
before = sample(rig)
untouched = {name: keys(rig, name) for name in ('Hip', 'Bust', 'ArmL', 'KneeR', 'FootIKL')}
scene.frame_set(4)
assert bpy.ops.sub.clear_center_bones() == {'FINISHED'}
assert scene.frame_current == 4 and context.mode == 'POSE'
for name in CENTERS:
    assert not keys(rig, name), name
    for frame in (1, 4, 12):
        scene.frame_set(frame)
        assert rig.pose.bones[name].matrix_basis == Matrix.Identity(4), (name, frame)
assert_preserved(rig, before)
assert untouched == {name: keys(rig, name) for name in untouched}
assert all('scale' not in path for path, _ in keys(rig, 'LegL')), 'unchanged scale is not keyed'
assert bpy.ops.sub.clear_center_bones() == {'CANCELLED'}, 'already clean'

# Unkeyed swing bones follow the C bone and stay unkeyed; keyed ones are preserved.
assert not keys(rig, 'S_Cape1')
rig = make_rig('Keyed swing')
animate(rig)
key(rig, 'S_Cape1', 1, (.2, 0, 0))
before = sample(rig)
assert bpy.ops.sub.clear_center_bones() == {'FINISHED'}
after = sample(rig)
for frame in before:
    for r, s in zip(before[frame]['S_Cape2'], after[frame]['S_Cape2']):
        assert max(abs(a - b) for a, b in zip(r, s)) < 1e-3

# C bones keyed at rest: the keys go, the children keep their sparse keys.
bpy.ops.object.mode_set(mode='OBJECT')
rig = make_rig('Rest keys')
animate(rig, centers=False)
for name in CENTERS:
    key(rig, name, 1)
child_keys = {name: keys(rig, name) for name in ('LegL', 'LegR', 'ClavicleL', 'ClavicleR')}
before = sample(rig)
assert bpy.ops.sub.clear_center_bones() == {'FINISHED'}
assert not keys(rig, 'LegC') and child_keys == {name: keys(rig, name) for name in child_keys}
assert_preserved(rig, before)

# An unkeyed offset on a C bone counts too.
rig.pose.bones['LegC'].location.x = .5
before = sample(rig)
assert bpy.ops.sub.clear_center_bones() == {'FINISHED'}
assert rig.pose.bones['LegC'].matrix_basis == Matrix.Identity(4)
assert_preserved(rig, before)

# A failed check changes nothing.
rig = make_rig('Constrained')
animate(rig)
rig.pose.bones['LegC'].constraints.new('COPY_ROTATION')
stored = {name: keys(rig, name) for name in rig.pose.bones.keys()}
try:
    result = bpy.ops.sub.clear_center_bones()
except RuntimeError as exc:
    assert 'LegC' in str(exc), exc
else:
    raise AssertionError(result)
assert stored == {name: keys(rig, name) for name in rig.pose.bones.keys()}

# Plain NLA stacks are refused by the direct operator too.
rig = make_rig('StackedNLA')
animate(rig)
other_action = bpy.data.actions.new('OtherLayer')
track = rig.animation_data.nla_tracks.new()
track.strips.new('OtherLayer', 1, other_action)
stored = {name: keys(rig, name) for name in rig.pose.bones.keys()}
try:
    result = bpy.ops.sub.clear_center_bones()
except RuntimeError as exc:
    assert 'Merge' in str(exc), exc
else:
    raise AssertionError(result)
assert stored == {name: keys(rig, name) for name in rig.pose.bones.keys()}
print('PASS clear center bones')
