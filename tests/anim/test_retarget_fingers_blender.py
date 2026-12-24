"""Exercise Step 3 finger chains and side copying in factory Blender."""
from pathlib import Path

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('floor = importlib.import_module')[0], str(fixture), 'exec'))

data = bpy.data.armatures.new('Mapping')
ob = bpy.data.objects.new('Mapping', data)
bpy.context.scene.collection.objects.link(ob)
bpy.context.view_layer.objects.active = ob
ob.select_set(True)
bpy.ops.object.mode_set(mode='EDIT')


def add(name, x, parent=None):
    bone = data.edit_bones.new(name)
    bone.parent = parent
    bone.head = (x, 0, parent.tail.z if parent else 0)
    bone.tail = bone.head
    bone.tail.z += 1
    return bone


for side, x in [('L', 2), ('R', -4)]:
    base = add('OYA3_' + side, x)
    add('OYA1_' + side, x, add('OYA2_' + side, x, base))
    add('OYA3_' + side + '_RET', x, base)
    for name in ('Finger' + side + '11', side + '_Foot', 'Twist.' + side + '.001'):
        add(name, x)
fork = add('Fork', 5)
add('Branch1', 5, fork)
add('Branch2', 5, fork)
add('mixamorig:LeftArm', 7)
add('mixamorig:RightArm', -9)
add('左肩', 7)
add('右肩', -9)
add('Unknown', 10)
add('Counterpart', -10.01)
bpy.ops.object.mode_set(mode='OBJECT')
assert bpy.context.active_pose_bone is None

rig = data.expykit_retarget
populate = bpy.ops.sub.retarget_populate_finger
mirror = bpy.ops.object.expy_kit_settings_mirror
thumb = rig.left_fingers.thumb
for slot, name in zip('abc', ('OYA3_L', 'OYA2_L', 'OYA1_L')):
    thumb.a = thumb.b = thumb.c = ''
    setattr(thumb, slot, name)
    assert populate(side='left', finger='thumb') == {'FINISHED'}
    assert (thumb.a, thumb.b, thumb.c) == ('OYA3_L', 'OYA2_L', 'OYA1_L')
assert not rig.right_fingers.thumb.a
index = rig.left_fingers.index
index.a = 'Fork'
populate(side='left', finger='index')
assert not index.b and not index.c
index.b = 'OYA1_L'
assert populate(side='left', finger='index') == {'CANCELLED'}
assert (index.a, index.b, index.c) == ('Fork', 'OYA1_L', '')
index.a, index.b = 'missing', ''
rig.right_fingers.index.a = 'Branch1'
assert mirror(src_setting='left_fingers', trg_setting='right_fingers') == {'FINISHED'}
right = rig.right_fingers.thumb
assert (right.a, right.b, right.c) == ('OYA3_R', 'OYA2_R', 'OYA1_R')
assert rig.right_fingers.index.a == 'Branch1'

rig.right_arm.arm = 'mixamorig:RightArm'
rig.right_arm.shoulder = '右肩'
rig.right_arm.forearm_twist_02 = 'Twist.R.001'
rig.right_arm.hand = 'FingerR11'
assert mirror(src_setting='right_arm', trg_setting='left_arm') == {'FINISHED'}
assert rig.left_arm.arm == 'mixamorig:LeftArm'
assert rig.left_arm.shoulder == '左肩'
assert rig.left_arm.forearm_twist_02 == 'Twist.L.001'
assert rig.left_arm.hand == 'FingerL11'
rig.left_leg.foot = 'L_Foot'
rig.left_leg.leg = 'Unknown'
assert mirror(src_setting='left_leg', trg_setting='right_leg') == {'FINISHED'}
assert rig.right_leg.foot == 'R_Foot'
assert rig.right_leg.leg == 'Counterpart'

bpy.ops.object.mode_set(mode='POSE')
data.bones.active = data.bones['OYA3_R']
right.a = right.b = right.c = ''
assert populate(side='right', finger='thumb') == {'FINISHED'}
assert (right.a, right.b, right.c) == ('OYA3_R', 'OYA2_R', 'OYA1_R')
