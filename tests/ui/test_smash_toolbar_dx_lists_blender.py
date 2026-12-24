from pathlib import Path
from types import SimpleNamespace

fixture = Path(__file__).with_name('test_smash_toolbar_blender.py')
exec(compile(fixture.read_text(), str(fixture), 'exec'))

ssp = scene.sub_scene_properties
pose = ssp.idle_pose_list.add()
pose.name = 'Toolbar compatibility pose'
for pointer, expected in (
        (pose, 'Add Idle Pose List to Smash Toolbar'),):
    menu = Layout()
    toolbar.draw_button_context(SimpleNamespace(layout=menu), SimpleNamespace(
        button_operator=None, button_prop=SimpleNamespace(identifier='name'),
        button_pointer=pointer, scene=scene))
    assert menu.labels == [expected], menu.labels

for overlay in (False, True):
    menu = Layout()
    toolbar.draw_button_context(SimpleNamespace(layout=menu), SimpleNamespace(
        button_operator=SimpleNamespace(
            bl_rna=SimpleNamespace(identifier='SUB_OT_toggle_animation_import_selection', properties=[]),
            overlay=overlay),
        button_prop=None, scene=scene))
    if not overlay:
        assert menu.labels == ['Add Animation List to Smash Toolbar'], menu.labels
    else:
        assert 'Add Animation List to Smash Toolbar' not in menu.labels, menu.labels

# Right-clicking an Idle Pose row ON the Smash Toolbar must offer removal, not re-adding.
if not any(entry.idname == 'sub.toolbar_apply_idle_pose' for entry in buttons):
    assert bpy.ops.sub.toolbar_add(idname='sub.toolbar_apply_idle_pose', props='{}') == {'FINISHED'}
menu = Layout()
toolbar.draw_button_context(SimpleNamespace(layout=menu), SimpleNamespace(
    button_operator=None, button_prop=SimpleNamespace(identifier='name'),
    button_pointer=pose, scene=scene,
    space_data=SimpleNamespace(tree_type=toolbar.TREE_ID)))
assert 'Remove from Smash Toolbar' in menu.labels, menu.labels
assert 'Add Idle Pose List to Smash Toolbar' not in menu.labels, menu.labels

# Guard missing scene safely during global right-click context hooks.
menu = Layout()
toolbar.draw_button_context(SimpleNamespace(layout=menu), SimpleNamespace(
    button_operator=None, button_prop=SimpleNamespace(identifier='name'),
    button_pointer=None, scene=None))
assert menu.labels == [], menu.labels
print('DX LIST TOOLBAR COMPATIBILITY PASSED')
