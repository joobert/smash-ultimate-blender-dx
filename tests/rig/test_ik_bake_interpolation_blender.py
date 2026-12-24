"""A constrained IK bake must retain stepped motion between integer frames."""
from pathlib import Path

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

# Keep a live, unrestricted constraint to exercise evaluated replay.
obj.pose.bones['HandL'].constraints.new('LIMIT_ROTATION')
action = obj.animation_data.action
for fc in list(curves.get_all_action_fcurves(action)):
    if fc.data_path.startswith('pose.bones["HandL"].'):
        curves.remove_fcurve(action, fc)
        continue
    for key in fc.keyframe_points:
        key.interpolation = 'CONSTANT'
    fc.update()


def half_frames():
    poses = {}
    for f in range(1, 5):
        scene.frame_set(f, subframe=0.5)
        poses[f] = {n: obj.pose.bones[n].matrix.copy() for n in path}
    return poses


before = half_frames()
assert not curves.find_fcurve(action, 'pose.bones["HandL"].location')
assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
compare(before, half_frames(), 'stepped IK bake')
assert all(k.interpolation == 'CONSTANT'
           for k in curves.find_fcurve(action, 'pose.bones["HandL"].location').keyframe_points)
