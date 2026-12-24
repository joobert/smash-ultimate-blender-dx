"""Run with blender --background --factory-startup --python this_file.py."""
import importlib.util
from pathlib import Path
import sys

import bpy
from mathutils import Matrix

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('bake_worker', ROOT / 'source/anim/retargeting/bake_worker.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
baker = worker.load_baker()


def rig(name):
    data = bpy.data.armatures.new(name)
    obj = bpy.data.objects.new(name, data)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    for name, parent, x in [('root', None, 0), ('child', 'root', 0), ('rest', None, 2), ('helper_RET', None, 3)]:
        bone = data.edit_bones.new(name)
        bone.head = (x, 1 if parent else 0, 0)
        bone.tail = (x, 2 if parent else 1, 0)
        if parent:
            bone.parent = data.edit_bones[parent]
            bone.inherit_scale = 'NONE'
    bpy.ops.object.mode_set(mode='OBJECT')
    obj.animation_data_create()
    return obj


def clip(source, name, sparse=False):
    baker.assign_action(source.animation_data, None)
    baker._reset_pose(source)
    action = bpy.data.actions.new(name)
    baker.assign_action(source.animation_data, action)
    for frame in [1, 3]:
        root = source.pose.bones['root']
        root.rotation_mode = 'XYZ'
        root.rotation_euler.z = frame * 0.2
        root.keyframe_insert('rotation_euler', frame=frame)
        if not sparse:
            child = source.pose.bones['child']
            child.location.x = frame * 0.4
            child.keyframe_insert('location', frame=frame)
            root.scale = (1 + frame * .1, 1, 1)
            root.keyframe_insert('scale', frame=frame)
    return action


def expected(source, dest, action):
    baker.assign_action(source.animation_data, None)
    baker.assign_action(dest.animation_data, None)
    baker._reset_pose(source)
    baker._reset_pose(dest)
    baker.assign_action(source.animation_data, action)
    result = []
    for frame in range(1, 4):
        bpy.context.scene.frame_set(frame)
        bpy.context.view_layer.update()
        evaluated = dest.evaluated_get(bpy.context.evaluated_depsgraph_get())
        result.append([evaluated.matrix_world @ bone.matrix for bone in evaluated.pose.bones])
    return result


def check(parallel, bone_parent=False):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    for name in ('root', 'child'):
        c = dest.pose.bones[name].constraints.new('COPY_TRANSFORMS')
        c.target, c.subtarget = source, name
    external = bpy.data.objects.new('Custom target', None)
    bpy.context.collection.objects.link(external)
    external.location = (2, 3, 1)
    c = dest.pose.bones['rest'].constraints.new('COPY_LOCATION')
    c.target = external  # No source action channels and a user-added COPY constraint.
    c.influence = .5
    c = dest.pose.bones['helper_RET'].constraints.new('COPY_ROTATION')
    c.target, c.subtarget = source, 'root'
    parent = rig('Parent') if bone_parent else bpy.data.objects.new('Parent', None)
    if not bone_parent:
        bpy.context.collection.objects.link(parent)
    parent.location = (1, 0, 2)
    dest.parent = parent
    if bone_parent:
        dest.parent_type = 'BONE'
        dest.parent_bone = 'child'
    dest.matrix_parent_inverse = Matrix.Translation((0, 0, -2))
    dest.delta_location = (.2, 0, 0)
    c = dest.constraints.new('COPY_LOCATION')
    c.target = external
    c.influence = .3
    actions = [clip(source, 'Attack'), clip(source, 'Idle', True)]
    reference = [expected(source, dest, action) for action in actions]
    if parallel == 'VISIBLE':
        count = baker.bake_visible_actions(bpy.context, source, dest, actions)
        assert count == 2
        pairs = list(zip(actions, [bpy.data.actions['Attack'], bpy.data.actions['Idle']]))
    elif parallel == 'CONSTRAINED':
        pairs = baker.bake_constrained_actions(bpy.context, source, dest, actions)
    else:
        pairs = baker.bake_visual_actions(bpy.context, source, dest, actions, parallel=parallel)
    assert [a.name for a, _ in pairs] == ['Attack_old', 'Idle_old']
    assert [a.name for _, a in pairs] == ['Attack', 'Idle']
    # Verify in both switching directions; rest keys must overwrite prior poses.
    for index in (1, 0, 1):
        baker.load_baked_action(dest, pairs[index][1])
        for frame in range(1, 4):
            bpy.context.scene.frame_set(frame)
            bpy.context.view_layer.update()
            evaluated = dest.evaluated_get(bpy.context.evaluated_depsgraph_get())
            for bone, matrix in zip(evaluated.pose.bones, reference[index][frame - 1]):
                actual = evaluated.matrix_world @ bone.matrix
                error = max(abs(a - b) for ar, br in zip(actual, matrix) for a, b in zip(ar, br))
                assert error < 2e-5, (parallel, index, frame, bone.name, error)
    print('PASS visual matrices, sparse clips, user constraints, helpers, object parenting, names; parallel=', parallel)


check(False)
check('VISIBLE')
check('CONSTRAINED')
check(False, bone_parent=True)


def check_worker_ik_parent():
    """A finger constrained in world space needs the same wrist in the worker."""
    from unittest.mock import patch
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    action = clip(source, 'Grip')
    source.pose.bones['helper_RET'].rotation_mode = 'XYZ'
    source.pose.bones['helper_RET'].rotation_euler.x = 0.45
    wrist = dest.pose.bones['root'].constraints.new('COPY_ROTATION')
    wrist.target, wrist.subtarget = source, 'root'
    finger = dest.pose.bones['child'].constraints.new('COPY_ROTATION')
    finger.target, finger.subtarget = source, 'helper_RET'
    bpy.types.Armature.sub_use_ik_arms = bpy.props.FloatProperty(default=0.0)
    try:
        dest.data.sub_use_ik_arms = 1.0
        driver = wrist.driver_add('influence').driver
        driver.type = 'AVERAGE'
        target = driver.variables.new().targets[0]
        target.id_type, target.id = 'ARMATURE', dest.data
        target.data_path = 'sub_use_ik_arms'
        reference = expected(source, dest, action)
        with patch.object(baker, '_should_use_workers', return_value=True):
            pairs = baker.bake_visual_actions(bpy.context, source, dest, [action], keep_ik_bones=True)
        baker.load_baked_action(dest, pairs[0][1])
        for frame, matrices in enumerate(reference, 1):
            bpy.context.scene.frame_set(frame)
            for bone, matrix in zip(dest.pose.bones, matrices):
                actual = dest.matrix_world @ bone.matrix
                assert max(abs(a - b) for r, s in zip(actual, matrix) for a, b in zip(r, s)) < 2e-5, bone.name
    finally:
        del bpy.types.Armature.sub_use_ik_arms


check_worker_ik_parent()


def check_same_armature_and_rollback():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source = rig('Own Actions')
    actions = [clip(source, 'Original.001'), clip(source, 'Sparse', True)]
    # A user IK constraint changes the parent chain, not just the constrained bone.
    target = bpy.data.objects.new('IK target', None)
    bpy.context.collection.objects.link(target)
    target.location = (.5, 1.7, .3)
    constraint = source.pose.bones['child'].constraints.new('IK')
    constraint.target = target
    constraint.chain_count = 2
    reference = [expected(source, source, action) for action in actions]
    pairs = baker.bake_visual_actions(bpy.context, source, source, actions, parallel=True)
    assert pairs[0][1].name == 'Original.001'
    for index, (_, action) in enumerate(pairs):
        baker.load_baked_action(source, action)
        for frame in range(1, 4):
            bpy.context.scene.frame_set(frame)
            evaluated = source.evaluated_get(bpy.context.evaluated_depsgraph_get())
            for bone, matrix in zip(evaluated.pose.bones, reference[index][frame - 1]):
                actual = evaluated.matrix_world @ bone.matrix
                error = max(abs(a - b) for ar, br in zip(actual, matrix) for a, b in zip(ar, br))
                assert error < 2e-5, ('same armature IK', index, frame, bone.name, error)
    before = set(bpy.data.actions.keys())
    write_channel = baker._write_channel
    def fail(*args, **kwargs):
        raise RuntimeError('injected curve writing failure')
    baker._write_channel = fail
    try:
        try:
            baker.bake_visual_actions(bpy.context, source, source, [pairs[0][1]], parallel=False)
        except RuntimeError as error:
            assert 'injected' in str(error)
        else:
            raise AssertionError('Expected failure')
    finally:
        baker._write_channel = write_channel
    assert set(bpy.data.actions.keys()) == before
    assert source.animation_data.action == pairs[-1][1]
    print('PASS same-armature IK, exact original names, failure rollback')


check_same_armature_and_rollback()


def check_live_samples_no_temp_scene_override_leak():
    """Yielding from _live_samples must not leave a temp scene override active.

    Otherwise progress redraws (or any bpy.ops call with a window override)
    crash Blender 5.2 in deg_update_eval_copy_datablock when the destination
    armature is in POSE mode and extra objects exist in the scene.
    """
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    # Add an unrelated object so _evaluation_scene allocates __ultimate_bake_eval.
    extra = bpy.data.objects.new('Mesh', bpy.data.meshes.new('Mesh'))
    bpy.context.collection.objects.link(extra)
    c = dest.pose.bones['root'].constraints.new('COPY_TRANSFORMS')
    c.target, c.subtarget = source, 'root'
    actions = [clip(source, 'ClipA'), clip(source, 'ClipB')]

    bpy.context.view_layer.objects.active = dest
    dest.select_set(True)
    bpy.ops.object.mode_set(mode='POSE')

    orig_scene = bpy.context.scene
    orig_vl = bpy.context.view_layer
    names = [b.name for b in dest.pose.bones]
    bases = [baker._object_channels(obj, static=True) for obj in (source, dest)]
    slots = [None] * len(actions)

    yielded = 0
    for _index, _result in baker._live_samples(bpy.context, source, dest, actions, names, bases, slots):
        yielded += 1
        assert bpy.context.scene == orig_scene, 'temp eval scene leaked across yield'
        assert bpy.context.view_layer == orig_vl, 'temp eval view_layer leaked across yield'
        # Exact pattern that crashed Blender 5.2 when temp_override(scene=tmp) leaked.
        with bpy.context.temp_override(window=bpy.context.window):
            bpy.ops.pose.select_all(action='DESELECT')
    assert yielded == len(actions)
    print('PASS live_samples does not leak temp_override across yields (Blender 5.2 crash guard)')


check_live_samples_no_temp_scene_override_leak()


def check_interactive_bake():
    from unittest.mock import patch
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    extra = bpy.data.objects.new('Extra', None)
    bpy.context.collection.objects.link(extra)
    action = clip(source, 'Interactive')
    scene = bpy.context.scene
    frame = scene.frame_current
    # Force a timer break after each sampled frame, even on a fast machine.
    with patch.object(baker.time, 'perf_counter', side_effect=iter(range(1000))):
        for cancel in (True, False):
            steps = baker.bake_visual_steps(bpy.context, source, dest, [action], interactive=True)
            badge = next(steps)
            assert next(steps) is badge and 0 < badge.fraction < 1
            assert bpy.context.scene == scene
            if cancel:
                badge.request_cancel()
            pairs = baker.run_bake_steps(steps)
            assert scene.frame_current == frame
            assert not bpy.data.scenes.get('__ultimate_bake_eval')
            if cancel:
                assert not pairs and action.name == 'Interactive'
                assert source.animation_data.action == action
            else:
                assert len(pairs) == 1 and pairs[0][1].name == 'Interactive'


check_interactive_bake()


def check_unkeyed_bones_skipped_in_retarget_bake():
    """Retarget bake must not write keyframes for unmapped or unkeyed bones."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    # Only root and child are mapped; rest and helper_RET are unmapped.
    for name in ('root', 'child'):
        c = dest.pose.bones[name].constraints.new('COPY_TRANSFORMS')
        c.target, c.subtarget = source, name
    # Dense clip keys root + child; sparse clip keys only root.
    dense = clip(source, 'Dense', sparse=False)
    sparse = clip(source, 'SparseOnlyRoot', sparse=True)
    # Rest-keyed clip explicitly keys child at exact rest pose.
    baker.assign_action(source.animation_data, None)
    baker._reset_pose(source)
    rest_keyed = bpy.data.actions.new('RestKeyedChild')
    baker.assign_action(source.animation_data, rest_keyed)
    source.pose.bones['child'].location = (0.0, 0.0, 0.0)
    source.pose.bones['child'].keyframe_insert('location', frame=1)

    pairs = baker.bake_visual_actions(
        bpy.context, source, dest, [dense, sparse, rest_keyed], parallel=False,
        skip_unkeyed=True,
    )
    from _ultimate_bake_worker.source.anim.fcurve_compat import get_all_action_fcurves

    def keyed_bones(act):
        out = set()
        obj_keys = False
        for fc in get_all_action_fcurves(act, id_type='OBJECT'):
            if fc.data_path.startswith('pose.bones["'):
                out.add(fc.data_path.split('pose.bones["', 1)[1].split('"]', 1)[0])
            elif fc.data_path in {'location', 'rotation_quaternion', 'rotation_euler', 'rotation_axis_angle', 'scale'}:
                obj_keys = True
        return out, obj_keys

    dense_bones, dense_obj = keyed_bones(pairs[0][1])
    sparse_bones, sparse_obj = keyed_bones(pairs[1][1])
    rest_bones, rest_obj = keyed_bones(pairs[2][1])

    assert dense_bones == {'root', 'child'} and not dense_obj, (dense_bones, dense_obj)
    assert sparse_bones == {'root'} and not sparse_obj, (sparse_bones, sparse_obj)
    assert rest_bones == {'child'} and not rest_obj, (rest_bones, rest_obj)

    # Switching Dense -> Sparse via load_baked_action resets unkeyed child to rest.
    baker.load_baked_action(dest, pairs[0][1])
    bpy.context.scene.frame_set(3)
    bpy.context.view_layer.update()
    assert abs(dest.pose.bones['child'].location.x - 1.2) < 1e-4
    baker.load_baked_action(dest, pairs[1][1])
    bpy.context.scene.frame_set(3)
    bpy.context.view_layer.update()
    assert abs(dest.pose.bones['child'].location.x) < 1e-5
    # Off by default: every bone is written, rest keys included, as before PR #5.
    sparse_again = clip(source, 'SparseDefault', sparse=True)
    full = baker.bake_visual_actions(bpy.context, source, dest, [sparse_again], parallel=False)
    full_bones, _ = keyed_bones(full[0][1])
    assert full_bones == {pb.name for pb in dest.pose.bones}, full_bones
    print('PASS retarget bake skips unmapped/unkeyed bones and resets pose on action switch')


check_unkeyed_bones_skipped_in_retarget_bake()


def check_object_motion(start):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    obj = rig('Animated')
    obj.location.y = 8
    obj.delta_location.z = 3
    for frame in (1, 2, 3):
        obj.location.x = frame * 2
        obj.delta_location.x = frame
        obj.scale.x = 0 if frame == 2 else 1
        for path in ('location', 'delta_location', 'scale'):
            obj.keyframe_insert(path, index=0, frame=frame)
    bpy.context.scene.frame_set(start)
    action = obj.animation_data.action
    baker.bake_visual_actions(bpy.context, obj, obj, [action], parallel=False)
    for frame in (1, 2, 3):
        bpy.context.scene.frame_set(frame)
        assert tuple(obj.location) == (0, 8, 0), obj.location
        assert tuple(obj.delta_location) == (0, 0, 0)
        assert tuple(obj.scale) == (1, 1, 1)
        root = obj.pose.bones['root']
        assert abs(root.matrix.translation.x - frame * 3) < 1e-5, root.matrix
        assert abs(root.matrix.translation.z - 3) < 1e-5, root.matrix


check_object_motion(1)
check_object_motion(2)


def check_mixed_motion(previous_frame):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    obj = rig('Mixed')
    obj.location.y = 8
    idle = clip(obj, 'Idle')
    move = clip(obj, 'Move')
    for frame in (1, 3):
        obj.location.x = frame * 2
        obj.keyframe_insert('location', index=0, frame=frame)
    bpy.context.scene.frame_set(previous_frame)
    baker.assign_action(obj.animation_data, idle)
    bpy.context.scene.frame_set(1)
    pairs = baker.bake_visual_actions(bpy.context, obj, obj, [move, idle], parallel=False)
    for (_, action), expected in zip(pairs, ((2, 4, 6), (0, 0, 0))):
        baker.load_baked_action(obj, action)
        for frame, x in enumerate(expected, 1):
            bpy.context.scene.frame_set(frame)
            assert tuple(obj.location) == (0, 8, 0), obj.location
            assert abs(obj.pose.bones['root'].matrix.translation.x - x) < 1e-5


check_mixed_motion(1)
check_mixed_motion(3)


def check_custom_ik_output():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    obj = rig('Custom')
    source = rig('Other')
    obj.data.bones['rest'].name = 'FootIKL'
    source.data.bones['rest'].name = 'FootIKL'
    obj.data.bones['child'].name = 'ankle.L'
    ankle = obj.pose.bones['ankle.L']
    output = ankle.constraints.new('COPY_ROTATION')
    output.target, output.subtarget = obj, 'FootIKL'
    link = ankle.constraints.new('COPY_ROTATION')
    link.target, link.subtarget = source, 'FootIKL'
    action = clip(obj, 'Custom IK', sparse=True)
    baker.bake_visual_actions(bpy.context, obj, obj, [action], parallel=False, keep_ik_bones=True)
    assert not output.mute and link.mute
    before = ankle.matrix.to_quaternion()
    obj.pose.bones['FootIKL'].rotation_quaternion = (0.8, 0.6, 0, 0)
    bpy.context.view_layer.update()
    assert before.rotation_difference(ankle.matrix.to_quaternion()).angle > 0.5


check_custom_ik_output()


def check_partial_cancel():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    source, dest = rig('Source'), rig('Destination')
    constraint = dest.pose.bones['root'].constraints.new('COPY_TRANSFORMS')
    constraint.target, constraint.subtarget = source, 'root'
    actions = [clip(source, 'First'), clip(source, 'Second')]
    steps = baker.bake_visual_steps(bpy.context, source, dest, actions, parallel=False, interactive=True)
    badge = next(steps)
    while badge.done < 1:
        badge = next(steps)
    badge.request_cancel()
    pairs = baker.run_bake_steps(steps)
    assert len(pairs) == 1 and pairs[0][1].name == 'First'
    assert source.animation_data.action == actions[1] and actions[1].name == 'Second'
    assert dest.animation_data.action is None and not constraint.mute


check_partial_cancel()


def check_floor_contact_constraints_preserved():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    obj = rig('FloorRig')
    obj.data.bones['rest'].name = 'BL_SUB_IK_FootL'
    obj.data.bones['child'].name = 'Trans'
    solved = bpy.data.objects.new('FloorSolved', None)
    bpy.context.collection.objects.link(solved)
    solved['sub_floor_owner'] = obj
    solve = obj.pose.bones['BL_SUB_IK_FootL'].constraints.new('IK')
    solve.name = 'SUB IK Solve'
    solve.target = solved
    body = obj.pose.bones['Trans'].constraints.new('COPY_LOCATION')
    body.name = 'SUB Floor Body Height'
    body.target = solved
    assert baker.is_rig_ik_constraint(obj, obj.pose.bones['BL_SUB_IK_FootL'], solve)
    assert baker.is_rig_ik_constraint(obj, obj.pose.bones['Trans'], body)
    action = clip(obj, 'FloorClip', sparse=True)
    baker.bake_visual_actions(bpy.context, obj, obj, [action], parallel=False, keep_ik_bones=True)
    assert not solve.mute and not body.mute


check_floor_contact_constraints_preserved()
print('ALL VISUAL BAKE TESTS PASSED')
