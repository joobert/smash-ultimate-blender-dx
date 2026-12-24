"""Run with Blender --background --factory-startup --python-exit-code 1 --python this_file."""
from pathlib import Path
from types import SimpleNamespace
import importlib
import tempfile
import time
from mathutils import Matrix

# Reuse the isolated profile and actual add-on registration fixture.
fixture = Path(__file__).resolve().parents[1] / 'core' / 'test_addon_registration_blender.py'
exec(compile(fixture.read_text().split('addon_utils.disable(MODULE')[0], str(fixture), 'exec'))
export = importlib.import_module(MODULE + '.source.anim.export_anim')
selection = importlib.import_module(MODULE + '.source.anim.selection')
model = importlib.import_module(MODULE + '.source.model.export_model')
doctor = importlib.import_module(MODULE + '.source.doctor')
doctor.preflight = lambda *args, **kwargs: True

items = [SimpleNamespace(name=n, selected=False) for n in ['run_a', 'idle', 'run_b', 'run_c']]
selection.select_range(items, 'selected', 3, 'run_a', shift=True, visible_indices=[0, 2, 3])
assert [i.selected for i in items] == [True, False, True, True]
selection.select_range(items, 'selected', 0, 'run_c', shift=True, visible_indices=[3, 2, 0])
assert [i.selected for i in items] == [True, False, True, True]
selection.select_range(items, 'selected', 2, 'idle', shift=True, visible_indices=[0, 2, 3])
assert [i.selected for i in items] == [False, False, True, False]
ui = SimpleNamespace(filter_name='run', bitflag_filter_item=1 << 30,
                     use_filter_invert=False, use_filter_sort_alpha=True,
                     use_filter_sort_reverse=True)
assert selection.visible_list_indices(ui, items) == [3, 2, 0]
ui.use_filter_invert = True
assert selection.visible_list_indices(ui, items) == [1]
for body in ('body/', ''):
    skel = f'C:/dump/fighter/mario/model/{body}c03/model.nusktb'
    prc = f'C:/dump/fighter/mario/motion/{body}c03/update.prc'
    assert Path(model.vanilla_reference_sibling(skel, 'prc')) == Path(prc)
    assert Path(model.vanilla_reference_sibling(prc, 'skel')) == Path(skel)

bpy.ops.object.camera_add()
obj = bpy.context.object
for frame in (1, 30):
    obj.location.x = frame / 10
    obj.keyframe_insert('location', frame=frame)
original_action = obj.animation_data.action
bpy.context.scene.frame_set(7, subframe=0.25)
bpy.context.scene.tool_settings.use_keyframe_insert_auto = True
with tempfile.TemporaryDirectory() as folder:
    output = str(Path(folder) / 'camera.nuanmb')
    result = bpy.ops.sub.anim_export(filepath=output, first_blender_frame=1, last_blender_frame=30)
    assert result == {'FINISHED'}, result
    assert Path(output).is_file()
    assert bpy.context.scene.frame_current == 7
    assert bpy.context.scene.frame_subframe == 0.25
    assert obj.animation_data.action == original_action
    assert bpy.context.scene.tool_settings.use_keyframe_insert_auto
    reporter = SimpleNamespace(report=lambda *args, **kwargs: None)
    iterator = export.export_camera_anim_steps(bpy.context, reporter, obj,
        str(Path(folder) / 'stepped.nuanmb'), 1, 30)
    assert sum(1 for _ in iterator) >= 30
    assert Path(output).read_bytes() == (Path(folder) / 'stepped.nuanmb').read_bytes()

    # A failed synchronous export must restore scene state.
    class Failure(export.AnimationExport):
        def report(self, *args): pass
        def export_steps(self, context):
            context.scene.frame_set(20)
            obj.animation_data.action = None
            yield
            raise RuntimeError('injected failure')
    bpy.context.scene.frame_set(7, subframe=0.25)
    try:
        Failure().execute(bpy.context)
    except RuntimeError:
        pass
    else:
        raise AssertionError('Expected injected failure')
    assert obj.animation_data.action == original_action
    assert bpy.context.scene.frame_current == 7
    assert bpy.context.scene.tool_settings.use_keyframe_insert_auto

# Freshly listed animations and actions start with nothing selected.
import_anim = importlib.import_module(MODULE + '.source.anim.import_anim')
ssp = bpy.context.scene.sub_scene_properties
with tempfile.TemporaryDirectory() as folder:
    for name in ('a00defaulteyelid.nuanmb', 'a00wait1.nuanmb'):
        (Path(folder) / name).touch()
    assert import_anim.fill_animation_import_list(ssp, folder) == 2
    assert not any(item.selected for item in ssp.animation_import_files)
ssp.animation_import_files.clear()
assert export.SUB_PG_anim_action_item.bl_rna.properties['export'].default is False

# Real armature and batch exports, including SAP action restoration.
bpy.ops.object.armature_add()
obj = bpy.context.object
bone = obj.pose.bones[0]
for frame in (1, 10):
    bone.location.x = frame * 0.1
    bone.keyframe_insert('location', frame=frame)
original_action = obj.animation_data.action
obj.data.animation_data_create()
original_sap = bpy.data.actions.new('original SAP')
obj.data.animation_data.action = original_sap
ssp = bpy.context.scene.sub_scene_properties
ssp.action_export_list.clear()
for number in range(2):
    action = original_action.copy()
    action.name = f'clip_{number}'
    item = ssp.action_export_list.add()
    item.name, item.action, item.export = action.name, action, True
    bpy.data.actions.new(f'{obj.name} {action.name} SAP Data')
bpy.context.scene.frame_set(4, subframe=0.5)
with tempfile.TemporaryDirectory() as folder:
    result = bpy.ops.sub.batch_export_anim(directory=folder, first_blender_frame=1,
        include_material_track=False, include_visibility_track=False)
    assert result == {'FINISHED'}
    assert len(list(Path(folder).glob('*.nuanmb'))) == 2
    assert obj.animation_data.action == original_action
    assert obj.data.animation_data.action == original_sap
    assert bpy.context.scene.frame_current == 4
    assert bpy.context.scene.frame_subframe == 0.5

    # Esc at the next file boundary keeps completed imports and releases the UI.
    progress = importlib.import_module(MODULE + '.source.core.progress')
    paths = sorted(Path(folder).resolve().glob('*.nuanmb'))
    succeeded = []
    operator = SimpleNamespace(report=lambda *args: None, _batch_timer=object())
    steps = import_anim.import_animation_steps(bpy.context, operator, paths, succeeded)
    assert next(steps) is progress.SHOW_PROGRESS
    assert not bpy.context.scene.tool_settings.use_keyframe_insert_auto
    next(steps)
    progress._stack[-1].request_cancel()
    assert progress.finish_steps(steps) == (1, 0)
    assert succeeded == paths[:1]
    assert not progress._stack
    assert bpy.context.scene.tool_settings.use_keyframe_insert_auto

    result = bpy.ops.sub.drop_import(directory=folder, files=[{'name': path.name} for path in paths])
    assert result == {'FINISHED'}
    assert not progress._stack

# Export must not use any UI, timer, or progress API, even in a GUI context.
class NoExportUI:
    def __getattr__(self, name):
        raise AssertionError(f'Export accessed UI API: {name}')

class SynchronousExport(export.AnimationExport):
    def report(self, *args): pass
    def export_steps(self, context):
        yield from export.export_camera_anim_steps(context, self, context.active_object,
            self.filepath, 1, 30)

bpy.ops.object.camera_add()
obj = bpy.context.object
for frame in (1, 30):
    obj.location.x = frame / 10
    obj.keyframe_insert('location', frame=frame)
context_without_ui = SimpleNamespace(active_object=obj, scene=bpy.context.scene,
    evaluated_depsgraph_get=bpy.context.evaluated_depsgraph_get,
    window_manager=NoExportUI(), workspace=NoExportUI())
with tempfile.TemporaryDirectory() as folder:
    for number in range(2):
        operator = SynchronousExport()
        operator.filepath = str(Path(folder) / f'no_progress_{number}.nuanmb')
        assert operator.execute(context_without_ui) == {'FINISHED'}
        assert Path(operator.filepath).is_file()
# Generator cancellation and temporary IK action restoration are covered by
# test_ik_workflow_regressions_blender.py.

reporter = SimpleNamespace(report=lambda *args: None)
# Stacked clamped scales must not make child export depend on an
# invertible world-space pose of the last frame.
bpy.ops.object.armature_add(enter_editmode=True)
chain = bpy.context.object
parent = chain.data.edit_bones[0]
for index in range(10):
    child = chain.data.edit_bones.new(f'Joint{index}')
    child.head = parent.tail
    child.tail = child.head + parent.vector
    child.parent = parent
    parent = child
bpy.ops.object.mode_set(mode='POSE')
for bone in chain.pose.bones:
    bone.scale = (0, 0, 0)
    bone.keyframe_insert('scale', frame=1)
bpy.ops.object.mode_set(mode='OBJECT')
with tempfile.TemporaryDirectory() as folder:
    path = Path(folder) / 'chain.nuanmb'
    export.export_model_anim_fast(bpy.context, reporter, chain, str(path), True, False, False, 1, 1)
    result = export.ssbh_data_py.anim_data.read_anim(str(path))
    assert any(node.name == 'Joint9' for group in result.groups for node in group.nodes)

# Exported bone parented under a non-exported BL_* control must use root space.
bpy.ops.object.armature_add(enter_editmode=True)
ctrl_rig = bpy.context.object
helper = ctrl_rig.data.edit_bones[0]
helper.name = 'BL_Master'
trans = ctrl_rig.data.edit_bones.new('Trans')
trans.head = (0, 0, 0)
trans.tail = (0, 1, 0)
trans.parent = helper
bpy.ops.object.mode_set(mode='POSE')
ctrl_rig.pose.bones['Trans'].location = (1.0, 2.0, 3.0)
ctrl_rig.pose.bones['Trans'].keyframe_insert('location', frame=1)
bpy.ops.object.mode_set(mode='OBJECT')
bpy.ops.object.armature_add(enter_editmode=True)
plain_rig = bpy.context.object
plain_rig.data.edit_bones[0].name = 'Trans'
plain_rig.data.edit_bones[0].head = (0, 0, 0)
plain_rig.data.edit_bones[0].tail = (0, 1, 0)
bpy.ops.object.mode_set(mode='POSE')
plain_rig.pose.bones['Trans'].location = (1.0, 2.0, 3.0)
plain_rig.pose.bones['Trans'].keyframe_insert('location', frame=1)
bpy.ops.object.mode_set(mode='OBJECT')
with tempfile.TemporaryDirectory() as folder:
    p1, p2 = Path(folder) / 'ctrl.nuanmb', Path(folder) / 'plain.nuanmb'
    export.export_model_anim_fast(bpy.context, reporter, ctrl_rig, str(p1), True, False, False, 1, 1)
    export.export_model_anim_fast(bpy.context, reporter, plain_rig, str(p2), True, False, False, 1, 1)
    assert p1.read_bytes() == p2.read_bytes()

# The batch exporter's refresh leaves every listed action unchecked.
bpy.context.view_layer.objects.active = obj
assert bpy.ops.sub.refresh_actions() == {'FINISHED'}
assert ssp.action_export_list and not any(item.export for item in ssp.action_export_list)

# Object motion and existing Trans animation must compose in the exported pose.
baker = importlib.import_module(MODULE + '.source.anim.retargeting.fast_bake')
curves = importlib.import_module(MODULE + '.source.anim.fcurve_compat')
for sparse in (False, True):
    bpy.ops.object.armature_add()
    rig = bpy.context.object
    root = rig.pose.bones[0]
    root.name = 'Trans'
    for frame in (1, 3):
        rig.location = (5 + frame, 2, 1)
        rig.rotation_euler.z = frame * 0.2
        rig.scale = (1 + frame * 0.1,) * 3
        root.location.y = frame * 0.5
        root.keyframe_insert('location', frame=frame)
        for path in ('location', 'rotation_euler', 'scale'):
            rig.keyframe_insert(path, frame=frame)
    reference = []
    for frame in range(1, 4):
        bpy.context.scene.frame_set(frame)
        reference.append(rig.matrix_world @ root.matrix)
    # Every object component is keyed. Export must include the full motion,
    # independent of which animated frame happened to be selected.
    placement = Matrix.Identity(4)
    pairs = baker.bake_visual_actions(bpy.context, rig, rig, [rig.animation_data.action],
                                      parallel=False, skip_unkeyed=sparse)
    paths = {fc.data_path for fc in curves.get_all_action_fcurves(pairs[0][1], id_type='OBJECT')}
    assert paths and all(path.startswith('pose.bones["Trans"].') for path in paths), paths
    for frame, expected in enumerate(reference, 1):
        bpy.context.scene.frame_set(frame)
        for actual, wanted in ((rig.matrix_world, placement), (rig.matrix_world @ root.matrix, expected)):
            assert max(abs(a - b) for r, s in zip(actual, wanted) for a, b in zip(r, s)) < 2e-5
    messages = []
    reporter = SimpleNamespace(report=lambda type, message: messages.append(message))
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / 'root.nuanmb'
        export.export_model_anim_fast(bpy.context, reporter, rig, str(output), True, False, False, 1, 3)
        assert not any('Object Mode' in message for message in messages), messages
        anim = export.ssbh_data_py.anim_data.read_anim(str(output))
        values = next(n.tracks[0].values for g in anim.groups for n in g.nodes if n.name == 'Trans')
        assert len(values) == 3 and list(values[0].translation) != list(values[-1].translation)

addon_utils.disable(MODULE, default_set=False, handle_error=on_error)
assert not errors, errors
print('ANIMATION WORKFLOW TESTS PASSED')
profile.cleanup()
