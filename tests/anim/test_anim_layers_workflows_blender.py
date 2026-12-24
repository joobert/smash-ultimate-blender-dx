"""Import, animation switcher and batch export with real Animation Layers on.

Needs SUB_ANIM_LAYERS_PATH (the Animation_Layers folder); SKIPs otherwise.
"""
from pathlib import Path
import importlib
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'helpers'))
import anim_layers_fixture as F

if F.anim_layers_path() is None:
    print('SKIP: set SUB_ANIM_LAYERS_PATH to an Animation Layers folder to run this test')
    raise SystemExit(0)
fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
F.register_anim_layers()
compat = importlib.import_module(MODULE + '.source.anim.layers.anim_layers_compat')
data_layers = importlib.import_module(MODULE + '.source.anim.layers.data_layers')
export = importlib.import_module(MODULE + '.source.anim.export_anim')
importer = importlib.import_module(MODULE + '.source.anim.import_anim')
scroll = importlib.import_module(MODULE + '.source.anim.tools.animation_scroll')
doctor = importlib.import_module(MODULE + '.source.doctor')
doctor.preflight = lambda *args, **kwargs: True
scene = bpy.context.scene
ssp = scene.sub_scene_properties
folder = tempfile.TemporaryDirectory()
root = Path(folder.name)


def root_x(path):
    return [v.translation[0] for v in F.node_values(F.read_anim(path), 'Transform', 'Root')]


# A source motion to import: Root x = 5 + f/10, CustomVector.x = 0.7.
source, _, _ = F.build_armature('SourceRig', 'b00walk')
F.key_bones(source, lambda f: 5 + f / 10, None, None)
F.key_sap(source, None, lambda f: 0.7)
walk_path = root / 'b00walk.nuanmb'
export.export_model_anim_fast(bpy.context, F.reporter(), source, str(walk_path), True, True, True, 1, 10)

arma, base, sap = F.build_armature()
F.enable_layers(arma, 1)
layer1_action = compat.layer_strip(arma, 1).action
data_layers.sync(arma, force=True)
bpy.ops.object.mode_set(mode='OBJECT')
for other in bpy.context.view_layer.objects:
    other.select_set(other == arma)
bpy.context.view_layer.objects.active = arma

# 5.1 import into the base layer.
ssp.anim_import_layer_target = 'BASE'
assert importer.import_animation_file(bpy.context, F.reporter(), arma, str(walk_path), True, True, True, 1)
assert arma.als.turn_on and arma.animation_data.use_nla
imported = compat.layer_strip(arma, 0).action
assert imported is not None and imported != base and 'b00walk' in imported.name, imported
assert compat.layer_strip(arma, 1).action == layer1_action
assert len(arma.Anim_Layers) == 2
data_base = data_layers.tagged_tracks(arma.data)[0].strips[0].action
assert data_base is not None and 'b00walk' in data_base.name and 'SAP' in data_base.name, data_base
out = root / 'after_base_import.nuanmb'
export.export_model_anim_fast(bpy.context, F.reporter(), arma, str(out), True, True, True, 1, 10)
assert all(abs(x - (5 + f / 10)) < 1e-4 for x, f in zip(root_x(out), F.FRAMES)), root_x(out)
vectors = F.node_values(F.read_anim(out), 'Material', 'EyeL', 'CustomVector31')
assert all(abs(v[0] - 0.7) < 1e-4 for v in vectors), [v[0] for v in vectors]

# 5.1 import as a new layer: placed on top, Replace, named after the motion.
ssp.anim_import_layer_target = 'NEW'
assert importer.import_animation_file(bpy.context, F.reporter(), arma, str(walk_path), True, True, True, 1)
assert len(arma.Anim_Layers) == 3
top = compat.layer_strip(arma, 2)
assert top.blend_type == 'REPLACE' and 'b00walk' in top.action.name, (top.blend_type, top.action.name)
assert 'b00walk' in arma.Anim_Layers[2].name, arma.Anim_Layers[2].name
assert compat.layer_strip(arma, 0).action == imported
ssp.anim_import_layer_target = 'BASE'
arma.Anim_Layers[2].mute = True

# 5.2 the switcher swaps the base layer and keeps AL on.
upper_actions = {compat.layer_strip(arma, i).action for i in (1, 2)}
choices = scroll.get_armature_actions(arma)
assert not upper_actions & set(choices), 'upper-layer actions are not motions'
assert base in choices
scroll.apply_armature_action(bpy.context, arma, base, autoplay=False)
assert arma.als.turn_on and arma.animation_data.use_nla
assert compat.layer_strip(arma, 0).action == base
assert compat.layer_strip(arma, 1).action == layer1_action
assert data_layers.tagged_tracks(arma.data)[0].strips[0].action == sap
assert scroll.current_armature_action(arma) == base

# 5.3 batch export: each action alone by default, layers restored afterwards.
offset = bpy.data.actions.new('offset')
compat.set_layer_action(arma, 1, offset)
anim = arma.animation_data
tweak = anim.use_tweak_mode
anim.use_tweak_mode = False
anim.action = offset
F.key_bones(arma, lambda f: 1.0, None, None)
anim.action = None
anim.use_tweak_mode = tweak
compat.layer_strip(arma, 1).blend_type = 'ADD'
ssp.action_export_list.clear()
for action in (base, imported):
    item = ssp.action_export_list.add()
    item.name, item.action, item.export = action.name, action, True


def state():
    return ([(t.name, t.mute, t.strips[0].action, t.strips[0].blend_type) for t in anim.nla_tracks],
            anim.use_tweak_mode, arma.als.turn_on, [l.mute for l in arma.Anim_Layers],
            [(t.name, t.mute, t.strips[0].action) for t in arma.data.animation_data.nla_tracks])


data_layers.sync(arma, force=True)
before = state()
for apply_layers, expected_offset in ((False, 0.0), (True, 1.0)):
    ssp.anim_batch_apply_layers = apply_layers
    out_dir = root / f'batch_{apply_layers}'
    out_dir.mkdir()
    result = bpy.ops.sub.batch_export_anim(directory=str(out_dir), first_blender_frame=1,
                                           use_auto_range=False)
    assert result == {'FINISHED'}, result
    files = {p.stem: p for p in out_dir.glob('*.nuanmb')}
    assert len(files) == 2, files
    base_x = root_x(files[next(k for k in files if 'a00wait1' in k)])
    walk_x = root_x(files[next(k for k in files if 'b00walk' in k)])
    assert all(abs(x - (f / 10 + expected_offset)) < 1e-4 for x, f in zip(base_x, F.FRAMES)), (apply_layers, base_x)
    assert all(abs(x - (5 + f / 10 + expected_offset)) < 1e-4 for x, f in zip(walk_x, F.FRAMES)), (apply_layers, walk_x)
    assert state() == before, (state(), before)
ssp.anim_batch_apply_layers = False

# 5.1 / 5.4 camera with layers: import into the base layer, UI draws for cameras.
source_cam = F.build_camera('SourceCam')
cam_path = root / 'c00camera.nuanmb'
export.export_camera_anim(bpy.context, F.reporter(), source_cam, str(cam_path), 1, 10)
cam = F.build_camera('LayerCam')
F.enable_layers(cam, 1)
for other in bpy.context.view_layer.objects:
    other.select_set(other == cam)
bpy.context.view_layer.objects.active = cam
assert importer.import_animation_file(bpy.context, F.reporter(), cam, str(cam_path), True, True, True, 1)
assert cam.als.turn_on and 'c00camera' in compat.layer_strip(cam, 0).action.name
lens = data_layers.tagged_tracks(cam.data)
assert lens and lens[0].strips[0].action is not None, [t.name for t in lens]

# 5.4 Animation Layers UI lives only in Animation Tools (not Importer/Exporter);
# Importer only exposes the Import Into layer target when AL is active.
for obj in (cam, arma):
    for other in bpy.context.view_layer.objects:
        other.select_set(other == obj)
    bpy.context.view_layer.objects.active = obj
    for panel in ('IMPORT', 'EXPORT'):
        ssp.anim_io_mode = panel
        log = F.draw_panel('SUB_PT_import_anim')
        assert not any(c[0] == 'popover' for c in log), (obj.name, panel, log)
        assert not any(c[0] == 'template_list' and 'LAYERS_UL_list' in c[1] for c in log), (obj.name, panel)
        assert not any(c[0] == 'label' and c[2].get('text') == 'Animation Layers' for c in log), (obj.name, panel)
    ssp.anim_io_mode = 'IMPORT'
    import_log = F.draw_panel('SUB_PT_import_anim')
    assert any(c[0] == 'prop' and 'anim_import_layer_target' in c[1] for c in import_log)

# Animation Tools draws the full inline Animation Layers UI (list, ops, tools, settings, data layers).
ssp.anim_layers_panel_expanded = True
ssp.anim_layers_popup_settings = True
for obj in (arma, cam):
    bpy.context.view_layer.objects.active = obj
    log = F.draw_panel('SUB_PT_animation_tools')
    assert not any(c[0] == 'popover' and 'anim_layers' in str(c[2].get('panel', '')) for c in log)
    assert any(c[0] == 'label' and 'Data layers' in str(c[2].get('text', '')) for c in log), 'data-layer status inline'
    assert any(c[0] == 'template_list' and 'LAYERS_UL_list' in c[1] for c in log), 'AL layer list inline'
    ops = {c[1][0] for c in log if c[0] == 'operator' and c[1]}
    assert {'anim.add_anim_layer', 'anim.layers_merge_down', 'anim.bones_in_layer'} <= ops, ops
    assert not any(c[0] == 'label' and 'could not draw' in str(c[2].get('text', '')) for c in log), \
        [c for c in log if c[0] == 'label']
ssp.anim_layers_popup_settings = False
# Native material/visibility overlays retain the optional Animation Layers stack.
data_overlay = importlib.import_module(MODULE + '.source.anim.data_overlay')
effect_path = root / 'effects.nuanmb'
F.key_sap(source, lambda frame: True, lambda frame: .42)
export.export_model_anim_fast(bpy.context, F.reporter(), source, str(effect_path),
                             False, True, True, 1, 10)
bpy.context.view_layer.objects.active = arma
for other in bpy.context.view_layer.objects:
    other.select_set(other == arma)
layers_before = len(arma.Anim_Layers)
base_before = compat.layer_strip(arma, 0).action
frame_before = scene.frame_current, scene.frame_subframe, scene.frame_start, scene.frame_end

def sample_effect(frame):
    scene.frame_set(frame)
    evaluated = arma.evaluated_get(bpy.context.evaluated_depsgraph_get())
    prop = evaluated.data.sub_anim_properties.mat_tracks['EyeL'].properties['CustomVector31']
    return evaluated.pose.bones['Root'].location.x, prop.custom_vector[0]


before_effect = {frame: sample_effect(frame) for frame in (2, 3, 13)}
scene.frame_set(frame_before[0], subframe=frame_before[1])
assert bpy.ops.sub.import_animation_data_layer(filepath=str(effect_path), start_frame=3) == {'FINISHED'}
assert len(arma.Anim_Layers) == layers_before
assert compat.layer_strip(arma, 0).action == base_before
curves = importlib.import_module(MODULE + '.source.anim.fcurve_compat')
sap_overlay = data_overlay.overlay_tracks(arma.data.animation_data)[-1].strips[0]
assert sap_overlay.blend_type == 'REPLACE' and sap_overlay.frame_start == 3
assert curves.get_all_action_fcurves(sap_overlay.action, 'ARMATURE')
assert (scene.frame_current, scene.frame_subframe, scene.frame_start, scene.frame_end) == frame_before
for frame, (pose_x, material_x) in before_effect.items():
    sampled_pose, sampled_material = sample_effect(frame)
    assert abs(sampled_pose - pose_x) < 1e-5
    expected_material = .42 if frame == 3 else material_x
    assert abs(sampled_material - expected_material) < 1e-5, (frame, sampled_material, expected_material)
try:
    bpy.ops.sub.import_animation_data_layer(filepath=str(cam_path))
except RuntimeError as error:
    assert 'no material or visibility tracks' in str(error)
else:
    raise AssertionError('Accepted a clip without material or visibility tracks')
assert len(arma.Anim_Layers) == layers_before

# Adding a companion layer must keep the independent overlay above the companions.
F.enable_layers(arma, 1)
data_layers.sync(arma, force=True)
assert arma.data.animation_data.nla_tracks[-1] == data_overlay.overlay_tracks(arma.data.animation_data)[0]
assert abs(sample_effect(3)[1] - .42) < 1e-5
arma.als.turn_on = False
data_layers.sync(arma, force=True)
assert arma.data.animation_data.use_nla
assert abs(sample_effect(3)[1] - .42) < 1e-5
print('anim layers workflows: OK')
