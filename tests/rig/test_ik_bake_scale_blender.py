"""A scaled IK/FK chain and a long keyed attachment must survive bake and export."""
from pathlib import Path
import numpy as np

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

bpy.ops.object.mode_set(mode='EDIT')
for name, parent, y in [('Pole', 'HandL', 6), ('Unkeyed', 'Pole', 7), ('Shoe', 'Unkeyed', 16)]:
    bone = data.edit_bones.new(name)
    bone.head, bone.tail = (4, y, 0), (4, y+1, 0)
    bone.parent = data.edit_bones[parent]
bpy.ops.object.mode_set(mode='POSE')
path.extend(['Pole', 'Shoe'])
# An inactive constraint must not exclude this attachment or its descendants.
obj.pose.bones['Pole'].constraints.new('LIMIT_ROTATION').influence = 0
obj.pose.bones['HandL'].constraints.new('LIMIT_ROTATION').influence = 0
root = obj.pose.bones['Trans']
for frame in range(1, 6):
    scene.frame_set(frame)
    root.scale = (1 + frame * 0.03, 1 - frame * 0.02, 1.0)
    root.keyframe_insert('scale', frame=frame)
    data.sub_use_ik_arms = 0.0 if frame < 3 else 1.0
    data.keyframe_insert('sub_use_ik_arms', frame=frame)
    for name in ('Pole', 'Shoe'):
        obj.pose.bones[name].keyframe_insert('location', frame=frame)

action = obj.animation_data.action
pole = curves.find_fcurve(action, 'pose.bones["Pole"].location', index=0)
mod = pole.modifiers.new('GENERATOR')
mod.use_additive = True
mod.coefficients = (2.0, 0.0)
for key in pole.keyframe_points:
    key.interpolation = 'CONSTANT'
other = action.copy()
track = obj.animation_data.nla_tracks.new()
track.mute = True
track.strips.new('Inactive', 1, other)


def other_keys():
    return {(fc.data_path, fc.array_index): [tuple(k.co) for k in fc.keyframe_points]
            for fc in curves.get_all_action_fcurves(other)}


untouched = other_keys()
assert any('HandIKL' in p for p, _ in untouched)
target = capture()
assert obj.pose.bones['HandL'].constraints[ik.OUTPUT].influence == 1
scene.frame_set(1)
assert obj.pose.bones['HandL'].constraints[ik.OUTPUT].influence == 0


def rotation(matrix):
    u, _, vt = np.linalg.svd(np.array(matrix.to_3x3()))
    return u @ vt


def check_pose(actual, tol):
    for f in target:
        for name in path:
            goal, result = target[f][name], actual[f][name]
            # FK samples are exactly representable. On IK samples the
            # residual must be shear, not a change in orientation or length.
            if f < 3:
                np.testing.assert_allclose(result, goal, atol=tol)
            np.testing.assert_allclose(result.translation, goal.translation, atol=tol)
            np.testing.assert_allclose(result.to_scale(), goal.to_scale(), atol=tol)
            np.testing.assert_allclose(rotation(result), rotation(goal), atol=tol)


# A locked component must abort before changing any keys or removing IK.
locked = curves.find_fcurve(action, 'pose.bones["HandL"].location', index=1)
locked.lock = True
try:
    bpy.ops.sub.apply_ik_animation()
except RuntimeError as exc:
    assert 'locked' in str(exc) and 'HandL' in str(exc), exc
else:
    raise AssertionError('baked over a locked channel')
assert 'HandIKL' in obj.pose.bones
assert not obj.pose.bones['HandL'].constraints[ik.OUTPUT].mute
compare(target, capture(), 'locked bake preserved live pose')
locked.lock = False

driver = obj.pose.bones['Pole'].driver_add('location', 1)
driver.driver.expression = 'frame * 0.1'
try:
    bpy.ops.sub.apply_ik_animation()
except RuntimeError as exc:
    assert 'driven' in str(exc) and 'Pole' in str(exc), exc
else:
    raise AssertionError('baked over a driver')
assert 'HandIKL' in obj.pose.bones
obj.pose.bones['Pole'].driver_remove('location', 1)
compare(target, capture(), 'driver cancellation retained original keys')

importer = importlib.import_module(MODULE + '.source.anim.import_anim')
reporter = SimpleNamespace(report=lambda *args, **kwargs: None)
with tempfile.TemporaryDirectory() as tmp:
    live = str(Path(tmp) / 'live.nuanmb')
    baked = str(Path(tmp) / 'baked.nuanmb')
    export.export_model_anim_fast(bpy.context, reporter, obj, live, True, False, False, 1, 5)
    compare(target, capture(), 'live export preserved pose')

    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    assert 'HandIKL' not in obj.pose.bones
    assert other_keys() == untouched
    pole = curves.find_fcurve(action, 'pose.bones["Pole"].location', index=0)
    assert len(pole.modifiers) == 1 and not pole.modifiers[0].mute
    assert all(k.interpolation == 'CONSTANT' for k in pole.keyframe_points)
    assert all(obj.data.bones[n].inherit_scale == 'FULL' for n in path)
    assert not any('Unkeyed' in fc.data_path for fc in curves.get_all_action_fcurves(action))
    result = capture()
    check_pose(result, 0.0003)
    export.export_model_anim_fast(bpy.context, reporter, obj, baked, True, False, False, 1, 5)
    # Import onto a fresh skeleton with Blender's default quaternion
    # channels, without the source object's Euler curves or pose state.
    obj = bpy.data.objects.new('Import target', obj.data.copy())
    bpy.context.collection.objects.link(obj)
    bpy.ops.object.mode_set(mode='OBJECT')
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    for file in (live, baked):
        importer.import_model_anim(bpy.context, file, True, False, False, 1, obj)
        imported = capture()
        check_pose(imported, 0.001)
        compare(result, imported, 'export reproduced baked matrices', tol=0.001)
print('IK bake and export under nonuniform scale passed')
