import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('floor = importlib.import_module')[0], str(fixture), 'exec'))

import_anim = importlib.import_module(MODULE + '.source.anim.import_anim')
export_anim = importlib.import_module(MODULE + '.source.anim.export_anim')
idle_poses = importlib.import_module(MODULE + '.source.anim.tools.idle_pose_library')
raw_anim = importlib.import_module(MODULE + '.source.anim.raw_anim')
motion_list_ui = importlib.import_module(MODULE + '.source.anim.motion_list_ui')

with tempfile.TemporaryDirectory(prefix='sub_anim_export_folders_') as tmp:
    folder_a = os.path.normpath(os.path.join(tmp, 'FighterA'))
    folder_b = os.path.normpath(os.path.join(tmp, 'FighterB'))
    folder_c = os.path.normpath(os.path.join(tmp, 'FighterC'))
    for folder in (folder_a, folder_b, folder_c):
        os.makedirs(folder, exist_ok=True)
    (Path(folder_a) / 'a00wait1.nuanmb').write_bytes(b'')
    (Path(folder_b) / 'a05squatwait.nuanmb').write_bytes(b'')
    (Path(folder_c) / 'a02run.nuanmb').write_bytes(b'')
    (Path(folder_c) / 'a04fall.nuanmb').write_bytes(b'')

    # Create two armatures so per-armature folder persistence is also exercised.
    def make_armature(name):
        data = bpy.data.armatures.new(name)
        obj = bpy.data.objects.new(name, data)
        bpy.context.collection.objects.link(obj)
        action = bpy.data.actions.new(f'{name}_Wait')
        obj.animation_data_create()
        obj.animation_data.action = action
        return obj

    arm1 = make_armature('Arm1')
    arm2 = make_armature('Arm2')
    for o in bpy.context.selected_objects:
        o.select_set(False)
    arm1.select_set(True)
    bpy.context.view_layer.objects.active = arm1

    ssp = bpy.context.scene.sub_scene_properties
    import_anim.sync_anim_importer_to_active(bpy.context, force=True)
    import_anim.remember_animation_folder(ssp, folder_a)
    import_anim.remember_animation_folder(ssp, folder_b)
    import_anim.remember_animation_folder(ssp, folder_c)
    import_anim.fill_animation_import_list(ssp, folder_a)
    import_anim.bind_anim_folder_to_armature(arm1, folder_a, ssp)

    # Default state: exporter uses active importer folder and exposes all loaded folders.
    assert ssp.animation_export_folder_path == ''
    assert export_anim.effective_anim_export_folder(ssp) == folder_a
    assert export_anim.available_anim_export_folders(ssp) == [folder_a, folder_b, folder_c]

    # Switch exporter folder to FighterB without changing importer folder (stays FighterA).
    assert bpy.ops.sub.switch_animation_export_folder(folder=folder_b) == {'FINISHED'}
    assert ssp.animation_import_folder_path == folder_a
    assert ssp.animation_export_folder_path == folder_b
    assert export_anim.effective_anim_export_folder(ssp) == folder_b

    # Menu lists all loaded folders with FighterB checked.
    class FakeLayout:
        def __init__(self):
            self.ops = []
            self.menus = []
        def operator(self, idname, text='', icon='NONE', **_kw):
            entry = SimpleNamespace(idname=idname, text=text, icon=icon, folder='')
            self.ops.append(entry)
            return entry
        def menu(self, idname, text=''):
            self.menus.append((idname, text))
        def row(self, **_kw):
            return self
        def box(self):
            return self
        def prop(self, *_a, **_kw):
            pass
        def label(self, **_kw):
            pass
        def template_list(self, *_a, **_kw):
            pass

    menu_layout = FakeLayout()
    export_anim.SUB_MT_animation_export_folders.draw(SimpleNamespace(layout=menu_layout), bpy.context)
    assert [(o.text, o.icon) for o in menu_layout.ops] == [
        (folder_a, 'FILE_FOLDER'),
        (folder_b, 'CHECKMARK'),
        (folder_c, 'FILE_FOLDER'),
    ], [(o.text, o.icon) for o in menu_layout.ops]

    # Animation Exporter panel renders the folder dropdown showing FighterB.
    panel_layout = FakeLayout()
    panel_layout.use_property_decorate = True
    panel_layout.use_property_split = True
    ssp.batch_export_actions_expanded = False
    with patch.object(importlib.import_module(MODULE + '.source.anim.layers.data_layers'), 'draw_layers_section'):
        export_anim.SUB_PT_export_anim.draw(SimpleNamespace(layout=panel_layout), bpy.context)
    assert (export_anim.SUB_MT_animation_export_folders.bl_idname, f'Folder: {folder_b}') in panel_layout.menus, panel_layout.menus

    # Single export invoke defaults to FighterB (not FighterA).
    single_op = SimpleNamespace(
        filepath='',
        first_blender_frame=1,
        last_blender_frame=1,
        transform_override_translation=False,
    )
    select_mock = Mock()
    fake_ctx = SimpleNamespace(
        active_object=arm1,
        scene=bpy.context.scene,
        window_manager=SimpleNamespace(fileselect_add=select_mock),
    )
    assert export_anim.SUB_OP_anim_export.invoke(single_op, fake_ctx, None) == {'RUNNING_MODAL'}
    assert os.path.normpath(os.path.dirname(single_op.filepath)) == folder_b, single_op.filepath

    # Batch export invoke defaults to FighterB (not FighterA).
    batch_op = SimpleNamespace(
        directory='',
        first_blender_frame=1,
        transform_override_translation=False,
    )
    batch_mock = Mock()
    fake_batch_ctx = SimpleNamespace(
        active_object=arm1,
        scene=bpy.context.scene,
        window_manager=SimpleNamespace(fileselect_add=batch_mock),
    )
    assert export_anim.SUB_OP_batch_export_anim.invoke(batch_op, fake_batch_ctx, None) == {'RUNNING_MODAL'}
    assert os.path.normpath(batch_op.directory) == folder_b, batch_op.directory

    # Raw anim helper & motion list pre-export probe also prefer FighterB.
    assert os.path.normpath(raw_anim.get_anim_folder_path(ssp)) == folder_b
    assert os.path.normpath(str(motion_list_ui._probe_path(bpy.context).parent)) == folder_b

    # Idle Pose Library defaults to active import folder (FighterA -> a00wait1).
    idle_poses.refresh_idle_poses(ssp)
    assert idle_poses.effective_idle_pose_folder(ssp) == folder_a
    assert [p.name for p in ssp.idle_pose_list] == ['a00wait1']

    # Switch Idle Pose Library folder to FighterC without touching import (FighterA) or export (FighterB).
    assert bpy.ops.sub.switch_idle_pose_folder(folder=folder_c) == {'FINISHED'}
    assert ssp.animation_import_folder_path == folder_a
    assert ssp.animation_export_folder_path == folder_b
    assert ssp.idle_pose_folder_path == folder_c
    assert [p.name for p in ssp.idle_pose_list] == ['a02run', 'a04fall']

    idle_menu = FakeLayout()
    idle_poses.SUB_MT_idle_pose_folders.draw(SimpleNamespace(layout=idle_menu), bpy.context)
    assert [(o.text, o.icon) for o in idle_menu.ops] == [
        (folder_a, 'FILE_FOLDER'),
        (folder_b, 'FILE_FOLDER'),
        (folder_c, 'CHECKMARK'),
    ], [(o.text, o.icon) for o in idle_menu.ops]

    store_op = SimpleNamespace(filepath='')
    store_select = Mock()
    assert idle_poses.SUB_OP_store_idle_pose.invoke(
        store_op,
        SimpleNamespace(
            scene=bpy.context.scene,
            window_manager=SimpleNamespace(fileselect_add=store_select),
        ),
        None,
    ) == {'RUNNING_MODAL'}
    assert os.path.normpath(store_op.filepath) == folder_c, store_op.filepath

    # Switching importer folder to FighterC leaves exporter on FighterB and idle poses on FighterC.
    assert bpy.ops.sub.switch_animation_folder(folder=folder_c) == {'FINISHED'}
    assert ssp.animation_import_folder_path == folder_c
    assert ssp.animation_export_folder_path == folder_b
    assert ssp.idle_pose_folder_path == folder_c

    # Switching to Arm2 and back to Arm1 restores all three folders (import, export, idle_pose).
    arm1.select_set(False)
    arm2.select_set(True)
    bpy.context.view_layer.objects.active = arm2
    import_anim.sync_anim_importer_to_active(bpy.context, force=True)
    assert ssp.animation_export_folder_path == ''
    assert ssp.idle_pose_folder_path == ''

    arm2.select_set(False)
    arm1.select_set(True)
    bpy.context.view_layer.objects.active = arm1
    import_anim.sync_anim_importer_to_active(bpy.context, force=True)
    assert ssp.animation_import_folder_path == folder_c
    assert ssp.animation_export_folder_path == folder_b
    assert ssp.idle_pose_folder_path == folder_c
    assert [p.name for p in ssp.idle_pose_list] == ['a02run', 'a04fall']

print('ANIMATION EXPORTER & IDLE POSE FOLDER SELECTOR TESTS PASSED')
