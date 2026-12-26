"""Smash Viewport shows Standard colors, and render saves get the scene's own colors back after it."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('floor = importlib.import_module')[0], str(fixture), 'exec'))
viewport = importlib.import_module(MODULE + '.source.viewport.smash_viewport')
scene = bpy.context.scene
previous_engine = scene.render.engine
view = scene.view_settings
view.view_transform = 'AgX'
view.look = 'AgX - Medium High Contrast'
view.exposure = .75
view.gamma = .9
image_format = scene.render.image_settings
image_format.file_format = 'PNG'
image_format.color_management = 'FOLLOW_SCENE'


def settings():
    return view.view_transform, view.look, view.exposure, view.gamma, image_format.color_management


image = bpy.data.images.new('Follow Scene Probe', width=2, height=1, float_buffer=True)
image.pixels.foreach_set([.18, .5, .25, 1, .8, .2, .4, 1])
area = next(area for area in bpy.context.screen.areas if area.type == 'PROPERTIES')
area.type = 'IMAGE_EDITOR'
area.spaces.active.image = image


def save_pixels(path):
    region = next(region for region in area.regions if region.type == 'WINDOW')
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.image.save_as(filepath=str(path), save_as_render=True, copy=True) == {'FINISHED'}
    saved = bpy.data.images.load(str(path), check_existing=False)
    try:
        return tuple(saved.pixels[:])
    finally:
        bpy.data.images.remove(saved)


with TemporaryDirectory() as folder, \
     patch.object(viewport, 'load_native_library'), patch.object(viewport, '_ensure_preview'):
    folder = Path(folder)
    expected_settings = settings()
    before = save_pixels(folder / 'before.png')
    scene.sub_scene_properties.smash_viewport = True
    assert scene.render.engine == viewport.ENGINE_ID
    viewport._on_engine_changed()
    # Only the view transform and look change; exposure, gamma and the save mode are the user's.
    assert settings() == ('Standard', 'None', *expected_settings[2:])
    standard = save_pixels(folder / 'while-enabled.png')

    view.exposure = -1
    edited_settings = (*expected_settings[:2], *settings()[2:])
    changed = save_pixels(folder / 'with-edited-exposure.png')
    assert max(abs(a - b) for a, b in zip(standard, changed)) > .05
    scene.sub_scene_properties.smash_viewport = False
    viewport._on_engine_changed()
    assert scene.render.engine == previous_engine
    assert settings() == edited_settings
    view.exposure = expected_settings[2]
    assert save_pixels(folder / 'after-disabling.png') == before
print('FOLLOW SCENE RENDER SAVE COLORS SURVIVE VIEWPORT TOGGLES')
