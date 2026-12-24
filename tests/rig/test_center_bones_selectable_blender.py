"""No rig tool may hide LegC / ClavicleC or make them unselectable.

python tests/run_blender_test.py --blender /path/to/blender tests/rig/test_center_bones_selectable_blender.py
"""
from pathlib import Path
import tempfile

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

CENTERS = ('LegC', 'ClavicleC')
BONES = [('Trans', None, (0, 0, 0)), ('Hip', 'Trans', (0, 0, 5)), ('LegC', 'Hip', (0, 0, 5)),
         ('Bust', 'Hip', (0, 0, 8)), ('ClavicleC', 'Bust', (0, 0, 9))]
for side, x in (('L', 1), ('R', -1)):
    BONES += [('Leg' + side, 'LegC', (x, 0, 5)), ('Knee' + side, 'Leg' + side, (x, -.2, 3)),
              ('Foot' + side, 'Knee' + side, (x, 0, 1)), ('Toe' + side, 'Foot' + side, (x, -.5, .3)),
              ('Clavicle' + side, 'ClavicleC', (.5 * x, 0, 9)), ('Shoulder' + side, 'Clavicle' + side, (x, 0, 9)),
              ('Arm' + side, 'Shoulder' + side, (2 * x, .1, 9)), ('Hand' + side, 'Arm' + side, (3 * x, 0, 9))]


def make_rig(name):
    context = bpy.context
    if context.object is not None and context.object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.object.select_all(action='DESELECT')
    rig = bpy.data.objects.new(name, bpy.data.armatures.new(name))
    context.scene.collection.objects.link(rig)
    context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    for bone_name, parent, head in BONES:
        bone = rig.data.edit_bones.new(bone_name)
        bone.head, bone.tail = head, (head[0] + .1, head[1], head[2] - .5)
        if parent:
            bone.parent = rig.data.edit_bones[parent]
    bpy.ops.object.mode_set(mode='POSE')
    return rig


def check(rig, label):
    for name in CENTERS:
        bone, pose = rig.data.bones[name], rig.pose.bones[name]
        assert not bone.hide and not getattr(pose, 'hide', False), (label, name, 'hidden')
        assert not bone.hide_select, (label, name, 'unselectable')


def create(**kwargs):
    assert bpy.ops.sub.create_animation_rig(
        setup_eye_look=False, setup_finger_sliders=False, hide_helpers=True, **kwargs) == {'FINISHED'}


rig = make_rig('Plain')
create(setup_ik=False)
check(rig, 'create')
assert bpy.ops.sub.anim_rig_add_ik() == {'FINISHED'}
check(rig, 'add IK')
assert bpy.ops.sub.remove_animation_rig() == {'FINISHED'}
check(rig, 'remove')

rig = make_rig('Baked')
create(setup_ik=True)
check(rig, 'create with IK')
assert bpy.ops.sub.bake_and_remove_rig() == {'FINISHED'}
check(rig, 'bake and remove')

rig = make_rig('IKTools')
assert bpy.ops.sub.create_ik_bones() == {'FINISHED'}
check(rig, 'IK Tools')

# A file saved by an older version, with a rig in place and with the rig already removed.
make_rig('OldRig')
create(setup_ik=True)
make_rig('OldRemoved')
for name in ('OldRig', 'OldRemoved'):
    for center in CENTERS:
        bone = bpy.data.objects[name].data.bones[center]
        bone.hide = bone.hide_select = True

with tempfile.TemporaryDirectory() as folder:
    path = str(Path(folder) / 'old.blend')
    bpy.ops.object.mode_set(mode='OBJECT')
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    for name in ('Plain', 'Baked', 'IKTools', 'OldRig', 'OldRemoved'):
        check(bpy.data.objects[name], 'reopened ' + name)

    # Once unlocked, hiding or locking them by hand is the user's choice and sticks
    # on both migrated rigs and rigs that were never locked before.
    bpy.data.objects['OldRig'].data.bones['LegC'].hide_select = True
    bpy.data.objects['IKTools'].data.bones['LegC'].hide = True
    bpy.data.objects['IKTools'].data.bones['ClavicleC'].hide_select = True
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    assert bpy.data.objects['OldRig'].data.bones['LegC'].hide_select
    assert bpy.data.objects['IKTools'].data.bones['LegC'].hide
    assert bpy.data.objects['IKTools'].data.bones['ClavicleC'].hide_select
    bpy.ops.wm.read_homefile(use_empty=True)

print('CENTER BONES STAY SELECTABLE PASSED')
