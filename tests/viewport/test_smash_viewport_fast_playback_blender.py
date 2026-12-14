"""Phase 3 Fast Playback pauses duplicate CPU skinning & EEVEE drivers safely."""
from pathlib import Path
from unittest.mock import patch

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('floor = importlib.import_module')[0], str(fixture), 'exec'))
vp = importlib.import_module(MODULE + '.source.viewport.smash_viewport')

scene = bpy.context.scene
for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)

arm = bpy.data.objects.new('FighterRig', bpy.data.armatures.new('FighterRig'))
scene.collection.objects.link(arm)

def make_mesh(name, smash=True):
    mesh_data = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh_data)
    scene.collection.objects.link(obj)
    obj.parent = arm
    if smash:
        obj['numshb order'] = 0
    mod = obj.modifiers.new('Armature', 'ARMATURE')
    mod.object = arm
    return obj, mod

body, body_mod = make_mesh('BodyShape', smash=True)
selected_mesh, selected_mod = make_mesh('HeadShape', smash=True)
extra_mod_mesh, extra_arm_mod = make_mesh('CapeShape', smash=True)
extra_mod_mesh.modifiers.new('Subsurf', 'SUBSURF')
constrained_mesh, constrained_mod = make_mesh('TargetShape', smash=True)
follower = bpy.data.objects.new('Follower', None)
scene.collection.objects.link(follower)
sw = follower.constraints.new('SHRINKWRAP')
sw.target = constrained_mesh
non_smash, non_smash_mod = make_mesh('BlenderProp', smash=False)

# Smash-only material with node-tree driver vs shared material with node-tree driver
def make_driven_mat(name):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get('Principled BSDF')
    fcurve = bsdf.inputs['Metallic'].driver_add('default_value')
    fcurve.driver.expression = '0.5'
    return mat, fcurve

smash_mat, smash_driver = make_driven_mat('SmashOnlyMat')
shared_mat, shared_driver = make_driven_mat('SharedMat')
body.data.materials.append(smash_mat)
selected_mesh.data.materials.append(shared_mat)
non_smash.data.materials.append(shared_mat)

selected_mesh.select_set(True)
body.select_set(False)
extra_mod_mesh.select_set(False)
constrained_mesh.select_set(False)
non_smash.select_set(False)
bpy.context.view_layer.objects.active = arm
bpy.context.view_layer.update()

scene.sub_scene_properties.smash_vp_fast_playback = True

def fake_gpu_covers(obj, obj_arm):
    return obj in {body, selected_mesh, extra_mod_mesh, constrained_mesh}

with patch.object(vp, '_viewport_enabled', return_value=True), \
     patch.object(vp, '_gpu_covers_scene', return_value=True), \
     patch.object(vp, '_gpu_covers_mesh', side_effect=fake_gpu_covers), \
     patch.object(vp, '_animation_playing', return_value=True), \
     patch.object(vp, '_all_views_pure_smash_rendered', return_value=True):
    assert vp._fast_playback_engage(bpy.context) is True
    assert vp._fast_play_active is True
    # Unselected plain Smash mesh pauses CPU deform; Smash-only EEVEE driver mutes
    assert body_mod.show_viewport is False
    assert smash_driver.mute is True
    # Selected mesh, mesh with other modifiers, constraint-targeted mesh, and non-Smash mesh stay active
    assert selected_mod.show_viewport is True
    assert extra_arm_mod.show_viewport is True
    assert constrained_mod.show_viewport is True
    assert non_smash_mod.show_viewport is True
    assert shared_driver.mute is False

    # Selecting body mid-playback immediately re-enables its deform
    body.select_set(True)
    assert vp._fast_playback_engage(bpy.context) is True
    assert body_mod.show_viewport is True
    body.select_set(False)

    # Restore on playback stop
    vp._on_playback_post()
    assert vp._fast_play_active is False
    assert body_mod.show_viewport is True
    assert smash_driver.mute is False

    # Engage again, then ensure _save_pre restores before saving
    assert vp._fast_playback_engage(bpy.context) is True
    assert body_mod.show_viewport is False
    assert smash_driver.mute is True
    vp._save_pre(None)
    assert vp._fast_play_active is False
    assert body_mod.show_viewport is True
    assert smash_driver.mute is False

    # Re-engage, then ensure switching a viewport out of pure Rendered restores immediately
    assert vp._fast_playback_engage(bpy.context) is True
    assert body_mod.show_viewport is False
    with patch.object(vp, '_all_views_pure_smash_rendered', return_value=False):
        assert vp._fast_playback_engage(bpy.context) is False
    assert vp._fast_play_active is False
    assert body_mod.show_viewport is True
    assert smash_driver.mute is False

    # Disabling the Fast Playback checkbox keeps everything untouched
    scene.sub_scene_properties.smash_vp_fast_playback = False
    assert vp._fast_playback_engage(bpy.context) is False
    assert body_mod.show_viewport is True
    assert smash_driver.mute is False

    # When all visible meshes are GPU-covered and none are selected, Fast Playback
    # also hides duplicate Blender mesh overlays while keeping _mesh_hidden False.
    selected_mesh.select_set(False)
    non_smash.hide_viewport = True
    bpy.context.view_layer.update()
    view_space = next(
        area.spaces.active
        for win in bpy.context.window_manager.windows
        for area in win.screen.areas
        if area.type == 'VIEW_3D'
    )
    assert view_space.show_object_viewport_mesh is True
    scene.sub_scene_properties.smash_vp_fast_playback = True
    assert vp._fast_playback_engage(bpy.context) is True
    assert view_space.show_object_viewport_mesh is False
    # Even when the hovered area is VIEW_3D (where Object.visible_get() implicitly checks
    # show_object_viewport_mesh), Smash Viewport must still treat GPU-covered meshes as visible.
    win = bpy.context.window_manager.windows[0]
    view_area = next(area for area in win.screen.areas if area.type == 'VIEW_3D')
    with bpy.context.temp_override(window=win, area=view_area):
        assert vp._mesh_hidden(body, bpy.context.view_layer, view_space) is False
        assert vp._object_visible(body, bpy.context.view_layer, view_space) is True
    # Selecting a mesh mid-playback immediately restores mesh overlay visibility
    body.select_set(True)
    assert vp._fast_playback_engage(bpy.context) is True
    assert view_space.show_object_viewport_mesh is True
    body.select_set(False)
    vp._on_playback_post()
    assert vp._fast_play_active is False
    assert view_space.show_object_viewport_mesh is True
    # Re-engage and ensure _save_pre restores show_object_viewport_mesh
    assert vp._fast_playback_engage(bpy.context) is True
    assert view_space.show_object_viewport_mesh is False
    vp._save_pre(None)
    assert view_space.show_object_viewport_mesh is True
    # Blender's floor needs the posed mesh depth even with no selected meshes.
    view_space.shading.type = 'RENDERED'
    overlay = view_space.overlay
    overlay.show_overlays = True
    overlay.show_floor = True
    assert vp._fast_playback_engage(bpy.context)
    assert body_mod.show_viewport and view_space.show_object_viewport_mesh
    assert smash_driver.mute and overlay.show_floor
    overlay.show_overlays = False
    assert vp._fast_playback_engage(bpy.context)
    assert not body_mod.show_viewport and not view_space.show_object_viewport_mesh
    overlay.show_overlays = True
    assert vp._fast_playback_engage(bpy.context)
    assert body_mod.show_viewport and view_space.show_object_viewport_mesh
    assert smash_driver.mute and overlay.show_floor
    vp._on_playback_post()
    assert not smash_driver.mute and body_mod.show_viewport
    assert view_space.show_object_viewport_mesh and overlay.show_floor
    non_smash.hide_viewport = False

for obj in (follower, body, selected_mesh, extra_mod_mesh, constrained_mesh, non_smash, arm):
    bpy.data.objects.remove(obj, do_unlink=True)
print('SMASH_VIEWPORT_FAST_PLAYBACK_OK')
