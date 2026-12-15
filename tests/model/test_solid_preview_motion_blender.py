"""Exercise changing eye offsets at real texture sizes in Solid Texture mode."""
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

fixture = Path(__file__).with_name('test_solid_material_preview_blender.py')
exec(compile(fixture.read_text().split('links = [')[0], str(fixture), 'exec'))
bpy.context.scene.sub_smash_solid = True
scene = bpy.context.scene
if preview._overlay_kernel() is not None:
    rng = np.random.default_rng(7)
    source = bpy.data.images.new('Overlay parity', 13, 17, float_buffer=True)
    source.pixels.foreach_set(rng.random((17, 13, 4), dtype=np.float32).ravel())
    grid = rng.uniform(-2, 2, (32, 32, 2)).astype(np.float32)
    values = np.array([1.25, .87, .2, -.5], dtype=np.float32)
    for modes in ('EXTEND', 'REPEAT', ('MirroredRepeat', 'Repeat'), ('Repeat', 'ClampToEdge')):
        result = rng.random((32, 32, 4), dtype=np.float32)
        expected = result.copy()
        layer = preview._sample(source, (grid-values[2:])*values[:2], modes)
        alpha = layer[..., 3:4]
        expected[..., :3] = expected[..., :3]*(1-alpha) + layer[..., :3]*alpha
        assert preview._native_overlay(result, source, None, modes, grid, values)
        np.testing.assert_allclose(result, expected, atol=2e-6)
    print('SOLID_NATIVE_PARITY_OK')
base.scale(512, 512)
overlay.scale(512, 512)
right = obj.copy()
right.data = mesh.copy()
scene.collection.objects.link(right)
right_mat = mat.copy()
right_mat.name = 'EyeR'
right.data.materials[0] = right_mat
eyes = (mat, right_mat)
for material in eyes:
    offset = material.sub_matl_data.vectors['CustomVector31']
    for frame, x in ((1, 0), (30, .5)):
        offset.value = (1, 1, x, 0)
        offset.keyframe_insert('value', frame=frame)

with patch.object(eye, '_solid_texture_viewport_open', return_value=True):
    preview._load(None)
    scene.frame_set(1)
    for _ in range(3):
        bpy.context.view_layer.update()
        preview.sync(scene)
    with patch.object(preview, '_playing', return_value=True):
        times = []
        with patch.object(preview, '_pixels', wraps=preview._pixels) as reads:
            for frame in range(2, 26):
                start = perf_counter()
                scene.frame_set(frame)
                times.append(perf_counter() - start)
            assert reads.call_count == 2, reads.call_count
        print(f'Two animated 512px eyes, median frame_set {median(times)*1000:.2f} ms')
        with patch.object(preview, '_sample', side_effect=AssertionError('Resampled loop')), \
             patch.object(preview, '_native_overlay', side_effect=AssertionError('Reblended loop')):
            times.clear()
            for frame in range(2, 26):
                start = perf_counter()
                scene.frame_set(frame)
                times.append(perf_counter() - start)
            print(f'Repeated loop, median frame_set {median(times)*1000:.2f} ms')
        for material in eyes:
            image = material.node_tree.nodes[preview.NODE].image
            assert tuple(image.size) == (128, 128)
            assert preview._pixels(image)[64, 16, 0] > .95
    # A stopped frame needs a final upload even if the transform is unchanged.
    preview._timer()
    for material in eyes:
        image = material.node_tree.nodes[preview.NODE].image
        assert tuple(image.size) == (512, 512)
        assert preview._pixels(image)[256, 64, 0] > .95
    assert not preview._motion_until

    # Simulate a live control moving without a frame change. The eye rig's
    # bone-to-transform routing is covered by test_solid_preview_updates.
    with patch.object(preview, 'monotonic', return_value=10) as clock, \
         patch.object(preview, '_eye_transform', return_value=(1, 1, 0, 0)) as transform:
        for material in eyes:
            preview._index['entries'][material.as_pointer()]['poll'] = True
        assert preview._timer() <= 1/60
        assert tuple(image.size) == (128, 128)
        assert preview._pixels(image)[64, 16, 2] > .95
        clock.return_value = 10.1
        transform.return_value = (1, 1, .5, 0)
        preview._timer()
        assert preview._pixels(image)[64, 16, 0] > .95
        clock.return_value = 10.2
        preview._timer()
        assert tuple(image.size) == (128, 128)
        clock.return_value = 10.4
        preview._timer()
        assert tuple(image.size) == (512, 512)
        assert preview._pixels(image)[256, 64, 0] > .95
        assert not preview._motion_until
    print('SOLID_MOTION_PREVIEW_OK')

# Mario's eye materials combine an animated pupil with a stationary skin mask.
# First movement must reuse the prepared UV map. A new pose must reuse the mask.
preview._load(None)
overlay.scale(256, 256)
base.scale(256, 256)
prm = bpy.data.images.new('Eye PRM', 256, 256, float_buffer=True)
prm.pixels.foreach_set(np.full(256*256*4, .5, dtype=np.float32))
data = mat.sub_matl_data
tex = data.textures.add()
tex.name = tex.param_id_name = tex.node_name = 'Texture6'
tex.image = prm
for name, value in [('CustomVector11', (1, .6, .3, 1)), ('CustomVector30', (.4, 1.5, 1, 1))]:
    prop = data.vectors.add()
    prop.name = prop.param_id_name = name
    prop.value = value
offset = data.vectors['CustomVector31']
offset.value = (1, 1, 0, 0)
preview.update_material(mat, [obj])
with patch.object(preview, '_uv_grid', side_effect=AssertionError('Rebuilt motion UVs')):
    offset.value = (1, 1, .1, 0)
    preview.update_material(mat, [obj], playing=True)
    terms = preview._cache[mat.as_pointer()]['skin_terms']
    assert terms is not None
    offset.value = (1, 1, .5, 0)
    preview.update_material(mat, [obj], playing=True)
    assert preview._cache[mat.as_pointer()]['skin_terms'] is terms
    actual = preview._pixels(mat.node_tree.nodes[preview.NODE].image)[64, 16]
    np.testing.assert_allclose(actual, [1.29, .084, .042, 1], atol=1e-5)
    preview._revisions[prm.as_pointer()] = 1
    preview.update_material(mat, [obj], playing=True)
    assert preview._cache[mat.as_pointer()]['skin_terms'] is not terms
    preview.update_material(mat, [obj])
    offset.value = (1, 1, .3, 0)
    preview.update_material(mat, [obj], playing=True)
print('SOLID_MASKED_EYE_MOTION_OK')
