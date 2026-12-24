"""Exercise whole-armature rest pose application in Blender."""
from pathlib import Path

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('floor = importlib.import_module')[0], str(fixture), 'exec'))

bpy.ops.object.armature_add()
other = bpy.context.object
bpy.ops.object.armature_add()
rig = bpy.context.object
bone = rig.pose.bones[0]
bone.location.x = 2


def child(name, target):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(1, 0, 0), (0, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    obj.parent = rig
    obj.vertex_groups.new(name=bone.name).add([0], 1, 'REPLACE')
    obj.modifiers.new('Skin', 'ARMATURE').object = target
    return obj


body = child('Body', rig)
body.modifiers.new('Other', 'ARMATURE').object = other
body.modifiers.new('Smooth', 'SUBSURF')
face = child('Face', rig)
face.shape_key_add(name='Basis')
key = face.shape_key_add(name='Smile')
key.data[0].co.x += 1
key.value = 0.5
face.hide_set(True)
unrelated = child('Unrelated', other)
outside = child('Outside', rig)
outside.parent = None
objects = set(bpy.data.objects)
meshes = set(bpy.data.meshes)
mods = list(body.modifiers)
bpy.ops.object.mode_set(mode='POSE')
assert bpy.ops.sub.apply_pose_as_rest_pose() == {'FINISHED'}
assert bpy.context.object == rig and rig.mode == 'POSE'
assert set(bpy.data.objects) == objects and set(bpy.data.meshes) == meshes
assert list(body.modifiers) == mods
assert face.hide_get() and face.modifiers['Skin'].object == rig
assert abs(rig.data.bones[0].head_local.x - 2) < 1e-5
assert abs(body.data.vertices[0].co.x - 3) < 1e-5, body.data.vertices[0].co
assert abs(body.data.vertices[1].co.x) < 1e-5
assert abs(face.data.vertices[0].co.x - 3) < 1e-5
assert abs(face.data.shape_keys.key_blocks[0].data[0].co.x - 3) < 1e-5
assert abs(key.data[0].co.x - 4) < 1e-5 and key.value == 0.5
for obj in (unrelated, outside):
    assert obj.data.vertices[0].co.x == 1
bpy.ops.object.mode_set(mode='OBJECT')
outside.data = body.data
face.hide_viewport = True
rig.pose.bones[0].location.x = 1
assert bpy.ops.sub.apply_pose_as_rest_pose() == {'FINISHED'}
assert rig.mode == 'OBJECT'
assert body.data != outside.data and outside.data.vertices[0].co.x == 3
assert face.hide_viewport and abs(key.data[0].co.x - 5) < 1e-5
assert abs(body.data.vertices[0].co.x - 4) < 1e-5
print('PASS rest pose')

disabled = child('Disabled', rig)
disabled.modifiers[0].show_viewport = False
smooth = child('Normals', rig)
smooth.vertex_groups[0].add([0, 1, 2], 1, 'REPLACE')
smooth.data.polygons[0].use_smooth = True
smooth.data.normals_split_custom_set([(1, 0, 0)] * 3)
bone = rig.pose.bones[0]
bone.rotation_mode = 'XYZ'
bone.rotation_euler.y = 1.0
bpy.context.view_layer.update()
evaluated = smooth.evaluated_get(bpy.context.evaluated_depsgraph_get())
expected = evaluated.data.corner_normals[0].vector.copy()
assert expected.y > .7, expected
assert bpy.ops.sub.apply_pose_as_rest_pose() == {'FINISHED'}
assert (smooth.data.corner_normals[0].vector - expected).length < .001
assert tuple(disabled.data.vertices[0].co) == (1, 0, 0)

# Selecting another armature alongside rig must not apply the other armature's pose.
other_head_before = other.data.bones[0].head_local.copy()
other.pose.bones[0].location.y = 3.0
other.select_set(True)
rig.select_set(True)
bpy.context.view_layer.objects.active = rig
rig.pose.bones[0].location.x = 0.5
assert bpy.ops.sub.apply_pose_as_rest_pose() == {'FINISHED'}
assert (other.data.bones[0].head_local - other_head_before).length < 1e-5
assert abs(other.pose.bones[0].location.y - 3.0) < 1e-5
assert other.select_get() and rig.select_get()
