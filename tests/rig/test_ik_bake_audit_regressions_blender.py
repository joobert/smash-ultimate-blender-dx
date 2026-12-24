"""Regression tests for IK bake edge cases: close subframes, NLA, interpolation, rollback, negative scale, AL."""
from pathlib import Path
import importlib
import math
import os
import sys
import tempfile
import numpy as np
from mathutils import Euler, Matrix, Quaternion, Vector

fixture = Path(__file__).with_name('test_ik_workflow_regressions_blender.py')
exec(compile(fixture.read_text().split('# Full IK hides')[0], str(fixture), 'exec'))

bake_tx = importlib.import_module(MODULE + '.source.rig.ik.bake_transaction')
pose_math = importlib.import_module(MODULE + '.source.anim.tools.pose_math')
al_compat = importlib.import_module(MODULE + '.source.anim.layers.anim_layers_compat')


def sample_matrices(scene, obj, bones, times):
    out = {}
    for t in times:
        whole = math.floor(t)
        scene.frame_set(whole, subframe=t - whole)
        bpy.context.view_layer.update()
        out[t] = {n: obj.pose.bones[n].matrix.copy() for n in bones}
    return out


def worst_pos_drift(a, b, bones):
    return max(((a[t][n].translation - b[t][n].translation).length, n, t)
               for t in a for n in bones)


with tempfile.TemporaryDirectory() as folder:
    base_blend = str(Path(folder) / 'base.blend')
    bpy.ops.wm.save_as_mainfile(filepath=base_blend, copy=True)

    def reset():
        bpy.ops.wm.open_mainfile(filepath=base_blend, use_scripts=False)
        return bpy.context.scene, bpy.context.object

    # 1. Close subframe keys across different bones must not fail Blender's 0.01-frame dedup check.
    for delta in (1e-5, 5e-3):
        scene, obj = reset()
        fc = curves.ensure_fcurve_for_datablock(
            obj.animation_data.action, obj, 'pose.bones["Trans"].location', index=0)
        fc.keyframe_points.insert(2.0 + delta, 0.5)
        fc.update()
        assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}

    # 2. Stale zero FK scale on an IK-driven bone must not overwrite the baked IK rotation.
    scene, obj = reset()
    bpy.ops.object.mode_set(mode='EDIT')
    prop_eb = obj.data.edit_bones.new('Prop')
    prop_eb.head, prop_eb.tail = (4, 7, 1), (4, 9, 1)
    prop_eb.parent = obj.data.edit_bones['HandL']
    bpy.ops.object.mode_set(mode='POSE')
    hand = obj.pose.bones['HandL']
    scene.frame_set(3)
    hand.scale = (0.0, 0.0, 0.0)
    hand.rotation_euler = (2.5, -1.7, 1.9)
    hand.keyframe_insert('scale', frame=3)
    hand.keyframe_insert('rotation_euler', frame=3)
    times = [1.0, 2.0, 3.0, 4.0, 5.0]
    before = sample_matrices(scene, obj, path + ['Prop'], times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    # Default fast integer-frame bake keeps 1 key per integer frame on HandL.
    fc_int = curves.find_fcurve(obj.animation_data.action, 'pose.bones["HandL"].location', index=0)
    assert len(fc_int.keyframe_points) == 5, len(fc_int.keyframe_points)
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path + ['Prop'], times), path + ['Prop'])
    assert drift[0] < 1e-4, f'stale zero FK scale corrupted IK rotation: {drift}'

    # 3. Live NLA: pre-existing ADD blend + partial influence must be overridden to REPLACE 1.0.
    scene, obj = reset()
    anim = obj.animation_data
    src = anim.action
    hik = curves.find_fcurve(src, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points[-1].co.y += 2.0
    hik.update()
    anim.nla_tracks.new().strips.new('Base', 1, src)
    anim.action = None
    anim.action_blend_type = 'ADD'
    anim.action_influence = 0.5
    before = sample_matrices(scene, obj, path, times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, times), path)
    assert drift[0] < 1e-4, f'NLA blend/influence drift: {drift}'

    # 4. Live NLA: solo track must ignore non-solo locked tracks.
    scene, obj = reset()
    anim = obj.animation_data
    src = anim.action
    other = src.copy()
    curves.find_fcurve(other, 'pose.bones["HandL"].location', index=0).lock = True
    t1 = anim.nla_tracks.new()
    t1.strips.new('SoloTrack', 1, src)
    t1.is_solo = True
    t2 = anim.nla_tracks.new()
    t2.strips.new('MutedBySolo', 10, other)
    anim.action = None
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    ranges = [fc.range() for fc in curves.slot_curves(anim.action, anim.action_slot)]
    assert max(r[1] for r in ranges) <= 5.0 + 1e-4

    # 5. Live NLA: scaled strip with authored subframe key preserves peak.
    scene, obj = reset()
    anim = obj.animation_data
    src = anim.action
    hik = curves.find_fcurve(src, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points.insert(2.375, 2.0)
    hik.update()
    strip = anim.nla_tracks.new().strips.new('ScaledSub', 10, src)
    strip.scale = 1.5
    anim.action = None
    sub_times = [10.0, 11.0, 12.0, 12.0625, 12.125, 12.25, 13.0, 16.0]
    before = sample_matrices(scene, obj, path, sub_times)
    assert bpy.ops.sub.apply_ik_animation(preserve_subframes=True) == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, sub_times), path)
    assert drift[0] < 2e-3, f'NLA scaled subframe drift: {drift}'

    # 6. Live NLA: active action layered over an NLA strip preserves combined viewport pose.
    scene, obj = reset()
    anim = obj.animation_data
    base_act = anim.action
    hik = curves.find_fcurve(base_act, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points[-1].co.y += 3.0
    hik.update()
    anim.nla_tracks.new().strips.new('IKStrip', 1, base_act)
    top = bpy.data.actions.new('TopAction')
    anim.action = top
    fc = curves.ensure_fcurve_for_datablock(top, obj, 'pose.bones["Trans"].location', index=2)
    fc.keyframe_points.insert(1, 0.0)
    fc.keyframe_points.insert(5, 2.0)
    fc.update()
    anim.use_nla = True
    before = sample_matrices(scene, obj, path, times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, times), path)
    assert drift[0] < 1e-4, f'active action over NLA drift: {drift}'

    # 7. Stepped CONSTANT IK over existing LINEAR FK keeps CONSTANT hold on small (<12 deg) steps.
    scene, obj = reset()
    action = obj.animation_data.action
    for fc in curves.get_all_action_fcurves(action):
        if 'HandIKL' in fc.data_path or 'ArmIKL' in fc.data_path:
            v0 = fc.keyframe_points[0].co.y
            for kp in fc.keyframe_points:
                kp.co.y = v0
                kp.interpolation = 'CONSTANT'
            fc.update()
    hik = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
    for idx in (2, 3, 4):
        hik.keyframe_points[idx].co.y += 0.15
    hik.update()
    step_times = [1.0, 2.0, 2.75, 2.875, 2.95, 3.0, 4.0, 5.0]
    before = sample_matrices(scene, obj, path, step_times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, step_times), path)
    assert drift[0] < 1e-4, f'small CONSTANT step drifted: {drift}'

    # 8. Old CONSTANT FK keys under smooth LINEAR IK must not stair-step baked FK curves.
    scene, obj = reset()
    action = obj.animation_data.action
    for fc in curves.get_all_action_fcurves(action):
        if any(f'"{n}"' in fc.data_path for n in path):
            for kp in fc.keyframe_points:
                kp.interpolation = 'CONSTANT'
            fc.update()
    hik = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
    for kp in hik.keyframe_points:
        kp.interpolation = 'LINEAR'
    hik.keyframe_points[-1].co.y += 3.0
    hik.update()
    mid_times = [1.0 + i / 8 for i in range(33)]
    before = sample_matrices(scene, obj, path, mid_times)
    assert bpy.ops.sub.apply_ik_animation(preserve_subframes=True) == {'FINISHED'}
    fc_hand = curves.find_fcurve(action, 'pose.bones["HandL"].location', index=0)
    assert set(kp.interpolation for kp in fc_hand.keyframe_points) == {'LINEAR'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, mid_times), path)
    assert drift[0] < 0.02, f'old CONSTANT FK stair-stepped smooth IK: {drift}'

    # 9. _update_keys must clamp steep FREE Bezier handles when inserting subframe keys.
    scene, obj = reset()
    bpy.ops.object.mode_set(mode='EDIT')
    prop_eb = obj.data.edit_bones.new('Prop')
    prop_eb.head, prop_eb.tail = (4, 7, 1), (4, 8, 1)
    prop_eb.parent = obj.data.edit_bones['HandL']
    bpy.ops.object.mode_set(mode='POSE')
    root = obj.pose.bones['Trans']
    prop = obj.pose.bones['Prop']
    for f in (1, 5):
        scene.frame_set(f)
        root.scale = (1.3 if f == 5 else 1.0, 0.7 if f == 5 else 1.0, 1.0)
        root.keyframe_insert('scale', frame=f)
        prop.location = (0.0 if f == 1 else 5.0, 0.0, 0.0)
        prop.keyframe_insert('location', frame=f)
    fc = curves.find_fcurve(obj.animation_data.action, 'pose.bones["Prop"].location', index=0)
    for kp in fc.keyframe_points:
        kp.interpolation = 'BEZIER'
        kp.handle_left_type = 'FREE'
        kp.handle_right_type = 'FREE'
    fc.keyframe_points[0].handle_right = (3.0, 10.0)
    fc.keyframe_points[1].handle_left = (3.0, -5.0)
    fc.update()
    before = sample_matrices(scene, obj, ['Prop'], [1.0, 1.0625, 1.125, 4.875, 4.9375, 5.0])
    assert bpy.ops.sub.apply_ik_animation(preserve_subframes=True) == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, ['Prop'], list(before)), ['Prop'])
    # Without neutralizing the multi-frame FREE Bezier handles, overshoot exceeds 1.0 unit.
    assert drift[0] < 0.08, f'FREE Bezier handle overshoot: {drift}'

    # 10. Bulk bake preserves non-SAP-Data switch action and strips all independent-IK helper curves.
    scene, obj = reset()
    action1 = obj.animation_data.action
    for f in range(1, 6):
        obj.data.sub_use_ik_arms = 0.0 if f < 3 else 1.0
        obj.data.keyframe_insert('sub_use_ik_arms', frame=f)
    obj.data.animation_data.action.name = 'CustomSwitchAction'
    hik = curves.find_fcurve(action1, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points[0].co.y += 5.0
    hik.keyframe_points[1].co.y += 5.0
    hik.update()
    helper = next(b.name for b in obj.data.bones if b.name.startswith('BL_SUB_IK_'))
    obj.pose.bones[helper].keyframe_insert('location', frame=1)
    action2 = action1.copy()
    before = sample_matrices(scene, obj, path, times)
    scene.frame_set(5)
    bpy.context.view_layer.update()
    bulk.get_armature_actions = lambda _: [action1, action2]
    assert bpy.ops.sub.bulk_ik_bake_all('EXEC_DEFAULT') == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, times), path)
    assert drift[0] < 1e-4, f'bulk bake dropped non-SAP switch action: {drift}'
    assert not any(helper in fc.data_path for fc in curves.get_all_action_fcurves(action1))
    assert not any(helper in fc.data_path for fc in curves.get_all_action_fcurves(action2))

    # 11. BakeTransaction rollback removes newly created slot and propagates original error.
    scene, obj = reset()
    act = bpy.data.actions.new('SlotRollbackTest')
    arm_slot = act.slots.new('ARMATURE', 'ArmSlot')
    obj.animation_data.action = act
    obj.animation_data.action_slot = None
    try:
        with bake_tx.BakeTransaction() as tx:
            tx.watch(act, None, owner=obj)
            fc = curves.ensure_fcurve_for_datablock(act, obj, 'pose.bones["HandL"].location', index=0)
            fc.keyframe_points.insert(1, 5.0)
            raise RuntimeError('original bake failure')
    except RuntimeError as exc:
        assert str(exc) == 'original bake failure', exc
    else:
        raise AssertionError('expected original failure')
    assert [s.identifier for s in act.slots] == [arm_slot.identifier]

    # 12. pose_math.fit_sheared_basis handles negative-determinant (mirrored) parent & child.
    for p_scale, c_sign in (((-1.5, 0.8, 1.0), 1.0), ((1.5, 0.8, 1.0), -1.0), ((-1.5, 0.8, 1.0), -1.0)):
        P = Matrix.Diagonal((*p_scale, 1.0))
        R = Euler([math.radians(a) for a in (30, 20, 40)]).to_matrix().to_4x4()
        target = R @ Matrix.Diagonal((c_sign, 1.0, 1.0, 1.0))
        basis = P.inverted_safe() @ target
        fitted = pose_math.fit_sheared_basis(P, target, basis)
        res_mat = P @ fitted
        assert (target.to_scale() - res_mat.to_scale()).length < 1e-4
        assert (target.to_3x3().determinant() * res_mat.to_3x3().determinant()) > 0
        u1, _, vt1 = np.linalg.svd(np.array(target.to_3x3()))
        u2, _, vt2 = np.linalg.svd(np.array(res_mat.to_3x3()))
        assert np.max(np.abs(u1 @ vt1 - u2 @ vt2)) < 1e-3

    # 13. Animation Layers: sparse active layer range, authored subframe key, and exo range.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'helpers'))
    import anim_layers_fixture as F
    if F.anim_layers_path() is not None:
        F.register_anim_layers()
        scene, obj = reset()
        bpy.ops.object.mode_set(mode='EDIT')
        eb = obj.data.edit_bones.new('H_Exo_ArmL')
        eb.head, eb.tail = (0, 0, 1), (1, 0, 1.2)
        eb.parent = obj.data.edit_bones['Trans']
        bpy.ops.object.mode_set(mode='POSE')
        con = obj.pose.bones['H_Exo_ArmL'].constraints.new('COPY_ROTATION')
        con.target, con.subtarget, con.influence = obj, 'ArmL', 0.8
        hik = curves.find_fcurve(obj.animation_data.action, 'pose.bones["HandIKL"].location', index=0)
        hik.keyframe_points.insert(2.375, 2.5)
        hik.keyframe_points.insert(10.0, 3.0)
        hik.update()
        bpy.ops.object.mode_set(mode='OBJECT')
        F.enable_layers(obj, 1)
        bpy.ops.object.mode_set(mode='POSE')
        # Add a single key on frame 1 in the active non-base layer so it is sparse.
        act, _slot = al_compat.viewport_driving_action(obj)
        fc = curves.ensure_fcurve_for_datablock(act, obj, 'pose.bones["Trans"].location', index=0)
        fc.keyframe_points.insert(1, 0.0)
        scene.frame_start, scene.frame_end = 1, 5
        al_times = [1.0, 2.375, 5.0, 8.0, 10.0]
        before = sample_matrices(scene, obj, path + ['H_Exo_ArmL'], al_times)
        assert bpy.ops.sub.apply_ik_animation(bake_exo=True) == {'FINISHED'}
        after = sample_matrices(scene, obj, path + ['H_Exo_ArmL'], al_times)
        drift = worst_pos_drift(before, after, path + ['H_Exo_ArmL'])
        assert drift[0] < 1e-3, f'Animation Layers sparse/subframe drift: {drift}'
        exo_err = max(abs(a - b) for r1, r2 in zip(before[10.0]['H_Exo_ArmL'], after[10.0]['H_Exo_ArmL'])
                      for a, b in zip(r1, r2))
        assert exo_err < 1e-3, f'Animation Layers exo frame 10 drift: {exo_err}'

    # 14. Constrained limb (evaluated fallback) with existing LINEAR FK keeps CONSTANT IK holds.
    scene, obj = reset()
    obj.pose.bones['HandL'].constraints.new('LIMIT_ROTATION')
    action = obj.animation_data.action
    for fc in curves.get_all_action_fcurves(action):
        if 'HandIKL' in fc.data_path or 'ArmIKL' in fc.data_path:
            for kp in fc.keyframe_points:
                kp.interpolation = 'CONSTANT'
            fc.update()
        elif 'HandL' in fc.data_path:
            for kp in fc.keyframe_points:
                kp.interpolation = 'LINEAR'
            fc.update()
    hik = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points[-1].co.y += 2.0
    hik.update()
    half_times = [1.5, 2.5, 3.5, 4.5]
    before = sample_matrices(scene, obj, path, half_times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    after = sample_matrices(scene, obj, path, half_times)
    fc_hand = curves.find_fcurve(action, 'pose.bones["HandL"].location', index=0)
    assert {kp.interpolation for kp in fc_hand.keyframe_points} == {'CONSTANT'}
    drift = worst_pos_drift(before, after, path)
    assert drift[0] < 1e-4, f'constrained CONSTANT IK drifted on existing LINEAR FK: {drift}'

    # 15. Constrained limb (evaluated fallback) with stale CONSTANT FK must not stair-step smooth IK.
    scene, obj = reset()
    obj.pose.bones['HandL'].constraints.new('LIMIT_ROTATION')
    action = obj.animation_data.action
    for fc in curves.get_all_action_fcurves(action):
        if any(f'"{n}"' in fc.data_path for n in path):
            for kp in fc.keyframe_points:
                kp.interpolation = 'CONSTANT'
            fc.update()
        elif 'HandIKL' in fc.data_path:
            for kp in fc.keyframe_points:
                kp.interpolation = 'LINEAR'
            fc.update()
    hik = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
    hik.keyframe_points[-1].co.y += 3.0
    hik.update()
    mid_times = [1.0 + i / 8 for i in range(33)]
    before = sample_matrices(scene, obj, path, mid_times)
    assert bpy.ops.sub.apply_ik_animation(preserve_subframes=True) == {'FINISHED'}
    fc_hand = curves.find_fcurve(action, 'pose.bones["HandL"].location', index=0)
    assert {kp.interpolation for kp in fc_hand.keyframe_points} == {'LINEAR'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, mid_times), path)
    assert drift[0] < 0.02, f'constrained stale CONSTANT FK stair-stepped smooth IK: {drift}'

    # 16. Sheared limb + CONSTANT IK propagates stepped interpolation to existing keyed attachment curves.
    scene, obj = reset()
    bpy.ops.object.mode_set(mode='EDIT')
    peb = obj.data.edit_bones.new('Prop')
    peb.head, peb.tail = (4, 7, 1), (4, 12, 1)
    peb.parent = obj.data.edit_bones['HandL']
    bpy.ops.object.mode_set(mode='POSE')
    root = obj.pose.bones['Trans']
    prop = obj.pose.bones['Prop']
    for f in range(1, 6):
        scene.frame_set(f)
        root.scale = (2.0 if f >= 3 else 1.0, 0.5 if f >= 3 else 1.0, 1.0)
        root.keyframe_insert('scale', frame=f)
        prop.location = (0.0, 0.0, 0.0)
        prop.keyframe_insert('location', frame=f)
    action = obj.animation_data.action
    for fc in curves.get_all_action_fcurves(action):
        if 'Trans' in fc.data_path or 'HandIKL' in fc.data_path or 'ArmIKL' in fc.data_path:
            for kp in fc.keyframe_points:
                kp.interpolation = 'CONSTANT'
            fc.update()
        elif 'Prop' in fc.data_path:
            for kp in fc.keyframe_points:
                kp.interpolation = 'LINEAR'
            fc.update()
    hik = curves.find_fcurve(action, 'pose.bones["HandIKL"].location', index=0)
    for idx in (2, 3, 4):
        hik.keyframe_points[idx].co.y += 2.0
    hik.update()
    step_times = [1.0, 2.0, 2.5, 2.9, 3.0, 4.0, 5.0]
    before = sample_matrices(scene, obj, path + ['Prop'], step_times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path + ['Prop'], step_times), ['Prop'])
    assert drift[0] < 1e-4, f'attachment missed stepped CONSTANT jump: {drift}'

    # 17. Constrained Euler limb crossing +-pi has no 2pi jump, and stash_matrix_basis normalizes AXIS_ANGLE.
    scene, obj = reset()
    hand = obj.pose.bones['HandL']
    hand.rotation_mode = 'XYZ'
    hand.constraints.new('LIMIT_ROTATION')
    hand_ik = obj.pose.bones['HandIKL']
    hand_ik.rotation_mode = 'XYZ'
    for f in range(1, 6):
        scene.frame_set(f)
        hand_ik.rotation_euler = (1.5 + 0.9 * f, 0.0, 0.0)
        hand_ik.keyframe_insert('rotation_euler', frame=f)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    fc_rx = curves.find_fcurve(obj.animation_data.action, 'pose.bones["HandL"].rotation_euler', index=0)
    vals = [kp.co.y for kp in fc_rx.keyframe_points]
    assert max(abs(a - b) for a, b in zip(vals, vals[1:])) < 1.5, f'2pi Euler wrap in evaluated fallback: {vals}'

    from mathutils import Quaternion
    fcurve_bulk = importlib.import_module(MODULE + '.source.anim.fcurve_bulk')
    writer = fcurve_bulk.PoseKeyWriter(obj, continuous_euler=True)
    hand.rotation_mode = 'AXIS_ANGLE'
    q_neg = -Quaternion((0.5, 0.5, 0.5, 0.5)).normalized()
    writer.stash_matrix_basis(hand, 1, Matrix.Identity(4), collapsed_rotation=q_neg)
    writer._expand_all()
    aa_angle = writer._channels[(f'{hand.path_from_id()}.rotation_axis_angle', 0)]['values'][0]
    assert aa_angle <= math.pi + 1e-6, f'unnormalized AXIS_ANGLE angle > pi: {aa_angle}'

    # 18. Bulk bake rollback removes slots newly created on unslotted actions.
    scene, obj = reset()
    a1 = obj.animation_data.action
    a2 = bpy.data.actions.new('UnslottedActionRollback')
    arm_only_slot = a2.slots.new('ARMATURE', 'ArmOnly')
    locked = curves.find_fcurve(a1, 'pose.bones["HandL"].location', index=0)
    locked.lock = True
    bulk.get_armature_actions = lambda _: [a2, a1]
    try:
        bpy.ops.sub.bulk_ik_bake_all('EXEC_DEFAULT')
    except RuntimeError as exc:
        assert 'locked' in str(exc), exc
    else:
        raise AssertionError('Bulk bake should have failed on locked clip')
    locked.lock = False
    assert [s.identifier for s in a2.slots] == [arm_only_slot.identifier], [s.identifier for s in a2.slots]

    # 19. Extreme anisotropic parent scales never diverge past step-0 polar estimate (scalar & batch parity).
    rng = np.random.default_rng(42)
    n_cases = 100
    bases_arr = np.zeros((n_cases, 4, 4))
    targets_arr = np.zeros((n_cases, 4, 4))
    locals_arr = np.zeros((n_cases, 4, 4))
    for i in range(n_cases):
        Rp = Euler(rng.uniform(-math.pi, math.pi, 3)).to_matrix()
        sp = np.exp(rng.uniform(-2.0, 2.0, 3))
        P = (Rp @ Matrix.Diagonal(sp)).to_4x4()
        Rg = Euler(rng.uniform(-math.pi, math.pi, 3)).to_matrix()
        sg = np.exp(rng.uniform(-1.0, 1.0, 3))
        G = (Rg @ Matrix.Diagonal(sg)).to_4x4()
        bases_arr[i] = np.asarray(P)
        targets_arr[i] = np.asarray(G)
        locals_arr[i] = np.asarray(P.inverted_safe() @ G)
    fitted_batch, _, _, _ = pose_math.fit_sheared_bases_batch(bases_arr, targets_arr, locals_arr)
    for i in range(n_cases):
        P = Matrix(bases_arr[i])
        G = Matrix(targets_arr[i])
        L = Matrix(locals_arr[i])
        f_single = pose_math.fit_sheared_basis(P, G, L)
        np.testing.assert_allclose(np.asarray(f_single), fitted_batch[i], rtol=1e-4, atol=1e-4)
        orient = np.asarray(pose_math._polar_rotation(G.to_3x3()))
        r0 = pose_math._polar_rotation(P.to_3x3()).transposed() @ Matrix(orient)
        ax0 = P.to_3x3() @ r0
        s0 = Vector([a / b for a, b in zip(G.to_3x3().to_scale(), ax0.to_scale())])
        init_polar = np.asarray(pose_math._polar_rotation(ax0 @ Matrix.Diagonal(s0)))
        res_polar = np.asarray(pose_math._polar_rotation((P @ f_single).to_3x3()))
        init_score = float(np.sum(init_polar * orient))
        res_score = float(np.sum(res_polar * orient))
        assert res_score >= init_score - 1e-5, f'diverged past init on case {i}: {res_score} < {init_score}'

    # 20. Live NLA allows muted old FK curves on read-only source strips.
    scene, obj = reset()
    anim = obj.animation_data
    src = anim.action
    curves.find_fcurve(src, 'pose.bones["HandL"].location', index=0).mute = True
    anim.nla_tracks.new().strips.new('MutedOldFK', 1, src)
    anim.action = None
    before = sample_matrices(scene, obj, path, times)
    assert bpy.ops.sub.apply_ik_animation() == {'FINISHED'}
    drift = worst_pos_drift(before, sample_matrices(scene, obj, path, times), path)
    assert drift[0] < 1e-4, f'live NLA muted old FK drift: {drift}'

print('IK BAKE AUDIT REGRESSIONS PASSED')
