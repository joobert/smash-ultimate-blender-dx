"""Auto Swing groups chains by type and writes what the native library finds into the swing data."""
from math import cos, radians, sin, tau
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import bmesh

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('floor = importlib.import_module')[0], str(fixture), 'exec'))
swing = importlib.import_module(MODULE + '.source.swing.operators')
auto = importlib.import_module(MODULE + '.source.swing.auto_swing')
swing.add_hash_to_param_labels = lambda *_args, **_kwargs: None
labels.add_hash_label = lambda *_args, **_kwargs: None

scene = bpy.context.scene
scene.frame_start, scene.frame_end = 1, 24
arm = bpy.data.objects.new('AutoCol', bpy.data.armatures.new('AutoCol'))
scene.collection.objects.link(arm)
bpy.context.view_layer.objects.active = arm
arm.select_set(True)
bpy.ops.object.mode_set(mode='EDIT')
bones = {}
for name, head, tail, parent in (
    ('Hip', (0, 0, 10), (0, 0, 11), None),
    ('LegL', (1, 0, 9), (1, 0, 5), 'Hip'), ('KneeL', (1, 0, 5), (1, 0, 1), 'LegL'),
    ('S_SkirtA1', (1, -1.6, 9.5), (1, -1.6, 7.5), 'Hip'), ('S_SkirtA2', (1, -1.6, 7.5), (1, -1.6, 5.5), 'S_SkirtA1'),
    ('S_SkirtA2_null', (1, -1.6, 5.5), (1, -1.6, 4.5), 'S_SkirtA2'),
    ('S_SkirtB1', (-1, -1.6, 9.5), (-1, -1.6, 7.5), 'Hip'), ('S_SkirtB2', (-1, -1.6, 7.5), (-1, -1.6, 5.5), 'S_SkirtB1'),
    ('S_SkirtB2_null', (-1, -1.6, 5.5), (-1, -1.6, 4.5), 'S_SkirtB2'),
):
    bone = arm.data.edit_bones.new(name)
    bone.head, bone.tail = head, tail
    bone.parent = bones.get(parent)
    bones[name] = bone
bpy.ops.object.mode_set(mode='OBJECT')
with patch.object(swing, 'save_swing_bone_chain_hashes'):
    for start, end in (('S_SkirtA1', 'S_SkirtA2'), ('S_SkirtB1', 'S_SkirtB2')):
        assert bpy.ops.sub.swing_bone_chain_add(start_bone_name=start, end_bone_name=end) == {'FINISHED'}
ssd = arm.data.sub_swing_data
for chain in ssd.swing_bone_chains:
    for swing_bone in chain.swing_bones:
        swing_bone.collision_size = (0.1, 0.1)

# Body: a leg tube (radius 0.7) weighted to LegL/KneeL. Cloth: a strip hanging in front, weighted to the skirt.
bm = bmesh.new()
weights = []
rings = [[bm.verts.new((1 + 0.7 * cos(a * tau / 16), 0.7 * sin(a * tau / 16), z)) for a in range(16)] for z in range(1, 10)]
for below, above in zip(rings, rings[1:]):
    for a in range(16):
        bm.faces.new((below[a], below[a - 15], above[a - 15], above[a]))
weights += [(v, 'LegL' if v.co.z > 5 else 'KneeL') for ring in rings for v in ring]
strip = [[bm.verts.new((1 + dx, -1.6, z)) for dx in (-0.3, 0.3)] for z in (9.5, 8.5, 7.5, 6.5, 5.5)]
for top, bottom in zip(strip, strip[1:]):
    bm.faces.new((top[0], top[1], bottom[1], bottom[0]))
weights += [(v, 'S_SkirtA1' if v.co.z > 7.5 else 'S_SkirtA2') for row in strip for v in row]
bm.verts.index_update()
order = [(v.index, group) for v, group in weights]
mesh = bpy.data.meshes.new('Body')
bm.to_mesh(mesh)
bm.free()
body = bpy.data.objects.new('Body', mesh)
scene.collection.objects.link(body)
body.parent = arm
body.modifiers.new('Armature', 'ARMATURE').object = arm
for index, group in order:
    group_obj = body.vertex_groups.get(group) or body.vertex_groups.new(name=group)
    group_obj.add([index], 1.0, 'REPLACE')

# The leg kicks forward through the skirt and stays there.
leg = arm.pose.bones['LegL']
leg.rotation_mode = 'XYZ'
for frame, angle in ((1, 0.0), (8, -0.45), (24, -0.45)):
    leg.rotation_euler = (angle, 0, 0)
    leg.keyframe_insert('rotation_euler', frame=frame)
scene.frame_set(1)

# Both chains are detected as one skirt group, and Auto Swing may set everything for it.
assert auto.detect_groups(arm.data) == 2
assert len(ssd.swing_groups) == 1, [g.name for g in ssd.swing_groups]
group = ssd.swing_groups[0]
assert group.swing_type == 'SKIRT' and len(group.chains) == 2
assert group.use_vanilla_physics and group.connect_chains
assert auto.detect_groups(arm.data) == 0, 'chains already in a group stay put'
group.swing_type = 'CUSTOM'
assert not group.use_vanilla_physics and not group.connect_chains
group.swing_type = 'SKIRT'


def values(chain):
    return [(tuple(bone.angle_z), tuple(bone.angle_y), bone.goal_strength, bone.inertial_mass, bone.local_gravity,
             tuple(bone.collision_size), [(ref.collision_type, ref.collision_index) for ref in bone.collisions])
            for bone in chain.swing_bones]


def everything():
    return ([values(chain) for chain in ssd.swing_bone_chains], [c.name for c in ssd.capsules],
            [e.name for e in ssd.ellipsoids], [(c.start_bone_name, c.end_bone_name) for c in ssd.connections])


# A shape made by hand that no chain uses is never touched.
hand = ssd.spheres.add()
hand.name, hand.bone, hand.radius = 'hipcol', 'Hip', 0.5
skirt_a, skirt_b = ssd.swing_bone_chains
before = everything()
assert bpy.ops.sub.swing_auto_swing() == {'FINISHED'}
assert scene.frame_current == 1
report = auto.last_report(arm.data)
assert report['animations'] == 1, report
result, = report['groups']
assert result['kind'] == 'Skirt' and result['chain_names'] == [skirt_a.name, skirt_b.name], result
assert not result['kept'] and result['like'], result
assert result['after']['cost'] < result['before']['cost'], result
assert result['after']['clipping'] < 0.2 * result['before']['clipping'], result
after = everything()
assert after != before
for chain in (skirt_a, skirt_b):
    for swing_bone in chain.swing_bones:
        # New chains swing freely; a skirt has limits in degrees, not in radians.
        assert max(swing_bone.angle_z[1] - swing_bone.angle_z[0],
                   swing_bone.angle_y[1] - swing_bone.angle_y[0]) > radians(5), tuple(swing_bone.angle_z)
        assert min(swing_bone.angle_z[1] - swing_bone.angle_z[0],
                   swing_bone.angle_y[1] - swing_bone.angle_y[0]) < radians(359)
        assert swing_bone.blender_object is not None
assert 'hipcol' in ssd.spheres and len(ssd.spheres) == 1
shapes = [*ssd.capsules, *ssd.ellipsoids]
assert shapes and all(shape.name.startswith('auto_') and shape.blender_object is not None for shape in shapes)
for index, shape in enumerate(ssd.capsules):
    assert shape.blender_object.data.sub_swing_data_linked_mesh.collision_collection_index == index
used = {(ref.collision_type, ref.collision_index) for chain in ssd.swing_bone_chains
        for swing_bone in chain.swing_bones for ref in swing_bone.collisions}
assert used == {('CAPSULE', i) for i in range(len(ssd.capsules))} | {
    ('ELLIPSOID', i) for i in range(len(ssd.ellipsoids))}, used
assert auto.verdict(result) in ('No clipping left', 'No clipping, like before') or 'less clipping' in auto.verdict(result)

# The file that is written has the values the run judged: the library finds nothing better, so it all stays.
assert bpy.ops.sub.swing_auto_swing() == {'FINISHED'}
again, = auto.last_report(arm.data)['groups']
assert again['kept'], again
assert abs(again['before']['cost'] - result['after']['cost']) < 0.02 + 0.05 * result['after']['cost'], (again, result)
assert everything() == after
assert 'Left alone' in auto.verdict(again)

# Undoing a run takes its report away as well.
del arm.data[auto._RUN]
assert auto.last_report(arm.data) is None

# "Set Physics" off keeps the values and only changes what the chains collide with.
for swing_bone in (*skirt_a.swing_bones, *skirt_b.swing_bones):
    swing_bone.goal_strength, swing_bone.angle_z, swing_bone.angle_y = 7.0, (-1.0, 1.0), (-1.0, 1.0)
    swing_bone.collisions.clear()
group.use_vanilla_physics = group.connect_chains = False
assert bpy.ops.sub.swing_auto_swing(scope='ACTIVE') == {'FINISHED'}
for swing_bone in (*skirt_a.swing_bones, *skirt_b.swing_bones):
    assert abs(swing_bone.goal_strength - 7.0) < 1e-6 and abs(swing_bone.angle_z[1] - 1.0) < 1e-3
group.use_vanilla_physics = group.connect_chains = True

# Excluded groups are left alone, and nothing changed, so the operator cancels without an undo step.
group.enabled = False
reports = []
operator = SimpleNamespace(scope='ALL', report=lambda kind, text: reports.append(text))
steps = auto.SUB_OT_swing_auto_swing.batch_steps(operator, bpy.context)
progress = importlib.import_module(MODULE + '.source.core.progress')
assert progress.finish_steps(steps) == {'CANCELLED'}
assert reports == ['No swing chains are in an included Auto Swing group'], reports
group.enabled = True

# Esc stops a run without changing anything.
state = everything()
reports.clear()
steps = auto.SUB_OT_swing_auto_swing.batch_steps(operator, bpy.context)
next(steps)
progress._stack[0].request_cancel()
assert progress.finish_steps(steps) == {'CANCELLED'}
assert reports == ['Auto Swing was cancelled'] and everything() == state and scene.frame_current == 1

# Chains that rest on others come later; connected ones stay together, and circles do no harm.
assert auto.chain_order(3, [0, 1, 2], [(0, 1)]) == [0, 1, 2]
assert auto.chain_order(3, [0, 1, 2], [(2, 0), (2, 1)]) == [2, 0, 1]
assert auto.chain_order(3, [0, 0, 2], [(2, 0), (0, 2)]) == [2, 0, 1]
auto._order_chains(arm.data, [('S_SkirtB1', 'S_SkirtA1')])
if not len(ssd.connections):
    assert [chain.start_bone_name for chain in ssd.swing_bone_chains] == ['S_SkirtB1', 'S_SkirtA1']
    assert arm.data.bones['S_SkirtB2'].sub_swing_blender_bone_data.swing_bone_chain_index == 0
    auto._order_chains(arm.data, [('S_SkirtA1', 'S_SkirtB1')])

# Shapes and connections of earlier versions go when nothing uses them.
for chain in ssd.swing_bone_chains:
    for swing_bone in chain.swing_bones:
        swing_bone.collisions.clear()
for name in ('legl_auto', 'auto_legl_capsule', 'mine_auto'):
    shape = ssd.capsules.add()
    shape.name, shape.start_bone_name, shape.end_bone_name = name, 'LegL', 'KneeL'
auto._remove_unused_shapes(arm.data)
assert [c.name for c in ssd.capsules] == ['mine_auto'], [c.name for c in ssd.capsules]
for index in range(len(ssd.connections) - 1, -1, -1):
    auto._remove_connection(ssd, index)
print('SWING_AUTO_SWING_OK')

# Recursive Creation pairs the bones further down two chains: A1-B1, then A2-B2.
assert bpy.ops.sub.swing_data_connection_add(start_bone_name='S_SkirtA1', end_bone_name='S_SkirtB1',
                                             radius=0.2, length=1.0, recursive=True) == {'FINISHED'}
assert [(c.start_bone_name, c.end_bone_name) for c in ssd.connections] == [
    ('S_SkirtA1', 'S_SkirtB1'), ('S_SkirtA2', 'S_SkirtB2')]
assert all(c.blender_object is not None and abs(c.radius - 0.2) < 1e-6 for c in ssd.connections)
# Without it only the selected pair is created, and repeating recursion skips existing pairs.
assert bpy.ops.sub.swing_data_connection_add(start_bone_name='S_SkirtA2', end_bone_name='S_SkirtB2',
                                             radius=0.2, length=1.0, recursive=False) == {'FINISHED'}
assert len(ssd.connections) == 3
assert bpy.ops.sub.swing_data_connection_add(start_bone_name='S_SkirtA1', end_bone_name='S_SkirtB1',
                                             radius=0.2, length=1.0, recursive=True) == {'FINISHED'}
assert len(ssd.connections) == 4
print('SWING_RECURSIVE_CONNECTIONS_OK')

# The inline "New Connection" form: the eyedropper fills a field from the active bone, and the form passes Recursive.
for connection_index in range(len(ssd.connections) - 1, -1, -1):
    ssd.active_connection_index = connection_index
    assert bpy.ops.sub.swing_data_connection_remove() == {'FINISHED'}
assert bpy.ops.sub.swing_shape_add_start(shape_type='CONNECTION') == {'FINISHED'}
draft = ssd.shape_draft
arm.data.bones.active = arm.data.bones['Hip']
assert bpy.ops.sub.swing_draft_pick_active_bone(field='start_bone_name') == {'CANCELLED'}, 'Hip is not a swing bone'
for field, bone in (('start_bone_name', 'S_SkirtA1'), ('end_bone_name', 'S_SkirtB1')):
    arm.data.bones.active = arm.data.bones[bone]
    assert bpy.ops.sub.swing_draft_pick_active_bone(field=field) == {'FINISHED'}
assert (draft.start_bone_name, draft.end_bone_name) == ('S_SkirtA1', 'S_SkirtB1')
draft.recursive = True
assert bpy.ops.sub.swing_shape_add_confirm() == {'FINISHED'}
assert [(c.start_bone_name, c.end_bone_name) for c in ssd.connections] == [
    ('S_SkirtA1', 'S_SkirtB1'), ('S_SkirtA2', 'S_SkirtB2')]
print('SWING_CONNECTION_FORM_OK')

# The form fills Length with the bones' rest tip distance (2.0 here); recursion keeps the same ratio lower down.
assert all(abs(c.length - 2.0) < 1e-3 for c in ssd.connections), [c.length for c in ssd.connections]
for connection_index in range(len(ssd.connections) - 1, -1, -1):
    ssd.active_connection_index = connection_index
    assert bpy.ops.sub.swing_data_connection_remove() == {'FINISHED'}
assert bpy.ops.sub.swing_data_connection_add(start_bone_name='S_SkirtA1', end_bone_name='S_SkirtB1',
                                             radius=0.2, length=1.0, recursive=True) == {'FINISHED'}
assert [round(c.length, 3) for c in ssd.connections] == [1.0, 1.0]
print('SWING_CONNECTION_LENGTH_OK')

types = importlib.import_module(MODULE + '.source.swing.swing_types')
# Every type says how it moves.
feel = ('heavy', 'light', 'floaty', 'weightless', 'bouncy', 'medium weight', 'stiff')
for key, kind in types.SWING_TYPES.items():
    assert key in ('CUSTOM', 'OTHER') or any(word in kind.description.lower() for word in feel), key

# Type keywords match at the start of a word, with a fallback for run-together names.
assert types.detect_type('S_Hat1', 'S_Hat1', 'Head') == 'HAT'
assert types.detect_type('S_HatL', 'S_HatL', '') == 'HAT'
assert types.detect_type('S_Chatter', 'S_Chatter1', '') == 'OTHER'
assert types.detect_type('S_Block', 'S_Block1', 'Head') == 'HAIR', 'falls back to the parent hint'
assert types.detect_type('S_HeadBand', 'S_HeadBand1', 'Head') == 'SCARF'
assert types.detect_type('s_backhair', 's_backhair1', '') == 'HAIR'
assert types.detect_type('S_ShirtTail', 'S_ShirtTail1', '') == 'SHIRTTAIL'
assert types.detect_type('S_SkirtF', 'S_SkirtF1', '') == 'SKIRT'
print('SWING_TYPE_DETECTION_WORDS_OK')
