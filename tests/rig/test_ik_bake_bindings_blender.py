"""IK cleanup must respect both armature switch slots and NLA action bindings."""
from pathlib import Path

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

anim = obj.animation_data
action, slot = anim.action, anim.action_slot
control = 'pose.bones["HandIKL"].location'
fc = curves.find_fcurve(action, control, index=0)
for key in fc.keyframe_points:
    key.co.y += 0.17 * key.co.x
fc.update()


def expect_failure(message):
    try:
        bpy.ops.sub.apply_ik_animation()
    except RuntimeError as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError('Invalid bake succeeded')


# Armature switch channels live on a different datablock from pose channels.
data.sub_use_ik_arms = 1.0
data.keyframe_insert('sub_use_ik_arms', frame=1)
switches = data.animation_data
original_slot = switches.action_slot
switches.action.slots.new('ARMATURE', 'Unrelated')
switches.action_slot = None
drivers = len(anim.drivers)
outputs = len(list(ik.outputs(obj)))
before = capture()
expect_failure('Select an action slot')
assert len(anim.drivers) == drivers > 0
assert len(list(ik.outputs(obj))) == outputs > 0
compare(before, capture(), 'Ambiguous switch slot')
switches.action_slot = original_slot

# A failed plain-action bind must leave the strip as the only source of motion.
track = anim.nla_tracks.new()
strip = track.strips.new('NLA only', 1, action)
strip.use_animated_influence = True
strip.influence = 0.5
anim.action = None
locked = curves.find_fcurve(action, 'pose.bones["HandL"].location', index=0)
locked.lock = True
before = capture()
expect_failure('locked')
assert anim.action is None and anim.use_nla
compare(before, capture(), 'NLA rollback')
locked.lock = False
anim.nla_tracks.remove(track)
anim.action = action
anim.action_slot = slot

# The non-active clip has a name-matched first slot, but its strip uses slot two.
clip = action.copy()
other = clip.slots[0]
bound = clip.slots.new('OBJECT', 'Strip slot')
bag = clip.layers[0].strips[0].channelbag(bound, ensure=True)
for fc in curves.slot_curves(clip, other):
    new = bag.fcurves.new_from_fcurve(fc)
    if new.data_path == control and new.array_index == 0:
        for key in new.keyframe_points:
            key.co.y -= 0.23 * key.co.x
        new.update()


def untouched():
    return {(fc.data_path, fc.array_index): [tuple(k.co) for k in fc.keyframe_points]
            for fc in curves.slot_curves(clip, other)}


saved = untouched()
strip = anim.nla_tracks.new().strips.new('Explicit slot', 1, clip)
strip.action_slot = bound
anim.action = None
before = capture()
anim.action = action
anim.action_slot = slot
assert bpy.ops.sub.bulk_ik_bake_all('EXEC_DEFAULT') == {'FINISHED'}
assert untouched() == saved and strip.action_slot == bound
assert not any(fc.data_path == control for fc in bag.fcurves)
anim.action = None
compare(before, capture(), 'Baked strip')
print('IK BAKE BINDINGS PASSED')
