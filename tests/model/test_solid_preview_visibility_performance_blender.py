from pathlib import Path
from time import perf_counter
from unittest.mock import patch

fixture = Path(__file__).with_name('test_solid_material_preview_blender.py')
exec(compile(fixture.read_text().split('links = [')[0], str(fixture), 'exec'))
bpy.context.scene.sub_smash_solid = True
scene = bpy.context.scene
other = obj.copy()
other.data = mesh.copy()
other.name = 'Alternate expression'
scene.collection.objects.link(other)
alternate = mat.copy()
alternate.name = 'Alternate expression material'
other.data.materials[0] = alternate
body = obj.copy()
body.data = mesh.copy()
body.name = 'Unrelated body'
scene.collection.objects.link(body)
body_material = mat.copy()
body_material.name = 'Unrelated body material'
body.data.materials[0] = body_material

with patch.object(eye, '_solid_texture_viewport_open', return_value=True):
    preview._load(None)
    for _ in range(4):
        bpy.context.view_layer.update()
        preview.sync(scene)
    other.hide_set(True)
    preview.sync(scene)
    with patch.object(preview, '_entry', wraps=preview._entry) as indexed, \
         patch.object(preview, '_classify', wraps=preview._classify) as classified, \
         patch.object(preview, '_publish', wraps=preview._publish) as published, \
         patch.object(preview, 'update_material', wraps=preview.update_material) as updated:
        started = perf_counter()
        for frame in range(20):
            obj.hide_set(frame % 2 == 0)
            other.hide_set(frame % 2 != 0)
            bpy.context.view_layer.update()
            preview.sync(scene, frame_changed=True)
        elapsed = perf_counter() - started
        assert indexed.call_count == 0, indexed.call_count
        assert classified.call_count == 0, classified.call_count
        assert published.call_count == 0, published.call_count
        assert all(call.args[0] != body_material for call in updated.call_args_list)
        assert updated.call_count == 0, updated.call_count
        print(f'VISIBILITY PERFORMANCE: 20 switches, {elapsed:.4f}s; '
              '0 material reindexes, 0 classifications, 0 texture uploads, 0 unrelated updates')
    # A shared material must still refresh when its visible mesh membership changes.
    other.data.materials[0] = mat
    other.data.update()
    obj.hide_set(False)
    other.hide_set(False)
    bpy.context.view_layer.update()
    preview.sync(scene)
    assert len(preview._index['visible_meshes'][mat.as_pointer()]) == 2
    other.hide_set(True)
    preview.sync(scene)
    assert preview._index['visible_meshes'][mat.as_pointer()] == [obj]
    # Shared materials must read the rig of the visible mesh, not a hidden rig.
    for target in (obj, other):
        data = bpy.data.armatures.new(target.name + ' rig')
        rig = bpy.data.objects.new(data.name, data)
        scene.collection.objects.link(rig)
        target.modifiers.new('Source rig', 'ARMATURE').object = rig
    bpy.context.view_layer.update()
    preview.sync(scene)
    assert preview._index['entries'][mat.as_pointer()]['arma'] == obj.modifiers['Source rig'].object
    obj.hide_set(True)
    other.hide_set(False)
    preview.sync(scene)
    assert preview._index['entries'][mat.as_pointer()]['arma'] == other.modifiers['Source rig'].object
    # Loading/undo invalidation must discard the persistent index.
    preview._load(None)
    preview.sync(scene)
    assert mat.as_pointer() in preview._index['entries']
    print('SOLID_VISIBILITY_PERFORMANCE_OK')

# Playback is covered by the frame handler; the timer must not repeat the work.
with patch.object(preview, 'sync') as timer_sync:
    with patch.object(preview, '_playing', return_value=True):
        preview._timer()
    assert timer_sync.call_count == 0
    with patch.object(preview, '_playing', return_value=False):
        preview._timer()
    assert timer_sync.call_count == 1
assert preview._playing() is False
print('SOLID_TIMER_PLAYBACK_OK')

# Animated materials whose color/UV inputs did not change this frame are skipped.
with patch.object(eye, '_solid_texture_viewport_open', return_value=True):
    obj.hide_set(False)
    bpy.context.view_layer.update()
    preview.sync(scene)
    token = mat.as_pointer()
    preview._index['entries'][token]['dynamic'] = True
    preview.sync(scene, frame_changed=True)
    with patch.object(preview, 'update_material', wraps=preview.update_material) as updated:
        for _ in range(5):
            preview.sync(scene, frame_changed=True)
        assert not any(call.args[0] == mat for call in updated.call_args_list), updated.call_args_list
        mat.sub_matl_data.vectors['CustomVector13'].value = (.5, .5, .5, 1)
        preview.sync(scene, frame_changed=True)
        assert any(call.args[0] == mat for call in updated.call_args_list)
        assert preview._inputs[token][1][0] == (.5, .5, .5, 1)
print('SOLID_FRAME_SKIP_OK')

# hide_viewport, unlike hide_set, can tag unchanged meshes in the depsgraph.
# A never-shown expression should also be ready before its first visible frame.
cold = obj.copy()
cold.data = obj.data.copy()
cold_material = mat.copy()
cold.data.materials[0] = cold_material
cold.hide_viewport = True
scene.collection.objects.link(cold)
other.hide_set(True)
with patch.object(eye, '_solid_texture_viewport_open', return_value=True):
    bpy.context.view_layer.update()
    preview._load(None)
    preview.sync(scene)
    assert cold_material.as_pointer() in preview._cache
    with patch.object(preview, '_playing', return_value=True):
        for _ in range(2):
            bpy.context.view_layer.update()
            preview.sync(scene, frame_changed=True)
        with patch.object(preview, '_entry', wraps=preview._entry) as indexed, \
             patch.object(preview, '_publish', wraps=preview._publish) as published, \
             patch.object(preview, 'update_material', wraps=preview.update_material) as updated:
            for frame in range(20):
                obj.hide_viewport = frame % 2 == 0
                cold.hide_viewport = frame % 2 != 0
                bpy.context.view_layer.update()
                preview.sync(scene, frame_changed=True)
            assert indexed.call_count == published.call_count == updated.call_count == 0
        # Edits made during playback still invalidate the prepared result on stop.
        cold_material.sub_matl_data.vectors['CustomVector13'].value = (.2, .4, .6, 1)
        cold_material.update_tag()
        bpy.context.view_layer.update()
    preview.sync(scene)
    assert all(abs(a - b) < 1e-6 for a, b in zip(preview._inputs[cold_material.as_pointer()][1][0], (.2, .4, .6, 1)))
print('SOLID HIDDEN EXPRESSION WARMUP AND PLAYBACK EDITS PASSED')

# Shared expression materials reuse their warmed image as visible meshes switch.
with patch.object(eye, '_solid_texture_viewport_open', return_value=True):
    obj.hide_viewport = False
    other.hide_viewport = False
    obj.hide_set(False)
    other.hide_set(False)
    other.data.materials[0] = mat
    other.modifiers['Source rig'].object = obj.modifiers['Source rig'].object
    bpy.context.view_layer.update()
    preview._load(None)
    preview.sync(scene)
    with (patch.object(preview, '_playing', return_value=True),
          patch.object(preview, 'update_material', wraps=preview.update_material) as updated,
          patch.object(preview, '_publish', wraps=preview._publish) as published):
        for frame in range(10):
            obj.hide_viewport = frame % 2 == 0
            other.hide_viewport = frame % 2 != 0
            bpy.context.view_layer.update()
            preview.sync(scene, frame_changed=True)
        assert not any(call.args[0] == mat for call in updated.call_args_list), updated.call_args_list
        assert published.call_count == 0, published.call_count
print('SOLID SHARED MATERIAL VISIBILITY REUSE PASSED')
