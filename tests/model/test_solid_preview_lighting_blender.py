"""Smash is opt-in and restores ordinary Texture shading on exit."""
from pathlib import Path

fixture = Path(__file__).with_name('test_solid_material_preview_blender.py')
exec(compile(fixture.read_text().split('links = [')[0], str(fixture), 'exec'))
scene = bpy.context.scene
area = next(area for area in bpy.context.screen.areas if area.type == 'VIEW_3D')
s = area.spaces.active.shading
def choose(smash):
    with bpy.context.temp_override(area=area):
        assert bpy.ops.sub.solid_color(smash=smash) == {'FINISHED'}
    assert s.color_type == 'TEXTURE' and scene.sub_smash_solid == smash

s.type, s.light, s.color_type = 'SOLID', 'STUDIO', 'TEXTURE'
s.studio_light = 'Default'
body = obj.copy()
body.data = mesh.copy()
scene.collection.objects.link(body)
skin = mat.copy()
skin.name = 'Body'
body.data.materials[0] = skin
original = skin.node_tree.nodes.active
body.data.uv_layers.active = body.data.uv_layers['uvSet']
mesh.uv_layers.active = mesh.uv_layers['uvSet']
preview._timer()
assert eye._solid_texture_viewport_open()
assert s.studio_light == 'Default' and preview.NODE not in skin.node_tree.nodes
assert mat.node_tree.nodes.active.name == preview.NODE
assert mesh.uv_layers.active.name == 'map1'
# The eye is already in the Texture catalog. Switching must refresh it
# immediately, even with no frame change or material edit.
for name, value in [('CustomVector11', (1, .6, .3, 1)), ('CustomVector30', (.4, 1.5, 1, 1)),
                    ('CustomVector47', (1, 0, 0, 0))]:
    prop = mat.sub_matl_data.vectors.add()
    prop.name = prop.param_id_name = name
    prop.value = value
preview._timer()
assert preview._inputs[mat.as_pointer()][1][-1] is None
choose(True)
assert preview._inputs[mat.as_pointer()][1][-1] is not None
assert skin.node_tree.nodes.active.name == preview.NODE
assert body.data.uv_layers.active.name == 'map1'
choose(False)
assert skin.node_tree.nodes.active == original
assert body.data.uv_layers.active.name == 'uvSet'
assert s.studio_light == 'Default' and preview._engaged
assert preview.PREVIOUS not in skin and mat.node_tree.nodes.active.name == preview.NODE
offset = mat.sub_matl_data.vectors['CustomVector31']
for frame, x in ((1, 0), (2, .5)):
    offset.value = (1, 1, x, 0)
    offset.keyframe_insert('value', frame=frame)
mat.name = 'Custom Pupil'
preview._load(None)
scene.frame_set(1)
before = preview._pixels(mat.node_tree.nodes.active.image)
scene.frame_set(2)
assert np.max(np.abs(before - preview._pixels(mat.node_tree.nodes.active.image))) > .5
assert preview.PREVIOUS not in skin
# Removing the custom eye action releases both the active image and map1.
saved_node = mat[preview.PREVIOUS]
action = mat.animation_data.action
mat.animation_data_clear()
bpy.context.view_layer.update()
preview._timer()
assert preview.PREVIOUS not in mat
assert mat.node_tree.nodes.active == mat.node_tree.nodes.get(saved_node)
assert mesh.uv_layers.active.name == 'uvSet'
mat.animation_data_create().action = action
scene.frame_set(1)
preview._timer()
assert mat.node_tree.nodes.active.name == preview.NODE
assert mesh.uv_layers.active.name == 'map1'
choose(True)
assert s.studio_light == 'Default'
assert scene.display.shading.studio_light == 'Default'
s.color_type = 'MATERIAL'
preview._timer()
assert s.studio_light == 'Default'
s.studio_light = 'paint.sl'
s.color_type = 'TEXTURE'
preview._timer()
assert s.studio_light == 'paint.sl'
s.studio_light = 'Default'
preview._timer()
assert s.studio_light == 'Default'
s.color_type = 'MATERIAL'
preview._timer()
s.color_type = 'TEXTURE'
preview._timer()
assert s.studio_light == 'Default'
obj.hide_set(True)
body.hide_set(True)
preview._timer()
assert s.studio_light == 'Default'
assert bpy.context.preferences.studio_lights.get(preview._STUDIO_LIGHT)
s.studio_light = preview._STUDIO_LIGHT
choose(False)
choose(True)
preview._timer()
assert s.studio_light == preview._STUDIO_LIGHT
print('SOLID_STUDIO_LIGHT_OK')

preset = Path(preview.__file__).with_name(preview._STUDIO_LIGHT)
assert Path(bpy.context.preferences.studio_lights[preview._STUDIO_LIGHT].path) != preset
preview.register()
assert preview._original_color_picker is not preview._draw_color_picker
assert preview._load in bpy.app.handlers.redo_post
preview.unregister()
preview.unregister()
assert preset.is_file()
assert not bpy.context.preferences.studio_lights.get(preview._STUDIO_LIGHT)
preview.register()
