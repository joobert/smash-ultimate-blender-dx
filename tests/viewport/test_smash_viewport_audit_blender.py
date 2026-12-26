"""Smash Viewport keeps the user's own settings, and shows lighting and grid changes at once."""
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('floor = importlib.import_module')[0], str(fixture), 'exec'))
vp = importlib.import_module(MODULE + '.source.viewport.smash_viewport')
grid = importlib.import_module(MODULE + '.source.viewport.smash_vp_grid')
extra = importlib.import_module(MODULE + '.source.viewport.smash_vp_extra')
scene = bpy.context.scene
ssp = scene.sub_scene_properties
for obj in list(bpy.data.objects):
    bpy.data.objects.remove(obj, do_unlink=True)

arm = bpy.data.objects.new('FighterRig', bpy.data.armatures.new('FighterRig'))
scene.collection.objects.link(arm)
meshes = []
for name in ('HiddenShape', 'LockedShape', 'WireShape'):
    mesh = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    scene.collection.objects.link(mesh)
    mesh.parent = arm
    mesh['numshb order'] = 0
    mesh.modifiers.new('Armature', 'ARMATURE').object = arm
    meshes.append(mesh)
hidden, locked, wire = meshes

# Meshes the user hid or locked stay that way through a save and after turning it off.
with patch.object(vp, '_viewport_enabled', return_value=True):
    hidden.hide_set(True)
    locked.hide_select = True
    wire.display_type = 'WIRE'
    vp._sync_armature_mod_viewport()
    assert not hidden.modifiers[0].show_viewport
    vp._save_pre(None)
    assert hidden.modifiers[0].show_viewport
    assert hidden.hide_get() and locked.hide_select and not locked.hide_get()
    vp._save_post(None)
vp._disable_smash_viewport(scene, restore_engine=False)
assert hidden.hide_get() and locked.hide_select and wire.display_type == 'TEXTURED'

# The engine to go back to survives losing the pointer-keyed copy (undo, reopening the file).
scene.render.engine = 'CYCLES'
assert vp._apply_engine(scene)
vp._saved_engines.clear()
vp._restore_engine(scene)
assert scene.render.engine == 'CYCLES' and vp._PREV_ENGINE_KEY not in scene

# Armatures stop drawing in front again, also after an undo dropped the pointer-keyed state.
own = bpy.data.objects.new('OwnRig', bpy.data.armatures.new('OwnRig'))
scene.collection.objects.link(own)
own.show_in_front = True
with patch.object(vp, '_is_primary_smash_armature', return_value=True):
    vp._set_smash_bones_in_front(True)
    assert arm.show_in_front and own.show_in_front
    vp._drop_viewport_object_maps()
    vp._set_smash_bones_in_front(True)
vp._set_smash_bones_in_front(False)
assert not arm.show_in_front and own.show_in_front
bpy.data.objects.remove(own, do_unlink=True)

# Smash Viewport shows the game's colors, then gives back the user's view transform and look.
view = scene.view_settings
colors = lambda: (view.view_transform, view.look)
agx = ('AgX', 'AgX - Punchy')


def turn_on():
    scene.render.engine = vp.ENGINE_ID
    vp._apply_view_transform(scene)


def set_colors(transform, look):
    view.view_transform = transform
    view.look = look


set_colors(*agx)
vp._apply_view_transform(scene)
assert colors() == agx  # only while Smash Viewport is the engine
turn_on()
assert colors() == ('Standard', 'None')
vp._apply_view_transform(scene)  # e.g. the file was saved with it on and opened again
vp._disable_smash_viewport(scene)
assert colors() == agx and vp._PREV_VIEW_KEY not in scene
turn_on()
scene.render.engine = 'CYCLES'  # picked in Render Properties instead of the checkbox
vp._disable_smash_viewport(scene, restore_engine=False)
assert colors() == agx
turn_on()
set_colors('Raw', 'None')  # the user's own pick while it is on is kept
vp._apply_view_transform(scene)
vp._disable_smash_viewport(scene)
assert colors() == ('Raw', 'None')
set_colors('Standard', 'None')
turn_on()
vp._disable_smash_viewport(scene)
assert colors() == ('Standard', 'None')


# Lighting: every change asks for a new image, a bad file is tried once, a missing one resets.
class FakeLib:
    def __init__(self):
        self.calls = []

    def ssbh_preview_load_lighting(self, _preview, path):
        self.calls.append(os.path.basename(path.decode()))
        return 1 if b'bad' in path else 0

    def ssbh_preview_clear_lighting(self, _preview):
        self.calls.append('clear')


with tempfile.TemporaryDirectory() as folder:
    good, bad = (os.path.join(folder, name) for name in ('good.nuanmb', 'bad.nuanmb'))
    for path in (good, bad):
        Path(path).write_bytes(b'x')
    lib = FakeLib()

    def look():
        lib.calls.clear()
        changed = vp._apply_viewport_look(object(), scene)
        assert not vp._apply_viewport_look(object(), scene)  # nothing left to do
        return changed, list(lib.calls)

    with patch.object(vp, '_lib', lib), patch.object(vp, '_native_error', return_value='broken'):
        vp._applied_light = None
        assert look() == (False, [])
        ssp.smash_vp_light_path = good
        assert look() == (True, ['good.nuanmb'])
        vp.apply_lighting_file(good, scene, force=True)
        assert look() == (True, ['good.nuanmb'])
        ssp.smash_vp_light_path = bad
        assert look() == (True, ['bad.nuanmb', 'clear']) and vp._last_error == 'broken'
        ssp.smash_vp_light_path = good
        assert look() == (True, ['good.nuanmb']) and vp._last_error == ''
        ssp.smash_vp_light_path = os.path.join(folder, 'missing.nuanmb')
        assert look() == (True, ['clear'])
        ssp.smash_vp_light_path = good
        look()
        assert bpy.ops.sub.smash_vp_reset_lighting() == {'FINISHED'}
        assert look() == (True, ['clear'])
    vp._applied_light = None

# Material frames follow where the animation was imported, not the playback range.
action = bpy.data.actions.new('wait')
arm.animation_data_create().action = action
with patch.object(vp, '_primary_smash_armature', return_value=arm):
    scene.frame_start = 0
    assert vp._material_anim_frame(bpy.context, 9) == 9
    action['sub_anim_start_frame'] = 1
    for start in (0, 1, 5):
        scene.frame_start = start
        assert vp._material_anim_frame(bpy.context, 9) == 8

# A second character's namespaced copy is rebuilt when its files were exported again.
with tempfile.TemporaryDirectory() as folder:
    source = Path(folder) / 'model'
    source.mkdir()
    (source / 'model.numatb').write_bytes(b'one')
    with patch.object(extra, 'extra_temp_dir', return_value=Path(folder)):
        copy = Path(extra.prefix_smash_folder(source, 'Second')) / 'model.numatb'
        assert copy.read_bytes() == b'one'
        (source / 'model.numatb').unlink()
        (source / 'model.numatb').write_bytes(b'changed')
        extra.prefix_smash_folder(source, 'Second')
        assert copy.read_bytes() == b'changed'

# Fast Playback hides the meshes that cover Blender's floor grid, so it draws the grid itself.
space = next(area.spaces.active for area in bpy.context.screen.areas if area.type == 'VIEW_3D')
overlay = space.overlay
overlay.show_axis_y = False
before = grid.overlay_state(space)
assert before['show_floor']


def grid_off():
    return not (overlay.show_floor or overlay.show_ortho_grid or overlay.show_axis_x)


with patch.object(vp, '_iter_view3d_spaces', return_value=[
        (bpy.context.screen, list(bpy.context.screen.areas).index(
            next(a for a in bpy.context.screen.areas if a.type == 'VIEW_3D')), space)]):
    vp._fast_play_hide_grids()
    vp._fast_play_hide_grids()  # Playback engages again on scene changes.
    assert grid_off() and bpy.context.screen.get(vp._FP_GRID_MARK)
    vp._fast_play_restore_grids()
    assert grid.overlay_state(space) == before and not bpy.context.screen.get(vp._FP_GRID_MARK)
    vp._fast_play_hide_grids()
    vp._drop_viewport_object_maps()  # undo
    assert grid.overlay_state(space) == before
    vp._fast_play_hide_grids()
    vp._fast_play_saved_grids.clear()  # a file autosaved during playback, opened again
    vp._heal_fast_play_grids()
    assert grid.overlay_state(space) == before and not bpy.context.screen.get(vp._FP_GRID_MARK)

# Playback hands over the view under the mouse; only a Rendered one is Smash Viewport's.
def view3d(shading):
    region = SimpleNamespace(type='WINDOW')
    return SimpleNamespace(type='VIEW_3D', region_3d=object(), shading=SimpleNamespace(type=shading)), region


solid, rendered = view3d('SOLID'), view3d('RENDERED')
with patch.object(vp, '_find_preview_view', return_value=(None, None, *rendered, rendered[0].region_3d)):
    for view, region in (solid, rendered):
        context = SimpleNamespace(space_data=view, region=region, region_data=view.region_3d)
        assert vp._preview_view_from_context(context)[0] is rendered[0]

# Playback that ends in another workspace gives the first one its meshes and grid back.
shown = space.show_object_viewport_mesh
assert shown
window = SimpleNamespace(screen=bpy.context.screen)
elsewhere = SimpleNamespace(screen=SimpleNamespace(areas=[]))
for windows in ([window], [elsewhere]):
    with patch.object(vp, 'bpy', SimpleNamespace(
            data=bpy.data, context=SimpleNamespace(window_manager=SimpleNamespace(windows=windows)))):
        if windows[0] is window:
            vp._fast_play_hide_mesh_vis()
            vp._fast_play_hide_grids()
            assert grid_off() and not space.show_object_viewport_mesh
        else:
            vp._fast_play_restore_mesh_vis()
            vp._fast_play_restore_grids()
assert space.show_object_viewport_mesh and grid.overlay_state(space) == before

# From above the grid goes under the character, from below the floor over it.
drawn = []
view = SimpleNamespace(overlay=overlay)
vp._fast_play_saved_grids[vp._id_key(view)] = before
with patch.object(vp, '_preview_view_from_context', return_value=(view, None, None)), \
     patch.object(grid, 'draw', side_effect=lambda *args: drawn.append(over)):
    for below in (False, True):
        with patch.object(grid, 'seen_from_below', return_value=below):
            for over in (False, True):
                vp._draw_fast_play_grid(bpy.context, 100, 100, over)
vp._fast_play_saved_grids.clear()
assert drawn == [False, True]
print('SMASH_VIEWPORT_AUDIT_OK')
