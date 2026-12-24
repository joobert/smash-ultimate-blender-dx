"""Cancellation, invalid destinations and shared action slots during IK baking."""
from pathlib import Path

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

bpy.ops.object.mode_set(mode='EDIT')
bone = data.edit_bones.new('H_Exo_ArmL')
bone.head, bone.tail, bone.parent = (0, 0, 1), (1, 0, 1.2), data.edit_bones['Trans']
bpy.ops.object.mode_set(mode='POSE')
con = obj.pose.bones['H_Exo_ArmL'].constraints.new('COPY_ROTATION')
con.target, con.subtarget, con.influence = obj, 'ArmL', 0.6
anim = obj.animation_data
first = anim.action
slot = anim.action_slot
control = curves.find_fcurve(first, 'pose.bones["HandIKL"].location', index=0)
for key in control.keyframe_points:
    key.co.y += 0.17 * key.co.x
control.update()
second = first.copy()
# Only the second clip animates the root. Rollback must restore unkeyed
# transforms too, even when cancellation occurs between clips.
root = second.layers[0].strips[0].channelbags[0].fcurves.new('pose.bones["Trans"].location', index=0)
root.keyframe_points.insert(1, 4.0)
root.keyframe_points.insert(5, 8.0)
bulk.get_armature_actions = lambda _: [first, second]


def snapshot(action, slot):
    return {(fc.data_path, fc.array_index): [
        (tuple(k.co), tuple(k.handle_left), tuple(k.handle_right), k.interpolation)
        for k in fc.keyframe_points] for fc in curves.slot_curves(action, slot)}


original = snapshot(first, slot)
second_original = snapshot(second, second.slots[0])
groups = [g.name for g in first.layers[0].strips[0].channelbag(slot).groups]
actions = set(bpy.data.actions)
target = capture()


def check_rollback():
    assert set(bpy.data.actions) == actions
    assert anim.action == first and anim.action_slot == slot
    assert snapshot(first, slot) == original
    assert [g.name for g in first.layers[0].strips[0].channelbag(slot).groups] == groups
    assert snapshot(second, second.slots[0]) == second_original
    assert 'HandIKL' in obj.pose.bones and not con.mute
    compare(target, capture(), 'Rollback')


hand = 'pose.bones["HandL"].location'
output = curves.find_fcurve(first, hand, index=0)
for owner, attr in [(output, 'lock'), (output, 'mute'), (output.group, 'mute')]:
    setattr(owner, attr, True)
    try:
        bpy.ops.sub.apply_ik_animation(bake_exo=True)
    except RuntimeError as exc:
        assert ('locked' if attr == 'lock' else 'muted') in str(exc), exc
    else:
        raise AssertionError('Invalid channel accepted')
    assert getattr(owner, attr)
    setattr(owner, attr, False)
    check_rollback()

blocked = curves.find_fcurve(second, hand, index=0)
blocked.lock = True
try:
    bpy.ops.sub.bulk_ik_bake_all('EXEC_DEFAULT')
except RuntimeError as exc:
    assert 'locked' in str(exc), exc
else:
    raise AssertionError('Second clip should have stopped the batch')
blocked.lock = False
check_rollback()


def cancel_second(self, index, name):
    yield from ()
    return index == 0


before_item = bulk.Progress.before_item
try:
    bulk.get_armature_actions = lambda _: [second, first]
    bulk.Progress.before_item = cancel_second
    assert bpy.ops.sub.bulk_ik_bake_all('EXEC_DEFAULT') == {'CANCELLED'}
finally:
    bulk.Progress.before_item = before_item
check_rollback()

other = first.slots.new('OBJECT', 'OtherRig')
bag = first.layers[0].strips[0].channelbag(other, ensure=True)
for fc in curves.slot_curves(first, slot):
    bag.fcurves.new_from_fcurve(fc)
anim.action_slot = other
assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
assert snapshot(first, slot) == original
assert not any('HandIKL' in fc.data_path for fc in bag.fcurves)
print('IK BAKE TRANSACTION PASSED')
