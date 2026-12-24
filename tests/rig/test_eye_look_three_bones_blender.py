"""3-bone Eye Look rig: BL_EyeLook (center parent) + BL_EyeLookL / BL_EyeLookR (child offsets).

Run with:
blender --background --factory-startup --python-exit-code 1 --python tests/rig/test_eye_look_three_bones_blender.py
"""
from pathlib import Path
from types import SimpleNamespace
import importlib
import math
import tempfile

import bpy
from mathutils import Vector

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text(encoding='utf-8').split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))

eye = importlib.import_module(MODULE + '.source.rig.facial.eye_rig')
rig = importlib.import_module(MODULE + '.source.rig.create_animation_rig')
export = importlib.import_module(MODULE + '.source.anim.export_anim')
compat = importlib.import_module(MODULE + '.source.anim.fcurve_compat')
bcompat = importlib.import_module(MODULE + '.source.core.blender_compat')
solid_preview = importlib.import_module(MODULE + '.source.model.material.solid_preview')


def _make_eye_material(name):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    for axis, default in (('X', 1.0), ('Y', 1.0), ('Z', 0.0), ('W', 0.0)):
        node = nodes.new('ShaderNodeValue')
        node.name = f'{eye.CV31}_{axis}'
        node.outputs[0].default_value = default
    return mat


def _build_head_with_eyes(name='EyeRigTest'):
    data = bpy.data.armatures.new(name)
    arma = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(arma)
    for other in bpy.context.selected_objects:
        other.select_set(False)
    bpy.context.view_layer.objects.active = arma
    arma.select_set(True)

    bpy.ops.object.mode_set(mode='EDIT')
    trans = data.edit_bones.new('Trans')
    trans.head, trans.tail = (0.0, 0.0, 0.0), (0.0, 0.0, 0.5)
    hip = data.edit_bones.new('Hip')
    hip.head, hip.tail, hip.parent = (0.0, 0.0, 1.0), (0.0, 0.0, 1.5), trans
    head = data.edit_bones.new('Head')
    head.head, head.tail, head.parent = (0.0, 0.0, 2.0), (0.0, 0.0, 3.0), hip
    bpy.ops.object.mode_set(mode='OBJECT')

    mats = {}
    for side, x in (('EyeL', 0.35), ('EyeR', -0.35)):
        me = bpy.data.meshes.new(f'{name}_{side}')
        me.from_pydata(
            [(x - 0.1, -0.5, 2.4), (x + 0.1, -0.5, 2.4), (x + 0.1, -0.5, 2.6), (x - 0.1, -0.5, 2.6)],
            [],
            [(0, 1, 2, 3)],
        )
        me.uv_layers.new(name='uvSet')
        mat = _make_eye_material(side)
        me.materials.append(mat)
        mats[side] = mat
        obj = bpy.data.objects.new(f'{name}_{side}', me)
        bpy.context.scene.collection.objects.link(obj)
        obj.parent = arma

    bpy.context.view_layer.objects.active = arma
    arma.select_set(True)
    assert bpy.ops.sub.setup_eye_cv31('EXEC_DEFAULT') == {'FINISHED'}
    return arma, mats


scene = bpy.context.scene
ssp = scene.sub_scene_properties
ssp.eye_look_mode = 'OFFSET'
ssp.eye_look_sensitivity = 0.2
ssp.eye_look_sensitivity_y = 0.2
ssp.eye_look_clamp = 0.5
ssp.eye_look_invert_x = False
ssp.eye_look_invert_y = False
ssp.eye_look_pupil_from_scale = True
ssp.eye_look_scale_about_pupil = False

ssp.eye_look_step = 'SETUP'
assert eye.eye_look_status(None) == {'ready': False, 'bones': False, 'aimed': False, 'baked': False}
arma, mats = _build_head_with_eyes()
# The Eye Look panel's step rail follows the workflow.
status = eye.eye_look_status(arma)
assert status['ready'] and not status['bones'], status
assert ssp.eye_look_step == 'BONES'

# 1. Creation creates all 3 bones with proper hierarchy, lateral placement, and non-deform flags.
assert bpy.ops.sub.add_eye_look_control('EXEC_DEFAULT', distance=2.0) == {'FINISHED'}
assert eye.eye_look_status(arma)['bones'] and ssp.eye_look_step == 'AIM'
for bname in eye.EYE_CTRL_BONES:
    assert bname in arma.data.bones, f'Missing {bname}'
    assert not arma.data.bones[bname].use_deform
assert arma.data.bones[eye.EYE_CTRL_BONE].parent.name == 'Head'
assert arma.data.bones[eye.EYE_CTRL_L].parent.name == eye.EYE_CTRL_BONE
assert arma.data.bones[eye.EYE_CTRL_R].parent.name == eye.EYE_CTRL_BONE
assert arma.data.bones[eye.EYE_CTRL_L].head_local.x > arma.data.bones[eye.EYE_CTRL_BONE].head_local.x
assert arma.data.bones[eye.EYE_CTRL_R].head_local.x < arma.data.bones[eye.EYE_CTRL_BONE].head_local.x

ctrl_c = arma.pose.bones[eye.EYE_CTRL_BONE]
ctrl_l = arma.pose.bones[eye.EYE_CTRL_L]
ctrl_r = arma.pose.bones[eye.EYE_CTRL_R]

# 2. OFFSET mode: rest -> 0; center moves both; children offset individually (X, Z, and pupil scale).
res = eye.compute_eyes_cv31(arma, ssp)
assert res['EyeL'] == (0.0, 0.0, 1.0) and res['EyeR'] == (0.0, 0.0, 1.0), res

# Move only center bone in armature +X and +Z.
inv_c = ctrl_c.bone.matrix_local.to_3x3().inverted()
ctrl_c.location = inv_c @ Vector((0.5, 0.0, 0.25))
bpy.context.view_layer.update()
res = eye.compute_eyes_cv31(arma, ssp)
assert abs(res['EyeL'][0] - 0.1) < 1e-6 and abs(res['EyeR'][0] - (-0.1)) < 1e-6, res
assert abs(res['EyeL'][1] - 0.05) < 1e-6 and abs(res['EyeR'][1] - 0.05) < 1e-6, res

# Offset only BL_EyeLookL -> only EyeL changes; EyeR stays driven purely by BL_EyeLook.
ctrl_l.location = inv_c @ Vector((0.25, 0.0, -0.5))
bpy.context.view_layer.update()
res = eye.compute_eyes_cv31(arma, ssp)
assert abs(res['EyeL'][0] - 0.15) < 1e-6 and abs(res['EyeL'][1] - (-0.05)) < 1e-6, res
assert abs(res['EyeR'][0] - (-0.1)) < 1e-6 and abs(res['EyeR'][1] - 0.05) < 1e-6, res

# Offset BL_EyeLookR independently -> only EyeR changes.
ctrl_r.location = inv_c @ Vector((-0.5, 0.0, 0.5))
bpy.context.view_layer.update()
res = eye.compute_eyes_cv31(arma, ssp)
assert abs(res['EyeL'][0] - 0.15) < 1e-6 and abs(res['EyeL'][1] - (-0.05)) < 1e-6, res
assert abs(res['EyeR'][0] - 0.0) < 1e-6 and abs(res['EyeR'][1] - 0.15) < 1e-6, res

# Independent pupil scale: center scale affects both, child scale affects only its eye.
ctrl_c.scale = (0.5, 0.5, 0.5)
ctrl_l.scale = (0.5, 0.5, 0.5)
ctrl_r.scale = (1.0, 1.0, 1.0)
bpy.context.view_layer.update()
res = eye.compute_eyes_cv31(arma, ssp)
assert abs(res['EyeL'][2] - 4.0) < 1e-6 and abs(res['EyeR'][2] - 2.0) < 1e-6, res

# Solid preview helper also reads per-eye values independently.
ssp.eye_look_live_preview = True
t_l = solid_preview._eye_transform(mats['EyeL'], arma, scene)
t_r = solid_preview._eye_transform(mats['EyeR'], arma, scene)
assert abs(t_l[0] - 4.0) < 1e-6 and abs(t_l[2] - 0.15) < 1e-6 and abs(t_l[3] - (-0.05)) < 1e-6, t_l
assert abs(t_r[0] - 2.0) < 1e-6 and abs(t_r[2] - 0.0) < 1e-6 and abs(t_r[3] - 0.15) < 1e-6, t_r

# 3. LOOK_AT mode: rest is zero even when Head is rotated or BL_EyeLook is scaled; child offsets only its eye.
ssp.eye_look_mode = 'LOOK_AT'
ssp.eye_look_gain = 0.4
ssp.eye_look_gain_y = 0.4
for pb in (ctrl_c, ctrl_l, ctrl_r):
    pb.location = (0.0, 0.0, 0.0)
    pb.scale = (1.0, 1.0, 1.0)
head_pb = arma.pose.bones['Head']
head_pb.rotation_mode = 'XYZ'
head_pb.rotation_euler = (0.0, 0.0, math.radians(30.0))
bpy.context.view_layer.update()
# At rest (even with head turned), both eyes agree with center (zero lateral cross-eye offset).
res_rest = eye.compute_eyes_cv31(arma, ssp)
assert abs(res_rest['EyeL'][0]) < 1e-5 and abs(res_rest['EyeR'][0]) < 1e-5, res_rest
assert abs(res_rest['EyeL'][1] - res_rest['EyeR'][1]) < 1e-5, res_rest

# Scaling BL_EyeLook in LOOK_AT mode must NOT shift eyes sideways (no cross-eye).
ctrl_c.scale = (0.4, 0.4, 0.4)
bpy.context.view_layer.update()
res_scaled = eye.compute_eyes_cv31(arma, ssp)
assert abs(res_scaled['EyeL'][0] - res_rest['EyeL'][0]) < 1e-5, (res_scaled, res_rest)
assert abs(res_scaled['EyeR'][0] - res_rest['EyeR'][0]) < 1e-5, (res_scaled, res_rest)
assert abs(res_scaled['EyeL'][2] - 2.5) < 1e-5 and abs(res_scaled['EyeR'][2] - 2.5) < 1e-5, res_scaled

# Moving only BL_EyeLookL in LOOK_AT mode moves only EyeL.
ctrl_c.scale = (1.0, 1.0, 1.0)
ctrl_l.location = (0.6, 0.0, 0.3)
bpy.context.view_layer.update()
res_l = eye.compute_eyes_cv31(arma, ssp)
assert abs(res_l['EyeL'][0] - res_rest['EyeL'][0]) > 0.05, res_l
assert abs(res_l['EyeR'][0] - res_rest['EyeR'][0]) < 1e-5, res_l
assert abs(res_l['EyeR'][1] - res_rest['EyeR'][1]) < 1e-5, res_l

head_pb.rotation_euler = (0.0, 0.0, 0.0)
for pb in (ctrl_c, ctrl_l, ctrl_r):
    pb.location = (0.0, 0.0, 0.0)
    pb.scale = (1.0, 1.0, 1.0)
ssp.eye_look_mode = 'OFFSET'

# 4. Live material drivers update EyeL and EyeR nodes independently.
eye._set_eye_cv31_drivers_for_preview(arma, True)
ctrl_l.location = inv_c @ Vector((0.5, 0.0, 0.5))
ctrl_r.location = (0.0, 0.0, 0.0)
bpy.context.view_layer.update()
deps = bpy.context.evaluated_depsgraph_get()
mat_l_eval = mats['EyeL'].evaluated_get(deps)
mat_r_eval = mats['EyeR'].evaluated_get(deps)
assert abs(mat_l_eval.node_tree.nodes['CustomVector31_Z'].outputs[0].default_value - 0.1) < 1e-5
assert abs(mat_l_eval.node_tree.nodes['CustomVector31_W'].outputs[0].default_value - 0.1) < 1e-5
assert abs(mat_r_eval.node_tree.nodes['CustomVector31_Z'].outputs[0].default_value - 0.0) < 1e-5
assert abs(mat_r_eval.node_tree.nodes['CustomVector31_W'].outputs[0].default_value - 0.0) < 1e-5
eye._set_eye_cv31_drivers_for_preview(arma, False)

# 5. Direct Rig Export without baking writes independent EyeL/EyeR CustomVector31 tracks and skips BL_EyeLook*.
scene.frame_start, scene.frame_end = 1, 3
arma.data.animation_data_create()
arma.data.animation_data.action = bpy.data.actions.new('EyeSapAction')
for f in (1, 3):
    t = (f - 1) / 2.0
    ctrl_c.location = inv_c @ Vector((0.5 * t, 0.0, 0.25 * t))
    ctrl_l.location = inv_c @ Vector((0.25 * t, 0.0, -0.5 * t))
    ctrl_r.location = inv_c @ Vector((-0.25 * t, 0.0, 0.5 * t))
    ctrl_l.scale = (1.0 - 0.5 * t, 1.0 - 0.5 * t, 1.0 - 0.5 * t)
    ctrl_r.scale = (1.0, 1.0, 1.0)
    for pb in (ctrl_c, ctrl_l, ctrl_r):
        pb.keyframe_insert('location', frame=f)
        pb.keyframe_insert('scale', frame=f)

expected_export = {}
for f in range(1, 4):
    scene.frame_set(f)
    bpy.context.view_layer.update()
    expected_export[f] = eye.compute_eyes_cv31(arma, ssp)

with tempfile.TemporaryDirectory() as folder:
    out_path = str(Path(folder) / 'eye3.nuanmb')
    export.export_model_anim_fast(
        bpy.context, SimpleNamespace(report=lambda *a, **kw: None), arma,
        out_path, True, True, False, 1, 3,
    )
    anim = export.ssbh_data_py.anim_data.read_anim(out_path)
    t_names = {n.name for g in anim.groups if g.group_type.name == 'Transform' for n in g.nodes}
    assert not (set(eye.EYE_CTRL_BONES) & t_names), t_names
    mat_nodes = {n.name: n for g in anim.groups if g.group_type.name == 'Material' for n in g.nodes}
    for side_name in eye.EYE_TRACKS:
        track = next(t for t in mat_nodes[side_name].tracks if t.name == eye.CV31)
        for idx, val in enumerate(track.values):
            exp_u, exp_v, exp_s = expected_export[idx + 1][side_name]
            assert abs(val[0] - exp_s) < 1e-4, (side_name, idx, val, exp_s)
            assert abs(val[2] - exp_u) < 1e-4, (side_name, idx, val, exp_u)
            assert abs(val[3] - exp_v) < 1e-4, (side_name, idx, val, exp_v)

# 6. Bake Eye Look writes independent per-eye keys to SAP action and removes all 3 control bones.
assert eye.eye_look_status(arma)['aimed']
assert bpy.ops.sub.bake_eye_look('EXEC_DEFAULT') == {'FINISHED'}
status = eye.eye_look_status(arma)
assert status['baked'] and not status['bones'], status
assert not eye.has_eye_look_controls(arma)
for bname in eye.EYE_CTRL_BONES:
    assert bname not in arma.data.bones

sap_action = arma.data.animation_data.action
assert sap_action is not None
for f in range(1, 4):
    scene.frame_set(f)
    bpy.context.view_layer.update()
    for side_name in eye.EYE_TRACKS:
        prop = arma.data.sub_anim_properties.mat_tracks[side_name].properties[eye.CV31]
        exp_u, exp_v, exp_s = expected_export[f][side_name]
        assert abs(prop.custom_vector[0] - exp_s) < 1e-4, (side_name, f, list(prop.custom_vector), exp_s)
        assert abs(prop.custom_vector[2] - exp_u) < 1e-4, (side_name, f, list(prop.custom_vector), exp_u)
        assert abs(prop.custom_vector[3] - exp_v) < 1e-4, (side_name, f, list(prop.custom_vector), exp_v)

# 7. Match Eye Bone from Material recovers both eyes' asymmetric animation onto BL_EyeLook + BL_EyeLookL/R.
assert bpy.ops.sub.add_eye_look_control('EXEC_DEFAULT', distance=2.0, material_anim='MATCH') == {'FINISHED'}
for f in range(1, 4):
    scene.frame_set(f)
    bpy.context.view_layer.update()
    matched_res = eye.compute_eyes_cv31(arma, ssp)
    for side_name in eye.EYE_TRACKS:
        exp_u, exp_v, exp_s = expected_export[f][side_name]
        got_u, got_v, got_s = matched_res[side_name]
        assert abs(got_u - exp_u) < 5e-3, (side_name, f, got_u, exp_u)
        assert abs(got_v - exp_v) < 5e-3, (side_name, f, got_v, exp_v)
        assert abs(got_s - exp_s) < 5e-2, (side_name, f, got_s, exp_s)

# 8. Auto-keying BL_EyeLook also keyframes BL_EyeLookL and BL_EyeLookR on the current frame.
def _has_key(action, bone_name, prop, frame):
    path = f'pose.bones["{bone_name}"].{prop}'
    fc = compat.find_fcurve(action, path, index=0, id_type='OBJECT')
    return eye._key_value_at_frame(fc, frame) is not None

bpy.ops.object.mode_set(mode='POSE')
action = arma.animation_data.action
scene.tool_settings.use_keyframe_insert_auto = True
scene.frame_set(5)
bpy.context.view_layer.update()
assert not _has_key(action, eye.EYE_CTRL_L, 'location', 5)
assert not _has_key(action, eye.EYE_CTRL_R, 'location', 5)
ctrl_c = arma.pose.bones[eye.EYE_CTRL_BONE]
ctrl_l = arma.pose.bones[eye.EYE_CTRL_L]
ctrl_r = arma.pose.bones[eye.EYE_CTRL_R]
for pb in arma.pose.bones:
    bcompat.set_pose_bone_select(pb, False)
bcompat.set_pose_bone_select(ctrl_c, True)
arma.data.bones.active = ctrl_c.bone
bpy.ops.transform.translate(value=(0.4, 0.0, 0.1))
bpy.context.view_layer.update()
assert _has_key(action, eye.EYE_CTRL_BONE, 'location', 5), 'BL_EyeLook should be auto-keyed on frame 5'
assert _has_key(action, eye.EYE_CTRL_L, 'location', 5), 'BL_EyeLookL should also be keyed on frame 5'
assert _has_key(action, eye.EYE_CTRL_R, 'location', 5), 'BL_EyeLookR should also be keyed on frame 5'

# Scaling BL_EyeLook on frame 7 with Auto Keying ON also keys scale on BL_EyeLookL and BL_EyeLookR.
scene.frame_set(7)
bpy.context.view_layer.update()
assert not _has_key(action, eye.EYE_CTRL_L, 'scale', 7)
bpy.ops.transform.resize(value=(0.75, 0.75, 0.75))
bpy.context.view_layer.update()
assert _has_key(action, eye.EYE_CTRL_BONE, 'scale', 7), 'BL_EyeLook scale should be auto-keyed on frame 7'
assert _has_key(action, eye.EYE_CTRL_L, 'scale', 7), 'BL_EyeLookL scale should also be keyed on frame 7'
assert _has_key(action, eye.EYE_CTRL_R, 'scale', 7), 'BL_EyeLookR scale should also be keyed on frame 7'

# Moving ONLY BL_EyeLookL on frame 9 keys only BL_EyeLookL, NOT BL_EyeLook or BL_EyeLookR.
scene.frame_set(9)
bpy.context.view_layer.update()
bcompat.set_pose_bone_select(ctrl_c, False)
bcompat.set_pose_bone_select(ctrl_l, True)
arma.data.bones.active = ctrl_l.bone
bpy.ops.transform.translate(value=(0.2, 0.0, 0.0))
bpy.context.view_layer.update()
assert _has_key(action, eye.EYE_CTRL_L, 'location', 9)
assert not _has_key(action, eye.EYE_CTRL_BONE, 'location', 9)
assert not _has_key(action, eye.EYE_CTRL_R, 'location', 9)

# Auto Keying OFF: moving BL_EyeLook on frame 11 does not insert keys on L/R.
scene.tool_settings.use_keyframe_insert_auto = False
scene.frame_set(11)
bpy.context.view_layer.update()
bcompat.set_pose_bone_select(ctrl_l, False)
bcompat.set_pose_bone_select(ctrl_c, True)
arma.data.bones.active = ctrl_c.bone
bpy.ops.transform.translate(value=(0.3, 0.0, 0.0))
bpy.context.view_layer.update()
assert not _has_key(action, eye.EYE_CTRL_BONE, 'location', 11)
assert not _has_key(action, eye.EYE_CTRL_L, 'location', 11)
assert not _has_key(action, eye.EYE_CTRL_R, 'location', 11)
scene.frame_set(1)

# 9. Animation Rig widget styling styles all 3 eye bones.
assert rig.apply_eye_look_shape(bpy.context, arma)
for bname in eye.EYE_CTRL_BONES:
    assert arma.pose.bones[bname].custom_shape is not None, bname

# 10. Legacy 1-bone BL_EyeLook rig still works when BL_EyeLookL/R are absent.
bpy.ops.object.mode_set(mode='EDIT')
for bname in (eye.EYE_CTRL_L, eye.EYE_CTRL_R):
    arma.data.edit_bones.remove(arma.data.edit_bones[bname])
bpy.ops.object.mode_set(mode='POSE')
ctrl_c = arma.pose.bones[eye.EYE_CTRL_BONE]
ctrl_c.location = inv_c @ Vector((0.5, 0.0, 0.25))
ctrl_c.scale = (1.0, 1.0, 1.0)
bpy.context.view_layer.update()
legacy = eye.compute_eyes_cv31(arma, ssp)
assert abs(legacy['EyeL'][0] - 0.1) < 1e-6 and abs(legacy['EyeR'][0] - (-0.1)) < 1e-6, legacy
assert abs(legacy['EyeL'][1] - 0.05) < 1e-6 and abs(legacy['EyeR'][1] - 0.05) < 1e-6, legacy

# 11. Restored Eye Material CustomVector31 Modal Operator: registration, properties, modal math, and keyframing.
cv31_modal = importlib.import_module(MODULE + '.source.rig.facial.eye_material_custom_vector_31_modal')
assert hasattr(bpy.ops.sub, 'eye_material_custom_vector_31_modal')
assert ssp.cv31_modal_last_mode == 'LEFT'
assert ssp.cv31_modal_use_auto_keyframe is True
assert ssp.cv31_modal_reset_on_mode_switch is False

sap = arma.data.sub_anim_properties
cv_l = sap.mat_tracks['EyeL'].properties[eye.CV31]
cv_r = sap.mat_tracks['EyeR'].properties[eye.CV31]
cv_l.custom_vector = (1.0, 1.0, 0.0, 0.0)
cv_r.custom_vector = (1.0, 1.0, 0.0, 0.0)
scene.frame_set(12)
bpy.context.view_layer.update()

fake_op = SimpleNamespace(
    cv31_l=cv_l,
    cv31_r=cv_r,
    _initial_cv31_l=list(cv_l.custom_vector),
    _initial_cv31_r=list(cv_r.custom_vector),
    temp_cv31_l=list(cv_l.custom_vector),
    temp_cv31_r=list(cv_r.custom_vector),
    temp_mouse=Vector((100.0, 100.0, 0.0)),
    target_eye='BOTH',
)
fake_ctx = SimpleNamespace(scene=scene, object=arma, area=None)
assert cv31_modal.SUB_OP_eye_material_custom_vector_31_modal.modal(
    fake_op, fake_ctx, SimpleNamespace(type='MOUSEMOVE', value='NOTHING', mouse_x=50, mouse_y=80)
) == {'RUNNING_MODAL'}
# offset_x = (100 - 50) * 0.002 = 0.1; offset_y = (100 - 80) * 0.002 = 0.04
assert abs(cv_l.custom_vector[2] - (-0.1)) < 1e-6 and abs(cv_l.custom_vector[3] - (-0.04)) < 1e-6
assert abs(cv_r.custom_vector[2] - 0.1) < 1e-6 and abs(cv_r.custom_vector[3] - (-0.04)) < 1e-6
assert cv31_modal.SUB_OP_eye_material_custom_vector_31_modal.modal(
    fake_op, fake_ctx, SimpleNamespace(type='LEFTMOUSE', value='PRESS', mouse_x=50, mouse_y=80)
) == {'FINISHED'}
assert ssp.cv31_modal_last_mode == 'BOTH'
sap_curves = list(compat.get_all_action_fcurves(arma.data.animation_data.action, id_type='ARMATURE'))
assert any(
    abs(kp.co[0] - 12.0) < 1e-3 and abs(kp.co[1] - (-0.1)) < 1e-5
    for fc in sap_curves if fc.array_index == 2 for kp in fc.keyframe_points
), 'EyeL CV31 Z keyframe missing on frame 12'
assert any(
    abs(kp.co[0] - 12.0) < 1e-3 and abs(kp.co[1] - 0.1) < 1e-5
    for fc in sap_curves if fc.array_index == 2 for kp in fc.keyframe_points
), 'EyeR CV31 Z keyframe missing on frame 12'

# ESC cancels and restores initial CV31 values.
fake_op._initial_cv31_l = [1.0, 1.0, 0.0, 0.0]
fake_op._initial_cv31_r = [1.0, 1.0, 0.0, 0.0]
assert cv31_modal.SUB_OP_eye_material_custom_vector_31_modal.modal(
    fake_op, fake_ctx, SimpleNamespace(type='ESC', value='PRESS', mouse_x=50, mouse_y=80)
) == {'CANCELLED'}
assert abs(cv_l.custom_vector[2]) < 1e-6 and abs(cv_r.custom_vector[2]) < 1e-6

print('THREE-BONE EYE LOOK RIG PASSED')
