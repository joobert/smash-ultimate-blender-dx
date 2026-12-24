"""Masked skin tint in Workbench, including the Machamp skin parameters."""
from pathlib import Path

fixture = Path(__file__).with_name('test_solid_material_preview_blender.py')
exec(compile(fixture.read_text().split('links = [')[0], str(fixture), 'exec'))
bpy.context.scene.sub_smash_solid = True
data = mat.sub_matl_data
data.shader_label = 'SFX_PBS_010000080800826b_opaque'
mat.node_tree.nodes['Texture1'].name = 'Texture6'
texture = data.textures['Texture1']
texture.name = texture.param_id_name = texture.node_name = 'Texture6'
mask = np.ones_like(b)
mask[:, :4, 0] = 0
overlay.pixels.foreach_set(mask.ravel())
a[:] = (.162, .184, .262, .8)
base.pixels.foreach_set(a.ravel())
for name, value in [('CustomVector11', (.085, .12, .15, 1)), ('CustomVector30', (.6, 1, 1, 1))]:
    prop = data.vectors.add()
    prop.name = prop.param_id_name = name
    prop.value = value

def pixels():
    assert preview.update_material(mat, [obj])
    return preview._pixels(mat.node_tree.nodes.active.image)

out = pixels()
# Blinking swaps expression meshes sharing a stationary skin texture.
from unittest.mock import patch
blink = obj.copy()
blink.data = mesh.copy()
blink.data.uv_layers['map1'].data[0].uv.x = .2
with patch.object(preview, '_publish', wraps=preview._publish) as publish:
    for target in (blink, obj, blink, obj):
        assert preview.update_material(mat, [target], playing=True)
    assert publish.call_count == 0, publish.call_count

np.testing.assert_allclose(out[:, :4], a[:, :4], atol=1e-6)
np.testing.assert_allclose(out[0, 6, :3], 1.45*a[0, 6, :3] + 1.08*np.array([.085, .12, .15]), atol=1e-6)
np.testing.assert_allclose(out[..., 3], a[..., 3])
data.vectors['CustomVector8'].value = (.5, .75, 1, 1)
np.testing.assert_allclose(pixels()[0, 6, :3], out[0, 6, :3]*(.5, .75, 1), atol=1e-6)
override = data.vectors.add()
override.name = override.param_id_name = 'CustomVector47'
override.value = (0, 1, 1, 1)
np.testing.assert_allclose(pixels()[0, 6, :3], a[0, 6, :3]*(.5, .75, 1), atol=1e-6)
data.vectors['CustomVector8'].value = (1, 1, 1, 1)
prop.value = (0, 1, 1, 1)
np.testing.assert_allclose(pixels(), a)
assert mat.node_tree.nodes.active.image == base
print('SOLID_SKIN_TINT_OK')

# Imported byte images need decoding before tinting, including sampled layers.
byte = bpy.data.images.new('sRGB test', 8, 8, alpha=True, float_buffer=False)
byte.colorspace_settings.name = 'sRGB'
byte.pixels.foreach_set(np.tile(np.array([128, 64, 10, 200], dtype=np.float32)/255, 64))
data.textures['Texture0'].image = byte
mat.node_tree.nodes['Texture0'].image = byte
data.vectors['CustomVector13'].value = (.5, 1, 1, 1)
expected = [.2158605*.5, .05126946, .00303527, 200/255]
np.testing.assert_allclose(pixels()[0, 0], expected, atol=1e-6)
sample = preview._sample(byte, np.array([[[.5, .5]]]), 'EXTEND')
np.testing.assert_allclose(sample[0, 0], [.2158605, *expected[1:]], atol=1e-6)
raw = preview._sample(byte, np.array([[[.5, .5]]]), 'EXTEND', raw=True)
np.testing.assert_allclose(raw[0, 0], np.array([128, 64, 10, 200])/255, atol=1e-6)
byte.colorspace_settings.name = 'Non-Color'
byte.pixels.foreach_set(np.tile(np.array([128, 64, 10, 200], dtype=np.float32)/255, 64))
np.testing.assert_allclose(pixels()[0, 0], np.array([64, 64, 10, 200])/255, atol=1e-6)
print('SOLID_SRGB_OK')
