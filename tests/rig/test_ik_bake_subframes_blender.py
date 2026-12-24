"""Subframe IK motion, singular scales, Euler wrap and NLA scene timing."""
from pathlib import Path

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

bpy.ops.object.mode_set(mode='EDIT')
for name, parent, y in [('Prop', 'HandL', 7), ('Tip', 'Prop', 10)]:
    bone = data.edit_bones.new(name)
    bone.head, bone.tail = (4, y, 1), (4, y + 1, 1)
    bone.parent = data.edit_bones[parent]
bpy.ops.object.mode_set(mode='POSE')
path.extend(['Prop', 'Tip'])
prop = obj.pose.bones['Prop']
prop.rotation_mode = 'XYZ'
for f in range(1, 6):
    scene.frame_set(f)
    root = obj.pose.bones['Trans']
    root.scale = (1 + f * .03, 1 - f * .02, 1 + f * .01)
    root.keyframe_insert('scale', frame=f)
    prop.rotation_euler.x = 2.8 + .15 * f
    prop.keyframe_insert('rotation_euler', frame=f)
    prop.scale = (0.0,) * 3 if f == 4 else (1.0,) * 3
    prop.keyframe_insert('scale', frame=f)
    for name in ('Prop', 'Tip'):
        obj.pose.bones[name].keyframe_insert('location', frame=f, index=0)

anim = obj.animation_data
action = anim.action
control = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
control.keyframe_points.insert(2.375, 1.8)
control.update()


def sample(times):
    poses = {}
    for t in times:
        scene.frame_set(int(t), subframe=t % 1)
        bpy.context.view_layer.update()
        poses[t] = {n: obj.pose.bones[n].matrix.translation.copy() for n in path}
    return poses


def verify(times):
    before = sample(times)
    assert bpy.ops.sub.apply_ik_animation(preserve_subframes=True) == {'FINISHED'}
    after = sample(times)
    worst = max(((before[t][n] - after[t][n]).length, n, t) for t in times for n in path)
    print('Subframe drift', worst)
    assert worst[0] < .001, worst


with tempfile.TemporaryDirectory() as folder:
    source = str(Path(folder) / 'source.blend')
    bpy.ops.wm.save_as_mainfile(filepath=source, copy=True)
    verify([i / 8 for i in range(8, 41)])
    assert max(abs(k.co.y) for fc in curves.get_all_action_fcurves(action)
               if fc.data_path == 'pose.bones["Tip"].location' for k in fc.keyframe_points) < 5
    angles = curves.find_fcurve(action, 'pose.bones["Prop"].rotation_euler', index=0)
    assert all(abs(a.co.y - b.co.y) < 1 for a, b in zip(angles.keyframe_points, angles.keyframe_points[1:]))

    raw = importlib.import_module(MODULE + '.source.anim.raw_anim')
    raw_file = str(Path(folder) / 'baked.rawanim')
    assert raw.export_raw_animation(obj, action, raw_file, 1, 5)
    expected = sample([2.375, 3.625, 4.25])
    assert raw.import_raw_animation(bpy.context, obj, raw_file)
    actual = sample(expected)
    assert max((expected[t][n] - actual[t][n]).length for t in expected for n in path) < .001

    bpy.ops.wm.open_mainfile(filepath=source, use_scripts=False)
    scene, obj = bpy.context.scene, bpy.context.object
    anim = obj.animation_data
    source_action = anim.action
    strip = anim.nla_tracks.new().strips.new('Weighted', 11, source_action)
    strip.scale = 2
    strip.use_animated_influence = True
    strip.influence = .5
    strip.keyframe_insert("influence", frame=11)
    anim.action = None
    verify([i / 4 for i in range(44, 77)])
    assert anim.use_nla and anim.action != source_action and strip.action == source_action
    assert strip.frame_start == 11 and strip.scale == 2 and strip.influence == .5
print('IK SUBFRAME TESTS PASSED')
